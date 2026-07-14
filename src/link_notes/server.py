from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import re
import time
import uuid
import zipfile
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from .database import Database
from .schedule import due_period
from .server_config import ServerConfig


MODES = {
    "supplement": "知识补充",
    "explain": "解释概念",
    "summary": "总结",
}
URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)


class FailureBody(BaseModel):
    worker_id: str
    lease_id: str
    stage: str
    error: str
    retryable: bool = True


class HeartbeatBody(BaseModel):
    worker_id: str
    lease_id: str
    stage: str


logger = logging.getLogger("link_notes.server")


@asynccontextmanager
async def lifespan(app: FastAPI):
    config = ServerConfig.from_env()
    config.storage_root.mkdir(parents=True, exist_ok=True)
    (config.storage_root / "assets").mkdir(exist_ok=True)
    (config.storage_root / "results").mkdir(exist_ok=True)
    database = Database(config.database_url)
    database.init_schema()
    app.state.config = config
    app.state.database = database
    try:
        await _register_webhook(config)
    except Exception as exc:
        logger.exception("telegram webhook registration failed")
    scheduler = asyncio.create_task(_scheduler_loop(app))
    try:
        yield
    finally:
        scheduler.cancel()
        await asyncio.gather(scheduler, return_exceptions=True)


app = FastAPI(title="Link Notes VPS", version="0.3.0", lifespan=lifespan)


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/readyz")
def readyz(request: Request) -> dict[str, str]:
    try:
        request.app.state.database.readiness()
    except Exception as exc:
        raise HTTPException(status_code=503, detail="database is not ready") from exc
    root = request.app.state.config.storage_root
    if not root.is_dir() or not os.access(root, os.W_OK):
        raise HTTPException(status_code=503, detail="storage is not writable")
    return {"status": "ready"}


@app.post("/telegram/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str = Header(default=""),
) -> dict[str, bool]:
    config: ServerConfig = request.app.state.config
    if not hmac.compare_digest(x_telegram_bot_api_secret_token, config.telegram_webhook_secret):
        raise HTTPException(status_code=403, detail="invalid webhook secret")
    update = await request.json()
    if "callback_query" in update:
        await _handle_callback(request.app, update["callback_query"])
    elif "message" in update:
        await _handle_message(request.app, update["message"])
    return {"ok": True}


@app.get("/api/v1/batches/next")
def next_batch(
    request: Request,
    worker_id: str,
    authorization: str = Header(default=""),
) -> dict[str, Any]:
    _authorize_worker(request, authorization)
    database: Database = request.app.state.database
    batch = database.lease_next_batch(worker_id)
    if not batch:
        return {"batch": None}
    payload = database.batch_payload(str(batch["id"]))
    for capture in payload["captures"]:
        for attachment in capture["attachments"]:
            attachment["download_url"] = f"/api/v1/assets/{attachment['id']}"
            attachment.pop("storage_path", None)
    return payload


@app.get("/api/v1/batches/{batch_id}")
def get_batch(request: Request, batch_id: str, authorization: str = Header(default="")) -> dict[str, Any]:
    _authorize_worker(request, authorization)
    payload = request.app.state.database.batch_payload(batch_id)
    if not payload:
        raise HTTPException(status_code=404, detail="batch not found")
    for capture in payload["captures"]:
        for attachment in capture["attachments"]:
            attachment["download_url"] = f"/api/v1/assets/{attachment['id']}"
            attachment.pop("storage_path", None)
    return payload


@app.get("/api/v1/assets/{attachment_id}")
def get_asset(request: Request, attachment_id: str, authorization: str = Header(default="")):
    _authorize_worker(request, authorization)
    item = request.app.state.database.attachment(attachment_id)
    if not item:
        raise HTTPException(status_code=404, detail="attachment not found")
    path = _storage_path(request.app.state.config, item["storage_path"])
    if not path.is_file():
        raise HTTPException(status_code=404, detail="attachment file missing")
    return FileResponse(path, media_type=item["mime_type"], filename=item["filename"])


