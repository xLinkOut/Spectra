# Changelog

All notable changes to Spectra are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

---

## [Unreleased]

### Added
- The sidebar can be collapsed to its icons on wide screens, and the browser remembers it
- Long pages have a button to go back to the top
- Show the logos of merchants in **Transactions**, **Subscriptions**, and the dashboard, found by name with Logo.dev; optional and off by default. Frequent ones are downloaded once, within a monthly limit chosen in **Settings → Data and security**
- Choose account logos from your own pictures, kept in the `logos` folder of the data directory, or search them by bank name with Logo.dev, optional and off by default, where new accounts take only a logo that matches their name, sharp ones first, in **Settings → Data and security**
- Give each account a logo in **Accounts**, or keep its colored initials; the picture stays in the database. **Import** on an account opens the import page with that account already chosen
- In **Transactions**, a name or category can be changed for **Only this transaction**, without teaching it to Spectra
- Restore a backup from **Settings → Data and security**; the current data is backed up first and the login password does not change
- A short first-run setup for language, theme, currency, time zone, and financial month, which can be opened again from **Settings → General**; the time zone decides when a new day starts, also in Docker, where it was always UTC
- Search transactions from every page (also with the `/` key); the sidebar shows how many transactions to review and when the accounts were last updated, and switches between light and dark
- After an upload, the page shows how each column is read, with a few of its values; changing one teaches Spectra that name for later files, and columns can be marked as not used
- Statements with several dates use the transaction date whatever the column order, or the date chosen in **Settings → Imports**; a row without it uses the next date available instead of being skipped
- Column names recognized in statements are stored in the database and edited in **Settings → Imports**; when a required column is missing, the page lists the columns of the file
- Import Excel (`.xlsx`) statements, from the web page, the command line, and the inbox folder
- The dashboard shows the total balance and the spending of the last 12 cycles
- **Review** shows each suggested transfer once, confirms several at once, and saves several categories together
- Automatic backups of the database, daily by default, with frequency, number of copies, and **Back up now** in **Settings → Backups**; the dashboard warns when one fails
- Interface in Italian, following the browser or chosen in **Settings → Language**; stored categories, exports, and command-line messages stay in English
- Dashboard reminder for accounts without a new statement for a while (30 days by default)
- Optional password login, turned on in **Settings → Login**; `spectra --reset-login` turns it off after a lost password
- Joint accounts: list who pays in, with an expected amount per person and cycle, and see contributions, other income, and spending
- Account balances and the total per currency, with an optional check against the balance shown by the bank
- Account filter on Dashboard, Budget, Trends, Subscriptions, and Review
- Transfers: top-ups of cards and digital accounts, and credit card settlements, are suggested as transfers; any single transaction can be marked as one
- Accounts: create one per bank account or card, choose it when importing (web, `--account`, or one inbox subfolder per account), and check duplicates inside each account
- Recent imports can be undone from the Import page
- Launcher auto-update on `start` for clean Git clones with fast-forwardable upstream changes; updated launches rebuild the Docker image automatically
- Upload review now surfaces local classification metadata for uncertain rows, including source badges, confidence, and clickable category suggestions
- Added generic `counterpart` parsing across imports, with support for dedicated payee/beneficiary columns and fallback extraction from detail/reference text
### Fixed
- Amounts written with a leading apostrophe (`'-12,30`), as some Italian banks do, keep their minus sign; expenses were imported as income
- When a statement has both "Causale" and "Descrizione", the description is read from the second, and card payments, direct debits, and transfers in the "POS … C/O", "SDD A :", and "ORD:" formats show the name of the merchant
- Income described as a salary is not filed under "Other Income"
- With the local engine, only categories that are missing or less than 50% sure go to **Review**; before, every imported transaction did, even from known merchants
- Applying rules and corrections to saved transactions no longer replaces a category that was changed for one transaction only
- Google Sheets credentials given in base64 are no longer written to a temporary file that was never deleted
- Wrong choices for a rule or for an old currency are explained, instead of reporting an unavailable service
- Statements with `Addebiti` and `Accrediti` columns are recognized
- Buttons in the dark theme are readable, no text is smaller than 11 pixels, every field has a name for screen readers, and merchants and categories can be edited from the keyboard
- On phones, tables are shown as cards, so amounts, categories, and balances are visible without scrolling sideways
- Budget warnings compare each category with its own limit, instead of all spending with the sum of the limits
- The cycle forecast counts rent, subscriptions, and other once-per-cycle payments once, instead of multiplying them by the days left
- Suggested transfers no longer count as spending and income while they wait for a review
- Dates, amounts, and percentages have one format on every page
- The navigation menu scrolls on short screens
- Statements whose dates include a time, such as Revolut CSV exports, are no longer skipped
- Pending, reverted, and declined rows are ignored, and Revolut fees are included in the amount
- The dashboard no longer fails when a budget limit is set and projected spending is below it
- Two movements inside the same account are no longer suggested as a transfer
- Saving an import from the browser no longer fails when a transaction has a whole amount such as `-30.00`
- Italian IBANs in a statement are now masked before they are stored as an account name
- Resetting the database also clears import receipts, so the same file can be imported again
- Statement columns such as `Data valuta` or `Value date` are no longer read as the currency or the amount when another date column comes first
- A running balance column (`Saldo`, `Balance`) is no longer imported as the transaction amount
### Changed
- A new, larger logo in the sidebar and on the sign-in and first-run pages, easy to see in both themes and also used as the browser tab icon
- How sure Spectra is of a category to check is a small percentage next to it, in **Transactions** and before importing; its tooltip says how the category was found
- Currency lists show symbols and include every currency with daily rates; the actions in **Accounts** are icons
- Pages and lists without data all show the same box, with one button to go on; before the first import, only that box is shown
- Settings explain the more complex options behind an (i) instead of long descriptions
- Options that are on or off use switches: login, automatic backups, reminders, joint accounts, and learning from corrections; settings have icons
- Emptying the database makes a backup first and stops if that fails; the CSV downloaded from Settings has every column, including currency and account; the page is shorter
- Settings → Automation and Settings → Import are shorter: rules read as sentences and show the matching transactions while you write them, and column names are closed rows where the names you added stand out
- The Docker image reinstalls the dependencies only when they change, so updates build much faster
- Settings save the base currency and the start of the financial month as soon as they change, without a button; the day is chosen from a list, and languages show a flag
- Settings no longer shows the setup checklist and has shorter descriptions
- The local classifier trains about three times faster, so imports wait less; suggested categories are practically the same
- Spectra runs in one container instead of four, with less memory and a faster start; the `data/` folder stays the same. Update with `docker compose up -d --build --remove-orphans`, or with the launcher. The command line no longer needs Spectra running
- Settings are split into three tabs; Transactions keeps the less used filters under **More filters** and transfer choices in a row menu
- Local ML categorization now trains on weighted hybrid examples (`user overrides` > `merchant memory` > `history` > seed data) and uses richer TF-IDF word + char features
- Local classification decisions now require both confidence and top-1/top-2 margin before auto-assigning a category; uncertain rows stay reviewable instead of being forced aggressively
- Added `numpy` as an explicit runtime dependency because the local classifier now imports it directly
- Improved UX across the web app with a clearer Settings information architecture, guided upload review, and better transaction filter / inbox-zero feedback

