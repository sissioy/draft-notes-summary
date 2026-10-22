from __future__ import annotations

import fcntl
import logging
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .browser_use import BrowserUseExtractor
from .bundle import BatchBundleWriter
from .config import Config
from .ollama import NoteDraft, OllamaClient
from .prompts import vision_prompt
from .remote import LeaseLostError, RemoteClient
from .topics import GeneratedNote, TopicCard, TopicPipeline


IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic"}
TEXT_SUFFIXES = {".txt", ".md", ".markdown", ".json", ".csv", ".tsv"}
logger = logging.getLogger("link_notes.worker")


@dataclass(frozen=True)
class WorkerResult:
    batch_id: str | None
    notes: int
    manual: int


class RemoteWorker:
    def __init__(self, config: Config):
        self.config = config
        self.remote = RemoteClient(config.remote)
        self.ollama = OllamaClient(config.ollama)
        self.pipeline = TopicPipeline(
            self.ollama,
            config.remote.categories,
            config.processing.max_topics_per_capture,
            config.processing.grouping_threshold,
        )
        self.writer = BatchBundleWriter(config.remote.work_root / "outbox")

    def process_once(self) -> WorkerResult:
        self.config.remote.work_root.mkdir(parents=True, exist_ok=True)
        with worker_lock(self.config.remote.work_root / ".worker.lock"):
            payload = self.remote.next_batch()
            if not payload:
                return WorkerResult(None, 0, 0)
            batch_id = str(payload["batch"]["id"])
            lease_id = str(payload["batch"]["lease_id"])
            logger.info(
                "batch processing started",
                extra={"batch_id": batch_id, "worker_id": self.config.remote.worker_id, "lease_id": lease_id},
            )
            try:
                with LeaseHeartbeat(self.remote, batch_id, lease_id) as heartbeat:
                    return self._process_batch(batch_id, lease_id, payload, heartbeat)
            except LeaseLostError:
                raise
            except Exception as exc:
                try:
                    self.remote.report_failure(
                        batch_id, lease_id, "worker", str(exc), retryable=True
                    )
                except Exception:
                    pass
                raise
            finally:
                self._unload_models()

    def process_forever(self, interval: int | None = None) -> None:
        wait = interval or self.config.remote.poll_interval
        while True:
            try:
                self.process_once()
            except Exception as exc:
                print(f"worker error: {exc}", flush=True)
            time.sleep(wait)

    def _process_batch(
        self,
        batch_id: str,
        lease_id: str,
        payload: dict[str, Any],
        heartbeat: "LeaseHeartbeat",
    ) -> WorkerResult:
        batch_root = self.config.remote.work_root / "processing" / batch_id
        heartbeat.set_stage("downloading")
        paths = self.remote.download_attachments(payload, batch_root)
        heartbeat.check()
        browser = BrowserUseExtractor(self.config.browser, batch_root)
        cards: list[TopicCard] = []
        manual: list[dict[str, str]] = []
        captures = payload["captures"]
        collected = []
        heartbeat.set_stage("extracting")
        for capture in captures:
            heartbeat.check()
            capture_id = str(capture["id"])
            material, sources, assets, errors = self._collect_capture(
                browser,
                capture,
                paths.get(capture_id, []),
            )
            manual.extend(errors)
            collected.append((capture, material, sources, assets, errors))

        self._unload_model(self.config.ollama.vision_model)

        heartbeat.set_stage("topics")
        for capture, material, sources, assets, errors in collected:
            heartbeat.check()
            capture_id = str(capture["id"])
            if not material.strip():
                if not errors:
                    manual.append(
                        {
                            "capture_id": capture_id,
                            "url": str(capture.get("url") or ""),
                            "title": "空输入",
                            "error": "没有可用于生成笔记的内容",
                        }
                    )
                continue
            try:
                cards.extend(
                    self.pipeline.cards_for_capture(
                        capture_id,
                        str(capture["mode"]),
                        material,
                        sources,
                        [str(path) for path in assets],
                    )
                )
            except Exception as exc:
                manual.append(
                    {
                        "capture_id": capture_id,
                        "url": str(capture.get("url") or ""),
                        "title": "主题切分失败",
                        "error": str(exc),
                    }
                )

        if cards:
            self._unload_model(self.config.ollama.text_model)
            heartbeat.set_stage("embedding")
            cards = self.pipeline.embed_cards(cards)
            self._unload_model(self.config.ollama.embedding_model)

        notes: list[GeneratedNote] = []
        heartbeat.set_stage("generating")
        for cluster in self.pipeline.cluster(cards):
            heartbeat.check()
            try:
                notes.append(self.pipeline.generate_note(cluster))
            except Exception as exc:
                for capture_id in dict.fromkeys(
                    value for card in cluster.cards for value in card.capture_ids
                ):
                    manual.append(
                        {
                            "capture_id": capture_id,
                            "url": "",
                            "title": "笔记生成失败",
                            "error": str(exc),
                        }
                    )
        if notes:
            digest = self.pipeline.generate_digest(batch_id, notes, manual)
        else:
            digest = NoteDraft(
                f"{batch_id} 总览",
                f"每周五总结/{batch_id[:4]}",
                ["周期总结"],
                "# 本期处理结果\n\n本期没有成功生成的笔记，请检查待人工处理清单。",
            )
        heartbeat.set_stage("bundling")
        bundle, manifest = self.writer.write(
            batch_id,
            cards,
            notes,
            digest,
            manual,
            [str(item["id"]) for item in captures],
        )
        heartbeat.check()
        heartbeat.set_stage("uploading")
        self.remote.upload_result(batch_id, lease_id, bundle, manifest)
        self._unload_model(self.config.ollama.text_model)
        logger.info(
            "batch processing completed",
            extra={"batch_id": batch_id, "lease_id": lease_id, "notes": len(notes), "manual": len(manual)},
        )
        return WorkerResult(batch_id, len(notes), len(manual))

    def _unload_model(self, model: str) -> None:
        try:
            self.ollama.unload(model)
        except Exception:
            pass

    def _unload_models(self) -> None:
        for model in dict.fromkeys(
            [
                self.config.ollama.vision_model,
                self.config.ollama.embedding_model,
                self.config.ollama.text_model,
            ]
        ):
            self._unload_model(model)

    def _collect_capture(
        self,
        browser: BrowserUseExtractor,
        capture: dict[str, Any],
        attachments: list[Path],
    ) -> tuple[str, list[str], list[Path], list[dict[str, str]]]:
        capture_id = str(capture["id"])
        parts = []
        sources = []
        assets = list(attachments)
        errors = []
        text = str(capture.get("text_content") or "").strip()
        url = str(capture.get("url") or "").strip()
        if text:
            parts.append(f"用户文字:\n{text}")
        if url:
            try:
                page = browser.extract(url, capture_id)
                sources.append(page.final_url)
                parts.append(f"网页标题:\n{page.title}")
                parts.append(f"网页正文:\n{page.visible_text}")
                if page.assets:
                    assets.extend(page.assets)
                    for image in page.assets:
                        parts.append(
                            f"网页图片 {image.name}:\n"
                            + self.ollama.describe_image(image, vision_prompt("网页正文图片"))
                        )
                if page.comments:
                    parts.append(
                        "公开评论（未经核验的用户观点）:\n"
                        + "\n".join(f"- {item}" for item in page.comments)
                    )
                if (
                    self.config.processing.page_screenshot_vision
                    and page.metadata.get("source") != "xiaohongshu"
                ):
                    for screenshot in page.screenshots[: self.config.processing.max_page_screenshots]:
                        parts.append(
                            "网页截图识别:\n"
                            + self.ollama.describe_image(screenshot, vision_prompt("网页截图"))
                        )
            except Exception as exc:
                sources.append(url)
                errors.append(
                    {
                        "capture_id": capture_id,
                        "url": url,
                        "title": "链接提取失败",
                        "error": str(exc),
                    }
                )
        for path in attachments:
            suffix = path.suffix.lower()
            try:
                if suffix in IMAGE_SUFFIXES:
                    vision_path = normalize_image(path)
                    parts.append(
                        f"图片 {path.name}:\n"
                        + self.ollama.describe_image(vision_path, vision_prompt("Telegram 用户图片"))
                    )
                elif suffix in TEXT_SUFFIXES:
                    parts.append(f"附件 {path.name}:\n{path.read_text(encoding='utf-8')[:50000]}")
                elif suffix == ".pdf":
                    pdf_text, page_images, warning = extract_pdf(path)
                    if pdf_text:
                        parts.append(f"PDF {path.name}:\n{pdf_text}")
                    for image in page_images:
                        parts.append(
                            f"PDF 页面 {image.name}:\n"
                            + self.ollama.describe_image(image, vision_prompt("PDF 扫描页面"))
                        )
                    if warning:
                        errors.append(
                            {
                                "capture_id": capture_id,
                                "url": "",
                                "title": path.name,
                                "error": warning,
                            }
                        )
                else:
                    errors.append(
                        {
                            "capture_id": capture_id,
                            "url": "",
                            "title": path.name,
                            "error": "暂不支持该附件类型，原文件已保留",
                        }
                    )
            except Exception as exc:
                errors.append(
                    {
                        "capture_id": capture_id,
                        "url": "",
                        "title": path.name,
                        "error": f"附件处理失败: {exc}",
                    }
                )
        return "\n\n---\n\n".join(parts), list(dict.fromkeys(sources)), assets, errors


