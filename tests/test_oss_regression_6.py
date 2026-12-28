from contextlib import closing

import pytest

from ttcal import cli
from ttcal.calapi import CalChanges, CalEvent
from ttcal.config import Config
from ttcal.store import STATE_TOMBSTONE_RECORD, Pair, Store
from ttcal.sync import CURSOR_CAL, CURSOR_TT
from ttcal.ttapi import Updates


def state_files(directory):
    files = {}
    for path in directory.iterdir():
        stat = path.stat()
        files[path.name] = (path.read_bytes(), stat.st_mtime_ns, stat.st_mode)
    return files


@pytest.mark.parametrize("state", ["fresh", "closed", "wal"])
def test_sync_preview(tmp_path, monkeypatch, capsys, state):
    path = tmp_path / "nested" / "state.db"
    config = Config("tt", None, None, None, "cal", "user", "pw", state_db=path)
    monkeypatch.setattr(cli, "load_config", lambda _: config)
    records = [
        dict(key="new", t1=100, t2=200, ds="work", mt=1),
        dict(key="old", t1=100, t2=200, ds="HIDDEN changed", mt=2),
    ]

    # Only reads are implemented, so any remote mutation fails the test.
    class Calendar:
        def open_calendar(self, create):
            assert not create

        def changes(self, token):
            assert token == (None if state == "fresh" else "saved")
            event = CalEvent("/new", "new", None, 100, 200, "meeting", 1)
            return CalChanges([event], set(), "next", True)

    class Tracker:
        def updates(self, since):
            return Updates(3, False, records, [])

        def records(self, start, end):
            return records

    monkeypatch.setattr(cli, "CalendarClient", lambda *args: Calendar())
    monkeypatch.setattr(cli, "TimeTaggerClient", lambda *args, **kwargs: Tracker())

    def preview():
        assert cli.main(["sync", "--dry-run"]) == 0
        output = capsys.readouterr().out
        assert "would create event for record new" in output
        assert "would create record for event /new" in output

    if state == "fresh":
        preview()
        assert not path.parent.exists()
        return

    with closing(Store(path)) as store:
        store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        pair = Pair(
            "old", "uid", None, "before", "hash", None, STATE_TOMBSTONE_RECORD, {}, 1
        )
        store.save_pair(pair)
        store.set_cursor(CURSOR_CAL, "saved")
        store.set_cursor(CURSOR_TT, "1")
        store.set_cursor(cli.LAST_SYNC, "1")
        store.add_skip("/bad", None, "unsupported", "")
        store.add_conflict("old", "uid", "record", None, None)
        if state == "closed":
            store.close()
        before = state_files(path.parent)
        if state == "wal":
            assert before["state.db-wal"][0]
        preview()
        assert state_files(path.parent) == before

    with closing(Store(path)) as reopened:
        assert reopened.pair_for_record("old") == pair
