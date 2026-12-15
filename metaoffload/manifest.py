"""Parse the sidecar the iPhone shortcut writes next to each media file.

Format (one ``name=value`` per line, order free, unknown names ignored)::

    size=12345678
    sha256=9f86d081884c7d65...
    created=2026-12-14 10:15:00

Shortcuts' "Format File Size" can emit grouped digits ("12,345,678") or a
rounded value with units ("12.3 MB") depending on settings and locale. Only an
exact byte count is accepted as a size; anything else is recorded as unknown.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

_HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")
_PLAIN = re.compile(r"^\d+$")
_GROUPED = re.compile(r"^\d{1,3}(?:[,.\s  '’]\d{3})+$")
_BYTES_UNIT = re.compile(r"\s*(?:bytes?|バイト)$", re.IGNORECASE)


@dataclass(frozen=True)
class Manifest:
    size: int | None
    sha256: str | None
    created: str | None
    size_raw: str | None
    problems: tuple[str, ...]


def parse_size(raw: str) -> int | None:
    value = _BYTES_UNIT.sub("", raw.strip())
    if _PLAIN.match(value):
        return int(value)
    if _GROUPED.match(value):
        return int(re.sub(r"\D", "", value))
    return None


def parse_manifest_text(text: str) -> Manifest:
    fields: dict[str, str] = {}
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = line.strip().lstrip("﻿")
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        fields[name.strip().lower()] = value.strip()

    problems: list[str] = []
    size_raw = fields.get("size")
    size = parse_size(size_raw) if size_raw else None
    if size_raw and size is None:
        problems.append("size_not_exact")
    if not size_raw:
        problems.append("size_missing")

    sha = fields.get("sha256")
    if sha and not _HEX64.match(sha):
        problems.append("sha256_malformed")
        sha = None
    if not sha:
        problems.append("sha256_missing")

    return Manifest(
        size=size,
        sha256=sha.lower() if sha else None,
        created=fields.get("created"),
        size_raw=size_raw,
        problems=tuple(problems),
    )


def read_manifest(path: Path) -> Manifest:
    return parse_manifest_text(Path(path).read_text(encoding="utf-8", errors="replace"))
