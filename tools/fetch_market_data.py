"""
Download real Binance history for the backtest.

Two datasets, both written to backtest/data/:

  1. Perpetual klines (Binance USD-M futures): open/high/low/close + base & quote
     volume + trade count + taker-buy volume, at a chosen interval over N days.
     Default: ~3 months of 1-minute BTC/ETH/SOL.  ->  crypto_<interval>_<days>d.csv
                                                       crypto_<interval>_<days>d_full.csv

  2. (Optional, --hf-days) A recent high-frequency 1-SECOND slice from Binance SPOT
     (futures klines do not support a 1s interval; spot is a near-perfect proxy at
     this horizon). Used to demonstrate the maker at high frequency, where the
     bid-ask bounce dominates over informed momentum.  ->  crypto_1s_<hf-days>d.csv

Klines do not carry historical best bid/ask, so bid/ask are modelled around the
close with a per-symbol half-spread (the same convention the simulated book uses);
this is documented in the report. `mid` is the close.

Usage:
    python tools/fetch_market_data.py --days 92 --interval 1m --hf-days 3
"""

from __future__ import annotations

import argparse
import json
import time
import urllib.error
import urllib.request
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = PROJECT_ROOT / "backtest" / "data"

FUTURES_URL = "https://fapi.binance.com/fapi/v1/klines"   # USD-M perps (>= 1m)
SPOT_URL = "https://api.binance.com/api/v3/klines"        # spot (supports 1s)
SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
# Per-symbol modelled half-spread (bps), used only to derive bid/ask from close.
HALF_SPREAD_BPS = {"BTCUSDT": 0.5, "ETHUSDT": 0.75, "SOLUSDT": 1.5}
INTERVAL_MS = {"1s": 1_000, "1m": 60_000, "3m": 180_000, "5m": 300_000}


def _get(url: str, retries: int = 6) -> list:
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "qf635-backtest/1.0"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError) as exc:
            last_err = exc
            time.sleep(1.0 + attempt)  # back off on transient / rate-limit errors
    raise RuntimeError(f"request failed after {retries} retries: {url} ({last_err})")


def fetch_symbol(symbol: str, interval: str, start_ms: int, end_ms: int,
                 base_url: str) -> pd.DataFrame:
    """Page through klines from start to end (1000 rows/request)."""
    step = INTERVAL_MS[interval]
    rows: list[list] = []
    cursor = start_ms
    while cursor < end_ms:
        url = (f"{base_url}?symbol={symbol}&interval={interval}"
               f"&startTime={cursor}&endTime={end_ms}&limit=1000")
        batch = _get(url)
        if not batch:
            break
        rows.extend(batch)
        cursor = batch[-1][0] + step
        if len(batch) < 1000:
            break
        time.sleep(0.2)  # be polite to the public endpoint
    if not rows:
        raise RuntimeError(f"no klines returned for {symbol} {interval}")

    df = pd.DataFrame(rows, columns=[
        "open_time", "open", "high", "low", "close", "volume", "close_time",
        "quote_volume", "trades", "taker_buy_base", "taker_buy_quote", "ignore",
    ])
    df = df.drop_duplicates(subset="open_time").sort_values("open_time")
    df["timestamp"] = pd.to_datetime(df["open_time"], unit="ms")
    for col in ["open", "high", "low", "close", "volume", "quote_volume", "taker_buy_base"]:
        df[col] = df[col].astype(float)
    df["trades"] = df["trades"].astype(int)
    df["symbol"] = symbol
    df["mid"] = df["close"]
    hs = HALF_SPREAD_BPS.get(symbol, 1.0) / 10_000.0
    df["bid"] = df["mid"] * (1.0 - hs)
    df["ask"] = df["mid"] * (1.0 + hs)
    return df.reset_index(drop=True)


def download_set(interval: str, days: int, base_url: str, tag: str) -> None:
    """Download all symbols for an interval/span and write a wide + full CSV."""
    now_ms = int(pd.Timestamp.utcnow().timestamp() * 1000)
    start_ms = now_ms - days * 24 * 60 * 60 * 1000
    long_frames, wide = [], None
    for symbol in SYMBOLS:
        print(f"fetching {symbol} {interval} for {days}d ({base_url.split('//')[1].split('.')[0]}) ...",
              flush=True)
        df = fetch_symbol(symbol, interval, start_ms, now_ms, base_url)
        print(f"  {symbol}: {len(df):,} rows ({df['timestamp'].iloc[0]} -> {df['timestamp'].iloc[-1]})",
              flush=True)
        long_frames.append(df[[
            "timestamp", "symbol", "open", "high", "low", "close", "mid", "bid",
            "ask", "volume", "quote_volume", "trades", "taker_buy_base",
        ]])
        col = df[["timestamp", "mid"]].rename(columns={"mid": symbol})
        wide = col if wide is None else wide.merge(col, on="timestamp", how="inner")

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    wide_path = DATA_DIR / f"crypto_{tag}.csv"
    long_path = DATA_DIR / f"crypto_{tag}_full.csv"
    wide.to_csv(wide_path, index=False)
    pd.concat(long_frames, ignore_index=True).to_csv(long_path, index=False)
    print(f"wrote {wide_path.name} ({len(wide):,} aligned rows, {len(SYMBOLS)} symbols)")
    print(f"wrote {long_path.name} (OHLCV + bid/ask/mid + volume)")


def main() -> None:
    parser = argparse.ArgumentParser(description="Download Binance market data.")
    parser.add_argument("--days", type=int, default=92, help="span of the perp dataset")
    parser.add_argument("--interval", default="1m", choices=["1m", "3m", "5m"])
    parser.add_argument("--hf-days", type=int, default=0,
                        help="if >0, also download this many days of 1-second SPOT data")
    args = parser.parse_args()

    download_set(args.interval, args.days, FUTURES_URL, f"{args.interval}_{args.days}d")
    if args.hf_days > 0:
        download_set("1s", args.hf_days, SPOT_URL, f"1s_{args.hf_days}d")


if __name__ == "__main__":
    main()
