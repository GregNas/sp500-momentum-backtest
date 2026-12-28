"""Point-in-time S&P 500 membership: the change table, the mask, and the run.

Network-free. The server tests run the real backtest handler on a seeded frame.
"""

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi import HTTPException
from pandas.testing import assert_frame_equal, assert_series_equal

import server
from lib import analysis, cache, data


def _months(n, start="2000-01-31"):
    return pd.date_range(start, periods=n, freq="ME")


def _monthly_frame(n_months=30, n_tickers=8, seed=7):
    rng = np.random.default_rng(seed)
    return pd.DataFrame(rng.normal(0.01, 0.06, (n_months, n_tickers)),
                        index=_months(n_months),
                        columns=[f"T{i}" for i in range(n_tickers)])


def _all_members(r):
    return pd.DataFrame(True, index=r.index, columns=r.columns)


def _change(date, added=None, removed=None):
    return {"date": date, "added": added, "removed": removed, "reason": ""}


# ---- snapshots ----

def test_a_change_counts_from_the_month_it_takes_effect():
    idx = _months(6)
    snaps = analysis.membership_snapshots(["A", "NEW"], [_change("2000-03-15", "NEW", "OLD")], idx)
    before, after = {"A", "OLD"}, {"A", "NEW"}
    assert [set(snaps[d]) for d in idx] == [before, before, after, after, after, after]


def test_a_change_on_the_month_end_is_in_that_month():
    idx = _months(3)
    snaps = analysis.membership_snapshots(["A"], [_change("2000-02-29", "A")], idx)
    assert [bool(snaps[d]) for d in idx] == [False, True, True]


def test_removal_only_and_addition_only_rows():
    idx = _months(4)
    changes = [_change("2000-03-10", removed="GONE"), _change("2000-02-10", added="NEW")]
    snaps = analysis.membership_snapshots(["A", "NEW"], changes, idx)
    assert [set(snaps[d]) for d in idx] == [
        {"A", "GONE"}, {"A", "NEW", "GONE"}, {"A", "NEW"}, {"A", "NEW"}]


def test_a_change_after_the_window_is_reversed_everywhere():
    idx = _months(3)
    snaps = analysis.membership_snapshots(["A", "NEW"], [_change("2001-01-05", "NEW")], idx)
    assert all(set(snaps[d]) == {"A"} for d in idx)


def test_date_added_covers_a_name_the_table_lists_under_an_old_ticker():
    idx = _months(4)
    changes = [_change("2000-03-10", added="FB")]
    without = analysis.membership_snapshots(["A", "META"], changes, idx)
    assert "META" in without[idx[0]]
    snaps = analysis.membership_snapshots(["A", "META"], changes, idx,
                                          date_added={"META": "2000-03-10", "A": None})
    assert ["META" in snaps[d] for d in idx] == [False, False, True, True]
    assert all("A" in snaps[d] for d in idx)


def test_the_table_wins_over_date_added():
    # The name left and came back: date_added holds only the last arrival.
    idx = _months(6)
    changes = [_change("2000-05-10", added="A"), _change("2000-03-10", removed="A")]
    snaps = analysis.membership_snapshots(["A"], changes, idx, date_added={"A": "2000-05-10"})
    assert ["A" in snaps[d] for d in idx] == [True, True, False, False, True, True]


# ---- mask ----

def test_a_month_without_a_snapshot_keeps_every_name():
    idx = _months(2)
    mask = analysis.membership_mask(idx, ["A", "B"], {idx[1]: frozenset({"A"})})
    assert mask.loc[idx[0]].tolist() == [True, True]
    assert mask.loc[idx[1]].tolist() == [True, False]
    assert (mask.dtypes == bool).all()


@pytest.mark.parametrize("lookback,skip", [(1, 0), (6, 0), (3, 1)])
def test_no_mask_and_a_full_mask_change_nothing(lookback, skip):
    r = _monthly_frame()
    base = analysis.momentum_signal(r, lookback, skip)
    assert_frame_equal(analysis.momentum_signal(r, lookback, skip, membership=None), base)
    assert_frame_equal(
        analysis.momentum_signal(r, lookback, skip, membership=_all_members(r)), base)


