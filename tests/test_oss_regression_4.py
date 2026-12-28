import sqlite3
from types import SimpleNamespace

import pytest

from ttcal import cli
from ttcal.calapi import CalChanges, CalEvent
from ttcal.store import Store
from ttcal.sync import Syncer


@pytest.fixture
def mirror(tmp_path, monkeypatch):
    path = tmp_path / "pairs.db"
    config = SimpleNamespace(backfill_days=1, log_level="INFO", dry_run=False)
    records, events = [], []
    tt = SimpleNamespace(
        records=lambda start, end: records,
        updates=lambda now: SimpleNamespace(server_time=now),
    )
    cal = SimpleNamespace(
        changes=lambda token: CalChanges(events, set(), None, True),
        open_calendar=lambda create=False: None,
    )
    monkeypatch.setattr(cli, "_config", lambda args: config)
    monkeypatch.setattr(cli, "_open", lambda cfg: (Store(path), tt, cal))

    def rebuild(keys, uids):
        records[:] = [dict(key=k, t1=10, t2=70, ds=k[0]) for k in keys]
        events[:] = [CalEvent("/" + u, u, None, 10, 10, " " + u[0], 0) for u in uids]
        return cli.main(["repair", "--rebuild"])

    store = Store(path)
    yield rebuild, store, Syncer(config, store, tt, cal)
    store.close()


@pytest.mark.parametrize("nr, ne", [(2, 2), (1, 2), (2, 1), (2, 3)])
def test_ambiguous_rebuild(mirror, capsys, nr, ne):
    rebuild, store, _ = mirror
    keys = ["ar1", "ar2"][:nr]
    uids = ["au1", "au2", "au3"][:ne]
    result = rebuild(["b", *keys], ["b", *uids])
    assert store.all_pairs() == []
    assert result != 0
    output = capsys.readouterr().out
    assert "ambiguous" in output and "rebuilt 0" in output and "sync" in output
    assert all(item in output for item in keys + uids)


def test_rebuild_and_sync(mirror, capsys):
    rebuild, store, syncer = mirror
    assert rebuild(["ar", "b"], ["au", "c"]) == 0
    output = capsys.readouterr().out
    assert "rebuilt 1" in output and "unmatched" in output
    assert rebuild(["ar"], ["au"]) == 0
    assert [(p.record_key, p.uid) for p in store.all_pairs()] == [("ar", "au")]
    report = syncer.sync_once()
    assert report.unchanged == 1 and not report.errors


def test_existing_pair_conflict(mirror):
    rebuild, store, _ = mirror
    assert rebuild(["ar"], ["au"]) == 0
    assert rebuild(["b", "ar"], ["b", "ax"]) != 0
    assert [(p.record_key, p.uid) for p in store.all_pairs()] == [("ar", "au")]


def test_rebuild_rollback(mirror):
    rebuild, store, _ = mirror
    store.db.execute(
        "CREATE TRIGGER fail BEFORE INSERT ON pairs WHEN NEW.uid = 'b' "
        "BEGIN SELECT RAISE(ABORT, 'injected'); END"
    )
    with pytest.raises(sqlite3.IntegrityError):
        rebuild(["a", "b"], ["a", "b"])
    assert store.all_pairs() == []
