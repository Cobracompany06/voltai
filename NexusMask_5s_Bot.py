#!/usr/bin/env python3
"""
NexusMask 5-Second Pocket Option Bot
-----------------------------------
Demo-only starter using BinaryOptionsToolsV2.

Strategy:
  * 5-second candles, 5-second expiry
  * EMA 8 / EMA 21 trend alignment
  * RSI(2) rebound: cross back above 20 for CALL, below 80 for PUT
  * Volume confirmation when candle volume is available; otherwise a
    candle-range activity proxy is used and labelled as such
  * Only assets paying at least 92% are considered
  * Rank fresh signals and randomize among near-equal top candidates
  * One position at a time; fixed user-entered stake (no martingale)
  * Tracks wins, losses, draws, win rate, P/L and saves stats to JSON

Important:
  * This script refuses real-account sessions by default.
  * A 5-second rescan/re-entry target cannot be guaranteed: broker latency,
    asset count, absent signals, and platform restrictions can delay it.
  * It does not force an order when data is stale, payout drops, or there is
    no valid setup.
"""

from __future__ import annotations

import asyncio
import json
import math
import random
import sys
import time
from collections import deque
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
MIN_PAYOUT = 92.0
CANDLE_PERIOD_SECONDS = 5
TRADE_EXPIRY_SECONDS = 5
POST_CLOSE_GAP_SECONDS = 5.0
CANDLES_TO_FETCH = 40
SCAN_BATCH_SIZE = 8
PAYOUT_REFRESH_SECONDS = 30.0
ASSET_REFRESH_SECONDS = 90.0
SCAN_PAUSE_SECONDS = 0.20
MAX_SIGNAL_AGE_SECONDS = 9.0
TOP_SCORE_TOLERANCE = 5.0
RECENT_ASSET_MEMORY = 2
MIN_ACTIVITY_RATIO = 1.05

STATS_PATH = Path(__file__).with_name("nexusmask_5s_stats.json")

# ---------------------------------------------------------------------------
# Imports / compatibility
# ---------------------------------------------------------------------------
try:
    from BinaryOptionsToolsV2 import PocketOptionAsync  # current documented export
except ImportError:
    try:
        from BinaryOptionsToolsV2.pocketoption import PocketOptionAsync
    except ImportError as exc:
        raise SystemExit(
            "BinaryOptionsToolsV2 is not installed. Run:\n"
            "python -m pip install -U BinaryOptionsToolsV2"
        ) from exc


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def log(message: str) -> None:
    stamp = time.strftime("%H:%M:%S")
    print(f"[{stamp}] {message}", flush=True)


def as_float(value: Any, default: Optional[float] = None) -> Optional[float]:
    try:
        if value is None:
            return default
        result = float(value)
        if not math.isfinite(result):
            return default
        return result
    except (TypeError, ValueError):
        return default


def normalize_payout(value: Any) -> Optional[float]:
    """Accept 92, 92.0 or 0.92 payout representations."""
    payout = as_float(value)
    if payout is None:
        return None
    if 0.0 < payout <= 1.0:
        payout *= 100.0
    return payout if 0.0 < payout <= 200.0 else None