def test_the_mask_blanks_only_its_own_cell_and_never_the_input():
    r = _monthly_frame()
    kept = r.copy()
    mask = _all_members(r)
    mask.loc["2000-06-30", "T0"] = False
    base = analysis.momentum_signal(r, 1)
    masked = analysis.momentum_signal(r, 1, membership=mask)
    assert pd.isna(masked.loc["2000-06-30", "T0"])
    assert int((masked.isna() & base.notna()).sum().sum()) == 1
    assert_frame_equal(r, kept)


def test_the_mask_is_keyed_on_the_formation_month_not_the_shifted_one():
    r = _monthly_frame()
    mask = _all_members(r)
    mask.iloc[10, 0] = False
    masked = analysis.momentum_signal(r, 2, 1, membership=mask)
    assert pd.isna(masked.iloc[10, 0])
    assert pd.notna(masked.iloc[9, 0]) and pd.notna(masked.iloc[11, 0])


# ---- rankers ----

def test_a_masked_ticker_never_reaches_the_backtest():
    r = _monthly_frame()
    r["T0"] = 5.0
    mask = _all_members(r)
    mask["T0"] = False
    kw = dict(top_n=3, hold_period=3, rank_lookback=2)
    assert_series_equal(analysis.momentum_backtest(r, membership=mask, **kw),
                        analysis.momentum_backtest(r.drop(columns="T0"), **kw))
    events = dict(top_n=3, rank_lookback=2, horizon=3)
    assert_frame_equal(analysis.event_study(r, membership=mask, **events),
                       analysis.event_study(r.drop(columns="T0"), **events))


def test_every_pick_was_a_member_when_it_was_picked():
    r = _monthly_frame(n_months=24, n_tickers=12)
    rng = np.random.default_rng(3)
    mask = pd.DataFrame(rng.random(r.shape) > 0.4, index=r.index, columns=r.columns)
    rows = (analysis.rebalance_schedule(r, 3, 2, n_months=24, membership=mask)
            + analysis.recent_picks(r, 3, 2, n_cohorts=24, membership=mask))
    assert len(rows) > 30
    for row in rows:
        assert mask.loc[row["month"]].iloc[0][row["picks"]].all(), row["month"]


def test_a_pick_that_leaves_the_index_keeps_its_loss():
    r = _monthly_frame(n_months=12)
    r.iloc[6, 0] = 0.9
    r.iloc[7, 0] = -0.5
    mask = _all_members(r)
    mask.iloc[7:, 0] = False
    row = next(c for c in analysis.recent_picks(r, 3, 1, n_cohorts=12, membership=mask)
               if c["month"] == r.index[6].strftime("%Y-%m"))
    assert row["pick_returns"]["T0"] == -0.5
    assert row["return_pct"] == pytest.approx(r.iloc[7][row["picks"]].mean())


def test_coverage_counts_and_names_the_thin_months():
    r = _monthly_frame(n_months=6, n_tickers=5)
    mask = _all_members(r)
    mask.iloc[0, :1] = False
    mask.iloc[3, :3] = False
    r.iloc[0, 1] = np.nan
    cover = analysis.membership_coverage(
        mask, r, analysis.momentum_signal(r, 2, membership=mask), top_n=3, warmup=1)
    assert cover["members_first_month"] == 3
    assert cover["min_members"] == 2
    assert cover["months_below_top_n"] == ["2000-04"]


# ---- change table ----

def _wiki_table():
    cols = pd.MultiIndex.from_tuples([
        ("Effective Date", "Effective Date"), ("Added", "Ticker"), ("Added", "Security"),
        ("Removed", "Ticker"), ("Removed", "Security"), ("Reason", "Reason")])
    return pd.DataFrame([
        ["March 3, 2020", "MOG.A", "Moog", np.nan, np.nan, "Spin-off"],
        ["June 30, 2026", "NEW", "New Co", "OLD", "Old Co", "Market cap"],
        ["June 1, 2021", "—", "", "BYE", "Bye Co", np.nan],
        ["May 1, 2021", np.nan, "", "—", "", "nothing"],
        ["not a date", "X", "X Co", "Y", "Y Co", ""],
    ], columns=cols)


def test_the_change_table_is_normalized():
    rows, dropped = data._normalize_changes_table(_wiki_table())
    assert rows == [
        {"date": "2026-06-30", "added": "NEW", "removed": "OLD",
         "removed_name": "Old Co", "reason": "Market cap"},
        {"date": "2021-06-01", "added": None, "removed": "BYE",
         "removed_name": "Bye Co", "reason": ""},
        {"date": "2020-03-03", "added": "MOG-A", "removed": None,
         "removed_name": "", "reason": "Spin-off"},
    ]
    assert dropped == 1


