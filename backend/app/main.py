
# backend/app/main.py
import os, json, asyncio, logging, time, re, base64
from collections import deque
from threading import Lock
from typing import Optional, Any, Callable, Awaitable, Dict, Set, Tuple
from urllib.parse import urlsplit
from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Query
from fastapi.middleware.cors import CORSMiddleware
from starlette.websockets import WebSocketState
import websockets

load_dotenv()


def _env_int(name: str, default: int, *, min_value: int, max_value: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        parsed = int(raw)
    except ValueError:
        return default
    return max(min_value, min(max_value, parsed))


def _env_bool(name: str, default: bool = False) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "y", "on"}

# --- local modules (single import each) ---
from app.socket_manager import manager
from app.deepgram_session import connect_to_deepgram, deepgram_model_for_language, _build_keyterm_list, _build_replace_list, DG_DEBUG
from app.services.script_store import script_store
from app.services.multichurch_store import multichurch_store
from app.services.room_reconciler import RoomReconciler
from app.services import google_tts as google_tts_service
from app.latency_probe import LatencyProbe
from app.utils.hangul import strip_ko_particles
from app.utils.translate import (
    _preprocess_source_text,
    is_invalid_translation_output,
    translate_text,
    translate_text_streaming,
    TranslationContext,
)
from app.scripture import detect_scripture_verse
from app.routes import translate as translate_routes  # your existing REST routes
from app.routes import examples as examples_routes
from app.routes import script as script_routes
from app.routes import prompt as prompt_routes
from app.routes import stt_keyterms as stt_keyterms_routes
from app.routes import multichurch as multichurch_routes
from app.routes import auth as auth_routes
from app.routes import billing as billing_routes
from app.routes import admin as admin_routes
from app.routes import sermon_review as sermon_review_routes
from app.routes import pipeline_trace as pipeline_trace_routes
from app.sermon_review.lookup import (
    _similarity as _sermon_similarity,
    get_reviewed_matches,
    get_reviewed_text,
)
from app.sermon_review.progressive_matcher import (
    CommitEvent as PMMCommitEvent,
    DEFAULT_CONFIG as PMM_CONFIG,
    InterimEvent as PMMInterimEvent,
    ClearPreview as PMMClearPreview,
    ConfirmAndAdvanceCursor as PMMConfirmAndAdvanceCursor,
    ReplacePreview as PMMReplacePreview,
    RequestLiveTranslation as PMMRequestLiveTranslation,
    ShowPreview as PMMShowPreview,
    _score_all as _pmm_score_all,
    _search_window as _pmm_search_window,
    advance as pmm_advance,
)
from app.sermon_review.room_state import (
    ProgressiveMatcherRoomState,
    build_room_state as pmm_build_room_state,
)
from app.gemini_pmm import GeminiPMMPipeline, _diag as _pmm_diag
from app.hybrid_deepgram_gemini import (
    HybridSession as HybridDeepgramGeminiSession,
    deepgram_keepalive as _hybrid_deepgram_keepalive,
    run_deepgram_leg as _hybrid_run_deepgram_leg,
)
from dataclasses import replace as _dc_replace
from app.auth.firebase_auth import verify_id_token_value
from app.chunker.ko_chunker import KoChunker
from app.env import ENV
from app.utils.korean_segments import (
    ends_with_standalone_da,
    is_strongly_incomplete_korean_segment,
    join_korean_stt_segments,
)
from app.gemini_live import (
    english_ends_on_sentence_boundary as _english_ends_on_sentence_boundary,
    GEMINI_INPUT_SAMPLE_RATE,
    GEMINI_LIVE_TRANSLATE_MODEL,
    GEMINI_OUTPUT_SAMPLE_RATE,
    GeminiLiveSession,
    HandlerBuffers as GeminiHandlerBuffers,
    Pcm16Downsampler48To16,
    PcmChunkBuffer,
    api_key as gemini_api_key,
    audio_message as gemini_audio_message,
    build_handler_callbacks as build_gemini_handler_callbacks,
    run_recovery_dispatch as run_gemini_recovery_dispatch,
    parse_server_content as parse_gemini_server_content,
    setup_message as gemini_setup_message,
    target_language_code as gemini_target_language_code,
    websocket_url as gemini_websocket_url,
)
from app.security_log import security_event, client_ip as _security_client_ip


import collections as _collections
_failed_segments: _collections.deque = _collections.deque(maxlen=50)


def _safe_append_segment(
    org_id: str,
    room_id: str,
    seq: int,
    korean_text: str,
    english_text: str,
    mode: str,
    match_score: Optional[float],
    timestamp: str,
) -> None:
    # Flush previously failed segments first (best-effort retry)
    while _failed_segments:
        args = _failed_segments[0]
        try:
            multichurch_store.append_translation_segment(*args)
            _failed_segments.popleft()
        except Exception:
            break  # Still failing — retry on next call

    try:
        multichurch_store.append_translation_segment(
            org_id, room_id, seq=seq, korean_text=korean_text,
            english_text=english_text, mode=mode,
            match_score=match_score, timestamp=timestamp,
        )
    except Exception as exc:
        print(f"[SEG] Failed to save segment org={org_id} room={room_id} seq={seq}: {exc}")
        _failed_segments.append(
            (org_id, room_id, seq, korean_text, english_text, mode, match_score, timestamp)
        )


# Global display pacing config (broadcast to display clients)
APP_DISPLAY_SPEED = {"speed": 1.0}
ROOM_IDLE_TIMEOUT_SEC = int(os.getenv("ROOM_IDLE_TIMEOUT_SEC", "900"))  # 15 min
ROOM_MAX_DURATION_SEC = int(os.getenv("ROOM_MAX_DURATION_SEC", "10800"))  # 3 hours
ROOM_SWEEPER_INTERVAL_SEC = int(os.getenv("ROOM_SWEEPER_INTERVAL_SEC", "60"))
ROOM_USAGE_TICK_SEC = int(os.getenv("ROOM_USAGE_TICK_SEC", "300"))  # 5 min
ROOM_RECONCILER_ENABLED = _env_bool("ROOM_RECONCILER_ENABLED", False)
# Default True → identical to prior behavior (sweeper always starts).
# Set to 0/false only in a dev .env to keep a prod-connected local instance
# from touching rooms/usage on real orgs. Prod .env MUST NOT set this.
ROOM_SWEEPER_ENABLED = _env_bool("ROOM_SWEEPER_ENABLED", True)
ROOM_RECONCILER_INTERVAL_SEC = _env_int(
    "ROOM_RECONCILER_INTERVAL_SEC",
    30,
    min_value=5,
    max_value=3600,
)
ROOM_HOST_PRESENCE_GRACE_SEC = _env_int("ROOM_HOST_PRESENCE_GRACE_SEC", 300, min_value=0, max_value=3600)
# Host WebSocket presence is process-local. In Cloud Run, another instance or
# revision can incorrectly see zero hosts while the real producer is active.
ROOM_HOST_PRESENCE_END_ROOMS = False
STT_NO_SPEECH_TIMEOUT_SEC = _env_int("STT_NO_SPEECH_TIMEOUT_SEC", 120, min_value=30, max_value=3600)
# Server-side Google Cloud TTS for the listener page. When enabled, the Deepgram+GPT
# broadcast path synthesizes translated audio and broadcasts it as `translated_audio`
# so listeners hear a high-quality Neural2 voice instead of browser SpeechSynthesis.
LISTENER_SERVER_TTS_ENABLED = _env_bool("LISTENER_TTS_ENABLED", True)
GEMINI_VIEWER_LATENCY_TRACE = _env_bool("GEMINI_VIEWER_LATENCY_TRACE", False)
GEMINI_LIVE_IDLE_FLUSH_MS = _env_int(
    "GEMINI_LIVE_IDLE_FLUSH_MS",
    1000,
    min_value=200,
    max_value=5000,
)
# Bounded grace for mid-sentence idle commits. When the base idle
# window elapses and the English output buffer does not end on a
# sentence boundary, wait this much longer for Gemini's output to
# continue. Hard cap on the total wait = IDLE + GRACE; after that
# we commit whatever is in the buffer (no text is ever held
# indefinitely). Confirmed necessary by the 2026-11-26 replay:
# every mid-sentence final seq 2-16 carried `reason: idle` on the
# backend's `finalization_reason` field.
GEMINI_LIVE_MID_SENTENCE_GRACE_MS = _env_int(
    "GEMINI_LIVE_MID_SENTENCE_GRACE_MS",
    1500,
    min_value=0,
    max_value=5000,
)

# Hybrid Deepgram+Gemini engine. Default OFF so production cannot
# accidentally open two upstream provider sessions per host. Local
# operator test runs set HYBRID_ENGINE_ENABLED=1 in backend/.env.
# The /ws/stt/hybrid-deepgram-gemini endpoint refuses connections
# when this is off.
HYBRID_ENGINE_ENABLED = _env_bool("HYBRID_ENGINE_ENABLED", False)


# _english_ends_on_sentence_boundary lives in app.gemini_live so
# tests can import it without pulling main.py (which transitively
# imports routes/sermon_review and the xlsx stack).
LISTENER_SERVER_TTS_ENGINES = {
    e.strip().lower()
    for e in (os.getenv("LISTENER_TTS_ENGINES") or "deepgram").split(",")
    if e.strip()
}
# Per-(org, room) broadcast voice preference set by the host over WS
# (`set_broadcast_voice` control message). Falls back to the language default
# in google_tts.LANGUAGE_FALLBACKS when a room has no explicit choice.
ROOM_BROADCAST_VOICE: Dict[Tuple[str, str], str] = {}

# Per-(org, room) Audience TTS toggle set by the host over WS
# (`set_audience_tts_enabled`). When False, _broadcast_listener_server_tts
# does not synthesize or broadcast audio for that room — listeners see text
# only. Absence of an entry means "enabled" (opt-out model).
ROOM_AUDIENCE_TTS_DISABLED: Set[Tuple[str, str]] = set()


def _cleanup_room_local_state(org_id: str, room_id: str) -> None:
    """Drop all per-(org, room) module-level state on room end.

    Without this, ROOM_BROADCAST_VOICE and ROOM_AUDIENCE_TTS_DISABLED grow one
    entry per unique room over the process lifetime — small per entry, but
    unbounded across weeks of services. Called from End Service (route) and
    the sweeper's end paths so both explicit and automatic terminations clean
    up uniformly.
    """
    key = (org_id or "", room_id or "")
    if not key[0] or not key[1]:
        return
    ROOM_BROADCAST_VOICE.pop(key, None)
    ROOM_AUDIENCE_TTS_DISABLED.discard(key)
WS_TRANSLATION_LIMITS_ENABLED = not _env_bool("DISABLE_WS_TRANSLATION_LIMITS", False)
WS_TRANSLATION_LIMIT_WINDOW_SECONDS = _env_int("WS_TRANSLATION_LIMIT_WINDOW_SECONDS", 60, min_value=5, max_value=3600)
WS_TRANSLATION_GLOBAL_MAX_REQUESTS_PER_WINDOW = _env_int(
    "WS_TRANSLATION_GLOBAL_MAX_REQUESTS_PER_WINDOW",
    2400,
    min_value=1,
    max_value=1_000_000,
)
WS_TRANSLATION_GLOBAL_MAX_TOKENS_PER_WINDOW = _env_int(
    "WS_TRANSLATION_GLOBAL_MAX_TOKENS_PER_WINDOW",
    1_200_000,
    min_value=100,
    max_value=50_000_000,
)
WS_TRANSLATION_ORG_MAX_REQUESTS_PER_WINDOW = _env_int(
    "WS_TRANSLATION_ORG_MAX_REQUESTS_PER_WINDOW",
    300,
    min_value=1,
    max_value=500_000,
)
WS_TRANSLATION_ORG_MAX_TOKENS_PER_WINDOW = _env_int(
    "WS_TRANSLATION_ORG_MAX_TOKENS_PER_WINDOW",
    150_000,
    min_value=100,
    max_value=20_000_000,
)
WS_TRANSLATION_UID_MAX_REQUESTS_PER_WINDOW = _env_int(
    "WS_TRANSLATION_UID_MAX_REQUESTS_PER_WINDOW",
    180,
    min_value=1,
    max_value=500_000,
)
WS_TRANSLATION_UID_MAX_TOKENS_PER_WINDOW = _env_int(
    "WS_TRANSLATION_UID_MAX_TOKENS_PER_WINDOW",
    90_000,
    min_value=100,
    max_value=20_000_000,
)
WS_TRANSLATION_ANON_MAX_REQUESTS_PER_WINDOW = _env_int(
    "WS_TRANSLATION_ANON_MAX_REQUESTS_PER_WINDOW",
    60,
    min_value=1,
    max_value=500_000,
)
WS_TRANSLATION_ANON_MAX_TOKENS_PER_WINDOW = _env_int(
    "WS_TRANSLATION_ANON_MAX_TOKENS_PER_WINDOW",
    30_000,
    min_value=100,
    max_value=20_000_000,
)
WS_TRANSLATION_PROMPT_TOKEN_OVERHEAD = _env_int(
    "WS_TRANSLATION_PROMPT_TOKEN_OVERHEAD",
    220,
    min_value=0,
    max_value=10_000,
)
ORG_PROMPT_WS_CACHE_TTL_SEC = _env_int("ORG_PROMPT_WS_CACHE_TTL_SEC", 10, min_value=0, max_value=300)
_tx_window_lock = Lock()
_tx_window_entries: dict[str, deque[dict[str, float]]] = {}

# 16-bit PCM @ 48 kHz: 48000 samples/s × 2 bytes/sample = 96000 bytes/s
_DEEPGRAM_BYTES_PER_SECOND = 96000
_OPENAI_REALTIME_TRANSLATE_BYTES_PER_SECOND = 96000
_GEMINI_LIVE_TRANSLATE_BYTES_PER_SECOND = 96000
OPENAI_REALTIME_TRANSLATE_MODEL = os.getenv("OPENAI_REALTIME_TRANSLATE_MODEL", "gpt-realtime-translate")
OPENAI_REALTIME_TRANSLATE_URL = (
    "wss://api.openai.com/v1/realtime/translations"
    f"?model={OPENAI_REALTIME_TRANSLATE_MODEL}"
)
_room_sweeper_task: asyncio.Task | None = None
_room_reconciler_task: asyncio.Task | None = None
_room_reconciler: RoomReconciler | None = None

# Per-IP concurrent connection limit for unauthenticated /ws/translate viewers.
# Prevents a single IP from exhausting the connection manager.
_WS_VIEWER_MAX_CONNS_PER_IP = _env_int("WS_VIEWER_MAX_CONNS_PER_IP", 20, min_value=1, max_value=500)
_ws_viewer_ip_conns: dict[str, int] = {}
_ws_viewer_ip_lock = Lock()


# Localhost-only defaults — used in local development when no env var is set.
# Raw IP addresses are intentionally excluded: browsers treat http://127.0.0.1
# as a distinct origin from http://localhost, and IP-based CORS origins are
# harder to reason about and unnecessary for dev workflows.
_DEFAULT_CORS_ALLOW_ORIGINS = (
    "http://localhost:3000",
    "http://localhost:5173",
)

# Cloud Run always sets K_SERVICE; use it to detect a production deployment.
_IS_PRODUCTION = bool(os.getenv("K_SERVICE") or (os.getenv("APP_ENV") or "").lower() == "production")


def _split_csv(raw: str) -> list[str]:
    return [part.strip() for part in (raw or "").split(",") if part and part.strip()]


_IP_HOST_RE = re.compile(r"^(\d{1,3}\.){3}\d{1,3}(:\d+)?$|^\[?[0-9a-fA-F:]+\]?(:\d+)?$")


def _normalize_origin(raw_origin: str) -> Optional[str]:
    token = (raw_origin or "").strip()
    if not token:
        return None
    if token == "*":
        print("[CORS] ignoring wildcard origin '*'; configure explicit origins in CORS_ALLOW_ORIGINS")
        return None
    parsed = urlsplit(token)
    if parsed.scheme not in {"http", "https"}:
        return None
    if not parsed.netloc:
        return None
    if parsed.path not in {"", "/"}:
        return None
    if parsed.query or parsed.fragment:
        return None
    # Reject raw IP addresses (including loopback) as CORS origins in production.
    # In development the default list only uses "localhost", so this only blocks
    # someone explicitly adding an IP to CORS_ALLOW_ORIGINS in production.
    if _IS_PRODUCTION and _IP_HOST_RE.match(parsed.netloc):
        print(
            f"[CORS] ignoring IP-address origin '{token}' in production; "
            "configure a hostname in CORS_ALLOW_ORIGINS"
        )
        return None
    return f"{parsed.scheme}://{parsed.netloc}"


def _resolve_cors_allow_origins() -> list[str]:
    raw_csv = (os.getenv("CORS_ALLOW_ORIGINS") or os.getenv("CORS_ALLOWED_ORIGINS") or "").strip()
    origins_raw: list[str] = []
    if raw_csv:
        origins_raw.extend(_split_csv(raw_csv))
    for legacy_name in ("FRONTEND_ORIGIN", "FRONTEND_URL"):
        token = (os.getenv(legacy_name) or "").strip()
        if token:
            origins_raw.append(token)
    if not origins_raw:
        if _IS_PRODUCTION:
            print(
                "[CORS] CORS_ALLOW_ORIGINS is not configured in production; "
                "starting with an empty browser allow-list"
            )
            return []
        origins_raw.extend(_DEFAULT_CORS_ALLOW_ORIGINS)

    seen: set[str] = set()
    resolved: list[str] = []
    for candidate in origins_raw:
        normalized = _normalize_origin(candidate)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        resolved.append(normalized)
    if not resolved:
        if _IS_PRODUCTION:
            print(
                "[CORS] no valid production CORS origins configured; "
                "starting with an empty browser allow-list"
            )
            return []
        raise RuntimeError("No valid CORS origins configured. Set CORS_ALLOW_ORIGINS to explicit http(s) origins.")
    return resolved

# ------------------------------------------------------------------------------
# ONE app only
# ------------------------------------------------------------------------------
app = FastAPI(
    title="Real-Time Translation Backend",
    version="1.0.0",
    docs_url=None if _IS_PRODUCTION else "/docs",
    redoc_url=None if _IS_PRODUCTION else "/redoc",
    openapi_url=None if _IS_PRODUCTION else "/openapi.json",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_resolve_cors_allow_origins(),
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept", "Origin"],
)


