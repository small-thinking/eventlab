import json
import os
import stat
import sys
import types
from datetime import date, datetime, time, timedelta

import pytest

from eventlab.dataset import Dataset, Settlement, Snapshot
from eventlab.intrinsic import NY
from eventlab.jobs import TaskError
from eventlab.library import DatasetLibrary


def day_data(day: date, *, settled=False) -> Dataset:
    month = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()[day.month - 1]
    event = f"KXHIGHNY-{day.year % 100:02d}{month}{day.day:02d}"
    ticker = event + "-T60"
    opening = int(datetime.combine(day, time(9), NY).timestamp())
    closing = int(datetime.combine(day, time(23), NY).timestamp())
    snapshot = Snapshot(
        venue="kalshi",
        ticker=ticker,
        event=event,
        title="NYC high above 60?",
        category="Weather",
        rules="Central Park high temperature",
        created_at=opening,
        opens_at=opening,
        closes_at=closing,
        as_of=opening,
        yes_ask=0.5,
        no_ask=0.5,
        yes_size=10,
        no_size=10,
        volume=100,
    )
    outcomes = [Settlement(ticker=ticker, settled_at=closing + 60, outcome=1)] if settled else []
    return Dataset(name=day.isoformat(), snapshots=[snapshot], evidence=[], settlements=outcomes)


def provider(monkeypatch, *, empty=(), missing=(), refresh=None):
    calls = []
    refreshed = []

    def fetch_days(days, progress):
        calls.append(list(days))
        result = {}
        for day in days:
            progress(day)
            if day not in missing:
                result[day] = None if day in empty else day_data(day)
        return result

    def refresh_settlements(data):
        refreshed.append(data)
        return refresh(data) if refresh else data

    monkeypatch.setitem(
        sys.modules,
        "eventlab.history",
        types.SimpleNamespace(fetch_days=fetch_days, refresh_settlements=refresh_settlements),
    )
    return calls, refreshed


def yesterday():
    return datetime.now(NY).date() - timedelta(days=1)


def test_shifted_month_reuses_days_and_freezes_saved_sets(monkeypatch, tmp_path):
    calls, refreshed = provider(monkeypatch)
    library = DatasetLibrary(tmp_path / "datasets")
    end = yesterday() - timedelta(days=2)
    start = end - timedelta(days=29)
    progress = []
    first = library.build(start, end, "Original", lambda pct, stage: progress.append(pct))
    first_data = library.load(first["id"])
    second = library.build(
        start + timedelta(days=2),
        end + timedelta(days=2),
        "Shifted",
        lambda pct, stage: progress.append(pct),
    )
    assert sum(map(len, calls)) == 32
    assert calls[-1] == [end + timedelta(days=1), end + timedelta(days=2)]
    assert second["reused_days"] == 28 and second["fetched_days"] == 2
    assert first["market_count"] == second["market_count"] == 30
    assert first["no_signal"] == 30
    assert refreshed == []
    assert library.load(first["id"]) == first_data
    assert [item["id"] for item in library.list()] == [second["id"], first["id"]]
    assert first["id"].startswith("hist-") and first["id"] != second["id"]
    assert set(first) >= {
        "id",
        "label",
        "start",
        "end",
        "market_count",
        "settled",
        "created_at",
        "reused_days",
        "fetched_days",
        "kind",
        "deletable",
        "synthetic",
    }
    assert first["kind"] == "historical" and first["deletable"] and not first["synthetic"]
    assert progress[-1] == 100
    library.delete(first["id"])
    assert [item["id"] for item in library.list()] == [second["id"]]
    assert len(list(library.days.glob("*.json"))) == 32


def test_unresolved_old_day_refreshes_outcome_only_and_saved_set_stays_frozen(
    monkeypatch, tmp_path
):
    day = yesterday()
    calls, refreshed = provider(monkeypatch, refresh=lambda data: day_data(day, settled=True))
    library = DatasetLibrary(tmp_path / "datasets")
    first = library.build(day, day, "Before", lambda *_: None)
    cache = library.days / f"{day.isoformat()}.json"
    entry = json.loads(cache.read_text())
    entry["checked_on"] = "2000-01-01"
    cache.write_text(json.dumps(entry))
    second = library.build(day, day, "After", lambda *_: None)
    assert len(calls) == 1 and len(refreshed) == 1
    assert first["settled"] == 0 and second["settled"] == 1
    assert library.load(first["id"]).settlements == []
    assert len(library.load(second["id"]).settlements) == 1
    library.build(day, day, "Again", lambda *_: None)
    assert len(refreshed) == 1  # pending checks have a same-NY-day TTL


