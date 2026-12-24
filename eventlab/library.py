"""Local, incremental KXHIGHNY history archive with frozen named datasets."""

from __future__ import annotations

import fcntl
import importlib
import json
import os
import re
import tempfile
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable

from .dataset import Dataset
from .intrinsic import NY
from .jobs import TaskError

_ID = re.compile(r"hist-[0-9a-f]{32}\Z")


def _safe_directory(path: Path) -> None:
    if path.is_symlink():
        raise TaskError("Dataset folder cannot be a symlink.")
    if path.exists() and not path.is_dir():
        raise TaskError("Dataset folder must be a directory.")
    # Keep pre-existing user-selected roots intact. New folders are owner-only.
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise TaskError("Dataset folder cannot be a symlink.")


def _atomic_json(path: Path, value: dict) -> None:
    if path.is_symlink():
        raise TaskError("Dataset file cannot be a symlink.")
    handle, temporary = tempfile.mkstemp(prefix=".writing-", suffix=".json", dir=path.parent)
    try:
        os.fchmod(handle, 0o600)
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _read_json(path: Path) -> dict:
    if path.is_symlink() or not path.is_file():
        raise TaskError("Dataset file is missing or linked.")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise TaskError("Dataset file is damaged.") from exc
    if not isinstance(value, dict):
        raise TaskError("Dataset file is damaged.")
    return value


def _dataset(value: object) -> Dataset:
    try:
        return Dataset.model_validate(value.model_dump() if isinstance(value, Dataset) else value)
    except (TypeError, ValueError) as exc:
        raise TaskError("Cached history failed validation.") from exc


def _validate_day(data: Dataset, day: date) -> None:
    # A contract can open the day before the date encoded in the event ticker.
    if any(
        row.venue != "kalshi"
        or datetime.fromtimestamp(row.opens_at, NY).date() != day
        or not re.fullmatch(r"KXHIGHNY-\d{2}[A-Z]{3}\d{2}", row.event)
        or not row.ticker.startswith(row.event + "-")
        for row in data.snapshots
    ):
        raise TaskError(f"History for {day.isoformat()} contains unrelated markets.")
    tickers = {row.ticker for row in data.snapshots}
    if any(row.event not in tickers for row in data.evidence):
        raise TaskError(f"History for {day.isoformat()} has unmatched evidence.")


def _settlement_only(old: Dataset, new: Dataset) -> None:
    if old.name != new.name or old.snapshots != new.snapshots or old.evidence != new.evidence:
        raise TaskError("Settlement refresh changed frozen market history.")
    prior = {row.ticker: row for row in old.settlements}
    latest = {row.ticker: row for row in new.settlements}
    if any(latest.get(ticker) != row for ticker, row in prior.items()):
        raise TaskError("Settlement refresh changed an existing outcome.")