class LeaseHeartbeat:
    def __init__(self, remote: RemoteClient, batch_id: str, lease_id: str, interval: int = 30):
        self.remote = remote
        self.batch_id = batch_id
        self.lease_id = lease_id
        self.interval = interval
        self.stage = "leased"
        self.stopped = threading.Event()
        self.lost = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self):
        self.remote.heartbeat(self.batch_id, self.lease_id, self.stage)
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.stopped.set()
        self.thread.join(timeout=2)

    def set_stage(self, stage: str) -> None:
        self.stage = stage
        logger.info(
            "batch stage changed",
            extra={"batch_id": self.batch_id, "lease_id": self.lease_id, "stage": stage},
        )

    def check(self) -> None:
        if self.lost.is_set():
            raise LeaseLostError("batch lease was lost during processing")

    def _run(self) -> None:
        while not self.stopped.wait(self.interval):
            try:
                self.remote.heartbeat(self.batch_id, self.lease_id, self.stage)
            except LeaseLostError:
                self.lost.set()
                return
            except Exception:
                continue


def normalize_image(path: Path) -> Path:
    if path.suffix.lower() not in {".heic", ".gif"}:
        return path
    from PIL import Image
    import pillow_heif

    pillow_heif.register_heif_opener()
    target = path.with_name(f"{path.stem}-normalized.png")
    with Image.open(path) as image:
        image.seek(0)
        image.convert("RGB").save(target, "PNG")
    return target


def extract_pdf(path: Path) -> tuple[str, list[Path], str]:
    from pypdf import PdfReader

    reader = PdfReader(path)
    text = "\n\n".join((page.extract_text() or "").strip() for page in reader.pages).strip()
    if len(text) >= 80:
        warning = "PDF 文本超过 60000 字符，仅处理前 60000 字符" if len(text) > 60000 else ""
        return text[:60000], [], warning

    import fitz

    images = []
    folder = path.parent / f"{path.stem}-pages"
    folder.mkdir(exist_ok=True)
    with fitz.open(path) as document:
        for index in range(min(10, len(document))):
            page = document[index]
            target = folder / f"page-{index + 1}.png"
            page.get_pixmap(dpi=144, alpha=False).save(target)
            images.append(target)
        warning = "扫描 PDF 超过 10 页，仅处理前 10 页" if len(document) > 10 else ""
    return "", images, warning


@contextmanager
def worker_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("another Link Notes worker is running") from exc
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