def _point_cache_at(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(cache, "SP500_CHANGES_JSON", tmp_path / "sp500_changes.json")
    monkeypatch.setattr(cache, "SP500_META_JSON", tmp_path / "sp500_meta.json")


def test_the_table_is_found_on_either_page_and_then_cached(tmp_path, monkeypatch):
    _point_cache_at(tmp_path, monkeypatch)
    asked = []

    def pages(url):
        asked.append(url)
        plain = pd.DataFrame({"Symbol": ["A"]})
        return [plain] if len(asked) == 1 else [plain, _wiki_table()]

    monkeypatch.setattr(data, "_fetch_tables", pages)
    assert len(data.get_sp500_changes()["changes"]) == 3
    assert asked == list(data._SP500_CHANGES_URLS)
    data.get_sp500_changes()
    assert len(asked) == 2


def test_no_table_on_any_page_raises(tmp_path, monkeypatch):
    _point_cache_at(tmp_path, monkeypatch)
    monkeypatch.setattr(data, "_fetch_tables", lambda url: [pd.DataFrame({"Symbol": ["A"]})])
    with pytest.raises(ValueError):
        data.get_sp500_changes()
    assert not cache.SP500_CHANGES_JSON.exists()


def test_an_old_table_is_used_when_it_cannot_be_refreshed(tmp_path, monkeypatch):
    _point_cache_at(tmp_path, monkeypatch)
    monkeypatch.setattr(data, "_fetch_tables", lambda url: [_wiki_table()])
    saved = data.get_sp500_changes()
    old = {**saved, "fetched_at": "2026-01-02T00:00:00+00:00"}
    cache.SP500_CHANGES_JSON.write_text(json.dumps(old))
    assert cache.load_changes() is None

    def offline(url):
        raise OSError("no network")

    monkeypatch.setattr(data, "_fetch_tables", offline)
    assert data.get_sp500_changes() == {**old, "stale": True}
    monkeypatch.setattr(data, "_fetch_tables", lambda url: [_wiki_table()])
    fresh = data.get_sp500_changes()
    assert "stale" not in fresh and fresh["fetched_at"] > old["fetched_at"]


@pytest.mark.parametrize("text", [
    "{", "[]", '{"changes": [1]}', '{"fetched_at": "x"}',
    '{"fetched_at": "2999-01-01T00:00:00+00:00", "changes": []}',
    '{"fetched_at": "2999-01-01T00:00:00+00:00", "changes": [{"removed": "OLD"}]}'])
def test_a_damaged_changes_file_is_ignored(tmp_path, monkeypatch, text):
    _point_cache_at(tmp_path, monkeypatch)
    cache.SP500_CHANGES_JSON.write_text(text)
    assert cache.load_changes() is None


def test_old_metadata_is_refetched_once_and_served_offline(tmp_path, monkeypatch):
    _point_cache_at(tmp_path, monkeypatch)
    old = {"A": {"name": "A Co", "sector": "Energy"}}
    cache.save_metadata(old)

    def offline(url):
        raise OSError("no network")

    monkeypatch.setattr(data, "_fetch_tables", offline)
    assert data.get_sp500_metadata() == old

    page = pd.DataFrame({"Symbol": ["A.B"], "Security": ["A Co"], "GICS Sector": ["Energy"],
                         "GICS Sub-Industry": ["Oil & Gas"], "Date added": ["2001-02-03"]})
    monkeypatch.setattr(data, "_fetch_tables", lambda url: [page])
    fresh = data.get_sp500_metadata()
    assert fresh == {"A-B": {"name": "A Co", "sector": "Energy",
                             "sub_industry": "Oil & Gas", "date_added": "2001-02-03"}}
    monkeypatch.setattr(data, "_fetch_tables", offline)
    assert data.get_sp500_metadata() == fresh


# ---- former members: whose prices are these? ----

def _former_case(bars, removed="2001-06-15", name="Old Paso Corp", reason="Market cap"):
    """Prices and a mask for one ticker that was a member until mid 2001."""
    prices = pd.DataFrame({"OLD": bars})
    idx = pd.date_range("2000-02-29", "2002-12-31", freq="ME")
    mask = pd.DataFrame({"OLD": idx < pd.Timestamp(removed)}, index=idx)
    change = {**_change(removed, None, "OLD"), "removed_name": name, "reason": reason}
    return analysis.former_member_columns(prices, mask, [change])


def _walk(start="2000-01-03", end="2002-12-31", seed=1):
    idx = pd.bdate_range(start, end)
    steps = np.random.default_rng(seed).normal(0, 0.02, len(idx))
    return pd.Series(50 * np.exp(np.cumsum(steps)), index=idx)


def test_a_former_member_that_still_trades_is_kept():
    assert _former_case(_walk()) == ["OLD"]


def test_an_acquired_company_is_kept_when_its_prices_end_there():
    reason = "Old Paso was acquired by Kinder."
    assert _former_case(_walk(end="2001-06-20"), reason=reason) == ["OLD"]


def test_a_ticker_that_trades_on_after_an_acquisition_is_refused():
    assert _former_case(_walk(), reason="Kinder acquired Old Paso.") == []


@pytest.mark.parametrize("reason", [
    "Bemis and Amcor merged.", "Wabtec acquired Golden Gate.", ""])
def test_another_companys_deal_does_not_refuse_it(reason):
    assert _former_case(_walk(), reason=reason) == ["OLD"]


def test_prices_that_never_move_are_refused():
    bars = _walk()
    assert _former_case(bars.iloc[::3].reindex(bars.index).ffill()) == []


def test_prices_that_start_after_the_membership_are_refused():
    assert _former_case(_walk(start="2000-09-01")) == []
    assert _former_case(_walk(start="2001-08-01")) == []


# ---- the run ----

_NAMES = [f"T{i}" for i in range(8)]


def _serve(monkeypatch, changes=None, former=None, stale=False):
    """A seeded 3-year frame in which T0 wins every month and joined last, in
    place of GONE. ``former=True`` gives GONE the same winning prices, and
    ``"frozen"`` gives it winning prices that move 1 day in 3."""
    idx = pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=780)
    rng = np.random.default_rng(5)
    steps = rng.normal(0.0004, 0.01, (len(idx), len(_NAMES) + 1))
    steps[:, 0] += 0.01
    prices = pd.DataFrame(100 * np.exp(np.cumsum(steps, axis=0)),
                          index=idx, columns=_NAMES + ["SPY"])
    joined = idx[-60].strftime("%Y-%m-%d")

    def table():
        if changes is not None:
            raise changes
        return {"fetched_at": "2026-01-01T00:00:00+00:00", "dropped": 0, "stale": stale,
                "changes": [_change(joined, "T0", "GONE")]}

    monkeypatch.setattr(data, "get_universe",
                        lambda name: (list(_NAMES), {t: {"name": t, "sector": "S"} for t in _NAMES}))
    prices["GONE"] = prices["T0"] * 1.5 if former else np.nan
    if former == "frozen":
        prices["GONE"] = prices["GONE"].iloc[::3].reindex(idx).ffill()
    served = []

    def get_prices(tickers, start, end, on_status=None, optional=False):
        served.append((list(tickers), optional))
        if optional and former == "error":
            raise OSError("no network")
        return prices[[t for t in tickers if t in prices]].dropna(axis=1, how="all")

    monkeypatch.setattr(data, "get_prices", get_prices)
    monkeypatch.setattr(data, "get_sp500_changes", table)
    monkeypatch.setattr(server.earnings, "next_earnings", lambda *a, **k: {})
    _serve.calls = served
    return joined


