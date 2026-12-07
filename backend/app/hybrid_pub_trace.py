"""Hybrid publication trace.

OPT-IN, diagnostic-only. Captures the publish/suppress decisions of
both providers (Deepgram reviewed, Gemini live/reviewed) across the
hybrid endpoint, using one structured schema so a single pass through
the output tells you who decided what and why for each caption.

Enable per run by either:
  * setting `HYBRID_PUB_TRACE_FILE=/abs/path/trace.jsonl` before
    starting the backend — appends to that file, creates parent dirs
    on first write; OR
  * passing a `TraceSink` object directly (used by tests).

Schema — one JSON object per event:

  {
    "t_ms": 1733340000123,           # emit timestamp in ms
    "session_id": "<uuid4-short>",   # per-hybrid-WS; stable across
                                     # every event of one connection
    "provider": "deepgram" | "gemini" | "hybrid",
    "kind": "preview" | "partial" | "final",
    "action": "publish" | "suppress",
    "reason": "<string>",            # publish: route tag;
                                     # suppress: specific gate name
    "korean": "<str>",               # Korean actually used for decision
    "english": "<str>",              # "" when suppressed
    "seg_id": "<str>" | null,        # reviewed segment id when known
    "seq": <int> | null,             # outbound seq when assigned
    "dests": ["host","room"]         # destinations the admitted caption
                                     # went to (single caption to both);
                                     # omitted on suppress; two separate
                                     # publish lines mean two captions.
  }

Suppress events carry no outbound seq (none was assigned). Publish
events carry both the seq and the `dests` list — so a reviewed caption
admitted once to both host and room shows as ONE line with
`dests=["host","room"]`, whereas two independent broadcasts (e.g. a
Gemini partial + a later Gemini final) show as TWO lines.

The tracer swallows all errors; a disk hiccup or permission problem
must never affect the hybrid hot path.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from typing import Any, Iterable, Optional


# ---- Sinks ------------------------------------------------------------------


class _NullSink:
    def write(self, line: str) -> None:
        pass

    def events(self) -> list[dict[str, Any]]:
        return []


class FileSink:
    """Append-only JSONL sink. Thread-safe."""

    def __init__(self, path: str) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._dirs_ready = False

    def _ensure_parent(self) -> None:
        if self._dirs_ready:
            return
        try:
            parent = os.path.dirname(self._path)
            if parent:
                os.makedirs(parent, exist_ok=True)
        except Exception:
            pass
        self._dirs_ready = True

    def write(self, line: str) -> None:
        try:
            self._ensure_parent()
            with self._lock:
                with open(self._path, "a", encoding="utf-8") as fh:
                    fh.write(line)
                    fh.write("\n")
        except Exception:
            pass


class MemorySink:
    """Keeps parsed events in memory. For tests only."""

    def __init__(self) -> None:
        self._events: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def write(self, line: str) -> None:
        try:
            event = json.loads(line)
        except Exception:
            return
        with self._lock:
            self._events.append(event)

    def events(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._events)


# ---- Tracer -----------------------------------------------------------------


class HybridPubTracer:
    """One tracer per hybrid WebSocket session.

    Construct with an explicit sink (tests) or let `from_env` pick a
    FileSink or _NullSink based on `HYBRID_PUB_TRACE_FILE`. All emit
    calls are no-ops when the sink is _NullSink, so leaving the env
    var unset carries no runtime cost beyond a conditional.
    """

    def __init__(
        self,
        session_id: str,
        sink: Optional[Any] = None,
    ) -> None:
        self.session_id = session_id
        self._sink = sink if sink is not None else _NullSink()

    @property
    def enabled(self) -> bool:
        return not isinstance(self._sink, _NullSink)

    def emit(
        self,
        *,
        provider: str,
        kind: str,
        action: str,
        reason: str,
        korean: str = "",
        english: str = "",
        seg_id: Optional[str] = None,
        seq: Optional[int] = None,
        dests: Optional[Iterable[str]] = None,
        extra: Optional[dict[str, Any]] = None,
    ) -> None:
        """Emit one trace event. `extra` carries diagnostic fields that
        don't belong to the core caption schema (e.g. lookup scoring,
        startup markers, raw DG observations). They are merged last so
        they never clobber a caption-level field.
        """
        if not self.enabled:
            return
        payload: dict[str, Any] = {
            "t_ms": int(time.time() * 1000),
            "session_id": self.session_id,
            "provider": provider,
            "kind": kind,
            "action": action,
            "reason": reason,
            "korean": korean,
            "english": english,
            "seg_id": seg_id,
            "seq": seq,
        }
        if dests is not None:
            payload["dests"] = list(dests)
        if extra:
            for k, v in extra.items():
                if k not in payload:
                    payload[k] = v
        try:
            line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        except Exception:
            return
        self._sink.write(line)

    @classmethod
    def from_env(cls, session_id: Optional[str] = None) -> "HybridPubTracer":
        sid = session_id or _new_session_id()
        path = (os.getenv("HYBRID_PUB_TRACE_FILE") or "").strip()
        if not path:
            return cls(sid, _NullSink())
        if "{session_id}" in path:
            path = path.replace("{session_id}", sid)
        if "{ts}" in path:
            # Compact, filename-safe, lexicographically sorts by time
            # — makes "open the latest log" a cheap glob + sort -r.
            path = path.replace(
                "{ts}", time.strftime("%Y%m%d-%H%M%S", time.localtime())
            )
        return cls(sid, FileSink(path))


def _new_session_id() -> str:
    return uuid.uuid4().hex[:12]


# ---- Convenience accessor for tests -----------------------------------------


def with_memory_sink(session_id: Optional[str] = None) -> HybridPubTracer:
    return HybridPubTracer(session_id or _new_session_id(), MemorySink())
