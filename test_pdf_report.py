"""The PDF report: three kinds (full, to share, tax), in English and Italian, from the dashboard's figures."""

from __future__ import annotations

import re
import unittest
from datetime import date
from decimal import Decimal
from unittest.mock import patch

import app
from src.portfolio_dashboard import pdf_report
from src.portfolio_dashboard.domain.models import Trade


def point(day: str, value: float, contributions: float, msci: float, inflation: float) -> dict:
    return {"date": day, "market_value": value, "net_contributions": contributions, "profit": value - contributions,
            "priced_positions": 2, "unpriced_positions": 0, "msci_return_pct": msci, "inflation_return_pct": inflation}


SERIES = [
    point("2024-01-02", 1000.0, 1000.0, 0.0, 0.0),
    point("2024-06-30", 1100.0, 1000.0, 5.0, 1.0),
    point("2024-12-31", 1650.0, 1500.0, 10.0, 2.0),
    point("2025-03-31", 1700.0, 1500.0, 12.0, 3.0),
    point("2025-06-30", 1800.0, 1450.0, 15.0, 4.0),
]
DAILY = [
    {"date": "2025-06-27", "price_return": 0.01, "msci_return": 0.005, "xeon_return": 0.0001},
    {"date": "2025-06-28", "price_return": -0.02, "msci_return": -0.01, "xeon_return": 0.0001},
    {"date": "2025-06-29", "price_return": 0.005, "msci_return": 0.002, "xeon_return": 0.0001},
    {"date": "2025-06-30", "price_return": 0.004, "msci_return": 0.001, "xeon_return": 0.0001},
]
PAYLOAD = {
    "person": "example",
    "person_name": "Example Person",
    "generated_at": "2025-06-30T10:00:00",
    "pricing_as_of": "2025-06-30",
    "brokers": ["Broker A", "Broker B"],
    "valuation_series": SERIES,
    "stats": {"daily_returns": DAILY},
    "totals": {"market_value": 1800.0, "net_contributions": 1450.0},
    "positions": [
        {
            "asset": "Example World ETF", "symbol": "EXW", "isin": "XX0000000001", "asset_type": "ETF", "is_open": True,
            "quantity": 15.0, "price": 120.0, "price_currency": "EUR", "pricing_status": "priced",
            "market_value_eur": 1800.0, "cost_basis_eur": 1450.0, "unrealized_pl_eur": 350.0, "unrealized_pl_pct": 24.14,
            "trades": [
                {"date": "2024-01-02", "broker": "Broker A", "side": "buy", "quantity": 10.0, "amount_eur": 1000.0},
                {"date": "2024-12-15", "broker": "Broker B", "side": "buy", "quantity": 6.0, "amount_eur": 600.0},
                {"date": "2025-06-10", "broker": "Broker A", "side": "sell", "quantity": 1.0, "amount_eur": 118.0,
                 "realized_pl_eur": 18.0, "cost_eur": 100.0},
            ],
        },
        {
            "asset": "Example Corp", "symbol": "EXC", "isin": "XX0000000002", "asset_type": "STOCK", "is_open": False,
            "quantity": 0.0, "market_value_eur": 0.0, "cost_basis_eur": 0.0,
            "trades": [
                {"date": "2024-02-01", "broker": "Broker B", "side": "buy", "quantity": 2.0, "amount_eur": 200.0},
                {"date": "2024-11-20", "broker": "Broker B", "side": "sell", "quantity": 2.0, "amount_eur": 150.0,
                 "realized_pl_eur": -50.0, "cost_eur": 200.0},
            ],
        },
    ],
    "distribution": {
        "covered_assets": 1, "open_assets": 1,
        "asset_classes": [{"asset_class": "Equity", "market_value_eur": 1800.0, "weight_pct": 100.0}],
        "sectors": [{"sector": "Information Technology", "market_value_eur": 900.0, "weight_pct": 50.0},
                    {"sector": "Financials", "market_value_eur": 900.0, "weight_pct": 50.0}],
        "geographies": [{"geo": "United States", "market_value_eur": 1200.0, "weight_pct": 66.67},
                        {"geo": "Japan", "market_value_eur": 600.0, "weight_pct": 33.33}],
        "underlying": [{"holding": "Example Chips", "holding_ticker": "EXCH", "market_value_eur": 90.0, "weight_pct": 5.0}],
    },
    "dividends": {"rows": [
        {"date": "2024-05-02", "broker": "Broker A", "asset": "Example World ETF", "isin": "XX0000000001", "amount_eur": 7.4, "tax_eur": 2.6, "gross_eur": 10.0},
        {"date": "2025-05-02", "broker": "Broker A", "asset": "Example World ETF", "isin": "XX0000000001", "amount_eur": 8.88, "tax_eur": 3.12, "gross_eur": 12.0},
    ]},
    "cash_interests": {"payments": [{"date": "2025-01-31", "broker": "Broker B", "net_eur": 3.7, "tax_eur": 1.3, "gross_eur": 5.0}]},
    "net_contributions": {
        "by_date": [{"date": "2024-01-02", "buys_eur": 1000.0, "sells_eur": 0.0}, {"date": "2024-12-15", "buys_eur": 600.0, "sells_eur": 0.0},
                    {"date": "2025-06-10", "buys_eur": 0.0, "sells_eur": 118.0}],
        "by_broker_date": [{"date": "2024-01-02", "broker": "Broker A", "buys_eur": 1000.0, "sells_eur": 0.0},
                           {"date": "2025-06-10", "broker": "Broker A", "buys_eur": 0.0, "sells_eur": 118.0}],
    },
    "frictions": {"rows": [
        {"date": "2024-01-02", "broker": "Broker A", "type": "cost", "estimated": False, "amount_eur": 1.0},
        {"date": "2024-05-02", "broker": "Broker A", "type": "dividend_tax", "estimated": False, "amount_eur": 2.6},
        {"date": "2025-06-10", "broker": "Broker A", "type": "tax", "estimated": True, "amount_eur": 4.68},
        {"date": "2025-03-01", "broker": "Broker B", "type": "tax", "estimated": False, "amount_eur": 2.0},
    ]},
    "expenses": {
        "rows": [
            {"date": "2025-06-05", "flow_kind": "income", "category": "Income", "amount_eur": 2000.0, "merchant": "Example Employer"},
            {"date": "2025-06-06", "flow_kind": "spend", "category": "Groceries", "amount_eur": 300.0, "merchant": "Example Market"},
            {"date": "2025-06-07", "flow_kind": "refund", "category": "Groceries", "amount_eur": 20.0, "merchant": "Example Market"},
            {"date": "2025-06-08", "flow_kind": "top_up", "category": "Top-ups", "amount_eur": 500.0, "internal": True},
        ],
        "coverage": [{"source": "Example Bank", "first_date": "2024-01-01", "last_date": "2025-06-30"}],
    },
    "year_end_holdings": [
        {"year": 2025, "as_of": "2025-06-30", "broker": "Broker A", "asset": "Example World ETF", "isin": "XX0000000001",
         "start_quantity": 10.0, "start_value_eur": 1100.0, "end_quantity": 9.0, "end_value_eur": 1080.0, "days_held": 181},
    ],
}


