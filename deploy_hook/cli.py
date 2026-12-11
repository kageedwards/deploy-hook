"""`deploy-hook check-config`: validate env and apps.yaml without starting the server."""

from __future__ import annotations

import argparse
import sys

from .config import ConfigError, load_settings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="deploy-hook")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check-config", help="validate environment and apps config, then exit")
    parser.parse_args(argv)

    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1
    print(f"OK: {len(settings.apps)} app(s) in {settings.config_path}: {', '.join(sorted(settings.apps))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
