from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from .browser_use import BrowserUseExtractor
from .config import Config
from .markdown import MWebWriter, WrittenNote
from .ollama import OllamaClient
from .prompts import note_prompt, vision_prompt
from .queue import QueueStore
from .task import Task
from .telegram import TelegramNotifier


@dataclass(frozen=True)
class BatchResult:
    processed: int
    failed: int
    notes: list[WrittenNote]
    errors: list[str]


class Processor:
    def __init__(self, config: Config):
        self.config = config
        self.queue = QueueStore(config.paths.queue_root, config.paths.mweb_root)
        self.browser = BrowserUseExtractor(config.browser, config.paths.queue_root)
        self.ollama = OllamaClient(config.ollama)
        self.writer = MWebWriter(config.paths.mweb_root)
        self.telegram = TelegramNotifier(config.telegram)

    def init_dirs(self) -> None:
        self.queue.init_dirs()

    def process_once(self) -> BatchResult:
        self.queue.init_dirs()
        notes = []
        errors = []
        processed = 0
        failed = 0

        for path in self.queue.pending_tasks():
            task = self.queue.claim(path)
            try:
                note = self.process_task(task)
                self.queue.mark_done(task)
                notes.append(note)
                processed += 1
            except Exception as exc:
                failed += 1
                message = f"{task.id}: {exc}"
                errors.append(message)
                self.queue.mark_failed(task, str(exc))

        if processed or failed:
            self.notify_batch(processed, failed, notes, errors)
        return BatchResult(processed=processed, failed=failed, notes=notes, errors=errors)

    def process_forever(self, interval: int) -> None:
        while True:
            self.process_once()
            time.sleep(interval)

    def process_task(self, task: Task) -> WrittenNote:
        material, source_url, assets = self.collect_material(task)
        draft = self.ollama.make_note(note_prompt(task, material))
        return self.writer.write(task, draft, source_url, assets)

    def collect_material(self, task: Task) -> tuple[str, str, list[Path]]:
        parts = []
        assets = []
        source_url = task.url

        if task.url:
            page = self.browser.extract(task.url, task.id)
            source_url = page.final_url
            if page.metadata.get("source") == "xiaohongshu":
                parts.append(f"小红书标题:\n{page.title}")
                parts.append(f"正文:\n{page.visible_text}")
                image_assets = page.assets or page.screenshots
                assets.extend(image_assets)
                for image in image_assets:
                    parts.append(
                        "图片识别结果:\n"
                        + self.ollama.describe_image(image, vision_prompt("小红书图片"))
                    )
                return "\n\n---\n\n".join(parts), source_url, assets
            if task.text:
                parts.append(f"用户文本:\n{task.text}")
            parts.append(f"网页标题:\n{page.title}")
            parts.append(f"网页可见文字:\n{page.visible_text}")
            assets.extend(page.screenshots)
            if self.config.processing.page_screenshot_vision:
                for screenshot in page.screenshots[: self.config.processing.max_page_screenshots]:
                    parts.append(
                        "网页截图识别:\n"
                        + self.ollama.describe_image(screenshot, vision_prompt("网页截图"))
                    )
        elif task.text:
            parts.append(f"用户文本:\n{task.text}")

        for attachment in task.attachments:
            path = self.queue.attachment_path(attachment)
            assets.append(path)
            parts.append(
                f"图片 {path.name} 识别:\n"
                + self.ollama.describe_image(path, vision_prompt("用户图片"))
            )

        return "\n\n---\n\n".join(parts), source_url, assets

    def notify_batch(self, processed: int, failed: int, notes: list[WrittenNote], errors: list[str]) -> None:
        lines = [f"Link Notes 批处理完成: 成功 {processed}, 失败 {failed}"]
        for note in notes[:10]:
            lines.append(f"- {note.category}/{note.path.name}")
        if errors:
            lines.append("")
            lines.append("失败:")
            lines.extend(f"- {item}" for item in errors[:10])
        try:
            self.telegram.send("\n".join(lines))
        except Exception:
            pass