---

## [0.4.0] — 2026-03-21

### Highlights
- One-command local startup with Docker
- OFX import support
- Better PDF parsing fallback
- First-run base currency setup in Settings
- Improved Docker launchers with real custom port support

### Added
- Docker support with `Dockerfile` and `docker-compose.yml` for quick local startup
- OFX file import support
- First-run setup flow for choosing the base currency before using the app

### Changed
- Replaced the old `pdfminer.six` dependency with `pypdf`
- PDF parsing now falls back to `pypdf` text extraction while keeping `pdfplumber` for table extraction
- Docker launchers now correctly support custom host ports
- Web assets are now packaged correctly for installable distributions
- Documentation updated and simplified around local-first startup

### Fixed
- Fixed packaging so the web dashboard templates and static assets are included correctly
- Fixed Docker `--port` behavior so launchers no longer open the wrong URL
- Cleaned up release artifacts and removed the old GitHub Actions workflow

### Notes
- If you’re starting fresh, the recommended path is Docker: `./spectra start --build`
- Native mode is still available for local development: `python -m spectra --serve`
- Spectra stays local-first: no bank logins, no mandatory cloud dependency, and full control over your data

---

## [0.3.0] — 2026-03-12

### Added
- **Human-in-the-loop upload review** — upload preview is now an editable table where each row can have its merchant name and category corrected inline before import
- **"Apply to Similar" bulk override** — correct one transaction and propagate the same category to all rows with the same merchant in a single click
- **Per-row "Learn" toggle** — choose per transaction whether a manual correction should train future categorization
- **Learning Center** (Settings page) — displays feedback event stats (total, future-learning, overrides, uncategorized remaining) and a feed of recent manual corrections; includes a "Reapply to history" action to re-categorize past transactions when rules or overrides evolve
- **Custom Rules engine UI** (Settings page) — renamed from "Categorization Rules" to "Your Custom Rules" with clarifying copy; empty state now explains that Spectra categorizes automatically without custom rules
- **Rule management** — toggle active/inactive per rule, reorder priority with ↑/↓ buttons, inline test panel showing historical impact before saving
- **Actionable insights panel** (Dashboard) — surfaces anomaly signals (unusual spend, new recurring, price changes) as linked cards
- **Price-change detection** (Subscriptions page) — badges and inline banner highlight subscriptions whose amount changed vs. prior period
- `httpx>=0.27.0` added as an explicit runtime dependency (used by `fx.py` for ECB rate fetching)
- Python 3.13 added to supported classifiers

