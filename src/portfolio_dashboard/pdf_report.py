"""The portfolio report as a PDF: a full report, a report to share, and a tax summary.

``app.build_portfolio_report`` gathers the figures (EUR amounts, ISO dates); this
module only lays them out, in English or Italian. Names of assets, brokers and
merchants are data and stay as they are; the labels of sectors, regions, asset
classes and expense categories are translated when the dictionary below knows them.
"""

from __future__ import annotations

import io
import math
import os
from collections.abc import Callable, Sequence
from datetime import date
from pathlib import Path
from typing import Any

from reportlab.graphics.shapes import Drawing, Line, Polygon, PolyLine, Rect, String
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas as pdf_canvas
from reportlab.platypus import (
    CondPageBreak,
    Flowable,
    KeepTogether,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

LANGUAGES = ("en", "it")
KINDS = ("full", "share", "tax")

# The light theme of the dashboard, on white paper.
INK = colors.HexColor("#23211e")
INK_2 = colors.HexColor("#4c4842")
MUTED = colors.HexColor("#6b655c")
RULE = colors.HexColor("#d8d5ce")
FILL = colors.HexColor("#f4f2ed")
ACCENT = colors.HexColor("#2f4b6e")
ACCENT_FILL = colors.HexColor("#e3e8ee")
POSITIVE = colors.HexColor("#2d6a4f")
NEGATIVE = colors.HexColor("#a3322a")
OCHRE = colors.HexColor("#a67c3d")
GREY_LINE = colors.HexColor("#9a9286")

# PDF viewers lack the euro sign's width for the built-in fonts (text after "€"
# overlaps it), so the report embeds real fonts found on the machine: the first
# family whose regular and bold files both exist. The built-in fonts are the last resort.
FONT_DIRS = (
    Path("/System/Library/Fonts/Supplemental"),
    Path("/Library/Fonts"),
    Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts",
    Path("/usr/share/fonts/truetype/liberation"),
    Path("/usr/share/fonts/truetype/liberation2"),
    Path("/usr/share/fonts/truetype/dejavu"),
)
SERIF_FILES = (("Georgia.ttf", "Georgia Bold.ttf"), ("georgia.ttf", "georgiab.ttf"),
               ("LiberationSerif-Regular.ttf", "LiberationSerif-Bold.ttf"), ("DejaVuSerif.ttf", "DejaVuSerif-Bold.ttf"))
SANS_FILES = (("Arial.ttf", "Arial Bold.ttf"), ("arial.ttf", "arialbd.ttf"),
              ("LiberationSans-Regular.ttf", "LiberationSans-Bold.ttf"), ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf"))
REPORTLAB_FONTS = Path(pdfmetrics.__file__).resolve().parents[1] / "fonts"
BUILT_IN = {"serif": ("Times-Roman", "Times-Bold"), "sans": ("Helvetica", "Helvetica-Bold")}


def find_font_pair(candidates: Sequence[tuple[str, str]], extra: Sequence[Path] = ()) -> tuple[Path, Path] | None:
    for regular, bold in candidates:
        for folder in (*extra, *FONT_DIRS):
            if (folder / regular).is_file() and (folder / bold).is_file():
                return folder / regular, folder / bold
    return None


def embedded_fonts() -> dict[str, tuple[str, str]]:
    """Register the report's two families once; their names by role ("serif", "sans")."""

    chosen = dict(BUILT_IN)
    for role, candidates, extra in (
        ("serif", SERIF_FILES, ()),
        ("sans", (*SANS_FILES, ("Vera.ttf", "VeraBd.ttf")), (REPORTLAB_FONTS,)),
    ):
        names = (f"Report{role.title()}", f"Report{role.title()}-Bold")
        if names[0] in pdfmetrics.getRegisteredFontNames():
            chosen[role] = names
            continue
        found = find_font_pair(candidates, extra)
        if found is None:
            continue
        try:
            for name, path in zip(names, found, strict=True):
                pdfmetrics.registerFont(TTFont(name, str(path)))
        except Exception:  # noqa: BLE001, S112 - an unreadable font file falls back to the built-in one
            continue
        pdfmetrics.registerFontFamily(names[0], normal=names[0], bold=names[1], italic=names[0], boldItalic=names[1])
        chosen[role] = names
    return chosen


SERIF, SERIF_BOLD = BUILT_IN["serif"]
SANS, SANS_BOLD = BUILT_IN["sans"]

PAGE_WIDTH, PAGE_HEIGHT = A4
MARGIN_X, MARGIN_TOP, MARGIN_BOTTOM = 46, 58, 50
WIDTH = PAGE_WIDTH - 2 * MARGIN_X

MONTHS = {
    "en": ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"),
    "it": ("gen", "feb", "mar", "apr", "mag", "giu", "lug", "ago", "set", "ott", "nov", "dic"),
}

# Every label the report prints: English, Italian.
TEXT: dict[str, tuple[str, str]] = {
    "kind.full": ("Portfolio report", "Report del portafoglio"),
    "kind.share": ("Portfolio report", "Report del portafoglio"),
    "kind.tax": ("Tax summary", "Riepilogo fiscale"),
    "window.all": ("Since the first trade", "Dalla prima operazione"),
    "window.ytd": ("Year to date {0}", "Da inizio {0}"),
    "window.1y": ("The last 12 months", "Gli ultimi 12 mesi"),
    "window.1m": ("The last month", "L'ultimo mese"),
    "window.1w": ("The last week", "L'ultima settimana"),
    "window.custom": ("Since {0}", "Dal {0}"),
    "dates": ("{0} to {1}", "dal {0} al {1}"),
    "prices_of": ("prices of {0}", "prezzi del {0}"),
    "all_brokers": ("all brokers", "tutti i broker"),
    "broker_only": ("{0} only", "solo {0}"),
    "live_only": ("listed assets only", "solo titoli quotati"),
    "berkshire_13f": ("Berkshire seen through its holdings", "Berkshire vista attraverso i suoi titoli"),
    "proxy_on": ("composition gaps filled by similar funds", "composizioni mancanti stimate da fondi simili"),
    "page": ("page {0} of {1}", "pagina {0} di {1}"),
    "generated": ("Generated {0}", "Generato il {0}"),
    "footer_share": ("Prepared with Portfolio Dashboard from the owner's broker statements.", "Preparato con Portfolio Dashboard dagli estratti dei broker del titolare."),
    "footer_full": ("Personal: includes income and expenses.", "Personale: contiene entrate e uscite."),
    "footer_tax": ("Not a tax computation: check each figure against the broker's tax report.", "Non è un calcolo delle imposte: verifica ogni cifra con il report fiscale del broker."),
    # Lede
    "lede.all": (
        "The investments are worth {0}, against {1} of net contributions since the first trade: {2}.",
        "Gli investimenti valgono {0}, a fronte di {1} di versamenti netti dalla prima operazione: {2}.",
    ),
    "lede.all_out": (
        "The investments are worth {0}, after taking out {1} more than was put in since the first trade: {2}.",
        "Gli investimenti valgono {0}, dopo aver ritirato {1} più di quanto versato dalla prima operazione: {2}.",
    ),
    "lede.window_in": (
        "The investments went from {0} to {1}, with {2} put in along the way: {3}.",
        "Gli investimenti sono passati da {0} a {1}, con {2} versati nel frattempo: {3}.",
    ),
    "lede.window_out": (
        "The investments went from {0} to {1}, with {2} taken out along the way: {3}.",
        "Gli investimenti sono passati da {0} a {1}, con {2} ritirati nel frattempo: {3}.",
    ),
    "lede.gain": ("a gain of {0}", "un guadagno di {0}"),
    "lede.loss": ("a loss of {0}", "una perdita di {0}"),
    "lede.twr": (
        "Time-weighted, they returned {0}; over the same dates the MSCI World returned {1} and prices rose {2}.",
        "Il rendimento ponderato nel tempo è {0}; nelle stesse date l'MSCI World ha reso {1} e i prezzi sono saliti del {2}.",
    ),
    "lede.better": ("That is {0} points better than the MSCI World.", "Sono {0} punti meglio dell'MSCI World."),
    "lede.worse": ("That is {0} points worse than the MSCI World.", "Sono {0} punti peggio dell'MSCI World."),
    "lede.empty": ("No valued history in this window.", "Nessuna valorizzazione in questo periodo."),
    # Figures
    "kpi.value": ("Value", "Valore"),
    "kpi.value_sub": ("on {0}", "al {0}"),
    "kpi.gain": ("Gain in the period", "Guadagno nel periodo"),
    "kpi.gain_in": ("after {0} put in", "con {0} versati"),
    "kpi.gain_out": ("after {0} taken out", "con {0} ritirati"),
    "kpi.return": ("Return, time-weighted", "Rendimento ponderato"),
    "kpi.return_sub": ("MSCI World {0}", "MSCI World {0}"),
    "kpi.income": ("Dividends and interest", "Dividendi e interessi"),
    "kpi.income_sub": ("net of withholding", "al netto delle ritenute"),
    "chart.value": ("Value and net contributions", "Valore e versamenti netti"),
    "chart.value_note": (
        "What the investments were worth, and the money put in minus the money taken out.",
        "Quanto valevano gli investimenti, e i soldi versati meno quelli ritirati.",
    ),
    "legend.value": ("Value", "Valore"),
    "legend.contributions": ("Net contributions", "Versamenti netti"),
    "chart.returns": ("Return compared", "Rendimento a confronto"),
    "chart.returns_note": (
        "Growth since the start of the window, deposits and withdrawals left out.",
        "Crescita dall'inizio del periodo, senza contare versamenti e prelievi.",
    ),
    "legend.portfolio": ("Portfolio", "Portafoglio"),
    "legend.msci": ("MSCI World", "MSCI World"),
    "legend.inflation": ("Inflation", "Inflazione"),
    "returns.title": ("Returns by period", "Rendimenti per periodo"),
    "returns.period": ("Period", "Periodo"),
    "returns.vs": ("vs MSCI World", "vs MSCI World"),
    "returns.1m": ("1 month", "1 mese"),
    "returns.ytd": ("Year to date", "Da inizio anno"),
    "returns.1y": ("1 year", "1 anno"),
    "returns.all": ("Since the first trade", "Dalla prima operazione"),
    "returns.from": ("{0} (from {1})", "{0} (dal {1})"),
    "points": ("{0} pt", "{0} pt"),
    "risk.title": ("Risk", "Rischio"),
    "risk.note": (
        "From the daily returns of the securities ({0} days, crypto wallet left out).",
        "Dai rendimenti giornalieri dei titoli ({0} giorni, wallet crypto escluso).",
    ),
    "risk.volatility": ("Volatility, annualised", "Volatilità annua"),
    "risk.drawdown": ("Largest fall from a peak", "Calo massimo da un picco"),
    "risk.best": ("Best day", "Giorno migliore"),
    "risk.worst": ("Worst day", "Giorno peggiore"),
    "risk.sharpe": ("Sharpe ratio, over cash", "Indice di Sharpe, sulla liquidità"),
    "allocation.title": ("Where the money is", "Dove sono i soldi"),
    "allocation.brokers": ("By broker", "Per broker"),
    "allocation.classes": ("By asset class", "Per classe"),
    "holdings.title": ("Holdings", "Posizioni"),
    "holdings.note": ("Open positions, largest first.", "Posizioni aperte, dalla più grande."),
    "col.asset": ("Asset", "Titolo"),
    "col.quantity": ("Quantity", "Quantità"),
    "col.price": ("Price", "Prezzo"),
    "col.value": ("Value €", "Valore €"),
    "col.weight": ("Weight", "Peso"),
    "col.cost": ("Cost €", "Costo €"),
    "col.gain": ("Gain €", "Guadagno €"),
    "col.gain_pct": ("Gain %", "Guadagno %"),
    "col.total": ("Total", "Totale"),
    "no_quote": ("no quote", "senza quotazione"),
    "sales.title": ("Sales in the period", "Vendite nel periodo"),
    "sales.note": (
        "Realised gains before tax, at the average cost of each asset.",
        "Risultati realizzati al lordo delle imposte, al costo medio di ogni titolo.",
    ),
    "col.sales": ("Sales", "Vendite"),
    "col.last_sale": ("Last sale", "Ultima"),
    "col.proceeds": ("Proceeds €", "Incasso €"),
    "col.result": ("Result €", "Risultato €"),
    "closed": ("closed", "chiusa"),
    "sales.none": ("No sales in this window.", "Nessuna vendita in questo periodo."),
    "exposure.title": ("What the money owns", "Cosa possiedono i soldi"),
    "exposure.note": (
        "Funds seen through their published holdings; {0} of {1} open assets covered.",
        "Fondi visti attraverso le composizioni pubblicate; coperti {0} titoli aperti su {1}.",
    ),
    "exposure.sectors": ("Sectors", "Settori"),
    "exposure.regions": ("Regions", "Aree geografiche"),
    "exposure.underlying": ("Largest underlying holdings", "Principali titoli sottostanti"),
    "other": ("Other", "Altro"),
    "income.title": ("Dividends and interest", "Dividendi e interessi"),
    "col.year": ("Year", "Anno"),
    "col.payments": ("Payments", "Pagamenti"),
    "col.gross": ("Gross €", "Lordo €"),
    "col.withheld": ("Withheld €", "Ritenute €"),
    "col.net": ("Net €", "Netto €"),
    "income.dividends": ("Dividends by year", "Dividendi per anno"),
    "income.interest": ("Interest on cash", "Interessi sulla liquidità"),
    "income.payers": ("Largest payers", "Chi ha pagato di più"),
    "col.broker": ("Broker", "Broker"),
    "flows.title": ("Money in and out", "Soldi entrati e usciti"),
    "flows.note": (
        "Buys and sales of securities; a positive net is money put in.",
        "Acquisti e vendite di titoli; un netto positivo sono soldi versati.",
    ),
    "col.bought": ("Bought €", "Acquisti €"),
    "col.sold": ("Sold €", "Vendite €"),
    "col.net_flow": ("Net €", "Netto €"),
    "costs.title": ("Costs and taxes", "Costi e imposte"),
    "costs.note": (
        "Commissions and fees, taxes on trades and dividends, and estimates where a statement shows none.",
        "Commissioni, imposte su operazioni e dividendi, e stime dove l'estratto non le riporta.",
    ),
    "col.costs": ("Costs €", "Costi €"),
    "col.taxes": ("Taxes €", "Imposte €"),
    "col.dividend_tax": ("On dividends €", "Su dividendi €"),
    "col.estimated": ("Estimated €", "Stimate €"),
    "col.total_eur": ("Total €", "Totale €"),
    "household.title": ("Income and expenses", "Entrate e uscite"),
    "household.note": (
        "From the imported bank and card accounts; transfers between your own accounts are left out.",
        "Dai conti e dalle carte importati; i giroconti tra i tuoi conti sono esclusi.",
    ),
    "household.income": ("Income", "Entrate"),
    "household.spend": ("Expenses", "Uscite"),
    "household.net": ("Income - expenses", "Entrate - uscite"),
    "household.credits": ("Money received", "Soldi ricevuti"),
    "household.by_year": ("By year", "Per anno"),
    "household.by_month": ("The last 12 months", "Gli ultimi 12 mesi"),
    "household.categories": ("Expenses by category", "Uscite per categoria"),
    "household.coverage": ("Accounts: {0}.", "Conti: {0}."),
    "household.groups": ("Groups", "Gruppi"),
    "col.group": ("Group", "Gruppo"),
    "col.period": ("Period", "Periodo"),
    "col.money_in": ("Money in €", "Entrate €"),
    "col.month": ("Month", "Mese"),
    "col.income": ("Income €", "Entrate €"),
    "col.spend": ("Expenses €", "Uscite €"),
    "col.credits": ("Received €", "Ricevuti €"),
    "col.balance": ("Net €", "Netto €"),
    "notes.title": ("How the figures are made", "Come sono calcolate le cifre"),
    "note.twr": (
        "Returns are time-weighted: deposits and withdrawals are not counted as gains.",
        "I rendimenti sono ponderati nel tempo: versamenti e prelievi non contano come guadagni.",
    ),
    "note.prices": (
        "Values use each listing's last close, converted to euro; prices of {0}.",
        "I valori usano l'ultima chiusura di ogni titolo, convertita in euro; prezzi del {0}.",
    ),
    "note.realised": (
        "Realised results are before tax, at the average cost of each asset across brokers.",
        "I risultati realizzati sono al lordo delle imposte, al costo medio di ogni titolo su tutti i broker.",
    ),
    "note.benchmarks": (
        "The MSCI World and inflation (euro area) are measured over the same dates as the portfolio.",
        "MSCI World e inflazione (area euro) sono misurati sulle stesse date del portafoglio.",
    ),
    "note.xlsx": (
        "Every row behind these tables is in the XLSX export.",
        "Tutte le righe dietro queste tabelle sono nell'export XLSX.",
    ),
    # Tax summary
    "tax.title": ("Tax summary {0}", "Riepilogo fiscale {0}"),
    "tax.year": ("{0}", "{0}"),
    "tax.year_partial": ("{0}, to {1}", "{0}, al {1}"),
    "tax.summary": ("Summary", "Riepilogo"),
    "tax.gains": ("Realised gains", "Plusvalenze realizzate"),
    "tax.losses": ("Realised losses", "Minusvalenze realizzate"),
    "tax.net": ("Net realised result", "Risultato netto realizzato"),
    "tax.dividends_gross": ("Dividends, gross", "Dividendi lordi"),
    "tax.dividends_withheld": ("Withheld on dividends", "Ritenute sui dividendi"),
    "tax.interest_gross": ("Interest, gross", "Interessi lordi"),
    "tax.interest_withheld": ("Withheld on interest", "Ritenute sugli interessi"),
    "tax.costs": ("Commissions and fees", "Commissioni e spese"),
    "tax.taxes": ("Taxes on trades and holdings", "Imposte su operazioni e titoli"),
    "tax.estimated": ("Estimated taxes", "Imposte stimate"),
    "tax.by_broker": ("Realised results by broker and type", "Risultati realizzati per broker e tipo"),
    "col.type": ("Type", "Tipo"),
    "col.gains": ("Gains €", "Plusvalenze €"),
    "col.losses": ("Losses €", "Minusvalenze €"),
    "tax.sales": ("Sales", "Vendite"),
    "col.date": ("Date", "Data"),
    "col.isin": ("ISIN", "ISIN"),
    "tax.dividends": ("Dividends", "Dividendi"),
    "tax.interest": ("Interest on cash", "Interessi sulla liquidità"),
    "tax.costs_table": ("Costs and taxes paid", "Costi e imposte pagate"),
    "col.amount": ("Amount €", "Importo €"),
    "col.count": ("Count", "Numero"),
    "tax.holdings": ("Holdings at the start and end of the year", "Titoli a inizio e fine anno"),
    "tax.holdings_note": (
        "Quantity and value at the last close of 31 December of the year before and of {0}; days with shares in hand.",
        "Quantità e valore all'ultima chiusura del 31 dicembre dell'anno prima e del {0}; giorni di possesso.",
    ),
    "col.qty_start": ("Qty start", "Q.tà inizio"),
    "col.value_start": ("Value start €", "Valore inizio €"),
    "col.qty_end": ("Qty end", "Q.tà fine"),
    "col.value_end": ("Value end €", "Valore fine €"),
    "col.days": ("Days", "Giorni"),
    "tax.nothing": ("Nothing to report.", "Niente da riportare."),
    "tax.estimated_mark": ("* estimated by the dashboard", "* stimata dalla dashboard"),
    "note.tax_check": (
        "Prepared from the imported statements to help fill in the tax return; it is not a tax computation. Check each figure against the tax report of each broker.",
        "Preparato dagli estratti importati come aiuto per la dichiarazione; non è un calcolo delle imposte. Verifica ogni cifra con il report fiscale di ciascun broker.",
    ),
    "note.tax_cost": (
        "Gains and losses: proceeds before tax minus the average cost of the shares sold, across all brokers. A broker's own report may use its own average cost.",
        "Plus e minusvalenze: incasso al lordo delle imposte meno il costo medio delle quote vendute, su tutti i broker. Il report di un broker può usare il proprio costo medio.",
    ),
    "note.tax_fx": (
        "Amounts in euro at the exchange rate of each trade or payment.",
        "Importi in euro al cambio di ogni operazione o pagamento.",
    ),
    "note.tax_holdings": (
        "Holdings: quantities in today's shares (after any split); the crypto wallet is not included.",
        "Titoli: quantità in quote di oggi (dopo eventuali frazionamenti); il wallet crypto non è incluso.",
    ),
    "type.etf": ("ETF", "ETF"),
    "type.stock": ("Stock", "Azione"),
    "type.crypto": ("Crypto", "Cripto"),
    "type.other": ("Other", "Altro"),
    "friction.cost": ("Commissions and fees", "Commissioni e spese"),
    "friction.tax": ("Taxes", "Imposte"),
}

# Labels that come with the data (sectors, regions, asset classes, expense categories).
DATA_LABELS_IT: dict[str, str] = {
    "Equity": "Azioni", "Cash": "Liquidità", "Crypto": "Cripto", "Bonds": "Obbligazioni", "Bond": "Obbligazioni",
    "Fixed Income": "Obbligazioni", "Commodities": "Materie prime", "Commodity": "Materie prime", "Other": "Altro",
    "Information Technology": "Tecnologia", "Financials": "Finanza", "Consumer Staples": "Beni di prima necessità",
    "Communication Services": "Comunicazioni", "Consumer Discretionary": "Beni voluttuari", "Health Care": "Sanità",
    "Industrials": "Industria", "Energy": "Energia", "Materials": "Materiali", "Utilities": "Servizi pubblici",
    "Real Estate": "Immobiliare", "Cash / Money Market": "Liquidità / monetario", "Multi-Sector Holdings": "Holding diversificate",
    "Unclassified": "Non classificato", "Unknown from proxy data": "Sconosciuto (dati stimati)", "Unknown": "Sconosciuto",
    "United States": "Stati Uniti", "United Kingdom": "Regno Unito", "Japan": "Giappone", "Switzerland": "Svizzera",
    "Germany": "Germania", "France": "Francia", "Italy": "Italia", "Spain": "Spagna", "Netherlands": "Paesi Bassi",
    "Canada": "Canada", "Australia": "Australia", "China": "Cina", "Taiwan": "Taiwan", "Korea (South)": "Corea del Sud",
    "Korea, Republic of": "Corea del Sud", "South Korea": "Corea del Sud", "India": "India", "Denmark": "Danimarca",
    "Sweden": "Svezia", "Norway": "Norvegia", "Finland": "Finlandia", "Ireland": "Irlanda", "Belgium": "Belgio",
    "Austria": "Austria", "Portugal": "Portogallo", "Singapore": "Singapore", "Hong Kong": "Hong Kong", "Brazil": "Brasile",
    "Mexico": "Messico", "South Africa": "Sudafrica", "Saudi Arabia": "Arabia Saudita", "Israel": "Israele",
    "Eurozone": "Area euro", "Europe": "Europa", "Global": "Globale", "Emerging Markets": "Mercati emergenti",
    "Poland": "Polonia", "Indonesia": "Indonesia", "Thailand": "Thailandia", "Malaysia": "Malesia", "Chile": "Cile",
    "New Zealand": "Nuova Zelanda", "Luxembourg": "Lussemburgo", "Turkey": "Turchia", "United Arab Emirates": "Emirati Arabi Uniti",
    "Housing & Utilities": "Casa e utenze", "Shopping": "Acquisti", "Uncategorized": "Senza categoria",
    "Transport & Fuel": "Trasporti e carburante", "Groceries": "Spesa alimentare", "Education": "Istruzione",
    "Travel & Lodging": "Viaggi e alloggi", "Dining": "Ristoranti", "Subscriptions & Digital": "Abbonamenti e digitale",
    "Health & Personal Care": "Salute e cura personale", "Entertainment": "Svago", "Fees": "Commissioni",
    "Family account": "Conto famiglia", "Investments": "Investimenti", "Refunds": "Rimborsi", "Income": "Entrate",
    "Credits": "Accrediti", "Personal Transfers": "Trasferimenti personali", "Gifts & Donations": "Regali e donazioni",
    "Insurance": "Assicurazioni", "Taxes": "Imposte", "Top-ups": "Ricariche",
    "Associations & donations": "Associazioni e donazioni", "Money received": "Soldi ricevuti",
    "Cash Withdrawals": "Prelievi", "Transfers out": "Bonifici in uscita",
}


class Words:
    """Labels, numbers and dates in one language."""

    def __init__(self, language: str) -> None:
        self.language = language if language in LANGUAGES else "en"
        self.it = self.language == "it"

    def __call__(self, key: str, *values: Any) -> str:
        english, italian = TEXT[key]
        template = italian if self.it else english
        for index, value in enumerate(values):
            template = template.replace(f"{{{index}}}", str(value))
        return template

    def label(self, text: Any) -> str:
        raw = "" if text is None else str(text)
        return DATA_LABELS_IT.get(raw, raw) if self.it else raw

    def number(self, value: Any, decimals: int = 2, sign: bool = False) -> str:
        if value is None or (isinstance(value, float) and not math.isfinite(value)):
            return "-"
        number = float(value)
        if round(number, decimals) == 0:
            number = 0.0
        body = f"{abs(number):,.{decimals}f}"
        if self.it:
            body = body.replace(",", "\0").replace(".", ",").replace("\0", ".")
        prefix = "-" if number < 0 else ("+" if sign and number > 0 else "")
        return prefix + body

    def money(self, value: Any, decimals: int = 0, sign: bool = False) -> str:
        if value is None:
            return "-"
        body = self.number(value, decimals, sign)
        prefix = body[0] if body[:1] in "+-" else ""
        body = body[len(prefix):]
        return f"{prefix}{body} €" if self.it else f"{prefix}€{body}"

    def percent(self, value: Any, decimals: int = 1, sign: bool = True) -> str:
        return "-" if value is None else f"{self.number(value, decimals, sign)}%"

    def quantity(self, value: Any) -> str:
        if value is None:
            return "-"
        number = float(value)
        if abs(number - round(number)) < 1e-9:
            return self.number(number, 0)
        decimals = 6 if abs(number) < 1 else 4
        text = self.number(number, decimals)
        separator = "," if self.it else "."
        return text.rstrip("0").rstrip(separator) if separator in text else text

    def day(self, iso: Any) -> str:
        if not iso:
            return "-"
        value = date.fromisoformat(str(iso)[:10])
        return f"{value.day} {MONTHS[self.language][value.month - 1]} {value.year}"

    def month(self, iso_month: str) -> str:
        year, month = iso_month[:7].split("-")
        return f"{MONTHS[self.language][int(month) - 1]} {year}"


def escape(value: Any) -> str:
    return ("" if value is None else str(value)).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def tone(value: Any) -> str:
    if value is None:
        return ""
    return "pos" if float(value) > 0.005 else ("neg" if float(value) < -0.005 else "")


def build_styles() -> dict[str, ParagraphStyle]:
    return {
        "kicker": ParagraphStyle("kicker", fontName=SANS, fontSize=8.5, leading=11, textColor=MUTED),
        "title": ParagraphStyle("title", fontName=SERIF, fontSize=27, leading=31, textColor=INK, spaceBefore=2, spaceAfter=3),
        "subtitle": ParagraphStyle("subtitle", fontName=SANS, fontSize=8.5, leading=12, textColor=INK_2),
        "lede": ParagraphStyle("lede", fontName=SERIF, fontSize=12.5, leading=17.5, textColor=INK),
        "h2": ParagraphStyle("h2", fontName=SERIF, fontSize=16, leading=19, textColor=INK, spaceBefore=4),
        "h3": ParagraphStyle("h3", fontName=SANS_BOLD, fontSize=8, leading=11, textColor=INK, spaceBefore=2),
        "year": ParagraphStyle("year", fontName=SERIF, fontSize=24, leading=28, textColor=INK),
        "note": ParagraphStyle("note", fontName=SANS, fontSize=7.5, leading=10, textColor=MUTED),
        "body": ParagraphStyle("body", fontName=SANS, fontSize=8, leading=11, textColor=INK_2),
        "cell": ParagraphStyle("cell", fontName=SANS, fontSize=7.6, leading=9.4, textColor=INK),
        "cell_sub": ParagraphStyle("cell_sub", fontName=SANS, fontSize=6.4, leading=8, textColor=MUTED),
        "head": ParagraphStyle("head", fontName=SANS, fontSize=6.8, leading=8.4, textColor=MUTED),
        "head_r": ParagraphStyle("head_r", fontName=SANS, fontSize=6.8, leading=8.4, textColor=MUTED, alignment=TA_RIGHT),
        "kpi_label": ParagraphStyle("kpi_label", fontName=SANS, fontSize=7.4, leading=9.5, textColor=MUTED),
        "kpi_value": ParagraphStyle("kpi_value", fontName=SANS, fontSize=17, leading=21, textColor=INK),
        "kpi_sub": ParagraphStyle("kpi_sub", fontName=SANS, fontSize=7, leading=9, textColor=MUTED),
    }


STYLES = build_styles()
TONES = {"pos": POSITIVE, "neg": NEGATIVE, "muted": MUTED}


def colored(text: str, value: Any) -> str:
    color = {"pos": "#2d6a4f", "neg": "#a3322a"}.get(tone(value))
    return f'<font color="{color}">{text}</font>' if color else text


# ── Building blocks ────────────────────────────────────────────────────────────


def section(title: str, note: str | None = None, space: float = 18) -> list[Flowable]:
    parts: list[Flowable] = [CondPageBreak(150), Spacer(1, space), Paragraph(escape(title), STYLES["h2"])]
    if note:
        parts += [Spacer(1, 1), Paragraph(escape(note), STYLES["note"])]
    parts.append(Spacer(1, 7))
    return parts


def note_list(notes: Sequence[str]) -> list[Flowable]:
    style = ParagraphStyle("note_item", parent=STYLES["body"], leftIndent=9, bulletIndent=0, spaceAfter=3)
    return [Paragraph(escape(note), style, bulletText="-") for note in notes]


def subheading(title: str) -> list[Flowable]:
    return [Spacer(1, 8), Paragraph(escape(title), STYLES["h3"]), Spacer(1, 3)]


Cell = Any  # str, Paragraph, Drawing, or (text, tone)


def data_table(
    header: Sequence[str],
    rows: Sequence[Sequence[Cell]],
    widths: Sequence[float],
    align: str,
    total: Sequence[Cell] | None = None,
) -> Table:
    """A ruled table: header, rows, and an optional total; ``align`` is one letter (L/R) per column."""

    head = [Paragraph(escape(text), STYLES["head_r" if align[index] == "R" else "head"]) for index, text in enumerate(header)]
    body: list[list[Any]] = [head]
    tones: list[tuple[int, int, str]] = []
    for row in [*rows, *([total] if total else [])]:
        cells = []
        for column, cell in enumerate(row):
            if isinstance(cell, tuple):
                text, cell_tone = cell
                if cell_tone:
                    tones.append((column, len(body), cell_tone))
                cell = text
            cells.append(cell)
        body.append(cells)
    style = [
        ("FONT", (0, 1), (-1, -1), SANS, 7.6),
        ("TEXTCOLOR", (0, 1), (-1, -1), INK),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("VALIGN", (0, 0), (-1, 0), "BOTTOM"),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING", (0, 0), (-1, -1), 2.6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2.6),
        ("LINEBELOW", (0, 0), (-1, 0), 0.7, INK),
        ("LINEBELOW", (0, 1), (-1, -1), 0.25, RULE),
        ("LEFTPADDING", (0, 0), (0, -1), 0),
        ("RIGHTPADDING", (-1, 0), (-1, -1), 0),
    ]
    for column, letter in enumerate(align):
        if letter == "R":
            style.append(("ALIGN", (column, 1), (column, -1), "RIGHT"))
    if total:
        style += [
            ("LINEABOVE", (0, -1), (-1, -1), 0.7, INK),
            ("LINEBELOW", (0, -1), (-1, -1), 0, colors.white),
            ("FONT", (0, -1), (-1, -1), SANS_BOLD, 7.6),
        ]
    for column, row_index, cell_tone in tones:
        style.append(("TEXTCOLOR", (column, row_index), (column, row_index), TONES[cell_tone]))
    table = Table(body, colWidths=list(widths), repeatRows=1, hAlign="LEFT")
    table.setStyle(TableStyle(style))
    return table


def asset_cell(name: str, detail: str = "") -> Paragraph:
    text = escape(name)
    if detail:
        text += f'<br/><font size="6.4" color="#6b655c">{escape(detail)}</font>'
    return Paragraph(text, STYLES["cell"])


def bar(share: float, width: float, color: colors.Color = ACCENT) -> Drawing:
    drawing = Drawing(width, 7)
    drawing.add(Rect(0, 1, width, 5, fillColor=FILL, strokeColor=None))
    if share > 0:
        drawing.add(Rect(0, 1, max(0.8, width * min(share, 1.0)), 5, fillColor=color, strokeColor=None))
    return drawing


def bar_table(words: Words, items: Sequence[dict[str, Any]], width: float, color: colors.Color = ACCENT) -> Table:
    """Label, bar, value and weight for each item; items carry name, value and weight (%)."""

    top = max((float(item.get("weight") or 0) for item in items), default=0) or 1.0
    bar_width = width * 0.30
    rows = [
        [
            Paragraph(escape(words.label(item["name"])), STYLES["cell"]),
            bar(float(item.get("weight") or 0) / top, bar_width, color),
            words.number(item.get("value"), 0),
            words.percent(item.get("weight"), 1, sign=False),
        ]
        for item in items
    ]
    table = Table(rows, colWidths=[width * 0.38, bar_width + 8, width * 0.17, width * 0.15 - 8], hAlign="LEFT")
    table.setStyle(TableStyle([
        ("FONT", (0, 0), (-1, -1), SANS, 7.6),
        ("TEXTCOLOR", (0, 0), (-1, -1), INK),
        ("TEXTCOLOR", (3, 0), (3, -1), MUTED),
        ("ALIGN", (2, 0), (-1, -1), "RIGHT"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ("LINEBELOW", (0, 0), (-1, -1), 0.25, RULE),
    ]))
    return table


def side_by_side(left: Sequence[Flowable], right: Sequence[Flowable], gap: float = 18) -> Table:
    column = (WIDTH - gap) / 2
    table = Table([[list(left), list(right)]], colWidths=[column + gap, column], hAlign="LEFT")
    table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (0, 0), gap),
        ("RIGHTPADDING", (1, 0), (1, 0), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    return table


def kpi_strip(cells: Sequence[tuple[str, str, str, Any]]) -> Table:
    """Label, figure, note and the value that colours the figure, side by side."""

    width = WIDTH / len(cells)
    row = []
    for label, figure, note, value in cells:
        row.append([
            Paragraph(escape(label), STYLES["kpi_label"]),
            Spacer(1, 2),
            Paragraph(colored(escape(figure), value), STYLES["kpi_value"]),
            Spacer(1, 1),
            Paragraph(escape(note), STYLES["kpi_sub"]),
        ])
    table = Table([row], colWidths=[width] * len(cells), hAlign="LEFT")
    table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LINEABOVE", (0, 0), (-1, 0), 0.8, INK),
        ("LINEBELOW", (0, 0), (-1, 0), 0.25, RULE),
        ("LINEAFTER", (0, 0), (-2, 0), 0.25, RULE),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("LEFTPADDING", (0, 0), (0, 0), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 7),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
    ]))
    return table


