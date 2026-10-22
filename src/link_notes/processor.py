from __future__ import annotations

import time
import fcntl
import re
from dataclasses import dataclass, replace
from pathlib import Path

from .browser_use import BrowserUseExtractor
from .config import Config
from .markdown import MWebWriter, WrittenNote
from .models import HybridModelClient, ModelRequestError
from .prompts import note_prompt, vision_prompt
from .queue import QueueStore
from .task import Task
from .telegram import TelegramNotifier
from .topics import TopicCard, TopicPipeline
from .wechat import ManifestImporter


@dataclass(frozen=True)
class BatchResult:
    processed: int
    failed: int
    notes: list[WrittenNote]
    errors: list[str]


class Processor:
    def __init__(self, config: Config):
        self.config = config
        self.queue = QueueStore(config.paths.queue_root, config.paths.mweb_root, config.mweb.categories)
        self.browser = BrowserUseExtractor(config.browser, config.paths.queue_root)
        self.ollama = HybridModelClient(
            config.models,
            config.lm_studio,
            config.deepseek,
            config.paths.queue_root / "models" / "provider-state.json",
        )
        self.writer = MWebWriter(config.paths.mweb_root, config.mweb.categories)
        self.pipeline = TopicPipeline(
            self.ollama,
            config.mweb.categories,
            config.processing.max_topics_per_capture,
            config.processing.grouping_threshold,
        )
        self.telegram = TelegramNotifier(config.telegram)

    def init_dirs(self) -> None:
        self.queue.init_dirs()
        self.queue.recover_legacy_model_failures()
        self.queue.requeue_retryable()

    def process_once(self) -> BatchResult:
        from .feishu import refresh_batch_reports

        self.queue.init_dirs()
        self.queue.recover_legacy_model_failures()
        self.queue.requeue_retryable()
        notes = []
        errors = []
        processed = 0
        failed = 0
        auto_tasks = []
        selected_tasks: dict[str, list[Task]] = {}

        for path in self.queue.pending_tasks():
            task = self.queue.claim(path)
            if task.mode == "auto":
                auto_tasks.append(task)
                continue
            if task.source == "feishu" and task.bundle_id:
                selected_tasks.setdefault(task.bundle_id, []).append(task)
                continue
            try:
                note = self.process_task(task)
                self.queue.mark_done(task)
                notes.append(note)
                processed += 1
            except ModelRequestError as exc:
                message = f"{task.id}: {exc}"
                errors.append(message)
                self._mark_retryable(task, str(exc))
            except Exception as exc:
                failed += 1
                message = f"{task.id}: {exc}"
                errors.append(message)
                self.queue.mark_failed(task, str(exc))

        refresh_batch_reports(self.queue, [], [])
        if auto_tasks:
            groups: dict[tuple[str, str], list[Task]] = {}
            for task in auto_tasks:
                bundle_id = task.bundle_id if task.source == "feishu" else ""
                groups.setdefault((task.source, bundle_id), []).append(task)
            for tasks in groups.values():
                result = self.process_auto_tasks(tasks)
                notes.extend(result.notes)
                errors.extend(result.errors)
                processed += result.processed
                failed += result.failed

        for tasks in selected_tasks.values():
            result = self.process_selected_tasks(tasks)
            notes.extend(result.notes)
            errors.extend(result.errors)
            processed += result.processed
            failed += result.failed

        if processed or failed:
            self.notify_batch(processed, failed, notes, errors)
        refresh_batch_reports(self.queue, notes, errors)
        return BatchResult(processed=processed, failed=failed, notes=notes, errors=errors)

    def process_forever(self, interval: int) -> None:
        lock_path = self.queue.root / "chatbot" / "processor.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+") as lock_file:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("本地处理服务已经在运行") from exc
            while True:
                self.process_once()
                time.sleep(interval)

    def process_task(self, task: Task) -> WrittenNote:
        material, source_urls, assets = self.collect_material_bundle(task)
        if task.mode == "auto":
            decision = self.pipeline.classify_mode(material)
            task = replace(
                task,
                mode=decision.mode,
                verification_needed=decision.verification_needed,
                mode_reason=decision.reason,
            )
        prompt = note_prompt(task, material, self.config.mweb.categories)
        try:
            draft = self.ollama.make_note(prompt, mode=task.mode)
        except TypeError as exc:
            if "unexpected keyword argument" not in str(exc):
                raise
            draft = self.ollama.make_note(prompt)
        return self.writer.write(task, draft, source_urls[0] if source_urls else "", assets)

    def process_auto_tasks(self, tasks: list[Task]) -> BatchResult:
        return self._process_grouped_tasks(tasks, classify=True)

    def process_selected_tasks(self, tasks: list[Task]) -> BatchResult:
        return self._process_grouped_tasks(tasks, classify=False)

    def _process_grouped_tasks(
        self,
        tasks: list[Task],
        classify: bool,
    ) -> BatchResult:
        cards: list[TopicCard] = []
        resolved: dict[str, Task] = {}
        errors = []
        failed_ids = set()
        retryable_ids = set()

        for task in tasks:
            try:
                material, source_urls, assets = self.collect_material_bundle(task)
                if "链接提取失败，待重试:" in material:
                    errors.append(f"{task.id}: 部分链接提取失败，已降级处理")
                if classify:
                    decision = self.pipeline.classify_mode(material)
                    resolved_task = replace(
                        task,
                        mode=decision.mode,
                        verification_needed=decision.verification_needed,
                        mode_reason=decision.reason,
                    )
                else:
                    decision = None
                    resolved_task = task
                if (
                    resolved_task.mode == "supplement"
                    and needs_official_verification(material)
                ):
                    official_material, official_urls = (
                        self.collect_official_sources(material, task.id)
                    )
                    if not official_urls:
                        errors.append(
                            f"{task.id}: 官方来源检索未完成，"
                            "扩展事实保持待核验"
                        )
                    material = (
                        f"{material}\n\n---\n\n{official_material}"
                        if official_material
                        else material
                    )
                    for url in official_urls:
                        if url not in source_urls:
                            source_urls.append(url)
                    resolved_task = replace(
                        resolved_task,
                        verification_needed=True,
                    )
                resolved[task.id] = resolved_task
                cards.extend(
                    self.pipeline.cards_for_capture(
                        task.id,
                        resolved_task.mode,
                        material,
                        source_urls,
                        [str(path) for path in assets],
                        resolved_task.verification_needed,
                    )
                )
            except ModelRequestError as exc:
                retryable_ids.add(task.id)
                errors.append(f"{task.id}: {exc}")
                self._mark_retryable(task, str(exc))
            except Exception as exc:
                failed_ids.add(task.id)
                errors.append(f"{task.id}: {exc}")
                self._mark_failed(task, str(exc))

        if not cards:
            return BatchResult(0, len(failed_ids), [], errors)

        try:
            cards = self.pipeline.embed_cards(cards)
            clusters = self.pipeline.cluster(cards)
        except ModelRequestError as exc:
            for task_id, task in resolved.items():
                if task_id in failed_ids:
                    continue
                retryable_ids.add(task_id)
                errors.append(f"{task_id}: {exc}")
                self._mark_retryable(task, str(exc))
            return BatchResult(0, 0, [], errors)
        except Exception as exc:
            for task_id, task in resolved.items():
                if task_id in failed_ids:
                    continue
                failed_ids.add(task_id)
                errors.append(f"{task_id}: {exc}")
                self._mark_failed(task, str(exc))
            return BatchResult(0, len(failed_ids), [], errors)

        notes = []
        generated_notes = []
        successful_ids = set()
        generation_errors: dict[str, str] = {}
        for cluster in clusters:
            try:
                generated = self.pipeline.generate_note(cluster)
                generated_notes.append(generated)
            except ModelRequestError as exc:
                for card in cluster.cards:
                    for task_id in card.capture_ids:
                        generation_errors[task_id] = str(exc)
                        retryable_ids.add(task_id)
            except Exception as exc:
                for card in cluster.cards:
                    for task_id in card.capture_ids:
                        generation_errors[task_id] = str(exc)

        for task_id in retryable_ids:
            task = resolved.get(task_id)
            if task is not None:
                self._mark_retryable(
                    task,
                    generation_errors.get(task_id, "模型请求暂未完成"),
                )

        for generated in generated_notes:
            if any(
                task_id in generation_errors
                for task_id in generated.capture_ids
            ):
                continue
            try:
                notes.append(self.writer.write_generated(generated, resolved))
                successful_ids.update(generated.capture_ids)
            except Exception as exc:
                for task_id in generated.capture_ids:
                    generation_errors[task_id] = str(exc)

        for task_id, task in resolved.items():
            if task_id in failed_ids or task_id in retryable_ids:
                continue
            if task_id in successful_ids:
                self.queue.mark_done(task)
                continue
            error = generation_errors.get(task_id, "没有成功生成笔记")
            failed_ids.add(task_id)
            errors.append(f"{task_id}: {error}")
            if task.path.exists():
                self._mark_failed(task, error)

        return BatchResult(len(successful_ids), len(failed_ids), notes, errors)

    def _mark_failed(self, task: Task, error: str) -> None:
        self.queue.mark_failed(task, error)
        if task.source in {"wechat", "feishu"}:
            try:
                state_root = (
                    self.queue.root / "chatbot" / "feishu"
                    if task.source == "feishu"
                    else None
                )
                ManifestImporter(
                    self.queue,
                    source=task.source,
                    state_root=state_root,
                ).record_processing_failure(task.id, task.url, error)
            except Exception:
                pass

    def _mark_retryable(self, task: Task, error: str) -> None:
        if task.path.exists():
            self.queue.mark_retryable(task, error)

    def collect_material(self, task: Task) -> tuple[str, str, list[Path]]:
        material, source_urls, assets = self.collect_material_bundle(task)
        return material, source_urls[0] if source_urls else "", assets

    def collect_material_bundle(self, task: Task) -> tuple[str, list[str], list[Path]]:
        urls = list(task.urls or ([task.url] if task.url else []))
        if len(urls) <= 1:
            material, source_url, assets = self._collect_material_single(task)
            return material, [source_url] if source_url else [], assets

        materials = []
        source_urls = []
        assets = []
        succeeded = 0
        for index, url in enumerate(urls):
            item = replace(
                task,
                url=url,
                urls=[url],
                text=task.text if index == 0 else "",
                attachments=task.attachments if index == 0 else [],
            )
            try:
                material, source_url, item_assets = self._collect_material_single(item)
            except Exception:
                materials.append(f"链接提取失败，待重试: {url}")
                continue
            materials.append(material)
            succeeded += 1
            if source_url and source_url not in source_urls:
                source_urls.append(source_url)
            for asset in item_assets:
                if asset not in assets:
                    assets.append(asset)
        if not succeeded and not task.text and not task.attachments:
            raise ModelRequestError("所有链接均未成功提取")
        return "\n\n======= 下一条链接 =======\n\n".join(materials), source_urls, assets

    def _collect_material_single(self, task: Task) -> tuple[str, str, list[Path]]:
        parts = []
        assets = []
        source_url = task.url

        if task.ingest_warnings:
            parts.append(
                "收件警告（部分资源未取得）:\n"
                + "\n".join(f"- {item}" for item in task.ingest_warnings)
            )

        if task.url:
            page = self.browser.extract(task.url, task.id)
            source_url = page.final_url
            if page.metadata.get("source") == "xiaohongshu":
                parts.append(f"小红书标题:\n{page.title}")
                parts.append(f"正文:\n{page.visible_text}")
                image_assets = page.assets or page.screenshots
                assets.extend(image_assets)
                for image in image_assets:
                    try:
                        description = self.ollama.describe_image(
                            image,
                            vision_prompt("小红书图片"),
                        )
                    except ModelRequestError:
                        description = "本地图片识别暂未完成"
                    parts.append("图片识别结果:\n" + description)
                if page.comments:
                    parts.append("公开评论（未经核验的用户观点）:\n" + "\n".join(f"- {item}" for item in page.comments))
                return "\n\n---\n\n".join(parts), source_url, assets
            if task.text:
                parts.append(f"用户文本:\n{task.text}")
            parts.append(f"网页标题:\n{page.title}")
            parts.append(f"网页可见文字:\n{page.visible_text}")
            assets.extend(page.assets)
            assets.extend(page.screenshots)
            for image in page.assets:
                try:
                    description = self.ollama.describe_image(
                        image,
                        vision_prompt("网页正文图片"),
                    )
                except ModelRequestError:
                    description = "本地图片识别暂未完成"
                parts.append(f"网页正文图片 {image.name}:\n" + description)
            if page.comments:
                parts.append("公开评论（未经核验的用户观点）:\n" + "\n".join(f"- {item}" for item in page.comments))
            if self.config.processing.page_screenshot_vision:
                for screenshot in page.screenshots[: self.config.processing.max_page_screenshots]:
                    try:
                        description = self.ollama.describe_image(
                            screenshot,
                            vision_prompt("网页截图"),
                        )
                    except ModelRequestError:
                        description = "本地网页截图识别暂未完成"
                    parts.append("网页截图识别:\n" + description)
        elif task.text:
            parts.append(f"用户文本:\n{task.text}")

        described_attachments = 0
        for attachment in task.attachments:
            path = self.queue.attachment_path(attachment)
            assets.append(path)
            vision_path = normalize_image(path)
            try:
                description = self.ollama.describe_image(
                    vision_path,
                    vision_prompt("用户图片"),
                )
                described_attachments += 1
            except ModelRequestError:
                description = "本地图片识别暂未完成"
            parts.append(f"图片 {path.name} 识别:\n" + description)

        if (
            task.attachments
            and not described_attachments
            and not task.text
            and not task.url
        ):
            raise ModelRequestError("本条图片均未完成识别")

        return "\n\n---\n\n".join(parts), source_url, assets

    def collect_official_sources(
        self,
        material: str,
        task_id: str,
    ) -> tuple[str, list[str]]:
        domains = official_domains(material)
        query = re.sub(r"\s+", " ", material)[:160]
        try:
            links = self.browser.search_official_links(query, domains, limit=3)
        except Exception:
            return "官方或一手来源检索未完成，相关扩展事实保持待核验。", []
        parts = []
        sources = []
        for index, url in enumerate(links[:3], 1):
            try:
                page = self.browser.extract(
                    url,
                    f"{task_id}-official-{index}",
                )
            except Exception:
                continue
            sources.append(page.final_url)
            parts.append(
                f"官方或一手来源 {index}: {page.title}\n"
                f"URL: {page.final_url}\n"
                f"正文摘录:\n{page.visible_text[:8000]}"
            )
        if not parts:
            return "未取得可用的官方或一手来源，相关扩展事实保持待核验。", []
        return "\n\n".join(parts), sources

    def notify_batch(self, processed: int, failed: int, notes: list[WrittenNote], errors: list[str]) -> None:
        lines = [f"Link Notes 批处理完成: 成功 {processed}, 失败 {failed}"]
        for note in notes[:10]:
            lines.append(f"- {note.category}/{note.path.name}")
        if errors:
            lines.append("")
            lines.append("异常与降级:")
            lines.extend(f"- {item}" for item in errors[:10])
        try:
            self.telegram.send("\n".join(lines))
        except Exception:
            pass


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


def needs_official_verification(material: str) -> bool:
    lowered = material.lower()
    signals = [
        "医疗",
        "医学",
        "疾病",
        "药物",
        "治疗",
        "诊断",
        "金融",
        "投资",
        "证券",
        "基金",
        "保险",
        "利率",
        "法律",
        "法规",
        "判决",
        "合规",
        "最新",
        "目前",
        "今年",
        "政策",
        "价格",
    ]
    return any(signal in lowered for signal in signals)


def official_domains(material: str) -> list[str]:
    lowered = material.lower()
    if any(
        signal in lowered
        for signal in ["医疗", "医学", "疾病", "药物", "治疗", "诊断"]
    ):
        return ["who.int", "nhc.gov.cn", "nmpa.gov.cn"]
    if any(
        signal in lowered
        for signal in ["金融", "投资", "证券", "基金", "保险", "利率"]
    ):
        return ["pbc.gov.cn", "csrc.gov.cn", "nfra.gov.cn"]
    if any(
        signal in lowered
        for signal in ["法律", "法规", "判决", "合规"]
    ):
        return ["gov.cn", "npc.gov.cn", "court.gov.cn"]
    return ["gov.cn", "stats.gov.cn", "oecd.org"]