class DatasetLibrary:
    def __init__(self, root: Path):
        self.root = Path(root)
        _safe_directory(self.root)
        self.days = self.root / "days"
        self.sets = self.root / "sets"
        _safe_directory(self.days)
        _safe_directory(self.sets)
        self.lock_path = self.root / ".build.lock"

    def _lock(self):
        flags = os.O_CREAT | os.O_RDWR
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            descriptor = os.open(self.lock_path, flags, 0o600)
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError) as exc:
            if "descriptor" in locals():
                os.close(descriptor)
            raise TaskError("Another historical dataset build is in progress.") from exc
        return descriptor

    def build(
        self, start: date, end: date, name: str, progress: Callable[[int, str], None]
    ) -> dict:
        if type(start) is not date or type(end) is not date or start > end:
            raise TaskError("Choose a valid inclusive New York date range.")
        today = datetime.now(NY).date()
        count = (end - start).days + 1
        if count < 1 or count > 91 or end > today:
            raise TaskError("Choose 1–91 inclusive New York days through today.")
        if not isinstance(name, str) or len(name) > 80:
            raise TaskError("Dataset name must be at most 80 characters.")
        label = name.strip() or f"KXHIGHNY {start.isoformat()} to {end.isoformat()}"
        if not callable(progress):
            raise TaskError("A progress callback is required.")
        descriptor = self._lock()
        try:
            return self._build_locked(start, end, label, count, progress)
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    def _build_locked(self, start, end, label, count, progress):
        try:
            history = importlib.import_module("eventlab.history")
        except ImportError as exc:
            raise TaskError("Historical provider is unavailable.") from exc
        dates = [start + timedelta(days=index) for index in range(count)]
        today = datetime.now(NY).date()
        cached: dict[date, Dataset | None] = {}
        missing: list[date] = []
        reused = 0
        last_percent = 0

        def report(percent: int, stage: str) -> None:
            nonlocal last_percent
            last_percent = max(last_percent, percent)
            progress(last_percent, stage)

        report(0, "Checking local history")
        for index, day in enumerate(dates):
            path = self.days / f"{day.isoformat()}.json"
            if day == today:
                # Ignore any existing entry; today's listing and candles can still change.
                missing.append(day)
                continue
            if not path.exists() and not path.is_symlink():
                missing.append(day)
                continue
            entry = _read_json(path)
            if entry.get("day") != day.isoformat():
                raise TaskError("Cached history has the wrong date.")
            if entry.get("empty") is True and entry.get("dataset") is None:
                cached[day] = None
                reused += 1
                report(int(70 * (index + 1) / count), f"Reusing {day.isoformat()}")
                continue
            if "empty" in entry:
                raise TaskError("Cached empty-day marker is damaged.")
            data = _dataset(entry.get("dataset"))
            _validate_day(data, day)
            reused += 1
            unresolved = len({row.ticker for row in data.snapshots}) > len(data.settlements)
            if unresolved and entry.get("checked_on") != today.isoformat():
                try:
                    refreshed = _dataset(history.refresh_settlements(data))
                except TaskError:
                    raise
                except Exception as exc:
                    raise TaskError("Settlement refresh is unavailable; retry later.") from exc
                _settlement_only(data, refreshed)
                _validate_day(refreshed, day)
                data = refreshed
                _atomic_json(
                    path,
                    {
                        "day": day.isoformat(),
                        "checked_on": today.isoformat(),
                        "dataset": data.model_dump(),
                    },
                )
            cached[day] = data
            report(int(70 * (index + 1) / count), f"Reusing {day.isoformat()}")
        if missing:
            for offset in range(0, len(missing), 7):
                chunk = missing[offset : offset + 7]
                try:
                    fetched = history.fetch_days(
                        chunk,
                        lambda day: report(
                            5 + int(75 * (dates.index(day) + 1) / count),
                            f"Fetching {day.isoformat()}",
                        ),
                    )
                except Exception as exc:
                    raise TaskError("Historical provider is unavailable; retry later.") from exc
                if not isinstance(fetched, dict):
                    raise TaskError("Historical provider returned an invalid batch.")
                for day in chunk:
                    if day not in fetched:
                        raise TaskError(f"History unavailable for {day.isoformat()}; retry later.")
                    raw = fetched[day]
                    if raw is None:
                        cached[day] = None
                        entry = {
                            "day": day.isoformat(),
                            "checked_on": today.isoformat(),
                            "empty": True,
                            "dataset": None,
                        }
                    else:
                        data = _dataset(raw)
                        _validate_day(data, day)
                        if day == today:
                            now = int(time.time())
                            if any(row.as_of > now for row in data.snapshots) or any(
                                row.settled_at > now for row in data.settlements
                            ):
                                raise TaskError("Today's history includes future market data.")
                        cached[day] = data
                        entry = {
                            "day": day.isoformat(),
                            "checked_on": today.isoformat(),
                            "dataset": data.model_dump(),
                        }
                    if day != today:
                        _atomic_json(self.days / f"{day.isoformat()}.json", entry)
                    report(
                        5 + int(75 * (dates.index(day) + 1) / count),
                        f"{'Fetched' if day == today else 'Cached'} {day.isoformat()}",
                    )
        report(85, "Assembling immutable dataset")
        populated = [cached[day] for day in dates if cached[day] is not None]
        if not populated:
            if start == today:
                raise TaskError(
                    "Today's NYC markets have no eligible decision quotes yet. Include earlier dates or retry later."
                )
            raise TaskError("No KXHIGHNY markets were found in this date range.")
        try:
            merged = Dataset(
                name=label,
                snapshots=[row for data in populated for row in data.snapshots],
                evidence=[row for data in populated for row in data.evidence],
                settlements=[row for data in populated for row in data.settlements],
            )
        except ValueError as exc:
            raise TaskError("Historical days cannot be combined safely.") from exc
        tickers = {row.ticker for row in merged.snapshots}
        identifier = "hist-" + uuid.uuid4().hex
        while (self.sets / f"{identifier}.json").exists():
            identifier = "hist-" + uuid.uuid4().hex
        metadata = {
            "id": identifier,
            "label": label,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "market_count": len(tickers),
            "settled": len(merged.settlements),
            "created_at": int(time.time()),
            "reused_days": reused,
            "fetched_days": len(missing),
            "kind": "historical",
            "deletable": True,
            "synthetic": False,
            "no_signal": len(tickers - {row.event for row in merged.evidence}),
            "empty_days": count - len(populated),
            "provisional_days": int(today in dates),
            "omitted_days": int(today in dates and cached[today] is None),
        }
        _atomic_json(
            self.sets / f"{identifier}.json", {"metadata": metadata, "dataset": merged.model_dump()}
        )
        report(100, "Completed")
        return metadata

    def list(self) -> list[dict]:
        files = []
        for path in self.sets.iterdir():
            if (
                path.name.startswith(".writing-")
                and path.name.endswith(".json")
                and path.is_file()
                and not path.is_symlink()
            ):
                continue
            if path.name == ".DS_Store" and path.is_file() and not path.is_symlink():
                continue
            if (
                path.is_symlink()
                or not path.is_file()
                or not _ID.fullmatch(path.stem)
                or path.suffix != ".json"
            ):
                raise TaskError("Dataset library contains an unexpected entry.")
            files.append(path)
        files.sort(key=lambda path: path.stat().st_mtime_ns, reverse=True)
        result = []
        for path in files:
            item = _read_json(path)
            meta = item.get("metadata")
            if not isinstance(meta, dict) or meta.get("id") != path.stem:
                raise TaskError("Dataset metadata is damaged.")
            result.append(dict(meta))
        return result

    def load(self, identifier: str) -> Dataset:
        path = self._set_path(identifier)
        entry = _read_json(path)
        if not isinstance(entry.get("metadata"), dict) or entry["metadata"].get("id") != identifier:
            raise TaskError("Dataset metadata is damaged.")
        return _dataset(entry.get("dataset"))

    def delete(self, identifier: str) -> None:
        path = self._set_path(identifier)
        if path.is_symlink() or not path.is_file():
            raise TaskError("Dataset does not exist.")
        path.unlink()

    def _set_path(self, identifier: str) -> Path:
        if not isinstance(identifier, str) or not _ID.fullmatch(identifier):
            raise TaskError("Invalid dataset identifier.")
        return self.sets / f"{identifier}.json"
