"""Disk cache for prices and tickers.

Single parquet file `cache/prices.parquet` (date index, ticker columns) plus a
sibling `prices_meta.json` recording coverage. On every call we compute the
delta between requested and cached coverage and fetch only what's missing.

Tickers list is cached separately at `cache/tickers.json` with a 24h TTL.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import pandas as pd

CACHE_DIR = Path("./cache")
PRICES_PARQUET = CACHE_DIR / "prices.parquet"
PRICES_META = CACHE_DIR / "prices_meta.json"
TICKERS_JSON = CACHE_DIR / "tickers.json"
SP500_META_JSON = CACHE_DIR / "sp500_meta.json"
SP500_CHANGES_JSON = CACHE_DIR / "sp500_changes.json"

TICKERS_TTL_HOURS = 24
TAIL_REFETCH_DAYS = 2     # how many days at the tail to re-pull when the cache is stale
TAIL_FRESH_HOURS = 6      # skip the tail refetch when the cache was written this recently

# Split / adjustment-basis discontinuity detection.
# yfinance auto_adjust rebases the WHOLE adjusted-close history to each fetch's
# end date. When a freshly-fetched delta is stitched onto an older cached
# segment across a stock split, the two segments sit on different bases and
# leave a spurious overnight jump. A real one-day move for an index constituent
# essentially never crosses these bounds, but split ratios do (2:1 -> 0.5,
# 3:2 -> 0.67, 1:3 reverse -> ~3.0).
SPLIT_JUMP_HI = 1.40
SPLIT_JUMP_LO = 0.72

# A ticker whose last bar sits more than this many calendar days before the
# frame's last bar has a hole at the tail. The meta stores one end date for the
# whole frame, so a fetch that returns new bars for a few tickers only moves that
# end for all of them, and the range-based delta never asks for the rest again.
# 5 days keeps a normal 1-bar benchmark lag and a long weekend out. The gap fill
# in get_prices_cached allows no lag at all.
LAG_TOLERANCE_DAYS = 5
# A lagging ticker is re-requested at most once per this window. A delisted name
# or a Yahoo outage must not cost a fetch on every call.
LAG_RETRY_HOURS = 6

# An optional ticker that Yahoo left out is not asked for again before this. The
# short wait is for a fetch that returned nothing at all, which can be an outage.
NO_DATA_RETRY_DAYS = 7
NO_DATA_RETRY_HOURS_EMPTY = 6

# yfinance collects download results in module globals, so 2 downloads at once
# lose each other's tickers. The lock also stops a request from saving over
# bars that another request wrote after this one read the cache.
_FETCH_LOCK = threading.Lock()

# Yahoo serves the bar of a session that is still open, and its close then
# changes until the session ends. Such a bar must never reach the cache: the
# ledger would store a mid-session price for good. A bar counts as final once
# New York time passes this hour. Early-close days only wait a little longer.
SESSION_TZ = "America/New_York"
SESSION_SETTLED_HOUR = 16.5


def _now_session() -> pd.Timestamp:
    return pd.Timestamp.now(tz=SESSION_TZ)


def first_unsettled_day(now: pd.Timestamp | None = None) -> pd.Timestamp:
    """The first date whose bar can still change: today in New York until the
    session settles, tomorrow after that."""
    now = _now_session() if now is None else now
    day = pd.Timestamp(now.date())
    settled = now.hour + now.minute / 60 >= SESSION_SETTLED_HOUR
    return day + timedelta(days=1) if settled else day


def drop_unsettled(prices: pd.DataFrame, now: pd.Timestamp | None = None) -> pd.DataFrame:
    return prices.loc[prices.index < first_unsettled_day(now)]


def _settled(fetcher: Callable[[list[str], str, str], pd.DataFrame]):
    return lambda tickers, start, end: drop_unsettled(fetcher(tickers, start, end))


# ---------- tickers ----------

def load_tickers(stale_ok: bool = False) -> list[str] | None:
    """Cached membership list, or None past the TTL.

    ``stale_ok=True`` ignores the TTL and returns whatever is on disk. That is
    the airgap fallback: a list scraped weeks ago is a small, disclosable drift
    in what the strategy ranks, whereas a failed Wikipedia call with a perfectly
    usable price cache on disk is an outage. The default reproduces the previous
    behaviour exactly.
    """
    if not TICKERS_JSON.exists():
        return None
    try:
        blob = json.loads(TICKERS_JSON.read_text())
    except (json.JSONDecodeError, OSError):
        return None
    tickers = blob.get("tickers")
    if not tickers:
        return None
    if stale_ok:
        return tickers
    try:
        fetched = datetime.fromisoformat(blob["fetched_at"])
    except (KeyError, TypeError, ValueError):
        return None
    if datetime.now(timezone.utc) - fetched > timedelta(hours=TICKERS_TTL_HOURS):
        return None
    return tickers


def save_tickers(tickers: list[str]) -> None:
    CACHE_DIR.mkdir(exist_ok=True)
    TICKERS_JSON.write_text(json.dumps({
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "tickers": tickers,
    }))


# ---------- S&P 500 metadata (company name, GICS sector) ----------

def load_metadata() -> dict[str, dict] | None:
    if not SP500_META_JSON.exists():
        return None
    try:
        blob = json.loads(SP500_META_JSON.read_text())
    except (json.JSONDecodeError, OSError):
        return None
    fetched = datetime.fromisoformat(blob["fetched_at"])
    if datetime.now(timezone.utc) - fetched > timedelta(hours=TICKERS_TTL_HOURS):
        return None
    return blob["metadata"]


def save_metadata(metadata: dict[str, dict]) -> None:
    CACHE_DIR.mkdir(exist_ok=True)
    SP500_META_JSON.write_text(json.dumps({
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "metadata": metadata,
    }))


# ---------- S&P 500 index changes (point-in-time membership) ----------

def load_changes(any_age: bool = False) -> dict | None:
    """``{fetched_at, changes, dropped}`` from disk, or None past the TTL unless
    ``any_age``."""
    if not SP500_CHANGES_JSON.exists():
        return None
    try:
        blob = json.loads(SP500_CHANGES_JSON.read_text())
        fetched = datetime.fromisoformat(blob["fetched_at"])
        if "removed_name" not in blob["changes"][0]:
            return None
    except (json.JSONDecodeError, OSError, LookupError, TypeError, ValueError):
        return None
    if not any_age and datetime.now(timezone.utc) - fetched > timedelta(hours=TICKERS_TTL_HOURS):
        return None
    return blob


def save_changes(changes: list[dict], dropped: int = 0) -> dict:
    CACHE_DIR.mkdir(exist_ok=True)
    blob = {
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "changes": changes,
        "dropped": dropped,
    }
    text = json.dumps(blob)
    atomic_write(SP500_CHANGES_JSON, lambda p: p.write_text(text))
    return blob


# ---------- prices ----------

def _load_meta() -> dict | None:
    if not PRICES_META.exists() or not PRICES_PARQUET.exists():
        return None
    try:
        return json.loads(PRICES_META.read_text())
    except (json.JSONDecodeError, OSError):
        return None


def atomic_write(dest: Path, write: Callable[[Path], None]) -> None:
    """Write via a temp file in the same directory, then atomically replace
    ``dest``. A crash, a full disk, or a second process writing concurrently can
    then only ever leave ``dest`` as the complete old file or the complete new
    one — never the half-written, unreadable mix that yfinance-driven delta
    saves used to produce (corrupt parquet page headers). ``mkstemp`` gives
    every call a unique scratch file, so two requests saving at once (FastAPI
    runs sync endpoints in a threadpool) can't interleave into a shared temp."""
    fd, tmp_name = tempfile.mkstemp(dir=str(dest.parent), prefix=dest.name + ".", suffix=".tmp")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        write(tmp)
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            tmp.unlink()


