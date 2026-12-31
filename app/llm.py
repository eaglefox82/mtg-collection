"""The Mac Mini's local model, used as an advisor — never as the source of facts.

Everything numeric or rule-based (legality, counts, value, bracket) is computed in Python. The model
is asked to rank and explain choices from lists this code has already vetted, and its answer is
matched back against real cards: anything it invents is dropped. Unreachable model means the caller
falls back to its own ordering, with ``used: false`` in the response — never a fabricated answer.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from typing import Any

DEFAULT_URL = "http://192.168.1.67:11434"
DEFAULT_MODEL = "qwen3:8b"
DEFAULT_TIMEOUT = 180


def config() -> dict[str, Any]:
    return {
        "url": (os.environ.get("OLLAMA_URL") or DEFAULT_URL).rstrip("/"),
        "model": os.environ.get("OLLAMA_MODEL") or DEFAULT_MODEL,
        "timeout": int(os.environ.get("OLLAMA_TIMEOUT") or DEFAULT_TIMEOUT),
        "enabled": (os.environ.get("ADVISOR_LLM") or "1") not in ("0", "false", "False", ""),
    }


def _post(path: str, payload: dict[str, Any], timeout: int) -> dict[str, Any]:
    cfg = config()
    req = urllib.request.Request(
        f"{cfg['url']}{path}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def _get(path: str, timeout: int) -> dict[str, Any]:
    cfg = config()
    with urllib.request.urlopen(f"{cfg['url']}{path}", timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def health(timeout: int = 4) -> dict[str, Any]:
    """Is the Mac Mini answering, and does it have the model?"""
    cfg = config()
    out: dict[str, Any] = {"enabled": cfg["enabled"], "url": cfg["url"], "model": cfg["model"]}
    if not cfg["enabled"]:
        out.update(reachable=False, error="disabled by ADVISOR_LLM")
        return out
    try:
        version = _get("/api/version", timeout).get("version")
        tags = _get("/api/tags", timeout).get("models", [])
        names = [m.get("name", "") for m in tags]
        out.update(
            reachable=True,
            version=version,
            has_model=cfg["model"] in names,
            models=names,
        )
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        out.update(reachable=False, error=f"{type(exc).__name__}: {exc}")
    return out


_JSON_BLOCK = re.compile(r"\{.*\}", re.S)


def _parse(text: str) -> dict[str, Any] | None:
    """Pull a JSON object out of a model reply, tolerating fences and chatter."""
    if not text:
        return None
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", cleaned).strip()
    candidates = [cleaned]
    match = _JSON_BLOCK.search(cleaned)
    if match:
        candidates.append(match.group(0))
    for candidate in candidates:
        if not candidate:
            continue
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def ask_json(
    prompt: str,
    *,
    model: str | None = None,
    timeout: int | None = None,
    num_predict: int = 700,
    system: str | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Ask the local model for one JSON object. Returns ``(payload_or_None, meta)``; never raises."""
    cfg = config()
    chosen = model or cfg["model"]
    meta: dict[str, Any] = {"used": False, "model": chosen, "ms": None, "error": None}
    if not cfg["enabled"]:
        meta["error"] = "disabled by ADVISOR_LLM"
        return None, meta

    payload: dict[str, Any] = {
        "model": chosen,
        "prompt": prompt,
        "stream": False,
        "format": "json",
        "keep_alive": "10m",
        "options": {"temperature": 0.2, "num_predict": num_predict, "num_ctx": 8192},
    }
    if system:
        payload["system"] = system
    started = time.time()
    try:
        reply = _post("/api/generate", payload, timeout or cfg["timeout"])
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        meta["ms"] = round((time.time() - started) * 1000)
        meta["error"] = f"{type(exc).__name__}: {exc}"
        return None, meta
    meta["ms"] = round((time.time() - started) * 1000)
    parsed = _parse(reply.get("response", ""))
    if parsed is None:
        meta["error"] = "model reply was not JSON"
        return None, meta
    meta["used"] = True
    return parsed, meta
