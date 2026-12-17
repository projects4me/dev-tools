"""Notional run costs (adt-5843): a price table times a run's tokens, and the log line's wording."""

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import prices  # noqa: E402

STATS = {"turns": 3, "input_tokens": 2_000_000, "cache_read_tokens": 4_000_000, "cache_write_tokens": 0,
         "output_tokens": 500_000, "peak_context_tokens": 0}
TABLE = {"gemini-4-neon-high": {"input": 1.25, "output": 10, "cacheRead": 0.25}}


class NotionalCostTest(unittest.TestCase):
    def test_tokens_times_the_models_price_per_million(self):
        self.assertAlmostEqual(prices.notional_cost(TABLE, "gemini-4-neon-high", STATS), 2 * 1.25 + 0.5 * 10 + 4 * 0.25)

    def test_cache_reads_cost_the_input_price_when_none_is_set(self):
        table = {"gemini-4-neon-high": {"input": 1, "output": 2}}
        self.assertAlmostEqual(prices.notional_cost(table, "gemini-4-neon-high", STATS), 2 + 1 + 4)

    def test_no_price_for_the_model_or_no_table_is_unknown(self):
        self.assertIsNone(prices.notional_cost(TABLE, "gemini-4-carbon-low", STATS))
        self.assertIsNone(prices.notional_cost(None, "gemini-4-neon-high", STATS))
        self.assertIsNone(prices.notional_cost({"gemini-4-neon-high": {"input": 1}}, "gemini-4-neon-high", STATS))

    def test_a_price_that_is_not_a_number_is_unknown(self):
        for table in ({"gemini-4-neon-high": {"input": "1.25", "output": 10}}, {"gemini-4-neon-high": 3},
                      {"gemini-4-neon-high": {"input": 1, "output": 2, "cacheRead": None}},
                      {"gemini-4-neon-high": {"input": True, "output": 2}}, ["x"]):
            with self.subTest(table):
                self.assertIsNone(prices.notional_cost(table, "gemini-4-neon-high", STATS))


class TableTest(unittest.TestCase):
    def test_reads_the_key_from_config_now(self):
        with mock.patch.object(prices, "settings", lambda: {"agyPrices": TABLE}):
            self.assertEqual(prices.table("agyPrices"), TABLE)

    def test_an_unreadable_config_is_no_table_not_a_failure(self):
        def broken():
            raise ValueError("Expecting value: line 1 column 1")
        with mock.patch.object(prices, "settings", broken), mock.patch.object(prices, "log") as logged:
            self.assertIsNone(prices.table("agyPrices"))
        self.assertIn("config unreadable", logged.call_args[0][0])

    def test_a_config_that_is_not_an_object_is_no_table(self):
        with mock.patch.object(prices, "settings", lambda: ["not", "an", "object"]):
            self.assertIsNone(prices.table("agyPrices"))


class RunCostTest(unittest.TestCase):
    class Engine:
        def notional_cost(self, model, stats):
            return 1.234 if model == "priced" else None

    def test_the_cli_cost_then_the_engines_notional_one(self):
        self.assertEqual(prices.run_cost(0.5, self.Engine(), "priced", STATS), prices.RunCost(0.5, False))
        self.assertEqual(prices.run_cost(None, self.Engine(), "priced", STATS), prices.RunCost(1.234, True))
        self.assertEqual(prices.run_cost(None, self.Engine(), "other", STATS), prices.RunCost(None, True))

    def test_the_log_line_says_whether_it_is_notional(self):
        self.assertEqual(prices.RunCost(0.5, False).text, "$0.50")
        self.assertEqual(prices.RunCost(1.234, True).text, "~$1.23 notional")
        self.assertEqual(prices.RunCost(None, True).text, "cost unknown")


if __name__ == "__main__":
    unittest.main()