def test_empty_success_is_cached_but_missing_provider_key_is_not(monkeypatch, tmp_path):
    end = yesterday()
    start = end - timedelta(days=1)
    calls, _ = provider(monkeypatch, empty={start})
    library = DatasetLibrary(tmp_path / "datasets")
    meta = library.build(start, end, "Mixed", lambda *_: None)
    assert meta["empty_days"] == 1 and meta["market_count"] == 1
    again = library.build(start, end, "Again", lambda *_: None)
    assert again["fetched_days"] == 0 and len(calls) == 1
    provider(monkeypatch, missing={start})
    other = DatasetLibrary(tmp_path / "other")
    with pytest.raises(TaskError, match="unavailable"):
        other.build(start, end, "Failed", lambda *_: None)
    assert not (other.days / f"{start.isoformat()}.json").exists()


def test_progress_monotone_when_missing_day_precedes_reused_days(monkeypatch, tmp_path):
    provider(monkeypatch)
    library = DatasetLibrary(tmp_path / "datasets")
    end = yesterday()
    library.build(end - timedelta(days=1), end, "Two", lambda *_: None)
    values = []
    meta = library.build(
        end - timedelta(days=2), end, "Three", lambda pct, stage: values.append(pct)
    )
    assert meta["fetched_days"] == 1 and meta["reused_days"] == 2
    assert values == sorted(values) and values[-1] == 100


def test_interrupted_chunks_keep_successful_days_for_retry(monkeypatch, tmp_path):
    end = yesterday()
    start = end - timedelta(days=8)
    calls = []

    def intermittent(days, progress):
        calls.append(list(days))
        if len(calls) == 2:
            raise RuntimeError("upstream details must stay private")
        return {day: day_data(day) for day in days}

    monkeypatch.setitem(
        sys.modules,
        "eventlab.history",
        types.SimpleNamespace(fetch_days=intermittent, refresh_settlements=lambda data: data),
    )
    library = DatasetLibrary(tmp_path / "datasets")
    with pytest.raises(TaskError, match="provider is unavailable") as failure:
        library.build(start, end, "Interrupted", lambda *_: None)
    assert "upstream details" not in str(failure.value)
    assert len(list(library.days.glob("*.json"))) == 7
    retry = library.build(start, end, "Retry", lambda *_: None)
    assert retry["reused_days"] == 7 and retry["fetched_days"] == 2
    assert len(calls) == 3 and len(calls[-1]) == 2


def test_refresh_cannot_change_cached_market_inputs(monkeypatch, tmp_path):
    day = yesterday()
    library = DatasetLibrary(tmp_path / "datasets")
    provider(monkeypatch)
    library.build(day, day, "First", lambda *_: None)
    cache = library.days / f"{day.isoformat()}.json"
    entry = json.loads(cache.read_text())
    entry["checked_on"] = "2000-01-01"
    cache.write_text(json.dumps(entry))

    def bad_refresh(data):
        changed = data.snapshots[0].model_copy(update={"yes_ask": 0.2})
        return data.model_copy(update={"snapshots": [changed]})

    provider(monkeypatch, refresh=bad_refresh)
    with pytest.raises(TaskError, match="changed frozen market history"):
        library.build(day, day, "Bad", lambda *_: None)
    assert len(library.list()) == 1
    assert json.loads(cache.read_text())["dataset"]["snapshots"][0]["yes_ask"] == 0.5