def _run(**kw):
    out = server._run_backtest(server.BacktestParams(
        lookback=2, topN=2, holds=[1, 3], horizon=3, **kw))
    json.dumps(out, allow_nan=False)
    return out


def test_point_in_time_is_the_default_on_the_server_and_the_page(monkeypatch):
    _serve(monkeypatch)
    default, asked = _run(), _run(pointInTime=True)
    assert default["MEMBERSHIP"]["available"]
    assert default["PERF"] == asked["PERF"] != _run(pointInTime=False)["PERF"]
    page = (Path(server.__file__).parent / "web" / "index.html").read_text()
    assert "pointInTime: true," in page


def test_an_old_change_table_still_masks_and_the_run_says_so(monkeypatch):
    _serve(monkeypatch)
    fresh = _run()
    _serve(monkeypatch, stale=True)
    old = _run()
    assert old["PERF"] == fresh["PERF"]
    assert old["MEMBERSHIP"]["available"]
    assert any("copy from 2026-01-01" in w for w in old["MEMBERSHIP"]["warnings"])
    assert not any("copy from" in w for w in fresh["MEMBERSHIP"]["warnings"])


def test_a_masked_run_picks_no_name_before_it_joined(monkeypatch):
    joined = _serve(monkeypatch)
    plain, masked = _run(pointInTime=False), _run(pointInTime=True)

    def early(out):
        return [r for r in out["REBALANCE"][1:] if r["month"] < joined[:7]]

    assert early(plain) and all("T0" in r["picks"] for r in early(plain))
    assert early(masked) and not any("T0" in r["picks"] for r in early(masked))
    assert masked["REBALANCE"][0]["picks"] == plain["REBALANCE"][0]["picks"]
    assert masked["PERF"][0]["total_return"] < plain["PERF"][0]["total_return"]
    assert masked["PERF"][-1] == plain["PERF"][-1]

    info = masked["MEMBERSHIP"]
    assert info["available"] and info["requested"]
    assert (info["members_at_window_start"], info["stripped_at_window_start"]) == (7, 1)
    assert info["absent_historic_members"] == 1
    assert (info["former_members"], info["former_members_without_prices"]) == (0, 1)
    assert plain["MEMBERSHIP"]["available"] is False


