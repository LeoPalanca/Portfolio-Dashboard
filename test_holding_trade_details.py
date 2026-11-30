"""Each position carries what was bought and sold over its life and its trade list."""

from __future__ import annotations

import unittest
from datetime import date
from decimal import Decimal

import app

ISIN = "XX0000000009"


def trade(day: date, quantity: str, cash: str, price: str = "0", fees: str = "0", source: str = "example_broker") -> app.Trade:
    amount = Decimal(cash)
    return app.Trade(
        asset="Example Share", isin=ISIN, broker="Example Broker", action="", currency_hint="USD", cash_currency="EUR",
        date=day, price=Decimal(price), quantity=abs(Decimal(quantity)), quantity_diff=Decimal(quantity),
        total_spend=amount, fees=Decimal(fees), tax=Decimal(0), grand_total=amount, grand_total_present=True, source=source,
    )


def position(trades: list[app.Trade]) -> dict:
    (only,) = app.summarize_trades(trades, fineco_tax_estimates=[])["positions"]
    return only


class HoldingTradeDetailsTest(unittest.TestCase):
    def test_a_closed_position_keeps_its_buys_sales_and_result(self) -> None:
        closed = position([
            trade(date(2021, 3, 1), "10", "-101", price="10", fees="1"),
            trade(date(2021, 4, 1), "10", "-121", price="12", fees="1"),
            trade(date(2021, 5, 3), "-20", "299", price="15", fees="1"),
        ])
        self.assertFalse(closed["is_open"])
        self.assertEqual(
            {key: closed[key] for key in ("bought_quantity", "bought_eur", "sold_quantity", "sold_eur", "sold_cost_eur", "realized_pl_eur")},
            {"bought_quantity": 20.0, "bought_eur": 222.0, "sold_quantity": 20.0, "sold_eur": 299.0, "sold_cost_eur": 222.0, "realized_pl_eur": 77.0},
        )
        self.assertEqual([row["side"] for row in closed["trades"]], ["buy", "buy", "sell"])
        sale = closed["trades"][-1]
        self.assertEqual(
            (sale["date"], sale["quantity"], sale["price"], sale["price_currency"], sale["amount_eur"], sale["fees_eur"], sale["realized_pl_eur"]),
            ("2021-05-03", 20.0, 15.0, "USD", 299.0, 1.0, 77.0),
        )
        self.assertNotIn("realized_pl_eur", closed["trades"][0])

    def test_days_held_skip_the_time_with_no_shares(self) -> None:
        reopened = position([
            trade(date(2021, 3, 1), "1", "-10", price="10"),
            trade(date(2021, 3, 11), "-1", "11", price="11"),
            trade(date(2022, 3, 1), "2", "-20", price="10"),
            trade(date(2022, 3, 21), "-2", "24", price="12"),
        ])
        self.assertEqual(reopened["held_days"], 30)

    def test_a_partial_sale_leaves_the_rest_open(self) -> None:
        held = position([trade(date(2021, 3, 1), "4", "-40", price="10"), trade(date(2021, 6, 1), "-1", "13", price="13")])
        self.assertTrue(held["is_open"])
        self.assertEqual((held["sold_quantity"], held["sold_eur"], held["sold_cost_eur"], held["cost_basis_eur"]), (1.0, 13.0, 10.0, 30.0))

    def test_split_shares_lower_the_average_buy_price(self) -> None:
        # Shares handed out by a split count as bought at no cost; a reverse split
        # swaps the old shares for fewer new ones.
        split = position([trade(date(2021, 3, 1), "1", "-900", price="900"), trade(date(2021, 8, 2), "2", "0", source="fineco_corporate_action")])
        self.assertEqual((split["bought_quantity"], split["bought_eur"]), (3.0, 900.0))
        self.assertEqual([row["side"] for row in split["trades"]], ["buy", "corporate"])
        reverse = position([
            trade(date(2021, 3, 1), "10", "-10", price="1"),
            trade(date(2021, 8, 2), "-10", "0", source="fineco_corporate_action"),
            trade(date(2021, 8, 2), "1", "0", source="fineco_corporate_action"),
        ])
        self.assertEqual((reverse["quantity"], reverse["bought_quantity"], reverse["bought_eur"], reverse["sold_quantity"]), (1.0, 1.0, 10.0, 0.0))


if __name__ == "__main__":
    unittest.main()
