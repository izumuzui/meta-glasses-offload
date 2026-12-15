"""One run: read delete receipts, verify new arrivals, re-check old ones, write lists.

Safety invariants (acceptance v1):
- Nothing under media/ is ever written, moved or deleted.
- A key reaches deletable.txt only when its SHA-256 matched the iPhone's
  manifest (or an exact byte size with --allow-size-only), the file decoded,
  and the NAS copy still has the size and mtime recorded at verification.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from . import caption as cap
from .checks import DecodeResult, decode_check, sha256_file
from .layout import MANIFEST_SUFFIX, Layout, media_kind, valid_key
from .manifest import read_manifest

Decoder = Callable[[Path, str], DecodeResult]

RECEIPT_SETTLE_SECONDS = 60     # a receipt younger than this may still be being written
REHASH_AFTER_HOURS = 24         # listed keys are re-hashed at least this often


class MediaRootMissing(RuntimeError):
    """media/ is not visible: the NAS is not mounted. Nothing is written."""


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


LIST_VALID_MINUTES = 120        # the iPhone refuses a list older than this
LIST_CLOCK_SKEW_MINUTES = 15    # ...or one dated this far in the future


def validity_line(at: datetime | None = None) -> str:
    """Fixed-width local yyyyMMddHHmm bounds. The iPhone formats its own clock the same
    way and compares numbers, so it never has to parse a date (Shortcuts is fragile there)."""
    at = at or datetime.now().astimezone()
    start = at - timedelta(minutes=LIST_CLOCK_SKEW_MINUTES)
    until = at + timedelta(minutes=LIST_VALID_MINUTES)
    return f"# valid_from={start:%Y%m%d%H%M} valid_until={until:%Y%m%d%H%M}"


@dataclass
class RunStats:
    seen: int = 0
    verified_new: int = 0
    failed_new: int = 0
    pending: int = 0
    deletable: int = 0
    missing: int = 0
    lost_after_delete: list[str] = field(default_factory=list)
    receipts: int = 0
    receipts_waiting: int = 0
    io_errors: int = 0
    deferred: int = 0
    rehashed: int = 0
    deletions_recorded: int = 0
    unknown_deletions: int = 0
    captioned: int = 0
    caption_errors: int = 0
    caption_skipped: str | None = None
    bytes_hashed: int = 0
    summary: "Summary | None" = None
    hash_seconds: float = 0.0
    decode_seconds: float = 0.0


def _stat(path: Path):
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return st.st_size, st.st_mtime


def _set(conn: sqlite3.Connection, key: str, **cols) -> None:
    names = ", ".join(f"{k} = ?" for k in cols)
    conn.execute(f"UPDATE items SET {names} WHERE key = ?", (*cols.values(), key))


def ingest_receipts(conn: sqlite3.Connection, layout: Layout, stats: RunStats,
                    settle_seconds: float = RECEIPT_SETTLE_SECONDS) -> None:
    if not layout.deleted.is_dir():
        return
    for receipt in sorted(layout.deleted.glob("*.txt")):
        if receipt.name.startswith("."):
            continue
        if time.time() - receipt.stat().st_mtime < settle_seconds:
            stats.receipts_waiting += 1
            continue
        if conn.execute("SELECT 1 FROM receipts WHERE name = ?", (receipt.name,)).fetchone():
            continue
        known = unknown = 0
        for line in receipt.read_text(encoding="utf-8", errors="replace").splitlines():
            key = line.strip().strip("|").strip()
            if not key or key.startswith("#"):
                continue
            row = conn.execute("SELECT status, deleted_reported_at FROM items WHERE key = ?",
                               (key,)).fetchone()
            if row is None:
                unknown += 1
                conn.execute("INSERT OR IGNORE INTO unknown_deletions VALUES (?, ?)",
                             (key, receipt.name))
                continue
            known += 1
            if row["deleted_reported_at"] is None:
                _set(conn, key, deleted_reported_at=now(), deleted_receipt=receipt.name)
                stats.deletions_recorded += 1
        conn.execute("INSERT INTO receipts VALUES (?, ?, ?, ?)",
                     (receipt.name, now(), known, unknown))
        stats.receipts += 1
        stats.unknown_deletions += unknown
    conn.commit()


def _verify(conn, layout: Layout, key: str, kind: str, st, manifest_mtime: float,
            allow_size_only: bool, decoder: Decoder, stats: RunStats) -> None:
    size, mtime = st
    manifest = read_manifest(layout.manifest_path(key))
    base = dict(kind=kind, size=size, mtime=mtime, manifest_mtime=manifest_mtime,
                verified_at=None, method=None, sha256=None)

    if manifest.size is not None and manifest.size != size:
        _set(conn, key, status="failed", reason=f"size_mismatch nas={size} phone={manifest.size}",
             **base)
        stats.failed_new += 1
        return

    method = None
    digest = None
    hash_seconds = None
    if manifest.sha256:
        t0 = time.monotonic()
        digest = sha256_file(layout.media_path(key))
        hash_seconds = time.monotonic() - t0
        stats.bytes_hashed += size
        stats.hash_seconds += hash_seconds
        if digest != manifest.sha256:
            _set(conn, key, status="failed", reason="sha256_mismatch",
                 hash_seconds=hash_seconds, **{**base, "sha256": digest})
            stats.failed_new += 1
            return
        method = "sha256"
    elif allow_size_only and manifest.size is not None:
        method = "size_only"
    else:
        _set(conn, key, status="pending", reason="unverifiable: " + ",".join(manifest.problems),
             **base)
        stats.pending += 1
        return

    t0 = time.monotonic()
    result = decoder(layout.media_path(key), kind)
    decode_seconds = time.monotonic() - t0
    stats.decode_seconds += decode_seconds
    if not result.ok:
        # Same bytes as the phone has: sending again cannot fix it. Flag the phone copy.
        reason = ("phone_copy_broken: " if method == "sha256" else "") + (result.reason or "")
        _set(conn, key, status="failed", reason=reason, hash_seconds=hash_seconds,
             decode_seconds=decode_seconds, **{**base, "sha256": digest})
        stats.failed_new += 1
        return

    # The file must not have changed while we were reading it.
    if _stat(layout.media_path(key)) != st:
        _set(conn, key, status="pending", reason="changed_during_check", **base)
        stats.pending += 1
        return

    _set(conn, key, status="verified", reason=None, hash_seconds=hash_seconds,
         decode_seconds=decode_seconds, duration=result.duration,
         **{**base, "sha256": digest, "method": method, "verified_at": now()})
    stats.verified_new += 1


def _stale(verified_at: str | None, hours: float) -> bool:
    if not verified_at:
        return True
    age = datetime.now().astimezone() - datetime.fromisoformat(verified_at)
    return age.total_seconds() >= hours * 3600


def scan(conn: sqlite3.Connection, layout: Layout, stats: RunStats, *,
         allow_size_only: bool = False, decoder: Decoder = decode_check,
         rehash_after_hours: float = REHASH_AFTER_HOURS,
         budget_seconds: float | None = None, recheck_failed: bool = False) -> None:
    keys: set[str] = set()
    if layout.media.is_dir():
        for p in layout.media.iterdir():
            name = p.name
            if name.startswith(".") or not p.is_file():
                continue
            key = name[: -len(MANIFEST_SUFFIX)] if name.endswith(MANIFEST_SUFFIX) else name
            if valid_key(key) and media_kind(key):
                keys.add(key)
    keys.update(r["key"] for r in conn.execute("SELECT key FROM items"))

    started = time.monotonic()
    ordered = sorted(keys)
    for index, key in enumerate(ordered):
        if budget_seconds is not None and time.monotonic() - started > budget_seconds:
            # A backlog (first sync, daily re-hash) must not keep every run from reaching
            # write_lists; the rest is verified next time. deletable_keys re-stats anyway.
            verified = {r["key"] for r in conn.execute(
                "SELECT key FROM items WHERE status = 'verified'")}
            stats.deferred = sum(1 for k in ordered[index:] if k not in verified)
            break
        try:
            _scan_one(conn, layout, key, stats, allow_size_only, decoder, rehash_after_hours,
                      recheck_failed)
        except OSError as exc:
            # One unreadable file (CIFS EIO, vanished mid-read, ffmpeg missing) must not
            # abort the run; it simply cannot be listed this time.
            conn.rollback()
            if conn.execute("SELECT 1 FROM items WHERE key = ?", (key,)).fetchone() is None:
                conn.execute("INSERT INTO items (key, kind, status, first_seen_at) "
                             "VALUES (?,?,?,?)", (key, media_kind(key), "pending", now()))
            _set(conn, key, status="pending", reason=f"io_error: {type(exc).__name__}",
                 verified_at=None)
            conn.commit()
            stats.io_errors += 1
            stats.pending += 1


def _scan_one(conn, layout: Layout, key: str, stats: RunStats, allow_size_only: bool,
              decoder: Decoder, rehash_after_hours: float, recheck_failed: bool = False) -> None:
    kind = media_kind(key)
    st = _stat(layout.media_path(key))
    mst = _stat(layout.manifest_path(key))
    row = conn.execute("SELECT * FROM items WHERE key = ?", (key,)).fetchone()
    if row is None:
        conn.execute("INSERT INTO items (key, kind, status, first_seen_at) VALUES (?,?,?,?)",
                     (key, kind, "pending", now()))
        row = conn.execute("SELECT * FROM items WHERE key = ?", (key,)).fetchone()
    stats.seen += 1

    if st is None:
        if row["status"] == "verified" or row["deleted_reported_at"]:
            if row["deleted_reported_at"]:
                stats.lost_after_delete.append(key)
            _set(conn, key, status="missing", reason="nas_copy_disappeared")
            stats.missing += 1
        elif row["status"] == "missing":
            stats.missing += 1
        else:
            reason = "manifest_without_media" if mst else "gone"
            _set(conn, key, status="pending", reason=reason)
            stats.pending += 1
        conn.commit()
        return
    if mst is None:
        # Manifest is written after the media; until it lands the upload is incomplete.
        _set(conn, key, status="pending", reason="no_manifest_yet", size=st[0], mtime=st[1])
        stats.pending += 1
        conn.commit()
        return

    unchanged = (row["size"], row["mtime"], row["manifest_mtime"]) == (st[0], st[1], mst[1])
    due = (row["status"] == "verified" and row["deleted_reported_at"] is None
           and _stale(row["verified_at"], rehash_after_hours))
    if recheck_failed and row["status"] == "failed":
        unchanged = False          # e.g. after a checker fix (HEIC on ffmpeg 4.4)
    if unchanged and row["status"] in ("verified", "failed") and not due:
        conn.commit()
        return
    if unchanged and due:
        stats.rehashed += 1
    _verify(conn, layout, key, kind, st, mst[1], allow_size_only, decoder, stats)
    conn.commit()


def deletable_keys(conn: sqlite3.Connection, layout: Layout) -> list[str]:
    keys = []
    for row in conn.execute("SELECT key, size, mtime FROM items WHERE status = 'verified' "
                            "AND deleted_reported_at IS NULL ORDER BY key"):
        if _stat(layout.media_path(row["key"])) == (row["size"], row["mtime"]):
            keys.append(row["key"])
    return keys


def retry_keys(conn: sqlite3.Connection) -> list[str]:
    return [r["key"] for r in conn.execute(
        "SELECT key FROM items WHERE deleted_reported_at IS NULL AND "
        "((status = 'failed' AND reason NOT LIKE 'phone_copy_broken%') "
        "OR (status = 'pending' AND reason = 'manifest_without_media')) "
        "ORDER BY key")]


def human_bytes(n: int) -> str:
    if n >= 1e9:
        return f"{n / 1e9:.1f} GB"
    return f"{n / 1e6:.0f} MB"


@dataclass
class Summary:
    count: int
    bytes: int
    waiting: int
    attention: int

    def header(self) -> list[str]:
        return [
            f"# summary count={self.count} bytes={self.bytes} "
            f"waiting={self.waiting} attention={self.attention}",
            f"# 消せる: {self.count} 件（{human_bytes(self.bytes)}）／確認待ち {self.waiting} 件／"
            f"要確認 {self.attention} 件",
        ]


def summarize(conn: sqlite3.Connection, keys: list[str], deferred: int = 0) -> Summary:
    size = 0
    if keys:
        marks = ",".join("?" * len(keys))
        size = conn.execute(f"SELECT COALESCE(SUM(size), 0) FROM items WHERE key IN ({marks})",
                            keys).fetchone()[0]
    waiting = conn.execute(
        "SELECT COUNT(*) FROM items WHERE deleted_reported_at IS NULL AND "
        "((status = 'pending' AND COALESCE(reason, '') != 'gone') "
        "OR (status = 'failed' AND reason NOT LIKE 'phone_copy_broken%'))"
    ).fetchone()[0]
    # Needs the owner: the phone's copy is broken, or a verified NAS copy vanished
    # (before or after the phone deleted it).
    attention = conn.execute(
        "SELECT COUNT(*) FROM items WHERE (status = 'failed' AND reason LIKE 'phone_copy_broken%') "
        "OR status = 'missing'").fetchone()[0]
    waiting += deferred
    return Summary(len(keys), int(size), waiting, attention)


def write_empty_list(layout: Layout, why: str) -> None:
    """Fail closed: after a failed run the iPhone must find nothing to delete."""
    layout.write_text_atomic(layout.status / "deletable.txt",
                             f"# meta-glasses-offload: 実行に失敗したため空にしました ({why})\n"
                             f"# generated={now()} count=0 error=1\n"
                             f"# summary count=0 bytes=0 waiting=0 attention=0 error=1\n"
                             f"# 消せる: 0 件（確認に失敗しました。report.txt を見てください）\n")


def write_lists(conn: sqlite3.Connection, layout: Layout, stats: RunStats) -> None:
    keys = deletable_keys(conn, layout)
    stats.deletable = len(keys)
    stamp = now()
    summary = summarize(conn, keys, stats.deferred)
    stats.summary = summary
    header = [
        "# meta-glasses-offload: iPhone から消してよいもの（NAS 上で SHA-256 とデコードを確認済み）",
        f"# generated={stamp} count={len(keys)}",
        validity_line(),
    ] + summary.header()
    layout.write_text_atomic(layout.status / "deletable.txt",
                             "\n".join(header + [f"|{k}|" for k in keys]) + "\n")
    retry = retry_keys(conn)
    layout.write_text_atomic(layout.status / "retry.txt",
                             "\n".join([f"# generated={stamp} count={len(retry)}"]
                                       + [f"|{k}|" for k in retry]) + "\n")
    layout.write_text_atomic(layout.status / "report.txt", render_report(conn, stats, stamp))


def render_report(conn: sqlite3.Connection, stats: RunStats, stamp: str) -> str:
    counts = {r["status"]: r["n"] for r in conn.execute(
        "SELECT status, COUNT(*) AS n FROM items GROUP BY status")}
    deleted = conn.execute(
        "SELECT COUNT(*) FROM items WHERE deleted_reported_at IS NOT NULL").fetchone()[0]
    lines = [
        f"実行: {stamp}",
        (stats.summary.header()[1].lstrip("# ") if stats.summary
         else f"削除してよい: {stats.deletable} 件"),
        f"確認済み合計: {counts.get('verified', 0)} / 失敗: {counts.get('failed', 0)} / "
        f"保留: {counts.get('pending', 0)} / NAS から消えた: {counts.get('missing', 0)}",
        f"iPhone で削除済み（報告あり）: {deleted} 件",
        f"今回: 新規確認 {stats.verified_new} / 新規失敗 {stats.failed_new} / "
        f"削除報告 {stats.deletions_recorded}（一覧に無いキー {stats.unknown_deletions}、"
        f"書き込み中のため次回 {stats.receipts_waiting}） / 再ハッシュ {stats.rehashed} / "
        f"読み取りエラー {stats.io_errors} / 時間切れで次回へ {stats.deferred}",
    ]
    if stats.caption_skipped:
        lines.append(f"説明文: 飛ばした（{stats.caption_skipped}）")
    else:
        lines.append(f"説明文: 新規 {stats.captioned} / 失敗 {stats.caption_errors}")
    pending = list(conn.execute(
        "SELECT reason, COUNT(*) AS n FROM items WHERE status = 'pending' GROUP BY reason"))
    if pending:
        lines.append("保留の内訳: " + " / ".join(f"{r['reason']} {r['n']}" for r in pending))
        if any(r["reason"] == "manifest_without_media" for r in pending):
            lines.append("  ※ manifest だけ届いて原本が無い: 送信中か、iPhone 側の保存名が"
                         " key とずれている（例: .MOV.MOV）可能性があります")
    if stats.lost_after_delete:
        lines.append("")
        lines.append("!!! 警告: iPhone で削除済みなのに NAS の原本が見つからない:")
        lines += [f"  {k}" for k in stats.lost_after_delete]
    rows = list(conn.execute("SELECT key, reason FROM items WHERE status = 'failed' ORDER BY key"))
    broken = [r for r in rows if (r["reason"] or "").startswith("phone_copy_broken")]
    resend = [r for r in rows if r not in broken]
    if resend:
        lines.append("")
        lines.append("転送の失敗（次の送信で送り直されます。iPhone からは消えません）:")
        lines += [f"  {r['key']}: {r['reason']}" for r in resend]
    if broken:
        lines.append("")
        lines.append("iPhone 側の原本が壊れている可能性（送り直しても直りません。iPhone で再生して確認してください。一覧には載せません）:")
        lines += [f"  {r['key']}: {r['reason']}" for r in broken]
    return "\n".join(lines) + "\n"


def caption_videos(conn: sqlite3.Connection, layout: Layout, stats: RunStats,
                   config: cap.VLMConfig, limit: int | None = None,
                   describer=cap.describe, available=cap.vlm_available) -> None:
    version = config.version()
    rows = conn.execute(
        "SELECT i.key, i.duration FROM items i LEFT JOIN captions c ON c.key = i.key "
        "WHERE i.kind = 'video' AND i.status = 'verified' "
        "AND (c.key IS NULL OR c.version != ?) ORDER BY i.key", (version,)).fetchall()
    if limit is not None:
        rows = rows[:limit]
    if not rows:
        return
    if not available(config):
        stats.caption_skipped = "VLM に接続できない"
        return
    for row in rows:
        key = row["key"]
        try:
            result = describer(layout.media_path(key), row["duration"] or 0.0, config)
        except Exception as exc:  # one bad video must not stop the others
            stats.caption_errors += 1
            print(f"caption failed: {key}: {type(exc).__name__}: {exc}")
            continue
        record = {"key": key, "summary": result.summary, "tags": result.tags,
                  "frames": result.frames, "seconds": round(result.seconds, 2),
                  "version": version, "created_at": now()}
        layout.write_text_atomic(layout.caption_path(key),
                                 json.dumps(record, ensure_ascii=False, indent=2) + "\n")
        conn.execute("INSERT OR REPLACE INTO captions VALUES (?,?,?,?,?,?,?)",
                     (key, version, result.summary, json.dumps(result.tags, ensure_ascii=False),
                      result.frames, result.seconds, record["created_at"]))
        conn.commit()
        stats.captioned += 1


def run(conn: sqlite3.Connection, layout: Layout, *, allow_size_only: bool = False,
        caption_config: cap.VLMConfig | None = None, caption_limit: int | None = None,
        decoder: Decoder = decode_check, receipt_settle_seconds: float = RECEIPT_SETTLE_SECONDS,
        rehash_after_hours: float = REHASH_AFTER_HOURS, budget_seconds: float | None = None,
        recheck_failed: bool = False, **caption_kwargs) -> RunStats:
    if not layout.media.is_dir():
        raise MediaRootMissing(f"media folder not found (NAS not mounted, or MetaGlasses/media not created yet): {layout.media}")
    stats = RunStats()
    try:
        ingest_receipts(conn, layout, stats, receipt_settle_seconds)
        scan(conn, layout, stats, allow_size_only=allow_size_only, decoder=decoder,
             rehash_after_hours=rehash_after_hours, budget_seconds=budget_seconds,
             recheck_failed=recheck_failed)
        # Lists first: a slow or absent VLM must not delay what the iPhone needs.
        write_lists(conn, layout, stats)
    except BaseException as exc:
        try:
            write_empty_list(layout, type(exc).__name__)
        except Exception:
            pass  # the NAS itself may be what failed; the iPhone also checks the list's age
        raise
    if caption_config is not None:
        caption_videos(conn, layout, stats, caption_config, caption_limit, **caption_kwargs)
        layout.write_text_atomic(layout.status / "report.txt", render_report(conn, stats, now()))
    return stats
