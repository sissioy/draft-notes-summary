from __future__ import annotations

import base64
import re
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse


@dataclass(frozen=True)
class XiaohongshuResult:
    title: str
    content: str
    final_url: str
    image_urls: list[str]
    image_paths: list[Path]
    screenshot: Path | None


class XiaohongshuExtractor:
    def __init__(self, min_text_chars: int):
        self.min_text_chars = min_text_chars

    def extract(self, page, task_id: str, workspace: Path, full_page_screenshot: bool) -> XiaohongshuResult:
        asset_dir = workspace / "assets" / task_id / "xiaohongshu"
        screenshot_dir = workspace / "browser" / task_id
        asset_dir.mkdir(parents=True, exist_ok=True)
        screenshot_dir.mkdir(parents=True, exist_ok=True)

        self._wait_for_detail(page)
        self._scroll_detail(page)

        text = get_body_text(page)
        if is_login_or_blocked(text):
            raise RuntimeError("xiaohongshu page is blocked by login, captcha, security check, or blank content")

        title, content = extract_note_text(page)
        if not title:
            title = page.title() or "小红书笔记"
        image_urls = filter_live_images([url for url in collect_image_urls(page) if not is_emoji_image(url)])
        image_paths = download_images(image_urls, asset_dir, referer=page.url, cookie_header=cookie_header(page))

        screenshot = screenshot_dir / "xiaohongshu.png"
        page.screenshot(path=str(screenshot), full_page=full_page_screenshot)

        if not content and len(text) >= self.min_text_chars:
            content = text
        if len(content.strip()) < self.min_text_chars and not image_paths:
            raise RuntimeError("xiaohongshu extracted too little content")

        return XiaohongshuResult(
            title=title.strip() or "小红书笔记",
            content=content.strip(),
            final_url=page.url,
            image_urls=image_urls,
            image_paths=image_paths,
            screenshot=screenshot,
        )

    def _wait_for_detail(self, page) -> None:
        selectors = [".note-content", ".note-text", ".author-wrapper", ".note-container"]
        for selector in selectors:
            try:
                page.locator(selector).first.wait_for(state="visible", timeout=3000)
                return
            except Exception:
                pass

    def _scroll_detail(self, page) -> None:
        for _ in range(3):
            try:
                page.mouse.wheel(0, 500)
                page.wait_for_timeout(500)
            except Exception:
                return


def is_xiaohongshu_url(url: str) -> bool:
    host = urlparse(url).netloc.lower().split("@")[-1].split(":")[0]
    return host in {"xiaohongshu.com", "www.xiaohongshu.com", "xhslink.com"} or host.endswith(".xiaohongshu.com")


def is_login_or_blocked(text: str) -> bool:
    normalized = text.strip().lower()
    if not normalized:
        return True
    signals = [
        "验证码",
        "安全验证",
        "扫码登录",
        "手机号登录",
        "登录后查看",
        "请先登录",
        "滑块",
        "captcha",
        "verify",
        "access denied",
    ]
    return any(signal in normalized for signal in signals)


def extract_note_text(page) -> tuple[str, str]:
    data = extract_state_text(page)
    title = data.get("title", "")
    content = data.get("content", "")
    if not title:
        title = first_locator_text(
            page,
            [
                ".note-detail-mask .title",
                "[class*=noteContainer] .title",
                ".note-content .title",
                "#detail-title",
            ],
        )
    if not content:
        content = longest_locator_text(
            page,
            [
                ".note-detail-mask .note-text",
                "[class*=noteContainer] .note-text",
                ".note-text",
                ".desc",
                "#detail-desc",
            ],
        )
    if not title and content:
        title = content.splitlines()[0][:50]
    return normalize_text(title), normalize_text(content)


def extract_state_text(page) -> dict[str, str]:
    try:
        data = page.evaluate(
            """
            () => {
              const state = window.__INITIAL_STATE__;
              const match = window.location.href.match(/explore\\/([a-zA-Z0-9]+)/);
              const noteId = match ? match[1] : state?.note?.currentNoteId;
              const detail = noteId ? state?.note?.noteDetailMap?.[noteId] : null;
              const note = detail?.note || detail || {};
              return {
                title: note.title || "",
                content: note.desc || note.content || note.noteText || ""
              };
            }
            """
        )
    except Exception:
        data = {}
    return data if isinstance(data, dict) else {}


def collect_image_urls(page) -> list[str]:
    try:
        urls = page.evaluate(
            """
            () => {
              const urls = [];
              const push = (url) => {
                if (!url || url.length < 30) return;
                if (!/(xhscdn|sns-img|sns-webpic|sns-video|xiaohongshu)/i.test(url)) return;
                urls.push(url);
              };

              const root = document.querySelector('.note-detail-mask, .note-container, [class*=noteContainer], [class*=note-detail]') || document.body;
              const imgs = root.querySelectorAll('.swiper-slide img, .carousel img, [class*=slider] img, [class*=carousel] img, img');
              for (const img of imgs) {
                push(img.currentSrc || img.src || img.getAttribute('data-src') || "");
              }

              try {
                const state = window.__INITIAL_STATE__;
                const match = window.location.href.match(/explore\\/([a-zA-Z0-9]+)/);
                const noteId = match ? match[1] : state?.note?.currentNoteId;
                const detail = noteId ? state?.note?.noteDetailMap?.[noteId] : null;
                const note = detail?.note || detail || {};
                const images = note.imageList || note.images || [];
                for (const item of images) {
                  push(item.urlDefault || item.urlPre || item.url || item.src || "");
                }
              } catch (_) {}

              return [...new Set(urls)].slice(0, 20);
            }
            """
        )
    except Exception:
        urls = []
    return [str(url) for url in urls] if isinstance(urls, list) else []


