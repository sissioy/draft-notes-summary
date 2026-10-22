from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .constants import CATEGORIES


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
class ModelsConfig:
    text_provider: str
    fallback_text_provider: str
    local_max_seconds: int


@dataclass(frozen=True)
class LMStudioConfig:
    base_url: str
    text_model: str
    vision_model: str
    embedding_model: str
    request_timeout: int


@dataclass(frozen=True)
class DeepSeekConfig:
    base_url: str
    model: str
    api_key_env: str
    credentials_file: Path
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
class MWebConfig:
    categories: list[str]


@dataclass(frozen=True)
class FeishuConfig:
    enabled: bool
    app_id_env: str
    app_secret_env: str
    credentials_file: Path


@dataclass(frozen=True)
class ChatbotConfig:
    max_bundle_messages: int
    max_attachment_bytes: int
    process_on_complete: bool
    process_interval_seconds: int
    feishu: FeishuConfig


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
    models: ModelsConfig
    lm_studio: LMStudioConfig
    deepseek: DeepSeekConfig
    browser: BrowserConfig
    telegram: TelegramConfig
    processing: ProcessingConfig
    mweb: MWebConfig
    chatbot: ChatbotConfig
    remote: RemoteConfig


def load_config(path: str | None = None) -> Config:
    config_path = Path(path or os.environ.get("LINK_NOTES_CONFIG", "config.toml"))
    raw = {}
    if config_path.exists():
        with config_path.open("rb") as f:
            raw = tomllib.load(f)

    paths = raw.get("paths", {})
    ollama = raw.get("ollama", {})
    models = raw.get("models", {})
    lm_studio = raw.get("lm_studio", {})
    deepseek = raw.get("deepseek", {})
    browser = raw.get("browser", {})
    telegram = raw.get("telegram", {})
    processing = raw.get("processing", {})
    mweb = raw.get("mweb", {})
    chatbot = raw.get("chatbot", {})
    feishu = chatbot.get("feishu", {})
    remote = raw.get("remote", {})

    remote_categories = [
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
    ]
    mweb_categories = [str(item) for item in mweb.get("categories", remote.get("categories", CATEGORIES))]
    if "未分类" not in mweb_categories:
        mweb_categories.append("未分类")
    max_bundle_messages = int(chatbot.get("max_bundle_messages", 100))
    if not 1 <= max_bundle_messages <= 100:
        raise ValueError("chatbot.max_bundle_messages must be between 1 and 100")
    max_attachment_bytes = int(
        chatbot.get("max_attachment_bytes", 20 * 1024 * 1024)
    )
    if max_attachment_bytes < 1:
        raise ValueError("chatbot.max_attachment_bytes must be positive")
    process_interval_seconds = int(chatbot.get("process_interval_seconds", 5))
    if process_interval_seconds < 1:
        raise ValueError("chatbot.process_interval_seconds must be positive")
    text_provider = str(models.get("text_provider", "lm_studio"))
    fallback_text_provider = str(
        models.get("fallback_text_provider", "deepseek")
    )
    if text_provider not in {"lm_studio", "deepseek"}:
        raise ValueError("models.text_provider must be lm_studio or deepseek")
    if fallback_text_provider not in {"", "deepseek"}:
        raise ValueError(
            "models.fallback_text_provider must be empty or deepseek"
        )
    local_max_seconds = int(models.get("local_max_seconds", 180))
    if local_max_seconds < 1:
        raise ValueError("models.local_max_seconds must be positive")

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
        models=ModelsConfig(
            text_provider=text_provider,
            fallback_text_provider=fallback_text_provider,
            local_max_seconds=local_max_seconds,
        ),
        lm_studio=LMStudioConfig(
            base_url=str(
                lm_studio.get("base_url", "http://127.0.0.1:1234/v1")
            ).rstrip("/"),
            text_model=str(
                lm_studio.get(
                    "text_model",
                    "qwen3.6-27b-claude-opus-reasoning-distill-v2-abliterated-optiq-3.7bpw-mlx",
                )
            ),
            vision_model=str(
                lm_studio.get(
                    "vision_model",
                    "qwen/qwen3-vl-8b",
                )
            ),
            embedding_model=str(
                lm_studio.get("embedding_model", "text-embedding-bge-m3")
            ),
            request_timeout=int(lm_studio.get("request_timeout", 300)),
        ),
        deepseek=DeepSeekConfig(
            base_url=str(
                deepseek.get("base_url", "https://api.deepseek.com")
            ).rstrip("/"),
            model=str(deepseek.get("model", "deepseek-v4-flash")),
            api_key_env=str(
                deepseek.get("api_key_env", "DEEPSEEK_API_KEY")
            ),
            credentials_file=expand_path(
                deepseek.get(
                    "credentials_file",
                    "~/.config/link-notes/deepseek.env",
                )
            ),
            request_timeout=int(deepseek.get("request_timeout", 300)),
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
        mweb=MWebConfig(
            categories=mweb_categories,
        ),
        chatbot=ChatbotConfig(
            max_bundle_messages=max_bundle_messages,
            max_attachment_bytes=max_attachment_bytes,
            process_on_complete=bool(chatbot.get("process_on_complete", True)),
            process_interval_seconds=process_interval_seconds,
            feishu=FeishuConfig(
                enabled=bool(feishu.get("enabled", False)),
                app_id_env=str(feishu.get("app_id_env", "FEISHU_APP_ID")),
                app_secret_env=str(
                    feishu.get("app_secret_env", "FEISHU_APP_SECRET")
                ),
                credentials_file=expand_path(
                    feishu.get(
                        "credentials_file",
                        "~/.config/link-notes/feishu.env",
                    )
                ),
            ),
        ),
        remote=RemoteConfig(
            base_url=str(remote.get("base_url", "https://notes.example.com")).rstrip("/"),
            worker_token=str(remote.get("worker_token", "")),
            worker_id=str(remote.get("worker_id", "mac-worker")),
            work_root=expand_path(remote.get("work_root", "~/.link-notes/work")),
            poll_interval=int(remote.get("poll_interval", 900)),
            categories=remote_categories,
        ),
    )
