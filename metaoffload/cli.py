"""Command line: ``python3 -m metaoffload run --root <MetaGlasses folder>``."""

from __future__ import annotations

import argparse
import fcntl
import os
import signal
import sys
from pathlib import Path

from . import caption as cap
from .layout import Layout
from .pipeline import MediaRootMissing, run
from .state import connect

DEFAULT_STATE = Path(os.environ.get(
    "MGO_STATE", Path.home() / ".local/share/meta-glasses-offload/state.sqlite3"))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="metaoffload", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="verify arrivals and write _status/deletable.txt")
    r.add_argument("--root", default=os.environ.get("MGO_ROOT"),
                   help="NAS MetaGlasses folder (contains media/). Env: MGO_ROOT")
    r.add_argument("--status-dir", default=os.environ.get("MGO_STATUS_DIR"),
                   help="where _status lives if it is a separate read-write mount")
    r.add_argument("--captions-dir", default=os.environ.get("MGO_CAPTIONS_DIR"))
    r.add_argument("--state", type=Path, default=DEFAULT_STATE)
    r.add_argument("--allow-size-only", action="store_true",
                   help="accept an exact byte size when the manifest has no SHA-256")
    r.add_argument("--caption", action="store_true", help="describe verified videos with the VLM")
    r.add_argument("--caption-limit", type=int, default=None)
    r.add_argument("--vlm-endpoint", default=None)
    r.add_argument("--recheck-failed", action="store_true",
                   help="verify failed items again (after a checker fix)")
    r.add_argument("--time-budget", type=float, default=None,
                   help="seconds to spend verifying before writing the lists anyway")
    args = p.parse_args(argv)

    if not args.root:
        p.error("--root or MGO_ROOT is required")
    layout = Layout(Path(args.root), args.status_dir, args.captions_dir)
    args.state.parent.mkdir(parents=True, exist_ok=True)
    lock = open(str(args.state) + ".lock", "w")
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another run is in progress; exiting", file=sys.stderr)
            return 0
        conn = connect(args.state)
        try:
            return _run(conn, layout, args)
        finally:
            conn.close()
    finally:
        lock.close()


def _terminate(signum, frame):
    # Turn SIGTERM (cron timeout, shutdown) into an exception so run() fails closed.
    raise SystemExit(128 + signum)


def _run(conn, layout: Layout, args) -> int:
    signal.signal(signal.SIGTERM, _terminate)
    try:
        stats = run(conn, layout, allow_size_only=args.allow_size_only,
                    caption_config=cap.VLMConfig.from_env(args.vlm_endpoint) if args.caption else None,
                    caption_limit=args.caption_limit, budget_seconds=args.time_budget,
                    recheck_failed=args.recheck_failed)
    except MediaRootMissing as exc:
        print(str(exc), file=sys.stderr)
        return 3
    except Exception:
        # run() has already replaced deletable.txt with an empty list (if it could).
        import traceback
        traceback.print_exc()
        return 1
    rate = (stats.bytes_hashed / stats.hash_seconds / 1e6) if stats.hash_seconds else 0.0
    print(f"seen={stats.seen} verified_new={stats.verified_new} failed_new={stats.failed_new} "
          f"pending={stats.pending} deletable={stats.deletable} missing={stats.missing} "
          f"deletions_recorded={stats.deletions_recorded} captioned={stats.captioned} "
          f"caption_errors={stats.caption_errors} caption_skipped={stats.caption_skipped or '-'} "
          f"hashed_MB={stats.bytes_hashed/1e6:.1f} hash_MBps={rate:.1f} "
          f"decode_s={stats.decode_seconds:.1f} io_errors={stats.io_errors} "
          f"rehashed={stats.rehashed} receipts_waiting={stats.receipts_waiting}")
    if stats.lost_after_delete:
        print("WARNING: deleted on iPhone but NAS copy missing: " + ", ".join(stats.lost_after_delete),
              file=sys.stderr)
        return 1
    if stats.io_errors:
        print(f"WARNING: {stats.io_errors} file(s) could not be read (see _status/report.txt); "
              "they are not listed", file=sys.stderr)
        return 1
    return 0
