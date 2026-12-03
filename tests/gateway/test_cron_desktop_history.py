"""Cron results keep reaching owner-owned Desktop history from before gateway routes existed."""
import asyncio
import os
import time

import pytest

from tests.fixtures.storage_read import session_row, transcript_rows
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.gateway.test_session_end_delegations import _local


_RESULT = "LEGACY_DESKTOP_CRON_RESULT_20261203_UNIQUE"


async def _deliver(runner, job, text):
    """Send through the scheduler's real delivery path, as the ticker thread does."""
    from cron import scheduler_delivery as sd

    return await asyncio.to_thread(
        sd._deliver_result,
        job,
        text,
        adapters=runner.adapters,
        loop=asyncio.get_running_loop(),
    )


def _history_rows(store, session_id, text):
    return [row for row in transcript_rows(store, session_id) if row.get("content") == text]


def _assert_no_route_or_receipt(runner, store, session_id):
    assert runner.session_store.lookup_by_session_id(session_id) is None
    marks = store.bindings.binding_marks(session_id)
    assert not marks.policy and not marks.legacy
    return marks


@pytest.mark.asyncio
async def test_old_owner_desktop_cron_result_is_idempotent_visible_notification(tmp_path, monkeypatch):
    """A replayed fire writes once; a later execution with the same text remains a separate result."""
    from gateway.owner_identity import host_owner_subject

    runner, authority, _ref, _actor = await _local(tmp_path, monkeypatch)
    store = authority.persistence
    session_id = "old-desktop-history"
    owner = host_owner_subject()
    seed_session(store, session_id, "desktop", model="old-model", user_id=owner)
    seed_messages(store, session_id, {"role": "user", "content": "The original Desktop question."},
                  {"role": "assistant", "content": "The original Desktop answer."})
    before = session_row(store, session_id)
    assert before["source"] == "desktop"
    assert before["user_id"] == owner
    assert before["session_key"] is None and before["chat_id"] is None
    _assert_no_route_or_receipt(runner, store, session_id)

    model_turns = []

    async def record_model_turn(event):
        model_turns.append(event.text)
        return "unexpected model response"

    runner._handle_message = record_model_turn
    base_job = {"id": "old-desktop-cron", "name": "digest", "deliver": f"local:{session_id}",
                "wrap_response": False}
    try:
        for execution_id in ("execution-1", "execution-1"):
            assert await _deliver(runner, {**base_job, "execution_id": execution_id}, _RESULT) is None
        assert len(_history_rows(store, session_id, _RESULT)) == 1

        assert await _deliver(runner, {**base_job, "execution_id": "execution-2"}, _RESULT) is None
        notifications = _history_rows(store, session_id, _RESULT)
        assert len(notifications) == 2
        assert [(row["role"], row["display_kind"]) for row in notifications] == [
            ("user", "internal_notification"),
            ("user", "internal_notification"),
        ]
        assert model_turns == []

        # A real, unexpired transcript lease blocks the append; retrying the identical fire after
        # its owner releases the lease reaches the history once.
        holder = f"pid={os.getpid()}:turn=legacy-desktop-cron"
        assert store.coordination.try_acquire_turn_lease(session_id=session_id, holder=holder, ttl_seconds=300)
        assert store.coordination.turn_lease_expires_at(session_id=session_id, holder=holder) > time.time()
        try:
            busy_error = await _deliver(runner, {**base_job, "execution_id": "execution-3"}, _RESULT)
            assert busy_error
            assert len(_history_rows(store, session_id, _RESULT)) == 2
        finally:
            store.coordination.release_turn_lease(session_id=session_id, holder=holder)
        assert await _deliver(runner, {**base_job, "execution_id": "execution-3"}, _RESULT) is None
        assert len(_history_rows(store, session_id, _RESULT)) == 3

        after = session_row(store, session_id)
        assert (after["chat_id"], after["session_key"]) == (before["chat_id"], before["session_key"])
        assert after["source"] == before["source"]
    finally:
        from persistence_assembly import close_stores_under

        close_stores_under(store.scope.profile_dir)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "user_id", "profile_name"),
    [
        ("desktop", "foreign", None),
        ("desktop", "owner", "foreign-profile"),
        ("desktop", None, None),
        ("subagent", "owner", None),
        ("api_server", "owner", None),
    ],
    ids=["foreign-os-owner", "foreign-profile", "unowned-desktop", "subagent", "unrelated-kind"],
)
async def test_cron_result_refuses_unowned_or_unrelated_legacy_history(
    tmp_path, monkeypatch, source, user_id, profile_name
):
    """Only an owner-stamped Desktop row in this profile receives the legacy-history result."""
    from gateway.owner_identity import host_owner_subject

    runner, authority, _ref, _actor = await _local(tmp_path, monkeypatch)
    store = authority.persistence
    session_id = "rejected-legacy-history"
    owner = host_owner_subject()
    if user_id == "owner":
        user_id = owner
    elif user_id == "foreign":
        prefix, separator, suffix = owner.rpartition(":")
        user_id = f"{prefix}{separator}{int(suffix) + 1}" if separator and suffix.isdigit() else f"{owner}:foreign"
    seed_session(store, session_id, source, model="old-model", user_id=user_id, profile_name=profile_name)
    seed_messages(store, session_id, {"role": "user", "content": "Existing unrelated history."})
    before = session_row(store, session_id)
    history_before = transcript_rows(store, session_id)
    marks_before = _assert_no_route_or_receipt(runner, store, session_id)

    model_turns = []

    async def record_model_turn(event):
        model_turns.append(event.text)
        return "unexpected model response"

    runner._handle_message = record_model_turn
    job = {"id": "old-desktop-cron", "name": "digest", "deliver": f"local:{session_id}",
           "execution_id": "execution-refused"}
    try:
        error = await _deliver(runner, job, _RESULT)
        assert error, "the scheduler must refuse an unowned, foreign-profile, or non-Desktop row"
        assert session_row(store, session_id) == before
        assert transcript_rows(store, session_id) == history_before
        assert store.bindings.binding_marks(session_id) == marks_before
        _assert_no_route_or_receipt(runner, store, session_id)
        assert model_turns == []
    finally:
        from persistence_assembly import close_stores_under

        close_stores_under(store.scope.profile_dir)
