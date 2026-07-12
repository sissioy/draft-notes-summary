from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .config import BrowserConfig
from .xiaohongshu import XiaohongshuExtractor, is_xiaohongshu_url


@dataclass(frozen=True)
class BrowserResult:
    title: str
    final_url: str
    visible_text: str
    screenshots: list[Path]
    assets: list[Path] = field(default_factory=list)
    metadata: dict[str, str] = field(default_factory=dict)


class BrowserUseExtractor:
    def __init__(self, config: BrowserConfig, workspace: Path):
        self.config = config
        self.workspace = workspace

    def extract(self, url: str, task_id: str) -> BrowserResult:
        try:
            from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError("playwright is not installed; run: pip install -e . && python -m playwright install chromium") from exc

        screenshot_dir = self.workspace / "browser" / task_id
        screenshot_dir.mkdir(parents=True, exist_ok=True)

        with sync_playwright() as p:
            context = p.chromium.launch_persistent_context(
                user_data_dir=str(self.config.profile_dir),
                headless=self.config.headless,
                viewport={"width": 1440, "height": 1200},
                locale="zh-CN",
            )
            try:
                page = context.new_page()
                page.goto(url, wait_until="domcontentloaded", timeout=self.config.timeout_ms)
                try:
                    page.wait_for_load_state("networkidle", timeout=self.config.timeout_ms)
                except PlaywrightTimeoutError:
                    pass
                final_url = page.url
                if is_xiaohongshu_url(final_url) or is_xiaohongshu_url(url):
                    result = XiaohongshuExtractor(self.config.min_visible_text_chars).extract(
                        page,
                        task_id,
                        self.workspace,
                        self.config.screenshot_full_page,
                    )
                    return BrowserResult(
                        title=result.title,
                        final_url=result.final_url,
                        visible_text=result.content,
                        screenshots=[result.screenshot] if result.screenshot else [],
                        assets=result.image_paths,
                        metadata={"source": "xiaohongshu"},
                    )

                self._scroll(page)
                title = page.title()
                body_text = normalize_text(page.locator("body").inner_text(timeout=self.config.timeout_ms))
                visible_text = extract_article_text(page.content(), body_text)
                screenshots = self._screenshots(page, screenshot_dir)
            finally:
                context.close()

        if looks_blocked(url, visible_text):
            raise RuntimeError("browser page is blocked by login, captcha, security check, or blank content")
        if len(visible_text) < self.config.min_visible_text_chars:
            raise RuntimeError("browser extracted too little visible text")

        return BrowserResult(
            title=title,
            final_url=final_url,
            visible_text=visible_text,
            screenshots=screenshots,
            assets=[],
            metadata={},
        )

    def _scroll(self, page) -> None:
        for _ in range(self.config.scroll_steps):
            page.mouse.wheel(0, 900)
            page.wait_for_timeout(700)

    def _screenshots(self, page, screenshot_dir: Path) -> list[Path]:
        path = screenshot_dir / "page.png"
        page.screenshot(path=str(path), full_page=self.config.screenshot_full_page)
        return [path]


def normalize_text(text: str) -> str:
    lines = [re.sub(r"\s+", " ", line).strip() for line in text.splitlines()]
    lines = [line for line in lines if line]
    return "\n".join(lines)


def extract_article_text(html: str, fallback: str) -> str:
    try:
        import trafilatura

        extracted = trafilatura.extract(
            html,
            include_comments=False,
            include_tables=True,
            favor_precision=True,
            output_format="txt",
        )
    except Exception:
        extracted = None
    text = normalize_text(extracted or "")
    return text if len(text) >= 80 else fallback


def looks_blocked(url: str, text: str) -> bool:
    lowered_url = url.lower()
    lowered_text = text.lower()
    signals = [
        "验证码",
        "安全验证",
        "请先登录",
        "登录后查看",
        "滑块",
        "captcha",
        "verify",
        "access denied",
    ]
    if "xiaohongshu.com" in lowered_url and len(text.strip()) < 120:
        return True
    return any(signal in lowered_text for signal in signals)
