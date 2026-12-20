# Portfolio Dashboard

A local-first dashboard for turning broker, bank, wallet, and portfolio exports into
one private view of holdings, performance, income, spending, and investment costs.

Your statements and normalized SQLite ledger stay on your computer. The repository
contains application code, synthetic tests, and public reference data—not your
financial records.

> [!IMPORTANT]
> Portfolio Dashboard is an independent personal-analysis tool, not financial, tax,
> or investment advice. Verify imported figures against the original statements
> before making decisions.

## What it does

- Imports supported CSV, XLS, XLSX, and PDF statements from the browser or CLI.
- Normalizes trades, dividends, taxes, fees, interest, expenses, and cash movements
  into a deduplicated SQLite ledger.
- Calculates holdings, realized and unrealized P/L, historical valuation, total
  return, volatility, drawdown, and benchmark comparisons.
- Shows dividends, cash interest, expenses, contributions, tax and fee drag, and
  look-through portfolio exposure.
- Supports multiple locally configured portfolios; rankings appear only when more
  than one profile exists.
- Exports every table to XLSX, and three PDF reports in English or Italian: the full report
  (returns, risk, holdings, sales, exposure, income, costs, and a summary of income and expenses),
  a report to share without anything about personal spending, and a tax summary per calendar
  year (realised gains and losses, dividends, interest, costs, and holdings at the start and end
  of the year).
- Uses cache-first market data so routine loads do not wait for network refreshes.

The current reporting currency is EUR. Instruments and transactions denominated in
currencies such as USD and CHF are converted when the relevant importer and FX price
history provide enough information. Selectable USD/CHF base reporting is not yet
supported: API fields and exports ending in `_eur` are always EUR values.

## Quick start

Requirements:

- Python 3.11 or newer
- [`uv`](https://docs.astral.sh/uv/) (the guided launcher can install it with `pip`)
- `pdftotext` only for Interactive Brokers PDF confirmations

Clone the repository and run the guided launcher:

```bash
git clone https://github.com/LeoPalanca/portfolio-dashboard.git
cd portfolio-dashboard
python run.py
```

The launcher installs the locked environment, creates private directories, offers
to import statements, starts the server on `http://127.0.0.1:8050`, and opens a
browser. On a fresh install, the default private root is `~/PortfolioDashboard`.

Useful variants:

```bash
python run.py --setup
python run.py --import /path/to/statement.csv --setup
python run.py --import /path/to/statement.xlsx --portfolio household_a --setup
python run.py --port 8051 --no-browser
```

The manual workflow is also available:

```bash
uv sync
cp config.example.toml config.toml
# Edit config.toml so all private paths point outside this repository.
uv run python app.py
```

For local background operation:

```bash
./dashboard.sh start
./dashboard.sh status
./dashboard.sh logs
./dashboard.sh stop
```

### Optional GitHub update control

The top bar checks GitHub main for a newer semantic version and displays the
new release notes. The check does not modify local files.

On a desktop installation, a Git clone of this repository started with
`run.py` or the Windows launcher, the **Install update** button installs the
release itself:

1. It refuses, changing nothing, if the clone is on another branch, has edited
   tracked files or has commits GitHub does not.
2. It fast-forwards the clone to GitHub `main`.
3. It exits. A helper started outside the server runs `uv sync --frozen` and
   starts the dashboard again with the same command.
4. If the sync fails, the clone goes back to the previous commit and that
   environment is restored before the restart.

Private data, `config.toml` and caches are untracked and never touched. The
helper logs to `self-update.log` in the cache directory, and the restarted
dashboard's output goes to `self-update-dashboard.log`. Set
`PORTFOLIO_SELF_UPDATE=off` to keep the button disabled.

An installation with the restricted host-side updater (`auto_update_enabled = true`)
uses that updater instead. Do not expose either on an unauthenticated web
deployment; the app is intended to remain loopback-only.

For the Pi systemd deployment, the updater uses a separate Git checkout at
`/opt/portfolio-dashboard-source`. Commit any Pi-only code customizations on
that checkout's local branch before enabling updates, and write its deployed
commit hash to `/var/lib/portfolio-dashboard/update/deployed-head`. Install
the two units in `deploy/systemd/`, enable `portfolio-dashboard-update.path`,
and set `PORTFOLIO_AUTO_UPDATE_ENABLED=true` for the dashboard service. The
updater merges GitHub main, refuses conflicts or drift in installed code,
copies only changed tracked files (never private `data/` or `config.toml`),
and restarts the service with rollback on a failed startup.

## Supported inputs

Platform exports are not interchangeable. Select the matching source and use the
platform's native export; renaming or converting a file does not make its workbook
layout compatible.

| Source | Supported input | Notes |
| --- | --- | --- |
| Trade Republic | CSV | Account/activity export |
| Fineco | XLSX | Securities workbook or current-account `Movimenti` export; investment settlements, dividends, income, and transfers are excluded from expenses |
| Interactive Brokers | PDF | Trade-confirmation report; requires `pdftotext` |
| eToro | XLSX | Account-statement workbook; opened positions are purchases and long positions in `Posizioni chiuse` are sales (short positions are skipped and reported) |
| Revolut | CSV | Account statement or Italian consolidated statement, including native-currency transactions and net savings interest |
| Intesa | XLSX or PDF | Account-operations workbook, or the quarterly current-account statement (`pdftotext`; statements whose amounts carry no text are refused) |
| BBVA | XLS | Account workbook |
| Personal trades | CSV or XLSX | Header-based template available during onboarding |
| Snapshot portfolio | CSV | Declared in a local portfolio profile |

The import dialog detects a source when possible, validates the extension and
expected headers or sheets, retains an audit copy under `source_dir`, and writes
normalized movements to `data_dir/movements.sqlite3`. The same pipeline is available
through `python run.py --import ...` and `scripts/import_statements.py`.

Amounts may use European or English notation (`1.234,56`, `1,234.56`), currency
codes or symbols, grouping spaces, parentheses or a Unicode minus for negatives. An
import is refused, and nothing is stored or archived, when a value cannot be read as
a number or a foreign-currency row has no EUR exchange rate (retry once market data
is reachable). Rows skipped for other reasons, such as an unreadable date or an
unrecognised Interactive Brokers line, are listed as warnings in the import result.

A movement found in several overlapping exports is stored once. When a newer parser
reads archived files differently, they are read again at startup and each file's
movements are replaced in place: corrected rows keep their categories and nothing is
appended twice. The import dialog lists every imported file; deleting one removes its
movements, re-reads the other files of that platform so rows they also contain stay,
and keeps the file from being imported again at startup (uploading it again brings it
back). Revolut cash rows that appear in both the regular and the consolidated
statement are stored once, and so are Intesa movements found in both a quarterly PDF
and the XLSX export. A Trade Republic export named after another portfolio's holder
is only imported into that portfolio. Startup also re-reads any import an older parser
produced from the file its record points to, wherever it is archived.

Statement balances (Intesa PDF opening and closing balances, Revolut's running
balance) and the current balances entered under Income & expenses are reconciliation
checkpoints, never cash flows. Between two checkpoints of an account, a change its
recorded movements do not explain (beyond €1) is shown as Calculated expenses or
Calculated income, so the account ends at its real balance; accounts without two
balances are listed as not reconciled and get nothing calculated. A gap is only
calculated where imported files cover every day between the two balances (a PDF
statement its own period, an export the period it states or else its first to last
movement); otherwise the period shows its missing statements instead. Balances can
be dated, or imported in bulk from a CSV (`account,date,balance[,currency]`); cash
spending can be imported from a CSV (`date,amount,description,category[,subcategory]`)
into the manual cash ledger, which is reconciled like any other account. Re-importing
either file adds nothing twice, and unknown accounts or categories are reported.
Once the cash ledger is in use (it has entries, an opening balance or a balance),
a bank's cash withdrawal puts money into it. Cash paid in at a bank (Intesa's
"Versamento Contanti") stays income, because the cash ledger records spending, not
the cash that came in, unless the ledger's balances bracket the deposit: at least two
Cash balances, the first before the deposit day and the last on or after it (the
opening balance counts only together with a later balance). Then the deposit is a
transfer from Cash and takes money out of it, and cash that came in without an entry
shows up as Calculated income of Cash instead. A deposit counted as income, or one
you set to income yourself, never leaves Cash, so the same money is not counted
twice. A cash transfer you entered yourself for the same money is not counted twice
either.

### Personal trade template

CSV and XLSX templates use this schema:

```text
date,action,asset,isin,broker,currency,quantity,price,fees,tax,total
```

`date`, `action`, `asset`, `quantity`, and `price` are required. Dates use
`YYYY-MM-DD`; actions are `BUY` or `SELL`; quantity and price must be positive. ISIN,
broker, currency, fees, tax, and total are optional. `total` is the absolute cash
value and is calculated when omitted. The former positional 17-column personal CSV
remains supported for existing installations.