@app.middleware("http")
async def add_security_headers(request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    response.headers.setdefault("Cache-Control", "no-store")
    return response


# Security events logged:
#   401 — authentication failure (bad/missing token)
#   403 — authorization failure (authenticated but no permission)
#   422 — validation failure (malformed request body / path param)
#   429 — rate limit hit
_SECURITY_LOG_STATUSES = {401, 403, 422, 429}


@app.middleware("http")
async def log_security_events(request, call_next):
    response = await call_next(request)
    if response.status_code in _SECURITY_LOG_STATUSES:
        security_event(
            "http_security_response",
            status=response.status_code,
            method=request.method,
            path=request.url.path,
            ip=_security_client_ip(request),
        )
    return response

# Keep your existing HTTP routes under /api
app.include_router(translate_routes.router, prefix="/api")
app.include_router(examples_routes.router, prefix="/api")
app.include_router(script_routes.router, prefix="/api")
app.include_router(prompt_routes.router, prefix="/api")
app.include_router(stt_keyterms_routes.router, prefix="/api")
app.include_router(multichurch_routes.router, prefix="/api")
app.include_router(auth_routes.router, prefix="/api")
app.include_router(billing_routes.router, prefix="/api")
app.include_router(admin_routes.router, prefix="/api")
app.include_router(sermon_review_routes.router, prefix="/api")
app.include_router(pipeline_trace_routes.router, prefix="/api")

@app.get("/")
def root():
    return {
        "ok": True,
        "msg": "server is live",
        "revision": os.getenv("K_REVISION") or "",
        "deploymentConfigVersion": "live-viewer-capacity-v1",
        "roomConfig": {
            "idleTimeoutSec": ROOM_IDLE_TIMEOUT_SEC,
            "maxDurationSec": ROOM_MAX_DURATION_SEC,
            "usageTickSec": ROOM_USAGE_TICK_SEC,
            "hostPresenceGraceSec": ROOM_HOST_PRESENCE_GRACE_SEC,
            "hostPresenceEndRooms": ROOM_HOST_PRESENCE_END_ROOMS,
        },
    }


def _clean_token(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    txt = str(raw).strip()
    return txt or None


def _estimate_translation_tokens(source_text: str) -> int:
    clean = " ".join((source_text or "").split())
    if not clean:
        return 0
    ascii_chars = sum(1 for ch in clean if ord(ch) < 128)
    non_ascii_chars = max(0, len(clean) - ascii_chars)
    source_tokens = max(1, (ascii_chars // 4) + int(non_ascii_chars * 1.4))
    target_tokens = max(8, int(source_tokens * 1.2))
    estimated = source_tokens + target_tokens + WS_TRANSLATION_PROMPT_TOKEN_OVERHEAD
    return max(64, estimated)


def _tx_scope_limits(org_id: Optional[str], host_uid: Optional[str]) -> list[tuple[str, int, int]]:
    clean_org = _clean_token(org_id)
    clean_uid = _clean_token(host_uid)
    scopes: list[tuple[str, int, int]] = [
        (
            "__global__",
            WS_TRANSLATION_GLOBAL_MAX_REQUESTS_PER_WINDOW,
            WS_TRANSLATION_GLOBAL_MAX_TOKENS_PER_WINDOW,
        )
    ]
    if clean_org:
        scopes.append(
            (
                f"org:{clean_org}",
                WS_TRANSLATION_ORG_MAX_REQUESTS_PER_WINDOW,
                WS_TRANSLATION_ORG_MAX_TOKENS_PER_WINDOW,
            )
        )
    elif clean_uid:
        scopes.append(
            (
                f"uid:{clean_uid}",
                WS_TRANSLATION_UID_MAX_REQUESTS_PER_WINDOW,
                WS_TRANSLATION_UID_MAX_TOKENS_PER_WINDOW,
            )
        )
    else:
        scopes.append(
            (
                "__anon__",
                WS_TRANSLATION_ANON_MAX_REQUESTS_PER_WINDOW,
                WS_TRANSLATION_ANON_MAX_TOKENS_PER_WINDOW,
            )
        )
    return scopes


def _prune_tx_entries(entries: deque[dict[str, float]], now: float) -> None:
    cutoff = now - float(WS_TRANSLATION_LIMIT_WINDOW_SECONDS)
    while entries and float(entries[0].get("ts", 0.0)) <= cutoff:
        entries.popleft()


def _window_tokens(entries: deque[dict[str, float]]) -> int:
    total = 0
    for row in entries:
        total += int(row.get("tokens", 0.0) or 0.0)
    return max(0, total)


def _reserve_translation_budget(
    *,
    org_id: Optional[str],
    host_uid: Optional[str],
    source_text: str,
) -> tuple[list[tuple[str, dict[str, float]]] | None, dict[str, Any] | None]:
    if not WS_TRANSLATION_LIMITS_ENABLED:
        return [], None
    est_tokens = _estimate_translation_tokens(source_text)
    now = time.monotonic()
    scopes = _tx_scope_limits(org_id, host_uid)
    with _tx_window_lock:
        for scope_key, req_limit, token_limit in scopes:
            bucket = _tx_window_entries.setdefault(scope_key, deque())
            _prune_tx_entries(bucket, now)
            req_used = len(bucket)
            token_used = _window_tokens(bucket)
            if req_used >= req_limit:
                return None, {
                    "reason": "translation_rate_limited",
                    "kind": "requests",
                    "scope": scope_key,
                    "used": req_used,
                    "limit": req_limit,
                    "windowSeconds": WS_TRANSLATION_LIMIT_WINDOW_SECONDS,
                    "estimatedTokens": est_tokens,
                }
            if token_used + est_tokens > token_limit:
                return None, {
                    "reason": "translation_rate_limited",
                    "kind": "tokens",
                    "scope": scope_key,
                    "used": token_used,
                    "limit": token_limit,
                    "windowSeconds": WS_TRANSLATION_LIMIT_WINDOW_SECONDS,
                    "estimatedTokens": est_tokens,
                }
        reservations: list[tuple[str, dict[str, float]]] = []
        for scope_key, _, _ in scopes:
            bucket = _tx_window_entries.setdefault(scope_key, deque())
            entry = {"ts": now, "tokens": float(est_tokens)}
            bucket.append(entry)
            reservations.append((scope_key, entry))
        return reservations, None


def _settle_translation_budget(
    reservations: list[tuple[str, dict[str, float]]] | None,
    *,
    actual_tokens: int,
) -> None:
    if reservations is None:
        return
    normalized = max(0, int(actual_tokens or 0))
    if not reservations:
        return
    with _tx_window_lock:
        for _, entry in reservations:
            entry["tokens"] = float(normalized)


def _rate_limit_meta(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "fail_open": True,
        "reason": "translation_rate_limited",
        "provider": "openai",
        "limit_kind": payload.get("kind"),
        "limit_scope": payload.get("scope"),
        "limit_window_seconds": payload.get("windowSeconds"),
        "limit_used": payload.get("used"),
        "limit": payload.get("limit"),
        "estimated_tokens": payload.get("estimatedTokens"),
    }


async def _broadcast_listener_server_tts(
    org_id: str,
    room_id: str,
    text: str,
    target_lang: str,
    engine: str,
    *,
    voice: Optional[str] = None,
) -> None:
    """Synthesize `text` with Google Cloud TTS (LINEAR16 24k) and broadcast the
    audio to listeners as a `translated_audio` message (matching Gemini's shape).

    Fire-and-forget from the caller: text broadcast happens first, then this
    schedules the audio. Listeners handle `translated_audio` via
    `onTranslatedAudio → enqueuePcmAudio` and suppress SpeechSynthesis when
    native audio arrives.
    """
    if not LISTENER_SERVER_TTS_ENABLED:
        return
    if engine and engine.lower() not in LISTENER_SERVER_TTS_ENGINES:
        return
    if not org_id or not room_id or not text or not text.strip():
        return
    # Host opted out of Audience TTS for this room — skip synth + broadcast.
    if (org_id, room_id) in ROOM_AUDIENCE_TTS_DISABLED:
        return
    # Voice priority: explicit param → per-room preference (set by host over WS) → default.
    room_voice = ROOM_BROADCAST_VOICE.get((org_id, room_id))
    effective_voice = voice or room_voice
    try:
        audio_bytes, meta = await google_tts_service.synthesize_async(
            text,
            language=target_lang,
            voice=effective_voice,
            output_format="linear16",
        )
    except Exception as exc:
        print(f"[LISTENER_TTS][synth-error] engine={engine} org={org_id} room={room_id} err={exc}")
        return
    try:
        import base64 as _b64
        message = {
            "type": "translated_audio",
            "provider": "google",
            "engine": "google-cloud-tts",
            "encoding": meta.get("encoding") or "pcm_s16le",
            "sampleRate": int(meta.get("sample_rate_hz") or google_tts_service.LINEAR16_SAMPLE_RATE_HZ),
            "channels": 1,
            "data": _b64.b64encode(audio_bytes).decode("ascii"),
            "voice": meta.get("voice_name"),
            "lang": meta.get("language_code"),
        }
        await manager.broadcast_room(org_id, room_id, message)
    except Exception as exc:
        print(f"[LISTENER_TTS][broadcast-error] engine={engine} org={org_id} room={room_id} err={exc}")


async def _translate_text_guarded(
    source_text: str,
    source_lang: str,
    target_lang: str,
    *,
    org_id: Optional[str],
    host_uid: Optional[str],
    ctx: Optional[TranslationContext],
    update_ctx: bool = True,
    custom_prompt: Optional[str] = None,
    service_prompt: Optional[str] = None,
    compact_prompt: bool = False,
    script_examples: Optional[list] = None,
    script_glossary: Optional[list] = None,
    max_tokens: Optional[int] = None,
    out_usage: Optional[dict] = None,
    model_override: Optional[str] = None,
) -> tuple[str, Optional[dict[str, Any]]]:
    reservations, blocked = _reserve_translation_budget(org_id=org_id, host_uid=host_uid, source_text=source_text)
    if blocked is not None:
        print(
            "[TX][rate_limit] blocked",
            blocked.get("scope"),
            blocked.get("kind"),
            f"used={blocked.get('used')}",
            f"limit={blocked.get('limit')}",
        )
        return "", _rate_limit_meta(blocked)
    usage: dict[str, Any] = {}
    retry_usage: dict[str, Any] = {}
    try:
        translated = await translate_text(
            source_text,
            source_lang,
            target_lang,
            ctx=ctx,
            update_ctx=update_ctx,
            custom_prompt=custom_prompt,
            service_prompt=service_prompt,
            compact_prompt=compact_prompt,
            script_examples=script_examples,
            script_glossary=script_glossary,
            org_id=org_id,
            max_tokens=max_tokens,
            usage_out=usage,
            model_override=model_override,
        )
        source_primary = _normalize_lang(source_lang, "ko")
        target_primary = _normalize_lang(target_lang, "en")
        mismatch = (
            source_primary != target_primary
            and bool(usage.get("failOpen"))
            and str(usage.get("errorMessage") or "") == "target_language_mismatch"
        )
        if mismatch:
            print(
                "[TX][target-language-retry]",
                f"source={source_primary}",
                f"target={target_primary}",
                f"text={source_text[:120]!r}",
            )
            translated = await translate_text(
                source_text,
                source_lang,
                target_lang,
                ctx=ctx,
                update_ctx=update_ctx,
                custom_prompt=custom_prompt,
                service_prompt=service_prompt,
                compact_prompt=True,
                script_examples=script_examples,
                script_glossary=script_glossary,
                org_id=org_id,
                max_tokens=max_tokens,
                usage_out=retry_usage,
                model_override=model_override,
                strict_target_only=True,
            )
            for key in ("promptTokens", "completionTokens", "totalTokens"):
                usage[key] = int(usage.get(key) or 0) + int(retry_usage.get(key) or 0)
            usage.pop("failOpen", None)
            usage.pop("errorMessage", None)
            for key, value in retry_usage.items():
                if key not in {"promptTokens", "completionTokens", "totalTokens"}:
                    usage[key] = value
            usage["targetLanguageRetry"] = True
    finally:
        _settle_translation_budget(reservations, actual_tokens=int(usage.get("totalTokens") or 0))
    source_primary = _normalize_lang(source_lang, "ko")
    target_primary = _normalize_lang(target_lang, "en")
    if source_primary != target_primary and bool(usage.get("failOpen")):
        error_message = str(usage.get("errorMessage") or "translation_failed")
        return "", _fail_open_meta(RuntimeError(error_message))
    if is_invalid_translation_output(translated, source_lang, target_lang):
        return "", {
            "fail_open": True,
            "reason": "target_language_mismatch",
            "code": "target_language_mismatch",
            "provider": "translation_guardrail",
            "message": "Suppressed Korean text in English translation output.",
        }
    if out_usage is not None:
        out_usage.update(usage)
    return translated, None


async def _translate_streaming_guarded(
    source_text: str,
    source_lang: str,
    target_lang: str,
    *,
    org_id: Optional[str],
    host_uid: Optional[str],
    ctx: Optional[TranslationContext],
    update_ctx: bool = True,
    custom_prompt: Optional[str] = None,
    service_prompt: Optional[str] = None,
    script_examples: Optional[list] = None,
    script_glossary: Optional[list] = None,
    on_token: Callable[[str], Awaitable[None]],
) -> tuple[str, Optional[dict[str, Any]]]:
    """Budget-guarded streaming translation. Emits tokens only after validation."""
    reservations, blocked = _reserve_translation_budget(
        org_id=org_id, host_uid=host_uid, source_text=source_text
    )
    if blocked is not None:
        return "", _rate_limit_meta(blocked)
    usage: dict[str, Any] = {}
    assembled = ""
    try:
        async for token in translate_text_streaming(
            source_text,
            source_lang,
            target_lang,
            ctx=ctx,
            update_ctx=update_ctx,
            custom_prompt=custom_prompt,
            service_prompt=service_prompt,
            script_examples=script_examples,
            script_glossary=script_glossary,
            org_id=org_id,
            usage_out=usage,
        ):
            assembled += token
    finally:
        _settle_translation_budget(
            reservations, actual_tokens=int(usage.get("totalTokens") or 0)
        )
    if usage.get("failOpen"):
        first_error = str(usage.get("errorMessage") or "translation_failed")
        print(f"[TX][stream][retry] reason={first_error[:120]}")
        retry_text, retry_meta = await _translate_text_guarded(
            source_text,
            source_lang,
            target_lang,
            org_id=org_id,
            host_uid=host_uid,
            ctx=ctx,
            update_ctx=update_ctx,
            custom_prompt=custom_prompt,
            service_prompt=service_prompt,
            compact_prompt=False,
            script_examples=script_examples,
            script_glossary=script_glossary,
        )
        if retry_text:
            await on_token(retry_text)
            print("[TX][stream][retry-success]")
            return retry_text, None
        meta = retry_meta or _fail_open_meta(RuntimeError(first_error))
        meta["retry_attempted"] = True
        return "", meta
    # Use the post-processed text (unmasked glossary, guardrails applied) that
    # translate_text_streaming stores in usage_out after the loop completes.
    translated = usage.get("finalText") or assembled
    if translated:
        await on_token(translated)
    return translated, None


def _resolve_room_context(
    *,
    org_id: Optional[str],
    room_id: Optional[str],
    service_key: Optional[str],
    church_slug: Optional[str],
) -> tuple[Optional[str], Optional[str]]:
    org = _clean_token(org_id)
    room = _clean_token(room_id)
    service = _clean_token(service_key)
    slug = _clean_token(church_slug)
    if org and room:
        return org, room

    if org and service:
        active = multichurch_store.get_active_room(org, service)
        if active:
            return org, active

    if slug and service:
        resolved = multichurch_store.resolve_service(slug=slug, service_key=service)
        if resolved and resolved.get("orgId") and resolved.get("activeRoomId"):
            return str(resolved["orgId"]), str(resolved["activeRoomId"])
    return org, None


def _prompt_overrides_for_org(org_id: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    clean_org_id = _clean_token(org_id)
    if not clean_org_id:
        return None, None
    try:
        data = multichurch_store.get_org_prompt_for_translation(clean_org_id) or {}
    except Exception:
        return "", ""
    return str(data.get("prompt") or ""), str(data.get("service_prompt") or "")


def _context_from_query_params(query_params) -> dict[str, Optional[str]]:
    org_id = _clean_token(query_params.get("orgId") or query_params.get("org_id"))
    room_id = _clean_token(query_params.get("roomId") or query_params.get("room_id"))
    service_key = _clean_token(query_params.get("serviceKey") or query_params.get("service_key"))
    church_slug = _clean_token(query_params.get("churchSlug") or query_params.get("church_slug") or query_params.get("slug"))
    role = _clean_token(query_params.get("role"))
    host_token = _clean_token(query_params.get("hostToken") or query_params.get("host_token") or query_params.get("token"))
    host_uid = _clean_token(query_params.get("hostUid") or query_params.get("host_uid") or query_params.get("uid"))
    id_token = _clean_token(query_params.get("idToken") or query_params.get("id_token"))
    return {
        "orgId": org_id,
        "roomId": room_id,
        "serviceKey": service_key,
        "churchSlug": church_slug,
        "role": role,
        "hostToken": host_token,
        "hostUid": host_uid,
        "idToken": id_token,
    }


def _host_claims_from_payload(payload: dict[str, Any], base_ctx: dict[str, Optional[str]]) -> tuple[Optional[str], Optional[str], Optional[str]]:
    host_token = _clean_token(
        payload.get("hostToken")
        or payload.get("host_token")
        or payload.get("token")
        or base_ctx.get("hostToken")
    )
    host_uid = _clean_token(
        payload.get("hostUid")
        or payload.get("host_uid")
        or payload.get("uid")
        or base_ctx.get("hostUid")
    )
    id_token = _clean_token(
        payload.get("idToken")
        or payload.get("id_token")
        or base_ctx.get("idToken")
    )
    return host_uid, host_token, id_token


def _uid_from_id_token(raw_token: Optional[str]) -> Optional[str]:
    token = _clean_token(raw_token)
    if not token:
        return None
    try:
        user = verify_id_token_value(token)
    except Exception:
        return None
    return _clean_token(user.uid) if user else None


_PMM_TAIL_EXTRACT_MIN_OVERFLOW_RATIO = 1.05
_PMM_TAIL_EXTRACT_MIN_CHARS = 3
_PMM_TAIL_EXTRACT_MIN_PREFIX_SIM = 0.70
_PMM_TAIL_TERMINATOR_RE = re.compile(r'[.!?。？！…]["\'”’」』]?\s+')


def _pmm_extract_tail_after_commit(
    committed_text: str, segment_original: str
) -> str:
    """When a PMM-confirmed commit contains MORE Korean than the confirmed
    segment's original text (Deepgram merged the next short segment into
    the same output — the "주께서" pattern from 2026-08-22), return the
    trailing portion that goes beyond the segment.

    Empty string when no meaningful overflow exists. Splits candidates at
    sentence terminators (.!?。？！… optionally followed by a closing quote)
    and picks the prefix with the highest similarity to segment_original.
    The returned tail can be re-injected into PMM as a fresh InterimEvent
    so the absorbed segment gets its own preview cycle.
    """
    if not committed_text or not segment_original:
        return ""
    committed_stripped = "".join(committed_text.split())
    segment_stripped = "".join(segment_original.split())
    if not segment_stripped:
        return ""
    if len(committed_stripped) < len(segment_stripped) * _PMM_TAIL_EXTRACT_MIN_OVERFLOW_RATIO:
        return ""

    split_positions = [m.end() for m in _PMM_TAIL_TERMINATOR_RE.finditer(committed_text)]
    if not split_positions:
        return ""

    best_pos: Optional[int] = None
    best_score = 0.0
    for pos in split_positions:
        prefix = committed_text[:pos].strip()
        if not prefix:
            continue
        score = _sermon_similarity(prefix, segment_original)
        if score > best_score:
            best_score = score
            best_pos = pos

    if best_pos is None or best_score < _PMM_TAIL_EXTRACT_MIN_PREFIX_SIM:
        return ""

    tail = committed_text[best_pos:].strip()
    if len(tail) < _PMM_TAIL_EXTRACT_MIN_CHARS:
        return ""
    return tail


def _try_reload_sermon(
    org_id: str,
    *,
    room_id: Optional[str] = None,
    service_key: Optional[str] = None,
    service_date: Optional[str] = None,
) -> bool:
    """
    Load the correct sermon into script_store for this room.
    Keyed by room_id when provided (service-isolation).
    Falls back to org-latest for legacy orgs with no service-specific sermon.
    Returns True if pairs were loaded, False otherwise. Never raises.
    """
    try:
        # If room_id given, check if already loaded for this room
        if room_id:
            count, _, _ = script_store.stats(room_id=room_id)
            if count > 0:
                return True
        else:
            count, _, _ = script_store.stats(org_id=org_id)
            if count > 0:
                return True

        doc = None
        resolved_service_date = (service_date or "").strip() or None
        # 1. Try service-specific published sermon (preferred)
        if service_key:
            if not resolved_service_date:
                try:
                    service_rows = multichurch_store.list_services_by_org_id(org_id) or []
                    for row in service_rows:
                        if str(row.get("serviceKey") or "").strip() == service_key:
                            candidate = str(row.get("publishedSermonDate") or "").strip()
                            if candidate:
                                resolved_service_date = candidate
                            break
                except Exception:
                    resolved_service_date = None

            if resolved_service_date:
                doc = multichurch_store.get_published_sermon(org_id, service_key, resolved_service_date)

            if not doc and service_date and resolved_service_date != service_date:
                logger.warning(
                    "no published sermon for %s/%s/%s, falling back to org-latest",
                    org_id, service_key, service_date,
                )

        # 2. Fall back to org-latest (legacy orgs / single-service orgs)
        if not doc:
            doc = multichurch_store.get_latest_sermon_pairs(org_id)

        if not doc or not doc.get("pairs"):
            return False

        # Re-check after Firestore round-trip
        if room_id:
            count, _, _ = script_store.stats(room_id=room_id)
        else:
            count, _, _ = script_store.stats(org_id=org_id)
        if count > 0:
            return True

        script_store.load(
            doc["pairs"],
            doc.get("threshold"),
            room_id=room_id,
            org_id=org_id if not room_id else None,
        )
        logger.info(
            "sermon loaded for room %s (%d pairs, service=%s, date=%s)",
            room_id or org_id, len(doc["pairs"]), service_key or "n/a", resolved_service_date or service_date or "n/a",
        )
        return True
    except Exception:
        return False


def _can_host(org_id: Optional[str], *, host_uid: Optional[str], host_token: Optional[str]) -> bool:
    clean_org = _clean_token(org_id)
    if not clean_org:
        return False
    try:
        return bool(
            multichurch_store.authorize_host(
                clean_org,
                host_uid=_clean_token(host_uid),
                host_token=_clean_token(host_token),
            )
        )
    except Exception:
        return False


_spend_alert_sent: dict[str, str] = {}  # key: "openai-YYYYMM" / "deepgram-YYYYMM" → "sent"
_SPEND_ALERT_CHECK_INTERVAL = 3600  # 1 hour
_spend_alert_last_check: float = 0.0


def _check_spend_alerts() -> None:
    global _spend_alert_last_check
    now = time.time()
    if now - _spend_alert_last_check < _SPEND_ALERT_CHECK_INTERVAL:
        return
    _spend_alert_last_check = now
    try:
        from app.services.email_service import send_spend_alert_email
        cfg = multichurch_store.get_platform_config()
        alert_email = str(cfg.get("spendAlertEmail") or "").strip()
        openai_threshold = float(cfg.get("spendAlertOpenaiThresholdUsd") or 0)
        deepgram_threshold = float(cfg.get("spendAlertDeepgramThresholdUsd") or 0)
        if not alert_email or (openai_threshold <= 0 and deepgram_threshold <= 0):
            return
        usage = multichurch_store.get_platform_usage_summary()
        period_key = usage.get("periodKey", "")
        openai_spend = float((usage.get("liveTranslation") or {}).get("estimatedUsd") or 0) + \
                       float((usage.get("sermonPrep") or {}).get("estimatedUsd") or 0)
        deepgram_spend = float((usage.get("deepgram") or {}).get("estimatedUsd") or 0)

        if openai_threshold > 0 and openai_spend >= openai_threshold:
            alert_key = f"openai-{period_key}"
            if _spend_alert_sent.get(alert_key) != "sent":
                send_spend_alert_email(
                    to=alert_email,
                    provider="OpenAI",
                    spend_usd=openai_spend,
                    threshold_usd=openai_threshold,
                    period_key=period_key,
                )
                _spend_alert_sent[alert_key] = "sent"
                print(f"[SPEND_ALERT] OpenAI alert sent spend={openai_spend:.4f} threshold={openai_threshold}")

        if deepgram_threshold > 0 and deepgram_spend >= deepgram_threshold:
            alert_key = f"deepgram-{period_key}"
            if _spend_alert_sent.get(alert_key) != "sent":
                send_spend_alert_email(
                    to=alert_email,
                    provider="Deepgram",
                    spend_usd=deepgram_spend,
                    threshold_usd=deepgram_threshold,
                    period_key=period_key,
                )
                _spend_alert_sent[alert_key] = "sent"
                print(f"[SPEND_ALERT] Deepgram alert sent spend={deepgram_spend:.4f} threshold={deepgram_threshold}")
    except Exception as exc:
        print(f"[SPEND_ALERT] check failed: {exc}")


async def _room_sweeper_loop() -> None:
    def _timestamp_age_seconds(value: Any) -> Optional[float]:
        try:
            import datetime as _dt
            if not isinstance(value, _dt.datetime):
                return None
            now = _dt.datetime.now(tz=value.tzinfo) if value.tzinfo else _dt.datetime.utcnow()
            return max(0.0, (now - value).total_seconds())
        except Exception:
            return None

    while True:
        try:
            await asyncio.sleep(max(15, ROOM_SWEEPER_INTERVAL_SEC))
            # Offload the synchronous Firestore queries to a worker
            # thread. The google-api-core retry layer uses blocking
            # time.sleep for backoff; without run_in_executor those
            # sleeps run on the asyncio event loop and freeze the
            # whole server (observed 2026-11-27 when the Firestore
            # emulator was unreachable). lambdas (not functools.partial)
            # so the structural assertions in test_startup_safety.py
            # still see the direct call sites.
            loop = asyncio.get_running_loop()
            candidate_rooms = await loop.run_in_executor(
                None,
                lambda: multichurch_store.stale_live_rooms(
                    idle_seconds=max(60, ROOM_IDLE_TIMEOUT_SEC),
                    max_duration_seconds=max(600, ROOM_MAX_DURATION_SEC),
                ),
            )
            candidate_rooms.extend(
                await loop.run_in_executor(
                    None,
                    lambda: multichurch_store.enforce_live_usage_caps(
                        tick_seconds=max(60, ROOM_USAGE_TICK_SEC),
                    ),
                )
            )
            seen_room_keys = {
                (_clean_token(room.get("orgId")) or "", _clean_token(room.get("roomId")) or "")
                for room in candidate_rooms
            }
            if ROOM_HOST_PRESENCE_GRACE_SEC > 0 and ROOM_HOST_PRESENCE_END_ROOMS:
                live = await asyncio.get_running_loop().run_in_executor(
                    None, multichurch_store.live_rooms
                )
                for room in live:
                    org_id = _clean_token(room.get("orgId"))
                    room_id = _clean_token(room.get("roomId"))
                    if not org_id or not room_id:
                        continue
                    audio_age = _timestamp_age_seconds(room.get("lastAudioAt") or room.get("startedAt"))
                    # Cloud Run can run multiple backend instances. Host WebSocket presence
                    # is in-memory per instance, while lastAudioAt is shared in Firestore.
                    # Do not let an instance without the producer socket end a room that
                    # another instance is actively receiving audio for.
                    if audio_age is not None and audio_age < max(ROOM_HOST_PRESENCE_GRACE_SEC, ROOM_IDLE_TIMEOUT_SEC):
                        manager.note_room_host_activity(org_id, room_id)
                        continue
                    elapsed = manager.note_room_host_absence(org_id, room_id)
                    room_key = (org_id, room_id)
                    if room_key in seen_room_keys:
                        continue
                    if elapsed >= ROOM_HOST_PRESENCE_GRACE_SEC:
                        candidate_rooms.append({"orgId": org_id, "roomId": room_id, "reason": "host_absent"})
                        seen_room_keys.add(room_key)
            for room in candidate_rooms:
                org_id = _clean_token(room.get("orgId"))
                room_id = _clean_token(room.get("roomId"))
                reason = _clean_token(room.get("reason")) or "idle_timeout"
                if not org_id or not room_id:
                    continue
                if reason == "host_absent":
                    print(
                        f"[ROOM_SWEEPER] skipped host_absent cleanup "
                        f"org={org_id} room={room_id}"
                    )
                    manager.note_room_host_activity(org_id, room_id)
                    continue
                host_count = manager.room_host_count(org_id, room_id)
                print(
                    f"[ROOM_SWEEPER] ending room org={org_id} room={room_id} "
                    f"reason={reason} host_count={host_count}"
                )
                # For the idle_timeout path, pass require_idle_seconds so
                # end_room's transaction/lock rechecks `lastAudioAt` before
                # committing. This prevents the stale-read termination race
                # where the sweeper read the room 30–60s ago and audio has
                # since resumed. Other reasons (max_duration,
                # trial_expired, monthly_limit_reached) have authoritative
                # signals independent of lastAudioAt and must NOT gain
                # this recheck — see resource-cleanup-audit §4a.2 and
                # Track 1 plan PR-T1-B.
                require_idle_seconds = max(60, ROOM_IDLE_TIMEOUT_SEC) if reason == "idle_timeout" else None
                try:
                    result = multichurch_store.end_room(
                        org_id,
                        room_id,
                        reason=reason,
                        require_idle_seconds=require_idle_seconds,
                    )
                    if result.get("skipped"):
                        # Race won by the host: audio arrived between the
                        # sweeper's read and the transaction body. Do NOT
                        # run external cleanup effects — the room is still
                        # healthy.
                        print(
                            f"[ROOM_SWEEPER] idle termination aborted "
                            f"org={org_id} room={room_id} "
                            f"skipped={result.get('skipped')} "
                            f"idleSeconds={result.get('idleSeconds')} "
                            f"requiredIdleSeconds={result.get('requiredIdleSeconds')}"
                        )
                        continue
                    if result.get("alreadyEnded"):
                        # Do NOT skip socket/state cleanup here — the previous
                        # end_room call may have flipped Firestore but failed
                        # partway through cleanup (Redis publish, close_room_*
                        # timeouts, etc.). Continuing lets this sweep repair
                        # whatever the previous attempt missed. Billing is
                        # already booked in Firestore so re-running is safe.
                        print(f"[ROOM_SWEEPER] room already ended — running idempotent cleanup org={org_id} room={room_id}")
                except ValueError:
                    continue
                except Exception as exc:
                    print(f"[ROOM_SWEEPER] end_room failed org={org_id} room={room_id} err={exc}")
                    continue
                try:
                    await manager.broadcast_room(
                        org_id,
                        room_id,
                        {
                            "type": "STATUS",
                            "orgId": org_id,
                            "roomId": room_id,
                            "roomStatus": "ended",
                            "viewerCount": 0,
                            "reason": reason,
                            "message": (
                                "Trial minutes exhausted. Upgrade to continue."
                                if reason == "trial_expired"
                                else (
                                    "Monthly limit reached. Please contact your admin."
                                    if reason == "monthly_limit_reached"
                                    else ("Host disconnected. Broadcast ended." if reason == "host_absent" else None)
                                )
                            ),
                        },
                    )
                except Exception:
                    pass
                try:
                    await manager.close_room_listeners(org_id, room_id, reason="room_ended")
                except Exception:
                    pass
                try:
                    await manager.close_room_hosts(org_id, room_id, reason="room_ended")
                except Exception:
                    pass
                manager.forget_room(org_id, room_id)
                _cleanup_room_local_state(org_id, room_id)
            _check_spend_alerts()
        except asyncio.CancelledError:
            break
        except Exception as exc:
            print(f"[ROOM_SWEEPER] loop error: {exc}")


# Removed: _cleanup_live_rooms_on_startup.
# The prior implementation invoked
# `stale_live_rooms(idle_seconds=0, max_duration_seconds=0)` at startup,
# which returns every live room. At `--max-instances=1` in isolation it
# was benign because startup coincided with no live rooms; at any greater
# instance count a starting instance would end rooms another instance is
# actively broadcasting. Removed rather than left as unused code so a
# future call site cannot accidentally reintroduce the multi-instance
# blocker. See docs/03-analysis/resource-cleanup-audit.md §4a.1.
# Stale rooms are now handled exclusively by `_room_sweeper_loop` below
# (idle_timeout / max_duration / cap enforcement).


async def _start_pubsub_singleton(pubsub) -> None:
    """Auto-enable the in-process probe and start the pub/sub singleton.
    The one entry `_on_startup` uses for the production Redis client.

    Deliberately lives in `main.py`, NOT inside `RedisPubSub.start()`:
    baking `enable_probe_task()` into the adapter would arm the probe
    for every RedisPubSub instance that anyone constructs — tests,
    the integration harness, batch scripts — expanding the behaviour
    beyond the production singleton. Keeping the enable at the sole
    production caller preserves the F-25/F-26/F-27 test paths, which
    build their own pubsub objects and do NOT want per-tick probe
    traffic on their expected subscriber counts.

    Order matters — `enable_probe_task()` MUST run BEFORE `start()`.
    `start()` reads `_probe_subscription_desired` (set by
    `enable_probe_task()`) to decide whether to subscribe to this
    instance's own probe channel on the initial ping AND to schedule
    the 30 s `_probe_loop` task. Calling them in the reverse order
    would delay the first probe until the reader loop's next
    `_reconnect` pass.

    Disabled-mode isolation: when `pubsub.enabled` is False (i.e.
    `REDIS_ENABLED=0`), this function returns immediately. No Redis
    client is constructed, no socket opened, no subscription armed,
    no retry loop scheduled, no probe task created. The helper is
    the ONLY production caller that arms the probe — if it short-
    circuits, the adapter remains fully dormant.

    Idempotent:
      - `enable_probe_task()` short-circuits when the callback is
        already installed.
      - `start()` short-circuits when `_started` is already True.
    A warm re-entry of `_on_startup` therefore does not spawn a
    second probe task.
    """
    if not pubsub.enabled:
        return
    pubsub.enable_probe_task()
    await pubsub.start()


@app.on_event("startup")
async def _on_startup():
    global _room_sweeper_task, _room_reconciler_task, _room_reconciler
    # Register room-end hooks so per-room module state (TTS voice/toggle maps)
    # is cleared on EVERY instance when a terminal broadcast arrives via
    # Redis, not only the instance that initiated End Service.
    manager.register_room_end_hook(_cleanup_room_local_state)
    print(f"[MULTICHURCH] store={type(multichurch_store).__name__}")
    print(
        "[ROOM_CONFIG] "
        f"idle={ROOM_IDLE_TIMEOUT_SEC}s "
        f"max_duration={ROOM_MAX_DURATION_SEC}s "
        f"usage_tick={ROOM_USAGE_TICK_SEC}s "
        f"host_presence_grace={ROOM_HOST_PRESENCE_GRACE_SEC}s "
        f"host_presence_end_rooms={ROOM_HOST_PRESENCE_END_ROOMS}"
    )
    from app.services.redis_pubsub import pubsub as _pubsub
    await _start_pubsub_singleton(_pubsub)
    if _pubsub.enabled:
        print(f"[REDIS_PUBSUB] enabled connected={_pubsub.connected} instance={ENV.INSTANCE_ID}")
    else:
        print("[REDIS_PUBSUB] disabled (REDIS_ENABLED=0) — local-only broadcast")
    # Startup no longer terminates existing Firestore-live rooms. See the
    # note above the removed `_cleanup_live_rooms_on_startup` function.
    # `_room_sweeper_loop` below handles all stale-room termination via
    # idle_timeout / max_duration / cap enforcement — those paths are
    # unchanged by this fix.
    if ROOM_SWEEPER_ENABLED:
        if _room_sweeper_task is None or _room_sweeper_task.done():
            _room_sweeper_task = asyncio.create_task(_room_sweeper_loop())
            print(
                f"[ROOM_SWEEPER] enabled interval={ROOM_SWEEPER_INTERVAL_SEC}s"
            )
    else:
        print("[ROOM_SWEEPER] disabled (ROOM_SWEEPER_ENABLED=0)")
    if ROOM_RECONCILER_ENABLED:
        if _room_reconciler_task is None or _room_reconciler_task.done():
            _room_reconciler = RoomReconciler(
                manager=manager,
                store=multichurch_store,
                cleanup_local_state=_cleanup_room_local_state,
                interval_seconds=ROOM_RECONCILER_INTERVAL_SEC,
                instance_id=ENV.INSTANCE_ID,
            )
            _room_reconciler_task = asyncio.create_task(
                _room_reconciler.run_forever(),
                name="room-reconciler",
            )
            print(
                f"[ROOM_RECONCILER] enabled interval={ROOM_RECONCILER_INTERVAL_SEC}s "
                f"instance={ENV.INSTANCE_ID}"
            )
    else:
        print("[ROOM_RECONCILER] disabled (ROOM_RECONCILER_ENABLED=0)")


@app.on_event("shutdown")
async def _on_shutdown():
    global _room_sweeper_task, _room_reconciler_task, _room_reconciler
    if _room_reconciler_task and not _room_reconciler_task.done():
        _room_reconciler_task.cancel()
        try:
            await _room_reconciler_task
        except asyncio.CancelledError:
            pass
    _room_reconciler_task = None
    _room_reconciler = None
    if _room_sweeper_task and not _room_sweeper_task.done():
        _room_sweeper_task.cancel()
        try:
            await _room_sweeper_task
        except asyncio.CancelledError:
            pass
    _room_sweeper_task = None
    try:
        from app.services.redis_pubsub import pubsub as _pubsub
        await _pubsub.stop()
    except Exception as exc:
        print(f"[REDIS_PUBSUB][shutdown-error] {exc}")

# ------------------------------------------------------------------------------
# Consumer hub: /ws/translate
#  - Frontend connects here (useTranslationSocket)
#  - Stays connected; usually sends only {"type":"consumer_join"}
# ------------------------------------------------------------------------------
@app.websocket("/ws/translate")
async def ws_translate(ws: WebSocket):
    # Parse query params before accepting — ws.query_params is available at HTTP
    # upgrade time, so we can validate and reject without establishing the connection.
    qctx = _context_from_query_params(ws.query_params)
    joined_org_id, joined_room_id = _resolve_room_context(
        org_id=qctx.get("orgId"),
        room_id=qctx.get("roomId"),
        service_key=qctx.get("serviceKey"),
        church_slug=qctx.get("churchSlug"),
    )

    # Require a valid org+room — prevents anonymous orphan connections that would
    # accumulate in the connection manager and enable DoS.
    if not joined_org_id or not joined_room_id:
        security_event("ws_auth_rejected", path="/ws/translate", ip=_security_client_ip(ws),
                       detail="missing_org_or_room")
        await ws.close(code=1008)
        return

    # Reject connections to rooms that are no longer live. Closes the race where
    # a listener page tries to reconnect (or a stale client retries) after End
    # Service has already fired — without this, the socket would linger until
    # the next `roomStatus=ended` broadcast, or forever if none is sent.
    try:
        _room_still_live = multichurch_store.is_room_live(joined_org_id, joined_room_id)
    except Exception:
        _room_still_live = True  # Fail open — a Firestore hiccup shouldn't reject live viewers.
    if not _room_still_live:
        # Accept first so the browser gets a real WebSocket close frame with the
        # reason. If we close before accept(), Starlette sends HTTP 403 and the
        # browser reports code 1006 with no reason, which is indistinguishable
        # from ordinary network failure and does not suppress reconnect.
        try:
            await ws.accept()
        except Exception:
            return
        try:
            await ws.close(code=1000, reason="room_ended")
        except Exception:
            pass
        return

    # Per-IP concurrent connection limit — prevents a single client from exhausting
    # the connection manager before authentication completes.
    _viewer_ip = _security_client_ip(ws)
    with _ws_viewer_ip_lock:
        _current = _ws_viewer_ip_conns.get(_viewer_ip, 0)
        if _current >= _WS_VIEWER_MAX_CONNS_PER_IP:
            security_event("ws_conn_limit", path="/ws/translate", ip=_viewer_ip,
                           detail=f"limit={_WS_VIEWER_MAX_CONNS_PER_IP}")
            await ws.close(code=1008)
            return
        _ws_viewer_ip_conns[_viewer_ip] = _current + 1

    # The IP counter is incremented BEFORE ws.accept(). If accept fails (client
    # aborted mid-handshake), the outer try/finally at the message-loop level
    # is never reached, so decrement here to avoid a phantom-slot leak that
    # would eventually block real listeners from this IP.
    try:
        await manager.connect(ws)
    except Exception:
        with _ws_viewer_ip_lock:
            _remaining = _ws_viewer_ip_conns.get(_viewer_ip, 1) - 1
            if _remaining <= 0:
                _ws_viewer_ip_conns.pop(_viewer_ip, None)
            else:
                _ws_viewer_ip_conns[_viewer_ip] = _remaining
        return
    display_config = {"type": "display_config", "speed": APP_DISPLAY_SPEED["speed"]}
    try:
        await ws.send_json(display_config)
    except Exception:
        pass
    translation_ctx = TranslationContext()
    seq = 0
    # Session-level script context cache (avoid recomputing on every utterance)
    _cached_script_version_producer: int = -1
    _cached_script_examples_producer: list = []
    _cached_script_glossary_producer: list = []
    # Only accept a UID that has been cryptographically verified via Firebase ID token.
    # Raw hostUid from query params is intentionally ignored — it can be trivially spoofed
    # by anyone who knows an admin's Firebase UID.
    host_uid_claim = _uid_from_id_token(qctx.get("idToken"))
    host_token_claim = qctx.get("hostToken")
    joined_service_key = qctx.get("serviceKey")
    joined_church_slug = qctx.get("churchSlug")
    prompt_overrides_cache: dict[str, tuple[float, tuple[Optional[str], Optional[str]]]] = {}
    _last_display_config_ts: float = 0.0

    # Verify host credentials before granting the role — never trust the role param alone.
    claimed_role = (qctx.get("role") or "listener").strip().lower()
    if claimed_role == "host":
        host_authed = _can_host(joined_org_id, host_uid=host_uid_claim, host_token=host_token_claim)
        joined_role = "host" if host_authed else "listener"
    else:
        joined_role = claimed_role if claimed_role in {"listener", "viewer"} else "listener"
        host_authed = False

    def _cached_prompt_overrides(org_id: Optional[str]) -> tuple[Optional[str], Optional[str]]:
        clean_org_id = _clean_token(org_id)
        if not clean_org_id:
            return None, None
        now = time.monotonic()
        cached = prompt_overrides_cache.get(clean_org_id)
        if cached is not None:
            expires_at, value = cached
            if ORG_PROMPT_WS_CACHE_TTL_SEC > 0 and expires_at > now:
                return value
        resolved = _prompt_overrides_for_org(clean_org_id)
        prompt_overrides_cache[clean_org_id] = (now + ORG_PROMPT_WS_CACHE_TTL_SEC, resolved)
        return resolved

    async def _broadcast_status_for_joined_room() -> None:
        if not joined_org_id or not joined_room_id:
            return
        viewer_count = manager.room_viewer_count(joined_org_id, joined_room_id)
        try:
            multichurch_store.bump_listener_peak(joined_org_id, joined_room_id, viewer_count)
        except Exception:
            pass
        await manager.broadcast_room(
            joined_org_id,
            joined_room_id,
            {
                "type": "STATUS",
                "orgId": joined_org_id,
                "roomId": joined_room_id,
                "roomStatus": "live",
                "viewerCount": viewer_count,
            },
        )

    if joined_org_id and joined_room_id:
        # Role already verified above — no second auth check needed.
        # register_listener awaits Redis subscription readiness before
        # returning so a terminal broadcast from another instance can't be
        # missed during the subscription window (the "forgotten viewer"
        # race, narrowed to listeners).
        try:
            viewer_count = await manager.register_listener(
                ws, joined_org_id, joined_room_id, joined_role
            )
        except (Exception, asyncio.CancelledError) as exc:
            with _ws_viewer_ip_lock:
                _remaining = _ws_viewer_ip_conns.get(_viewer_ip, 1) - 1
                if _remaining <= 0:
                    _ws_viewer_ip_conns.pop(_viewer_ip, None)
                else:
                    _ws_viewer_ip_conns[_viewer_ip] = _remaining
            try:
                await ws.close(code=1011)
            except Exception:
                pass
            if isinstance(exc, asyncio.CancelledError):
                raise
            return
        # Re-check room status AFTER registration to close the race where End
        # Service fires between the initial is_room_live check and this join.
        try:
            _still_live_after_join = multichurch_store.is_room_live(joined_org_id, joined_room_id)
        except Exception:
            _still_live_after_join = True
        if not _still_live_after_join:
            manager.disconnect(ws)
            with _ws_viewer_ip_lock:
                _remaining = _ws_viewer_ip_conns.get(_viewer_ip, 1) - 1
                if _remaining <= 0:
                    _ws_viewer_ip_conns.pop(_viewer_ip, None)
                else:
                    _ws_viewer_ip_conns[_viewer_ip] = _remaining
            try:
                await ws.close(code=1000, reason="room_ended")
            except Exception:
                pass
            return
        try:
            multichurch_store.bump_listener_peak(joined_org_id, joined_room_id, viewer_count)
        except Exception:
            pass
        try:
            await ws.send_json(
                {
                    "type": "JOINED",
                    "orgId": joined_org_id,
                    "roomId": joined_room_id,
                    "serviceKey": joined_service_key,
                    "viewerCount": viewer_count,
                    "role": joined_role,
                    "hostAuth": host_authed,
                }
            )
        except Exception:
            pass
        try:
            await _broadcast_status_for_joined_room()
        except Exception:
            pass

    async def handle_commit(payload: dict, is_partial: bool = False):
        nonlocal seq, joined_org_id, joined_room_id, joined_service_key, joined_church_slug, host_uid_claim, host_token_claim, host_authed, _cached_script_version_producer, _cached_script_examples_producer, _cached_script_glossary_producer
        src_text = (payload.get("text") or "").strip()
        if not src_text:
            return

        ws_role = manager.get_role(ws)
        _host_uid_unused, host_token, id_token = _host_claims_from_payload(payload, qctx)
        verified_uid = _uid_from_id_token(id_token)
        if verified_uid:
            host_uid_claim = verified_uid
        # Unverified hostUid from message payload is intentionally ignored —
        # only a Firebase-verified idToken may update the trusted UID.
        if host_token:
            host_token_claim = host_token

        active_org_id = joined_org_id or _clean_token(payload.get("orgId") or payload.get("org_id"))
        if ws_role != "host":
            try:
                await ws.send_json({"type": "error", "message": "host_role_required"})
            except Exception:
                pass
            return
        if not host_authed:
            host_authed = _can_host(active_org_id, host_uid=host_uid_claim, host_token=host_token_claim)
        if not host_authed:
            try:
                await ws.send_json({"type": "error", "message": "host_auth_failed"})
            except Exception:
                pass
            return

        src_lang_full = _clean_lang(payload.get("source"), "ko")
        tgt_lang_full = _clean_lang(payload.get("target"), "en")
        src_lang = _normalize_lang(src_lang_full, "ko")
        tgt_lang = _normalize_lang(tgt_lang_full, "en")
        src_text = _preprocess_source_text(src_text, src_lang_full).strip()
        if not src_text:
            return

        payload_org_id = _clean_token(payload.get("orgId") or payload.get("org_id")) or joined_org_id
        payload_room_id = _clean_token(payload.get("roomId") or payload.get("room_id")) or joined_room_id
        payload_service_key = _clean_token(payload.get("serviceKey") or payload.get("service_key")) or joined_service_key
        payload_church_slug = _clean_token(payload.get("churchSlug") or payload.get("church_slug") or payload.get("slug")) or joined_church_slug
        target_org_id, target_room_id = _resolve_room_context(
            org_id=payload_org_id,
            room_id=payload_room_id,
            service_key=payload_service_key,
            church_slug=payload_church_slug,
        )

        seq += 1
        meta_payload = {
            "mode": "realtime",
            "partial": is_partial,
            "segment_id": payload.get("id") or seq,
            "rev": payload.get("rev") or 0,
            "seq": seq,
            "is_final": not is_partial and bool(payload.get("final", True)),
            "producer": True,
        }
        if target_org_id:
            meta_payload["org_id"] = target_org_id
        if target_room_id:
            meta_payload["room_id"] = target_room_id
        if payload_service_key:
            meta_payload["service_key"] = payload_service_key

        # Refresh session-level script context cache when store version changes
        _sv_check = script_store.stats(room_id=target_room_id)[2]
        if _sv_check != _cached_script_version_producer:
            _cached_script_version_producer = _sv_check
            _cached_script_glossary_producer = script_store.get_keyword_glossary(room_id=target_room_id)

        # STT vocabulary correction using sermon vocab
        _vocab_set_producer = script_store.get_vocab_set(room_id=target_room_id)
        if _vocab_set_producer:
            from app.utils.translate import _stt_vocab_correct
            src_text = _stt_vocab_correct(src_text, _vocab_set_producer)

        script_match, match_score, script_version, script_threshold, _script_examples_producer = await asyncio.get_running_loop().run_in_executor(
            None, lambda: script_store.match_with_examples(src_text, room_id=target_room_id, target_lang=tgt_lang_full)
        )
        _cached_script_examples_producer = _script_examples_producer
        live_mode = "live"

        reviewed_text = await _reviewed_text_for_live(
            org_id=target_org_id,
            service_key=payload_service_key,
            source_text=src_text,
            source_lang=src_lang_full,
            target_lang=tgt_lang_full,
        )
        if reviewed_text:
            translated = reviewed_text
            live_mode = "reviewed"
            meta_payload.update(
                {
                    "mode": "reviewed",
                    "source_version": "sermon-review",
                }
            )
            translation_ctx.remember(src_text, translated)
        elif script_match:
            translated = script_match.target
            live_mode = "pre"
            meta_payload.update(
                {
                    "mode": "pre",
                    "match_score": round(match_score, 4),
                    "matched_source": script_match.source,
                    "source_text": script_match.source,
                    "source_version": f"pre-script@{script_version}",
                    "threshold": script_threshold,
                }
            )
            translation_ctx.remember(src_text, translated)
        elif src_lang == tgt_lang and src_lang_full == tgt_lang_full:
            translated = src_text
        else:
            try:
                custom_prompt, service_prompt = _cached_prompt_overrides(target_org_id)
                _tx_usage: dict[str, Any] = {}
                translated, limit_meta = await _translate_text_guarded(
                    src_text,
                    src_lang_full,
                    tgt_lang_full,
                    org_id=target_org_id,
                    host_uid=host_uid_claim,
                    ctx=translation_ctx,
                    update_ctx=True,
                    custom_prompt=custom_prompt,
                    service_prompt=service_prompt,
                    script_examples=_cached_script_examples_producer,
                    script_glossary=_cached_script_glossary_producer,
                    out_usage=_tx_usage,
                )
                if limit_meta:
                    meta_payload.update(limit_meta)
                if target_org_id and _tx_usage.get("totalTokens"):
                    _p = int(_tx_usage.get("promptTokens") or 0)
                    _c = int(_tx_usage.get("completionTokens") or 0)
                    _t = int(_tx_usage.get("totalTokens") or 0)
                    _cfg = multichurch_store.get_platform_config()
                    _usd = (_p * _cfg["liveTranslationInputCostPerMillion"] + _c * _cfg["liveTranslationOutputCostPerMillion"]) / 1_000_000
                    try:
                        multichurch_store.record_live_translation_usage(
                            org_id=target_org_id,
                            prompt_tokens=_p,
                            completion_tokens=_c,
                            total_tokens=_t,
                            estimated_usd=_usd,
                        )
                    except Exception:
                        pass
            except Exception as exc:
                print("[WS translate][producer_commit][error]", exc)
                translated = ""
                meta_payload.update(_fail_open_meta(exc))

        translated = _suppress_invalid_translation_output(
            translated,
            src_lang_full,
            tgt_lang_full,
            meta_payload,
        )
        if meta_payload.get("reason") == "target_language_mismatch":
            print(
                "[WS translate][suppressed-target]",
                f"seq={seq}",
                f"source={src_lang_full}",
                f"target={tgt_lang_full}",
                f"text={src_text[:160]!r}",
            )

        # Server-side TTS (Deepgram + GPT path): only for the final commit, when the
        # translated text is non-empty and we have an org/room to broadcast into.
        will_broadcast_server_tts = bool(
            not is_partial
            and translated
            and translated.strip()
            and target_org_id
            and target_room_id
            and LISTENER_SERVER_TTS_ENABLED
            and "deepgram" in LISTENER_SERVER_TTS_ENGINES
        )
        if will_broadcast_server_tts:
            meta_payload["expect_server_audio"] = True

        live_msg_new = {
            "mode": live_mode if not is_partial else "realtime",
            "text": translated,
            "seq": seq,
            "src": {"text": src_text, "lang": src_lang_full},
            "tgt": {"lang": tgt_lang_full},
            "meta": meta_payload.copy(),
        }
        if target_org_id:
            live_msg_new["orgId"] = target_org_id
        if target_room_id:
            live_msg_new["roomId"] = target_room_id

        live_msg_legacy = {
            "type": "translation",
            "payload": translated,
            "lang": tgt_lang_full,
            "meta": meta_payload.copy(),
        }

        try:
            if target_org_id and target_room_id:
                await asyncio.gather(
                    manager.broadcast_room(target_org_id, target_room_id, live_msg_new),
                    manager.broadcast_room(target_org_id, target_room_id, live_msg_legacy),
                )
            else:
                await asyncio.gather(
                    manager.broadcast(live_msg_new),
                    manager.broadcast(live_msg_legacy),
                )
        except Exception as exc:
            print("[WS translate][broadcast][error]", exc)

        # Kick off server-TTS synth + audio broadcast AFTER the text broadcast so
        # the listener sees the translated text without waiting on TTS latency.
        if will_broadcast_server_tts:
            asyncio.create_task(
                _broadcast_listener_server_tts(
                    target_org_id,
                    target_room_id,
                    translated,
                    tgt_lang_full,
                    "deepgram",
                )
            )

        try:
            await ws.send_json(live_msg_legacy)
        except Exception:
            pass

        if not is_partial and target_org_id and target_room_id and src_text and translated:
            import datetime as _dt
            _seg_ts = _dt.datetime.utcnow().isoformat(timespec="milliseconds") + "Z"
            _seg_score = meta_payload.get("match_score") if live_mode == "pre" else None
            asyncio.get_running_loop().run_in_executor(
                None,
                lambda: _safe_append_segment(
                    target_org_id, target_room_id, seq, src_text, translated, live_mode,
                    _seg_score, _seg_ts,
                ),
            )

    try:
        while True:
            try:
                raw = await ws.receive_text()
            except WebSocketDisconnect:
                break
            except Exception:
                continue
            try:
                msg = json.loads(raw)
            except Exception:
                continue

            if not isinstance(msg, dict):
                continue

            mtype = str(msg.get("type") or "").strip()
            mtype_l = mtype.lower()
            if mtype_l == "ping":
                try:
                    await ws.send_json(
                        {
                            "type": "pong",
                            "clientTs": msg.get("clientTs"),
                            "serverTs": int(time.time() * 1000),
                        }
                    )
                except Exception:
                    pass
                continue
            if mtype_l == "pong":
                continue
            if mtype_l in {"consumer_join", "join"}:
                joined_service_key = _clean_token(msg.get("serviceKey") or msg.get("service_key")) or joined_service_key
                joined_church_slug = _clean_token(msg.get("churchSlug") or msg.get("church_slug") or msg.get("slug")) or joined_church_slug
                req_org_id = _clean_token(msg.get("orgId") or msg.get("org_id")) or joined_org_id
                req_room_id = _clean_token(msg.get("roomId") or msg.get("room_id")) or joined_room_id
                _host_uid_unused, host_token, id_token = _host_claims_from_payload(msg, qctx)
                verified_uid = _uid_from_id_token(id_token)
                if verified_uid:
                    host_uid_claim = verified_uid
                # Unverified hostUid from message payload is intentionally ignored
                if host_token:
                    host_token_claim = host_token
                resolved_org_id, resolved_room_id = _resolve_room_context(
                    org_id=req_org_id,
                    room_id=req_room_id,
                    service_key=joined_service_key,
                    church_slug=joined_church_slug,
                )
                if resolved_org_id and resolved_room_id:
                    joined_org_id = resolved_org_id
                    joined_room_id = resolved_room_id
                    requested_role = (_clean_token(msg.get("role")) or joined_role or "listener").strip().lower()
                    joined_role = requested_role if requested_role in {"host", "listener", "viewer"} else "listener"
                    if joined_role == "host":
                        host_authed = _can_host(
                            joined_org_id,
                            host_uid=host_uid_claim,
                            host_token=host_token_claim,
                        )
                        if not host_authed:
                            joined_role = "listener"
                    else:
                        host_authed = False
                    # register_listener awaits Redis subscription readiness so
                    # a terminal broadcast can't race a fresh consumer_join.
                    try:
                        viewer_count = await manager.register_listener(
                            ws, joined_org_id, joined_room_id, joined_role
                        )
                    except (Exception, asyncio.CancelledError) as exc:
                        try:
                            await ws.close(code=1011)
                        except Exception:
                            pass
                        if isinstance(exc, asyncio.CancelledError):
                            raise
                        break
                    # Same protection as the initial query-string join: refuse
                    # to leave a socket registered against a room that's not
                    # live. Without this, a consumer_join with an ended room
                    # would install a listener that only leaves via the next
                    # terminal broadcast — or never, if none is coming.
                    try:
                        _cj_room_live = multichurch_store.is_room_live(joined_org_id, joined_room_id)
                    except Exception:
                        _cj_room_live = True  # fail open on Firestore error
                    if not _cj_room_live:
                        manager.disconnect(ws)
                        try:
                            await ws.close(code=1000, reason="room_ended")
                        except Exception:
                            pass
                        break
                    try:
                        multichurch_store.bump_listener_peak(joined_org_id, joined_room_id, viewer_count)
                    except Exception:
                        pass
                    await _broadcast_status_for_joined_room()
                    try:
                        await ws.send_json(
                            {
                                "type": "JOINED",
                                "orgId": joined_org_id,
                                "roomId": joined_room_id,
                                "serviceKey": joined_service_key,
                                "viewerCount": viewer_count,
                                "role": joined_role,
                                "hostAuth": host_authed,
                            }
                        )
                    except Exception:
                        pass
                else:
                    try:
                        await ws.send_json({"type": "STATUS", "roomStatus": "waiting", "viewerCount": 0})
                    except Exception:
                        pass
                continue
            if mtype_l == "display_config":
                if manager.get_role(ws) != "host" or not host_authed:
                    try:
                        await ws.send_json({"type": "error", "message": "host_auth_required"})
                    except Exception:
                        pass
                    continue
                # Rate-limit: at most 1 display_config update per second per host.
                _now = time.time()
                if _now - _last_display_config_ts < 1.0:
                    continue
                _last_display_config_ts = _now
                raw_speed = msg.get("speed")
                if raw_speed is None:
                    raw_speed = msg.get("speedFactor")
                try:
                    speed = float(raw_speed)
                except (TypeError, ValueError):
                    continue
                speed = max(0.6, min(1.6, speed))
                APP_DISPLAY_SPEED["speed"] = speed
                try:
                    if joined_org_id and joined_room_id:
                        await manager.broadcast_room(joined_org_id, joined_room_id, {"type": "display_config", "speed": speed})
                    else:
                        await manager.broadcast({"type": "display_config", "speed": speed})
                except Exception:
                    pass
                continue
            if mtype_l == "set_broadcast_voice":
                if manager.get_role(ws) != "host" or not host_authed:
                    try:
                        await ws.send_json({"type": "error", "message": "host_auth_required"})
                    except Exception:
                        pass
                    continue
                if not joined_org_id or not joined_room_id:
                    continue
                raw_voice = msg.get("voice")
                voice_str = str(raw_voice or "").strip()
                key = (joined_org_id, joined_room_id)
                if voice_str and voice_str.lower() != "auto":
                    ROOM_BROADCAST_VOICE[key] = voice_str
                else:
                    ROOM_BROADCAST_VOICE.pop(key, None)
                continue
            if mtype_l == "set_audience_tts_enabled":
                if manager.get_role(ws) != "host" or not host_authed:
                    try:
                        await ws.send_json({"type": "error", "message": "host_auth_required"})
                    except Exception:
                        pass
                    continue
                if not joined_org_id or not joined_room_id:
                    continue
                enabled = bool(msg.get("enabled"))
                key = (joined_org_id, joined_room_id)
                if enabled:
                    ROOM_AUDIENCE_TTS_DISABLED.discard(key)
                else:
                    ROOM_AUDIENCE_TTS_DISABLED.add(key)
                continue
            if mtype_l == "producer_commit":
                await handle_commit(msg, is_partial=False)
                continue
            if mtype_l == "producer_partial":
                await handle_commit(msg, is_partial=True)
                continue
    finally:
        with _ws_viewer_ip_lock:
            _remaining = _ws_viewer_ip_conns.get(_viewer_ip, 1) - 1
            if _remaining <= 0:
                _ws_viewer_ip_conns.pop(_viewer_ip, None)
            else:
                _ws_viewer_ip_conns[_viewer_ip] = _remaining
        room_before = manager.get_room(ws)
        manager.disconnect(ws)
        if room_before:
            org_id, room_id = room_before
            viewer_count = manager.room_viewer_count(org_id, room_id)
            # Skip the "live" viewer-count broadcast when either:
            #   1. the local bucket is empty (nothing to notify here), or
            #   2. the room is in the local ended tombstone (multi-listener
            #      shutdown case — other listeners are still in the bucket
            #      briefly, so viewer_count > 0 doesn't mean the room is live).
            # Both prevent contradictory lifecycle events (a stale "live"
            # arriving at sibling instances after "ended"). The decision
            # lives on the manager so the test suite can pin it — see
            # ConnectionManager.should_broadcast_live_status.
            if manager.should_broadcast_live_status(org_id, room_id, viewer_count):
                try:
                    await manager.broadcast_room(
                        org_id,
                        room_id,
                        {
                            "type": "STATUS",
                            "orgId": org_id,
                            "roomId": room_id,
                            "roomStatus": "live",
                            "viewerCount": viewer_count,
                        },
                    )
                except Exception:
                    pass

# ------------------------------------------------------------------------------
# Producer: /ws/stt/deepgram
#  - Browser streams PCM → backend → Deepgram
#  - We show partials to producer (for the textarea)
#  - On Deepgram is_final=True, we translate and broadcast to all consumers
# ------------------------------------------------------------------------------
# ---- replace your entire ws_stt_deepgram with this ----

def _clean_lang(raw: Optional[str], default: str) -> str:
    if raw is None:
        return default
    cleaned = raw.strip().lower()
    return cleaned or default


def _normalize_lang(raw: Optional[str], default: str) -> str:
    if not raw:
        return default
    cleaned = raw.strip().lower()
    if not cleaned:
        return default
    primary = cleaned.split("-")[0]
    return primary or default


def _fail_open_meta(exc: Exception) -> dict[str, Any]:
    """
    Build a small meta payload explaining why we fell back to echoing the source text.
    Kept minimal so it can be shown safely in the UI.
    """
    msg = str(exc)
    reason = "translation_failed"
    code = None
    if "insufficient_quota" in msg or "quota" in msg:
        reason = "openai_quota"
        code = "insufficient_quota"
    elif "timeout" in msg:
        reason = "timeout"
    elif "Unauthorized" in msg or "401" in msg:
        reason = "auth_error"
    return {
        "fail_open": True,
        "reason": reason,
        "code": code,
        "provider": "openai",
        "message": msg[:120],
    }


def _suppress_invalid_translation_output(
    translated: str,
    source_lang: str,
    target_lang: str,
    meta_payload: dict[str, Any],
) -> str:
    if not is_invalid_translation_output(translated, source_lang, target_lang):
        return translated
    meta_payload.update(
        {
            "fail_open": True,
            "reason": "target_language_mismatch",
            "code": "target_language_mismatch",
            "provider": "translation_guardrail",
            "message": "Suppressed Korean text in English translation output.",
        }
    )
    return ""


def _reject_invalid_curated_translation(
    translated: Optional[str],
    source_lang: str,
    target_lang: str,
    *,
    source_kind: str,
    source_text: str,
) -> Optional[str]:
    clean = (translated or "").strip()
    if not clean:
        return None
    if not is_invalid_translation_output(clean, source_lang, target_lang):
        return clean
    print(
        "[TX][curated-target-rejected]",
        f"kind={source_kind}",
        f"source={source_lang}",
        f"target={target_lang}",
        f"text={source_text[:160]!r}",
        f"curated={clean[:160]!r}",
    )
    return None


async def _reviewed_text_for_live(
    *,
    org_id: Optional[str],
    service_key: Optional[str],
    source_text: str,
    source_lang: str,
    target_lang: str,
) -> Optional[str]:
    if not org_id or not service_key or not source_text:
        return None
    try:
        reviewed_text = await asyncio.get_running_loop().run_in_executor(
            None,
            lambda: get_reviewed_text(
                store=multichurch_store,
                org_id=org_id,
                service_key=service_key,
                korean_text=source_text,
            ),
        )
    except Exception as exc:
        print("[SERMON_REVIEW][lookup-error]", exc)
        return None
    return _reject_invalid_curated_translation(
        reviewed_text,
        source_lang,
        target_lang,
        source_kind="sermon-review",
        source_text=source_text,
    )


def _format_duration_label(seconds: int) -> str:
    total = max(1, int(seconds))
    minutes, remainder = divmod(total, 60)
    if minutes and remainder:
        minute_label = "minute" if minutes == 1 else "minutes"
        second_label = "second" if remainder == 1 else "seconds"
        return f"{minutes} {minute_label} {remainder} {second_label}"
    if minutes:
        minute_label = "minute" if minutes == 1 else "minutes"
        return f"{minutes} {minute_label}"
    second_label = "second" if total == 1 else "seconds"
    return f"{total} {second_label}"


def _stt_idle_timeout_message(timeout_seconds: int) -> str:
    return f"No speech detected for {_format_duration_label(timeout_seconds)}. Microphone stream stopped."


async def _stt_idle_watchdog(
    *,
    closed: asyncio.Event,
    last_speech_activity: Callable[[], float],
    timeout_seconds: int,
    websocket: WebSocket,
    deepgram: Any,
    org_id: Optional[str],
    room_id: Optional[str],
) -> None:
    while not closed.is_set():
        idle_for = time.monotonic() - last_speech_activity()
        remaining = timeout_seconds - idle_for
        if remaining <= 0:
            timeout_message = _stt_idle_timeout_message(timeout_seconds)
            print(f"[DG][idle-timeout] org={org_id} room={room_id} timeout={timeout_seconds}s")
            try:
                await websocket.send_json(
                    {
                        "type": "error",
                        "reason": "speech_idle_timeout",
                        "message": timeout_message,
                    }
                )
            except Exception:
                pass
            closed.set()
            try:
                await asyncio.wait_for(websocket.close(code=1000), timeout=2.0)
            except Exception:
                pass
            try:
                await asyncio.wait_for(deepgram.close(), timeout=3.0)
            except Exception:
                pass
            break
        try:
            await asyncio.wait_for(closed.wait(), timeout=min(5.0, max(0.25, remaining)))
        except asyncio.TimeoutError:
            continue
        except asyncio.CancelledError:
            break


@app.websocket("/ws/stt/deepgram")
async def ws_stt_deepgram(websocket: WebSocket):
    src_lang_full = _clean_lang(websocket.query_params.get("source"), "ko")
    tgt_lang_full = _clean_lang(websocket.query_params.get("target"), "en")
    src_lang = _normalize_lang(src_lang_full, "ko")
    tgt_lang = _normalize_lang(tgt_lang_full, "en")
    ctx = _context_from_query_params(websocket.query_params)
    org_id, room_id = _resolve_room_context(
        org_id=ctx.get("orgId"),
        room_id=ctx.get("roomId"),
        service_key=ctx.get("serviceKey"),
        church_slug=ctx.get("churchSlug"),
    )
    service_key = ctx.get("serviceKey")
    church_slug = ctx.get("churchSlug")
    # Raw hostUid from query params is not accepted — only a Firebase-verified idToken.
    host_uid_claim = _uid_from_id_token(ctx.get("idToken"))
    host_token_claim = ctx.get("hostToken")
    early_commit = str(websocket.query_params.get("early") or websocket.query_params.get("early_commit") or "").lower() in {"1", "true", "yes", "on"}
    dg_language = _deepgram_language_preference(src_lang_full)
    # dg_keywords is resolved after auth + websocket accept (needs org/room context)

    # Reject BEFORE accepting — prevents establishing Deepgram/OpenAI sessions
    # for unauthenticated callers and eliminates accept-then-close race.
    # org_id is always required; anonymous callers cannot use this endpoint.
    if not org_id or not _can_host(org_id, host_uid=host_uid_claim, host_token=host_token_claim):
        security_event("ws_auth_rejected", path="/ws/stt/deepgram", org_id=org_id or "",
                       ip=_security_client_ip(websocket), detail="host_auth_failed")
        await websocket.close(code=1008)
        return
    if not room_id:
        security_event("ws_auth_rejected", path="/ws/stt/deepgram", org_id=org_id,
                       ip=_security_client_ip(websocket), detail="missing_room_id")
        await websocket.close(code=1008)
        return

    await websocket.accept()

    # Refuse a host WS opening against a room that's already ended. Without
    # this, a stale host reconnect (or race with End Service) would open a
    # fresh Deepgram session — real provider cost — for a room nobody is
    # listening to.
    try:
        _room_live_pre = multichurch_store.is_room_live(org_id, room_id)
    except Exception:
        _room_live_pre = True
    if not _room_live_pre:
        try:
            await websocket.close(code=1000, reason="room_ended")
        except Exception:
            pass
        return

    translation_ctx = TranslationContext()
    # Session-level script context cache (avoid recomputing on every utterance)
    _cached_script_version_dg: int = -1
    _cached_script_glossary_dg: list = []

    # Auto-reload sermon from Firestore if script store is empty (fire-and-forget)
    if org_id:
        asyncio.get_running_loop().run_in_executor(
            None, lambda: _try_reload_sermon(
                org_id,
                room_id=room_id,
                service_key=service_key,
            )
        )

    pmm_room_state = pmm_build_room_state(
        store=multichurch_store,
        org_id=org_id,
        room_id=room_id,
        service_key=service_key,
    )
    if pmm_room_state.enabled:
        print(
            f"[PMM] enabled org={org_id} room={room_id} service={service_key} "
            f"sermon={pmm_room_state.sermon_id} segments={len(pmm_room_state.segments)}"
        )

    chunker = KoChunker(
        waitk_lo=ENV.WAITK_LO,
        waitk_hi=ENV.WAITK_HI,
        silence_commit_ms=ENV.SILENCE_COMMIT_MS,
        max_precommit_tokens=ENV.MAX_PRECOMMIT_TOKENS,
    ) if early_commit and src_lang.startswith("ko") else None
    # Build merged keyterm list from all 3 tiers (Korean only)
    if src_lang.startswith("ko"):
        _org_keyterms = multichurch_store.get_org_stt_keyterms_for_session(org_id)
        # Tier 2a: glossary terms first (curated recurring sermon vocab), then broader set
        _glossary_ko  = [ko for ko, _ in script_store.get_keyword_glossary(room_id=room_id)] if room_id else []
        _vocab_rest   = list(script_store.get_vocab_set(room_id=room_id)) if room_id else []
        _sermon_vocab = _glossary_ko + [t for t in _vocab_rest if t not in set(_glossary_ko)]
        dg_keywords = _build_keyterm_list(
            org_custom=_org_keyterms,
            sermon_vocab=_sermon_vocab,
        )
        if DG_DEBUG:
            print(f"[DG] session keyterms: {len(dg_keywords)} total "
                  f"(org_custom={len(_org_keyterms)}, glossary={len(_glossary_ko)}, sermon={len(_sermon_vocab)})")
        # Replace: org corrections first, then built-in defaults
        _org_replacements = multichurch_store.get_org_stt_replacements_for_session(org_id)
        dg_replacements = _build_replace_list(org_custom=_org_replacements)
    else:
        dg_keywords = []
        dg_replacements = []

    try:
        dg = await connect_to_deepgram(model=deepgram_model_for_language(dg_language), language=dg_language, keywords=dg_keywords, replacements=dg_replacements)
    except Exception as e:
        await websocket.send_json({"type": "error", "message": f"Deepgram connect failed: {e}"})
        await websocket.close()
        return
    # Create the closed event and register the shutdown callback BEFORE
    # note_host_connected. Order matters: from the moment the host appears in
    # host_presence_by_ws, close_room_hosts can iterate it — the callback must
    # already be in place, or a concurrent End Service would fall back to the
    # non-deterministic uvicorn close-handshake path.
    seq = 0
    closed = asyncio.Event()
    manager.register_host_shutdown_callback(websocket, closed.set)
    # Deterministic host registration: awaits Redis subscription readiness
    # before returning, so the post-registration is_room_live check below
    # can only clear when this instance is actually receiving terminal
    # broadcasts from siblings. Prevents the fire-and-forget subscribe race.
    try:
        await manager.register_host(websocket, org_id, room_id)
    except (Exception, asyncio.CancelledError) as exc:
        # Catch cancellation too — Cloud Run can cancel the request mid-setup
        # and Python 3.8+ CancelledError is a BaseException, not Exception.
        # Without this, an in-flight cancellation would leak dg and the WS.
        print(f"[DG][register_host_failed] org={org_id} room={room_id} err={exc}")
        manager.unregister_host_shutdown_callback(websocket)
        try:
            await asyncio.wait_for(dg.close(), timeout=3.0)
        except Exception:
            pass
        try:
            await websocket.close(code=1011)
        except Exception:
            pass
        if isinstance(exc, asyncio.CancelledError):
            raise
        return

    # Recheck AFTER host registration to close the race where End Service
    # fires between the pre-connect check and register_host.
    try:
        _room_live_post = multichurch_store.is_room_live(org_id, room_id)
    except Exception:
        _room_live_post = True
    if not _room_live_post:
        manager.note_host_disconnected(websocket)  # also unregisters callback
        try:
            await asyncio.wait_for(dg.close(), timeout=3.0)
        except Exception:
            pass
        try:
            await websocket.close(code=1000, reason="room_ended")
        except Exception:
            pass
        return

    finalize_event = asyncio.Event()
    last_audio_touch_ts = 0.0
    last_speech_activity_ts = time.monotonic()
    session_started_ts = time.monotonic()
    total_audio_bytes = 0
    session_end_reason = "unknown"
    prompt_overrides_cache: dict[str, tuple[float, tuple[Optional[str], Optional[str]]]] = {}
    probe = LatencyProbe("deepgram", org_id, room_id)

    def _cached_prompt_overrides(active_org_id: Optional[str]) -> tuple[Optional[str], Optional[str]]:
        clean_org_id = _clean_token(active_org_id)
        if not clean_org_id:
            return None, None
        now = time.monotonic()
        cached = prompt_overrides_cache.get(clean_org_id)
        if cached is not None:
            expires_at, value = cached
            if ORG_PROMPT_WS_CACHE_TTL_SEC > 0 and expires_at > now:
                return value
        resolved = _prompt_overrides_for_org(clean_org_id)
        prompt_overrides_cache[clean_org_id] = (now + ORG_PROMPT_WS_CACHE_TTL_SEC, resolved)
        return resolved

    if org_id:
        prompt_overrides_cache[org_id] = (
            time.monotonic() + ORG_PROMPT_WS_CACHE_TTL_SEC,
            _prompt_overrides_for_org(org_id),
        )

    async def _send_to_producer(message: dict[str, Any]) -> bool:
        if closed.is_set():
            return False
        if websocket.application_state == WebSocketState.DISCONNECTED:
            return False
        if websocket.client_state == WebSocketState.DISCONNECTED:
            return False
        try:
            await websocket.send_json(message)
            return True
        except Exception:
            return False

    async def from_client_to_deepgram():
        nonlocal last_audio_touch_ts, total_audio_bytes, session_end_reason
        try:
            while True:
                msg = await websocket.receive()
                if msg.get("type") == "websocket.disconnect":
                    session_end_reason = "browser_disconnect"
                    code = msg.get("code")
                    reason = msg.get("reason") or ""
                    duration_sec = max(0.0, time.monotonic() - session_started_ts)
                    print(
                        f"[DG][session-end] reason=browser_disconnect "
                        f"org={org_id} room={room_id} "
                        f"code={code} close_reason={reason!r} "
                        f"duration_sec={duration_sec:.1f} "
                        f"audio_bytes={total_audio_bytes}"
                    )
                    try:
                        await dg.close()
                    except:
                        pass
                    break
                if (b := msg.get("bytes")):
                    probe.mark_t0()
                    # your AudioWorklet streams raw 16-bit PCM @ 48k
                    total_audio_bytes += len(b)
                    await dg.send(b)
                    if org_id and room_id:
                        now_ts = time.time()
                        if (now_ts - last_audio_touch_ts) >= 20:
                            last_audio_touch_ts = now_ts
                            asyncio.get_running_loop().run_in_executor(
                                None, multichurch_store.touch_audio, org_id, room_id
                            )
                elif (t := msg.get("text")):
                    # allow client-side finalize
                    try:
                        payload = json.loads(t)
                        if payload.get("type") == "finalize":
                            finalize_event.set()
                            continue
                    except:
                        pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            session_end_reason = "audio_forward_error"
            print(
                f"[DG][session-end] reason=audio_forward_error "
                f"org={org_id} room={room_id} "
                f"error={type(exc).__name__}: {exc}"
            )
        finally:
            closed.set()

    async def from_deepgram_to_server():
        nonlocal last_audio_touch_ts, last_speech_activity_ts, session_end_reason
        """
        Option A: translate only when a sentence is complete.
        Commit rules:
          - speech_final=True  → commit immediately
          - or final text ends with sentence punctuation → commit
          - else start/refresh a ~1.2s timer; on timeout, commit whatever we have
        """
        SENTENCE_PUNCT = tuple(".?!。？！…")
        SENTENCE_PUNCT_CHARS = "".join(SENTENCE_PUNCT)
        COMMIT_WAIT_MS = ENV.COMMIT_WAIT_MS
        CJK_PENDING_HOLD_MS = ENV.CJK_PENDING_HOLD_MS
        CJK_UNPUNCTUATED_COMMIT_HOLD_MS = ENV.CJK_UNPUNCTUATED_COMMIT_HOLD_MS
        MIN_CONFIDENT_CHARS = 10
        KOREAN_SHORT_MIN_CHARS = 14
        KOREAN_EOS_RE = re.compile(
            r"(?:습니다|입니다|합니다|했습니다|할까요|했어요|했지요|했네요|예요|이에요|에요|일까요|였어요|였습니까|입니까|됩니까|나요|군요|지요|래요|랍니다|라네요|다|아요|어요|에요"
            r"|겠는가|는가|인가|은가|한가|던가|ㄴ가|할까|을까|ㄹ까)$"
        )

        pending_src: str | None = None
        pending_speech_final = False
        pending_task: asyncio.Task | None = None
        # Snapshot of pending_src taken when speech_final arrived on a grammatically
        # incomplete Korean fragment. Deepgram UtteranceEnd (long silence after final
        # words) can force-commit it only if pending_src still equals this snapshot.
        held_src: str | None = None
        emitted_review_segment_ids: set[str] = set()
        # Parallel text-level dedup: normalized reviewed English already
        # broadcast, so repeated scripture callbacks (S051 and S078 both
        # = "I am God Almighty.") only fire once per session.
        emitted_review_text_keys: set[str] = set()
        # Continuation-suppress: after PMM confirms a segment on a
        # hold-bypass fragment, the REST of that segment (still being
        # spoken) commits as its own utterance and falls through to live
        # translation — producing a stray English broadcast alongside
        # the already-shown reviewed English. Track (timestamp, korean)
        # of recently confirmed segments; commit_now suppresses if the
        # new Korean is a substring / significant overlap of one of
        # these within a short window.
        recent_confirmed_ko: list[tuple[float, str]] = []
        _CONFIRMED_KO_WINDOW_SEC = 6.0
        last_preview_norm: str = ""
        latest_partial: str = ""
        latest_partial_at: float = 0.0

        def ends_like_sentence(t: str) -> bool:
            t = (t or "").rstrip()
            if not t:
                return False
            if src_lang.startswith("ko"):
                stripped = t.rstrip(SENTENCE_PUNCT_CHARS)
                if not stripped:
                    return False
                if ends_with_standalone_da(stripped):
                    return False
                return bool(KOREAN_EOS_RE.search(stripped))
            last_char = t[-1]
            if last_char in SENTENCE_PUNCT:
                return True
            return False

        def norm_ws(s: str) -> str:
            return " ".join((s or "").split())

        def is_short_korean_clause(text: str) -> bool:
            if not text or not src_lang.startswith("ko"):
                return False
            clean = norm_ws(text)
            return len(clean) < KOREAN_SHORT_MIN_CHARS

        def looks_complete(text: str) -> bool:
            clean = norm_ws(text)
            if not clean:
                return False
            if ends_like_sentence(clean):
                return True
            if src_lang.startswith(CJK_NO_SPACE_PREFIXES):
                return False
            return len(clean) >= MIN_CONFIDENT_CHARS

        def should_apply_cjk_hold(text: str) -> bool:
            if not text:
                return False
            if not src_lang.startswith(CJK_NO_SPACE_PREFIXES):
                return False
            return not ends_like_sentence(text)

        def cjk_hold_ms(text: str) -> int:
            if src_lang.startswith("ko") and not ends_like_sentence(text):
                return max(CJK_PENDING_HOLD_MS, CJK_UNPUNCTUATED_COMMIT_HOLD_MS)
            return CJK_PENDING_HOLD_MS

        def should_hold_short_korean(text: str, speech_final_flag: bool) -> bool:
            if speech_final_flag:
                return False
            return is_short_korean_clause(text)

        SUBSET_SUPPRESS_WINDOW_SEC = 4.0
        MIN_SUBSET_DELTA = 6
        # Minimum length for the tail of a prefix-extension commit to be
        # broadcast as its own delta. Tiny tails (a stray period or "?")
        # aren't worth a translation call and would add visual noise.
        KOREAN_EXTENSION_MIN_DELTA_CHARS = 4
        CJK_NO_SPACE_PREFIXES = ("ko", "zh", "ja")

        async def _reviewed_matches_for_source(src_text_raw: str) -> list[dict[str, Any]]:
            clean_live_src = norm_ws(_preprocess_source_text(src_text_raw, src_lang_full))
            if not clean_live_src or not org_id or not service_key:
                return []
            try:
                return await asyncio.get_running_loop().run_in_executor(
                    None,
                    lambda: get_reviewed_matches(
                        store=multichurch_store,
                        org_id=org_id,
                        service_key=service_key,
                        korean_text=clean_live_src,
                    ),
                )
            except Exception as exc:
                print("[SERMON_REVIEW][progress-error]", exc)
                return []

        def _pmm_previewing_now() -> bool:
            """Return True when PMM has locked a PREVIEW with confidence.

            Used to bypass the is_strongly_incomplete_korean_segment hold
            in commit-flow branches: when PMM is confident it knows what
            segment the pastor is on (top-1 above SCORE_MIN, margin above
            SCORE_MARGIN, streak confirmed), holding a scripture quote
            that ends with a connective particle (e.g., "이르시되") just
            swallows it into a mega-utterance with the following segment.
            Instead, commit the fragment immediately and let PMM confirm
            via the whole_sentence_score path.
            """
            if not pmm_room_state.enabled:
                return False
            state = pmm_room_state.state
            return getattr(state, "kind", None) == "PREVIEW"

        def _pmm_preview_fragment_ratio(pending_text: str) -> float:
            """Return fragment_length / previewed_segment_length as a ratio.

            When the ratio is small (fragment much shorter than segment),
            hold-bypass would cause PMM to confirm on a short prefix,
            advance cursor, and orphan the rest of the sentence — the
            2026-08-15 dup pattern. Use this to gate hold-bypass so it
            only fires when the fragment is close to the full segment
            (i.e., the pastor genuinely finished the segment even though
            it ends grammatically incomplete, like scripture quotes
            ending in 이르시되).

            Returns 0.0 if PMM isn't previewing or the segment can't be
            found — callers should treat that as "don't bypass".
            """
            if not pmm_room_state.enabled or not pending_text:
                return 0.0
            state = pmm_room_state.state
            if getattr(state, "kind", None) != "PREVIEW":
                return 0.0
            seg_id = getattr(state, "seg_id", None)
            if not seg_id:
                return 0.0
            seg = next(
                (s for s in pmm_room_state.segments
                 if str(s.get("segmentId") or "") == seg_id),
                None,
            )
            if not seg:
                return 0.0
            seg_ko = str(seg.get("original") or "")
            seg_stripped = "".join(seg_ko.split())
            frag_stripped = "".join(pending_text.split())
            if not seg_stripped:
                return 0.0
            return len(frag_stripped) / len(seg_stripped)

        # Only bypass the incomplete-Korean hold when the fragment is
        # substantially the whole segment. Below this ratio, holding
        # (and letting subsequent partials join) is safer than force-
        # committing a fragment PMM would then confirm on prematurely.
        _PMM_BYPASS_MIN_RATIO = 0.60

        async def emit_reviewed_segment_matches(src_text_raw: str) -> int:
            nonlocal seq
            matches = await _reviewed_matches_for_source(src_text_raw)
            if not matches:
                return 0

            # Text-level dedup: when the same reviewed English appears at
            # multiple sermon segments (e.g., a scripture callback quoted
            # at S051 AND S078 both = "I am God Almighty."), the fuzzy
            # matcher returns all occurrences. Emitting each one produces
            # duplicate identical broadcasts on the listener page. Track
            # normalized reviewed text within this session and skip repeats.
            emitted = 0
            for match in matches:
                segment_id = str(match.get("segmentId") or "").strip()
                if segment_id and segment_id in emitted_review_segment_ids:
                    continue
                source_text = norm_ws(
                    _preprocess_source_text(
                        str(match.get("original") or src_text_raw),
                        src_lang_full,
                    )
                )
                reviewed_text = _reject_invalid_curated_translation(
                    str(match.get("reviewedText") or ""),
                    src_lang_full,
                    tgt_lang_full,
                    source_kind="sermon-review",
                    source_text=source_text,
                )
                if not reviewed_text:
                    continue
                reviewed_dedup_key = norm_ws(reviewed_text).lower()
                if reviewed_dedup_key and reviewed_dedup_key in emitted_review_text_keys:
                    if segment_id:
                        # Still mark the segment as emitted so future fuzzy
                        # returns of it don't re-enter this loop.
                        emitted_review_segment_ids.add(segment_id)
                    print(
                        f"[SERMON_REVIEW][skip-dup-text] service={service_key} "
                        f"segment={segment_id or '?'} text-key={reviewed_dedup_key[:40]!r}"
                    )
                    continue

                seq += 1
                assigned_seq = seq
                meta_payload: dict[str, Any] = {
                    "mode": "reviewed",
                    "partial": False,
                    "segment_id": assigned_seq,
                    "reviewed_segment_id": segment_id,
                    "rev": 0,
                    "seq": assigned_seq,
                    "is_final": True,
                    "source_text": source_text,
                    "source_version": "sermon-review",
                }
                if org_id:
                    meta_payload["org_id"] = org_id
                if room_id:
                    meta_payload["room_id"] = room_id
                if service_key:
                    meta_payload["service_key"] = service_key
                if church_slug:
                    meta_payload["church_slug"] = church_slug

                live_msg_new = {
                    "mode": "reviewed",
                    "text": reviewed_text,
                    "seq": assigned_seq,
                    "src": {"text": source_text, "lang": src_lang_full},
                    "tgt": {"lang": tgt_lang_full},
                    "meta": meta_payload.copy(),
                }
                if org_id:
                    live_msg_new["orgId"] = org_id
                if room_id:
                    live_msg_new["roomId"] = room_id
                live_msg_legacy = {
                    "type": "translation",
                    "payload": reviewed_text,
                    "lang": tgt_lang_full,
                    "meta": meta_payload.copy(),
                }

                try:
                    await _send_to_producer(live_msg_new)
                    await _send_to_producer(live_msg_legacy)
                    if org_id and room_id:
                        await asyncio.gather(
                            manager.broadcast_room(org_id, room_id, live_msg_new),
                            manager.broadcast_room(org_id, room_id, live_msg_legacy),
                        )
                    else:
                        await asyncio.gather(
                            manager.broadcast(live_msg_new),
                            manager.broadcast(live_msg_legacy),
                        )
                except Exception as exc:
                    print("[SERMON_REVIEW][progress-broadcast-error]", exc)
                    continue

                if segment_id:
                    emitted_review_segment_ids.add(segment_id)
                if reviewed_dedup_key:
                    emitted_review_text_keys.add(reviewed_dedup_key)
                translation_ctx.remember(source_text, reviewed_text)
                emitted += 1
                print(
                    f"[SERMON_REVIEW][progress] service={service_key} "
                    f"segment={segment_id or '?'} seq={assigned_seq}"
                )

                if org_id and room_id:
                    import datetime as _dt

                    _seg_ts = (
                        _dt.datetime.utcnow().isoformat(timespec="milliseconds")
                        + "Z"
                    )
                    asyncio.get_running_loop().run_in_executor(
                        None,
                        lambda _org_id=org_id,
                        _room_id=room_id,
                        _seq=assigned_seq,
                        _source=source_text,
                        _reviewed=reviewed_text,
                        _ts=_seg_ts: _safe_append_segment(
                            _org_id,
                            _room_id,
                            _seq,
                            _source,
                            _reviewed,
                            "reviewed",
                            None,
                            _ts,
                        ),
                    )

            return emitted

        async def send_translation(
            src_text_raw: str,
            *,
            partial: bool,
            live_mode_hint: str | None = None,
            meta_extra: dict[str, Any] | None = None,
            update_ctx: bool = True,
        ) -> None:
            nonlocal seq, _cached_script_version_dg, _cached_script_glossary_dg

            clean_src = norm_ws(_preprocess_source_text(src_text_raw, src_lang_full))
            if not clean_src:
                return

            seq += 1
            assigned_seq = seq
            live_mode = live_mode_hint or ("realtime" if partial else "live")
            meta_payload: dict[str, Any] = {
                "mode": "realtime" if partial else "realtime",
                "partial": partial,
                "segment_id": assigned_seq,
                "rev": 0,
                "seq": assigned_seq,
                "is_final": not partial,
            }
            if meta_extra:
                meta_payload.update(meta_extra)
            meta_payload.setdefault("source_text", clean_src)
            if org_id:
                meta_payload["org_id"] = org_id
            if room_id:
                meta_payload["room_id"] = room_id
            if service_key:
                meta_payload["service_key"] = service_key
            if church_slug:
                meta_payload["church_slug"] = church_slug

            translated = clean_src

            if not partial:
                # Refresh glossary cache when script store version changes
                _sv_dg = script_store.stats(room_id=room_id)[2]
                if _sv_dg != _cached_script_version_dg:
                    _cached_script_version_dg = _sv_dg
                    _cached_script_glossary_dg = script_store.get_keyword_glossary(room_id=room_id)

                # STT vocabulary correction using sermon vocab
                _vocab_set_dg = script_store.get_vocab_set(room_id=room_id)
                if _vocab_set_dg:
                    from app.utils.translate import _stt_vocab_correct
                    clean_src = _stt_vocab_correct(clean_src, _vocab_set_dg)

                _loop = asyncio.get_running_loop()
                script_match, match_score, script_version, script_threshold, _script_examples_dg = await _loop.run_in_executor(
                    None, lambda: script_store.match_with_examples(clean_src, room_id=room_id, target_lang=tgt_lang_full)
                )
                scripture_hit = None
                if src_lang.startswith("ko"):
                    try:
                        scripture_hit = await _loop.run_in_executor(
                            None, detect_scripture_verse, clean_src
                        )
                    except Exception as exc:
                        print("[SCRIPTURE][error]", exc)

                reviewed_text: Optional[str] = None
                if org_id and service_key:
                    try:
                        reviewed_text = await _loop.run_in_executor(
                            None,
                            lambda: get_reviewed_text(
                                store=multichurch_store,
                                org_id=org_id,
                                service_key=service_key,
                                korean_text=clean_src,
                            ),
                        )
                    except Exception as exc:
                        print("[SERMON_REVIEW][lookup-error]", exc)

                if reviewed_text:
                    reviewed_text = _reject_invalid_curated_translation(
                        reviewed_text,
                        src_lang_full,
                        tgt_lang_full,
                        source_kind="sermon-review",
                        source_text=clean_src,
                    )
                if reviewed_text:
                    # Cross-path text-level dedup — mirrors the check in
                    # emit_reviewed_segment_matches (b360e6e6). Without this,
                    # a manuscript segment containing multiple sentences
                    # ("...해라.' 그렇게 말씀하지 않으십니다.") gets its full
                    # reviewed English rebroadcast each time the pastor
                    # speaks one of its component sentences — visible in
                    # the 2026-08-15 log as "From now on, follow this
                    # plan…" broadcast 3× at seq=29/30/34.
                    #
                    # When this guard fires, SUPPRESS the broadcast entirely
                    # (return without emitting). Earlier revision fell through
                    # to live GPT translation — but that produced a
                    # differently-worded LIVE English AFTER the same
                    # sentence's REVIEWED English had already been shown via
                    # the interim preview path. Listener saw the sentence
                    # twice with different wording ("The first thing God
                    # tells Abram is not what Abram must do," followed by
                    # "The first thing God says is not what Abraham should
                    # do, but who God Himself is."). Skipping the fallback
                    # keeps the preview text as the only broadcast.
                    reviewed_dedup_key = norm_ws(reviewed_text).lower()
                    if (
                        reviewed_dedup_key
                        and reviewed_dedup_key in emitted_review_text_keys
                    ):
                        print(
                            f"[SERMON_REVIEW][skip-dup-text] path=send_translation "
                            f"suppress-live=true service={service_key} "
                            f"text-key={reviewed_dedup_key[:40]!r}"
                        )
                        return
                if reviewed_text:
                    translated = reviewed_text
                    live_mode = "reviewed"
                    meta_payload.update(
                        {
                            "mode": "reviewed",
                            "source_version": "sermon-review",
                        }
                    )
                    if update_ctx:
                        translation_ctx.remember(clean_src, translated)
                    emitted_review_text_keys.add(reviewed_dedup_key)
                    print(
                        f"[SERMON_REVIEW][match] service={service_key} "
                        f"seq={assigned_seq}"
                    )
                elif scripture_hit:
                    translated = scripture_hit.text
                    live_mode = "live"
                    meta_payload.update(
                        {
                            "kind": "scripture",
                            "reference": scripture_hit.reference,
                            "reference_ko": scripture_hit.source_reference,
                            "reference_en": scripture_hit.reference_en or scripture_hit.reference,
                            "version": scripture_hit.version,
                            "source_version": scripture_hit.source_version,
                            "book": scripture_hit.book,
                            "book_en": scripture_hit.book_en or scripture_hit.book,
                            "chapter": scripture_hit.chapter,
                            "verse": scripture_hit.verse,
                            "end_verse": scripture_hit.end_verse,
                            "source_text": scripture_hit.source_text,
                        }
                    )
                    print(f"[SCRIPTURE] matched {scripture_hit.reference}")
                    if update_ctx:
                        translation_ctx.remember(clean_src, translated)
                elif script_match:
                    translated = script_match.target
                    live_mode = "pre"
                    meta_payload.update(
                        {
                            "mode": "pre",
                            "match_score": round(match_score, 4),
                            "matched_source": script_match.source,
                            "source_text": script_match.source,
                            "source_version": f"pre-script@{script_version}",
                            "threshold": script_threshold,
                        }
                    )
                    if update_ctx:
                        translation_ctx.remember(clean_src, translated)
                else:
                    if src_lang == tgt_lang and src_lang_full == tgt_lang_full:
                        translated = clean_src
                    else:
                        try:
                            custom_prompt, service_prompt = _cached_prompt_overrides(org_id)
                            _token_msg_base: dict[str, Any] = {
                                "type": "translation_stream_token",
                                "seq": assigned_seq,
                            }
                            if org_id:
                                _token_msg_base["orgId"] = org_id
                            if room_id:
                                _token_msg_base["roomId"] = room_id

                            async def _on_token(token: str) -> None:
                                msg = {**_token_msg_base, "token": token}
                                try:
                                    if org_id and room_id:
                                        await manager.broadcast_room(org_id, room_id, msg)
                                    else:
                                        await manager.broadcast(msg)
                                except Exception:
                                    pass

                            translated, limit_meta = await _translate_streaming_guarded(
                                clean_src,
                                src_lang_full,
                                tgt_lang_full,
                                org_id=org_id,
                                host_uid=host_uid_claim,
                                ctx=translation_ctx,
                                update_ctx=update_ctx,
                                custom_prompt=custom_prompt,
                                service_prompt=service_prompt,
                                script_examples=_script_examples_dg,
                                script_glossary=_cached_script_glossary_dg,
                                on_token=_on_token,
                            )
                            if limit_meta:
                                meta_payload.update(limit_meta)
                        except Exception as e:
                            print("[TX] error:", e)
                            translated = ""
                            meta_payload.update(_fail_open_meta(e))
            else:
                # previews: skip scripture/script matching for speed
                if src_lang == tgt_lang and src_lang_full == tgt_lang_full:
                    translated = clean_src
                else:
                    try:
                        custom_prompt, _service_prompt = _cached_prompt_overrides(org_id)
                        # Partial previews use a compact prompt (no Bible names block,
                        # no full service scripture) to cut ~1000-1500 prompt tokens and
                        # reduce time-to-first-token by ~300-600 ms.
                        translated, limit_meta = await _translate_text_guarded(
                            clean_src,
                            src_lang_full,
                            tgt_lang_full,
                            org_id=org_id,
                            host_uid=host_uid_claim,
                            ctx=translation_ctx,
                            update_ctx=update_ctx,
                            custom_prompt=custom_prompt,
                            service_prompt="",
                            compact_prompt=True,
                            max_tokens=120,
                            model_override=ENV.PARTIAL_TRANSLATION_MODEL,
                        )
                        if limit_meta:
                            meta_payload.update(limit_meta)
                    except Exception as e:
                        print("[TX][preview] error:", e)
                        translated = ""
                        meta_payload.update(_fail_open_meta(e))

            translated = _suppress_invalid_translation_output(
                translated,
                src_lang_full,
                tgt_lang_full,
                meta_payload,
            )

            # Server-side TTS (Deepgram + GPT path): only for the final commit,
            # when the translated text is non-empty and we have an org/room.
            will_broadcast_server_tts = bool(
                not partial
                and translated
                and translated.strip()
                and org_id
                and room_id
                and LISTENER_SERVER_TTS_ENABLED
                and "deepgram" in LISTENER_SERVER_TTS_ENGINES
            )
            if will_broadcast_server_tts:
                meta_payload["expect_server_audio"] = True

            live_msg_new = {
                "mode": live_mode,
                "text": translated,
                "seq": assigned_seq,
                "src": {"text": clean_src, "lang": src_lang_full},
                "tgt": {"lang": tgt_lang_full},
                "meta": meta_payload.copy(),
            }
            if org_id:
                live_msg_new["orgId"] = org_id
            if room_id:
                live_msg_new["roomId"] = room_id
            live_msg_legacy = {
                "type": "translation",
                "payload": translated,
                "lang": tgt_lang_full,
                "meta": meta_payload.copy(),
            }

            try:
                sent_new = await _send_to_producer(live_msg_new)
                sent_legacy = await _send_to_producer(live_msg_legacy)
                if not sent_new or not sent_legacy:
                    print("[DG] producer socket already closed; skipped echo back to host")
            except Exception:
                pass

            try:
                if partial:
                    probe.mark_t1()
                else:
                    probe.mark_t2()
                if org_id and room_id:
                    await asyncio.gather(
                        manager.broadcast_room(org_id, room_id, live_msg_new),
                        manager.broadcast_room(org_id, room_id, live_msg_legacy),
                    )
                else:
                    await asyncio.gather(
                        manager.broadcast(live_msg_new),
                        manager.broadcast(live_msg_legacy),
                    )
                print(f"[BROADCAST] seq={assigned_seq} '{translated[:60]}'")
            except Exception as e:
                print("[DG] broadcast error:", e)

            # Kick off server-TTS synth + audio broadcast AFTER the text so
            # listener sees the caption without waiting on TTS latency.
            if will_broadcast_server_tts:
                probe.mark_t3()
                asyncio.create_task(
                    _broadcast_listener_server_tts(
                        org_id,
                        room_id,
                        translated,
                        tgt_lang_full,
                        "deepgram",
                    )
                )

            if not partial:
                probe.emit_and_reset()

            if not partial and org_id and room_id and clean_src and translated:
                import datetime as _dt
                _seg_ts = _dt.datetime.utcnow().isoformat(timespec="milliseconds") + "Z"
                _seg_score = meta_payload.get("match_score") if live_mode == "pre" else None
                asyncio.get_running_loop().run_in_executor(
                    None,
                    lambda: _safe_append_segment(
                        org_id, room_id, assigned_seq, clean_src, translated, live_mode,
                        _seg_score, _seg_ts,
                    ),
                )

        async def emit_preview(src_text_raw: str):
            nonlocal last_preview_norm
            if not early_commit:
                return
            clean = norm_ws(src_text_raw)
            if not clean:
                return
            if clean == last_preview_norm:
                return
            last_preview_norm = clean
            await send_translation(src_text_raw, partial=True, live_mode_hint="realtime", update_ctx=False)

        async def pmm_broadcast_actions(actions: list) -> None:
            """Handle progressive-matcher display actions by broadcasting
            reviewed-mode messages to the listener room. ConfirmAndAdvanceCursor
            and RequestLiveTranslation are handled by the commit path, not here."""
            if not (org_id and room_id and pmm_room_state.enabled):
                return
            for action in actions:
                now_ms = int(time.time() * 1000)
                trace = pmm_room_state.trace
                payload: Optional[dict] = None
                if isinstance(action, PMMShowPreview):
                    pmm_room_state.preview_shown_at_ms = now_ms
                    if trace:
                        trace.mark_preview(
                            seg_id=action.seg_id,
                            lock_score=pmm_room_state.state.lock_score,
                            prefix_len=pmm_room_state.state.confirmations,
                        )
                    # Dedup CHECK (not just add): if emit_reviewed_segment_matches
                    # or send_translation already broadcast this reviewed
                    # English earlier this session, skip this PMM preview
                    # broadcast. 2026-08-15 screenshot showed the exact
                    # dup: emit_reviewed_segment_matches fired on an
                    # interim partial ("segment=S196 seq=3") and
                    # immediately after PMM entered PREVIEW for the same
                    # S196 and rebroadcast the identical reviewed English.
                    # Track BOTH ways: add to the set on emission so
                    # downstream paths dedup too, but read the set first
                    # to catch when we're the second in line.
                    _pmm_review_key = norm_ws(action.reviewed_text or "").lower()
                    if _pmm_review_key and _pmm_review_key in emitted_review_text_keys:
                        print(
                            f"[PMM][skip-dup-preview] seg={action.seg_id} "
                            f"text-key={_pmm_review_key[:40]!r}"
                        )
                        continue  # skip broadcast; already emitted this session
                    if _pmm_review_key:
                        emitted_review_text_keys.add(_pmm_review_key)
                    payload = {
                        "type": "translation",
                        "text": action.reviewed_text,
                        "payload": action.reviewed_text,
                        "lang": tgt_lang_full,
                        "meta": {
                            "mode": "reviewed",
                            "kind": "preview",
                            "seg_id": action.seg_id,
                            "utterance_id": trace.utterance_id if trace else None,
                        },
                        "orgId": org_id,
                        "roomId": room_id,
                        "pipelineTrace": trace.to_broadcast_payload() if trace else None,
                    }
                elif isinstance(action, PMMReplacePreview):
                    pmm_room_state.preview_shown_at_ms = now_ms
                    if trace:
                        trace.mark_corrective_replacement(
                            from_seg_id=action.from_seg_id, to_seg_id=action.to_seg_id
                        )
                    _pmm_review_key = norm_ws(action.reviewed_text or "").lower()
                    if _pmm_review_key and _pmm_review_key in emitted_review_text_keys:
                        print(
                            f"[PMM][skip-dup-preview] kind=replace "
                            f"seg={action.to_seg_id} "
                            f"text-key={_pmm_review_key[:40]!r}"
                        )
                        continue
                    if _pmm_review_key:
                        emitted_review_text_keys.add(_pmm_review_key)
                    payload = {
                        "type": "translation",
                        "text": action.reviewed_text,
                        "payload": action.reviewed_text,
                        "lang": tgt_lang_full,
                        "meta": {
                            "mode": "reviewed",
                            "kind": "preview_replace",
                            "from_seg_id": action.from_seg_id,
                            "seg_id": action.to_seg_id,
                            "utterance_id": trace.utterance_id if trace else None,
                        },
                        "orgId": org_id,
                        "roomId": room_id,
                        "pipelineTrace": trace.to_broadcast_payload() if trace else None,
                    }
                elif isinstance(action, PMMClearPreview):
                    pmm_room_state.preview_shown_at_ms = None
                    if trace:
                        trace.mark_deviation()
                    payload = {
                        "type": "translation",
                        "text": "",
                        "payload": "",
                        "lang": tgt_lang_full,
                        "meta": {
                            "mode": "reviewed",
                            "kind": "preview_clear",
                            "utterance_id": trace.utterance_id if trace else None,
                        },
                        "orgId": org_id,
                        "roomId": room_id,
                    }
                if payload is None:
                    continue
                try:
                    await manager.broadcast_room(org_id, room_id, payload)
                    if trace:
                        trace.mark_broadcast_sent()
                except Exception as exc:
                    print("[PMM][broadcast-error]", exc)

        async def commit_now(src_text_raw: str):
            nonlocal pending_src, pending_task, pending_speech_final, last_preview_norm, latest_partial, latest_partial_at, held_src
            if not src_text_raw or not src_text_raw.strip():
                return

            normalized = norm_ws(src_text_raw)
            if not normalized:
                return

            last_norm = getattr(commit_now, "_last_norm", "")
            last_ts = getattr(commit_now, "_last_commit_ts", 0.0)
            if normalized == last_norm:
                return

            # Continuation-suppress: if the new commit's Korean is a
            # substring of a recently PMM-confirmed segment's Korean
            # (within CONFIRMED_KO_WINDOW_SEC), this is the rest of the
            # sentence PMM already broadcast the reviewed English for.
            # Skip the commit — otherwise we get the 2026-08-15
            # screenshot dup: reviewed English shown via PREVIEW +
            # live-translated continuation shown right after.
            _now_ts = time.time()
            recent_confirmed_ko[:] = [
                (ts, ko) for ts, ko in recent_confirmed_ko
                if _now_ts - ts <= _CONFIRMED_KO_WINDOW_SEC
            ]
            if src_lang.startswith("ko") and recent_confirmed_ko:
                _new_stripped = norm_ws(src_text_raw).replace(" ", "")
                # Particle-stripped variant catches Deepgram particle-swap/drop
                # cases (예수님을↔예수님은, 이야기의↔이야기, 한가운데로↔한가운데)
                # where the exact substring check below fails. See hangul.py
                # `strip_ko_particles` docstring for the STT rationale.
                _new_particles = strip_ko_particles(src_text_raw)
                for _ts, _ko in recent_confirmed_ko:
                    _confirmed_stripped = norm_ws(_ko).replace(" ", "")
                    _confirmed_particles = strip_ko_particles(_ko)
                    if not _new_stripped or not _confirmed_stripped:
                        continue
                    # Exact-char substring check (fires when Deepgram heard
                    # the tail identically to the sermon segment's Korean).
                    # Length gate prevents tiny commits like "그" or "네"
                    # from matching every confirmed segment.
                    if len(_new_stripped) >= 4 and _new_stripped in _confirmed_stripped:
                        print(
                            f"[A][skip][continuation] "
                            f"src='{src_text_raw[:50]}' "
                            f"is-substring-of recent-confirmed='{_ko[:50]}'"
                        )
                        pending_src = None
                        pending_speech_final = False
                        held_src = None
                        if pending_task and not pending_task.done():
                            pending_task.cancel()
                        pending_task = None
                        return
                    # Particle-tolerant substring check (fires when Deepgram
                    # swapped or dropped a particle but the content morphemes
                    # match). Higher length gate (8) because stripping removes
                    # 1-2 chars per word and shorter overlaps become risky.
                    if (
                        len(_new_particles) >= 8
                        and _new_particles in _confirmed_particles
                    ):
                        print(
                            f"[A][skip][continuation-particles] "
                            f"src='{src_text_raw[:50]}' "
                            f"stripped='{_new_particles[:50]}' "
                            f"matches recent-confirmed='{_ko[:50]}'"
                        )
                        pending_src = None
                        pending_speech_final = False
                        held_src = None
                        if pending_task and not pending_task.done():
                            pending_task.cancel()
                        pending_task = None
                        return

            # Punctuation-agnostic dedup: Deepgram sometimes emits the
            # SAME sentence twice with only punctuation differing (e.g.
            # "하나님 자신이 누구신가? 하는 것입니다." on one final and
            # "하나님 자신이 누구신가 하는 것입니다." on the next). The
            # exact-match check above misses these because norm_ws
            # doesn't strip punctuation. If the punctuation-stripped
            # forms match and the previous commit was recent, treat as
            # a duplicate.
            def _strip_dedup_punct(text: str) -> str:
                # Strip ASCII + full-width punctuation and whitespace so
                # `?`/`.`/`!` variations collapse to the same key.
                out = []
                for ch in text:
                    if ch.isspace():
                        continue
                    if ch in '.,;:!?"\'()[]{}·-—…“”‘’「」『』〈〉《》?!.,':
                        continue
                    out.append(ch)
                return "".join(out)
            if (
                last_norm
                and _strip_dedup_punct(normalized) == _strip_dedup_punct(last_norm)
                and (time.time() - last_ts) < SUBSET_SUPPRESS_WINDOW_SEC
            ):
                print(f"[A][skip][punct-dup] normalized='{normalized[:60]}'")
                pending_src = None
                pending_speech_final = False
                held_src = None
                if pending_task and not pending_task.done():
                    pending_task.cancel()
                pending_task = None
                return

            # Small-edit-distance dedup: Deepgram occasionally emits a
            # near-duplicate correction like "이제 칠 자를" then "이제 칠
            # 절을" for the same audio. The strings share a long prefix
            # but diverge by 1-2 characters, so the exact/punct/extension
            # guards don't catch them. If the previous commit was very
            # recent and the character-level Levenshtein distance is
            # small relative to length, treat as a correction and skip.
            if (
                last_norm
                and (time.time() - last_ts) < 1.5  # short window — this is a correction
                and abs(len(normalized) - len(last_norm)) <= 3
            ):
                _stripped_new = _strip_dedup_punct(normalized)
                _stripped_prev = _strip_dedup_punct(last_norm)
                if (
                    _stripped_new
                    and _stripped_prev
                    and abs(len(_stripped_new) - len(_stripped_prev)) <= 3
                ):
                    # Cheap same-length char diff count. For different
                    # lengths, count length delta plus mismatches in
                    # the overlapping prefix.
                    def _rough_edit_diff(a: str, b: str) -> int:
                        if a == b:
                            return 0
                        min_len = min(len(a), len(b))
                        diffs = sum(1 for i in range(min_len) if a[i] != b[i])
                        diffs += abs(len(a) - len(b))
                        return diffs
                    _diff = _rough_edit_diff(_stripped_new, _stripped_prev)
                    if _diff > 0 and _diff <= 3:
                        print(
                            f"[A][skip][edit-dup] diff={_diff} "
                            f"prev='{last_norm[:50]}' new='{normalized[:50]}'"
                        )
                        pending_src = None
                        pending_speech_final = False
                        held_src = None
                        if pending_task and not pending_task.done():
                            pending_task.cancel()
                        pending_task = None
                        return

            # Extend-after-commit dedup: when the client-triggered finalize
            # commits a sentence at a partial's sentence boundary and Deepgram
            # then keeps extending the same utterance ("...않습니다." then
            # "...않습니다. 왜 그렇습니까?"), the second commit would broadcast
            # the whole thing again, overlapping the first line already on
            # screen. Detect the prefix extension and reduce the payload to
            # just the delta so the listener sees the new part as its own
            # line (matching what would happen if Deepgram had cleanly split
            # the utterance in the first place).
            if (
                last_norm
                and normalized.startswith(last_norm)
                and len(normalized) > len(last_norm)
                and (time.time() - last_ts) < SUBSET_SUPPRESS_WINDOW_SEC
            ):
                delta_text = normalized[len(last_norm):].lstrip(" .,!?。？！…")
                if len(delta_text) < KOREAN_EXTENSION_MIN_DELTA_CHARS:
                    print(f"[A][skip][extension-too-short] delta='{delta_text}'")
                    pending_src = None
                    pending_speech_final = False
                    held_src = None
                    if pending_task and not pending_task.done():
                        pending_task.cancel()
                    pending_task = None
                    return
                print(f"[A][extension] prev='{last_norm[-40:]}' delta='{delta_text}'")
                src_text_raw = delta_text
                normalized = delta_text

            if last_norm and len(normalized) < len(last_norm):
                delta = len(last_norm) - len(normalized)
                subset_lang = src_lang.startswith(CJK_NO_SPACE_PREFIXES)
                no_space = " " not in normalized and " " not in last_norm
                if subset_lang and no_space and delta >= MIN_SUBSET_DELTA:
                    is_edge_subset = last_norm.startswith(normalized) or last_norm.endswith(normalized)
                    recent_commit = (time.time() - last_ts) < SUBSET_SUPPRESS_WINDOW_SEC
                    if is_edge_subset and recent_commit:
                        print("[A][skip][subset]", normalized)
                        pending_src = None
                        pending_speech_final = False
                        held_src = None
                        if pending_task and not pending_task.done():
                            pending_task.cancel()
                        pending_task = None
                        return

            setattr(commit_now, "_last_norm", normalized)
            setattr(commit_now, "_last_commit_ts", time.time())
            setattr(commit_now, "_last_src", src_text_raw)

            pmm_confirmed = False
            pmm_was_previewing = False
            pmm_preview_seg_id: str | None = None
            if pmm_room_state.enabled:
                trace = pmm_room_state.ensure_trace()
                now_ms = int(time.time() * 1000)
                current_state = pmm_room_state.state
                # Snapshot PREVIEW state BEFORE pmm_advance so we can detect
                # the hold-bypass-then-no-confirm case: PMM had a locked
                # preview (its reviewed English was already broadcast via
                # pmm_broadcast_actions), then hold-bypass committed a
                # fragment that doesn't confirm the preview. Falling through
                # to live translation would broadcast a stray live rendering
                # of the fragment ("약속을" → "covenant") ALONGSIDE the
                # already-shown full sentence — the exact user-visible dup
                # from the 2026-08-15 screenshot.
                if current_state.kind == "PREVIEW":
                    pmm_was_previewing = True
                    pmm_preview_seg_id = getattr(current_state, "seg_id", None)
                if (
                    current_state.kind == "PREVIEW"
                    and pmm_room_state.preview_shown_at_ms is not None
                    and current_state.preview_shown_at_ms != pmm_room_state.preview_shown_at_ms
                ):
                    current_state = _dc_replace(
                        current_state,
                        preview_shown_at_ms=pmm_room_state.preview_shown_at_ms,
                    )
                # Match the interim path's cold-start widening so a preview lit
                # under the wide window can still be located at commit.
                _pmm_effective_config = (
                    _dc_replace(PMM_CONFIG, search_window_forward=max(len(pmm_room_state.segments), PMM_CONFIG.search_window_forward))
                    if pmm_room_state.cursor == 0
                    else PMM_CONFIG
                )
                try:
                    new_state, pmm_actions = pmm_advance(
                        current_state,
                        PMMCommitEvent(full_text=src_text_raw, now_ms=now_ms),
                        cursor=pmm_room_state.cursor,
                        segments=pmm_room_state.segments,
                        config=_pmm_effective_config,
                    )
                    pmm_room_state.state = new_state
                    for action in pmm_actions:
                        if isinstance(action, PMMConfirmAndAdvanceCursor):
                            pmm_room_state.advance_cursor_to(action.seg_id)
                            trace.mark_committed(
                                whole_sentence_score=None, source="reviewed"
                            )
                            trace.emit()
                            pmm_room_state.reset_for_next_utterance()
                            pmm_confirmed = True
                            print(
                                f"[PMM] confirmed seg={action.seg_id} "
                                f"cursor→{pmm_room_state.cursor}"
                            )
                            # Track the confirmed segment's Korean so the
                            # continuation-suppress check at commit_now
                            # entry can suppress the rest-of-sentence
                            # utterances that follow a hold-bypass confirm.
                            _confirmed_ko: str = ""
                            try:
                                _confirmed_seg = next(
                                    (s for s in pmm_room_state.segments
                                     if str(s.get("segmentId") or "") == action.seg_id),
                                    None
                                )
                                if _confirmed_seg:
                                    _confirmed_ko = str(_confirmed_seg.get("original") or "").strip()
                                    if _confirmed_ko:
                                        recent_confirmed_ko.append((time.time(), _confirmed_ko))
                            except Exception:
                                pass

                            # Tail-recycle: when Deepgram merged the next
                            # short segment into the same output (e.g.
                            # "…말합니다. 주께서" absorbed S227), extract
                            # the trailing portion beyond the confirmed
                            # segment and re-inject as a fresh PMM interim
                            # so the absorbed segment gets its own preview
                            # cycle. Only fires when committed text
                            # substantially overflows segment length.
                            _pmm_tail = _pmm_extract_tail_after_commit(
                                src_text_raw, _confirmed_ko
                            )
                            if _pmm_tail:
                                try:
                                    _tail_state, _tail_actions = pmm_advance(
                                        pmm_room_state.state,
                                        PMMInterimEvent(prefix=_pmm_tail, now_ms=now_ms),
                                        cursor=pmm_room_state.cursor,
                                        segments=pmm_room_state.segments,
                                        config=_pmm_effective_config,
                                    )
                                    pmm_room_state.state = _tail_state
                                    _tail_action_kinds = [
                                        type(a).__name__ for a in _tail_actions
                                    ]
                                    print(
                                        f"[PMM][tail-recycle] "
                                        f"prev_seg={action.seg_id} "
                                        f"tail='{_pmm_tail[:60]}' "
                                        f"cursor={pmm_room_state.cursor} "
                                        f"actions={_tail_action_kinds}"
                                    )
                                    if _tail_actions:
                                        await pmm_broadcast_actions(_tail_actions)
                                except Exception as exc:
                                    print(f"[PMM][tail-recycle-error] {exc}")
                        elif isinstance(action, PMMRequestLiveTranslation):
                            trace.mark_committed(
                                whole_sentence_score=None, source="live"
                            )
                            trace.mark_live_requested()
                            # fall through to normal commit path below
                except Exception as exc:
                    print("[PMM][commit-error]", exc)

            # Trust-PMM-preview guard: if PMM was in PREVIEW at commit entry
            # AND did NOT confirm this commit, the previewed segment's
            # reviewed English was already broadcast via pmm_broadcast_actions.
            # Falling through to live/reviewed emission now would broadcast a
            # SECOND English string for the same intent — visible as
            # duplication. Skip the fall-through and let PMM's preview stand.
            if (
                not pmm_confirmed
                and pmm_was_previewing
                and pmm_preview_seg_id
            ):
                print(
                    f"[A][skip][pmm-preview-shown] seg={pmm_preview_seg_id} "
                    f"src='{src_text_raw[:60]}' — preview already broadcast"
                )
                last_preview_norm = ""
                latest_partial = ""
                latest_partial_at = 0.0
                pending_src = None
                pending_speech_final = False
                held_src = None
                if pending_task and not pending_task.done():
                    pending_task.cancel()
                pending_task = None
                return

            if pmm_confirmed:
                # Reviewed English already on screen from the preview; skip
                # the normal commit-path re-broadcast.
                last_preview_norm = ""
                latest_partial = ""
                latest_partial_at = 0.0
                pending_src = None
                pending_speech_final = False
                held_src = None
                if pending_task and not pending_task.done():
                    pending_task.cancel()
                pending_task = None
                return

            reviewed_matches = await _reviewed_matches_for_source(src_text_raw)
            if reviewed_matches:
                emitted = await emit_reviewed_segment_matches(src_text_raw)
                print(
                    f"[SERMON_REVIEW][final-skip-combined] "
                    f"matches={len(reviewed_matches)} emitted={emitted}"
                )
                # Sync PMM cursor from OLD commit-time matches so the tight
                # search window keeps tracking the pastor when PMM's own
                # interim scoring misses (short/paraphrased sentences fall
                # below SCORE_MIN=0.84 but still match at commit via the
                # whole-sentence lookup in emit_reviewed_segment_matches).
                #
                # Pick the NEAREST forward match, not the farthest. A repeated
                # scripture quote (e.g., Genesis 17:1 appearing at both S013
                # and S078) returns multiple matches; taking max_idx would
                # leap the cursor past dozens of segments the pastor hasn't
                # spoken yet, and PMM's ±window would then lock onto the
                # wrong stretch of the sermon for the rest of the service.
                # 2026-08-14 test log showed exactly this: a scripture quote
                # near S013 caused a cursor-sync 12→78, after which every
                # subsequent preview missed until the pastor finally caught
                # up to S078+ near the end.
                if pmm_room_state.enabled and pmm_room_state.segments:
                    seg_id_to_idx = {
                        str(seg.get("segmentId") or ""): idx
                        for idx, seg in enumerate(pmm_room_state.segments)
                    }
                    best_idx: int | None = None
                    best_seg_id = None
                    for match in reviewed_matches:
                        mid = str(match.get("segmentId") or "").strip()
                        if not mid:
                            continue
                        idx = seg_id_to_idx.get(mid, -1)
                        if idx < pmm_room_state.cursor:
                            continue  # already past
                        if best_idx is None or idx < best_idx:
                            best_idx = idx
                            best_seg_id = mid
                    # Max-jump guard. When the pastor reads a scripture that
                    # appears only as short callbacks later in the manuscript
                    # (e.g. "나는 전능한 하나님이라" verbatim at S051/S078 but
                    # embedded inside the longer S015 verse), the fuzzy
                    # matcher may not return S015 (length mismatch pulls its
                    # similarity below threshold). The smallest forward match
                    # is then a distant callback — jumping to it strands PMM
                    # for the next 30+ segments. Cap the sync so a suspicious
                    # jump is silently refused instead of cascading. Real
                    # sequential misses recover in 1-4 segments; anything
                    # >10 is almost certainly a wrong-scripture-callback match.
                    PMM_CURSOR_SYNC_MAX_JUMP = 10
                    if best_seg_id is not None and best_idx + 1 > pmm_room_state.cursor:
                        prev_cursor = pmm_room_state.cursor
                        jump = (best_idx + 1) - prev_cursor
                        if jump > PMM_CURSOR_SYNC_MAX_JUMP:
                            print(
                                f"[PMM] cursor-sync-skip {prev_cursor}→{best_idx+1} "
                                f"(jump={jump} > {PMM_CURSOR_SYNC_MAX_JUMP}) "
                                f"via seg={best_seg_id} — likely wrong-scripture-callback"
                            )
                        else:
                            pmm_room_state.advance_cursor_to(best_seg_id)
                            print(
                                f"[PMM] cursor-sync {prev_cursor}→{pmm_room_state.cursor} "
                                f"via commit-time reviewed match seg={best_seg_id}"
                            )
            else:
                print(f"[A] FINAL {src_lang_full}->{tgt_lang_full} src='{src_text_raw}'")
                await send_translation(src_text_raw, partial=False, live_mode_hint="live", update_ctx=True)

            last_preview_norm = ""
            latest_partial = ""
            latest_partial_at = 0.0
            pending_src = None
            pending_speech_final = False
            held_src = None
            if pending_task and not pending_task.done():
                pending_task.cancel()
            pending_task = None

            if pmm_room_state.enabled and pmm_room_state.trace is not None:
                pmm_room_state.trace.mark_live_arrived()
                pmm_room_state.trace.emit()
                pmm_room_state.reset_for_next_utterance()

        async def arm_timer(wait_override_ms: int | None = None):
            nonlocal pending_task
            if pending_task and not pending_task.done():
                pending_task.cancel()

            snap = pending_src or ""
            wait_ms = wait_override_ms if wait_override_ms is not None else COMMIT_WAIT_MS

            async def _wait_and_commit(snap: str, delay_ms: int):
                try:
                    await asyncio.sleep(delay_ms / 1000.0)
                    if pending_src and norm_ws(pending_src) == norm_ws(snap):
                        if (
                            src_lang.startswith("ko")
                            and is_strongly_incomplete_korean_segment(pending_src)
                        ):
                            _ratio = _pmm_preview_fragment_ratio(pending_src)
                            if _pmm_previewing_now() and _ratio >= _PMM_BYPASS_MIN_RATIO:
                                print(
                                    f"[A][hold-bypass][pmm-preview] "
                                    f"seg={pmm_room_state.state.seg_id} "
                                    f"ratio={_ratio:.2f} "
                                    f"src='{pending_src[:60]}'"
                                )
                            else:
                                # Either PMM isn't previewing OR the fragment
                                # is too short to trust as "the whole
                                # segment" — hold so next partial can join.
                                print("[A][hold][incomplete-ko]", pending_src)
                                return
                        await commit_now(pending_src)
                except asyncio.CancelledError:
                    pass

            pending_task = asyncio.create_task(_wait_and_commit(snap, wait_ms))

        async def flush_on_finalize():
            nonlocal latest_partial, latest_partial_at
            while True:
                try:
                    await finalize_event.wait()
                except asyncio.CancelledError:
                    break
                finalize_event.clear()

                if early_commit and chunker:
                    try:
                        now_ms = int(time.time() * 1000)
                        for piece in chunker.finalize(now_ms):
                            await emit_preview(piece)
                    except Exception as exc:
                        print("[EARLY][finalize][error]", exc)

                # Grace window before falling back to the latest partial:
                # the client-side finalize sometimes fires on a partial's
                # sentence-boundary just as Deepgram is about to emit the
                # corrected final. Without the delay, the interim (which
                # may contain a mishearing like "칠 자를" for "칠 절을")
                # commits, and Deepgram's proper final then commits AGAIN
                # a moment later — the listener sees the same utterance
                # broadcast twice with different English. Waiting ~350ms
                # lets Deepgram's is_final=True arrive first; if it does,
                # pending_src gets set and the fallback branch below skips.
                try:
                    await asyncio.sleep(0.35)
                except asyncio.CancelledError:
                    break

                finalize_src = pending_src
                used_latest_partial_fallback = False
                if (
                    not finalize_src
                    and latest_partial
                    and (time.monotonic() - latest_partial_at) <= 2.0
                    and ends_like_sentence(latest_partial)
                ):
                    finalize_src = latest_partial
                    used_latest_partial_fallback = True
                    print("[A][finalize][latest-partial-fallback]", finalize_src)

                if finalize_src:
                    try:
                        _fin_ratio = _pmm_preview_fragment_ratio(finalize_src)
                        _fin_bypass_ok = (
                            _pmm_previewing_now() and _fin_ratio >= _PMM_BYPASS_MIN_RATIO
                        )
                        if (
                            src_lang.startswith("ko")
                            and is_strongly_incomplete_korean_segment(finalize_src)
                            and not _fin_bypass_ok
                        ):
                            # Hold if PMM is NOT confident OR the fragment
                            # is too short vs its previewed segment. Same
                            # ratio gate as the DG speech_final branch.
                            print("[A][hold][finalize-incomplete-ko]", finalize_src)
                        elif (
                            not used_latest_partial_fallback
                            and should_hold_short_korean(finalize_src, pending_speech_final)
                        ):
                            await arm_timer(cjk_hold_ms(finalize_src))
                        else:
                            if (
                                src_lang.startswith("ko")
                                and is_strongly_incomplete_korean_segment(finalize_src)
                                and _fin_bypass_ok
                            ):
                                print(
                                    f"[A][hold-bypass][pmm-preview] "
                                    f"path=finalize seg={pmm_room_state.state.seg_id} "
                                    f"ratio={_fin_ratio:.2f} "
                                    f"src='{finalize_src[:60]}'"
                                )
                            await commit_now(finalize_src)
                    except Exception:
                        pass

        finalize_task = asyncio.create_task(flush_on_finalize())

        try:
            async for raw in dg:  # <-- dg is in scope (captured from outer function)
                try:
                    evt = json.loads(raw)
                except Exception:
                    continue

                evt_type = evt.get("type")

                if evt_type == "UtteranceEnd":
                    if (
                        held_src
                        and pending_src
                        and norm_ws(held_src) == norm_ws(pending_src)
                    ):
                        print(
                            f"[DG][utterance-end] held='{held_src}' "
                            f"pending='{pending_src}' match=True"
                        )
                        print(f"[DG][commit][utterance-end] src='{pending_src}'")
                        force_src = pending_src
                        held_src = None
                        await commit_now(force_src)
                    elif (
                        pending_src
                        and src_lang.startswith("ko")
                        and is_strongly_incomplete_korean_segment(pending_src)
                        and not _pmm_previewing_now()
                    ):
                        # Stuck-pending fallback. Only fire when PMM is
                        # NOT in PREVIEW — if PMM has locked a preview,
                        # its reviewed English is already on-screen and
                        # force-committing the fragment would cause PMM
                        # to confirm on the short fragment (fragment vs
                        # full segment length is often 25-45%), which
                        # advances cursor prematurely and orphans the
                        # rest of the sentence as a live-translated
                        # broadcast. That's the 2026-08-15 dup pattern
                        # the user has been seeing: reviewed English
                        # via PMM PREVIEW + live English of the
                        # continuation.
                        #
                        # When PMM is NOT previewing, this is the
                        # original "pastor spoke a fragment and stopped"
                        # case ac38a8d7 was written for — flush the
                        # fragment as live translation so the listener
                        # sees something instead of silence.
                        print(
                            f"[DG][utterance-end][stuck-incomplete] "
                            f"pending='{pending_src[:80]}' — force-committing"
                        )
                        force_src = pending_src
                        held_src = None
                        await commit_now(force_src)
                    else:
                        print(
                            f"[DG][utterance-end] held='{held_src or ''}' "
                            f"pending='{pending_src or ''}' match=False"
                        )
                        held_src = None
                    continue

                if evt_type == "SpeechStarted":
                    if held_src:
                        print(
                            f"[DG][speech-started] held='{held_src}' "
                            f"pending='{pending_src or ''}' action=cancel-force-commit"
                        )
                    held_src = None
                    continue

                if evt_type != "Results":
                    continue

                ch = evt.get("channel") or {}
                alts = ch.get("alternatives") or []
                if not alts:
                    continue

                best = alts[0]
                transcript = (best.get("transcript") or "").strip()
                words = best.get("words") or []

                # Prefer word-level reconstruction to recover Korean spacing in partials/finals
                if src_lang.startswith("ko") and words:
                    joined_words = " ".join(
                        (w.get("punctuated_word") or w.get("word") or "").strip()
                        for w in words
                        if (w.get("word") or "").strip()
                    ).strip()
                    if joined_words:
                        if (" " not in transcript) or (len(joined_words) >= len(transcript) - 2):
                            transcript = joined_words

                is_final = bool(evt.get("is_final"))
                speech_final = bool(evt.get("speech_final") or False)

                # Update idle clock only when Deepgram detects actual speech.
                if transcript:
                    last_speech_activity_ts = time.monotonic()

                # show partial text in the UI; optionally emit early preview translations
                if transcript and not is_final:
                    latest_partial = transcript
                    latest_partial_at = time.monotonic()
                    try:
                        await _send_to_producer({"type": "stt.partial", "text": transcript})
                    except:
                        pass

                    await emit_reviewed_segment_matches(transcript)

                    if pmm_room_state.enabled:
                        trace = pmm_room_state.ensure_trace()
                        trace.mark_audio_first_partial()
                        now_ms = int(time.time() * 1000)
                        current_state = pmm_room_state.state
                        if (
                            current_state.kind == "PREVIEW"
                            and pmm_room_state.preview_shown_at_ms is not None
                            and current_state.preview_shown_at_ms != pmm_room_state.preview_shown_at_ms
                        ):
                            current_state = _dc_replace(
                                current_state,
                                preview_shown_at_ms=pmm_room_state.preview_shown_at_ms,
                            )
                        # Korean-hold prefix continuity: when Deepgram fired a
                        # mid-sentence speech_final and we held the fragment,
                        # feed PMM the joined prefix so its 2-partial
                        # confirmation streak survives the boundary. Without
                        # this, PMM restarts on the second half alone (e.g.
                        # "안으로 들어오시는") and its top-1 score collapses,
                        # delaying preview until the sentence is over.
                        #
                        # NOTE: held_src is cleared by Deepgram's SpeechStarted
                        # event (line ~2895), which fires immediately when the
                        # pastor keeps speaking through the split. That leaves
                        # only pending_src carrying the accumulated fragment,
                        # so we prefer pending_src (with the same "strongly
                        # incomplete" gate the final-path join at ~3007 uses)
                        # and fall back to held_src on the rare hold that
                        # survived SpeechStarted.
                        pmm_prefix = transcript
                        if src_lang.startswith("ko"):
                            fragment_ctx = None
                            if (
                                pending_src
                                and is_strongly_incomplete_korean_segment(pending_src)
                            ):
                                fragment_ctx = pending_src
                            elif held_src:
                                fragment_ctx = held_src
                            if fragment_ctx:
                                joined = join_korean_stt_segments(fragment_ctx, transcript)
                                if joined and joined != transcript:
                                    # Bias-guard: score BOTH forms and keep
                                    # joined only if it produces a strictly
                                    # better top-1 in the search window.
                                    # When Deepgram fragmented one sentence,
                                    # joined lets S010's score dominate as
                                    # expected. But when the pastor moved
                                    # to a new segment after a comma-ended
                                    # segment (S010 ends "않았고,", S011
                                    # begins "창세기…"), joining dilutes
                                    # S011's score and PMM never previews
                                    # S011. Try-both keeps both paths safe.
                                    try:
                                        _win = _pmm_search_window(
                                            pmm_room_state.segments,
                                            pmm_room_state.cursor,
                                            PMM_CONFIG,
                                        )
                                        _top_alone = (
                                            _pmm_score_all(transcript, _win)[:1] or [(None, 0.0)]
                                        )[0][1]
                                        _top_joined = (
                                            _pmm_score_all(joined, _win)[:1] or [(None, 0.0)]
                                        )[0][1]
                                        # Require a meaningful margin — otherwise
                                        # a tie goes to transcript-alone (predict
                                        # what's happening now, not what came
                                        # before). 0.05 is small enough to still
                                        # win when the join is genuinely helpful.
                                        if _top_joined > _top_alone + 0.05:
                                            pmm_prefix = joined
                                    except Exception:
                                        # If scoring fails for any reason, fall
                                        # back to the pre-guard behavior (use
                                        # joined). Safer than crashing the
                                        # interim path.
                                        pmm_prefix = joined
                        # Cold-start window widening: cursor stays at 0 until the
                        # first successful PREVIEW→COMMIT confirms it. Until then,
                        # score against ALL segments so the pastor can start
                        # anywhere in the sermon (not just the first 6 segments).
                        # Once cursor advances even once, revert to the tight
                        # window from DEFAULT_CONFIG for cheap per-partial scoring.
                        _pmm_effective_config = (
                            _dc_replace(PMM_CONFIG, search_window_forward=max(len(pmm_room_state.segments), PMM_CONFIG.search_window_forward))
                            if pmm_room_state.cursor == 0
                            else PMM_CONFIG
                        )
                        try:
                            new_state, pmm_actions = pmm_advance(
                                current_state,
                                PMMInterimEvent(prefix=pmm_prefix, now_ms=now_ms),
                                cursor=pmm_room_state.cursor,
                                segments=pmm_room_state.segments,
                                config=_pmm_effective_config,
                            )
                            # Diagnostic: throttled per-prefix log so we can see
                            # WHY the matcher stays in IDLE (score below gate,
                            # cursor window misses the segment, etc.). Log once
                            # per prefix change to avoid Deepgram-partial spam.
                            if pmm_prefix != getattr(pmm_broadcast_actions, "_last_logged_prefix", None):
                                setattr(pmm_broadcast_actions, "_last_logged_prefix", pmm_prefix)
                                try:
                                    _window = _pmm_search_window(pmm_room_state.segments, pmm_room_state.cursor, _pmm_effective_config)
                                    _scored = _pmm_score_all(pmm_prefix, _window)[:3]
                                    _tops = ", ".join(
                                        f"{str(s.get('segmentId') or '?')[:12]}={sc:.2f}"
                                        for s, sc in _scored
                                    ) or "(no candidates)"
                                    _prefix_short = pmm_prefix if len(pmm_prefix) <= 40 else pmm_prefix[:37] + "..."
                                    _joined_tag = " joined" if pmm_prefix != transcript else ""
                                    print(
                                        f"[PMM][interim] cursor={pmm_room_state.cursor} "
                                        f"window={len(_window)} state={new_state.kind} "
                                        f"prefix='{_prefix_short}'{_joined_tag} "
                                        f"top3=[{_tops}] actions={len(pmm_actions)}"
                                    )
                                except Exception as _log_exc:
                                    print("[PMM][interim][log-error]", _log_exc)
                            pmm_room_state.state = new_state
                            if pmm_actions:
                                await pmm_broadcast_actions(pmm_actions)
                        except Exception as exc:
                            print("[PMM][interim-error]", exc)

                    if early_commit:
                        now_ms = int(time.time() * 1000)
                        if chunker:
                            try:
                                for piece in chunker.push_partial(transcript, now_ms):
                                    await emit_preview(piece)
                            except Exception as exc:
                                print("[EARLY][chunker][error]", exc)
                        else:
                            # fallback: only emit when clause looks substantial
                            if ends_like_sentence(transcript) or len(norm_ws(transcript)) >= MIN_CONFIDENT_CHARS:
                                await emit_preview(transcript)

                    continue

                if not is_final:
                    continue

                if transcript:
                    latest_partial = transcript
                    latest_partial_at = time.monotonic()
                    if (
                        pending_src
                        and src_lang.startswith("ko")
                        and is_strongly_incomplete_korean_segment(pending_src)
                    ):
                        transcript = join_korean_stt_segments(pending_src, transcript)
                        print(f"[A][join][incomplete-ko] src='{transcript}'")
                    pending_src = transcript
                    pending_speech_final = speech_final
                    if early_commit and chunker:
                        try:
                            now_ms = int(time.time() * 1000)
                            for piece in chunker.finalize(now_ms):
                                await emit_preview(piece)
                        except Exception as exc:
                            print("[EARLY][flush-finalize][error]", exc)

                print(f"[DG][A] final: speech_final={speech_final} src='{pending_src or ''}'")

                if speech_final and pending_src:
                    if looks_complete(pending_src):
                        held_src = None
                        await commit_now(pending_src)
                    elif (
                        _pmm_previewing_now()
                        and _pmm_preview_fragment_ratio(pending_src) >= _PMM_BYPASS_MIN_RATIO
                    ):
                        # PMM has locked a PREVIEW AND the fragment is
                        # substantially the whole segment (≥60% by
                        # character length) — trust PMM and commit
                        # immediately. Fixes scripture quotes ending in
                        # connective particles like "이르시되" where the
                        # manuscript segment IS that short-form fragment.
                        # If the ratio is below the threshold, fall
                        # through to the normal hold path so the pastor's
                        # remaining speech can join instead of the
                        # fragment being force-committed and PMM
                        # confirming prematurely on a short prefix.
                        print(
                            f"[DG][hold-bypass][pmm-preview] "
                            f"seg={pmm_room_state.state.seg_id} "
                            f"ratio={_pmm_preview_fragment_ratio(pending_src):.2f} "
                            f"src='{pending_src[:60]}' speech_final=True"
                        )
                        held_src = None
                        await commit_now(pending_src)
                    else:
                        held_src = pending_src
                        print(f"[DG][hold] src='{pending_src}' speech_final=True")
                        hold_ms = cjk_hold_ms(pending_src) if should_apply_cjk_hold(pending_src) else None
                        await arm_timer(hold_ms)
                    continue

                if pending_src and ends_like_sentence(pending_src):
                    if should_hold_short_korean(pending_src, speech_final):
                        await arm_timer(cjk_hold_ms(pending_src))
                    else:
                        await commit_now(pending_src)
                    continue

                if pending_src:
                    hold_ms = cjk_hold_ms(pending_src) if should_apply_cjk_hold(pending_src) else None
                    await arm_timer(hold_ms)

            if not closed.is_set():
                session_end_reason = "deepgram_eof"
                print(
                    f"[DG][session-end] reason=deepgram_eof "
                    f"org={org_id} room={room_id} "
                    f"code={getattr(dg, 'close_code', None)} "
                    f"detail={getattr(dg, 'close_reason', None)}"
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not closed.is_set():
                session_end_reason = "deepgram_receive_error"
                print(
                    f"[DG][session-end] reason=deepgram_receive_error "
                    f"org={org_id} room={room_id} "
                    f"code={getattr(exc, 'code', None)} "
                    f"detail={getattr(exc, 'reason', None)} "
                    f"error={type(exc).__name__}: {exc}"
                )
        finally:
            closed.set()
            finalize_task.cancel()
            try:
                await finalize_task
            except asyncio.CancelledError:
                pass
            # best-effort flush on shutdown
            if pending_src:
                try:
                    await commit_now(pending_src)
                except Exception:
                    pass

    consumer = asyncio.create_task(from_client_to_deepgram())
    producer = asyncio.create_task(from_deepgram_to_server())
    idle_watchdog = asyncio.create_task(
        _stt_idle_watchdog(
            closed=closed,
            last_speech_activity=lambda: last_speech_activity_ts,
            timeout_seconds=STT_NO_SPEECH_TIMEOUT_SEC,
            websocket=websocket,
            deepgram=dg,
            org_id=org_id,
            room_id=room_id,
        )
    )
    # Cleanup MUST run on every exit path — normal close, provider disconnect,
    # exception in a background task, or Cloud Run request cancellation
    # (CancelledError injected into `await closed.wait()`). Without try/finally,
    # a cancellation skips dg.close() and note_host_disconnected, leaking the
    # upstream Deepgram session and host-presence tracking.
    try:
        await closed.wait()
    finally:
        closed.set()
        consumer.cancel()
        producer.cancel()
        idle_watchdog.cancel()
        try:
            await asyncio.gather(consumer, producer, idle_watchdog, return_exceptions=True)
        except Exception:
            pass
        print(
            f"[DG][session-closed] reason={session_end_reason} "
            f"org={org_id} room={room_id} audio_bytes={total_audio_bytes}"
        )
        # Bound the provider close — a hung upstream socket would otherwise
        # keep this coroutine alive and hold the Cloud Run request open, which
        # keeps the instance billing.
        try:
            await asyncio.wait_for(dg.close(), timeout=3.0)
        except Exception:
            pass
        manager.note_host_disconnected(websocket)
        if org_id and total_audio_bytes > 0:
            _audio_secs = total_audio_bytes / _DEEPGRAM_BYTES_PER_SECOND
            try:
                _cfg = multichurch_store.get_platform_config()
                _dg_usd = (_audio_secs / 60.0) * _cfg["deepgramCostPerMinute"]
                multichurch_store.record_deepgram_usage(
                    org_id=org_id,
                    audio_seconds=_audio_secs,
                    estimated_usd=_dg_usd,
                )
            except Exception:
                pass

def _target_language_for_openai_realtime(raw: Optional[str]) -> str:
    token = (raw or "en").strip().lower()
    if not token:
        return "en"
    aliases = {
        "en-us": "en",
        "en-gb": "en",
        "ko-kr": "ko",
        "es-es": "es",
        "es-us": "es",
        "zh-cn": "zh",
        "zh-hans": "zh",
        "zh-tw": "zh",
        "zh-hant": "zh",
    }
    return aliases.get(token, token.split("-")[0] or "en")


def _downsample_pcm16_48k_to_24k(pcm: bytes) -> bytes:
    """Drop every other 16-bit sample. The browser worklet sends mono PCM16 at 48 kHz."""
    if len(pcm) < 4:
        return pcm
    even_len = len(pcm) - (len(pcm) % 4)
    out = bytearray(even_len // 2)
    j = 0
    for i in range(0, even_len, 4):
        out[j:j + 2] = pcm[i:i + 2]
        j += 2
    return bytes(out)


def _looks_like_english_sentence(text: str) -> bool:
    clean = (text or "").strip()
    if len(clean) < 8:
        return False
    return clean[-1:] in {".", "!", "?", "…"}


@app.websocket("/ws/stt/openai-realtime-translate")
async def ws_stt_openai_realtime_translate(websocket: WebSocket):
    src_lang_full = _clean_lang(websocket.query_params.get("source"), "ko")
    tgt_lang_full = _clean_lang(websocket.query_params.get("target"), "en")
    tgt_lang = _target_language_for_openai_realtime(tgt_lang_full)
    ctx = _context_from_query_params(websocket.query_params)
    org_id, room_id = _resolve_room_context(
        org_id=ctx.get("orgId"),
        room_id=ctx.get("roomId"),
        service_key=ctx.get("serviceKey"),
        church_slug=ctx.get("churchSlug"),
    )
    service_key = ctx.get("serviceKey")
    church_slug = ctx.get("churchSlug")
    host_uid_claim = _uid_from_id_token(ctx.get("idToken"))
    host_token_claim = ctx.get("hostToken")

    if not org_id or not _can_host(org_id, host_uid=host_uid_claim, host_token=host_token_claim):
        security_event("ws_auth_rejected", path="/ws/stt/openai-realtime-translate", org_id=org_id or "",
                       ip=_security_client_ip(websocket), detail="host_auth_failed")
        await websocket.close(code=1008)
        return
    if not room_id:
        security_event("ws_auth_rejected", path="/ws/stt/openai-realtime-translate", org_id=org_id,
                       ip=_security_client_ip(websocket), detail="missing_room_id")
        await websocket.close(code=1008)
        return

    api_key = (os.getenv("OPENAI_API_KEY") or "").strip()
    if not api_key:
        await websocket.accept()
        await websocket.send_json({"type": "error", "message": "OPENAI_API_KEY is not configured"})
        await websocket.close(code=1011)
        return

    await websocket.accept()

    # See Deepgram handler for rationale on the ended-room gate + recheck.
    try:
        _room_live_pre = multichurch_store.is_room_live(org_id, room_id)
    except Exception:
        _room_live_pre = True
    if not _room_live_pre:
        try:
            await websocket.close(code=1000, reason="room_ended")
        except Exception:
            pass
        return

    try:
        oai = await websockets.connect(
            OPENAI_REALTIME_TRANSLATE_URL,
            additional_headers={
                "Authorization": f"Bearer {api_key}",
                "OpenAI-Safety-Identifier": host_uid_claim or org_id or "worship-translation-host",
            },
            ping_interval=20,
            ping_timeout=20,
            close_timeout=5,
            max_size=8 * 1024 * 1024,
        )
    except TypeError:
        # Compatibility with older websockets versions.
        oai = await websockets.connect(
            OPENAI_REALTIME_TRANSLATE_URL,
            extra_headers={
                "Authorization": f"Bearer {api_key}",
                "OpenAI-Safety-Identifier": host_uid_claim or org_id or "worship-translation-host",
            },
            ping_interval=20,
            ping_timeout=20,
            close_timeout=5,
            max_size=8 * 1024 * 1024,
        )
    except Exception as exc:
        await websocket.send_json({"type": "error", "message": f"OpenAI realtime translate connect failed: {exc}"})
        await websocket.close(code=1011)
        return
    # Register callback BEFORE register_host — see Deepgram handler.
    closed = asyncio.Event()
    manager.register_host_shutdown_callback(websocket, closed.set)
    try:
        await manager.register_host(websocket, org_id, room_id)
    except (Exception, asyncio.CancelledError) as exc:
        print(f"[OAI-RT][register_host_failed] org={org_id} room={room_id} err={exc}")
        manager.unregister_host_shutdown_callback(websocket)
        try:
            await asyncio.wait_for(oai.close(), timeout=3.0)
        except Exception:
            pass
        try:
            await websocket.close(code=1011)
        except Exception:
            pass
        if isinstance(exc, asyncio.CancelledError):
            raise
        return

    try:
        _room_live_post = multichurch_store.is_room_live(org_id, room_id)
    except Exception:
        _room_live_post = True
    if not _room_live_post:
        manager.note_host_disconnected(websocket)
        try:
            await asyncio.wait_for(oai.close(), timeout=3.0)
        except Exception:
            pass
        try:
            await websocket.close(code=1000, reason="room_ended")
        except Exception:
            pass
        return

    # If the initial session.update fails (network hiccup, quota, etc.), we
    # must not leak the upstream OpenAI socket or the host-presence entry.
    try:
        await oai.send(json.dumps({
            "type": "session.update",
            "session": {
                "audio": {
                    "input": {
                        "transcription": {"model": "gpt-realtime-whisper"},
                        "noise_reduction": {"type": "near_field"},
                    },
                    "output": {
                        "language": tgt_lang,
                    },
                },
            },
        }))
    except Exception as exc:
        print(f"[OAI-RT][session-update-failed] {exc!r}")
        try:
            await asyncio.wait_for(oai.close(), timeout=3.0)
        except Exception:
            pass
        manager.note_host_disconnected(websocket)
        try:
            await websocket.close(code=1011)
        except Exception:
            pass
        return

    seq = 0
    output_buffer = ""
    source_buffer = ""
    flush_task: asyncio.Task | None = None
    last_audio_touch_ts = 0.0
    total_audio_bytes = 0
    probe = LatencyProbe("openai-realtime-translate", org_id, room_id)

    async def _send_to_producer(message: dict[str, Any]) -> None:
        if closed.is_set():
            return
        if websocket.application_state == WebSocketState.DISCONNECTED:
            return
        try:
            await websocket.send_json(message)
        except Exception:
            pass

    async def _broadcast_translation(text: str, *, partial: bool, src_text: str = "") -> None:
        nonlocal seq
        if partial:
            probe.mark_t1()
        else:
            probe.mark_t2()
        clean = " ".join((text or "").split())
        clean_src = " ".join((src_text or "").split())
        reviewed_text: Optional[str] = None
        if not partial and clean_src:
            reviewed_text = await _reviewed_text_for_live(
                org_id=org_id,
                service_key=service_key,
                source_text=clean_src,
                source_lang=src_lang_full,
                target_lang=tgt_lang_full,
            )
            if reviewed_text:
                clean = reviewed_text
        if not clean:
            return
        if not partial:
            seq += 1
        meta_payload: dict[str, Any] = {
            "mode": "openai_realtime_translate",
            "provider": "openai",
            "engine": "gpt-realtime-translate",
            "partial": partial,
            "segment_id": seq + (1 if partial else 0),
            "rev": 0,
            "seq": seq + (1 if partial else 0),
            "is_final": not partial,
        }
        if not partial and clean_src and clean == reviewed_text:
            meta_payload.update(
                {
                    "mode": "reviewed",
                    "source_version": "sermon-review",
                }
            )
        if org_id:
            meta_payload["org_id"] = org_id
        if room_id:
            meta_payload["room_id"] = room_id
        if service_key:
            meta_payload["service_key"] = service_key
        if church_slug:
            meta_payload["church_slug"] = church_slug

        live_msg_new = {
            "mode": "realtime" if partial else "live",
            "text": clean,
            "seq": meta_payload["seq"],
            "src": {"text": clean_src, "lang": src_lang_full},
            "tgt": {"lang": tgt_lang_full},
            "meta": meta_payload.copy(),
        }
        if org_id:
            live_msg_new["orgId"] = org_id
        if room_id:
            live_msg_new["roomId"] = room_id

        live_msg_legacy = {
            "type": "translation",
            "payload": clean,
            "lang": tgt_lang_full,
            "meta": meta_payload.copy(),
        }

        await _send_to_producer(live_msg_new)
        await _send_to_producer(live_msg_legacy)
        try:
            if org_id and room_id:
                await asyncio.gather(
                    manager.broadcast_room(org_id, room_id, live_msg_new),
                    manager.broadcast_room(org_id, room_id, live_msg_legacy),
                )
            else:
                await asyncio.gather(manager.broadcast(live_msg_new), manager.broadcast(live_msg_legacy))
        except Exception as exc:
            print("[OAI-RT][broadcast][error]", exc)

        if not partial and org_id and room_id and clean:
            if clean_src:
                try:
                    await manager.broadcast_room(org_id, room_id, {"type": "final_kr", "text": clean_src})
                except Exception:
                    pass
            import datetime as _dt
            _seg_ts = _dt.datetime.utcnow().isoformat(timespec="milliseconds") + "Z"
            asyncio.get_running_loop().run_in_executor(
                None,
                lambda: _safe_append_segment(
                    org_id, room_id, seq, clean_src, clean, meta_payload["mode"], None, _seg_ts,
                ),
            )

    async def _broadcast_audio(data: str) -> None:
        """Forward one chunk of OpenAI Realtime Translate's native output audio.

        OpenAI streams the translated English audio back via
        `session.output_audio.delta` events; each `delta` is a base64-encoded
        PCM16 mono chunk at 24kHz — same shape as Gemini Live Translate and
        exactly what the viewer's `usePcmAudioPlayer` expects.

        We forward it as a `translated_audio` message so the viewer plays it
        via the same PCM audio player used for Gemini. The host WS also
        receives it (via `_send_to_producer`) so the host page can play the
        same audio if it wants to monitor.
        """
        if not data or not org_id or not room_id:
            return
        probe.mark_t3()
        message = {
            "type": "translated_audio",
            "provider": "openai",
            "engine": OPENAI_REALTIME_TRANSLATE_MODEL,
            "encoding": "pcm_s16le",
            "sampleRate": 24000,
            "channels": 1,
            "data": data,
        }
        await _send_to_producer(message)
        try:
            await manager.broadcast_room(org_id, room_id, message)
        except Exception as exc:
            print("[OAI-RT][audio-broadcast][error]", exc)

    async def _commit_output(reason: str) -> None:
        nonlocal output_buffer, source_buffer, flush_task
        text = output_buffer.strip()
        if not text:
            return
        src_text = source_buffer.strip()
        output_buffer = ""
        source_buffer = ""
        flush_task = None
        print(f"[OAI-RT][commit][{reason}] '{text[:80]}'")
        await _broadcast_translation(text, partial=False, src_text=src_text)
        probe.emit_and_reset()

    def _schedule_idle_flush(delay: float = 1.15) -> None:
        nonlocal flush_task
        if flush_task and not flush_task.done():
            flush_task.cancel()
        snapshot = output_buffer

        async def _flush_if_idle() -> None:
            try:
                await asyncio.sleep(delay)
                if output_buffer and output_buffer == snapshot:
                    await _commit_output("idle")
            except asyncio.CancelledError:
                pass

        flush_task = asyncio.create_task(_flush_if_idle())

    async def from_client_to_openai() -> None:
        nonlocal last_audio_touch_ts, total_audio_bytes
        try:
            while True:
                msg = await websocket.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                if (b := msg.get("bytes")):
                    probe.mark_t0()
                    total_audio_bytes += len(b)
                    pcm24 = _downsample_pcm16_48k_to_24k(b)
                    await oai.send(json.dumps({
                        "type": "session.input_audio_buffer.append",
                        "audio": base64.b64encode(pcm24).decode("ascii"),
                    }))
                    if org_id and room_id:
                        now_ts = time.time()
                        if (now_ts - last_audio_touch_ts) >= 20:
                            last_audio_touch_ts = now_ts
                            asyncio.get_running_loop().run_in_executor(
                                None, multichurch_store.touch_audio, org_id, room_id
                            )
                elif (t := msg.get("text")):
                    try:
                        payload = json.loads(t)
                    except Exception:
                        payload = {}
                    if payload.get("type") in {"finalize", "stop"}:
                        await _commit_output("client_finalize")
                        if payload.get("type") == "stop":
                            break
        except Exception as exc:
            print("[OAI-RT][client->openai][error]", exc)
        finally:
            closed.set()

    async def from_openai_to_server() -> None:
        nonlocal output_buffer, source_buffer
        try:
            async for raw in oai:
                try:
                    event = json.loads(raw)
                except Exception:
                    continue
                etype = str(event.get("type") or "")
                if etype == "error":
                    err = event.get("error") or {}
                    msg = err.get("message") if isinstance(err, dict) else str(err)
                    await _send_to_producer({"type": "error", "message": msg or "OpenAI realtime translate error"})
                    continue
                if etype == "session.output_transcript.delta":
                    delta = str(event.get("delta") or "")
                    if not delta:
                        continue
                    output_buffer += delta
                    probe.mark_t1()
                    await _broadcast_translation(output_buffer, partial=True, src_text=source_buffer.strip())
                    if _looks_like_english_sentence(output_buffer):
                        await _commit_output("sentence")
                    else:
                        _schedule_idle_flush()
                    continue
                if etype == "session.input_transcript.delta":
                    delta = str(event.get("delta") or "")
                    if not delta:
                        continue
                    source_buffer += delta
                    await _send_to_producer({"type": "stt.partial", "text": source_buffer.strip()})
                    continue
                if etype == "session.output_audio.delta":
                    # Native translated audio from OpenAI (PCM16 24kHz base64).
                    delta = str(event.get("delta") or "")
                    if delta:
                        await _broadcast_audio(delta)
                    continue
                if etype.endswith(".done") or etype.endswith(".completed"):
                    if "output_transcript" in etype or etype == "session.output_audio.done":
                        await _commit_output("done")
        except Exception as exc:
            print("[OAI-RT][openai->server][error]", exc)
        finally:
            closed.set()

    consumer = asyncio.create_task(from_client_to_openai())
    producer = asyncio.create_task(from_openai_to_server())
    # Cleanup must run on cancellation/exception; see the Deepgram handler for
    # rationale.
    try:
        await closed.wait()
    finally:
        closed.set()
        consumer.cancel()
        producer.cancel()
        if flush_task and not flush_task.done():
            flush_task.cancel()
        try:
            await asyncio.gather(consumer, producer, return_exceptions=True)
        except Exception:
            pass
        try:
            await asyncio.wait_for(_commit_output("shutdown"), timeout=3.0)
        except Exception:
            pass
        try:
            await asyncio.wait_for(oai.close(), timeout=3.0)
        except Exception:
            pass
        manager.note_host_disconnected(websocket)
        if org_id and total_audio_bytes > 0:
            _audio_secs = total_audio_bytes / _OPENAI_REALTIME_TRANSLATE_BYTES_PER_SECOND
            _usd = (_audio_secs / 60.0) * 0.034
            print(f"[OAI-RT][usage] org={org_id} room={room_id} audio_secs={_audio_secs:.1f} estimated_usd={_usd:.4f}")


@app.websocket("/ws/stt/gemini-live-translate")
async def ws_stt_gemini_live_translate(websocket: WebSocket):
    src_lang_full = _clean_lang(websocket.query_params.get("source"), "ko")
    tgt_lang_full = _clean_lang(websocket.query_params.get("target"), "en")
    target_language = gemini_target_language_code(tgt_lang_full)
    ctx = _context_from_query_params(websocket.query_params)
    org_id, room_id = _resolve_room_context(
        org_id=ctx.get("orgId"),
        room_id=ctx.get("roomId"),
        service_key=ctx.get("serviceKey"),
        church_slug=ctx.get("churchSlug"),
    )
    service_key = ctx.get("serviceKey")
    church_slug = ctx.get("churchSlug")
    host_uid_claim = _uid_from_id_token(ctx.get("idToken"))
    host_token_claim = ctx.get("hostToken")

    if not org_id or not _can_host(org_id, host_uid=host_uid_claim, host_token=host_token_claim):
        security_event(
            "ws_auth_rejected",
            path="/ws/stt/gemini-live-translate",
            org_id=org_id or "",
            ip=_security_client_ip(websocket),
            detail="host_auth_failed",
        )
        await websocket.close(code=1008)
        return
    if not room_id:
        security_event(
            "ws_auth_rejected",
            path="/ws/stt/gemini-live-translate",
            org_id=org_id,
            ip=_security_client_ip(websocket),
            detail="missing_room_id",
        )
        await websocket.close(code=1008)
        return

    api_key = gemini_api_key()
    if not api_key:
        await websocket.accept()
        await websocket.send_json(
            {
                "type": "error",
                "message": "GEMINI_API_KEY or GOOGLE_API_KEY is not configured",
            }
        )
        await websocket.close(code=1011)
        return

    await websocket.accept()

    try:
        _room_live_pre = multichurch_store.is_room_live(org_id, room_id)
    except Exception:
        _room_live_pre = True
    if not _room_live_pre:
        try:
            await websocket.close(code=1000, reason="room_ended")
        except Exception:
            pass
        return

    # GeminiLiveSession coordinates connect + setup + GoAway-triggered
    # bounded replacement. The handler keeps a reference to `session` and
    # uses session.send/session.recv so both audio sending and receiving
    # transparently follow the swap on resumable rotation.
    async def _gemini_connect():
        return await websockets.connect(
            gemini_websocket_url(api_key),
            ping_interval=20,
            ping_timeout=20,
            close_timeout=5,
            max_size=16 * 1024 * 1024,
        )

    session = GeminiLiveSession(
        target_language=target_language,
        connect_cb=_gemini_connect,
    )
    try:
        await session.open()
    except Exception as exc:
        try:
            await session.close()
        except Exception:
            pass
        await websocket.send_json(
            {
                "type": "error",
                "message": f"Gemini Live Translate connect failed: {str(exc)[:240]}",
            }
        )
        await websocket.close(code=1011)
        return
    # Register callback BEFORE register_host — see Deepgram handler.
    closed = asyncio.Event()
    manager.register_host_shutdown_callback(websocket, closed.set)
    try:
        await manager.register_host(websocket, org_id, room_id)
    except (Exception, asyncio.CancelledError) as exc:
        print(f"[GEMINI-LIVE][register_host_failed] org={org_id} room={room_id} err={exc}")
        manager.unregister_host_shutdown_callback(websocket)
        try:
            await session.close()
        except Exception:
            pass
        try:
            await websocket.close(code=1011)
        except Exception:
            pass
        if isinstance(exc, asyncio.CancelledError):
            raise
        return

    try:
        _room_live_post = multichurch_store.is_room_live(org_id, room_id)
    except Exception:
        _room_live_post = True
    if not _room_live_post:
        manager.note_host_disconnected(websocket)
        try:
            await session.close()
        except Exception:
            pass
        try:
            await websocket.close(code=1000, reason="room_ended")
        except Exception:
            pass
        return

    seq = 0
    preview_epoch = 0
    _buffers = GeminiHandlerBuffers()
    flush_task: asyncio.Task | None = None
    last_audio_touch_ts = 0.0
    total_audio_bytes = 0
    downsampler = Pcm16Downsampler48To16()
    chunk_buffer = PcmChunkBuffer()
    probe = LatencyProbe("gemini-live-translate", org_id, room_id)

    # Progressive Manuscript Matcher (PMM): wires the linked reviewed
    # sermon into Gemini's Korean input-transcript partials so reviewed
    # English appears during speech (not only at final). When PMM has
    # no confident match, Gemini's own live English continues to flow.
    # Audio stream (translated_audio) is NOT affected by PMM — caption
    # path only. Deepgram+ChatGPT handler is unchanged.
    pmm_room_state = pmm_build_room_state(
        store=multichurch_store,
        org_id=org_id,
        room_id=room_id,
        service_key=service_key,
    )
    if pmm_room_state.enabled:
        print(
            f"[PMM][gemini] enabled org={org_id} room={room_id} "
            f"service={service_key} sermon={pmm_room_state.sermon_id} "
            f"segments={len(pmm_room_state.segments)}"
        )
    # PMM pipeline (caption-only): wires Gemini's Korean partials into
    # the sermon-review matcher. Logic lives in app.gemini_pmm so it
    # can be exercised directly by tests with mocked senders. Reuses
    # the Deepgram-style suppression semantics (explicit segment
    # identity, completion-ratio for split-turn vs repetition, backup
    # time-window on recent confirmed Korean for Gemini's own finals).
    async def _send_to_producer(message: dict[str, Any]) -> None:
        if closed.is_set():
            return
        if websocket.application_state == WebSocketState.DISCONNECTED:
            return
        try:
            await websocket.send_json(message)
        except Exception:
            pass

    # PMM pipeline instance — owns suppression state and preview/final
    # dispatch. Logic lives in app.gemini_pmm so tests can exercise
    # the exact production wiring with mocked senders.
    def _pmm_next_seq() -> int:
        nonlocal seq
        seq += 1
        return seq

    async def _pmm_broadcast_to_room(message: dict[str, Any]) -> None:
        try:
            await manager.broadcast_room(org_id, room_id, message)
        except Exception as exc:
            print("[PMM][gemini][broadcast-room-error]", exc)

    pmm_pipeline = GeminiPMMPipeline(
        pmm_room_state=pmm_room_state,
        src_lang_full=src_lang_full,
        tgt_lang_full=tgt_lang_full,
        org_id=org_id,
        room_id=room_id,
        service_key=service_key,
        church_slug=church_slug,
        engine_name=GEMINI_LIVE_TRANSLATE_MODEL,
        provider="google",
        send_to_producer=_send_to_producer,
        broadcast_to_room=_pmm_broadcast_to_room,
        next_seq=_pmm_next_seq,
    )

    async def _broadcast_translation(
        text: str,
        *,
        partial: bool,
        src_text: str = "",
        finalization_reason: Optional[str] = None,
    ) -> None:
        """Broadcast Gemini translation text.

        `src_text` is the pairing — the Korean we associate with
        this English. For partials it comes from
        `buffers.source_at_first_output` directly; for finals the
        caller (`_commit_output`) also passes the snapshot. Pipeline
        gates, reviewed-text lookup, same-Korean dedup, AND the
        viewer's src label all use this one value. May be empty
        when the English began before any Korean transcription
        arrived — in which case reviewed lookup is skipped and the
        broadcast's src is empty (honest unknown), never silently
        filled from the current buffer.
        """
        nonlocal seq
        if partial:
            probe.mark_t1()
        else:
            probe.mark_t2()
        clean = " ".join((text or "").split())
        clean_src = " ".join((src_text or "").split())
        # PMM gate (caption-only). Pipeline owns both rules:
        # (1) partial caption suppressed while PMM owns the display
        # (2) Gemini turn_complete final suppressed when its Korean is
        #     a fragment-substring of a recently confirmed segment.
        if pmm_room_state.enabled:
            # Partial-broadcast gate: suppresses when PMM owns the
            # caption (preview active), when the partial's Korean
            # buffer is a tail of a recently-confirmed segment, or
            # when it's an empty-Korean broadcast inside the post-
            # confirm backup window AND fresh input hasn't yet
            # landed. On the empty-Korean path, buffer the text so
            # it can be replayed on the next fresh drive_interim —
            # otherwise the out-of-order "English before Korean"
            # case loses the text.
            if partial:
                if pmm_pipeline.should_suppress_partial_broadcast(clean_src):
                    pmm_pipeline.maybe_remember_suppressed_broadcast(
                        clean, clean_src, is_final=False
                    )
                    tail_match = bool(clean_src) and pmm_pipeline.should_suppress_gemini_final(clean_src)
                    if tail_match:
                        print(
                            f"[PMM][gemini][skip-partial-continuation] "
                            f"src='{clean_src[:50]}'"
                        )
                    _pmm_diag(
                        "partial_suppressed",
                        reason="tail" if tail_match else ("preview_owned_or_empty_src"),
                        src_clip=clean_src[:60],
                        text_clip=clean[:60],
                    )
                    return
                _pmm_diag(
                    "partial_allow",
                    src_clip=clean_src[:60],
                    text_clip=clean[:60],
                )
            # Final gate (not gated by `clean_src and` any more — the
            # pipeline decides for both empty and non-empty src).
            if not partial and pmm_pipeline.should_suppress_gemini_final(clean_src):
                pmm_pipeline.maybe_remember_suppressed_broadcast(
                    clean, clean_src, is_final=True
                )
                print(
                    f"[PMM][gemini][skip-continuation] "
                    f"src='{clean_src[:50]}'"
                )
                _pmm_diag(
                    "final_suppressed",
                    reason="tail_or_empty_src",
                    src_clip=clean_src[:60],
                    text_clip=clean[:60],
                )
                return
        reviewed_text: Optional[str] = None
        if not partial and clean_src:
            reviewed_text = await _reviewed_text_for_live(
                org_id=org_id,
                service_key=service_key,
                source_text=clean_src,
                source_lang=src_lang_full,
                target_lang=tgt_lang_full,
            )
            if reviewed_text:
                clean = reviewed_text
        # Extend-after-commit / subset-suppress — Deepgram port.
        # Applied ONLY to non-reviewed Gemini finals (when reviewed
        # path kicked in above, PMM dedup via _last_broadcast_seg_id
        # already handles rebroadcast prevention).
        if not partial and pmm_room_state.enabled and not reviewed_text:
            adjusted = pmm_pipeline.maybe_adjust_gemini_final(clean_src, clean)
            if adjusted is not None:
                if adjusted == "":
                    print(
                        f"[PMM][gemini][skip-final-dup-or-subset] "
                        f"src='{clean_src[:50]}'"
                    )
                    return
                print(
                    f"[PMM][gemini][final-extension-delta] "
                    f"delta='{adjusted[:60]}'"
                )
                clean = adjusted
        if not clean:
            return
        if not partial:
            seq += 1
        message_seq = seq + (1 if partial else 0)
        meta_payload: dict[str, Any] = {
            "mode": "gemini_live_translate",
            "provider": "google",
            "engine": GEMINI_LIVE_TRANSLATE_MODEL,
            "partial": partial,
            "segment_id": message_seq,
            "rev": 0,
            "seq": message_seq,
            "is_final": not partial,
            "preview_epoch": preview_epoch,
            # Match Deepgram's meta shape (see send_translation above):
            # listeners can recover the source off the legacy
            # `type: "translation"` payload. `clean_src` is the
            # snapshotted pairing — may be empty when we cannot
            # verify authorship. Empty is carried (rather than key
            # dropped) so consumers can distinguish "known empty"
            # from "key missing" and never fall back to the current
            # Korean partial as a fabricated pairing.
            "source_text": clean_src,
            "source_lang": src_lang_full,
        }
        if not partial and reviewed_text:
            meta_payload.update(
                {
                    "mode": "reviewed",
                    "source_version": "sermon-review",
                }
            )
        if org_id:
            meta_payload["org_id"] = org_id
        if room_id:
            meta_payload["room_id"] = room_id
        if service_key:
            meta_payload["service_key"] = service_key
        if church_slug:
            meta_payload["church_slug"] = church_slug

        live_msg_new = {
            "mode": "realtime" if partial else "live",
            "text": clean,
            "seq": message_seq,
            # Viewer pairing uses clean_src (the snapshot — honest
            # about authorship). Pipeline-level fields (meta.source_text
            # above) match for consistency.
            "src": {"text": clean_src, "lang": src_lang_full},
            "tgt": {"lang": tgt_lang_full},
            "meta": meta_payload.copy(),
            "orgId": org_id,
            "roomId": room_id,
        }
        live_msg_legacy = {
            "type": "translation",
            "payload": clean,
            "lang": tgt_lang_full,
            "meta": meta_payload.copy(),
        }

        if not partial:
            import datetime as _dt

            ready_at = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="milliseconds")
            for message in (live_msg_new, live_msg_legacy):
                message["meta"]["finalization_reason"] = finalization_reason or "unknown"
                message["meta"]["broadcast_ready_at"] = ready_at
            if GEMINI_VIEWER_LATENCY_TRACE:
                print(json.dumps({
                    "event": "gemini_final_ready",
                    "org_id": org_id,
                    "room_id": room_id,
                    "seq": message_seq,
                    "rev": 0,
                    "reason": finalization_reason or "unknown",
                    "at": ready_at,
                }, separators=(",", ":")))

        # Session capture: record the live-translate caption on both
        # sides. Logging-only; no-op unless PMM_GEMINI_CAPTURE_FILE set.
        try:
            from app import pmm_capture as _capture
            if _capture.is_enabled():
                for _role in ("host", "room"):
                    _capture.write(
                        "outbound",
                        role=_role,
                        type="translation",
                        mode=meta_payload.get("mode"),
                        kind_meta=None,
                        partial=meta_payload.get("partial"),
                        is_final=meta_payload.get("is_final"),
                        seq=meta_payload.get("seq"),
                        seg_id=None,
                        text_clip=(clean or "")[:120],
                        src_clip=(clean_src or "")[:120],
                    )
        except Exception:
            pass
        await _send_to_producer(live_msg_new)
        await _send_to_producer(live_msg_legacy)
        try:
            await asyncio.gather(
                manager.broadcast_room(org_id, room_id, live_msg_new),
                manager.broadcast_room(org_id, room_id, live_msg_legacy),
            )
        except Exception as exc:
            print("[GEMINI-LIVE][broadcast][error]", exc)

        # Record non-reviewed Gemini finals so the next arriving final
        # can be deduped/extension-reduced against it.
        if not partial and pmm_room_state.enabled and not reviewed_text:
            pmm_pipeline.note_gemini_final_broadcast(clean_src, clean)
        if not partial:
            _pmm_diag(
                "final_broadcast",
                seq=seq,
                mode=meta_payload.get("mode"),
                reviewed=bool(reviewed_text),
                src_clip=clean_src[:60],
                text_clip=clean[:60],
                finalization_reason=finalization_reason,
            )

        if not partial and clean_src:
            try:
                await manager.broadcast_room(
                    org_id,
                    room_id,
                    {"type": "final_kr", "text": clean_src},
                )
            except Exception:
                pass

        if not partial:
            import datetime as _dt

            segment_ts = _dt.datetime.utcnow().isoformat(timespec="milliseconds") + "Z"
            asyncio.get_running_loop().run_in_executor(
                None,
                lambda: _safe_append_segment(
                    org_id,
                    room_id,
                    seq,
                    clean_src,
                    clean,
                    meta_payload["mode"],
                    None,
                    segment_ts,
                ),
            )

    async def _broadcast_audio(data: str) -> None:
        if not data:
            return
        probe.mark_t3()
        message = {
            "type": "translated_audio",
            "provider": "google",
            "engine": GEMINI_LIVE_TRANSLATE_MODEL,
            "encoding": "pcm_s16le",
            "sampleRate": GEMINI_OUTPUT_SAMPLE_RATE,
            "channels": 1,
            "data": data,
        }
        await _send_to_producer(message)
        try:
            await manager.broadcast_room(org_id, room_id, message)
        except Exception as exc:
            print("[GEMINI-LIVE][audio-broadcast][error]", exc)

    async def _broadcast_preview_clear(clear_seq: int, clear_epoch: int) -> None:
        message = {
            "type": "gemini_preview_clear",
            "seq": clear_seq,
            "previewEpoch": clear_epoch,
            "orgId": org_id,
            "roomId": room_id,
        }
        await _send_to_producer(message)
        try:
            await manager.broadcast_room(org_id, room_id, message)
        except Exception as exc:
            print("[GEMINI-LIVE][preview-clear][broadcast-error]", exc)

    async def _commit_output(reason: str) -> None:
        nonlocal flush_task
        text = _buffers.output.strip()
        if not text:
            return
        # Session capture: record commit entry with reason + snapshot
        # inputs (output text + src snapshot) so an offline replay can
        # reproduce idle-driven commits without re-running the timers.
        try:
            from app import pmm_capture as _capture
            if _capture.is_enabled():
                _capture.write(
                    "timer",
                    event="commit_output",
                    reason=reason,
                    output_clip=text[:120],
                    src_snapshot_clip=_buffers.source_at_first_output.strip()[:120],
                    source_clip=_buffers.source.strip()[:120],
                )
        except Exception:
            pass
        # Use the SNAPSHOT (source_at_first_output) for every
        # downstream decision — pipeline dedup, reviewed-text lookup,
        # same-Korean dedup, AND the viewer's src label. The running
        # buffer (buffers.source) can contain late or next-sentence
        # Korean we cannot pair with this English; using it for the
        # reviewed lookup can substitute a different segment's
        # English for the one Gemini actually produced, and using
        # it for drive_commit can confirm the wrong segment. The
        # snapshot represents the Korean we observed BEFORE this
        # sentence's English started, which is the best timing-based
        # signal of correspondence the provider gives us. See the
        # HandlerBuffers policy comment for the limits.
        src_text = _buffers.source_at_first_output.strip()
        _buffers.output = ""
        # Clear source and open the post-commit boundary. Input
        # fragments arriving in the boundary are still merged into
        # `source` (so the viewer sees the Korean and PMM can
        # drive_interim), but the next sentence's snapshot will NOT
        # seed from them — the dispatcher resets source and snapshot
        # on the first output of the new sentence. See the
        # HandlerBuffers policy comment.
        _buffers.source = ""
        _buffers.source_at_first_output = ""
        _buffers.has_output = False
        _buffers.discard_input_until_output = True
        # Cancel a PENDING idle flush task — but NOT if _commit_output
        # was invoked BY that same idle flush. Cancelling the
        # currently-running task would raise CancelledError at the
        # next await point and abort the commit mid-flight (reviewed
        # or Gemini final would never actually broadcast). Mirrors
        # Deepgram's pending_task.cancel() cleanup at main.py:3633
        # while adding the "only a DIFFERENT task" guard.
        current_task = asyncio.current_task()
        if (
            flush_task
            and flush_task is not current_task
            and not flush_task.done()
        ):
            flush_task.cancel()
        flush_task = None
        if GEMINI_VIEWER_LATENCY_TRACE:
            import datetime as _dt

            print(json.dumps({
                "event": "gemini_final_commit_requested",
                "org_id": org_id,
                "room_id": room_id,
                "next_seq": seq + 1,
                "rev": 0,
                "reason": reason,
                "at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="milliseconds"),
            }, separators=(",", ":")))
        # PMM commit-drive — feed the finalized Korean to PMM. If PMM
        # confirmed a segment (or had a preview on screen), the reviewed
        # English final has already been broadcast and we must NOT also
        # broadcast Gemini's live final for the same sentence. Returns
        # True when the Gemini final should be suppressed.
        pmm_handled = await pmm_pipeline.drive_commit(src_text)
        if pmm_handled:
            probe.emit_and_reset()
            return
        await _broadcast_translation(
            text,
            partial=False,
            src_text=src_text,
            finalization_reason=reason,
        )
        probe.emit_and_reset()

    def _schedule_idle_flush(delay: Optional[float] = None) -> None:
        nonlocal flush_task
        if flush_task and not flush_task.done():
            flush_task.cancel()
        snapshot = _buffers.output
        effective_delay = (
            GEMINI_LIVE_IDLE_FLUSH_MS / 1000.0
            if delay is None
            else max(0.0, delay)
        )
        grace_delay = GEMINI_LIVE_MID_SENTENCE_GRACE_MS / 1000.0
        # Session capture: record scheduling + timing so an offline
        # replay can emulate idle-driven commits (which fire without a
        # corresponding provider frame).
        try:
            from app import pmm_capture as _capture
            if _capture.is_enabled():
                _capture.write(
                    "timer",
                    event="idle_flush_scheduled",
                    delay_s=effective_delay,
                    grace_s=grace_delay,
                    snapshot_clip=(snapshot or "")[:120],
                )
        except Exception:
            pass

        async def _flush_if_idle() -> None:
            try:
                # Base idle window. If output moved during it, a new
                # schedule call (from the fresh output_transcript) has
                # already cancelled this task; we just exit.
                await asyncio.sleep(effective_delay)
                if not (_buffers.output and _buffers.output == snapshot):
                    return
                # Buffer is stable. If it ends on a sentence boundary
                # (period / question / exclamation, CJK-aware), commit
                # now — same behavior as before this fix. Mid-sentence
                # buffers get one bounded grace window for Gemini's
                # stream to continue. Hard cap total = IDLE + GRACE.
                # Replay 2026-11-26: seq 2-16 mid-sentence finals all
                # carried reason='idle'; grace targets that path.
                if (
                    grace_delay > 0
                    and not _english_ends_on_sentence_boundary(_buffers.output)
                ):
                    await asyncio.sleep(grace_delay)
                    # Recheck: if output moved during the grace, the
                    # fresh output_transcript already rescheduled us —
                    # exit without committing. Otherwise, commit the
                    # mid-sentence buffer (bounded wait complete; no
                    # text held indefinitely, nothing lost).
                    if not (_buffers.output and _buffers.output == snapshot):
                        return
                await _commit_output("idle")
            except asyncio.CancelledError:
                pass

        flush_task = asyncio.create_task(_flush_if_idle())

    async def _send_pcm16(pcm16: bytes) -> None:
        if not pcm16:
            return
        # Session.send returns False for benign transient drops (rotation in
        # flight, GoAway observed, session closed). We do NOT retry: a replay
        # could duplicate a frame already applied before the old WS closed.
        # If the session has permanently closed, raise to end the sender
        # task cleanly; otherwise continue — a planned rotation must NOT
        # terminate the audio stream.
        delivered = await session.send(gemini_audio_message(pcm16))
        if not delivered and session.closed:
            raise RuntimeError("gemini session closed")

    async def from_client_to_gemini() -> None:
        nonlocal last_audio_touch_ts, total_audio_bytes
        try:
            while True:
                msg = await websocket.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                if (pcm48 := msg.get("bytes")):
                    probe.mark_t0()
                    total_audio_bytes += len(pcm48)
                    pcm16 = downsampler.push(pcm48)
                    for chunk in chunk_buffer.push(pcm16):
                        await _send_pcm16(chunk)
                    now_ts = time.time()
                    if (now_ts - last_audio_touch_ts) >= 20:
                        last_audio_touch_ts = now_ts
                        asyncio.get_running_loop().run_in_executor(
                            None,
                            multichurch_store.touch_audio,
                            org_id,
                            room_id,
                        )
                elif (text_msg := msg.get("text")):
                    try:
                        payload = json.loads(text_msg)
                    except Exception:
                        payload = {}
                    if payload.get("type") in {"finalize", "stop"}:
                        await _send_pcm16(chunk_buffer.flush())
                        if payload.get("type") == "stop":
                            break
        except Exception as exc:
            if not closed.is_set():
                print("[GEMINI-LIVE][client->gemini][error]", exc)
                await _send_to_producer(
                    {
                        "type": "error",
                        "message": f"Gemini audio stream failed: {str(exc)[:180]}",
                    }
                )
        finally:
            closed.set()

    def _cancel_flush_on_interrupted() -> None:
        nonlocal preview_epoch
        if flush_task and not flush_task.done():
            flush_task.cancel()
        clear_epoch = preview_epoch
        preview_epoch += 1
        asyncio.create_task(_broadcast_preview_clear(seq + 1, clear_epoch))

    # PMM tap: intercept stt.partial messages flowing to the producer so
    # Gemini's Korean input-transcript partials can drive PMM's interim
    # path. Non-stt.partial messages pass through unchanged.
    async def _send_to_producer_pmm_tap(message: dict[str, Any]) -> None:
        if pmm_room_state.enabled and message.get("type") == "stt.partial":
            korean_text = (message.get("text") or "").strip()
            if korean_text:
                await pmm_pipeline.drive_interim(korean_text)
        await _send_to_producer(message)

    callbacks = build_gemini_handler_callbacks(
        _buffers,
        send_to_producer=_send_to_producer_pmm_tap,
        broadcast_translation=lambda text, partial, src: _broadcast_translation(
            text, partial=partial, src_text=src
        ),
        broadcast_audio=_broadcast_audio,
        commit_output=_commit_output,
        on_interrupted=_cancel_flush_on_interrupted,
        is_closed=closed.is_set,
        schedule_idle_flush=_schedule_idle_flush,
    )

    async def from_gemini_to_server() -> None:
        # Delegates to the SAME dispatch function the tests call, and uses
        # the SAME callbacks builder — so handler wiring and test wiring
        # cannot diverge in either direction.
        try:
            await run_gemini_recovery_dispatch(session, callbacks)
        except Exception as exc:  # pragma: no cover — defensive
            if not closed.is_set():
                print("[GEMINI-LIVE][gemini->server][error]", exc)
                await callbacks.send_error(
                    f"Gemini Live Translate disconnected: {str(exc)[:180]}"
                )
        finally:
            closed.set()

    consumer = asyncio.create_task(from_client_to_gemini())
    producer = asyncio.create_task(from_gemini_to_server())
    # Cleanup must run on cancellation/exception; see the Deepgram handler for
    # rationale.
    try:
        await closed.wait()
    finally:
        closed.set()
        consumer.cancel()
        producer.cancel()
        if flush_task and not flush_task.done():
            flush_task.cancel()
        try:
            await asyncio.gather(consumer, producer, return_exceptions=True)
        except Exception:
            pass
        try:
            await asyncio.wait_for(_commit_output("shutdown"), timeout=3.0)
        except Exception:
            pass
        try:
            await session.close()
        except Exception:
            pass
        manager.note_host_disconnected(websocket)
        if total_audio_bytes > 0:
            audio_secs = total_audio_bytes / _GEMINI_LIVE_TRANSLATE_BYTES_PER_SECOND
            print(
                f"[GEMINI-LIVE][usage] org={org_id} room={room_id} "
                f"audio_secs={audio_secs:.1f} input_rate={GEMINI_INPUT_SAMPLE_RATE}"
            )


@app.websocket("/ws/stt/hybrid-deepgram-gemini")
async def ws_stt_hybrid_deepgram_gemini(websocket: WebSocket):
    """Hybrid engine: one mic → Deepgram (manuscript decisions) +
    Gemini Live (spontaneous English). See
    backend/app/hybrid_deepgram_gemini.py for the handoff policy and
    the explicit ambiguity we do not hide. Local-only: refuses
    connections unless HYBRID_ENGINE_ENABLED=1."""
    src_lang_full = _clean_lang(websocket.query_params.get("source"), "ko")
    tgt_lang_full = _clean_lang(websocket.query_params.get("target"), "en")
    src_lang = _normalize_lang(src_lang_full, "ko")
    target_language = gemini_target_language_code(tgt_lang_full)
    ctx = _context_from_query_params(websocket.query_params)
    org_id, room_id = _resolve_room_context(
        org_id=ctx.get("orgId"),
        room_id=ctx.get("roomId"),
        service_key=ctx.get("serviceKey"),
        church_slug=ctx.get("churchSlug"),
    )
    service_key = ctx.get("serviceKey")
    church_slug = ctx.get("churchSlug")
    host_uid_claim = _uid_from_id_token(ctx.get("idToken"))
    host_token_claim = ctx.get("hostToken")
    dg_language = _deepgram_language_preference(src_lang_full)

    if not HYBRID_ENGINE_ENABLED:
        # Server config refuses it: no two-provider cost without the
        # operator's explicit opt-in on the host machine's backend/.env.
        await websocket.accept()
        await websocket.send_json(
            {
                "type": "error",
                "message": "Hybrid engine is disabled on this server (HYBRID_ENGINE_ENABLED=0).",
            }
        )
        await websocket.close(code=1011)
        return

    if not org_id or not _can_host(org_id, host_uid=host_uid_claim, host_token=host_token_claim):
        security_event(
            "ws_auth_rejected",
            path="/ws/stt/hybrid-deepgram-gemini",
            org_id=org_id or "",
            ip=_security_client_ip(websocket),
            detail="host_auth_failed",
        )
        await websocket.close(code=1008)
        return
    if not room_id:
        security_event(
            "ws_auth_rejected",
            path="/ws/stt/hybrid-deepgram-gemini",
            org_id=org_id,
            ip=_security_client_ip(websocket),
            detail="missing_room_id",
        )
        await websocket.close(code=1008)
        return

    api_key = gemini_api_key()
    if not api_key:
        await websocket.accept()
        await websocket.send_json(
            {
                "type": "error",
                "message": "GEMINI_API_KEY or GOOGLE_API_KEY is not configured",
            }
        )
        await websocket.close(code=1011)
        return

    await websocket.accept()

    try:
        _room_live_pre = multichurch_store.is_room_live(org_id, room_id)
    except Exception:
        _room_live_pre = True
    if not _room_live_pre:
        try:
            await websocket.close(code=1000, reason="room_ended")
        except Exception:
            pass
        return

    pmm_room_state = pmm_build_room_state(
        store=multichurch_store,
        org_id=org_id,
        room_id=room_id,
        service_key=service_key,
    )
    if pmm_room_state.enabled:
        print(
            f"[HYBRID] PMM enabled org={org_id} room={room_id} service={service_key} "
            f"sermon={pmm_room_state.sermon_id} segments={len(pmm_room_state.segments)}"
        )
    else:
        print(
            f"[HYBRID] PMM disabled (no linked sermon) org={org_id} room={room_id} "
            f"service={service_key} — control path: all English from Gemini"
        )

    closed = asyncio.Event()

    async def _send_to_producer(message: dict[str, Any]) -> None:
        if closed.is_set():
            return
        if websocket.application_state == WebSocketState.DISCONNECTED:
            return
        try:
            await websocket.send_json(message)
        except Exception:
            pass

    async def _broadcast_to_room(message: dict[str, Any]) -> None:
        try:
            await manager.broadcast_room(org_id, room_id, message)
        except Exception as exc:
            print("[HYBRID][broadcast-room-error]", exc)

    # Opt-in hybrid publication tracer. Default: off (no-op sink).
    # Enable by setting HYBRID_PUB_TRACE_FILE; the tracer appends one
    # JSONL event per publish/suppress decision from both providers to
    # that path, tagged with a per-session UUID. Threaded into
    # HybridSession (covers publish_english's three branches) AND into
    # GeminiPMMPipeline (covers continuation-gate suppressions and
    # Gemini's direct-broadcast paths that bypass publish_english).
    from app.hybrid_pub_trace import HybridPubTracer
    _pub_tracer = HybridPubTracer.from_env()
    if _pub_tracer.enabled:
        print(
            f"[HYBRID][pub-trace] session_id={_pub_tracer.session_id} "
            f"file={os.getenv('HYBRID_PUB_TRACE_FILE')!r}"
        )

    hybrid = HybridDeepgramGeminiSession(
        org_id=org_id,
        room_id=room_id,
        service_key=service_key,
        church_slug=church_slug,
        src_lang_full=src_lang_full,
        tgt_lang_full=tgt_lang_full,
        pmm_room_state=pmm_room_state,
        send_to_producer=_send_to_producer,
        broadcast_to_room=_broadcast_to_room,
        pub_tracer=_pub_tracer,
    )

    # ---- Gemini upstream (opens FIRST — its setup handshake is the
    # slow one; if we opened Deepgram first, DG's streaming socket
    # would sit idle long enough during Gemini's open to be
    # closed for inactivity. Observed in field testing 2026-12-04:
    # the hybrid handler marker fired, Gemini opened, DG then
    # reported "upstream closed" before the first audio chunk
    # reached it. Opening Gemini first keeps DG's idle window
    # minimal — right before the consumer loop launches.) --------
    async def _gemini_connect():
        return await websockets.connect(
            gemini_websocket_url(api_key),
            ping_interval=20,
            ping_timeout=20,
            close_timeout=5,
            max_size=16 * 1024 * 1024,
        )

    gemini_session = GeminiLiveSession(
        target_language=target_language,
        connect_cb=_gemini_connect,
    )
    try:
        await gemini_session.open()
    except Exception as exc:
        try:
            await gemini_session.close()
        except Exception:
            pass
        await websocket.send_json(
            {
                "type": "error",
                "message": f"Gemini Live connect failed: {str(exc)[:240]}",
            }
        )
        await websocket.close(code=1011)
        return

    # ---- Deepgram upstream (opened LAST — see the ordering comment
    # on the Gemini block above). Keyterms and replacements are
    # built from the org's config, identical to the standalone
    # Deepgram handler at main.py:2370-2388. The earlier hybrid v1
    # version passed empty lists and the DG session closed without
    # emitting transcripts (observed 2026-12-04:
    # frames_from_dg≤5, audio_bytes_sent_to_dg>0, transcripts=0) —
    # matching the standalone's URL exactly removes config as a
    # variable.
    if src_lang.startswith("ko"):
        _org_keyterms = multichurch_store.get_org_stt_keyterms_for_session(org_id)
        _glossary_ko = (
            [ko for ko, _ in script_store.get_keyword_glossary(room_id=room_id)]
            if room_id
            else []
        )
        _vocab_rest = (
            list(script_store.get_vocab_set(room_id=room_id)) if room_id else []
        )
        _sermon_vocab = _glossary_ko + [
            t for t in _vocab_rest if t not in set(_glossary_ko)
        ]
        dg_keywords = _build_keyterm_list(
            org_custom=_org_keyterms,
            sermon_vocab=_sermon_vocab,
        )
        _org_replacements = multichurch_store.get_org_stt_replacements_for_session(
            org_id
        )
        dg_replacements = _build_replace_list(org_custom=_org_replacements)
    else:
        dg_keywords = []
        dg_replacements = []

    try:
        dg = await connect_to_deepgram(
            model=deepgram_model_for_language(dg_language),
            language=dg_language,
            keywords=dg_keywords,
            replacements=dg_replacements,
        )
    except Exception as exc:
        try:
            await gemini_session.close()
        except Exception:
            pass
        if _pub_tracer.enabled:
            _pub_tracer.emit(
                provider="hybrid", kind="startup", action="observed",
                reason="dg_connect_failed",
                extra={"error": str(exc)[:200]},
            )
        await websocket.send_json(
            {"type": "error", "message": f"Deepgram connect failed: {exc}"}
        )
        await websocket.close()
        return
    if _pub_tracer.enabled:
        _pub_tracer.emit(
            provider="hybrid", kind="startup", action="observed",
            reason="dg_ready",
            extra={"model": deepgram_model_for_language(dg_language),
                   "language": dg_language},
        )

    # Host registration AFTER both upstreams open; mirrors the pattern
    # of the two standalone handlers.
    manager.register_host_shutdown_callback(websocket, closed.set)
    try:
        await manager.register_host(websocket, org_id, room_id)
    except (Exception, asyncio.CancelledError) as exc:
        print(f"[HYBRID][register_host_failed] org={org_id} room={room_id} err={exc}")
        manager.unregister_host_shutdown_callback(websocket)
        try:
            await dg.close()
        except Exception:
            pass
        try:
            await gemini_session.close()
        except Exception:
            pass
        try:
            await websocket.close(code=1011)
        except Exception:
            pass
        if isinstance(exc, asyncio.CancelledError):
            raise
        return

    # ---- Gemini leg plumbing --------------------------------------
    _buffers = GeminiHandlerBuffers()
    flush_task: asyncio.Task | None = None
    downsampler = Pcm16Downsampler48To16()
    chunk_buffer = PcmChunkBuffer()
    preview_epoch = 0

    def _pmm_next_seq() -> int:
        return hybrid.next_seq()

    # The Gemini leg's pipeline is wired with:
    #   * advance_matcher=False — Deepgram owns the cursor
    #   * recent_confirmed_ko=hybrid.recent_confirmed_ko — Gemini's
    #     continuation gate reads the same list Deepgram writes
    gemini_pipeline = GeminiPMMPipeline(
        pmm_room_state=pmm_room_state,
        src_lang_full=src_lang_full,
        tgt_lang_full=tgt_lang_full,
        org_id=org_id,
        room_id=room_id,
        service_key=service_key,
        church_slug=church_slug,
        engine_name=GEMINI_LIVE_TRANSLATE_MODEL,
        provider="google",
        send_to_producer=_send_to_producer,
        broadcast_to_room=_broadcast_to_room,
        next_seq=_pmm_next_seq,
        advance_matcher=False,
        recent_confirmed_ko=hybrid.recent_confirmed_ko,
        pub_tracer=_pub_tracer,
    )

    async def _broadcast_gemini_english(
        text: str,
        *,
        partial: bool,
        src_text: str = "",
        finalization_reason: Optional[str] = None,
    ) -> None:
        """Gemini leg's publish hook. Applies the existing suppression
        gates (PMM preview owns caption, tail/suffix/window-similarity
        against recent-confirmed), then if the text survives, reviewed-
        text lookup, then publishes through the shared
        HybridSession.publish_english — the single publication point."""
        clean = _norm_ws_local(text)
        clean_src = _norm_ws_local(src_text)
        print(
            f"[HYBRID][gemini-leg] inbound partial={partial} "
            f"text={clean[:80]!r} src={clean_src[:60]!r}"
        )
        if not clean:
            return
        # Hybrid preview-ownership rule (2026-12-04 fix). Checked
        # BEFORE the pipeline gates because those gates read
        # recent_confirmed_ko, which is only populated on confirm —
        # during the preview window (preview published, segment not
        # yet confirmed) the pipeline gates can't see the ownership
        # and would admit the parallel Gemini paraphrase. Once this
        # gate taints the current Gemini turn, every subsequent
        # broadcast within the same turn is suppressed (including
        # the delayed Gemini final that arrives AFTER Deepgram's
        # confirm), until `_commit_output` clears the taint on the
        # next turn boundary.
        preview_suppress_reason = hybrid.gemini_turn_should_suppress()
        if preview_suppress_reason is not None:
            hybrid.mark_gemini_turn_tainted()
            if _pub_tracer.enabled:
                _pub_tracer.emit(
                    provider="gemini",
                    kind="partial" if partial else "final",
                    action="suppress",
                    reason=preview_suppress_reason,
                    korean=clean_src,
                    english=clean,
                )
            return
        if pmm_room_state.enabled:
            if partial:
                if gemini_pipeline.should_suppress_partial_broadcast(clean_src):
                    gemini_pipeline.maybe_remember_suppressed_broadcast(
                        clean, clean_src, is_final=False
                    )
                    return
            else:
                if gemini_pipeline.should_suppress_gemini_final(clean_src):
                    gemini_pipeline.maybe_remember_suppressed_broadcast(
                        clean, clean_src, is_final=True
                    )
                    return
        reviewed_text: Optional[str] = None
        if not partial and clean_src:
            reviewed_text = await _reviewed_text_for_live(
                org_id=org_id,
                service_key=service_key,
                source_text=clean_src,
                source_lang=src_lang_full,
                target_lang=tgt_lang_full,
            )
        publish_text = reviewed_text or clean
        publish_mode = (
            "reviewed" if reviewed_text else "gemini_live_translate"
        )
        meta_extra: dict[str, Any] = {
            "provider": "google",
            "engine": GEMINI_LIVE_TRANSLATE_MODEL,
            "preview_epoch": preview_epoch,
        }
        if not partial:
            meta_extra["finalization_reason"] = finalization_reason or "unknown"
        published = await hybrid.publish_english(
            publish_text,
            partial=partial,
            src_text=clean_src,
            mode=publish_mode,
            meta_extra=meta_extra,
            provider="gemini",
        )
        if (
            published
            and not partial
            and pmm_room_state.enabled
            and not reviewed_text
        ):
            gemini_pipeline.note_gemini_final_broadcast(clean_src, clean)

    async def _broadcast_audio(data: str) -> None:
        if not data:
            return
        message = {
            "type": "translated_audio",
            "provider": "google",
            "engine": GEMINI_LIVE_TRANSLATE_MODEL,
            "encoding": "pcm_s16le",
            "sampleRate": GEMINI_OUTPUT_SAMPLE_RATE,
            "channels": 1,
            "data": data,
        }
        await _send_to_producer(message)
        try:
            await manager.broadcast_room(org_id, room_id, message)
        except Exception as exc:
            print("[HYBRID][audio-broadcast-error]", exc)

    async def _commit_output(reason: str) -> None:
        nonlocal flush_task
        text = _buffers.output.strip()
        if not text:
            return
        src_text = _buffers.source_at_first_output.strip()
        _buffers.output = ""
        _buffers.source = ""
        _buffers.source_at_first_output = ""
        _buffers.has_output = False
        _buffers.discard_input_until_output = True
        current_task = asyncio.current_task()
        if (
            flush_task
            and flush_task is not current_task
            and not flush_task.done()
        ):
            flush_task.cancel()
        flush_task = None
        # Hybrid note: drive_commit is a no-op under advance_matcher=
        # False; we still call it so any future bookkeeping inside the
        # pipeline runs in one place.
        await gemini_pipeline.drive_commit(src_text)
        await _broadcast_gemini_english(
            text,
            partial=False,
            src_text=src_text,
            finalization_reason=reason,
        )
        # Gemini turn ended. Clear the preview-taint flag so the NEXT
        # Gemini turn starts eligible — it is only ineligible if a
        # NEW preview registers before/during that turn. This is the
        # single boundary the 2026-12-04 fix uses for lifecycle clean-
        # up; no timers, no phrase heuristics.
        hybrid.clear_gemini_turn_taint()

    def _schedule_idle_flush(delay: Optional[float] = None) -> None:
        nonlocal flush_task
        if flush_task and not flush_task.done():
            flush_task.cancel()
        snapshot = _buffers.output
        effective_delay = (
            GEMINI_LIVE_IDLE_FLUSH_MS / 1000.0
            if delay is None
            else max(0.0, delay)
        )
        grace_delay = GEMINI_LIVE_MID_SENTENCE_GRACE_MS / 1000.0

        async def _flush_if_idle() -> None:
            try:
                await asyncio.sleep(effective_delay)
                if not (_buffers.output and _buffers.output == snapshot):
                    return
                if (
                    grace_delay > 0
                    and not _english_ends_on_sentence_boundary(_buffers.output)
                ):
                    await asyncio.sleep(grace_delay)
                    if not (_buffers.output and _buffers.output == snapshot):
                        return
                await _commit_output("idle")
            except asyncio.CancelledError:
                pass

        flush_task = asyncio.create_task(_flush_if_idle())

    async def _send_pcm16(pcm16: bytes) -> None:
        if not pcm16:
            return
        delivered = await gemini_session.send(gemini_audio_message(pcm16))
        if not delivered and gemini_session.closed:
            raise RuntimeError("gemini session closed")

    def _cancel_flush_on_interrupted() -> None:
        nonlocal preview_epoch
        if flush_task and not flush_task.done():
            flush_task.cancel()
        preview_epoch += 1

    async def _send_to_producer_with_pmm_tap(message: dict[str, Any]) -> None:
        if pmm_room_state.enabled and message.get("type") == "stt.partial":
            korean_text = (message.get("text") or "").strip()
            if korean_text:
                # advance_matcher=False means this only updates the
                # pipeline's internal bookkeeping (_last_interim_source,
                # fresh-input flag) — the matcher itself is untouched.
                await gemini_pipeline.drive_interim(korean_text)
        await _send_to_producer(message)

    callbacks = build_gemini_handler_callbacks(
        _buffers,
        send_to_producer=_send_to_producer_with_pmm_tap,
        broadcast_translation=lambda text, partial, src: _broadcast_gemini_english(
            text, partial=partial, src_text=src
        ),
        broadcast_audio=_broadcast_audio,
        commit_output=_commit_output,
        on_interrupted=_cancel_flush_on_interrupted,
        is_closed=closed.is_set,
        schedule_idle_flush=_schedule_idle_flush,
    )

    # Visible connection marker. The host console binds `stt.partial`
    # to its "what you just said" strip, so this one message proves
    # end-to-end the handler accepted, both upstreams opened, and the
    # frontend's reconnect loop isn't silently flipping the socket on
    # every start. If you don't see "[hybrid] ready — speak now" on
    # the host after Start, the problem is in handler startup, not
    # the ASR legs.
    try:
        await websocket.send_json(
            {"type": "stt.partial", "text": "[hybrid] ready — speak now"}
        )
    except Exception:
        pass

    # Shared exit-diagnostics. Per the user's instruction this round:
    # "Find the first event that ended the session." Each leg timestamps
    # its exit into this dict; the DG-leg error toast reports WHO exited
    # first so we can distinguish "DG server closed" from "our teardown
    # closed DG because something else died first".
    _t_handler_start = time.monotonic()
    exit_log: dict[str, dict[str, Any]] = {}

    def _log_exit(who: str, reason: str, **extra: Any) -> None:
        if who in exit_log:
            return  # first writer wins
        exit_log[who] = {
            "t": round(time.monotonic() - _t_handler_start, 3),
            "reason": reason,
            **extra,
        }

    # Decoupled fan-out: client → (DG inline, Gemini queue) ---------
    # Rationale: the consumer MUST not block on Gemini backpressure,
    # because that also stalls `dg.send()` and starves Deepgram of
    # audio within ~1 s of connect — which caused DG to close with
    # one admin frame + zero transcripts on every prior round
    # (observed 2026-12-04 across four tests, with audio_bytes_sent
    # varying 109 KB–407 KB, matching variable Gemini backpressure
    # exactly). Gemini writes are now drained by a separate task
    # from a bounded queue; if Gemini falls behind we drop frames
    # from the Gemini stream to keep Deepgram's stream unimpaired.
    gemini_pcm_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=200)
    gemini_dropped_frames = 0

    async def from_client_to_providers() -> None:
        nonlocal gemini_dropped_frames
        print("[HYBRID][consumer] started")
        try:
            while True:
                msg = await websocket.receive()
                if msg.get("type") == "websocket.disconnect":
                    _log_exit(
                        "consumer",
                        "client_disconnect",
                        code=msg.get("code"),
                        reason=str(msg.get("reason") or "")[:120],
                    )
                    break
                if (pcm48 := msg.get("bytes")):
                    hybrid.client_pcm_frames += 1
                    try:
                        await dg.send(pcm48)
                        hybrid.dg_audio_bytes += len(pcm48)
                        if (
                            hybrid.client_pcm_frames == 1
                            and _pub_tracer.enabled
                        ):
                            _pub_tracer.emit(
                                provider="hybrid", kind="startup",
                                action="observed",
                                reason="first_audio_forwarded_to_dg",
                                extra={"bytes": len(pcm48)},
                            )
                    except Exception as exc:
                        hybrid.dg_send_errors += 1
                        if hybrid.dg_send_errors <= 3:
                            print("[HYBRID][dg-send-error]", exc)
                    try:
                        gemini_pcm_queue.put_nowait(pcm48)
                    except asyncio.QueueFull:
                        gemini_dropped_frames += 1
                        if gemini_dropped_frames <= 3 or gemini_dropped_frames % 100 == 0:
                            print(
                                f"[HYBRID][gemini-queue-full] dropped={gemini_dropped_frames}"
                            )
                    if (
                        hybrid.client_pcm_frames == 1
                        or hybrid.client_pcm_frames % 200 == 0
                    ):
                        print(
                            f"[HYBRID][consumer] frames={hybrid.client_pcm_frames} "
                            f"dg_bytes={hybrid.dg_audio_bytes} "
                            f"dg_errors={hybrid.dg_send_errors} "
                            f"gemini_chunks={hybrid.gemini_chunks_sent} "
                            f"gemini_dropped={gemini_dropped_frames}"
                        )
                elif (text_msg := msg.get("text")):
                    try:
                        payload = json.loads(text_msg)
                    except Exception:
                        payload = {}
                    if payload.get("type") in {"finalize", "stop"}:
                        try:
                            await gemini_pcm_queue.put(b"__FINALIZE__")
                        except Exception:
                            pass
                        if payload.get("type") == "stop":
                            break
        except Exception as exc:
            _log_exit("consumer", f"exception:{type(exc).__name__}:{str(exc)[:80]}")
            if not closed.is_set():
                print("[HYBRID][client->providers][error]", exc)
        finally:
            _log_exit("consumer", "fallthrough")
            print(
                f"[HYBRID][consumer] exit frames={hybrid.client_pcm_frames} "
                f"dg_bytes={hybrid.dg_audio_bytes} "
                f"dg_errors={hybrid.dg_send_errors} "
                f"gemini_chunks={hybrid.gemini_chunks_sent} "
                f"gemini_dropped={gemini_dropped_frames}"
            )
            try:
                gemini_pcm_queue.put_nowait(b"__CLOSE__")
            except Exception:
                pass
            closed.set()

    async def gemini_sender_task() -> None:
        """Drain the Gemini PCM queue independently of the main
        consumer, so Gemini backpressure never stalls Deepgram.
        Dropping frames on a full queue is preferred to blocking.
        """
        print("[HYBRID][gemini-sender] started")
        try:
            while True:
                pcm48 = await gemini_pcm_queue.get()
                if pcm48 == b"__CLOSE__":
                    _log_exit("gemini_sender", "close_sentinel")
                    break
                if pcm48 == b"__FINALIZE__":
                    try:
                        await _send_pcm16(chunk_buffer.flush())
                    except Exception:
                        pass
                    continue
                pcm16 = downsampler.push(pcm48)
                for chunk in chunk_buffer.push(pcm16):
                    try:
                        await _send_pcm16(chunk)
                        hybrid.gemini_chunks_sent += 1
                    except Exception as exc:
                        _log_exit(
                            "gemini_sender",
                            f"send_error:{type(exc).__name__}:{str(exc)[:80]}",
                        )
                        print("[HYBRID][gemini-send-error]", exc)
                        return
        except asyncio.CancelledError:
            _log_exit("gemini_sender", "cancelled")
            raise
        except Exception as exc:
            _log_exit(
                "gemini_sender", f"exception:{type(exc).__name__}:{str(exc)[:80]}"
            )
            print("[HYBRID][gemini-sender][error]", exc)
        finally:
            print(
                f"[HYBRID][gemini-sender] exit chunks={hybrid.gemini_chunks_sent}"
            )

    # Lifecycle note: previously each leg's `finally` called
    # `closed.set()`, which meant that if EITHER provider WS closed
    # (even cleanly, even with zero transcripts) the whole hybrid
    # session tore down — silently, before anything surfaced to the
    # UI. That matches the "mic moving, nothing happens" symptom
    # exactly. Now only the consumer loop exiting (= client gone)
    # triggers teardown. A dead leg emits an error to the host via
    # `send_to_producer` and the other leg keeps running.
    async def deepgram_leg_task() -> None:
        try:
            frames, transcripts, close_code, close_reason = (
                await _hybrid_run_deepgram_leg(hybrid, dg)
            )
        except asyncio.CancelledError:
            _log_exit("dg_leg", "cancelled")
            raise
        except Exception as exc:
            _log_exit("dg_leg", f"exception:{type(exc).__name__}:{str(exc)[:80]}")
            print("[HYBRID][deepgram-leg-fatal]", exc)
            try:
                await _send_to_producer(
                    {
                        "type": "error",
                        "message": f"Deepgram leg failed: {str(exc)[:200]}",
                    }
                )
            except Exception:
                pass
            return
        _log_exit(
            "dg_leg",
            "upstream_closed",
            close_code=close_code,
            close_reason=str(close_reason or "")[:80],
            frames=frames,
            transcripts=transcripts,
        )
        # Normal return (DG WS closed with no exception). Build a
        # specific message so the operator can see WHY — the previous
        # generic "upstream closed" string hid real causes (idle
        # timeout, auth, quota, server-initiated close). Includes the
        # outbound-byte counter so we can tell at a glance whether
        # audio was actually reaching DG or we never forwarded any.
        if transcripts == 0:
            reason_parts = [
                f"frames_from_dg={frames}",
                f"audio_bytes_sent_to_dg={hybrid.dg_audio_bytes}",
                f"client_pcm_frames={hybrid.client_pcm_frames}",
            ]
            if hybrid.dg_send_errors > 0:
                reason_parts.append(f"dg_send_errors={hybrid.dg_send_errors}")
            if close_code is not None:
                reason_parts.append(f"code={close_code}")
            if close_reason:
                reason_parts.append(f"reason={close_reason}")
            why = ", ".join(reason_parts)
            raw_frames = getattr(dg, "_hybrid_first_frames", []) or []
            frames_blob = " || ".join(raw_frames) if raw_frames else "(none)"
            # Who exited first? Give the DG leg a brief grace period
            # so a concurrent consumer/gemini exit can register before
            # we snapshot. This is a diagnostic snapshot, not a
            # coordination event — we don't wait for other legs to
            # finish, just check what has already been logged within
            # the typical ~50 ms race window.
            try:
                await asyncio.sleep(0.05)
            except Exception:
                pass
            if exit_log:
                ordered = sorted(exit_log.items(), key=lambda kv: kv[1]["t"])
                first_who, first_info = ordered[0]
                first_summary = (
                    f"first_exit={first_who}@{first_info['t']}s "
                    f"reason={first_info['reason']}"
                )
                extras = {
                    k: v
                    for k, v in first_info.items()
                    if k not in {"t", "reason"}
                }
                if extras:
                    first_summary += " " + " ".join(
                        f"{k}={v}" for k, v in extras.items()
                    )
                all_summary = "; ".join(
                    f"{w}@{info['t']}s:{info['reason']}" for w, info in ordered
                )
            else:
                first_summary = "first_exit=(none logged yet)"
                all_summary = "(no exits logged)"
            # Also probe live socket/handle state at snapshot time.
            try:
                client_state = str(websocket.client_state).rsplit(".", 1)[-1]
            except Exception:
                client_state = "?"
            try:
                app_state = str(websocket.application_state).rsplit(".", 1)[-1]
            except Exception:
                app_state = "?"
            try:
                gemini_closed = bool(getattr(gemini_session, "closed", False))
            except Exception:
                gemini_closed = False
            state_summary = (
                f"client_ws={client_state}/{app_state} "
                f"gemini_closed={gemini_closed}"
            )
            message = (
                f"Deepgram upstream closed before any transcript ({why}). "
                f"{first_summary} || order: {all_summary} || {state_summary} || "
                f"DG raw frames: {frames_blob[:1000]}"
            )
        else:
            message = (
                f"Deepgram upstream closed after {transcripts} transcript(s); "
                "reviewed captions are off. Gemini leg continues."
            )
        try:
            await _send_to_producer({"type": "error", "message": message})
        except Exception:
            pass

    async def gemini_leg_task() -> None:
        try:
            await run_gemini_recovery_dispatch(gemini_session, callbacks)
        except asyncio.CancelledError:
            _log_exit("gemini_leg", "cancelled")
            raise
        except Exception as exc:
            _log_exit(
                "gemini_leg", f"exception:{type(exc).__name__}:{str(exc)[:80]}"
            )
            print("[HYBRID][gemini-leg-fatal]", exc)
            try:
                await _send_to_producer(
                    {
                        "type": "error",
                        "message": f"Gemini leg failed: {str(exc)[:200]}",
                    }
                )
            except Exception:
                pass
            return
        _log_exit("gemini_leg", "upstream_closed")
        try:
            await _send_to_producer(
                {
                    "type": "error",
                    "message": "Gemini upstream closed; live translation is off. Other engine options still work.",
                }
            )
        except Exception:
            pass

    consumer = asyncio.create_task(from_client_to_providers())
    dg_leg = asyncio.create_task(deepgram_leg_task())
    gemini_leg = asyncio.create_task(gemini_leg_task())
    gemini_sender = asyncio.create_task(gemini_sender_task())
    # Note: a KeepAlive task was tried here and removed. The
    # `websockets` library requires at most one coroutine calling
    # `send()` on a given connection; interleaving the consumer's
    # binary PCM sends with periodic text KeepAlive sends from a
    # second task corrupts outgoing frames and causes Deepgram to
    # close the stream without emitting transcripts (observed
    # 2026-12-04: frames_from_dg=5, audio_bytes_sent_to_dg=407040,
    # transcripts=0). With the Gemini-first connect order already in
    # place, DG's post-connect idle window is sub-second and the
    # audio stream itself (≥100 KB/s) keeps DG active during
    # speech. Pauses stay well under DG's ~10 s inactivity timeout.
    try:
        await closed.wait()
    finally:
        closed.set()
        consumer.cancel()
        dg_leg.cancel()
        gemini_leg.cancel()
        gemini_sender.cancel()
        if flush_task and not flush_task.done():
            flush_task.cancel()
        try:
            await asyncio.gather(
                consumer, dg_leg, gemini_leg, gemini_sender, return_exceptions=True
            )
        except Exception:
            pass
        try:
            await asyncio.wait_for(_commit_output("shutdown"), timeout=3.0)
        except Exception:
            pass
        try:
            await dg.close()
        except Exception:
            pass
        try:
            await gemini_session.close()
        except Exception:
            pass
        manager.note_host_disconnected(websocket)


def _norm_ws_local(s: str) -> str:
    return " ".join((s or "").split())


DEFAULT_DG_LANGUAGE = os.getenv("DEEPGRAM_LANGUAGE", "ko")


def _deepgram_language_preference(raw: Optional[str]) -> str:
    """
    Map UI language codes to Deepgram's expected identifiers.
    Falls back to the configured default if nothing matches.
    """
    if not raw:
        return DEFAULT_DG_LANGUAGE
    token = raw.strip().lower()
    if not token:
        return DEFAULT_DG_LANGUAGE

    overrides = {
        "en": "en",
        "en-us": "en",
        "en-gb": "en",
        "ko": "ko",
        "ko-kr": "ko",
        "es": "es",
        "es-es": "es",
        "zh": "zh",
        "zh-cn": "zh",
        "zh-hans": "zh",
        "zh-tw": "zh",
        "zh-hant": "zh",
    }
    if token in overrides:
        return overrides[token]

    primary = token.split("-")[0]
    if primary in overrides:
        return overrides[primary]

    return primary or DEFAULT_DG_LANGUAGE