def field(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def ema(values: Sequence[float], period: int) -> float:
    if len(values) < period:
        raise ValueError("Not enough values for EMA")
    alpha = 2.0 / (period + 1.0)
    current = sum(values[:period]) / period
    for value in values[period:]:
        current = (value * alpha) + (current * (1.0 - alpha))
    return current


def rsi_series(values: Sequence[float], period: int = 2) -> List[Optional[float]]:
    result: List[Optional[float]] = [None] * len(values)
    for index in range(period, len(values)):
        gains = 0.0
        losses = 0.0
        for j in range(index - period + 1, index + 1):
            change = values[j] - values[j - 1]
            if change > 0:
                gains += change
            elif change < 0:
                losses -= change
        if losses == 0.0:
            result[index] = 100.0 if gains > 0 else 50.0
        else:
            rs = gains / losses
            result[index] = 100.0 - (100.0 / (1.0 + rs))
    return result


def _candle_value(candle: Dict[str, Any], *keys: str) -> Optional[float]:
    for key in keys:
        value = as_float(candle.get(key))
        if value is not None:
            return value
    return None


def candle_timestamp(candle: Dict[str, Any]) -> float:
    value = as_float(candle.get("time", candle.get("timestamp", 0)), 0.0) or 0.0
    # Convert milliseconds to seconds if the feed returns millisecond stamps.
    if value > 10_000_000_000:
        value /= 1000.0
    return value


def activity_ratio(candles: Sequence[Dict[str, Any]]) -> Tuple[float, str]:
    """Use actual volume/tick-volume when supplied, otherwise candle range proxy."""
    volume_keys = ("volume", "tick_volume", "ticks", "tickVolume")
    volumes: List[Optional[float]] = []
    for candle in candles:
        volume = _candle_value(candle, *volume_keys)
        volumes.append(volume if volume is not None and volume >= 0 else None)

    if len(volumes) >= 6 and all(v is not None for v in volumes[-6:]):
        recent = float(volumes[-1] or 0.0)
        baseline_values = [float(v or 0.0) for v in volumes[-6:-1]]
        baseline = sum(baseline_values) / len(baseline_values)
        if baseline > 0:
            return recent / baseline, "broker volume"

    ranges: List[float] = []
    for candle in candles:
        high = _candle_value(candle, "high")
        low = _candle_value(candle, "low")
        open_price = _candle_value(candle, "open")
        close_price = _candle_value(candle, "close")
        if high is None or low is None or open_price is None or close_price is None:
            ranges.append(0.0)
        else:
            ranges.append(max(high - low, abs(close_price - open_price)))
    if len(ranges) < 6:
        return 0.0, "range proxy"
    baseline = sum(ranges[-6:-1]) / 5.0
    return (ranges[-1] / baseline if baseline > 0 else 0.0), "range proxy"


def load_stats() -> Dict[str, Any]:
    blank = {
        "total": 0,
        "wins": 0,
        "losses": 0,
        "draws": 0,
        "pnl": 0.0,
        "history": [],
    }
    try:
        if STATS_PATH.exists():
            stored = json.loads(STATS_PATH.read_text(encoding="utf-8"))
            if isinstance(stored, dict):
                for key, value in blank.items():
                    stored.setdefault(key, value)
                return stored
    except Exception as exc:
        log(f"Stats file could not be read; starting fresh ({exc})")
    return blank


def save_stats(stats: Dict[str, Any]) -> None:
    try:
        STATS_PATH.write_text(json.dumps(stats, indent=2), encoding="utf-8")
    except Exception as exc:
        log(f"WARNING: Could not save stats: {exc}")


def win_rate(stats: Dict[str, Any]) -> float:
    decided = int(stats.get("wins", 0)) + int(stats.get("losses", 0))
    return (100.0 * int(stats.get("wins", 0)) / decided) if decided else 0.0


# ---------------------------------------------------------------------------
# Strategy and ranking
# ---------------------------------------------------------------------------
def evaluate_asset(
    symbol: str,
    payout: float,
    raw_candles: Sequence[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Return a fresh valid signal, or None."""
    if not raw_candles or payout < MIN_PAYOUT:
        return None

    candles: List[Dict[str, Any]] = []
    for row in raw_candles:
        if not isinstance(row, dict):
            continue
        open_price = _candle_value(row, "open")
        high = _candle_value(row, "high")
        low = _candle_value(row, "low")
        close = _candle_value(row, "close")
        if None in (open_price, high, low, close):
            continue
        candles.append(row)

    if len(candles) < 24:
        return None

    closes = [_candle_value(c, "close") for c in candles]
    if any(value is None for value in closes):
        return None
    close_values = [float(value) for value in closes if value is not None]

    try:
        ema_fast = ema(close_values[-32:], 8)
        ema_slow = ema(close_values[-32:], 21)
    except ValueError:
        return None

    rsi_values = rsi_series(close_values, 2)
    rsi_previous = rsi_values[-2]
    rsi_current = rsi_values[-1]
    if rsi_previous is None or rsi_current is None:
        return None

    ratio, activity_source = activity_ratio(candles)
    if ratio < MIN_ACTIVITY_RATIO:
        return None

    last_close = close_values[-1]
    if last_close <= 0:
        return None

    direction: Optional[str] = None
    if (
        ema_fast > ema_slow
        and last_close > ema_slow
        and rsi_previous <= 20.0
        and rsi_current > 20.0
    ):
        direction = "CALL"
    elif (
        ema_fast < ema_slow
        and last_close < ema_slow
        and rsi_previous >= 80.0
        and rsi_current < 80.0
    ):
        direction = "PUT"

    if direction is None:
        return None

    trend_gap = abs(ema_fast - ema_slow) / last_close * 10_000.0
    trend_points = min(15.0, trend_gap * 2.0)
    activity_points = min(15.0, max(0.0, (ratio - 1.0) * 20.0))
    payout_points = min(5.0, (payout - MIN_PAYOUT) * 0.5)
    score = 60.0 + trend_points + activity_points + payout_points

    last_candle = candles[-1]
    bar_time = candle_timestamp(last_candle)
    candle_close_time = bar_time + CANDLE_PERIOD_SECONDS if bar_time else time.time()

    return {
        "asset": symbol,
        "direction": direction,
        "payout": payout,
        "score": round(score, 2),
        "rsi": round(rsi_current, 2),
        "ema8": ema_fast,
        "ema21": ema_slow,
        "activity_ratio": round(ratio, 2),
        "activity_source": activity_source,
        "candle_time": bar_time,
        "candle_close_time": candle_close_time,
    }


# ---------------------------------------------------------------------------
# Broker helpers
# ---------------------------------------------------------------------------
async def get_universe(client: Any) -> List[Tuple[str, float]]:
    """Get active symbols and their current payouts."""
    active_assets: Any = []
    payout_map: Any = {}

    try:
        active_assets = await client.active_assets()
    except Exception as exc:
        log(f"Active asset lookup failed: {exc}")

    try:
        payout_map = await client.payouts()
    except Exception as exc:
        log(f"Full payout lookup failed: {exc}")

    if not isinstance(payout_map, dict):
        payout_map = {}

    symbols: List[str] = []
    per_asset_payout: Dict[str, float] = {}

    if isinstance(active_assets, dict):
        iterable: Iterable[Tuple[Optional[str], Any]] = active_assets.items()
    elif isinstance(active_assets, list):
        iterable = [(None, item) for item in active_assets]
    else:
        iterable = []

    for asset_key, item in iterable:
        if isinstance(item, str):
            symbol = item
            raw_payout = payout_map.get(symbol)
        elif isinstance(item, dict):
            symbol = item.get("symbol") or item.get("asset") or asset_key or item.get("name")
            raw_payout = item.get("payout", payout_map.get(symbol)) if symbol else None
        else:
            continue
        if not symbol:
            continue
        payout = normalize_payout(raw_payout)
        if payout is not None:
            symbols.append(str(symbol))
            per_asset_payout[str(symbol)] = payout

    # If active_assets is unavailable or does not expose symbols, use payout keys.
    if not symbols:
        for symbol, raw_payout in payout_map.items():
            payout = normalize_payout(raw_payout)
            if payout is not None:
                symbols.append(str(symbol))
                per_asset_payout[str(symbol)] = payout

    eligible = [
        (symbol, payout)
        for symbol, payout in per_asset_payout.items()
        if payout >= MIN_PAYOUT
    ]
    eligible.sort(key=lambda item: item[1], reverse=True)
    return eligible


async def fetch_candles_many(client: Any, symbols: Sequence[str]) -> Dict[str, List[Dict[str, Any]]]:
    """Fetch one batch. Falls back to per-symbol candles for older releases."""
    if not symbols:
        return {}

    method = getattr(client, "candles_many", None)
    if callable(method):
        data = await method(list(symbols), CANDLE_PERIOD_SECONDS, count=CANDLES_TO_FETCH)
        if isinstance(data, dict):
            return {
                str(symbol): list(rows or [])
                for symbol, rows in data.items()
                if isinstance(rows, (list, tuple))
            }

    async def one(symbol: str) -> Tuple[str, List[Dict[str, Any]]]:
        try:
            try:
                rows = await client.candles(symbol, CANDLE_PERIOD_SECONDS, CANDLES_TO_FETCH)
            except TypeError:
                rows = await client.candles(symbol, CANDLE_PERIOD_SECONDS)
            return symbol, list(rows or [])
        except Exception as exc:
            log(f"{symbol}: candle data unavailable ({exc})")
            return symbol, []

    pairs = await asyncio.gather(*(one(symbol) for symbol in symbols), return_exceptions=False)
    return {symbol: rows for symbol, rows in pairs}


async def current_payout(client: Any, symbol: str, fallback: float) -> float:
    try:
        value = await client.payout(symbol)
        payout = normalize_payout(value)
        return payout if payout is not None else 0.0
    except Exception:
        return fallback


async def check_demo_session(client: Any) -> bool:
    """Fail closed unless the library explicitly confirms a demo account."""
    checker = getattr(client, "is_demo", None)
    if not callable(checker):
        raise RuntimeError(
            "This BinaryOptionsToolsV2 version cannot confirm whether the SSID is demo. "
            "Update the package; refusing to trade an unverified account."
        )
    is_demo = checker()  # documented as synchronous in current API
    if is_demo is not True:
        if is_demo is False:
            raise RuntimeError(
                "A REAL account session was detected. This build is demo-only; no order was placed."
            )
        raise RuntimeError("Account type could not be verified. No order was placed.")
    return True


# ---------------------------------------------------------------------------
# Trading loop
# ---------------------------------------------------------------------------
async def run_bot(ssid: str, stake: float) -> None:
    stats = load_stats()
    last_traded_candle: Dict[str, float] = {}
    recent_assets: deque[str] = deque(maxlen=RECENT_ASSET_MEMORY)
    candidate_pool: Dict[str, Dict[str, Any]] = {}

    log("Connecting to Pocket Option...")
    async with PocketOptionAsync(ssid) as client:
        wait_assets = getattr(client, "wait_for_assets", None)
        if callable(wait_assets):
            await wait_assets(timeout=45.0)
        else:
            await asyncio.sleep(5.0)

        if hasattr(client, "is_ssid_valid") and not client.is_ssid_valid():
            raise RuntimeError("Pocket Option rejected the supplied SSID.")

        await check_demo_session(client)
        balance = await client.balance()
        log(f"DEMO session confirmed | Balance: {balance}")

        eligible = await get_universe(client)
        if not eligible:
            raise RuntimeError(
                f"No active assets currently meet the {MIN_PAYOUT:.0f}% payout threshold."
            )

        log(f"Payout scan: {len(eligible)} active assets at {MIN_PAYOUT:.0f}%+.")
        log("Strategy: EMA 8/21 + RSI(2) 20/80 rebound + activity confirmation.")
        log(f"Fixed stake: {stake:g} | Expiry: {TRADE_EXPIRY_SECONDS}s | Post-close gap: {POST_CLOSE_GAP_SECONDS:.0f}s")
        log(
            f"Persistent stats: {stats['total']} trades | "
            f"Win rate: {win_rate(stats):.2f}% | P/L: {float(stats['pnl']):.2f}"
        )
        log("Bot running. Press Ctrl+C to stop.\n")

        cursor = 0
        last_payout_refresh = time.monotonic()
        last_asset_refresh = last_payout_refresh
        next_entry_time = time.monotonic()
        last_full_scan_log = 0.0

        while True:
            loop_now = time.monotonic()

            # Periodically refresh the active payout universe.
            if loop_now - last_payout_refresh >= PAYOUT_REFRESH_SECONDS:
                refreshed = await get_universe(client)
                eligible = refreshed
                last_payout_refresh = loop_now
                candidate_pool.clear()
                log(f"Payout refresh: {len(eligible)} eligible assets at {MIN_PAYOUT:.0f}%+.")

            if loop_now - last_asset_refresh >= ASSET_REFRESH_SECONDS:
                refreshed = await get_universe(client)
                eligible = refreshed
                last_asset_refresh = loop_now
                cursor = 0
                candidate_pool.clear()
                log(f"Asset universe refreshed: {len(eligible)} eligible assets.")

            if not eligible:
                log("No 92%+ assets currently available; continuing to monitor.")
                await asyncio.sleep(1.0)
                continue

            # Rotate through all payout-qualified symbols in small batches.
            start = cursor
            end = min(cursor + SCAN_BATCH_SIZE, len(eligible))
            batch = eligible[start:end]
            cursor = 0 if end >= len(eligible) else end
            batch_symbols = [symbol for symbol, _ in batch]
            payout_lookup = {symbol: payout for symbol, payout in batch}

            try:
                candle_map = await fetch_candles_many(client, batch_symbols)
            except Exception as exc:
                log(f"Market scan error: {exc}")
                await asyncio.sleep(0.5)
                continue

            scanned_at = time.time()
            for symbol, payout in batch:
                rows = candle_map.get(symbol, [])
                signal = evaluate_asset(symbol, payout, rows)
                if signal is None:
                    # Remove an old signal for this symbol when the latest scan
                    # no longer confirms it.
                    candidate_pool.pop(symbol, None)
                    continue

                candle_time = float(signal.get("candle_time", 0.0))
                if candle_time and candle_time <= last_traded_candle.get(symbol, -1.0):
                    continue
                signal_age = scanned_at - float(signal.get("candle_close_time", scanned_at))
                if signal_age > MAX_SIGNAL_AGE_SECONDS or signal_age < -2.0:
                    continue
                candidate_pool[symbol] = signal

            # Expire stale candidates; do not trade a signal from an old candle.
            now_wall = time.time()
            for symbol in list(candidate_pool.keys()):
                candidate = candidate_pool[symbol]
                age = now_wall - float(candidate.get("candle_close_time", now_wall))
                if age > MAX_SIGNAL_AGE_SECONDS or age < -2.0:
                    candidate_pool.pop(symbol, None)

            # Choose only among the best fresh signals. Randomization is limited
            # to candidates close to the top score, not arbitrary low-ranked assets.
            fresh_candidates = list(candidate_pool.values())
            fresh_candidates = [
                item for item in fresh_candidates
                if float(item.get("candle_time", 0.0)) > last_traded_candle.get(item["asset"], -1.0)
            ]

            if fresh_candidates and time.monotonic() >= next_entry_time:
                fresh_candidates.sort(key=lambda item: item["score"], reverse=True)
                best_score = float(fresh_candidates[0]["score"])
                top_tier = [
                    item for item in fresh_candidates
                    if best_score - float(item["score"]) <= TOP_SCORE_TOLERANCE
                ]
                if len(top_tier) > 1:
                    diversified = [item for item in top_tier if item["asset"] not in recent_assets]
                    if diversified:
                        top_tier = diversified
                chosen = random.choice(top_tier)
                symbol = chosen["asset"]

                # Recheck payout immediately before placing an order.
                live_payout = await current_payout(
                    client, symbol, float(chosen.get("payout", payout_lookup.get(symbol, 0.0)))
                )
                if live_payout < MIN_PAYOUT:
                    candidate_pool.pop(symbol, None)
                    log(f"{symbol}: payout fell below {MIN_PAYOUT:.0f}%; returning to scan.")
                    continue

                # Final session guard: never submit an order if the account type
                # changed or cannot be verified as demo.
                await check_demo_session(client)

                direction = str(chosen["direction"])
                log(
                    f"RANKED ENTRY | {symbol} | {direction} | payout {live_payout:.1f}% | "
                    f"score {chosen['score']:.2f} | RSI2 {chosen['rsi']:.1f} | "
                    f"activity {chosen['activity_ratio']:.2f}x ({chosen['activity_source']})"
                )

                # Do not retry an uncertain order submission: that could create
                # duplicate trades if the server accepted the first request.
                try:
                    if direction == "CALL":
                        trade_id, opened_trade = await client.buy(
                            asset=symbol,
                            amount=stake,
                            time=TRADE_EXPIRY_SECONDS,
                            check_win=False,
                        )
                    else:
                        trade_id, opened_trade = await client.sell(
                            asset=symbol,
                            amount=stake,
                            time=TRADE_EXPIRY_SECONDS,
                            check_win=False,
                        )
                except Exception as exc:
                    log(f"ORDER NOT CONFIRMED for {symbol}; not retrying automatically: {exc}")
                    candidate_pool.pop(symbol, None)
                    await asyncio.sleep(0.5)
                    continue

                candle_time = float(chosen.get("candle_time", 0.0))
                last_traded_candle[symbol] = candle_time
                recent_assets.append(symbol)
                candidate_pool.pop(symbol, None)
                log(f"ORDER ACCEPTED | id={trade_id} | {symbol} {direction} | stake={stake:g} | expiry=5s")

                # Wait for broker settlement and record the authoritative result.
                try:
                    try:
                        settled = await client.check_win(trade_id, timeout_seconds=25.0)
                    except TypeError:
                        settled = await client.check_win(trade_id)
                except Exception as exc:
                    log(
                        f"Settlement could not be confirmed for {trade_id}: {exc}. "
                        "The bot will not assume win/loss or open another position until the next cycle."
                    )
                    # Prevent immediate re-entry after an unresolved trade.
                    next_entry_time = time.monotonic() + POST_CLOSE_GAP_SECONDS
                    await asyncio.sleep(1.0)
                    continue

                result = str(field(settled, "result", "unknown")).lower()
                profit = as_float(field(settled, "profit", None), None)
                if profit is None:
                    # Some library releases expose net profit under a different key.
                    profit = as_float(field(settled, "pnl", 0.0), 0.0) or 0.0

                stats["total"] = int(stats.get("total", 0)) + 1
                if result == "win" or bool(field(settled, "is_win", False)):
                    stats["wins"] = int(stats.get("wins", 0)) + 1
                    outcome = "WIN"
                elif result == "loss" or bool(field(settled, "is_loss", False)):
                    stats["losses"] = int(stats.get("losses", 0)) + 1
                    outcome = "LOSS"
                else:
                    stats["draws"] = int(stats.get("draws", 0)) + 1
                    outcome = "DRAW/UNCLASSIFIED"

                stats["pnl"] = round(float(stats.get("pnl", 0.0)) + float(profit), 8)
                stats.setdefault("history", []).append({
                    "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "asset": symbol,
                    "direction": direction,
                    "stake": stake,
                    "payout": live_payout,
                    "result": outcome,
                    "profit": float(profit),
                    "score": float(chosen["score"]),
                })
                # Keep the stats file compact.
                stats["history"] = stats["history"][-500:]
                save_stats(stats)

                log(
                    f"CLOSED | {outcome} | profit {profit:+.2f} | "
                    f"trades {stats['total']} | wins {stats['wins']} | losses {stats['losses']} | "
                    f"draws {stats['draws']} | win rate {win_rate(stats):.2f}% | "
                    f"net P/L {float(stats['pnl']):+.2f}"
                )

                # Start the next scan immediately, but do not submit another
                # order until at least 5 seconds after confirmed settlement.
                next_entry_time = time.monotonic() + POST_CLOSE_GAP_SECONDS

            # A small pause prevents a hot loop. The next scan may be delayed by
            # broker/network pacing; 5 seconds is a target, not a guarantee.
            await asyncio.sleep(SCAN_PAUSE_SECONDS)


def prompt_inputs() -> Tuple[str, float]:
    print("=" * 58)
    print("              NEXUSMASK 5-SECOND BOT")
    print("=" * 58)
    print("DEMO ONLY | EMA 8/21 + RSI(2) + activity filter")
    print("Paste your Pocket Option DEMO SSID below. Do not share it.\n")

    ssid = input("Pocket Option DEMO SSID: ").strip()
    if not ssid:
        raise ValueError("SSID cannot be empty.")

    stake_raw = input("Fixed stake per trade (example 1): ").strip()
    stake = as_float(stake_raw)
    if stake is None or stake <= 0:
        raise ValueError("Stake must be a positive number.")
    return ssid, stake


def main() -> None:
    try:
        ssid, stake = prompt_inputs()
        asyncio.run(run_bot(ssid, stake))
    except KeyboardInterrupt:
        print("\nNexusMask stopped by user.", flush=True)
    except Exception as exc:
        print(f"\nFATAL: {exc}", file=sys.stderr, flush=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
