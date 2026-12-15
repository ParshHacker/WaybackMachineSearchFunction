"""The ``pastsearch`` command.

M0 ships only ``--version`` and ``config`` (print the effective configuration,
so the operator can check paths, rates and the User-Agent before any live
run). M1 adds the commands of brief section 6 (``search-past``,
``ingest-delicious``, ...); each one builds a single ``App``.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

from pastsearch import __version__
from pastsearch.config import CONFIG_ENV, Config, load_config

__all__ = ["config_as_dict", "main"]


def config_as_dict(cfg: Config) -> dict[str, Any]:
    """The configuration as JSON-ready values, with the derived properties added."""
    data: dict[str, Any] = {}
    for key, value in asdict(cfg).items():
        data[key] = value.as_posix() if isinstance(value, Path) else value
    data["db_path"] = cfg.db_path.as_posix()
    data["user_agent"] = cfg.user_agent
    data["contact_is_placeholder"] = cfg.contact_is_placeholder
    return data


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pastsearch",
        description="Ask the past by topic: a discovery layer over the Wayback Machine.",
    )
    parser.add_argument("--version", action="version", version=f"pastsearch {__version__}")
    parser.add_argument(
        "--config",
        metavar="PATH",
        help=f"YAML configuration file (default: the file named by ${CONFIG_ENV}, if any)",
    )
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    commands.add_parser("config", help="print the effective configuration as JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the command line; returns the exit status."""
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help(sys.stderr)
        return 2
    try:
        cfg = load_config(args.config)
    except (OSError, ValueError) as exc:
        print(f"pastsearch: configuration error: {exc}", file=sys.stderr)
        return 2
    if args.command == "config":
        print(json.dumps(config_as_dict(cfg), indent=2, sort_keys=True))
        return 0
    parser.error(f"unknown command {args.command!r}")  # pragma: no cover  (argparse exits)
    return 2  # pragma: no cover


if __name__ == "__main__":
    raise SystemExit(main())
