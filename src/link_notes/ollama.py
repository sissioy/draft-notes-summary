from __future__ import annotations

import base64
import json
import logging
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import OllamaConfig


logger = logging.getLogger("link_notes.ollama")


@dataclass(frozen=True)
class NoteDraft:
    title: str
    category: str
    tags: list[str]
    body: str


class OllamaClient:
    def __init__(self, config: OllamaConfig):
        self.config = config

    def generate_text(self, prompt: str) -> str:
        return self._generate(self.config.text_model, prompt)

    def generate_json(self, prompt: str) -> dict[str, Any]:
        text = self._generate(self.config.text_model, prompt, json_output=True)
        data = extract_json(text)
        if data is None:
            raise RuntimeError("ollama returned invalid JSON")
        return data

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        payload = {"model": self.config.embedding_model, "input": texts}
        started = time.monotonic()
        data = self._request("/api/embed", payload)
        logger.info(
            "ollama request completed",
            extra={
                "model": self.config.embedding_model,
                "stage": "embedding",
                "seconds": time.monotonic() - started,
                "load_seconds": float(data.get("load_duration", 0)) / 1_000_000_000,
                "total_seconds": float(data.get("total_duration", 0)) / 1_000_000_000,
            },
        )
        embeddings = data.get("embeddings")
        if not isinstance(embeddings, list) or len(embeddings) != len(texts):
            raise RuntimeError("ollama returned invalid embeddings")
        return [[float(value) for value in item] for item in embeddings]

    def describe_image(self, image_path: Path, prompt: str) -> str:
        image = base64.b64encode(image_path.read_bytes()).decode("ascii")
        return self._generate(self.config.vision_model, prompt, images=[image])

    def unload(self, model: str) -> None:
        self._request(
            "/api/generate",
            {"model": model, "prompt": "", "stream": False, "keep_alive": 0},
        )

    def make_note(self, prompt: str) -> NoteDraft:
        text = self.generate_text(prompt)
        data = extract_json(text)
        if not data:
            return NoteDraft("未命名笔记", "未分类", [], text.strip())
        return NoteDraft(
            title=str(data.get("title") or "未命名笔记"),
            category=str(data.get("category") or "未分类"),
            tags=[str(item) for item in data.get("tags", []) if str(item).strip()],
            body=str(data.get("body") or text).strip(),
        )

    def _generate(
        self,
        model: str,
        prompt: str,
        images: list[str] | None = None,
        json_output: bool = False,
    ) -> str:
        payload: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "stream": False,
            "keep_alive": "2m",
        }
        if images:
            payload["images"] = images
        if json_output:
            payload["format"] = "json"
            payload["options"] = {"temperature": 0.2}
        started = time.monotonic()
        data = self._request("/api/generate", payload)
        logger.info(
            "ollama request completed",
            extra={
                "model": model,
                "stage": "vision" if images else "text",
                "seconds": time.monotonic() - started,
                "load_seconds": float(data.get("load_duration", 0)) / 1_000_000_000,
                "eval_seconds": float(data.get("eval_duration", 0)) / 1_000_000_000,
                "total_seconds": float(data.get("total_duration", 0)) / 1_000_000_000,
            },
        )
        return str(data.get("response", "")).strip()

    def _request(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        req = urllib.request.Request(
            f"{self.config.base_url}{endpoint}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.config.request_timeout) as res:
                data = json.loads(res.read().decode("utf-8"))
        except urllib.error.URLError as exc:
            raise RuntimeError(f"ollama request failed: {exc}") from exc
        if not isinstance(data, dict):
            raise RuntimeError("ollama returned invalid response")
        return data


def extract_json(text: str) -> dict[str, Any] | None:
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = stripped.strip("`")
        if stripped.startswith("json"):
            stripped = stripped[4:].strip()
    try:
        data = json.loads(stripped)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        pass

    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None