@app.post("/api/v1/batches/{batch_id}/result")
async def upload_result(
    request: Request,
    batch_id: str,
    manifest: str = Form(...),
    worker_id: str = Form(...),
    lease_id: str = Form(...),
    bundle_sha256: str = Form(...),
    bundle: UploadFile = File(...),
    authorization: str = Header(default=""),
) -> dict[str, bool]:
    _authorize_worker(request, authorization)
    try:
        manifest_data = json.loads(manifest)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="invalid manifest") from exc
    if manifest_data.get("batch_id") != batch_id:
        raise HTTPException(status_code=400, detail="manifest batch id mismatch")

    if not re.fullmatch(r"[0-9a-f]{64}", bundle_sha256):
        raise HTTPException(status_code=400, detail="invalid bundle sha256")
    try:
        uuid.UUID(lease_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="invalid lease id") from exc

    config: ServerConfig = request.app.state.config
    staging = config.storage_root / "results" / "staging"
    staging.mkdir(exist_ok=True)
    temp = staging / f"{batch_id}-{lease_id}.zip.part"
    digest = hashlib.sha256()
    with temp.open("wb") as output:
        while chunk := await bundle.read(1024 * 1024):
            output.write(chunk)
            digest.update(chunk)
    if digest.hexdigest() != bundle_sha256:
        temp.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="bundle sha256 mismatch")
    try:
        _validate_bundle(temp, batch_id, manifest_data)
    except (ValueError, zipfile.BadZipFile) as exc:
        temp.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    target = config.storage_root / "results" / f"{batch_id}-{bundle_sha256}.zip"
    if target.exists():
        temp.unlink(missing_ok=True)
    else:
        temp.replace(target)
    relative = str(target.relative_to(config.storage_root))
    if not request.app.state.database.complete_batch(
        batch_id,
        worker_id,
        lease_id,
        relative,
        bundle_sha256,
        manifest_data,
    ):
        existing = request.app.state.database.batch_payload(batch_id)
        if (
            existing
            and existing["batch"]["status"] in {"completed", "archived"}
            and existing["batch"].get("result_sha256") == bundle_sha256
        ):
            return {"ok": True}
        target.unlink(missing_ok=True)
        raise HTTPException(status_code=409, detail="batch is not processing")
    try:
        message_id = await _deliver_result(request.app, batch_id, target)
        request.app.state.database.mark_delivered(
            batch_id, message_id, config.result_retention_days
        )
    except Exception:
        logger.exception("result delivery failed", extra={"batch_id": batch_id})
    return {"ok": True}


@app.post("/api/v1/batches/{batch_id}/failure")
async def upload_failure(
    request: Request,
    batch_id: str,
    body: FailureBody,
    authorization: str = Header(default=""),
) -> dict[str, Any]:
    _authorize_worker(request, authorization)
    result = request.app.state.database.fail_batch(
        batch_id,
        body.worker_id,
        body.lease_id,
        body.stage,
        body.error,
        body.retryable,
    )
    if not result:
        raise HTTPException(status_code=404, detail="batch not found")
    if result["status"] == "lease_lost":
        raise HTTPException(status_code=409, detail="batch lease is not owned by worker")
    if result["status"] == "failed":
        await _send_message(request.app, f"Link Notes 批次失败: {batch_id}\n{body.stage}: {body.error[:1000]}")
    return result


@app.post("/api/v1/batches/{batch_id}/heartbeat")
def batch_heartbeat(
    request: Request,
    batch_id: str,
    body: HeartbeatBody,
    authorization: str = Header(default=""),
) -> dict[str, bool]:
    _authorize_worker(request, authorization)
    if not request.app.state.database.renew_lease(
        batch_id, body.worker_id, body.lease_id, body.stage
    ):
        raise HTTPException(status_code=409, detail="batch lease is not owned by worker")
    return {"ok": True}


@app.get("/download/{token}")
def download_result(request: Request, token: str):
    batch_id = _verify_download_token(request.app.state.config, token)
    payload = request.app.state.database.batch_payload(batch_id)
    if not payload or not payload["batch"].get("result_path"):
        raise HTTPException(status_code=404, detail="result not found")
    path = _storage_path(request.app.state.config, payload["batch"]["result_path"])
    if not path.is_file():
        raise HTTPException(status_code=404, detail="result file missing")
    return FileResponse(path, media_type="application/zip", filename=path.name)


