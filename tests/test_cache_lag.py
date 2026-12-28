"""Tail holes: a ticker that stops short of the frame's last bar.

The meta stores one end date for the whole frame. A fetch that brings new bars
for a few tickers only moves that end for all of them, so the range-based delta
never asks for the rest again. These tests pin the data-based check that finds
and fills such a hole, and the throttle that keeps a dead ticker from costing a
fetch on every call.
"""

import json
import threading
import time
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from lib import cache


def _point_cache_at(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(cache, "PRICES_PARQUET", tmp_path / "prices.parquet")
    monkeypatch.setattr(cache, "PRICES_META", tmp_path / "prices_meta.json")


IDX = pd.bdate_range("2026-06-01", "2026-11-17")
GAP_FROM = pd.Timestamp("2026-08-24")


def _full():
    return pd.DataFrame({t: 100.0 * (1 + 0.001 * (i + 1)) ** np.arange(len(IDX))
                         for i, t in enumerate(["AAA", "BBB", "CCC", "NEW"])}, index=IDX)


def _holed():
    """The real failure: NEW arrived with full history, the others stop 08-21."""
    f = _full()
    f.loc[f.index >= GAP_FROM, ["AAA", "BBB", "CCC"]] = np.nan
    return f


class Fetcher:
    def __init__(self, source, fail=False, drop=()):
        self.source, self.fail, self.drop, self.calls = source, fail, set(drop), []

    def __call__(self, tickers, start, end):
        self.calls.append((list(tickers), start, end))
        if self.fail:
            raise RuntimeError("yahoo down")
        cols = [t for t in tickers if t in self.source.columns and t not in self.drop]
        # yfinance treats end as exclusive.
        return self.source.loc[start:pd.Timestamp(end) - timedelta(days=1), cols]


def _seed(tmp_path, monkeypatch, frame, fetched_hours_ago=0.0, lag_checked=None):
    _point_cache_at(tmp_path, monkeypatch)
    cache._save(frame, lag_checked=lag_checked or {})
    meta = json.loads(cache.PRICES_META.read_text())
    meta["fetched_at"] = (datetime.now(timezone.utc)
                          - timedelta(hours=fetched_hours_ago)).isoformat()
    cache.PRICES_META.write_text(json.dumps(meta))


def test_lagging_tickers_finds_the_hole_and_ignores_a_short_lag():
    f = _holed()
    f.loc[f.index >= pd.Timestamp("2026-11-16"), "NEW"] = np.nan   # 1-bar lag
    lag = cache.lagging_tickers(f)
    assert set(lag) == {"AAA", "BBB", "CCC"}
    assert lag["AAA"] == pd.Timestamp("2026-08-21")
    assert cache.lagging_tickers(f, ["NEW", "ZZZ"]) == {}


def test_a_fresh_holed_cache_is_filled_on_the_next_call(tmp_path, monkeypatch):
    # Fresh on purpose: the hole is made by a fresh write, so freshness must not
    # skip the check.
    _seed(tmp_path, monkeypatch, _holed(), fetched_hours_ago=0.1)
    fetch = Fetcher(_full())
    msgs = []

    out = cache.get_prices_cached(["AAA", "BBB", "CCC", "NEW"], "2026-06-01",
                                  "2026-11-17", fetch, on_status=msgs.append)
    assert fetch.calls == [(["AAA", "BBB", "CCC"], "2026-08-22", "2026-11-18")]
    assert out.notna().all().all()
    pd.testing.assert_frame_equal(out, _full()[out.columns], check_freq=False)
    on_disk = pd.read_parquet(cache.PRICES_PARQUET)
    assert cache.lagging_tickers(on_disk) == {}
    assert any("3 of 3" in m for m in msgs)


def test_only_requested_tickers_are_filled(tmp_path, monkeypatch):
    # The parquet holds every universe ever fetched. A removed member that is
    # not requested must not be re-pulled.
    _seed(tmp_path, monkeypatch, _holed())
    fetch = Fetcher(_full())
    cache.get_prices_cached(["AAA", "NEW"], "2026-06-01", "2026-11-17", fetch)
    assert [c[0] for c in fetch.calls] == [["AAA"]]


def test_a_dead_ticker_is_retried_once_per_window(tmp_path, monkeypatch):
    _seed(tmp_path, monkeypatch, _holed())
    fetch = Fetcher(_full(), drop={"CCC"})            # Yahoo has nothing for CCC
    want = ["AAA", "BBB", "CCC", "NEW"]
    msgs = []

    cache.get_prices_cached(want, "2026-06-01", "2026-11-17", fetch, on_status=msgs.append)
    assert len(fetch.calls) == 1
    assert any("still short: CCC" in m for m in msgs)

    cache.get_prices_cached(want, "2026-06-01", "2026-11-17", fetch)
    assert len(fetch.calls) == 1                       # throttled
    meta = json.loads(cache.PRICES_META.read_text())
    assert set(meta["lag_checked"]) == {"AAA", "BBB", "CCC"}

    # Once the window passes it is asked again.
    old = (datetime.now(timezone.utc) - timedelta(hours=cache.LAG_RETRY_HOURS + 1)).isoformat()
    meta["lag_checked"]["CCC"] = old
    cache.PRICES_META.write_text(json.dumps(meta))
    cache.get_prices_cached(want, "2026-06-01", "2026-11-17", fetch)
    assert fetch.calls[-1][0] == ["CCC"]


def test_a_failed_gap_fill_serves_the_cache(tmp_path, monkeypatch):
    holed = _holed()
    _seed(tmp_path, monkeypatch, holed)
    msgs = []
    out = cache.get_prices_cached(["AAA", "NEW"], "2026-06-01", "2026-11-17",
                                  Fetcher(_full(), fail=True), on_status=msgs.append)
    pd.testing.assert_frame_equal(out, holed[["AAA", "NEW"]], check_freq=False)
    assert any("Gap fill failed" in m for m in msgs)
    # The attempt counts, so an outage is not retried on every call.
    assert "AAA" in json.loads(cache.PRICES_META.read_text())["lag_checked"]


def test_a_complete_cache_makes_no_extra_fetch(tmp_path, monkeypatch):
    _seed(tmp_path, monkeypatch, _full(), fetched_hours_ago=0.1)
    fetch = Fetcher(_full())
    cache.get_prices_cached(["AAA", "BBB"], "2026-06-01", "2026-11-17", fetch)
    assert fetch.calls == []


def test_a_split_inside_the_gap_is_healed(tmp_path, monkeypatch):
    # The gap fill appends fresh-basis bars after an old-basis bar. A 2:1 split
    # inside the gap leaves a 0.5 jump at that seam unless it is healed.
    holed = _holed()
    rebased = _full()
    rebased["AAA"] = rebased["AAA"] / 2.0     # yfinance rebases the whole history
    _seed(tmp_path, monkeypatch, holed)
    fetch = Fetcher(rebased)

    out = cache.get_prices_cached(["AAA", "NEW"], "2026-06-01", "2026-11-17", fetch)
    ratio = (out["AAA"] / out["AAA"].shift(1)).dropna()
    assert ratio.between(cache.SPLIT_JUMP_LO, cache.SPLIT_JUMP_HI).all()
    assert len(fetch.calls) == 2                       # gap fill, then full heal


def test_other_saves_keep_the_retry_map(tmp_path, monkeypatch):
    _seed(tmp_path, monkeypatch, _holed(), lag_checked={"AAA": "2026-11-18T10:00:00+00:00"})
    cache._save(_holed())
    assert json.loads(cache.PRICES_META.read_text())["lag_checked"] == {
        "AAA": "2026-11-18T10:00:00+00:00"}


def test_a_ticker_dropped_by_the_refresh_is_filled_in_the_same_call(tmp_path, monkeypatch):
    # The 2026-12-28 failure: the refresh moved the frame end but came back
    # without SPY, and the backtest scored against a benchmark 5 weeks old.
    _seed(tmp_path, monkeypatch, _full().loc[:"2026-10-20"], fetched_hours_ago=30)
    fetch = Fetcher(_full(), drop={"BBB"})

    def flaky(tickers, start, end):
        out = fetch(tickers, start, end)
        fetch.drop = set()
        return out

    out = cache.get_prices_cached(["AAA", "BBB"], "2026-06-01", "2026-11-18", flaky)
    assert [c[0] for c in fetch.calls] == [["AAA", "BBB"], ["BBB"]]
    pd.testing.assert_frame_equal(out, _full()[["AAA", "BBB"]], check_freq=False)


def test_a_ticker_left_out_of_a_fresh_refresh_is_filled(tmp_path, monkeypatch):
    # Top performers refreshes the members without the benchmark. The cache is
    # then fresh, so only the gap check can bring the benchmark up to date.
    f = _full()
    f.loc[f.index > pd.Timestamp("2026-11-13"), "BBB"] = np.nan
    _seed(tmp_path, monkeypatch, f, fetched_hours_ago=0.1)
    fetch = Fetcher(_full())
    out = cache.get_prices_cached(["AAA", "BBB"], "2026-06-01", "2026-11-17", fetch)
    assert fetch.calls == [(["BBB"], "2026-11-14", "2026-11-18")]
    assert out.notna().all().all()


def test_a_stale_refresh_leaves_no_hole_behind_the_tail_window(tmp_path, monkeypatch):
    _seed(tmp_path, monkeypatch, _holed().loc[:"2026-11-10"], fetched_hours_ago=30)
    out = cache.get_prices_cached(["AAA", "NEW"], "2026-06-01", "2026-11-18",
                                  Fetcher(_full()))
    assert out.notna().all().all()


def test_overlapping_requests_download_one_at_a_time(tmp_path, monkeypatch):
    _seed(tmp_path, monkeypatch, _full().loc[:"2026-10-20"], fetched_hours_ago=30)
    fetch, active, peak, msgs = Fetcher(_full()), [], [], []
    started = threading.Event()

    def slow(tickers, start, end):
        active.append(1)
        peak.append(len(active))
        started.set()
        time.sleep(0.2)
        active.pop()
        return fetch(tickers, start, end)

    members = threading.Thread(target=cache.get_prices_cached, args=(
        ["AAA", "CCC"], "2026-06-01", "2026-11-18", slow))
    members.start()
    assert started.wait(5)
    out = cache.get_prices_cached(["AAA", "BBB", "CCC"], "2026-06-01", "2026-11-18",
                                  slow, on_status=msgs.append)
    members.join(5)

    assert max(peak) == 1
    assert [c[0] for c in fetch.calls] == [["AAA", "CCC"], ["BBB"]]
    assert any("Waiting" in m for m in msgs)
    assert out.notna().all().all()
    assert cache.lagging_tickers(pd.read_parquet(cache.PRICES_PARQUET),
                                 ["AAA", "BBB", "CCC"]) == {}


def test_a_failed_download_releases_the_lock(tmp_path, monkeypatch):
    _seed(tmp_path, monkeypatch, _full().loc[:"2026-10-20"], fetched_hours_ago=30)
    with pytest.raises(RuntimeError):
        cache.get_prices_cached(["AAA"], "2026-06-01", "2026-11-17",
                                Fetcher(_full(), fail=True))
    assert not cache._FETCH_LOCK.locked()


def test_a_filled_ticker_does_not_run_ahead_of_the_rest(tmp_path, monkeypatch):
    # A range fetch stops the day before the requested end. The gap fill must
    # stop there too, or the next call re-downloads every other ticker.
    _seed(tmp_path, monkeypatch, _full().loc[:"2026-10-20"], fetched_hours_ago=30)
    fetch = Fetcher(_full(), drop={"BBB"})

    def flaky(tickers, start, end):
        out = fetch(tickers, start, end)
        fetch.drop = set()
        return out

    want = ["AAA", "BBB", "CCC"]
    out = cache.get_prices_cached(want, "2026-06-01", "2026-11-17", flaky)
    assert out.apply(lambda c: c.last_valid_index()).nunique() == 1
    n = len(fetch.calls)
    cache.get_prices_cached(want, "2026-06-01", "2026-11-17", flaky)
    assert len(fetch.calls) == n
