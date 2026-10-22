from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote_plus, urljoin, urlparse

from .config import BrowserConfig
from .xiaohongshu import (
    XiaohongshuExtractor,
    cookie_header,
    download_image,
    image_suffix,
    is_emoji_image,
    is_xiaohongshu_url,
)


@dataclass(frozen=True)
class BrowserResult:
    title: str
    final_url: str
    visible_text: str
    screenshots: list[Path]
    assets: list[Path] = field(default_factory=list)
    comments: list[str] = field(default_factory=list)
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
                        comments=extract_visible_comments(page, result.final_url, result.content),
                        metadata={"source": "xiaohongshu"},
                    )

                self._scroll(page)
                title = page.title()
                body_text = normalize_text(page.locator("body").inner_text(timeout=self.config.timeout_ms))
                visible_text = extract_article_text(page.content(), body_text)
                screenshots = self._screenshots(page, screenshot_dir)
                assets = download_page_images(page, self.workspace / "assets" / task_id / "page")
                comments = extract_visible_comments(page, final_url, f"{title}\n{visible_text}")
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
            assets=assets,
            comments=comments,
            metadata={},
        )

    def search_official_links(
        self,
        query: str,
        domains: list[str],
        limit: int = 3,
    ) -> list[str]:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError(
                "playwright is not installed; run: pip install -e . && "
                "python -m playwright install chromium"
            ) from exc
        site_filter = " OR ".join(f"site:{domain}" for domain in domains)
        search_url = (
            "https://www.bing.com/search?q="
            + quote_plus(f"{query} ({site_filter})")
        )
        with sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                user_data_dir=str(self.config.profile_dir),
                headless=self.config.headless,
                viewport={"width": 1440, "height": 1200},
                locale="zh-CN",
            )
            try:
                page = context.new_page()
                page.goto(
                    search_url,
                    wait_until="domcontentloaded",
                    timeout=self.config.timeout_ms,
                )
                hrefs = page.locator("li.b_algo h2 a").evaluate_all(
                    "(links) => links.map((link) => link.href)"
                )
            finally:
                context.close()
        result = []
        for raw in hrefs if isinstance(hrefs, list) else []:
            url = str(raw)
            host = urlparse(url).netloc.lower()
            if not any(
                host == domain or host.endswith(f".{domain}")
                for domain in domains
            ):
                continue
            if url not in result:
                result.append(url)
            if len(result) >= limit:
                break
        return result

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
        "付费后阅读",
        "订阅后阅读",
        "购买后查看",
    ]
    if "xiaohongshu.com" in lowered_url and len(text.strip()) < 120:
        return True
    return any(signal in lowered_text for signal in signals)


def download_page_images(page, asset_dir: Path, limit: int = 20) -> list[Path]:
    try:
        raw = page.evaluate(
            """
            () => {
              const root = document.querySelector('article, main, [role=main], .rich_media_content, .Post-RichTextContainer') || document.body;
              return [...root.querySelectorAll('img')].map((img) => ({
                url: img.currentSrc || img.src || img.getAttribute('data-src') || '',
                width: img.naturalWidth || img.width || 0,
                height: img.naturalHeight || img.height || 0
              }));
            }
            """
        )
    except Exception:
        raw = []
    if not isinstance(raw, list):
        return []

    urls = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        width = int(item.get("width") or 0)
        height = int(item.get("height") or 0)
        if not url or is_emoji_image(url):
            continue
        if not url.startswith("data:"):
            url = urljoin(page.url, url)
        if width and height and (width < 240 or height < 160):
            continue
        if url not in urls:
            urls.append(url)
        if len(urls) >= limit:
            break

    paths = []
    for index, url in enumerate(urls, 1):
        target = asset_dir / f"image-{index}{image_suffix(url)}"
        try:
            download_image(url, target, page.url, cookie_header(page))
        except Exception:
            continue
        if target.is_file() and target.stat().st_size:
            paths.append(target)
    return paths


def extract_visible_comments(page, url: str, article_text: str, limit: int = 10) -> list[str]:
    candidates = []
    for selector in comment_selectors(url):
        try:
            values = page.locator(selector).all_inner_texts()
        except Exception:
            continue
        for value in values:
            text = normalize_text(str(value))
            if text:
                candidates.append(text)
        if len(candidates) >= 50:
            break
    return filter_valuable_comments(candidates[:50], article_text, limit)


def comment_selectors(url: str) -> list[str]:
    host = urlparse(url).netloc.lower()
    if host == "mp.weixin.qq.com" or host.endswith(".weixin.qq.com"):
        return [".js_comment_content", ".comment_content", ".comment_item .content"]
    if "xiaohongshu.com" in host or host == "xhslink.com":
        return [".comment-item .content", ".parent-comment .note-text", "[class*=comment] [class*=content]"]
    if "zhihu.com" in host:
        return [".CommentItemV2 .RichText", ".CommentItem .RichText", "[class*=CommentItem] [class*=RichText]"]
    if "bilibili.com" in host or host == "b23.tv":
        return [".reply-item .reply-content", ".root-reply .reply-content", ".sub-reply-content"]
    return ["[data-testid*=comment]", "article [class*=comment-content]", "[class*=comment-body]"]


def filter_valuable_comments(comments: list[str], article_text: str, limit: int = 10) -> list[str]:
    article = normalize_text(article_text).lower()
    signals = ["因为", "但是", "例如", "数据", "方法", "建议", "实际", "原因", "区别", "补充", "纠正", "反例", "风险", "步骤", "如果"]
    spam = ["加微信", "私信我", "关注我", "点我主页", "推广", "返现", "http://", "https://"]
    scored = []
    seen = set()
    for index, raw in enumerate(comments):
        text = normalize_text(raw)
        key = re.sub(r"\s+", "", text).lower()
        if key in seen or not re.search(r"[A-Za-z0-9\u4e00-\u9fff]", text):
            continue
        seen.add(key)
        if len(key) < 8 or any(value in key for value in spam):
            continue
        score = min(len(key), 160) / 40
        score += sum(1 for value in signals if value in text)
        if re.search(r"\d", text):
            score += 1
        words = re.findall(r"[A-Za-z0-9]{3,}|[\u4e00-\u9fff]{2,6}", text)
        if any(word.lower() in article for word in words[:20]):
            score += 1
        scored.append((score, -index, text[:1000]))
    scored.sort(reverse=True)
    return [text for _, _, text in scored[:limit]]