async def _handle_message(app: FastAPI, message: dict[str, Any]) -> None:
    config: ServerConfig = app.state.config
    chat_id = str(message.get("chat", {}).get("id", ""))
    if chat_id != config.telegram_chat_id:
        return
    text = str(message.get("text") or message.get("caption") or "").strip()
    if text.startswith("/"):
        await _handle_command(app, text)
        return

    file_info = _telegram_attachment(message)
    urls = URL_RE.findall(text)
    url = urls[0].rstrip(".,;)") if urls else ""
    clean_text = text.replace(url, "").strip() if url else text
    source_type = _source_type(
        bool(clean_text),
        bool(url),
        bool(file_info),
        bool(file_info and file_info["mime_type"].startswith("image/")),
    )
    if not clean_text and not url and not file_info:
        await _send_message(app, "请发送文字、图片、文件或链接。")
        return
    created_at = datetime.fromtimestamp(int(message.get("date", time.time())), UTC)
    capture_id, created = app.state.database.save_capture(
        chat_id=chat_id,
        message_id=int(message["message_id"]),
        media_group_id=str(message["media_group_id"]) if message.get("media_group_id") else None,
        source_type=source_type,
        text=clean_text,
        url=url,
        created_at=created_at,
        purge_after=created_at + timedelta(days=config.raw_retention_days),
    )
    if file_info and not app.state.database.has_attachment(capture_id, file_info["file_id"]):
        saved = await _download_telegram_file(app, capture_id, file_info)
        app.state.database.add_attachment(capture_id=capture_id, **saved)
    app.state.database.mark_capture_ready(capture_id, 10 if message.get("media_group_id") else 0)
    if created:
        await _send_mode_prompt(app, capture_id)


async def _handle_command(app: FastAPI, text: str) -> None:
    command, _, arg = text.partition(" ")
    command = command.split("@", 1)[0]
    if command == "/status":
        summary = app.state.database.status_summary()
        counts = summary["captures"]
        frequency = app.state.database.get_setting("frequency", "weekly")
        detail = "\n".join(f"- {key}: {value}" for key, value in sorted(counts.items())) or "- 暂无任务"
        lines = [f"处理频率: {frequency}", detail]
        if summary["current"]:
            current = summary["current"]
            lines.append(
                f"当前批次: {current['id']} / {current.get('processing_stage') or 'processing'}"
            )
            lines.append(f"最后心跳: {current.get('last_heartbeat_at') or '-'}")
        if summary["latest"]:
            latest = summary["latest"]
            lines.append(f"最近完成: {latest['id']} / {latest['status']}")
            lines.append(f"结果过期: {latest.get('delete_after') or '-'}")
        await _send_message(app, "\n".join(lines))
        return
    if command == "/frequency":
        value = arg.strip().lower()
        if value in {"weekly", "monthly"}:
            app.state.database.set_setting("frequency", value)
            await _send_message(app, f"处理频率已改为: {value}")
        else:
            keyboard = {"inline_keyboard": [[
                {"text": "每周", "callback_data": "frequency:weekly"},
                {"text": "每月", "callback_data": "frequency:monthly"},
            ]]}
            await _send_message(app, "请选择处理频率：", reply_markup=keyboard)
        return
    if command == "/run_now":
        batch_id = app.state.database.create_manual_batch(datetime.now(UTC))
        await _send_message(app, f"已创建批次: {batch_id}" if batch_id else "当前没有待处理内容。")
        return
    await _send_message(app, "可用命令: /status /frequency /run_now")


async def _handle_callback(app: FastAPI, query: dict[str, Any]) -> None:
    config: ServerConfig = app.state.config
    chat_id = str(query.get("message", {}).get("chat", {}).get("id", ""))
    if chat_id != config.telegram_chat_id:
        return
    data = str(query.get("data", ""))
    answer = "操作失败"
    if data.startswith("mode:"):
        _, capture_id, mode = data.split(":", 2)
        if mode in MODES and app.state.database.set_capture_mode(capture_id, mode):
            answer = f"已选择: {MODES[mode]}"
    elif data.startswith("frequency:"):
        _, frequency = data.split(":", 1)
        if frequency in {"weekly", "monthly"}:
            app.state.database.set_setting("frequency", frequency)
            answer = f"频率已改为: {frequency}"
    elif data.startswith("imported:"):
        _, batch_id = data.split(":", 1)
        if app.state.database.mark_imported(batch_id):
            answer = f"批次已归档: {batch_id}"
    await _telegram_call(app, "answerCallbackQuery", {"callback_query_id": query["id"], "text": answer})