## Data model and filesystem boundaries

`config.example.toml` documents the available settings. The main private locations
are:

- `source_dir`: retained broker and cash-account exports.
- `data_dir`: `movements.sqlite3`, mappings, wallet data, classification rules,
  watchlist, and portfolio-specific data.
- `cache_dir`: disposable prices, history, news, watchlist, and CPI caches.

SQLite is the canonical runtime source for imported movements. Statements are not
reparsed on every dashboard refresh. Older installations are imported into SQLite
once; version-1 ledgers are migrated in place and assigned to the configured primary
portfolio. Imports and deduplication are scoped by portfolio.

Automatic scanning of `~/Downloads` is disabled on fresh installations. Existing
users can opt in with `scan_downloads = true`.

These optional private files are read from `data_dir`:

```text
asset_mappings.csv
asset_exposures.csv
crypto_wallets.csv
crypto_wallet_positions.csv
crypto_wallet_transactions.csv
expense_category_rules.csv
watchlist.json
```

The repository ignores local configuration, SQLite files, caches, logs, statement
backups, and real-data contract snapshots. Keep private paths outside the clone as an
additional boundary.

### Portfolio profiles and private editions

Additional portfolios are declared under `[portfolios.<id>]` in ignored
`config.toml`. A profile can define a display name, snapshot pattern, history start,
transaction adjustments, friction events, tax-loss metadata, private action items,
and opt-in features.

The Custom performance window has an editable start date in Dashboard Settings.
Both the chosen window and date persist in the browser. A private installation can
provide its initial date with `default_custom_period_start = "YYYY-MM-DD"`; public
installations have no account-specific default.

#### A household profile for a Revolut joint account

A profile does not need investments. One with only bank data loads with empty
investment sections, is listed in the person selector and has its own Income &
expenses and reconciliation; the family rankings skip it. To keep a Revolut joint
account (*Conto cointestato*) apart from your own accounts, give a profile the
`revolut_joint_account` feature:

```toml
[portfolios.household]
display_name = "Household"
features = ["revolut_joint_account"]
```

Then import the same consolidated Revolut statement (the CSV whose first line is
"Conti correnti Riepiloghi") twice: once with your own profile selected and once
with the household profile selected, in the import dialog or with
`python run.py --import statement.csv --portfolio household`. Each profile keeps
its share of the file: the household profile only the joint account, every other
profile everything else (personal account in each currency, Pro, pockets and vaults,
the savings deposit). A regular per-account statement names no sub-account, so it is
imported whole into the profile you choose.

Each row is tagged with its sub-account, e.g. "Revolut · Vacanze (EUR)", and each
sub-account is reconciled on its own, from its running balance, in its own currency.
Money moved between your own sub-accounts (pockets, vaults, the deposit, Pro, a
currency exchange) is internal on both sides; deposit interest is income. Money you
move from your personal account into the joint account is spending on your side, in
the "Family account" category, and money the joint account pays back to you refunds
that spending; on the household side the same transfers are a top-up (a member's
contribution) and a transfer out. Your side is never paired with another account's
transfer as an own-account transfer. A category rule or a correction can reclassify
it. When regular Revolut statements are imported as well, rows both formats list are
still stored once; a sub-account that lost rows that way gets no balances
from the consolidated file, because its movements then sit under two account labels.

If a private cash-account export begins after the account was funded, record the
missing opening balance as a dated `cash_flow` in that edition's private movement
ledger. Its amount and `contribution_change` must match so market value and return
use the same capital basis. Account names, dates, and amounts must not be hardcoded
or committed to the public edition.

The package version follows semantic versioning, for example `0.14.9`. A private
installation can add a display-only marker without forking package metadata:

```toml
edition_suffix = "L"
```

That installation displays `0.14.9L`; fresh/public installations display `0.14.9`.
Personal paths, adjustments, and feature flags remain in ignored configuration.

## Market data, network access, and caches

Routine dashboard loads reuse the last computed local snapshot, including across
service restarts. A statement import, configuration change, or other source-data
change invalidates the snapshot. `Refresh Prices` rebuilds it in the background while
the saved values stay on screen. Depending on the enabled feature, the application may
contact:

- Yahoo Finance's chart and RSS endpoints for prices, currency metadata, benchmarks,
  and headlines; `yfinance` (loaded only when needed) for ISIN searches and watchlist
  quotes.