# Public since the ledger writes through it too; the private name stays as an
# alias so no existing call site or test moves.
_atomic_write = atomic_write


_NOTES = ("lag_checked", "no_data", "short_head")


def _save(prices: pd.DataFrame, fetched_at: str | None = None,
          **notes: dict[str, str]) -> None:
    """Write the frame and its meta. Each per-ticker note replaces the stored
    map, and one that is not passed keeps the map on disk, so a save on any other
    path does not reset it. ``fetched_at`` keeps an older stamp, for a save that
    did not refresh the frame's tail.

    ``lag_checked``  when a lagging ticker was last re-requested.
    ``no_data``      when to ask again for an optional ticker Yahoo left out.
    ``short_head``   the first covered date of a ticker that starts after the
                     frame does, because a longer request did not include it.
    """
    CACHE_DIR.mkdir(exist_ok=True)
    prices = prices.sort_index()
    stored = _load_meta() or {}
    atomic_write(PRICES_PARQUET, prices.to_parquet)
    blob = {
        "start": prices.index.min().strftime("%Y-%m-%d"),
        "end": prices.index.max().strftime("%Y-%m-%d"),
        "tickers": sorted(prices.columns.tolist()),
        "fetched_at": fetched_at or datetime.now(timezone.utc).isoformat(),
    }
    for name in _NOTES:
        note = notes.get(name, stored.get(name))
        if note:
            blob[name] = note
    meta = json.dumps(blob)
    atomic_write(PRICES_META, lambda p: p.write_text(meta))


