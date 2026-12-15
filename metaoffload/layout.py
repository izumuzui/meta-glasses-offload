"""NAS folder layout and the only places this tool may write to.

    <root>/media/<key>                      original, written by the iPhone (never modified here)
    <root>/media/<key>.manifest.txt         size + SHA-256, written by the iPhone after the media
    <root>/_status/deletable.txt            written here, read by the iPhone delete shortcut
    <root>/_status/report.txt               written here, human-readable run summary
    <root>/_status/deleted/*.txt            written by the iPhone after the user confirmed a delete
    <root>/_captions/<key>.json             written here, VLM description of a video
"""

from __future__ import annotations

import os
import re
from pathlib import Path

MANIFEST_SUFFIX = ".manifest.txt"
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".heic", ".heif"}

# A key is the media file name. It must be a plain file name the iPhone can
# rebuild from the photo's date and name, and must not break the |key| match.
_KEY_RE = re.compile(r"^[^/\\|\r\n\x00]+$")


class UnsafeWrite(RuntimeError):
    """Raised when code tries to write outside _status/ or _captions/."""


def valid_key(key: str) -> bool:
    return bool(_KEY_RE.match(key)) and not key.startswith(".") and key not in {".", ".."}


def media_kind(key: str) -> str | None:
    ext = Path(key).suffix.lower()
    if ext in VIDEO_EXTENSIONS:
        return "video"
    if ext in IMAGE_EXTENSIONS:
        return "image"
    return None


class Layout:
    def __init__(self, root: Path, status: Path | None = None,
                 captions: Path | None = None) -> None:
        # status/captions may be separate (read-write) mounts so that the mount
        # holding media/ can be read-only.
        self.root = Path(root)
        self.media = self.root / "media"
        self.status = Path(status) if status else self.root / "_status"
        self.deleted = self.status / "deleted"
        self.captions = Path(captions) if captions else self.root / "_captions"

    def media_path(self, key: str) -> Path:
        return self.media / key

    def manifest_path(self, key: str) -> Path:
        return self.media / (key + MANIFEST_SUFFIX)

    def caption_path(self, key: str) -> Path:
        return self.captions / (key + ".json")

    def _check_writable(self, path: Path) -> Path:
        # realpath: a symlink inside _status/ must not lead the write into media/.
        resolved = Path(os.path.realpath(path))
        for allowed in (self.status, self.captions):
            base = Path(os.path.realpath(allowed))
            if resolved != base and base in resolved.parents:
                return resolved
        raise UnsafeWrite(f"refusing to write outside _status/ or _captions/: {path}")

    def write_text_atomic(self, path: Path, text: str) -> None:
        """Write via a temp file and rename, so a reader never sees half a file."""
        target = self._check_writable(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name("." + target.name + ".tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
