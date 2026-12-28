"""Data layer: ticker list, price downloads (cache-aware), monthly returns."""

from __future__ import annotations

import os
import platform
import subprocess
from io import StringIO
from pathlib import Path
from typing import Callable

import pandas as pd
import requests
import yfinance as yf

from lib import cache


def _export_macos_certs(bundle: Path) -> bool:
    """Export macOS keychain certs to a PEM bundle. Returns True on success."""
    keychains = [
        "/Library/Keychains/System.keychain",
        "/System/Library/Keychains/SystemRootCertificates.keychain",
        str(Path.home() / "Library/Keychains/login.keychain-db"),
    ]
    chunks: list[str] = []
    for kc in keychains:
        if not Path(kc).exists():
            continue
        try:
            out = subprocess.run(
                ["security", "find-certificate", "-a", "-p", kc],
                capture_output=True, text=True, timeout=15, check=False,
            )
            if out.returncode == 0 and out.stdout:
                chunks.append(out.stdout)
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return False  # `security` unavailable; let caller see the SSL error
    if not chunks:
        return False
    bundle.parent.mkdir(exist_ok=True)
    bundle.write_text("".join(chunks))
    return True


def _export_windows_certs(bundle: Path) -> bool:
    """Export the Windows certificate store (ROOT + CA) to a PEM bundle.
    Returns True on success."""
    import ssl

    if not hasattr(ssl, "enum_certificates"):  # non-Windows builds
        return False
    chunks: list[str] = []
    for store in ("ROOT", "CA"):
        try:
            certs = ssl.enum_certificates(store)
        except OSError:
            continue
        for cert, encoding, _trust in certs:
            if encoding == "x509_asn":
                chunks.append(ssl.DER_cert_to_PEM_cert(cert))
    if not chunks:
        return False
    bundle.parent.mkdir(exist_ok=True)
    bundle.write_text("".join(chunks))
    return True


def _ensure_ssl_trust() -> None:
    """In corporate networks with TLS-inspection proxies, Python's bundled CA
    list may not trust the proxy's root. Export the OS trust store (macOS
    keychain / Windows cert store) to a PEM bundle and point requests + urllib
    + curl at it, once per process.

    No-op on Linux or if SSL_CERT_FILE / REQUESTS_CA_BUNDLE is already set.
    """
    if os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("SSL_CERT_FILE"):
        return

    system = platform.system()
    if system == "Darwin":
        bundle = Path("./cache/macos_ca_bundle.pem").resolve()
        if not bundle.exists() and not _export_macos_certs(bundle):
            return
    elif system == "Windows":
        bundle = Path("./cache/windows_ca_bundle.pem").resolve()
        if not bundle.exists() and not _export_windows_certs(bundle):
            return
    else:
        return

    os.environ["REQUESTS_CA_BUNDLE"] = str(bundle)
    os.environ["SSL_CERT_FILE"] = str(bundle)
    # curl_cffi (used by newer yfinance) follows curl's convention.
    os.environ.setdefault("CURL_CA_BUNDLE", str(bundle))


_ensure_ssl_trust()


_SP500_URL = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
# The change table lived on the list page until it moved here in 2026. Both are
# tried, so a move back does not break the mask.
_SP500_CHANGES_URLS = (
    "https://en.wikipedia.org/wiki/Historical_components_of_the_S%26P_500",
    _SP500_URL,
)


def _fetch_tables(url: str) -> list[pd.DataFrame]:
    resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
    resp.raise_for_status()
    return pd.read_html(StringIO(resp.text))


def get_sp500_tickers() -> list[str]:
    """Current S&P 500 tickers from Wikipedia. Cached on disk with 24h TTL."""
    cached = cache.load_tickers()
    if cached is not None:
        return cached

    table = _fetch_tables(_SP500_URL)[0]
    tickers = table["Symbol"].astype(str).tolist()
    # Yahoo uses '-' where Wikipedia uses '.' (e.g. BRK.B -> BRK-B)
    tickers = [t.replace(".", "-") for t in tickers]
    cache.save_tickers(tickers)
    return tickers


def _iso_date(cell) -> str | None:
    when = pd.to_datetime(cell, errors="coerce")
    return None if pd.isna(when) else when.strftime("%Y-%m-%d")


def get_sp500_metadata() -> dict[str, dict]:
    """Per-ticker name, GICS sector and sub-industry, and the date the company
    joined the index, from Wikipedia. 24h disk cache.

    Returns: {"AAPL": {"name": "Apple Inc.", "sector": "Information Technology",
    "sub_industry": "Technology Hardware, Storage & Peripherals",
    "date_added": "1982-11-30"}, ...}
    """
    cached = cache.load_metadata()
    # A file written before sub_industry and date_added existed is refetched, and
    # still served when the page cannot be reached.
    if cached and all("date_added" in m for m in cached.values()):
        return cached

    try:
        table = _fetch_tables(_SP500_URL)[0]
    except Exception:
        if cached:
            return cached
        raise

    metadata: dict[str, dict] = {}
    for _, row in table.iterrows():
        symbol = str(row["Symbol"]).replace(".", "-")
        metadata[symbol] = {
            "name": str(row.get("Security", "")),
            "sector": str(row.get("GICS Sector", "")),
            "sub_industry": str(row.get("GICS Sub-Industry", "")),
            "date_added": _iso_date(row.get("Date added")),
        }
    cache.save_metadata(metadata)
    return metadata


