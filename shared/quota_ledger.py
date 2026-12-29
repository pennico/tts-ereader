"""Quota ledger: persistent per-run record of API requests and tokens.

AGENTIC_WORK_STANDARDS: every run that spends quota updates the ledger.
gemini_readaloud appends one entry per run (issue #25); wrappers read the
day totals to report spend in notifications.

Ledger format (JSON, append-only list of run entries):

    {"runs": [
        {"date": "2026-10-06", "model": "gemini-3.8-flash-tts",
         "run_id": "2026-10-06T02:30:01", "requests": 12, "tokens": 8451}
    ]}

Engines that bill by characters (Mistral) add "chars": the
characters the provider billed in that run (its
x-ratelimit-input-characters-query-cost header). Entries without it count
as 0 characters. char_totals() sums them over a day or a month, for the
nightly and monthly character caps of book-daily.sh. put_entry() keeps one
entry per run up to date after every bought take, so a run that is killed
still has its characters in the ledger.

Writes hold an exclusive lock (<ledger>.lock) and go through a unique
temporary file. A ledger that cannot be read is moved aside
(<ledger>.corrupt-<time>) before a write, never overwritten; char_totals()
refuses to count it (a cap must not see "nothing spent").
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import tempfile
import time
from pathlib import Path


class LedgerError(ValueError):
    """The ledger file exists but cannot be read as a ledger."""


def _parse(path: Path) -> dict:
    if not path.exists():
        return {"runs": []}
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise LedgerError(f"{path}: not a readable quota ledger ({e})") from e
    if not isinstance(data, dict) or not isinstance(data.get("runs"), list):
        raise LedgerError(f"{path}: not a quota ledger (no runs list)")
    return data


def _load(path: Path) -> dict:
    """Lenient read (request totals of the Gemini path): unreadable = empty."""
    try:
        return _parse(path)
    except LedgerError:
        return {"runs": []}


@contextlib.contextmanager
def _locked(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _load_for_write(path: Path) -> dict:
    try:
        return _parse(path)
    except LedgerError:
        path.replace(path.with_name(f"{path.name}.corrupt-{time.strftime('%Y%m%dT%H%M%S')}"))
        return {"runs": []}


def _write(path: Path, data: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(data, indent=2) + "\n")
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _entry(model, run_id, requests, tokens, date, chars) -> dict:
    entry = {
        "date": date or time.strftime("%Y-%m-%d"),
        "model": model,
        "run_id": run_id,
        "requests": int(requests),
        "tokens": int(tokens),
    }
    if chars is not None:
        entry["chars"] = int(chars)
    return entry


def add_entry(
    ledger_path,
    *,
    model: str,
    run_id: str,
    requests: int,
    tokens: int,
    date: str | None = None,
    chars: int | None = None,
) -> dict:
    """Append one run entry; returns the entry written. chars (billed
    characters) is written only when given, so Gemini entries keep their
    shape."""
    path = Path(ledger_path)
    entry = _entry(model, run_id, requests, tokens, date, chars)
    with _locked(path):
        data = _load_for_write(path)
        data["runs"].append(entry)
        _write(path, data)
    return entry


def put_entry(
    ledger_path,
    *,
    model: str,
    run_id: str,
    requests: int,
    tokens: int,
    date: str | None = None,
    chars: int | None = None,
) -> dict:
    """Write this run's entry for this model: the existing entry with the
    same run_id and model is replaced (its date kept), else one is added.
    Called after every bought take with the run's totals so far."""
    path = Path(ledger_path)
    entry = _entry(model, run_id, requests, tokens, date, chars)
    with _locked(path):
        data = _load_for_write(path)
        for i, run in enumerate(data["runs"]):
            if run.get("run_id") == run_id and run.get("model") == model:
                entry["date"] = run.get("date", entry["date"])
                data["runs"][i] = entry
                break
        else:
            data["runs"].append(entry)
        _write(path, data)
    return entry


def day_totals(ledger_path, model: str | None = None, date: str | None = None) -> dict:
    """Sum requests/tokens over one day (optionally one model)."""
    data = _load(Path(ledger_path))
    date = date or time.strftime("%Y-%m-%d")
    totals = {"requests": 0, "tokens": 0}
    for run in data["runs"]:
        if run.get("date") != date:
            continue
        if model is not None and run.get("model") != model:
            continue
        totals["requests"] += run.get("requests", 0)
        totals["tokens"] += run.get("tokens", 0)
    return totals


def char_totals(ledger_path, model: str | None = None, date: str | None = None,
                month: str | None = None, model_prefix: str | None = None) -> dict:
    """Sum requests and billed characters over one day (date
    "YYYY-MM-DD", default today) or, with month ("YYYY-MM"), over that
    calendar month; optionally one model only, or every model whose name
    starts with model_prefix (a provider's account-wide total). Raises
    LedgerError when the ledger cannot be read."""
    data = _parse(Path(ledger_path))
    if month is None:
        date = date or time.strftime("%Y-%m-%d")
    totals = {"requests": 0, "chars": 0}
    for run in data["runs"]:
        day = str(run.get("date", ""))
        if month is not None:
            if not day.startswith(month + "-"):
                continue
        elif day != date:
            continue
        if model is not None and run.get("model") != model:
            continue
        if model_prefix is not None and not str(run.get("model", "")).startswith(model_prefix):
            continue
        totals["requests"] += int(run.get("requests", 0) or 0)
        totals["chars"] += int(run.get("chars", 0) or 0)
    return totals
