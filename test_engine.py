import asyncio
import sys
import types
import unittest
from unittest.mock import patch

# Supply a stub SDK import so the existing strategy helpers can be imported
# without requiring the broker package in the local unit-test environment.
stub = types.ModuleType("BinaryOptionsToolsV2")
stub.PocketOptionAsync = type("PocketOptionAsync", (), {})
sys.modules.setdefault("BinaryOptionsToolsV2", stub)

from bot import web_strategy_adapter as strategy
from backend.bot_engine import run_web_session


class FakeClient:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.orders = []
        self.money = 1000.0

    def is_demo(self):
        return True

    async def balance(self):
        return self.money

    async def buy(self, **kwargs):
        self.orders.append(kwargs)
        return f"trade-{len(self.orders)}", {"accepted": True}

    async def sell(self, **kwargs):
        self.orders.append(kwargs)
        return f"trade-{len(self.orders)}", {"accepted": True}

    async def check_win(self, trade_id, **kwargs):
        result, profit = self.outcomes.pop(0)
        self.money += profit
        return {"result": result, "profit": profit}


class WebEngineTests(unittest.TestCase):
    def setUp(self):
        self.old_gap = strategy.POST_CLOSE_GAP_SECONDS
        self.old_pause = strategy.SCAN_PAUSE_SECONDS
        strategy.POST_CLOSE_GAP_SECONDS = 0
        strategy.SCAN_PAUSE_SECONDS = 0

    def tearDown(self):
        strategy.POST_CLOSE_GAP_SECONDS = self.old_gap
        strategy.SCAN_PAUSE_SECONDS = self.old_pause

    def _patch_strategy(self):
        calls = {"n": 0}

        async def universe(_client, min_payout=92):
            return [("EURUSD_otc", 92.0)]

        async def candles(_client, symbols, candle_period_seconds=5):
            return {symbol: [{}] for symbol in symbols}

        def signal(symbol, payout, _rows, candle_period_seconds=5, min_payout=92):
            calls["n"] += 1
            return {
                "asset": symbol,
                "direction": "CALL",
                "payout": payout,
                "score": 80.0,
                "rsi": 25.0,
                "activity_ratio": 1.2,
                "activity_source": "test",
                "candle_time": float(calls["n"]),
                "candle_close_time": __import__("time").time(),
            }

        async def payout(_client, _symbol, fallback):
            return fallback

        return (
            patch.object(strategy, "get_universe", universe),
            patch.object(strategy, "fetch_candles_many", candles),
            patch.object(strategy, "evaluate_asset", signal),
            patch.object(strategy, "current_payout", payout),
        )

    def test_expiry_and_martingale_progression(self):
        client = FakeClient([("loss", -1.0), ("loss", -2.0), ("win", 3.68)])
        settings = {
            "mode": "demo", "live_confirmed": False,
            "timeframe_seconds": 5, "expiry_seconds": 15,
            "stake": 1, "min_payout": 92,
            "take_profit": 20, "stop_loss": 10,
            "max_trades": 3, "martingale_max_level": 2,
        }
        updates, events = [], []
        patches = self._patch_strategy()
        with patches[0], patches[1], patches[2], patches[3]:
            report = asyncio.run(run_web_session(client, settings, asyncio.Event(), updates.append, lambda m, s: events.append((m, s))))
        self.assertEqual([o["amount"] for o in client.orders], [1, 2, 4])
        self.assertEqual([o["time"] for o in client.orders], [15, 15, 15])
        self.assertEqual(report["trades"], 3)
        self.assertEqual(report["max_martingale_level_seen"], 2)
        self.assertAlmostEqual(report["pnl"], 0.68)

    def test_stop_loss_can_reset_martingale_without_coupling_levels(self):
        client = FakeClient([("loss", -1.0), ("loss", -1.0), ("win", 0.92)])
        settings = {
            "mode": "demo", "live_confirmed": False,
            "timeframe_seconds": 5, "expiry_seconds": 5,
            "stake": 1, "min_payout": 92,
            "take_profit": 10, "stop_loss": 2,
            "max_trades": 5, "martingale_max_level": 5,
        }
        patches = self._patch_strategy()
        with patches[0], patches[1], patches[2], patches[3]:
            report = asyncio.run(run_web_session(client, settings, asyncio.Event(), lambda _: None, lambda _m, _s: None))
        self.assertEqual([o["amount"] for o in client.orders], [1, 1])
        self.assertEqual(report["trades"], 2)
        self.assertAlmostEqual(report["pnl"], -2.0)

    def test_stop_loss_stops_future_entries(self):
        client = FakeClient([("loss", -1.0), ("win", 0.92)])
        settings = {
            "mode": "demo", "live_confirmed": False,
            "timeframe_seconds": 5, "expiry_seconds": 5,
            "stake": 1, "min_payout": 92,
            "take_profit": 10, "stop_loss": 1,
            "max_trades": 5, "martingale_max_level": 0,
        }
        patches = self._patch_strategy()
        with patches[0], patches[1], patches[2], patches[3]:
            report = asyncio.run(run_web_session(client, settings, asyncio.Event(), lambda _: None, lambda _m, _s: None))
        self.assertEqual(len(client.orders), 1)
        self.assertEqual(report["trades"], 1)
        self.assertIn("Stop-loss reached", report["stop_reason"])


if __name__ == "__main__":
    unittest.main()