_ADDED = ("Added", "Ticker")
_REMOVED = ("Removed", "Ticker")


def _change_ticker(cell) -> str | None:
    if pd.isna(cell):
        return None
    text = str(cell).strip().replace(".", "-")
    return None if text in ("", "-", "—", "nan") else text


def _normalize_changes_table(table: pd.DataFrame) -> tuple[list[dict], int]:
    """Wikipedia's "Selected changes" table as newest-first
    ``{date, added, removed, removed_name, reason}`` rows, plus how many rows had
    no readable date. The date column's label differs between index pages, so it is taken as
    the first column that is not part of Added or Removed."""
    date_col = next(c for c in table.columns if c[0] not in ("Added", "Removed"))
    name_col = ("Removed", "Security")
    reason_col = next((c for c in table.columns if str(c[0]).startswith("Reason")), None)
    dates = pd.to_datetime(table[date_col], errors="coerce", format="mixed")
    rows: list[dict] = []
    dropped = 0
    for i, when in enumerate(dates):
        added = _change_ticker(table[_ADDED].iloc[i])
        removed = _change_ticker(table[_REMOVED].iloc[i])
        if added is None and removed is None:
            continue
        if pd.isna(when):
            dropped += 1
            continue
        reason = "" if reason_col is None else table[reason_col].iloc[i]
        name = table[name_col].iloc[i] if name_col in table.columns else ""
        rows.append({
            "date": when.strftime("%Y-%m-%d"),
            "added": added,
            "removed": removed,
            "removed_name": "" if pd.isna(name) else str(name),
            "reason": "" if pd.isna(reason) else str(reason),
        })
    rows.sort(key=lambda r: r["date"], reverse=True)
    return rows, dropped


def get_sp500_changes() -> dict:
    """``{fetched_at, changes, dropped}``: the S&P 500 index changes Wikipedia
    lists, newest first. 24h disk cache. When no page can be read or none carries
    the table, an older copy is served with ``stale: True``. Raises when there is
    none; the caller decides the fallback."""
    cached = cache.load_changes()
    if cached is not None:
        return cached
    error: Exception = ValueError("no index-change table on the S&P 500 pages")
    for url in _SP500_CHANGES_URLS:
        try:
            tables = _fetch_tables(url)
        except Exception as exc:
            error = exc
            continue
        for table in tables:
            if (isinstance(table.columns, pd.MultiIndex)
                    and _ADDED in table.columns and _REMOVED in table.columns):
                changes, dropped = _normalize_changes_table(table)
                if changes:
                    return cache.save_changes(changes, dropped)
    old = cache.load_changes(any_age=True)
    if old is not None:
        return {**old, "stale": True}
    raise error


def _fetch_prices(tickers: list[str], start: str, end: str) -> pd.DataFrame:
    """Raw yfinance download. Adjusted close, daily."""
    data = yf.download(
        tickers,
        start=start,
        end=end,
        auto_adjust=True,
        progress=False,
        threads=True,
    )
    # yfinance returns multi-index columns when given >1 ticker
    if isinstance(data.columns, pd.MultiIndex):
        prices = data["Close"]
    else:
        prices = data[["Close"]].rename(columns={"Close": tickers[0]}) if len(tickers) == 1 else data
    prices = prices.dropna(axis=1, how="all")
    return prices


def get_prices(
    tickers: list[str],
    start: str,
    end: str,
    on_status: Callable[[str], None] | None = None,
    optional: bool = False,
) -> pd.DataFrame:
    """Cache-aware price fetcher. Returns DataFrame[date, ticker] of adjusted closes.
    ``optional`` is for tickers Yahoo may not have; see :func:`cache.get_prices_cached`.

    `on_status(msg)` is called with progress strings ("cache hit", "fetching delta...")
    so the UI can surface them.
    """
    return cache.get_prices_cached(tickers, start, end, _fetch_prices, on_status=on_status,
                                   optional=optional)


def get_universe(name: str) -> tuple[list[str], dict[str, dict]]:
    """Resolve a universe key to (tickers, metadata).

    Supported keys: "sp500", "global_etfs", "us_sector_etfs".
    """
    if name == "sp500":
        return get_sp500_tickers(), get_sp500_metadata()
    from lib import universes
    if name == "global_etfs":
        return universes.get_global_etfs()
    if name == "us_sector_etfs":
        return universes.get_us_sector_etfs()
    raise ValueError(f"Unknown universe: {name!r}")


def to_monthly_returns(prices: pd.DataFrame) -> pd.DataFrame:
    """Daily prices -> monthly returns (last close of each month).

    ``fill_method=None`` so a month with no price stays NaN instead of being
    forward-filled to a fake 0% return (which would keep a delisted/halted name
    eligible for ranking on a stale price).
    """
    monthly = prices.resample("ME").last()
    return monthly.pct_change(fill_method=None).dropna(how="all")