def lagging_tickers(prices: pd.DataFrame, tickers=None,
                    tolerance_days: int = LAG_TOLERANCE_DAYS) -> dict[str, pd.Timestamp]:
    """``{ticker: last valid bar}`` for every column whose last bar sits more
    than ``tolerance_days`` before the frame's last bar. A column with no bar at
    all is not lagging: there is nothing to extend, and a fetch for its whole
    history is the missing-ticker path's job."""
    if prices.empty:
        return {}
    cols = [c for c in (prices.columns if tickers is None else tickers)
            if c in prices.columns]
    if not cols:
        return {}
    last = prices[cols].apply(lambda c: c.last_valid_index()).dropna()
    cutoff = prices.index.max() - timedelta(days=tolerance_days)
    return {t: pd.Timestamp(ts) for t, ts in last.items() if ts < cutoff}


def clear() -> None:
    for p in (PRICES_PARQUET, PRICES_META, TICKERS_JSON, SP500_META_JSON,
              SP500_CHANGES_JSON):
        if p.exists():
            p.unlink()


def coverage() -> dict | None:
    """Return current cache coverage (start, end, ticker count, freshness) or None if empty."""
    meta = _load_meta()
    if meta is None:
        return None
    out = {
        "start": meta["start"],
        "end": meta["end"],
        "n_tickers": len(meta["tickers"]),
    }
    fetched_at = meta.get("fetched_at")
    if fetched_at:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(fetched_at)
        out["fetched_at"] = fetched_at
        out["age_hours"] = round(age.total_seconds() / 3600, 1)
        out["is_fresh"] = age < timedelta(hours=TAIL_FRESH_HOURS)
    return out


def _parquet_columns() -> list[str] | None:
    """Column names in the cached parquet without reading its data, or None if
    the footer can't be read (then the caller reads the whole frame instead)."""
    try:
        import pyarrow.parquet as pq
        return list(pq.read_schema(PRICES_PARQUET).names)
    except Exception:
        return None