- Eurostat for euro-area HICP inflation data.
- Coinbase public market endpoints for supported crypto conversion history.
- Parqet's image host directly from the browser for optional security logos; the
  requested symbol or ISIN is visible to that service.
- Fund issuers and reference sites only when the manual ETF composition updater is
  run.
- Coinbase, BNB Chain, or TON endpoints only when optional wallet tools are run.
  A wallet whose fetch fails (for example a rate limit) keeps its last balance,
  marked `stale` in `crypto_wallet_positions.csv`, until a fetch succeeds.

No analytics or telemetry service is included. External data can be incomplete,
delayed, rate-limited, or revised. Cached market data is stored under `cache_dir` and
can be deleted without losing the movement ledger.

Historical prices use one compact merged JSON file per symbol. Installations with
the former monolithic `history.json` cache migrate it automatically and archive the
original under `cache_dir/legacy`.

## Holdings and exposure data

`asset_mappings.csv` maps imported names or ISINs to price symbols. Optional `Ticker`
and `Borsa` columns provide exchange hints for Yahoo Finance symbol construction.
For the equity-only MSCI comparison, an optional `benchmark_class` column can be
set to `equity` or `other` per asset; otherwise the dashboard infers the class
from exposure data and the asset name. Review the mapping for ambiguous funds.
The comparison uses invested equity values, purchase/sale cash flows and net
dividends; it excludes idle cash and cash interest. It is shown only when every
equity valuation in the selected window has price coverage. The MSCI proxy is
the accumulating SWDA.MI ETF (or EUNL.DE fallback), both quoted in EUR.

`asset_exposures.csv` supplies look-through data for direct shares, ETFs, and funds:

```text
asset_name,isin,holding_name,holding_ticker,weight_pct,sector,geo,asset_class
```

Official compositions take precedence. The checked-in `data/proxy_exposures.csv`
contains curated, modelled, and in some cases synthetic compositions used only to
fill missing or partial products. Proxy mode is **off by default** on fresh installs.
When enabled, proxy results are approximations for visualization—not issuer data and
not suitable for trading, compliance, or tax decisions.

The manual updater can inspect positions and refresh issuer-sourced compositions:

```bash
uv run python etf_fetcher.py list-targets
uv run python etf_fetcher.py update --official-only --dry-run --offline
uv run python etf_fetcher.py update --official-only
```

The updater and the crypto wallet tool (`crypto_wallet_fetcher.py update`) write
`asset_exposures.csv` and the `crypto_wallet_*.csv` files into `data_dir`, where the
dashboard reads them.

## Expense classification

Rules are evaluated by ascending priority; the first enabled match wins:

```text
priority,enabled,source,match_field,match_type,pattern,category,subcategory,merchant,flow_kinds,set_flow_kind
```

`source` can name one importer or `all`. Match types are `contains`, `exact`, and
`regex` (`contains` and `exact` ignore case and repeated spaces). The two last
columns are optional: `flow_kinds` limits a rule to some transaction types
(`income|credit`), and `set_flow_kind` gives what it matches another type, such as
`refund` for money back from a shop or `top_up` for money from a wallet of yours that
is not imported. Money in that a spending rule matches is a refund even without it.
Copy `data/expense_category_rules.example.csv` into the external `data_dir` and
customize it, or manage it from the page: Category rules downloads it, replaces it
with an edited CSV (checked line by line, the previous file kept in
`expense-rule-backups/`) and removes single rules, and To categorise adds a
"merchant contains" rule for spending that has no category yet.

Rules are applied whenever the ledger is read, so a change reaches every imported
transaction at once, without importing statements again.

Income & expenses is split into tabs: Overview, Month & budgets, Transactions, To
review (data check and To categorise), Groups, and Accounts & cash. Month & budgets
compares one calendar month, by category, with the median of the twelve months before
it and with a monthly budget per spending category (kept in the ledger); Recurring
payments lists merchants that charged about the same amount in at least three of the
last six months.

Groups collect the transactions of a trip or a period: the transactions of a date
range, minus the categories left out, plus whatever a text pattern matches on any
date; single transactions can be added or removed by hand. A group shows spending,
money in, the net and spending per day, by category.

A merchant's refund lowers spending; cashback and rewards are credits (money
received, not income). Transfers, investments, credits, withdrawals, fees, and
spending remain separate flows so net outflow is not treated as pure consumption.

