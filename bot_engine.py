"""Web-session runner around the existing NexusMask signal strategy.

The EMA/RSI/activity signal rules are imported from bot/NexusMask_5s_Bot.py.
This module adds only configurable analysis/expiry and session risk controls.
"""
from __future__ import annotations

import asyncio
import random
import time
from collections import deque
from datetime import datetime
from typing import Any, Callable

from .risk import validate_session_settings

StatusCallback = Callable[[dict[str, Any]], None]
EventCallback = Callable[[str, str], None]


def _field(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _as_float(value: Any, default: float | None = None) -> float | None:
    try:
        result = float(value)
        return result if result == result and abs(result) != float("inf") else default
    except (TypeError, ValueError):
        return default


async def _mode_confirmed(client: Any, mode: str) -> None:
    checker = getattr(client, "is_demo", None)
    if not callable(checker):
        raise RuntimeError("The broker library cannot verify the account mode; no order was placed.")
    value = checker()
    if hasattr(value, "__await__"):
        value = await value
    if value is None:
        raise RuntimeError("The broker account mode could not be verified; no order was placed.")
    expected_demo = mode == "demo"
    if bool(value) != expected_demo:
        expected = "DEMO" if expected_demo else "LIVE"
        raise RuntimeError(f"The linked broker account is not a verified {expected} account; no order was placed.")


async def run_web_session(
    client: Any,
    raw_settings: dict[str, Any],
    stop_event: asyncio.Event,
    on_status: StatusCallback,
    on_event: EventCallback,
) -> dict[str, Any]:
    """Run one user's session until TP, SL, max trades or a stop request.

    TP/SL are realized session-P/L limits. The currently open fixed-expiry
    contract is allowed to settle; then the engine prevents another entry.
    """
    try:
        from bot import web_strategy_adapter as strategy
    except SystemExit as exc:
        raise RuntimeError(str(exc)) from exc

    balance_before = _as_float(await client.balance(), 0.0) or 0.0
    settings = validate_session_settings(raw_settings, balance_before)
    mode = settings["mode"]
    await _mode_confirmed(client, mode)

    wait_assets = getattr(client, "wait_for_assets", None)
    if callable(wait_assets):
        await wait_assets(timeout=45.0)

    expiry = settings["expiry_seconds"]
    period = settings["timeframe_seconds"]
    base_stake = settings["stake"]
    max_level = settings["martingale_max_level"]
    min_payout = settings["min_payout"]
    take_profit = settings["take_profit"]
    stop_loss = settings["stop_loss"]
    max_trades = settings["max_trades"]

    started = time.monotonic()
    start_wall = time.time()
    pnl = 0.0
    current_balance = balance_before
    trades = wins = losses = draws = 0
    martingale_level = 0
    max_level_seen = 0
    last_traded_candle: dict[str, float] = {}
    recent_assets: deque[str] = deque(maxlen=strategy.RECENT_ASSET_MEMORY)
    candidate_pool: dict[str, dict[str, Any]] = {}
    history: list[dict[str, Any]] = []
    reason = "Session completed."
    final_status = "completed"

    def publish(**extra: Any) -> None:
        snapshot = {
            "status": "running",
            "mode": mode,
            "trades": trades,
            "wins": wins,
            "losses": losses,
            "draws": draws,
            "pnl": round(pnl, 8),
            "win_rate": round(100.0 * wins / (wins + losses), 2) if wins + losses else 0.0,
            "account_balance": round(balance_before + pnl, 8),
            "expiry_seconds": expiry,
            "timeframe_seconds": period,
            "take_profit": take_profit,
            "stop_loss": stop_loss,
            "martingale_level": martingale_level,
            "martingale_max_level": max_level,
            "max_martingale_level_seen": max_level_seen,
            "current_stake": round(base_stake * (2 ** martingale_level), 8),
            "max_trades": max_trades,
            **extra,
        }
        on_status(snapshot)

    def event(message: str, style: str = "") -> None:
        on_event(message, style)

    period_label = {5: "5-second candles", 15: "15-second candles", 30: "30-second candles", 60: "1-minute candles"}.get(period, f"{period}s candles")
    event(f"{mode.upper()} session connected | balance {balance_before:.2f}", "green")
    event(f"Existing strategy active | EMA 8/21 + RSI(2) rebound + activity filter", "")
    event(f"Trade expiry {expiry}s | analysis {period_label} | base stake {base_stake:g}", "")
    event(f"Martingale: x2 | {max_level} recovery level(s) | TP +{take_profit:g} | SL -{stop_loss:g}", "yellow")
    publish(status="running")

    eligible = await strategy.get_universe(client, min_payout=min_payout)
    last_payout_refresh = time.monotonic()
    last_asset_refresh = last_payout_refresh
    cursor = 0
    candidate_pool.clear()
    next_entry_time = time.monotonic()
    last_empty_notice = 0.0
    max_signal_age = max(strategy.MAX_SIGNAL_AGE_SECONDS, period * 2.0)

    while not stop_event.is_set():
        now = time.monotonic()
        if now - last_payout_refresh >= strategy.PAYOUT_REFRESH_SECONDS:
            eligible = await strategy.get_universe(client, min_payout=min_payout)
            last_payout_refresh = now
            candidate_pool.clear()
            event(f"Payout universe refreshed: {len(eligible)} eligible assets at {min_payout:g}%+", "")
        if now - last_asset_refresh >= strategy.ASSET_REFRESH_SECONDS:
            eligible = await strategy.get_universe(client, min_payout=min_payout)
            last_asset_refresh = now
            cursor = 0
            candidate_pool.clear()
        if not eligible:
            if time.monotonic() - last_empty_notice >= 30:
                event(f"No active assets currently meet {min_payout:g}% payout; monitoring continues.", "yellow")
                last_empty_notice = time.monotonic()
            await asyncio.sleep(1.0)
            continue

        start = cursor
        end = min(cursor + strategy.SCAN_BATCH_SIZE, len(eligible))
        batch = eligible[start:end]
        cursor = 0 if end >= len(eligible) else end
        symbols = [symbol for symbol, _ in batch]
        try:
            candle_map = await strategy.fetch_candles_many(client, symbols, candle_period_seconds=period)
        except Exception as exc:
            event(f"Market data temporarily unavailable: {type(exc).__name__}; retrying scan.", "yellow")
            await asyncio.sleep(0.5)
            continue

        scanned_at = time.time()
        payout_lookup = {symbol: payout for symbol, payout in batch}
        for symbol, payout in batch:
            signal = strategy.evaluate_asset(
                symbol,
                payout,
                candle_map.get(symbol, []),
                candle_period_seconds=period,
                min_payout=min_payout,
            )
            if signal is None:
                candidate_pool.pop(symbol, None)
                continue
            candle_time = float(signal.get("candle_time", 0.0))
            if candle_time and candle_time <= last_traded_candle.get(symbol, -1.0):
                continue
            age = scanned_at - float(signal.get("candle_close_time", scanned_at))
            if age > max_signal_age or age < -2.0:
                continue
            candidate_pool[symbol] = signal

        wall_now = time.time()
        for symbol in list(candidate_pool):
            candidate = candidate_pool[symbol]
            age = wall_now - float(candidate.get("candle_close_time", wall_now))
            if age > max_signal_age or age < -2.0:
                candidate_pool.pop(symbol, None)

        fresh = [
            item for item in candidate_pool.values()
            if float(item.get("candle_time", 0.0)) > last_traded_candle.get(item["asset"], -1.0)
        ]
        if stop_event.is_set():
            final_status = "stopped"
            reason = "Session stop requested; no new contract was opened."
            break

        if fresh and time.monotonic() >= next_entry_time:
            fresh.sort(key=lambda item: item["score"], reverse=True)
            best_score = float(fresh[0]["score"])
            top_tier = [item for item in fresh if best_score - float(item["score"]) <= strategy.TOP_SCORE_TOLERANCE]
            if len(top_tier) > 1:
                diversified = [item for item in top_tier if item["asset"] not in recent_assets]
                if diversified:
                    top_tier = diversified
            chosen = random.choice(top_tier)
            symbol = chosen["asset"]
            payout = await strategy.current_payout(client, symbol, float(chosen.get("payout", payout_lookup.get(symbol, 0.0))))
            if payout < min_payout:
                candidate_pool.pop(symbol, None)
                continue

            # Keep SL independent from the configured ladder. If a recovery
            # step no longer fits the remaining loss budget/balance, reset to
            # the base stake when that is still safe; otherwise halt entries.
            order_stake = round(base_stake * (2 ** martingale_level), 8)
            remaining_loss_budget = max(0.0, stop_loss + pnl)
            if order_stake > remaining_loss_budget + 1e-9 or order_stake > current_balance + 1e-9:
                if martingale_level > 0 and base_stake <= remaining_loss_budget + 1e-9 and base_stake <= current_balance + 1e-9:
                    martingale_level = 0
                    order_stake = round(base_stake, 8)
                    event("Risk guard: recovery stake exceeded remaining SL budget or balance; Martingale reset to base stake.", "yellow")
                else:
                    reason = "Stopped before the next order: even the base stake would breach the remaining stop-loss budget or available balance."
                    event(reason, "yellow")
                    break
            if trades >= max_trades:
                reason = f"Maximum trades reached ({max_trades})."
                break

            if stop_event.is_set():
                final_status = "stopped"
                reason = "Session stop requested before order submission; no new contract was opened."
                break
            await _mode_confirmed(client, mode)
            direction = str(chosen["direction"])
            event(
                f"ENTRY | {symbol} {direction} | stake {order_stake:g} | expiry {expiry}s | payout {payout:.1f}% | score {chosen['score']:.2f}",
                "yellow",
            )
            try:
                if direction == "CALL":
                    trade_id, _opened = await client.buy(asset=symbol, amount=order_stake, time=expiry, check_win=False)
                else:
                    trade_id, _opened = await client.sell(asset=symbol, amount=order_stake, time=expiry, check_win=False)
            except Exception as exc:
                event(f"Order was not confirmed for {symbol}; no automatic retry: {type(exc).__name__}.", "red")
                candidate_pool.pop(symbol, None)
                await asyncio.sleep(0.5)
                continue

            last_traded_candle[symbol] = float(chosen.get("candle_time", 0.0))
            recent_assets.append(symbol)
            candidate_pool.pop(symbol, None)
            publish(
                open_trade_id=str(trade_id),
                open_asset=symbol,
                open_direction=direction,
                open_stake=order_stake,
                open_trade_expiry_seconds=expiry,
            )
            event(f"ORDER ACCEPTED | {symbol} {direction} | contract expires in {expiry}s", "")

            try:
                try:
                    settled = await client.check_win(trade_id, timeout_seconds=max(25.0, float(expiry) + 20.0))
                except TypeError:
                    settled = await client.check_win(trade_id)
            except Exception as exc:
                raise RuntimeError(
                    f"Settlement for trade {trade_id} was not confirmed ({type(exc).__name__}). Engine halted to avoid duplicate orders."
                ) from exc

            result = str(_field(settled, "result", "unknown")).lower()
            is_win = result == "win" or _field(settled, "is_win", False) is True
            is_loss = result == "loss" or _field(settled, "is_loss", False) is True
            profit = _as_float(_field(settled, "profit", None), None)
            if profit is None:
                profit = _as_float(_field(settled, "pnl", None), None)
            if profit is None:
                # Conservative fallback only when the SDK omits a monetary field.
                profit = (order_stake * payout / 100.0) if is_win else (-order_stake if is_loss else 0.0)

            trades += 1
            pnl = round(pnl + float(profit), 8)
            if is_win:
                wins += 1
                outcome = "WIN"
                martingale_level = 0
                event(f"WIN | {symbol} | net {profit:+.2f} | Martingale reset to base stake.", "green")
            elif is_loss:
                losses += 1
                outcome = "LOSS"
                if martingale_level < max_level:
                    martingale_level += 1
                    max_level_seen = max(max_level_seen, martingale_level)
                    event(f"LOSS | {symbol} | net {profit:+.2f} | next stake {base_stake * (2 ** martingale_level):g}.", "red")
                else:
                    martingale_level = 0
                    event(f"LOSS | {symbol} | net {profit:+.2f} | recovery ladder exhausted; reset to base stake.", "red")
            else:
                draws += 1
                outcome = "DRAW"
                event(f"DRAW | {symbol} | net {profit:+.2f} | keeping current Martingale level.", "yellow")

            history.append({
                "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
                "asset": symbol,
                "direction": direction,
                "stake": order_stake,
                "payout": payout,
                "expiry_seconds": expiry,
                "result": outcome,
                "profit": float(profit),
                "martingale_level": martingale_level,
                "score": float(chosen["score"]),
            })
            history = history[-500:]
            try:
                latest_balance = _as_float(await client.balance(), balance_before + pnl)
            except Exception:
                latest_balance = balance_before + pnl
            current_balance = float(latest_balance)
            publish(
                account_balance=latest_balance,
                last_result=outcome,
                last_profit=float(profit),
                last_asset=symbol,
                last_stake=order_stake,
                open_trade_id=None,
                open_asset=None,
                open_direction=None,
                open_stake=None,
            )

            if pnl >= take_profit:
                reason = f"Take-profit reached: session P/L {pnl:+.2f} met the +{take_profit:.2f} target."
                event(reason, "green")
                break
            if pnl <= -stop_loss:
                reason = f"Stop-loss reached: session P/L {pnl:+.2f} met the -{stop_loss:.2f} limit."
                event(reason, "red")
                break
            if trades >= max_trades:
                reason = f"Maximum trades reached ({max_trades})."
                event(reason, "yellow")
                break

            if stop_event.is_set():
                reason = "Stop requested; current contract settled and no further order will be opened."
                final_status = "stopped"
                break
            next_entry_time = time.monotonic() + strategy.POST_CLOSE_GAP_SECONDS

        if stop_event.is_set() and final_status == "completed" and reason == "Session completed.":
            final_status = "stopped"
            reason = "Session stopped by user."
        elif stop_event.is_set() and trades == 0:
            final_status = "stopped"
            reason = "Session stopped by user before an order was opened."

    try:
        end_balance = _as_float(await client.balance(), balance_before + pnl)
    except Exception:
        end_balance = balance_before + pnl
    runtime = max(0.0, time.monotonic() - started)
    rate = round(100.0 * wins / (wins + losses), 2) if wins + losses else 0.0
    report = {
        "status": final_status,
        "mode": mode,
        "trades": trades,
        "wins": wins,
        "losses": losses,
        "draws": draws,
        "win_rate": rate,
        "pnl": round(pnl, 8),
        "runtime_seconds": round(runtime, 2),
        "starting_account_balance": balance_before,
        "ending_account_balance": end_balance,
        "timeframe": period_label,
        "expiry": f"{expiry} seconds",
        "expiry_seconds": expiry,
        "take_profit": take_profit,
        "stop_loss": stop_loss,
        "max_martingale_level_seen": max_level_seen,
        "martingale_max_level": max_level,
        "martingale_note": "Stake doubles after each loss up to the chosen recovery level. A win resets to base stake; a draw keeps the current level; a loss at the final level resets the ladder. The independent session stop-loss and available balance can reset or halt a recovery step early. This changes stake size, not signal selection.",
        "stop_reason": reason,
        "history": history,
        "started_at": datetime.fromtimestamp(start_wall).astimezone().isoformat(timespec="seconds"),
    }
    on_status({
        "status": final_status,
        "mode": mode,
        "trades": trades,
        "wins": wins,
        "losses": losses,
        "draws": draws,
        "win_rate": rate,
        "pnl": round(pnl, 8),
        "account_balance": end_balance,
        "expiry_seconds": expiry,
        "timeframe_seconds": period,
        "take_profit": take_profit,
        "stop_loss": stop_loss,
        "martingale_level": martingale_level,
        "martingale_max_level": max_level,
        "max_martingale_level_seen": max_level_seen,
        "stop_reason": reason,
        "runtime_seconds": round(runtime, 2),
    })
    event(f"SESSION {final_status.upper()} | trades {trades} | P/L {pnl:+.2f} | {reason}", "green" if pnl >= 0 else "red")
    return report
