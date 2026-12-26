"""Server-side validation for NexusMask web sessions."""
from __future__ import annotations

import math
from typing import Any, Mapping

EXPIRY_ANALYSIS_SECONDS = {
    5: 5,
    10: 5,
    15: 5,
    30: 15,
    60: 30,
    120: 60,
    180: 60,
}


def _number(data: Mapping[str, Any], key: str, *, minimum: float, maximum: float | None = None) -> float:
    try:
        value = float(data[key])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"{key.replace('_', ' ').capitalize()} must be a number.") from exc
    if not math.isfinite(value) or value < minimum or (maximum is not None and value > maximum):
        limit = f" and no more than {maximum:g}" if maximum is not None else ""
        raise ValueError(f"{key.replace('_', ' ').capitalize()} must be at least {minimum:g}{limit}.")
    return value


def validate_session_settings(payload: Mapping[str, Any], account_balance: float) -> dict[str, Any]:
    """Validate UI settings again on the server; never trust browser validation."""
    mode = str(payload.get("mode", "")).lower()
    if mode not in {"demo", "live"}:
        raise ValueError("Choose DEMO or LIVE account mode.")
    if mode == "live" and payload.get("live_confirmed") is not True:
        raise ValueError("Live trading requires explicit acknowledgement.")

    try:
        expiry = int(payload["expiry_seconds"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Choose a valid trade expiry.") from exc
    if expiry not in EXPIRY_ANALYSIS_SECONDS:
        raise ValueError("Supported expiries are 5, 10, 15, 30, 60, 120 and 180 seconds.")

    try:
        timeframe = int(payload["timeframe_seconds"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Analysis timeframe is invalid.") from exc
    expected_timeframe = EXPIRY_ANALYSIS_SECONDS[expiry]
    if timeframe != expected_timeframe:
        raise ValueError("Analysis timeframe does not match the selected expiry.")

    stake = _number(payload, "stake", minimum=0.01)
    min_payout = _number(payload, "min_payout", minimum=92, maximum=200)
    take_profit = _number(payload, "take_profit", minimum=0.01)
    stop_loss = _number(payload, "stop_loss", minimum=0.01)

    try:
        levels = int(payload["martingale_max_level"])
        max_trades = int(payload["max_trades"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Martingale levels and maximum trades must be whole numbers.") from exc
    if levels < 0 or levels > 10:
        raise ValueError("Martingale recovery levels must be from 0 to 10.")
    if max_trades < 1 or max_trades > (100 if mode == "live" else 10000):
        cap = 100 if mode == "live" else 10000
        raise ValueError(f"Maximum trades must be from 1 to {cap} for {mode.upper()} mode.")

    if stake > stop_loss + 1e-9:
        raise ValueError("The base stake cannot exceed the session stop-loss.")

    ladder_exposure = stake * (2 ** (levels + 1) - 1)
    if not math.isfinite(account_balance) or account_balance <= 0:
        raise ValueError("The broker account balance could not be verified.")
    if stake > account_balance + 1e-9:
        raise ValueError("The base stake exceeds the verified account balance.")
    if mode == "live" and stop_loss > account_balance * 0.10 + 1e-9:
        raise ValueError("Live stop-loss is capped at 10% of the verified account balance.")

    return {
        "mode": mode,
        "live_confirmed": mode == "live",
        "expiry_seconds": expiry,
        "timeframe_seconds": timeframe,
        "stake": stake,
        "min_payout": min_payout,
        "take_profit": take_profit,
        "stop_loss": stop_loss,
        "max_trades": max_trades,
        "martingale_max_level": levels,
        "martingale_multiplier": 2.0,
        "ladder_exposure": round(ladder_exposure, 8),
    }
