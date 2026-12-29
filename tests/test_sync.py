"""Offline reconciliation tests for skipped calendar resources."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import Mock

import pytest

from ttcal.calapi import CalChanges, CalendarClient, CalEvent, SkipItem
from ttcal.config import Config
from ttcal.model import record_hash
from ttcal.store import STATE_ACTIVE, STATE_TOMBSTONE_EVENT, Pair, Store
from ttcal.sync import Syncer, SyncError
from ttcal.ttapi import TimeTaggerClient, Updates


@pytest.fixture
def syncer(tmp_path):
    config = Config(
        timetagger_api_url="https://tracker.invalid",
        timetagger_token=None,
        timetagger_username=None,
        timetagger_password=None,
        caldav_url="https://calendar.invalid",
        caldav_username="",
        caldav_password="",
        state_db=tmp_path / "state.db",
    )
    tt = Mock(spec=TimeTaggerClient)
    tt.updates.return_value = Updates(1000, False, [], [])
    tt.records.return_value = []
    store = Store(config.state_db)
    yield Syncer(config, store, tt, Mock(spec=CalendarClient), clock=lambda: 1000)
    store.close()


def add_pair(store, index=1) -> tuple[Pair, CalEvent]:
    href = f"https://calendar.invalid/{index}.ics"
    event = CalEvent(href, f"uid{index}", "v1", 100, 200, "Meeting", 300)
    meta = {"t1": event.start, "t2": event.end, "ds": event.summary}
    pair = Pair(
        record_key=f"rec{index}",
        uid=event.uid,
        href=href,
        record_hash=record_hash(**meta),
        event_hash=event.hash,
        etag=event.etag,
        state=STATE_ACTIVE,
        meta=meta,
        updated_at=event.modified,
    )
    store.save_pair(pair)
    return pair, event


@pytest.mark.parametrize("include_record", [False, True])
def test_skipped_href_without_uid_keeps_pair_and_can_resume(syncer, include_record):
    pair, event = add_pair(syncer.store)
    record = {"key": pair.record_key, **pair.meta}
    if include_record:
        syncer.tt.records.return_value = [record]
    skip = SkipItem(event.href, None, "no-uid", "event has no UID")
    syncer.cal.changes.return_value = CalChanges([], set(), "first", True, [skip])

    report = syncer.sync_once()

    assert report.skipped == 1
    assert not report.errors and not report.hidden_records
    syncer.tt.put_records.assert_not_called()
    assert syncer.store.active_pairs() == [pair]
    (row,) = syncer.store.list_skips()
    assert (row["href"], row["uid"], row["reason"]) == (event.href, None, "no-uid")

    fixed = replace(event, summary="Rescheduled", etag="v2")
    syncer.cal.changes.return_value = CalChanges([fixed], set(), "second", False)
    syncer.tt.records.return_value = []
    report = syncer.sync_once()

    assert report.updated_records == 1 and not report.errors
    assert not report.created_records and not report.created_events
    syncer.tt.put_records.assert_called_once_with(
        [dict(record, ds=fixed.summary, mt=1000)]
    )
    (updated,) = syncer.store.active_pairs()
    assert updated.record_key == pair.record_key
    assert updated.uid == event.uid and updated.href == event.href
    assert not syncer.store.list_skips()


@pytest.mark.parametrize("full", [True, False])
@pytest.mark.parametrize("ds", ["Rescheduled", "HIDDEN Meeting"])
def test_record_changes_do_not_modify_a_skipped_event(syncer, full, ds):
    pair, event = add_pair(syncer.store)
    syncer.tt.records.return_value = [
        {"key": pair.record_key, **pair.meta, "ds": ds, "mt": 400}
    ]
    skip = SkipItem(event.href, None, "no-uid", "event has no UID")
    syncer.cal.changes.return_value = CalChanges([], set(), "next", full, [skip])
    syncer.cal.update_event.return_value = replace(event, summary=ds)

    report = syncer.sync_once()

    syncer.cal.update_event.assert_not_called()
    syncer.cal.delete_event.assert_not_called()
    syncer.tt.put_records.assert_not_called()
    assert syncer.store.active_pairs() == [pair]
    assert report.skipped == 1 and not report.errors


def test_many_skips_are_not_a_mass_deletion(syncer):
    reasons = [
        ("all-day", "date only"),
        ("recurring", "RRULE"),
        ("recurring", "RECURRENCE-ID"),
        ("cancelled", "STATUS:CANCELLED"),
        ("invalid-ical", "invalid payload"),
    ]
    skips = []
    for index, (reason, detail) in enumerate(reasons):
        _, event = add_pair(syncer.store, index)
        skips.append(SkipItem(event.href, event.uid, reason, detail))
    syncer.cal.changes.return_value = CalChanges([], set(), "first", True, skips)

    report = syncer.sync_once()

    assert report.skipped == len(skips)
    assert len(syncer.store.active_pairs()) == len(skips)
    assert not report.errors and not report.hidden_records
    syncer.tt.put_records.assert_not_called()

    syncer.cal.changes.return_value = CalChanges([], set(), "second", True)
    with pytest.raises(SyncError, match="refusing to hide records"):
        syncer.sync_once()


@pytest.mark.parametrize(
    "full, explicit, hidden",
    [(True, False, True), (False, False, False), (False, True, True)],
)
def test_missing_and_deleted_events(syncer, full, explicit, hidden):
    pair, event = add_pair(syncer.store)
    _, supported = add_pair(syncer.store, 2)
    _, skipped = add_pair(syncer.store, 3)
    skip = SkipItem(skipped.href, skipped.uid, "all-day", "date only")
    deleted = {event.href} if explicit else set()
    syncer.cal.changes.return_value = CalChanges(
        [supported], deleted, "new", full, [skip]
    )

    report = syncer.sync_once()

    assert report.hidden_records == int(hidden)
    assert {supported.uid, skipped.uid} <= {p.uid for p in syncer.store.active_pairs()}
    if hidden:
        record = {"key": pair.record_key, **pair.meta}
        syncer.tt.put_records.assert_called_once_with(
            [dict(record, ds="HIDDEN Meeting", mt=1000)]
        )
        assert syncer.store.pair_for_uid(event.uid).state == STATE_TOMBSTONE_EVENT
    else:
        syncer.tt.put_records.assert_not_called()
