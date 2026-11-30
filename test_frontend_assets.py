"""The frontend lives in templates/ and static/, not inside app.py.

These tests lock in the 0.4 extraction so the stylesheet and script cannot drift back
into a Python string literal, and so the config island stays the single channel for
server-provided values.
"""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any

import app

APP_CONFIG_RE = re.compile(
    r'<script id="app-config" type="application/json">(.*?)</script>', re.DOTALL
)
PLACEHOLDER_RE = re.compile(r"__[A-Z0-9_]+__")
APP_DIR = Path(__file__).resolve().parent


def render() -> str:
    with app.app.test_client() as client:
        return client.get("/").get_data(as_text=True)


class FrontendAssetTest(unittest.TestCase):
    def test_page_links_external_assets(self) -> None:
        html = render()
        self.assertIn('href="/static/app.css', html)
        self.assertIn('src="/static/app.js', html)
        self.assertNotIn("<style>", html)
        # Theme boot, the translation catalog and translator, config island, and the two external UI modules.
        self.assertEqual(html.count("<script"), 6)
        self.assertIn('src="/static/i18n/it.js', html)
        self.assertIn('src="/static/i18n.js', html)
        self.assertIn('src="/static/personal-ledger.js', html)
        self.assertIn('id="app-config"', html)
        self.assertIn('localStorage.getItem("theme")', html)

    def test_theme_boot_runs_before_the_stylesheet_paints(self) -> None:
        html = render()
        # the inline boot script must precede </head> so no flash of the wrong theme
        self.assertLess(html.index('localStorage.getItem("theme")'), html.index("</head>"))

    def test_both_themes_define_the_same_tokens(self) -> None:
        with app.app.test_client() as client:
            css = client.get("/static/app.css").get_data(as_text=True)

        blocks = re.findall(r"(?::root|\[data-theme=\"light\"\])[^{]*\{([^}]*)\}", css)
        self.assertGreaterEqual(len(blocks), 3, "expected :root plus both light selectors")
        light = [set(re.findall(r"(--[\w-]+)\s*:", b)) for b in blocks[1:]]
        self.assertEqual(light[0], light[1], "the two light selectors have drifted apart")
        # every colour role the light theme overrides must exist in :root
        root = set(re.findall(r"(--[\w-]+)\s*:", blocks[0]))
        self.assertTrue(light[0] <= root, f"light-only tokens: {sorted(light[0] - root)}")

    def test_static_assets_are_served(self) -> None:
        with app.app.test_client() as client:
            css = client.get("/static/app.css")
            js = client.get("/static/app.js")

        self.assertEqual(css.status_code, 200)
        self.assertEqual(js.status_code, 200)
        # guards against an empty or truncated extraction
        self.assertGreater(len(css.get_data()), 40_000)
        self.assertGreater(len(js.get_data()), 120_000)

    def test_config_island_carries_server_values(self) -> None:
        match = APP_CONFIG_RE.search(render())
        assert match is not None
        config: dict[str, Any] = json.loads(match.group(1).replace("\\u003c", "<"))

        self.assertEqual(config["primaryPortfolioId"], app.PRIMARY_PORTFOLIO_ID)
        self.assertEqual(
            config["defaultCustomPeriodStart"],
            app.DEFAULT_CUSTOM_PERIOD_START.isoformat()
            if app.DEFAULT_CUSTOM_PERIOD_START is not None
            else None,
        )
        self.assertEqual(config["appVersion"], app.DISPLAY_VERSION)
        self.assertEqual(config["defaultProxyMode"], app.DEFAULT_PROXY_MODE)
        self.assertEqual(config["hasMultiplePortfolios"], len(app.SETTINGS.portfolios) > 0)
        self.assertEqual(config["annualRiskFreeRate"], app.SETTINGS.annual_risk_free_rate)

    def test_config_island_cannot_break_out_of_its_script_tag(self) -> None:
        match = APP_CONFIG_RE.search(render())
        assert match is not None
        self.assertNotIn("<", match.group(1))

    def test_no_build_placeholders_survive_rendering(self) -> None:
        with app.app.test_client() as client:
            html = client.get("/").get_data(as_text=True)
            js = client.get("/static/app.js").get_data(as_text=True)

        self.assertIsNone(PLACEHOLDER_RE.search(html))
        self.assertIsNone(PLACEHOLDER_RE.search(js))

    def test_dashboard_settings_menu_is_present_and_labelled(self) -> None:
        html = render()
        self.assertIn('id="settings-toggle"', html)
        self.assertIn('id="settings-menu"', html)
        # the control must say what it does; an unlabelled icon does not
        self.assertIn('aria-label="Dashboard settings"', html)
        self.assertIn('aria-haspopup="true"', html)
        self.assertIn('role="radiogroup"', html)
        for choice in ("light", "dark", "system"):
            self.assertIn(f'data-theme-choice="{choice}"', html)
        self.assertIn('id="setting-colourblind"', html)

    def test_refresh_preferences_default_to_thirty_minutes_without_login_refresh(self) -> None:
        html = render()
        self.assertIn('id="setting-auto-refresh-minutes"', html)
        self.assertIn('id="setting-refresh-on-login"', html)
        self.assertIn('Set to 0 to turn it off.', html)
        self.assertIn('May make login take longer, especially on slower devices.', html)

        with app.app.test_client() as client:
            js = client.get("/static/app.js").get_data(as_text=True)

        self.assertIn('const DEFAULT_AUTO_REFRESH_MINUTES = 30;', js)
        self.assertIn('storedValue(REFRESH_ON_LOGIN_KEY) === "true"', js)
        self.assertIn('load(false, "Loading dashboard")', js)
        self.assertIn('refreshOnLogin ? refreshPricesInBackground()', js)
        self.assertIn('.finally(scheduleAutoRefresh)', js)
        self.assertIn('await refreshPricesInBackground();', js)

    def test_custom_period_is_editable_and_persists_across_login(self) -> None:
        html = render()
        self.assertIn('data-period="custom"', html)
        self.assertIn('id="setting-custom-period-start"', html)
        self.assertNotIn('data-period="since24"', html)

        with app.app.test_client() as client:
            js = client.get("/static/app.js").get_data(as_text=True)

        self.assertIn('const CUSTOM_PERIOD_START_KEY = "customPeriodStart";', js)
        self.assertIn('const SELECTED_PERIOD_KEY = "selectedPeriod";', js)
        self.assertIn('storeValue(SELECTED_PERIOD_KEY, selectedPeriod);', js)
        self.assertIn('params.set("period_start", customPeriodStart())', js)
        self.assertNotIn("2024-01-11", js)

    def test_period_returns_are_cash_flow_adjusted_and_show_msci(self) -> None:
        with app.app.test_client() as client:
            js = client.get("/static/app.js").get_data(as_text=True)

        self.assertIn("function portfolioTimeWeightedReturns(series)", js)
        self.assertIn("const intervalFactor = flowAdjustedGrowth(previousValue, currentValue, cashFlow);", js)
        self.assertIn("const coverageChanged =", js)
        self.assertIn("msci_return_pct: true", js)

    def test_system_theme_is_reachable(self) -> None:
        """The two-state toggle this replaced had no way back to 'follow the OS'.

        'System' is the absence of an override, so choosing it must clear both the
        attribute and the stored value rather than writing a third one.
        """
        with app.app.test_client() as client:
            js = client.get("/static/app.js").get_data(as_text=True)

        self.assertIn('if (choice === "system")', js)
        self.assertIn('root.removeAttribute("data-theme")', js)
        self.assertIn("storeValue(THEME_KEY, null)", js)

    def test_settings_menu_closes_on_escape_and_outside_click(self) -> None:
        with app.app.test_client() as client:
            js = client.get("/static/app.js").get_data(as_text=True)

        self.assertIn('event.key === "Escape"', js)
        self.assertIn('document.addEventListener("click", () => setSettingsOpen(false))', js)

    def test_rankings_do_not_block_the_main_dashboard_render(self) -> None:
        with app.app.test_client() as client:
            js = client.get("/static/app.js").get_data(as_text=True)

        load_start = js.index("async function load(refresh")
        load_end = js.index('document.querySelectorAll("#periods button")', load_start)
        load_body = js[load_start:load_end]
        self.assertIn("renderDashboard(data);", load_body)
        self.assertIn('renderSection("rankings-content", () => void loadRankings(params, requestId))', load_body)
        self.assertNotIn("Promise.all", load_body)

    def test_every_section_has_a_stable_key(self) -> None:
        """Section preferences are stored by key, so every section needs one."""
        html = render()
        main = html[html.index("<main>") : html.index("</main>")]
        sections = re.findall(r"<section\b([^>]*)>", main)
        self.assertTrue(sections)
        without_key = [s for s in sections if "data-section=" not in s]
        self.assertEqual(without_key, [], "sections cannot be reordered without a key")
        keys = re.findall(r'data-section="([^"]+)"', main)
        self.assertEqual(len(keys), len(set(keys)), "duplicate section keys")

    def test_every_section_has_an_icon_and_a_place_in_the_rail(self) -> None:
        """The section rail is built from these keys; a missing one would fall back to a blank icon."""
        template = (APP_DIR / "templates" / "index.html").read_text(encoding="utf-8")
        with app.app.test_client() as client:
            js = client.get("/static/app.js").get_data(as_text=True)

        identity = js[js.index("const SECTION_IDENTITY = {") : js.index("const SECTION_ACCENTS")]
        known = set(re.findall(r'"([a-z-]+)": \{ tier:', identity))
        keys = set(re.findall(r'data-section="([^"]+)"', template))
        self.assertEqual(keys - known, set(), "sections without an icon or rail label")
        self.assertIn('id="section-nav-list"', render())
        self.assertIn("buildSectionNav();\n    }", js, "the rail must follow saved order and visibility")

    def test_rail_groups_every_section_and_old_default_orders_follow_the_new_one(self) -> None:
        with app.app.test_client() as client:
            js = client.get("/static/app.js").get_data(as_text=True)

        identity = js[js.index("const SECTION_IDENTITY = {") : js.index("const SECTION_GROUPS")]
        entries = re.findall(r'"([a-z-]+)": \{ tier:[^}]*group: "([a-z]+)" \}', identity)
        self.assertEqual(len(entries), identity.count("{ tier:"), "a section without a rail group")
        groups_block = js[js.index("const SECTION_GROUPS = {") : js.index("const SECTION_ACCENTS")]
        groups = set(re.findall(r"^\s+([a-z]+): \"", groups_block, re.MULTILINE))
        self.assertEqual({group for _, group in entries} - groups, set())
        # an order saved while it was still the default is not a user choice
        self.assertIn("UNCHOSEN_ORDERS.has(JSON.stringify(stored.order))", js)
        self.assertIn('class="rail-group-label"', js)

    def test_view_options_keep_every_choice_behind_one_labelled_button(self) -> None:
        html = render()
        panel = html[html.index('id="view-options"') : html.index('<div class="lede"')]
        for control in ("berkshire-mode", "proxy-mode", "live-mode"):
            self.assertIn(f'id="{control}"', panel)
        self.assertIn('aria-controls="view-options"', html)
        self.assertIn('aria-expanded="false"', html)
        # the return mode stays in view: every figure on the page depends on it
        self.assertNotIn('id="return-mode"', panel)
        self.assertIn('id="return-mode"', html)

    def test_headline_chart_plots_value_and_the_windows_return(self) -> None:
        html = render()
        for element in ("lede-read-value", "lede-read-return", "lede-plot", "lede-cursor"):
            self.assertIn(f'id="{element}"', html)
        with app.app.test_client() as client:
            js = client.get("/static/app.js").get_data(as_text=True)
        # the return line is the same time-weighted series the performance chart draws
        self.assertIn("renderLedeChart(filtered, normalizedReturns, valueDefs[0][0], valueDefs[1][0]);", js)
        self.assertIn('plot.addEventListener("pointermove"', js)

    def test_movers_rank_price_moves_and_your_money_separately(self) -> None:
        with app.app.test_client() as client:
            js = client.get("/static/app.js").get_data(as_text=True)
        self.assertIn("Top 3 by price move", js)
        self.assertIn("Top 3 by € on your money", js)
        self.assertIn("Math.abs(b.pricePct) - Math.abs(a.pricePct)", js)
        self.assertIn("Math.abs(b.amount) - Math.abs(a.amount)", js)
        # snapshots built before price_pct existed still rank by their price move
        self.assertIn("variation.price_pct === undefined ? pctMove : variation.price_pct", js)

    def test_section_preferences_survive_an_unknown_key(self) -> None:
        """A stored preference from an older build must not drop or duplicate sections."""
        with app.app.test_client() as client:
            js = client.get("/static/app.js").get_data(as_text=True)

        # unknown keys are filtered against the current DOM...
        self.assertIn("if (known.has(key) && !order.includes(key)) order.push(key);", js)
        # ...and newly added sections fall back to their default position
        self.assertIn(
            "DEFAULT_ORDER.forEach((key) => { if (!order.includes(key)) order.push(key); });", js
        )

    def test_user_hidden_sections_use_their_own_attribute(self) -> None:
        """Must not reuse .is-hidden, which the app itself drives."""
        with app.app.test_client() as client:
            js = client.get("/static/app.js").get_data(as_text=True)
            css = client.get("/static/app.css").get_data(as_text=True)

        self.assertIn('setAttribute("data-section-off", "")', js)
        self.assertIn("[data-section-off]", css)
        self.assertNotIn('classList.add("is-hidden")', js)

    def test_design_tokens_lint_clean(self) -> None:
        """Run the drift guard in-process so it is enforced without CI."""
        result = subprocess.run(
            [sys.executable, str(APP_DIR / "scripts" / "lint_design_tokens.py"), "--strict"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_app_py_holds_no_inline_frontend(self) -> None:
        tree = ast.parse((APP_DIR / "app.py").read_text(encoding="utf-8"))
        oversized = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and len(node.value) > 10_000
        ]
        self.assertEqual(oversized, [], "frontend markup has leaked back into app.py")


if __name__ == "__main__":
    unittest.main()