Money coming into Revolut is classified by what the statement says about it. A card
or Apple Pay top-up ("Ricarica di …") and a "Deposito" (no payer, filed by Revolut
under top-ups) are top-ups from your own money. A payment from someone ("Pagamento
da …", "Pagamento da parte di …") depends on the payer: a payment processor or
cashback site (PayPal, Satispay, MANGOPAY, OrangeBuddies) is money received; you
(one of your `self_transfer_names`, in any word order) or a bank this dashboard
imports is a top-up; an organisation (a legal form such as S.r.l., GmbH or B.V., or
a word such as università, school, comune) is income; anyone else is a private
person, and their payment is money received. A top-up or payment another imported
account sent is paired with that transfer and becomes an internal top-up. A rule
whose category is Income makes money in income, and one whose category is Money
received makes it a credit, e.g. to count a person's payment for lessons as income.

Fund and securities subscriptions, purchases, sales and redemptions
(Intesa's "Rimborso titoli/quote/fondi") are investment flows: money back from an
investment lowers the net investment outflow. A redemption whose beneficiary is
someone else (not one of your `self_transfer_names`) is money received, a credit.
Next to "Income − expenses", Income & expenses shows "Income + money received −
expenses", which adds those credits.

## Assumptions and limitations

- The server is a local Flask development server with no login, authorization, TLS,
  or multi-user isolation. Never bind it to a public or untrusted interface.
  As a defence for private networks it only answers requests addressed to an IP
  address, `localhost`, or the machine's own name (`name`, `name.local`,
  `name.<tailnet>.ts.net`); list any other host name in `PORTFOLIO_TRUSTED_HOSTS`
  (comma-separated, a leading dot also matches subdomains). Browser writes from other
  sites are refused, and responses carry a Content-Security-Policy.
- Reporting is EUR-first. Eurostat supplies euro-area inflation, and some labels and
  benchmark choices reflect that reporting context.
- When a supported Fineco or BBVA export provides a net amount without explicit tax,
  the importer reconstructs gross and tax using configurable 26% defaults
  (`fineco_withholding_tax_rate` and `bbva_interest_tax_rate`). Adjust them for the
  relevant tax residence, instrument, and account treatment, then verify locally.
- Market prices, FX conversion, news, mappings, and proxy compositions are best-effort
  data and may be stale or unavailable.
- Selected-window returns are linked across valuation dates (month ends, the last 35
  days, the 1Y anniversary, and every day with an external flow together with the day
  before it: trades, cash-account deposits and withdrawals, and crypto wallet
  transactions), with each interval's external flows adjusted Modified-Dietz style. A
  window starts from the valuation point nearest its start date (31 December for YTD);
  its contributions and realized P/L count the trades after that point's day, whose
  close already holds that day's trades. In Total Return mode the contributions
  include the cash accounts. 1M is a calendar month (31 March back to the end of
  February) everywhere. The 1D/1W/1M cards use the same time-weighted method and
  follow the Price/Total Return mode; their "Portfolio … pp" gap compares the whole
  portfolio, cash and crypto included, with MSCI World, while the headline compares
  equities alone.
- Crypto wallet contributions are money in and out: buys at the euros paid, sales at
  the proceeds, transfers at that day's market value; rewards are income. Coins the
  snapshot holds but the transactions do not explain are booked once, at market value
  on the last transaction date, so the snapshot does not show as a daily move.
- Trade Republic reports dividends gross with the withholding in a separate column;
  the ledger keeps them as reported and the dashboard shows the net amount.
- Realized P/L is shown before tax at every broker; tax withheld on a sale (Trade
  Republic, Interactive Brokers) is listed under Taxes & costs instead.
- Fineco debits capital-gain tax from the current account, so Taxes & costs shows an
  estimate: 26% of each sale's gain on Fineco's own average cost (cross-broker average
  for shares transferred in), after earlier losses. Losses offset stock, bond and ETC
  gains until the end of the fourth following year; ETF and fund gains are taxed in
  full. The 12.5% government-bond rate, stamp duty, IVAFE and self-declared taxes are
  not modelled. The after-tax value deducts 26% of each open position's unrealized
  gain from its market value, before selling costs.
- Snapshot portfolios cannot provide transaction-level accuracy for periods before
  the supplied history and adjustments.

See [SECURITY.md](SECURITY.md) for handling and deployment guidance.

## Verification

```bash
uv sync --dev
uv run python -m compileall -q app.py run.py src scripts
uv run pytest -q
uv run ruff check src run.py scripts/import_statements.py
uv run mypy src
uv run python scripts/lint_design_tokens.py --strict
node --check static/app.js
```

Tests use synthetic fixtures. The optional contract snapshot tool writes canonical
real-data responses to the ignored `tests/golden/local/` directory:

```bash
uv run python scripts/snapshot_local_api.py --skip-news
```

Never commit that directory; its payloads contain real portfolio figures.

## Project status

The dashboard is pre-1.0. The importer, SQLite ledger, dashboard, onboarding, and
exports are functional, while the internal application is being modularized from the
legacy Flask module. Backward compatibility may change before 1.0 and migrations will
be documented in release notes.

Contributions are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md). Security guidance
is in [SECURITY.md](SECURITY.md), and release notes are in
[CHANGELOG.md](CHANGELOG.md).

