import unittest

from backend.risk import validate_session_settings


class RiskSettingsTests(unittest.TestCase):
    def setUp(self):
        self.base = {
            "mode": "demo",
            "live_confirmed": False,
            "timeframe_seconds": 5,
            "expiry_seconds": 5,
            "stake": 1,
            "min_payout": 92,
            "take_profit": 10,
            "stop_loss": 10,
            "max_trades": 20,
            "martingale_max_level": 2,
        }

    def test_valid_ladder(self):
        result = validate_session_settings(self.base, account_balance=100)
        self.assertEqual(result["ladder_exposure"], 7)

    def test_martingale_levels_are_independent_from_session_stop_loss(self):
        data = {**self.base, "martingale_max_level": 4, "stop_loss": 2}
        result = validate_session_settings(data, account_balance=100)
        self.assertEqual(result["martingale_max_level"], 4)
        self.assertEqual(result["ladder_exposure"], 31)

    def test_base_stake_cannot_exceed_stop_loss(self):
        data = {**self.base, "stake": 2, "stop_loss": 1}
        with self.assertRaisesRegex(ValueError, "base stake"):
            validate_session_settings(data, account_balance=100)

    def test_payout_floor_matches_original_strategy_minimum(self):
        data = {**self.base, "min_payout": 91}
        with self.assertRaisesRegex(ValueError, "at least 92"):
            validate_session_settings(data, account_balance=100)

    def test_checks_expiry_analysis_pair(self):
        data = {**self.base, "expiry_seconds": 60, "timeframe_seconds": 5}
        with self.assertRaisesRegex(ValueError, "does not match"):
            validate_session_settings(data, account_balance=100)

    def test_live_requires_confirmation_and_balance_cap(self):
        data = {**self.base, "mode": "live", "live_confirmed": False}
        with self.assertRaisesRegex(ValueError, "acknowledgement"):
            validate_session_settings(data, account_balance=1000)
        data["live_confirmed"] = True
        data["stop_loss"] = 110
        data["martingale_max_level"] = 2
        with self.assertRaisesRegex(ValueError, "10%"):
            validate_session_settings(data, account_balance=1000)


if __name__ == "__main__":
    unittest.main()
