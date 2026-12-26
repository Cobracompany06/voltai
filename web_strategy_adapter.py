"""Web adapter around the original, unchanged NexusMask strategy module.

This adapter only supplies a configurable candle-fetch timeframe and payout
floor to the web session runner. Signal evaluation itself is delegated to the
original standalone bot implementation without rewriting its signal rules.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Sequence, Tuple

from . import NexusMask_5s_Bot as _base

# Expose the original strategy timing/ranking constants to the web runner.
CANDLE_PERIOD_SECONDS = _base.CANDLE_PERIOD_SECONDS
POST_CLOSE_GAP_SECONDS = _base.POST_CLOSE_GAP_SECONDS
SCAN_BATCH_SIZE = _base.SCAN_BATCH_SIZE
PAYOUT_REFRESH_SECONDS = _base.PAYOUT_REFRESH_SECONDS
ASSET_REFRESH_SECONDS = _base.ASSET_REFRESH_SECONDS
SCAN_PAUSE_SECONDS = _base.SCAN_PAUSE_SECONDS
MAX_SIGNAL_AGE_SECONDS = _base.MAX_SIGNAL_AGE_SECONDS
TOP_SCORE_TOLERANCE = _base.TOP_SCORE_TOLERANCE
RECENT_ASSET_MEMORY = _base.RECENT_ASSET_MEMORY
MIN_PAYOUT = _base.MIN_PAYOUT


async def get_universe(client: Any, min_payout: float = MIN_PAYOUT) -> List[Tuple[str, float]]:
    """Use the original active-asset/payout scanner, then apply the UI floor."""
    eligible = await _base.get_universe(client)
    return [(symbol, payout) for symbol, payout in eligible if payout >= min_payout]


async def fetch_candles_many(
    client: Any,
    symbols: Sequence[str],
    candle_period_seconds: int = CANDLE_PERIOD_SECONDS,
) -> Dict[str, List[Dict[str, Any]]]:
    """Fetch at the selected analysis timeframe; preserve original 5s path."""
    if candle_period_seconds == CANDLE_PERIOD_SECONDS:
        return await _base.fetch_candles_many(client, symbols)
    if not symbols:
        return {}

    method = getattr(client, "candles_many", None)
    if callable(method):
        data = await method(list(symbols), candle_period_seconds, count=_base.CANDLES_TO_FETCH)
        if isinstance(data, dict):
            return {
                str(symbol): list(rows or [])
                for symbol, rows in data.items()
                if isinstance(rows, (list, tuple))
            }

    async def one(symbol: str) -> Tuple[str, List[Dict[str, Any]]]:
        try:
            try:
                rows = await client.candles(symbol, candle_period_seconds, _base.CANDLES_TO_FETCH)
            except TypeError:
                rows = await client.candles(symbol, candle_period_seconds)
            return symbol, list(rows or [])
        except Exception as exc:
            _base.log(f"{symbol}: candle data unavailable ({exc})")
            return symbol, []

    pairs = await asyncio.gather(*(one(symbol) for symbol in symbols), return_exceptions=False)
    return {symbol: rows for symbol, rows in pairs}


def evaluate_asset(
    symbol: str,
    payout: float,
    raw_candles: Sequence[Dict[str, Any]],
    candle_period_seconds: int = CANDLE_PERIOD_SECONDS,
    min_payout: float = MIN_PAYOUT,
) -> Dict[str, Any] | None:
    """Delegate signal math to the original bot and adjust only freshness time."""
    if payout < min_payout:
        return None
    signal = _base.evaluate_asset(symbol, payout, raw_candles)
    if signal is not None:
        candle_time = float(signal.get("candle_time", 0.0))
        signal["candle_close_time"] = (
            candle_time + candle_period_seconds if candle_time else time.time()
        )
    return signal


current_payout = _base.current_payout