## License

Released under the [MIT License](LICENSE).

## IBKR research monitor

Open **IBKR research** in the header (`/ibkr`). It uses the account already saved
on the dashboard host. No account suffix or session selection is required in the
browser. If no snapshot exists, the page requests one automatically; use
**Refresh snapshot** for subsequent checks.

The bridge loads its private `account_config.json` from its working
directory, or the file named by `IBKR_CONNECTION_CONFIG`. That file contains the
previously selected full account ID and Gateway endpoint. It must already exist;
missing configuration never falls back to the first accessible account. The
saved full ID must match an accessible account exactly. Only a masked suffix is
returned to the dashboard.

For research, keep Gateway logged in with **Read-Only API** enabled and reachable at
`127.0.0.1:4001` (live) or `127.0.0.1:4002` (paper) on the dashboard host.
An SSH reverse tunnel can forward that loopback port from Gateway on another machine.
Run the loopback bridge on the dashboard host using an environment
with `ib_async==2.1.0` (`uv sync --extra ibkr` for a new installation):

```sh
python scripts/ibkr_cash_bridge.py
```

The bridge binds to `127.0.0.1:8766`. It uses the protocol handshake directly to avoid ib_async 2.1.0’s unconditional
position synchronization on the cash endpoint, which makes only account-summary
requests and returns a masked suffix and cash totals. Manual order endpoints are
separate and disabled by default (see version 0.12 below). The
dashboard itself needs no new runtime dependency, so existing code-only app
updates remain compatible. Keep this port on loopback; no public listener is needed.

**Refresh snapshot** runs a background snapshot. The stock scan supports ticker
search, All/Within budget/Declining filters and sorting by decline, price or ticker.
Cash, account equity, snapshot age and watchlist breadth remain visible beside the
formatted agent notebook. Light/dark selection follows the main dashboard theme.
Reports refresh in the browser without requesting new broker snapshots.

The snapshot compares the lower of TotalCashValue and AvailableFunds (clamped at zero) with Yahoo Finance reference
prices and reference FX. It is an indicative affordability check, not a verification
of settled USD cash or an order preview. Each purchase estimate reserves USD 1;
actual fees, FX, spread and sale costs vary. Fractional eligibility is unverified.
The 10% position cap is not applied.