def first_locator_text(page, selectors: list[str]) -> str:
    for selector in selectors:
        try:
            loc = page.locator(selector).first
            if loc.count() and loc.is_visible(timeout=500):
                text = loc.inner_text(timeout=1000).strip()
                if text:
                    return text
        except Exception:
            pass
    return ""


def longest_locator_text(page, selectors: list[str]) -> str:
    best = ""
    for selector in selectors:
        try:
            text = page.locator(selector).first.inner_text(timeout=1000).strip()
            if len(text) > len(best):
                best = text
        except Exception:
            pass
    return best


def get_body_text(page) -> str:
    try:
        return normalize_text(page.locator("body").inner_text(timeout=3000))
    except Exception:
        return ""


def normalize_text(text: str) -> str:
    lines = [re.sub(r"\s+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def is_emoji_image(url: str) -> bool:
    lowered = url.lower()
    if not lowered:
        return False
    keywords = [
        "emoji",
        "sticker",
        "emote",
        "emoticon",
        "expression",
        "spectrum",
        "meme",
        "/e/",
        "/em/",
        "/stk/",
        "/stick/",
        "fe-static",
        "/emoji/",
        "sticker.xhscdn",
    ]
    if any(keyword in lowered for keyword in keywords):
        return True
    for pattern in [r"/w/(\d+)", r"/h/(\d+)", r"imageview2/\d/w/(\d+)", r"!nd_dft_wlteh_webp_(\d+)", r"_(\d+)x(\d+)\."]:
        match = re.search(pattern, lowered)
        if match and int(match.group(1)) <= 300:
            return True
    normal_patterns = ["sns-img", "sns-webpic", "note", "traceid"]
    return "xhscdn" in lowered and not any(pattern in lowered for pattern in normal_patterns)


def filter_live_images(image_urls: list[str]) -> list[str]:
    groups: dict[str, list[str]] = {}
    for url in dict.fromkeys(image_urls):
        groups.setdefault(image_id(url), []).append(url)

    filtered = []
    for urls in groups.values():
        if len(urls) == 1:
            filtered.append(urls[0])
            continue
        static = [url for url in urls if not is_live_url(url)]
        filtered.append(prefer_static_image(static or urls))
    return filtered


def image_id(url: str) -> str:
    base = url.split("?")[0]
    base = re.sub(r"![^/]+$", "", base)
    filename = base.split("/")[-1]
    filename = re.sub(r"\.(jpg|jpeg|png|webp|gif|heic)$", "", filename, flags=re.IGNORECASE)
    filename = re.sub(r"[_-]live\d*$", "", filename)
    match = re.search(r"([a-z0-9]{20,})", filename, re.IGNORECASE)
    return match.group(1).lower() if match else filename.lower()


def is_live_url(url: str) -> bool:
    lowered = url.lower()
    return "live" in lowered or "/live/" in lowered


def prefer_static_image(urls: list[str]) -> str:
    for url in urls:
        lowered = url.lower()
        if ".jpg" in lowered or ".png" in lowered or ".webp" in lowered:
            return url
    return urls[0]


def download_images(urls: list[str], asset_dir: Path, referer: str, cookie_header: str) -> list[Path]:
    paths = []
    for i, url in enumerate(urls, 1):
        path = asset_dir / f"image-{i}{image_suffix(url)}"
        try:
            download_image(url, path, referer, cookie_header)
            if path.exists() and path.stat().st_size > 0:
                paths.append(path)
        except Exception:
            pass
    return paths


def image_suffix(url: str) -> str:
    lowered = url.lower().split("?")[0]
    for suffix in [".jpg", ".jpeg", ".png", ".webp", ".gif"]:
        if lowered.endswith(suffix) or suffix[1:] in lowered:
            return suffix
    return ".jpg"


def download_image(url: str, path: Path, referer: str, cookie_header: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if url.startswith("data:"):
        _, payload = url.split(",", 1)
        path.write_bytes(base64.b64decode(payload))
        return

    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Referer": referer or "https://www.xiaohongshu.com/",
        "Accept": "image/webp,image/apng,image/*,*/*;q=0.8",
    }
    if cookie_header:
        headers["Cookie"] = cookie_header
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as res:
        path.write_bytes(res.read())


def cookie_header(page) -> str:
    try:
        cookies = page.context.cookies()
    except Exception:
        cookies = []
    return "; ".join(f"{cookie['name']}={cookie['value']}" for cookie in cookies if cookie.get("name") and cookie.get("value"))
