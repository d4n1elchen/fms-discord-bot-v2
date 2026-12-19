from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from fms_bot.bot import FMSBot


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Persistent Discord Bot (v2) for FindMeStore notifications and subscriptions."
    )
    parser.add_argument(
        "--token_file",
        type=str,
        default="token.txt",
        help="Path to the Discord bot token file (default: token.txt).",
    )
    parser.add_argument(
        "--catalog_db",
        type=str,
        default="../fms-sync/catalog.db",
        help="Path to the read-only catalog.db created by fms-sync.",
    )
    parser.add_argument(
        "--bot_db",
        type=str,
        default="bot.db",
        help="Path to the bot state SQLite database (default: bot.db).",
    )
    parser.add_argument(
        "--guild_id",
        type=int,
        default=None,
        help="Optional test guild ID for instant slash command registration.",
    )
    parser.add_argument(
        "--stale_minutes",
        type=int,
        default=120,
        help="Alert bot owner via DM if catalog.db has no successful sync for this many minutes (default: 120).",
    )
    return parser


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    args = build_parser().parse_args()

    token_path = Path(args.token_file)
    if not token_path.exists():
        print(f"Token file '{token_path}' not found.", file=sys.stderr)
        sys.exit(1)
    token = token_path.read_text(encoding="utf-8").strip()
    if not token:
        print("Token file is empty.", file=sys.stderr)
        sys.exit(1)

    bot = FMSBot(
        catalog_db=args.catalog_db,
        bot_db=args.bot_db,
        test_guild_id=args.guild_id,
        stale_minutes=args.stale_minutes,
    )
    bot.run(token)


if __name__ == "__main__":
    main()
