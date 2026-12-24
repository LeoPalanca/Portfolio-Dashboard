"""Wallet coins are compared with recent prices, not with the first series ever cached."""

from __future__ import annotations

import io
import json
import tempfile
import time
import unittest
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import app
from src.portfolio_dashboard.cache.history_store import HistoryStore

TODAY = date.today()  # noqa: DTZ011 - variations are measured back from today
START = TODAY - timedelta(days=45)


def candles(price: float):
    """A stand-in for the exchange: one candle a day at `price` over the requested days."""

    def answer(request, timeout=0):
        query = parse_qs(urlsplit(request.full_url).query)
        day, end = (datetime.fromisoformat(query[key][0]).date() for key in ("start", "end"))
        rows = []
        while day <= end:
            opened = int(datetime.combine(day, datetime.min.time(), tzinfo=UTC).timestamp())
            rows.append([opened, price, price, price, price, 1.0])
            day += timedelta(days=1)
        return io.BytesIO(json.dumps(rows).encode())

    return answer


class CryptoHistoryTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = HistoryStore(Path(folder.name))
        patcher = patch.object(app, "get_history_store", return_value=self.store)
        patcher.start()
        self.addCleanup(patcher.stop)

    def save(self, last_day: date, price: float, fetched_at: int) -> None:
        first = last_day - timedelta(days=60)
        prices = {(first + timedelta(days=n)).isoformat(): price for n in range(61)}
        payload = {"symbol": "BTC-EUR", "currency": "EUR", "prices": prices, "status": "priced", "fetched_at": fetched_at}
        self.store.merge("crypto-eur:BTC", payload, first, last_day)

    def moves(self) -> dict:
        return app.compute_position_variations(
            asset="BTC", symbol="BTC-USD", currency="USD", quantity=Decimal(1),
            current_value_eur=Decimal(110), is_crypto_wallet=True,
        )

    def test_an_old_series_is_fetched_again(self) -> None:
        self.save(TODAY - timedelta(days=120), 200.0, int(time.time()) - 120 * 86400)
        with patch("urllib.request.urlopen", side_effect=candles(100.0)) as exchange:
            moves = self.moves()
        self.assertTrue(exchange.called)
        self.assertEqual([moves[period]["price_pct"] for period in ("1d", "1w", "1m")], [10.0, 10.0, 10.0])

    def test_a_recent_series_is_used_without_a_request(self) -> None:
        self.save(TODAY, 100.0, int(time.time()) - 600)
        with patch("urllib.request.urlopen", side_effect=AssertionError("no request expected")):
            self.assertEqual(self.moves()["1d"]["price_pct"], 10.0)

    def test_no_move_is_reported_from_old_prices_when_the_exchange_is_down(self) -> None:
        self.save(TODAY - timedelta(days=120), 200.0, int(time.time()) - 120 * 86400)
        with patch("urllib.request.urlopen", side_effect=OSError("offline")):
            history = app.fetch_crypto_eur_history("BTC", START, TODAY)
            moves = self.moves()
        self.assertTrue(history["prices"])  # the long-term chart keeps what it had
        self.assertEqual(moves["1d"], {"pct": 0.0, "amount": 0.0})

    def test_the_history_ends_on_the_wallet_at_live_prices(self) -> None:
        saved = {"asset": "BTC", "quantity": 1.0, "cost_basis_eur": 90.0, "market_value_eur": 200.0,
                 "broker": "Crypto Wallet", "symbol": "BTC-USD", "wallet_label": "Example", "is_open": True}
        price = {"status": "priced", "price": 220.0, "currency": "USD", "price_date": TODAY.isoformat()}
        with (
            patch("urllib.request.urlopen", side_effect=candles(100.0)),
            patch.object(app, "fetch_price", return_value=price),
            patch.object(app, "fx_to_eur", return_value={"rate": 0.5}),
        ):
            rows = app.enrich_positions([saved], {})["positions"]
        wallet = app.live_wallet_positions([*rows, {"asset": "Example Corp", "market_value_eur": 50.0}])
        self.assertEqual([row["market_value_eur"] for row in wallet], [110.0])
        self.assertEqual((wallet[0]["price"], wallet[0]["price_currency"]), (110.0, "EUR"))


if __name__ == "__main__":
    unittest.main()