def test_ranges_identifiers_permissions_symlinks_and_build_lock(monkeypatch, tmp_path):
    provider(monkeypatch)
    library = DatasetLibrary(tmp_path / "datasets")
    end = yesterday()
    for start, finish in [
        (end + timedelta(days=2), end + timedelta(days=2)),
        (end - timedelta(days=91), end),
        (end, end - timedelta(days=1)),
    ]:
        with pytest.raises(TaskError):
            library.build(start, finish, "Bad", lambda *_: None)
    with pytest.raises(TaskError):
        library.load("../hist-" + "0" * 32)
    with pytest.raises(TaskError):
        library.delete("hist-" + "0" * 32 + "/../../")
    meta = library.build(end, end, "One", lambda *_: None)
    saved = library.sets / f"{meta['id']}.json"
    assert stat.S_IMODE(library.root.stat().st_mode) == 0o700
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600
    (library.sets / ".writing-incomplete.json").write_text("partial")
    assert len(library.list()) == 1
    alias = tmp_path / "alias"
    alias.symlink_to(library.root, target_is_directory=True)
    with pytest.raises(TaskError, match="symlink"):
        DatasetLibrary(alias)
    linked = library.sets / ("hist-" + "1" * 32 + ".json")
    linked.symlink_to(saved)
    with pytest.raises(TaskError):
        library.list()
    with pytest.raises(TaskError):
        library.load("hist-" + "1" * 32)
    linked.unlink()
    descriptor = library._lock()
    try:
        with pytest.raises(TaskError, match="in progress"):
            DatasetLibrary(library.root).build(end, end, "Locked", lambda *_: None)
    finally:
        import fcntl

        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def test_cache_uses_ny_open_day_not_event_day():
    from eventlab.library import _validate_day

    opened = date(2026, 11, 30)
    event = "KXHIGHNY-26DEC01"
    data = day_data(opened)
    future = data.snapshots[0].model_copy(update={"event": event, "ticker": event + "-T60"})
    archive = data.model_copy(update={"snapshots": [future]})
    _validate_day(archive, opened)
    with pytest.raises(TaskError, match="unrelated"):
        _validate_day(archive, date(2026, 12, 1))


def test_today_is_refetched_and_never_cached(monkeypatch, tmp_path):
    today = datetime.now(NY).date()
    calls, _ = provider(monkeypatch, empty={today})
    library = DatasetLibrary(tmp_path / "datasets")
    yesterday_day = today - timedelta(days=1)
    first = library.build(yesterday_day, today, "First", lambda *_: None)
    assert first["provisional_days"] == first["omitted_days"] == 1
    assert first["empty_days"] == 1
    assert not (library.days / f"{today.isoformat()}.json").exists()
    first_data = library.load(first["id"])

    provider(monkeypatch, empty={today})
    second = library.build(yesterday_day, today, "Second", lambda *_: None)
    assert second["reused_days"] == 1 and second["fetched_days"] == 1
    assert len(calls) == 1
    assert library.load(first["id"]) == first_data


def test_91_inclusive_days_are_allowed(monkeypatch, tmp_path):
    today = datetime.now(NY).date()
    provider(monkeypatch, empty={today})
    library = DatasetLibrary(tmp_path / "datasets")
    meta = library.build(today - timedelta(days=90), today, "Full range", lambda *_: None)
    assert meta["market_count"] == 90
    assert meta["fetched_days"] == 91
    assert meta["omitted_days"] == 1


def test_today_rejects_future_market_data(monkeypatch, tmp_path):
    today = datetime.now(NY).date()
    future = day_data(today)
    future_at = int(datetime.now(NY).timestamp()) + 60
    future = future.model_copy(
        update={
            "snapshots": [
                future.snapshots[0].model_copy(
                    update={
                        "created_at": future_at - 60,
                        "opens_at": future_at - 60,
                        "as_of": future_at,
                        "closes_at": future_at + 3600,
                    }
                )
            ]
        }
    )

    def fetch_days(days, progress):
        for day in days:
            progress(day)
        return {today: future}

    monkeypatch.setitem(
        sys.modules,
        "eventlab.history",
        types.SimpleNamespace(fetch_days=fetch_days, refresh_settlements=lambda data: data),
    )
    library = DatasetLibrary(tmp_path / "datasets")
    with pytest.raises(TaskError, match="future market data"):
        library.build(today, today, "Future", lambda *_: None)
    assert not (library.days / f"{today.isoformat()}.json").exists()
    assert library.list() == []