def load_prices(
    tickers: list[str] | None = None,
    start: str | None = None,
    end: str | None = None,
) -> pd.DataFrame | None:
    """Read the price cache from disk. Never fetches, never writes.

    Returns None when there is no readable cache, so a caller can tell "no data
    on disk" from "on disk but nothing matched". ``None`` defaults are resolved
    here (all columns, the frame's own date span) because :func:`_slice` cannot
    take them: it indexes ``tickers`` and slices ``.loc[start:end]`` directly.

    Two things callers must know about the result. ``_slice`` drops all-NaN
    columns, so a ticker that is cached but has no bar inside the window comes
    back *absent* rather than all-NaN — a missing column is not proof it was
    never cached (use :func:`coverage` for that). And the parquet is one shared
    table across all 3 universes plus every benchmark ever requested, so any
    caller that *ranks* off this frame must narrow the columns to the universe
    it means itself; this function has no idea what a universe is.
    """
    if not PRICES_PARQUET.exists():
        return None

    want: list[str] | None = None
    if tickers is not None:
        available = _parquet_columns()
        if available is not None:
            want = [t for t in tickers if t in available]
            if not want:
                return pd.DataFrame()      # cache exists, holds none of these
    try:
        frame = pd.read_parquet(PRICES_PARQUET, columns=want)
    except Exception:
        return None
    if frame.empty:
        return None
    frame = frame.sort_index()

    cols = (list(frame.columns) if tickers is None
            else [t for t in tickers if t in frame.columns])
    start_ts = pd.Timestamp(start) if start else frame.index.min()
    end_ts = pd.Timestamp(end) if end else frame.index.max()
    return _slice(frame, start_ts, end_ts, cols)


def get_prices_cached(
    tickers: list[str],
    start: str,
    end: str,
    fetcher: Callable[[list[str], str, str], pd.DataFrame],
    on_status: Callable[[str], None] | None = None,
    optional: bool = False,
) -> pd.DataFrame:
    """Return prices for `tickers` over `[start, end]`, downloading only the
    delta vs. what's already on disk.

    `fetcher(tickers, start, end) -> DataFrame` is the actual network call.
    `optional` is for tickers Yahoo may not have, such as delisted ones: a failed
    fetch leaves them out, and one without data is not requested again for days.
    Calls run one at a time: see `_FETCH_LOCK`.
    """
    def status(msg: str) -> None:
        if on_status is not None:
            on_status(msg)

    if not _FETCH_LOCK.acquire(blocking=False):
        status("Waiting for another price request to finish")
        _FETCH_LOCK.acquire()
    try:
        return _get_prices_locked(tickers, start, end, fetcher, status, optional)
    finally:
        _FETCH_LOCK.release()