def text_of(pdf: bytes) -> str:
    """The text a PDF with built-in fonts and no compression draws, joined."""
    return " ".join(part.decode("latin-1") for part in re.findall(rb"\((.*?)(?<!\\)\) Tj", pdf))


class WordsTest(unittest.TestCase):
    def test_numbers_and_dates_follow_the_language(self) -> None:
        english, italian = pdf_report.Words("en"), pdf_report.Words("it")
        self.assertEqual((english.money(1234.5, 2), italian.money(1234.5, 2)), ("€1,234.50", "1.234,50 €"))
        self.assertEqual((english.money(-80), italian.money(-80)), ("-€80", "-80 €"))
        self.assertEqual((english.percent(5.26), italian.percent(-5.25, 2)), ("+5.3%", "-5,25%"))
        self.assertEqual((english.day("2026-11-30"), italian.day("2026-01-17")), ("30 Nov 2026", "17 gen 2026"))
        self.assertEqual((italian.quantity(0.5), italian.quantity(12.0)), ("0,5", "12"))
        self.assertEqual((italian.label("Information Technology"), english.label("Information Technology"), italian.label("ACME Fund")),
                         ("Tecnologia", "Information Technology", "ACME Fund"))

    def test_every_label_is_in_both_languages_with_the_same_parts(self) -> None:
        for key, (english, italian) in pdf_report.TEXT.items():
            self.assertTrue(english and italian, key)
            self.assertEqual(set(re.findall(r"\{\d\}", english)), set(re.findall(r"\{\d\}", italian)), key)


