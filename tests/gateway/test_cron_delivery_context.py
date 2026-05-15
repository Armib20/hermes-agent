from types import SimpleNamespace

from gateway.cron_delivery_context import (
    build_cron_reply_context,
    lookup_cron_delivery,
    lookup_latest_cron_delivery,
    record_cron_delivery,
)


def test_record_and_lookup_cron_delivery_context_from_send_result(tmp_path):
    output_file = tmp_path / "run.md"
    output_file.write_text("# Full cron output\n\nImportant details", encoding="utf-8")

    job = {
        "id": "abc123def456",
        "name": "Daily Digest",
        "schedule_display": "every day 9am",
    }
    send_result = SimpleNamespace(
        success=True,
        message_id="111",
        raw_response={"message_ids": ["111", "222"]},
    )

    record_cron_delivery(
        job=job,
        platform="discord",
        chat_id="parent-channel",
        thread_id="thread-1",
        send_result=send_result,
        delivered_content="short delivered response",
        output_file=output_file,
        full_output="# Full cron output\n\nImportant details",
    )

    first = lookup_cron_delivery("discord", "111")
    second = lookup_cron_delivery("discord", "222")

    assert first is not None
    assert second is not None
    assert first["job_id"] == "abc123def456"
    assert first["job_name"] == "Daily Digest"
    assert first["thread_id"] == "thread-1"

    injected = build_cron_reply_context(second)
    assert "The user is replying to a delivered cron job result" in injected
    assert "Daily Digest" in injected
    assert "abc123def456" in injected
    assert "Important details" in injected


def test_build_cron_reply_context_reads_output_file_when_full_output_missing(tmp_path):
    output_file = tmp_path / "run.md"
    output_file.write_text("Recovered from file", encoding="utf-8")

    injected = build_cron_reply_context({
        "job_id": "job1",
        "job_name": "File-backed Job",
        "output_file": str(output_file),
        "delivered_content": "short",
    })

    assert "File-backed Job" in injected
    assert "Recovered from file" in injected


def test_lookup_latest_cron_delivery_matches_current_chat(tmp_path):
    job = {"id": "latest123", "name": "Approval Monitor"}
    record_cron_delivery(
        job=job,
        platform="discord",
        chat_id="chat-1",
        thread_id=None,
        send_result=SimpleNamespace(success=True, message_id="m-latest", raw_response=None),
        delivered_content="Approval options:\n- send draft 1",
        full_output="Full approval context",
    )

    found = lookup_latest_cron_delivery(
        "discord",
        chat_id="chat-1",
        max_age_seconds=2 * 60 * 60,
    )
    missing = lookup_latest_cron_delivery(
        "discord",
        chat_id="other-chat",
        max_age_seconds=2 * 60 * 60,
    )

    assert found is not None
    assert found["message_id"] == "m-latest"
    assert missing is None