def test_a_former_member_is_ranked_only_while_it_was_a_member(monkeypatch):
    joined = _serve(monkeypatch, former=True)
    plain = _run(pointInTime=False)
    assert _serve.calls == [(_NAMES + ["SPY"], False)]
    out = _run(pointInTime=True)
    assert _serve.calls[-1] == (["GONE"], True)

    live, history = out["REBALANCE"][0], out["REBALANCE"][1:]
    before = [r for r in history if r["month"] < joined[:7]]
    after = [r for r in history if r["month"] >= joined[:7]]
    assert before and all("GONE" in r["picks"] and "T0" not in r["picks"] for r in before)
    assert after and not any("GONE" in r["picks"] for r in after)
    assert live["picks"] == plain["REBALANCE"][0]["picks"]
    assert before[0]["meta"]["GONE"] == "Former member"
    assert any("Former member" in c["sectors"] for c in out["COHORT_GROUPS"])

    info = out["MEMBERSHIP"]
    assert (info["former_members"], info["absent_historic_members"]) == (1, 0)
    assert (info["members_at_window_start"], info["stripped_at_window_start"]) == (8, 1)
    assert out["UNIVERSE_SIZE"] == plain["UNIVERSE_SIZE"] == len(_NAMES)


def test_a_former_member_with_another_companys_prices_is_not_ranked(monkeypatch):
    _serve(monkeypatch, former="frozen")
    out = _run(pointInTime=True)
    assert not any("GONE" in r["picks"] for r in out["REBALANCE"])
    info = out["MEMBERSHIP"]
    assert (info["former_members"], info["former_members_without_prices"]) == (0, 1)
    assert info["absent_historic_members"] == 1


def test_a_failed_former_member_fetch_keeps_the_run(monkeypatch):
    _serve(monkeypatch, former="error")
    out = _run(pointInTime=True)
    assert out["MEMBERSHIP"]["available"]
    assert any("No prices for former members" in w for w in out["MEMBERSHIP"]["warnings"])
    assert any("no network" in m for m in out["status_messages"])


def test_a_missing_table_runs_unmasked_and_says_so(monkeypatch):
    _serve(monkeypatch, changes=OSError("no network"))
    plain, asked = _run(pointInTime=False), _run(pointInTime=True)
    assert asked["PERF"] == plain["PERF"]
    assert asked["MEMBERSHIP"]["available"] is False
    assert "no network" in asked["MEMBERSHIP"]["reason"]
    assert any("Point-in-time members unavailable" in m for m in asked["status_messages"])


def test_an_etf_run_reports_the_mask_as_unsupported(monkeypatch):
    _serve(monkeypatch)
    out = _run(universe="global_etfs")
    info = out["MEMBERSHIP"]
    assert (info["supported"], info["available"]) == (False, False)
    assert not any("oint-in-time" in m for m in out["status_messages"])
    assert out["PERF"] == _run(universe="global_etfs", pointInTime=False)["PERF"]


def test_too_few_rankable_names_is_a_400_not_a_crash(monkeypatch):
    _serve(monkeypatch)
    monkeypatch.setattr(analysis, "membership_mask",
                        lambda index, columns, snaps: pd.DataFrame(
                            False, index=index, columns=columns))
    with pytest.raises(HTTPException) as err:
        _run(pointInTime=True)
    assert err.value.status_code == 400
