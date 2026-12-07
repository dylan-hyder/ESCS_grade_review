"""Reach SharePoint without an app registration: a file drop + one Power Automate flow.

Python writes a request file into ``_bridge/outbox`` inside the OneDrive-synced copy
of the SharePoint document library. The "Grade Review Bridge" flow (standard
SharePoint connector, running as you) picks it up, runs each request with
"Send an HTTP request to SharePoint", and writes the responses to
``_bridge/inbox/<same name>``, which OneDrive syncs back here.

Request file:  {"requests": [{"method", "uri", "headers", "body"}, ...]}
Response file: [{"status": 200, "body": {...}}, ...]   (one per request, same order)
Binary bodies (file downloads) arrive as {"$content-type": ..., "$content": "<base64>"}.
"""

from __future__ import annotations

import base64
import json
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

OUTBOX = Path("_bridge") / "outbox"
INBOX = Path("_bridge") / "inbox"


class BridgeError(RuntimeError):
    pass


class BridgeTimeout(BridgeError):
    pass


@dataclass
class Response:
    status: int
    body: Any

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def content(self) -> bytes:
        """Raw bytes of a file download."""
        if isinstance(self.body, dict) and "$content" in self.body:
            return base64.b64decode(self.body["$content"])
        if isinstance(self.body, str):
            return self.body.encode("utf-8")
        raise BridgeError("Response has no file content.")

    def error_text(self) -> str:
        body = self.body
        if isinstance(body, dict):
            err = body.get("odata.error") or body.get("error") or {}
            msg = err.get("message")
            if isinstance(msg, dict):
                msg = msg.get("value")
            if msg:
                return str(msg)
        return str(body)[:300]


def _parse_responses(raw: Any, expected: int) -> list[Response]:
    if isinstance(raw, dict) and "responses" in raw:
        raw = raw["responses"]
    if not isinstance(raw, list) or len(raw) != expected:
        raise BridgeError(f"Bridge response malformed: expected {expected} responses, got {str(raw)[:200]}")
    out = []
    for r in raw:
        body = r.get("body")
        if isinstance(body, str) and body[:1] in "[{":
            try:
                body = json.loads(body)
            except ValueError:
                pass
        out.append(Response(int(r.get("status") or 0), body))
    return out


class Bridge:
    """Synchronous request/response over the synced folder."""

    def __init__(self, library_root: str | Path, timeout: float = 900, poll: float = 3,
                 progress: Callable[[str], None] = lambda _m: None):
        self.root = Path(library_root)
        self.timeout = timeout
        self.poll = poll
        self.progress = progress
        if not self.root.exists():
            raise BridgeError(
                f"Synced library folder not found: {self.root}. Sync the SharePoint library with OneDrive "
                "and set [sharepoint] library_local_path in config.toml."
            )

    def call(self, requests: list[dict]) -> list[Response]:
        if not requests:
            return []
        outbox, inbox = self.root / OUTBOX, self.root / INBOX
        outbox.mkdir(parents=True, exist_ok=True)
        inbox.mkdir(parents=True, exist_ok=True)

        name = f"{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}.json"
        (outbox / name).write_text(json.dumps({"requests": requests}), encoding="utf-8")
        self.progress(f"waiting for SharePoint bridge ({len(requests)} request(s))...")

        reply = inbox / name
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            if reply.exists():
                try:
                    raw = json.loads(reply.read_text(encoding="utf-8-sig"))
                except (ValueError, OSError):
                    time.sleep(self.poll)      # still syncing down
                    continue
                try:
                    reply.unlink()
                except OSError:
                    pass
                return _parse_responses(raw, len(requests))
            time.sleep(self.poll)
        raise BridgeTimeout(
            f"No reply from the SharePoint bridge after {self.timeout:.0f}s. Check that OneDrive is syncing "
            f"and that the 'Grade Review Bridge' flow is on (request file: {OUTBOX / name})."
        )
