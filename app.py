from __future__ import annotations

import csv
import email.utils
import gzip
import hashlib
import html
import io
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
import warnings
import xml.etree.ElementTree as ET
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, render_template, request, send_file
from openpyxl import Workbook, load_workbook
from werkzeug.utils import secure_filename

from src.portfolio_dashboard import APP_VERSION, display_version
from src.portfolio_dashboard import pdf_report, self_update
from src.portfolio_dashboard.updates import github_release_status
from src.portfolio_dashboard.domain.issues import (
    MISSING_FX_RATE,
    SKIPPED_ROW,
    collect_import_issues,
    report_import_issue,
)
from src.portfolio_dashboard.ibkr_monitor import create_ibkr_blueprint
from src.portfolio_dashboard.web_delivery import SlimResponseCache, distribution_details, install_asset_delivery
from src.portfolio_dashboard.web_security import install_web_security, restrict_pdf_resource_access
from src.portfolio_dashboard.cache import HistoryStore
from src.portfolio_dashboard.config import PortfolioProfile, get_settings
from src.portfolio_dashboard.domain import (
    ZERO,
    Dividend,
    ExpenseRule,
    FrictionEvent,
    Trade,
    decimal_to_float,
    money,
    parse_decimal,
)
from src.portfolio_dashboard.imports import (
    SOURCE_EXTENSIONS,
    SOURCE_LABELS,
    detect_statement_source,
    fineco_statement_kind,
    import_destination,
    read_fineco_bank_movements,
    source_format_label,
)
from src.portfolio_dashboard.ingest import BrokerAdapter, FunctionBrokerAdapter
from src.portfolio_dashboard.imports.fineco import read_fineco_security_rows
from src.portfolio_dashboard.imports.ibkr_csv import read_activity_statement as read_ibkr_activity_statement
from src.portfolio_dashboard.imports.intesa_pdf import IntesaStatement, parse_intesa_statement_text, statement_row_fields
from src.portfolio_dashboard.imports.intesa_pdf import INVESTMENT_OPERATION, detail_beneficiary, statement_row_beneficiary
from src.portfolio_dashboard.imports.revolut import JOINT, JOINT_TRANSFER, INTERNAL_TRANSFER, read_revolut_rows, statement_period
from src.portfolio_dashboard.movements import MovementStore
from src.portfolio_dashboard.movements.ledger_csv import (
    BALANCE_COLUMNS,
    CASH_COLUMNS,
    parse_ledger_amount,
    parse_ledger_date,
    read_ledger_csv,
)
from src.portfolio_dashboard.movements.personal import PersonalLedger
from src.portfolio_dashboard import venues as listing_venues
from src.portfolio_dashboard.movements.reconcile import AccountMovement, BalanceCheckpoint, account_key, reconcile_balances

class _LazyModule:
    """Import a heavy optional module on first use instead of at startup.

    yfinance (with pandas) is about half of the import time and tens of MB of
    memory, but is only needed for ISIN searches and watchlist quotes.
    """

    def __init__(self, name: str) -> None:
        self._name = name
        self._module: Any = None

    def __getattr__(self, attribute: str) -> Any:
        if self._module is None:
            import importlib

            self._module = importlib.import_module(self._name)
        return getattr(self._module, attribute)


yf: Any = _LazyModule("yfinance")


SETTINGS = get_settings()
DISPLAY_VERSION = display_version(APP_VERSION, SETTINGS.edition_suffix)
DEFAULT_PROXY_MODE = SETTINGS.default_proxy_mode
APP_DIR = SETTINGS.project_dir
ROOT_DIR = SETTINGS.source_dir
PRIMARY_PORTFOLIO_ID = SETTINGS.primary_portfolio_id.lower()
PRIMARY_PORTFOLIO_NAME = SETTINGS.primary_portfolio_name
DEFAULT_CUSTOM_PERIOD_START = SETTINGS.default_custom_period_start
TRADES_CSV = ROOT_DIR / SETTINGS.manual_trades_file
PERSONAL_TRADE_COLUMNS = (
    "date",
    "action",
    "asset",
    "isin",
    "broker",
    "currency",
    "quantity",
    "price",
    "fees",
    "tax",
    "total",
)
TRADE_REPUBLIC_PATTERN = SETTINGS.trade_republic_pattern
FINECO_PATTERN = SETTINGS.fineco_pattern
IB_PATTERN = SETTINGS.interactive_brokers_pattern
ETORO_PATTERN = SETTINGS.etoro_pattern
REVOLUT_PATTERN = SETTINGS.revolut_pattern
REVOLUT_DOWNLOADS_PATTERN = SETTINGS.revolut_downloads_pattern
INTESA_OPERATIONS_PATTERN = SETTINGS.intesa_pattern
INTESA_DOWNLOADS_PATTERN = SETTINGS.intesa_downloads_pattern
FAMILY_PORTFOLIOS = SETTINGS.family_portfolios
MAPPINGS_CSV = SETTINGS.data_path("asset_mappings.csv")
EXPOSURES_CSV = SETTINGS.data_path("asset_exposures.csv")
ETF_DOCUMENTS_JSON = APP_DIR / "data" / "etf_documents.json"
BUNDLED_FUND_HOLDINGS_JSON = APP_DIR / "resources" / "official_fund_holdings.json"
BERKSHIRE_HOLDINGS_CSV = APP_DIR / "resources" / "berkshire_holdings.csv"
BERKSHIRE_ISIN = "US0846707026"
PROXY_EXPOSURES_CSV = APP_DIR / "data" / "proxy_exposures.csv"
CRYPTO_WALLETS_CSV = SETTINGS.data_path("crypto_wallets.csv")
CRYPTO_WALLET_POSITIONS_CSV = SETTINGS.data_path("crypto_wallet_positions.csv")
CRYPTO_WALLET_TRANSACTIONS_CSV = SETTINGS.data_path("crypto_wallet_transactions.csv")
EXPENSE_RULES_CSV = SETTINGS.data_path("expense_category_rules.csv")
MOVEMENT_DATABASE = SETTINGS.data_path(SETTINGS.movement_database_file)
PROXY_ISSUERS = {
    "IE00BK5BQT80": "Vanguard",
    "LU1681045370": "Amundi",
    "IE00BKM4GZ66": "iShares",
    "NL0011683594": "VanEck",
    "IE00B2NLMV86": "Mediolanum",
    "IE00BYZ2Y955": "Mediolanum",
    "IT0001019329": "Mediolanum",
    "IT0001280541": "Eurizon",
    "IT0005285157": "Eurizon",
    "IT0005104424": "Eurizon",
    "LU0497415702": "Eurizon",
    "IT0004896715": "Anima",
    "LU2146152231": "JPMorgan",
    "LU0129441100": "JPMorgan",
    "LU0109394709": "Franklin Templeton",
    "LU0195953079": "Franklin Templeton",
    "LU0755218046": "Fidelity",
    "LU0106239527": "Schroders",
}
PROXY_SOURCE_URLS = {
    "IE00BK5BQT80": "https://companiesmarketcap.com/vanguard-ftse-all-world-ucits-etf-usd-accumulation/holdings/",
    "LU1681045370": "https://www.ishares.com/uk/individual/en/products/264659/fund/1506575576011.ajax?fileType=csv&fileName=EIMI_holdings&dataType=fund",
    "IE00BKM4GZ66": "https://www.ishares.com/uk/individual/en/products/264659/fund/1506575576011.ajax?fileType=csv&fileName=EIMI_holdings&dataType=fund",
    "NL0011683594": "https://companiesmarketcap.com/vaneck-morningstar-developed-markets-dividend-leaders-ucits-etf/holdings/",
    "IE00B2NLMV86": "https://www.ishares.com/uk/individual/en/products/251882/ishares-msci-world-ucits-etf-acc-fund",
    "IE00BYZ2Y955": "https://companiesmarketcap.com/vaneck-morningstar-developed-markets-dividend-leaders-ucits-etf/holdings/",
    "LU0755218046": "https://www.ishares.com/uk/individual/en/products/251900/ishares-core-sp-500-ucits-etf-acc-fund",
}
PROXY_MESSAGES = {
    "IE00BK5BQT80": "Non-official 1,500-row constituent proxy normalized to 100%; switch to Official only to hide it.",
    "LU1681045370": "Official iShares MSCI EM IMI holdings used as an economic proxy and normalized to 100%; switch to Official only to hide it.",
    "IE00BKM4GZ66": "Official iShares MSCI EM IMI holdings normalized to 100%; switch to Official only to hide it.",
    "NL0011683594": "Non-official 101-row constituent proxy; switch to Official only to hide it.",
    "IE00B2NLMV86": "Official iShares MSCI World holdings used as a global equity fund proxy and normalized to 100%; switch to Official only to hide it.",
    "IE00BYZ2Y955": "Non-official VanEck Developed Markets Dividend Leaders holdings used as a value equity proxy and normalized to 100%; switch to Official only to hide it.",
    "IT0001019329": "Mock PIR-compliant proxy (70% top Italian equities, 30% cash/gov bonds) normalized to 100%; switch to Official only to hide it.",
    "IT0001280541": "Mock Euro High Yield Corporate Bond proxy (80% corporate bonds, 20% short-term gov bonds) normalized to 100%; switch to Official only to hide it.",
    "IT0005285157": "Mock Defensive Profilo Flessibile proxy (10% MSCI World, 60% Eurozone gov bonds, 30% cash) normalized to 100%; switch to Official only to hide it.",
    "IT0005104424": "Mock Short-term Gov Bond proxy (70% Eurozone short-term gov bonds, 30% cash) normalized to 100%; switch to Official only to hide it.",
    "LU0497415702": "Mock Flexible Equity Strategy proxy (55% MSCI World, 30% Eurozone bonds, 15% cash) normalized to 100%; switch to Official only to hide it.",
    "IT0004896715": "Mock Balanced proxy (60% MSCI World, 40% Euro cash/bonds) normalized to 100%; switch to Official only to hide it.",
    "LU2146152231": "Mock MSCI Europe Index proxy using top 9 European equity giants normalized to 100%; switch to Official only to hide it.",
    "LU0129441100": "Mock MSCI Europe Index proxy using top 9 European equity giants normalized to 100%; switch to Official only to hide it.",
    "LU0109394709": "Mock Biotechnology Index proxy using top 5 biotech leaders normalized to 100%; switch to Official only to hide it.",
    "LU0195953079": "Mock Global Bond Index proxy (40% US, 40% Eurozone, 20% Japan) normalized to 100%; switch to Official only to hide it.",
    "LU0755218046": "Official iShares S&P 500 holdings used as an economic proxy and normalized to 100%; switch to Official only to hide it.",
    "LU0106239527": "Mock Italian Equity Index proxy using top 6 Italian leaders normalized to 100%; switch to Official only to hide it.",
}
FULL_OFFICIAL_COMPOSITION_STATUSES = {"ok", "cached", "cash_equivalent", "official_sec_13f"}
SYMBOL_CACHE = SETTINGS.cache_path("price-symbols.json")
VENUE_CACHE = SETTINGS.cache_path("listing-venues.json")
PRICE_CACHE = SETTINGS.cache_path("prices.json")
HISTORY_CACHE = SETTINGS.cache_path("history.json")
HISTORY_CACHE_DIR = SETTINGS.cache_dir / "history"
NEWS_CACHE = SETTINGS.cache_path("news.json")
# One entry is kept per portfolio/filter combination; stale ones are dropped on save.
NEWS_CACHE_KEEP_SECONDS = 7 * 24 * 3600
DASHBOARD_CACHE_DIR = SETTINGS.cache_dir / "dashboard-payloads"
DASHBOARD_CACHE_FORMAT_VERSION = 13
# ledger-6: Intesa own-account transfers are kept (as transfers and top-ups) instead of
# dropped, so the account's movements add up to its statement balances and top-ups
# elsewhere can be matched to the transfer that funded them.
# ledger-7: consolidated Revolut rows carry their sub-account (pocket, vault, deposit,
# Pro, joint account) and its running balance, foreign-currency tables are read in
# their own currency, the joint account goes to the profile with the
# "revolut_joint_account" feature, and Intesa fund redemptions and subscriptions are
# investment flows instead of refunds.
# ledger-8: Revolut money in is classified by its payer (income from organisations,
# money received from people and payment processors, top-ups from the user's own
# accounts), merchant refunds lower spending, cashback and rewards are credits, and
# transfers between the holder and the joint account are "Family account" spending.
IMPORT_PARSER_VERSION = "ledger-8"
_DASHBOARD_CACHE_LOCK = threading.Lock()
_DASHBOARD_BUILD_LOCKS: dict[Path, threading.Lock] = {}
_DASHBOARD_REFRESH_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dashboard-refresh")
_DASHBOARD_MEMORY_CACHE: dict[Path, tuple[str, dict[str, Any], bytes]] = {}
_DASHBOARD_GZIP_CACHE: dict[tuple, bytes] = {}
_PRICE_REFRESH_JOBS_LOCK = threading.Lock()
_PRICE_REFRESH_JOBS: dict[Path, dict[str, Any]] = {}
_UPDATE_STATUS_LOCK = threading.Lock()
_UPDATE_STATUS_CACHE: dict[str, Any] = {"fetched_at": 0, "release": None}
_UPDATE_TOKEN = secrets.token_urlsafe(32)
UPDATE_STATE_DIR = SETTINGS.data_path("update")
PRICE_TTL_SECONDS = 15 * 60
HISTORY_TTL_SECONDS = 12 * 60 * 60
CRYPTO_QUOTE_MAX_AGE_DAYS = 3
NEWS_TTL_SECONDS = 60 * 60

FINECO_DIVIDEND_NET_RATE = Decimal(1) - SETTINGS.fineco_withholding_tax_rate
BBVA_INTEREST_NET_RATE = Decimal(1) - SETTINGS.bbva_interest_tax_rate
_CACHE_WRITE_LOCK = threading.RLock()

app = Flask(__name__)
app.register_blueprint(create_ibkr_blueprint(SETTINGS.data_dir))
app.config["MAX_CONTENT_LENGTH"] = SETTINGS.import_max_bytes
app.jinja_env.keep_trailing_newline = True
install_web_security(app)
install_asset_delivery(app)
restrict_pdf_resource_access()
_SLIM_RESPONSES = SlimResponseCache()


@app.after_request
def compact_api_response(response):
    if request.path.startswith("/api/") and response.mimetype == "application/json":
        response.headers["Cache-Control"] = "no-store"
        if "Content-Encoding" not in response.headers and request.accept_encodings["gzip"] > 0:
            encoded = response.get_data()
            if len(encoded) > 4096:
                response.set_data(gzip.compress(encoded, compresslevel=1))
                response.headers["Content-Encoding"] = "gzip"
                response.vary.add("Accept-Encoding")
    return response


def update_release_status() -> dict[str, Any]:
    with _UPDATE_STATUS_LOCK:
        if _UPDATE_STATUS_CACHE["release"] is None or time.time() - _UPDATE_STATUS_CACHE["fetched_at"] > 600:
            _UPDATE_STATUS_CACHE["release"] = github_release_status(APP_VERSION)
            _UPDATE_STATUS_CACHE["fetched_at"] = time.time()
        return dict(_UPDATE_STATUS_CACHE["release"])


def host_updater_configured() -> bool:
    return SETTINGS.auto_update_enabled and (UPDATE_STATE_DIR / "deployed-head").exists()


_SELF_UPDATE_AVAILABILITY: dict[str, Any] = {"value": None, "checked_at": 0.0}


def desktop_update_availability() -> tuple[bool, str]:
    """Whether a desktop clone can install releases itself; rechecked every five minutes."""

    with _UPDATE_STATUS_LOCK:
        if _SELF_UPDATE_AVAILABILITY["value"] is None or time.time() - _SELF_UPDATE_AVAILABILITY["checked_at"] > 300:
            _SELF_UPDATE_AVAILABILITY["value"] = self_update.availability(SETTINGS.project_dir)
            _SELF_UPDATE_AVAILABILITY["checked_at"] = time.time()
        return _SELF_UPDATE_AVAILABILITY["value"]


def exit_for_update() -> None:
    """Leave once the response is sent; the update helper restarts the dashboard."""

    threading.Timer(1.5, os._exit, args=(0,)).start()


def update_job_status() -> dict[str, Any]:
    path = UPDATE_STATE_DIR / "status.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {"state": "idle"}
    except (OSError, ValueError):
        return {"state": "idle"}


def write_update_job_status(value: dict[str, Any]) -> None:
    UPDATE_STATE_DIR.mkdir(parents=True, exist_ok=True)
    temporary = UPDATE_STATE_DIR / "status.tmp"
    temporary.write_text(json.dumps(value), encoding="utf-8")
    os.replace(temporary, UPDATE_STATE_DIR / "status.json")


@app.errorhandler(413)
def upload_too_large(_error):
    return jsonify({"error": f"Statement files must be smaller than {SETTINGS.import_max_bytes // (1024 * 1024)} MB"}), 413


def parse_trade_date(day_value: str, year_value: str) -> date:
    raw = day_value.strip()
    for fmt in ("%d/%m/%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            pass

    parts = raw.split("/")
    if len(parts) == 2 and year_value.strip():
        day, month = parts
        return date(int(year_value.strip()), int(month), int(day))

    raise ValueError(f"Unsupported trade date: {day_value!r}")


def load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_json(path: Path, payload: Any) -> None:
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with _CACHE_WRITE_LOCK:
        # Shared caches are mutated by request threads; a shallow copy is taken
        # atomically, so serializing it cannot fail halfway with "dict changed size".
        snapshot = dict(payload) if isinstance(payload, dict) else list(payload) if isinstance(payload, list) else payload
        encoded = json.dumps(snapshot, indent=2, sort_keys=True)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path.write_text(encoded, encoding="utf-8")
            tmp_path.replace(path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass


def dashboard_source_signature() -> str:
    """Fingerprint local inputs that make a cached dashboard payload obsolete."""

    inputs = (
        SETTINGS.project_dir / "config.toml",
        MAPPINGS_CSV,
        EXPOSURES_CSV,
        CRYPTO_WALLET_POSITIONS_CSV,
        CRYPTO_WALLET_TRANSACTIONS_CSV,
        ETF_DOCUMENTS_JSON,
        BUNDLED_FUND_HOLDINGS_JSON,
        BERKSHIRE_HOLDINGS_CSV,
        PROXY_EXPOSURES_CSV,
        EXPENSE_RULES_CSV,
    )
    file_state = []
    for path in inputs:
        try:
            stat = path.stat()
            file_state.append((str(path), stat.st_mtime_ns, stat.st_size))
        except OSError:
            file_state.append((str(path), None, None))
    encoded = json.dumps(
        {
            "format": DASHBOARD_CACHE_FORMAT_VERSION,
            "ledger": get_movement_store().revision(),
            "files": file_state,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def dashboard_cache_path(
    person: str,
    berkshire_mode: str,
    proxy_mode: str,
    broker: str,
    live_only: str,
) -> Path:
    encoded = json.dumps(
        [person, berkshire_mode, proxy_mode, broker, live_only],
        separators=(",", ":"),
    ).encode("utf-8")
    return DASHBOARD_CACHE_DIR / f"{hashlib.sha256(encoded).hexdigest()}.json"


def read_dashboard_cache(path: Path, signature: str, allow_expired: bool = False) -> dict[str, Any] | None:
    memory = _DASHBOARD_MEMORY_CACHE.get(path)
    if memory is not None and (allow_expired or memory[0] == signature) and (allow_expired or dashboard_snapshot_is_fresh(memory[1])):
        return memory[1]
    cached = load_json(path)
    if (not allow_expired and cached.get("signature") != signature) or not isinstance(cached.get("payload"), dict):
        return None
    payload = cached["payload"]
    if not allow_expired and not dashboard_snapshot_is_fresh(payload):
        return None
    remember_dashboard_payload(path, str(cached.get("signature") or ""), payload)
    return payload


def dashboard_snapshot_is_fresh(payload: dict[str, Any]) -> bool:
    """Expire generated snapshots so callers eventually receive fresh quotes."""

    try:
        generated_at = datetime.fromisoformat(str(payload["generated_at"]))
    except (KeyError, TypeError, ValueError):
        # Keep compatibility with older/test snapshots that have no parseable timestamp.
        return True
    now = datetime.now(generated_at.tzinfo) if generated_at.tzinfo else datetime.now()
    return (now - generated_at).total_seconds() < PRICE_TTL_SECONDS


def price_refresh_running(path: Path) -> bool:
    with _PRICE_REFRESH_JOBS_LOCK:
        return _PRICE_REFRESH_JOBS.get(path, {}).get("status") == "running"


def write_dashboard_cache(path: Path, signature: str, payload: dict[str, Any]) -> None:
    remember_dashboard_payload(path, signature, payload)
    save_json(path, {"signature": signature, "payload": payload})


def remember_dashboard_payload(path: Path, signature: str, payload: dict[str, Any]) -> None:
    # Responses are trimmed before encoding (web_delivery), so the full snapshot is
    # no longer pre-encoded here.
    if len(_DASHBOARD_MEMORY_CACHE) >= 4 and path not in _DASHBOARD_MEMORY_CACHE:
        _DASHBOARD_MEMORY_CACHE.clear()
    _DASHBOARD_MEMORY_CACHE[path] = (signature, payload, b"")


def cash_coverage_disclosure(payload: dict[str, Any], person: str) -> dict[str, Any]:
    """A reconstructed positive balance is not a reconciled bank statement."""
    cash = payload.get("cash_portfolio")
    if not cash:
        return payload
    coverage = {}
    for row in get_movement_store().movements(person, ("cash_flow",)):
        account, day = str(row.get("account") or ""), str(row["occurred_on"])[:10]
        item = coverage.setdefault(account, {"first_date": day, "last_date": day})
        item["first_date"], item["last_date"] = min(item["first_date"], day), max(item["last_date"], day)
    accounts = [{**row, **coverage.get(row["account"], {}),
                 "status": "reconstructed" if row.get("status") == "verified" else row.get("status"),
                 "reconciled_at": None} for row in cash.get("accounts", [])]
    return {**payload, "cash_portfolio": {**cash, "accounts": accounts,
            "scope": "Reconstructed investment-account cash; excludes Intesa and the manual cash ledger. Not bank-reconciled."}}


def configured_path_label(path: Path) -> str:
    """Return a stable path label without exposing an absolute local path."""

    for prefix, base in (
        ("private", SETTINGS.data_dir),
        ("sources", ROOT_DIR),
        ("public", APP_DIR),
        ("cache", SETTINGS.cache_dir),
    ):
        try:
            return str(Path(prefix) / path.relative_to(base))
        except ValueError:
            continue
    return path.name


def is_family_trade_republic_export(path: Path) -> bool:
    """Exports named after another portfolio's Trade Republic holder belong to that portfolio."""

    markers = {
        (profile.trade_republic_name or portfolio_id).lower()
        for portfolio_id, profile in SETTINGS.portfolios.items()
        if portfolio_id.lower() != PRIMARY_PORTFOLIO_ID
    }
    return any(marker in path.name.lower() for marker in markers)


def latest_trade_republic_export() -> Path | None:
    files = sorted(set(ROOT_DIR.glob(TRADE_REPUBLIC_PATTERN)) | set((ROOT_DIR / "broker_exports" / "trade_republic").glob("*.csv")))
    files = [path for path in files if not is_family_trade_republic_export(path)]
    return files[-1] if files else None


def latest_family_trade_republic_export(person: str) -> Path | None:
    files = sorted(set(ROOT_DIR.glob(TRADE_REPUBLIC_PATTERN)) | set((ROOT_DIR / "broker_exports" / "trade_republic").glob("*.csv")))
    profile = SETTINGS.portfolios.get(person.lower())
    marker = (profile.trade_republic_name if profile else None) or person
    files = [f for f in files if marker.lower() in f.name.lower()]
    return files[-1] if files else None


def latest_fineco_export() -> Path | None:
    files = sorted(set(ROOT_DIR.glob(FINECO_PATTERN)) | set((ROOT_DIR / "broker_exports" / "fineco").glob("*.xlsx")))
    return files[-1] if files else None


def latest_ib_export() -> Path | None:
    files = sorted(set(ROOT_DIR.glob(IB_PATTERN)) | set((ROOT_DIR / "broker_exports" / "interactive_brokers").glob("*.pdf")))
    return files[-1] if files else None


def latest_etoro_export() -> Path | None:
    files = sorted(set(ROOT_DIR.glob(ETORO_PATTERN)) | set((ROOT_DIR / "broker_exports" / "etoro").glob("*.xlsx")))
    return files[-1] if files else None


def intesa_operations_sort_key(path: Path) -> tuple[date, float, str]:
    match = re.search(r"(\d{8})", path.stem)
    export_date = date.min
    if match:
        try:
            export_date = datetime.strptime(match.group(1), "%d%m%Y").date()
        except ValueError:
            export_date = date.min
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0
    return export_date, mtime, path.name


def intesa_operations_files() -> list[Path]:
    candidates: dict[Path, Path] = {}
    for path in ROOT_DIR.glob(INTESA_OPERATIONS_PATTERN):
        candidates[path.resolve()] = path
    for path in (ROOT_DIR / "cash_exports" / "intesa").glob("*.xlsx"):
        candidates[path.resolve()] = path
    downloads = Path.home() / "Downloads"
    if SETTINGS.scan_downloads and downloads.exists():
        for path in downloads.glob(INTESA_DOWNLOADS_PATTERN):
            candidates[path.resolve()] = path
    return sorted(candidates.values(), key=intesa_operations_sort_key)


def latest_intesa_operations_export() -> Path | None:
    files = intesa_operations_files()
    return files[-1] if files else None


def bbva_statement_files() -> list[Path]:
    return sorted(set(ROOT_DIR.glob(SETTINGS.bbva_pattern)) | set((ROOT_DIR / "cash_exports" / "bbva").glob("*.xls")))


def parse_revolut_datetime(value: str | None) -> datetime | None:
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def revolut_statement_profile(path: Path) -> tuple[tuple[str, ...], date, int] | None:
    currencies: set[str] = set()
    latest_date: date | None = None
    completed_rows = 0
    try:
        for row in read_revolut_rows(path):
            if row.get("State") != "COMPLETATO":
                continue
            event_time = parse_revolut_datetime(row.get("Data di completamento")) or parse_revolut_datetime(row.get("Data di inizio"))
            if event_time is None:
                continue
            currencies.add(normalize_currency_code(row.get("Valuta") or "EUR"))
            latest_date = max(latest_date or event_time.date(), event_time.date())
            completed_rows += 1
    except OSError:
        return None
    if not completed_rows or latest_date is None:
        return None
    return tuple(sorted(currencies)), latest_date, completed_rows


def revolut_statement_files() -> list[Path]:
    candidates: list[Path] = []
    candidates.extend(ROOT_DIR.glob(REVOLUT_PATTERN))
    candidates.extend((ROOT_DIR / "cash_exports" / "revolut").glob("*.csv"))
    downloads = Path.home() / "Downloads"
    if SETTINGS.scan_downloads and downloads.exists():
        candidates.extend(downloads.glob(REVOLUT_DOWNLOADS_PATTERN))
        candidates.extend(downloads.glob("consolidated_statement*.csv"))

    best_by_currency: dict[tuple[str, ...], tuple[date, int, float, Path]] = {}
    for path in candidates:
        profile = revolut_statement_profile(path)
        if profile is None:
            continue
        currencies, latest_date, completed_rows = profile
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        candidate = (latest_date, completed_rows, mtime, path)
        current = best_by_currency.get(currencies)
        if current is None or candidate[:3] > current[:3]:
            best_by_currency[currencies] = candidate

    return sorted((item[3] for item in best_by_currency.values()), key=lambda item: item.name)


def broker_adapters() -> tuple[BrokerAdapter, ...]:
    return (
        FunctionBrokerAdapter("Trade Republic", latest_trade_republic_export, read_trade_republic_trades),
        FunctionBrokerAdapter("Fineco", latest_fineco_export, read_fineco_trades),
        FunctionBrokerAdapter("Interactive Brokers", latest_ib_export, read_interactive_brokers_trades),
        FunctionBrokerAdapter("eToro", latest_etoro_export, read_etoro_trades),
    )


def read_trades() -> tuple[list[Trade], dict[str, Any]]:
    broker_sources: list[dict[str, Any]] = []
    trades: list[Trade] = []

    for adapter in broker_adapters():
        export_path = adapter.discover()
        if export_path is None:
            continue
        trades.extend(adapter.parse(export_path))
        broker_sources.append(
            {
                "path": export_path,
                "kind": adapter.name,
                "relative_path": configured_path_label(export_path),
            }
        )

    if broker_sources:
        return sorted(trades, key=lambda item: (item.date, item.broker, item.asset, item.action)), {
            "kind": " + ".join(source["kind"] for source in broker_sources),
            "relative_path": ", ".join(source["relative_path"] for source in broker_sources),
            "sources": broker_sources,
        }

    personal_files = manual_trade_files()
    if not personal_files:
        return [], {
            "kind": "No imported statements",
            "relative_path": "",
            "sources": [],
        }
    personal_file = personal_files[-1]
    trades = read_manual_trades(personal_file)
    return trades, {
        "path": personal_file,
        "kind": "Personal trades",
        "relative_path": configured_path_label(personal_file),
    }


def manual_trade_files() -> list[Path]:
    candidates = [TRADES_CSV] if TRADES_CSV.exists() else []
    personal_directory = ROOT_DIR / "broker_exports" / "manual"
    candidates.extend(personal_directory.glob("*.csv"))
    candidates.extend(personal_directory.glob("*.xlsx"))

    def sort_key(path: Path) -> tuple[float, str]:
        try:
            return path.stat().st_mtime, path.name
        except OSError:
            return 0.0, path.name

    return sorted(set(candidates), key=sort_key)


def normalize_personal_header(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().casefold()).strip("_")


def parse_personal_trade_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value or "").strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Unsupported personal trade date: {raw!r}; use YYYY-MM-DD")


def personal_trade_from_row(row: dict[str, Any], line_number: int) -> Trade:
    values = {normalize_personal_header(key): value for key, value in row.items()}
    asset = str(values.get("asset") or "").strip()
    if not asset:
        raise ValueError(f"Personal trades row {line_number} is missing asset")
    action_raw = str(values.get("action") or "").strip().upper()
    if action_raw in {"BUY", "ACQUISTO", "PURCHASE"}:
        action = "Acquisto"
        direction = Decimal("1")
    elif action_raw in {"SELL", "VENDITA", "SALE"}:
        action = "Vendita"
        direction = Decimal("-1")
    else:
        raise ValueError(f"Personal trades row {line_number} action must be BUY or SELL")

    quantity = abs(parse_decimal(str(values.get("quantity") or "")))
    price = abs(parse_decimal(str(values.get("price") or "")))
    if quantity <= ZERO or price <= ZERO:
        raise ValueError(f"Personal trades row {line_number} requires positive quantity and price")
    fees = abs(parse_decimal(str(values.get("fees") or "")))
    tax = abs(parse_decimal(str(values.get("tax") or "")))
    total_raw = str(values.get("total") or "").strip()
    gross = price * quantity
    derived_total = gross + fees + tax if direction > ZERO else max(ZERO, gross - fees - tax)
    total = abs(parse_decimal(total_raw)) if total_raw else derived_total
    currency = str(values.get("currency") or "EUR").strip().upper() or "EUR"
    return Trade(
        asset=asset,
        isin=str(values.get("isin") or "").strip().upper(),
        broker=str(values.get("broker") or "Personal").strip() or "Personal",
        action=action,
        currency_hint=currency,
        cash_currency=currency,
        date=parse_personal_trade_date(values.get("date")),
        price=price,
        quantity=quantity,
        quantity_diff=quantity * direction,
        total_spend=total,
        fees=fees,
        tax=tax,
        grand_total=total,
        grand_total_present=bool(total_raw),
        source="manual",
    )


def read_standard_personal_csv(path: Path) -> list[Trade]:
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        headers = {normalize_personal_header(value) for value in (reader.fieldnames or [])}
        required = {"date", "action", "asset", "quantity", "price"}
        if not required.issubset(headers):
            missing = ", ".join(sorted(required - headers))
            raise ValueError(f"Personal trades CSV is missing required columns: {missing}")
        return [
            personal_trade_from_row(row, line_number)
            for line_number, row in enumerate(reader, start=2)
            if any(str(value or "").strip() for value in row.values())
        ]


def read_personal_xlsx(path: Path) -> list[Trade]:
    workbook = load_workbook(path, data_only=True, read_only=True)
    try:
        sheet = workbook["Trades"] if "Trades" in workbook.sheetnames else workbook.active
        rows = iter(sheet.iter_rows(values_only=True))
        headers: list[str] | None = None
        header_row_number = 0
        for header_row_number, row in enumerate(rows, start=1):
            candidate = [normalize_personal_header(value) for value in row]
            if {"date", "action", "asset", "quantity", "price"}.issubset(set(candidate)):
                headers = candidate
                break
            if header_row_number >= 30:
                break
        if headers is None:
            raise ValueError("Personal trades XLSX is missing date, action, asset, quantity, and price columns")
        trades = []
        for row_number, row in enumerate(rows, start=header_row_number + 1):
            if not any(value is not None and str(value).strip() for value in row):
                continue
            record = {header: row[index] if index < len(row) else None for index, header in enumerate(headers) if header}
            trades.append(personal_trade_from_row(record, row_number))
        return trades
    finally:
        workbook.close()


def read_legacy_manual_csv(path: Path) -> list[Trade]:
    trades: list[Trade] = []
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.reader(handle)
        header = next(reader, None)
        if not header or len(header) < 17:
            raise ValueError("Trades CSV does not match the expected 17-column export.")

        for line_number, row in enumerate(reader, start=2):
            if len(row) != len(header):
                raise ValueError(f"Invalid column count on row {line_number}.")
            if not row[0].strip():
                continue

            trade_date = parse_trade_date(row[5], row[7])
            grand_total_raw = row[16].strip()
            trades.append(
                Trade(
                    asset=row[0].strip(),
                    isin="",
                    broker="Manual",
                    action=row[2].strip(),
                    currency_hint=(row[3].strip() or "E").upper(),
                    cash_currency="EUR",
                    date=trade_date,
                    price=parse_decimal(row[9]),
                    quantity=parse_decimal(row[10]),
                    quantity_diff=parse_decimal(row[11]),
                    total_spend=parse_decimal(row[13]),
                    fees=parse_decimal(row[14]),
                    tax=parse_decimal(row[15]),
                    grand_total=parse_decimal(grand_total_raw),
                    grand_total_present=bool(grand_total_raw),
                    source="manual",
                )
            )

    return sorted(trades, key=lambda item: (item.date, item.asset, item.action))


def read_manual_trades(path: Path) -> list[Trade]:
    if path.suffix.casefold() == ".xlsx":
        trades = read_personal_xlsx(path)
    else:
        with path.open(newline="", encoding="utf-8-sig") as handle:
            headers = {normalize_personal_header(value) for value in next(csv.reader(handle), [])}
        if {"date", "action", "asset", "quantity", "price"}.issubset(headers):
            trades = read_standard_personal_csv(path)
        else:
            trades = read_legacy_manual_csv(path)
    return sorted(trades, key=lambda item: (item.date, item.asset, item.action))


def read_trade_republic_trades(path: Path) -> list[Trade]:
    trades: list[Trade] = []
    with path.open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            if row.get("type") not in {"BUY", "SELL"}:
                continue
            if row.get("category") != "TRADING" or not row.get("shares"):
                continue

            raw_fee = parse_decimal(row.get("fee"))
            raw_tax = parse_decimal(row.get("tax"))
            cash_effect = parse_decimal(row.get("amount")) + raw_fee + raw_tax
            trade_type = row["type"]
            trades.append(
                Trade(
                    asset=(row.get("name") or row.get("symbol") or "Unknown").strip(),
                    isin=(row.get("symbol") or "").strip().upper(),
                    broker="Trade Republic",
                    action="Acquisto" if trade_type == "BUY" else "Vendita",
                    currency_hint=(row.get("currency") or "EUR").strip().upper(),
                    cash_currency="EUR",
                    date=datetime.strptime(row["date"], "%Y-%m-%d").date(),
                    price=parse_decimal(row.get("price")),
                    quantity=abs(parse_decimal(row.get("shares"))),
                    quantity_diff=parse_decimal(row.get("shares")),
                    total_spend=cash_effect,
                    fees=-raw_fee,
                    tax=-raw_tax,
                    grand_total=cash_effect,
                    grand_total_present=True,
                    source="trade_republic",
                    transaction_id=str(row.get("transaction_id") or "").strip(),
                )
            )

    return sorted(trades, key=lambda item: (item.date, item.asset, item.action))


def parse_fineco_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value).strip(), "%d/%m/%Y").date()


def fineco_decimal(value: Any) -> Decimal:
    if value is None:
        return ZERO
    return parse_decimal(str(value))


def fineco_dividend_tax_from_net(net_amount: Decimal) -> Decimal:
    if net_amount <= ZERO:
        return ZERO
    gross = net_amount / FINECO_DIVIDEND_NET_RATE
    return gross - net_amount


# Italian rate on capital gains and fund income; Fineco's withholding setting is that
# same 26%. Government bonds' 12.5% rate is not modelled.
CAPITAL_GAIN_TAX_RATE = SETTINGS.fineco_withholding_tax_rate
# A realised loss offsets later gains until 31 December of the fourth following year.
LOSS_CREDIT_YEARS = 4


def capital_gain_tax(gain: Decimal) -> Decimal:
    """Italian capital-gain tax (26%) on a realised gain.

    The gain is already the taxable base: Fineco books a sale at its pre-tax value
    (controvalore minus commission) and debits the tax separately from the current
    account. Only dividends arrive net and need grossing up (see above).
    """
    if gain <= ZERO:
        return ZERO
    return gain * CAPITAL_GAIN_TAX_RATE


FINECO_TRADE_DESCRIPTION = "compravendita titoli"
# Corporate actions that only move quantity: free shares from a capital increase,
# splits and reverse splits. Fineco books them with a zero controvalore, so they must
# adjust the position without touching the cost basis, otherwise the halved price
# after a split reads as a loss.
FINECO_QUANTITY_EVENT_MARKERS = (
    "aumento capitale",
    "aumento di capitale",
    "assegnazione",
    "frazionamento",
    "raggruppamento",
    "split",
)


def fineco_row_event(description: Any) -> str:
    text = " ".join(str(description or "").strip().casefold().split())
    if text == FINECO_TRADE_DESCRIPTION:
        return "trade"
    if text and any(marker in text for marker in FINECO_QUANTITY_EVENT_MARKERS):
        return "quantity_event"
    return ""


def read_fineco_trades(path: Path) -> list[Trade]:
    trades: list[Trade] = []

    for row in read_fineco_security_rows(path):
        event = fineco_row_event(row["descrizione"])
        if not event:
            continue
        sign = str(row["segno"] or "").strip().upper()
        if event == "trade" and sign not in {"A", "V"}:
            continue

        quantity = abs(fineco_decimal(row["quantita"]))
        if not quantity:
            continue
        value_eur = fineco_decimal(row["controvalore"])
        commission = fineco_decimal(row["commissioni_amministrato"])
        is_buy = sign != "V"
        cash_effect = -(value_eur + commission) if is_buy else value_eur - commission
        if event == "trade":
            action = "Acquisto" if is_buy else "Vendita"
            source = "fineco"
        else:
            action = "Assegnazione" if is_buy else "Rettifica quantita"
            source = "fineco_corporate_action"
        trades.append(
            Trade(
                asset=str(row["titolo"]).strip(),
                isin=str(row["isin"] or "").strip().upper(),
                broker="Fineco",
                action=action,
                currency_hint=str(row["divisa"] or "EUR").strip().upper(),
                cash_currency="EUR",
                date=parse_fineco_date(row["operazione"]),
                price=fineco_decimal(row["prezzo"]),
                quantity=quantity,
                quantity_diff=quantity if is_buy else -quantity,
                total_spend=cash_effect,
                fees=commission,
                tax=ZERO,
                grand_total=cash_effect,
                grand_total_present=True,
                source=source,
            )
        )

    return sorted(trades, key=lambda item: (item.date, item.asset, item.action))


def pdf_text(path: Path) -> str:
    result = subprocess.run(["pdftotext", "-layout", str(path), "-"], check=True, capture_output=True, text=True)
    return result.stdout


def parse_ib_instruments(text: str) -> dict[str, dict[str, str]]:
    instruments: dict[str, dict[str, str]] = {}
    for line in text.splitlines():
        match = re.match(r"^\s*([A-Z0-9.]+)\s+(.+?)\s+(\d+)\s+([A-Z]{2}[A-Z0-9]{10})\s+([A-Z0-9.]+)\s+([A-Z]+)", line)
        if not match:
            continue
        symbol, description, _, isin, _, exchange = match.groups()
        if symbol == "EUR.USD":
            continue
        instruments[symbol] = {
            "asset": re.sub(r"\s+", " ", description).strip(),
            "isin": isin,
            "exchange": exchange,
        }
    return instruments


def read_interactive_brokers_trades(path: Path) -> list[Trade]:
    text = pdf_text(path)
    instruments = parse_ib_instruments(text)
    trades: list[Trade] = []
    section_currency = "EUR"
    stock_section = False
    number = r"(-?[\d,]+(?:\.\d+)?)"
    pattern = re.compile(
        r"^U\d{5,}\s+(\S+)\s+(\d{4}-\d{2}-\d{2}),\s+\d{2}:\d{2}:\d{2}\s+"
        rf"(\d{{4}}-\d{{2}}-\d{{2}})\s+-\s+(BUY|SELL)\s+{number}\s+"
        rf"{number}\s+{number}\s+{number}\s+{number}"
    )
    account_line = re.compile(r"^U\d{5,}\s")

    def ib_decimal(value: str) -> Decimal:
        return parse_decimal(value.replace(",", ""))  # IB always groups thousands with commas

    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()
        if stripped == "Azioni":
            stock_section = True
            continue
        if stripped == "Forex":
            stock_section = False
            continue
        if stock_section and stripped in {"EUR", "USD", "GBP"}:
            section_currency = stripped
            continue
        if not stock_section:
            continue

        match = pattern.match(line)
        if not match:
            if account_line.match(line):
                report_import_issue(SKIPPED_ROW, f"Interactive Brokers trade line not recognised ({stripped[:60]!r})")
            continue
        symbol, trade_date, _, side, quantity, price, proceeds, commission, tax = match.groups()
        if "." in symbol:
            report_import_issue(SKIPPED_ROW, f"Interactive Brokers symbol {symbol} is not supported")
            continue
        instrument = instruments.get(symbol, {})
        qty = ib_decimal(quantity)
        cash_effect = ib_decimal(proceeds) + ib_decimal(commission) + ib_decimal(tax)
        is_buy = side == "BUY"
        trades.append(
            Trade(
                asset=instrument.get("asset") or symbol,
                isin=instrument.get("isin", ""),
                broker="Interactive Brokers",
                action="Acquisto" if is_buy else "Vendita",
                currency_hint=section_currency,
                cash_currency=section_currency,
                date=datetime.strptime(trade_date, "%Y-%m-%d").date(),
                price=ib_decimal(price),
                quantity=abs(qty),
                quantity_diff=abs(qty) if is_buy else -abs(qty),
                total_spend=cash_effect,
                fees=abs(ib_decimal(commission)),
                tax=abs(ib_decimal(tax)),
                grand_total=cash_effect,
                grand_total_present=True,
                source="interactive_brokers",
            )
        )

    return sorted(trades, key=lambda item: (item.date, item.asset, item.action))


def interactive_brokers_csv_movements(path: Path) -> list[dict[str, Any]]:
    """Ledger rows of an IBKR activity statement CSV (see ``imports.ibkr_csv``)."""

    def to_eur(amount: Decimal, currency: str, day: date) -> Decimal | None:
        value, failed = convert_cash_to_eur(amount, currency, day)
        if failed:
            report_import_issue(MISSING_FX_RATE, f"{currency} on {day}")
            return None
        return value

    return read_ibkr_activity_statement(path, to_eur)


def read_etoro_trades(path: Path) -> list[Trade]:
    workbook = load_workbook(path, data_only=True, read_only=True)
    dividends = workbook["Dividendi"]
    position_isins: dict[str, str] = {}
    for row in dividends.iter_rows(min_row=2, values_only=True):
        position_id = str(row[11] or "").strip()
        isin = str(row[13] or "").strip().upper()
        if position_id and isin:
            position_isins[position_id] = isin

    activity = workbook["Attività account"]
    trades: list[Trade] = []
    opened: dict[str, tuple[str, str]] = {}
    for row in activity.iter_rows(min_row=2, values_only=True):
        if not row or row[1] != "Apri posizione":
            continue
        opened_at = datetime.strptime(str(row[0]), "%d/%m/%Y %H:%M:%S").date()
        detail = str(row[2] or "").strip()
        position_id = str(row[8] or "").strip()
        amount = fineco_decimal(row[3])
        units = fineco_decimal(row[4])
        isin = position_isins.get(position_id, "")
        asset = detail.split("/")[0]
        if position_id:
            opened[position_id] = (asset, isin)
        trades.append(etoro_trade(asset, isin, opened_at, units, amount, sale=False))

    if "Posizioni chiuse" in workbook.sheetnames:
        trades.extend(read_etoro_closed_positions(workbook["Posizioni chiuse"], opened))

    return sorted(trades, key=lambda item: (item.date, item.asset, item.action))


def etoro_trade(asset: str, isin: str, day: date, units: Decimal, amount: Decimal, sale: bool) -> Trade:
    """An eToro trade of ``units`` for ``amount`` USD paid (buy) or received (sale)."""

    cash = amount if sale else -amount
    return Trade(
        asset=asset,
        isin=isin,
        broker="eToro",
        action="Vendita" if sale else "Acquisto",
        currency_hint="USD",
        cash_currency="USD",
        date=day,
        price=amount / units if units else ZERO,
        quantity=units,
        quantity_diff=-units if sale else units,
        total_spend=cash,
        fees=ZERO,
        tax=ZERO,
        grand_total=cash,
        grand_total_present=True,
        source="etoro",
    )


def read_etoro_closed_positions(sheet: Any, opened: dict[str, tuple[str, str]]) -> list[Trade]:
    """Sales from the closed-positions sheet: proceeds are the amount invested plus the profit."""

    trades: list[Trade] = []
    for row in sheet.iter_rows(min_row=2, values_only=True):
        if not row or not row[0] or not row[6]:
            continue
        position_id = str(row[0]).strip()
        try:
            closed_at = datetime.strptime(str(row[6]), "%d/%m/%Y %H:%M:%S").date()
        except ValueError:
            report_import_issue(SKIPPED_ROW, f"eToro closed position {position_id} with unreadable date {str(row[6])[:20]!r}")
            continue
        if str(row[2] or "").strip().casefold() in {"short", "vendi", "sell"}:
            report_import_issue(SKIPPED_ROW, f"eToro short position {position_id}")
            continue
        units = abs(fineco_decimal(row[4]))
        proceeds = fineco_decimal(row[3]) + fineco_decimal(row[10])
        if not units:
            continue
        isin = str(row[21] or "").strip().upper()
        match = opened.get(position_id) or next((item for item in opened.values() if isin and item[1] == isin), None)
        if match is None:
            # Selling an asset this statement never bought would show the whole
            # proceeds as profit and leave the real purchase open.
            report_import_issue(SKIPPED_ROW, f"eToro closed position {position_id} opened outside this statement")
            continue
        trades.append(etoro_trade(match[0], match[1], closed_at, units, max(proceeds, ZERO), sale=True))
    return trades


def read_dividends() -> list[Dividend]:
    dividends: list[Dividend] = []
    tr_file = latest_trade_republic_export()
    fineco_file = latest_fineco_export()
    etoro_file = latest_etoro_export()
    if tr_file:
        dividends.extend(read_trade_republic_dividends(tr_file))
    if fineco_file:
        dividends.extend(read_fineco_dividends(fineco_file))
    if etoro_file:
        dividends.extend(read_etoro_dividends(etoro_file))
    return sorted(dividends, key=lambda item: (item.date, item.broker, item.asset))


def read_portfolio_dividends(person: str = PRIMARY_PORTFOLIO_ID) -> list[Dividend]:
    return read_ledger_dividends(person)


def trade_republic_dividend_net(gross: Decimal, withheld: Decimal) -> tuple[Decimal, Decimal]:
    """Net dividend and signed tax from Trade Republic's reported gross amount and withholding.

    Trade Republic exports the gross dividend in ``amount`` and the withholding in
    ``tax`` (the account receives ``amount + tax``). A reversal has a negative amount
    and reverses its tax as well.
    """
    tax = withheld.copy_abs() if gross >= ZERO else -withheld.copy_abs()
    return gross - tax, tax


def read_trade_republic_dividends(path: Path) -> list[Dividend]:
    """Dividends as Trade Republic reports them: gross ``amount_eur`` and absolute ``tax_eur``.

    The ledger stores these reported values; ``read_ledger_dividends`` converts them to
    net with ``trade_republic_dividend_net`` so earlier imports stay valid.
    """
    dividends: list[Dividend] = []
    with path.open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            if row.get("type") != "DIVIDEND":
                continue
            dividends.append(
                Dividend(
                    broker="Trade Republic",
                    asset=(row.get("name") or row.get("symbol") or "Unknown").strip(),
                    isin=(row.get("symbol") or "").strip().upper(),
                    date=datetime.strptime(row["date"], "%Y-%m-%d").date(),
                    amount_eur=parse_decimal(row.get("amount")),
                    tax_eur=abs(parse_decimal(row.get("tax"))),
                )
            )
    return dividends


def read_fineco_dividends(path: Path) -> list[Dividend]:
    dividends: list[Dividend] = []
    for row in read_fineco_security_rows(path):
        if row["descrizione"] != "Dividendo":
            continue
        net_amount = fineco_decimal(row["controvalore"])
        dividends.append(
            Dividend(
                broker="Fineco",
                asset=str(row["titolo"]).strip(),
                isin=str(row["isin"] or "").strip().upper(),
                date=parse_fineco_date(row["operazione"]),
                amount_eur=net_amount,
                tax_eur=fineco_dividend_tax_from_net(net_amount),
            )
        )
    return dividends


def read_etoro_dividends(path: Path) -> list[Dividend]:
    workbook = load_workbook(path, data_only=True, read_only=True)
    sheet = workbook["Dividendi"]
    dividends: list[Dividend] = []
    for row in sheet.iter_rows(min_row=2, values_only=True):
        if not row or not row[0]:
            continue
        dividends.append(
            Dividend(
                broker="eToro",
                asset=str(row[1] or "").strip(),
                isin=str(row[13] or "").strip().upper(),
                date=datetime.strptime(str(row[0]), "%d/%m/%Y").date(),
                amount_eur=fineco_decimal(row[7]),
                tax_eur=fineco_decimal(row[10]),
            )
        )
    return dividends


def summarize_dividends(dividends: list[Dividend]) -> dict[str, Any]:
    by_asset: dict[str, Decimal] = {}
    by_broker: dict[str, Decimal] = {}
    total = ZERO
    tax = ZERO
    gross_total = ZERO
    rows = []
    for dividend in dividends:
        gross = dividend.amount_eur + dividend.tax_eur
        total += dividend.amount_eur
        tax += dividend.tax_eur
        gross_total += gross
        by_asset[dividend.asset] = by_asset.get(dividend.asset, ZERO) + dividend.amount_eur
        by_broker[dividend.broker] = by_broker.get(dividend.broker, ZERO) + dividend.amount_eur
        rows.append(
            {
                "date": dividend.date.isoformat(),
                "broker": dividend.broker,
                "asset": dividend.asset,
                "isin": dividend.isin,
                "amount_eur": money(dividend.amount_eur),
                "tax_eur": money(dividend.tax_eur),
                "gross_eur": money(gross),
            }
        )
    return {
        "rows": sorted(rows, key=lambda item: item["date"], reverse=True),
        "total_eur": money(total),
        "tax_eur": money(tax),
        "gross_eur": money(gross_total),
        "count": len(dividends),
        "by_asset": [{"asset": key, "amount_eur": money(value)} for key, value in sorted(by_asset.items())],
        "by_broker": [{"broker": key, "amount_eur": money(value)} for key, value in sorted(by_broker.items())],
    }


def read_cash_interests(person: str = PRIMARY_PORTFOLIO_ID) -> list[dict[str, Any]]:
    # Statement imports are normalized once; runtime analytics read the ledger only.
    return read_ledger_interests(person)


def read_cash_interests_from_raw_files(person: str = PRIMARY_PORTFOLIO_ID) -> list[dict[str, Any]]:
    """Legacy parser kept only for import/migration compatibility."""

    interests: list[dict[str, Any]] = []
    person = person.lower()
    
    # 1. Load Trade Republic Interest
    tr_file = None
    if person == PRIMARY_PORTFOLIO_ID:
        tr_file = latest_trade_republic_export()
    else:
        tr_file = latest_family_trade_republic_export(person)
        
    if tr_file and tr_file.exists():
        try:
            with tr_file.open(newline="", encoding="utf-8-sig") as handle:
                for row in csv.DictReader(handle):
                    if row.get("type") == "INTEREST_PAYMENT":
                        amount = parse_decimal(row.get("amount"))
                        tax = abs(parse_decimal(row.get("tax") or "0"))
                        interests.append({
                            "broker": "Trade Republic",
                            "date": datetime.strptime(row["date"], "%Y-%m-%d").date(),
                            "net_eur": amount - tax,
                            "tax_eur": tax,
                            "gross_eur": amount,
                            "description": row.get("description", "Cash Interest").strip() or "Cash Interest"
                        })
        except Exception:
            pass
                    
    # 2. Load primary-portfolio BBVA interest.
    if person == PRIMARY_PORTFOLIO_ID:
        bbva_files = bbva_statement_files()
        if bbva_files:
            bbva_file = bbva_files[-1]
            import shutil
            import tempfile
            temp_dir = tempfile.gettempdir()
            temp_xlsx = Path(temp_dir) / "bbva_temp.xlsx"
            try:
                shutil.copy(bbva_file, temp_xlsx)
                import openpyxl
                wb = openpyxl.load_workbook(temp_xlsx, read_only=True)
                sheet = wb.active
                for row in sheet.iter_rows(values_only=True):
                    if len(row) < 7:
                        continue
                    val_date_str, op_date_str, causale, mov, ben, imp = row[1:7]
                    if causale and "INTERESSI" in str(causale).upper() and imp:
                        try:
                            op_date = datetime.strptime(str(op_date_str).strip(), "%d/%m/%Y").date()
                        except Exception:
                            op_date = date.today()
                        try:
                            clean_imp = str(imp).replace(" EUR", "").replace(",", ".").strip()
                            amount = Decimal(clean_imp)
                        except Exception:
                            amount = ZERO
                        
                        net_val = amount
                        gross_val = net_val / BBVA_INTEREST_NET_RATE if net_val > ZERO else ZERO
                        tax_val = gross_val - net_val
                        
                        interests.append({
                            "broker": "BBVA",
                            "date": op_date,
                            "net_eur": net_val,
                            "tax_eur": tax_val,
                            "gross_eur": gross_val,
                            "description": str(causale).strip()
                        })
            except Exception:
                pass
            finally:
                if temp_xlsx.exists():
                    try:
                        temp_xlsx.unlink()
                    except Exception:
                        pass
                    
    return sorted(interests, key=lambda x: x["date"], reverse=True)


REVOLUT_JOINT_ACCOUNT_FEATURE = "revolut_joint_account"


def portfolio_profile(portfolio_id: str) -> PortfolioProfile | None:
    """The configured profile of ``portfolio_id``, whatever the case of its config key."""

    key = (portfolio_id or "").strip().lower()
    return next((profile for name, profile in SETTINGS.portfolios.items() if name.lower() == key), None)


def keeps_revolut_joint_account(portfolio_id: str) -> bool:
    """Whether a profile holds the Revolut joint account instead of the holder's own sub-accounts."""

    profile = portfolio_profile(portfolio_id)
    return profile is not None and REVOLUT_JOINT_ACCOUNT_FEATURE in profile.features


def revolut_profile_rows(path: Path, joint: bool = False) -> list[dict[str, str]]:
    """A statement's rows for one side: the joint account's (``joint``) or everything else.

    Only the consolidated statement names sub-accounts; a regular statement's rows
    belong to whichever account it was exported from, so both sides keep them.
    """

    return [row for row in read_revolut_rows(path) if not row.get("Tipo conto") or (row["Tipo conto"] == JOINT) == joint]


def revolut_account_metadata(row: dict[str, str]) -> dict[str, str]:
    """The sub-account a consolidated-statement row belongs to; nothing for a regular statement."""

    if not row.get("Conto"):
        return {}
    return {
        "account_label": row["Conto"],
        "sub_account": row.get("Sottoconto", ""),
        "sub_account_kind": row.get("Tipo conto", ""),
        "sub_account_currency": normalize_currency_code(row.get("Valuta") or "EUR"),
    }


def is_revolut_internal_movement(row: dict[str, str]) -> bool:
    # The consolidated statement says which rows move money between the holder's own
    # sub-accounts (pockets, vaults, deposit, Pro, other currencies), and which
    # cross to or from the joint account: those are transfers of each profile.
    transfer = row.get("Trasferimento")
    if transfer == INTERNAL_TRANSFER:
        return True
    if transfer == JOINT_TRANSFER:
        return False
    description = (row.get("Descrizione") or "").strip().lower()
    movement_type = (row.get("Tipo") or "").strip().lower()
    if not description and not movement_type:
        return False
    if movement_type == "cambia valuta" or description.startswith("conversione in "):
        return True
    if "balance migration to another region or legal entity" in description:
        return True
    if description == "closing transaction":
        return True
    if re.fullmatch(r"(?:a|da) [a-z]{3} conto deposito senza vincoli", description):
        return True
    if description.startswith("prelievo da pocket"):
        return True
    if re.fullmatch(r"to [a-z]{3}", description):
        return True
    if description.startswith("accredita ") and " da " in description:
        return True
    return False


def revolut_joint_transfer_merchant(row: dict[str, str]) -> str:
    """Who a transfer to or from the joint account was with, as the expense list names it."""

    if row.get("Tipo conto") != JOINT:
        return "Joint account"
    match = re.match(
        r"^(?:Pagamento (?:a favore di|da parte di|da)|Bonifico(?: SWIFT)? (?:a favore di|da)|To|From) (.+)$",
        " ".join((row.get("Descrizione") or "").split()),
        re.IGNORECASE,
    )
    return match.group(1) if match else "Joint account member"


def read_revolut_cash_events(paths: list[Path] | None = None, joint: bool = False) -> list[dict[str, Any]]:
    source_paths = paths if paths is not None else revolut_statement_files()
    events: list[dict[str, Any]] = []

    for path in source_paths:
        try:
            rows = revolut_profile_rows(path, joint)
        except OSError:
            continue
        for row in rows:
            if row.get("State") != "COMPLETATO":
                continue
            event_time = parse_revolut_datetime(row.get("Data di completamento")) or parse_revolut_datetime(row.get("Data di inizio"))
            if event_time is None:
                continue
            amount = parse_decimal(row.get("Importo"))
            fee = abs(parse_decimal(row.get("Costo")))
            cash_change_native = amount - fee
            if cash_change_native == ZERO:
                continue
            currency = normalize_currency_code(row.get("Valuta") or "EUR")
            contrib_change_native = ZERO if is_revolut_internal_movement(row) else cash_change_native
            metadata = revolut_account_metadata(row)
            if row.get("Trasferimento") == JOINT_TRANSFER:
                metadata["merchant"] = revolut_joint_transfer_merchant(row)
            events.append(
                {
                    "datetime": event_time,
                    "date": event_time.date(),
                    "cash_change": cash_change_native,
                    "contrib_change": contrib_change_native,
                    "currency": currency,
                    "description": " ".join((row.get("Descrizione") or "").split()) or "Cash movement",
                    "account_metadata": metadata,
                }
            )

    return sorted(events, key=lambda item: item["datetime"])


def read_revolut_balance_checkpoints(path: Path, joint: bool = False) -> list[dict[str, Any]]:
    """Opening and closing balances of a Revolut statement, from its running "Saldo" column.

    A regular statement gives the EUR account's: each product (current account,
    savings) keeps its own running balance, and the account's balance is their sum.
    The consolidated statement gives each sub-account's own, in its own currency
    (see :func:`consolidated_revolut_checkpoints`). A product's balance before its
    first row is that row's balance less the row's own amount and fee.
    """

    try:
        rows = revolut_profile_rows(path, joint)
    except OSError:
        return []
    if any(row.get("Conto") for row in rows):
        return consolidated_revolut_checkpoints(rows, statement_period(path))
    first: dict[str, tuple[datetime, Decimal]] = {}
    last: dict[str, tuple[datetime, Decimal]] = {}
    for row in rows:
        if row.get("State") != "COMPLETATO" or not str(row.get("Saldo") or "").strip():
            continue
        if normalize_currency_code(row.get("Valuta") or "EUR") != "EUR":
            continue
        moment = parse_revolut_datetime(row.get("Data di completamento")) or parse_revolut_datetime(row.get("Data di inizio"))
        if moment is None:
            continue
        product = str(row.get("Prodotto") or "")
        balance = parse_decimal(row.get("Saldo"))
        change = parse_decimal(row.get("Importo")) - abs(parse_decimal(row.get("Costo")))
        if product not in first or moment < first[product][0]:
            first[product] = (moment, balance - change)
        if product not in last or moment >= last[product][0]:
            last[product] = (moment, balance)
    if not last:
        return []
    opening_day = min(moment for moment, _ in first.values()).date() - timedelta(days=1)
    closing_day = max(moment for moment, _ in last.values()).date()
    period = f"statement to {closing_day.isoformat()}"
    return [
        normalize_checkpoint_movement("Revolut", opening_day, sum((value for _, value in first.values()), ZERO), f"Opening balance ({period})"),
        normalize_checkpoint_movement("Revolut", closing_day, sum((value for _, value in last.values()), ZERO), f"Closing balance ({period})"),
    ]


def consolidated_revolut_checkpoints(
    rows: list[dict[str, str]], period: tuple[date, date] | None = None
) -> list[dict[str, Any]]:
    """Each sub-account's balance before its first row and after its last one.

    Rows keep the statement's order, in which each sub-account's running balance
    accumulates; the balance before the first row is that row's balance less its
    amount. A statement that states its period has those balances at the period's
    start and end, so they are dated there; otherwise at the first and last row.
    Balances are in the sub-account's currency, with their EUR equivalent kept for
    converting a foreign sub-account's unexplained balance change.
    """

    by_account: dict[str, list[tuple[dict[str, str], date]]] = {}
    for row in rows:
        moment = parse_revolut_datetime(row.get("Data di completamento"))
        if row.get("Conto") and str(row.get("Saldo") or "").strip() and row.get("State") == "COMPLETATO" and moment:
            by_account.setdefault(row["Conto"], []).append((row, moment.date()))
    checkpoints: list[dict[str, Any]] = []
    for label, entries in by_account.items():
        items, days = [row for row, _ in entries], [day for _, day in entries]
        first, last = items[0], items[-1]
        opening_day, closing_day = days[0] - timedelta(days=1), days[-1]
        if period and period[0] <= min(days) and max(days) <= period[1]:
            opening_day, closing_day = period[0] - timedelta(days=1), period[1]
        currency = normalize_currency_code(first.get("Valuta") or "EUR")
        opening = parse_decimal(first.get("Saldo")) - parse_decimal(first.get("Importo"))
        opening_eur = (
            parse_decimal(first.get("Saldo EUR")) - parse_decimal(first.get("Importo EUR"))
            if first.get("Saldo EUR") and first.get("Importo EUR") else None
        )
        closing_eur = parse_decimal(last.get("Saldo EUR")) if last.get("Saldo EUR") else None
        description = f"statement to {closing_day.isoformat()}"
        for day, balance, balance_eur, name in (
            (opening_day, opening, opening_eur, "Opening"),
            (closing_day, parse_decimal(last.get("Saldo")), closing_eur, "Closing"),
        ):
            metadata: dict[str, Any] = {"account_label": label}
            if balance_eur is not None:
                metadata["balance_eur"] = balance_eur
            checkpoints.append(
                normalize_checkpoint_movement(label, day, balance, f"{name} balance ({description})", currency=currency, metadata=metadata)
            )
    return checkpoints


def add_revolut_fx_histories(
    revolut_events: list[dict[str, Any]],
    start: date,
    end: date,
    fx_histories: dict[str, dict[str, Any]],
    refresh: bool = False,
) -> None:
    event_dates = [event["date"] for event in revolut_events if event.get("date")]
    if not event_dates:
        return
    history_start = min(min(event_dates), start) - timedelta(days=10)
    history_end = max(max(event_dates), end)
    currencies = {fx_base_currency(event.get("currency") or "EUR") for event in revolut_events}
    for currency in sorted(currencies):
        if not currency or currency == "EUR":
            continue
        symbol, _ = fx_symbol_for(currency)
        if symbol not in fx_histories:
            fx_histories[symbol] = fetch_history(symbol, history_start, history_end, refresh=refresh)


def revolut_cash_balance_eur(
    revolut_events: list[dict[str, Any]],
    target: date,
    fx_histories: dict[str, dict[str, Any]],
    live_fx_prices: dict[str, dict[str, Any]] | None = None,
) -> Decimal:
    balances: dict[str, Decimal] = {}
    for event in revolut_events:
        event_date = event.get("date")
        if not event_date or event_date > target:
            continue
        currency = normalize_currency_code(event.get("currency") or "EUR")
        balances[currency] = balances.get(currency, ZERO) + Decimal(str(event.get("cash_change") or 0))

    total = ZERO
    for currency, balance in balances.items():
        if balance == ZERO:
            continue
        rate = historical_fx_rate(currency, fx_histories, target, live_fx_prices=live_fx_prices)
        if rate is None:
            if fx_base_currency(currency) != "EUR":
                continue
            rate = 1.0
        total += balance * Decimal(str(rate))
    return total


def revolut_contributions_eur(
    revolut_events: list[dict[str, Any]],
    target: date,
    fx_histories: dict[str, dict[str, Any]],
) -> Decimal:
    total = ZERO
    for event in revolut_events:
        event_date = event.get("date")
        if not event_date or event_date > target:
            continue
        contrib_change = Decimal(str(event.get("contrib_change") or 0))
        if contrib_change == ZERO:
            continue
        currency = normalize_currency_code(event.get("currency") or "EUR")
        rate = historical_fx_rate(currency, fx_histories, event_date)
        if rate is None:
            if fx_base_currency(currency) != "EUR":
                continue
            rate = 1.0
        total += contrib_change * Decimal(str(rate))
    return total


def read_revolut_cash_history(paths: list[Path] | None = None) -> list[tuple[date, Decimal, Decimal]]:
    events = read_revolut_cash_events(paths)
    if not events:
        return []
    fx_histories: dict[str, dict[str, Any]] = {}
    event_dates = [event["date"] for event in events]
    add_revolut_fx_histories(events, min(event_dates), max(event_dates), fx_histories)
    cash_history: list[tuple[date, Decimal, Decimal]] = []
    for event in events:
        rate = historical_fx_rate(event["currency"], fx_histories, event["date"])
        if rate is None:
            if fx_base_currency(event["currency"]) != "EUR":
                continue
            rate = 1.0
        rate_dec = Decimal(str(rate))
        cash_history.append((event["date"], event["cash_change"] * rate_dec, event["contrib_change"] * rate_dec))
    return cash_history


EXPENSE_CATEGORIES = {
    "Groceries",
    "Dining",
    "Transport & Fuel",
    "Travel & Lodging",
    "Shopping",
    "Subscriptions & Digital",
    "Housing & Utilities",
    "Health & Personal Care",
    "Entertainment",
    "Education",
    "Associations & donations",
    # Money the holder puts into the Revolut joint (family) account, less what it pays back.
    "Family account",
    "Cash Withdrawals",
    "Fees",
    "Personal Transfers",
    "Investments",
    "Credits",
    "Income",
    "Money received",
    "Refunds",
    "Uncategorized",
}
# Categories that decide whether money in is income or a credit (see classify_expense_event).
INFLOW_CATEGORY_KINDS = {"Income": "income", "Money received": "credit"}
# A rule may also file rows under the transfer categories the importers use.
RULE_CATEGORIES = EXPENSE_CATEGORIES | {"Top-ups", "Transfers out"}
# Categories that are not spending: money in matched to any other category is a refund.
NON_SPENDING_CATEGORIES = {
    "Income", "Money received", "Credits", "Refunds", "Top-ups", "Transfers out", "Personal Transfers",
    "Investments", "Cash Withdrawals", "Family account", "Uncategorized",
}
# Confidence classify_expense_event gives a row a rule categorised (see read_ledger_expenses).
RULE_CONFIDENCE = 0.95
TR_EXPENSE_TYPES = {"CARD_TRANSACTION", "CARD_TRANSACTION_INTERNATIONAL", "CARD_ORDERING_FEE"}
SELF_TRANSFER_NAMES = SETTINGS.self_transfer_names


def normalize_expense_source(value: str | None) -> str:
    raw = (value or "all").strip().lower().replace("-", "_").replace(" ", "_")
    if raw in {"trade_republic", "traderepublic", "tr"}:
        return "trade_republic"
    if raw in {"revolut", "rv"}:
        return "revolut"
    if raw in {"intesa", "intesasanpaolo", "intesa_sanpaolo"}:
        return "intesa"
    return raw or "all"


def expense_source_label(source: str) -> str:
    if source == "trade_republic":
        return "Trade Republic"
    if source == "revolut":
        return "Revolut"
    if source == "intesa":
        return "Intesa"
    if source.casefold() == "bbva":
        return "BBVA"
    return source.replace("_", " ").title()


def normalize_expense_category(value: str | None, allowed: Collection[str] = EXPENSE_CATEGORIES) -> str:
    category = (value or "").strip()
    return category if category in allowed else "Uncategorized"


def expense_default_category(flow_kind: str) -> str:
    if flow_kind == "income":
        return "Income"
    if flow_kind == "investment":
        return "Investments"
    if flow_kind == "credit":
        return "Credits"
    if flow_kind == "refund":
        return "Refunds"
    if flow_kind == "personal_transfer":
        return "Personal Transfers"
    if flow_kind == "cash_withdrawal":
        return "Cash Withdrawals"
    if flow_kind == "fee":
        return "Fees"
    return "Uncategorized"


def is_self_giroconto_expense(source_category: str, merchant: str, description: str, flow_kind: str) -> bool:
    combined = f"{source_category} {merchant} {description}".lower()
    if re.search(r"\brevolut\*\*\d+\*", combined):
        return True
    if not any(name in combined for name in SELF_TRANSFER_NAMES):
        return False
    category = source_category.lower()
    if "bonific" in category or "giroconto" in category:
        return True
    return flow_kind in {"personal_transfer", "income"}


EXPENSE_RULE_COLUMNS = (
    "priority", "enabled", "source", "match_field", "match_type", "pattern",
    "category", "subcategory", "merchant", "flow_kinds", "set_flow_kind",
)
_expense_rules_cache: dict[Path, tuple[tuple[int, int], list[ExpenseRule]]] = {}


def parse_expense_category_rules(rows: Iterable[Mapping[str, Any]]) -> list[ExpenseRule]:
    """Rules from CSV rows; ``flow_kinds`` (``income|credit``) limits a rule, ``set_flow_kind`` retypes a match."""

    rules: list[ExpenseRule] = []
    for index, row in enumerate(rows, start=1):
        enabled = str(row.get("enabled") or "1").strip().lower()
        if enabled in {"0", "false", "no", "off"}:
            continue
        try:
            priority = int(str(row.get("priority") or index).strip())
        except ValueError:
            priority = index
        flow_kinds = tuple(
            kind for kind in re.split(r"[|,\s]+", str(row.get("flow_kinds") or "").strip().lower()) if kind
        )
        set_flow_kind = str(row.get("set_flow_kind") or "").strip().lower()
        rules.append(
            ExpenseRule(
                priority=priority,
                source=normalize_expense_source(row.get("source") or "all"),
                match_field=str(row.get("match_field") or "description").strip().lower(),
                match_type=str(row.get("match_type") or "contains").strip().lower(),
                pattern=str(row.get("pattern") or "").strip(),
                category=normalize_expense_category(row.get("category"), RULE_CATEGORIES),
                subcategory=str(row.get("subcategory") or "").strip(),
                merchant=str(row.get("merchant") or "").strip(),
                flow_kinds=flow_kinds,
                set_flow_kind=set_flow_kind if set_flow_kind in PersonalLedger.SUPPORTED_KINDS else "",
            )
        )
    return sorted(rules, key=lambda item: item.priority)


def read_expense_category_rules(path: Path | None = None) -> list[ExpenseRule]:
    path = path or EXPENSE_RULES_CSV
    try:
        stat = path.stat()
    except OSError:
        return []
    stamp = (stat.st_mtime_ns, stat.st_size)
    cached = _expense_rules_cache.get(path)
    if cached and cached[0] == stamp:
        return cached[1]
    with path.open(newline="", encoding="utf-8-sig") as handle:
        rules = parse_expense_category_rules(csv.DictReader(handle))
    _expense_rules_cache[path] = (stamp, rules)
    return rules


EXPENSE_RULE_FIELDS = ("merchant", "description", "all", "source_category", "flow_kind", "category", "subcategory")
EXPENSE_RULE_TYPES = ("contains", "exact", "regex")
# Types a rule may filter on: every type a statement row can have.
EXPENSE_RULE_FILTER_KINDS = PersonalLedger.SUPPORTED_KINDS | {"transfer_out"}
EXPENSE_RULES_MAX = 2000
EXPENSE_RULE_BACKUPS = 20
# Rules added from the page go after the file's own rules and before its catch-alls (900+).
ADDED_RULE_PRIORITIES = range(500, 900)


def expense_rule_rows(path: Path | None = None) -> list[dict[str, str]]:
    """The rules file as written, disabled rules included, for the page."""

    path = path or EXPENSE_RULES_CSV
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8-sig") as handle:
        return [{column: str(row.get(column) or "").strip() for column in EXPENSE_RULE_COLUMNS} for row in csv.DictReader(handle)]


def validated_expense_rule_rows(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, str]]:
    """Rules checked and normalised for writing; a ValueError names the first bad line."""

    clean: list[dict[str, str]] = []
    for line, row in enumerate(rows, start=2):
        item = {column: " ".join(str(row.get(column) or "").split()) for column in EXPENSE_RULE_COLUMNS}
        item["pattern"] = str(row.get("pattern") or "").strip()
        if not any(item.values()):
            continue
        if not item["pattern"] or len(item["pattern"]) > 500:
            raise ValueError(f"Line {line}: a rule needs a pattern of at most 500 characters")
        item["match_field"] = item["match_field"].lower() or "description"
        if item["match_field"] not in EXPENSE_RULE_FIELDS:
            raise ValueError(f"Line {line}: match_field must be one of {', '.join(EXPENSE_RULE_FIELDS)}")
        item["match_type"] = item["match_type"].lower() or "contains"
        if item["match_type"] not in EXPENSE_RULE_TYPES:
            raise ValueError(f"Line {line}: match_type must be contains, exact or regex")
        if item["match_type"] == "regex":
            try:
                re.compile(item["pattern"])
            except re.error as error:
                raise ValueError(f"Line {line}: invalid pattern ({error})") from None
        if item["category"] not in RULE_CATEGORIES:
            raise ValueError(f"Line {line}: unknown category {item['category']!r}")
        if len(item["subcategory"]) > 500 or len(item["merchant"]) > 500:
            raise ValueError(f"Line {line}: subcategory and merchant must be at most 500 characters")
        kinds = [kind for kind in re.split(r"[|,\s]+", item["flow_kinds"].lower()) if kind]
        if any(kind not in EXPENSE_RULE_FILTER_KINDS for kind in kinds):
            raise ValueError(f"Line {line}: unknown transaction type in flow_kinds")
        item["flow_kinds"] = "|".join(kinds)
        item["set_flow_kind"] = item["set_flow_kind"].lower()
        if item["set_flow_kind"] and item["set_flow_kind"] not in PersonalLedger.SUPPORTED_KINDS:
            raise ValueError(f"Line {line}: unknown transaction type in set_flow_kind")
        try:
            item["priority"] = str(int(item["priority"] or (line - 1) * 10))
        except ValueError:
            raise ValueError(f"Line {line}: priority must be a whole number") from None
        item["enabled"] = "0" if item["enabled"].lower() in {"0", "false", "no", "off"} else "1"
        item["source"] = normalize_expense_source(item["source"] or "all")
        clean.append(item)
    if len(clean) > EXPENSE_RULES_MAX:
        raise ValueError(f"Keep the rules file to at most {EXPENSE_RULES_MAX} rules")
    return clean


def write_expense_rule_rows(rows: list[dict[str, str]], path: Path | None = None) -> None:
    """Replace the rules file atomically, keeping the previous one among the latest backups."""

    path = path or EXPENSE_RULES_CSV
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        backups = path.parent / "expense-rule-backups"
        backups.mkdir(exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        shutil.copy2(path, backups / f"{path.stem}-{stamp}.csv")
        for old in sorted(backups.glob(f"{path.stem}-*.csv"))[:-EXPENSE_RULE_BACKUPS]:
            old.unlink(missing_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    with temporary.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, EXPENSE_RULE_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    os.replace(temporary, path)
    _expense_rules_cache.pop(path, None)


def replace_expense_rules(text: str, path: Path | None = None) -> int:
    path = path or EXPENSE_RULES_CSV
    if len(text.encode("utf-8")) > 512 * 1024:
        raise ValueError("The rules file must be smaller than 512 KB")
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    if not {"pattern", "category"} <= set(reader.fieldnames or []):
        raise ValueError("The rules file needs at least the columns pattern and category")
    rows = validated_expense_rule_rows(reader)
    write_expense_rule_rows(rows, path)
    return len(rows)


def add_expense_rule(body: Mapping[str, Any], path: Path | None = None) -> None:
    path = path or EXPENSE_RULES_CSV
    rows = expense_rule_rows(path)
    used = {int(row["priority"]) for row in rows if row["priority"].lstrip("-").isdigit()}
    taken = [value for value in used if value in ADDED_RULE_PRIORITIES]
    # After the last rule added; once the range is full, the first gap.
    priority = max(taken) + 1 if taken else ADDED_RULE_PRIORITIES.start
    if priority not in ADDED_RULE_PRIORITIES:
        priority = next((value for value in ADDED_RULE_PRIORITIES if value not in used), -1)
    if priority < 0:
        raise ValueError("No free rule priority left between 500 and 899")
    rule = {column: str(body.get(column) or "") for column in EXPENSE_RULE_COLUMNS}
    rule.update(priority=str(priority), enabled="1")
    write_expense_rule_rows(validated_expense_rule_rows([*rows, rule]), path)


def delete_expense_rule(index: Any, pattern: str, path: Path | None = None) -> None:
    path = path or EXPENSE_RULES_CSV
    rows = expense_rule_rows(path)
    if not isinstance(index, int) or not 0 <= index < len(rows) or rows[index]["pattern"] != pattern:
        raise ValueError("The rules file changed; reload the page and try again")
    write_expense_rule_rows(validated_expense_rule_rows(rows[:index] + rows[index + 1:]), path)


def expense_match_text(event: dict[str, Any], field: str) -> str:
    if field == "all":
        parts = [
            event.get("source", ""),
            event.get("merchant", ""),
            event.get("description", ""),
            event.get("flow_kind", ""),
            event.get("category", ""),
            event.get("subcategory", ""),
            event.get("source_category", ""),
            str(event.get("native_amount") or ""),
            str(event.get("amount_eur") or ""),
        ]
        return " ".join(str(part or "") for part in parts)
    return str(event.get(field) or "")


def expense_rule_matches(event: dict[str, Any], rule: ExpenseRule) -> bool:
    if rule.source not in {"", "all", normalize_expense_source(str(event.get("source") or ""))}:
        return False
    if rule.flow_kinds and str(event.get("flow_kind") or "") not in rule.flow_kinds:
        return False
    pattern = rule.pattern
    if not pattern:
        return False
    value = expense_match_text(event, rule.match_field)
    if rule.match_type == "regex":
        try:
            return re.search(pattern, value, flags=re.IGNORECASE) is not None
        except re.error:
            return False
    # Statements pad names with extra spaces ("GATEWAY  - BDS"): runs of spaces count as one.
    value, pattern = " ".join(value.casefold().split()), " ".join(pattern.casefold().split())
    return value == pattern if rule.match_type == "exact" else pattern in value


def classify_expense_event(event: dict[str, Any], rules: list[ExpenseRule]) -> dict[str, Any]:
    classified = dict(event)
    classified["category"] = normalize_expense_category(classified.get("category"), RULE_CATEGORIES)
    classified.setdefault("subcategory", "")
    classified.setdefault("confidence", 0.35)
    matched: ExpenseRule | None = None
    for rule in rules:
        if not expense_rule_matches(classified, rule):
            continue
        matched = rule
        classified["category"] = rule.category
        classified["subcategory"] = rule.subcategory
        if rule.merchant:
            classified["merchant"] = rule.merchant
        classified["confidence"] = RULE_CONFIDENCE
        break
    if matched and matched.set_flow_kind:
        # An explicit transaction type: the payer policy leaves it alone (PersonalLedger.classify).
        classified["flow_kind"] = matched.set_flow_kind
        classified["flow_kind_ruled"] = True
    elif classified["category"] == "Credits":
        classified["flow_kind"] = "credit"
    elif (
        matched
        and classified["flow_kind"] in {"income", "credit"}
        and classified["category"] not in NON_SPENDING_CATEGORIES
    ):
        # Money back from a merchant a spending rule matches (a shop, an airline) is a refund.
        classified["flow_kind"] = "refund"
    elif classified["flow_kind"] in {"income", "credit"} and classified["category"] in INFLOW_CATEGORY_KINDS:
        # Money in that a rule files under Income is income, under Money received a
        # credit: how a rule overrides the payer-based guess (e.g. a person paying for lessons).
        classified["flow_kind"] = INFLOW_CATEGORY_KINDS[classified["category"]]
    return classified


# Starting categories of transaction types expense_default_category leaves uncategorised.
STORED_KIND_CATEGORIES = {"top_up": "Top-ups", "transfer_out": "Transfers out"}


def reclassify_with_rules(event: dict[str, Any], rules: list[ExpenseRule]) -> dict[str, Any]:
    """Apply the current category rules to a stored movement.

    Imports categorise rows with the rules of their day. A row a rule categorised then
    (RULE_CONFIDENCE) starts again from its type's default here, so an edited or removed
    rule takes effect at once, without importing the statements again, and movement ids
    stay put. A category an importer chose itself (a top-up, a refund) stays the start.
    """

    base = dict(event)
    try:
        ruled = abs(float(event.get("confidence") or 0) - RULE_CONFIDENCE) < 1e-9
    except (TypeError, ValueError):
        ruled = False
    if ruled:
        flow_kind = str(event.get("flow_kind") or "spend")
        base["category"] = STORED_KIND_CATEGORIES.get(flow_kind) or expense_default_category(flow_kind)
        base["subcategory"] = ""
        base["confidence"] = 0.35 if flow_kind == "spend" else 0.65
    return classify_expense_event(base, rules)


def make_expense_event(
    *,
    event_date: date,
    source: str,
    merchant: str,
    description: str,
    flow_kind: str,
    amount_eur: Decimal,
    currency: str,
    native_amount: Decimal,
    rules: list[ExpenseRule],
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    event = {
        "date": event_date,
        "source": normalize_expense_source(source),
        "merchant": (merchant or description or "Unknown").strip() or "Unknown",
        "description": (description or merchant or "").strip(),
        "flow_kind": flow_kind,
        "category": expense_default_category(flow_kind),
        "subcategory": "",
        "amount_eur": amount_eur,
        "currency": normalize_currency_code(currency),
        "native_amount": native_amount,
        "confidence": 0.65 if flow_kind != "spend" else 0.35,
    }
    if extra:
        event.update(extra)
    return classify_expense_event(event, rules)


def fineco_bank_flow_kind(source_category: str, description: str, amount: Decimal) -> str:
    """Classify a signed Fineco current-account movement for expense analytics."""

    combined = f"{source_category} {description}".casefold()
    if any(term in combined for term in ("bonific", "girocont", "trasferiment")):
        return "personal_transfer"
    if any(
        term in combined
        for term in (
            "compravendita titoli",
            "acquisto titoli",
            "vendita titoli",
            "sottoscrizione titoli",
            "rimborso titoli",
        )
    ):
        return "investment"
    if "preliev" in combined:
        return "cash_withdrawal"
    if amount < ZERO and any(
        term in combined
        for term in ("commission", "canone", "imposta", "riten", "interessi passivi", "spese", "bollo")
    ):
        return "fee"
    if "dividend" in combined or "cedola" in combined:
        return "investment"
    if amount > ZERO:
        return "income"
    return "spend"


def read_fineco_bank_expense_events(
    path: Path,
    rules: list[ExpenseRule] | None = None,
) -> list[dict[str, Any]]:
    """Convert a native Fineco current-account XLSX into classified ledger events."""

    active_rules = rules if rules is not None else read_expense_category_rules()
    events: list[dict[str, Any]] = []
    for row in read_fineco_bank_movements(path):
        amount = Decimal(str(row["amount"]))
        source_category = str(row.get("source_category") or "").strip()
        description = str(row.get("description") or source_category).strip()
        flow_kind = fineco_bank_flow_kind(source_category, description, amount)
        if flow_kind not in {"spend", "cash_withdrawal", "fee"}:
            continue
        merchant = source_category or description or "Fineco"
        if is_self_giroconto_expense(source_category, merchant, description, flow_kind):
            continue
        events.append(
            make_expense_event(
                event_date=row["date"],
                source="fineco",
                merchant=merchant,
                description=description,
                flow_kind=flow_kind,
                amount_eur=abs(amount),
                currency="EUR",
                native_amount=amount,
                rules=active_rules,
                extra={
                    "source_category": source_category,
                    "value_date": row.get("value_date"),
                    "source_state": row.get("state"),
                },
            )
        )
    return sorted(events, key=lambda item: (item["date"], item["source"], item["merchant"], item["native_amount"]))


FAMILY_ACCOUNT = "Family account"
# Who an incoming Revolut payment comes from: "Pagamento da X" (a bank transfer, which
# Revolut files under top-ups), "Pagamento da parte di X" (another Revolut user).
REVOLUT_PAYER = re.compile(r"^(?:Pagamento da(?: parte di)?|Bonifico(?: SWIFT)? da|From) (?P<who>.+)$", re.IGNORECASE)
# A reward or cashback Revolut itself pays ("Ricompensa per la campagna …").
REVOLUT_REWARD = re.compile(r"\b(?:ricompens\w*|reward\w*|cashback|campagna|bonus)\b", re.IGNORECASE)
# Payment processors and cashback sites. What they pay in is usually the user's own
# money coming back (a wallet balance, a refund, cashback), so it is money received.
PAYMENT_PROCESSORS = re.compile(r"\b(?:paypal|satispay|mangopay|orangebuddies)\b", re.IGNORECASE)
# What marks a payer as an organisation: a legal form (dots dropped, "S.p.A." → "spa")
# or a word naming an employer, school or public body. Any other payer is a person.
ORGANISATION_FORMS = frozenset({
    "spa", "srl", "srls", "sas", "snc", "sapa", "scarl", "scrl", "onlus", "aps", "sa", "sarl", "bv", "nv", "gmbh",
    "ag", "kg", "ltd", "limited", "llc", "llp", "inc", "plc", "corp", "sca", "cie",
})
ORGANISATION_WORDS = re.compile(
    r"\b(?:universit\w*|scuol\w*|school|college|istitut\w*|institut\w*|accadem\w*|academy|politecnic\w*|"
    r"conservatori\w*|liceo|comune|regione|provincia|ministero|agenzia|inps|inail|fondazion\w*|foundation|"
    r"associazion\w*|association|cooperativ\w*|consorzio|societa|company|banca|bank|ospedale|hospital|azienda)\b",
    re.IGNORECASE,
)


def is_organisation(name: str) -> bool:
    """Whether a payer's name reads as an organisation rather than a person (see ORGANISATION_FORMS)."""

    folded = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().casefold().replace(".", "")
    return bool(ORGANISATION_FORMS & set(re.findall(r"[a-z0-9]+", folded))) or ORGANISATION_WORDS.search(folded) is not None


def revolut_payer_classification(payer: str) -> tuple[str, dict[str, str]]:
    """``(flow_kind, fields)`` of money a Revolut account received from ``payer``.

    In this order: a payment processor or cashback site pays back money received (a
    credit), even when it names the user ("SATISPAY <you>"); the user (one of the
    ``self_transfer_names``, in any word order) or a bank whose statements this
    dashboard imports is an own-account top-up (``""``: the cash row stands for it,
    and transfer pairing can match it); an organisation (an employer, a university, a
    public body) pays income; any other payer is a private person, whose transfer is
    money received. Expense category rules can still recategorise any of them.
    """

    if PAYMENT_PROCESSORS.search(payer):
        return "credit", {"category": "Money received"}
    if is_own_name(payer) or any(pattern.search(payer) for _peer, pattern in TRANSFER_PEERS):
        return "", {}
    if is_organisation(payer):
        return "income", {}
    return "credit", {"category": "Money received"}


def revolut_expense_classification(row: dict[str, str], cash_change_native: Decimal) -> tuple[str, dict[str, str]]:
    """``(flow_kind, fields)`` of one Revolut row in the expense ledger.

    An empty flow kind leaves the row to its cash row: an own-account top-up or
    transfer out. ``fields`` hold the category and merchant to start from; expense
    category rules and the user's corrections still apply afterwards.

    Money in: a card or Apple Pay top-up ("Ricarica …") and a "Deposito" stay top-ups;
    "Deposito" names no payer and Revolut files it under top-ups, so it is money from
    the user's own source, not income. A payment from someone ("Pagamento da …") is
    classified by its payer (see :func:`revolut_payer_classification`). A merchant's
    refund ("Rimborso") lowers spending; cashback and campaign rewards are credits.

    The joint account: on the holder's side, money put into it is spending in the
    "Family account" category, and money it pays back refunds that spending; on the
    household side the cash row stays a member's contribution or a transfer out.
    """

    movement_type = (row.get("Tipo") or "").strip().lower()
    description = " ".join((row.get("Descrizione") or "").split())
    incoming = cash_change_native > ZERO
    if is_revolut_internal_movement(row):
        return "", {}
    if row.get("Trasferimento") == JOINT_TRANSFER:
        if row.get("Tipo conto") == JOINT:
            return "", {}
        return ("refund" if incoming else "spend"), {"category": FAMILY_ACCOUNT, "merchant": FAMILY_ACCOUNT}
    if "al conto di investimento" in description.lower():
        return "investment", {}
    if movement_type == "pagamento con carta":
        return ("income" if incoming else "spend"), {}
    if movement_type in {"rimborso", "rimborso su carta"} and incoming:
        return "refund", {}
    if movement_type == "cashback" and incoming:
        return "credit", {}
    if movement_type == "prelievo" and not incoming:
        return "cash_withdrawal", {}
    if movement_type == "commissione" and not incoming:
        return "fee", {}
    if movement_type == "interessi":
        return "income", {}
    if movement_type == "interessi o rendimenti" and incoming:
        return ("credit" if REVOLUT_REWARD.search(description) else "income"), {}
    if incoming:
        payer = REVOLUT_PAYER.fullmatch(description)
        if payer:
            return revolut_payer_classification(payer["who"])
        if REVOLUT_REWARD.search(description):
            return "credit", {}
        # "Ricarica di Apple Pay con *1234", "Deposito" and other top-ups: the cash row.
        return ("income" if movement_type == "accredito consolidato" else ""), {}
    if movement_type == "pagamento":
        return "personal_transfer", {}
    return "", {}


def expense_amount_to_eur(
    signed_native_amount: Decimal,
    currency: str,
    event_date: date,
    fx_histories: dict[str, dict[str, Any]],
) -> Decimal | None:
    currency = normalize_currency_code(currency)
    rate = historical_fx_rate(currency, fx_histories, event_date)
    if rate is None:
        if fx_base_currency(currency) != "EUR":
            return None
        rate = 1.0
    return abs(signed_native_amount) * Decimal(str(rate))


def read_revolut_expense_events(
    paths: list[Path] | None = None,
    rules: list[ExpenseRule] | None = None,
    fx_histories: dict[str, dict[str, Any]] | None = None,
    refresh: bool = False,
    joint: bool = False,
) -> list[dict[str, Any]]:
    source_paths = paths if paths is not None else revolut_statement_files()
    active_rules = rules if rules is not None else read_expense_category_rules()
    raw_events: list[dict[str, Any]] = []

    for path in source_paths:
        try:
            rows = revolut_profile_rows(path, joint)
        except OSError:
            continue
        for row in rows:
            if row.get("State") != "COMPLETATO":
                continue
            event_time = parse_revolut_datetime(row.get("Data di completamento")) or parse_revolut_datetime(row.get("Data di inizio"))
            if event_time is None:
                continue
            amount = parse_decimal(row.get("Importo"))
            fee = abs(parse_decimal(row.get("Costo")))
            cash_change_native = amount - fee
            if cash_change_native == ZERO:
                continue
            flow_kind, fields = revolut_expense_classification(row, cash_change_native)
            if not flow_kind:
                continue
            description = (row.get("Descrizione") or row.get("Tipo") or "").strip()
            merchant = fields.get("merchant") or (row.get("Descrizione") or "").strip() or (row.get("Tipo") or "Revolut").strip()
            if is_self_giroconto_expense("", merchant, description, flow_kind):
                continue
            raw_events.append(
                {
                    "date": event_time.date(),
                    "datetime": event_time,
                    "source": "revolut",
                    "merchant": merchant,
                    "description": description,
                    "flow_kind": flow_kind,
                    "currency": normalize_currency_code(row.get("Valuta") or "EUR"),
                    "native_amount": cash_change_native,
                    # The consolidated statement prices a foreign row in EUR itself.
                    "statement_eur": abs(parse_decimal(row["Importo EUR"])) if row.get("Importo EUR") else None,
                    "account_label": row.get("Conto") or None,
                    "category": fields.get("category"),
                }
            )

    if not raw_events:
        return []

    histories = fx_histories if fx_histories is not None else {}
    unpriced = [event for event in raw_events if event["statement_eur"] is None]
    if unpriced:
        event_dates = [event["date"] for event in unpriced]
        add_revolut_fx_histories(unpriced, min(event_dates), max(event_dates), histories, refresh=refresh)

    events: list[dict[str, Any]] = []
    for raw_event in raw_events:
        amount_eur = raw_event["statement_eur"]
        if amount_eur is None:
            amount_eur = expense_amount_to_eur(
                Decimal(str(raw_event["native_amount"])),
                raw_event["currency"],
                raw_event["date"],
                histories,
            )
        if amount_eur is None:
            report_import_issue(MISSING_FX_RATE, f"{raw_event['currency']} on {raw_event['date']}")
            continue
        events.append(
            make_expense_event(
                event_date=raw_event["date"],
                source=raw_event["source"],
                merchant=raw_event["merchant"],
                description=raw_event["description"],
                flow_kind=raw_event["flow_kind"],
                amount_eur=amount_eur,
                currency=raw_event["currency"],
                native_amount=raw_event["native_amount"],
                rules=active_rules,
                # A category the classification starts from goes in before the rules run, so they can change it.
                extra={
                    key: raw_event[key] for key in ("account_label", "category") if raw_event[key]
                } or None,
            )
        )
    return sorted(events, key=lambda item: (item["date"], item["source"], item["merchant"]))


def read_trade_republic_expense_events(path: Path, rules: list[ExpenseRule] | None = None) -> list[dict[str, Any]]:
    active_rules = rules if rules is not None else read_expense_category_rules()
    events: list[dict[str, Any]] = []
    with path.open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            t_type = (row.get("type") or "").strip()
            if t_type not in TR_EXPENSE_TYPES:
                continue
            event_date_raw = row.get("date")
            if not event_date_raw:
                continue
            event_date = datetime.strptime(event_date_raw, "%Y-%m-%d").date()
            amount = parse_decimal(row.get("amount"))
            fee = parse_decimal(row.get("fee"))
            tax = parse_decimal(row.get("tax"))
            cash_change = amount + fee + tax
            if cash_change == ZERO:
                continue
            original_currency = normalize_currency_code(row.get("original_currency") or "")
            native_currency = original_currency if original_currency not in {"", "EUR"} else normalize_currency_code(row.get("currency") or "EUR")
            original_amount = parse_decimal(row.get("original_amount"))
            native_amount = original_amount if original_amount != ZERO and native_currency != "EUR" else cash_change
            merchant = (row.get("name") or row.get("description") or row.get("type") or "Trade Republic").strip()
            description = (row.get("description") or merchant or t_type).strip()
            if t_type == "CARD_ORDERING_FEE":
                flow_kind = "fee"
                merchant = merchant if merchant != t_type else "Trade Republic Card"
            else:
                # Positive card settlements are reversals/refunds, not earnings.
                flow_kind = "credit" if cash_change > ZERO else "spend"
            if is_self_giroconto_expense("", merchant, description, flow_kind):
                continue
            events.append(
                make_expense_event(
                    event_date=event_date,
                    source="trade_republic",
                    merchant=merchant,
                    description=description,
                    flow_kind=flow_kind,
                    amount_eur=abs(cash_change),
                    currency=native_currency,
                    native_amount=native_amount,
                    rules=active_rules,
                    extra={"transaction_id": str(row.get("transaction_id") or "").strip()},
                )
            )
    return sorted(events, key=lambda item: (item["date"], item["source"], item["merchant"]))


def intesa_cell_text(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(str(value).strip().split())


def parse_intesa_expense_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = intesa_cell_text(value)
    if not raw:
        return None
    for fmt in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            pass
    return None


def intesa_expense_flow_kind(source_category: str, merchant: str, description: str, amount: Decimal) -> str:
    category = source_category.strip().lower()
    combined = f"{merchant} {description}".lower()
    if "giroconto" in category or "giroconto" in combined:
        return "personal_transfer"
    # A fund or securities subscription, purchase, sale or redemption ("Rimborso
    # titoli/quote/fondi") moves money into or out of an investment, like Fineco's.
    if category.startswith("investimenti titoli") or INVESTMENT_OPERATION.search(f"{category} {combined}"):
        return "investment"
    if amount > ZERO and ("rimbors" in category or "storni" in category):
        return "credit"
    if amount > ZERO:
        return "income"
    if "preliev" in category or "preliev" in combined:
        return "cash_withdrawal"
    if "imposte" in category or "commission" in category or "commission" in combined or "interessi debitori" in combined:
        return "fee"
    if "bonifici in uscita" in category or "giroconto in uscita" in category:
        return "personal_transfer"
    return "spend"


def intesa_raw_event(
    event_date: date,
    merchant: str,
    description: str,
    source_category: str,
    currency: str,
    amount: Decimal,
    own_transfers: bool,
    value_date: date | None = None,
    beneficiary: str | None = None,
) -> dict[str, Any] | None:
    """Classify one Intesa movement the same way for the XLSX export and the PDF statement.

    A transfer to or from the account owner's own name moves money between their own
    accounts. It is never income or an expense; ``own_transfers`` keeps it as a
    transfer out or a top-up so the account still adds up, otherwise it is dropped.

    A redemption or sale paid in is the owner's investment coming back only when its
    beneficiary (``beneficiary``, else the details' "BENEF.:" label) is empty or one
    of the owner's own names. A fund held by someone else whose proceeds reach this
    account is money received from them: a credit, neither income nor investment.
    """

    flow_kind = intesa_expense_flow_kind(source_category, merchant, description, amount)
    category = None
    if flow_kind == "investment" and amount > ZERO:
        holder = beneficiary if beneficiary is not None else detail_beneficiary(description)
        if holder and not is_own_name(holder):
            flow_kind, category, merchant = "credit", "Money received", holder
    # Intesa details include the recipient's name even for payroll and
    # third-party receipts. Only the operation/counterparty identifies an
    # own-account transfer; matching the full narrative drops real income.
    if is_self_giroconto_expense(source_category, merchant, "", flow_kind):
        if not own_transfers:
            return None
        flow_kind = "top_up" if amount > ZERO else "personal_transfer"
    return {
        "date": event_date,
        "source": "intesa",
        "merchant": merchant or description or "Intesa",
        "description": description,
        "flow_kind": flow_kind,
        "currency": currency,
        "native_amount": amount,
        "source_category": source_category,
        "value_date": value_date,
        **({"category": category} if category else {}),
    }


def is_own_name(name: str) -> bool:
    """Whether ``name`` is one of the account owner's configured names (``self_transfer_names``), in any word order."""

    words = set(re.findall(r"\w+", name.casefold()))
    for own in SELF_TRANSFER_NAMES:
        own_words = set(re.findall(r"\w+", str(own).casefold()))
        if own_words and (own_words <= words or (len(words) >= 2 and words <= own_words)):
            return True
    return False


def intesa_expense_events(
    raw_events: list[dict[str, Any]],
    rules: list[ExpenseRule] | None = None,
    fx_histories: dict[str, dict[str, Any]] | None = None,
    refresh: bool = False,
) -> list[dict[str, Any]]:
    if not raw_events:
        return []
    active_rules = rules if rules is not None else read_expense_category_rules()
    histories = fx_histories if fx_histories is not None else {}
    event_dates = [event["date"] for event in raw_events]
    add_revolut_fx_histories(raw_events, min(event_dates), max(event_dates), histories, refresh=refresh)

    events: list[dict[str, Any]] = []
    for raw_event in raw_events:
        amount_eur = expense_amount_to_eur(
            Decimal(str(raw_event["native_amount"])),
            raw_event["currency"],
            raw_event["date"],
            histories,
        )
        if amount_eur is None:
            report_import_issue(MISSING_FX_RATE, f"{raw_event['currency']} on {raw_event['date']}")
            continue
        extra: dict[str, Any] = {"source_category": raw_event["source_category"]}
        if raw_event.get("value_date"):
            extra["value_date"] = raw_event["value_date"]
        if raw_event.get("category"):
            extra["category"] = raw_event["category"]
        event = make_expense_event(
            event_date=raw_event["date"],
            source=raw_event["source"],
            merchant=raw_event["merchant"],
            description=raw_event["description"],
            flow_kind=raw_event["flow_kind"],
            amount_eur=amount_eur,
            currency=raw_event["currency"],
            native_amount=raw_event["native_amount"],
            rules=active_rules,
            extra=extra,
        )
        if event["flow_kind"] == "top_up" and event["category"] == "Uncategorized":
            event["category"] = "Top-ups"
        events.append(event)
    return sorted(events, key=lambda item: (item["date"], item["source"], item["merchant"]))


def read_intesa_expense_events(
    path: Path,
    rules: list[ExpenseRule] | None = None,
    fx_histories: dict[str, dict[str, Any]] | None = None,
    refresh: bool = False,
    own_transfers: bool = False,
) -> list[dict[str, Any]]:
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Print area cannot be set*", category=UserWarning)
        workbook = load_workbook(path, data_only=True, read_only=True)
    sheet = workbook["Lista Operazione"] if "Lista Operazione" in workbook.sheetnames else workbook[workbook.sheetnames[0]]

    header_row_number: int | None = None
    headers: list[str] = []
    required_headers = {"Data", "Operazione", "Importo"}
    for row_number, row in enumerate(sheet.iter_rows(values_only=True), start=1):
        candidate = [intesa_cell_text(value) for value in row]
        if required_headers.issubset(set(candidate)):
            header_row_number = row_number
            headers = candidate
            break
    if header_row_number is None:
        return []

    raw_events: list[dict[str, Any]] = []
    for row in sheet.iter_rows(min_row=header_row_number + 1, values_only=True):
        if not row or not any(intesa_cell_text(value) for value in row):
            continue
        record = {
            header: row[index] if index < len(row) else None
            for index, header in enumerate(headers)
            if header
        }
        accounted = intesa_cell_text(record.get("Contabilizzazione")).upper()
        if accounted and not (accounted.startswith("S") or accounted in {"YES", "Y", "TRUE", "1", "CONTABILIZZATO", "CONTABILIZZATA"}):
            continue
        event_date = parse_intesa_expense_date(record.get("Data"))
        if event_date is None:
            continue
        amount = fineco_decimal(record.get("Importo"))
        if amount == ZERO:
            continue
        source_category = intesa_cell_text(record.get("Categoria"))
        merchant = intesa_cell_text(record.get("Operazione"))
        description = intesa_cell_text(record.get("Dettagli")) or merchant
        currency = normalize_currency_code(record.get("Valuta") or "EUR")
        raw_event = intesa_raw_event(event_date, merchant, description, source_category, currency, amount, own_transfers)
        if raw_event is not None:
            raw_events.append(raw_event)
    return intesa_expense_events(raw_events, rules=rules, fx_histories=fx_histories, refresh=refresh)


def read_intesa_export_period(path: Path) -> tuple[date, date] | None:
    """The period an Intesa XLSX export states above its table ("Data inizio/fine periodo")."""

    try:
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="Print area cannot be set*", category=UserWarning)
            workbook = load_workbook(path, data_only=True, read_only=True)
    except Exception:
        return None
    try:
        sheet = workbook["Lista Operazione"] if "Lista Operazione" in workbook.sheetnames else workbook[workbook.sheetnames[0]]
        found: dict[str, date] = {}
        for row in sheet.iter_rows(max_row=40, values_only=True):
            cells = [intesa_cell_text(value) for value in row]
            for index, cell in enumerate(cells):
                label = cell.casefold().rstrip(": ")
                if label in {"data inizio periodo", "data fine periodo"}:
                    value = next((parse_intesa_expense_date(other) for other in row[index + 1 :] if intesa_cell_text(other)), None)
                    if value:
                        found[label] = value
    finally:
        workbook.close()
    first, last = found.get("data inizio periodo"), found.get("data fine periodo")
    return (first, last) if first and last and first <= last else None


def read_intesa_pdf_statement(path: Path) -> IntesaStatement:
    return parse_intesa_statement_text(pdf_text(path))


def intesa_pdf_movements(path: Path, rules: list[ExpenseRule] | None = None) -> list[dict[str, Any]]:
    """A quarterly statement's movements, classified like the XLSX rows, plus its two balances."""

    statement = read_intesa_pdf_statement(path)
    raw_events = []
    for row in statement.rows:
        source_category, merchant, description = statement_row_fields(row)
        raw_event = intesa_raw_event(
            row.operation_date, merchant, description, source_category, "EUR", row.amount or ZERO, True, row.value_date,
            beneficiary=statement_row_beneficiary(row),
        )
        if raw_event is not None:
            raw_events.append(raw_event)
    period = f"statement to {statement.closing_date.isoformat()}"
    return [
        *(normalize_expense_movement(event) for event in intesa_expense_events(raw_events, rules=rules)),
        normalize_checkpoint_movement("intesa", statement.opening_checkpoint_date, statement.opening_balance, f"Opening balance ({period})"),
        normalize_checkpoint_movement("intesa", statement.closing_date, statement.closing_balance, f"Closing balance ({period})"),
    ]


def read_bbva_expense_events(
    paths: list[Path] | None = None,
    rules: list[ExpenseRule] | None = None,
    fx_histories: dict[str, dict[str, Any]] | None = None,
    refresh: bool = False,
) -> list[dict[str, Any]]:
    active_rules = rules if rules is not None else read_expense_category_rules()
    bbva_files = paths if paths is not None else bbva_statement_files()
    if not bbva_files:
        return []

    raw_events: list[dict[str, Any]] = []
    seen_keys = set()

    import os
    import shutil
    import tempfile
    import threading

    for bbva_file in bbva_files:
        temp_xlsx = Path(tempfile.gettempdir()) / f"bbva_temp_{os.getpid()}_{threading.get_ident()}.xlsx"
        try:
            shutil.copy(bbva_file, temp_xlsx)
            wb = load_workbook(temp_xlsx, read_only=True)
            sheet = wb.active
            for row in sheet.iter_rows(values_only=True):
                if len(row) < 7:
                    continue
                # columns B to G (index 1 to 6)
                _data_valuta = row[1]
                op_date_str = row[2]
                causale = row[3]
                movimento = row[4]
                beneficiario = row[5]
                imp = row[6]

                if causale and causale != "Causale" and imp:
                    op_date = bbva_date(op_date_str)
                    if op_date is None:
                        continue
                    amount = bbva_amount(imp)

                    if amount == ZERO:
                        continue

                    # Clean counterparty / beneficiary
                    benef = ""
                    if beneficiario:
                        benef = str(beneficiario).split("\n")[0].strip()
                        if benef == "-":
                            benef = ""

                    # Dedup check
                    key = (op_date, str(causale), str(movimento), benef, amount)
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)

                    flow_kind = "spend"
                    if amount > 0:
                        flow_kind = "credit" if re.search(r"rimbors|storn|refund|cashback", f"{causale} {movimento}", re.I) else "income"
                    else:
                        causale_upper = str(causale).upper()
                        if "COMMISS" in causale_upper or "SPESE" in causale_upper:
                            flow_kind = "fee"
                        elif "PRELIEV" in causale_upper:
                            flow_kind = "cash_withdrawal"
                    if "giroconto" in str(causale).casefold():
                        flow_kind = "personal_transfer"

                    merchant = benef if benef else (str(movimento).strip() if movimento else (str(causale).strip() if causale else "BBVA"))
                    description = str(movimento).strip() if movimento else (str(causale).strip() if causale else "")
                    source_category = str(causale).strip() if causale else ""

                    if is_self_giroconto_expense(source_category, merchant, description, flow_kind):
                        continue

                    raw_events.append(
                        {
                            "date": op_date,
                            "source": "bbva",
                            "merchant": merchant,
                            "description": description,
                            "flow_kind": flow_kind,
                            "currency": "EUR",
                            "native_amount": amount,
                            "source_category": source_category,
                        }
                    )
        except Exception:
            pass
        finally:
            if temp_xlsx.exists():
                try:
                    temp_xlsx.unlink()
                except OSError:
                    pass

    if not raw_events:
        return []

    histories = fx_histories if fx_histories is not None else {}
    events: list[dict[str, Any]] = []
    for raw_event in raw_events:
        amount_eur = expense_amount_to_eur(
            Decimal(str(raw_event["native_amount"])),
            raw_event["currency"],
            raw_event["date"],
            histories,
        )
        if amount_eur is None:
            report_import_issue(MISSING_FX_RATE, f"{raw_event['currency']} on {raw_event['date']}")
            continue
        events.append(
            make_expense_event(
                event_date=raw_event["date"],
                source=raw_event["source"],
                merchant=raw_event["merchant"],
                description=raw_event["description"],
                flow_kind=raw_event["flow_kind"],
                amount_eur=amount_eur,
                currency=raw_event["currency"],
                native_amount=raw_event["native_amount"],
                rules=active_rules,
                extra={"source_category": raw_event["source_category"]},
            )
        )
    return sorted(events, key=lambda item: (item["date"], item["source"], item["merchant"]))


def read_expense_events(person: str = PRIMARY_PORTFOLIO_ID, refresh: bool = False) -> list[dict[str, Any]]:
    if (person or PRIMARY_PORTFOLIO_ID).lower() != PRIMARY_PORTFOLIO_ID:
        return []
    rules = read_expense_category_rules()
    events: list[dict[str, Any]] = []
    tr_file = latest_trade_republic_export()
    if tr_file:
        try:
            events.extend(read_trade_republic_expense_events(tr_file, rules=rules))
        except Exception:
            pass
    intesa_file = latest_intesa_operations_export()
    if intesa_file:
        try:
            events.extend(read_intesa_expense_events(intesa_file, rules=rules, refresh=refresh))
        except Exception:
            pass
    try:
        events.extend(read_revolut_expense_events(rules=rules, refresh=refresh))
    except Exception:
        pass
    try:
        events.extend(read_bbva_expense_events(rules=rules, refresh=refresh))
    except Exception:
        pass
    return sorted(events, key=lambda item: (item["date"], item["source"], item["merchant"]))


def expense_row_kind(row: dict[str, Any]) -> str:
    flow_kind = str(row.get("flow_kind") or "")
    known_kinds = {
        "income": "income", "credit": "credits", "investment": "investments", "personal_transfer": "transfers",
        "spend": "spend", "fee": "spend", "cash_withdrawal": "transfers", "refund": "refund", "top_up": "topups",
        "transfer_out": "transfers",
        # Balance gaps of reconciled accounts count with expenses and income (own categories).
        "calculated_expense": "spend", "calculated_income": "income",
    }
    if flow_kind in known_kinds:
        return known_kinds[flow_kind]
    category = str(row.get("category") or "")
    if flow_kind == "income" or category == "Income":
        return "income"
    if flow_kind == "credit" or category == "Credits":
        return "credits"
    if flow_kind == "investment" or category == "Investments":
        return "investments"
    if flow_kind == "personal_transfer" or category == "Personal Transfers":
        return "transfers"
    return "spend"


def expense_event_payload(event: dict[str, Any]) -> dict[str, Any]:
    event_date = event.get("date")
    if isinstance(event_date, date):
        date_value = event_date.isoformat()
    else:
        date_value = str(event_date or "")
    return {
        "date": date_value,
        "movement_id": event.get("movement_id"),
        "cash_id": event.get("cash_id"),
        "cash_direction": event.get("cash_direction"),
        "source": event.get("source") or "",
        "source_label": expense_source_label(str(event.get("source") or "")),
        "merchant": event.get("merchant") or "Unknown",
        "description": event.get("description") or "",
        "flow_kind": event.get("flow_kind") or "spend",
        "category": str(event.get("category") or "Uncategorized"),
        "subcategory": event.get("subcategory") or "",
        "amount_eur": money(Decimal(str(event.get("amount_eur") or 0))),
        "currency": normalize_currency_code(event.get("currency") or "EUR"),
        "native_amount": decimal_to_float(Decimal(str(event.get("native_amount") or 0))),
        "confidence": round(float(event.get("confidence") or 0), 2),
        "internal": bool(event.get("internal")),
        "calculated": bool(event.get("calculated")),
        # The sub-account of a consolidated Revolut statement, e.g. "Revolut · Vacanze (EUR)".
        **({"account": event["account"]} if event.get("account") else {}),
    }


def summarize_expense_events(events: list[dict[str, Any]]) -> dict[str, Any]:
    rows = [expense_event_payload(event) for event in sorted(events, key=lambda item: item["date"], reverse=True)]
    spend = ZERO
    income = ZERO
    transfers = ZERO
    investments = ZERO
    credits = ZERO
    topups = ZERO
    unmatched_topups = ZERO
    calculated_expenses = ZERO
    calculated_income = ZERO
    by_category: dict[str, dict[str, Any]] = {}
    by_source: dict[str, dict[str, Any]] = {}
    by_month: dict[str, dict[str, Decimal]] = {}
    by_merchant: dict[str, dict[str, Any]] = {}
    credit_rows: list[dict[str, Any]] = []

    for row in rows:
        amount = Decimal(str(row.get("amount_eur") or 0))
        kind = expense_row_kind(row)
        if kind == "refund":
            # Refunds are negative spending: they reduce expenses, category
            # totals and net outflow without appearing as income.
            kind = "spend"
            amount = -amount
        if kind == "investments" and Decimal(str(row.get("native_amount") or 0)) > ZERO:
            # Money back from an investment (a redemption or a sale) lowers the net
            # investment outflow; it is never income, spending or a refund.
            amount = -amount
        if kind == "income":
            income += amount
        elif kind == "credits":
            credits += amount
            credit_rows.append(row)
        elif kind == "investments":
            investments += amount
        elif kind == "topups":
            # Money in from the user's own accounts; the unmatched part came from an
            # account that is not imported, so the income that funded it is missing.
            topups += amount
            if not row.get("internal"):
                unmatched_topups += amount
        elif kind == "transfers":
            transfers += amount
        else:
            spend += amount
        if row.get("flow_kind") == "calculated_expense":
            calculated_expenses += amount
        elif row.get("flow_kind") == "calculated_income":
            calculated_income += amount

        category = str(row.get("category") or "Uncategorized")
        if kind == "spend":
            cat_bucket = by_category.setdefault(category, {"category": category, "amount": ZERO, "count": 0})
            cat_bucket["amount"] += amount
            cat_bucket["count"] += 1

        source = row.get("source_label") or expense_source_label(str(row.get("source") or ""))
        source_bucket = by_source.setdefault(str(source), {"source": str(source), "spend": ZERO, "income": ZERO, "transfers": ZERO, "investments": ZERO, "credits": ZERO, "topups": ZERO, "count": 0})
        source_bucket[kind if kind != "spend" else "spend"] += amount
        source_bucket["count"] += 1

        month = str(row.get("date") or "")[:7]
        if month:
            month_bucket = by_month.setdefault(month, {"month": month, "spend": ZERO, "income": ZERO, "transfers": ZERO, "investments": ZERO, "credits": ZERO, "topups": ZERO, "count": 0})
            month_bucket[kind if kind != "spend" else "spend"] += amount
            month_bucket["count"] += 1

        if kind == "spend":
            merchant = str(row.get("merchant") or "Unknown")
            merch_bucket = by_merchant.setdefault(merchant, {"merchant": merchant, "category": category, "amount": ZERO, "count": 0})
            merch_bucket["amount"] += amount
            merch_bucket["count"] += 1

    net_outflow = spend + investments - income
    category_rows = [
        {
            "category": values["category"],
            "amount_eur": money(values["amount"]),
            "count": values["count"],
            "share_pct": float((values["amount"] / spend * Decimal("100")).quantize(Decimal("0.01"))) if spend else None,
        }
        for values in by_category.values()
    ]
    source_rows = [
        {
            "source": values["source"],
            "spend_eur": money(values["spend"]),
            "income_eur": money(values["income"]),
            "transfers_eur": money(values["transfers"]),
            "investments_eur": money(values["investments"]),
            "credits_eur": money(values["credits"]),
            "topups_eur": money(values["topups"]),
            "net_outflow_eur": money(values["spend"] + values["investments"] - values["income"]),
            "count": values["count"],
        }
        for values in by_source.values()
    ]
    month_rows = [
        {
            "month": values["month"],
            "spend_eur": money(values["spend"]),
            "income_eur": money(values["income"]),
            "transfers_eur": money(values["transfers"]),
            "investments_eur": money(values["investments"]),
            "credits_eur": money(values["credits"]),
            "topups_eur": money(values["topups"]),
            "net_outflow_eur": money(values["spend"] + values["investments"] - values["income"]),
            "count": values["count"],
        }
        for values in by_month.values()
    ]
    merchant_rows = [
        {
            "merchant": values["merchant"],
            "category": values["category"],
            "amount_eur": money(values["amount"]),
            "count": values["count"],
        }
        for values in by_merchant.values()
    ]

    return {
        "status": "available" if rows else "empty",
        "summary": {
            "spend_eur": money(spend),
            "income_eur": money(income),
            "transfers_eur": money(transfers),
            "investments_eur": money(investments),
            "credits_eur": money(credits),
            "topups_eur": money(topups),
            "unmatched_topups_eur": money(unmatched_topups),
            "calculated_expenses_eur": money(calculated_expenses),
            "calculated_income_eur": money(calculated_income),
            "net_outflow_eur": money(net_outflow),
            # "Income − expenses (imported accounts)", and the same with money received (credits).
            "balance_eur": money(income - spend),
            "balance_with_credits_eur": money(income + credits - spend),
            "rows_count": len(rows),
        },
        "by_category": sorted(category_rows, key=lambda item: float(item.get("amount_eur") or 0), reverse=True),
        "by_source": sorted(source_rows, key=lambda item: abs(float(item.get("net_outflow_eur") or 0)), reverse=True),
        "by_month": sorted(month_rows, key=lambda item: item["month"]),
        "top_merchants": sorted(merchant_rows, key=lambda item: float(item.get("amount_eur") or 0), reverse=True)[:20],
        "credits": sorted(credit_rows, key=lambda item: item["date"], reverse=True),
        "recent_rows": rows[:30],
        "rows": rows,
        "rules_file": configured_path_label(EXPENSE_RULES_CSV),
    }


def empty_expenses(message: str = "No expense data available for this selection.") -> dict[str, Any]:
    return {
        "status": "empty",
        "message": message,
        "summary": {
            "spend_eur": 0.0,
            "income_eur": 0.0,
            "transfers_eur": 0.0,
            "investments_eur": 0.0,
            "credits_eur": 0.0,
            "topups_eur": 0.0,
            "unmatched_topups_eur": 0.0,
            "calculated_expenses_eur": 0.0,
            "calculated_income_eur": 0.0,
            "net_outflow_eur": 0.0,
            "balance_eur": 0.0,
            "balance_with_credits_eur": 0.0,
            "rows_count": 0,
        },
        "by_category": [],
        "by_source": [],
        "by_month": [],
        "top_merchants": [],
        "credits": [],
        "recent_rows": [],
        "rows": [],
        "rules_file": configured_path_label(EXPENSE_RULES_CSV),
    }


def summarize_cash_interests(interests: list[dict[str, Any]]) -> dict[str, Any]:
    total_net = ZERO
    total_tax = ZERO
    total_gross = ZERO
    
    by_broker_dict = {}
    for item in interests:
        total_net += item["net_eur"]
        total_tax += item["tax_eur"]
        total_gross += item["gross_eur"]
        
        b = item["broker"]
        by_broker_dict.setdefault(b, {"net_eur": ZERO, "tax_eur": ZERO, "gross_eur": ZERO, "count": 0})
        by_broker_dict[b]["net_eur"] += item["net_eur"]
        by_broker_dict[b]["tax_eur"] += item["tax_eur"]
        by_broker_dict[b]["gross_eur"] += item["gross_eur"]
        by_broker_dict[b]["count"] += 1
        
    by_broker = []
    for b, vals in sorted(by_broker_dict.items()):
        by_broker.append({
            "broker": b,
            "net_eur": money(vals["net_eur"]),
            "tax_eur": money(vals["tax_eur"]),
            "gross_eur": money(vals["gross_eur"]),
            "payments_count": vals["count"]
        })
        
    payments = []
    for item in interests:
        payments.append({
            "broker": item["broker"],
            "date": item["date"].isoformat(),
            "net_eur": money(item["net_eur"]),
            "tax_eur": money(item["tax_eur"]),
            "gross_eur": money(item["gross_eur"]),
            "description": item["description"]
        })
        
    return {
        "summary": {
            "total_net_eur": money(total_net),
            "total_tax_eur": money(total_tax),
            "total_gross_eur": money(total_gross),
            "payments_count": len(interests),
        },
        "by_broker": by_broker,
        "payments": payments
    }


def summarize_net_contributions(trades: list[Trade]) -> dict[str, Any]:
    by_broker: dict[str, dict[str, Decimal]] = {}
    by_date: dict[str, dict[str, Decimal]] = {}
    by_broker_date: dict[tuple[str, str], dict[str, Decimal]] = {}
    total_buys = ZERO
    total_sells = ZERO

    for trade in trades:
        amount, _ = trade_cash_amount(trade)
        broker = trade.broker
        day = trade.date.isoformat()
        by_broker.setdefault(broker, {"buys": ZERO, "sells": ZERO})
        by_date.setdefault(day, {"buys": ZERO, "sells": ZERO})
        broker_day = by_broker_date.setdefault((day, broker), {"buys": ZERO, "sells": ZERO})
        if trade.quantity_diff >= ZERO:
            total_buys += amount
            by_broker[broker]["buys"] += amount
            by_date[day]["buys"] += amount
            broker_day["buys"] += amount
        else:
            total_sells += amount
            by_broker[broker]["sells"] += amount
            by_date[day]["sells"] += amount
            broker_day["sells"] += amount

    total_net = total_buys - total_sells
    broker_rows = []
    for broker, values in sorted(by_broker.items()):
        net = values["buys"] - values["sells"]
        broker_rows.append(
            {
                "broker": broker,
                "buys_eur": money(values["buys"]),
                "sells_eur": money(values["sells"]),
                "net_eur": money(net),
                "share_pct": float((net / total_net * Decimal("100")).quantize(Decimal("0.01"))) if total_net else None,
            }
        )

    date_rows = []
    for day, values in sorted(by_date.items(), reverse=True):
        net = values["buys"] - values["sells"]
        if net == ZERO:
            continue
        date_rows.append(
            {
                "date": day,
                "buys_eur": money(values["buys"]),
                "sells_eur": money(values["sells"]),
                "net_eur": money(net),
            }
        )

    return {
        "total_buys_eur": money(total_buys),
        "total_sells_eur": money(total_sells),
        "net_eur": money(total_net),
        "by_broker": broker_rows,
        "by_date": date_rows,
        # Per broker and day, so the cash-flow tables can follow the selected window.
        "by_broker_date": [
            {"date": day, "broker": broker, "buys_eur": money(values["buys"]), "sells_eur": money(values["sells"])}
            for (day, broker), values in sorted(by_broker_date.items())
        ],
    }


def trade_friction_events(trades: list[Trade]) -> list[FrictionEvent]:
    events: list[FrictionEvent] = []
    for trade in trades:
        if trade.fees:
            amount, failed = convert_cash_to_eur(trade.fees, trade.cash_currency, trade.date)
            if failed:
                report_import_issue(MISSING_FX_RATE, f"{trade.cash_currency} on {trade.date}")
            if amount:
                events.append(
                    FrictionEvent(
                        broker=trade.broker,
                        event_type="cost",
                        date=trade.date,
                        amount_eur=amount,
                        description=f"{trade.action} commission - {trade.asset}",
                    )
                )
        if trade.tax:
            amount, failed = convert_cash_to_eur(trade.tax, trade.cash_currency, trade.date)
            if failed:
                report_import_issue(MISSING_FX_RATE, f"{trade.cash_currency} on {trade.date}")
            if amount:
                events.append(
                    FrictionEvent(
                        broker=trade.broker,
                        event_type="tax",
                        date=trade.date,
                        amount_eur=amount,
                        description=f"{trade.action} tax - {trade.asset}",
                    )
                )
    return events


# Sale cash from these parsers is net of the tax in ``Trade.tax`` (Trade Republic books
# amount + fee + tax, Interactive Brokers proceeds + commission + tax).
SALE_CASH_NET_OF_TAX_SOURCES = frozenset({"trade_republic", "interactive_brokers"})


def pre_tax_sale_amount(trade: Trade, amount: Decimal) -> Decimal:
    """EUR proceeds of a sale before the tax the broker withheld from them.

    Realised P/L is shown before tax at every broker, as at Fineco whose sale cash is
    pre-tax; the withheld tax is listed under Taxes & costs. Only realised P/L uses this:
    proceeds, contributions and return flows keep the cash that actually moved.
    """
    if not trade.tax or trade.source not in SALE_CASH_NET_OF_TAX_SOURCES:
        return amount
    withheld, _ = convert_cash_to_eur(trade.tax, trade.cash_currency, trade.date)
    return amount + withheld


# Exchange-traded commodities and notes trade like ETFs but are taxed as "redditi diversi".
ETC_NAME_PATTERN = re.compile(r"\b(etc|etn)\b|\bphysical\b.*\b(gold|silver|platinum|palladium|metals?)\b")
FUND_NAME_PATTERN = re.compile(r"\b(etf|ucits|sicav|oicr|oicvm|fund|fondo|acc|dist)\b")
COMMODITY_EXPOSURE_CLASSES = frozenset({"commodity", "commodities", "gold", "silver", "precious metals"})


def is_fund_for_tax(
    asset: str,
    isin: str,
    exposures: dict[str, list[dict[str, Any]]],
    fund_isins: set[str],
) -> bool:
    """Whether a gain is fund income ("redditi di capitale": ETF, UCITS fund).

    Follows determine_asset_type's signals in order of reliability, with two tax
    differences: an ETC is not a fund even though its exposure rows read as commodities,
    and fund names must match whole words ("acc" is not "Accenture").
    """
    name = " ".join(re.split(r"[^a-z0-9]+", (asset or "").casefold()))
    if ETC_NAME_PATTERN.search(name):
        return False
    # etf_fetcher writes one "Single share" row for anything that is not a fund.
    rows = exposures.get(exposure_key(asset, isin)) or exposures.get(exposure_key(asset, "")) or []
    classes = {str(row.get("asset_class") or "").strip().casefold() for row in rows} - {""}
    if classes:
        return not (classes <= {"single share"} or classes <= COMMODITY_EXPOSURE_CLASSES)
    if isin and isin.upper() in fund_isins:
        return True
    if FUND_NAME_PATTERN.search(name):
        return True
    # Unclassified: treated as a single stock ("redditi diversi"), so its gain can use
    # the loss credit. A fund misread this way shows a lower estimate.
    return False


def tax_fund_classifier(
    mappings: dict[str, dict[str, str]] | None = None,
    exposures: dict[str, list[dict[str, Any]]] | None = None,
) -> Callable[[Trade], bool]:
    """``is_fund_for_tax`` for trades, reading the local exposure and fund data on first use."""

    data: dict[str, Any] = {}
    cache: dict[tuple[str, str], bool] = {}

    def classify(trade: Trade) -> bool:
        key = (trade.asset, trade.isin)
        if key not in cache:
            if not data:
                data["mappings"] = read_mappings() if mappings is None else mappings
                data["exposures"] = read_exposures() if exposures is None else exposures
                data["fund_isins"] = {isin for isin in read_etf_documents() if isin}
            isin = trade.isin or mapping_for(trade.asset, "", data["mappings"]).get("isin", "")
            cache[key] = is_fund_for_tax(trade.asset, isin, data["exposures"], data["fund_isins"])
        return cache[key]

    return classify


def estimate_fineco_sell_taxes(
    trades: Sequence[Trade],
    is_fund: Callable[[Trade], bool] | None = None,
) -> list[dict[str, Any]]:
    """Estimated Italian capital-gain tax on each Fineco sale, oldest first.

    Fineco debits the tax from the current account, so its securities export never shows
    it. The estimate follows the administered regime:

    - the gain uses Fineco's own average cost per ISIN; shares sold beyond what Fineco
      holds on record (transferred in) use the average cost across all brokers;
    - a loss on any sale (stock, bond, ETC or ETF) adds to a loss credit ("zainetto
      fiscale") that expires on 31 December of the fourth year after the loss;
    - a gain on a single stock, bond or ETC ("redditi diversi") first uses the oldest
      unexpired credit and only the rest is taxed at 26%;
    - a gain on an ETF or UCITS fund ("redditi di capitale") is taxed in full.

    Pass the whole ledger, not a filtered view: the credit spans every Fineco sale.
    """
    corporate_inflows = {
        (trade.isin or trade.asset, trade.date)
        for trade in trades
        if trade.source in CORPORATE_ACTION_SOURCES and trade.quantity_diff > ZERO
    }
    sold_at_fineco = {trade.isin or trade.asset for trade in trades if trade.broker == "Fineco" and trade.quantity_diff < ZERO}
    all_quantity: dict[str, Decimal] = {}
    all_cost: dict[str, Decimal] = {}
    fineco_quantity: dict[str, Decimal] = {}
    fineco_cost: dict[str, Decimal] = {}
    credits: list[list[Any]] = []  # [expiry date, unused EUR], oldest first
    estimates: list[dict[str, Any]] = []

    for trade in sorted(trades, key=lambda item: item.date):
        key = trade.isin or trade.asset
        if key not in sold_at_fineco:
            continue
        at_fineco = trade.broker == "Fineco"
        amount, _ = trade_cash_amount(trade)
        held = all_quantity.get(key, ZERO)
        held_cost = all_cost.get(key, ZERO)
        if trade.quantity_diff >= ZERO:
            all_quantity[key] = held + trade.quantity_diff
            all_cost[key] = held_cost + amount
            if at_fineco:
                fineco_quantity[key] = fineco_quantity.get(key, ZERO) + trade.quantity_diff
                fineco_cost[key] = fineco_cost.get(key, ZERO) + amount
            continue
        if is_quantity_only_event(trade, held, corporate_inflows):
            all_quantity[key] = held + trade.quantity_diff
            if at_fineco:
                fineco_quantity[key] = max(ZERO, fineco_quantity.get(key, ZERO) + trade.quantity_diff)
            continue

        sold = -trade.quantity_diff
        average_cost = held_cost / held if held > ZERO else ZERO
        all_cost[key] = max(ZERO, held_cost - min(held_cost, average_cost * sold))
        all_quantity[key] = held - sold
        if not at_fineco:
            continue

        fineco_held = fineco_quantity.get(key, ZERO)
        fineco_held_cost = fineco_cost.get(key, ZERO)
        if fineco_held <= ZERO:
            covered, covered_cost = ZERO, ZERO
        elif sold >= fineco_held:
            covered, covered_cost = fineco_held, fineco_held_cost
        else:
            covered, covered_cost = sold, fineco_held_cost * sold / fineco_held
        fineco_quantity[key] = fineco_held - covered
        fineco_cost[key] = max(ZERO, fineco_held_cost - covered_cost)
        if trade.tax:
            continue  # the broker reported the tax itself

        gain = amount - covered_cost - average_cost * (sold - covered)  # Fineco sale cash is pre-tax
        offset = ZERO
        fund = False
        if gain < ZERO:
            credits.append([date(trade.date.year + LOSS_CREDIT_YEARS, 12, 31), -gain])
        elif gain > ZERO:
            if is_fund is None:
                is_fund = tax_fund_classifier()
            fund = is_fund(trade)
            if not fund:
                credits = [credit for credit in credits if credit[0] >= trade.date and credit[1] > ZERO]
                for credit in credits:
                    used = min(credit[1], gain - offset)
                    credit[1] -= used
                    offset += used
                    if offset == gain:
                        break
        estimates.append(
            {
                "trade": trade,
                "gain_eur": gain,
                "loss_offset_eur": offset,
                "is_fund": fund,
                "tax_eur": capital_gain_tax(gain - offset),
            }
        )

    return estimates


def estimated_tax_queue(estimates: Sequence[dict[str, Any]]) -> dict[Trade, list[Decimal]]:
    """Estimated tax per sale, matched by trade so a filtered view finds its own sales."""

    queue: dict[Trade, list[Decimal]] = {}
    for item in estimates:
        queue.setdefault(item["trade"], []).append(item["tax_eur"])
    return queue


def inferred_fineco_sell_tax_events(
    trades: Sequence[Trade],
    estimates: Sequence[dict[str, Any]] | None = None,
) -> list[FrictionEvent]:
    """Estimated Fineco capital-gain tax for the sales in ``trades``.

    ``estimates`` come from ``estimate_fineco_sell_taxes`` over the whole ledger; without
    them the estimate covers ``trades`` alone.
    """
    if estimates is None:
        estimates = estimate_fineco_sell_taxes(trades)
    in_view = Counter(trades)
    events: list[FrictionEvent] = []
    for item in estimates:
        trade = item["trade"]
        if not in_view[trade]:
            continue
        in_view[trade] -= 1
        if not item["tax_eur"]:
            continue
        description = f"Estimated capital gain tax - {trade.asset}"
        if item["loss_offset_eur"]:
            description += f" (after {item['loss_offset_eur']:.2f} EUR loss offset)"
        elif item["is_fund"]:
            description += " (fund gain, no loss offset)"
        events.append(
            FrictionEvent(
                broker="Fineco",
                event_type="tax",
                date=trade.date,
                amount_eur=item["tax_eur"],
                description=description,
                estimated=True,
            )
        )
    return events


def read_trade_republic_tax_events(path: Path) -> list[FrictionEvent]:
    events: list[FrictionEvent] = []
    with path.open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            if row.get("type") not in {"TAX_OPTIMIZATION", "DIVIDEND"}:
                continue
            raw_tax = parse_decimal(row.get("tax"))
            if not raw_tax:
                continue
            paid_tax = -raw_tax
            event_date = datetime.strptime(row["date"], "%Y-%m-%d").date()
            events.append(
                FrictionEvent(
                    broker="Trade Republic",
                    event_type="dividend_tax" if row.get("type") == "DIVIDEND" else "tax",
                    date=event_date,
                    amount_eur=paid_tax,
                    description=(row.get("description") or row.get("name") or row.get("type") or "Tax").strip(),
                )
            )
    return events


def read_fineco_friction_events(path: Path) -> list[FrictionEvent]:
    events: list[FrictionEvent] = []
    for row in read_fineco_security_rows(path):
        if row["descrizione"] != "Dividendo":
            continue
        net_amount = fineco_decimal(row["controvalore"])
        tax = fineco_dividend_tax_from_net(net_amount)
        if not tax:
            continue
        events.append(
            FrictionEvent(
                broker="Fineco",
                event_type="dividend_tax",
                date=parse_fineco_date(row["operazione"]),
                amount_eur=tax,
                description=f"Implied dividend withholding - {str(row['titolo'] or '').strip()}",
                estimated=True,
            )
        )
    return events


def read_etoro_friction_events(path: Path) -> list[FrictionEvent]:
    workbook = load_workbook(path, data_only=True, read_only=True)
    events: list[FrictionEvent] = []

    if "Dividendi" in workbook.sheetnames:
        dividends = workbook["Dividendi"]
        for row in dividends.iter_rows(min_row=2, values_only=True):
            if not row or not row[0]:
                continue
            tax = fineco_decimal(row[10])
            if not tax:
                continue
            events.append(
                FrictionEvent(
                    broker="eToro",
                    event_type="dividend_tax",
                    date=datetime.strptime(str(row[0]), "%d/%m/%Y").date(),
                    amount_eur=tax,
                    description=f"Dividend withholding - {str(row[1] or '').strip()}",
                )
            )

    if "Posizioni chiuse" in workbook.sheetnames:
        closed = workbook["Posizioni chiuse"]
        for row in closed.iter_rows(min_row=2, values_only=True):
            if not row or not row[6]:
                continue
            closed_at = datetime.strptime(str(row[6]), "%d/%m/%Y %H:%M:%S").date()
            asset = str(row[1] or "Closed position").strip()
            spread_usd = abs(fineco_decimal(row[8]))
            overnight_usd = abs(fineco_decimal(row[18]))
            for label, amount_usd in (("Spread fee", spread_usd), ("Overnight fee/dividend", overnight_usd)):
                if not amount_usd:
                    continue
                amount_eur, failed = convert_cash_to_eur(amount_usd, "USD", closed_at)
                if failed:
                    report_import_issue(MISSING_FX_RATE, f"USD on {closed_at}")
                events.append(
                    FrictionEvent(
                        broker="eToro",
                        event_type="cost",
                        date=closed_at,
                        amount_eur=amount_eur,
                        description=f"{label} - {asset}",
                    )
                )
    return events


def read_extra_friction_events() -> list[FrictionEvent]:
    events: list[FrictionEvent] = []
    tr_file = latest_trade_republic_export()
    fineco_file = latest_fineco_export()
    etoro_file = latest_etoro_export()
    if tr_file:
        events.extend(read_trade_republic_tax_events(tr_file))
    if fineco_file:
        events.extend(read_fineco_friction_events(fineco_file))
    if etoro_file:
        events.extend(read_etoro_friction_events(etoro_file))
    return events


def estimated_exit_tax(positions: Sequence[dict[str, Any]]) -> Decimal:
    """Tax due if every open position were sold today: 26% of each position's own gain.

    Deliberately simple: losses do not offset gains, carried-forward losses and the
    12.5% government-bond rate are ignored, and selling costs are not deducted.
    """
    total = ZERO
    for position in positions:
        if not position.get("is_open"):
            continue
        gain = position.get("unrealized_pl_eur")
        if gain is None and position.get("market_value_eur") is not None and position.get("cost_basis_eur") is not None:
            # Snapshot-valued positions carry a market value but no P/L of their own.
            gain = Decimal(str(position["market_value_eur"])) - Decimal(str(position["cost_basis_eur"]))
        if gain is not None and Decimal(str(gain)) > ZERO:
            total += capital_gain_tax(Decimal(str(gain)))
    return total


FRICTION_TYPE_LABELS = {"cost": "Cost", "dividend_tax": "Dividend tax", "tax": "Tax"}


def summarize_frictions(
    events: list[FrictionEvent],
    market_value: Decimal | float | int | None,
    positions: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    """Costs and taxes, split into broker-withheld and estimated, plus the after-tax value.

    Amounts keep their sign: a tax refund is negative and lowers the total. The after-tax
    value (``net_liquidation_eur``) is the market value minus the estimated tax on open
    positions' gains, before selling costs; fees and taxes already paid are history, not
    something still to be deducted.
    """
    costs = ZERO
    trade_taxes = ZERO
    dividend_taxes = ZERO
    estimated_taxes = ZERO
    by_broker: dict[str, dict[str, Decimal]] = {}
    rows = []

    for event in sorted(events, key=lambda item: (item.date, item.broker, item.description), reverse=True):
        by_broker.setdefault(event.broker, {"costs": ZERO, "taxes": ZERO, "dividend_tax": ZERO, "estimated_taxes": ZERO})
        if event.event_type == "cost":
            costs += event.amount_eur
            by_broker[event.broker]["costs"] += event.amount_eur
        elif event.event_type == "dividend_tax":
            dividend_taxes += event.amount_eur
            by_broker[event.broker]["dividend_tax"] += event.amount_eur
        else:
            trade_taxes += event.amount_eur
            by_broker[event.broker]["taxes"] += event.amount_eur
        if event.estimated and event.event_type != "cost":
            estimated_taxes += event.amount_eur
            by_broker[event.broker]["estimated_taxes"] += event.amount_eur
        type_label = FRICTION_TYPE_LABELS.get(event.event_type, "Tax")
        rows.append(
            {
                "date": event.date.isoformat(),
                "broker": event.broker,
                "type": event.event_type,
                "type_label": f"{type_label} (estimated)" if event.estimated else type_label,
                "estimated": event.estimated,
                "description": event.description,
                "amount_eur": money(event.amount_eur),
            }
        )

    tax_total = trade_taxes + dividend_taxes
    total_drag = costs + tax_total
    market = Decimal(str(market_value)) if market_value is not None else ZERO
    exit_tax = estimated_exit_tax(positions)
    broker_rows = []
    for broker, values in sorted(by_broker.items()):
        taxes = values["taxes"] + values["dividend_tax"]
        total = values["costs"] + taxes
        if not total:
            continue
        broker_rows.append(
            {
                "broker": broker,
                "costs_eur": money(values["costs"]),
                "taxes_eur": money(taxes),
                "dividend_tax_eur": money(values["dividend_tax"]),
                "estimated_taxes_eur": money(values["estimated_taxes"]),
                "total_eur": money(total),
            }
        )

    return {
        "status": "available",
        "message": "",
        "total_costs_eur": money(costs),
        "total_taxes_eur": money(tax_total),
        "withheld_taxes_eur": money(tax_total - estimated_taxes),
        "estimated_taxes_eur": money(estimated_taxes),
        "trade_taxes_eur": money(trade_taxes),
        "dividend_tax_eur": money(dividend_taxes),
        "total_drag_eur": money(total_drag),
        "estimated_exit_tax_eur": money(exit_tax),
        "net_liquidation_eur": money(market - exit_tax),
        "by_broker": broker_rows,
        "rows": rows,
    }


def empty_frictions(status: str = "unavailable", message: str = "") -> dict[str, Any]:
    return {
        "status": status,
        "message": message,
        "total_costs_eur": 0.0,
        "total_taxes_eur": 0.0,
        "withheld_taxes_eur": 0.0,
        "estimated_taxes_eur": 0.0,
        "trade_taxes_eur": 0.0,
        "dividend_tax_eur": 0.0,
        "total_drag_eur": 0.0,
        "estimated_exit_tax_eur": 0.0,
        "net_liquidation_eur": None,
        "by_broker": [],
        "rows": [],
    }


def latest_family_file(person: str) -> Path | None:
    config = FAMILY_PORTFOLIOS.get(person)
    if not config:
        return None
    files = sorted(ROOT_DIR.glob(config["pattern"]))
    return files[-1] if files else None


def csv_number(value: str | None) -> Decimal | None:
    raw = (value or "").strip()
    if not raw or raw == "#N/A":
        return None
    if "," not in raw and "." in raw:
        parts = raw.split(".")
        if len(parts) > 1 and all(len(part) == 3 for part in parts[1:]):
            raw = "".join(parts)
    return parse_decimal(raw)


def parse_snapshot_date(value: str) -> date:
    return datetime.strptime(value.strip(), "%d/%m/%Y").date()


def read_family_snapshot(person: str) -> dict[str, Any]:
    path = latest_family_file(person)
    if not path:
        raise FileNotFoundError(f"Missing family portfolio CSV for {person}.")

    with path.open(newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.reader(handle))
    header = rows[0]
    date_cols = [(idx, parse_snapshot_date(label)) for idx, label in enumerate(header) if "/" in label]

    data_rows = []
    for row in rows[2:]:
        name = (row[0] if row else "").strip()
        if name in {"NW", "NW Change", "NW Change %", "USD/EUR"}:
            break
        if len(row) < 7:
            continue
        broker = row[1].strip() if len(row) > 1 else ""
        isin = row[2].strip().upper() if len(row) > 2 else ""
        ticker = row[3].strip() if len(row) > 3 else ""
        if not name or not broker:
            continue
        values = {}
        for idx, dt in date_cols:
            if idx < len(row):
                parsed = csv_number(row[idx])
                if parsed is not None:
                    values[dt] = parsed
        if values:
            data_rows.append(
                {
                    "asset": name,
                    "broker": broker,
                    "isin": isin,
                    "ticker": ticker,
                    "quantity": csv_number(row[4]) or ZERO,
                    "cost_price": csv_number(row[5]) or ZERO,
                    "currency": (row[6].strip() if len(row) > 6 else ""),
                    "values": values,
                }
            )

    totals_by_date: dict[date, Decimal] = {}
    counts_by_date: dict[date, int] = {}
    for _, dt in date_cols:
        values = [row["values"].get(dt, ZERO) for row in data_rows]
        total = sum(values, ZERO)
        count = sum(1 for value in values if value > ZERO)
        if total > ZERO:
            totals_by_date[dt] = total
            counts_by_date[dt] = count

    if not totals_by_date:
        raise ValueError(f"No portfolio values found in {path.name}.")
    max_count = max(counts_by_date.values())
    min_complete_count = max(1, math.ceil(max_count * 0.8))
    complete_totals_by_date = {
        dt: value for dt, value in totals_by_date.items() if counts_by_date.get(dt, 0) >= min_complete_count
    }
    latest_date = max(complete_totals_by_date)
    current_total = totals_by_date[latest_date]
    first_date = min(complete_totals_by_date)
    first_total = totals_by_date[first_date]
    profit = current_total - first_total
    return_pct = (profit / first_total * Decimal("100")) if first_total > ZERO else ZERO

    positions = []
    for row in data_rows:
        value = row["values"].get(latest_date, ZERO)
        if value <= ZERO:
            continue
        cost_basis = row["quantity"] * row["cost_price"] if row["quantity"] and row["cost_price"] else ZERO
        pl = value - cost_basis if cost_basis > ZERO else ZERO
        positions.append(
            {
                "asset": row["asset"],
                "broker": row["broker"],
                "isin": row["isin"],
                "symbol": row["ticker"],
                "quantity": decimal_to_float(row["quantity"]),
                "cost_price": decimal_to_float(row["cost_price"]) if row["cost_price"] else None,
                "price": None,
                "price_currency": row["currency"],
                "market_value_eur": money(value),
                "cost_basis_eur": money(cost_basis),
                "is_open": True,
                "display_pl_eur": money(pl) if cost_basis > ZERO else None,
                "display_pl_pct": float((pl / cost_basis * Decimal("100")).quantize(Decimal("0.01"))) if cost_basis > ZERO else None,
                "pricing_status": "snapshot",
            }
        )

    valuation_series = []
    for dt in sorted(complete_totals_by_date):
        value = totals_by_date[dt]
        point_profit = value - first_total
        point_return = (point_profit / first_total * Decimal("100")) if first_total > ZERO else ZERO
        valuation_series.append(
            {
                "date": dt.isoformat(),
                "market_value": money(value),
                "net_contributions": money(first_total),
                "profit": money(point_profit),
                "return_pct": float(point_return.quantize(Decimal("0.01"))),
                "priced_positions": len(positions),
                "unpriced_positions": 0,
            }
        )

    return {
        "path": path,
        "person_name": FAMILY_PORTFOLIOS[person]["name"],
        "latest_date": latest_date,
        "first_date": first_date,
        "positions": sorted(positions, key=lambda item: item["market_value_eur"], reverse=True),
        "valuation_series": valuation_series,
        "totals": {
            "market_value": money(current_total),
            "return_pct": float(return_pct.quantize(Decimal("0.01"))),
            "open_cost_basis": None,
            "unrealized_pl": None,
            "realized_pl": None,
            "net_contributions": None,
            "historical_profit": money(profit),
            "priced_assets": len(positions),
            "unpriced_assets": 0,
        },
    }


def empty_money_table() -> dict[str, Any]:
    return {
        "rows": [],
        "total_eur": 0.0,
        "tax_eur": 0.0,
        "count": 0,
        "by_asset": [],
        "by_broker": [],
    }


def empty_contributions() -> dict[str, Any]:
    return {
        "total_buys_eur": 0.0,
        "total_sells_eur": 0.0,
        "net_eur": 0.0,
        "by_broker": [],
        "by_date": [],
    }


def normalize_berkshire_mode(value: str | None) -> str:
    return "lookthrough" if value == "lookthrough" else "stock"


def normalize_proxy_mode(value: str | None) -> str:
    return "on" if value == "on" else "off"


def configured_trade(adjustment: Any, history_start: date) -> Trade:
    event_date = history_start if adjustment.use_history_start else adjustment.date
    if event_date is None:
        raise ValueError(f"Configured trade for {adjustment.asset} has no date.")
    total = adjustment.total if adjustment.total is not None else adjustment.price * adjustment.quantity
    quantity_diff = adjustment.quantity if adjustment.action.upper() == "BUY" else -adjustment.quantity
    return Trade(
        asset=adjustment.asset,
        isin=adjustment.isin,
        broker=adjustment.broker,
        action=adjustment.action.upper(),
        currency_hint=adjustment.currency,
        cash_currency=adjustment.currency,
        date=event_date,
        price=adjustment.price,
        quantity=adjustment.quantity,
        quantity_diff=quantity_diff,
        total_spend=total,
        fees=adjustment.fees,
        tax=adjustment.tax,
        grand_total=total,
        grand_total_present=True,
        source=adjustment.source,
    )


def family_dashboard_payload(
    person: str,
    refresh: bool = False,
    berkshire_mode: str = "stock",
    proxy_mode: str = "off",
    broker: str = "all",
    live_only: str = "off",
) -> dict[str, Any]:
    profile = SETTINGS.portfolios.get(person.lower())
    if profile is None:
        raise KeyError(f"Unknown portfolio: {person}")
    proxy_mode = normalize_proxy_mode(proxy_mode)
    broker = (broker or "all").strip().lower()
    snapshot = read_family_snapshot(person)
    mappings = read_mappings()

    # Filter snapshot positions by live_only
    if live_only == "on":
        filtered_positions = []
        for pos in snapshot["positions"]:
            symbol = pos["isin"] or pos["symbol"]
            mapping = mapping_for(pos["asset"], symbol, mappings)
            direct_symbol = yahoo_symbol_from_mapping(mapping.get("ticker", ""), mapping.get("exchange", ""))
            if not direct_symbol and symbol:
                direct_symbol = resolve_isin(symbol).get("symbol", "")
            is_crypto = pos.get("broker", "").lower() == "crypto wallet"
            if direct_symbol or is_crypto:
                filtered_positions.append(pos)
        snapshot = {
            **snapshot,
            "positions": filtered_positions
        }
    first_date = profile.history_start or snapshot["first_date"]

    tr_file = latest_family_trade_republic_export(person)
    has_tr = tr_file is not None

    # Get all brokers first (unfiltered)
    snap_brokers = set()
    for pos in snapshot["positions"]:
        b = pos.get("broker")
        if b:
            snap_brokers.add(b)
    if has_tr:
        snap_brokers.add("Trade Republic")
    all_brokers = sorted(list(snap_brokers))

    # Filter snapshot positions by broker at the start
    if broker != "all":
        snapshot = {
            **snapshot,
            "positions": [pos for pos in snapshot["positions"] if str(pos.get("broker", "")).strip().lower() == broker]
        }

    fake_trades = []
    for pos in snapshot["positions"]:
        if has_tr and str(pos.get("broker", "")).strip().lower() == "trade republic":
            continue

        quantity = Decimal(str(pos["quantity"]))
        cost_basis = Decimal(str(pos["cost_basis_eur"]))
        
        configured_quantity = profile.position_quantity_overrides.get(pos["asset"])
        if configured_quantity is not None:
            quantity = configured_quantity
            cost_basis = quantity * Decimal(str(pos["cost_price"]))
        
        if quantity <= ZERO and pos.get("market_value_eur") is not None:
            snapshot_val = Decimal(str(pos["market_value_eur"]))
            symbol = pos["isin"] or pos["symbol"]
            mapping = mapping_for(pos["asset"], symbol, mappings)
            direct_symbol = yahoo_symbol_from_mapping(mapping.get("ticker", ""), mapping.get("exchange", ""))
            
            if not direct_symbol and symbol:
                direct_symbol = resolve_isin(symbol).get("symbol", "")
            
            computed_quantity = None
            if direct_symbol:
                from datetime import timedelta
                # Use latest_date to find true quantity based on latest snapshot value
                latest_date = snapshot["latest_date"]
                
                # Fetch all history from first_date up to latest_date to find both start and latest prices
                history = fetch_history(direct_symbol, first_date, latest_date + timedelta(days=5))
                prices = history.get("prices", {})
                
                latest_price = previous_price(prices, latest_date)
                
                if latest_price:
                    computed_quantity = snapshot_val / Decimal(str(latest_price))
                    
                    # Find earliest available price on or after first_date
                    sorted_dates = sorted(prices.keys())
                    start_price = None
                    for d in sorted_dates:
                        if d >= first_date.isoformat():
                            start_price = prices[d]
                            break
                            
                    if start_price:
                        # Normalize cost basis to start date (or IPO date) to track true growth
                        cost_basis = computed_quantity * Decimal(str(start_price))
                    else:
                        cost_basis = snapshot_val
            
            if computed_quantity:
                quantity = computed_quantity
            else:
                quantity = Decimal("1")
                cost_basis = snapshot_val
            
        if quantity > ZERO:
            price = cost_basis / quantity
            fake_trades.append(
                Trade(
                    asset=pos["asset"],
                    isin=pos["isin"] or pos["symbol"],
                    broker=pos["broker"],
                    action="BUY",
                    currency_hint=pos.get("price_currency") or "EUR",
                    cash_currency="EUR",
                    date=first_date,
                    price=price,
                    quantity=quantity,
                    quantity_diff=quantity,
                    total_spend=cost_basis,
                    fees=ZERO,
                    tax=ZERO,
                    grand_total=cost_basis,
                    grand_total_present=True,
                    source="snapshot",
                )
            )

    if has_tr and (broker == "all" or broker == "trade republic"):
        fake_trades.extend(read_trade_republic_trades(tr_file))

    fake_trades.extend(configured_trade(adjustment, first_date) for adjustment in profile.extra_trades)

    if broker != "all":
        fake_trades = [t for t in fake_trades if t.broker.lower() == broker]

    summary = summarize_trades(fake_trades)
    
    # Re-inject aggregate snapshot market values so enrich_positions fallback works correctly
    snapshot_values = {}
    for pos in snapshot["positions"]:
        val = pos.get("market_value_eur")
        if val is not None:
            snapshot_values[pos["asset"]] = snapshot_values.get(pos["asset"], ZERO) + Decimal(str(val))
            
    for pos in summary["positions"]:
        if pos["asset"] in snapshot_values:
            pos["market_value_eur"] = float(snapshot_values[pos["asset"]])

    refresh_price_cache(position_price_symbols(summary["positions"], mappings), force=refresh)
    priced = enrich_positions(
        summary["positions"],
        mappings,
        refresh=False,
        split_events=corporate_action_split_events(fake_trades),
        trades=fake_trades,
    )
    distribution = calculate_distribution(
        priced["positions"],
        read_exposures(berkshire_mode=berkshire_mode, proxy_mode=proxy_mode),
        berkshire_mode=berkshire_mode,
        proxy_mode=proxy_mode,
    )
    valuation = calculate_valuation_series(fake_trades, mappings, refresh=False, person=person, broker=broker)
    
    trade_assets = {trade.asset for trade in fake_trades}
    mapped_assets = set(mappings)
    assets_without_isin = {
        position["asset"]
        for position in summary["positions"]
        if position["is_open"] and not position.get("isin") and not mapping_for(position["asset"], "", mappings).get("isin")
    }

    # Load dividends and cash interests to compute final total returns
    dividends = read_portfolio_dividends(person)
    interests = read_cash_interests(person)
    if broker != "all":
        dividends = [d for d in dividends if d.broker.lower() == broker]
        interests = [i for i in interests if i.get("broker", "").lower() == broker]
    accumulated_dividends = sum((d.amount_eur for d in dividends), ZERO)
    accumulated_interest = sum((Decimal(str(i["net_eur"])) for i in interests), ZERO)
    total_market_value = Decimal(str(priced["market_value"])) + accumulated_dividends + accumulated_interest

    totals = {
        **summary["totals"],
        "market_value": priced["market_value"],
        "total_market_value": float(total_market_value.quantize(Decimal("0.01"))),
        "unrealized_pl": priced["unrealized_pl"],
        "estimated_total_value": money(Decimal(str(priced["market_value"]))),
        "priced_assets": priced["priced_assets"],
        "unpriced_assets": priced["unpriced_assets"],
    }
    if valuation["series"]:
        totals["return_pct"] = valuation["series"][-1]["return_pct"]
        totals["total_return_pct"] = valuation["series"][-1]["total_return_pct"]
        totals["historical_profit"] = valuation["series"][-1]["profit"]
        totals["historical_total_profit"] = valuation["series"][-1]["total_profit"]
        totals["total_market_value"] = valuation["series"][-1]["total_market_value"]
        totals["total_net_contributions"] = valuation["series"][-1]["total_net_contributions"]
    totals["variations"] = valuation.get("variations", {})

    f_events = trade_friction_events(fake_trades)
    f_events.extend(
        FrictionEvent(
            broker=adjustment.broker,
            event_type=adjustment.event_type,
            date=adjustment.date,
            amount_eur=adjustment.amount_eur,
            description=adjustment.description,
        )
        for adjustment in profile.extra_frictions
    )
    if has_tr and (broker == "all" or broker == "trade republic"):
        f_events.extend(read_trade_republic_tax_events(tr_file))

    if has_tr or profile.extra_frictions:
        frictions_payload = summarize_frictions(f_events, priced["market_value"], priced["positions"])
    else:
        frictions_payload = empty_frictions(
            "snapshot_unavailable",
            "Taxes, broker costs, and the after-tax value are not available from monthly snapshot CSV files.",
        )

    tax_losses = [
        {
            "year": item.year,
            "amount_eur": money(item.amount_eur),
            "expires_year": item.expires_year,
            "broker": item.broker,
        }
        for item in profile.tax_losses
    ]

    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "person": person,
        "person_name": snapshot["person_name"],
        "berkshire_mode": berkshire_mode,
        "proxy_mode": proxy_mode,
        "trade_file": configured_path_label(snapshot["path"]),
        "trade_source": f"{snapshot['person_name']} CSV snapshot",
        # Snapshot holdings are booked as one purchase on the history start: no
        # sales, no later flows, and today's winners chosen with hindsight.
        "history_reconstructed": any(trade.source == "snapshot" for trade in fake_trades)
        or any(adjustment.use_history_start for adjustment in profile.extra_trades),
        "mapping_file": configured_path_label(MAPPINGS_CSV),
        "trade_count": len(fake_trades),
        "asset_count": len(trade_assets),
        "date_range": {
            "start": min(trade.date for trade in fake_trades).isoformat() if fake_trades else None,
            "end": valuation["series"][-1]["date"] if valuation["series"] else snapshot["latest_date"].isoformat(),
        },
        "totals": totals,
        "series": summary["series"],
        "valuation_series": valuation["series"],
        "valuation_status": {
            "status": valuation["status"],
            "symbols": valuation.get("symbols", []),
        },
        "year_end_holdings": valuation.get("year_end_holdings", []),
        "positions": priced["positions"],
        "distribution": distribution,
        "dividends": summarize_dividends(dividends) if dividends else empty_money_table(),
        "cash_interests": summarize_cash_interests(read_cash_interests(person)),
        "todo_items": profile.todo_items,
        "expenses": empty_expenses("Expense classification is currently available for the primary portfolio only."),
        "net_contributions": summarize_net_contributions(fake_trades),
        "frictions": frictions_payload,
        "tax_losses": tax_losses,
        "mapping_status": {
            "missing_in_mapping": sorted(assets_without_isin),
            "extra_in_mapping": sorted(mapped_assets - trade_assets),
            "filled_isins": sum(1 for value in mappings.values() if value.get("isin")),
            "total_rows": len(mappings),
        },
        "brokers": all_brokers,
        "stats": calculate_portfolio_statistics(
            fake_trades,
            mappings,
            person=person,
            broker=broker,
            history_context=valuation.get("_history_context", {}),
        ),
    }
    payload["news_symbols"] = news_symbols_from_payload(payload)
    return payload


def read_mappings() -> dict[str, dict[str, str]]:
    mappings: dict[str, dict[str, str]] = {}
    if not MAPPINGS_CSV.exists():
        return mappings

    with MAPPINGS_CSV.open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            asset = (row.get("asset_name") or "").strip()
            isin = (row.get("isin") or "").strip().upper()
            if asset:
                mappings[asset] = {
                    "isin": isin,
                    "ticker": (row.get("Ticker") or row.get("ticker") or "").strip(),
                    "exchange": (row.get("Borsa") or row.get("exchange") or "").strip(),
                    "benchmark_class": (row.get("benchmark_class") or "").strip().lower(),
                }
    return mappings


def broker_listing_mappings(trades: list[Trade], manual: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
    """``manual`` plus, for funds it leaves open, the listing their broker sells them on (see ``venues``)."""

    cache = load_json(VENUE_CACHE)
    before = json.dumps(cache, sort_keys=True)

    def has_prices(symbol: str) -> bool:
        today = date.today()
        return bool(fetch_history(symbol, today - timedelta(days=14), today).get("prices"))

    try:
        found = listing_venues.venue_mappings(trades, manual, cache, has_prices, int(time.time()))
    except Exception:  # best effort: a lookup problem must never break the dashboard
        return manual
    if json.dumps(cache, sort_keys=True) != before:
        save_json(VENUE_CACHE, cache)
    return listing_venues.with_venue_mappings(manual, found)


def read_crypto_wallet_positions(person: str = PRIMARY_PORTFOLIO_ID) -> list[dict[str, Any]]:
    if not CRYPTO_WALLET_POSITIONS_CSV.exists():
        return []
    positions: list[dict[str, Any]] = []
    with CRYPTO_WALLET_POSITIONS_CSV.open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            if (row.get("person") or PRIMARY_PORTFOLIO_ID).strip().lower() != person.lower():
                continue
            quantity = parse_decimal(row.get("quantity"))
            if quantity <= ZERO:
                continue
            market_value = parse_decimal(row.get("market_value_eur"))
            cost_basis = parse_decimal(row.get("cost_basis_eur"))
            position = {
                "asset": (row.get("asset") or row.get("symbol") or "").strip(),
                "isin": "",
                "quantity": float(quantity),
                "cost_basis_eur": float(cost_basis),
                "is_open": True,
                "realized_pl_eur": 0.0,
                "realized_pl_pct": None,
                "broker": (row.get("broker") or "Crypto Wallet").strip(),
                "symbol": (row.get("symbol") or "").strip(),
                "asset_class": (row.get("asset_class") or "Crypto").strip() or "Crypto",
                "sector": (row.get("sector") or "Crypto").strip() or "Crypto",
                "geo": (row.get("geo") or "Global").strip() or "Global",
                "wallet_label": (row.get("wallet_label") or "").strip(),
                "wallet_address": (row.get("wallet_address") or "").strip(),
                "chain": (row.get("chain") or "").strip(),
                "source": (row.get("source") or "crypto_wallet").strip(),
            }
            if market_value > ZERO:
                position["market_value_eur"] = float(market_value)
            positions.append(position)
    return positions


def live_wallet_positions(priced_positions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The wallet's rows after pricing. Only rows read from the wallet file carry a wallet label."""

    return [row for row in priced_positions if "wallet_label" in row]


def crypto_wallet_transaction_start_date() -> date:
    path = CRYPTO_WALLET_TRANSACTIONS_CSV
    if not path.exists():
        return date.today() - timedelta(days=30)
    dates: list[date] = []
    with path.open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            raw = (row.get("created_at") or "").strip()
            if not raw:
                continue
            try:
                dates.append(datetime.fromisoformat(raw.replace("Z", "+00:00")).date())
            except ValueError:
                continue
    return min(dates) if dates else date.today() - timedelta(days=30)


# Coinbase transaction types that pay the holder in coin. They are income, so they
# move the value without adding money; every other transaction is a flow.
CRYPTO_INCOME_TYPES = frozenset(
    {"staking_reward", "inflation_reward", "interest", "earn_payout", "incentives_rewards_payout"}
)


def crypto_event_flow(event: dict[str, Any], price: Decimal | None) -> Decimal:
    """Money that entered (+) or left (-) the wallet with one transaction.

    Buys count at the euros paid and sales at the proceeds, as trades do. A transfer
    without a euro amount counts at the coins' market value that day, so moving coins
    in or out is neither a gain nor a loss. Rewards are income, not a flow.
    """
    if str(event.get("type") or "").lower() in CRYPTO_INCOME_TYPES:
        return ZERO
    quantity = Decimal(str(event.get("quantity") or 0))
    cash = abs(Decimal(str(event.get("cash_eur") or 0)))
    if cash > ZERO:
        return cash if quantity > ZERO else -cash
    if price is not None:
        return quantity * price
    return ZERO


def crypto_wallet_flow_dates() -> set[date]:
    """Days with a wallet transaction: the all-broker history prices each one on its own day."""
    today = date.today()
    return {event["date"] for event in read_crypto_events() if event["date"] <= today}


def crypto_wallet_valuation(
    wallet_positions: list[dict[str, Any]], extra_dates: set[date] | None = None
) -> dict[str, Any]:
    """Wallet value history rebuilt from its transactions, ending on today's snapshot.

    Net contributions are the money that went in and came out (crypto_event_flow), not
    the remaining cost basis: a sale at a gain lowers value and contributions by the
    same proceeds instead of reporting the realised gain as a loss.

    The snapshot can hold coins the transactions do not explain (rewards paid on chain,
    a wallet whose transfers are not tracked), or miss coins they do. That difference
    is booked once, as a flow at market value on the last transaction date, and held
    from then on. Every later point then holds what the snapshot holds, so today's live
    value is compared like for like and the gap does not come back as a move every
    day. The last point's value stays the snapshot value. ``extra_dates`` (the
    all-broker dates this series is merged onto) are priced too, so the merge never
    carries a stale wallet value forward.
    """
    if not wallet_positions:
        return {"series": [], "status": "empty", "symbols": [], "variations": {}}
    today = date.today()
    events = [event for event in read_crypto_events() if event["date"] <= today]
    if not events:
        market_value = sum((Decimal(str(position.get("market_value_eur") or 0)) for position in wallet_positions), ZERO)
        cost_basis = sum((Decimal(str(position.get("cost_basis_eur") or 0)) for position in wallet_positions), ZERO)
        net_contributions = cost_basis if cost_basis > ZERO else market_value
        profit = market_value - net_contributions
        return_pct = profit / net_contributions * Decimal("100") if net_contributions > ZERO else ZERO
        return {
            "series": [
                {
                    "date": today.isoformat(),
                    "market_value": money(market_value),
                    "total_market_value": money(market_value),
                    "net_contributions": money(net_contributions),
                    "total_net_contributions": money(net_contributions),
                    "profit": money(profit),
                    "total_profit": money(profit),
                    "return_pct": float(return_pct.quantize(Decimal("0.01"))),
                    "total_return_pct": float(return_pct.quantize(Decimal("0.01"))),
                    "priced_positions": len(wallet_positions),
                    "unpriced_positions": 0,
                    "msci_return_pct": 0.0,
                    "xeon_return_pct": 0.0,
                    "inflation_return_pct": 0.0,
                }
            ],
            "status": "crypto_wallet_snapshot",
            "symbols": sorted({str(position.get("symbol") or "") for position in wallet_positions if position.get("symbol")}),
            "variations": {"1d": {"amount": 0.0, "pct": 0.0, "past_date": today.isoformat()}, "1w": {"amount": 0.0, "pct": 0.0, "past_date": today.isoformat()}, "1m": {"amount": 0.0, "pct": 0.0, "past_date": today.isoformat()}},
        }

    start = events[0]["date"]
    dates = sorted(
        valuation_date_grid(start, today, {event["date"] for event in events})
        | {day for day in (extra_dates or ()) if start <= day <= today}
    )

    # Today's snapshot per asset (one asset can sit in several wallets) and the unit
    # price it implies, which values today's point so it equals the snapshot.
    snapshot_quantities: dict[str, Decimal] = {}
    snapshot_values: dict[str, Decimal] = {}
    valued_quantities: dict[str, Decimal] = {}
    for position in wallet_positions:
        asset = str(position.get("asset") or "").upper()
        quantity = Decimal(str(position.get("quantity") or 0))
        value = Decimal(str(position.get("market_value_eur") or 0))
        snapshot_quantities[asset] = snapshot_quantities.get(asset, ZERO) + quantity
        if value > ZERO:
            snapshot_values[asset] = snapshot_values.get(asset, ZERO) + value
            valued_quantities[asset] = valued_quantities.get(asset, ZERO) + quantity
    snapshot_prices = {
        asset: value / valued_quantities[asset]
        for asset, value in snapshot_values.items()
        if valued_quantities.get(asset, ZERO) > ZERO
    }

    histories = {
        asset: fetch_crypto_eur_history(asset, start, today, refresh=False)
        for asset in {"BTC", "ETH", "TON", "USDC"} & ({event["asset"] for event in events} | set(snapshot_quantities))
    }

    def unit_price(asset: str, day: date) -> Decimal | None:
        if day == today and asset in snapshot_prices:
            return snapshot_prices[asset]
        price = previous_price((histories.get(asset) or {}).get("prices", {}), day)
        return Decimal(str(price)) if price is not None else None

    rebuilt: dict[str, Decimal] = {}
    for event in events:
        rebuilt[event["asset"]] = rebuilt.get(event["asset"], ZERO) + event["quantity"]
    gap = {
        asset: snapshot_quantities.get(asset, ZERO) - max(rebuilt.get(asset, ZERO), ZERO)
        for asset in set(snapshot_quantities) | set(rebuilt)
    }
    gap = {asset: quantity for asset, quantity in gap.items() if quantity != ZERO}
    gap_date = events[-1]["date"]

    # Fetch MSCI World prices for comparison
    msci_prices = {}
    # Both exchanges quote the accumulating ETF in EUR; URTH trades in USD
    # and must not be compared directly with EUR portfolio valuations.
    for sym in ["SWDA.MI", "EUNL.DE"]:
        h = fetch_history(sym, start, today, refresh=False)
        if h and h.get("status") == "priced" and h.get("prices"):
            msci_prices = h["prices"]
            break

    p0 = None
    if msci_prices:
        p0 = previous_price(msci_prices, start)
        if p0 is None:
            sorted_msci_dates = sorted(msci_prices.keys())
            if sorted_msci_dates:
                p0 = msci_prices[sorted_msci_dates[0]]

    # Fetch XEON prices for comparison
    xeon_prices = {}
    h_xeon = fetch_history("XEON.DE", start, today, refresh=False)
    if h_xeon and h_xeon.get("status") == "priced" and h_xeon.get("prices"):
        xeon_prices = h_xeon["prices"]

    xeon_p0 = None
    if xeon_prices:
        xeon_p0 = previous_price(xeon_prices, start)
        if xeon_p0 is None:
            sorted_xeon_dates = sorted(xeon_prices.keys())
            if sorted_xeon_dates:
                xeon_p0 = xeon_prices[sorted_xeon_dates[0]]

    # Load CPI data for inflation comparison
    cpi_data = fetch_eurostat_cpi()
    
    def get_cpi_value(d: date) -> float | None:
        if not cpi_data:
            return None
        label = f"{d.year:04d}-{d.month:02d}"
        if label in cpi_data:
            return cpi_data[label]
        sorted_labels = sorted(cpi_data.keys())
        best_val = None
        for l in sorted_labels:
            if l <= label:
                best_val = cpi_data[l]
            else:
                break
        if best_val is not None:
            return best_val
        return cpi_data[sorted_labels[-1]] if sorted_labels else None

    start_cpi = get_cpi_value(start)

    holdings: dict[str, Decimal] = {}
    # What a coin is worth on a day without a price: its average cost, or for coins the
    # transactions do not explain, the snapshot value.
    book_values: dict[str, Decimal] = {}

    def value_holdings(day: date) -> tuple[Decimal, int, int]:
        value = ZERO
        priced = unpriced = 0
        for asset, quantity in holdings.items():
            if quantity <= ZERO:
                continue
            price = unit_price(asset, day)
            if price is None:
                unpriced += 1
                value += book_values.get(asset, ZERO)
            else:
                priced += 1
                value += quantity * price
        return value, priced, unpriced

    net_contributions = ZERO
    gap_booked = False
    event_index = 0
    series = []
    for point_date in dates:
        while event_index < len(events) and events[event_index]["date"] <= point_date:
            event = events[event_index]
            asset = event["asset"]
            quantity = event["quantity"]
            cash_eur = event["cash_eur"]
            net_contributions += crypto_event_flow(event, unit_price(asset, event["date"]))
            holdings[asset] = holdings.get(asset, ZERO) + quantity
            if cash_eur > ZERO and quantity > ZERO:
                book_values[asset] = book_values.get(asset, ZERO) + cash_eur
            elif quantity < ZERO:
                previous_quantity = holdings.get(asset, ZERO) - quantity
                if previous_quantity > ZERO:
                    previous_cost = book_values.get(asset, ZERO)
                    removed_cost = min(previous_cost, previous_cost * abs(quantity) / previous_quantity)
                    book_values[asset] = max(ZERO, previous_cost - removed_cost)
            event_index += 1

        if not gap_booked and point_date >= gap_date:
            # The flow is exactly the value the difference adds on that day, so booking
            # it moves value and contributions together and is not a return.
            value_before, _, _ = value_holdings(point_date)
            for asset, quantity in gap.items():
                held = max(holdings.get(asset, ZERO), ZERO)
                if quantity > ZERO:
                    book_values[asset] = book_values.get(asset, ZERO) + quantity * snapshot_prices.get(asset, ZERO)
                elif held > ZERO:
                    book_values[asset] = book_values.get(asset, ZERO) * (held + quantity) / held
                holdings[asset] = held + quantity
            value_after, _, _ = value_holdings(point_date)
            net_contributions += value_after - value_before
            gap_booked = True

        market_value, priced, unpriced = value_holdings(point_date)
        profit = market_value - net_contributions
        return_pct = profit / net_contributions * Decimal("100") if net_contributions > ZERO else ZERO
        msci_return = 0.0
        if p0 and p0 > 0:
            price_t = previous_price(msci_prices, point_date)
            if price_t is not None:
                msci_return = float((Decimal(str(price_t)) - Decimal(str(p0))) / Decimal(str(p0)) * 100)

        xeon_return = 0.0
        if xeon_p0 and xeon_p0 > 0:
            price_t = previous_price(xeon_prices, point_date)
            if price_t is not None:
                xeon_return = float((Decimal(str(price_t)) - Decimal(str(xeon_p0))) / Decimal(str(xeon_p0)) * 100)

        inflation_return = 0.0
        if start_cpi and start_cpi > 0:
            cpi_t = get_cpi_value(point_date)
            if cpi_t:
                inflation_return = float((Decimal(str(cpi_t)) - Decimal(str(start_cpi))) / Decimal(str(start_cpi)) * 100)
        else:
            days_since_start = (point_date - start).days
            inflation_return = float(((Decimal("1.02") ** (Decimal(str(days_since_start)) / Decimal("365.25"))) - 1) * 100)

        series.append(
            {
                "date": point_date.isoformat(),
                "market_value": money(market_value),
                "total_market_value": money(market_value),
                "net_contributions": money(net_contributions),
                "total_net_contributions": money(net_contributions),
                "profit": money(profit),
                "total_profit": money(profit),
                "return_pct": float(return_pct.quantize(Decimal("0.01"))),
                "total_return_pct": float(return_pct.quantize(Decimal("0.01"))),
                "priced_positions": priced,
                "unpriced_positions": unpriced,
                "msci_return_pct": round(msci_return, 2),
                "xeon_return_pct": round(xeon_return, 2),
                "inflation_return_pct": round(inflation_return, 2),
            }
        )

    return {
        "series": series,
        "status": "crypto_wallet_reconstructed",
        "symbols": sorted({str(position.get("symbol") or "") for position in wallet_positions if position.get("symbol")}),
        "variations": calculate_variations(series),
    }


def merge_crypto_wallet_series(valuation: dict[str, Any], crypto: dict[str, Any]) -> dict[str, Any]:
    """Add the crypto wallet to the all-broker history.

    Open positions (and so the headline value) include the wallet, so the history,
    profit and contributions must too, or the latest point disagrees with the
    headline by exactly the wallet's value. Crypto is not equity: equity_* fields
    stay untouched. Wallet points are carried forward onto the main series dates.
    """
    crypto_points = crypto.get("series") or []
    if not crypto_points:
        return valuation
    keys = ("market_value", "net_contributions", "profit", "total_market_value", "total_net_contributions", "total_profit")
    merged = []
    index = -1
    for point in valuation["series"]:
        while index + 1 < len(crypto_points) and crypto_points[index + 1]["date"] <= point["date"]:
            index += 1
        if index < 0:
            merged.append(point)
            continue
        wallet = crypto_points[index]
        row = dict(point)
        for key in keys:
            row[key] = money(Decimal(str(point.get(key) or 0)) + Decimal(str(wallet.get(key) or 0)))
        row["priced_positions"] = int(point.get("priced_positions") or 0) + int(wallet.get("priced_positions") or 0)
        row["unpriced_positions"] = int(point.get("unpriced_positions") or 0) + int(wallet.get("unpriced_positions") or 0)
        for value_key, contribution_key, pct_key in (
            ("market_value", "net_contributions", "return_pct"),
            ("total_market_value", "total_net_contributions", "total_return_pct"),
        ):
            contributions = Decimal(str(row[contribution_key]))
            profit = Decimal(str(row[value_key])) - contributions
            row[pct_key] = float((profit / contributions * Decimal("100")).quantize(Decimal("0.01"))) if contributions > ZERO else 0.0
        merged.append(row)
    return {**valuation, "series": merged, "variations": calculate_variations(merged)}


def crypto_wallet_contributions(wallet_positions: list[dict[str, Any]]) -> dict[str, Any]:
    net = sum((Decimal(str(position.get("cost_basis_eur") or 0)) for position in wallet_positions), ZERO)
    if net <= ZERO:
        net = sum((Decimal(str(position.get("market_value_eur") or 0)) for position in wallet_positions), ZERO)
    return {
        "total_buys_eur": money(net),
        "total_sells_eur": 0.0,
        "net_eur": money(net),
        "by_broker": [
            {
                "broker": "Crypto Wallet",
                "buys_eur": money(net),
                "sells_eur": 0.0,
                "net_eur": money(net),
                "share_pct": 100.0 if net > ZERO else None,
            }
        ],
        "by_date": [
            {
                "date": crypto_wallet_transaction_start_date().isoformat(),
                "buys_eur": money(net),
                "sells_eur": 0.0,
                "net_eur": money(net),
            }
        ]
        if net > ZERO
        else [],
    }


def parse_binance_time(value: str) -> date:
    raw = (value or "").strip()
    for fmt in ("%y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return date.today()


def latest_binance_transaction_history() -> Path | None:
    if not SETTINGS.scan_downloads:
        return None
    files = sorted(Path.home().joinpath("Downloads").glob("Binance-Transaction-History-*.csv"))
    return files[-1] if files else None


def read_crypto_events() -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    if CRYPTO_WALLET_TRANSACTIONS_CSV.exists():
        with CRYPTO_WALLET_TRANSACTIONS_CSV.open(newline="", encoding="utf-8-sig") as handle:
            for row in csv.DictReader(handle):
                if (row.get("person") or PRIMARY_PORTFOLIO_ID).strip().lower() != PRIMARY_PORTFOLIO_ID:
                    continue
                asset = (row.get("asset") or "").strip().upper()
                quantity = parse_decimal(row.get("quantity"))
                native = parse_decimal(row.get("native_amount"))
                if not asset or quantity == ZERO:
                    continue
                try:
                    event_date = datetime.fromisoformat((row.get("created_at") or "").replace("Z", "+00:00")).date()
                except ValueError:
                    continue
                events.append(
                    {
                        "date": event_date,
                        "asset": asset,
                        "quantity": quantity,
                        "cash_eur": native,
                        "type": (row.get("type") or "").strip().lower(),
                        "source": "coinbase_account",
                    }
                )

    binance_file = latest_binance_transaction_history()
    if binance_file:
        rows: list[dict[str, str]] = []
        with binance_file.open(newline="", encoding="utf-8-sig") as handle:
            rows = [{key: (value or "").strip() for key, value in row.items()} for row in csv.DictReader(handle)]
        used_targets: set[int] = set()
        for index, row in enumerate(rows):
            if row.get("Operation") != "Binance Convert" or row.get("Coin") != "EUR":
                continue
            eur_spend = abs(parse_decimal(row.get("Change")))
            if eur_spend <= ZERO:
                continue
            target_index = None
            for candidate_index in (index - 1, index + 1, index - 2, index + 2):
                if candidate_index < 0 or candidate_index >= len(rows) or candidate_index in used_targets:
                    continue
                candidate = rows[candidate_index]
                coin = (candidate.get("Coin") or "").strip().upper()
                if candidate.get("Operation") == "Binance Convert" and coin and coin != "EUR" and parse_decimal(candidate.get("Change")) > ZERO:
                    target_index = candidate_index
                    break
            if target_index is None:
                continue
            used_targets.add(target_index)
            target = rows[target_index]
            events.append(
                {
                    "date": parse_binance_time(target.get("Time") or row.get("Time") or ""),
                    "asset": (target.get("Coin") or "").strip().upper(),
                    "quantity": parse_decimal(target.get("Change")),
                    "cash_eur": eur_spend,
                    "type": "buy",
                    "source": "binance_convert",
                }
            )
    return sorted(events, key=lambda item: item["date"])


def flow_adjusted_growth(previous_value: float, current_value: float, flow: float) -> float | None:
    """Growth of one interval with an external flow; twin of flowAdjustedGrowth in static/app.js.

    Money added during the interval counts for half of it (Modified Dietz). When the
    flow dwarfs the balance already there, it is treated as invested at the start.
    """
    if not previous_value > 0:
        return None
    if flow > previous_value * 5:
        return current_value / (previous_value + flow)
    capital = previous_value + flow / 2
    if not capital > 0:
        return (current_value - flow) / previous_value
    return 1 + (current_value - previous_value - flow) / capital


def time_weighted_growth(
    points: list[dict[str, Any]], value_key: str, contribution_key: str, profit_key: str | None = None
) -> list[float] | None:
    """Cumulative flow-adjusted growth at each point (1.0 at the first), as the browser's value chart chains it.

    Contributions missing from a point are derived as value minus profit when a
    profit key is given. None when a point lacks a figure.
    """

    def contributions(entry: dict[str, Any]) -> float:
        if entry.get(contribution_key) is None and profit_key is not None:
            return float(entry[value_key]) - float(entry[profit_key])
        return float(entry[contribution_key])

    growth = 1.0
    steps = [growth] if points else []
    for previous, current in pairwise(points):
        try:
            previous_value = float(previous[value_key])
            current_value = float(current[value_key])
            flow = contributions(current) - contributions(previous)
        except (KeyError, TypeError, ValueError):
            return None
        previous_priced = int(previous.get("priced_positions") or 0)
        current_priced = int(current.get("priced_positions") or 0)
        previous_holdings = previous_priced + int(previous.get("unpriced_positions") or 0)
        current_holdings = current_priced + int(current.get("unpriced_positions") or 0)
        factor = flow_adjusted_growth(previous_value, current_value, flow)
        # A change in quote coverage (not in holdings) is not a return.
        if not (previous_holdings == current_holdings and previous_priced != current_priced) and factor is not None and math.isfinite(factor) and factor >= 0:
            growth *= factor
        steps.append(growth)
    return steps


def time_weighted_return_pct(
    points: list[dict[str, Any]], value_key: str, contribution_key: str, profit_key: str | None = None
) -> float | None:
    """Chain flow-adjusted growth across points, as the browser's value chart does."""

    steps = time_weighted_growth(points, value_key, contribution_key, profit_key)
    if steps is None:
        return None
    return ((steps[-1] if steps else 1.0) - 1) * 100


def calculate_variations(series: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    if not series:
        return {
            "1d": {"amount": 0.0, "pct": 0.0, "msci_pct": None, "vs_msci_pct": None, "past_date": None},
            "1w": {"amount": 0.0, "pct": 0.0, "msci_pct": None, "vs_msci_pct": None, "past_date": None},
            "1m": {"amount": 0.0, "pct": 0.0, "msci_pct": None, "vs_msci_pct": None, "past_date": None},
        }
    latest = series[-1]
    latest_date = date.fromisoformat(latest["date"])

    def find_entry_for_date(target: date):
        best_entry = None
        for entry in series:
            entry_date = date.fromisoformat(entry["date"])
            if entry_date <= target:
                best_entry = entry
            else:
                break
        return best_entry

    variations = {}
    for key, target_date in {
        "1d": latest_date - timedelta(days=1),
        "1w": latest_date - timedelta(days=7),
        # A calendar month, as the 1M period button measures it (monthsBefore in app.js).
        "1m": months_before(latest_date, 1),
    }.items():
        past = find_entry_for_date(target_date)
        if past and past["date"] != latest["date"]:
            # Percentages are time-weighted so money added or withdrawn in the
            # window is not reported as performance; amounts are profit changes.
            window = [entry for entry in series if past["date"] <= entry["date"] <= latest["date"]]
            amount = latest["profit"] - past["profit"]
            pct_val = time_weighted_return_pct(window, "market_value", "net_contributions", "profit") or 0.0
            total_pct = time_weighted_return_pct(window, "total_market_value", "total_net_contributions", "total_profit")
            total_amount = (
                latest["total_profit"] - past["total_profit"]
                if latest.get("total_profit") is not None and past.get("total_profit") is not None
                else None
            )
            msci_pct = benchmark_delta(latest, past, "msci")
            variations[key] = {
                "amount": round(amount, 2),
                "pct": round(pct_val, 2),
                "total_amount": round(total_amount, 2) if total_amount is not None else None,
                "total_pct": round(total_pct, 2) if total_pct is not None else None,
                "msci_pct": round(msci_pct, 2) if msci_pct is not None else None,
                "vs_msci_pct": round(float(pct_val) - msci_pct, 2) if msci_pct is not None else None,
                "total_vs_msci_pct": (
                    round(total_pct - msci_pct, 2) if msci_pct is not None and total_pct is not None else None
                ),
                "past_date": past["date"],
            }
        else:
            variations[key] = {"amount": 0.0, "pct": 0.0, "msci_pct": None, "vs_msci_pct": None, "past_date": latest["date"]}
    return variations


def exposure_key(asset_name: str, isin: str) -> str:
    normalized_isin = (isin or "").strip().upper()
    if normalized_isin:
        return f"isin:{normalized_isin}"
    return f"asset:{(asset_name or '').strip().casefold()}"


def exposure_row_item(row: dict[str, Any], default_asset_name: str = "", default_isin: str = "") -> dict[str, Any] | None:
    asset_name = (row.get("asset_name") or default_asset_name).strip()
    isin = (row.get("isin") or default_isin).strip().upper()
    if not asset_name and not isin:
        return None
    weight = parse_decimal(row.get("weight_pct"))
    if weight <= ZERO:
        return None
    return {
        "asset_name": asset_name,
        "isin": isin,
        "holding_name": (row.get("holding_name") or asset_name or isin).strip(),
        "holding_ticker": (row.get("holding_ticker") or "").strip(),
        "weight_pct": weight,
        "sector": (row.get("sector") or "Unclassified").strip() or "Unclassified",
        "geo": (row.get("geo") or "Unclassified").strip() or "Unclassified",
        "asset_class": (row.get("asset_class") or "Equity").strip() or "Equity",
    }


def load_berkshire_lookthrough_rows() -> list[dict[str, Any]]:
    if not BERKSHIRE_HOLDINGS_CSV.exists():
        return []
    rows: list[dict[str, Any]] = []
    with BERKSHIRE_HOLDINGS_CSV.open(newline="", encoding="utf-8-sig") as handle:
        for raw in csv.DictReader(handle):
            item = exposure_row_item(raw, "Berkshire Hathaway (B)", BERKSHIRE_ISIN)
            if item:
                rows.append(item)
    return rows


def read_berkshire_metadata() -> dict[str, Any]:
    if not BERKSHIRE_HOLDINGS_CSV.exists():
        return {}
    with BERKSHIRE_HOLDINGS_CSV.open(newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.DictReader(handle))
    if not rows:
        return {}
    weight_sum = sum((parse_decimal(row.get("weight_pct")) for row in rows), ZERO)
    first = rows[0]
    # The look-through file is a model: the 13F equities plus assumed cash and
    # operating-business slices. Say how it splits, not only where the 13F part is from.
    split = {"13f": ZERO, "cash": ZERO, "operating": ZERO}
    for row in rows:
        label = str(row.get("asset_class") or "")
        part = "13f" if "13f" in label.casefold() else "cash" if asset_class_group(label) == "Cash" else "operating"
        split[part] += parse_decimal(row.get("weight_pct"))
    return {
        "issuer": "Berkshire Hathaway",
        "status": "official_sec_13f",
        "fetched_at": first.get("filing_date") or "",
        "holdings_url": first.get("source_url") or "",
        "rows": len(rows),
        "weight_sum": str(weight_sum.quantize(Decimal("0.0001")).normalize()),
        "split_pct": {key: float(value.quantize(Decimal("0.01"))) for key, value in split.items()},
        "message": (
            f"Look-through model: {split['13f']:.0f}% SEC 13F-HR public equity holdings "
            f"(report date {first.get('report_date') or 'unknown'}), {split['cash']:.0f}% cash and short-term "
            f"Treasuries, {split['operating']:.0f}% operating businesses. Only the 13F part is disclosed; "
            "the cash and operating-business shares are assumptions."
        ),
    }


def load_proxy_exposure_rows() -> dict[str, list[dict[str, Any]]]:
    if not PROXY_EXPOSURES_CSV.exists():
        return {}
    rows_by_isin: dict[str, list[dict[str, Any]]] = {}
    with PROXY_EXPOSURES_CSV.open(newline="", encoding="utf-8-sig") as handle:
        for raw in csv.DictReader(handle):
            item = exposure_row_item(raw)
            if not item or item["isin"] not in PROXY_ISSUERS:
                continue
            rows_by_isin.setdefault(item["isin"], []).append(item)
            
    # Dynamically copy LU1681045370 (Amundi EM proxy) rows to IE00BKM4GZ66 (Core MSCI EM IMI)
    if "LU1681045370" in rows_by_isin and "IE00BKM4GZ66" in PROXY_ISSUERS:
        rows_by_isin["IE00BKM4GZ66"] = [
            {**row, "asset_name": "Core MSCI EM IMI USD (Acc)", "isin": "IE00BKM4GZ66"}
            for row in rows_by_isin["LU1681045370"]
        ]
        
    # Dynamically copy NL0011683594 (VanEck proxy) rows to IE00BYZ2Y955 (MBB Dynamic International Value Opportunity LA EUR)
    value_isin = "IE00BYZ2Y955"
    value_name = "MBB Dynamic International Value Opportunity LA EUR"
    if "NL0011683594" in rows_by_isin and value_isin in PROXY_ISSUERS:
        rows_by_isin[value_isin] = [
            {**row, "asset_name": value_name, "isin": value_isin}
            for row in rows_by_isin["NL0011683594"]
        ]

    # Dynamically copy/construct rows using MSCI World (IE00B4L5Y983) and S&P 500 (IE00B5BMR087)
    world_isin = "IE00B4L5Y983"
    ms_isin = "IE00B2NLMV86"
    ms_name = "MBB Mediolanum Morgan Stanley Global Selection LHA EUR"
    difesa_isin = "IT0005285157"
    difesa_name = "Eurizon Profilo Flessibile Difesa II"
    flexible_eq_isin = "LU0497415702"
    flexible_eq_name = "Eurizon Flexible Equity Strategy R EUR"

    # Configured funds that reuse existing public exposure compositions.
    anima_isin = "IT0004896715"
    anima_name = "Anima Fondo Trading F"
    fidelity_america_isin = "LU0755218046"
    fidelity_name = "Fidelity America Y acc Eur"
    sp500_isin = "IE00B5BMR087"
    
    if EXPOSURES_CSV.exists() and (
        ms_isin in PROXY_ISSUERS or 
        difesa_isin in PROXY_ISSUERS or 
        flexible_eq_isin in PROXY_ISSUERS or 
        anima_isin in PROXY_ISSUERS or 
        fidelity_america_isin in PROXY_ISSUERS
    ):
        msci_rows = []
        sp500_rows = []
        with EXPOSURES_CSV.open(newline="", encoding="utf-8-sig") as handle:
            for raw in csv.DictReader(handle):
                item = exposure_row_item(raw)
                if item:
                    if item["isin"] == world_isin:
                        msci_rows.append(item)
                    elif item["isin"] == sp500_isin:
                        sp500_rows.append(item)
        
        # Populate Morgan Stanley Global Selection (100% MSCI World)
        if msci_rows and ms_isin in PROXY_ISSUERS:
            rows_by_isin[ms_isin] = [
                {**row, "asset_name": ms_name, "isin": ms_isin}
                for row in msci_rows
            ]

        # Anima Fondo Trading F: 60% MSCI World, 40% Euro Cash / Bonds
        if msci_rows and anima_isin in PROXY_ISSUERS:
            anima_rows = [
                {
                    **row,
                    "asset_name": anima_name,
                    "isin": anima_isin,
                    "weight_pct": row["weight_pct"] * Decimal("0.6")
                }
                for row in msci_rows
            ]
            equity_sum = sum(row["weight_pct"] for row in anima_rows)
            anima_rows.append({
                "asset_name": anima_name,
                "isin": anima_isin,
                "holding_name": "Euro Cash / Bonds",
                "holding_ticker": "",
                "weight_pct": Decimal("100") - equity_sum,
                "sector": "Cash / Money Market",
                "geo": "Eurozone",
                "asset_class": "Cash equivalent",
            })
            rows_by_isin[anima_isin] = anima_rows

        # Fidelity America: 100% S&P 500
        if sp500_rows and fidelity_america_isin in PROXY_ISSUERS:
            sp500_sum = sum(row["weight_pct"] for row in sp500_rows)
            fidelity_rows = []
            accumulated_weight = Decimal("0")
            for i, row in enumerate(sp500_rows):
                if i == len(sp500_rows) - 1:
                    weight = Decimal("100") - accumulated_weight
                else:
                    weight = (row["weight_pct"] * Decimal("100") / sp500_sum).quantize(Decimal("0.000001"))
                    accumulated_weight += weight
                fidelity_rows.append({
                    **row,
                    "asset_name": fidelity_name,
                    "isin": fidelity_america_isin,
                    "weight_pct": weight
                })
            rows_by_isin[fidelity_america_isin] = fidelity_rows
                    # Eurizon Profilo Flessibile Difesa II: 10% MSCI World, 60% Eurozone Gov Bonds, rest Cash
        if msci_rows and difesa_isin in PROXY_ISSUERS:
            difesa_rows = [
                {
                    **row,
                    "asset_name": difesa_name,
                    "isin": difesa_isin,
                    "weight_pct": row["weight_pct"] * Decimal("0.1")
                }
                for row in msci_rows
            ]
            equity_sum = sum(row["weight_pct"] for row in difesa_rows)
            difesa_rows.append({
                "asset_name": difesa_name,
                "isin": difesa_isin,
                "holding_name": "Eurozone Gov Bonds",
                "holding_ticker": "",
                "weight_pct": Decimal("60"),
                "sector": "Fixed Income",
                "geo": "Eurozone",
                "asset_class": "Fixed Income",
            })
            difesa_rows.append({
                "asset_name": difesa_name,
                "isin": difesa_isin,
                "holding_name": "Euro Cash / Deposits",
                "holding_ticker": "",
                "weight_pct": Decimal("40") - equity_sum,
                "sector": "Cash / Money Market",
                "geo": "Eurozone",
                "asset_class": "Cash equivalent",
            })
            rows_by_isin[difesa_isin] = difesa_rows
            
        # Eurizon Flexible Equity Strategy: 55% MSCI World, 30% Eurozone Gov Bonds, rest Cash
        if msci_rows and flexible_eq_isin in PROXY_ISSUERS:
            flex_rows = [
                {
                    **row,
                    "asset_name": flexible_eq_name,
                    "isin": flexible_eq_isin,
                    "weight_pct": row["weight_pct"] * Decimal("0.55")
                }
                for row in msci_rows
            ]
            equity_sum = sum(row["weight_pct"] for row in flex_rows)
            flex_rows.append({
                "asset_name": flexible_eq_name,
                "isin": flexible_eq_isin,
                "holding_name": "Eurozone Gov Bonds",
                "holding_ticker": "",
                "weight_pct": Decimal("30"),
                "sector": "Fixed Income",
                "geo": "Eurozone",
                "asset_class": "Fixed Income",
            })
            flex_rows.append({
                "asset_name": flexible_eq_name,
                "isin": flexible_eq_isin,
                "holding_name": "Euro Cash / Deposits",
                "holding_ticker": "",
                "weight_pct": Decimal("70") - equity_sum,
                "sector": "Cash / Money Market",
                "geo": "Eurozone",
                "asset_class": "Cash equivalent",
            })
            rows_by_isin[flexible_eq_isin] = flex_rows

    # Eurizon Obbligazioni Euro High Yield: 80% High Yield Corporate Bonds, 20% Gov Bonds/BOTs
    hy_isin = "IT0001280541"
    hy_name = "Eurizon Obbligazioni Euro High Yield"
    if hy_isin in PROXY_ISSUERS:
        rows_by_isin[hy_isin] = [
            {
                "asset_name": hy_name,
                "isin": hy_isin,
                "holding_name": "Euro Corporate Bonds - Financials",
                "holding_ticker": "",
                "weight_pct": Decimal("30"),
                "sector": "Financials",
                "geo": "Europe",
                "asset_class": "Fixed Income",
            },
            {
                "asset_name": hy_name,
                "isin": hy_isin,
                "holding_name": "Euro Corporate Bonds - Industrials",
                "holding_ticker": "",
                "weight_pct": Decimal("30"),
                "sector": "Industrials",
                "geo": "Europe",
                "asset_class": "Fixed Income",
            },
            {
                "asset_name": hy_name,
                "isin": hy_isin,
                "holding_name": "Euro Corporate Bonds - Utilities",
                "holding_ticker": "",
                "weight_pct": Decimal("20"),
                "sector": "Utilities",
                "geo": "Europe",
                "asset_class": "Fixed Income",
            },
            {
                "asset_name": hy_name,
                "isin": hy_isin,
                "holding_name": "Eurozone Gov Bonds / Short-term debt",
                "holding_ticker": "",
                "weight_pct": Decimal("20"),
                "sector": "Cash / Money Market",
                "geo": "Eurozone",
                "asset_class": "Cash equivalent",
            },
        ]

    # Eurizon Riserva 2 Anni Classe A: 70% Short-term Eurozone Gov Bonds, 30% Cash/Deposits
    riserva_isin = "IT0005104424"
    riserva_name = "Eurizon Riserva 2 Anni Classe A"
    if riserva_isin in PROXY_ISSUERS:
        rows_by_isin[riserva_isin] = [
            {
                "asset_name": riserva_name,
                "isin": riserva_isin,
                "holding_name": "Eurozone Short-term Government Bonds",
                "holding_ticker": "",
                "weight_pct": Decimal("70"),
                "sector": "Fixed Income",
                "geo": "Eurozone",
                "asset_class": "Fixed Income",
            },
            {
                "asset_name": riserva_name,
                "isin": riserva_isin,
                "holding_name": "Euro Cash / Deposits",
                "holding_ticker": "",
                "weight_pct": Decimal("30"),
                "sector": "Cash / Money Market",
                "geo": "Eurozone",
                "asset_class": "Cash equivalent",
            },
        ]

    # Dynamically construct mock PIR-compliant rows for IT0001019329 (SMFI - Mediolanum Flessibile Futuro Italia LA PIR Acc EUR)
    pir_isin = "IT0001019329"
    pir_name = "SMFI - Mediolanum Flessibile Futuro Italia LA PIR Acc EUR"
    if pir_isin in PROXY_ISSUERS:
        rows_by_isin[pir_isin] = [
            {
                "asset_name": pir_name,
                "isin": pir_isin,
                "holding_name": "Enel Spa",
                "holding_ticker": "ENEL.MI",
                "weight_pct": Decimal("15"),
                "sector": "Utilities",
                "geo": "Italy",
                "asset_class": "Equity",
            },
            {
                "asset_name": pir_name,
                "isin": pir_isin,
                "holding_name": "Intesa Sanpaolo Spa",
                "holding_ticker": "ISP.MI",
                "weight_pct": Decimal("15"),
                "sector": "Financials",
                "geo": "Italy",
                "asset_class": "Equity",
            },
            {
                "asset_name": pir_name,
                "isin": pir_isin,
                "holding_name": "UniCredit Spa",
                "holding_ticker": "UCG.MI",
                "weight_pct": Decimal("15"),
                "sector": "Financials",
                "geo": "Italy",
                "asset_class": "Equity",
            },
            {
                "asset_name": pir_name,
                "isin": pir_isin,
                "holding_name": "Ferrari N.V.",
                "holding_ticker": "RACE.MI",
                "weight_pct": Decimal("10"),
                "sector": "Consumer Discretionary",
                "geo": "Italy",
                "asset_class": "Equity",
            },
            {
                "asset_name": pir_name,
                "isin": pir_isin,
                "holding_name": "Stellantis N.V.",
                "holding_ticker": "STLAM.MI",
                "weight_pct": Decimal("10"),
                "sector": "Consumer Discretionary",
                "geo": "Italy",
                "asset_class": "Equity",
            },
            {
                "asset_name": pir_name,
                "isin": pir_isin,
                "holding_name": "Nexi S.p.A.",
                "holding_ticker": "NEXI.MI",
                "weight_pct": Decimal("5"),
                "sector": "Financials",
                "geo": "Italy",
                "asset_class": "Equity",
            },
            {
                "asset_name": pir_name,
                "isin": pir_isin,
                "holding_name": "Italian Gov Bonds",
                "holding_ticker": "",
                "weight_pct": Decimal("30"),
                "sector": "Cash / Money Market",
                "geo": "Italy",
                "asset_class": "Cash equivalent",
            },
        ]

    # JPM Europe Equity (I and C)
    jpm_eur_i_isin = "LU2146152231"
    jpm_eur_i_name = "JPM Europe Equity I acc EUR"
    jpm_eur_c_isin = "LU0129441100"
    jpm_eur_c_name = "JPM Europe Equity C acc EUR"
    jpm_europe_constituents = [
        {"holding_name": "ASML Holding NV", "holding_ticker": "ASML.AS", "weight_pct": Decimal("15"), "sector": "Information Technology", "geo": "Europe", "asset_class": "Equity"},
        {"holding_name": "Novo Nordisk A/S", "holding_ticker": "NOVO-B.CO", "weight_pct": Decimal("15"), "sector": "Health Care", "geo": "Europe", "asset_class": "Equity"},
        {"holding_name": "Nestle SA", "holding_ticker": "NESN.SW", "weight_pct": Decimal("15"), "sector": "Consumer Staples", "geo": "Europe", "asset_class": "Equity"},
        {"holding_name": "Roche Holding AG", "holding_ticker": "ROG.SW", "weight_pct": Decimal("10"), "sector": "Health Care", "geo": "Europe", "asset_class": "Equity"},
        {"holding_name": "Novartis AG", "holding_ticker": "NOVN.SW", "weight_pct": Decimal("10"), "sector": "Health Care", "geo": "Europe", "asset_class": "Equity"},
        {"holding_name": "LVMH Moet Hennessy Louis Vuitton SE", "holding_ticker": "MC.PA", "weight_pct": Decimal("10"), "sector": "Consumer Discretionary", "geo": "Europe", "asset_class": "Equity"},
        {"holding_name": "AstraZeneca PLC", "holding_ticker": "AZN.L", "weight_pct": Decimal("10"), "sector": "Health Care", "geo": "Europe", "asset_class": "Equity"},
        {"holding_name": "Shell PLC", "holding_ticker": "SHEL.L", "weight_pct": Decimal("10"), "sector": "Energy", "geo": "Europe", "asset_class": "Equity"},
        {"holding_name": "SAP SE", "holding_ticker": "SAP.DE", "weight_pct": Decimal("5"), "sector": "Information Technology", "geo": "Europe", "asset_class": "Equity"},
    ]
    if jpm_eur_i_isin in PROXY_ISSUERS:
        rows_by_isin[jpm_eur_i_isin] = [
            {**const, "asset_name": jpm_eur_i_name, "isin": jpm_eur_i_isin}
            for const in jpm_europe_constituents
        ]
    if jpm_eur_c_isin in PROXY_ISSUERS:
        rows_by_isin[jpm_eur_c_isin] = [
            {**const, "asset_name": jpm_eur_c_name, "isin": jpm_eur_c_isin}
            for const in jpm_europe_constituents
        ]

    # Franklin Biotechnology
    franklin_biotech_isin = "LU0109394709"
    franklin_biotech_name = "Franklin Biotechnology Discv A acc USD"
    if franklin_biotech_isin in PROXY_ISSUERS:
        rows_by_isin[franklin_biotech_isin] = [
            {"asset_name": franklin_biotech_name, "isin": franklin_biotech_isin, "holding_name": "Amgen Inc.", "holding_ticker": "AMGN", "weight_pct": Decimal("20"), "sector": "Health Care", "geo": "United States", "asset_class": "Equity"},
            {"asset_name": franklin_biotech_name, "isin": franklin_biotech_isin, "holding_name": "Gilead Sciences Inc.", "holding_ticker": "GILD", "weight_pct": Decimal("20"), "sector": "Health Care", "geo": "United States", "asset_class": "Equity"},
            {"asset_name": franklin_biotech_name, "isin": franklin_biotech_isin, "holding_name": "Regeneron Pharmaceuticals Inc.", "holding_ticker": "REGN", "weight_pct": Decimal("20"), "sector": "Health Care", "geo": "United States", "asset_class": "Equity"},
            {"asset_name": franklin_biotech_name, "isin": franklin_biotech_isin, "holding_name": "Vertex Pharmaceuticals Inc.", "holding_ticker": "VRTX", "weight_pct": Decimal("20"), "sector": "Health Care", "geo": "United States", "asset_class": "Equity"},
            {"asset_name": franklin_biotech_name, "isin": franklin_biotech_isin, "holding_name": "Moderna Inc.", "holding_ticker": "MRNA", "weight_pct": Decimal("20"), "sector": "Health Care", "geo": "United States", "asset_class": "Equity"},
        ]

    # Templeton Global Bond
    templeton_bond_isin = "LU0195953079"
    templeton_bond_name = "Templeton Global Bond I acc EUR"
    if templeton_bond_isin in PROXY_ISSUERS:
        rows_by_isin[templeton_bond_isin] = [
            {"asset_name": templeton_bond_name, "isin": templeton_bond_isin, "holding_name": "US Government Bonds", "holding_ticker": "", "weight_pct": Decimal("40"), "sector": "Fixed Income", "geo": "United States", "asset_class": "Fixed Income"},
            {"asset_name": templeton_bond_name, "isin": templeton_bond_isin, "holding_name": "Eurozone Government Bonds", "holding_ticker": "", "weight_pct": Decimal("40"), "sector": "Fixed Income", "geo": "Eurozone", "asset_class": "Fixed Income"},
            {"asset_name": templeton_bond_name, "isin": templeton_bond_isin, "holding_name": "Japan Government Bonds", "holding_ticker": "", "weight_pct": Decimal("20"), "sector": "Fixed Income", "geo": "Japan", "asset_class": "Fixed Income"},
        ]

    # Schroder ISF Italian Equity
    schroder_italy_isin = "LU0106239527"
    schroder_italy_name = "Schroder ISF Italian Equity C acc Eur"
    if schroder_italy_isin in PROXY_ISSUERS:
        rows_by_isin[schroder_italy_isin] = [
            {"asset_name": schroder_italy_name, "isin": schroder_italy_isin, "holding_name": "Enel Spa", "holding_ticker": "ENEL.MI", "weight_pct": Decimal("20"), "sector": "Utilities", "geo": "Italy", "asset_class": "Equity"},
            {"asset_name": schroder_italy_name, "isin": schroder_italy_isin, "holding_name": "Intesa Sanpaolo Spa", "holding_ticker": "ISP.MI", "weight_pct": Decimal("20"), "sector": "Financials", "geo": "Italy", "asset_class": "Equity"},
            {"asset_name": schroder_italy_name, "isin": schroder_italy_isin, "holding_name": "UniCredit Spa", "holding_ticker": "UCG.MI", "weight_pct": Decimal("20"), "sector": "Financials", "geo": "Italy", "asset_class": "Equity"},
            {"asset_name": schroder_italy_name, "isin": schroder_italy_isin, "holding_name": "Ferrari N.V.", "holding_ticker": "RACE.MI", "weight_pct": Decimal("15"), "sector": "Consumer Discretionary", "geo": "Italy", "asset_class": "Equity"},
            {"asset_name": schroder_italy_name, "isin": schroder_italy_isin, "holding_name": "Stellantis N.V.", "holding_ticker": "STLAM.MI", "weight_pct": Decimal("15"), "sector": "Consumer Discretionary", "geo": "Italy", "asset_class": "Equity"},
            {"asset_name": schroder_italy_name, "isin": schroder_italy_isin, "holding_name": "Nexi S.p.A.", "holding_ticker": "NEXI.MI", "weight_pct": Decimal("10"), "sector": "Financials", "geo": "Italy", "asset_class": "Equity"},
        ]

    return rows_by_isin


def read_proxy_metadata() -> dict[str, dict[str, Any]]:
    rows_by_isin = load_proxy_exposure_rows()
    if not rows_by_isin:
        return {}
    try:
        fetched_at = datetime.fromtimestamp(PROXY_EXPOSURES_CSV.stat().st_mtime).isoformat(timespec="seconds")
    except OSError:
        fetched_at = ""
    metadata: dict[str, dict[str, Any]] = {}
    for isin, rows in rows_by_isin.items():
        weight_sum = sum((row["weight_pct"] for row in rows), ZERO)
        metadata[isin] = {
            "issuer": PROXY_ISSUERS.get(isin, ""),
            "status": "proxy_exposure",
            "fetched_at": fetched_at,
            "holdings_url": PROXY_SOURCE_URLS.get(isin) or configured_path_label(PROXY_EXPOSURES_CSV),
            "rows": len(rows),
            "weight_sum": str(weight_sum.quantize(Decimal("0.0001")).normalize()),
            "message": PROXY_MESSAGES.get(isin) or "Non-official proxy composition for visualization; switch to Official only to hide it.",
        }
    return metadata


def read_exposures(berkshire_mode: str = "stock", proxy_mode: str = "off") -> dict[str, list[dict[str, Any]]]:
    exposures: dict[str, list[dict[str, Any]]] = {}
    documents = read_etf_documents() if proxy_mode == "on" else {}

    # Private look-through rows are optional. Public Berkshire and proxy data must
    # remain available on a clean installation with no asset_exposures.csv.
    if EXPOSURES_CSV.exists():
        with EXPOSURES_CSV.open(newline="", encoding="utf-8-sig") as handle:
            for row in csv.DictReader(handle):
                item = exposure_row_item(row)
                if not item:
                    continue
                asset_name = item["asset_name"]
                isin = item["isin"]
                exposures.setdefault(exposure_key(asset_name, isin), []).append(item)
                if asset_name and isin:
                    exposures.setdefault(exposure_key(asset_name, ""), []).append(item)

    # Public issuer snapshots fill missing funds without replacing private rows.
    for isin, document in read_bundled_fund_holdings().items():
        key = exposure_key("", isin)
        if key not in exposures:
            rows = [exposure_row_item(row) for row in document.get("holdings", [])]
            exposures[key] = [row for row in rows if row]

    if berkshire_mode == "lookthrough":
        rows = load_berkshire_lookthrough_rows()
        if rows:
            exposures[exposure_key("Berkshire Hathaway (B)", BERKSHIRE_ISIN)] = rows
            exposures[exposure_key("Berkshire Hathaway (B)", "")] = rows
    if proxy_mode == "on":
        for isin, rows in load_proxy_exposure_rows().items():
            if not rows:
                continue
            if exposure_key("", isin) in exposures and is_full_official_composition(documents.get(isin)):
                continue
            asset_name = rows[0]["asset_name"]
            exposures[exposure_key(asset_name, isin)] = rows
            exposures[exposure_key(asset_name, "")] = rows
    return exposures


def determine_asset_type_from_class(asset_class: str) -> str:
    ac = (asset_class or "").lower()
    if ac in ["single share", "equities", "equity"]:
        return "STOCK"
    if ac in ["cash", "cash equivalent", "cash collateral and margins", "currency", "fx"]:
        return "CUR"
    if ac in ["etf", "etf underlying", "commodity", "commodities", "gold"]:
        return "ETF"
    return "STOCK"


def determine_asset_type(asset: str, isin: str, symbol: str, broker: str, exposures: dict) -> str:
    asset_lower = asset.lower()
    broker_lower = (broker or "").lower()
    symbol_str = (symbol or "")
    
    # 1. Currency / Crypto
    if (
        broker_lower == "crypto wallet" 
        or symbol_str.endswith("-USD") 
        or asset_lower in ["btc", "eth", "ton", "usdc", "usdt"]
    ):
        return "CUR"
        
    # 2. Check exposures
    key1 = exposure_key(asset, isin)
    key2 = exposure_key(asset, "")
    rows = exposures.get(key1) or exposures.get(key2)
    if rows:
        if all(r.get("asset_class") == "Single share" for r in rows):
            return "STOCK"
        if all(r.get("asset_class") in ["Cash", "Cash equivalent", "Cash Collateral and Margins"] for r in rows):
            return "CUR"
        return "ETF"
            
    # 3. Fallback based on name keywords
    etf_keywords = ["etf", "acc", "dist", "swap", "ucits", "index", "msci", "ftse", "stoxx", "leveraged", "lev"]
    if any(k in asset_lower for k in etf_keywords):
        return "ETF"
        
    return "STOCK"


def is_equity_benchmark_asset(trade: Trade, ref: dict[str, str], mapping: dict[str, str], exposures: dict) -> bool:
    """Classify the invested-equity sleeve; an explicit mapping overrides inference."""
    override = mapping.get("benchmark_class", "").lower()
    if override in {"equity", "other"}:
        return override == "equity"
    name = trade.asset.casefold()
    symbol = ref.get("symbol", "")
    if trade.broker.casefold() == "crypto wallet" or symbol.endswith("-USD"):
        return False
    non_equity_terms = (
        "bond", "obbligaz", "fixed income", "btp", "bot ", "bund", "treasury", "government", "gold", "silver", "commodity",
        "commodit", "money market", "overnight", "cash", "liquidity", "liquidit",
        "xeon", "btc", "bitcoin", "ethereum", "crypto", "certificate", "leveraged",
    )
    if any(term in name for term in non_equity_terms):
        return False
    rows = exposures.get(exposure_key(trade.asset, trade.isin)) or exposures.get(exposure_key(trade.asset, ""))
    if rows:
        equity_classes = {"equity", "equities", "single share", "etf underlying", "proxy etf underlying"}
        total_weight = sum((Decimal(str(row.get("weight_pct") or 0)) for row in rows), ZERO)
        equity_weight = sum(
            (Decimal(str(row.get("weight_pct") or 0)) for row in rows
             if str(row.get("asset_class", "")).casefold() in equity_classes), ZERO
        )
        return total_weight > ZERO and equity_weight / total_weight >= Decimal("0.9")
    # Stock names and ordinary equity funds are included. Unknown fund types are
    # excluded until classified in asset_mappings.csv with benchmark_class.
    fund_terms = ("etf", "ucits", "fund", "acc", "dist", "index", "swap")
    if any(term in name for term in fund_terms):
        equity_terms = ("equity", "equities", "stock", "shares", "msci", "ftse", "s&p", "stoxx", "nasdaq", "all-world")
        return any(term in name for term in equity_terms)
    return bool(trade.isin or symbol)


def read_bundled_fund_holdings() -> dict[str, dict[str, Any]]:
    try:
        payload = json.loads(BUNDLED_FUND_HOLDINGS_JSON.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def read_etf_documents() -> dict[str, dict[str, Any]]:
    documents = {isin: {k: v for k, v in row.items() if k != "holdings"}
                 for isin, row in read_bundled_fund_holdings().items()}
    documents.update(read_private_etf_documents())
    return documents


def read_private_etf_documents() -> dict[str, dict[str, Any]]:
    if not ETF_DOCUMENTS_JSON.exists():
        return {}
    try:
        payload = json.loads(ETF_DOCUMENTS_JSON.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if isinstance(payload, dict) and isinstance(payload.get("funds"), list):
        return {
            str(row.get("isin") or "").strip().upper(): row
            for row in payload["funds"]
            if str(row.get("isin") or "").strip()
        }
    if isinstance(payload, dict):
        return {
            str(isin).strip().upper(): row
            for isin, row in payload.items()
            if isinstance(row, dict) and str(isin).strip()
        }
    return {}


def is_full_official_composition(document: dict[str, Any] | None) -> bool:
    status = str((document or {}).get("status") or "").strip()
    return status in FULL_OFFICIAL_COMPOSITION_STATUSES


def add_distribution_amount(bucket: dict[str, Decimal], key: str, amount: Decimal) -> None:
    bucket[key] = bucket.get(key, ZERO) + amount


def composition_source_label(position: dict[str, Any], is_single_share: bool) -> str:
    if is_single_share:
        return "stock"
    symbol = str(position.get("symbol") or "").strip()
    if symbol:
        return symbol
    asset = str(position.get("asset") or "").strip()
    return asset


HOLDING_NAME_OVERRIDES = {
    # Broker statements name some US listings by ticker (ADR of Novo Nordisk B).
    "NVO": "Novo Nordisk",
    "ADVANCED MICRO DEVICES": "Advanced Micro Devices",
    "ADVANCED MICRO DEVICES INC": "Advanced Micro Devices",
    "ALIBABA GROUP HOLDING": "Alibaba Group",
    "ALIBABA GROUP HOLDING LTD": "Alibaba Group",
    "ALIBABA GROUP HOLDING LTD ADR": "Alibaba Group",
    "ALIBABA GROUP HOLDING-SP ADR": "Alibaba Group",
    "ALPHABET": "Alphabet",
    "ALPHABET INC": "Alphabet",
    "ALPHABET INC CLASS A": "Alphabet",
    "ALPHABET INC CLASS C": "Alphabet",
    "AMAZON.COM": "Amazon.com",
    "AMAZON.COM INC": "Amazon.com",
    "AMERICAN EXPRESS": "American Express",
    "AMERICAN EXPRESS CO": "American Express",
    "APPLE": "Apple",
    "APPLE INC": "Apple",
    "BANK AMERICA": "Bank of America",
    "BANK AMERICA CORP": "Bank of America",
    "BERKSHIRE HATHAWAY": "Berkshire Hathaway",
    "BERKSHIRE HATHAWAY INC CLASS B": "Berkshire Hathaway",
    "BROADCOM": "Broadcom",
    "BROADCOM INC": "Broadcom",
    "CHEVRON": "Chevron",
    "CHEVRON CORPORATION": "Chevron",
    "CHUBB LTD SWITZ": "Chubb",
    "COCA COLA": "Coca-Cola",
    "COCA COLA CO": "Coca-Cola",
    "JPMORGAN CHASE": "JPMorgan Chase",
    "JPMORGAN CHASE & CO": "JPMorgan Chase",
    "KRAFT HEINZ": "Kraft Heinz",
    "KRAFT HEINZ CO": "Kraft Heinz",
    "META PLATFORMS": "Meta Platforms",
    "META PLATFORMS INC": "Meta Platforms",
    "META PLATFORMS INC CLASS A": "Meta Platforms",
    "MICROSOFT": "Microsoft",
    "MICROSOFT CORP": "Microsoft",
    "MOODYS": "Moody's",
    "MOODYS CORP": "Moody's",
    "NVIDIA": "NVIDIA",
    "NVIDIA CORP": "NVIDIA",
    "OCCIDENTAL PETE": "Occidental Petroleum",
    "OCCIDENTAL PETE CORP": "Occidental Petroleum",
    "TAIWAN SEMICONDUCTOR MANUFACTURING": "Taiwan Semiconductor Manufacturing",
    "TAIWAN SEMICONDUCTOR MANUFACTURING CO LTD": "Taiwan Semiconductor Manufacturing",
    "TAIWAN SEMICONDUCTOR MANUFACTURING CO LTD ADR": "Taiwan Semiconductor Manufacturing",
    "TESLA": "Tesla",
    "TESLA INC": "Tesla",
}


LEGAL_SUFFIX_RE = re.compile(
    r"\b("
    r"INC|INCORPORATED|CORP|CORPORATION|CO|COMPANY|LTD|LIMITED|PLC|SA|SE|NV|AG|SPA|"
    r"ORD|ORDINARY SHARES?|COMMON STOCK|REGISTERED SHARES?|REG|ADR|ADS|"
    r"CLASS [A-Z]|CL [A-Z]|[A-Z]-SHS|[A-Z] SHS"
    r")\b\.?",
    flags=re.I,
)


def title_holding_name(value: str) -> str:
    words = []
    acronyms = {"AMD", "ASML", "BP", "BYD", "IBM", "ING", "JPMORGAN", "LVMH", "NVIDIA", "SK", "TSMC"}
    for word in re.split(r"(\s+|&|-)", value.lower()):
        upper = word.upper()
        if upper in acronyms:
            words.append(upper if upper != "JPMORGAN" else "JPMorgan")
        elif word in {" ", "-", "&"} or word.isspace():
            words.append(word)
        elif word:
            words.append(word[:1].upper() + word[1:])
        else:
            words.append(word)
    return "".join(words).strip()


def canonical_holding_name(name: str) -> str:
    raw = re.sub(r"\s+", " ", (name or "").strip())
    if not raw:
        return "Unclassified"
    if raw.startswith("Other issuer holdings"):
        return raw
    if raw.startswith("Other proxy holdings"):
        return raw
    if raw.startswith("EUR overnight cash equivalent"):
        return raw

    normalized = raw.upper().replace(".", "")
    normalized = normalized.replace(" AND ", " & ")
    normalized = re.sub(r"\s+", " ", normalized).strip()
    override = HOLDING_NAME_OVERRIDES.get(normalized)
    if override:
        return override

    compact = LEGAL_SUFFIX_RE.sub(" ", normalized)
    compact = re.sub(r"\s+", " ", compact).strip(" -")
    override = HOLDING_NAME_OVERRIDES.get(compact)
    if override:
        return override
    if compact:
        return title_holding_name(compact)
    return title_holding_name(normalized)


COMMON_HOLDING_TICKERS = {
    "ALLIANZ": "ALV",
    "ZURICH INSURANCE GROUP": "ZURN.SW",
    "AXA": "CS",
    "INTEL": "INTC",
    "MICRON TECHNOLOGY": "MU",
    "SAMSUNG ELECTRONICS": "SMSN.IL",
    "MUENCHENER RUECKVER N": "MUV2.DE",
    "APPLE": "AAPL",
    "NVIDIA": "NVDA",
    "VISA": "V",
    "ALPHABET": "GOOGL",
    "SK HYNIX": "000660.KS",
    "MASTERCARD": "MA",
    "ALIBABA GROUP HOLDING REPRESEN": "BABA",
    "GENERALI": "G",
    "SWISS RE": "SREN.SW",
    "JPMORGAN CHASE": "JPM",
    "BANK OF AMERICA": "BAC",
    "MICROSOFT": "MSFT",
    "CROWDSTRIKE HOLDINGS": "CRWD",
    "PRUDENTIAL": "PRU",
    "BERKSHIRE HATHAWAY": "BRK-B",
    "TENCENT HOLDINGS": "TCEHY",
    "CISCO SYSTEMS": "CSCO",
    "META PLATFORMS": "META",
    "AMERICAN EXPRESS": "AXP",
    "DELL TECHNOLOGIES": "DELL",
    "SWISS LIFE HLDG N": "SLHN.SW",
    "CME GROUP": "CME",
    "ORACLE": "ORCL",
    "AMAZON COM": "AMZN",
    "AMAZONCOM": "AMZN",
    "AVIVA": "AV.L",
    "SAMPO": "SAMPO.HE",
    "MERCADOLIBRE": "MELI",
    "NN GROUP": "NN",
    "CHARLES SCHWAB": "SCHW",
    "INTUIT": "INTU",
    "LEGAL & GENERAL GROUP": "LGEN.L",
    "PALANTIR TECHNOLOGIES": "PLTR",
    "INTERNATIONAL BUSINESS MACHINES": "IBM",
    "GOLDMAN SACHS GROUP": "GS",
    "HSBC HOLDINGS": "HSBC",
    "APPLOVIN": "APP",
    "HANNOVER RUECK": "HNR1.DE",
    "SAP": "SAP",
    "ROYAL BANK OF CANADA": "RY",
    "BROADCOM": "AVGO",
}


BLOOMBERG_TO_YAHOO_SUFFIX = {
    "GR": ".DE",
    "US": "",
    "FP": ".PA",
    "SW": ".SW",
    "LN": ".L",
    "CN": ".TO",
    "IM": ".MI",
    "AU": ".AX",
    "SP": ".SI",
    "SM": ".MC",
    "BB": ".BR",
    "HK": ".HK",
    "JP": ".T",
    "JT": ".T",
    "IT": ".MI",
    "NO": ".OL",
    "PW": ".WA",
    "DC": ".CO",
    "AV": ".VI",
    "PL": ".LS",
    "SS": ".ST",
}


def normalize_holding_ticker(ticker: str, holding_name: str = "", geo: str = "") -> str:
    if not ticker:
        return ""
    
    ticker = ticker.strip()
    
    # Handle Bloomberg suffixes (e.g. "ALV GR")
    if " " in ticker:
        parts = ticker.split()
        if len(parts) == 2:
            symbol, suffix = parts[0], parts[1].upper()
            if suffix in BLOOMBERG_TO_YAHOO_SUFFIX:
                ticker = symbol + BLOOMBERG_TO_YAHOO_SUFFIX[suffix]
    
    # Handle trailing slashes
    if ticker.endswith("/"):
        ticker = ticker.rstrip("/")
        
    # Handle slash (e.g. "BRK/B" -> "BRK-B")
    if "/" in ticker:
        ticker = ticker.replace("/", "-")
        
    # Handle numeric tickers (e.g. "005930")
    if ticker.isdigit():
        geo_clean = (geo or "").strip().lower()
        if "korea" in geo_clean:
            ticker = ticker + ".KS"
        elif "taiwan" in geo_clean:
            ticker = ticker + ".TW"
        elif "hong kong" in geo_clean or "china" in geo_clean:
            ticker = ticker + ".HK"
        elif "japan" in geo_clean:
            ticker = ticker + ".T"
            
    return ticker


def clean_company_name(name: str) -> str:
    if not name:
        return ""
    val = re.sub(r"\s+", " ", name.strip()).upper().replace(".", "")
    val = val.replace(" AND ", " & ")
    val = LEGAL_SUFFIX_RE.sub(" ", val)
    val = re.sub(r"\s+", " ", val).strip(" -")
    return val


def resolve_ticker_by_name(holding_name: str, position_symbols: dict[str, str]) -> str:
    cleaned_holding = clean_company_name(holding_name)
    if not cleaned_holding:
        return ""
    # 1. Exact match on cleaned names
    for pos_name, symbol in position_symbols.items():
        if clean_company_name(pos_name) == cleaned_holding:
            return symbol
    # 2. Substring match (e.g. "APPLE" inside "APPLE INC" or vice versa)
    for pos_name, symbol in position_symbols.items():
        cleaned_pos = clean_company_name(pos_name)
        if not cleaned_pos:
            continue
        if cleaned_pos in cleaned_holding or cleaned_holding in cleaned_pos:
            return symbol
    return ""


SECTOR_MAPPING = {
    # Technology / IT
    "technology": "Information Technology",
    "information technology": "Information Technology",
    
    # Communication Services
    "communication": "Communication Services",
    "communication services": "Communication Services",
    "telecommunications": "Communication Services",
    
    # Financials
    "financials": "Financials",
    "diversified banks": "Financials",
    "property & casualty insurance": "Financials",
    "life & health insurance": "Financials",
    "asset management & custody banks": "Financials",
    "financial exchanges & data": "Financials",
    "multi-line insurance": "Financials",
    "transaction & payment processing services": "Financials",
    "investment banking & brokerage": "Financials",
    "regional banks": "Financials",
    "diversified financial services": "Financials",
    "insurance brokers": "Financials",
    "consumer finance": "Financials",
    "reinsurance": "Financials",
    "diversified capital markets": "Financials",
    "mortgage reits": "Financials",
    "commercial & residential mortgage finance": "Financials",
    "specialized finance": "Financials",
    
    # Cash / Currency
    "cash and/or derivatives": "Cash / Money Market",
    "cash / money market": "Cash / Money Market",
    "cash": "Cash / Money Market",
    "cash equivalent": "Cash / Money Market",
    "cash collateral and margins": "Cash / Money Market",
    "currency": "Cash / Money Market",
    "fx": "Cash / Money Market",
    
    # Unknown / Unclassified
    "unknown": "Unclassified",
    "unknown from issuer data": "Unclassified",
    "unclassified": "Unclassified",
}

def normalize_sector(name: str) -> str:
    if not name:
        return "Unclassified"
    key = name.strip().lower()
    return SECTOR_MAPPING.get(key, name.strip())


def distribution_rows(
    bucket: dict[str, Decimal],
    total: Decimal,
    name_key: str,
    source_assets: dict[str, set[str]] | None = None,
    tickers: dict[str, str] | None = None,
    asset_classes: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    rows = []
    for key, value in sorted(bucket.items(), key=lambda item: item[1], reverse=True):
        row = {
            name_key: key,
            "market_value_eur": money(value),
            "weight_pct": float((value / total * Decimal("100")).quantize(Decimal("0.01"))) if total > ZERO else 0.0,
        }
        if source_assets is not None:
            row["source_assets"] = sorted(source_assets.get(key, set()))
        if tickers is not None and key in tickers:
            row["holding_ticker"] = tickers[key]
        if asset_classes is not None and key in asset_classes:
            row["asset_class"] = asset_classes[key]
            row["asset_type"] = determine_asset_type_from_class(asset_classes[key])
        rows.append(row)
    return rows


FUND_DISPLAY_NAMES = {
    "IE00023EZQ82": "iShares Digital Entertainment and Education UCITS ETF",
    "IE000YDOORK7": "Xtrackers MSCI Fintech Innovation UCITS ETF 1C",
    "IE00B4L5Y983": "iShares Core MSCI World UCITS ETF",
    "IE00B5BMR087": "iShares Core S&P 500 UCITS ETF",
    "IE00B5MTXJ97": "Invesco STOXX Europe 600 Optimised Insurance UCITS ETF Acc",
    "IE00BGV5VN51": "Xtrackers Artificial Intelligence and Big Data UCITS ETF 1C",
    "IE00BK5BQT80": "Vanguard FTSE All-World UCITS ETF USD Accumulating",
    "IE00BKM4GZ66": "iShares Core MSCI Emerging Markets IMI UCITS ETF",
    "IE00BM67HL84": "Xtrackers MSCI World Financials UCITS ETF 1C",
    "LU0290358497": "Xtrackers II EUR Overnight Rate Swap UCITS ETF 1C",
    "LU1681045370": "Amundi MSCI Emerging Markets UCITS ETF",
    "NL0011683594": "VanEck Morningstar Developed Markets Dividend Leaders UCITS ETF",
}


def display_fund_name(asset: str, isin: str, document: dict[str, Any]) -> str:
    if isin in FUND_DISPLAY_NAMES:
        return FUND_DISPLAY_NAMES[isin]

    product_url = str(document.get("product_url") or "")
    if product_url:
        slug = urllib.parse.urlparse(product_url).path.rstrip("/").split("/")[-1]
        slug = re.sub(r"^[A-Z0-9]{12}-", "", slug)
        slug = slug.replace("ishares-", "iShares-")
        words = [word for word in slug.split("-") if word and word not in {"fund", "siteEntryPassthrough"}]
        if words:
            acronyms = {"ai", "eur", "usd", "ucits", "etf", "msci", "imi", "s&p", "stoxx", "ftse"}
            pretty_words = []
            for word in words:
                lower = word.lower()
                if lower in acronyms:
                    pretty_words.append(lower.upper())
                elif lower == "ishares":
                    pretty_words.append("iShares")
                elif lower == "xtrackers":
                    pretty_words.append("Xtrackers")
                elif lower == "vaneck":
                    pretty_words.append("VanEck")
                else:
                    pretty_words.append(lower.capitalize())
            return " ".join(pretty_words)

    return str(document.get("asset_name") or asset)


def composition_source_row(
    position: dict[str, Any],
    rows: list[dict[str, Any]] | None,
    document: dict[str, Any] | None,
) -> dict[str, Any] | None:
    asset = str(position.get("asset") or "").strip()
    isin = str(position.get("isin") or "").strip().upper()
    if not rows and not document:
        return None
    if rows and all(row.get("asset_class") == "Single share" for row in rows):
        return None
    if rows and all(row.get("asset_class") == "Cash equivalent" for row in rows) and not document:
        status = "cash_equivalent"
    else:
        status = str((document or {}).get("status") or ("official_metadata_missing" if rows else "official_source_not_found"))
    fund_name = display_fund_name(asset, isin, document or {})
    return {
        "asset": asset,
        "isin": isin,
        "fund_name": fund_name,
        "issuer": str((document or {}).get("issuer") or ""),
        "status": status,
        "fetched_at": str((document or {}).get("fetched_at") or ""),
        "source_url": str((document or {}).get("holdings_url") or (document or {}).get("product_url") or ""),
        "rows": int((document or {}).get("rows") or len(rows or [])),
        "weight_sum": str((document or {}).get("weight_sum") or ""),
        "message": str((document or {}).get("message") or ""),
    }


def holding_classification_index(exposures: dict[str, list[dict[str, Any]]]) -> dict[str, tuple[str, str, str]]:
    """Sector, geography and name of every company seen in any fund composition,
    keyed by canonical name and by ticker, to classify single shares that have no
    private exposure row yet (e.g. a newly bought stock)."""
    unknown = {"", "unclassified", "unknown", "unknown from issuer data", "other"}
    index: dict[str, tuple[str, str, str]] = {}
    for rows in exposures.values():
        for row in rows:
            sector, geo = str(row.get("sector") or ""), str(row.get("geo") or "")
            if sector.casefold() in unknown or geo.casefold() in unknown:
                continue
            name = canonical_holding_name(str(row.get("holding_name") or ""))
            value = (sector, geo, name)
            index.setdefault(f"name:{name.casefold()}", value)
            ticker = str(row.get("holding_ticker") or "").strip().upper()
            if ticker:
                index.setdefault(f"ticker:{ticker}", value)
    return index


UNKNOWN_CLASSIFICATIONS = {"", "unclassified", "unknown", "unknown from issuer data", "--", "-", "n/a"}
CASH_ASSET_CLASSES = {"cash", "cash equivalent", "cash collateral and margins", "money market", "currency", "fx"}
# Issuer files, proxies, the 13F model and single shares each name asset classes their
# own way ("Equities", "Proxy ETF underlying", "Berkshire 13F ..."). The asset-class view
# groups them; the first group whose term appears in the label wins.
ASSET_CLASS_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Crypto", ("crypto", "digital asset", "bitcoin")),
    ("Cash", ("cash", "money market", "currency", "liquidity", "deposit")),
    ("Real estate", ("real estate", "reit", "property")),
    ("Bond", ("bond", "fixed income", "debt", "treasur", "government", "obbligaz")),
    ("Equity", ("equit", "share", "stock", "13f", "etf underlying")),
    ("Commodity", ("commodit", "gold", "silver", "precious metal")),
)


def asset_class_group(label: str) -> str:
    """Equity, Bond, Cash, Crypto, Commodity, Real estate or Other for a source asset-class label."""
    value = (label or "").strip().casefold()
    if value in {"fx", "forex"}:
        return "Cash"
    for group, terms in ASSET_CLASS_GROUPS:
        if any(term in value for term in terms):
            return group
    return "Other"


def fill_unknown_classification(
    row: dict[str, Any], holding: str, index: dict[str, tuple[str, str, str]]
) -> tuple[str, str]:
    """Replace issuer "Unknown" sector/geo labels: cash lines are cash, and a
    company takes the classification another fund's issuer gives it."""
    sector, geo = str(row.get("sector") or ""), str(row.get("geo") or "")
    sector_unknown = sector.strip().casefold() in UNKNOWN_CLASSIFICATIONS
    geo_unknown = geo.strip().casefold() in UNKNOWN_CLASSIFICATIONS
    if not sector_unknown and not geo_unknown:
        return sector, geo
    if str(row.get("asset_class") or "").strip().casefold() in CASH_ASSET_CLASSES:
        return ("Cash" if sector_unknown else sector), ("Cash" if geo_unknown else geo)
    ticker = str(row.get("holding_ticker") or "").strip().upper()
    match = index.get(f"name:{holding.casefold()}") or (index.get(f"ticker:{ticker}") if ticker else None)
    if match:
        sector = match[0] if sector_unknown else sector
        geo = match[1] if geo_unknown else geo
    return sector, geo


def single_share_rows(position: dict[str, Any], index: dict[str, tuple[str, str, str]]) -> list[dict[str, Any]]:
    asset = str(position.get("asset") or "").strip()
    symbol = str(position.get("symbol") or "").strip().upper()
    match = index.get(f"name:{canonical_holding_name(asset).casefold()}")
    if not match and symbol:
        match = index.get(f"ticker:{symbol}") or index.get(f"ticker:{symbol.split('.')[0]}")
    if not match:
        return []
    sector, geo, name = match
    return [{
        "holding_name": name, "holding_ticker": symbol, "weight_pct": Decimal("100"),
        "sector": sector, "geo": geo, "asset_class": "Single share",
    }]


def calculate_distribution(
    positions: list[dict[str, Any]],
    exposures: dict[str, list[dict[str, Any]]],
    berkshire_mode: str = "stock",
    proxy_mode: str = "off",
) -> dict[str, Any]:
    documents = read_etf_documents()
    if berkshire_mode == "lookthrough":
        metadata = read_berkshire_metadata()
        if metadata:
            documents[BERKSHIRE_ISIN] = metadata
    if proxy_mode == "on":
        for isin, metadata in read_proxy_metadata().items():
            if is_full_official_composition(documents.get(isin)):
                continue
            documents[isin] = metadata
    position_symbols = {p["asset"]: p["symbol"] for p in positions if p.get("symbol")}
    holding_classes_index = holding_classification_index(exposures)
    open_positions = [
        position
        for position in positions
        if position.get("is_open") and position.get("market_value_eur") is not None and Decimal(str(position["market_value_eur"])) > ZERO
    ]
    # Open but with neither a price nor a saved value: no weight can be given, so
    # they are listed as not covered instead of silently leaving the denominator.
    unpriced_positions = [
        position for position in positions if position.get("is_open") and position.get("market_value_eur") is None
    ]
    total_value = sum((Decimal(str(position["market_value_eur"])) for position in open_positions), ZERO)
    by_holding: dict[str, Decimal] = {}
    by_holding_sources: dict[str, set[str]] = {}
    holding_tickers: dict[str, str] = {}
    holding_classes: dict[str, str] = {}
    by_sector: dict[str, Decimal] = {}
    by_sector_holdings: dict[str, dict[str, Decimal]] = {}
    by_geo: dict[str, Decimal] = {}
    by_asset_class: dict[str, Decimal] = {}
    missing = []
    covered_assets = 0
    exploded_rows = []
    composition_sources = []

    for position in open_positions:
        value = Decimal(str(position["market_value_eur"]))
        asset = str(position.get("asset") or "").strip()
        isin = str(position.get("isin") or "").strip().upper()
        rows = exposures.get(exposure_key(asset, isin)) or exposures.get(exposure_key(asset, ""))
        is_crypto = str(position.get("asset_class") or "").casefold() == "crypto"
        if not rows and is_crypto:
            rows = [{
                "holding_name": asset, "holding_ticker": str(position.get("symbol") or asset),
                "weight_pct": Decimal("100"), "sector": "Crypto", "geo": "Global", "asset_class": "Crypto",
            }]
        if not rows and str(position.get("asset_type") or "").upper() == "STOCK":
            rows = single_share_rows(position, holding_classes_index)
        document = documents.get(isin)
        source_row = None if is_crypto else composition_source_row(position, rows, document)
        if source_row:
            composition_sources.append(source_row)
        if not rows:
            missing.append(
                {
                    "asset": asset,
                    "isin": isin,
                    "market_value_eur": money(value),
                    "status": str((document or {}).get("status") or "missing_exposure_row"),
                    "message": str((document or {}).get("message") or "No distribution row is available."),
                }
            )
            fallback_holding = asset or isin or "Unclassified"
            fallback_sector = normalize_sector(str(position.get("sector") or "Unclassified"))
            fallback_geo = str(position.get("geo") or "Unclassified")
            fallback_asset_class = str(position.get("asset_class") or "Unclassified")
            add_distribution_amount(by_holding, fallback_holding, value)
            add_distribution_amount(by_sector, fallback_sector, value)
            by_sector_holdings.setdefault(fallback_sector, {})[fallback_holding] = \
                by_sector_holdings.setdefault(fallback_sector, {}).get(fallback_holding, ZERO) + value
            add_distribution_amount(by_geo, fallback_geo, value)
            add_distribution_amount(by_asset_class, asset_class_group(fallback_asset_class), value)
            fallback_ticker = normalize_holding_ticker(str(position.get("symbol") or ""), fallback_holding, fallback_geo)
            holding_tickers[fallback_holding] = fallback_ticker
            holding_classes[fallback_holding] = fallback_asset_class
            exploded_rows.append(
                {
                    "source_asset": asset,
                    "source_isin": isin,
                    "holding_name": fallback_holding,
                    "holding_ticker": fallback_ticker,
                    "market_value_eur": money(value),
                    "weight_pct": float((value / total_value * Decimal("100")).quantize(Decimal("0.01"))) if total_value > ZERO else 0.0,
                    "sector": fallback_sector,
                    "geo": fallback_geo,
                    "asset_class": fallback_asset_class,
                }
            )
            continue

        covered_assets += 1
        is_single_share = all(row.get("asset_class") == "Single share" for row in rows)
        source_label = composition_source_label(position, is_single_share)
        row_weight = sum((row["weight_pct"] for row in rows), ZERO)
        divisor = row_weight if row_weight > Decimal("100") else Decimal("100")
        allocated = ZERO
        position_groups: dict[str, Decimal] = {}
        for row in rows:
            amount = value * row["weight_pct"] / divisor
            allocated += amount
            raw_holding = row["holding_name"] or asset
            if raw_holding == "Other issuer holdings":
                holding = f"Other issuer holdings - {asset}"
            else:
                holding = raw_holding if is_crypto else canonical_holding_name(raw_holding)
            add_distribution_amount(by_holding, holding, amount)
            if source_label:
                by_holding_sources.setdefault(holding, set()).add(source_label)
            row_sector, row_geo = fill_unknown_classification(row, holding, holding_classes_index)
            norm_sector = normalize_sector(row_sector)
            add_distribution_amount(by_sector, norm_sector, amount)
            by_sector_holdings.setdefault(norm_sector, {})[holding] = \
                by_sector_holdings.setdefault(norm_sector, {}).get(holding, ZERO) + amount
            add_distribution_amount(by_geo, row_geo, amount)
            group = asset_class_group(row["asset_class"])
            add_distribution_amount(by_asset_class, group, amount)
            position_groups[group] = position_groups.get(group, ZERO) + amount
            
            ticker = row["holding_ticker"]
            if not ticker:
                ticker = holding_tickers.get(holding, "")
            if not ticker:
                ticker = COMMON_HOLDING_TICKERS.get(clean_company_name(holding), "")
            if not ticker:
                ticker = resolve_ticker_by_name(holding, position_symbols)
                
            ticker = normalize_holding_ticker(ticker, holding, row["geo"])
            holding_tickers[holding] = ticker
            holding_classes[holding] = row["asset_class"]
            exploded_rows.append(
                {
                    "source_asset": asset,
                    "source_isin": isin,
                    "holding_name": holding,
                    "holding_ticker": ticker,
                    "market_value_eur": money(amount),
                    "weight_pct": float((amount / total_value * Decimal("100")).quantize(Decimal("0.01"))) if total_value > ZERO else 0.0,
                    "sector": row["sector"],
                    "geo": row["geo"],
                    "asset_class": row["asset_class"],
                }
            )

        remainder = max(ZERO, value - allocated)
        if remainder > Decimal("0.01"):
            label = f"Other issuer holdings - {asset}"
            add_distribution_amount(by_holding, label, remainder)
            if asset:
                by_holding_sources.setdefault(label, set()).add(asset)
            norm_remainder_sector = normalize_sector("Unknown from issuer data")
            add_distribution_amount(by_sector, norm_remainder_sector, remainder)
            by_sector_holdings.setdefault(norm_remainder_sector, {})[label] = \
                by_sector_holdings.setdefault(norm_remainder_sector, {}).get(label, ZERO) + remainder
            add_distribution_amount(by_geo, "Unknown from issuer data", remainder)
            # The unlisted part of a fund is most likely what the fund mostly holds.
            remainder_group = max(position_groups, key=lambda name: position_groups[name]) if position_groups else "Other"
            add_distribution_amount(by_asset_class, remainder_group, remainder)
            holding_tickers[label] = ""
            holding_classes[label] = "ETF underlying"

    for position in unpriced_positions:
        missing.append(
            {
                "asset": str(position.get("asset") or "").strip(),
                "isin": str(position.get("isin") or "").strip().upper(),
                "market_value_eur": None,
                "status": "unpriced",
                "message": "No price or saved value yet, so it has no weight in the allocation.",
            }
        )

    return {
        "source_file": configured_path_label(EXPOSURES_CSV),
        "documents_file": configured_path_label(ETF_DOCUMENTS_JSON) if ETF_DOCUMENTS_JSON.exists() else "",
        "total_value_eur": money(total_value),
        "covered_assets": covered_assets,
        "open_assets": len(open_positions) + len(unpriced_positions),
        "unpriced_assets": len(unpriced_positions),
        "missing": sorted(
            missing,
            key=lambda item: item["market_value_eur"] if item["market_value_eur"] is not None else -1.0,
            reverse=True,
        ),
        "composition_sources": sorted(composition_sources, key=lambda item: (item["status"] != "ok", item["asset"])),
        "composition_source_coverage": {
            "resolved": sum(
                1
                for item in composition_sources
                if item["status"]
                in {"ok", "cached", "cash_equivalent", "partial_official_holdings", "official_sec_13f", "proxy_exposure"}
            ),
            "total": len(composition_sources),
        },
        "underlying": distribution_rows(by_holding, total_value, "holding", by_holding_sources, holding_tickers, holding_classes)[:30],
        "sectors": [{
            **s_row,
            "holdings": [{
                "holding": h_name,
                "holding_ticker": holding_tickers.get(h_name, ""),
                "market_value_eur": money(h_val),
                "weight_pct": float((h_val / total_value * Decimal("100")).quantize(Decimal("0.01"))) if total_value > ZERO else 0.0,
            } for h_name, h_val in sorted(by_sector_holdings.get(s_row["sector"], {}).items(), key=lambda x: x[1], reverse=True)]
        } for s_row in distribution_rows(by_sector, total_value, "sector")],
        "geographies": distribution_rows(by_geo, total_value, "geo"),
        "asset_classes": distribution_rows(by_asset_class, total_value, "asset_class"),
        "rows": sorted(exploded_rows, key=lambda item: item["market_value_eur"], reverse=True)[:100],
        "source_rows": sorted(exploded_rows, key=lambda item: (item["source_asset"], -item["market_value_eur"])),
    }


def trade_cash_amount(trade: Trade) -> tuple[Decimal, bool]:
    if trade.grand_total_present:
        return convert_cash_to_eur(abs(trade.grand_total), trade.cash_currency, trade.date)
    if trade.total_spend:
        return convert_cash_to_eur(abs(trade.total_spend), trade.cash_currency, trade.date)
    if trade.price and trade.quantity_diff:
        return convert_cash_to_eur(abs(trade.price * trade.quantity_diff), trade.cash_currency, trade.date)
    return ZERO, False


def normalize_currency_code(currency: Any) -> str:
    raw = str(currency or "EUR").strip()
    if not raw:
        return "EUR"
    upper = raw.upper()
    if raw in {"GBp", "GBX"} or upper in {"GBX", "GBPENCE"}:
        return "GBp"
    return upper


def fx_base_currency(currency: Any) -> str:
    normalized = normalize_currency_code(currency)
    return "GBP" if normalized == "GBp" else normalized


def fx_symbol_for(currency: str) -> tuple[str, bool]:
    currency = fx_base_currency(currency)
    if currency == "USD":
        return "EURUSD=X", True
    return f"{currency}EUR=X", False


def convert_cash_to_eur(amount: Decimal, currency: str, target_date: date) -> tuple[Decimal, bool]:
    if normalize_currency_code(currency) == "GBp":
        amount = amount / 100  # pence: a hundredth of the pound the FX rate quotes
    currency = fx_base_currency(currency)
    if currency in {"", "E", "EUR"}:
        return amount, False
    symbol, invert = fx_symbol_for(currency)
    history = fetch_history(symbol, target_date - timedelta(days=10), target_date, refresh=False)
    rate = previous_price(history.get("prices", {}), target_date)
    if rate is None:
        return amount, True
    if invert:
        rate = 1 / rate
    return amount * Decimal(str(rate)), False


HELD_QUANTITY_EPSILON = Decimal("0.00000001")


def summarize_trades(
    trades: list[Trade],
    fineco_tax_estimates: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Positions and cumulative cash series; realised P/L is before tax at every broker.

    ``fineco_tax_estimates`` (from ``estimate_fineco_sell_taxes`` over the whole ledger)
    feed the Fineco share of the taxes total; without them ``trades`` alone are used.
    """
    if fineco_tax_estimates is None:
        fineco_tax_estimates = estimate_fineco_sell_taxes(trades)
    pending_fineco_tax = estimated_tax_queue(fineco_tax_estimates)
    quantities: dict[str, Decimal] = {}
    cost_basis: dict[str, Decimal] = {}
    realized_by_asset: dict[str, Decimal] = {}
    realized_cost_by_asset: dict[str, Decimal] = {}
    # What was bought and sold over the position's life, and each trade, for the
    # holdings table's detail row (average buy and sell price, the trade list).
    flows_by_asset: dict[str, dict[str, Decimal]] = {}
    trades_by_asset: dict[str, list[dict[str, Any]]] = {}
    # Days with shares in hand: a position emptied and bought again later does not
    # count the stretch in between.
    held_since: dict[str, date] = {}
    held_days: dict[str, int] = {}
    position_names: dict[str, str] = {}
    position_isins: dict[str, str] = {}
    realized_pl = ZERO
    invested = ZERO
    proceeds = ZERO
    fees = ZERO
    taxes = ZERO
    approximate_cost_basis = ZERO
    series: list[dict[str, Any]] = []
    # Days on which a corporate action also hands out new shares: a reverse split
    # booked as "old shares out, new shares in" must not read as a sale.
    corporate_inflows = {
        (trade.isin or trade.asset, trade.date)
        for trade in trades
        if trade.source in CORPORATE_ACTION_SOURCES and trade.quantity_diff > ZERO
    }

    for trade in trades:
        asset = trade.isin or trade.asset
        position_names.setdefault(asset, trade.asset)
        position_isins.setdefault(asset, trade.isin)
        quantities.setdefault(asset, ZERO)
        cost_basis.setdefault(asset, ZERO)
        realized_by_asset.setdefault(asset, ZERO)
        realized_cost_by_asset.setdefault(asset, ZERO)
        flows = flows_by_asset.setdefault(asset, dict.fromkeys(("bought_quantity", "bought", "sold_quantity", "sold"), ZERO))
        held_before = quantities[asset] > HELD_QUANTITY_EPSILON
        amount, approximate = trade_cash_amount(trade)
        if approximate:
            approximate_cost_basis += amount

        fees += trade.fees
        taxes += trade.tax
        corporate = trade.source in CORPORATE_ACTION_SOURCES
        trade_row: dict[str, Any] = {
            "date": trade.date.isoformat(),
            "broker": trade.broker,
            "side": "corporate" if corporate else "buy" if trade.quantity_diff >= ZERO else "sell",
            "quantity": decimal_to_float(abs(trade.quantity_diff)),
            "price": decimal_to_float(trade.price) if trade.price else None,
            "price_currency": normalize_currency_code(trade.currency_hint or trade.cash_currency),
            "amount_eur": money(amount),
            "fees_eur": money(convert_cash_to_eur(trade.fees, trade.cash_currency, trade.date)[0]) if trade.fees else 0.0,
        }
        trades_by_asset.setdefault(asset, []).append(trade_row)

        if trade.quantity_diff >= ZERO:
            invested += amount
            quantities[asset] += trade.quantity_diff
            cost_basis[asset] += amount
            # Shares a split hands out count as bought at no cost, so the average
            # buy price is per share as held after the split.
            flows["bought_quantity"] += trade.quantity_diff
            flows["bought"] += amount
        elif is_quantity_only_event(trade, quantities[asset], corporate_inflows):
            # Reverse splits and quantity corrections change the share count only;
            # the money paid for the position is still invested in it.
            quantities[asset] += trade.quantity_diff
            flows["bought_quantity"] = max(ZERO, flows["bought_quantity"] + trade.quantity_diff)
        else:
            sell_quantity = abs(trade.quantity_diff)
            previous_quantity = quantities[asset]
            previous_cost = cost_basis[asset]
            if previous_quantity > ZERO and sell_quantity > ZERO:
                removed_cost = min(previous_cost, previous_cost * sell_quantity / previous_quantity)
            else:
                removed_cost = ZERO
            realized_delta = pre_tax_sale_amount(trade, amount) - removed_cost
            if trade.broker == "Fineco" and trade.tax == ZERO and pending_fineco_tax.get(trade):
                taxes += pending_fineco_tax[trade].pop(0)
            proceeds += amount
            cost_basis[asset] = max(ZERO, previous_cost - removed_cost)
            quantities[asset] = previous_quantity - sell_quantity
            realized_pl += realized_delta
            realized_by_asset[asset] += realized_delta
            realized_cost_by_asset[asset] += removed_cost
            flows["sold_quantity"] += sell_quantity
            flows["sold"] += realized_delta + removed_cost
            trade_row["realized_pl_eur"] = money(realized_delta)
            trade_row["cost_eur"] = money(removed_cost)

        held_after = quantities[asset] > HELD_QUANTITY_EPSILON
        if held_after and not held_before:
            held_since[asset] = trade.date
        elif held_before and not held_after and asset in held_since:
            held_days[asset] = held_days.get(asset, 0) + (trade.date - held_since.pop(asset)).days

        series.append(
            {
                "date": trade.date.isoformat(),
                "invested": money(invested),
                "proceeds": money(proceeds),
                "net_contributions": money(invested - proceeds),
                "open_cost_basis": money(sum(cost_basis.values(), ZERO)),
                "realized_pl": money(realized_pl),
                "fees": money(fees),
                "taxes": money(taxes),
            }
        )

    positions = []
    for asset in sorted(quantities):
        quantity = quantities[asset]
        if abs(quantity) < Decimal("0.00000001"):
            quantity = ZERO
        realized_cost = realized_cost_by_asset.get(asset, ZERO)
        realized_value = realized_by_asset.get(asset, ZERO)
        positions.append(
            {
                "asset": position_names.get(asset, asset),
                "isin": position_isins.get(asset, ""),
                "quantity": decimal_to_float(quantity),
                "cost_basis_eur": money(cost_basis[asset]),
                "is_open": quantity > ZERO,
                "realized_pl_eur": money(realized_value),
                "realized_pl_pct": float((realized_value / realized_cost * Decimal("100")).quantize(Decimal("0.01"))) if realized_cost > ZERO else None,
                # Before tax, as realised P/L: sold_eur - sold_cost_eur = realized_pl_eur.
                "bought_quantity": decimal_to_float(flows_by_asset[asset]["bought_quantity"]),
                "bought_eur": money(flows_by_asset[asset]["bought"]),
                "sold_quantity": decimal_to_float(flows_by_asset[asset]["sold_quantity"]),
                "sold_eur": money(flows_by_asset[asset]["sold"]),
                "sold_cost_eur": money(realized_cost),
                "held_days": held_days.get(asset, 0) + ((date.today() - held_since[asset]).days if asset in held_since else 0),
                "trades": trades_by_asset.get(asset, []),
            }
        )

    return {
        "positions": positions,
        "series": compress_series(series),
        "totals": {
            "invested": money(invested),
            "proceeds": money(proceeds),
            "net_contributions": money(invested - proceeds),
            "open_cost_basis": money(sum(cost_basis.values(), ZERO)),
            "realized_pl": money(realized_pl),
            "fees": money(fees),
            "taxes": money(taxes),
            "approximate_cost_basis": money(approximate_cost_basis),
        },
    }


def is_quantity_only_event(trade: Trade, held: Decimal, corporate_inflows: set[tuple[str, date]]) -> bool:
    """A corporate action that removes shares without proceeds, unless it empties the position for good."""

    if trade.source not in CORPORATE_ACTION_SOURCES:
        return False
    remaining = held + trade.quantity_diff
    return remaining > ZERO or (trade.isin or trade.asset, trade.date) in corporate_inflows


def compress_series(series: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_date: dict[str, dict[str, Any]] = {}
    for point in series:
        by_date[point["date"]] = point
    return [by_date[key] for key in sorted(by_date)]


ISIN_PLACEHOLDER_SYMBOL = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}\d(?:\.[A-Z]+)?$")


def extract_symbol(search_result: Any) -> dict[str, str] | None:
    quotes = getattr(search_result, "quotes", None)
    if quotes is None and isinstance(search_result, dict):
        quotes = search_result.get("quotes")
    if not quotes:
        return None

    fallback: dict[str, str] | None = None
    for quote in quotes:
        symbol = quote.get("symbol") if isinstance(quote, dict) else getattr(quote, "symbol", "")
        if not symbol:
            continue
        name = quote.get("shortname") if isinstance(quote, dict) else getattr(quote, "shortname", "")
        exchange = quote.get("exchange") if isinstance(quote, dict) else getattr(quote, "exchange", "")
        candidate = {"symbol": symbol, "name": name or "", "exchange": exchange or ""}
        # Yahoo lists an instrument under its own ISIN when no venue ticker is indexed.
        # Those entries carry no price history, so a real ticker in the same result wins.
        if ISIN_PLACEHOLDER_SYMBOL.match(symbol.upper()):
            fallback = fallback or candidate
            continue
        return candidate
    return fallback


def yahoo_symbol_from_mapping(ticker: str, exchange: str) -> str:
    ticker = (ticker or "").strip()
    exchange = (exchange or "").strip().upper()
    if not ticker:
        return ""
    if "." in ticker or "=" in ticker or "-" in ticker:
        return ticker
    if exchange in {"BVME", "BIT", "MILAN", "MILANO", "BORSA ITALIANA"}:
        return f"{ticker}.MI"
    return ticker


def mapping_for(asset: str, isin: str, mappings: dict[str, dict[str, str]]) -> dict[str, str]:
    if asset in mappings:
        return mappings[asset]
    if isin:
        for mapping in mappings.values():
            if mapping.get("isin") == isin:
                return mapping
    return {}


_symbol_cache_in_memory = None


def get_symbol_cache():
    global _symbol_cache_in_memory
    if _symbol_cache_in_memory is None:
        _symbol_cache_in_memory = load_json(SYMBOL_CACHE)
    return _symbol_cache_in_memory


_price_cache_in_memory = None


def get_price_cache():
    global _price_cache_in_memory
    if _price_cache_in_memory is None:
        _price_cache_in_memory = load_json(PRICE_CACHE)
    return _price_cache_in_memory


_news_cache_in_memory = None


def get_news_cache():
    global _news_cache_in_memory
    if _news_cache_in_memory is None:
        _news_cache_in_memory = load_json(NEWS_CACHE)
    return _news_cache_in_memory


def resolve_isin(isin: str, refresh: bool = False, direct_symbol: str = "") -> dict[str, Any]:
    if direct_symbol:
        return {"isin": isin, "symbol": direct_symbol, "status": "resolved", "source": "mapping"}
    if not isin:
        return {"status": "missing_isin"}

    cache = get_symbol_cache()
    cached = cache.get(isin)
    # Failed lookups are temporary (notably Yahoo rate limits), not permanent
    # instrument mappings. Cool down before retrying to avoid request storms.
    retry_failed_lookup = (
        cached
        and cached.get("status") == "lookup_error"
        and time.time() - cached.get("resolved_at", 0) >= 900
    )
    if cached and not refresh and not retry_failed_lookup:
        return {**cached, "status": cached.get("status", "resolved")}
    if yf is None:
        if cached and cached.get("symbol"):
            return {**cached, "status": cached.get("status", "resolved"), "cache_stale": True}
        return {"status": "yfinance_missing"}

    try:
        result = yf.Search(
            isin,
            max_results=5,
            news_count=0,
            lists_count=0,
            include_cb=False,
            include_nav_links=False,
            include_research=False,
            include_cultural_assets=False,
            timeout=5,
            raise_errors=False,
        )
        symbol = extract_symbol(result)
        if symbol:
            payload = {**symbol, "isin": isin, "status": "resolved", "resolved_at": int(time.time())}
        else:
            payload = {"isin": isin, "status": "unresolved", "resolved_at": int(time.time())}
    except Exception as exc:
        payload = {"isin": isin, "status": "lookup_error", "error": str(exc), "resolved_at": int(time.time())}

    # A refresh is best-effort. Transient Yahoo/DNS failures must not replace a
    # previously resolved ISIN with an unusable cache entry: doing so drops the
    # holding from both the current valuation and every later cached refresh.
    if cached and cached.get("symbol") and payload.get("status") != "resolved":
        fallback = {**cached, "status": cached.get("status", "resolved"), "cache_stale": True}
        if payload.get("error"):
            fallback["refresh_error"] = payload["error"]
        return fallback

    cache[isin] = payload
    save_json(SYMBOL_CACHE, cache)
    return payload


def fast_info_value(info: Any, key: str) -> Any:
    try:
        if isinstance(info, dict):
            return info.get(key)
        return info[key]
    except Exception:
        return getattr(info, key, None)


def infer_currency(symbol: str) -> str:
    symbol = symbol.upper()
    if symbol.endswith((".DE", ".MI", ".AS", ".PA")):
        return "EUR"
    if symbol.endswith(".L"):
        return "GBp"
    if symbol.endswith("=X"):
        return "EUR"
    return "USD"


def fetch_yahoo_chart(
    symbol: str,
    *,
    start: date | None = None,
    end: date | None = None,
    range_period: str = "1mo",
    timeout: int = 12,
) -> dict[str, Any]:
    """Fetch daily closes from Yahoo's lightweight chart JSON endpoint."""

    params: dict[str, str | int] = {"interval": "1d", "events": "div,splits"}
    if start is not None and end is not None:
        params["period1"] = int(datetime.combine(start, datetime.min.time(), tzinfo=timezone.utc).timestamp())
        params["period2"] = int(
            datetime.combine(end + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc).timestamp()
        )
    else:
        params["range"] = range_period
    encoded_symbol = urllib.parse.quote(symbol, safe="")
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded_symbol}?{urllib.parse.urlencode(params)}"
    request_data = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request_data, timeout=timeout) as response:
        document = json.loads(response.read().decode("utf-8"))

    chart = document.get("chart") or {}
    if chart.get("error"):
        error = chart["error"]
        raise ValueError(error.get("description") or error.get("code") or "Yahoo chart request failed.")
    results = chart.get("result") or []
    if not results:
        raise ValueError("No Yahoo chart result returned.")
    result = results[0]
    timestamps = result.get("timestamp") or []
    closes = ((result.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    prices = {
        datetime.fromtimestamp(int(timestamp), tz=timezone.utc).date().isoformat(): float(close)
        for timestamp, close in zip(timestamps, closes)
        if close is not None and not math.isnan(float(close))
    }
    if not prices:
        raise ValueError("No Yahoo closing prices returned.")

    splits: dict[str, float] = {}
    for event in ((result.get("events") or {}).get("splits") or {}).values():
        try:
            event_date = datetime.fromtimestamp(int(event["date"]), tz=timezone.utc).date().isoformat()
            numerator = float(event.get("numerator") or 0)
            denominator = float(event.get("denominator") or 0)
            if numerator > 0 and denominator > 0:
                splits[event_date] = numerator / denominator
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    return {
        "symbol": symbol,
        "currency": normalize_currency_code((result.get("meta") or {}).get("currency") or infer_currency(symbol)),
        "prices": prices,
        "splits": splits,
    }


def refresh_price_cache(symbols: set[str], max_workers: int = 6, force: bool = False) -> None:
    """Refresh stale latest prices concurrently and persist one coherent cache."""

    cache = get_price_cache()
    now = int(time.time())
    due = sorted(
        symbol
        for symbol in symbols
        if symbol
        and (
            force
            or cache.get(symbol, {}).get("status") != "priced"
            or now - int(cache.get(symbol, {}).get("fetched_at", 0)) >= PRICE_TTL_SECONDS
        )
    )
    if not due:
        return

    charts: dict[str, dict[str, Any]] = {}
    errors: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=min(max_workers, len(due))) as executor:
        futures = {executor.submit(fetch_yahoo_chart, symbol, range_period="1mo"): symbol for symbol in due}
        for future in as_completed(futures):
            symbol = futures[future]
            try:
                charts[symbol] = future.result()
            except Exception as exc:
                errors[symbol] = str(exc)

    for symbol, chart in charts.items():
        price_date = max(chart["prices"])
        cache[symbol] = {
            "symbol": symbol,
            "price": float(chart["prices"][price_date]),
            "currency": chart["currency"],
            "status": "priced",
            "fetched_at": now,
            "price_date": price_date,
            "source": "yahoo_chart",
        }
        history_start = date.fromisoformat(min(chart["prices"]))
        history_end = date.fromisoformat(price_date)
        get_history_store().merge(
            symbol,
            {
                "symbol": symbol,
                "currency": chart["currency"],
                "prices": chart["prices"],
                "status": "priced",
                "fetched_at": now,
            },
            history_start,
            history_end,
        )
    for symbol, error in errors.items():
        if cache.get(symbol, {}).get("status") == "priced":
            cache[symbol]["refresh_attempted_at"] = now
            cache[symbol]["refresh_error"] = error
    if charts or errors:
        save_json(PRICE_CACHE, cache)


def position_price_symbols(
    positions: list[dict[str, Any]], mappings: dict[str, dict[str, str]]
) -> set[str]:
    """Return asset and FX symbols needed to value the open positions."""

    symbols: set[str] = set()
    for position in positions:
        if not position.get("is_open"):
            continue
        position_symbol = str(position.get("symbol") or "")
        if str(position.get("broker") or "").lower() == "crypto wallet":
            symbol = position_symbol
        else:
            mapping = mapping_for(position.get("asset", ""), position.get("isin", ""), mappings)
            symbol = yahoo_symbol_from_mapping(mapping.get("ticker", ""), mapping.get("exchange", ""))
            if not symbol:
                lookup = resolve_isin(position.get("isin") or position_symbol, direct_symbol=position_symbol)
                symbol = str(lookup.get("symbol") or "")
        if not symbol:
            continue
        symbols.add(symbol)
        currency = fx_base_currency(infer_currency(symbol))
        if currency != "EUR":
            fx_symbol, _ = fx_symbol_for(currency)
            symbols.add(fx_symbol)
    return symbols


def fetch_price(symbol: str, refresh: bool = False) -> dict[str, Any]:
    if not symbol:
        return {"status": "missing_symbol"}

    cache = get_price_cache()
    cached = cache.get(symbol)
    now = int(time.time())
    if cached and cached.get("status") == "priced" and not refresh:
        stale = now - int(cached.get("fetched_at", 0)) >= PRICE_TTL_SECONDS
        if not stale:
            return {**cached, "cache_stale": False}
        if now - int(cached.get("refresh_attempted_at", 0)) < PRICE_TTL_SECONDS:
            return {**cached, "cache_stale": True}

    try:
        chart = fetch_yahoo_chart(symbol, range_period="1mo")
        price_date = max(chart["prices"])
        payload = {
            "symbol": symbol,
            "price": float(chart["prices"][price_date]),
            "currency": chart["currency"],
            "status": "priced",
            "fetched_at": now,
            "price_date": price_date,
            "source": "yahoo_chart",
        }
    except Exception as exc:
        fallback = latest_cached_history_price(symbol)
        if fallback:
            return {**fallback, "cache_stale": True, "refresh_error": str(exc)}
        payload = {"symbol": symbol, "status": "price_error", "error": str(exc), "fetched_at": now}

    cache[symbol] = payload
    save_json(PRICE_CACHE, cache)
    return payload


_history_store: HistoryStore | None = None


def get_history_store() -> HistoryStore:
    global _history_store
    if _history_store is None:
        _history_store = HistoryStore(HISTORY_CACHE_DIR, legacy_file=HISTORY_CACHE)
    return _history_store


# A split is only reflected in Yahoo's own closes once it reworks its history, which can
# lag the event by days. Until then the raw series keeps its pre-split level and the drop
# reads as a crash, so the pre-split closes are back-adjusted here when the observed gap
# actually matches the announced ratio. The gap must also sit closer to the ratio than to
# no gap at all, so a series that is already adjusted is never shifted again, and small
# ratios (free shares, stock dividends) are left to the provider: their gap cannot be
# told apart from an ordinary day's move.
SPLIT_RATIO_MATCH_TOLERANCE = 0.25
MIN_DETECTABLE_SPLIT_RATIO = 1.5


def split_adjusted_prices(prices: dict[str, float], splits: Any) -> dict[str, float]:
    if not prices or splits is None or len(splits) == 0:
        return prices
    adjusted = dict(prices)
    normalized_splits: dict[str, float] = {}
    for raw_date, raw_ratio in splits.items():
        try:
            if isinstance(raw_date, datetime):
                split_day = raw_date.date().isoformat()
            elif isinstance(raw_date, date):
                split_day = raw_date.isoformat()
            else:
                split_day = date.fromisoformat(str(raw_date)[:10]).isoformat()
            ratio = float(raw_ratio)
        except (TypeError, ValueError):
            continue
        if ratio <= 0 or abs(ratio - 1.0) < 0.01:
            continue
        normalized_splits[split_day] = ratio

    for split_day, ratio in sorted(normalized_splits.items(), reverse=True):
        ordered = sorted(adjusted)
        before = [day for day in ordered if day < split_day]
        after = [day for day in ordered if day >= split_day]
        if not before or not after:
            continue
        reference = adjusted[after[0]]
        expected_jump = max(ratio, 1.0 / ratio)
        if expected_jump < MIN_DETECTABLE_SPLIT_RATIO:
            continue
        match_window = min(math.log1p(SPLIT_RATIO_MATCH_TOLERANCE), math.log(expected_jump) / 2)
        for day in reversed(before):
            value = adjusted[day]
            if value <= 0 or reference <= 0:
                reference = value
                continue
            observed_jump = max(value, reference) / min(value, reference)
            if abs(math.log(observed_jump / expected_jump)) < match_window:
                candidates = (value * ratio, value / ratio)
                value = min(candidates, key=lambda candidate: abs(candidate / reference - 1.0))
                adjusted[day] = value
            reference = value
    return adjusted


def corporate_action_factors(trades: list[Trade]) -> dict[tuple[str, date], Decimal]:
    """Share-count factor of each day's quantity-only corporate actions, per asset.

    Brokers book a reverse split as two rows on one day (old shares out, new shares
    in), so the rows of a day are netted before the factor is taken.
    """

    net: dict[tuple[str, date], Decimal] = {}
    for trade in trades:
        if trade.source in CORPORATE_ACTION_SOURCES:
            key = (trade.isin or trade.asset, trade.date)
            net[key] = net.get(key, ZERO) + trade.quantity_diff
    factors: dict[tuple[str, date], Decimal] = {}
    held: dict[str, Decimal] = {}
    for trade in sorted(trades, key=lambda item: item.date):
        asset = trade.isin or trade.asset
        key = (asset, trade.date)
        if trade.source in CORPORATE_ACTION_SOURCES and key not in factors:
            before = held.get(asset, ZERO)
            after = before + net[key]
            factors[key] = after / before if before > ZERO and after > ZERO else ZERO
        held[asset] = held.get(asset, ZERO) + trade.quantity_diff
    return {key: factor for key, factor in factors.items() if factor > ZERO}


def corporate_action_split_events(trades: list[Trade]) -> dict[str, dict[str, float]]:
    """Return split factors recorded by quantity-only broker corporate actions."""

    events: dict[str, dict[str, float]] = {}
    for (asset, day), factor in corporate_action_factors(trades).items():
        events.setdefault(asset, {})[day.isoformat()] = float(factor)
    return events


def apply_history_splits(
    store: HistoryStore,
    symbol: str,
    payload: dict[str, Any],
    splits: Any,
) -> dict[str, Any]:
    if not splits or payload.get("status") != "priced":
        return payload
    adjusted = split_adjusted_prices(payload.get("prices", {}), splits)
    if adjusted != payload.get("prices"):
        store.replace_prices(symbol, adjusted)
        payload["prices"] = adjusted
    return payload


def previous_business_day(day: date) -> date:
    previous = day - timedelta(days=1)
    while previous.weekday() >= 5:
        previous -= timedelta(days=1)
    return previous


def fetch_history(
    symbol: str,
    start: date,
    end: date,
    refresh: bool = False,
    known_splits: Any = None,
) -> dict[str, Any]:
    if not symbol:
        return {"status": "missing_symbol", "prices": {}}
    store = get_history_store()
    now = int(time.time())
    stale = store.get_cached(symbol, start, end)
    cached = None if refresh else store.get_covered(symbol, start, end)
    if cached:
        return apply_history_splits(store, symbol, cached, known_splits)
    if (
        not refresh
        and stale
        and store.has_start_coverage(symbol, start)
        and stale.get("prices")
        and (
            max(stale["prices"]) >= previous_business_day(end).isoformat()
            or now - int(stale.get("fetched_at") or 0) < 6 * 3600
        )
    ):
        return apply_history_splits(store, symbol, stale, known_splits)
    try:
        chart = fetch_yahoo_chart(symbol, start=start, end=end)
        payload = {
            "symbol": symbol,
            "currency": chart["currency"],
            "prices": chart["prices"],
            "status": "priced",
            "fetched_at": now,
            "range_start": start.isoformat(),
            "range_end": end.isoformat(),
        }
        splits = chart["splits"]
    except Exception as exc:
        payload = {"symbol": symbol, "status": "history_error", "error": str(exc), "prices": {}, "fetched_at": now}
        splits = None

    if payload.get("status") != "priced" and stale:
        return apply_history_splits(store, symbol, stale, known_splits)

    merged = store.merge(symbol, payload, start, end)
    combined_splits = dict(splits or {})
    combined_splits.update(dict(known_splits or {}))
    # The whole stored series is re-adjusted, not just the fetched window: history older
    # than the window was cached before the split and would keep its pre-split level.
    return apply_history_splits(store, symbol, merged, combined_splits)


_PRICE_LOOKUP_CACHE: dict[int, tuple[dict[str, float], int, tuple[date, ...], tuple[float, ...]]] = {}


def price_lookup_index(prices: dict[str, float]) -> tuple[tuple[date, ...], tuple[float, ...]]:
    cache_key = id(prices)
    cached = _PRICE_LOOKUP_CACHE.get(cache_key)
    if cached and cached[0] is prices and cached[1] == len(prices):
        return cached[2], cached[3]

    pairs: list[tuple[date, float]] = []
    for raw_date, value in prices.items():
        if value is None:
            continue
        try:
            parsed_date = date.fromisoformat(str(raw_date))
            parsed_value = float(value)
        except (TypeError, ValueError):
            continue
        if not math.isnan(parsed_value):
            pairs.append((parsed_date, parsed_value))
    pairs.sort(key=lambda item: item[0])
    dates = tuple(item[0] for item in pairs)
    values = tuple(item[1] for item in pairs)

    if len(_PRICE_LOOKUP_CACHE) > 256:
        _PRICE_LOOKUP_CACHE.clear()
    _PRICE_LOOKUP_CACHE[cache_key] = (prices, len(prices), dates, values)
    return dates, values


def previous_price_point(prices: dict[str, float], target: date) -> tuple[float, date] | None:
    dates, values = price_lookup_index(prices)
    if not dates:
        return None
    idx = bisect_right(dates, target) - 1
    if idx < 0:
        return None
    return values[idx], dates[idx]


def previous_price(prices: dict[str, float], target: date) -> float | None:
    point = previous_price_point(prices, target)
    if point is None:
        return None
    return point[0]


def price_payload_for_target(payload: dict[str, Any] | None, target: date) -> float | None:
    if not payload or payload.get("status") != "priced":
        return None
    source = payload.get("source")
    if source == "history_cache" and payload.get("price_date") != target.isoformat():
        return None
    try:
        price = float(payload["price"])
    except (KeyError, TypeError, ValueError):
        return None
    if math.isnan(price):
        return None
    return price


def price_point_for_date(
    prices: dict[str, float],
    target: date,
    current_price: dict[str, Any] | None = None,
) -> tuple[float, date] | None:
    current = price_payload_for_target(current_price, target)
    if current is not None and target == date.today():
        # Stamp the live quote with its own market date: on a closed day it is the
        # last close, and dating it "today" fakes a fresh 0% benchmark move.
        quote_date = target
        try:
            quote_date = min(target, date.fromisoformat(str(current_price.get("price_date"))[:10]))
        except (AttributeError, TypeError, ValueError):
            pass
        return current, quote_date
    return previous_price_point(prices, target)


def current_price_overrides(
    symbol_histories: dict[str, dict[str, Any]],
    target: date,
    refresh: bool = False,
) -> dict[str, dict[str, Any]]:
    if target != date.today():
        return {}
    overrides: dict[str, dict[str, Any]] = {}
    for symbol in sorted(symbol_histories):
        history = symbol_histories.get(symbol) or {}
        if history.get("status") != "priced" or not history.get("prices"):
            continue
        price_data = fetch_price(symbol, refresh=refresh)
        if price_payload_for_target(price_data, target) is not None:
            overrides[symbol] = price_data
    return overrides


def benchmark_delta(latest: dict[str, Any], past: dict[str, Any], key: str) -> float | None:
    latest_value = latest.get(f"{key}_return_pct")
    past_value = past.get(f"{key}_return_pct")
    if latest_value is None or past_value is None:
        return None
    latest_price_date = latest.get(f"{key}_price_date")
    past_price_date = past.get(f"{key}_price_date")
    if latest_price_date is not None and past_price_date is not None and latest_price_date <= past_price_date:
        return None
    denom = 100.0 + float(past_value)
    if denom <= 0:
        return None
    return ((100.0 + float(latest_value)) / denom - 1.0) * 100.0



def fetch_crypto_eur_history(asset: str, start: date, end: date, refresh: bool = False) -> dict[str, Any]:
    asset = (asset or "").upper()
    store = get_history_store()
    key = f"crypto-eur:{asset}"
    now = int(time.time())
    # Only a recent fetch counts: past days are final, but the series grows by a day every day.
    cached = None if refresh else store.get_range(key, start, end, now, HISTORY_TTL_SECONDS)
    if cached:
        return cached
    stale = store.get_cached(key, start, end)

    import urllib.parse
    import urllib.request

    prices: dict[str, float] = {}
    try:
        if asset == "USDC":
            fx_history = fetch_history("EURUSD=X", start, end, refresh=refresh)
            if fx_history.get("status") == "priced" and fx_history.get("prices"):
                for d_str, val in fx_history["prices"].items():
                    if val > 0:
                        prices[d_str] = float(Decimal("1") / Decimal(str(val)))
        elif asset in {"BTC", "ETH", "TON"}:
            quote_currency = "USD" if asset == "TON" else "EUR"
            fx_history = fetch_history("EURUSD=X", start, end, refresh=refresh) if quote_currency == "USD" else {"prices": {}}
            cursor = start
            while cursor <= end:
                chunk_end = min(end, cursor + timedelta(days=299))
                params = urllib.parse.urlencode(
                    {
                        "start": datetime.combine(cursor, datetime.min.time()).replace(tzinfo=timezone.utc).isoformat(),
                        "end": datetime.combine(chunk_end, datetime.min.time()).replace(tzinfo=timezone.utc).isoformat(),
                        "granularity": "86400",
                    }
                )
                url = f"https://api.exchange.coinbase.com/products/{asset}-{quote_currency}/candles?{params}"
                req = urllib.request.Request(url, headers={"User-Agent": "portfolio-dashboard/1.0"})
                with urllib.request.urlopen(req, timeout=20) as response:
                    candles = json.loads(response.read().decode("utf-8"))
                if isinstance(candles, list):
                    for candle in candles:
                        if not isinstance(candle, list) or len(candle) < 5:
                            continue
                        candle_date = datetime.fromtimestamp(int(candle[0]), tz=timezone.utc).date()
                        close = float(candle[4])
                        if quote_currency == "USD":
                            eurusd = previous_price(fx_history.get("prices", {}), candle_date)
                            if eurusd:
                                close = close / eurusd
                            else:
                                continue
                        prices[candle_date.isoformat()] = close
                cursor = chunk_end + timedelta(days=1)
        payload = {
            "symbol": f"{asset}-EUR",
            "currency": "EUR",
            "prices": prices,
            "status": "priced" if prices else "history_error",
            "fetched_at": now,
        }
    except Exception as exc:
        payload = {"symbol": f"{asset}-EUR", "status": "history_error", "error": str(exc), "prices": {}, "fetched_at": now}

    if payload["status"] != "priced" and stale:
        return stale
    return store.merge(key, payload, start, end)


def latest_cached_history_price(symbol: str) -> dict[str, Any] | None:
    cached = get_history_store().latest_price(symbol)
    if cached is None:
        return None
    return {
        "symbol": symbol,
        "price": float(cached["price"]),
        "currency": normalize_currency_code(cached.get("currency") or infer_currency(symbol)),
        "status": "priced",
        "fetched_at": int(cached.get("fetched_at", 0)),
        "source": "history_cache",
        "price_date": cached["price_date"],
    }


def month_end_dates(start: date, end: date) -> set[date]:
    dates: set[date] = set()
    cursor = date(start.year, start.month, 1)
    while cursor <= end:
        if cursor.month == 12:
            next_month = date(cursor.year + 1, 1, 1)
        else:
            next_month = date(cursor.year, cursor.month + 1, 1)
        month_end = next_month - timedelta(days=1)
        if start <= month_end <= end:
            dates.add(month_end)
        cursor = next_month
    dates.add(end)
    return dates


def one_year_before(day: date) -> date:
    try:
        return day.replace(year=day.year - 1)
    except ValueError:  # 29 February
        return day.replace(year=day.year - 1, day=28)


def months_before(day: date, months: int) -> date:
    """The same day ``months`` earlier, clamped to that month's last day.

    Twin of monthsBefore in static/app.js, so a 1M card and the 1M window measure the
    same span: one month before 31 March is 28/29 February, not 1 or 2 March.
    """
    index = day.year * 12 + (day.month - 1) - months
    year, month = divmod(index, 12)
    month += 1
    following = date(year + (month == 12), month % 12 + 1, 1)
    return date(year, month, min(day.day, (following - timedelta(days=1)).day))


def valuation_date_grid(start: date, end: date, flow_dates: set[date]) -> set[date]:
    """Dates at which a value history is priced.

    Month ends give the long-run shape, the last 35 days daily detail, and the
    one-year anniversary anchors the 1Y window. Each flow date is priced together
    with the day before it, so a purchase or sale is the only flow in a one-day
    interval: the time-weighted return then credits it for half a day instead of
    half of a month-long interval.
    """
    dates = month_end_dates(start, end) | set(flow_dates)
    dates |= {end - timedelta(days=offset) for offset in range(35)}
    dates |= {flow_date - timedelta(days=1) for flow_date in flow_dates}
    dates.add(one_year_before(end))
    return {day for day in dates if day >= start and (day <= end or day in flow_dates)}


def fx_to_eur(currency: str, refresh: bool = False) -> dict[str, Any]:
    """EUR value of one unit of ``currency``; pence quotes (GBp) are a hundredth of a pound."""

    unit = 0.01 if normalize_currency_code(currency) == "GBp" else 1.0
    currency = fx_base_currency(currency)
    if currency == "EUR":
        return {"rate": 1.0, "status": "native"}
    symbol, invert = fx_symbol_for(currency)
    price = fetch_price(symbol, refresh=refresh)
    if price.get("status") == "priced":
        rate = float(price["price"])
        return {"rate": (1 / rate if invert else rate) * unit, "status": "priced", "symbol": symbol}
    return {"rate": None, "status": price.get("status", "fx_error"), "symbol": symbol}


def build_instrument_refs(
    trades: list[Trade], mappings: dict[str, dict[str, str]], refresh: bool = False
) -> dict[str, dict[str, str]]:
    refs: dict[str, dict[str, str]] = {}
    for trade in trades:
        key = trade.isin or trade.asset
        if key in refs:
            continue
        mapping = mapping_for(trade.asset, trade.isin, mappings)
        direct_symbol = yahoo_symbol_from_mapping(mapping.get("ticker", ""), mapping.get("exchange", ""))
        symbol_data = resolve_isin(trade.isin or mapping.get("isin", ""), refresh=refresh, direct_symbol=direct_symbol)
        refs[key] = {
            "asset": trade.asset,
            "isin": trade.isin or mapping.get("isin", ""),
            "symbol": symbol_data.get("symbol", ""),
            "status": symbol_data.get("status", "missing_isin"),
        }
    return refs


def historical_fx_rate(
    currency: str,
    fx_histories: dict[str, dict[str, Any]],
    target: date,
    live_fx_prices: dict[str, dict[str, Any]] | None = None,
) -> float | None:
    currency = normalize_currency_code(currency)
    if currency == "EUR":
        return 1.0
    if currency == "GBp":
        currency = "GBP"
    symbol, invert = fx_symbol_for(currency)
    history = fx_histories.get(symbol, {})
    price_point = price_point_for_date(history.get("prices", {}), target, (live_fx_prices or {}).get(symbol))
    rate = price_point[0] if price_point else None
    if rate is None:
        return None
    return 1 / rate if invert else rate


EUROSTAT_CACHE_PATH = SETTINGS.cache_path("eurostat-cpi.json")

def fetch_eurostat_cpi() -> dict[str, float]:
    import json
    import urllib.request
    now = int(time.time())
    if EUROSTAT_CACHE_PATH.exists():
        try:
            with open(EUROSTAT_CACHE_PATH, "r") as f:
                cached = json.load(f)
            if now - cached.get("fetched_at", 0) < 86400:  # 24 hours TTL
                return cached.get("data", {})
        except Exception:
            pass

    try:
        url = 'https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/prc_hicp_minr?format=JSON&lang=EN&geo=EA&coicop18=TOTAL&freq=M&unit=I15'
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as res:
            raw = json.loads(res.read().decode("utf-8"))
        
        time_dim = raw['dimension']['time']['category']
        labels = sorted(time_dim['index'].keys(), key=lambda k: time_dim['index'][k])
        values = raw['value']
        
        cpi_data = {}
        for label in labels:
            idx = str(time_dim['index'][label])
            val = values.get(idx)
            if val is not None:
                cpi_data[label] = float(val)
                
        if cpi_data:
            payload = {"fetched_at": now, "data": cpi_data}
            EUROSTAT_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
            save_json(EUROSTAT_CACHE_PATH, payload)
            return cpi_data
    except Exception as e:
        print("Error fetching Eurostat HICP CPI:", e)
        
    if EUROSTAT_CACHE_PATH.exists():
        try:
            with open(EUROSTAT_CACHE_PATH, "r") as f:
                return json.load(f).get("data", {})
        except Exception:
            pass
            
    return {}


def load_cash_histories(person: str) -> tuple[list[tuple[date, Decimal, Decimal]], list[tuple[date, Decimal, Decimal]], list[dict[str, Any]]]:
    trade_republic = read_ledger_cash_events(person, "Trade Republic")
    bbva = read_ledger_cash_events(person, "BBVA")
    revolut = read_ledger_cash_events(person, "Revolut")
    return (
        [(item["date"], item["cash_change"], item["contrib_change"]) for item in trade_republic],
        [(item["date"], item["cash_change"], item["contrib_change"]) for item in bbva],
        revolut,
    )


def load_cash_histories_from_raw_files(person: str) -> tuple[list[tuple[date, Decimal, Decimal]], list[tuple[date, Decimal, Decimal]], list[dict[str, Any]]]:
    """Legacy statement parser retained for migration diagnostics only."""

    tr_cash_history: list[tuple[date, Decimal, Decimal]] = []
    tr_file = latest_trade_republic_export() if person == PRIMARY_PORTFOLIO_ID else latest_family_trade_republic_export(person)

    if tr_file and tr_file.exists():
        try:
            with tr_file.open(newline="", encoding="utf-8-sig") as handle:
                for row in csv.DictReader(handle):
                    dt_str = row.get("date")
                    if not dt_str:
                        continue
                    t_date = datetime.strptime(dt_str, "%Y-%m-%d").date()
                    amount = parse_decimal(row.get("amount"))
                    fee = parse_decimal(row.get("fee"))
                    tax = parse_decimal(row.get("tax"))
                    cash_change = amount + fee + tax

                    t_type = row.get("type", "")
                    contrib_change = ZERO
                    if t_type in {"CUSTOMER_INBOUND", "CUSTOMER_INPAYMENT", "TRANSFER_INSTANT_INBOUND", "VIBAN_TRANSFER_INBOUND"}:
                        contrib_change = cash_change
                    elif t_type in {"CUSTOMER_OUTBOUND_REQUEST", "TRANSFER_INSTANT_OUTBOUND", "CARD_TRANSACTION", "CARD_TRANSACTION_INTERNATIONAL", "CARD_ORDERING_FEE"}:
                        contrib_change = cash_change

                    tr_cash_history.append((t_date, cash_change, contrib_change))
        except Exception:
            pass
    tr_cash_history.sort(key=lambda item: item[0])

    bbva_cash_history: list[tuple[date, Decimal, Decimal]] = []
    if person == PRIMARY_PORTFOLIO_ID:
        bbva_files = bbva_statement_files()
        if bbva_files:
            bbva_file = bbva_files[-1]
            import shutil
            import tempfile

            temp_xlsx = Path(tempfile.gettempdir()) / f"bbva_temp_{os.getpid()}_{threading.get_ident()}.xlsx"
            try:
                shutil.copy(bbva_file, temp_xlsx)
                wb = load_workbook(temp_xlsx, read_only=True)
                sheet = wb.active
                for row in sheet.iter_rows(values_only=True):
                    if len(row) < 7:
                        continue
                    _, op_date_str, causale, _, _, imp = row[1:7]
                    if causale and causale != "Causale" and imp:
                        try:
                            op_date = datetime.strptime(str(op_date_str).strip(), "%d/%m/%Y").date()
                        except Exception:
                            continue
                        try:
                            clean_imp = str(imp).replace(" EUR", "").replace(",", ".").strip()
                            amount = Decimal(clean_imp)
                        except Exception:
                            continue

                        if amount != ZERO:
                            cash_change = amount
                            contrib_change = ZERO if "INTERESSI" in str(causale).upper() else amount
                            bbva_cash_history.append((op_date, cash_change, contrib_change))
            except Exception:
                pass
            finally:
                if temp_xlsx.exists():
                    try:
                        temp_xlsx.unlink()
                    except OSError:
                        pass
    bbva_cash_history.sort(key=lambda item: item[0])
    revolut_cash_history = read_revolut_cash_events() if person == PRIMARY_PORTFOLIO_ID else []
    revolut_cash_history.sort(key=lambda item: item["datetime"])
    return tr_cash_history, bbva_cash_history, revolut_cash_history


def cash_flow_dates(
    tr_cash_history: Sequence[tuple[date, Decimal, Decimal]],
    bbva_cash_history: Sequence[tuple[date, Decimal, Decimal]],
    revolut_cash_history: Sequence[dict[str, Any]],
) -> set[date]:
    """Days on which money entered or left the cash accounts (a non-zero contribution change).

    Interest and dividends paid into an account are income, not flows, so they add no date.
    """
    dates = {day for day, _, contribution in (*tr_cash_history, *bbva_cash_history) if contribution != ZERO}
    dates |= {
        event["date"]
        for event in revolut_cash_history
        if event.get("date") and Decimal(str(event.get("contrib_change") or 0)) != ZERO
    }
    return dates


CORPORATE_ACTION_SOURCES = {"fineco_corporate_action"}


def split_adjusted_trade_history(trades: list[Trade]) -> list[Trade]:
    """Restate historical share counts so they line up with back-adjusted prices.

    A split is booked on the day it happens, while price history is back-adjusted all
    the way to the first quote. Valuing pre-split dates with the booked share count and
    an adjusted price would halve every past valuation of the position, so the earlier
    rows are rescaled and the split row itself drops out of the timeline.
    """

    if not any(trade.source in CORPORATE_ACTION_SOURCES for trade in trades):
        return trades

    factors = corporate_action_factors(trades)
    adjusted: list[Trade] = []
    applied: set[tuple[str, date]] = set()
    for trade in sorted(trades, key=lambda item: item.date):
        key = trade.isin or trade.asset
        factor = factors.get((key, trade.date))
        if trade.source not in CORPORATE_ACTION_SOURCES or factor is None:
            adjusted.append(trade)
            continue
        if (key, trade.date) in applied:
            continue
        applied.add((key, trade.date))
        adjusted = [
            replace(
                item,
                quantity=item.quantity * factor,
                quantity_diff=item.quantity_diff * factor,
                price=item.price / factor if item.price else item.price,
            )
            if (item.isin or item.asset) == key
            else item
            for item in adjusted
        ]
    return adjusted


def year_end_holdings(
    trades: list[Trade],
    unit_value: Callable[[str, date], Decimal | None],
    end: date,
) -> list[dict[str, Any]]:
    """What each broker held of each asset at the start and end of every calendar year.

    For the tax summary: the quantity and EUR value on 31 December of the year before
    and of the year (``end`` for the current one) and the days in the year with shares
    in hand. ``unit_value`` gives one unit's EUR value on a day, or None without a quote.
    The trades are the split-adjusted history, so quantities are in today's shares.
    """
    by_holding: dict[tuple[str, str], list[Trade]] = {}
    names: dict[str, tuple[str, str]] = {}
    for trade in sorted(trades, key=lambda item: item.date):
        key = trade.isin or trade.asset
        names.setdefault(key, (trade.asset, trade.isin))
        by_holding.setdefault((trade.broker, key), []).append(trade)
    if not by_holding:
        return []

    def held_on(history: list[Trade], day: date) -> Decimal:
        return sum((trade.quantity_diff for trade in history if trade.date <= day), ZERO)

    def value(key: str, quantity: Decimal, day: date) -> float | None:
        if quantity <= HELD_QUANTITY_EPSILON:
            return 0.0
        unit = unit_value(key, day)
        return money(unit * quantity) if unit is not None else None

    rows: list[dict[str, Any]] = []
    first_year = min(trade.date for history in by_holding.values() for trade in history).year
    for year in range(first_year, end.year + 1):
        opening, closing = date(year - 1, 12, 31), min(date(year, 12, 31), end)
        for (broker, key), history in sorted(by_holding.items(), key=lambda item: (item[0][0], names[item[0][1]][0])):
            if history[0].date > closing:
                continue
            start_quantity = held_on(history, opening)
            end_quantity = held_on(history, closing)
            days, quantity, cursor = 0, start_quantity, date(year, 1, 1)
            for trade in [item for item in history if opening < item.date <= closing]:
                if quantity > HELD_QUANTITY_EPSILON:
                    days += (trade.date - cursor).days
                quantity += trade.quantity_diff
                cursor = trade.date
            if quantity > HELD_QUANTITY_EPSILON:
                days += (closing - cursor).days + 1
            if not days and start_quantity <= HELD_QUANTITY_EPSILON and end_quantity <= HELD_QUANTITY_EPSILON:
                continue
            asset, isin = names[key]
            rows.append({
                "year": year,
                "as_of": closing.isoformat(),
                "broker": broker,
                "asset": asset,
                "isin": isin,
                "start_quantity": decimal_to_float(max(start_quantity, ZERO)),
                "start_value_eur": value(key, start_quantity, opening),
                "end_quantity": decimal_to_float(max(end_quantity, ZERO)),
                "end_value_eur": value(key, end_quantity, closing),
                "days_held": days,
            })
    return rows


def calculate_valuation_series(
    trades: list[Trade],
    mappings: dict[str, dict[str, str]],
    refresh: bool = False,
    person: str = PRIMARY_PORTFOLIO_ID,
    broker: str = "all",
    extra_flow_dates: set[date] | None = None,
) -> dict[str, Any]:
    """Value history of the trades and, for Total mode, the cash accounts.

    ``extra_flow_dates`` are days with an external flow priced elsewhere (crypto wallet
    events) that this series is merged with: they are priced here too, so the merged
    point on each such day holds both sides on the same date.
    """
    if not trades:
        return {"series": [], "status": "empty"}

    split_events = corporate_action_split_events(trades)
    trades = split_adjusted_trade_history(trades)
    start = min(trade.date for trade in trades)
    
    # Load dividends and cash interests to calculate Total Return series
    dividends = read_portfolio_dividends(person)
    interests = read_cash_interests(person)
    if broker != "all":
        dividends = [d for d in dividends if d.broker.lower() == broker]
        interests = [i for i in interests if i.get("broker", "").lower() == broker]

    tr_cash_history, bbva_cash_history, revolut_cash_history = load_cash_histories(person)

    end = date.today()
    refs = build_instrument_refs(trades, mappings, refresh=refresh)
    exposures = read_exposures()
    equity_keys = {
        trade.isin or trade.asset
        for trade in trades
        if is_equity_benchmark_asset(
            trade, refs.get(trade.isin or trade.asset, {}), mapping_for(trade.asset, trade.isin, mappings), exposures
        )
    }
    equity_asset_names = {trade.asset for trade in trades if (trade.isin or trade.asset) in equity_keys}
    broker_lower = broker.lower()
    include_tr_cash = broker_lower in {"all", "trade republic"}
    include_bbva_cash = broker_lower in {"all", "bbva"}
    include_revolut_cash = broker_lower == "all"
    # Deposits and withdrawals on the cash accounts are external flows of the Total
    # series just as trades are of the price series: each is priced on its own day,
    # not left inside a month-long interval where it would count for half of it.
    other_flow_dates = set(extra_flow_dates or ()) | cash_flow_dates(
        tr_cash_history if include_tr_cash else [],
        bbva_cash_history if include_bbva_cash else [],
        revolut_cash_history if include_revolut_cash else [],
    )
    flow_dates = {trade.date for trade in trades} | {day for day in other_flow_dates if day <= end}
    sorted_dates = sorted(valuation_date_grid(start, end, flow_dates))

    histories: dict[str, dict[str, Any]] = {}
    currencies: set[str] = set()
    history_requests = [
        (key, ref["symbol"])
        for key, ref in refs.items()
        if ref.get("symbol")
    ]
    if history_requests:
        with ThreadPoolExecutor(max_workers=min(6, len(history_requests))) as executor:
            futures = {
                executor.submit(
                    fetch_history,
                    symbol,
                    start,
                    end,
                    refresh=refresh,
                    known_splits=split_events.get(key),
                ): symbol
                for key, symbol in history_requests
            }
            for future in as_completed(futures):
                symbol = futures[future]
                history = future.result()
                histories[symbol] = history
                if history.get("status") == "priced":
                    currencies.add(normalize_currency_code(history.get("currency") or "EUR"))

    fx_histories: dict[str, dict[str, Any]] = {}
    for currency in currencies:
        normalized = fx_base_currency(currency)
        if normalized and normalized != "EUR":
            symbol, _ = fx_symbol_for(normalized)
            fx_histories[symbol] = fetch_history(symbol, start, end, refresh=refresh)
    add_revolut_fx_histories(revolut_cash_history, start, end, fx_histories, refresh=refresh)

    holdings: dict[str, Decimal] = {}
    invested_by_asset: dict[str, Decimal] = {}
    invested = ZERO
    proceeds = ZERO
    equity_invested = ZERO
    equity_proceeds = ZERO
    invested_tr = ZERO
    proceeds_tr = ZERO
    invested_other = ZERO
    proceeds_other = ZERO
    trade_index = 0
    ordered_trades = sorted(trades, key=lambda item: (item.date, item.broker, item.asset, item.action))
    series: list[dict[str, Any]] = []

    # Fetch MSCI World prices
    msci_prices = {}
    msci_symbol = ""
    for sym in ["SWDA.MI", "EUNL.DE"]:
        h = fetch_history(sym, start, end, refresh=refresh)
        if h and h.get("status") == "priced" and h.get("prices"):
            msci_prices = h["prices"]
            msci_symbol = sym
            break

    p0 = None
    if msci_prices:
        p0 = previous_price(msci_prices, start)
        if p0 is None:
            sorted_msci_dates = sorted(msci_prices.keys())
            if sorted_msci_dates:
                p0 = msci_prices[sorted_msci_dates[0]]

    # Fetch XEON prices
    xeon_prices = {}
    h_xeon = fetch_history("XEON.DE", start, end, refresh=refresh)
    if h_xeon and h_xeon.get("status") == "priced" and h_xeon.get("prices"):
        xeon_prices = h_xeon["prices"]

    xeon_p0 = None
    if xeon_prices:
        xeon_p0 = previous_price(xeon_prices, start)
        if xeon_p0 is None:
            sorted_xeon_dates = sorted(xeon_prices.keys())
            if sorted_xeon_dates:
                xeon_p0 = xeon_prices[sorted_xeon_dates[0]]

    # Load Eurostat CPI
    cpi_data = fetch_eurostat_cpi()
    
    def get_cpi_value(d: date) -> float | None:
        if not cpi_data:
            return None
        label = f"{d.year:04d}-{d.month:02d}"
        if label in cpi_data:
            return cpi_data[label]
        sorted_labels = sorted(cpi_data.keys())
        best_val = None
        for l in sorted_labels:
            if l <= label:
                best_val = cpi_data[l]
            else:
                break
        if best_val is not None:
            return best_val
        return cpi_data[sorted_labels[-1]] if sorted_labels else None

    start_cpi = get_cpi_value(start)
    live_prices = current_price_overrides(histories, end, refresh=refresh)
    live_fx_prices = current_price_overrides(fx_histories, end, refresh=refresh)
    live_msci_price = {}
    if msci_symbol and msci_prices:
        live_msci_price = current_price_overrides({msci_symbol: {"status": "priced", "prices": msci_prices}}, end, refresh=refresh).get(msci_symbol, {})
    live_xeon_price = {}
    if xeon_prices:
        live_xeon_price = current_price_overrides({"XEON.DE": {"status": "priced", "prices": xeon_prices}}, end, refresh=refresh).get("XEON.DE", {})

    for valuation_date in sorted_dates:
        while trade_index < len(ordered_trades) and ordered_trades[trade_index].date <= valuation_date:
            trade = ordered_trades[trade_index]
            key = trade.isin or trade.asset
            amount, _ = trade_cash_amount(trade)
            holdings[key] = holdings.get(key, ZERO) + trade.quantity_diff
            
            is_tr = (trade.broker.lower() == "trade republic")
            if trade.quantity_diff >= ZERO:
                invested += amount
                if key in equity_keys:
                    equity_invested += amount
                if is_tr:
                    invested_tr += amount
                else:
                    invested_other += amount
                invested_by_asset[key] = invested_by_asset.get(key, ZERO) + amount
            else:
                proceeds += amount
                if key in equity_keys:
                    equity_proceeds += amount
                if is_tr:
                    proceeds_tr += amount
                else:
                    proceeds_other += amount
                invested_by_asset[key] = invested_by_asset.get(key, ZERO) - amount
            trade_index += 1

        market_value = ZERO
        equity_market_value = ZERO
        priced_positions = 0
        unpriced_positions = 0
        equity_priced_positions = 0
        equity_unpriced_positions = 0
        for key, quantity in holdings.items():
            if quantity <= ZERO:
                continue
            ref = refs.get(key, {})
            symbol = ref.get("symbol", "")
            history = histories.get(symbol, {})
            price_point = price_point_for_date(history.get("prices", {}), valuation_date, live_prices.get(symbol))
            price = price_point[0] if price_point else None
            currency = normalize_currency_code(history.get("currency") or "EUR")
            fx_rate = historical_fx_rate(currency, fx_histories, valuation_date, live_fx_prices=live_fx_prices)
            if price is None or fx_rate is None:
                unpriced_positions += 1
                fallback_val = invested_by_asset.get(key, ZERO)
                if fallback_val > ZERO:
                    market_value += fallback_val
                    if key in equity_keys:
                        equity_market_value += fallback_val
                if key in equity_keys:
                    equity_unpriced_positions += 1
                continue
            if currency == "GBp":
                price = price / 100
            position_value = quantity * Decimal(str(price)) * Decimal(str(fx_rate))
            market_value += position_value
            if key in equity_keys:
                equity_market_value += position_value
                equity_priced_positions += 1
            priced_positions += 1

        net_contributions = invested - proceeds
        profit = market_value - net_contributions
        return_pct = (profit / net_contributions * Decimal("100")) if net_contributions > ZERO else ZERO
        
        # Accumulate dividends and cash interest up to valuation_date by broker
        accumulated_dividends_tr = sum((d.amount_eur for d in dividends if d.date <= valuation_date and d.broker.lower() == "trade republic"), ZERO)
        accumulated_dividends_other = sum((d.amount_eur for d in dividends if d.date <= valuation_date and d.broker.lower() != "trade republic"), ZERO)
        equity_dividends = sum(
            (d.amount_eur for d in dividends if d.date <= valuation_date and (d.isin in equity_keys or d.asset in equity_asset_names)), ZERO
        )
        
        accumulated_interest_tr = sum((Decimal(str(i["net_eur"])) for i in interests if i["date"] <= valuation_date and i.get("broker", "").lower() == "trade republic"), ZERO)
        accumulated_interest_bbva = sum((Decimal(str(i["net_eur"])) for i in interests if i["date"] <= valuation_date and i.get("broker", "").lower() == "bbva"), ZERO)
        accumulated_interest_other = sum((Decimal(str(i["net_eur"])) for i in interests if i["date"] <= valuation_date and i.get("broker", "").lower() not in {"trade republic", "bbva"}), ZERO)

        # Get historical cash balances
        tr_cash_bal = sum(item[1] for item in tr_cash_history if item[0] <= valuation_date)
        tr_contrib = sum(item[2] for item in tr_cash_history if item[0] <= valuation_date)
        
        bbva_cash_bal = sum(item[1] for item in bbva_cash_history if item[0] <= valuation_date)
        bbva_contrib = sum(item[2] for item in bbva_cash_history if item[0] <= valuation_date)
        revolut_cash_bal = revolut_cash_balance_eur(revolut_cash_history, valuation_date, fx_histories, live_fx_prices)
        revolut_contrib = revolut_contributions_eur(revolut_cash_history, valuation_date, fx_histories)

        # Reconstruct total market value including cash balance under total return
        total_market_value = market_value + accumulated_dividends_other + accumulated_interest_other
        if include_tr_cash:
            total_market_value += tr_cash_bal
        else:
            total_market_value += accumulated_dividends_tr + accumulated_interest_tr
            
        if include_bbva_cash:
            total_market_value += bbva_cash_bal
        else:
            total_market_value += accumulated_interest_bbva

        if include_revolut_cash:
            total_market_value += revolut_cash_bal

        # Reconstruct total net contributions (Capital at Work) under total return
        total_net_contributions = (invested_other - proceeds_other)
        if include_tr_cash:
            total_net_contributions += tr_contrib
        else:
            total_net_contributions += (invested_tr - proceeds_tr)
            
        if include_bbva_cash:
            total_net_contributions += bbva_contrib

        if include_revolut_cash:
            total_net_contributions += revolut_contrib

        total_profit = total_market_value - total_net_contributions
        total_return_pct = (total_profit / total_net_contributions * Decimal("100")) if total_net_contributions > ZERO else ZERO

        msci_return = None
        msci_price_date = None
        if p0 and p0 > 0:
            price_point = price_point_for_date(msci_prices, valuation_date, live_msci_price)
            if price_point is not None:
                price_t, price_date = price_point
                msci_price_date = price_date.isoformat()
                msci_return = float((Decimal(str(price_t)) - Decimal(str(p0))) / Decimal(str(p0)) * 100)

        xeon_return = None
        xeon_price_date = None
        if xeon_p0 and xeon_p0 > 0:
            price_point = price_point_for_date(xeon_prices, valuation_date, live_xeon_price)
            if price_point is not None:
                price_t, price_date = price_point
                xeon_price_date = price_date.isoformat()
                xeon_return = float((Decimal(str(price_t)) - Decimal(str(xeon_p0))) / Decimal(str(xeon_p0)) * 100)

        # Real Eurozone HICP inflation index
        inflation_return = 0.0
        if start_cpi and start_cpi > 0:
            cpi_t = get_cpi_value(valuation_date)
            if cpi_t:
                inflation_return = float((Decimal(str(cpi_t)) - Decimal(str(start_cpi))) / Decimal(str(start_cpi)) * 100)
        else:
            # Fallback if Eurostat is completely offline
            days_since_start = (valuation_date - start).days
            inflation_return = float(((Decimal("1.02") ** (Decimal(str(days_since_start)) / Decimal("365.25"))) - 1) * 100)

        if market_value > ZERO and (net_contributions > ZERO or market_value > ZERO):
            series.append(
                {
                    "date": valuation_date.isoformat(),
                    "market_value": money(market_value),
                    "equity_market_value": money(equity_market_value),
                    "equity_net_contributions": money(equity_invested - equity_proceeds),
                    "equity_dividends": money(equity_dividends),
                    "equity_priced_positions": equity_priced_positions,
                    "equity_unpriced_positions": equity_unpriced_positions,
                    "total_market_value": money(total_market_value),
                    "net_contributions": money(net_contributions),
                    "total_net_contributions": money(total_net_contributions),
                    "profit": money(profit),
                    "total_profit": money(total_profit),
                    "return_pct": float(return_pct.quantize(Decimal("0.01"))),
                    "total_return_pct": float(total_return_pct.quantize(Decimal("0.01"))),
                    "priced_positions": priced_positions,
                    "unpriced_positions": unpriced_positions,
                    "msci_return_pct": round(msci_return, 2) if msci_return is not None else None,
                    "msci_price_date": msci_price_date,
                    "xeon_return_pct": round(xeon_return, 2) if xeon_return is not None else None,
                    "xeon_price_date": xeon_price_date,
                    "inflation_return_pct": round(inflation_return, 2),
                }
            )

    return {
        "series": series,
        "status": "priced",
        "symbols": sorted({ref.get("symbol", "") for ref in refs.values() if ref.get("symbol")}),
        "variations": calculate_variations(series),
        "year_end_holdings": year_end_holdings(
            trades,
            lambda key, day: statistics_unit_value_eur(key, day, refs, histories, fx_histories, live_prices, live_fx_prices),
            end,
        ),
        "_history_context": {
            "start": start,
            "end": end,
            "histories": histories,
            "fx_histories": fx_histories,
            "msci_prices": msci_prices,
            "msci_symbol": msci_symbol,
            "xeon_prices": xeon_prices,
            "live_prices": live_prices,
            "live_fx_prices": live_fx_prices,
            "live_msci_price": live_msci_price,
            "live_xeon_price": live_xeon_price,
        },
    }


def get_historical_price_in_eur(prices: dict[str, float], fx_prices: dict[str, float], target_date: date, invert: bool, currency: str) -> float | None:
    asset_price = previous_price(prices, target_date)
    if asset_price is None:
        return None
    currency = normalize_currency_code(currency)
    if currency == "GBp":
        asset_price = asset_price / 100
    if fx_prices:
        fx_rate = previous_price(fx_prices, target_date)
        if fx_rate is not None:
            rate = 1 / fx_rate if invert else fx_rate
            return float(Decimal(str(asset_price)) * Decimal(str(rate)))
        return None
    return asset_price


def compute_position_variations(
    asset: str,
    symbol: str,
    currency: str,
    quantity: Decimal,
    current_value_eur: Decimal,
    is_crypto_wallet: bool,
    refresh: bool = False,
    known_splits: Any = None,
    trades: Sequence[Trade] = (),
) -> dict[str, dict[str, float | None]]:
    res: dict[str, dict[str, float | None]] = {
        "1d": {"pct": 0.0, "amount": 0.0},
        "1w": {"pct": 0.0, "amount": 0.0},
        "1m": {"pct": 0.0, "amount": 0.0},
    }
    if quantity <= ZERO:
        return res

    today = date.today()
    start_date = today - timedelta(days=45)

    try:
        if is_crypto_wallet:
            h = fetch_crypto_eur_history(asset, start_date, today, refresh=refresh)
            prices = h.get("prices", {})
            fx_prices = {}
            invert = False
            currency = "EUR"
        else:
            if not symbol:
                return res
            h = fetch_history(symbol, start_date, today, refresh=refresh, known_splits=known_splits)
            prices = h.get("prices", {})
            currency = normalize_currency_code(currency or h.get("currency") or "EUR")
            if currency != "EUR":
                fx_sym, invert = fx_symbol_for(currency)
                fx_h = fetch_history(fx_sym, start_date, today, refresh=refresh)
                fx_prices = fx_h.get("prices", {})
            else:
                fx_prices = {}
                invert = False

        unit_now = current_value_eur / quantity
        for period, target_date in (
            ("1d", today - timedelta(days=1)),
            ("1w", today - timedelta(days=7)),
            ("1m", months_before(today, 1)),
        ):
            raw_price = get_historical_price_in_eur(prices, fx_prices, target_date, invert, currency) if prices else None
            if is_crypto_wallet and raw_price is not None:
                # Crypto trades every day: an older quote means the history stopped, not a quiet market.
                quoted = previous_price_point(prices, target_date)
                if quoted is None or (target_date - quoted[1]).days > CRYPTO_QUOTE_MAX_AGE_DAYS:
                    raw_price = None
            past_price = Decimal(str(raw_price)) if raw_price is not None and raw_price > 0 else None
            traded, paid, received = position_window_flows(trades, target_date, known_splits)
            held_before = quantity - traded
            if held_before < Decimal("0.00000001"):
                held_before = ZERO
            if held_before > ZERO and past_price is None:
                continue
            start_value = held_before * past_price if past_price is not None else ZERO
            # What the window did to the money in this position: today's value against
            # the value held at the start plus what was bought and minus what was sold.
            amount = current_value_eur - start_value - paid + received
            at_stake = start_value + paid
            res[period] = {
                "pct": float((amount / at_stake * Decimal("100")).quantize(Decimal("0.01"))) if at_stake > ZERO else 0.0,
                "amount": float(amount.quantize(Decimal("0.01"))),
                "price_pct": (
                    float(((unit_now / past_price - 1) * Decimal("100")).quantize(Decimal("0.01")))
                    if past_price is not None
                    else None
                ),
            }
    except Exception:
        pass
    return res


def position_window_flows(trades: Sequence[Trade], after: date, splits: Any = None) -> tuple[Decimal, Decimal, Decimal]:
    """Shares bought net of sales after `after`, the money paid for them and the money received.

    Share counts are given in today's units, matching split-adjusted prices. Quantity-only
    corporate actions are skipped: they change the count, not the money in the position.
    """

    traded = paid = received = ZERO
    for trade in trades:
        if trade.date <= after or trade.source in CORPORATE_ACTION_SOURCES:
            continue
        amount, _ = trade_cash_amount(trade)
        traded += trade.quantity_diff * split_factor_since(trade.date, splits)
        if trade.quantity_diff >= ZERO:
            paid += amount
        else:
            received += amount
    return traded, paid, received


def split_factor_since(day: date, splits: Any) -> Decimal:
    """How many of today's shares one share held on `day` has become."""

    factor = Decimal(1)
    if not isinstance(splits, dict):
        return factor
    for raw_day, ratio in splits.items():
        try:
            split_day = date.fromisoformat(str(raw_day)[:10])
            value = Decimal(str(ratio))
        except (TypeError, ValueError, ArithmeticError):
            continue
        if split_day > day and value > ZERO:
            factor *= value
    return factor


def enrich_positions(
    positions: list[dict[str, Any]],
    mappings: dict[str, dict[str, str]],
    refresh: bool = False,
    split_events: dict[str, dict[str, float]] | None = None,
    trades: Sequence[Trade] = (),
) -> dict[str, Any]:
    exposures = read_exposures()
    trades_by_asset: dict[str, list[Trade]] = {}
    for trade in trades:
        trades_by_asset.setdefault(trade.isin or trade.asset, []).append(trade)
    enriched = []
    market_value = ZERO
    unrealized_pl = ZERO
    priced_assets = 0
    unpriced_assets = 0

    for position in positions:
        asset = position["asset"]
        quantity = Decimal(str(position["quantity"]))
        cost = Decimal(str(position["cost_basis_eur"]))
        position_isin = position.get("isin", "")
        known_splits = (split_events or {}).get(position_isin or asset)
        asset_trades = trades_by_asset.get(position_isin or asset, [])
        mapping = mapping_for(asset, position_isin, mappings)
        isin = position_isin or mapping.get("isin", "")
        
        mapping_ticker = mapping.get("ticker", "")
        mapping_exchange = mapping.get("exchange", "")
        position_symbol = position.get("symbol", "")
        
        direct_symbol = yahoo_symbol_from_mapping(mapping_ticker, mapping_exchange)
        if not direct_symbol and position_symbol and not isin:
            direct_symbol = position_symbol

        row = {**position, "isin": isin, "symbol": "", "price": None, "price_currency": "", "market_value_eur": None}
        
        # Resolve symbol upfront to support logo mappings for both open and closed positions
        search_query = isin or position_symbol
        symbol_data = {}
        if (search_query or direct_symbol) and str(position.get("broker") or "").lower() != "crypto wallet":
            symbol_data = resolve_isin(search_query, refresh=refresh, direct_symbol=direct_symbol)
            row["symbol"] = symbol_data.get("symbol", "")

        snapshot_val = position.get("market_value_eur")
        if (
            str(position.get("broker") or "").lower() == "crypto wallet"
            and snapshot_val is not None
            and Decimal(str(snapshot_val)) > ZERO
        ):
            value = Decimal(str(snapshot_val))
            pricing_status = "crypto_wallet"
            price_currency = "EUR"  # the price below is value over quantity, both in EUR
            fetched_at = None
            price_date = None

            # Try to fetch live price dynamically
            if position_symbol:
                try:
                    price_data = fetch_price(position_symbol, refresh=refresh)
                    if price_data.get("status") == "priced":
                        fx = fx_to_eur(price_data.get("currency", "EUR"), refresh=refresh)
                        if fx.get("rate") is not None:
                            price_val = Decimal(str(price_data["price"]))
                            rate_val = Decimal(str(fx["rate"]))
                            value = quantity * price_val * rate_val
                            pricing_status = "priced"
                            fetched_at = price_data.get("fetched_at")
                            price_date = price_data.get("price_date")
                except Exception:
                    pass

            price = value / quantity if quantity > ZERO else ZERO
            row.update(
                {
                    "symbol": position_symbol,
                    "price": float(price) if price > ZERO else None,
                    "price_currency": price_currency,
                    "market_value_eur": money(value),
                    "unrealized_pl_eur": money(value - cost),
                    "unrealized_pl_pct": float(((value - cost) / cost * Decimal("100")).quantize(Decimal("0.01"))) if cost > ZERO else None,
                    "display_pl_eur": money(value - cost),
                    "display_pl_pct": float(((value - cost) / cost * Decimal("100")).quantize(Decimal("0.01"))) if cost > ZERO else None,
                    "pricing_status": pricing_status,
                    "price_date": price_date,
                }
            )
            if fetched_at:
                row["fetched_at"] = fetched_at

            # Compute variations
            pos_vars = compute_position_variations(
                asset=asset,
                symbol=position_symbol,
                currency=price_currency,
                quantity=quantity,
                current_value_eur=value,
                is_crypto_wallet=True,
                refresh=refresh,
                known_splits=known_splits,
                trades=asset_trades,
            )
            row["variations"] = pos_vars

            market_value += value
            unrealized_pl += value - cost
            priced_assets += 1
            row["asset_type"] = determine_asset_type(asset, isin, row["symbol"], row.get("broker", ""), exposures)
            enriched.append(row)
            continue

        def apply_fallback_if_possible(err_status: str):
            nonlocal market_value, unrealized_pl, unpriced_assets
            snapshot_val = position.get("market_value_eur")
            if snapshot_val is not None and snapshot_val > 0:
                row["pricing_status"] = "snapshot"
                row["market_value_eur"] = snapshot_val
                market_value += Decimal(str(snapshot_val))
                snapshot_pl = position.get("display_pl_eur")
                if snapshot_pl is not None:
                    unrealized_pl += Decimal(str(snapshot_pl))
                unpriced_assets += 1

                # Compute variations for fallback snapshot
                is_crypto = str(position.get("broker") or "").lower() == "crypto wallet"
                pos_vars = compute_position_variations(
                    asset=asset,
                    symbol=position_symbol or direct_symbol,
                    currency=position.get("price_currency", "EUR") or "EUR",
                    quantity=quantity,
                    current_value_eur=Decimal(str(snapshot_val)),
                    is_crypto_wallet=is_crypto,
                    refresh=refresh,
                    known_splits=known_splits,
                    trades=asset_trades,
                )
                row["variations"] = pos_vars
            else:
                row["pricing_status"] = err_status
                if err_status == "closed":
                    row["display_pl_eur"] = position.get("realized_pl_eur")
                    row["display_pl_pct"] = position.get("realized_pl_pct")
                else:
                    unpriced_assets += 1
            row["asset_type"] = determine_asset_type(asset, isin, row.get("symbol", ""), row.get("broker", ""), exposures)
            enriched.append(row)

        if quantity <= ZERO:
            apply_fallback_if_possible("closed")
            continue
            
        if not search_query and not direct_symbol:
            apply_fallback_if_possible("missing_isin")
            continue

        if symbol_data.get("status") != "resolved":
            row["pricing_error"] = symbol_data.get("error", "")
            apply_fallback_if_possible(symbol_data.get("status", "unresolved"))
            continue

        price_data = fetch_price(row["symbol"], refresh=refresh)
        if price_data.get("status") != "priced":
            row["pricing_error"] = price_data.get("error", "")
            apply_fallback_if_possible(price_data.get("status", "price_error"))
            continue

        fx = fx_to_eur(price_data.get("currency", "EUR"), refresh=refresh)
        if fx.get("rate") is None:
            row["pricing_error"] = f"Could not convert {price_data.get('currency')} to EUR."
            apply_fallback_if_possible(fx.get("status", "fx_error"))
            continue

        price = Decimal(str(price_data["price"]))
        rate = Decimal(str(fx["rate"]))
        value = quantity * price * rate
        row.update(
            {
                "price": float(price),
                "price_currency": price_data.get("currency", "EUR"),
                "market_value_eur": money(value),
                "unrealized_pl_eur": money(value - cost),
                "unrealized_pl_pct": float(((value - cost) / cost * Decimal("100")).quantize(Decimal("0.01"))) if cost > ZERO else None,
                "display_pl_eur": money(value - cost),
                "display_pl_pct": float(((value - cost) / cost * Decimal("100")).quantize(Decimal("0.01"))) if cost > ZERO else None,
                "pricing_status": "priced",
                "fetched_at": price_data.get("fetched_at"),
                "price_date": price_data.get("price_date"),
            }
        )

        # Compute variations
        pos_vars = compute_position_variations(
            asset=asset,
            symbol=row["symbol"],
            currency=price_data.get("currency", "EUR"),
            quantity=quantity,
            current_value_eur=value,
            is_crypto_wallet=False,
            refresh=refresh,
            known_splits=known_splits,
            trades=asset_trades,
        )
        row["variations"] = pos_vars

        market_value += value
        unrealized_pl += value - cost
        priced_assets += 1
        row["asset_type"] = determine_asset_type(asset, isin, row["symbol"], row.get("broker", ""), exposures)
        enriched.append(row)

    return {
        "positions": sorted(enriched, key=lambda item: (not item["is_open"], item["asset"])),
        "market_value": money(market_value),
        "unrealized_pl": money(unrealized_pl),
        "priced_assets": priced_assets,
        "unpriced_assets": unpriced_assets,
    }


class RunningTotals:
    """Cumulative sums of dated ``(day, first, second)`` events, read for increasing days."""

    def __init__(self, events: list[tuple[date, Decimal, Decimal]]) -> None:
        self._events = sorted(events, key=lambda item: item[0])
        self._index = 0
        self._totals = (ZERO, ZERO)

    def through(self, day: date) -> tuple[Decimal, Decimal]:
        first, second = self._totals
        while self._index < len(self._events) and self._events[self._index][0] <= day:
            _day, amount, other = self._events[self._index]
            first += amount
            second += other
            self._index += 1
        self._totals = (first, second)
        return self._totals


def statistics_unit_value_eur(
    asset: str,
    day: date,
    refs: dict[str, dict[str, str]],
    histories: dict[str, dict[str, Any]],
    fx_histories: dict[str, dict[str, Any]],
    live_prices: dict[str, Any],
    live_fx_prices: dict[str, Any],
) -> Decimal | None:
    """EUR value of one unit on ``day``, or None without a quote or an exchange rate."""

    ref = refs.get(asset) or next(
        (value for key, value in refs.items() if value.get("isin") == asset or key == asset), None
    )
    symbol = (ref or {}).get("symbol", "")
    history = histories.get(symbol) if symbol else None
    if not history or history.get("status") != "priced":
        return None
    price_point = price_point_for_date(history.get("prices", {}), day, live_prices.get(symbol))
    if price_point is None:
        return None
    value = Decimal(str(price_point[0]))
    currency = normalize_currency_code(history.get("currency") or "EUR")
    if currency == "EUR":
        return value
    fx_symbol, invert = fx_symbol_for(fx_base_currency(currency))
    fx_history = fx_histories.get(fx_symbol) or {}
    fx_point = price_point_for_date(fx_history.get("prices") or {}, day, live_fx_prices.get(fx_symbol)) if fx_history.get("prices") else None
    if fx_point is None or not fx_point[0] or fx_point[0] <= 0:
        return None
    if currency == "GBp":
        value /= Decimal(100)
    rate = Decimal(str(fx_point[0]))
    return value / rate if invert else value * rate


MIN_ANNUALISED_RETURNS = 60
XEON_RISK_FREE_COVERAGE = 0.8


def daily_return_summary(values: list[float], excess: list[float] | None = None) -> dict[str, Any]:
    """Sample statistics of daily returns; twin of dailyReturnSummary in static/app.js.

    Variance and volatility are sample (n-1) estimates. Annualised volatility and
    the Sharpe ratio need MIN_ANNUALISED_RETURNS returns: on a week of data they are
    noise (a calm +1% week reads as a Sharpe of 40), so below that they are None.
    The Sharpe ratio is mean(excess) / std(excess) * sqrt(252) of the daily excess
    returns; no excess series means no Sharpe ratio (the cash proxy itself).
    """
    count = len(values)
    mean = sum(values) / count if count else None
    variance = sum((value - mean) ** 2 for value in values) / (count - 1) if count > 1 and mean is not None else None
    std = math.sqrt(variance) if variance is not None else None
    enough = count >= MIN_ANNUALISED_RETURNS
    sharpe = None
    if enough and excess is not None and len(excess) > 1:
        excess_mean = sum(excess) / len(excess)
        excess_std = math.sqrt(sum((value - excess_mean) ** 2 for value in excess) / (len(excess) - 1))
        if excess_std > 0:
            sharpe = excess_mean / excess_std * math.sqrt(252)
    return {
        "days": count,
        "mean_daily_return_pct": mean * 100 if mean is not None else None,
        "daily_variance_pct": variance * 10000 if variance is not None else None,
        "daily_volatility_pct": std * 100 if std is not None else None,
        "annualized_volatility_pct": std * math.sqrt(252) * 100 if enough and std is not None else None,
        "sharpe_ratio": sharpe,
        "best_daily_return_pct": max(values) * 100 if values else None,
        "worst_daily_return_pct": min(values) * 100 if values else None,
        "sample_too_small": not enough,
    }


def return_series_statistics(rows: list[dict[str, Any]], key: str, fallback_annual_rate: float) -> dict[str, Any]:
    """Risk statistics of one return column of the daily rows; twin of calculateReturnStats in static/app.js.

    The risk-free return of each row is XEON's return on that row (zero on a day its
    quote did not move: the accrual shows in the next quote), so the Sharpe ratio
    measures the excess over cash day by day. Only when XEON quotes cover less than
    XEON_RISK_FREE_COVERAGE of the window's days does the fixed configured rate stand in.
    """
    portfolio_rows = [row for row in rows if row.get(key) is not None]
    msci_rows = [row for row in rows if row.get("msci_return") is not None]
    xeon = [float(row["xeon_return"]) for row in rows if row.get("xeon_return") is not None]
    covered = sum(1 for row in portfolio_rows if row.get("xeon_return") is not None)
    use_xeon = bool(portfolio_rows) and covered >= XEON_RISK_FREE_COVERAGE * len(portfolio_rows)
    fixed_daily = float(fallback_annual_rate) / 252

    def risk_free(row: dict[str, Any]) -> float:
        return float(row.get("xeon_return") or 0.0) if use_xeon else fixed_daily

    def excess(selected: list[dict[str, Any]], column: str) -> list[float]:
        return [float(row[column]) - risk_free(row) for row in selected]

    return {
        "portfolio": daily_return_summary([float(row[key]) for row in portfolio_rows], excess(portfolio_rows, key)),
        "msci": daily_return_summary([float(row["msci_return"]) for row in msci_rows], excess(msci_rows, "msci_return")),
        "xeon": daily_return_summary(xeon),
        "risk_free": {
            "source": "xeon" if use_xeon else "fixed",
            "annual_rate": None if use_xeon else float(fallback_annual_rate),
        },
    }


def calculate_portfolio_statistics(trades, mappings, person=PRIMARY_PORTFOLIO_ID, broker="all", history_context=None):
    if not trades:
        return None
    trades = split_adjusted_trade_history(trades)
    start_date = min(trade.date for trade in trades)
    end_date = date.today()
    if start_date >= end_date:
        return None
        
    dates_list = []
    curr = start_date
    while curr <= end_date:
        if curr.weekday() < 5:
            dates_list.append(curr)
        curr += timedelta(days=1)
        
    if not dates_list:
        return None
        
    tr_cash_events, bbva_cash_events, revolut_cash_events = load_cash_histories(person)

    broker_lower = (broker or "all").strip().lower()
    dividends = read_portfolio_dividends(person)
    interests = read_cash_interests(person)
    # Same filter as the valuation series: with one broker selected, another
    # broker's dividend must not show up as a return day of this one.
    if broker_lower != "all":
        dividends = [d for d in dividends if d.broker.lower() == broker_lower]
        interests = [i for i in interests if str(i.get("broker") or "").lower() == broker_lower]

    refs = build_instrument_refs(trades, mappings, refresh=False)
    history_context = history_context or {}
    context_histories = history_context.get("histories", {}) if isinstance(history_context, dict) else {}
    histories = {}
    currencies = set()
    for ref in refs.values():
        symbol = ref.get("symbol", "")
        if not symbol: continue
        history = context_histories.get(symbol) or fetch_history(symbol, start_date - timedelta(days=30), end_date, refresh=False)
        histories[symbol] = history
        if history.get("status") == "priced":
            currencies.add(normalize_currency_code(history.get("currency") or "EUR"))
            
    fx_histories = dict(history_context.get("fx_histories", {}) if isinstance(history_context, dict) else {})
    for currency in currencies:
        normalized = fx_base_currency(currency)
        if normalized and normalized != "EUR":
            symbol, _ = fx_symbol_for(normalized)
            if symbol not in fx_histories:
                fx_histories[symbol] = fetch_history(symbol, start_date - timedelta(days=30), end_date, refresh=False)
    add_revolut_fx_histories(revolut_cash_events, start_date, end_date, fx_histories, refresh=False)
            
    live_prices = dict(history_context.get("live_prices", {}) if isinstance(history_context, dict) else {})
    live_fx_prices = dict(history_context.get("live_fx_prices", {}) if isinstance(history_context, dict) else {})
    live_msci_price = dict(history_context.get("live_msci_price", {}) if isinstance(history_context, dict) else {})
    live_xeon_price = dict(history_context.get("live_xeon_price", {}) if isinstance(history_context, dict) else {})

    msci_prices = history_context.get("msci_prices", {}) if isinstance(history_context, dict) else {}
    msci_symbol = history_context.get("msci_symbol", "") if isinstance(history_context, dict) else ""
    if not msci_prices:
        for sym in ["SWDA.MI", "EUNL.DE"]:
            h = fetch_history(sym, start_date - timedelta(days=30), end_date, refresh=False)
            if h and h.get("status") == "priced" and h.get("prices"):
                msci_prices = h["prices"]
                msci_symbol = sym
                break

    xeon_prices = history_context.get("xeon_prices", {}) if isinstance(history_context, dict) else {}
    if not xeon_prices:
        h_xeon = fetch_history("XEON.DE", start_date - timedelta(days=30), end_date, refresh=False)
        if h_xeon and h_xeon.get("status") == "priced" and h_xeon.get("prices"):
            xeon_prices = h_xeon["prices"]

    include_tr_cash = (broker_lower == "all" or broker_lower == "trade republic")
    include_bbva_cash = (broker_lower == "all" or broker_lower == "bbva")
    include_revolut_cash = broker_lower == "all"
    
    filtered_trades = trades
    if broker_lower != "all":
        filtered_trades = [t for t in trades if t.broker.lower() == broker_lower]
        
    ordered_trades = sorted(filtered_trades, key=lambda item: item.date)
    
    daily_metrics = []
    holdings = {}
    cost_basis = {}
    # EUR value of one unit the last time an asset had both a price and an FX rate.
    # A day without a quote (or without a rate) keeps that value instead of
    # counting the position as 0 or its foreign-currency amount as euros.
    last_unit_value_eur: dict[str, Decimal] = {}
    invested_other = ZERO
    proceeds_other = ZERO
    invested_tr = ZERO
    proceeds_tr = ZERO
    trade_idx = 0
    # Running totals of dated events, advanced day by day instead of re-summing
    # every event for every day.
    tr_running = RunningTotals([(item[0], item[1], item[2]) for item in tr_cash_events]) if include_tr_cash else None
    bbva_running = RunningTotals([(item[0], item[1], item[2]) for item in bbva_cash_events]) if include_bbva_cash else None
    dividend_running = RunningTotals(
        [(div.date, div.amount_eur, ZERO) for div in dividends if div.broker.lower() != "trade republic"]
    )
    interest_running = RunningTotals(
        [
            (i["date"], Decimal(str(i["net_eur"])), ZERO)
            for i in interests
            if i.get("broker", "").lower() not in {"trade republic", "bbva"}
        ]
    )

    for d in dates_list:
        while trade_idx < len(ordered_trades) and ordered_trades[trade_idx].date <= d:
            t = ordered_trades[trade_idx]
            asset = t.isin or t.asset
            amount, _ = trade_cash_amount(t)
            is_tr = (t.broker.lower() == "trade republic")
            
            if t.quantity_diff >= ZERO:
                holdings[asset] = holdings.get(asset, ZERO) + t.quantity_diff
                cost_basis[asset] = cost_basis.get(asset, ZERO) + amount
                if is_tr:
                    invested_tr += amount
                else:
                    invested_other += amount
            else:
                sell_qty = abs(t.quantity_diff)
                prev_qty = holdings.get(asset, ZERO)
                prev_cost = cost_basis.get(asset, ZERO)
                if prev_qty > ZERO:
                    removed_cost = min(prev_cost, prev_cost * sell_qty / prev_qty)
                else:
                    removed_cost = ZERO
                cost_basis[asset] = max(ZERO, prev_cost - removed_cost)
                holdings[asset] = max(ZERO, prev_qty - sell_qty)
                if is_tr:
                    proceeds_tr += amount
                else:
                    proceeds_other += amount
            trade_idx += 1
            
        sec_mv = ZERO
        for asset, qty in holdings.items():
            if qty <= ZERO: continue
            unit_value = statistics_unit_value_eur(
                asset, d, refs, histories, fx_histories, live_prices, live_fx_prices
            )
            if unit_value is not None:
                last_unit_value_eur[asset] = unit_value
            else:
                unit_value = last_unit_value_eur.get(asset)
            if unit_value is None:
                # Never quoted yet: carry it at cost so buying it is not a loss.
                sec_mv += cost_basis.get(asset, ZERO)
                continue
            sec_mv += unit_value * qty

        tr_cash_bal, tr_contrib = tr_running.through(d) if tr_running else (ZERO, ZERO)
        bbva_cash_bal, bbva_contrib = bbva_running.through(d) if bbva_running else (ZERO, ZERO)
        revolut_cash_bal = revolut_cash_balance_eur(revolut_cash_events, d, fx_histories, live_fx_prices) if include_revolut_cash else ZERO
        revolut_contrib = revolut_contributions_eur(revolut_cash_events, d, fx_histories) if include_revolut_cash else ZERO

        accumulated_dividends_other = dividend_running.through(d)[0]
        accumulated_interest_other = interest_running.through(d)[0]
        
        # Total Return metrics
        total_mv = sec_mv + accumulated_dividends_other + accumulated_interest_other + tr_cash_bal + bbva_cash_bal + revolut_cash_bal
        total_nc = (invested_other - proceeds_other) + tr_contrib + bbva_contrib + revolut_contrib
        
        # Price Return metrics
        price_mv = sec_mv
        price_nc = (invested_other - proceeds_other) + (invested_tr - proceeds_tr)
        
        msci_point = price_point_for_date(msci_prices, d, live_msci_price if msci_symbol else None)
        msci_price = msci_point[0] if msci_point else None
        msci_price_date = msci_point[1] if msci_point else None

        xeon_point = price_point_for_date(xeon_prices, d, live_xeon_price)
        xeon_price = xeon_point[0] if xeon_point else None
        xeon_price_date = xeon_point[1] if xeon_point else None
            
        daily_metrics.append({
            'date': d,
            'total_mv': float(total_mv),
            'total_nc': float(total_nc),
            'price_mv': float(price_mv),
            'price_nc': float(price_nc),
            'msci': float(msci_price) if msci_price else None,
            'msci_date': msci_price_date,
            'xeon': float(xeon_price) if xeon_price else None,
            'xeon_date': xeon_price_date,
        })
        
    # Compute returns for both
    total_returns = []
    price_returns = []
    daily_returns = []
    
    for i in range(1, len(daily_metrics)):
        prev = daily_metrics[i-1]
        curr = daily_metrics[i]
        
        # Total Return
        total_cf = curr['total_nc'] - prev['total_nc']
        total_denom = prev['total_mv'] + max(total_cf, 0)
        total_ret = None
        if total_denom > 0:
            total_ret = (curr['total_mv'] - prev['total_mv'] - total_cf) / total_denom
            total_returns.append(total_ret)
            
        # Price Return
        price_cf = curr['price_nc'] - prev['price_nc']
        price_denom = prev['price_mv'] + max(price_cf, 0)
        price_ret = None
        if price_denom > 0:
            price_ret = (curr['price_mv'] - prev['price_mv'] - price_cf) / price_denom
            price_returns.append(price_ret)
            
        # MSCI World
        p_prev = prev['msci']
        p_curr = curr['msci']
        msci_ret = None
        if p_prev and p_curr and p_prev > 0 and curr.get("msci_date") != prev.get("msci_date"):
            msci_ret = (p_curr - p_prev) / p_prev

        # XEON
        x_prev = prev['xeon']
        x_curr = curr['xeon']
        xeon_ret = None
        if x_prev and x_curr and x_prev > 0 and curr.get("xeon_date") != prev.get("xeon_date"):
            xeon_ret = (x_curr - x_prev) / x_prev

        daily_returns.append({
            "date": curr["date"].isoformat(),
            "total_return": float(total_ret) if total_ret is not None else None,
            "price_return": float(price_ret) if price_ret is not None else None,
            "msci_return": float(msci_ret) if msci_ret is not None else None,
            "xeon_return": float(xeon_ret) if xeon_ret is not None else None,
        })
            
    if not total_returns or not price_returns:
        return None

    rf_annual = SETTINGS.annual_risk_free_rate
    return {
        "total_return": return_series_statistics(daily_returns, "total_return", rf_annual),
        "price_return": return_series_statistics(daily_returns, "price_return", rf_annual),
        "days_evaluated": len(total_returns),
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "daily_returns": daily_returns,
    }


def _build_dashboard_payload(
    refresh: bool = False,
    person: str = PRIMARY_PORTFOLIO_ID,
    berkshire_mode: str = "stock",
    proxy_mode: str = "off",
    broker: str = "all",
    live_only: str = "off",
) -> dict[str, Any]:
    person = configured_portfolio_id(person)
    berkshire_mode = normalize_berkshire_mode(berkshire_mode)
    proxy_mode = normalize_proxy_mode(proxy_mode)
    broker = (broker or "all").strip().lower()
    ensure_legacy_statements_imported(person)
    profile = portfolio_profile(person)
    # A profile without trades is shown from its holdings snapshot, when it has one;
    # one with only bank data (a joint account) has empty investment sections.
    if (
        person != PRIMARY_PORTFOLIO_ID
        and profile is not None
        and profile.snapshot_pattern
        and not get_movement_store().movements(person, ("trade",))
    ):
        return family_dashboard_payload(person, refresh=refresh, berkshire_mode=berkshire_mode, proxy_mode=proxy_mode, broker=broker, live_only=live_only)

    trades, source = read_ledger_trades(person)
    # The Fineco tax estimate spans the whole account (loss credit, cross-broker cost),
    # whatever broker or live-only filter the view applies.
    ledger_trades = trades
    dividends = read_ledger_dividends(person)
    wallet_positions = read_crypto_wallet_positions(person)

    # Get all brokers first (unfiltered)
    all_brokers = sorted(list(set(t.broker for t in trades if t.broker) | set(d.broker for d in dividends if d.broker)))
    if wallet_positions:
        all_brokers = sorted(set(all_brokers) | {str(position.get("broker") or "Crypto Wallet") for position in wallet_positions})

    # Filter by broker
    if broker != "all":
        trades = [t for t in trades if t.broker.lower() == broker]
        dividends = [d for d in dividends if d.broker.lower() == broker]
        wallet_positions = [p for p in wallet_positions if str(p.get("broker") or "").lower() == broker]

    manual_mappings = read_mappings()
    mappings = broker_listing_mappings(ledger_trades, manual_mappings)

    # Filter by live_only
    if live_only == "on":
        live_trades = []
        for t in trades:
            mapping = mapping_for(t.asset, t.isin, mappings)
            direct_symbol = yahoo_symbol_from_mapping(mapping.get("ticker", ""), mapping.get("exchange", ""))
            if not direct_symbol and t.isin:
                direct_symbol = resolve_isin(t.isin).get("symbol", "")
            is_crypto = t.broker.lower() == "crypto wallet"
            if direct_symbol or is_crypto:
                live_trades.append(t)
        trades = live_trades
        dividends = [d for d in dividends if any(t.asset == d.asset for t in trades)]
        if wallet_positions:
            wallet_positions = [p for p in wallet_positions if p.get("pricing_status") != "snapshot"]
    fineco_tax_estimates = estimate_fineco_sell_taxes(ledger_trades, tax_fund_classifier(mappings))
    summary = summarize_trades(trades, fineco_tax_estimates)
    if wallet_positions:
        summary["positions"].extend(wallet_positions)
        if broker == "crypto wallet" and not summary["series"]:
            wallet_net = sum((Decimal(str(position.get("cost_basis_eur") or 0)) for position in wallet_positions), ZERO)
            if wallet_net <= ZERO:
                wallet_net = sum((Decimal(str(position.get("market_value_eur") or 0)) for position in wallet_positions), ZERO)
            summary["series"] = [
                {
                    "date": crypto_wallet_transaction_start_date().isoformat(),
                    "invested": money(wallet_net),
                    "proceeds": 0.0,
                    "net_contributions": money(wallet_net),
                    "open_cost_basis": money(wallet_net),
                    "realized_pl": 0.0,
                    "fees": 0.0,
                    "taxes": 0.0,
                },
                {
                    "date": date.today().isoformat(),
                    "invested": money(wallet_net),
                    "proceeds": 0.0,
                    "net_contributions": money(wallet_net),
                    "open_cost_basis": money(wallet_net),
                    "realized_pl": 0.0,
                    "fees": 0.0,
                    "taxes": 0.0,
                }
            ]
            summary["totals"]["invested"] = money(wallet_net)
            summary["totals"]["net_contributions"] = money(wallet_net)
            summary["totals"]["open_cost_basis"] = money(wallet_net)
    refresh_price_cache(position_price_symbols(summary["positions"], mappings), force=refresh)
    dividend_summary = summarize_dividends(dividends)
    contribution_summary = (
        crypto_wallet_contributions(wallet_positions)
        if broker == "crypto wallet" and wallet_positions
        else summarize_net_contributions(trades)
    )
    priced = enrich_positions(
        summary["positions"],
        mappings,
        refresh=False,
        split_events=corporate_action_split_events(trades),
        trades=trades,
    )
    distribution = calculate_distribution(
        priced["positions"],
        read_exposures(berkshire_mode=berkshire_mode, proxy_mode=proxy_mode),
        berkshire_mode=berkshire_mode,
        proxy_mode=proxy_mode,
    )
    merge_wallet = broker == "all" and bool(wallet_positions)
    if wallet_positions:
        # Today's point must hold the wallet at live prices, as the headline does, not at
        # the value saved the last time the wallets were read.
        wallet_positions = live_wallet_positions(priced["positions"])
    valuation = (
        crypto_wallet_valuation(wallet_positions)
        if broker == "crypto wallet" and wallet_positions
        else calculate_valuation_series(
            trades,
            mappings,
            refresh=False,
            person=person,
            broker=broker,
            extra_flow_dates=crypto_wallet_flow_dates() if merge_wallet else None,
        )
    )
    if merge_wallet and valuation.get("series"):
        # The wallet is priced on every date of the all-broker history, and that history
        # on every wallet transaction date, so each merged point adds same-day values.
        main_dates = {date.fromisoformat(point["date"]) for point in valuation["series"]}
        valuation = merge_crypto_wallet_series(valuation, crypto_wallet_valuation(wallet_positions, extra_dates=main_dates))

    extra_frictions = read_ledger_frictions(person)
    if broker != "all":
        extra_frictions = [f for f in extra_frictions if f.broker.lower() == broker]

    frictions = summarize_frictions(
        trade_friction_events(trades) + inferred_fineco_sell_tax_events(trades, fineco_tax_estimates) + extra_frictions,
        priced["market_value"],
        priced["positions"],
    )
    expenses = summarize_expense_events(read_ledger_expenses(person))
    mapped_assets = set(manual_mappings)
    trade_assets = {trade.asset for trade in trades} | {str(position.get("asset") or "") for position in wallet_positions}
    assets_without_isin = {
        position["asset"]
        for position in summary["positions"]
        if position["is_open"] and not position.get("isin") and not mapping_for(position["asset"], "", mappings).get("isin")
    }

    # Load dividends and cash interests to compute final total returns
    dividends = read_ledger_dividends(person)
    interests = read_ledger_interests(person)
    if broker != "all":
        dividends = [d for d in dividends if d.broker.lower() == broker]
        interests = [i for i in interests if i.get("broker", "").lower() == broker]
    accumulated_dividends = sum((d.amount_eur for d in dividends), ZERO)
    accumulated_interest = sum((Decimal(str(i["net_eur"])) for i in interests), ZERO)
    total_market_value = Decimal(str(priced["market_value"])) + accumulated_dividends + accumulated_interest

    totals = {
        **summary["totals"],
        "market_value": priced["market_value"],
        "total_market_value": float(total_market_value.quantize(Decimal("0.01"))),
        "unrealized_pl": priced["unrealized_pl"],
        "estimated_total_value": money(Decimal(str(priced["market_value"]))),
        "priced_assets": priced["priced_assets"],
        "unpriced_assets": priced["unpriced_assets"],
    }
    if valuation["series"]:
        totals["return_pct"] = valuation["series"][-1]["return_pct"]
        totals["total_return_pct"] = valuation["series"][-1]["total_return_pct"]
        totals["historical_profit"] = valuation["series"][-1]["profit"]
        totals["historical_total_profit"] = valuation["series"][-1]["total_profit"]
        totals["total_market_value"] = valuation["series"][-1]["total_market_value"]
        totals["total_net_contributions"] = valuation["series"][-1]["total_net_contributions"]
    totals["variations"] = valuation.get("variations", {})

    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "person": person,
        "person_name": PRIMARY_PORTFOLIO_NAME if person == PRIMARY_PORTFOLIO_ID or profile is None else profile.display_name,
        "berkshire_mode": berkshire_mode,
        "proxy_mode": proxy_mode,
        "trade_file": source["relative_path"],
        "trade_source": source["kind"],
        "mapping_file": configured_path_label(MAPPINGS_CSV),
        "trade_count": len(trades),
        "asset_count": len(trade_assets),
        "date_range": {
            "start": min(trade.date for trade in trades).isoformat() if trades else None,
            "end": max(trade.date for trade in trades).isoformat() if trades else None,
        },
        "totals": totals,
        "series": summary["series"],
        "valuation_series": valuation["series"],
        "valuation_status": {
            "status": valuation["status"],
            "symbols": valuation.get("symbols", []),
        },
        "year_end_holdings": valuation.get("year_end_holdings", []),
        "positions": priced["positions"],
        "distribution": distribution,
        "dividends": dividend_summary,
        "cash_interests": summarize_cash_interests(read_ledger_interests(person)),
        "expenses": expenses,
        "net_contributions": contribution_summary,
        "frictions": frictions,
        "mapping_status": {
            "missing_in_mapping": sorted(assets_without_isin),
            "extra_in_mapping": sorted(mapped_assets - trade_assets),
            "filled_isins": sum(1 for value in manual_mappings.values() if value.get("isin")),
            "total_rows": len(manual_mappings),
        },
        "brokers": all_brokers,
        "stats": calculate_portfolio_statistics(
            trades,
            mappings,
            person=person,
            broker=broker,
            history_context=valuation.get("_history_context", {}),
        ),
    }
    if payload["stats"] and wallet_positions:
        # Daily statistics are built from trades. The wallet's value history is priced
        # only at month ends before the last 35 days (or is a single snapshot), so
        # merging it would book a month of crypto moves on one day. Say it is left out.
        payload["stats"]["excludes_crypto_wallet"] = True
    open_price_dates = [
        str(position["price_date"])
        for position in payload["positions"]
        if position.get("is_open") and position.get("pricing_status") == "priced" and position.get("price_date")
    ]
    payload["pricing_as_of"] = min(open_price_dates) if open_price_dates else None
    payload["news_symbols"] = news_symbols_from_payload(payload)
    return payload


def dashboard_payload(
    refresh: bool = False,
    person: str = PRIMARY_PORTFOLIO_ID,
    berkshire_mode: str = "stock",
    proxy_mode: str = "off",
    broker: str = "all",
    live_only: str = "off",
    allow_stale: bool = True,
) -> dict[str, Any]:
    """Return a persistent snapshot unless the caller explicitly refreshes it."""

    person = configured_portfolio_id(person)
    berkshire_mode = normalize_berkshire_mode(berkshire_mode)
    proxy_mode = normalize_proxy_mode(proxy_mode)
    broker = (broker or "all").strip().lower()
    live_only = "on" if live_only == "on" else "off"
    path = dashboard_cache_path(person, berkshire_mode, proxy_mode, broker, live_only)
    signature = dashboard_source_signature()
    if not refresh:
        cached = read_dashboard_cache(path, signature)
        if cached is not None:
            return cached
        if allow_stale:
            cached = read_dashboard_cache(path, signature, allow_expired=True)
            if cached is not None:
                queue_dashboard_refresh(path, dict(person=person, berkshire_mode=berkshire_mode,
                    proxy_mode=proxy_mode, broker=broker, live_only=live_only), force=False)
                return cached

    with _DASHBOARD_CACHE_LOCK:
        build_lock = _DASHBOARD_BUILD_LOCKS.setdefault(path, threading.Lock())
    with build_lock:
        signature = dashboard_source_signature()
        if not refresh:
            cached = read_dashboard_cache(path, signature)
            if cached is not None:
                return cached
        payload = _build_dashboard_payload(
            refresh=refresh,
            person=person,
            berkshire_mode=berkshire_mode,
            proxy_mode=proxy_mode,
            broker=broker,
            live_only=live_only,
        )
        # If inputs changed during calculation, retain the starting signature so
        # the next request refreshes again instead of calling old values current.
        write_dashboard_cache(path, signature, payload)
        return payload


def queue_dashboard_refresh(path: Path, options: dict[str, Any], force: bool = True) -> dict[str, Any]:
    """Deduplicate selections and serialize expensive work on the small Pi."""
    with _PRICE_REFRESH_JOBS_LOCK:
        job = _PRICE_REFRESH_JOBS.get(path)
        if job and job.get("status") == "running":
            return dict(job)
        if not force and job and job.get("status") == "error" and time.monotonic() - job.get("finished_monotonic", 0) < 60:
            return dict(job)
        if len(_PRICE_REFRESH_JOBS) >= 32:
            for previous_path, previous in list(_PRICE_REFRESH_JOBS.items()):
                if previous.get("status") != "running":
                    del _PRICE_REFRESH_JOBS[previous_path]
            if len(_PRICE_REFRESH_JOBS) >= 32:
                return {"status": "error", "error": "Refresh queue is full; saved values remain available. Try again shortly."}
        job = {"status": "running", "started_at": datetime.now().isoformat(timespec="seconds")}
        _PRICE_REFRESH_JOBS[path] = job
        _DASHBOARD_REFRESH_POOL.submit(run_portfolio_price_refresh, path, options, force)
        return dict(job)


def run_portfolio_price_refresh(path: Path, options: dict[str, Any], force: bool = True) -> None:
    """Rebuild a dashboard without holding an HTTP request open for minutes."""

    try:
        payload = dashboard_payload(refresh=force, allow_stale=False, **options)
    except Exception as exc:
        update = {"status": "error", "error": str(exc)}
    else:
        update = {
            "status": "done",
            "generated_at": payload.get("generated_at"),
            "pricing_as_of": payload.get("pricing_as_of"),
        }
    with _PRICE_REFRESH_JOBS_LOCK:
        job = _PRICE_REFRESH_JOBS.get(path)
        if job is not None:
            job.update(update)
            job["finished_at"] = datetime.now().isoformat(timespec="seconds")
            job["finished_monotonic"] = time.monotonic()


NEWS_SYMBOL_EXCLUDE = {"", "USD", "EUR", "GBP", "USDC-USD", "BTC-USD", "ETH-USD", "TON-USD", "TON11419-USD"}


def normalize_news_symbol(raw: str) -> str:
    symbol = str(raw or "").strip().upper()
    if not symbol:
        return ""
    symbol = symbol.replace("/", "-")
    if symbol in NEWS_SYMBOL_EXCLUDE or " " in symbol:
        return ""
    if not re.fullmatch(r"[A-Z0-9.-]{1,15}", symbol):
        return ""
    return symbol


def news_symbols_from_payload(payload: dict[str, Any], limit: int = 14) -> list[str]:
    scores: dict[str, Decimal] = {}

    for position in payload.get("positions", []):
        if not position.get("is_open"):
            continue
        if str(position.get("asset_class") or "").lower() == "crypto":
            continue
        isin = str(position.get("isin") or "").upper()
        asset = str(position.get("asset") or "")
        if isin.startswith(("IE", "LU", "NL")) or " acc" in asset.lower() or "etf" in asset.lower():
            continue
        symbol = normalize_news_symbol(position.get("symbol") or "")
        if symbol:
            scores[symbol] = scores.get(symbol, ZERO) + Decimal(str(position.get("market_value_eur") or 0)) + Decimal("1000000")

    for row in payload.get("distribution", {}).get("rows", []):
        symbol = normalize_news_symbol(row.get("holding_ticker") or "")
        if not symbol or symbol.isdigit():
            continue
        scores[symbol] = scores.get(symbol, ZERO) + Decimal(str(row.get("market_value_eur") or 0))

    return [symbol for symbol, _ in sorted(scores.items(), key=lambda item: item[1], reverse=True)[:limit]]


def normalize_news_symbols(symbols: list[str] | tuple[str, ...] | None, limit: int = 14) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in symbols or []:
        symbol = normalize_news_symbol(raw)
        if not symbol or symbol in seen:
            continue
        seen.add(symbol)
        normalized.append(symbol)
        if len(normalized) >= limit:
            break
    return normalized


def parse_rss_date(raw: str) -> str:
    if not raw:
        return ""
    try:
        parsed = email.utils.parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return raw
    if parsed.tzinfo:
        parsed = parsed.astimezone(timezone.utc)
    return parsed.strftime("%Y-%m-%d %H:%M UTC")


def fetch_symbol_news(symbol: str, limit: int = 6) -> list[dict[str, Any]]:
    query = urllib.parse.urlencode({"s": symbol, "region": "US", "lang": "en-US"})
    url = f"https://feeds.finance.yahoo.com/rss/2.0/headline?{query}"
    req = urllib.request.Request(url, headers={"User-Agent": "portfolio-dashboard/1.0"})
    with urllib.request.urlopen(req, timeout=12) as response:
        raw = response.read()

    root = ET.fromstring(raw)
    items: list[dict[str, Any]] = []
    for item in root.findall(".//item")[:limit]:
        title = " ".join((item.findtext("title", default="") or "").split())
        link = (item.findtext("link", default="") or "").strip()
        if not title or not link:
            continue
        items.append(
            {
                "symbol": symbol,
                "title": title,
                "link": link,
                "published": parse_rss_date(item.findtext("pubDate", default="") or ""),
                "source": item.findtext("source", default="") or "Yahoo Finance",
            }
        )
    return items


def portfolio_news_payload(
    person: str = PRIMARY_PORTFOLIO_ID,
    berkshire_mode: str = "stock",
    proxy_mode: str = "off",
    broker: str = "all",
    refresh: bool = False,
    live_only: str = "off",
    symbols: list[str] | None = None,
) -> dict[str, Any]:
    symbols = normalize_news_symbols(symbols)
    if not symbols:
        payload = dashboard_payload(refresh=False, person=person, berkshire_mode=berkshire_mode, proxy_mode=proxy_mode, broker=broker, live_only=live_only)
        symbols = normalize_news_symbols(payload.get("news_symbols") or news_symbols_from_payload(payload))
    cache = get_news_cache()
    cache_key = "|".join([person, berkshire_mode, proxy_mode, broker, live_only, ",".join(symbols)])
    cached = cache.get(cache_key) if isinstance(cache, dict) else None
    now = int(time.time())
    if not refresh and cached and now - int(cached.get("fetched_at_ts", 0)) < NEWS_TTL_SECONDS:
        return cached.get("payload", {})

    rows: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    seen: set[str] = set()
    # Feeds are fetched side by side: one by one, a slow feed made the request wait
    # up to 12 seconds per symbol.
    with ThreadPoolExecutor(max_workers=min(6, max(1, len(symbols)))) as pool:
        futures = [pool.submit(fetch_symbol_news, symbol) for symbol in symbols]
    for symbol, future in zip(symbols, futures):
        try:
            for item in future.result():
                dedupe_key = item["link"] or f"{item['symbol']}:{item['title']}"
                if dedupe_key in seen:
                    continue
                seen.add(dedupe_key)
                rows.append(item)
        except Exception as exc:
            errors.append({"symbol": symbol, "error": str(exc)})

    rows.sort(key=lambda item: item.get("published") or "", reverse=True)
    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": "Yahoo Finance RSS",
        "symbols": symbols,
        "count": len(rows),
        "errors": errors,
        "items": rows[:40],
        "status": "available" if rows else "unavailable",
    }
    if isinstance(cache, dict):
        cache[cache_key] = {"fetched_at_ts": now, "payload": result}
        for key, entry in list(cache.items()):
            if not isinstance(entry, dict) or now - int(entry.get("fetched_at_ts") or 0) > NEWS_CACHE_KEEP_SECONDS:
                cache.pop(key, None)
        save_json(NEWS_CACHE, cache)
    return result


EXPORT_PERIOD_LABELS = {
    "1w": "Last 1 week",
    "1m": "Last 1 month",
    "ytd": "Year to date",
    "1y": "Last 1 year",
    "custom": "Custom range",
    "all": "All time",
}


def export_period_label(period: str, custom_start: date | None = None) -> str:
    if (period or "").lower() == "custom" and custom_start is not None:
        return f"Since {custom_start.strftime('%d %b %Y').lstrip('0')}"
    return EXPORT_PERIOD_LABELS.get((period or "all").lower(), "All time")


def export_value(value: Any) -> Any:
    if isinstance(value, (str, int, float)) or value is None:
        return value
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=True)
    return str(value)


def export_sheet_name(name: str) -> str:
    clean = re.sub(r"[\[\]\*\?/\\:]", " ", name).strip()[:31]
    return clean or "Sheet"


def export_rows_from_dicts(rows: list[dict[str, Any]], columns: list[tuple[str, str]]) -> list[list[Any]]:
    output = [[label for _, label in columns]]
    for row in rows:
        output.append([export_value(row.get(key)) for key, _ in columns])
    return output


def sorted_by_market_value(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows or [], key=lambda row: float(row.get("market_value_eur") or 0), reverse=True)


def dividend_yearly_export_rows(dividends: dict[str, Any]) -> list[dict[str, Any]]:
    yearly: dict[str, dict[str, Any]] = {}
    for row in dividends.get("rows", []) or []:
        year = str(row.get("date") or "")[:4]
        if not year:
            continue
        bucket = yearly.setdefault(year, {"year": year, "amount_eur": 0.0, "tax_eur": 0.0, "gross_eur": 0.0, "count": 0})
        bucket["amount_eur"] += float(row.get("amount_eur") or 0)
        bucket["tax_eur"] += float(row.get("tax_eur") or 0)
        bucket["gross_eur"] += float(row.get("gross_eur") or 0)
        bucket["count"] += 1
    return [
        {
            "year": year,
            "count": values["count"],
            "amount_eur": round(values["amount_eur"], 2),
            "tax_eur": round(values["tax_eur"], 2),
            "gross_eur": round(values["gross_eur"], 2),
        }
        for year, values in sorted(yearly.items(), reverse=True)
    ]


def add_xlsx_sheet(workbook: Workbook, title: str, rows: list[list[Any]]) -> None:
    ws = workbook.create_sheet(export_sheet_name(title))
    for row in rows:
        ws.append(row)
    for worksheet_row in ws.iter_rows():
        for cell in worksheet_row:
            # openpyxl turns any string starting with "=" into a live formula;
            # exported statement text must stay plain text.
            if cell.data_type == "f":
                cell.data_type = "s"
    for column_cells in ws.columns:
        width = min(42, max(10, max(len(str(cell.value or "")) for cell in column_cells) + 2))
        ws.column_dimensions[column_cells[0].column_letter].width = width
    ws.freeze_panes = "A2"


def dashboard_export_context(
    payload: dict[str, Any],
    person: str,
    berkshire_mode: str,
    proxy_mode: str,
    broker: str,
    live_only: str,
    period: str,
    custom_start: date | None = None,
) -> list[list[Any]]:
    totals = payload.get("totals", {})
    date_range = payload.get("date_range", {})
    window = export_window_metrics(payload, period, custom_start)
    toggles = [
        f"Person: {payload.get('person_name') or person}",
        f"Window: {export_period_label(period, custom_start)}",
        f"Broker: {broker}",
        f"Berkshire: {'13F look-through' if berkshire_mode == 'lookthrough' else 'stock'}",
        f"Composition: {'proxy gaps on' if proxy_mode == 'on' else 'official only'}",
        f"Assets: {'live only' if live_only == 'on' else 'all assets'}",
        "Vs MSCI World: shown",
        "Vs inflation: shown",
    ]
    return [
        ["Generated at", payload.get("generated_at")],
        ["Person", payload.get("person_name") or person],
        ["Window", export_period_label(period, custom_start)],
        ["Broker", broker],
        ["Berkshire mode", berkshire_mode],
        ["Proxy mode", proxy_mode],
        ["Live filter", "Live only" if live_only == "on" else "All assets"],
        ["Vs MSCI World", "Shown"],
        ["Vs inflation", "Shown"],
        ["Toggles", " | ".join(toggles)],
        ["Date range", f"{date_range.get('start') or '-'} to {date_range.get('end') or '-'}"],
        ["Market value EUR", totals.get("market_value")],
        ["Return %", window["return_pct"]],
        ["Return basis", window["return_basis"]],
        ["Unrealized P/L EUR", totals.get("unrealized_pl")],
        ["Unrealized P/L basis", "Holdings open today, since purchase"],
        ["Realized P/L EUR", window["realized_pl"]],
        ["Net contributions EUR", window["net_contributions"]],
        ["Realized P/L and net contributions basis", window["flows_basis"]],
        ["Priced assets", totals.get("priced_assets")],
        ["Unpriced assets", totals.get("unpriced_assets")],
    ]


def export_window_start(end: date, period: str, custom_start: date | None = None) -> date | None:
    """First day of an exported window, as periodWindowStart in static/app.js sets it."""
    period = (period or "all").lower()
    if period == "ytd":
        return date(end.year, 1, 1)
    if period == "1w":
        return end - timedelta(days=7)
    if period == "1m":
        return months_before(end, 1)
    if period == "1y":
        return months_before(end, 12)
    if period == "custom":
        return custom_start
    return None


def export_period_series(
    series: list[dict[str, Any]],
    period: str,
    custom_start: date | None = None,
) -> list[dict[str, Any]]:
    """The window's valuation points, chosen as filterByPeriod in static/app.js chooses them.

    A window's return is measured from the value at its start, so when the start falls
    between two points the nearer one is the base (31 December for year to date).
    """
    if not series:
        return []
    start = export_window_start(date.fromisoformat(series[-1]["date"]), period, custom_start)
    if start is None:
        return series
    days = [date.fromisoformat(row["date"]) for row in series]
    first = next((index for index, day in enumerate(days) if day >= start), None)
    if first is None:
        return []
    if first > 0 and start - days[first - 1] <= days[first] - start:
        first -= 1
    return series[first:]


def export_window_metrics(
    payload: dict[str, Any],
    period: str,
    custom_start: date | None = None,
) -> dict[str, Any]:
    """Return, realised P/L and net contributions of the exported window, as the page shows them.

    Twin of periodMetrics in static/app.js (price mode). The return is time-weighted over
    the window; with fewer than two valuation points it falls back to the simple return
    since the first trade, and says so. Trades count from the day after the window's
    base point, whose close already holds that day's trades.
    """
    totals = payload.get("totals", {})
    series = payload.get("valuation_series") or []
    values = export_period_series(series, period, custom_start)
    result: dict[str, Any] = {
        "return_pct": totals.get("return_pct"),
        "return_basis": "Simple return since the first trade (profit / net contributions)",
        "realized_pl": totals.get("realized_pl"),
        "net_contributions": totals.get("net_contributions"),
        "flows_basis": "Since the first trade",
    }
    if len(values) >= 2:
        twr = time_weighted_return_pct(values, "market_value", "net_contributions", "profit")
        if twr is not None:
            result["return_pct"] = round(twr, 2)
            result["return_basis"] = f"Time-weighted, {values[0]['date']} to {values[-1]['date']}"
    cash_series = payload.get("series") or []
    start = export_window_start(date.fromisoformat(series[-1]["date"]), period, custom_start) if series else None
    if start is not None and cash_series:
        if values:
            # A window that opens before the first point starts from nothing.
            opens_before_history = values[0] is series[0] and start < date.fromisoformat(series[0]["date"])
            cutoff = None if opens_before_history else values[0]["date"]
            base = next((row for row in reversed(cash_series) if cutoff and str(row["date"]) <= cutoff), None)
            result["flows_basis"] = f"Trades after {cutoff}" if cutoff else "Every trade: the window opens before the first one"
        else:
            base = next((row for row in reversed(cash_series) if str(row["date"]) < start.isoformat()), None)
            result["flows_basis"] = f"Trades from {start.isoformat()}"
        last = cash_series[-1]
        result["realized_pl"] = round(float(last.get("realized_pl") or 0) - float((base or {}).get("realized_pl") or 0), 2)
        result["net_contributions"] = round(
            float(last.get("net_contributions") or 0) - float((base or {}).get("net_contributions") or 0), 2
        )
    return result


def export_period_rows_by_date(
    rows: list[dict[str, Any]],
    period: str,
    custom_start: date | None = None,
) -> list[dict[str, Any]]:
    if not rows:
        return []
    period = (period or "all").lower()
    if period == "all":
        return rows
    parsed_dates: list[date] = []
    for row in rows:
        try:
            parsed_dates.append(date.fromisoformat(str(row.get("date") or "")))
        except ValueError:
            continue
    if not parsed_dates:
        return []
    end = max(parsed_dates)
    start = export_window_start(end, period, custom_start) or date.min
    output: list[dict[str, Any]] = []
    for row in rows:
        try:
            row_date = date.fromisoformat(str(row.get("date") or ""))
        except ValueError:
            continue
        if row_date >= start:
            output.append(row)
    return output


def expense_category_export_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, dict[str, Any]] = {}
    total_outflow = ZERO
    for row in rows:
        if expense_row_kind(row) != "spend":
            continue
        amount = Decimal(str(row.get("amount_eur") or 0))
        category = str(row.get("category") or "Uncategorized")
        bucket = grouped.setdefault(category, {"category": category, "amount_eur": ZERO, "count": 0})
        bucket["amount_eur"] += amount
        bucket["count"] += 1
        total_outflow += amount
    output = []
    for values in grouped.values():
        amount = values["amount_eur"]
        output.append(
            {
                "category": values["category"],
                "amount_eur": money(amount),
                "count": values["count"],
                "share_pct": float((amount / total_outflow * Decimal("100")).quantize(Decimal("0.01"))) if total_outflow else None,
            }
        )
    return sorted(output, key=lambda item: float(item.get("amount_eur") or 0), reverse=True)


def normalized_return_delta(first: dict[str, Any], last: dict[str, Any], key: str) -> float:
    first_val = float(first.get(key) or 0)
    last_val = float(last.get(key) or 0)
    base = 1 + first_val / 100
    if abs(base) <= 1e-6:
        return 0.0
    return round(((1 + last_val / 100) / base - 1) * 100, 2)


def benchmark_export_rows(
    payload: dict[str, Any],
    period: str,
    custom_start: date | None = None,
) -> list[dict[str, Any]]:
    series = export_period_series(payload.get("valuation_series", []) or [], period, custom_start)
    if not series:
        return []
    first = series[0]
    last = series[-1]
    # The window's time-weighted return, as the overview and the page report it; the
    # ratio of two since-start simple returns is not a window return once money moves.
    portfolio = round(time_weighted_return_pct(series, "market_value", "net_contributions", "profit") or 0.0, 2)
    msci = normalized_return_delta(first, last, "msci_return_pct")
    xeon = normalized_return_delta(first, last, "xeon_return_pct")
    inflation = normalized_return_delta(first, last, "inflation_return_pct")
    return [
        {"metric": "Portfolio return", "value_pct": portfolio, "comparison": ""},
        {"metric": "MSCI World return", "value_pct": msci, "comparison": ""},
        {"metric": "XEON return", "value_pct": xeon, "comparison": ""},
        {"metric": "Eurozone inflation", "value_pct": inflation, "comparison": ""},
        {"metric": "Portfolio vs MSCI World", "value_pct": round(portfolio - msci, 2), "comparison": "Outperformance" if portfolio >= msci else "Underperformance"},
        {"metric": "Portfolio vs XEON", "value_pct": round(portfolio - xeon, 2), "comparison": "Outperformance" if portfolio >= xeon else "Underperformance"},
        {"metric": "Portfolio vs inflation", "value_pct": round(portfolio - inflation, 2), "comparison": "Real gain" if portfolio >= inflation else "Real loss"},
    ]


def build_export_tables(
    payload: dict[str, Any],
    context_rows: list[list[Any]],
    period: str,
    custom_start: date | None = None,
) -> dict[str, list[list[Any]]]:
    distribution = payload.get("distribution", {})
    dividends = payload.get("dividends", {})
    contributions = payload.get("net_contributions", {})
    frictions = payload.get("frictions", {})
    expenses = payload.get("expenses", {})
    expense_rows = export_period_rows_by_date(expenses.get("rows", []) or [], period, custom_start)
    expense_credit_rows = [row for row in expense_rows if expense_row_kind(row) == "credits"]
    return {
        "Overview": [["Field", "Value"], *context_rows],
        "Benchmark Comparison": export_rows_from_dicts(benchmark_export_rows(payload, period, custom_start), [
            ("metric", "Metric"),
            ("value_pct", "Value %"),
            ("comparison", "Comparison"),
        ]),
        "Holdings": export_rows_from_dicts(sorted_by_market_value(payload.get("positions", [])), [
            ("asset", "Asset"),
            ("asset_type", "Type"),
            ("isin", "ISIN"),
            ("symbol", "Symbol"),
            ("quantity", "Quantity"),
            ("price", "Price"),
            ("price_currency", "Currency"),
            ("market_value_eur", "Market value EUR"),
            ("cost_basis_eur", "Cost EUR"),
            ("display_pl_eur", "P/L EUR"),
            ("display_pl_pct", "P/L %"),
            ("pricing_status", "Status"),
        ]),
        "Distribution": export_rows_from_dicts(distribution.get("underlying", []), [
            ("holding", "Asset"),
            ("holding_ticker", "Ticker"),
            ("market_value_eur", "Value EUR"),
            ("weight_pct", "Weight %"),
        ]),
        "Sectors": export_rows_from_dicts(distribution.get("sectors", []), [
            ("sector", "Sector"),
            ("market_value_eur", "Value EUR"),
            ("weight_pct", "Weight %"),
        ]),
        "Geographies": export_rows_from_dicts(distribution.get("geographies", []), [
            ("geo", "Geo area"),
            ("market_value_eur", "Value EUR"),
            ("weight_pct", "Weight %"),
        ]),
        "Asset Classes": export_rows_from_dicts(distribution.get("asset_classes", []), [
            ("asset_class", "Asset class"),
            ("market_value_eur", "Value EUR"),
            ("weight_pct", "Weight %"),
        ]),
        "Missing Composition": export_rows_from_dicts(distribution.get("missing", []), [
            ("asset", "Asset"),
            ("isin", "ISIN"),
            ("market_value_eur", "Value EUR"),
            ("status", "Status"),
        ]),
        "Dividends Yearly": export_rows_from_dicts(dividend_yearly_export_rows(dividends), [
            ("year", "Year"),
            ("count", "Payments"),
            ("amount_eur", "Net EUR"),
            ("tax_eur", "Tax EUR"),
            ("gross_eur", "Gross EUR"),
        ]),
        "Dividends Payments": export_rows_from_dicts(dividends.get("rows", []), [
            ("date", "Date"),
            ("broker", "Broker"),
            ("asset", "Asset"),
            ("isin", "ISIN"),
            ("amount_eur", "Net EUR"),
            ("tax_eur", "Tax EUR"),
            ("gross_eur", "Gross EUR"),
        ]),
        "Contributions": export_rows_from_dicts(contributions.get("by_date", []), [
            ("date", "Date"),
            ("buys_eur", "Buys EUR"),
            ("sells_eur", "Sells EUR"),
            ("net_eur", "Net EUR"),
        ]),
        "Frictions": export_rows_from_dicts(frictions.get("rows", []), [
            ("date", "Date"),
            ("broker", "Broker"),
            ("type", "Type"),
            ("description", "Description"),
            ("amount_eur", "Amount EUR"),
        ]),
        "Expense Categories": export_rows_from_dicts(expense_category_export_rows(expense_rows), [
            ("category", "Category"),
            ("count", "Rows"),
            ("amount_eur", "Amount EUR"),
            ("share_pct", "Outflow share %"),
        ]),
        "Expense Rows": export_rows_from_dicts(expense_rows, [
            ("date", "Date"),
            ("source_label", "Source"),
            ("merchant", "Merchant"),
            ("description", "Description"),
            ("flow_kind", "Flow kind"),
            ("category", "Category"),
            ("subcategory", "Subcategory"),
            ("amount_eur", "Amount EUR"),
            ("currency", "Currency"),
            ("native_amount", "Native amount"),
            ("confidence", "Confidence"),
        ]),
        "Expense Credits": export_rows_from_dicts(expense_credit_rows, [
            ("date", "Date"),
            ("source_label", "Source"),
            ("merchant", "Merchant"),
            ("description", "Description"),
            ("category", "Category"),
            ("subcategory", "Subcategory"),
            ("amount_eur", "Amount EUR"),
            ("currency", "Currency"),
            ("native_amount", "Native amount"),
        ]),
    }


def build_xlsx_export(tables: dict[str, list[list[Any]]]) -> io.BytesIO:
    workbook = Workbook()
    workbook.remove(workbook.active)
    for title, rows in tables.items():
        add_xlsx_sheet(workbook, title, rows)
    output = io.BytesIO()
    workbook.save(output)
    output.seek(0)
    return output


REPORT_KINDS = ("full", "share", "tax")
REPORT_TOP_ITEMS = 9


def report_points_between(series: list[dict[str, Any]], start: date | None, end: date | None) -> list[dict[str, Any]]:
    """Valuation points from ``start`` to ``end``; the base is the point nearest ``start`` (31 December for a year)."""

    points = [row for row in series if end is None or date.fromisoformat(row["date"]) <= end]
    if not points or start is None:
        return points
    days = [date.fromisoformat(row["date"]) for row in points]
    first = next((index for index, day in enumerate(days) if day >= start), None)
    if first is None:
        return []
    if first > 0 and start - days[first - 1] <= days[first] - start:
        first -= 1
    return points[first:]


def report_benchmark_delta(first: dict[str, Any], last: dict[str, Any], key: str) -> float | None:
    """Change of a since-start benchmark return between two points, or None without a quote."""

    if first.get(key) is None or last.get(key) is None:
        return None
    base = 1 + float(first[key]) / 100
    return None if abs(base) <= 1e-6 else ((1 + float(last[key]) / 100) / base - 1) * 100


def report_window_returns(points: list[dict[str, Any]]) -> dict[str, float | None]:
    if len(points) < 2:
        return {"portfolio": None, "msci": None, "inflation": None}
    return {
        "portfolio": time_weighted_return_pct(points, "market_value", "net_contributions", "profit"),
        "msci": report_benchmark_delta(points[0], points[-1], "msci_return_pct"),
        "inflation": report_benchmark_delta(points[0], points[-1], "inflation_return_pct"),
    }


def report_period_returns(series: list[dict[str, Any]], end: date) -> list[dict[str, Any]]:
    """Returns over the usual windows and each calendar year before the current one."""

    if len(series) < 2:
        return []
    first = date.fromisoformat(series[0]["date"])
    rows = []
    for label, start in (("1m", months_before(end, 1)), ("ytd", date(end.year, 1, 1)), ("1y", months_before(end, 12)), ("all", None)):
        if start is not None and start <= first:
            continue
        rows.append({"label": label, **report_window_returns(report_points_between(series, start, end))})
    for year in range(end.year - 1, first.year - 1, -1):
        returns = report_window_returns(report_points_between(series, date(year, 1, 1), date(year, 12, 31)))
        if returns["portfolio"] is not None:
            rows.append({"label": str(year), "partial_from": first.isoformat() if first > date(year, 1, 1) else None, **returns})
    return rows


def report_return_series(points: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Cumulative time-weighted return of the window at each point, with the benchmarks."""

    if len(points) < 2:
        return []
    growth = time_weighted_growth(points, "market_value", "net_contributions", "profit")
    if growth is None:
        return []
    first = points[0]
    return [
        {
            "date": row["date"],
            "portfolio": (factor - 1) * 100,
            "msci": report_benchmark_delta(first, row, "msci_return_pct"),
            "inflation": report_benchmark_delta(first, row, "inflation_return_pct"),
        }
        for row, factor in zip(points, growth)
    ]


def report_risk(stats: dict[str, Any] | None, after: date, end: date) -> dict[str, Any] | None:
    """Volatility, Sharpe ratio, largest fall and extreme days of the window's daily returns."""

    rows = [row for row in (stats or {}).get("daily_returns") or [] if after < date.fromisoformat(row["date"]) <= end]
    if len(rows) < 2:
        return None
    summary = return_series_statistics(rows, "price_return", SETTINGS.annual_risk_free_rate)

    def describe(key: str, name: str) -> dict[str, Any]:
        selected = [row for row in rows if row.get(key) is not None]
        level = peak = 1.0
        peak_day = selected[0]["date"] if selected else None
        worst: dict[str, Any] = {"pct": 0.0, "peak": None, "trough": None}
        for row in selected:
            level *= 1 + float(row[key])
            if level > peak:
                peak, peak_day = level, row["date"]
            fall = (level / peak - 1) * 100
            if fall < worst["pct"]:
                worst = {"pct": fall, "peak": peak_day, "trough": row["date"]}
        best_row = max(selected, key=lambda row: float(row[key]), default=None)
        worst_row = min(selected, key=lambda row: float(row[key]), default=None)
        figures = summary.get(name) or {}
        return {
            "volatility_pct": figures.get("annualized_volatility_pct"),
            "sharpe": figures.get("sharpe_ratio"),
            "drawdown": worst if worst["peak"] else {"pct": 0.0},
            "best_pct": float(best_row[key]) * 100 if best_row else None,
            "best_day": best_row["date"] if best_row else None,
            "worst_pct": float(worst_row[key]) * 100 if worst_row else None,
            "worst_day": worst_row["date"] if worst_row else None,
        }

    return {"days": len(rows), "portfolio": describe("price_return", "portfolio"), "msci": describe("msci_return", "msci")}


def report_asset_type(position: dict[str, Any]) -> str:
    kind = str(position.get("asset_type") or "").upper()
    if kind == "ETF":
        return "etf"
    if kind in {"STOCK", "EQUITY"}:
        return "stock"
    if kind in {"CUR", "CRYPTO", "CRYPTOCURRENCY"} or str(position.get("asset_class") or "") == "Crypto":
        return "crypto"
    return "other"


def report_broker_shares(position: dict[str, Any]) -> dict[str, float]:
    """How a position's shares are split across brokers, from its buys and sells."""

    trades = position.get("trades") or []
    if not trades:
        return {str(position.get("broker") or "Crypto Wallet"): 1.0}
    held: dict[str, float] = {}
    for trade in trades:
        if trade.get("side") == "corporate":
            continue
        sign = 1 if trade.get("side") == "buy" else -1
        held[trade["broker"]] = held.get(trade["broker"], 0.0) + sign * float(trade.get("quantity") or 0)
    positive = {broker: quantity for broker, quantity in held.items() if quantity > 1e-9}
    total = sum(positive.values())
    if not total:
        return {str(trades[-1].get("broker") or ""): 1.0}
    return {broker: quantity / total for broker, quantity in positive.items()}


def report_top(items: list[dict[str, Any]], name_key: str, limit: int = REPORT_TOP_ITEMS) -> list[dict[str, Any]]:
    """The largest items by value, the rest summed into one "Other" row."""

    ordered = sorted(items, key=lambda item: float(item.get("market_value_eur") or 0), reverse=True)
    rows = [{"name": item.get(name_key) or "Other", "value": float(item.get("market_value_eur") or 0), "weight": float(item.get("weight_pct") or 0)} for item in ordered]
    if len(rows) <= limit + 1:
        return rows
    rest = rows[limit:]
    return [*rows[:limit], {"name": "Other", "value": sum(row["value"] for row in rest), "weight": sum(row["weight"] for row in rest)}]


def report_in_window(day: Any, after: date | None, end: date | None = None) -> bool:
    try:
        value = date.fromisoformat(str(day)[:10])
    except ValueError:
        return False
    return (after is None or value > after) and (end is None or value <= end)


def report_sells(positions: list[dict[str, Any]], after: date | None, end: date | None) -> list[dict[str, Any]]:
    """Every sale in the window with its average cost and pre-tax result."""

    rows = []
    for position in positions:
        for trade in position.get("trades") or []:
            if trade.get("side") != "sell" or not report_in_window(trade.get("date"), after, end):
                continue
            result = float(trade.get("realized_pl_eur") or 0)
            cost = float(trade["cost_eur"]) if trade.get("cost_eur") is not None else float(trade.get("amount_eur") or 0) - result
            rows.append({
                "date": trade["date"],
                "broker": trade.get("broker") or "",
                "asset": position.get("asset") or "",
                "symbol": position.get("symbol") or "",
                "isin": position.get("isin") or "",
                "type": report_asset_type(position),
                "closed": not position.get("is_open"),
                "quantity": float(trade.get("quantity") or 0),
                "proceeds": cost + result,
                "cost": cost,
                "result": result,
            })
    return sorted(rows, key=lambda row: row["date"])


def report_household(expenses: dict[str, Any], start: date | None) -> dict[str, Any] | None:
    """Income and expenses of the window, as the page counts them (own-account transfers left out)."""

    totals = {"income": 0.0, "spend": 0.0, "credits": 0.0}
    by_year: dict[str, dict[str, float]] = {}
    by_month: dict[str, dict[str, float]] = {}
    categories: dict[str, float] = {}
    for row in expenses.get("rows") or []:
        if row.get("internal") or (start is not None and not report_in_window(row.get("date"), start - timedelta(days=1))):
            continue
        kind = expense_row_kind(row)
        amount = float(row.get("amount_eur") or 0)
        if kind == "refund":
            kind, amount = "spend", -amount
        if kind not in totals:
            continue
        totals[kind] += amount
        day = str(row.get("date") or "")
        for bucket in (by_year.setdefault(day[:4], {"income": 0.0, "spend": 0.0}), by_month.setdefault(day[:7], {"income": 0.0, "spend": 0.0})):
            if kind in bucket:
                bucket[kind] += amount
        if kind == "spend":
            category = str(row.get("category") or "Uncategorized")
            categories[category] = categories.get(category, 0.0) + amount
    if not any(totals.values()):
        return None
    spend = totals["spend"] or 1.0
    category_rows = [{"market_value_eur": amount, "weight_pct": amount / spend * 100, "category": name} for name, amount in categories.items() if amount > 0]
    return {
        "totals": {**totals, "net": totals["income"] - totals["spend"]},
        "by_year": [{"year": year, **values, "net": values["income"] - values["spend"]} for year, values in sorted(by_year.items(), reverse=True)],
        "by_month": [{"month": month, **values, "net": values["income"] - values["spend"]} for month, values in sorted(by_month.items(), reverse=True)[:12]],
        "categories": report_top(category_rows, "category", 11),
        "coverage": [{"source": row.get("source"), "first": row.get("first_date"), "last": row.get("last_date")} for row in expenses.get("coverage") or [] if row.get("first_date")],
        # Named groups (a trip, a semester abroad) with transactions in the window, all of their rows counted.
        "groups": [
            {"name": group.get("name") or "", "start": group.get("start") or group.get("first_date"), "end": group.get("end") or group.get("last_date"),
             "spend": float(group.get("spend_eur") or 0), "money_in": float(group.get("income_eur") or 0) + float(group.get("credits_eur") or 0),
             "net": float(group.get("net_eur") or 0)}
            for group in expenses.get("groups") or []
            if group.get("count") and (start is None or str(group.get("last_date") or "") >= start.isoformat())
        ],
    }


def report_tax_years(payload: dict[str, Any], first_year: int, end: date) -> list[dict[str, Any]]:
    """For each calendar year: sales, dividends, interest, costs and holdings at the start and end."""

    positions = payload.get("positions") or []
    dividends = (payload.get("dividends") or {}).get("rows") or []
    interest = (payload.get("cash_interests") or {}).get("payments") or []
    frictions = (payload.get("frictions") or {}).get("rows") or []
    holdings = payload.get("year_end_holdings") or []
    years = []
    for year in range(end.year, first_year - 1, -1):
        after, until = date(year - 1, 12, 31), min(date(year, 12, 31), end)
        sales = report_sells(positions, after, until)
        realised: dict[tuple[str, str], dict[str, Any]] = {}
        for sale in sales:
            bucket = realised.setdefault((sale["broker"], sale["type"]), {"broker": sale["broker"], "type": sale["type"], "gains": 0.0, "losses": 0.0})
            bucket["gains" if sale["result"] >= 0 else "losses"] += sale["result"]
        year_dividends = sorted(
            ({"date": row["date"], "broker": row.get("broker") or "", "asset": row.get("asset") or "", "isin": row.get("isin") or "",
              "gross": float(row.get("gross_eur") or 0), "withheld": float(row.get("tax_eur") or 0), "net": float(row.get("amount_eur") or 0)}
             for row in dividends if report_in_window(row.get("date"), after, until)),
            key=lambda row: (row["broker"], row["date"]),
        )
        year_interest: dict[str, dict[str, Any]] = {}
        for row in interest:
            if report_in_window(row.get("date"), after, until):
                bucket = year_interest.setdefault(row.get("broker") or "", {"broker": row.get("broker") or "", "count": 0, "gross": 0.0, "withheld": 0.0, "net": 0.0})
                bucket["count"] += 1
                bucket["gross"] += float(row.get("gross_eur") or 0)
                bucket["withheld"] += float(row.get("tax_eur") or 0)
                bucket["net"] += float(row.get("net_eur") or 0)
        costs: dict[tuple[str, str, bool], dict[str, Any]] = {}
        for row in frictions:
            if row.get("type") not in {"cost", "tax"} or not report_in_window(row.get("date"), after, until):
                continue
            key = (row.get("broker") or "", row["type"], bool(row.get("estimated")))
            bucket = costs.setdefault(key, {"broker": key[0], "type": key[1], "estimated": key[2], "count": 0, "amount": 0.0})
            bucket["count"] += 1
            bucket["amount"] += float(row.get("amount_eur") or 0)
        gains = sum(row["gains"] for row in realised.values())
        losses = sum(row["losses"] for row in realised.values())
        year_costs = list(costs.values())
        year_holdings = [
            {"broker": row["broker"], "asset": row["asset"], "isin": row.get("isin") or "", "start_quantity": row["start_quantity"], "start_value": row["start_value_eur"],
             "end_quantity": row["end_quantity"], "end_value": row["end_value_eur"], "days": row["days_held"]}
            for row in holdings if row.get("year") == year
        ]
        years.append({
            "year": year,
            "as_of": until.isoformat(),
            "partial": until < date(year, 12, 31),
            "summary": {
                "gains": gains, "losses": losses, "net": gains + losses,
                "dividends_gross": sum(row["gross"] for row in year_dividends),
                "dividends_withheld": sum(row["withheld"] for row in year_dividends),
                "interest_gross": sum(row["gross"] for row in year_interest.values()),
                "interest_withheld": sum(row["withheld"] for row in year_interest.values()),
                "costs": sum(row["amount"] for row in year_costs if row["type"] == "cost"),
                "taxes": sum(row["amount"] for row in year_costs if row["type"] == "tax" and not row["estimated"]),
                "estimated": sum(row["amount"] for row in year_costs if row["estimated"]),
            },
            "realised_by": [{**row, "net": row["gains"] + row["losses"]} for row in sorted(realised.values(), key=lambda item: (item["broker"], item["type"]))],
            "sales": sales,
            "sales_total": {key: sum(row[key] for row in sales) for key in ("proceeds", "cost", "result")},
            "dividends": year_dividends,
            "dividends_total": {key: sum(row[key] for row in year_dividends) for key in ("gross", "withheld", "net")},
            "interest": sorted(year_interest.values(), key=lambda row: row["broker"]),
            "costs": sorted(year_costs, key=lambda row: (row["broker"], row["type"], row["estimated"])),
            "holdings": year_holdings,
        })
    return years


def build_portfolio_report(
    payload: dict[str, Any],
    kind: str,
    period: str,
    custom_start: date | None = None,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The figures of the PDF report (pdf_report.render lays them out).

    ``full`` is the whole report with the income and expenses summary, ``share`` the
    same without anything about personal spending, ``tax`` the per-year tax summary.
    """

    kind = kind if kind in REPORT_KINDS else "full"
    period = (period or "all").lower()
    options = options or {}
    series = payload.get("valuation_series") or []
    points = export_period_series(series, period, custom_start)
    end = date.fromisoformat(points[-1]["date"]) if points else date.today()
    window_base = date.fromisoformat(points[0]["date"]) if points else end
    after = None if period == "all" else window_base
    broker = str(options.get("broker") or "all")
    broker_label = None if broker.lower() == "all" else next((name for name in payload.get("brokers") or [] if name.lower() == broker.lower()), broker)
    report: dict[str, Any] = {
        "kind": kind,
        "person_name": payload.get("person_name") or payload.get("person") or "",
        "period": period,
        "period_start": custom_start.isoformat() if period == "custom" and custom_start else None,
        "start": window_base.isoformat(),
        "end": end.isoformat(),
        "prices_as_of": payload.get("pricing_as_of"),
        "generated_at": str(payload.get("generated_at") or date.today().isoformat())[:10],
        "broker_label": broker_label,
        "options": {key: bool(options.get(key)) for key in ("live_only", "berkshire_lookthrough", "proxy")},
    }
    positions = payload.get("positions") or []
    if kind == "tax":
        activity = [str(trade.get("date") or "") for row in positions for trade in row.get("trades") or []]
        activity += [str(row.get("date") or "") for row in (payload.get("dividends") or {}).get("rows") or []]
        activity += [str(row.get("date") or "") for row in (payload.get("cash_interests") or {}).get("payments") or []]
        years_active = [int(day[:4]) for day in activity if day[:4].isdigit()]
        first_year = min(years_active) if years_active else end.year
        if after is not None:
            first_year = max(first_year, (after + timedelta(days=1)).year)
        report["tax_years"] = report_tax_years(payload, first_year, end)
        return report

    totals = payload.get("totals") or {}
    window = report_window_returns(points)
    value_now = float(totals.get("market_value") or (points[-1]["market_value"] if points else 0))
    if after is None:
        start_value, net_flows = 0.0, float(totals.get("net_contributions") or 0)
    else:
        start_value = float(points[0]["market_value"])
        net_flows = float(points[-1]["net_contributions"]) - float(points[0]["net_contributions"])
    dividend_rows = [row for row in (payload.get("dividends") or {}).get("rows") or [] if report_in_window(row.get("date"), after, end)]
    interest_rows = [row for row in (payload.get("cash_interests") or {}).get("payments") or [] if report_in_window(row.get("date"), after, end)]
    report["summary"] = {
        "start_value": start_value,
        "end_value": value_now,
        "net_flows": net_flows,
        "gain": value_now - start_value - net_flows,
        "twr_pct": window["portfolio"],
        "msci_pct": window["msci"],
        "inflation_pct": window["inflation"],
        "income_net": sum(float(row.get("amount_eur") or 0) for row in dividend_rows) + sum(float(row.get("net_eur") or 0) for row in interest_rows),
    }
    report["value_series"] = [{"date": row["date"], "value": row["market_value"], "contributions": row["net_contributions"]} for row in points]
    report["return_series"] = report_return_series(points)
    report["period_returns"] = report_period_returns(series, end)
    report["risk"] = report_risk(payload.get("stats"), window_base, end)

    open_positions = sorted((row for row in positions if row.get("is_open")), key=lambda row: float(row.get("market_value_eur") or 0), reverse=True)
    held_value = sum(float(row.get("market_value_eur") or 0) for row in open_positions) or 1.0
    by_broker: dict[str, float] = {}
    holdings = []
    for row in open_positions:
        shares = report_broker_shares(row)
        value = row.get("market_value_eur")
        for name, share in shares.items():
            by_broker[name] = by_broker.get(name, 0.0) + share * float(value or 0)
        holdings.append({
            "asset": row.get("asset") or "",
            "symbol": row.get("symbol") or "",
            "brokers": sorted(shares, key=lambda name: -shares[name]),
            "quantity": row.get("quantity"),
            "price": row.get("price") if row.get("pricing_status") == "priced" else None,
            "price_currency": row.get("price_currency") or "",
            "value": value,
            "weight": float(value or 0) / held_value * 100,
            "cost": row.get("cost_basis_eur"),
            "gain": row.get("unrealized_pl_eur"),
            "gain_pct": row.get("unrealized_pl_pct"),
        })
    cost_total = sum(float(row.get("cost") or 0) for row in holdings)
    gain_total = sum(float(row.get("gain") or 0) for row in holdings)
    report["holdings"] = holdings
    report["holdings_total"] = {"value": sum(float(row.get("value") or 0) for row in holdings), "cost": cost_total, "gain": gain_total,
                                "gain_pct": gain_total / cost_total * 100 if cost_total else None}
    report["allocation"] = {
        "brokers": [{"name": name, "value": value, "weight": value / held_value * 100} for name, value in sorted(by_broker.items(), key=lambda item: -item[1]) if value > 0.005],
        "classes": report_top((payload.get("distribution") or {}).get("asset_classes") or [], "asset_class"),
    }

    sales: dict[str, dict[str, Any]] = {}
    for sale in report_sells(positions, after, end):
        bucket = sales.setdefault(sale["asset"], {"asset": sale["asset"], "symbol": sale["symbol"], "closed": sale["closed"], "count": 0, "last_sale": None, "proceeds": 0.0, "cost": 0.0, "result": 0.0})
        bucket["count"] += 1
        bucket["last_sale"] = sale["date"]
        for key in ("proceeds", "cost", "result"):
            bucket[key] += sale[key]
    sale_rows = sorted(sales.values(), key=lambda row: row["last_sale"], reverse=True)
    for row in sale_rows:
        row["result_pct"] = row["result"] / row["cost"] * 100 if row["cost"] else None
    report["sales"] = sale_rows
    report["sales_total"] = {"count": sum(row["count"] for row in sale_rows), **{key: sum(row[key] for row in sale_rows) for key in ("proceeds", "cost", "result")}}

    distribution = payload.get("distribution") or {}
    report["exposure"] = {
        "sectors": report_top(distribution.get("sectors") or [], "sector"),
        "regions": report_top(distribution.get("geographies") or [], "geo"),
        "underlying": [{"name": row.get("holding"), "ticker": row.get("holding_ticker"), "value": row.get("market_value_eur"), "weight": row.get("weight_pct")}
                       for row in (distribution.get("underlying") or [])[:16]],
        "covered": distribution.get("covered_assets", 0),
        "open": distribution.get("open_assets", 0),
    }

    dividend_years: dict[str, dict[str, Any]] = {}
    payers: dict[str, float] = {}
    for row in dividend_rows:
        bucket = dividend_years.setdefault(str(row["date"])[:4], {"year": str(row["date"])[:4], "count": 0, "gross": 0.0, "withheld": 0.0, "net": 0.0})
        bucket["count"] += 1
        bucket["gross"] += float(row.get("gross_eur") or 0)
        bucket["withheld"] += float(row.get("tax_eur") or 0)
        bucket["net"] += float(row.get("amount_eur") or 0)
        payers[row.get("asset") or ""] = payers.get(row.get("asset") or "", 0.0) + float(row.get("amount_eur") or 0)
    interest_brokers: dict[str, dict[str, Any]] = {}
    for row in interest_rows:
        bucket = interest_brokers.setdefault(row.get("broker") or "", {"broker": row.get("broker") or "", "count": 0, "gross": 0.0, "withheld": 0.0, "net": 0.0})
        bucket["count"] += 1
        bucket["gross"] += float(row.get("gross_eur") or 0)
        bucket["withheld"] += float(row.get("tax_eur") or 0)
        bucket["net"] += float(row.get("net_eur") or 0)
    dividend_total = sum(payers.values()) or 1.0
    report["income"] = {
        "dividends_by_year": sorted(dividend_years.values(), key=lambda row: row["year"], reverse=True),
        "dividends_total": {key: sum(row[key] for row in dividend_years.values()) for key in ("count", "gross", "withheld", "net")},
        "top_payers": report_top([{"asset": name, "market_value_eur": amount, "weight_pct": amount / dividend_total * 100} for name, amount in payers.items()], "asset", 7),
        "interest_by_broker": sorted(interest_brokers.values(), key=lambda row: -row["net"]),
    }

    contributions = payload.get("net_contributions") or {}
    flow_years: dict[str, dict[str, Any]] = {}
    for row in contributions.get("by_date") or []:
        if report_in_window(row.get("date"), after, end):
            bucket = flow_years.setdefault(str(row["date"])[:4], {"year": str(row["date"])[:4], "bought": 0.0, "sold": 0.0, "net": 0.0})
            bucket["bought"] += float(row.get("buys_eur") or 0)
            bucket["sold"] += float(row.get("sells_eur") or 0)
            bucket["net"] += float(row.get("buys_eur") or 0) - float(row.get("sells_eur") or 0)
    flow_brokers: dict[str, dict[str, Any]] = {}
    for row in contributions.get("by_broker_date") or []:
        if report_in_window(row.get("date"), after, end):
            bucket = flow_brokers.setdefault(row.get("broker") or "", {"broker": row.get("broker") or "", "bought": 0.0, "sold": 0.0, "net": 0.0})
            bucket["bought"] += float(row.get("buys_eur") or 0)
            bucket["sold"] += float(row.get("sells_eur") or 0)
            bucket["net"] += float(row.get("buys_eur") or 0) - float(row.get("sells_eur") or 0)
    report["flows"] = {
        "by_year": sorted(flow_years.values(), key=lambda row: row["year"], reverse=True),
        "by_broker": sorted(flow_brokers.values(), key=lambda row: -row["bought"]),
        "total": {key: sum(row[key] for row in flow_years.values()) for key in ("bought", "sold", "net")},
    }

    cost_years: dict[str, dict[str, Any]] = {}
    for row in (payload.get("frictions") or {}).get("rows") or []:
        if not report_in_window(row.get("date"), after, end):
            continue
        bucket = cost_years.setdefault(str(row["date"])[:4], {"year": str(row["date"])[:4], "costs": 0.0, "taxes": 0.0, "dividend_tax": 0.0, "estimated": 0.0, "total": 0.0})
        amount = float(row.get("amount_eur") or 0)
        column = "estimated" if row.get("estimated") else {"cost": "costs", "tax": "taxes", "dividend_tax": "dividend_tax"}.get(str(row.get("type")), "costs")
        bucket[column] += amount
        bucket["total"] += amount
    report["costs"] = sorted(cost_years.values(), key=lambda row: row["year"], reverse=True)
    report["costs_total"] = {key: sum(row[key] for row in cost_years.values()) for key in ("costs", "taxes", "dividend_tax", "estimated", "total")}

    if kind == "full":
        report["household"] = report_household(payload.get("expenses") or {}, export_window_start(end, period, custom_start))
    return report


def export_filename(person: str, period: str, fmt: str) -> str:
    safe_person = re.sub(r"[^A-Za-z0-9_-]+", "-", person or "portfolio").strip("-").lower()
    safe_period = re.sub(r"[^A-Za-z0-9_-]+", "-", period or "all").strip("-").lower()
    return f"portfolio-{safe_person}-{safe_period}-{date.today().isoformat()}.{fmt}"


# ─── Local statement imports and normalized movement ledger ───
_movement_store: MovementStore | None = None
_legacy_import_lock = threading.Lock()
_legacy_imported_portfolios: set[str] = set()
_legacy_import_errors: dict[str, list[str]] = {}
# Imports read by an older parser whose archived file is gone: re-upload to refresh.
_stale_imports: dict[str, list[str]] = {}


def get_movement_store() -> MovementStore:
    global _movement_store
    if _movement_store is None:
        _movement_store = MovementStore(MOVEMENT_DATABASE, default_portfolio_id=PRIMARY_PORTFOLIO_ID)
    return _movement_store


def configured_portfolio_id(value: str | None) -> str:
    portfolio_id = (value or PRIMARY_PORTFOLIO_ID).strip().lower()
    configured = {PRIMARY_PORTFOLIO_ID, *(key.lower() for key in SETTINGS.portfolios)}
    if portfolio_id not in configured:
        raise ValueError(f"Unknown portfolio: {value}")
    return portfolio_id


def normalize_trade_movement(trade: Trade) -> dict[str, Any]:
    return {
        "occurred_on": trade.date,
        "event_type": "trade",
        "broker": trade.broker,
        "asset": trade.asset,
        "isin": trade.isin,
        "description": trade.action,
        "currency": trade.cash_currency or trade.currency_hint,
        "amount": trade.grand_total,
        "quantity": trade.quantity_diff,
        "price": trade.price,
        "fees": trade.fees,
        "tax": trade.tax,
        "metadata": {"action": trade.action, "source": trade.source, "transaction_id": trade.transaction_id},
    }


def normalize_dividend_movement(dividend: Dividend) -> dict[str, Any]:
    return {
        "occurred_on": dividend.date,
        "event_type": "dividend",
        "broker": dividend.broker,
        "asset": dividend.asset,
        "isin": dividend.isin,
        "description": "Dividend",
        "currency": "EUR",
        "amount": dividend.amount_eur,
        "tax": dividend.tax_eur,
    }


def normalize_friction_movement(event: FrictionEvent) -> dict[str, Any]:
    return {
        "occurred_on": event.date,
        "event_type": event.event_type,
        "broker": event.broker,
        "description": event.description,
        "currency": "EUR",
        "amount": event.amount_eur,
    }


def normalize_expense_movement(event: dict[str, Any]) -> dict[str, Any]:
    return {
        "occurred_on": event.get("date"),
        "event_type": event.get("flow_kind") or "cash_movement",
        "account": event.get("source"),
        "description": event.get("description") or event.get("merchant"),
        "currency": event.get("currency") or "EUR",
        "amount": event.get("native_amount") or event.get("amount_eur"),
        "metadata": {
            "amount_eur": event.get("amount_eur"),
            "category": event.get("category"),
            "subcategory": event.get("subcategory"),
            "merchant": event.get("merchant"),
            "confidence": event.get("confidence"),
            "source_category": event.get("source_category"),
            "value_date": event.get("value_date"),
            "source_state": event.get("source_state"),
            "transaction_id": event.get("transaction_id"),
            # Only rows that know their sub-account carry it, so other rows keep their identity.
            **({"account_label": event["account_label"]} if event.get("account_label") else {}),
        },
    }


def normalize_checkpoint_movement(
    account: str,
    day: date,
    balance: Decimal,
    description: str,
    currency: str = "EUR",
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """An account's balance at the end of ``day``: a reconciliation anchor, never a cash flow."""

    checkpoint: dict[str, Any] = {
        "occurred_on": day,
        "event_type": "balance_checkpoint",
        "account": account,
        "description": description,
        "currency": currency,
        "amount": balance,
    }
    if metadata:
        checkpoint["metadata"] = metadata
    return checkpoint


def normalize_interest_movement(event: dict[str, Any]) -> dict[str, Any]:
    return {
        "occurred_on": event.get("date"),
        "event_type": "interest",
        "account": event.get("broker"),
        "description": event.get("description") or "Cash Interest",
        "currency": "EUR",
        "amount": event.get("net_eur"),
        "tax": event.get("tax_eur"),
        "metadata": {"gross_eur": event.get("gross_eur")},
    }


def normalize_cash_flow_movement(event: dict[str, Any], account: str) -> dict[str, Any]:
    return {
        "occurred_on": event.get("datetime") or event.get("date"),
        "event_type": "cash_flow",
        "account": account,
        "description": event.get("description") or "Cash movement",
        "currency": event.get("currency") or "EUR",
        "amount": event.get("cash_change"),
        "metadata": {
            "contribution_change": event.get("contrib_change") or ZERO,
            "transaction_id": event.get("transaction_id"),
            **(event.get("account_metadata") or {}),
        },
    }


def read_trade_republic_interests_from_path(path: Path) -> list[dict[str, Any]]:
    interests: list[dict[str, Any]] = []
    with path.open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            if row.get("type") != "INTEREST_PAYMENT" or not row.get("date"):
                continue
            amount = parse_decimal(row.get("amount"))
            tax = abs(parse_decimal(row.get("tax") or "0"))
            interests.append(
                {
                    "broker": "Trade Republic",
                    "date": datetime.strptime(row["date"], "%Y-%m-%d").date(),
                    "net_eur": amount - tax,
                    "tax_eur": tax,
                    "gross_eur": amount,
                    "description": (row.get("description") or "Cash Interest").strip(),
                }
            )
    return interests


def bbva_amount(raw: Any) -> Decimal:
    """BBVA writes amounts as Italian text such as ``-2.500,00 EUR``; numeric cells pass through."""
    if isinstance(raw, (int, float, Decimal)) and not isinstance(raw, bool):
        return Decimal(str(raw))
    return parse_decimal(str(raw))


def bbva_date(raw: Any) -> date | None:
    try:
        return datetime.strptime(str(raw).strip(), "%d/%m/%Y").date()
    except ValueError:
        report_import_issue(SKIPPED_ROW, f"BBVA row with unreadable date {str(raw).strip()[:20]!r}")
        return None


def read_bbva_interests_from_path(path: Path) -> list[dict[str, Any]]:
    interests: list[dict[str, Any]] = []
    temp_xlsx = Path(tempfile.gettempdir()) / f"bbva-interest-{os.getpid()}-{threading.get_ident()}.xlsx"
    try:
        shutil.copy(path, temp_xlsx)
        workbook = load_workbook(temp_xlsx, read_only=True)
        try:
            for row in workbook.active.iter_rows(values_only=True):
                if len(row) < 7:
                    continue
                op_date_raw, description, amount_raw = row[2], row[3], row[6]
                if not description or "INTERESSI" not in str(description).upper() or not amount_raw:
                    continue
                event_date = bbva_date(op_date_raw)
                if event_date is None:
                    continue
                net = bbva_amount(amount_raw)
                gross = net / BBVA_INTEREST_NET_RATE if net > ZERO else ZERO
                interests.append(
                    {
                        "broker": "BBVA",
                        "date": event_date,
                        "net_eur": net,
                        "tax_eur": gross - net,
                        "gross_eur": gross,
                        "description": str(description).strip(),
                    }
                )
        finally:
            workbook.close()
    finally:
        temp_xlsx.unlink(missing_ok=True)
    return interests


def read_trade_republic_cash_flows(path: Path) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    contribution_types = {
        "CUSTOMER_INBOUND",
        "CUSTOMER_INPAYMENT",
        "TRANSFER_INSTANT_INBOUND",
        "VIBAN_TRANSFER_INBOUND",
        "CUSTOMER_OUTBOUND_REQUEST",
        "TRANSFER_INSTANT_OUTBOUND",
        "CARD_TRANSACTION",
        "CARD_TRANSACTION_INTERNATIONAL",
        "CARD_ORDERING_FEE",
    }
    with path.open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            if not row.get("date"):
                continue
            cash_change = parse_decimal(row.get("amount")) + parse_decimal(row.get("fee")) + parse_decimal(row.get("tax"))
            if cash_change == ZERO:
                continue
            events.append(
                {
                    "date": datetime.strptime(row["date"], "%Y-%m-%d").date(),
                    "cash_change": cash_change,
                    "contrib_change": cash_change if row.get("type") in contribution_types else ZERO,
                    "transaction_id": str(row.get("transaction_id") or "").strip(),
                    "currency": row.get("currency") or "EUR",
                    "description": row.get("description") or row.get("type") or "Cash movement",
                }
            )
    return events


def read_bbva_cash_flows(path: Path) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    temp_xlsx = Path(tempfile.gettempdir()) / f"bbva-cash-{os.getpid()}-{threading.get_ident()}.xlsx"
    try:
        shutil.copy(path, temp_xlsx)
        workbook = load_workbook(temp_xlsx, read_only=True)
        try:
            for row in workbook.active.iter_rows(values_only=True):
                if len(row) < 7:
                    continue
                op_date_raw, description, amount_raw = row[2], row[3], row[6]
                if not description or description == "Causale" or not amount_raw:
                    continue
                event_date = bbva_date(op_date_raw)
                if event_date is None:
                    continue
                amount = bbva_amount(amount_raw)
                if amount == ZERO:
                    continue
                events.append(
                    {
                        "date": event_date,
                        "cash_change": amount,
                        "contrib_change": ZERO if "INTERESSI" in str(description).upper() else amount,
                        "currency": "EUR",
                        "description": str(description).strip(),
                    }
                )
        finally:
            workbook.close()
    finally:
        temp_xlsx.unlink(missing_ok=True)
    return events


def parse_statement_movements(source: str, path: Path, owner: str = PRIMARY_PORTFOLIO_ID) -> list[dict[str, Any]]:
    """Every ledger row of one statement file, as ``owner``'s profile reads it.

    Only Revolut depends on the profile: a profile with the ``revolut_joint_account``
    feature keeps the consolidated statement's joint account, every other profile
    keeps the rest.
    """

    trades: list[Trade] = []
    dividends: list[Dividend] = []
    frictions: list[FrictionEvent] = []
    expenses: list[dict[str, Any]] = []
    interests: list[dict[str, Any]] = []
    cash_flows: list[dict[str, Any]] = []
    # Rows a reader already returns in ledger form (statement movements and balances).
    normalized: list[dict[str, Any]] = []
    if source == "trade_republic":
        trades = read_trade_republic_trades(path)
        dividends = read_trade_republic_dividends(path)
        frictions = read_trade_republic_tax_events(path)
        expenses = read_trade_republic_expense_events(path)
        interests = read_trade_republic_interests_from_path(path)
        cash_flows = [normalize_cash_flow_movement(item, "Trade Republic") for item in read_trade_republic_cash_flows(path)]
    elif source == "fineco":
        fineco_kind = fineco_statement_kind(path)
        if fineco_kind == "bank":
            expenses = read_fineco_bank_expense_events(path)
            # Deposits, withdrawals and transfers move the account's cash too.
            cash_flows = [
                normalize_cash_flow_movement(
                    {"date": row["date"], "cash_change": Decimal(str(row["amount"])), "contrib_change": Decimal(str(row["amount"])),
                     "description": str(row.get("description") or row.get("source_category") or "")},
                    "Fineco",
                )
                for row in read_fineco_bank_movements(path)
                if fineco_bank_flow_kind(str(row.get("source_category") or ""), str(row.get("description") or ""), Decimal(str(row["amount"])))
                == "personal_transfer"
            ]
        elif fineco_kind == "securities":
            trades = read_fineco_trades(path)
            dividends = read_fineco_dividends(path)
            frictions = read_fineco_friction_events(path)
    elif source == "interactive_brokers":
        if path.suffix.casefold() == ".csv":
            normalized = interactive_brokers_csv_movements(path)
        else:
            trades = read_interactive_brokers_trades(path)
    elif source == "etoro":
        trades = read_etoro_trades(path)
        dividends = read_etoro_dividends(path)
        frictions = read_etoro_friction_events(path)
    elif source == "revolut":
        joint = keeps_revolut_joint_account(owner)
        expenses = read_revolut_expense_events([path], joint=joint)
        cash_flows = [normalize_cash_flow_movement(item, "Revolut") for item in read_revolut_cash_events([path], joint=joint)]
        normalized = read_revolut_balance_checkpoints(path, joint=joint)
    elif source == "intesa":
        if path.suffix.casefold() == ".pdf":
            normalized = intesa_pdf_movements(path)
        else:
            expenses = read_intesa_expense_events(path, own_transfers=True)
    elif source == "bbva":
        expenses = read_bbva_expense_events([path])
        interests = read_bbva_interests_from_path(path)
        cash_flows = [normalize_cash_flow_movement(item, "BBVA") for item in read_bbva_cash_flows(path)]
    elif source == "manual":
        trades = read_manual_trades(path)
    else:
        raise ValueError(f"Unsupported source: {source}")

    return [
        *(normalize_trade_movement(item) for item in trades),
        *(normalize_dividend_movement(item) for item in dividends),
        *(normalize_friction_movement(item) for item in frictions),
        *(normalize_expense_movement(item) for item in expenses),
        *(normalize_interest_movement(item) for item in interests),
        *cash_flows,
        *normalized,
    ]


def import_statement_path(
    path: Path,
    original_name: str | None = None,
    requested_source: str = "auto",
    portfolio_id: str = PRIMARY_PORTFOLIO_ID,
    archive: bool = True,
    skip_removed: bool = False,
) -> dict[str, Any]:
    """Import one statement file; ``skip_removed`` leaves files the user deleted alone."""

    if not path.is_file():
        raise ValueError("The selected statement file does not exist")
    if path.stat().st_size > SETTINGS.import_max_bytes:
        raise ValueError(f"Statement files must be smaller than {SETTINGS.import_max_bytes // (1024 * 1024)} MB")
    owner = configured_portfolio_id(portfolio_id)
    source = detect_statement_source(path, requested_source)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    store = get_movement_store()
    existing = store.import_by_hash(digest, owner)
    if existing is not None and existing.parser_version == IMPORT_PARSER_VERSION:
        return {
            "status": "duplicate",
            "duplicate": True,
            "source": existing.source_kind,
            "source_label": SOURCE_LABELS.get(existing.source_kind, existing.source_kind),
            "portfolio_id": existing.portfolio_id,
            "movements": existing.movement_count,
            "duplicates": existing.duplicate_count,
            "stored_path": existing.stored_path,
        }
    if existing is None and skip_removed and store.is_removed(digest, owner):
        return {"status": "removed", "duplicate": False, "source": source, "portfolio_id": owner, "movements": 0}

    safe_original_name = secure_filename(original_name or path.name) or f"statement{path.suffix.casefold()}"
    with collect_import_issues() as issues:
        movements = parse_statement_movements(source, path, owner)
    if issues.blocking:
        raise ValueError(issues.blocking_message())
    warnings = issues.warnings()
    if not movements and source == "revolut" and keeps_revolut_joint_account(owner):
        raise ValueError("This Revolut statement lists no joint account (Conto cointestato) to import into this profile")
    if not movements:
        raise ValueError(f"No supported movements were found in this {SOURCE_LABELS[source]} statement")
    movements, cross_format_duplicates, coverage = deduplicated_statement_movements(
        source, path, movements, owner, existing.id if existing is not None else None
    )
    if existing is not None:
        inserted, matched, removed = store.enrich_import(existing, parser_version=IMPORT_PARSER_VERSION, movements=movements)
        store.set_coverage(existing.id, coverage)
        return {
            "status": "upgraded",
            "duplicate": False,
            "source": existing.source_kind,
            "source_label": SOURCE_LABELS.get(existing.source_kind, existing.source_kind),
            "portfolio_id": existing.portfolio_id,
            "movements": inserted,
            "duplicates": matched + cross_format_duplicates,
            "removed": removed,
            "stored_path": existing.stored_path,
            "warnings": warnings,
        }

    archive_root = ROOT_DIR if owner == PRIMARY_PORTFOLIO_ID else ROOT_DIR / "portfolios" / owner
    destination = import_destination(archive_root, source, digest, safe_original_name) if archive else path
    if archive:
        destination.parent.mkdir(parents=True, exist_ok=True)
    elsewhere = archive and destination.exists() and destination.resolve() != path.resolve()
    # The same file uploaded again after its import was deleted keeps its archived copy.
    already_archived = elsewhere and hashlib.sha256(destination.read_bytes()).hexdigest() == digest
    if elsewhere and not already_archived:
        raise ValueError(f"The destination already exists: {configured_path_label(destination)}")
    copied = archive and destination.resolve() != path.resolve() and not already_archived
    if copied:
        shutil.copy2(path, destination)
        destination.chmod(0o600)
    try:
        record = store.record_import(
            sha256=digest,
            source_kind=source,
            original_name=safe_original_name,
            stored_path=configured_path_label(destination),
            parser_version=IMPORT_PARSER_VERSION,
            movements=movements,
            portfolio_id=owner,
        )
    except Exception:
        if copied:
            destination.unlink(missing_ok=True)
        raise
    store.set_coverage(record.id, coverage)
    if not skip_removed:
        store.forget_removed(digest, owner)
    return {
        "status": "imported",
        "duplicate": False,
        "source": source,
        "source_label": SOURCE_LABELS[source],
        "portfolio_id": owner,
        "movements": record.movement_count,
        "duplicates": record.duplicate_count + cross_format_duplicates,
        "stored_path": record.stored_path,
        "warnings": warnings,
    }


def deduplicated_statement_movements(
    source: str, path: Path, movements: list[dict[str, Any]], owner: str, import_id: int | None
) -> tuple[list[dict[str, Any]], int, list[tuple[str, date, date]]]:
    """A file's rows less those another statement format already stored, its row count
    skipped that way, and the days it covers per account.

    Coverage comes from the file's full reading (see :func:`import_coverage_ranges`).
    A Revolut account that lost rows to the other format has its movements split
    between two account labels (the regular statement's "Revolut" and a consolidated
    sub-account), so this file's balances and coverage for it are left out: they
    would turn the rows stored under the other label into unexplained gaps.
    """

    coverage = import_coverage_ranges(source, path, movements)
    kept, skipped = drop_cross_format_duplicates(source, path, movements, owner, import_id)
    if source != "revolut" or not skipped:
        return kept, skipped, coverage

    def flows(rows: list[dict[str, Any]]) -> Counter[str]:
        return Counter(
            reconciliation_account({**row, "source_kind": source}) or ""
            for row in rows
            if row.get("event_type") == "cash_flow"
        )

    superseded = {account for account, count in (flows(movements) - flows(kept)).items() if count}
    kept = [
        row for row in kept
        if not (row.get("event_type") == "balance_checkpoint" and reconciliation_account({**row, "source_kind": source}) in superseded)
    ]
    return kept, skipped, [item for item in coverage if item[0] not in superseded]


def drop_cross_format_duplicates(
    source: str, path: Path, movements: list[dict[str, Any]], owner: str, import_id: int | None
) -> tuple[list[dict[str, Any]], int]:
    """Leave out rows another statement format of the same account already stored.

    Files of one format share row identities and are deduplicated by the ledger; two
    formats of one account describe the same movement differently, so they are
    matched here. ``import_id`` is the file being read again, whose own rows never count.
    """

    store = get_movement_store()
    if source == "revolut":
        others = [
            row
            for row in store.movements(owner, ("cash_flow",))
            if row.get("source_kind") == "revolut" and row.get("import_id") != import_id
        ]
        return drop_revolut_cross_format_duplicates(movements, others)
    if source in {"intesa", "interactive_brokers"}:
        mine = path.suffix.casefold()
        formats = {
            record.id: (Path(record.stored_path).suffix or Path(record.original_name).suffix).casefold()
            for record in store.imports(owner)
            if record.source_kind == source
        }
        others = [
            row
            for row in store.movements(owner)
            if row.get("source_kind") == source
            and row.get("import_id") != import_id
            and formats.get(int(row.get("import_id") or 0), mine) != mine
        ]
        if not others:
            return movements, 0
        if source == "intesa":
            return drop_intesa_cross_format_duplicates(movements, others)
        return drop_ibkr_cross_format_duplicates(movements, others)
    return movements, 0


def drop_ibkr_cross_format_duplicates(
    movements: list[dict[str, Any]], existing: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], int]:
    """Skip trades already stored from the other IBKR format (trade-confirmation PDF vs activity CSV).

    The two formats name an instrument differently, so a trade matches, one for one, a
    stored trade of the other format on the same day with the same ISIN (or name when
    there is none), the same quantity and the same cash amount to the cent. Only the
    CSV carries dividends, taxes and fees, so those are never matched.
    """

    def key(row: dict[str, Any]) -> tuple[str, str, Decimal, Decimal]:
        return (
            movement_text(row.get("occurred_on"))[:10],
            str(row.get("isin") or row.get("asset") or ""),
            Decimal(str(row.get("quantity") or 0)),
            Decimal(str(row.get("amount") or 0)).quantize(Decimal("0.01")),
        )

    stored = Counter(key(row) for row in existing if row.get("event_type") == "trade")
    kept: list[dict[str, Any]] = []
    skipped = 0
    for row in movements:
        if row.get("event_type") == "trade" and stored[key(row)] > 0:
            stored[key(row)] -= 1
            skipped += 1
            continue
        kept.append(row)
    return kept, skipped


INTESA_DESCRIPTION_STOPWORDS = {"del", "della", "dei", "con", "per", "presso", "effettuato", "alle", "ore", "carta", "mediante", "eur"}


def intesa_description_words(*texts: Any) -> set[str]:
    words = re.findall(r"[a-z0-9]+", " ".join(str(text or "") for text in texts).casefold())
    return {word for word in words if len(word) >= 3 and not word.isdigit()} - INTESA_DESCRIPTION_STOPWORDS


def drop_intesa_cross_format_duplicates(
    movements: list[dict[str, Any]], existing: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], int]:
    """Skip Intesa movements already stored from the other format (PDF statement vs XLSX export).

    The quarterly PDF and the XLSX movement list overlap where their periods do, and
    date and word the same movement a little differently. A movement matches, one for
    one, a stored row of the other format with the same signed amount, dated within a
    day of its operation or value date, that shares a description word (on the same
    day the amount alone suffices); the closest date and most shared words win.
    Balance checkpoints are never matched: only PDF statements carry them.
    """

    def dates(row: dict[str, Any]) -> set[date]:
        metadata = row.get("metadata") or {}
        values = {date.fromisoformat(movement_text(row.get("occurred_on"))[:10])}
        if metadata.get("value_date"):
            values.add(date.fromisoformat(movement_text(metadata["value_date"])[:10]))
        return values

    def words(row: dict[str, Any]) -> set[str]:
        return intesa_description_words(row.get("description"), (row.get("metadata") or {}).get("merchant"))

    pool = [
        {"dates": dates(row), "amount": movement_decimal(row, "amount"), "words": words(row), "used": False}
        for row in existing
        if row.get("event_type") not in {"balance_checkpoint", "cash_flow"}
    ]
    kept: list[dict[str, Any]] = []
    skipped = 0
    for movement in movements:
        if movement.get("event_type") in {"balance_checkpoint", "cash_flow"}:
            kept.append(movement)
            continue
        own_dates, amount, own_words = dates(movement), movement_decimal(movement, "amount"), words(movement)
        best: tuple[tuple[int, int], dict[str, Any]] | None = None
        for entry in pool:
            if entry["used"] or entry["amount"] != amount:
                continue
            distance = min(abs((left - right).days) for left in own_dates for right in entry["dates"])
            shared = len(own_words & entry["words"])
            if distance > 1 or (distance and not shared):
                continue
            score = (distance, -shared)
            if best is None or score < best[0]:
                best = (score, entry)
        if best is not None:
            best[1]["used"] = True
            skipped += 1
            continue
        kept.append(movement)
    return kept, skipped


def drop_revolut_cross_format_duplicates(
    movements: list[dict[str, Any]], existing: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], int]:
    """Skip cash rows already stored from the other Revolut statement format.

    The regular statement times every row, the consolidated one only dates it (time
    00:00), so the same top-up read from both would be stored twice and double the
    cash. A row is matched, one for one, on day, currency and signed amount, and
    only against a row of the other format: two timed rows are separate movements.
    """

    def identity(row: dict[str, Any]) -> tuple[tuple[str, str, Decimal], bool]:
        moment = str(row.get("occurred_on") or "").replace(" ", "T")
        day, _, clock = moment.partition("T")
        key = (day, str(row.get("currency") or "EUR").upper(), Decimal(str(row.get("amount") or 0)))
        return key, clock in {"", "00:00:00"}

    available = Counter(identity(row) for row in existing if row.get("event_type") == "cash_flow")
    kept: list[dict[str, Any]] = []
    skipped = 0
    for movement in movements:
        if movement.get("event_type") == "cash_flow":
            key, dated_only = identity({**movement, "occurred_on": movement_text(movement.get("occurred_on"))})
            partner = (key, not dated_only)
            if available[partner] > 0:
                available[partner] -= 1
                skipped += 1
                continue
        kept.append(movement)
    return kept, skipped


def movement_text(value: Any) -> str:
    return value.isoformat() if isinstance(value, (date, datetime)) else str(value or "")


def configured_path(label: str) -> Path | None:
    """The file behind a label written by :func:`configured_path_label`, if it still exists."""

    prefix, _, rest = str(label or "").partition("/")
    base = {"sources": ROOT_DIR, "private": SETTINGS.data_dir}.get(prefix)
    if base is None or not rest:
        return None
    path = (base / rest).resolve()
    if not path.is_relative_to(base.resolve()) or not path.is_file():
        return None
    return path


def delete_statement_import(import_id: int, portfolio_id: str = PRIMARY_PORTFOLIO_ID) -> dict[str, Any]:
    """Remove one imported file and its movements, then let the other files restore what they also contain.

    Rows that another file of the same source also contains were stored only once,
    under whichever file came first, so the remaining files of that source are
    read again and give those rows back. The deleted file is remembered and not
    imported again at startup; uploading it again brings it back.
    """

    owner = configured_portfolio_id(portfolio_id)
    store = get_movement_store()
    record = next((item for item in store.imports(owner) if item.id == import_id), None)
    if record is None:
        raise ValueError("Import not found")
    if record.source_kind not in SOURCE_LABELS or record.stored_path.startswith("private-ledger://"):
        raise ValueError("This entry is managed from the personal ledger, not as an imported file")
    removed = store.delete_import(record)
    restored = 0
    not_rechecked: list[str] = []
    for sibling in store.imports(owner):
        if sibling.source_kind != record.source_kind:
            continue
        path = configured_path(sibling.stored_path)
        if path is None:
            not_rechecked.append(sibling.original_name)
            continue
        with collect_import_issues() as issues:
            movements = parse_statement_movements(sibling.source_kind, path, owner)
        if issues.blocking or not movements:
            # Try again at the next start, when market data may be reachable.
            store.mark_for_reread(sibling)
            not_rechecked.append(sibling.original_name)
            continue
        movements, _skipped, coverage = deduplicated_statement_movements(sibling.source_kind, path, movements, owner, sibling.id)
        inserted, _matched, _removed = store.enrich_import(sibling, parser_version=IMPORT_PARSER_VERSION, movements=movements)
        store.set_coverage(sibling.id, coverage)
        restored += inserted
    return {
        "deleted": record.original_name,
        "source_label": SOURCE_LABELS[record.source_kind],
        "removed": removed,
        "restored": restored,
        "not_rechecked": not_rechecked,
    }


def legacy_statement_candidates(portfolio_id: str) -> list[tuple[Path, str]]:
    """Find files once for migration; normal dashboard reads never use these paths."""

    owner = configured_portfolio_id(portfolio_id)
    candidates: list[tuple[Path, str]] = []
    if owner == PRIMARY_PORTFOLIO_ID:
        broker_paths = [
            (latest_trade_republic_export(), "trade_republic"),
            (latest_fineco_export(), "fineco"),
            (latest_ib_export(), "interactive_brokers"),
            (latest_etoro_export(), "etoro"),
        ]
        candidates.extend((path, source) for path, source in broker_paths if path is not None)
        archived_manual = sorted((ROOT_DIR / "broker_exports" / "manual").glob("*.csv")) + sorted(
            (ROOT_DIR / "broker_exports" / "manual").glob("*.xlsx")
        )
        candidates.extend((path, "manual") for path in archived_manual)
        legacy_manual = ROOT_DIR / SETTINGS.manual_trades_file
        if not any(path for path, _source in broker_paths) and legacy_manual.exists():
            candidates.append((legacy_manual, "manual"))
        revolut_paths = set(ROOT_DIR.glob(REVOLUT_PATTERN)) | set((ROOT_DIR / "cash_exports" / "revolut").glob("*.csv"))
        intesa_paths = set(ROOT_DIR.glob(INTESA_OPERATIONS_PATTERN)) | set((ROOT_DIR / "cash_exports" / "intesa").glob("*.xlsx"))
        candidates.extend((path, "revolut") for path in sorted(revolut_paths))
        candidates.extend((path, "intesa") for path in sorted(intesa_paths))
        candidates.extend((path, "bbva") for path in bbva_statement_files())
    else:
        family_trade_republic = latest_family_trade_republic_export(owner)
        if family_trade_republic:
            candidates.append((family_trade_republic, "trade_republic"))

    archive_root = ROOT_DIR if owner == PRIMARY_PORTFOLIO_ID else ROOT_DIR / "portfolios" / owner
    for source, extensions in SOURCE_EXTENSIONS.items():
        category = "cash_exports" if source in {"revolut", "intesa", "bbva"} else "broker_exports"
        for extension in extensions:
            candidates.extend(
                (path, source)
                for path in (archive_root / category / source).glob(f"*{extension}")
                if not (owner == PRIMARY_PORTFOLIO_ID and source == "trade_republic" and is_family_trade_republic_export(path))
            )

    unique: dict[Path, tuple[Path, str]] = {}
    for path, source in candidates:
        try:
            unique[path.resolve()] = (path, source)
        except OSError:
            continue
    return sorted(unique.values(), key=lambda item: (item[1], str(item[0])))


def reread_outdated_imports(owner: str, errors: list[str]) -> list[str]:
    """Read every archived file again whose import an older parser version produced.

    Startup rediscovers files by glob, which finds only the newest export per broker
    pattern and none outside the configured folders; an import whose file is not
    among them would otherwise keep its old reading forever. Each import is re-read
    from the file its record points to, in place (:meth:`MovementStore.enrich_import`).
    Deleted imports have no record and stay deleted. Returns the names of imports
    whose archived file no longer exists, so they can only be refreshed by uploading
    them again.
    """

    store = get_movement_store()
    missing: list[str] = []
    for record in store.imports(owner):
        if (
            record.parser_version == IMPORT_PARSER_VERSION
            or record.source_kind not in SOURCE_LABELS
            or record.stored_path.startswith("private-ledger://")
        ):
            continue
        path = configured_path(record.stored_path)
        if path is None:
            missing.append(record.original_name)
            continue
        try:
            if hashlib.sha256(path.read_bytes()).hexdigest() != record.sha256:
                errors.append(f"{record.stored_path}: the archived file changed since it was imported")
                continue
            import_statement_path(
                path,
                original_name=record.original_name,
                requested_source=record.source_kind,
                portfolio_id=owner,
                archive=False,
                skip_removed=True,
            )
        except Exception as exc:  # One unreadable archive must not block the others.
            errors.append(f"{record.stored_path}: {exc}")
    return missing


def ensure_legacy_statements_imported(portfolio_id: str = PRIMARY_PORTFOLIO_ID) -> None:
    """One-time compatibility bridge from raw-file installs to the SQLite ledger."""

    owner = configured_portfolio_id(portfolio_id)
    if owner in _legacy_imported_portfolios:
        return
    with _legacy_import_lock:
        if owner in _legacy_imported_portfolios:
            return
        errors: list[str] = []
        for path, source in legacy_statement_candidates(owner):
            try:
                import_statement_path(
                    path,
                    original_name=path.name,
                    requested_source=source,
                    portfolio_id=owner,
                    archive=False,
                    skip_removed=True,
                )
            except Exception as exc:  # A broken historical file must not block other sources.
                errors.append(f"{configured_path_label(path)}: {exc}")
        _stale_imports[owner] = reread_outdated_imports(owner, errors)
        _legacy_import_errors[owner] = errors
        _legacy_imported_portfolios.add(owner)


def movement_decimal(row: dict[str, Any], field: str) -> Decimal:
    raw = row.get(field)
    return Decimal(str(raw)) if raw not in {None, ""} else ZERO


def movement_date(row: dict[str, Any]) -> date:
    return date.fromisoformat(str(row["occurred_on"])[:10])


def read_ledger_trades(portfolio_id: str = PRIMARY_PORTFOLIO_ID) -> tuple[list[Trade], dict[str, Any]]:
    owner = configured_portfolio_id(portfolio_id)
    ensure_legacy_statements_imported(owner)
    rows = get_movement_store().movements(owner, ("trade",))
    trades: list[Trade] = []
    for row in rows:
        metadata = row.get("metadata") or {}
        quantity_diff = movement_decimal(row, "quantity")
        amount = movement_decimal(row, "amount")
        currency = str(row.get("currency") or "EUR")
        trades.append(
            Trade(
                asset=str(row.get("asset") or "Unknown"),
                isin=str(row.get("isin") or ""),
                broker=str(row.get("account") or SOURCE_LABELS.get(str(row.get("source_kind")), "Personal")),
                action=str(metadata.get("action") or row.get("description") or ("Acquisto" if quantity_diff >= ZERO else "Vendita")),
                currency_hint=currency,
                cash_currency=currency,
                date=movement_date(row),
                price=movement_decimal(row, "price"),
                quantity=abs(quantity_diff),
                quantity_diff=quantity_diff,
                total_spend=amount,
                fees=movement_decimal(row, "fees"),
                tax=movement_decimal(row, "tax"),
                grand_total=amount,
                grand_total_present=bool(row.get("amount")),
                source=str(metadata.get("source") or row.get("source_kind") or "sqlite"),
            )
        )
    ledger = get_movement_store().summary(owner)
    trade_source_ids = {str(row.get("source_kind") or "") for row in rows}
    trade_sources = [item for item in ledger["sources"] if item["source"] in trade_source_ids]
    labels = [SOURCE_LABELS.get(item["source"], item["source"]) for item in trade_sources]
    return trades, {
        "kind": " + ".join(labels) if labels else "No imported statements",
        "relative_path": configured_path_label(MOVEMENT_DATABASE),
        "sources": trade_sources,
    }


def read_ledger_dividends(portfolio_id: str = PRIMARY_PORTFOLIO_ID) -> list[Dividend]:
    owner = configured_portfolio_id(portfolio_id)
    ensure_legacy_statements_imported(owner)
    dividends = []
    for row in get_movement_store().movements(owner, ("dividend",)):
        amount = movement_decimal(row, "amount")
        tax = movement_decimal(row, "tax")
        if row.get("source_kind") == "trade_republic":
            amount, tax = trade_republic_dividend_net(amount, tax)
        dividends.append(
            Dividend(
                broker=str(row.get("account") or SOURCE_LABELS.get(str(row.get("source_kind")), "")),
                asset=str(row.get("asset") or "Unknown"),
                isin=str(row.get("isin") or ""),
                date=movement_date(row),
                amount_eur=amount,
                tax_eur=tax,
            )
        )
    return dividends


def read_ledger_frictions(portfolio_id: str = PRIMARY_PORTFOLIO_ID) -> list[FrictionEvent]:
    """Stored costs and taxes with the sign their parser gave them.

    Parsers store a cost or a tax paid as positive and a refund as negative (a Trade
    Republic tax refund or dividend-tax reversal), so a refund lowers the totals.
    Fineco's dividend tax is implied from the net amount, hence estimated.
    """
    owner = configured_portfolio_id(portfolio_id)
    ensure_legacy_statements_imported(owner)
    return [
        FrictionEvent(
            broker=str(row.get("account") or SOURCE_LABELS.get(str(row.get("source_kind")), "")),
            event_type=str(row.get("event_type") or "cost"),
            date=movement_date(row),
            amount_eur=movement_decimal(row, "amount"),
            description=str(row.get("description") or "Cost or tax"),
            estimated=row.get("source_kind") == "fineco" and row.get("event_type") == "dividend_tax",
        )
        for row in get_movement_store().movements(owner, ("cost", "tax", "dividend_tax"))
    ]


def read_ledger_expenses(portfolio_id: str = PRIMARY_PORTFOLIO_ID) -> list[dict[str, Any]]:
    owner = configured_portfolio_id(portfolio_id)
    ensure_legacy_statements_imported(owner)
    # Balance checkpoints are reconciliation anchors (see balance_reconciliation), not flows.
    excluded = {"trade", "dividend", "cost", "tax", "dividend_tax", "interest", "balance_checkpoint"}
    events: list[dict[str, Any]] = []
    movements = get_movement_store().movements(owner)
    # Broker cash ledgers repeat every card payment and trade; only their deposits
    # and withdrawals (a contribution change with no matching card row) are new.
    statement_rows = [row for row in movements if row.get("event_type") not in excluded and row.get("event_type") != "cash_flow"]
    card_ids = {str((row.get("metadata") or {}).get("transaction_id") or "") for row in statement_rows} - {""}
    # Accounts without transaction ids (BBVA) repeat statement rows in their cash
    # ledger too; match those on account, day and signed amount instead, one cash
    # row per statement row, so a deposit never hides an equal payment.
    statement_keys = unmatched_statement_keys(statement_rows, movements, card_ids)
    personal = PersonalLedger(MOVEMENT_DATABASE)
    cash_entries = personal.cash_events(owner)
    cash_span = cash_ledger_span(personal, owner, cash_entries)
    rules = read_expense_category_rules()
    for row in movements:
        if row.get("event_type") in excluded:
            continue
        if row.get("event_type") == "cash_flow":
            event = account_transfer_event(row, card_ids, statement_keys)
            if event:
                events.append(event)
            continue
        metadata = row.get("metadata") or {}
        flow_kind = str(row.get("event_type") or "spend")
        category = str(metadata.get("category") or "Uncategorized")
        # Apply known source semantics even when an older raw export is no
        # longer available to reparse. Explicit user overrides run afterwards.
        refund_text = f"{metadata.get('source_category', '')} {metadata.get('merchant', '')} {row.get('description', '')}"
        if flow_kind == "income" and row.get("source_kind") == "trade_republic":
            # Trade Republic only reports money back from card spending here:
            # card refunds, reversals and charge backs. Net them against
            # expenses instead of inflating income.
            flow_kind = "refund"
            if category in {"Income", "Uncategorized"}:
                category = "Refunds"
        elif flow_kind == "income" and row.get("source_kind") == "bbva" and re.search(
                r"rimbors|storn|refund|cashback", refund_text, re.I):
            flow_kind = "credit"
            if category in {"Income", "Uncategorized"}:
                category = "Credits"
        if flow_kind == "spend" and row.get("source_kind") == "bbva" and "preliev" in str(metadata.get("source_category") or "").casefold():
            flow_kind = "cash_withdrawal"
        event = {
            "movement_id": row["id"],
            "date": movement_date(row),
            "source": str(row.get("account") or row.get("source_kind") or ""),
            "merchant": str(metadata.get("merchant") or row.get("description") or "Unknown"),
            "description": str(row.get("description") or ""),
            "flow_kind": flow_kind,
            "category": category,
            "subcategory": str(metadata.get("subcategory") or ""),
            "amount_eur": Decimal(str(metadata.get("amount_eur") or abs(movement_decimal(row, "amount")))),
            "currency": str(row.get("currency") or "EUR"),
            "native_amount": movement_decimal(row, "amount"),
            "confidence": metadata.get("confidence"),
            "source_category": metadata.get("source_category"),
        }
        if metadata.get("account_label"):
            event["account"] = str(metadata["account_label"])
        event = reclassify_with_rules(event, rules)
        flow_kind, category = event["flow_kind"], event["category"]
        if flow_kind in {"income", "credit"} and is_cash_deposit(event) and cash_ledger_covers(cash_span, event["date"]):
            # Cash paid in at the bank on a day the cash ledger's balances bracket: the
            # ledger accounts for where that cash came from (an unrecorded inflow shows
            # as its Calculated income), so the deposit is a transfer from Cash (see
            # cash_ledger_bank_movements). Otherwise it stays income: the ledger records
            # spending, not the cash that came in.
            event.update(flow_kind="top_up", internal=True, cash_deposit=True)
            if category in {"Income", "Credits", "Uncategorized"}:
                event["category"] = "Top-ups"
        events.append(event)
    events = personal.classify(owner, events)
    for event in events:
        if event.get("cash_deposit") and event["flow_kind"] != "top_up":
            # The user's own transaction type wins: no longer a transfer from Cash.
            event.pop("cash_deposit")
            event.pop("internal", None)
    events += cash_entries
    mark_internal_transfers(events)
    return sorted(events, key=lambda item: (item["date"], item["source"], item["merchant"]))


def account_transfer_event(
    row: dict[str, Any], card_ids: set[str], statement_keys: Counter[str] | None = None
) -> dict[str, Any] | None:
    metadata = row.get("metadata") or {}
    amount = movement_decimal(row, "amount")
    if movement_decimal(metadata, "contribution_change") == ZERO or amount == ZERO:
        return None
    if str(metadata.get("transaction_id") or "") in card_ids:
        return None
    key = statement_match_key(row)
    if statement_keys is not None and statement_keys[key] > 0:
        statement_keys[key] -= 1
        return None
    incoming = amount > ZERO
    return {
        "movement_id": row["id"],
        "date": movement_date(row),
        "source": str(row.get("account") or row.get("source_kind") or ""),
        "merchant": str(metadata.get("merchant") or ("Top-up" if incoming else "Withdrawal")),
        "description": str(row.get("description") or ""),
        "flow_kind": "top_up" if incoming else "transfer_out",
        "category": "Top-ups" if incoming else "Transfers out",
        "subcategory": "",
        "amount_eur": abs(amount),
        "currency": str(row.get("currency") or "EUR"),
        "native_amount": amount,
        "confidence": 0.9,
        "source_category": None,
    }


def unmatched_statement_keys(
    statement_rows: list[dict[str, Any]], movements: list[dict[str, Any]], card_ids: set[str]
) -> Counter[str]:
    """Statement-row keys left for cash rows once rows matched by transaction id have used theirs."""

    matched = Counter(
        statement_match_key(row)
        for row in movements
        if row.get("event_type") == "cash_flow" and str((row.get("metadata") or {}).get("transaction_id") or "") in card_ids
    )
    return Counter(statement_match_key(row) for row in statement_rows) - matched


def statement_match_key(row: dict[str, Any]) -> str:
    account = re.sub(r"[^a-z0-9]", "", str(row.get("account") or row.get("source_kind") or "").casefold())
    amount = movement_decimal(row, "amount").quantize(Decimal("0.01"))
    return f"{account}|{str(row.get('occurred_on'))[:10]}|{amount}"


INTERNAL_TRANSFER_DAYS = 4


# What a transfer's text says about the other account: its bank's name, or the
# bank code (ABI) inside an Italian IBAN (IT, two check digits, CIN, ABI, …).
TRANSFER_PEERS = (
    ("revolut", re.compile(r"\brevolut\b|\bIT\d{2}[A-Z]03669\d", re.IGNORECASE)),
    ("traderepublic", re.compile(r"\btrade\s*republic\b", re.IGNORECASE)),
    ("intesa", re.compile(r"\bintesa\b|\bIT\d{2}[A-Z]03069\d", re.IGNORECASE)),
    ("fineco", re.compile(r"\bfineco\b|\bIT\d{2}[A-Z]03015\d", re.IGNORECASE)),
    ("bbva", re.compile(r"\bbbva\b", re.IGNORECASE)),
)
INFLOW_PREFERENCE = {"top_up": 0, "credit": 1, "income": 2}


def transfer_peers(event: dict[str, Any]) -> set[str]:
    """Banks a transfer's merchant or description names as the other side, its own bank aside."""

    own = account_key(event.get("source"))
    text = f"{event.get('merchant') or ''} {event.get('description') or ''}"
    return {peer for peer, pattern in TRANSFER_PEERS if pattern.search(text) and not own.startswith(peer)}


def mark_internal_transfers(events: list[dict[str, Any]]) -> None:
    """Flag giroconti: an outflow from one own account matched by an equal inflow
    into another within a few days. Both legs stay in the ledger; the dashboard
    hides them in the consolidated view and shows them per account on request.

    Each outflow takes the closest such inflow, a top-up before a credit or income.
    When either side's text names the other bank (Trade Republic's "Inviato da
    Revolut", a sender IBAN with Revolut's bank code), only that bank's rows match,
    and such a confirmed pair comes before a closer unconfirmed one. Rows already
    flagged (cash paid in from the cash ledger) are left alone."""
    def event_day(event: dict[str, Any]) -> date:
        return date.fromisoformat(str(event["date"])[:10])

    def is_peer(event: dict[str, Any], peers: set[str]) -> bool:
        return not peers or any(account_key(event.get("source")).startswith(peer) for peer in peers)

    outflows = [e for e in events if e.get("flow_kind") in {"personal_transfer", "transfer_out"} and not e.get("internal")]
    inflows = [e for e in events if e.get("flow_kind") in INFLOW_PREFERENCE and not e.get("internal")]
    peers = {id(event): transfer_peers(event) for event in [*outflows, *inflows]}
    used: set[int] = set()
    for out in sorted(outflows, key=event_day):
        amount = Decimal(str(out.get("amount_eur") or 0))
        best: tuple[tuple[int, int, int], dict[str, Any]] | None = None
        for candidate in inflows:
            # Statement rows name the source by id, cash rows by label: same account.
            if id(candidate) in used or account_key(candidate.get("source")) == account_key(out.get("source")):
                continue
            if abs(Decimal(str(candidate.get("amount_eur") or 0)) - amount) > Decimal("0.01"):
                continue
            distance = abs((event_day(candidate) - event_day(out)).days)
            if distance > INTERNAL_TRANSFER_DAYS:
                continue
            if not is_peer(out, peers[id(candidate)]) or not is_peer(candidate, peers[id(out)]):
                continue
            named = bool(peers[id(candidate)] or peers[id(out)])
            score = (0 if named else 1, distance, INFLOW_PREFERENCE[str(candidate["flow_kind"])])
            if best is None or score < best[0]:
                best = (score, candidate)
        if best is not None:
            inflow = best[1]
            out["internal"] = inflow["internal"] = True
            used.add(id(inflow))
            if is_revolut_payer_inflow(inflow):
                # Another imported account sent it: the user's own money, whatever the payer looked like.
                inflow["flow_kind"] = "top_up"
                if inflow.get("category") in {"Income", "Credits", "Money received", "Uncategorized"}:
                    inflow["category"] = "Top-ups"


def is_revolut_payer_inflow(event: dict[str, Any]) -> bool:
    """A Revolut payment in that its payer made income or a credit, and the user did not set its type."""

    return (
        account_key(event.get("source")).startswith("revolut")
        and event.get("flow_kind") in {"income", "credit"}
        and not event.get("flow_kind_chosen")
        and REVOLUT_PAYER.fullmatch(" ".join(str(event.get("description") or "").split())) is not None
    )


# Sources whose cash_flow rows are the account's complete ledger, and sources whose
# statement rows are. Fineco's cash_flow rows repeat only its transfers.
CASH_LEDGER_SOURCES = {"trade_republic", "bbva", "revolut", "manual_adjustment"}
STATEMENT_LEDGER_SOURCES = {"intesa", "fineco"}
NOT_STATEMENT_ROWS = {"trade", "dividend", "cost", "tax", "dividend_tax", "interest", "cash_flow", "balance_checkpoint"}


def reconciliation_account(row: dict[str, Any]) -> str | None:
    """The cash account a ledger row moves, if it belongs to that account's complete ledger."""

    source = str(row.get("source_kind") or "")
    event_type = str(row.get("event_type") or "")
    sub_account = str((row.get("metadata") or {}).get("account_label") or "")
    if source == "revolut" and sub_account and event_type in {"balance_checkpoint", "cash_flow"}:
        return sub_account  # one consolidated-statement sub-account, e.g. "Revolut · Vacanze (EUR)"
    if event_type == "balance_checkpoint":
        return expense_source_label(str(row.get("account") or source))
    if event_type == "cash_flow":
        return (str(row.get("account") or "") or None) if source in CASH_LEDGER_SOURCES else None
    if source in STATEMENT_LEDGER_SOURCES and event_type not in NOT_STATEMENT_ROWS:
        return expense_source_label(source)
    return None


CASH_ACCOUNT = "Cash"
CASH_ACCOUNT_ALIASES = {"cash", "contanti", "portafoglio", "wallet", "cashledger"}


def coverage_span(days: list[date], checkpoints: list[date], stated: tuple[date, date] | None = None) -> tuple[date, date] | None:
    """The inclusive days one file covers for one account.

    A statement with an opening and a closing balance covers the days after the
    opening one through the closing one; a file that states its period covers that
    period; any other file covers its first through its last movement.
    """

    if len(checkpoints) >= 2:
        return min(checkpoints) + timedelta(days=1), max(checkpoints)
    if stated:
        return stated
    if days:
        return min(days), max(days)
    return None


def import_coverage_ranges(source: str, path: Path, movements: list[dict[str, Any]]) -> list[tuple[str, date, date]]:
    """``(account, first_day, last_day)`` per reconciled account, from a file's full reading."""

    stated = read_intesa_export_period(path) if source == "intesa" and path.suffix.casefold() != ".pdf" else None
    buckets: dict[str, tuple[list[date], list[date]]] = {}
    for movement in movements:
        account = reconciliation_account({**movement, "source_kind": source, "account": movement.get("account") or movement.get("broker")})
        if not account:
            continue
        days, checkpoints = buckets.setdefault(account, ([], []))
        day = date.fromisoformat(movement_text(movement.get("occurred_on"))[:10])
        (checkpoints if movement.get("event_type") == "balance_checkpoint" else days).append(day)
    ranges = []
    for account, (days, checkpoints) in buckets.items():
        span = coverage_span(days, checkpoints, stated)
        if span:
            ranges.append((account, *span))
    return ranges


def reconciliation_inputs(
    owner: str,
    expense_events: list[dict[str, Any]] | None = None,
) -> tuple[list[AccountMovement], list[BalanceCheckpoint], dict[str, list[tuple[date, date]]]]:
    """Every EUR movement of each cash account, the statement balances known for it,
    and the days its imported files cover.

    A sub-account in another currency (a consolidated Revolut statement's CHF
    account) reconciles in its own currency: its movements and balances are native.

    The manual cash ledger is an account too: its entries are its movements, its
    opening balance holds the day before its first entry, and as a ledger the user
    keeps it covers every day from its first entry or balance through today. When
    the ledger is in use, bank movements of physical cash move it as well: a cash
    withdrawal puts money into it, cash paid in at a bank that is not counted as
    income takes money out (see :func:`cash_ledger_bank_movements`).
    ``expense_events`` are the classified ledger rows when the caller already has them.
    """

    ensure_legacy_statements_imported(owner)
    store = get_movement_store()
    movements: list[AccountMovement] = []
    checkpoints: list[BalanceCheckpoint] = []
    stored: dict[int, dict[str, tuple[list[date], list[date]]]] = {}
    for row in store.movements(owner):
        account = reconciliation_account(row)
        if not account:
            continue
        amount = movement_decimal(row, "amount")
        days, points = stored.setdefault(int(row.get("import_id") or 0), {}).setdefault(account, ([], []))
        if row.get("event_type") == "balance_checkpoint":
            checkpoints.append(BalanceCheckpoint(account, movement_date(row), amount, "statement", str(row.get("description") or "")))
            points.append(movement_date(row))
            continue
        days.append(movement_date(row))
        currency = normalize_currency_code(row.get("currency") or "EUR")
        if currency != "EUR":
            native_account = normalize_currency_code((row.get("metadata") or {}).get("sub_account_currency") or "EUR") == currency
            if row.get("event_type") == "cash_flow" and not native_account:
                continue  # a foreign-currency pocket is a balance of its own
            if not native_account:
                amount_eur = abs(Decimal(str((row.get("metadata") or {}).get("amount_eur") or 0)))
                amount = amount_eur if amount > ZERO else -amount_eur
        movements.append(AccountMovement(account, movement_date(row), amount))
    coverage: dict[str, list[tuple[date, date]]] = {}
    recorded = store.coverage(owner)
    for _import_id, account, first, last in recorded:
        coverage.setdefault(account, []).append((first, last))
    # Imports read before coverage was recorded: what their stored rows span.
    described = {import_id for import_id, *_ in recorded}
    for import_id, accounts in stored.items():
        if import_id in described:
            continue
        for account, (days, points) in accounts.items():
            span = coverage_span(days, points)
            if span:
                coverage.setdefault(account, []).append(span)

    ledger = PersonalLedger(MOVEMENT_DATABASE)
    cash = ledger.cash_events(owner)
    movements += [AccountMovement(CASH_ACCOUNT, event["date"], Decimal(event["native_amount"])) for event in cash]
    opening = ledger.cash_balance(owner).get("opening_balance")
    opening_checkpoint = cash_opening_checkpoint(ledger, owner, cash)
    if opening_checkpoint is not None:
        checkpoints.append(opening_checkpoint)
    cash_balances = [entry["date"] for entry in ledger.account_balances(owner) if entry["account"] == CASH_ACCOUNT]
    starts = [event["date"] for event in cash] + [day + timedelta(days=1) for day in cash_balances]
    if starts:
        coverage.setdefault(CASH_ACCOUNT, []).append((min(starts), date.today()))  # noqa: DTZ011
    if cash or opening is not None or cash_balances:
        events = expense_events if expense_events is not None else read_ledger_expenses(owner)
        movements += cash_ledger_bank_movements(events, cash)
    return movements, checkpoints, coverage


CASH_DEPOSIT = re.compile(r"versament\w*\W+(?:\w+\W+){0,3}contant|contant\w*\W+(?:\w+\W+){0,3}versat|\bcash deposit", re.IGNORECASE)


def is_cash_deposit(event: dict[str, Any]) -> bool:
    """Money in at a bank that was physical cash paid in, e.g. Intesa's "Versamento Contanti"."""

    if event.get("calculated") or event.get("source") == "cash" or Decimal(str(event.get("native_amount") or 0)) <= ZERO:
        return False
    text = f"{event.get('source_category') or ''} {event.get('merchant') or ''} {event.get('description') or ''}"
    return CASH_DEPOSIT.search(text) is not None


def cash_opening_checkpoint(ledger: PersonalLedger, owner: str, cash: list[dict[str, Any]]) -> BalanceCheckpoint | None:
    """The cash ledger's opening balance, held on the day before its first entry; None without entries."""

    opening = ledger.cash_balance(owner).get("opening_balance")
    if not cash or opening is None:
        return None
    return BalanceCheckpoint(CASH_ACCOUNT, cash[0]["date"] - timedelta(days=1), Decimal(str(opening)), "manual", "cash-opening")


def cash_ledger_span(ledger: PersonalLedger, owner: str, cash: list[dict[str, Any]]) -> tuple[date, date] | None:
    """``(first, last)`` days of the cash ledger's balance checkpoints, or None with fewer than two.

    The checkpoints are the balances entered for Cash and the opening balance, which
    therefore counts only together with a later balance. Every day after ``first``
    through ``last`` lies in a reconciled Cash interval, which the ledger, as a ledger
    the user keeps, covers in full: cash that came in on such a day without an entry
    shows up as Calculated income of Cash.
    """

    days = {entry["date"] for entry in ledger.account_balances(owner) if account_key(entry["account"]) == account_key(CASH_ACCOUNT)}
    opening = cash_opening_checkpoint(ledger, owner, cash)
    if opening is not None:
        days.add(opening.day)
    return (min(days), max(days)) if len(days) >= 2 else None


def cash_ledger_covers(span: tuple[date, date] | None, day: date) -> bool:
    """Whether ``day`` falls in a reconciled interval of the cash ledger (see :func:`cash_ledger_span`)."""

    return span is not None and span[0] < day <= span[1]


def cash_ledger_bank_movements(events: list[dict[str, Any]], cash_entries: list[dict[str, Any]]) -> list[AccountMovement]:
    """Bank movements of physical cash, as movements of the manual cash ledger.

    A bank's cash withdrawal (``cash_withdrawal``) puts its EUR amount into the cash
    ledger; cash paid in at a bank (a cash deposit, see :func:`is_cash_deposit`)
    takes it out unless the deposit is counted as income (or a credit): then the
    cash came from outside the ledger and never was in it, so taking it out too would
    count the same money twice, once as income and once as Calculated income of Cash.
    A withdrawal is never income or spending, so it moves Cash either way. A transfer
    the user already entered in the cash ledger for the same money (a cash transfer in
    for a withdrawal, out for a deposit, of the same amount within a few days) stands
    for it, so it is not counted twice.
    """

    recorded = [
        {"direction": entry.get("cash_direction"), "day": entry["date"], "amount": Decimal(str(entry["amount_eur"])), "used": False}
        for entry in cash_entries
        if entry.get("cash_direction") in {"transfer_in", "transfer_out"}
    ]
    result: list[AccountMovement] = []
    for event in sorted(events, key=lambda item: str(item.get("date"))):
        if event.get("calculated") or event.get("source") == "cash":
            continue
        if event.get("flow_kind") == "cash_withdrawal":
            direction, sign = "transfer_in", Decimal(1)
        elif is_cash_deposit(event) and event.get("flow_kind") not in {"income", "credit"}:
            direction, sign = "transfer_out", Decimal(-1)
        else:
            continue
        day = date.fromisoformat(str(event["date"])[:10])
        amount = abs(Decimal(str(event.get("amount_eur") or 0)))
        entered = next(
            (
                entry for entry in recorded
                if not entry["used"] and entry["direction"] == direction
                and abs(entry["amount"] - amount) <= Decimal("0.01")
                and abs((entry["day"] - day).days) <= INTERNAL_TRANSFER_DAYS
            ),
            None,
        )
        if entered is not None:
            entered["used"] = True
            continue
        result.append(AccountMovement(CASH_ACCOUNT, day, sign * amount))
    return result


def reconciliation_account_names(owner: str) -> set[str]:
    """Accounts a balance can be entered for: every reconciled account, and the cash ledger."""

    movements, checkpoints, _coverage = reconciliation_inputs(owner)
    return {item.account for item in [*movements, *checkpoints]} | {CASH_ACCOUNT}


def resolve_account_label(label: str, accounts: set[str]) -> str | None:
    """The ledger account a user-written label names, ignoring case and spaces; None when unknown."""

    key = account_key(label)
    if key in CASH_ACCOUNT_ALIASES:
        return CASH_ACCOUNT if CASH_ACCOUNT in accounts else None
    names = {account_key(name): name for name in accounts}
    for source, source_label in SOURCE_LABELS.items():
        target = names.get(account_key(expense_source_label(source))) or names.get(account_key(source_label))
        if target:
            names.setdefault(account_key(source), target)
            names.setdefault(account_key(source_label), target)
    return names.get(key)


def import_balance_csv(owner: str, text: str) -> dict[str, Any]:
    """Bulk balances from ``account,date,balance[,currency]``; unknown accounts are reported, not guessed."""

    rows, skipped = read_ledger_csv(text, BALANCE_COLUMNS, {"account", "date", "balance"})
    accounts = reconciliation_account_names(owner)
    entries: list[tuple[str, date, Decimal]] = []
    for line, row in rows:
        account = resolve_account_label(row["account"], accounts)
        day = parse_ledger_date(row["date"])
        balance = parse_ledger_amount(row["balance"])
        currency = normalize_currency_code(row.get("currency") or "EUR")
        reason = (
            f"unknown account {row['account']!r}" if account is None
            else "unreadable date" if day is None
            else "the date is in the future" if day > date.today()  # noqa: DTZ011
            else "unreadable balance" if balance is None
            else f"only EUR balances are supported, not {currency}" if currency != "EUR"
            else ""
        )
        if reason or account is None or day is None or balance is None:
            skipped.append({"line": line, "reason": reason})
            continue
        entries.append((account, day, balance))
    counts = PersonalLedger(MOVEMENT_DATABASE).import_account_balances(owner, entries)
    return {"kind": "balances", **counts, "skipped": skipped}


def import_cash_csv(owner: str, text: str, categories: list[str]) -> dict[str, Any]:
    """Bulk cash spending from ``date,amount,description,category[,subcategory]``; re-importing adds nothing twice."""

    rows, skipped = read_ledger_csv(text, CASH_COLUMNS, {"date", "amount", "description", "category"})
    by_key = {" ".join(name.split()).casefold(): name for name in categories}
    payloads = []
    for line, row in rows:
        day = parse_ledger_date(row["date"])
        amount = parse_ledger_amount(row["amount"])
        category = by_key.get(" ".join(row["category"].split()).casefold()) if row["category"] else "Uncategorized"
        description = " ".join(row["description"].split())
        reason = (
            "unreadable date" if day is None
            else "the date is in the future" if day > date.today()  # noqa: DTZ011
            else "unreadable amount" if amount is None or amount == ZERO
            else "a description is required" if not description
            else "descriptions are at most 500 characters" if len(description) > 500
            else f"unknown category {row['category']!r} (create it first)" if category is None
            else ""
        )
        if reason or day is None or amount is None or category is None:
            skipped.append({"line": line, "reason": reason})
            continue
        payloads.append({
            # Spending is the only kind this file holds; a sign in the amount is ignored.
            "date": day.isoformat(), "amount": str(abs(amount).quantize(Decimal("0.01"))), "flow_kind": "spend",
            "merchant": description, "description": description, "category": category,
            "subcategory": " ".join(row.get("subcategory", "").split()),
        })
    counts = PersonalLedger(MOVEMENT_DATABASE).import_cash_entries(owner, payloads, categories)
    return {"kind": "cash", **counts, "skipped": skipped}


def foreign_account_currencies(owner: str) -> dict[str, tuple[str, dict[date, Decimal]]]:
    """Accounts reconciled in a currency other than EUR: ``account_key → (currency, {day: EUR per unit})``.

    The rates are those the statement's own EUR column implies at each balance.
    """

    result: dict[str, tuple[str, dict[date, Decimal]]] = {}
    for row in get_movement_store().movements(owner, ("balance_checkpoint",)):
        currency = normalize_currency_code(row.get("currency") or "EUR")
        account = reconciliation_account(row)
        if currency == "EUR" or not account:
            continue
        _currency, rates = result.setdefault(account_key(account), (currency, {}))
        balance = movement_decimal(row, "amount")
        balance_eur = (row.get("metadata") or {}).get("balance_eur")
        if balance != ZERO and balance_eur not in {None, ""}:
            rates[movement_date(row)] = Decimal(str(balance_eur)) / balance
    return result


def foreign_calculated_rows(
    rows: list[dict[str, Any]], foreign: dict[str, tuple[str, dict[date, Decimal]]]
) -> list[dict[str, Any]]:
    """Calculated rows of foreign-currency accounts, in their currency and converted to EUR.

    A gap is converted at the rate of the balance nearest its date; without any
    rate it cannot be counted in EUR and stays only in the interval it belongs to.
    """

    result = []
    for row in rows:
        entry = foreign.get(account_key(row["source"]))
        if entry is None:
            result.append(row)
            continue
        currency, rates = entry
        if not rates:
            continue
        nearest = min(rates, key=lambda day: abs((day - row["date"]).days))
        gap = Decimal(str(row["native_amount"]))
        result.append({**row, "currency": currency, "amount_eur": abs(gap * rates[nearest]).quantize(Decimal("0.01"))})
    return result


def balance_reconciliation(owner: str, expense_events: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Statement and manual balances against each account's recorded movements (see reconcile_balances).

    Amounts of an account in another currency are in that currency (``currency``).
    """

    movements, checkpoints, coverage = reconciliation_inputs(owner, expense_events)
    manual = PersonalLedger(MOVEMENT_DATABASE).account_balances(owner)
    checkpoints += [BalanceCheckpoint(entry["account"], entry["date"], entry["balance"], "manual", entry["id"]) for entry in manual]
    result = reconcile_balances(movements, checkpoints, coverage=coverage)
    foreign = foreign_account_currencies(owner)
    if foreign:
        result["rows"] = foreign_calculated_rows(result["rows"], foreign)

    def currency_of(account: str) -> str:
        return foreign.get(account_key(account), ("EUR", {}))[0]
    entries: dict[str, list[dict[str, Any]]] = {}
    for entry in manual:
        entries.setdefault(account_key(entry["account"]), []).append(
            {"id": entry["id"], "date": entry["date"].isoformat(), "balance_eur": money(entry["balance"])}
        )

    def day(value: date | None) -> str | None:
        return value.isoformat() if value else None

    return {
        "rows": result["rows"],
        "accounts": [
            {
                "account": item["account"],
                "currency": currency_of(item["account"]),
                "status": item["status"],
                "message": item["message"],
                "reconciled_to": day(item["reconciled_to"]),
                "movements": item["movements"],
                "first_movement": day(item["first_movement"]),
                "last_movement": day(item["last_movement"]),
                "latest_balance_eur": money(item["latest_balance"]) if item["latest_balance"] is not None else None,
                "latest_balance_date": day(item["latest_balance_date"]),
                "missing_periods": item["missing_periods"],
                "calculated_expenses_eur": money(item["calculated_expenses"]),
                "calculated_income_eur": money(item["calculated_income"]),
                "manual_balances": entries.get(account_key(item["account"]), []),
            }
            for item in result["accounts"]
        ],
        "intervals": [
            {
                "account": item["account"],
                "currency": currency_of(item["account"]),
                "start": item["start"].isoformat(),
                "end": item["end"].isoformat(),
                "opening_eur": money(item["opening"]),
                "closing_eur": money(item["closing"]),
                "recorded_eur": money(item["recorded"]),
                "movements": item["movements"],
                "gap_eur": money(item["gap"]),
                "calculated": item["calculated"],
                "status": item["status"],
                "missing": [{"from": first.isoformat(), "to": last.isoformat()} for first, last in item["missing"]],
                "origin": item["origin"],
            }
            for item in result["intervals"]
        ],
    }


def expense_row_key(row: Mapping[str, Any]) -> str | None:
    """The key a group stores for a transaction (see PersonalLedger.set_group_row)."""

    if row.get("movement_id") is not None:
        return f"m{row['movement_id']}"
    if row.get("cash_id"):
        return f"c{row['cash_id']}"
    return None


GROUP_ROW_KINDS = {"spend", "refund", "income", "credits"}


def expense_group_summary(group: Mapping[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    """A group's transactions and totals: spending (refunds lower it), money in and the net."""

    pattern = re.compile(group["match"], re.IGNORECASE) if group.get("match") else None
    start, end = group.get("start") or "", group.get("end") or ""
    excluded_categories = set(group.get("exclude_categories") or [])
    included, excluded = set(group.get("include") or []), set(group.get("exclude") or [])
    members: list[dict[str, Any]] = []
    for row in rows:
        key = expense_row_key(row)
        kind = expense_row_kind(row)
        if key is None or key in excluded or row.get("internal") or kind not in GROUP_ROW_KINDS:
            continue
        day = str(row.get("date") or "")
        in_range = bool(start or end) and (not start or day >= start) and (not end or day <= end) and (
            row.get("category") not in excluded_categories)
        matched = pattern is not None and pattern.search(
            " ".join(str(row.get(field) or "") for field in ("merchant", "description", "category", "subcategory"))) is not None
        if key in included or in_range or matched:
            members.append(row)
    spend = income = credits = ZERO
    by_category: dict[str, dict[str, Any]] = {}
    money_in: dict[str, dict[str, Any]] = {}
    for row in members:
        amount = Decimal(str(row.get("amount_eur") or 0))
        kind = expense_row_kind(row)
        if kind in {"spend", "refund"}:
            signed = -amount if kind == "refund" else amount
            spend += signed
            bucket = by_category.setdefault(row.get("category") or "Uncategorized", {"category": row.get("category") or "Uncategorized", "amount_eur": ZERO, "count": 0})
            bucket["amount_eur"] += signed
            bucket["count"] += 1
        else:
            if kind == "income":
                income += amount
            else:
                credits += amount
            label = row.get("subcategory") or row.get("category") or ""
            bucket = money_in.setdefault(label, {"label": label, "amount_eur": ZERO, "count": 0})
            bucket["amount_eur"] += amount
            bucket["count"] += 1
    dates = sorted(str(row.get("date")) for row in members)
    first, last = (start or (dates[0] if dates else "")), (end or (dates[-1] if dates else ""))
    days = (date.fromisoformat(last) - date.fromisoformat(first)).days + 1 if first and last and first <= last else 0
    return {
        **dict(group),
        "rows": [expense_row_key(row) for row in sorted(members, key=lambda item: str(item.get("date")), reverse=True)],
        "count": len(members),
        "first_date": dates[0] if dates else None,
        "last_date": dates[-1] if dates else None,
        "days": days,
        "spend_eur": money(spend),
        "income_eur": money(income),
        "credits_eur": money(credits),
        "net_eur": money(income + credits - spend),
        "spend_per_day_eur": money(spend / days) if days else None,
        "by_category": [
            {**item, "amount_eur": money(item["amount_eur"])}
            for item in sorted(by_category.values(), key=lambda item: item["amount_eur"], reverse=True)
        ],
        "money_in": [
            {**item, "amount_eur": money(item["amount_eur"])}
            for item in sorted(money_in.values(), key=lambda item: item["amount_eur"], reverse=True)
        ],
    }


def expense_subcategories(rows: list[dict[str, Any]], rules: list[dict[str, str]]) -> dict[str, list[str]]:
    """Subcategories in use per category (rows and rules), so new entries reuse the same names."""

    found: dict[str, set[str]] = {}
    for item in [*rows, *rules]:
        category, subcategory = str(item.get("category") or ""), str(item.get("subcategory") or "").strip()
        if category and subcategory:
            found.setdefault(category, set()).add(subcategory)
    return {category: sorted(names, key=str.casefold) for category, names in sorted(found.items())}


def personal_expenses_payload(owner: str) -> dict[str, Any]:
    events = read_ledger_expenses(owner)
    reconciliation = balance_reconciliation(owner, events)
    payload = summarize_expense_events(events + reconciliation.pop("rows"))
    payload["reconciliation"] = reconciliation
    payload["categories"] = PersonalLedger(MOVEMENT_DATABASE).categories(owner, EXPENSE_CATEGORIES)
    payload["rules"] = PersonalLedger(MOVEMENT_DATABASE).rules(owner)
    payload["file_rules"] = expense_rule_rows()
    payload["subcategories"] = expense_subcategories(payload["rows"], payload["file_rules"])
    payload["groups"] = [expense_group_summary(group, payload["rows"]) for group in PersonalLedger(MOVEMENT_DATABASE).groups(owner)]
    payload["budgets"] = PersonalLedger(MOVEMENT_DATABASE).budgets(owner)
    payload["budget_categories"] = [category for category in payload["categories"] if category not in NON_SPENDING_CATEGORIES]
    payload["cash_rows"] = [expense_event_payload(row) for row in PersonalLedger(MOVEMENT_DATABASE).cash_events(owner)]
    payload["cash_ledger"] = PersonalLedger(MOVEMENT_DATABASE).cash_balance(owner)
    coverage = {}
    for row in payload["rows"]:
        if row.get("calculated"):
            continue
        source = row["source_label"]
        bucket = coverage.setdefault(source, {"source": source, "first_date": row["date"], "last_date": row["date"], "rows": 0})
        bucket["first_date"] = min(bucket["first_date"], row["date"])
        bucket["last_date"] = max(bucket["last_date"], row["date"])
        bucket["rows"] += 1
    payload["coverage"] = list(coverage.values())
    payload.pop("recent_rows", None)
    payload.pop("credits", None)
    return payload


@app.route("/api/expenses", methods=["GET", "POST"])
def api_personal_expenses():
    try:
        body = (request.get_json(silent=True) or {}) if request.method == "POST" else {}
        if not isinstance(body, dict):
            raise ValueError("Expected a JSON object")
        owner = configured_portfolio_id(body.get("portfolio_id") or request.args.get("person", PRIMARY_PORTFOLIO_ID))
        imported: dict[str, Any] | None = None
        if request.method == "POST":
            # JSON-only writes and same-origin checks prevent cross-site form submissions.
            if not request.is_json or (request.headers.get("Origin") and request.headers["Origin"] != request.host_url.rstrip("/")):
                return jsonify({"error": "Same-origin JSON request required"}), 403
            personal = PersonalLedger(MOVEMENT_DATABASE)
            action = body.get("action")
            categories = personal.categories(owner, EXPENSE_CATEGORIES)
            if action == "add_category":
                personal.add_category(owner, str(body.get("name") or ""))
            elif action == "category":
                category = str(body.get("category") or "")
                subcategory = str(body.get("subcategory") or "").strip()
                if category not in categories or len(subcategory) > 500:
                    raise ValueError("Choose a valid category and subcategory")
                event = next((row for row in read_ledger_expenses(owner)
                              if row.get("movement_id") == body.get("movement_id")), None)
                if event is None:
                    raise ValueError("Imported transaction not found")
                corrected_kind = str(body.get("flow_kind") or event["flow_kind"])
                if corrected_kind not in PersonalLedger.SUPPORTED_KINDS:
                    raise ValueError("Choose a supported transaction type")
                changed_direction = corrected_kind != event["flow_kind"]
                personal.set_category(owner, event, category, subcategory,
                                      body.get("learn") is True and not changed_direction, body.get("include_past", True) is True)
                if changed_direction:
                    personal.set_direction(owner, event["movement_id"], corrected_kind)
            elif action == "save_cash":
                personal.save_cash(owner, body, categories)
            elif action == "opening_balance":
                personal.set_opening_balance(owner, body.get("amount"))
            elif action == "delete_cash":
                personal.delete_cash(owner, str(body.get("id") or ""))
            elif action == "save_balance":
                personal.save_account_balance(owner, body, reconciliation_account_names(owner))
            elif action == "delete_balance":
                personal.delete_account_balance(owner, str(body.get("id") or ""))
            elif action == "import_balances":
                imported = import_balance_csv(owner, str(body.get("csv") or ""))
            elif action == "import_cash":
                imported = import_cash_csv(owner, str(body.get("csv") or ""), categories)
            elif action == "delete_rule":
                personal.delete_rule(owner, str(body.get("source") or ""), str(body.get("merchant") or ""), str(body.get("flow_kind") or ""))
            elif action == "replace_file_rules":
                imported = {"kind": "rules", "added": replace_expense_rules(str(body.get("csv") or ""))}
            elif action == "add_file_rule":
                add_expense_rule(body)
            elif action == "delete_file_rule":
                delete_expense_rule(body.get("index"), str(body.get("pattern") or ""))
            elif action == "save_group":
                personal.save_group(owner, body, categories)
            elif action == "delete_group":
                personal.delete_group(owner, str(body.get("id") or ""))
            elif action == "group_row":
                personal.set_group_row(owner, str(body.get("id") or ""), str(body.get("row") or ""), str(body.get("state") or ""))
            elif action == "save_budget":
                spending = [category for category in categories if category not in NON_SPENDING_CATEGORIES]
                personal.set_budget(owner, str(body.get("category") or ""), body.get("amount"), spending)
            else:
                raise ValueError("Unknown ledger action")
        payload = personal_expenses_payload(owner)
        if imported is not None:
            payload["import_result"] = imported
        return jsonify(payload)
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


def read_ledger_interests(portfolio_id: str = PRIMARY_PORTFOLIO_ID) -> list[dict[str, Any]]:
    owner = configured_portfolio_id(portfolio_id)
    ensure_legacy_statements_imported(owner)
    interests: list[dict[str, Any]] = []
    for row in get_movement_store().movements(owner, ("interest",)):
        metadata = row.get("metadata") or {}
        net = movement_decimal(row, "amount")
        tax = movement_decimal(row, "tax")
        interests.append(
            {
                "broker": str(row.get("account") or SOURCE_LABELS.get(str(row.get("source_kind")), "")),
                "date": movement_date(row),
                "net_eur": net,
                "tax_eur": tax,
                "gross_eur": Decimal(str(metadata.get("gross_eur") or net + tax)),
                "description": str(row.get("description") or "Cash Interest"),
            }
        )
    return sorted(interests, key=lambda item: item["date"], reverse=True)


def read_ledger_cash_events(portfolio_id: str, account: str) -> list[dict[str, Any]]:
    owner = configured_portfolio_id(portfolio_id)
    ensure_legacy_statements_imported(owner)
    events: list[dict[str, Any]] = []
    for row in get_movement_store().movements(owner, ("cash_flow",)):
        if str(row.get("account") or "").casefold() != account.casefold():
            continue
        occurred_on = str(row["occurred_on"])
        try:
            event_time = datetime.fromisoformat(occurred_on)
        except ValueError:
            event_time = datetime.combine(movement_date(row), datetime.min.time())
        metadata = row.get("metadata") or {}
        events.append(
            {
                "datetime": event_time,
                "date": event_time.date(),
                "cash_change": movement_decimal(row, "amount"),
                "contrib_change": Decimal(str(metadata.get("contribution_change") or 0)),
                "currency": str(row.get("currency") or "EUR"),
            }
        )
    return events


def import_status_payload(portfolio_id: str = PRIMARY_PORTFOLIO_ID) -> dict[str, Any]:
    owner = configured_portfolio_id(portfolio_id)
    ensure_legacy_statements_imported(owner)
    store = get_movement_store()
    ledger = store.summary(owner)
    has_trade_source = bool(store.movements(owner, ("trade",)))
    return {
        **ledger,
        "import_list": [
            {
                "id": record.id,
                "source": record.source_kind,
                "name": record.original_name,
                "imported_at": record.imported_at,
                "movements": record.movement_count,
                "deletable": record.source_kind in SOURCE_LABELS and not record.stored_path.startswith("private-ledger://"),
            }
            for record in reversed(store.imports(owner))
        ],
        "ready": has_trade_source,
        "portfolio_id": owner,
        "migration_errors": _legacy_import_errors.get(owner, []),
        "outdated_without_file": _stale_imports.get(owner, []),
        "source_dir": "sources",
        "database": configured_path_label(MOVEMENT_DATABASE),
        "supported_sources": [
            {
                "id": key,
                "label": value,
                "format": source_format_label(key),
                "extensions": list(SOURCE_EXTENSIONS[key]),
            }
            for key, value in SOURCE_LABELS.items()
        ],
        "max_upload_mb": SETTINGS.import_max_bytes // (1024 * 1024),
    }


@app.get("/api/imports/status")
def api_import_status():
    try:
        return jsonify(import_status_payload(request.args.get("portfolio_id", PRIMARY_PORTFOLIO_ID)))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.delete("/api/imports/<int:import_id>")
def api_delete_import(import_id: int):
    try:
        return jsonify(delete_statement_import(import_id, request.args.get("portfolio_id", PRIMARY_PORTFOLIO_ID)))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.get("/api/imports/template")
def api_personal_trade_template():
    template_format = (request.args.get("format") or "csv").strip().casefold()
    if template_format == "csv":
        text_output = io.StringIO()
        csv.writer(text_output).writerow(PERSONAL_TRADE_COLUMNS)
        output = io.BytesIO(text_output.getvalue().encode("utf-8-sig"))
        return send_file(output, mimetype="text/csv", as_attachment=True, download_name="personal-trades-template.csv")
    if template_format == "xlsx":
        from openpyxl.styles import Font, PatternFill
        from openpyxl.worksheet.datavalidation import DataValidation

        workbook = Workbook()
        trades_sheet = workbook.active
        trades_sheet.title = "Trades"
        trades_sheet.append(PERSONAL_TRADE_COLUMNS)
        trades_sheet.freeze_panes = "A2"
        trades_sheet.auto_filter.ref = "A1:K1"
        header_fill = PatternFill("solid", fgColor="1E3A5F")
        for cell in trades_sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = header_fill
        widths = (14, 12, 28, 18, 18, 12, 14, 14, 12, 12, 16)
        for index, width in enumerate(widths, start=1):
            trades_sheet.column_dimensions[chr(64 + index)].width = width
        action_validation = DataValidation(type="list", formula1='"BUY,SELL"', allow_blank=False)
        trades_sheet.add_data_validation(action_validation)
        action_validation.add("B2:B10000")

        instructions = workbook.create_sheet("Instructions")
        instructions.append(("Personal trades template", "Enter one transaction per row on the Trades sheet."))
        instructions.append(("Required", "date, action, asset, quantity, price"))
        instructions.append(("Date", "Use YYYY-MM-DD; Excel date cells are also accepted."))
        instructions.append(("Action", "BUY or SELL"))
        instructions.append(("Optional", "isin, broker, currency, fees, tax, total"))
        instructions.append(("Total", "Absolute cash value. If blank, it is derived from price, quantity, fees, and tax."))
        instructions.column_dimensions["A"].width = 20
        instructions.column_dimensions["B"].width = 88
        instructions["A1"].font = Font(bold=True)
        output = io.BytesIO()
        workbook.save(output)
        output.seek(0)
        return send_file(
            output,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            as_attachment=True,
            download_name="personal-trades-template.xlsx",
        )
    return jsonify({"error": "Template format must be csv or xlsx"}), 400


@app.post("/api/imports")
def api_import_statement():
    uploaded = request.files.get("file")
    if uploaded is None or not uploaded.filename:
        return jsonify({"error": "Choose a CSV, XLS, XLSX, or PDF statement"}), 400
    suffix = Path(uploaded.filename).suffix.casefold()
    if suffix not in {".csv", ".xls", ".xlsx", ".pdf"}:
        return jsonify({"error": "Supported statement formats are CSV, XLS, XLSX, and PDF"}), 400
    requested_source = request.form.get("source", "auto")
    portfolio_id = request.form.get("portfolio_id", PRIMARY_PORTFOLIO_ID)
    temp_directory = SETTINGS.cache_dir / "imports"
    temp_directory.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(prefix="upload-", suffix=suffix, dir=temp_directory)
    os.close(descriptor)
    temporary = Path(temp_name)
    try:
        uploaded.save(temporary)
        result = import_statement_path(
            temporary,
            original_name=uploaded.filename,
            requested_source=requested_source,
            portfolio_id=portfolio_id,
        )
        return jsonify(result), 200
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"Import failed: {exc}"}), 500
    finally:
        temporary.unlink(missing_ok=True)


# ─── Watchlist Feature ───
WATCHLIST_FILE = SETTINGS.data_path("watchlist.json")
WATCHLIST_CACHE_FILE = SETTINGS.cache_path("watchlist.json")

KNOWN_ISINS = {
    "IWQU.L": "IE00BP3QZ601",
    "FUSD.L": "IE00BYXV8M31",
    "TDIV.AS": "NL0011683594",
    "TDIV.L": "NL0011683594",
}

def get_watchlist_tickers() -> list[str]:
    if not WATCHLIST_FILE.exists():
        default_list = ["IWQU.L", "FUSD.L"]
        WATCHLIST_FILE.parent.mkdir(parents=True, exist_ok=True)
        try:
            save_json(WATCHLIST_FILE, default_list)
        except Exception:
            pass
        return default_list
    try:
        with open(WATCHLIST_FILE, "r") as f:
            data = json.load(f)
            if isinstance(data, list):
                return data
    except Exception:
        pass
    return ["IWQU.L", "FUSD.L"]

def fetch_ticker_quote(symbol: str) -> dict[str, Any]:
    try:
        ticker = yf.Ticker(symbol)
        hist = ticker.history(period="2d")
        if hist.empty:
            return {"ticker": symbol, "error": "No historical data found"}
        
        closes = hist["Close"].dropna().tolist()
        if not closes:
            return {"ticker": symbol, "error": "No Close prices available"}
            
        current_price = closes[-1]
        prev_close = closes[-2] if len(closes) > 1 else current_price
        change = current_price - prev_close
        change_pct = (change / prev_close * 100) if prev_close > 0 else 0.0
        
        try:
            info = ticker.fast_info
            currency = normalize_currency_code(fast_info_value(info, "currency") or infer_currency(symbol))
        except Exception:
            currency = infer_currency(symbol)
            
        long_name = symbol
        try:
            long_name = ticker.info.get("longName") or ticker.info.get("shortName") or symbol
        except Exception:
            pass
            
        isin = KNOWN_ISINS.get(symbol.upper())
        just_etf_url = f"https://www.justetf.com/en/etf-profile.html?isin={isin}" if isin else f"https://www.justetf.com/en/find-etf.html?query={symbol.split('.')[0]}"
        
        return {
            "ticker": symbol,
            "name": long_name,
            "price": round(float(current_price), 3),
            "prev_close": round(float(prev_close), 3),
            "change": round(float(change), 3),
            "change_pct": round(float(change_pct), 2),
            "currency": currency,
            "yfinance_url": f"https://finance.yahoo.com/quote/{symbol}",
            "justetf_url": just_etf_url,
        }
    except Exception as e:
        return {"ticker": symbol, "error": str(e)}

def fetch_watchlist_data(refresh: bool = False) -> list[dict[str, Any]]:
    tickers = get_watchlist_tickers()
    now = int(time.time())
    cache = {}
    if WATCHLIST_CACHE_FILE.exists() and not refresh:
        try:
            with open(WATCHLIST_CACHE_FILE, "r") as f:
                cache = json.load(f)
        except Exception:
            pass

    results = []
    cache_dirty = False
    for ticker in tickers:
        cached_item = cache.get(ticker)
        if cached_item and now - cached_item.get("fetched_at", 0) < 900:
            results.append(cached_item["data"])
        else:
            data = fetch_ticker_quote(ticker)
            results.append(data)
            cache[ticker] = {"fetched_at": now, "data": data}
            cache_dirty = True

    if cache_dirty:
        try:
            save_json(WATCHLIST_CACHE_FILE, cache)
        except Exception:
            pass
    return results

@app.get("/api/watchlist")
def api_get_watchlist():
    refresh = request.args.get("refresh", "false").lower() == "true"
    try:
        data = fetch_watchlist_data(refresh=refresh)
        return jsonify({"watchlist": data})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.post("/api/watchlist")
def api_modify_watchlist():
    payload = request.get_json() or {}
    ticker = str(payload.get("ticker", "")).strip().upper()
    action = str(payload.get("action", "")).strip().lower()
    if not ticker:
        return jsonify({"error": "Ticker is required"}), 400
    
    tickers = get_watchlist_tickers()
    if action == "add":
        if ticker not in tickers:
            tickers.append(ticker)
    elif action == "remove":
        if ticker in tickers:
            tickers.remove(ticker)
    else:
        return jsonify({"error": "Invalid action, must be 'add' or 'remove'"}), 400
        
    try:
        save_json(WATCHLIST_FILE, tickers)
        if WATCHLIST_CACHE_FILE.exists():
            try:
                with open(WATCHLIST_CACHE_FILE, "r") as f:
                    cache = json.load(f)
                if ticker in cache:
                    del cache[ticker]
                save_json(WATCHLIST_CACHE_FILE, cache)
            except Exception:
                pass
        return jsonify({"status": "success", "tickers": tickers, "watchlist": fetch_watchlist_data(refresh=True)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/portfolio/refresh-prices", methods=["GET", "POST"])
def api_portfolio_refresh_prices():
    try:
        options = {
            "person": configured_portfolio_id(request.args.get("person", PRIMARY_PORTFOLIO_ID)),
            "berkshire_mode": normalize_berkshire_mode(request.args.get("berkshire", "stock")),
            "proxy_mode": normalize_proxy_mode(request.args.get("proxy", DEFAULT_PROXY_MODE)),
            "broker": request.args.get("broker", "all").strip().lower(),
            "live_only": "on" if request.args.get("live_only") == "on" else "off",
        }
        path = dashboard_cache_path(
            options["person"],
            options["berkshire_mode"],
            options["proxy_mode"],
            options["broker"],
            options["live_only"],
        )
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400

    if request.method == "POST":
        response = queue_dashboard_refresh(path, options)
    else:
        with _PRICE_REFRESH_JOBS_LOCK:
            response = dict(_PRICE_REFRESH_JOBS.get(path) or {"status": "idle"})
    response.pop("finished_monotonic", None)
    return jsonify(response), 202 if request.method == "POST" else 200


@app.get("/api/portfolio")
def api_portfolio():
    refresh = request.args.get("refresh") == "1"
    person = request.args.get("person", PRIMARY_PORTFOLIO_ID)
    berkshire_mode = request.args.get("berkshire", "stock")
    proxy_mode = request.args.get("proxy", DEFAULT_PROXY_MODE)
    broker = request.args.get("broker", "all")
    live_only = request.args.get("live_only", "off")
    try:
        options = dict(person=configured_portfolio_id(person), berkshire_mode=normalize_berkshire_mode(berkshire_mode),
                       proxy_mode=normalize_proxy_mode(proxy_mode), broker=(broker or "all").strip().lower(),
                       live_only="on" if live_only == "on" else "off")
        path = dashboard_cache_path(*options.values())
        if read_dashboard_cache(path, dashboard_source_signature(), allow_expired=True) is None:
            job = queue_dashboard_refresh(path, options, force=refresh)
            if job["status"] == "error":
                return jsonify({"error": job.get("error"), "status": "error"}), 503
            return jsonify({"status": "building", "retry_after": 3, "message": "Preparing the first saved portfolio snapshot."}), 202
        payload = dashboard_payload(
            refresh=refresh,
            person=person,
            berkshire_mode=berkshire_mode,
            proxy_mode=proxy_mode,
            broker=broker,
            live_only=live_only,
        )
        path = dashboard_cache_path(
            configured_portfolio_id(person),
            normalize_berkshire_mode(berkshire_mode),
            normalize_proxy_mode(proxy_mode),
            (broker or "all").strip().lower(),
            "on" if live_only == "on" else "off",
        )
        signature = dashboard_source_signature()
        memory = _DASHBOARD_MEMORY_CACHE.get(path)
        fresh = memory is not None and memory[1] is payload and memory[0] == signature and dashboard_snapshot_is_fresh(payload)
        with _PRICE_REFRESH_JOBS_LOCK:
            job = _PRICE_REFRESH_JOBS.get(path, {})
            snapshot = {"status": "fresh" if fresh else "refreshing" if job.get("status") == "running" else "stale",
                        "generated_at": payload.get("generated_at"), "error": job.get("error")}
        payload = {**_SLIM_RESPONSES.get(str(path), payload), "snapshot": snapshot}
        payload = cash_coverage_disclosure(payload, configured_portfolio_id(person))
        encoded = app.json.dumps(payload, separators=(",", ":")).encode("utf-8")
        response = app.response_class(mimetype="application/json")
        if "gzip" in request.accept_encodings and request.accept_encodings["gzip"] > 0 and len(encoded) > 4096:
            key = (path, hashlib.sha256(encoded).digest())
            if key not in _DASHBOARD_GZIP_CACHE:
                if len(_DASHBOARD_GZIP_CACHE) >= 16:
                    _DASHBOARD_GZIP_CACHE.clear()
                _DASHBOARD_GZIP_CACHE[key] = gzip.compress(encoded, compresslevel=1)
            response.set_data(_DASHBOARD_GZIP_CACHE[key])
            response.headers["Content-Encoding"] = "gzip"
        else:
            response.set_data(encoded)
        response.headers["Vary"] = "Accept-Encoding"
        response.headers["Cache-Control"] = "no-store"
        return response
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.get("/api/portfolio/distribution-details")
def api_portfolio_distribution_details():
    """Fund and sector holdings for the saved snapshot the page is showing."""

    try:
        options = dict(
            person=configured_portfolio_id(request.args.get("person", PRIMARY_PORTFOLIO_ID)),
            berkshire_mode=normalize_berkshire_mode(request.args.get("berkshire", "stock")),
            proxy_mode=normalize_proxy_mode(request.args.get("proxy", DEFAULT_PROXY_MODE)),
            broker=(request.args.get("broker", "all") or "all").strip().lower(),
            live_only="on" if request.args.get("live_only", "off") == "on" else "off",
        )
        payload = read_dashboard_cache(dashboard_cache_path(*options.values()), dashboard_source_signature(), allow_expired=True)
        if payload is None:
            return jsonify({"error": "No saved snapshot for this selection yet."}), 404
        return jsonify(distribution_details(payload))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.get("/api/news")
def api_news():
    refresh = request.args.get("refresh") == "1"
    person = request.args.get("person", PRIMARY_PORTFOLIO_ID)
    berkshire_mode = request.args.get("berkshire", "stock")
    proxy_mode = request.args.get("proxy", DEFAULT_PROXY_MODE)
    broker = request.args.get("broker", "all")
    live_only = request.args.get("live_only", "off")
    raw_symbols = request.args.get("symbols", "")
    symbols = [item for item in raw_symbols.split(",") if item] if raw_symbols else None
    try:
        return jsonify(
            portfolio_news_payload(
                person=person,
                berkshire_mode=berkshire_mode,
                proxy_mode=proxy_mode,
                broker=broker,
                refresh=refresh,
                live_only=live_only,
                symbols=symbols,
            )
        )
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


RANKING_RECONSTRUCTED_NOTE = (
    "Reconstructed history: today's holdings are booked as one purchase on the start date, "
    "so past sales and cash flows are missing and the return carries hindsight."
)


def payload_history_reconstructed(payload: dict[str, Any]) -> bool:
    """Whether a dashboard snapshot rebuilt its history from a holdings snapshot."""
    if "history_reconstructed" in payload:
        return bool(payload["history_reconstructed"])
    # Snapshots saved before the flag existed: family snapshot payloads say so here.
    return str(payload.get("trade_source") or "").endswith("CSV snapshot")


def ranking_anchor_index(series: list[dict[str, Any]], target_date: str) -> int:
    """Index of the last point on or before ``target_date``.

    A window is measured from the value at its start, so YTD starts from the
    31 December close. History that begins later starts from its first point.
    """
    anchor = 0
    for index, point in enumerate(series):
        if str(point.get("date") or "") > target_date:
            break
        anchor = index
    return anchor


def ranking_return_pct(series: list[dict[str, Any]], anchor: int, total: bool) -> float | None:
    """Time-weighted return from ``series[anchor]`` to the last point, as each dashboard shows it.

    Chaining from the anchor equals (1 + TWR to the end) / (1 + TWR to the anchor) - 1,
    so money paid in or taken out is never counted as a gain or a loss.
    """
    keys = ("total_market_value", "total_net_contributions", "total_profit") if total else (
        "market_value", "net_contributions", "profit"
    )
    value = time_weighted_return_pct(series[anchor:], *keys)
    return round(value, 2) if value is not None and math.isfinite(value) else None


def portfolio_ranking_returns(series: list[dict[str, Any]], common_start: str | None, ytd_anchor: str) -> dict[str, dict[str, float | None]]:
    """Price and total time-weighted returns since each start, the common start and YTD."""
    anchors = {
        "start": 0,
        "common": ranking_anchor_index(series, common_start) if common_start else 0,
        "ytd": ranking_anchor_index(series, ytd_anchor),
    }
    return {
        mode: {window: ranking_return_pct(series, anchor, mode == "total") for window, anchor in anchors.items()}
        for mode in ("price", "total")
    }


@app.get("/api/rankings")
def api_rankings():
    refresh = request.args.get("refresh") == "1"
    berkshire_mode = request.args.get("berkshire", "stock")
    proxy_mode = request.args.get("proxy", DEFAULT_PROXY_MODE)
    broker = request.args.get("broker", "all")
    live_only = request.args.get("live_only", "off")
    try:
        # Profiles with a holdings snapshot: one with only bank data has nothing to rank.
        users = [PRIMARY_PORTFOLIO_ID] + list(FAMILY_PORTFOLIOS.keys())
        user_series = {}
        reconstructed = {}
        availability = {}
        for user in users:
            try:
                options = dict(person=user, berkshire_mode=normalize_berkshire_mode(berkshire_mode),
                               proxy_mode=normalize_proxy_mode(proxy_mode), broker=(broker or "all").strip().lower(),
                               live_only="on" if live_only == "on" else "off")
                path = dashboard_cache_path(*options.values())
                signature = dashboard_source_signature()
                payload = read_dashboard_cache(path, signature)
                stale = payload is None
                if payload is None:
                    payload = read_dashboard_cache(path, signature, allow_expired=True)
                if payload is None and not get_movement_store().summary(user)["movements"] and not legacy_statement_candidates(user):
                    availability[user] = "No imported investment data"
                elif stale or refresh:
                    job = queue_dashboard_refresh(path, options, force=refresh)
                    availability[user] = "Refresh failed: " + job.get("error", "Unknown error") if job["status"] == "error" else "Updating saved data"
                user_series[user] = (payload or {}).get("valuation_series", [])
                reconstructed[user] = payload_history_reconstructed(payload or {})
            except Exception as exc:
                user_series[user] = []
                reconstructed[user] = False
                availability[user] = str(exc)

        start_dates = [series[0]["date"] for series in user_series.values() if series]
        common_start_date = max(start_dates) if start_dates else None
        ytd_anchor_date = f"{datetime.now().year - 1}-12-31"

        rankings = []
        for user in users:
            series = user_series[user]
            name = FAMILY_PORTFOLIOS.get(user, {}).get("name", user.capitalize())
            if not series:
                rankings.append({
                    "person": user,
                    "name": name,
                    "start_date": None,
                    "status": "unavailable",
                    "message": availability.get(user, "Waiting for first portfolio snapshot"),
                    "reconstructed": False,
                    "returns": {
                        "price": {"start": None, "common": None, "ytd": None},
                        "total": {"start": None, "common": None, "ytd": None}
                    }
                })
                continue

            rankings.append({
                "person": user,
                "name": name,
                "start_date": series[0]["date"],
                "status": "refreshing" if user in availability else "available",
                "message": availability.get(user, ""),
                "reconstructed": reconstructed[user],
                "reconstructed_note": RANKING_RECONSTRUCTED_NOTE if reconstructed[user] else "",
                "returns": portfolio_ranking_returns(series, common_start_date, ytd_anchor_date),
            })

        return jsonify({
            "method": "time_weighted",
            "common_start_date": common_start_date,
            "ytd_start_date": ytd_anchor_date,
            "refreshing": any(message == "Updating saved data" for message in availability.values()),
            "rankings": rankings
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.get("/api/export")
def api_export():
    fmt = (request.args.get("format") or "xlsx").strip().lower()
    if fmt not in {"xlsx", "pdf"}:
        return jsonify({"error": "Unsupported export format. Use xlsx or pdf."}), 400
    report_kind = (request.args.get("report") or "full").strip().lower()
    if report_kind not in REPORT_KINDS:
        return jsonify({"error": "Unsupported report. Use full, share or tax."}), 400
    language = (request.args.get("lang") or "en").strip().lower()
    if language not in pdf_report.LANGUAGES:
        language = "en"
    person = request.args.get("person", PRIMARY_PORTFOLIO_ID)
    berkshire_mode = normalize_berkshire_mode(request.args.get("berkshire", "stock"))
    proxy_mode = normalize_proxy_mode(request.args.get("proxy", DEFAULT_PROXY_MODE))
    broker = request.args.get("broker", "all")
    live_only = request.args.get("live_only", "off")
    period = (request.args.get("period") or "all").lower()
    custom_start = DEFAULT_CUSTOM_PERIOD_START
    if period == "custom" and request.args.get("period_start"):
        try:
            custom_start = date.fromisoformat(request.args["period_start"])
        except ValueError:
            return jsonify({"error": "Custom period start must use YYYY-MM-DD."}), 400
    try:
        payload = dashboard_payload(
            refresh=False,
            person=person,
            berkshire_mode=berkshire_mode,
            proxy_mode=proxy_mode,
            broker=broker,
            live_only=live_only,
        )
        payload = {**payload, "expenses": personal_expenses_payload(configured_portfolio_id(person))}
        payload = cash_coverage_disclosure(payload, configured_portfolio_id(person))
        filename = export_filename(person, period if fmt == "xlsx" or report_kind == "full" else f"{period}-{report_kind}", fmt)
        if fmt == "xlsx":
            context_rows = dashboard_export_context(
                payload,
                person,
                berkshire_mode,
                proxy_mode,
                broker,
                live_only,
                period,
                custom_start,
            )
            output = build_xlsx_export(build_export_tables(payload, context_rows, period, custom_start))
            return send_file(output, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", as_attachment=True, download_name=filename)
        output = pdf_report.render(
            build_portfolio_report(payload, report_kind, period, custom_start, {
                "broker": broker,
                "live_only": live_only == "on",
                "berkshire_lookthrough": berkshire_mode == "lookthrough",
                "proxy": proxy_mode == "on",
            }),
            language,
        )
        return send_file(output, mimetype="application/pdf", as_attachment=True, download_name=filename)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.get("/api/update")
def api_update_status():
    try:
        release = update_release_status()
    except (OSError, ValueError, KeyError) as exc:
        return jsonify({"error": f"Could not check GitHub for updates: {exc}", "job": update_job_status()}), 503
    note = ""
    can_install = host_updater_configured()
    if not can_install:
        can_install, note = desktop_update_availability()
    return jsonify({**release, "can_install": can_install, "install_note": note, "job": update_job_status()})


@app.post("/api/update")
def api_request_update():
    host = host_updater_configured()
    desktop, note = (False, "") if host else desktop_update_availability()
    if not host and not desktop:
        return jsonify({"error": f"Automatic updates are not configured on this installation. {note}".strip()}), 403
    token = request.headers.get("X-Update-Token", "")
    if not secrets.compare_digest(token, _UPDATE_TOKEN):
        return jsonify({"error": "Update authorization failed. Reload the page and try again."}), 403
    origin = request.headers.get("Origin")
    if origin and urllib.parse.urlsplit(origin).netloc != request.host:
        return jsonify({"error": "Update requests must come from this dashboard."}), 403
    try:
        release = update_release_status()
    except (OSError, ValueError, KeyError) as exc:
        return jsonify({"error": f"Could not verify the GitHub release: {exc}"}), 503
    if not release["available"]:
        return jsonify({"error": "This dashboard is already up to date."}), 409
    job = update_job_status()
    if host and (job.get("state") in {"queued", "running"} or (UPDATE_STATE_DIR / "request.json").exists()):
        return jsonify({"error": "An update is already in progress."}), 409
    if not host:
        if job.get("state") in {"queued", "running"} and not self_update.status_is_stale(job):
            return jsonify({"error": "An update is already in progress."}), 409
        return start_desktop_update(release["latest_version"])
    try:
        UPDATE_STATE_DIR.mkdir(parents=True, exist_ok=True)
        write_update_job_status({"state": "queued", "version": release["latest_version"]})
        temporary = UPDATE_STATE_DIR / "request.tmp"
        temporary.write_text(json.dumps({"requested_at": datetime.now(timezone.utc).isoformat()}), encoding="utf-8")
        os.replace(temporary, UPDATE_STATE_DIR / "request.json")
    except OSError as exc:
        return jsonify({"error": f"Could not queue the update: {exc}"}), 500
    return jsonify({"state": "queued", "latest_version": release["latest_version"]}), 202


def start_desktop_update(version: str):
    """Fast-forward this clone, hand over to the helper and exit; it restarts the dashboard."""

    try:
        moved = self_update.prepare(SETTINGS.project_dir)
    except self_update.UpdateError as exc:
        return jsonify({"error": str(exc)}), 409
    except (OSError, subprocess.SubprocessError) as exc:
        return jsonify({"error": f"Could not update from GitHub: {exc}"}), 500
    started_at = datetime.now(timezone.utc).isoformat()
    plan = {
        **moved,
        "version": version,
        "started_at": started_at,
        "pid": os.getpid(),
        "project_dir": str(SETTINGS.project_dir),
        "state_dir": str(UPDATE_STATE_DIR),
        "uv": self_update.find_uv(SETTINGS.project_dir),
        "log": str(SETTINGS.cache_path("self-update.log")),
        # The same command that started this server, on this environment's interpreter.
        "restart": [sys.executable, *getattr(sys, "orig_argv", sys.argv)[1:]],
    }
    try:
        write_update_job_status({"state": "running", "version": version, "started_at": started_at,
                                 "message": "Installing the update. The dashboard restarts in a moment."})
        self_update.start_helper(plan, Path(plan["log"]))
    except (OSError, subprocess.SubprocessError) as exc:
        # Without a helper nothing would install the environment or restart: undo the merge.
        self_update.run(["git", "reset", "--keep", moved["from"]], cwd=SETTINGS.project_dir)
        write_update_job_status({"state": "error", "error": f"Could not start the installer: {exc}", "started_at": started_at})
        return jsonify({"error": f"Could not start the installer: {exc}"}), 500
    exit_for_update()
    return jsonify({"state": "running", "latest_version": version}), 202


@app.get("/")
def index():
    profiles = [(PRIMARY_PORTFOLIO_ID, PRIMARY_PORTFOLIO_NAME)] + [
        (portfolio_id, profile.display_name)
        for portfolio_id, profile in SETTINGS.portfolios.items()
        if portfolio_id.lower() != PRIMARY_PORTFOLIO_ID
    ]
    icon = '<svg viewBox="0 0 24 24"><path d="M20 21a8 8 0 0 0-16 0"/><circle cx="12" cy="7" r="4"/></svg>'
    buttons = []
    for index, (portfolio_id, display_name) in enumerate(profiles):
        active = ' class="active"' if index == 0 else ""
        safe_id = html.escape(portfolio_id, quote=True)
        safe_name = html.escape(display_name, quote=True)
        buttons.append(
            f'<button type="button" data-person="{safe_id}" data-label="{safe_name}"{active}>'
            f'<span class="user-avatar" aria-hidden="true">{icon}</span>'
            f'<span class="selector-label">{safe_name}</span></button>'
        )
    app_config = json.dumps(
        {
            "primaryPortfolioId": PRIMARY_PORTFOLIO_ID,
            "defaultCustomPeriodStart": (
                DEFAULT_CUSTOM_PERIOD_START.isoformat()
                if DEFAULT_CUSTOM_PERIOD_START is not None
                else None
            ),
            "appVersion": DISPLAY_VERSION,
            "updateToken": _UPDATE_TOKEN,
            "defaultProxyMode": DEFAULT_PROXY_MODE,
            "hasMultiplePortfolios": len(profiles) > 1,
            "annualRiskFreeRate": SETTINGS.annual_risk_free_rate,
            "portfolioFeatures": {
                PRIMARY_PORTFOLIO_ID: [],
                **{
                    portfolio_id: sorted(profile.features)
                    for portfolio_id, profile in SETTINGS.portfolios.items()
                },
            },
        }
    ).replace("<", "\\u003c")
    return render_template(
        "index.html",
        portfolio_buttons="".join(buttons),
        show_rankings=len(profiles) > 1,
        app_version=DISPLAY_VERSION,
        app_config=app_config,
    )


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8050)
