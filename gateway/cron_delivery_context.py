"""Persistent bridge from delivered cron notifications to gateway replies.

Cron runs are executed in standalone ``cron_*`` sessions, then delivered to
messaging platforms as ordinary bot messages.  Platform replies only carry the
message id and a short quoted body, so without this sidecar index a follow-up
reply cannot recover the cron prompt/output that produced the notification.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)

_MAX_RECORDS = 1000
_MAX_STORED_TEXT_CHARS = 120_000
_MAX_INJECTED_CHARS = 16_000


def _store_path() -> Path:
    return get_hermes_home() / "cron" / "delivery_context.json"


def _load_records() -> list[dict[str, Any]]:
    path = _store_path()
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Failed to read cron delivery context index %s: %s", path, exc)
        return []
    if isinstance(data, dict):
        records = data.get("records", [])
    else:
        records = data
    return [r for r in records if isinstance(r, dict)]


def _save_records(records: list[dict[str, Any]]) -> None:
    path = _store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Keep newest records.  created_at is ISO, but tolerate missing/bad values.
    records = records[-_MAX_RECORDS:]
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps({"records": records}, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _message_ids_from_send_result(send_result: Any) -> list[str]:
    """Extract all platform message ids from a SendResult or dict response."""
    ids: list[str] = []

    def add(value: Any) -> None:
        if value is None:
            return
        text = str(value).strip()
        if text and text not in ids:
            ids.append(text)

    if isinstance(send_result, dict):
        add(send_result.get("message_id"))
        raw = send_result.get("raw_response")
    else:
        add(getattr(send_result, "message_id", None))
        raw = getattr(send_result, "raw_response", None)

    if isinstance(raw, dict):
        for key in ("message_ids", "messages"):
            values = raw.get(key)
            if isinstance(values, (list, tuple)):
                for value in values:
                    if isinstance(value, dict):
                        add(value.get("id") or value.get("message_id"))
                    else:
                        add(value)
        add(raw.get("message_id"))

    return ids


def record_cron_delivery(
    *,
    job: dict[str, Any],
    platform: str,
    chat_id: str,
    thread_id: Optional[str],
    send_result: Any,
    delivered_content: str,
    output_file: Optional[str | Path] = None,
    full_output: Optional[str] = None,
) -> None:
    """Persist a mapping from platform message id(s) to cron run context."""
    message_ids = _message_ids_from_send_result(send_result)
    if not message_ids:
        return

    now = datetime.now(timezone.utc).isoformat()
    stored_full_output = (full_output or "")[:_MAX_STORED_TEXT_CHARS]
    stored_delivered = (delivered_content or "")[:_MAX_STORED_TEXT_CHARS]
    output_path = str(output_file) if output_file else ""

    records = _load_records()
    existing_keys = {
        (str(r.get("platform", "")).lower(), str(r.get("message_id", "")))
        for r in records
    }

    for message_id in message_ids:
        key = (platform.lower(), str(message_id))
        record = {
            "platform": platform.lower(),
            "chat_id": str(chat_id),
            "thread_id": str(thread_id) if thread_id is not None else None,
            "message_id": str(message_id),
            "created_at": now,
            "job_id": str(job.get("id", "")),
            "job_name": str(job.get("name") or job.get("id") or "cron job"),
            "schedule_display": str(job.get("schedule_display") or ""),
            "output_file": output_path,
            "delivered_content": stored_delivered,
            "full_output": stored_full_output,
        }
        if key in existing_keys:
            records = [
                r for r in records
                if (str(r.get("platform", "")).lower(), str(r.get("message_id", ""))) != key
            ]
        records.append(record)
        existing_keys.add(key)

    try:
        _save_records(records)
    except Exception as exc:
        logger.warning("Failed to save cron delivery context index: %s", exc)


def lookup_cron_delivery(platform: str, message_id: str) -> Optional[dict[str, Any]]:
    """Return stored cron delivery context for a replied-to platform message."""
    if not platform or not message_id:
        return None
    platform_key = str(platform).lower()
    message_key = str(message_id)
    for record in reversed(_load_records()):
        if str(record.get("platform", "")).lower() == platform_key and str(record.get("message_id", "")) == message_key:
            return record
    return None


def lookup_latest_cron_delivery(
    platform: str,
    *,
    chat_id: Optional[str] = None,
    thread_id: Optional[str] = None,
    max_age_seconds: Optional[float] = None,
) -> Optional[dict[str, Any]]:
    """Return the newest cron delivery for a chat/thread.

    Discord/Telegram users often answer a just-delivered cron approval prompt
    with a terse message like ``send`` immediately below it, without using the
    platform's explicit reply UI.  This lookup supports that narrow gateway
    fallback while still requiring the platform + current chat/thread to match.
    """
    if not platform:
        return None
    platform_key = str(platform).lower()
    chat_key = str(chat_id) if chat_id is not None else None
    thread_key = str(thread_id) if thread_id is not None else None
    now = datetime.now(timezone.utc)

    for record in reversed(_load_records()):
        if str(record.get("platform", "")).lower() != platform_key:
            continue

        record_thread = record.get("thread_id")
        record_thread_key = str(record_thread) if record_thread is not None else None
        record_chat_key = str(record.get("chat_id")) if record.get("chat_id") is not None else None

        if thread_key:
            if record_thread_key != thread_key and record_chat_key != thread_key:
                continue
        elif chat_key and record_chat_key != chat_key:
            continue

        if max_age_seconds is not None:
            created_raw = str(record.get("created_at") or "")
            try:
                created_at = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
                if created_at.tzinfo is None:
                    created_at = created_at.replace(tzinfo=timezone.utc)
                age = (now - created_at).total_seconds()
                if age > max_age_seconds:
                    continue
            except Exception:
                continue

        return record
    return None


def build_cron_reply_context(record: dict[str, Any]) -> str:
    """Format stored cron context for one-turn gateway injection."""
    output_text = str(record.get("full_output") or "").strip()
    output_file = str(record.get("output_file") or "").strip()
    if output_file and not output_text:
        try:
            path = Path(output_file).expanduser()
            if path.exists() and path.is_file():
                output_text = path.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:
            logger.debug("Failed to read cron output file %s: %s", output_file, exc)

    delivered = str(record.get("delivered_content") or "").strip()
    body = output_text or delivered or "(No stored cron output text was available.)"
    if len(body) > _MAX_INJECTED_CHARS:
        body = body[:_MAX_INJECTED_CHARS] + "\n\n[... cron context truncated ...]"

    lines = [
        "[System note: The user is replying to a delivered cron job result. Use the cron context below to answer their follow-up; do not treat it as a new unrelated request.]",
        "",
        "## Replied-to Cron Job",
        f"- Job: {record.get('job_name') or 'cron job'}",
        f"- Job ID: {record.get('job_id') or 'unknown'}",
    ]
    if record.get("schedule_display"):
        lines.append(f"- Schedule: {record.get('schedule_display')}")
    if record.get("created_at"):
        lines.append(f"- Delivered at: {record.get('created_at')}")
    if output_file:
        lines.append(f"- Full output file: {output_file}")
    lines.extend(["", "## Cron Run Context", "", body])
    return "\n".join(lines)