def _get_prices_locked(
    tickers: list[str],
    start: str,
    end: str,
    fetcher: Callable[[list[str], str, str], pd.DataFrame],
    status: Callable[[str], None],
    optional: bool = False,
) -> pd.DataFrame:
    fetcher = _settled(fetcher)
    requested = pd.Timestamp(start), pd.Timestamp(end)
    requested_set = set(tickers)

    meta = _load_meta()
    if meta is None:
        status(f"Cache miss — downloading {len(tickers)} tickers from {start} to {end}")
        prices = fetcher(tickers, start, end)
        if optional and prices.empty:
            return prices
        _save(prices)
        return _slice(prices, *requested, tickers)

    try:
        cached = pd.read_parquet(PRICES_PARQUET)
    except Exception as exc:
        # A partial/interrupted write can leave the parquet with intact PAR1
        # magic but corrupt page headers ("Couldn't deserialize thrift …"),
        # which would otherwise brick every request since the meta still looks
        # valid. Treat an unreadable cache as a miss and re-download rather than
        # propagating a fatal error to the dashboard.
        status(f"Cache unreadable ({exc}); re-downloading {len(tickers)} tickers "
               f"from {start} to {end}")
        prices = fetcher(tickers, start, end)
        _save(prices, short_head={})
        return _slice(prices, *requested, tickers)

    cached_start = pd.Timestamp(meta["start"])
    cached_end = pd.Timestamp(meta["end"])
    cached_tickers = set(meta["tickers"])
    cached_age = datetime.now(timezone.utc) - datetime.fromisoformat(meta["fetched_at"])
    cache_is_fresh = cached_age < timedelta(hours=TAIL_FRESH_HOURS)
    now = datetime.now(timezone.utc)
    no_data = {t: ts for t, ts in (meta.get("no_data") or {}).items()
               if datetime.fromisoformat(ts) > now}
    short_head = dict(meta.get("short_head") or {})

    fetches: list[tuple[list[str], str, str]] = []

    # 1. Missing tickers across the whole requested range
    missing_tickers = sorted(requested_set - cached_tickers)
    if optional:
        missing_tickers = [t for t in missing_tickers if t not in no_data]
    if missing_tickers:
        full_start = min(requested[0], cached_start)
        full_end = max(requested[1], cached_end)
        fetches.append((missing_tickers, _d(full_start), _d(full_end)))

    # 2. Range extends earlier. The frame's start says nothing about a ticker that
    #    an earlier extension did not include, so each one carries its own. A
    #    window that opens on a weekend has nothing to fetch before Monday.
    known_tickers = sorted(requested_set & cached_tickers)
    by_head: dict[pd.Timestamp, list[str]] = {}
    for t in known_tickers:
        head = pd.Timestamp(short_head.get(t, meta["start"]))
        if len(pd.bdate_range(requested[0], head - timedelta(days=1))):
            by_head.setdefault(head, []).append(t)
    for head, group in sorted(by_head.items()):
        fetches.append((group, _d(requested[0]), _d(head - timedelta(days=1))))

    # 3. Range extends later, OR tail refetch window — both skipped while cache is fresh.
    #    Both re-pull the cached tail, so a last bar that Yahoo revised (or one
    #    that an older version stored mid-session) is replaced.
    tail_cutoff = cached_end - timedelta(days=TAIL_REFETCH_DAYS)
    if known_tickers and not cache_is_fresh and requested[1] > tail_cutoff:
        fetches.append((known_tickers, _d(tail_cutoff + timedelta(days=1)),
                        _d(max(requested[1], cached_end))))

    merged = cached
    for f_tickers, f_start, f_end in fetches:
        status(f"Fetching {len(f_tickers)} ticker(s), {f_start} to {f_end}")
        try:
            delta = fetcher(f_tickers, f_start, f_end)
        except Exception as exc:
            if not optional:
                raise
            status(f"Fetch failed ({exc}); continuing without those tickers")
            delta = pd.DataFrame()
            by_head = {h: g for h, g in by_head.items() if g is not f_tickers}
        merged = _merge(merged, delta)
        if optional and f_tickers is missing_tickers:
            wait = (timedelta(hours=NO_DATA_RETRY_HOURS_EMPTY) if delta.empty
                    else timedelta(days=NO_DATA_RETRY_DAYS))
            no_data.update({t: (now + wait).isoformat()
                            for t in f_tickers if t not in delta.columns})

    if merged.index.min() < cached_start:
        for t in cached_tickers - requested_set:
            short_head.setdefault(t, meta["start"])
    for t in (t for group in by_head.values() for t in group):
        if requested[0] <= merged.index.min():
            short_head.pop(t, None)
        else:
            short_head[t] = _d(requested[0])

    # 4. Tail holes. Range-based deltas cannot see a ticker that stopped short of
    #    the frame's end, so check the data itself, after the fetches above: Yahoo
    #    can leave a ticker out of a batch. Runs even on a fresh cache, because a
    #    fetch that did not include a ticker (the benchmark, say) makes the hole.
    #    No tolerance here: the freshness window would hide a short lag for hours.
    #    Throttled per ticker so a dead name is not re-requested on every call.
    lag_checked: dict[str, str] = {}
    for t, ts in (meta.get("lag_checked") or {}).items():
        try:
            if now - datetime.fromisoformat(ts) < timedelta(days=7):
                lag_checked[t] = ts
        except (TypeError, ValueError):
            continue
    lag_fetches: list[tuple[list[str], str, str]] = []
    lag_boundaries: set = set()
    lagging = lagging_tickers(merged, known_tickers, tolerance_days=0)
    # The tail refetch jumps over a hole that starts before its window.
    lagging.update({t: last for t, last
                    in lagging_tickers(cached, known_tickers, tolerance_days=0).items()
                    if last < tail_cutoff})
    frame_end = merged.index.max()
    due = {}
    for t, last in lagging.items():
        checked = lag_checked.get(t)
        if checked and now - datetime.fromisoformat(checked) < timedelta(hours=LAG_RETRY_HOURS):
            continue
        due[t] = last
    if due:
        # Stop at the frame's end: a ticker filled past it would leave every other
        # ticker 1 bar short.
        lag_end = _d(frame_end + timedelta(days=1))
        by_start: dict[pd.Timestamp, list[str]] = {}
        for t, last in due.items():
            by_start.setdefault(last, []).append(t)
        for last, group in sorted(by_start.items()):
            lag_fetches.append((sorted(group), _d(last + timedelta(days=1)), lag_end))
            lag_boundaries.add(last)
        stamp = now.isoformat()
        for t in due:
            lag_checked[t] = stamp
        held_back = len(lagging) - len(due)
        status(f"{len(due)} ticker(s) stop before the cache end ({_d(frame_end)}); "
               f"filling the gap" + (f", {held_back} retried recently" if held_back else ""))
    elif lagging:
        status(f"{len(lagging)} ticker(s) stop before the cache end ({_d(frame_end)}); "
               f"retried within the last {LAG_RETRY_HOURS}h, so not fetched now")

    if not fetches and not lag_fetches:
        status("Cache hit — skipped download")
        return _slice(cached, *requested, tickers)

    for f_tickers, f_start, f_end in lag_fetches:
        status(f"Fetching {len(f_tickers)} lagging ticker(s), {f_start} to {f_end}")
        # Best-effort, unlike the range deltas above: the cache already answers
        # the request, so a failure here keeps it and waits for the next window.
        try:
            delta = fetcher(f_tickers, f_start, f_end)
        except Exception as exc:
            status(f"Gap fill failed ({exc}); serving the cache with the gap")
            continue
        merged = _merge(merged, delta)
    still = lagging_tickers(merged, sorted(due), tolerance_days=0)
    if due:
        status(f"Gap fill: {len(due) - len(still)} of {len(due)} ticker(s) now reach "
               f"the cache end" + (f"; still short: {', '.join(sorted(still)[:6])}"
                                   + ("…" if len(still) > 6 else "") if still else ""))

    # Only known tickers (present in both the old cache and this run) can carry a
    # stitch across their old/new adjustment basis; a split in the fetched gap
    # shows up as a jump at the seam between cached and freshly-pulled data.
    # Boundary = last old-basis date on one side, first fresh-basis date on the
    # other. Extend-earlier prepends fresh bars *before* a ticker's covered start,
    # so its seam sits just below that date; extend-later / tail replace
    # everything after tail_cutoff.
    boundaries = {head - timedelta(days=1) for head in by_head}
    if not cache_is_fresh:
        boundaries.add(tail_cutoff)
    # A gap fill appends fresh-basis bars after each lagging ticker's last
    # old-basis bar, so that bar is a seam too.
    boundaries |= lag_boundaries
    merged = _heal_split_artifacts(
        merged, sorted(requested_set & cached_tickers), fetcher, status,
        boundaries=boundaries,
    )

    _save(merged, fetched_at=meta["fetched_at"] if optional else None,
          lag_checked=lag_checked, no_data=no_data, short_head=short_head)
    return _slice(merged, *requested, tickers)


