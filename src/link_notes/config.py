from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path


def expand_path(value: str) -> Path:
    return Path(value).expanduser().resolve()


@dataclass(frozen=True)
class PathConfig:
    queue_root: Path
    mweb_root: Path


@dataclass(frozen=True)
class OllamaConfig:
    base_url: str
    text_model: str
    vision_model: str
    embedding_model: str
    request_timeout: int


@dataclass(frozen=True)
class BrowserConfig:
    headless: bool
    profile_dir: Path
    timeout_ms: int
    scroll_steps: int
    screenshot_full_page: bool
    min_visible_text_chars: int


@dataclass(frozen=True)
class TelegramConfig:
    enabled: bool
    bot_token: str
    chat_id: str


@dataclass(frozen=True)
class ProcessingConfig:
    page_screenshot_vision: bool
    max_page_screenshots: int
    max_topics_per_capture: int
    grouping_threshold: float


@dataclass(frozen=True)
class RemoteConfig:
    base_url: str
    worker_token: str
    worker_id: str
    work_root: Path
    poll_interval: int
    categories: list[str]


@dataclass(frozen=True)
class Config:
    paths: PathConfig
    ollama: OllamaConfig
    browser: BrowserConfig
    telegram: TelegramConfig
    processing: ProcessingConfig
    remote: RemoteConfig


def load_config(path: str | None = None) -> Config:
    config_path = Path(path or os.environ.get("LINK_NOTES_CONFIG", "config.toml"))
    raw = {}
    if config_path.exists():
        with config_path.open("rb") as f:
            raw = tomllib.load(f)

    paths = raw.get("paths", {})
    ollama = raw.get("ollama", {})
    browser = raw.get("browser", {})
    telegram = raw.get("telegram", {})
    processing = raw.get("processing", {})
    remote = raw.get("remote", {})

    return Config(
        paths=PathConfig(
            queue_root=expand_path(paths.get("queue_root", "~/Library/Mobile Documents/com~apple~CloudDocs/LinkNotes")),
            mweb_root=expand_path(paths.get("mweb_root", "~/Documents/MWebInbox")),
        ),
        ollama=OllamaConfig(
            base_url=ollama.get("base_url", "http://localhost:11434").rstrip("/"),
            text_model=ollama.get("text_model", "qwen3:8b"),
            vision_model=ollama.get("vision_model", "qwen2.5vl:7b"),
            embedding_model=ollama.get("embedding_model", "bge-m3"),
            request_timeout=int(ollama.get("request_timeout", 300)),
        ),
        browser=BrowserConfig(
            headless=bool(browser.get("headless", False)),
            profile_dir=expand_path(browser.get("profile_dir", "~/.link-notes/browser-profile")),
            timeout_ms=int(browser.get("timeout_ms", 45000)),
            scroll_steps=int(browser.get("scroll_steps", 8)),
            screenshot_full_page=bool(browser.get("screenshot_full_page", True)),
            min_visible_text_chars=int(browser.get("min_visible_text_chars", 80)),
        ),
        telegram=TelegramConfig(
            enabled=bool(telegram.get("enabled", False)),
            bot_token=telegram.get("bot_token", ""),
            chat_id=str(telegram.get("chat_id", "")),
        ),
        processing=ProcessingConfig(
            page_screenshot_vision=bool(processing.get("page_screenshot_vision", True)),
            max_page_screenshots=int(processing.get("max_page_screenshots", 1)),
            max_topics_per_capture=int(processing.get("max_topics_per_capture", 3)),
            grouping_threshold=float(processing.get("grouping_threshold", 0.78)),
        ),
        remote=RemoteConfig(
            base_url=str(remote.get("base_url", "https://notes.example.com")).rstrip("/"),
            worker_token=str(remote.get("worker_token", "")),
            worker_id=str(remote.get("worker_id", "mac-worker")),
            work_root=expand_path(remote.get("work_root", "~/.link-notes/work")),
            poll_interval=int(remote.get("poll_interval", 900)),
            categories=[
                str(item)
                for item in remote.get(
                    "categories",
                    [
                        "新的知识",
                        "新的知识/认识大脑",
                        "游戏策略",
                        "科学上网",
                        "投资理财",
                        "投资理财/招行谷子地",
                        "投资理财/agent分析",
                        "投资理财/基础理论",
                        "创业笔记",
                        "创业笔记/微SaaS",
                        "比赛记录",
                        "比赛记录/金融大模型竞赛｜2025.06",
                        "新的技能",
                        "新的技能/写作",
                        "自动化",
                        "大模型",
                        "生活健康",
                    ],
                )
            ],
        ),
    )
