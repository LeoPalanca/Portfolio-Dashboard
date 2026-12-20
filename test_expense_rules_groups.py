"""Category rules applied when reading, the rules file the page edits, and expense groups."""

import re
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import app
from src.portfolio_dashboard.movements.personal import PersonalLedger

HEADER = ",".join(app.EXPENSE_RULE_COLUMNS)


def rule(*fields: str) -> str:
    return ",".join(fields)


class RuleMatchingTest(unittest.TestCase):
    def rules(self, *lines: str) -> list:
        return app.parse_expense_category_rules(
            dict(zip(app.EXPENSE_RULE_COLUMNS, line.split(","), strict=False)) for line in lines
        )

    def event(self, kind: str, merchant: str, amount: str = "10", category: str = "Uncategorized") -> dict:
        return {"source": "bank", "merchant": merchant, "description": merchant, "flow_kind": kind,
                "category": category, "native_amount": Decimal(amount), "amount_eur": abs(Decimal(amount))}

    def test_flow_kinds_limit_a_rule_and_set_flow_kind_retypes_it(self):
        rules = self.rules(
            rule("10", "1", "all", "merchant", "contains", "example shop", "Shopping", "Online", "", "income|credit", "refund"),
            rule("20", "1", "all", "merchant", "contains", "example shop", "Shopping", "Store", "", "", ""),
        )
        money_back = app.classify_expense_event(self.event("income", "Example Shop"), rules)
        purchase = app.classify_expense_event(self.event("spend", "Example Shop", "-10"), rules)
        self.assertEqual((money_back["flow_kind"], money_back["subcategory"]), ("refund", "Online"))
        self.assertTrue(money_back["flow_kind_ruled"])
        self.assertEqual((purchase["flow_kind"], purchase["subcategory"]), ("spend", "Store"))
        self.assertNotIn("flow_kind_ruled", purchase)

    def test_money_in_matched_to_a_spending_category_is_a_refund(self):
        rules = self.rules(rule("10", "1", "all", "merchant", "contains", "example air", "Travel & Lodging", "Flights"))
        self.assertEqual(app.classify_expense_event(self.event("income", "Example Air"), rules)["flow_kind"], "refund")
        self.assertEqual(app.classify_expense_event(self.event("credit", "Example Air"), rules)["flow_kind"], "refund")
        # Money in filed under an inflow category keeps its type.
        income = self.rules(rule("10", "1", "all", "merchant", "contains", "example air", "Income", "Refunds"))
        self.assertEqual(app.classify_expense_event(self.event("income", "Example Air"), income)["flow_kind"], "income")

    def test_contains_and_exact_ignore_repeated_spaces(self):
        rules = self.rules(rule("10", "1", "all", "merchant", "contains", "gateway - bds", "Shopping", "Store"),
                           rule("20", "1", "all", "merchant", "exact", "example  cafe", "Dining", "Cafe"))
        self.assertEqual(app.classify_expense_event(self.event("spend", "GATEWAY  - BDS 12"), rules)["category"], "Shopping")
        self.assertEqual(app.classify_expense_event(self.event("spend", " Example Cafe "), rules)["category"], "Dining")

    def test_rules_may_use_transfer_categories(self):
        rules = self.rules(rule("10", "1", "all", "merchant", "contains", "own wallet", "Top-ups", "Wallet", "", "income", "top_up"))
        event = app.classify_expense_event(self.event("income", "Own Wallet"), rules)
        self.assertEqual((event["category"], event["flow_kind"]), ("Top-ups", "top_up"))

    def test_stored_rule_categories_restart_from_the_type_default(self):
        rules = self.rules(rule("10", "1", "all", "merchant", "contains", "example market", "Groceries", "Supermarket"))
        stale = {**self.event("spend", "Old Name", "-5", "Dining"), "subcategory": "Cafe", "confidence": app.RULE_CONFIDENCE}
        imported = {**self.event("spend", "Old Name", "-5", "Dining"), "subcategory": "Cafe", "confidence": 0.65}
        matched = {**self.event("spend", "Example Market", "-5", "Dining"), "confidence": app.RULE_CONFIDENCE}
        self.assertEqual(app.reclassify_with_rules(stale, rules)["category"], "Uncategorized")
        self.assertEqual(app.reclassify_with_rules(imported, rules)["category"], "Dining")
        self.assertEqual(app.reclassify_with_rules(matched, rules)["subcategory"], "Supermarket")
        top_up = {**self.event("top_up", "Own Account", "5", "Top-ups"), "confidence": app.RULE_CONFIDENCE}
        self.assertEqual(app.reclassify_with_rules(top_up, rules)["category"], "Top-ups")

    def test_payer_policy_skips_money_out_and_types_set_by_a_rule(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = PersonalLedger(Path(directory) / "ledger.sqlite3")
            ledger.set_credit_payers("one", ["Example Parent"])

            def event(identifier, kind, amount, **extra):
                return {"movement_id": identifier, "source": "bank", "merchant": "Bank", "description": "Payment",
                        "flow_kind": kind, "category": "Credits", "subcategory": "", "native_amount": Decimal(amount), **extra}

            rows = ledger.classify("one", [
                event(1, "credit", "-100"), event(2, "credit", "40", flow_kind_ruled=True), event(3, "credit", "40"),
            ])
            self.assertEqual([row["flow_kind"] for row in rows], ["credit", "credit", "income"])


class RulesFileTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "expense_category_rules.csv"

    def test_replace_validates_and_keeps_a_backup(self):
        self.path.write_text(HEADER + "\n" + rule("10", "1", "all", "merchant", "contains", "old", "Dining", "") + "\n")
        text = "\n".join([
            "pattern,category,subcategory,flow_kinds,match_type",
            "example market,Groceries,Supermarket,,",
            "^example air,Travel & Lodging,Flights,Income|credit,regex",
        ])
        self.assertEqual(app.replace_expense_rules(text, self.path), 2)
        rows = app.expense_rule_rows(self.path)
        self.assertEqual([row["priority"] for row in rows], ["10", "20"])
        self.assertEqual(rows[1]["flow_kinds"], "income|credit")
        self.assertEqual(rows[0]["match_field"], "description")
        self.assertEqual(len(list((self.path.parent / "expense-rule-backups").glob("*.csv"))), 1)
        self.assertEqual(len(app.read_expense_category_rules(self.path)), 2)

    def test_bad_rules_name_their_line_and_leave_the_file_alone(self):
        self.path.write_text(HEADER + "\n")
        for text, message in [
            ("pattern,category,match_field\nok,Groceries,merchant\nx,Dining,amount\n", "Line 3: match_field"),
            ("pattern,category,match_type\n(,Dining,regex\n", "Line 2: invalid pattern"),
            ("pattern,category\nshop,Made up\n", "Line 2: unknown category"),
            ("pattern,category,flow_kinds\nshop,Dining,spending\n", "Line 2: unknown transaction type"),
            ("merchant,category\nshop,Dining\n", "columns pattern and category"),
        ]:
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, message):
                app.replace_expense_rules(text, self.path)
        self.assertEqual(self.path.read_text(), HEADER + "\n")

    def test_added_rules_go_after_the_file_rules_and_can_be_deleted(self):
        self.path.write_text("\n".join([
            HEADER,
            rule("10", "1", "all", "merchant", "contains", "first", "Dining", ""),
            rule("900", "1", "all", "flow_kind", "exact", "income", "Income", ""),
        ]) + "\n")
        app.add_expense_rule({"pattern": "example cafe", "match_field": "merchant", "category": "Dining", "subcategory": "Cafe"}, self.path)
        app.add_expense_rule({"pattern": "example bar", "match_field": "merchant", "category": "Dining"}, self.path)
        rows = app.expense_rule_rows(self.path)
        self.assertEqual([(row["priority"], row["pattern"]) for row in rows][-2:], [("500", "example cafe"), ("501", "example bar")])
        with self.assertRaisesRegex(ValueError, "changed"):
            app.delete_expense_rule(2, "example bar", self.path)
        app.delete_expense_rule(2, "example cafe", self.path)
        self.assertEqual([row["pattern"] for row in app.expense_rule_rows(self.path)], ["first", "income", "example bar"])


class ExpenseGroupTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        for patcher in (
            patch.object(app, "MOVEMENT_DATABASE", Path(self.temp.name) / "ledger.sqlite3"),
            patch.object(app, "EXPENSE_RULES_CSV", Path(self.temp.name) / "rules.csv"),
            patch.object(app, "_movement_store", None),
            patch.object(app, "ensure_legacy_statements_imported"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = app.app.test_client()
        app.get_movement_store().record_import(
            sha256="statement", source_kind="bank", original_name="statement", stored_path="", parser_version="test",
            portfolio_id=app.PRIMARY_PORTFOLIO_ID,
            movements=[
                self.row("2026-01-20", "Example Housing deposit", "-500"),
                self.row("2026-02-10", "Example Market", "-40", category="Groceries"),
                self.row("2026-02-12", "Example Rent", "-300", category="Housing & Utilities"),
                self.row("2026-02-15", "Example Market", "-60", category="Groceries"),
                self.row("2026-02-16", "Example Market", "10", kind="refund", category="Groceries"),
                self.row("2026-02-20", "Example Employer", "900", kind="income", category="Income"),
                self.row("2026-03-01", "Example Market", "-25", category="Groceries"),
                self.row("2026-04-02", "Example Grant", "700", kind="income", category="Income"),
            ],
        )

    def row(self, day, merchant, amount, kind="spend", category="Uncategorized"):
        return {"occurred_on": day, "event_type": kind, "account": "bank", "amount": amount, "currency": "EUR",
                "description": merchant, "metadata": {"merchant": merchant, "category": category, "amount_eur": amount.lstrip("-")}}

    def post(self, status=200, **payload):
        response = self.client.post("/api/expenses", json=payload)
        self.assertEqual(response.status_code, status, response.get_json())
        return response.get_json()

    def test_group_collects_range_pattern_and_manual_rows(self):
        result = self.post(action="save_group", name="Semester abroad", start="2026-02-10", end="2026-02-28",
                           match="deposit|grant", exclude_categories=["Income"])
        group = result["groups"][0]
        merchants = {row["movement_id"]: row["merchant"] for row in result["rows"]}
        self.assertEqual(sorted(merchants[int(key[1:])] for key in group["rows"]), [
            "Example Grant", "Example Housing deposit", "Example Market", "Example Market", "Example Market", "Example Rent"])
        self.assertEqual(group["spend_eur"], 890.0)  # 500 + 40 + 300 + 60 - 10
        self.assertEqual(group["income_eur"], 700.0)
        self.assertEqual(group["net_eur"], -190.0)
        self.assertEqual(group["days"], 19)
        self.assertEqual(group["by_category"][0], {"category": "Uncategorized", "amount_eur": 500.0, "count": 1})

        rent = next(f"m{row['movement_id']}" for row in result["rows"] if row["merchant"] == "Example Rent")
        later = next(f"m{row['movement_id']}" for row in result["rows"] if row["date"] == "2026-03-01")
        result = self.post(action="group_row", id=group["id"], row=rent, state="exclude")
        result = self.post(action="group_row", id=group["id"], row=later, state="include")
        group = result["groups"][0]
        self.assertNotIn(rent, group["rows"])
        self.assertIn(later, group["rows"])
        self.assertEqual(group["spend_eur"], 615.0)
        result = self.post(action="group_row", id=group["id"], row=rent, state="auto")
        self.assertIn(rent, result["groups"][0]["rows"])

        result = self.post(action="delete_group", id=group["id"])
        self.assertEqual(result["groups"], [])

    def test_invalid_groups_are_rejected(self):
        for payload, message in [
            ({"name": ""}, "group name"),
            ({"name": "Trip", "start": "2026-03-01", "end": "2026-02-01"}, "start date"),
            ({"name": "Trip"}, "date range or a pattern"),
            ({"name": "Trip", "match": "("}, "Invalid pattern"),
            ({"name": "Trip", "start": "2026-03-01", "exclude_categories": ["Made up"]}, "valid categories"),
        ]:
            with self.subTest(payload=payload):
                self.assertIn(message, self.post(400, action="save_group", **payload)["error"])
        self.assertIn("transaction", self.post(400, action="group_row", id="g-x", row="x; drop", state="include")["error"])
        self.assertIn("not found", self.post(400, action="group_row", id="g-missing", row="m1", state="include")["error"])

    def test_rules_file_actions_reclassify_without_reimporting(self):
        before = {row["merchant"]: row["category"] for row in self.client.get("/api/expenses").get_json()["rows"]}
        self.assertEqual(before["Example Rent"], "Housing & Utilities")
        result = self.post(action="add_file_rule", pattern="example rent", match_field="merchant", category="Housing & Utilities",
                           subcategory="Rent")
        self.assertEqual(result["file_rules"][-1]["pattern"], "example rent")
        rent = next(row for row in result["rows"] if row["merchant"] == "Example Rent")
        self.assertEqual(rent["subcategory"], "Rent")
        self.assertIn("Rent", result["subcategories"]["Housing & Utilities"])
        result = self.post(action="replace_file_rules", csv="pattern,category,subcategory,match_field\nexample housing,Housing & Utilities,Deposit,merchant\n")
        self.assertEqual(result["import_result"], {"kind": "rules", "added": 1})
        deposit = next(row for row in result["rows"] if row["merchant"] == "Example Housing deposit")
        self.assertEqual((deposit["category"], deposit["subcategory"]), ("Housing & Utilities", "Deposit"))
        self.assertIn("Line 2", self.post(400, action="replace_file_rules", csv="pattern,category\nx,Nope\n")["error"])


    def test_budgets_are_set_changed_and_removed(self):
        payload = self.post(action="save_budget", category="Groceries", amount="250")
        self.assertEqual(payload["budgets"], {"Groceries": 250.0})
        self.assertEqual(self.post(action="save_budget", category="Groceries", amount="99.5")["budgets"], {"Groceries": 99.5})
        self.assertEqual(self.post(action="save_budget", category="Groceries", amount="")["budgets"], {})

    def test_budgets_need_a_spending_category_and_a_sensible_amount(self):
        self.assertIn("spending category", self.post(400, action="save_budget", category="Income", amount="10")["error"])
        self.assertIn("spending category", self.post(400, action="save_budget", category="Nope", amount="10")["error"])
        for amount in ("abc", "-5", "1e12", "NaN"):
            self.assertIn("budget", self.post(400, action="save_budget", category="Dining", amount=amount)["error"])



class ExpenseTabsTest(unittest.TestCase):
    def test_every_tab_controls_its_own_panel(self):
        html = (Path(__file__).parent / "templates" / "index.html").read_text(encoding="utf-8")
        tabs = re.findall(r'data-expense-tab="([a-z]+)" aria-controls="expense-panel-([a-z]+)"', html)
        panels = re.findall(r'id="expense-panel-([a-z]+)" aria-labelledby="expense-tab-([a-z]+)"', html)
        self.assertEqual(len(tabs), 6)
        self.assertTrue(all(key == controlled for key, controlled in tabs))
        self.assertEqual(sorted(key for key, _ in tabs), sorted(key for key, _ in panels))
        # Only the first panel is open before the script restores the last tab.
        self.assertEqual(len(re.findall(r'data-expense-panel="[a-z]+" hidden>', html)), 5)
        for kept in ("expense-rows", "reconciliation-accounts", "cash-ledger-rows", "expense-queue", "expense-groups", "expense-trend"):
            self.assertEqual(html.count(f'id="{kept}"'), 1, kept)


if __name__ == "__main__":
    unittest.main()