class ReportFiguresTest(unittest.TestCase):
    def test_the_full_report_since_the_first_trade(self) -> None:
        report = app.build_portfolio_report(PAYLOAD, "full", "all", None, {"broker": "all"})
        summary = report["summary"]
        self.assertEqual((summary["end_value"], summary["net_flows"], summary["gain"]), (1800.0, 1450.0, 350.0))
        self.assertAlmostEqual(summary["income_net"], 7.4 + 8.88 + 3.7)
        self.assertEqual([row["label"] for row in report["period_returns"]], ["1m", "ytd", "1y", "all", "2024"])
        self.assertEqual(report["allocation"]["brokers"][0]["name"], "Broker A")
        # Sales: proceeds before tax = cost + result; a closed position is marked.
        sales = {row["asset"]: row for row in report["sales"]}
        self.assertEqual((sales["Example Corp"]["proceeds"], sales["Example Corp"]["result"], sales["Example Corp"]["closed"]), (150.0, -50.0, True))
        self.assertEqual(report["sales_total"]["result"], -32.0)
        # Costs keep withholding on dividends apart from the estimated taxes.
        self.assertEqual({row["year"]: (row["costs"], row["dividend_tax"], row["estimated"]) for row in report["costs"]},
                         {"2024": (1.0, 2.6, 0.0), "2025": (0.0, 0.0, 4.68)})
        household = report["household"]["totals"]
        # Transfers between own accounts are left out; a refund lowers expenses.
        self.assertEqual((household["income"], household["spend"], household["net"]), (2000.0, 280.0, 1720.0))

    def test_a_window_counts_flows_after_its_base_point(self) -> None:
        report = app.build_portfolio_report(PAYLOAD, "full", "ytd", None, {"broker": "broker b"})
        summary = report["summary"]
        self.assertEqual((summary["start_value"], summary["net_flows"]), (1650.0, -50.0))
        self.assertEqual(summary["gain"], 1800.0 - 1650.0 + 50.0)
        self.assertEqual([row["asset"] for row in report["sales"]], ["Example World ETF"])
        self.assertEqual(report["broker_label"], "Broker B")
        self.assertEqual(report["return_series"][0]["portfolio"], 0.0)

    def test_the_report_to_share_has_no_personal_spending(self) -> None:
        report = app.build_portfolio_report(PAYLOAD, "share", "all")
        self.assertNotIn("household", report)
        text = text_of(pdf_report.render(report, "en", compress=False, embed_fonts=False).getvalue())
        self.assertIn("Holdings", text)
        self.assertNotIn("Income and expenses", text)
        self.assertNotIn("Groceries", text)

    def test_the_tax_summary_per_calendar_year(self) -> None:
        report = app.build_portfolio_report(PAYLOAD, "tax", "all")
        self.assertNotIn("holdings", report)
        years = {year["year"]: year for year in report["tax_years"]}
        self.assertEqual(sorted(years), [2024, 2025])
        self.assertTrue(years[2025]["partial"])
        self.assertEqual((years[2024]["summary"]["gains"], years[2024]["summary"]["losses"]), (0.0, -50.0))
        self.assertEqual(years[2024]["realised_by"], [{"broker": "Broker B", "type": "stock", "gains": 0.0, "losses": -50.0, "net": -50.0}])
        self.assertEqual((years[2025]["summary"]["dividends_gross"], years[2025]["summary"]["interest_withheld"]), (12.0, 1.3))
        # Withholding on dividends is in the dividends, not again among the costs.
        self.assertEqual([(row["type"], row["estimated"]) for row in years[2025]["costs"]], [("tax", True), ("tax", False)])
        self.assertEqual(years[2025]["holdings"][0]["days"], 181)


