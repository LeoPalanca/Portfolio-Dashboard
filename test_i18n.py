"""The page can be shown in Italian: a complete catalog and a translator that keeps data as it is."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

from scripts import i18n_strings

ROOT = Path(__file__).resolve().parent
NODE = shutil.which("node")


class CatalogTest(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog = i18n_strings.catalog("it")

    def test_entries_are_well_formed(self) -> None:
        for english, italian in self.catalog["strings"].items():
            self.assertTrue(isinstance(italian, str) and italian.strip(), english)
        for english, italian in self.catalog["patterns"]:
            # A translation may drop a part Italian does not need (an English plural "s").
            self.assertLessEqual(set(re.findall(r"\{\d+\}", italian)), set(re.findall(r"\{\d+\}", english)), english)

    def test_every_text_the_page_shows_is_translated_or_kept_on_purpose(self) -> None:
        # A new English string fails here until it is added to static/i18n/it.js
        # (run scripts/i18n_strings.py --missing it to list them).
        self.assertEqual(i18n_strings.missing("it"), {"strings": [], "patterns": []})

    def test_the_pages_load_the_translator_before_their_scripts(self) -> None:
        for name in ("templates/index.html", "templates/ibkr.html"):
            page = (ROOT / name).read_text(encoding="utf-8")
            catalog, translator = page.index("i18n/it.js"), page.index("filename='i18n.js'")
            self.assertLess(catalog, translator, name)
            self.assertLess(translator, page.index("</head>"), name)
        index = (ROOT / "templates/index.html").read_text(encoding="utf-8")
        self.assertRegex(index, r'<select id="setting-language" data-i18n-skip>\s*<option value="en">English</option>\s*<option value="it">Italiano</option>')


CHECKS = r"""
const translate = createTranslator({
  strings: { "Market value": "Valore di mercato", "Holdings": "Posizioni", "Hide closed": "Nascondi chiuse", "(all dates)": "(tutte le date)" },
  patterns: [
    ["{0}/{1} open shown{2}", "{0}/{1} aperte mostrate{2}"],
    ["· {0} hidden", "· {0} nascoste"],
    ["· {0} closed shown", "· {0} chiuse mostrate"],
    ["Could not load {0}: {1}", "Impossibile caricare {0}: {1}"],
    ["{0} for you", "{0} per te"],
    ["{0} to {1}", "dal {0} al {1}"],
    ["Switching to {0}", "Passaggio a {0}"],
    ["Amount{0}", "Importo{0}"],
  ],
});
console.log(JSON.stringify({
  exact: translate("Market value"),
  spaces: translate("  Market\n   value "),
  punctuated: translate("Holdings:"),
  brackets: translate("(all dates)"),
  nested: translate("13/26 open shown · 13 hidden"),
  segments: translate("13/26 open shown · 13 hidden · 11 closed shown"),
  specificFirst: translate("Could not load Luca: timeout"),
  data: translate("Example Fund (Acc)"),
  number: translate("€1,234.56"),
  dates: translate("17 Jan 2022 to 30 Nov 2026"),
  description: translate("Transfer to Example Person"),
  labelled: translate("Switching to Example Person"),
  sorted: translate("Amount ▲"),
}));
"""


@unittest.skipIf(NODE is None, "node is not installed")
class TranslatorTest(unittest.TestCase):
    def test_exact_text_patterns_and_data(self) -> None:
        source = (ROOT / "static" / "i18n.js").read_text(encoding="utf-8")
        core = re.search(r"/\* i18n-core:start \*/(.*?)/\* i18n-core:end \*/", source, re.DOTALL)
        self.assertIsNotNone(core)
        result = subprocess.run([NODE, "-e", core.group(1) + CHECKS], capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "exact": "Valore di mercato",
            "spaces": "Valore di mercato",
            "punctuated": "Posizioni:",
            "brackets": "(tutte le date)",
            "nested": "13/26 aperte mostrate · 13 nascoste",
            "segments": "13/26 aperte mostrate · 13 nascoste · 11 chiuse mostrate",
            "specificFirst": "Impossibile caricare Luca: timeout",
            "data": None,
            "number": None,
            # A pattern with little fixed text fills in figures, never names or descriptions.
            "dates": "dal 17 Jan 2022 al 30 Nov 2026",
            "description": None,
            # One that opens with a label takes any value; a symbol-only part is fine too.
            "labelled": "Passaggio a Example Person",
            "sorted": "Importo ▲",
        })


if __name__ == "__main__":
    unittest.main()