async def _download_telegram_file(app: FastAPI, capture_id: str, item: dict[str, str]) -> dict[str, Any]:
    response = await _telegram_call(app, "getFile", {"file_id": item["file_id"]})
    remote_path = response["result"]["file_path"]
    config: ServerConfig = app.state.config
    suffix = Path(item["filename"]).suffix or Path(remote_path).suffix
    filename = f"{uuid.uuid4().hex}{suffix}"
    relative = Path("assets") / capture_id / filename
    target = config.storage_root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    url = f"https://api.telegram.org/file/bot{config.telegram_bot_token}/{remote_path}"
    digest = hashlib.sha256()
    size = 0
    async with httpx.AsyncClient(timeout=120) as client:
        async with client.stream("GET", url) as download:
            download.raise_for_status()
            with target.open("wb") as output:
                async for chunk in download.aiter_bytes():
                    output.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
    return {
        "telegram_file_id": item["file_id"],
        "filename": item["filename"],
        "mime_type": item["mime_type"],
        "storage_path": str(relative),
        "size_bytes": size,
        "sha256": digest.hexdigest(),
    }


async def _scheduler_loop(app: FastAPI) -> None:
    while True:
        try:
            frequency = app.state.database.get_setting("frequency", "weekly")
            period = due_period(datetime.now(UTC), frequency, app.state.config.timezone)
            if period and app.state.database.create_batch(period):
                await _send_message(app, f"已创建自动处理批次: {period.id}")
            await _retry_mode_prompts(app)
            await _retry_deliveries(app)
            await _cleanup(app)
        except Exception:
            logger.exception("scheduler error")
        await asyncio.sleep(60)


async def _cleanup(app: FastAPI) -> None:
    raw, results = app.state.database.purge_expired(datetime.now(UTC))
    for relative in raw + results:
        path = _storage_path(app.state.config, relative)
        path.unlink(missing_ok=True)
        if path.parent.name != "assets":
            try:
                path.parent.rmdir()
            except OSError:
                pass
    results_root = app.state.config.storage_root / "results"
    referenced = app.state.database.referenced_result_paths()
    cutoff = time.time() - 3600
    for path in results_root.glob("*.zip"):
        relative = str(path.relative_to(app.state.config.storage_root))
        if relative not in referenced and path.stat().st_mtime < cutoff:
            path.unlink(missing_ok=True)
    staging = results_root / "staging"
    if staging.is_dir():
        for path in staging.glob("*.part"):
            if path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)


async def _retry_mode_prompts(app: FastAPI) -> None:
    for capture_id in app.state.database.unprompted_captures():
        try:
            await _send_mode_prompt(app, capture_id)
        except Exception:
            logger.exception("mode prompt retry failed", extra={"capture_id": capture_id})


async def _send_mode_prompt(app: FastAPI, capture_id: str) -> None:
    keyboard = {
        "inline_keyboard": [[
            {"text": label, "callback_data": f"mode:{capture_id}:{mode}"}
            for mode, label in MODES.items()
        ]]
    }
    await _send_message(app, "请选择处理方式：", reply_markup=keyboard)
    app.state.database.mark_mode_prompted(capture_id)


async def _retry_deliveries(app: FastAPI) -> None:
    for item in app.state.database.undelivered_results():
        path = _storage_path(app.state.config, str(item["result_path"]))
        if not path.is_file():
            continue
        try:
            message_id = await _deliver_result(app, str(item["id"]), path)
            app.state.database.mark_delivered(
                str(item["id"]), message_id, app.state.config.result_retention_days
            )
        except Exception:
            logger.exception("result redelivery failed", extra={"batch_id": str(item["id"])})


async def _deliver_result(app: FastAPI, batch_id: str, path: Path) -> int:
    config: ServerConfig = app.state.config
    keyboard = {"inline_keyboard": [[{"text": "已导入 MWeb", "callback_data": f"imported:{batch_id}"}]]}
    if path.stat().st_size <= config.direct_file_max_mb * 1024 * 1024:
        url = f"https://api.telegram.org/bot{config.telegram_bot_token}/sendDocument"
        data = {
            "chat_id": config.telegram_chat_id,
            "caption": f"Link Notes 批次完成: {batch_id}",
            "reply_markup": json.dumps(keyboard, ensure_ascii=False),
        }
        with path.open("rb") as source:
            async with httpx.AsyncClient(timeout=300) as client:
                response = await client.post(url, data=data, files={"document": (path.name, source, "application/zip")})
                response.raise_for_status()
                data = response.json()
        return int(data["result"]["message_id"])
    token = _download_token(config, batch_id, int(time.time()) + 86400)
    return await _send_message(
        app,
        f"Link Notes 批次完成: {batch_id}\n下载链接 24 小时有效:\n{config.public_base_url}/download/{token}",
        reply_markup=keyboard,
    )