class RenderTest(unittest.TestCase):
    def test_each_report_renders_in_both_languages(self) -> None:
        expected = {
            ("full", "en"): ["Since the first trade", "Returns by period", "Income and expenses", "Groceries"],
            ("full", "it"): ["Dalla prima operazione", "Rendimenti per periodo", "Entrate e uscite", "Spesa alimentare", "Tecnologia"],
            ("share", "it"): ["Dove sono i soldi", "Posizioni"],
            ("tax", "en"): ["Tax summary 2024-2025", "Realised gains", "Holdings at the start and end of the year"],
            ("tax", "it"): ["Riepilogo fiscale 2024-2025", "Plusvalenze realizzate", "Ritenute sui dividendi"],
        }
        for (kind, language), phrases in expected.items():
            report = app.build_portfolio_report(PAYLOAD, kind, "all")
            pdf = pdf_report.render(report, language, compress=False, embed_fonts=False).getvalue()
            self.assertTrue(pdf.startswith(b"%PDF"), (kind, language))
            text = text_of(pdf)
            for phrase in phrases:
                self.assertIn(phrase, text, (kind, language))

    def test_embedded_fonts_carry_the_euro_sign(self) -> None:
        pdf = pdf_report.render(app.build_portfolio_report(PAYLOAD, "full", "all"), "it").getvalue()
        self.assertTrue(pdf.startswith(b"%PDF"))
        self.assertIn(b"FontFile2", pdf)

    def test_an_empty_payload_still_renders(self) -> None:
        for kind in pdf_report.KINDS:
            report = app.build_portfolio_report({"person_name": "Example"}, kind, "all")
            self.assertTrue(pdf_report.render(report, "it").getvalue().startswith(b"%PDF"), kind)


class YearEndHoldingsTest(unittest.TestCase):
    @staticmethod
    def trade(day: date, quantity: str) -> Trade:
        amount = Decimal(quantity) * 100
        return Trade(asset="Example ETF", isin="XX0000000003", broker="Broker A", action="buy" if amount > 0 else "sell",
                     currency_hint="EUR", cash_currency="EUR", date=day, price=Decimal(100), quantity=abs(Decimal(quantity)),
                     quantity_diff=Decimal(quantity), total_spend=amount, fees=Decimal(0), tax=Decimal(0), grand_total=amount,
                     grand_total_present=True, source="test")

    def test_quantities_values_and_days_held_per_year(self) -> None:
        trades = [self.trade(date(2024, 3, 1), "10"), self.trade(date(2025, 2, 1), "-4")]
        rows = app.year_end_holdings(trades, lambda key, day: Decimal(2), date(2025, 6, 30))
        self.assertEqual(
            [(row["year"], row["start_quantity"], row["start_value_eur"], row["end_quantity"], row["end_value_eur"], row["days_held"]) for row in rows],
            [(2024, 0.0, 0.0, 10.0, 20.0, 306), (2025, 10.0, 20.0, 6.0, 12.0, 181)],
        )
        self.assertEqual(rows[1]["as_of"], "2025-06-30")
        unpriced = app.year_end_holdings(trades[:1], lambda key, day: None, date(2024, 12, 31))
        self.assertIsNone(unpriced[0]["end_value_eur"])


class ExportRouteTest(unittest.TestCase):
    def test_the_route_returns_the_chosen_report(self) -> None:
        with (
            patch.object(app, "dashboard_payload", return_value=PAYLOAD),
            patch.object(app, "personal_expenses_payload", return_value=PAYLOAD["expenses"]),
            patch.object(app, "cash_coverage_disclosure", side_effect=lambda payload, _profile: payload),
        ):
            client = app.app.test_client()
            response = client.get("/api/export?format=pdf&report=tax&lang=it&period=all")
            self.assertEqual((response.status_code, response.mimetype), (200, "application/pdf"))
            self.assertIn("-all-tax-", response.headers["Content-Disposition"])
            self.assertTrue(response.data.startswith(b"%PDF"))
            self.assertEqual(client.get("/api/export?format=pdf&report=everything").status_code, 400)


if __name__ == "__main__":
    unittest.main()
