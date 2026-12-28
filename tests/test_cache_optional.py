"""Optional tickers and per-ticker start dates in the price cache.

Former index members are often delisted, so Yahoo has nothing for them, and they
are requested over windows that differ from the rest of the frame.
"""

import json
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from lib import cache

START, END = "2024-01-01", "2024-06-28"
DAYS = pd.bdate_range("2020-01-01", END)


class Fetcher:
    """Serves a fixed history for every ticker except the dead ones."""

    def __init__(self, dead=(), error=None):
        self.dead, self.error, self.calls = set(dead), error, []

    def __call__(self, tickers, start, end):
        self.calls.append((sorted(tickers), start, end))
        if self.error:
            raise self.error
        live = [t for t in tickers if t not in self.dead]
        days = DAYS[(DAYS >= start) & (DAYS < end)]
        rise = np.arange(len(DAYS)) * 0.01 + 100
        return pd.DataFrame({t: pd.Series(rise, DAYS)[days] for t in live}, index=days)


@pytest.fixture(autouse=True)
def _cache_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(cache, "PRICES_PARQUET", tmp_path / "prices.parquet")
    monkeypatch.setattr(cache, "PRICES_META", tmp_path / "prices_meta.json")


def _get(fetch, tickers, start=START, optional=False):
    return cache.get_prices_cached(tickers, start, "2024-06-29", fetch, optional=optional)


def _meta():
    return json.loads(cache.PRICES_META.read_text())


def _expire(name):
    meta = _meta()
    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    meta[name] = {t: past for t in meta[name]}
    cache.PRICES_META.write_text(json.dumps(meta))


def test_a_dead_optional_ticker_is_asked_for_once():
    fetch = Fetcher(dead=["DEAD"])
    _get(fetch, ["AAA"])
    out = _get(fetch, ["DEAD", "OLD"], optional=True)
    assert list(out.columns) == ["OLD"]
    fetch.calls.clear()
    assert list(_get(fetch, ["DEAD", "OLD"], optional=True).columns) == ["OLD"]
    assert fetch.calls == []

    _expire("no_data")
    _get(fetch, ["DEAD", "OLD"], optional=True)
    assert [c[0] for c in fetch.calls] == [["DEAD"]]


def test_an_optional_fetch_does_not_make_the_cache_look_fresh():
    fetch = Fetcher()
    _get(fetch, ["AAA"])
    meta = _meta()
    meta["fetched_at"] = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
    cache.PRICES_META.write_text(json.dumps(meta))
    _get(fetch, ["OLD"], optional=True)
    assert _meta()["fetched_at"] == meta["fetched_at"]
    assert "OLD" in _meta()["tickers"]


def test_a_required_ticker_is_still_asked_for_every_time():
    fetch = Fetcher(dead=["DEAD"])
    _get(fetch, ["AAA"])
    _get(fetch, ["DEAD"], optional=True)
    fetch.calls.clear()
    _get(fetch, ["AAA", "DEAD"])
    _get(fetch, ["AAA", "DEAD"])
    assert [c[0] for c in fetch.calls] == [["DEAD"], ["DEAD"]]


def test_a_fetch_that_returns_nothing_is_retried_sooner():
    fetch = Fetcher(dead=["D1", "D2", "D3"])
    _get(fetch, ["AAA"])
    _get(fetch, ["D1"], optional=True)
    _get(fetch, ["D2", "OLD"], optional=True)
    until = {t: datetime.fromisoformat(ts) for t, ts in _meta()["no_data"].items()}
    now = datetime.now(timezone.utc)
    assert until["D1"] < now + timedelta(hours=7)
    assert until["D2"] > now + timedelta(days=6)


def test_a_failed_optional_fetch_does_not_raise_but_a_required_one_does():
    _get(Fetcher(), ["AAA"])
    broken = Fetcher(error=OSError("no network"))
    assert _get(broken, ["OLD"], optional=True).empty
    assert list(_get(Fetcher(), ["AAA"]).columns) == ["AAA"]
    with pytest.raises(OSError):
        _get(broken, ["NEW"])


def test_optional_tickers_on_an_empty_cache_with_no_data_save_nothing():
    assert _get(Fetcher(dead=["DEAD"]), ["DEAD"], optional=True).empty
    assert not cache.PRICES_META.exists()


def test_a_longer_window_for_some_tickers_leaves_no_hole_in_the_others():
    fetch = Fetcher()
    _get(fetch, ["AAA", "OLD"])
    _get(fetch, ["AAA"], start="2022-01-03")
    assert _meta()["short_head"] == {"OLD": START}

    fetch.calls.clear()
    out = _get(fetch, ["OLD"], start="2022-01-03", optional=True)
    assert fetch.calls == [(["OLD"], "2022-01-03", "2023-12-31")]
    assert out["OLD"].notna().all() and out.index[0] == pd.Timestamp("2022-01-03")
    assert "short_head" not in _meta()

    fetch.calls.clear()
    _get(fetch, ["AAA", "OLD"], start="2022-01-03")
    assert fetch.calls == []


def test_a_window_that_opens_on_a_weekend_is_not_fetched_again():
    fetch = Fetcher()
    _get(fetch, ["AAA"], start="2023-01-07")
    assert _meta()["start"] == "2023-01-09"
    fetch.calls.clear()
    _get(fetch, ["AAA"], start="2023-01-07")
    assert fetch.calls == []
    _get(fetch, ["AAA"], start="2023-01-06")
    assert fetch.calls == [(["AAA"], "2023-01-06", "2023-01-08")]


def test_a_new_ticker_does_not_re_download_the_ones_with_big_moves():
    class Jumpy(Fetcher):
        def __call__(self, tickers, start, end):
            frame = super().__call__(tickers, start, end)
            frame.loc[frame.index >= "2024-03-01"] *= 3
            return frame

    fetch = Jumpy()
    _get(fetch, ["AAA"])
    fetch.calls.clear()
    _get(fetch, ["AAA", "NEW"])
    assert [c[0] for c in fetch.calls] == [["NEW"]]


def test_a_partial_extension_is_remembered_per_ticker():
    fetch = Fetcher()
    _get(fetch, ["AAA", "OLD"])
    _get(fetch, ["AAA"], start="2021-01-04")
    _get(fetch, ["OLD"], start="2023-01-02")
    assert _meta()["short_head"] == {"OLD": "2023-01-02"}
    fetch.calls.clear()
    out = _get(fetch, ["AAA", "OLD"], start="2021-01-04")
    assert fetch.calls == [(["OLD"], "2021-01-04", "2023-01-01")]
    assert out.notna().all().all()


def test_a_failed_optional_extension_is_tried_again():
    _get(Fetcher(), ["AAA", "OLD"])
    _get(Fetcher(), ["AAA"], start="2022-01-03")
    _get(Fetcher(error=OSError("down")), ["OLD"], start="2022-01-03", optional=True)
    fetch = Fetcher()
    out = _get(fetch, ["OLD"], start="2022-01-03", optional=True)
    assert fetch.calls and out["OLD"].notna().all()
