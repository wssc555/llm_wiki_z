"""Review-queue routes — Python port of ``src-tauri/src/api_server.rs``.

Source of truth
---------------
* ``ReviewStatus`` / ``ReviewQuery`` / ``parse_review_query`` (1313–1376)
* ``normalize_review_title`` / ``review_id_for_parts`` / ``stable_review_id`` /
  ``review_id_matches`` (1378–1434)
* ``load_review_items`` + the whole sanitize/merge family (1436–1683)
* ``handle_reviews`` / ``handle_patch_review`` / ``handle_delete_review`` /
  ``handle_bulk_resolve_reviews`` / ``patch_review_item`` /
  ``resolve_review_items`` / ``apply_resolution`` / ``read_raw_review_array`` /
  ``write_raw_review_array`` (1685–1961)

Mirrored literally
------------------
* state file ``<project>/.llm-wiki/review.json``, array-of-objects, read on every
  request (no cache);
* the ``review-<fnv1a-32>`` id derived from ``type::normalized(title)``, hashed
  over UTF-16 code units exactly like ``str::encode_utf16``;
* ``sanitize_review_item``'s whitelist (unknown fields are dropped from GET
  output but *kept* on write-back, because PATCH/POST/DELETE operate on the raw
  parsed array — the Rust comment at 1829 explains why);
* ``merge_sanitized_review``: ``resolved`` ORs, ``description``/``sourcePath``
  only fill blanks, array fields union, options dedupe by ``action``,
  ``createdAt`` keeps the minimum;
* query contract: ``status`` default ``unresolved`` (``pending`` is an alias,
  echoed back as ``unresolved``), ``type`` trimmed/empty-dropped, ``limit``
  silently falls back to 200 on a parse failure and is clamped to 1..1000;
* body contract: empty PATCH body means ``{resolved: true}``; bulk resolve
  requires a non-empty ``ids`` array and answers 200 with
  ``resolved`` / ``notFound`` / ``count`` instead of 404.

Known deviations from the Rust behaviour
----------------------------------------
* error strings for malformed JSON bodies reuse the ``Invalid request body:``
  prefix but append CPython's ``json`` message instead of serde's wording;
* duplicate query parameters resolve to the *last* value here (Rust's
  ``BTreeMap::insert`` did the same), which is why :func:`parse_query` splits the
  raw string itself instead of reading ``request.query_params``;
* numbers are re-serialised as parsed: ``createdAt: 123`` stays ``123`` on a
  GET response where Rust's ``as_f64`` would render ``123.0``. Values are
  numerically equal and the raw file is never touched by this path;
* ``write_raw_review_array`` is a plain truncate+write like Rust's ``fs::write``
  (the Rust handler is *not* atomic), so a crash mid-write can still tear the
  file. Object keys are emitted sorted to match serde_json's ``BTreeMap`` map.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote_to_bytes

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import ingest_leases
from ..errors import ApiError
from .body import read_body_limited

logger = logging.getLogger(__name__)

API_PREFIX = "/api/v1"
REVIEW_STATE_REL = ".llm-wiki/review.json"
DEFAULT_MAX_REVIEWS = 200
HARD_MAX_REVIEWS = 1_000

_STATUS_VALUES = ("unresolved", "resolved", "all")

# Prefixes stripped by ``normalize_review_title`` before hashing. Kept in the
# Rust order so the first matching prefix wins (``missing page`` before
# ``missing-page`` would both match only one of the two forms anyway).
_TITLE_PREFIXES = (
    "missing page",
    "missing-page",
    "missingpage",
    "duplicate page",
    "duplicate-page",
    "duplicatepage",
    "possible duplicate",
    "possible-duplicate",
    "possibleduplicate",
    "缺失页面",
    "缺少页面",
    "重复页面",
    "疑似重复",
)

router = APIRouter()


# ── query contract ──────────────────────────────────────────────────────


@dataclass(slots=True)
class _ReviewQuery:
    status: str
    item_type: str | None
    limit: int

    def matches(self, resolved: bool) -> bool:
        if self.status == "unresolved":
            return not resolved
        if self.status == "resolved":
            return resolved
        return True


def _percent_decode(raw: str) -> str:
    """``percent_decode``: ``+`` → space, ``%XX`` → byte, invalid UTF-8 lossy."""
    return unquote_to_bytes(raw.replace("+", " ")).decode("utf-8", "replace")


def parse_query(query: str) -> dict[str, str]:
    """``parse_query``: ``k=v`` pairs, later duplicates overwrite (BTreeMap)."""
    out: dict[str, str] = {}
    for pair in query.split("&"):
        if not pair:
            continue
        key, _, value = pair.partition("=")
        out[_percent_decode(key)] = _percent_decode(value)
    return out


def parse_review_query(query: str) -> _ReviewQuery:
    params = parse_query(query)
    raw_status = params.get("status", "unresolved")
    if raw_status in ("unresolved", "pending"):
        status = "unresolved"
    elif raw_status in _STATUS_VALUES:
        status = raw_status
    else:
        raise ApiError(
            400,
            f"Invalid review status '{raw_status}'. Expected unresolved, resolved, or all",
        )

    item_type = params.get("type")
    if item_type is not None:
        item_type = item_type.strip() or None

    limit = DEFAULT_MAX_REVIEWS
    raw_limit = params.get("limit")
    if raw_limit is not None:
        limit = _parse_usize(raw_limit, DEFAULT_MAX_REVIEWS)
    limit = min(max(limit, 1), HARD_MAX_REVIEWS)
    return _ReviewQuery(status=status, item_type=item_type, limit=limit)


def _parse_usize(raw: str, fallback: int) -> int:
    """``str::parse::<usize>`` — rejects ``+1``/spaces/negatives, so does this."""
    if raw.isascii() and raw.isdigit():
        return int(raw)
    return fallback


# ── stable ids ───────────────────────────────────────────────────────────


def normalize_review_title(title: str) -> str:
    trimmed = title.lstrip()
    lower = trimmed.lower()
    rest = trimmed
    for prefix in _TITLE_PREFIXES:
        if not lower.startswith(prefix):
            continue
        suffix = trimmed[len(prefix) :]
        if not suffix:
            continue
        if suffix[0] in (":", "："):
            rest = suffix[1:].lstrip()
            break
    return " ".join(rest.split()).lower()


def review_id_for_parts(item_type: str, title: str) -> str:
    key = f"{item_type}::{normalize_review_title(title)}"
    hashed = 0x811C9DC5
    encoded = key.encode("utf-16-le", "surrogatepass")
    for index in range(0, len(encoded), 2):
        unit = encoded[index] | (encoded[index + 1] << 8)
        hashed ^= unit
        hashed = (hashed * 0x01000193) & 0xFFFFFFFF
    return f"review-{hashed:08x}"


def stable_review_id(item: Any) -> str | None:
    if not isinstance(item, dict):
        return None
    item_type = item.get("type")
    title = item.get("title")
    if not isinstance(item_type, str) or not isinstance(title, str):
        return None
    return review_id_for_parts(item_type, title)


def review_id_matches(item: Any, requested_id: str) -> bool:
    if not isinstance(item, dict):
        return False
    return item.get("id") == requested_id or stable_review_id(item) == requested_id


# ── sanitize / merge ─────────────────────────────────────────────────────


def _copy_string_field(item: dict, out: dict, key: str) -> None:
    value = item.get(key)
    if isinstance(value, str):
        out[key] = value


def _copy_bool_field(item: dict, out: dict, key: str) -> None:
    value = item.get(key)
    if isinstance(value, bool):
        out[key] = value


def _copy_number_field(item: dict, out: dict, key: str) -> None:
    value = item.get(key)
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        out[key] = value


def _copy_string_array_field(item: dict, out: dict, key: str) -> None:
    values = item.get(key)
    if not isinstance(values, list):
        return
    out[key] = [value for value in values if isinstance(value, str)]


def _copy_review_options(item: dict, out: dict) -> None:
    values = item.get("options")
    if not isinstance(values, list):
        return
    options: list[dict] = []
    for option in values:
        if not isinstance(option, dict):
            continue
        sanitized: dict[str, str] = {}
        label = option.get("label")
        action = option.get("action")
        if isinstance(label, str):
            sanitized["label"] = label
        if isinstance(action, str):
            sanitized["action"] = action
        if sanitized:
            options.append(sanitized)
    out["options"] = options


def sanitize_review_item(item: Any) -> dict:
    out: dict[str, Any] = {}
    if not isinstance(item, dict):
        return out
    stable_id = stable_review_id(item)
    if stable_id is not None:
        out["id"] = stable_id
    else:
        _copy_string_field(item, out, "id")
    _copy_string_field(item, out, "type")
    _copy_string_field(item, out, "title")
    _copy_string_field(item, out, "description")
    _copy_string_field(item, out, "sourcePath")
    _copy_string_array_field(item, out, "affectedPages")
    _copy_string_array_field(item, out, "searchQueries")
    _copy_review_options(item, out)
    _copy_bool_field(item, out, "resolved")
    _copy_string_field(item, out, "resolvedAction")
    _copy_number_field(item, out, "createdAt")
    return out


def _merge_string_array_field(existing: dict, incoming: dict, key: str) -> None:
    current = existing.get(key)
    values = (
        [value for value in current if isinstance(value, str)]
        if isinstance(current, list)
        else []
    )
    extra = incoming.get(key)
    if isinstance(extra, list):
        for value in extra:
            if isinstance(value, str) and value not in values:
                values.append(value)
    if values:
        existing[key] = values


def _merge_review_options_field(existing: dict, incoming: dict) -> None:
    current = existing.get("options")
    options = list(current) if isinstance(current, list) else []
    extra = incoming.get("options")
    if isinstance(extra, list):
        for option in extra:
            if not isinstance(option, dict):
                continue
            action = option.get("action")
            present = isinstance(action, str) and any(
                isinstance(known, dict) and known.get("action") == action for known in options
            )
            if not present:
                options.append(option)
    if options:
        existing["options"] = options


def merge_sanitized_review(existing: Any, incoming: Any) -> None:
    if not isinstance(existing, dict) or not isinstance(incoming, dict):
        return

    resolved = existing.get("resolved") is True or incoming.get("resolved") is True
    existing["resolved"] = resolved

    if resolved and "resolvedAction" not in existing:
        action = incoming.get("resolvedAction")
        if isinstance(action, str):
            existing["resolvedAction"] = action

    for key in ("description", "sourcePath"):
        known = existing.get(key)
        if not isinstance(known, str) or not known:
            value = incoming.get(key)
            if isinstance(value, str):
                existing[key] = value

    _merge_string_array_field(existing, incoming, "affectedPages")
    _merge_string_array_field(existing, incoming, "searchQueries")
    _merge_review_options_field(existing, incoming)

    incoming_created = incoming.get("createdAt")
    if isinstance(incoming_created, (int, float)) and not isinstance(incoming_created, bool):
        existing_created = existing.get("createdAt")
        if not isinstance(existing_created, (int, float)) or isinstance(existing_created, bool):
            existing_created = incoming_created
        existing["createdAt"] = min(existing_created, incoming_created)


# ── read / write ─────────────────────────────────────────────────────────


def _review_state_path(project_path: Path) -> Path:
    return project_path / REVIEW_STATE_REL


def read_raw_review_array(path: Path) -> Any | None:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as err:
        raise ApiError(500, f"Failed to read review state: {err}") from err
    try:
        return json.loads(raw)
    except json.JSONDecodeError as err:
        raise ApiError(500, f"Invalid review state JSON: {err}") from err


def write_raw_review_array(path: Path, parsed: Any) -> None:
    try:
        serialized = json.dumps(parsed, ensure_ascii=False, indent=2, sort_keys=True)
    except (TypeError, ValueError) as err:
        raise ApiError(500, f"Failed to serialize review state: {err}") from err
    try:
        path.write_text(serialized, encoding="utf-8")
    except OSError as err:
        raise ApiError(500, f"Failed to write review state: {err}") from err


def load_review_items(project_path: Path, query: _ReviewQuery) -> list[dict]:
    path = _review_state_path(project_path)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as err:
        raise ApiError(500, f"Failed to read review state: {err}") from err
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as err:
        raise ApiError(500, f"Invalid review state JSON: {err}") from err
    if not isinstance(parsed, list):
        raise ApiError(500, "Invalid review state JSON: expected an array")

    normalized: list[dict] = []
    index_by_id: dict[str, int] = {}
    for item in parsed:
        sanitized = sanitize_review_item(item)
        item_id = sanitized.get("id")
        if isinstance(item_id, str):
            known = index_by_id.get(item_id)
            if known is not None:
                logger.debug("collapsed duplicate review id %s", item_id)
                merge_sanitized_review(normalized[known], sanitized)
                continue
            index_by_id[item_id] = len(normalized)
        normalized.append(sanitized)

    reviews: list[dict] = []
    for item in normalized:
        if not query.matches(item.get("resolved") is True):
            continue
        if query.item_type is not None and item.get("type") != query.item_type:
            continue
        if len(reviews) >= query.limit:
            break
        reviews.append(item)
    return reviews


# ── mutations (raw array — unknown fields survive) ───────────────────────


def apply_resolution(item: Any, resolved: bool, action: str | None) -> None:
    if not isinstance(item, dict):
        return
    item["resolved"] = resolved
    if not resolved:
        item.pop("resolvedAction", None)
    elif action is not None:
        item["resolvedAction"] = action


def _raw_items(parsed: Any) -> list:
    if not isinstance(parsed, list):
        raise ApiError(500, "Invalid review state JSON: expected an array")
    return parsed


@ingest_leases.project_mutation
def patch_review_item(
    project_path: Path, review_id: str, resolved: bool, action: str | None
) -> bool:
    path = _review_state_path(project_path)
    parsed = read_raw_review_array(path)
    if parsed is None:
        return False
    items = _raw_items(parsed)

    found = False
    for item in items:
        if not review_id_matches(item, review_id):
            continue
        apply_resolution(item, resolved, action)
        stable_id = stable_review_id(item)
        if stable_id is not None and isinstance(item, dict):
            item["id"] = stable_id
        found = True

    if not found:
        return False
    write_raw_review_array(path, parsed)
    return True


@ingest_leases.project_mutation
def delete_review_item(project_path: Path, review_id: str) -> bool:
    path = _review_state_path(project_path)
    parsed = read_raw_review_array(path)
    if parsed is None:
        return False
    items = _raw_items(parsed)

    original_len = len(items)
    parsed[:] = [item for item in items if not review_id_matches(item, review_id)]
    if len(parsed) == original_len:
        return False
    write_raw_review_array(path, parsed)
    return True


@ingest_leases.project_mutation
def resolve_review_items(
    project_path: Path, ids: list[str], action: str | None
) -> tuple[list[str], list[str]]:
    path = _review_state_path(project_path)
    parsed = read_raw_review_array(path)
    if parsed is None:
        # No review file → nothing exists, so every id is "not found".
        return [], list(ids)
    items = _raw_items(parsed)

    found: set[str] = set()
    for item in items:
        raw_id = item.get("id") if isinstance(item, dict) else None
        stable_id = stable_review_id(item)
        matched = next(
            (
                wanted
                for wanted in ids
                if (isinstance(raw_id, str) and raw_id == wanted) or stable_id == wanted
            ),
            None,
        )
        if matched is None:
            continue
        apply_resolution(item, True, action)
        if stable_id is not None and isinstance(item, dict):
            item["id"] = stable_id
        found.add(matched)

    if found:
        write_raw_review_array(path, parsed)

    resolved = [wanted for wanted in ids if wanted in found]
    not_found = [wanted for wanted in ids if wanted not in found]
    return resolved, not_found


# ── routes ───────────────────────────────────────────────────────────────


def _resolve(request: Request, project_id: str) -> dict:
    from .api import _resolve_project

    return _resolve_project(request, project_id)


@router.get(f"{API_PREFIX}/projects/{{project_id}}/reviews")
async def list_reviews(request: Request, project_id: str) -> JSONResponse:
    from .api import ok

    project = _resolve(request, project_id)
    query = parse_review_query(request.url.query)
    reviews = await asyncio.to_thread(load_review_items, Path(project["path"]), query)
    return ok(
        {
            "projectId": project["id"],
            "status": query.status,
            "count": len(reviews),
            "reviews": reviews,
        }
    )


def _read_patch_body(raw: bytes) -> dict:
    if not raw.strip():
        return {}
    try:
        body = json.loads(raw)
    except json.JSONDecodeError as err:
        raise ApiError(400, f"Invalid request body: {err}") from err
    if not isinstance(body, dict):
        raise ApiError(400, "Invalid request body: expected a JSON object")
    return body


@router.patch(f"{API_PREFIX}/projects/{{project_id}}/reviews/{{review_id}}")
async def patch_review(request: Request, project_id: str, review_id: str) -> JSONResponse:
    from .api import ok

    project = _resolve(request, project_id)
    body = _read_patch_body(await read_body_limited(request))

    resolved = body.get("resolved")
    if resolved is not None and not isinstance(resolved, bool):
        raise ApiError(400, "Invalid request body: 'resolved' must be a boolean")
    target_resolved = True if resolved is None else resolved

    action = body.get("action")
    if action is not None and not isinstance(action, str):
        raise ApiError(400, "Invalid request body: 'action' must be a string")

    if not await asyncio.to_thread(
        patch_review_item, Path(project["path"]), review_id, target_resolved, action
    ):
        raise ApiError(404, f"Review item '{review_id}' not found")
    return ok(
        {
            "projectId": project["id"],
            "reviewId": review_id,
            "resolved": target_resolved,
        }
    )


@router.delete(f"{API_PREFIX}/projects/{{project_id}}/reviews/{{review_id}}")
async def delete_review(request: Request, project_id: str, review_id: str) -> JSONResponse:
    from .api import ok

    project = _resolve(request, project_id)
    if not await asyncio.to_thread(
        delete_review_item, Path(project["path"]), review_id
    ):
        raise ApiError(404, f"Review item '{review_id}' not found")
    return ok(
        {
            "projectId": project["id"],
            "reviewId": review_id,
            "deleted": True,
        }
    )


def _parse_bulk_ids(body: dict) -> list[str]:
    raw_ids = body.get("ids", body.get("reviewIds"))
    if raw_ids is None:
        raise ApiError(400, "Invalid request body: missing field `ids`")
    if not isinstance(raw_ids, list):
        raise ApiError(400, "Invalid request body: `ids` must be an array of strings")
    ids: list[str] = []
    for value in raw_ids:
        if not isinstance(value, str):
            raise ApiError(400, "Invalid request body: `ids` must be an array of strings")
        ids.append(value)
    if not ids:
        raise ApiError(400, "ids must be a non-empty array")
    return ids


@router.post(f"{API_PREFIX}/projects/{{project_id}}/reviews/resolve")
async def resolve_reviews(request: Request, project_id: str) -> JSONResponse:
    from .api import ok

    project = _resolve(request, project_id)
    raw = await read_body_limited(request)
    try:
        body = json.loads(raw)
    except json.JSONDecodeError as err:
        raise ApiError(400, f"Invalid request body: {err}") from err
    if not isinstance(body, dict):
        raise ApiError(400, "Invalid request body: expected a JSON object")

    ids = _parse_bulk_ids(body)
    action = body.get("action")
    if action is not None and not isinstance(action, str):
        raise ApiError(400, "Invalid request body: 'action' must be a string")

    resolved, not_found = await asyncio.to_thread(
        resolve_review_items, Path(project["path"]), ids, action
    )
    return ok(
        {
            "projectId": project["id"],
            "resolved": resolved,
            "notFound": not_found,
            "count": len(resolved),
        }
    )