### Changed
- Layout centering fixed across all pages — content now respects a `max-width: 1200px` container centered in the main area (`main-inner` wrapper)
- `docs/architecture.md` updated to reflect web upload flow, Custom Rules engine, Human-in-the-loop layer, Learning Center, and expanded dashboard pages
- License corrected in `pyproject.toml` from MIT to AGPL-3.0-or-later (LICENSE file was always AGPL)

### Fixed
- All dashboard sub-pages had content shifted left due to missing `margin: auto` on the max-width container

---

## [0.2.0] — 2026-02-15

### Added
- **Full local mode** — categorization now runs entirely on-device with no cloud calls required when `AI_PROVIDER=local`
- **4-layer cascade** — merchant memory → fuzzy matching (rapidfuzz) → ML classifier → Uncategorized fallback
- **On-device ML classifier** — TF-IDF + Logistic Regression trained on ~300 seed examples, then learns from your own transaction history with 10× weight; confidence threshold ≥ 0.20
- **Local web dashboard** — browse transactions, categories, trends and budgets at `localhost:8080` (FastAPI + Jinja2)
  - Dashboard page with summary cards and charts
  - Transactions table with inline category editing
  - Budget monthly targets vs actuals
  - Trends month-over-month comparison
  - Subscriptions recurring detection
  - Settings (theme, cycle, AI provider, DB stats)
  - Upload drag-and-drop for CSV/PDF
- **Dark / light / auto theme** — follows system preference or manual override, persisted to server
- **Configurable financial cycle** — pay-day aware monthly cycle (1-28th of month)

### Changed
- OpenAI/Gemini still supported as alternative providers via `AI_PROVIDER=openai|gemini`

---

## [0.1.0] — initial release

### Added
- **CLI pipeline** — `python -m spectra` ingests bank exports (CSV/PDF), normalizes messy formats, and stores in SQLite
- **Optional LLM categorization** — OpenAI/Gemini via `AI_PROVIDER=openai|gemini` for cloud-based transaction categorization and merchant name cleaning
- **Idempotent imports** — SQLite + content hashes avoid duplicate transactions across repeated imports
- **Recurring detection** — tags subscriptions and recurring income based on temporal patterns and static criteria
- **Historical FX conversion** — multi-currency support via Frankfurter API (ECB rates, free, no API key required)
- **Google Sheets sync** — updates a multi-tab dashboard (Transactions, Dashboard, Trends); runs locally or via GitHub Actions
- **CSV and PDF support** — parses exports from any bank
- **AGPL-3.0** — fully open source

### Notes
- Core pipeline runs locally; LLM runs in the cloud depending on provider (no local ML yet)
