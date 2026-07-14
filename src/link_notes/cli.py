from __future__ import annotations

import argparse
import logging
import sys

from .config import load_config
from .processor import Processor
from .worker import RemoteWorker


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

    worker = sub.add_parser("worker")
    worker.add_argument("--config", dest="command_config", default=None)
    worker.add_argument("--once", action="store_true")
    worker.add_argument("--watch", action="store_true")
    worker.add_argument("--interval", type=int, default=None)

    args = parser.parse_args(argv)
    config = load_config(args.command_config or args.config)
    processor = Processor(config)

    if args.command == "init-dirs":
        processor.init_dirs()
        print(f"queue: {config.paths.queue_root}")
        print(f"mweb: {config.paths.mweb_root}")
        return 0

    if args.command == "process":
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

    if args.command == "worker":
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
