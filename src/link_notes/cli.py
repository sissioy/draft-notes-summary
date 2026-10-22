from __future__ import annotations

import argparse
import asyncio
import logging
import stat
import sys
from pathlib import Path

from .config import load_config
from .queue import QueueStore
from .wechat import WechatImporter


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    parser = argparse.ArgumentParser(prog="link-notes")
    parser.add_argument("--config", default=None)
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init-dirs")
    init.add_argument("--config", dest="command_config", default=None)

    process = sub.add_parser("process")
    process.add_argument("--config", dest="command_config", default=None)
    process.add_argument("--once", action="store_true")
    process.add_argument("--watch", action="store_true")
    process.add_argument("--interval", type=int, default=300)

    ingest_wechat = sub.add_parser("ingest-wechat")
    ingest_wechat.add_argument("--config", dest="command_config", default=None)
    ingest_wechat.add_argument("--manifest", required=True)

    bot = sub.add_parser("bot")
    bot_sub = bot.add_subparsers(dest="bot_command", required=True)
    feishu = bot_sub.add_parser("feishu")
    feishu_sub = feishu.add_subparsers(dest="feishu_command", required=True)
    feishu_sub.add_parser("bind")
    feishu_sub.add_parser("run")
    service = bot_sub.add_parser("service")
    service_sub = service.add_subparsers(dest="service_command", required=True)
    for action in ["install", "start", "stop", "status", "uninstall"]:
        service_sub.add_parser(action)

    worker = sub.add_parser("worker")
    worker.add_argument("--config", dest="command_config", default=None)
    worker.add_argument("--once", action="store_true")
    worker.add_argument("--watch", action="store_true")
    worker.add_argument("--interval", type=int, default=None)

    args = parser.parse_args(argv)
    command_config = getattr(args, "command_config", None)
    config = load_config(command_config or args.config)

    if args.command == "init-dirs":
        from .processor import Processor

        processor = Processor(config)
        processor.init_dirs()
        print(f"queue: {config.paths.queue_root}")
        print(f"mweb: {config.paths.mweb_root}")
        return 0

    if args.command == "process":
        from .processor import Processor

        processor = Processor(config)
        if args.watch:
            processor.process_forever(args.interval)
            return 0
        result = processor.process_once()
        print(f"processed={result.processed} failed={result.failed}")
        for note in result.notes:
            print(note.path)
        for error in result.errors:
            print(error, file=sys.stderr)
        return 1 if result.failed else 0

    if args.command == "ingest-wechat":
        queue = QueueStore(
            config.paths.queue_root,
            config.paths.mweb_root,
            config.mweb.categories,
        )
        result = WechatImporter(queue).import_manifest(
            Path(args.manifest).expanduser().resolve()
        )
        print(
            f"run={result.run_id} imported={result.imported} "
            f"duplicates={result.duplicates} failed={result.failed}"
        )
        print(result.report_path)
        return 1 if result.failed else 0

    if args.command == "bot":
        if args.bot_command == "feishu":
            if not config.chatbot.feishu.enabled:
                print("config.toml 中 [chatbot.feishu].enabled 必须设为 true", file=sys.stderr)
                return 2
            from .feishu import FeishuBot

            asyncio.run(
                FeishuBot(
                    config,
                    bind_only=args.feishu_command == "bind",
                ).run()
            )
            return 0
        if args.bot_command == "service":
            from .launchd import LaunchdManager

            config_path = Path(
                command_config
                or args.config
                or "config.toml"
            ).expanduser().resolve()
            if args.service_command in {"install", "start"}:
                if not config_path.is_file():
                    print(f"配置文件不存在: {config_path}", file=sys.stderr)
                    return 2
                if not config.chatbot.feishu.enabled:
                    print(
                        "config.toml 中 [chatbot.feishu].enabled 必须设为 true",
                        file=sys.stderr,
                    )
                    return 2
                if config.models.text_provider == "deepseek":
                    key_file = config.deepseek.credentials_file
                    if not key_file.is_file():
                        print(
                            "launchd 使用 DeepSeek 时需要本地凭证文件: "
                            f"{key_file}",
                            file=sys.stderr,
                        )
                        return 2
                    if stat.S_IMODE(key_file.stat().st_mode) != 0o600:
                        print(
                            f"DeepSeek 凭证文件权限必须为 0600: {key_file}",
                            file=sys.stderr,
                        )
                        return 2
                    prefix = f"{config.deepseek.api_key_env}="
                    if not any(
                        line.strip().startswith(prefix)
                        and line.strip()[len(prefix):].strip().strip("\"'")
                        for line in key_file.read_text(
                            encoding="utf-8"
                        ).splitlines()
                    ):
                        print(
                            "DeepSeek 凭证文件缺少 "
                            f"{config.deepseek.api_key_env}",
                            file=sys.stderr,
                        )
                        return 2
            manager = LaunchdManager(config, config_path)
            if args.service_command == "install":
                for path in manager.install():
                    print(path)
            elif args.service_command == "start":
                manager.start()
                print("feishu=running processor=running")
            elif args.service_command == "stop":
                manager.stop()
                print("feishu=stopped processor=stopped")
            elif args.service_command == "status":
                for label, running in manager.status().items():
                    print(f"{label}={'running' if running else 'stopped'}")
            elif args.service_command == "uninstall":
                for path in manager.uninstall():
                    print(path)
            return 0

    if args.command == "worker":
        from .worker import RemoteWorker

        remote_worker = RemoteWorker(config)
        if args.watch:
            remote_worker.process_forever(args.interval)
            return 0
        result = remote_worker.process_once()
        if result.batch_id:
            print(f"batch={result.batch_id} notes={result.notes} manual={result.manual}")
        else:
            print("no pending batch")
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
