from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import Callable

from .config import Config


RECEIVER_LABEL = "com.linknotes.feishu"
PROCESSOR_LABEL = "com.linknotes.processor"


class LaunchdManager:
    def __init__(
        self,
        config: Config,
        config_path: Path,
        home: Path | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ):
        self.config = config
        self.config_path = config_path.resolve()
        self.home = home or Path.home()
        self.runner = runner
        self.agent_dir = self.home / "Library" / "LaunchAgents"
        self.domain = f"gui/{os.getuid()}"

    def install(self) -> list[Path]:
        self.agent_dir.mkdir(parents=True, exist_ok=True)
        log_dir = self.config.paths.queue_root / "chatbot" / "feishu" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        receiver = self.agent_dir / f"{RECEIVER_LABEL}.plist"
        processor = self.agent_dir / f"{PROCESSOR_LABEL}.plist"
        self._write_plist(
            receiver,
            RECEIVER_LABEL,
            ["bot", "feishu", "run"],
            log_dir / "receiver.log",
        )
        self._write_plist(
            processor,
            PROCESSOR_LABEL,
            [
                "process",
                "--watch",
                "--interval",
                str(self.config.chatbot.process_interval_seconds),
            ],
            log_dir / "processor.log",
        )
        return [receiver, processor]

    def start(self) -> None:
        for label in [RECEIVER_LABEL, PROCESSOR_LABEL]:
            path = self.agent_dir / f"{label}.plist"
            if not path.is_file():
                raise RuntimeError(f"LaunchAgent 尚未安装: {path}")
            if not self._is_loaded(label):
                self._run(["launchctl", "bootstrap", self.domain, str(path)])
            self._run(["launchctl", "kickstart", "-k", f"{self.domain}/{label}"])

    def stop(self) -> None:
        for label in [RECEIVER_LABEL, PROCESSOR_LABEL]:
            self._run(
                ["launchctl", "bootout", f"{self.domain}/{label}"],
                allow_missing=True,
            )

    def status(self) -> dict[str, bool]:
        result = {}
        for label in [RECEIVER_LABEL, PROCESSOR_LABEL]:
            result[label] = self._is_loaded(label)
        return result

    def uninstall(self) -> list[Path]:
        self.stop()
        removed = []
        for label in [RECEIVER_LABEL, PROCESSOR_LABEL]:
            path = self.agent_dir / f"{label}.plist"
            if path.exists():
                path.unlink()
                removed.append(path)
        return removed

    def _write_plist(
        self,
        path: Path,
        label: str,
        arguments: list[str],
        log_path: Path,
    ) -> None:
        payload = {
            "Label": label,
            "ProgramArguments": [
                sys.executable,
                "-m",
                "link_notes.cli",
                "--config",
                str(self.config_path),
                *arguments,
            ],
            "RunAtLoad": True,
            "KeepAlive": True,
            "ProcessType": "Background",
            "StandardOutPath": str(log_path),
            "StandardErrorPath": str(log_path),
        }
        with path.open("wb") as output:
            plistlib.dump(payload, output, sort_keys=True)

    def _run(
        self,
        command: list[str],
        allow_missing: bool = False,
    ) -> None:
        completed = self.runner(
            command,
            check=False,
            text=True,
            capture_output=True,
        )
        if completed.returncode == 0:
            return
        message = (completed.stderr or completed.stdout or "").strip()
        if allow_missing and (
            "could not find service" in message.lower()
            or "no such process" in message.lower()
        ):
            return
        raise RuntimeError(message or f"命令失败: {' '.join(command)}")

    def _is_loaded(self, label: str) -> bool:
        completed = self.runner(
            ["launchctl", "print", f"{self.domain}/{label}"],
            check=False,
            text=True,
            capture_output=True,
        )
        return completed.returncode == 0
