# Design Ref: §11.1 — sermon_review module: domain + xlsx round-trip + validation.
# No I/O dependencies (Firestore, HTTP, OAuth) live here. Those belong to
# multichurch_store, routes/sermon_review.py, and ingest.py respectively.

from __future__ import annotations

from .ingest import (
    IngestError,
    Translator,
    build_sermon,
    generate_segment_id,
    ingest_from_docx,
    ingest_from_google_docs,
    ingest_from_paste,
    ingest_from_txt,
    split_korean_text,
)
from .lookup import DEFAULT_THRESHOLD, get_reviewed_matches, get_reviewed_text
from .models import (
    ReviewMode,
    Segment,
    SegmentStatus,
    Sermon,
    SermonConflictError,
    SermonNotFoundError,
    ServiceAlreadyLinkedError,
    SourceType,
    ValidationCode,
    ValidationLevel,
    ValidationReport,
    ValidationRow,
    ValidationSummary,
)
from .validation import (
    COLUMNS,
    PRE_TRANSLATED_COLUMNS,
    is_pre_translated_workbook,
    validate_pre_translated_replacement_workbook,
    validate_workbook,
)

# xlsx symbols are loaded lazily via PEP 562 __getattr__ below so
# `from app.sermon_review.progressive_matcher import ...` (and other
# non-xlsx submodule paths) do NOT drag in the openpyxl dependency.
# External callers that use `from app.sermon_review import build_xlsx`
# / `read_workbook` / `ImportReadError` continue to work unchanged.


def __getattr__(name: str):
    # Keep the public API working while deferring the openpyxl import
    # until the symbol is actually referenced. Lets test paths that
    # touch only progressive_matcher / lookup / models skip the xlsx
    # import chain entirely.
    if name == "build_xlsx":
        from .xlsx_export import build_xlsx as _f
        return _f
    if name in {"ImportReadError", "read_workbook"}:
        from .xlsx_import import ImportReadError as _err, read_workbook as _rw
        if name == "ImportReadError":
            return _err
        return _rw
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

__all__ = [
    "COLUMNS",
    "DEFAULT_THRESHOLD",
    "ImportReadError",
    "IngestError",
    "PRE_TRANSLATED_COLUMNS",
    "ReviewMode",
    "Segment",
    "SegmentStatus",
    "Sermon",
    "SermonConflictError",
    "SermonNotFoundError",
    "ServiceAlreadyLinkedError",
    "SourceType",
    "Translator",
    "ValidationCode",
    "ValidationLevel",
    "ValidationReport",
    "ValidationRow",
    "ValidationSummary",
    "build_sermon",
    "build_xlsx",
    "generate_segment_id",
    "get_reviewed_matches",
    "get_reviewed_text",
    "ingest_from_docx",
    "ingest_from_google_docs",
    "ingest_from_paste",
    "ingest_from_txt",
    "is_pre_translated_workbook",
    "read_workbook",
    "split_korean_text",
    "validate_workbook",
    "validate_pre_translated_replacement_workbook",
]