# ── Charts ──────────────────────────────────────────────────────────────────────


def nice_step(span: float, ticks: int = 4) -> float:
    if span <= 0:
        return 1.0
    raw = span / ticks
    power = 10 ** math.floor(math.log10(raw))
    for factor in (1, 2, 2.5, 5, 10):
        if raw <= factor * power:
            return factor * power
    return 10 * power


def date_ticks(words: Words, start: date, end: date) -> list[tuple[date, str]]:
    span = (end - start).days
    if span > 3 * 365:
        return [(date(year, 1, 1), str(year)) for year in range(start.year + 1, end.year + 1)]
    step = 3 if span > 300 else (1 if span > 50 else 0)
    if step:
        ticks = []
        cursor = date(start.year, start.month, 1)
        while cursor <= end:
            if cursor > start and (cursor.month - 1) % step == 0:
                ticks.append((cursor, f"{MONTHS[words.language][cursor.month - 1]} {str(cursor.year)[2:]}"))
            cursor = date(cursor.year + (cursor.month == 12), cursor.month % 12 + 1, 1)
        return ticks
    days = max(1, span // 5)
    return [
        (date.fromordinal(start.toordinal() + offset), words.day(date.fromordinal(start.toordinal() + offset).isoformat())[:-5])
        for offset in range(days, span + 1, days)
    ]


def split_runs(points: Sequence[tuple[date, float]], gap_days: int = 40) -> list[list[tuple[date, float]]]:
    """Separate stretches of a line where nothing was held (no point for over a month)."""

    runs: list[list[tuple[date, float]]] = []
    for point in points:
        if runs and (point[0] - runs[-1][-1][0]).days <= gap_days:
            runs[-1].append(point)
        else:
            runs.append([point])
    return runs


def line_chart(
    words: Words,
    lines: Sequence[dict[str, Any]],
    height: float,
    value_text: Callable[[float], str],
    zero_line: bool = False,
) -> Drawing:
    """Lines over time; each line has points [(date, value)], color, label, and optional width, dash and fill."""

    drawing = Drawing(WIDTH, height)
    points = [point for line in lines for point in line["points"] if point[1] is not None]
    if len(points) < 2:
        return drawing
    left, right, bottom, top = 40, 4, 14, 16
    start = min(point[0] for point in points)
    end = max(point[0] for point in points)
    low = min(point[1] for point in points)
    high = max(point[1] for point in points)
    if zero_line or low >= 0:
        low = min(low, 0.0)
    step = nice_step(high - low)
    low = math.floor(low / step) * step
    high = math.ceil(high / step) * step
    if high == low:
        high = low + step
    plot_w, plot_h = WIDTH - left - right, height - bottom - top
    span = max(1, (end - start).days)

    def x(day: date) -> float:
        return left + (day - start).days / span * plot_w

    def y(value: float) -> float:
        return bottom + (value - low) / (high - low) * plot_h

    tick = low
    while tick <= high + step / 2:
        drawing.add(Line(left, y(tick), WIDTH - right, y(tick), strokeColor=INK if abs(tick) < step / 1e6 and low < 0 else RULE, strokeWidth=0.6 if abs(tick) < step / 1e6 and low < 0 else 0.25))
        drawing.add(String(left - 5, y(tick) - 2.4, value_text(tick), fontName=SANS, fontSize=6.4, fillColor=MUTED, textAnchor="end"))
        tick += step
    for day, label in date_ticks(words, start, end):
        drawing.add(Line(x(day), bottom, x(day), bottom - 3, strokeColor=RULE, strokeWidth=0.5))
        drawing.add(String(x(day), bottom - 10, label, fontName=SANS, fontSize=6.4, fillColor=MUTED, textAnchor="middle"))
    for line in lines:
        for run in split_runs([point for point in line["points"] if point[1] is not None]):
            coordinates = [value for day, amount in run for value in (x(day), y(amount))]
            if line.get("fill") and len(run) > 1:
                drawing.add(Polygon([*coordinates, x(run[-1][0]), y(max(low, 0.0)), x(run[0][0]), y(max(low, 0.0))], fillColor=ACCENT_FILL, strokeColor=None))
            if len(run) > 1:
                drawing.add(PolyLine(coordinates, strokeColor=line["color"], strokeWidth=line.get("width", 1.1), strokeDashArray=line.get("dash"), strokeLineJoin=1))
    legend_x: float = left
    for line in lines:
        drawing.add(Line(legend_x, height - 6, legend_x + 14, height - 6, strokeColor=line["color"], strokeWidth=line.get("width", 1.1) + 0.4, strokeDashArray=line.get("dash")))
        drawing.add(String(legend_x + 18, height - 8.4, line["label"], fontName=SANS, fontSize=7, fillColor=INK_2))
        legend_x += 26 + len(line["label"]) * 3.6
    return drawing


# ── Pages ───────────────────────────────────────────────────────────────────────


def canvas_class(header_left: str, header_right: str, footer_left: str, words: Words) -> type:
    class ReportCanvas(pdf_canvas.Canvas):
        """Draws running header and footer once the page count is known."""

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._pages: list[dict[str, Any]] = []

        def showPage(self) -> None:
            self._pages.append(dict(self.__dict__))
            self._startPage()

        def save(self) -> None:
            for state in self._pages:
                self.__dict__.update(state)
                self.decorate(len(self._pages))
                super().showPage()
            super().save()

        def decorate(self, count: int) -> None:
            self.saveState()
            self.setFont(SANS, 7)
            self.setFillColor(MUTED)
            if self._pageNumber > 1:
                self.drawString(MARGIN_X, PAGE_HEIGHT - 34, header_left)
                self.drawRightString(PAGE_WIDTH - MARGIN_X, PAGE_HEIGHT - 34, header_right)
                self.setStrokeColor(RULE)
                self.setLineWidth(0.4)
                self.line(MARGIN_X, PAGE_HEIGHT - 39, PAGE_WIDTH - MARGIN_X, PAGE_HEIGHT - 39)
            self.drawString(MARGIN_X, 28, footer_left)
            self.drawRightString(PAGE_WIDTH - MARGIN_X, 28, words("page", self._pageNumber, count))
            self.restoreState()

    return ReportCanvas


def window_title(words: Words, report: dict[str, Any]) -> str:
    period = report.get("period") or "all"
    if period == "ytd":
        return words("window.ytd", str(report.get("end", ""))[:4])
    if period == "custom":
        return words("window.custom", words.day(report.get("period_start") or report.get("start")))
    return words(f"window.{period}" if f"window.{period}" in TEXT else "window.all")


def scope_line(words: Words, report: dict[str, Any]) -> str:
    parts = [words("dates", words.day(report.get("start")), words.day(report.get("end")))] if report.get("start") else []
    if report.get("prices_as_of"):
        parts.append(words("prices_of", words.day(report["prices_as_of"])))
    broker = report.get("broker_label")
    parts.append(words("broker_only", broker) if broker else words("all_brokers"))
    options = report.get("options") or {}
    if options.get("live_only"):
        parts.append(words("live_only"))
    if options.get("berkshire_lookthrough"):
        parts.append(words("berkshire_13f"))
    if options.get("proxy"):
        parts.append(words("proxy_on"))
    return " · ".join(parts)


def title_block(words: Words, kicker: str, title: str, subtitle: str) -> list[Flowable]:
    return [
        Paragraph(escape(kicker), STYLES["kicker"]),
        Paragraph(escape(title), STYLES["title"]),
        Paragraph(escape(subtitle), STYLES["subtitle"]),
        Spacer(1, 14),
    ]


def lede(words: Words, summary: dict[str, Any], is_all: bool) -> Paragraph:
    if summary.get("twr_pct") is None and summary.get("end_value") is None:
        return Paragraph(escape(words("lede.empty")), STYLES["lede"])
    gain = summary.get("gain") or 0.0
    gain_text = words("lede.gain" if gain >= 0 else "lede.loss", words.money(abs(gain)))
    flows = float(summary.get("net_flows") or 0)
    if is_all:
        first = words("lede.all" if flows >= 0 else "lede.all_out", words.money(summary.get("end_value")), words.money(abs(flows)), gain_text)
    else:
        first = words("lede.window_in" if flows >= 0 else "lede.window_out", words.money(summary.get("start_value")), words.money(summary.get("end_value")), words.money(abs(flows)), gain_text)
    sentences = [escape(first)]
    if summary.get("twr_pct") is not None:
        sentences.append(escape(words(
            "lede.twr",
            words.percent(summary["twr_pct"]),
            words.percent(summary.get("msci_pct")),
            words.percent(summary.get("inflation_pct"), sign=False),
        )))
        if summary.get("msci_pct") is not None:
            difference = float(summary["twr_pct"]) - float(summary["msci_pct"])
            sentences.append(escape(words("lede.better" if difference >= 0 else "lede.worse", words.number(abs(difference), 1))))
    return Paragraph(" ".join(sentences), STYLES["lede"])


def full_story(words: Words, report: dict[str, Any]) -> list[Flowable]:
    summary = report.get("summary") or {}
    story: list[Flowable] = title_block(
        words,
        f"{report.get('person_name') or ''} · {words('kind.' + report['kind'])}",
        window_title(words, report),
        scope_line(words, report),
    )
    story += [lede(words, summary, (report.get("period") or "all") == "all"), Spacer(1, 14)]
    story.append(kpi_strip([
        (words("kpi.value"), words.money(summary.get("end_value")), words("kpi.value_sub", words.day(report.get("end"))), None),
        (words("kpi.gain"), words.money(summary.get("gain"), sign=True), words("kpi.gain_in" if float(summary.get("net_flows") or 0) >= 0 else "kpi.gain_out", words.money(abs(float(summary.get("net_flows") or 0)))), summary.get("gain")),
        (words("kpi.return"), words.percent(summary.get("twr_pct")), words("kpi.return_sub", words.percent(summary.get("msci_pct"))), summary.get("twr_pct")),
        (words("kpi.income"), words.money(summary.get("income_net")), words("kpi.income_sub"), None),
    ]))

    values = report.get("value_series") or []
    if len(values) > 1:
        story += section(words("chart.value"), words("chart.value_note"), space=16)
        story.append(line_chart(words, [
            {"points": [(date.fromisoformat(row["date"]), row["value"]) for row in values], "color": ACCENT, "label": words("legend.value"), "width": 1.3, "fill": True},
            {"points": [(date.fromisoformat(row["date"]), row["contributions"]) for row in values], "color": GREY_LINE, "label": words("legend.contributions"), "width": 0.9, "dash": [2.5, 1.6]},
        ], 170, lambda value: words.number(value, 0)))
    returns = report.get("return_series") or []
    if len(returns) > 1:
        story += section(words("chart.returns"), words("chart.returns_note"), space=14)
        story.append(line_chart(words, [
            {"points": [(date.fromisoformat(row["date"]), row["portfolio"]) for row in returns], "color": ACCENT, "label": words("legend.portfolio"), "width": 1.3},
            {"points": [(date.fromisoformat(row["date"]), row.get("msci")) for row in returns], "color": OCHRE, "label": words("legend.msci"), "width": 1.0},
            {"points": [(date.fromisoformat(row["date"]), row.get("inflation")) for row in returns], "color": GREY_LINE, "label": words("legend.inflation"), "width": 0.9, "dash": [2.5, 1.6]},
        ], 130, lambda value: words.percent(value, 0, sign=False), zero_line=True))

    periods = report.get("period_returns") or []
    if periods:
        rows = []
        for row in periods:
            label = row["label"]
            name = words(f"returns.{label}") if f"returns.{label}" in TEXT else str(label)
            if row.get("partial_from"):
                name = words("returns.from", name, words.day(row["partial_from"]))
            vs = None if row.get("portfolio") is None or row.get("msci") is None else float(row["portfolio"]) - float(row["msci"])
            rows.append([
                asset_cell(name),
                (words.percent(row.get("portfolio")), tone(row.get("portfolio"))),
                words.percent(row.get("msci")),
                words.percent(row.get("inflation")),
                (words("points", words.number(vs, 1, sign=True)) if vs is not None else "-", tone(vs)),
            ])
        risk = report.get("risk")
        left = [*subheading(words("returns.title")), data_table(
            [words("returns.period"), words("legend.portfolio"), words("legend.msci"), words("legend.inflation"), words("returns.vs")],
            rows, [(WIDTH - 18) / 2 - 172, 44, 44, 42, 42], "LRRRR",
        )]
        right: list[Flowable] = []
        if risk:
            portfolio, msci = risk.get("portfolio") or {}, risk.get("msci") or {}
            drawdown = portfolio.get("drawdown") or {}
            risk_rows = [
                [words("risk.volatility"), words.percent(portfolio.get("volatility_pct"), sign=False), words.percent(msci.get("volatility_pct"), sign=False)],
                [asset_cell(words("risk.drawdown"), f"{words.day(drawdown.get('peak'))} - {words.day(drawdown.get('trough'))}" if drawdown.get("peak") else ""),
                 (words.percent(drawdown.get("pct")), "neg" if drawdown.get("pct") else ""), (words.percent((msci.get("drawdown") or {}).get("pct")), "")],
                [asset_cell(words("risk.best"), words.day(portfolio.get("best_day"))), words.percent(portfolio.get("best_pct"), 2), words.percent(msci.get("best_pct"), 2)],
                [asset_cell(words("risk.worst"), words.day(portfolio.get("worst_day"))), words.percent(portfolio.get("worst_pct"), 2), words.percent(msci.get("worst_pct"), 2)],
                [words("risk.sharpe"), words.number(portfolio.get("sharpe"), 2), words.number(msci.get("sharpe"), 2)],
            ]
            right = [
                *subheading(words("risk.title")),
                data_table(["", words("legend.portfolio"), words("legend.msci")], risk_rows, [(WIDTH - 18) / 2 - 116, 58, 58], "LRR"),
                Spacer(1, 4),
                Paragraph(escape(words("risk.note", risk.get("days") or 0)), STYLES["note"]),
            ]
        story += [Spacer(1, 6), KeepTogether(side_by_side(left, right))]

    allocation = report.get("allocation") or {}
    if allocation.get("brokers") or allocation.get("classes"):
        story += section(words("allocation.title"))
        column = (WIDTH - 18) / 2
        story.append(side_by_side(
            [*subheading(words("allocation.brokers")), bar_table(words, allocation.get("brokers") or [], column)],
            [*subheading(words("allocation.classes")), bar_table(words, allocation.get("classes") or [], column, OCHRE)],
        ))

    holdings = report.get("holdings") or []
    if holdings:
        story += section(words("holdings.title"), words("holdings.note"))
        rows = []
        for row in holdings:
            detail = " · ".join(part for part in (row.get("symbol"), ", ".join(row.get("brokers") or [])) if part)
            price = words.number(row.get("price"), 2) + (f" {row['price_currency']}" if row.get("price_currency") and row.get("price") is not None else "")
            rows.append([
                asset_cell(row["asset"], detail),
                words.quantity(row.get("quantity")),
                price if row.get("price") is not None else (words("no_quote"), "muted"),
                words.number(row.get("value"), 2),
                words.percent(row.get("weight"), 1, sign=False),
                words.number(row.get("cost"), 2),
                (words.number(row.get("gain"), 2, sign=True), tone(row.get("gain"))),
                (words.percent(row.get("gain_pct")), tone(row.get("gain_pct"))),
            ])
        totals = report.get("holdings_total") or {}
        story.append(data_table(
            [words("col.asset"), words("col.quantity"), words("col.price"), words("col.value"), words("col.weight"), words("col.cost"), words("col.gain"), words("col.gain_pct")],
            rows, [WIDTH - 340, 44, 62, 56, 36, 54, 52, 36], "LRRRRRRR",
            total=[words("col.total"), "", "", words.number(totals.get("value"), 2), words.percent(100, 0, sign=False), words.number(totals.get("cost"), 2),
                   (words.number(totals.get("gain"), 2, sign=True), tone(totals.get("gain"))), (words.percent(totals.get("gain_pct")), tone(totals.get("gain_pct")))],
        ))

    sales = report.get("sales")
    if sales is not None:
        story += section(words("sales.title"), words("sales.note"))
        if sales:
            rows = [[
                asset_cell(row["asset"], " · ".join(part for part in (row.get("symbol"), words("closed") if row.get("closed") else "") if part)),
                str(row.get("count") or ""),
                words.day(row.get("last_sale")),
                words.number(row.get("proceeds"), 2),
                words.number(row.get("cost"), 2),
                (words.number(row.get("result"), 2, sign=True), tone(row.get("result"))),
                (words.percent(row.get("result_pct")), tone(row.get("result_pct"))),
            ] for row in sales]
            total = report.get("sales_total") or {}
            story.append(data_table(
                [words("col.asset"), words("col.sales"), words("col.last_sale"), words("col.proceeds"), words("col.cost"), words("col.result"), "%"],
                rows, [WIDTH - 300, 36, 64, 58, 58, 52, 32], "LRRRRRR",
                total=[words("col.total"), str(total.get("count") or ""), "", words.number(total.get("proceeds"), 2), words.number(total.get("cost"), 2),
                       (words.number(total.get("result"), 2, sign=True), tone(total.get("result"))), ""],
            ))
        else:
            story.append(Paragraph(escape(words("sales.none")), STYLES["body"]))

    exposure = report.get("exposure") or {}
    if exposure.get("sectors") or exposure.get("regions"):
        story += section(words("exposure.title"), words("exposure.note", exposure.get("covered", 0), exposure.get("open", 0)))
        column = (WIDTH - 18) / 2
        story.append(side_by_side(
            [*subheading(words("exposure.sectors")), bar_table(words, exposure.get("sectors") or [], column)],
            [*subheading(words("exposure.regions")), bar_table(words, exposure.get("regions") or [], column, OCHRE)],
        ))
        underlying = exposure.get("underlying") or []
        if underlying:
            half = math.ceil(len(underlying) / 2)
            column_tables = []
            for chunk in (underlying[:half], underlying[half:]):
                column_tables.append([data_table(
                    [words("col.asset"), words("col.value"), words("col.weight")],
                    [[asset_cell(row["name"], row.get("ticker") or ""), words.number(row.get("value"), 0), words.percent(row.get("weight"), 2, sign=False)] for row in chunk],
                    [column - 92, 50, 42], "LRR",
                )])
            story += [*subheading(words("exposure.underlying")), side_by_side(column_tables[0], column_tables[1] if len(column_tables) > 1 else [])]

    income = report.get("income") or {}
    if income.get("dividends_by_year") or income.get("interest_by_broker"):
        story += section(words("income.title"))
        left = []
        if income.get("dividends_by_year"):
            total = income.get("dividends_total") or {}
            left = [*subheading(words("income.dividends")), data_table(
                [words("col.year"), words("col.payments"), words("col.gross"), words("col.withheld"), words("col.net")],
                [[str(row["year"]), str(row["count"]), words.number(row["gross"], 2), words.number(row["withheld"], 2), words.number(row["net"], 2)] for row in income["dividends_by_year"]],
                [40, 46, 52, 52, (WIDTH - 18) / 2 - 190], "LRRRR",
                total=[words("col.total"), str(total.get("count", "")), words.number(total.get("gross"), 2), words.number(total.get("withheld"), 2), words.number(total.get("net"), 2)],
            )]
        right = []
        if income.get("top_payers"):
            right += [*subheading(words("income.payers")), bar_table(words, income["top_payers"], (WIDTH - 18) / 2, POSITIVE)]
        if income.get("interest_by_broker"):
            left += [*subheading(words("income.interest")), data_table(
                [words("col.broker"), words("col.payments"), words("col.gross"), words("col.withheld"), words("col.net")],
                [[row["broker"], str(row["count"]), words.number(row["gross"], 2), words.number(row["withheld"], 2), words.number(row["net"], 2)] for row in income["interest_by_broker"]],
                [70, 40, 46, 48, (WIDTH - 18) / 2 - 204], "LRRRR",
            )]
        story.append(side_by_side(left, right))

    flows = report.get("flows") or {}
    if flows.get("by_year"):
        story += section(words("flows.title"), words("flows.note"))
        column = (WIDTH - 18) / 2
        total = flows.get("total") or {}
        story.append(side_by_side(
            [data_table(
                [words("col.year"), words("col.bought"), words("col.sold"), words("col.net_flow")],
                [[str(row["year"]), words.number(row["bought"], 2), words.number(row["sold"], 2), words.number(row["net"], 2, sign=True)] for row in flows["by_year"]],
                [40, 56, 56, column - 152], "LRRR",
                total=[words("col.total"), words.number(total.get("bought"), 2), words.number(total.get("sold"), 2), words.number(total.get("net"), 2, sign=True)],
            )],
            [data_table(
                [words("col.broker"), words("col.bought"), words("col.sold"), words("col.net_flow")],
                [[row["broker"], words.number(row["bought"], 2), words.number(row["sold"], 2), words.number(row["net"], 2, sign=True)] for row in flows.get("by_broker") or []],
                [column - 160, 54, 54, 52], "LRRR",
            )],
        ))

    costs = report.get("costs") or []
    if costs:
        story += section(words("costs.title"), words("costs.note"))
        total = report.get("costs_total") or {}
        story.append(data_table(
            [words("col.year"), words("col.costs"), words("col.taxes"), words("col.dividend_tax"), words("col.estimated"), words("col.total_eur")],
            [[str(row["year"]), words.number(row["costs"], 2), words.number(row["taxes"], 2), words.number(row["dividend_tax"], 2), words.number(row["estimated"], 2), words.number(row["total"], 2)] for row in costs],
            [WIDTH - 340, 68, 68, 68, 68, 68], "LRRRRR",
            total=[words("col.total"), words.number(total.get("costs"), 2), words.number(total.get("taxes"), 2), words.number(total.get("dividend_tax"), 2), words.number(total.get("estimated"), 2), words.number(total.get("total"), 2)],
        ))

    household = report.get("household")
    if household:
        story += household_story(words, household)

    story += section(words("notes.title"))
    notes = [words("note.twr"), words("note.prices", words.day(report.get("prices_as_of") or report.get("end"))), words("note.realised"), words("note.benchmarks"), words("note.xlsx")]
    story += note_list(notes)
    return story


def household_story(words: Words, household: dict[str, Any]) -> list[Flowable]:
    story: list[Flowable] = [CondPageBreak(420), *section(words("household.title"), words("household.note"))]
    totals = household.get("totals") or {}
    story.append(kpi_strip([
        (words("household.income"), words.money(totals.get("income")), "", None),
        (words("household.spend"), words.money(totals.get("spend")), "", None),
        (words("household.net"), words.money(totals.get("net"), sign=True), "", totals.get("net")),
        (words("household.credits"), words.money(totals.get("credits")), "", None),
    ]))
    column = (WIDTH - 18) / 2

    def rows_of(items: Sequence[dict[str, Any]], key: str, name: Callable[[Any], str]) -> list[list[Cell]]:
        return [[name(row[key]), words.number(row["income"], 0), words.number(row["spend"], 0), (words.number(row["net"], 0, sign=True), tone(row["net"]))] for row in items]

    header = [words("col.income"), words("col.spend"), words("col.balance")]
    left: list[Flowable] = []
    if household.get("by_year"):
        left += [*subheading(words("household.by_year")), data_table([words("col.year"), *header], rows_of(household["by_year"], "year", str), [column - 150, 50, 50, 50], "LRRR")]
    if household.get("by_month"):
        left += [*subheading(words("household.by_month")), data_table([words("col.month"), *header], rows_of(household["by_month"], "month", words.month), [column - 150, 50, 50, 50], "LRRR")]
    right: list[Flowable] = []
    if household.get("categories"):
        right = [*subheading(words("household.categories")), bar_table(words, household["categories"], column, NEGATIVE)]
    story.append(side_by_side(left, right))
    groups = household.get("groups") or []
    if groups:
        story += [*subheading(words("household.groups")), data_table(
            [words("col.group"), words("col.period"), words("col.spend"), words("col.money_in"), words("col.balance")],
            [[asset_cell(row["name"]),
              f"{words.day(row['start'])} - {words.day(row['end'])}" if row.get("start") and row.get("end") else "",
              words.number(row["spend"], 0), words.number(row["money_in"], 0),
              (words.number(row["net"], 0, sign=True), tone(row["net"]))] for row in groups],
            [WIDTH - 330, 150, 60, 60, 60], "LLRRR",
        )]
    coverage = household.get("coverage") or []
    if coverage:
        accounts = ", ".join(f"{row['source']} {words.day(row['first'])} - {words.day(row['last'])}" for row in coverage)
        story += [Spacer(1, 6), Paragraph(escape(words("household.coverage", accounts)), STYLES["note"])]
    return story


def type_label(words: Words, kind: str) -> str:
    return words(f"type.{kind}") if f"type.{kind}" in TEXT else kind


def tax_span(report: dict[str, Any]) -> str:
    years = report.get("tax_years") or []
    return f"{years[-1]['year']}-{years[0]['year']}" if len(years) > 1 else (str(years[0]["year"]) if years else "")


def tax_story(words: Words, report: dict[str, Any]) -> list[Flowable]:
    years = report.get("tax_years") or []
    span = tax_span(report)
    story: list[Flowable] = title_block(
        words,
        f"{report.get('person_name') or ''} · {words('kind.tax')}",
        words("tax.title", span),
        scope_line(words, {**report, "start": None, "prices_as_of": None, "options": {"live_only": (report.get("options") or {}).get("live_only")}}),
    )
    story.append(Paragraph(escape(words("note.tax_check")), STYLES["body"]))
    for index, year in enumerate(years):
        if index:
            story.append(PageBreak())
        else:
            story.append(Spacer(1, 16))
        heading = words("tax.year_partial", year["year"], words.day(year["as_of"])[:-5]) if year.get("partial") else words("tax.year", year["year"])
        story += [Paragraph(escape(heading), STYLES["year"]), Spacer(1, 8)]
        story += tax_year_story(words, year)
    story += section(words("notes.title"))
    story += note_list([words(key) for key in ("note.tax_cost", "note.tax_fx", "note.tax_holdings")])
    return story


def tax_year_story(words: Words, year: dict[str, Any]) -> list[Flowable]:
    summary = year.get("summary") or {}
    summary_rows: list[list[Cell]] = [
        [words("tax.gains"), (words.number(summary.get("gains"), 2), tone(summary.get("gains")))],
        [words("tax.losses"), (words.number(summary.get("losses"), 2), tone(summary.get("losses")))],
        [words("tax.net"), (words.number(summary.get("net"), 2, sign=True), tone(summary.get("net")))],
        [words("tax.dividends_gross"), words.number(summary.get("dividends_gross"), 2)],
        [words("tax.dividends_withheld"), words.number(summary.get("dividends_withheld"), 2)],
        [words("tax.interest_gross"), words.number(summary.get("interest_gross"), 2)],
        [words("tax.interest_withheld"), words.number(summary.get("interest_withheld"), 2)],
        [words("tax.costs"), words.number(summary.get("costs"), 2)],
        [words("tax.taxes"), words.number(summary.get("taxes"), 2)],
        [words("tax.estimated"), words.number(summary.get("estimated"), 2)],
    ]
    column = (WIDTH - 18) / 2
    left = [*subheading(words("tax.summary")), data_table(["", "€"], summary_rows, [column - 70, 70], "LR")]
    right: list[Flowable] = []
    if year.get("realised_by"):
        right = [*subheading(words("tax.by_broker")), data_table(
            [words("col.broker"), words("col.type"), words("col.gains"), words("col.losses"), words("col.net")],
            [[asset_cell(row["broker"]), type_label(words, row["type"]), words.number(row["gains"], 2), (words.number(row["losses"], 2), tone(row["losses"])),
              (words.number(row["net"], 2, sign=True), tone(row["net"]))] for row in year["realised_by"]],
            [column - 190, 42, 50, 50, 48], "LLRRR",
        )]
    story: list[Flowable] = [side_by_side(left, right)]

    sales = year.get("sales") or []
    story += section(words("tax.sales"), space=14)
    if sales:
        total = year.get("sales_total") or {}
        story.append(data_table(
            [words("col.date"), words("col.broker"), words("col.asset"), words("col.quantity"), words("col.proceeds"), words("col.cost"), words("col.result")],
            [[words.day(row["date"]), asset_cell(row["broker"]), asset_cell(row["asset"], " · ".join(part for part in (row.get("isin"), type_label(words, row.get("type") or "")) if part)),
              words.quantity(row["quantity"]), words.number(row["proceeds"], 2), words.number(row["cost"], 2),
              (words.number(row["result"], 2, sign=True), tone(row["result"]))] for row in sales],
            [54, 66, WIDTH - 356, 46, 58, 58, 52], "LLLRRRR",
            total=[words("col.total"), "", "", "", words.number(total.get("proceeds"), 2), words.number(total.get("cost"), 2),
                   (words.number(total.get("result"), 2, sign=True), tone(total.get("result")))],
        ))
    else:
        story.append(Paragraph(escape(words("tax.nothing")), STYLES["body"]))

    dividends = year.get("dividends") or []
    story += section(words("tax.dividends"), space=14)
    if dividends:
        total = year.get("dividends_total") or {}
        story.append(data_table(
            [words("col.date"), words("col.broker"), words("col.asset"), words("col.gross"), words("col.withheld"), words("col.net")],
            [[words.day(row["date"]), asset_cell(row["broker"]), asset_cell(row["asset"], row.get("isin") or ""), words.number(row["gross"], 2),
              words.number(row["withheld"], 2), words.number(row["net"], 2)] for row in dividends],
            [54, 66, WIDTH - 316, 64, 66, 66], "LLLRRR",
            total=[words("col.total"), "", "", words.number(total.get("gross"), 2), words.number(total.get("withheld"), 2), words.number(total.get("net"), 2)],
        ))
    else:
        story.append(Paragraph(escape(words("tax.nothing")), STYLES["body"]))

    interest = year.get("interest") or []
    if interest:
        story += section(words("tax.interest"), space=14)
        story.append(data_table(
            [words("col.broker"), words("col.payments"), words("col.gross"), words("col.withheld"), words("col.net")],
            [[row["broker"], str(row["count"]), words.number(row["gross"], 2), words.number(row["withheld"], 2), words.number(row["net"], 2)] for row in interest],
            [WIDTH - 260, 50, 70, 70, 70], "LRRRR",
        ))

    costs = year.get("costs") or []
    if costs:
        story += section(words("tax.costs_table"), space=14)
        story.append(data_table(
            [words("col.broker"), words("col.type"), words("col.count"), words("col.amount")],
            [[row["broker"], words(f"friction.{row['type']}") + (" *" if row.get("estimated") else ""), str(row["count"]), words.number(row["amount"], 2)] for row in costs],
            [WIDTH - 270, 150, 50, 70], "LLRR",
        ))
        if any(row.get("estimated") for row in costs):
            story += [Spacer(1, 3), Paragraph(escape(words("tax.estimated_mark")), STYLES["note"])]

    holdings = year.get("holdings") or []
    if holdings:
        story += section(words("tax.holdings"), words("tax.holdings_note", words.day(year["as_of"])), space=14)
        story.append(data_table(
            [words("col.broker"), words("col.asset"), words("col.qty_start"), words("col.value_start"), words("col.qty_end"), words("col.value_end"), words("col.days")],
            [[asset_cell(row["broker"]), asset_cell(row["asset"], row.get("isin") or ""), words.quantity(row["start_quantity"]),
              words.number(row["start_value"], 2) if row.get("start_value") is not None else (words("no_quote"), "muted"),
              words.quantity(row["end_quantity"]),
              words.number(row["end_value"], 2) if row.get("end_value") is not None else (words("no_quote"), "muted"),
              str(row["days"])] for row in holdings],
            [66, WIDTH - 332, 50, 62, 50, 62, 42], "LLRRRRR",
        ))
    return story


def use_fonts(embed: bool) -> None:
    """Point the layout at the embedded families, or at the built-in ones (tests read their text)."""

    global SERIF, SERIF_BOLD, SANS, SANS_BOLD, STYLES
    fonts = embedded_fonts() if embed else dict(BUILT_IN)
    (SERIF, SERIF_BOLD), (SANS, SANS_BOLD) = fonts["serif"], fonts["sans"]
    STYLES = build_styles()


def render(report: dict[str, Any], language: str = "en", compress: bool = True, embed_fonts: bool = True) -> io.BytesIO:
    """The report as PDF bytes; ``report`` is what app.build_portfolio_report returns.

    ``compress`` and ``embed_fonts`` off leave the text readable in the file, for tests.
    """

    use_fonts(embed_fonts)
    words = Words(language)
    kind = report.get("kind") if report.get("kind") in KINDS else "full"
    report = {**report, "kind": kind}
    output = io.BytesIO()
    title = words(f"kind.{kind}")
    document = SimpleDocTemplate(
        output,
        pagesize=A4,
        leftMargin=MARGIN_X,
        rightMargin=MARGIN_X,
        topMargin=MARGIN_TOP,
        bottomMargin=MARGIN_BOTTOM,
        title=f"{title} - {report.get('person_name') or ''}",
        author="Portfolio Dashboard",
        pageCompression=1 if compress else 0,
    )
    story = tax_story(words, report) if kind == "tax" else full_story(words, report)
    footer = {"full": "footer_full", "share": "footer_share", "tax": "footer_tax"}[str(kind)]
    generated = words("generated", words.day(report.get("generated_at") or date.today().isoformat()))  # noqa: DTZ011 - local date
    document.build(story, canvasmaker=canvas_class(
        f"{report.get('person_name') or ''} · {title}" if kind != "tax" else str(report.get("person_name") or ""),
        window_title(words, report) if kind != "tax" else words("tax.title", tax_span(report)),
        f"{generated} · {words(footer)}",
        words,
    ))
    output.seek(0)
    return output