def _d(ts: pd.Timestamp) -> str:
    return ts.strftime("%Y-%m-%d")


def _merge(base: pd.DataFrame, delta: pd.DataFrame) -> pd.DataFrame:
    """Combine two price frames; delta wins on overlapping (date, ticker) cells.
    Aligns on the union of indices and columns automatically."""
    if delta.empty:
        return base
    return delta.combine_first(base).sort_index()


def _slice(prices: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp,
           tickers: list[str]) -> pd.DataFrame:
    cols = [t for t in tickers if t in prices.columns]
    sliced = prices.loc[start:end, cols].dropna(axis=1, how="all")
    return sliced


# ---------- split / adjustment-basis healing ----------

def _is_split_ratio(r: float) -> bool:
    return r > SPLIT_JUMP_HI or r < SPLIT_JUMP_LO


def _detect_split_artifacts(prices: pd.DataFrame, tickers, boundaries=None) -> list[str]:
    """Tickers whose series has a jump characteristic of a split /
    adjustment-basis mismatch rather than a normal daily move.

    ``boundaries`` (a set of stitch-boundary Timestamps) restricts the check to
    the price step *across* those dates — used by the routine delta path, where
    only a jump at the old/new-basis seam signals an artifact. When omitted the
    whole series is scanned (used by the one-off :func:`repair`).
    """
    flagged: list[str] = []
    for tk in tickers:
        if tk not in prices.columns:
            continue
        s = prices[tk].dropna()
        if len(s) < 2:
            continue
        if boundaries is not None:
            hit = False
            for b in boundaries:
                before = s[s.index <= b]
                after = s[s.index > b]
                if before.empty or after.empty:
                    continue
                if _is_split_ratio(after.iloc[0] / before.iloc[-1]):
                    hit = True
                    break
            if hit:
                flagged.append(tk)
        else:
            ratio = (s / s.shift(1)).iloc[1:]
            if _is_split_ratio(ratio.max()) or _is_split_ratio(ratio.min()):
                flagged.append(tk)
    return flagged


