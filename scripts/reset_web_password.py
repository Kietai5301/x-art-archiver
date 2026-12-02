"""Generate a password or reset web login for a deduplicated local bot request.

Stdout contains a credential. Capture it privately; never send it to a log file.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from x_art_archiver.passwords import generate_password


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--length", type=int, default=32)
    parser.add_argument("--generate-only", action="store_true", help="Generate without changing web login")
    parser.add_argument("--request-id", help="Unique command ID; a repeated ID never resets twice")
    args = parser.parse_args(argv)
    if not args.generate_only and not args.request_id:
        parser.error("--request-id is required when resetting web login")
    try:
        if args.generate_only:
            result = {"status": "generated", "password": generate_password(args.length)}
        else:
            from dotenv import load_dotenv
            from x_art_archiver.config import AppConfig
            from x_art_archiver.web_auth import WebAuthStore, auth_db_path

            # The QQ child inherits the bot's environment; use the archiver's own config.
            load_dotenv(Path.cwd() / ".env", override=True)
            config = AppConfig.from_env()
            if not config.web_auth_enabled:
                raise RuntimeError("Web authentication is disabled")
            password = WebAuthStore(auth_db_path(config)).reset_password_once(args.request_id, args.length)
            result = {"status": "reset", "password": password} if password else {"status": "duplicate"}
        print(json.dumps(result, ensure_ascii=True))
        return 0
    except Exception as exc:
        print(f"Password operation failed: {type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
