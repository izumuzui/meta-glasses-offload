"""Describe a video with a local OpenAI-compatible VLM (llama.cpp ``nas-vlm``).

Optional (``run --caption``). Configured by ``VLM_ENDPOINT``,
``VLM_MODEL``, ``VLM_DISABLE_THINKING``. Frames never leave the LAN.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

DEFAULT_ENDPOINT = "http://127.0.0.1:8080/v1/chat/completions"  # example; set VLM_ENDPOINT
FRACTIONS = (0.1, 0.3, 0.5, 0.7, 0.9)
FRAME_WIDTH = 768

PROMPT = (
    "これはスマートグラスで撮った一人称視点の動画から、時間順に取り出した{n}枚のフレームです"
    "（動画の長さ{duration:.0f}秒）。動画で何が起きているかを日本語で説明してください。"
    "人の名前や続柄・関係は推測しないでください。写っていないことは書かないでください。"
    '次のJSONだけを返してください: {{"summary": "2〜3文の説明", '
    '"tags": ["場所・物・行動を表す短い名詞を3〜8個"]}}'
)


@dataclass(frozen=True)
class VLMConfig:
    endpoint: str
    model: str | None
    disable_thinking: bool

    @classmethod
    def from_env(cls, endpoint: str | None = None) -> "VLMConfig":
        return cls(
            endpoint=endpoint or os.environ.get("VLM_ENDPOINT", DEFAULT_ENDPOINT),
            model=os.environ.get("VLM_MODEL") or None,
            disable_thinking=os.environ.get("VLM_DISABLE_THINKING", "1").lower()
            in {"1", "true", "yes", "on"},
        )

    @property
    def health_url(self) -> str:
        base = self.endpoint.split("/v1/", 1)[0]
        return base.rstrip("/") + "/health"

    def version(self) -> str:
        ident = json.dumps([self.model, PROMPT, FRACTIONS, FRAME_WIDTH], ensure_ascii=False)
        return "cap1-" + hashlib.sha256(ident.encode()).hexdigest()[:12]


@dataclass(frozen=True)
class Caption:
    summary: str
    tags: list[str]
    frames: int
    seconds: float


def vlm_available(config: VLMConfig, timeout: float = 5.0) -> bool:
    try:
        with urllib.request.urlopen(config.health_url, timeout=timeout) as resp:
            return resp.status == 200
    except (urllib.error.URLError, OSError):
        return False


def extract_frames(path: Path, duration: float) -> list[bytes]:
    frames = []
    for fraction in FRACTIONS:
        ts = max(0.0, duration * fraction)
        out = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{ts:.3f}", "-i", str(path),
             "-frames:v", "1", "-vf", f"scale={FRAME_WIDTH}:-2", "-q:v", "4",
             "-f", "image2pipe", "-vcodec", "mjpeg", "-"],
            capture_output=True, timeout=120,
        )
        if out.returncode == 0 and out.stdout:
            frames.append(out.stdout)
    return frames


def _parse_json(text: str) -> dict:
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.MULTILINE).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ValueError("no JSON object in VLM reply")
    return json.loads(text[start:end + 1])


def describe(path: Path, duration: float, config: VLMConfig, timeout: float = 300,
             attempts: int = 2) -> Caption:
    started = time.monotonic()
    frames = extract_frames(path, duration)
    if not frames:
        raise ValueError("no frames extracted")
    content = [{"type": "text", "text": PROMPT.format(n=len(frames), duration=duration)}]
    for jpg in frames:
        content.append({"type": "image_url", "image_url": {
            "url": "data:image/jpeg;base64," + base64.b64encode(jpg).decode("ascii")}})
    payload: dict = {
        "messages": [{"role": "user", "content": content}],
        "temperature": 0.2,
        "max_tokens": 400,
        "repeat_penalty": 1.3,
        "response_format": {"type": "json_object"},
    }
    if config.model:
        payload["model"] = config.model
    if config.disable_thinking:
        payload["chat_template_kwargs"] = {"enable_thinking": False}
    data = None
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(
            config.endpoint, data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        choice = body["choices"][0]
        text = choice["message"].get("content") or ""
        try:
            data = _parse_json(text)
            if str(data.get("summary", "")).strip():
                break
            problem = "empty summary"
        except (ValueError, json.JSONDecodeError) as exc:
            problem = str(exc)
        # Observed about once in 30 calls with the same frames; a retry succeeds.
        data = None
        last_error = (f"{problem} (finish_reason={choice.get('finish_reason')}, "
                      f"chars={len(text)}, attempt={attempt})")
    if data is None:
        raise ValueError(last_error)
    summary = str(data.get("summary", "")).strip()
    tags = [str(t).strip() for t in data.get("tags", []) if str(t).strip()][:12]
    return Caption(summary, tags, len(frames), time.monotonic() - started)