def _heal_split_artifacts(
    merged: pd.DataFrame,
    suspects,
    fetcher: Callable[[list[str], str, str], pd.DataFrame],
    status: Callable[[str], None] | None = None,
    boundaries=None,
) -> pd.DataFrame:
    """Re-fetch full histories for any suspect ticker that shows a split-basis
    discontinuity, so its whole series shares one adjustment basis.

    Best-effort: on a re-fetch failure the (imperfect) stitched data is kept.
    """
    def _status(msg: str) -> None:
        if status is not None:
            status(msg)

    flagged = _detect_split_artifacts(merged, suspects, boundaries)
    if not flagged:
        return merged

    _status(
        f"Healing {len(flagged)} split-adjusted ticker(s) via full re-fetch: "
        f"{', '.join(flagged[:8])}" + ("…" if len(flagged) > 8 else "")
    )
    full_start = _d(merged.index.min())
    full_end = _d(merged.index.max() + timedelta(days=1))
    try:
        clean = fetcher(flagged, full_start, full_end)
    except Exception as exc:  # network is best-effort; keep stitched data
        _status(f"Split-heal re-fetch failed ({exc}); serving stitched data")
        return merged

    for tk in flagged:
        if tk in clean.columns:
            # Prefer fresh (consistent-basis) values, but fall back to the
            # existing cached values for any date the re-fetch didn't return —
            # a partial/short response must never blank out valid prices.
            merged[tk] = clean[tk].reindex(merged.index).combine_first(merged[tk])
    return merged


def repair(
    fetcher: Callable[[list[str], str, str], pd.DataFrame],
    status: Callable[[str], None] | None = None,
) -> list[str]:
    """One-off cache repair: scan the on-disk parquet for split-artifact
    discontinuities left by earlier delta stitches and re-fetch the affected
    tickers on one consistent basis. Returns the list of healed tickers."""
    with _FETCH_LOCK:
        if _load_meta() is None:
            return []
        merged = pd.read_parquet(PRICES_PARQUET)
        flagged = _detect_split_artifacts(merged, list(merged.columns))
        if not flagged:
            return []
        merged = _heal_split_artifacts(merged, flagged, _settled(fetcher), status)
        _save(merged)
        return flagged
