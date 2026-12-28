import unittest
from unittest.mock import Mock, patch

import kraken


class KrakenSnapshotTests(unittest.TestCase):
    def setUp(self):
        kraken.invalidate_kraken_snapshot()
        self.addCleanup(kraken.invalidate_kraken_snapshot)

    def test_portfolio_positions_and_btc_reads_share_one_snapshot(self):
        exchange = Mock()
        exchange.fetch_balance.return_value = {
            "free": {"USD": 100.0, "BTC": 0.5},
            "total": {"USD": 100.0, "BTC": 0.5},
        }
        exchange.fetch_positions.return_value = []
        exchange.fetch_tickers.return_value = {
            "BTC/USD": {"last": 50_000.0},
        }

        with (
            patch("kraken.get_kraken_exchange", return_value=exchange),
            patch("kraken.get_best_trading_symbol", return_value="BTC/USD"),
        ):
            first_portfolio = kraken.fetch_portfolio()
            second_portfolio = kraken.fetch_portfolio()
            positions = kraken.fetch_margin_positions()
            btc_balance = kraken.get_kraken_btc_balance()
            btc_price = kraken.get_btc_usd_price()
            free_btc = kraken.get_free_balance("BTC")

        self.assertEqual(first_portfolio, second_portfolio)
        self.assertEqual(positions, [])
        self.assertEqual(btc_balance, 0.5)
        self.assertEqual(btc_price, 50_000.0)
        self.assertEqual(free_btc, 0.5)
        exchange.fetch_balance.assert_called_once()
        exchange.fetch_positions.assert_called_once()
        exchange.fetch_tickers.assert_called_once()
        exchange.fetch_ticker.assert_not_called()

    def test_batch_ticker_fallback_retries_then_fetches_only_missing_symbols(self):
        exchange = Mock()
        exchange.fetch_tickers.side_effect = [
            RuntimeError("batch failed"),
            {"BTC/USD": {"last": 50_000.0}},
        ]
        exchange.fetch_ticker.return_value = {"last": 2_000.0}

        with patch("kraken.get_kraken_exchange", return_value=exchange):
            prices = kraken.fetch_tickers_batch(["BTC/USD", "ETH/USD"])

        self.assertEqual(prices, {"BTC/USD": 50_000.0, "ETH/USD": 2_000.0})
        self.assertEqual(exchange.fetch_tickers.call_count, 2)
        exchange.fetch_ticker.assert_called_once_with("ETH/USD")