async def _send_message(app: FastAPI, text: str, reply_markup: dict[str, Any] | None = None) -> int:
    payload: dict[str, Any] = {
        "chat_id": app.state.config.telegram_chat_id,
        "text": text[:3900],
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    data = await _telegram_call(app, "sendMessage", payload)
    return int(data["result"]["message_id"])


async def _telegram_call(app: FastAPI, method: str, payload: dict[str, Any]) -> dict[str, Any]:
    url = f"https://api.telegram.org/bot{app.state.config.telegram_bot_token}/{method}"
    async with httpx.AsyncClient(timeout=60) as client:
        response = await client.post(url, json=payload)
        response.raise_for_status()
        data = response.json()
    if not data.get("ok"):
        raise RuntimeError(f"telegram {method} failed: {data}")
    return data


async def _register_webhook(config: ServerConfig) -> None:
    url = f"https://api.telegram.org/bot{config.telegram_bot_token}/setWebhook"
    payload = {
        "url": f"{config.public_base_url}/telegram/webhook",
        "secret_token": config.telegram_webhook_secret,
        "allowed_updates": ["message", "callback_query"],
    }
    async with httpx.AsyncClient(timeout=60) as client:
        response = await client.post(url, json=payload)
        response.raise_for_status()


def _telegram_attachment(message: dict[str, Any]) -> dict[str, str] | None:
    photos = message.get("photo") or []
    if photos:
        photo = photos[-1]
        return {
            "file_id": str(photo["file_id"]),
            "filename": f"photo-{message['message_id']}.jpg",
            "mime_type": "image/jpeg",
        }
    document = message.get("document")
    if document:
        filename = str(document.get("file_name") or f"document-{message['message_id']}")
        return {
            "file_id": str(document["file_id"]),
            "filename": filename,
            "mime_type": str(document.get("mime_type") or mimetypes.guess_type(filename)[0] or "application/octet-stream"),
        }
    return None


def _source_type(has_text: bool, has_url: bool, has_file: bool, file_is_image: bool) -> str:
    count = int(has_text) + int(has_url) + int(has_file)
    if count > 1:
        return "mixed"
    if has_file:
        return "image" if file_is_image else "file"
    if has_url:
        return "url"
    return "text"


def _authorize_worker(request: Request, authorization: str) -> None:
    expected = f"Bearer {request.app.state.config.worker_token}"
    if not hmac.compare_digest(authorization, expected):
        raise HTTPException(status_code=401, detail="invalid worker token")


def _storage_path(config: ServerConfig, relative: str) -> Path:
    path = (config.storage_root / relative).resolve()
    if path != config.storage_root and config.storage_root not in path.parents:
        raise HTTPException(status_code=400, detail="invalid storage path")
    return path


def _download_token(config: ServerConfig, batch_id: str, expires: int) -> str:
    payload = f"{batch_id}|{expires}".encode()
    signature = hmac.new(config.download_secret.encode(), payload, hashlib.sha256).hexdigest().encode()
    return base64.urlsafe_b64encode(payload + b"|" + signature).decode().rstrip("=")


def _verify_download_token(config: ServerConfig, token: str) -> str:
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        payload, signature = raw.rsplit(b"|", 1)
        batch_id, expires_text = payload.decode().rsplit("|", 1)
        expected = hmac.new(config.download_secret.encode(), payload, hashlib.sha256).hexdigest().encode()
        if not hmac.compare_digest(signature, expected) or int(expires_text) < time.time():
            raise ValueError
        return batch_id
    except (ValueError, UnicodeDecodeError, base64.binascii.Error) as exc:
        raise HTTPException(status_code=403, detail="invalid or expired download token") from exc


def _validate_bundle(path: Path, batch_id: str, manifest: dict[str, Any]) -> None:
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        for name in names:
            item = Path(name)
            if item.is_absolute() or ".." in item.parts:
                raise ValueError("bundle contains unsafe path")
        expected = f"{batch_id}/manifest.json"
        if expected not in names:
            raise ValueError("bundle manifest is missing")
        try:
            embedded = json.loads(archive.read(expected).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("bundle manifest is invalid") from exc
        if embedded != manifest:
            raise ValueError("bundle manifest does not match upload manifest")
