"""sidus-notify: send a notification to your phone through Sidus. Standard library only.

    sidus-notify "Backup failed" "pbs: job 3 exited 1" --level error --source backups
    echo "long report" | sidus-notify "Fleet updates" - --level update --source fleet

Levels: info, update (routine reports), warn, needs (waiting on you), error. --quiet puts it in the phone's
inbox without a sound. Sidus sends it to the paired phone within a few seconds; nothing is sent if no phone is
paired, but it still shows on Sidus's Phone page.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import db as ndb


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="sidus-notify", description="Send a notification to your phone through Sidus.")
    p.add_argument("title")
    p.add_argument("body", nargs="?", default="", help="text, or - to read it from stdin")
    p.add_argument("--level", default="info", choices=ndb.LEVELS)
    p.add_argument("--source", default=os.environ.get("SIDUS_AGENT") or "sidus")
    p.add_argument("--link")
    p.add_argument("--quiet", action="store_true", help="no sound on the phone")
    a = p.parse_args(argv)
    body = sys.stdin.read() if a.body == "-" else a.body
    data = os.environ.get("SIDUS_DATA_DIR") or str(Path.home() / ".local" / "share" / "sidus")
    try:
        con = ndb.connect(ndb.db_path(data))
        note = ndb.add(con, a.title, body, source=a.source, level=a.level, link=a.link, quiet=a.quiet)
    except (ValueError, OSError) as e:
        print(f"sidus-notify: {e}", file=sys.stderr)
        return 1
    print(note)
    return 0


if __name__ == "__main__":
    sys.exit(main())
