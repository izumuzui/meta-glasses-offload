"""Integrity checks on a NAS copy: SHA-256 and a decode test with ffmpeg."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

CHUNK = 4 * 1024 * 1024


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            block = fh.read(CHUNK)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


@dataclass(frozen=True)
class DecodeResult:
    ok: bool
    reason: str | None = None
    duration: float | None = None


def probe(path: Path, timeout: float = 60) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "format=duration:stream=codec_type,width,height", "-of", "json", str(path)],
        capture_output=True, text=True, errors="replace", timeout=timeout,
    )
    if out.returncode != 0:
        raise ValueError(_clean((out.stderr.strip().splitlines() or ["ffprobe failed"])[-1], path))
    return json.loads(out.stdout or "{}")


HEIF_SUFFIXES = {".heic", ".heif"}
HEIF_BRANDS = {b"heic", b"heix", b"heim", b"heis", b"mif1", b"msf1", b"hevc", b"hevx", b"avif"}


def heif_structure_check(path: Path) -> DecodeResult:
    """HEIC/HEIF: ffmpeg < 7 cannot read them (Raspberry Pi OS 12 ships 5.1), so check the ISO-BMFF
    container instead: top-level boxes must tile the file exactly (catches truncation),
    with an HEIF brand in ftyp, a meta box and a non-empty mdat. The SHA-256 has
    already proven the bytes equal the phone's."""
    size = path.stat().st_size
    off, seen, brands = 0, {}, set()
    try:
        with open(path, "rb") as fh:
            while off < size:
                fh.seek(off)
                head = fh.read(16)
                if len(head) < 8:
                    return DecodeResult(False, "heif_truncated_box_header")
                box_size = int.from_bytes(head[:4], "big")
                box_type = head[4:8]
                if box_size == 1:
                    if len(head) < 16:
                        return DecodeResult(False, "heif_truncated_box_header")
                    box_size = int.from_bytes(head[8:16], "big")
                elif box_size == 0:
                    box_size = size - off
                if box_size < 8 or off + box_size > size:
                    return DecodeResult(False, f"heif_box_overruns_file: {box_type!r}")
                if box_type == b"ftyp":
                    fh.seek(off + 8)
                    body = fh.read(min(box_size - 8, 64))
                    brands = {body[i:i + 4] for i in range(0, len(body) - 3, 4) if i != 4}
                seen[box_type] = seen.get(box_type, 0) + box_size
                off += box_size
    except OSError as exc:
        return DecodeResult(False, f"heif_read_failed: {type(exc).__name__}")
    if not brands & HEIF_BRANDS:
        return DecodeResult(False, "heif_not_heif")
    if b"meta" not in seen or seen.get(b"mdat", 0) <= 8:
        return DecodeResult(False, "heif_missing_meta_or_mdat")
    return DecodeResult(True, None, None)


def decode_check(path: Path, kind: str, full: bool = False) -> DecodeResult:
    """Return ok only when the container parses and every (key)frame decodes.

    Videos decode keyframes only by default: a truncated file still fails at
    the point where data runs out, at a fraction of the cost of a full decode.
    """
    if Path(path).suffix.lower() in HEIF_SUFFIXES:
        return heif_structure_check(Path(path))
    try:
        info = probe(path)
    except (ValueError, subprocess.TimeoutExpired) as exc:
        return DecodeResult(False, f"probe_failed: {exc}")
    streams = [s.get("codec_type") for s in info.get("streams", [])]
    if "video" not in streams:
        return DecodeResult(False, "no_picture_stream")

    duration = None
    try:
        duration = float(info.get("format", {}).get("duration"))
    except (TypeError, ValueError):
        duration = None
    if kind == "video" and not duration:
        return DecodeResult(False, "no_duration")

    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-xerror"]
    if kind == "video" and not full:
        cmd += ["-skip_frame", "nokey"]
    cmd += ["-i", str(path), "-map", "0:v:0", "-f", "null", "-"]
    timeout = 120 + (duration or 0) * (2 if full else 0.5)
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        return DecodeResult(False, "decode_timeout", duration)
    # The null muxer complains about iPhone timestamps ("non monotonically
    # increasing dts") on intact files; that is about output, not the data.
    errors = [line for line in out.stderr.strip().splitlines()
              if line and not line.startswith("[null @")]
    if out.returncode != 0 or errors:
        first = _clean(errors[0], path) if errors else f"exit {out.returncode}"
        return DecodeResult(False, f"decode_failed: {first}", duration)
    return DecodeResult(True, None, duration)


def _clean(message: str, path: Path) -> str:
    """Drop the NAS path and the decoder's memory address from an ffmpeg message."""
    message = message.replace(str(path) + ": ", "").replace(str(path), path.name)
    return re.sub(r" @ 0x[0-9a-f]+\]", "]", message)[:200]