The bundled 100-security universe is a dated market-cap research list sourced from
[Slickcharts](https://www.slickcharts.com/sp500/marketcap), including separate share
classes. It is not the S&P 100 index and is not refreshed automatically. Quotes
more than four days old, missing quotes and missing FX yield unknown affordability.
Snapshots older than 30 minutes are marked stale. Latest reference data may be a
previous session close; session changes are not executable entry signals.

Snapshots are written to private `data_dir/ibkr_monitor.json` with mode 0600. Only
a masked account suffix is retained. Public price requests contain stock/FX symbols
and no account identifier or balance. Dashboard status GETs do not contact IBKR. Refresh
POST requests require a page token and same-origin browser request.

### Optional OpenCode research on the dashboard host

`scripts/ibkr_research.py` collects the reference universe through the local cash
bridge when available, then runs standard OpenCode with Big Pickle primary and
DeepSeek Flash/OpenRouter fallback, a private server and tools denied. Only public
price/history/news/analyst evidence and eligibility freshness metadata enter the model
prompt: account identity, holdings, cash and quantities are excluded. Provider
processing of those public prompts follows the OpenCode provider's own terms.

Copy and customize the example units under `deploy/systemd/user/`. The timer wakes
every 30 minutes, including outside regular US market hours using explicitly dated
closing/reference data. Missing session metadata is labelled unknown and does not
stop public research; this is not an authoritative exchange calendar.
A systemd oneshot unit prevents overlapping scheduled runs. Use
`--review-last-session` for an explicit off-hours research report, never for trading.

Set the bridge's `IBKR_RESEARCH_STATE` to the research script's `--state-dir` (default
`research` relative to the bridge working directory). The dashboard reads its latest
report from the fixed loopback `/analysis` endpoint. Model commentary is unverified,
and old reports are labelled by completion time. Reports and OpenCode session data
remain on the dashboard host. Research has no order approval or execution tools.

The first purchase still requires a review of the reason for the drop, current
broker bid/ask, quantity, limit, actual cost preview and exit rules, followed by
manual confirmation in the separate order desk. Keep Gateway read-only until the
manual execution setup below has been reviewed.

### Evidence for the research agent

The research runner uses the dashboard's existing `/api/news?symbols=...` feed
with an explicit list, so it never falls back to private portfolio holdings. Set
`--dashboard-url http://HOST:8050` if the dashboard uses a private interface instead
of localhost. Public headlines retain source links, publication dates and the
dashboard cache's generated timestamp. Only headline content is fetched; neither
the collector nor the model has verified the full articles.

For the six largest session declines that fit local cash, the collector adds
split/dividend-adjusted daily history, drawdown from 20/60/252-session highs, worst
peak-to-trough drawdown inside each window, 5/20-session returns and relative
20-session performance against SPY when the last bar dates match. The newest daily
bar may be partial during trading. History windows with insufficient observations
remain unknown. The 100-stock table still provides the broader price context.

Yahoo/yfinance supplies analyst consensus, Buy/Hold/Sell counts, low/mean/median/high
price targets, up to five dated rating changes and available valuation ratios.
Retrieval dates are not issue dates: summary rating/target issue dates are unknown
unless supplied separately. Targets are provider consensus, typically long-horizon,
and are not short-term exit prices or guaranteed returns. Partial lookups stay
partial and failed lookups stay unavailable.

The isolated research environment needs the dashboard's existing `yfinance`
dependency as well as its IBKR dependency. Evidence collection is bounded to 240
seconds in a child process. Timeout/failure gives the model no verified candidate
list and a WAIT instruction. Raise the example research service timeout to 720
seconds to cover collection plus model response. The agent receives public evidence
only, delimited as untrusted data with source IDs; tool permissions remain denied.
Reports include structured coverage and source links for manual verification.

Research reports may now conclude `BUY_PROPOSAL` or `WAIT`. A BUY_PROPOSAL is an
unapproved research draft: one candidate, cited thesis, conditional entry, holding
horizon, downside/invalidation and exit logic. Numeric levels must be supported
by supplied evidence; missing levels and risk parameters require manual agreement.
Missing broker quotes or cost previews block execution, without forcing every
research conclusion to WAIT. A WAIT report must identify a decision-critical
blocker, an observable change condition and a next review point. The agent weighs
panic-driven overshoot against fundamental repricing and does not have to agree
with a desire to buy. No execution endpoint or autonomous trading is added.

### Continuous research, volatility and model fallback

The 30-minute timer runs research at night and on closed-market days too. Yahoo’s
regular-session interval labels the run as regular, closed or unknown; it no longer
skips outside hours. This does not authorize orders. News is refreshed through the
existing dashboard endpoint each cycle.

Volatility covers all 100 dated-universe stocks, including those outside the cash
budget. It is the sample standard deviation of adjusted daily log returns, multiplied
by sqrt(252) and 100, over 20/60/252 completed sessions. A known unfinished session
is excluded. Last-close sigma compares the last completed return with its prior
20 returns, excluding the return being assessed. Zero variance and insufficient
history stay unknown where a ratio cannot be calculated. These are historical
variability measures, not implied volatility, normal-distribution probabilities or
rebound forecasts. The notebook receives the complete scan and six deeper news/analyst
checks; the table adds annualized 20-session volatility and last-close sigma.

A private account-scoped cash cache supports research if the Mac/Gateway disconnects.
Cached cash is labelled cached and never verifies current buying capacity. Without
a cache, public market research still runs and affordability is unknown. Broker
refresh on the dashboard itself continues to require a fresh broker response.

Standard OpenCode uses Big Pickle first and falls back to
`openrouter/deepseek/deepseek-v4.1-flash-1017`, using the existing OpenRouter
authentication. The fallback consumes OpenRouter credits. Provider quota retry times
are persisted privately so exhausted Big Pickle calls are not repeated every cycle;
the primary is retried after expiry. Reports identify the actual model and fallback
status. Tool permissions remain denied for both models. If neither model responds,
the report explicitly contains calculated statistics only; no new AI conclusion is
claimed. The last successful AI report is retained separately in `last_ai_report.json`.
Use a 720-second systemd timeout for collection plus model attempts.

Proposed exit preferences can be stored privately in the research state directory's
`strategy.json`, with `take_profit_pct`, `take_profit_basis` set to
`entry_price_before_costs`, and `max_holding_months`. Only these whitelisted
preferences enter the model prompt. The target is actual entry multiplied by
(1 + percentage/100) in the trade currency, before costs. It is a planning objective,
not a forecast or an active sell order. Fees, spread, FX and tax effects remain
separate. No loss limit is inferred, and `execution_authorized` remains false
regardless of the file's contents.

### Manual analysis, stock chat and first-order execution (0.12)

The IBKR page has **Run analysis now** and a ticker-specific research chat. Both
use the standard OpenCode runner, Big Pickle first and the configured DeepSeek
Flash fallback. Requests collect fresh public evidence. A stock conversation does
not replace the 100-stock report. Jobs serialize with scheduled research; keep the
page open to receive the result. Closing the page does not cancel the job. Model
tools remain denied and neither news nor chat can authorize an order.

The private strategy now records `loss_policy: "hold_for_now"`: no automatic
stop-loss or liquidation at the 12-month research horizon. Review deteriorating
theses manually. This preference does not itself authorize broker orders.

**Preview with IBKR → review → confirm purchase** is a separate, human-controlled
first-order flow. It supports whole shares of watchlist USD stocks, regular hours,
DAY limit buys, and one attached GTC limit profit sell. The profit price is rounded
up to the contract minimum tick at 115% of the **buy limit**. A lower actual entry
therefore increases the gross percentage return. This is before commissions, FX
and taxes; there is no stop order. Partial fills, rejected orders, manual position
changes and the validity/expiry of a GTC order require supervision in IBKR.

Submission rechecks the saved exact account, qualified USD stock, broker liquid
hours, real-time bid/ask (maximum age 10 seconds), spread, current positions,
account open orders, USD cash and settlement, available funds and a broker what-if
commission estimate. It blocks existing positions and any account open orders.
There is no margin, automatic currency conversion or fractional-share assumption.
Missing broker fields fail closed. A preview expires after 60 seconds and its token
is single-use. Browser edits invalidate the visible preview. The confirmed draft
comes from server memory and all broker checks run again before transmission.

The bridge persists a private, fsynced order intent **before** transmitting, sends
the parent with `transmit=False`, then the profit child with `transmit=True`.
Acknowledgement means receipt, not a fill or guaranteed profit. Exceptions or
uncertain broker states require review; they never trigger an automatic retry.
Only one purchase intent is supported in this first-order release. After an order
has been submitted, reconcile parent, child, fills and positions in IBKR before an
operator archives the intent and permits another purchase. Do not simply delete
an unresolved intent. Manage/cancel submitted orders in IBKR. Autonomous entries
remain disabled.

Deployment: copy `scripts/ibkr_orders.py` alongside `ibkr_cash_bridge.py` in the
bridge directory, and update the isolated `research_source` runner/modules too.
The bridge service needs writable `research/`, `orders/` and OpenCode runtime
directories, as shown in its service example; create these directories first. Set
`IBKR_DASHBOARD_URL` to the existing dashboard address so jobs reuse its news feed.
Execution defaults off: the private connection config must explicitly contain
`execution_enabled: true` and `read_only: false`, and Gateway's **Read-Only API**
must be disabled by the account owner before a live preview can work. Keep both
settings off until the implementation and order flow are reviewed. This release
does not activate live trading or send an order during installation. For a paper
account, use the saved paper endpoint and its own account; never infer accounts.

The bridge remains loopback-only, with fixed endpoint proxies, JSON bounds,
host/origin checks and dashboard same-origin CSRF tokens. Broker errors are
redacted. Protect access to the dashboard itself: users who can open the page
can obtain its action token. The broker SDK is still isolated and optional; the
main app needs no new dependency.

### Berkshire 13F reference

BRK look-through uses `resources/berkshire_holdings.csv`, bundled with app updates.
The current snapshot covers June 30, 2026 (filed August 14), accession
`0001193125-26-352200`: 89 SEC rows aggregated by CUSIP into 29 securities,
with reported equity value of $299,253,556,246. The legacy CSV column
`value_usd_thousands` stores the filing’s dollar values for this snapshot.
The existing model allocates 40% to disclosed equities, 30% to cash/short-term
Treasuries and 30% to operating businesses; the latter two are assumptions,
not figures disclosed by the 13F. The old data-directory reference is no longer used.
