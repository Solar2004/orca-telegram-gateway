"""Minimal Telegram Bot API client (stdlib only) plus a file-backed mock.

Tokens appear only inside request URLs, which are never logged or put into
exception messages.
"""

from __future__ import annotations

import json
import logging
import mimetypes
import os
import secrets
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Protocol

log = logging.getLogger(__name__)

API_BASE = os.environ.get("ORCA_TG_API_BASE", "https://api.telegram.org")


class TelegramError(Exception):
    def __init__(self, method: str, description: str, code: int | None = None, retry_after: int | None = None):
        super().__init__(f"{method}: {description}" + (f" (code {code})" if code else ""))
        self.method = method
        self.description = description
        self.code = code
        self.retry_after = retry_after


class BotAPI(Protocol):
    def call(self, method: str, params: dict[str, Any] | None = None, files: dict[str, Path] | None = None,
             timeout: float = 60) -> Any: ...

    def download(self, file_path: str, dest: Path) -> Path: ...


def _encode_multipart(params: dict[str, Any], files: dict[str, Path]) -> tuple[bytes, str]:
    boundary = "----orcatg" + secrets.token_hex(12)
    parts: list[bytes] = []
    for key, value in params.items():
        if value is None:
            continue
        if not isinstance(value, str):
            value = json.dumps(value) if isinstance(value, (dict, list, bool)) else str(value)
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n'.encode() + value.encode() + b"\r\n"
        )
    for key, path in files.items():
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        safe_name = path.name.replace('"', "_").replace("\r", "_").replace("\n", "_")
        header = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"; filename="{safe_name}"\r\n'
            f"Content-Type: {ctype}\r\n\r\n"
        ).encode()
        parts.append(header + path.read_bytes() + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class TelegramAPI:
    def __init__(self, token: str, base: str = API_BASE):
        if not token:
            raise ValueError("empty token")
        self._token = token
        self._base = base.rstrip("/")

    def __repr__(self) -> str:  # never leak the token through repr()
        return "TelegramAPI(<token hidden>)"

    def call(self, method, params=None, files=None, timeout: float = 60):
        params = params or {}
        url = f"{self._base}/bot{self._token}/{method}"
        if files:
            data, ctype = _encode_multipart(params, files)
        else:
            data = json.dumps({k: v for k, v in params.items() if v is not None}).encode()
            ctype = "application/json"
        for attempt in range(3):
            req = urllib.request.Request(url, data=data, headers={"Content-Type": ctype}, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    payload = json.loads(resp.read())
            except urllib.error.HTTPError as exc:
                try:
                    payload = json.loads(exc.read())
                except Exception:
                    raise TelegramError(method, f"HTTP {exc.code}", exc.code) from None
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                reason = getattr(exc, "reason", exc)
                raise TelegramError(method, f"network error: {type(reason).__name__}") from None
            if payload.get("ok"):
                return payload.get("result")
            retry_after = (payload.get("parameters") or {}).get("retry_after")
            if payload.get("error_code") == 429 and retry_after and attempt < 2:
                log.warning("%s rate limited, sleeping %ss", method, retry_after)
                time.sleep(int(retry_after) + 1)
                continue
            raise TelegramError(method, payload.get("description", "unknown error"), payload.get("error_code"),
                                retry_after)
        raise TelegramError(method, "rate limited")

    def download(self, file_path: str, dest: Path) -> Path:
        url = f"{self._base}/file/bot{self._token}/{file_path}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            with urllib.request.urlopen(url, timeout=120) as resp, dest.open("wb") as out:
                while chunk := resp.read(1 << 16):
                    out.write(chunk)
        except (urllib.error.URLError, OSError) as exc:
            raise TelegramError("download", f"failed: {type(exc).__name__}") from None
        return dest


class MockTelegram:
    """Offline stand-in for the Bot API.

    Every call is appended to ``<dir>/<name>.calls.jsonl``. ``getUpdates`` pops
    updates from ``<dir>/<name>.updates.jsonl`` (one JSON update per line), so a
    test or a human can inject messages. Downloads write placeholder bytes.
    """

    def __init__(self, directory: Path, name: str):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.name = name
        self.calls_file = self.dir / f"{name}.calls.jsonl"
        self.updates_file = self.dir / f"{name}.updates.jsonl"
        self.counter_file = self.dir / f"{name}.counter"

    def _next_id(self) -> int:
        n = int(self.counter_file.read_text()) + 1 if self.counter_file.exists() else 1000
        self.counter_file.write_text(str(n))
        return n

    def calls(self) -> list[dict]:
        if not self.calls_file.exists():
            return []
        return [json.loads(line) for line in self.calls_file.read_text().splitlines() if line]

    def push_update(self, update: dict) -> None:
        with self.updates_file.open("a") as fh:
            fh.write(json.dumps(update) + "\n")

    def call(self, method, params=None, files=None, timeout: float = 60):
        params = dict(params or {})
        record = {"method": method, "params": params, "files": {k: str(v) for k, v in (files or {}).items()}}
        with self.calls_file.open("a") as fh:
            fh.write(json.dumps(record) + "\n")
        if method == "getUpdates":
            if not self.updates_file.exists():
                time.sleep(min(float(params.get("timeout", 0)), 0.2))
                return []
            lines = [line for line in self.updates_file.read_text().splitlines() if line]
            self.updates_file.unlink()
            offset = params.get("offset") or 0
            return [u for u in map(json.loads, lines) if u["update_id"] >= offset]
        if method == "getMe":
            return {"id": 1, "is_bot": True, "username": f"mock_{self.name}_bot", "first_name": self.name}
        if method == "getFile":
            return {"file_id": params["file_id"], "file_path": f"mock/{params['file_id']}.bin", "file_size": 3}
        if method.startswith("send"):
            return {"message_id": self._next_id(), "chat": {"id": params.get("chat_id")}, "date": int(time.time())}
        return True

    def download(self, file_path: str, dest: Path) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"mock")
        return dest


def make_api(token: str, gateway_key: str) -> BotAPI:
    mock_dir = os.environ.get("ORCA_TG_MOCK")
    if mock_dir:
        return MockTelegram(Path(mock_dir), gateway_key)
    return TelegramAPI(token)


def utf16_len(text: str) -> int:
    """Telegram entity offsets/lengths are measured in UTF-16 code units."""
    return len(text.encode("utf-16-le")) // 2
