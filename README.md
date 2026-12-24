<p align="center">
  <img src="docs/assets/icon.png" alt="Spectra" width="160" />
</p>

<h1 align="center">Spectra</h1>

<p align="center">
  Local-first personal finance dashboard for bank exports.<br>
  Import CSV, XLSX, PDF, or OFX files, review transactions, categorize them, and explore them in a local web UI.
</p>

<p align="center">
  <img src="https://img.shields.io/badge/python-3.11+-blue" alt="Python" />
  <img src="https://img.shields.io/badge/license-AGPL--3.0-lightgrey" alt="License" />
  <img src="https://img.shields.io/badge/status-beta-success" alt="Status" />
</p>

## What Spectra Does

Spectra is a self-hosted tool for people who want to manage personal finances without giving a third-party app direct access to their bank account.

You export your bank statement, import it into Spectra, review the transactions, and use the dashboard locally on your machine.

Main capabilities:

- Import bank exports in `CSV`, `XLSX`, `PDF`, and `OFX`
- Normalize messy statement formats and deduplicate transactions
- Categorize transactions with `local`, `OpenAI`, or `Gemini` providers
- Review and correct imports before saving them
- Explore budgets, trends, recurring payments, and transaction history in a local web app
- Optionally sync outputs to Google Sheets

Currency handling, historical database migrations, backups, and offline behavior are described in
[Data and currency safety](docs/data-and-currency-safety.md).

## Screenshots

| Dashboard | Transactions |
|---|---|
| ![Dashboard](docs/assets/dashboard-overview.png) | ![Transactions](docs/assets/transactions-page.png) |

| Budget | Trends |
|---|---|
| ![Budget](docs/assets/budget-page.png) | ![Trends](docs/assets/trends-page.png) |

## How It Works

1. Export a statement from your bank.
2. Start Spectra locally.
3. Open `http://localhost:8080`.
4. On the first run, a short setup asks for language, currency, time zone, and the start of your financial month. Open it again from **Settings → General**.
5. Upload a `CSV`, `XLSX`, `PDF`, or `OFX` file.
6. Review merchants and categories before importing.
7. Use the dashboard to inspect spending, budgets, trends, and recurring payments.

## Quick Start

Spectra runs as one local process, in one container with Docker.

There are two ways to run Spectra:

- `Docker`: best for most users
- `Native Python`: better for development

Spectra binds to `127.0.0.1` by default and uses local categorization. Docker Compose also binds
to loopback by default. Set `SPECTRA_HOST=0.0.0.0` only when you intend to expose the service on
your network, and turn on the login first.

Spectra answers only to `localhost`, IP addresses, and the names listed in `SPECTRA_ALLOWED_HOSTS`.
Set it when you use a domain name, for example `SPECTRA_ALLOWED_HOSTS=spectra.home.example`.

#### Optional login

Set a password in **Settings → Data and security** to protect the web app; without one, anyone who can reach
the page can read your data. Use HTTPS (for example through a reverse proxy) when you open Spectra
from other devices, because plain HTTP does not hide the password on the network. If you forget the
password, turn the login off from the machine that runs Spectra:

```bash
docker compose exec spectra python -m spectra --reset-login
```

With native Python, run `uv run spectra --reset-login`. The login covers the
web app, not the files in `data/`.

### Option 1: Run with Docker

#### Prerequisites

- Docker Desktop on macOS/Windows, or Docker Engine with Compose on Linux
- Docker daemon running

#### Step 1: Clone the repository

```bash
git clone https://github.com/francescogabrieli/Spectra.git
cd Spectra
```

#### Step 2: Start the app

macOS/Linux:

```bash
./spectra start --build
```

Windows PowerShell:

```powershell
.\spectra.ps1 start -Build
```

Windows CMD:

```cmd
spectra.cmd start -Build
```

The container runs as an unprivileged user with a read-only filesystem. The macOS/Linux launcher creates the
`data/` folders for you. If you call Docker Compose directly on Linux, create them first so Docker
does not create them as root:

```bash
mkdir -p data/backups
docker compose up -d --build
```

Older versions used four containers. When you update one of those, add `--remove-orphans` once to remove
them; the launcher does it by itself. The `data/` folder stays the same.

The default user and group are `1000`; set `SPECTRA_UID` and `SPECTRA_GID` if yours differ. If
`data/` was created by an older version, run `sudo chown -R "$(id -u):$(id -g)" data` once.

#### Step 3: Open the app

Open `http://localhost:8080`.

#### Daily use

After the first build, you can usually start it without rebuilding:

macOS/Linux:

```bash
./spectra start
```

Windows PowerShell:

```powershell
.\spectra.ps1 start
```

Windows CMD:

```cmd
spectra.cmd start
```

#### Stop, logs, and status

macOS/Linux:

```bash
./spectra stop
./spectra logs
./spectra status
```

Windows PowerShell:

```powershell
.\spectra.ps1 stop
.\spectra.ps1 logs
.\spectra.ps1 status
```

Windows CMD:

```cmd
spectra.cmd stop
spectra.cmd logs
spectra.cmd status
```

#### Change the port

macOS/Linux:

```bash
./spectra start --port 3000 --build
```

PowerShell:

```powershell
.\spectra.ps1 start -Port 3000 -Build
```

CMD:

```cmd
spectra.cmd start -Port 3000 -Build
```

Then open `http://localhost:3000`.

### Option 2: Run with Native Python

#### Prerequisites

- Python `3.11+`
- [`uv`](https://docs.astral.sh/uv/)

#### Step 1: Clone the repository

```bash
git clone https://github.com/francescogabrieli/Spectra.git
cd Spectra
```

#### Step 2: Install dependencies

```bash
uv sync --locked
```

#### Step 3: Create a `.env`

Minimal local setup:

```env
AI_PROVIDER=local
```

Optional provider setup:

```env
# AI_PROVIDER=openai
# OPENAI_API_KEY=...

# AI_PROVIDER=gemini
# GEMINI_API_KEY=...
```

Optional Google Sheets sync:

```env
# SPREADSHEET_ID=...
# GOOGLE_SHEETS_CREDENTIALS_FILE=credentials.json
```

#### Step 4: Run the app

```bash
uv run python -m spectra --serve
```

Open `http://localhost:8080`.

## First Run Checklist

When Spectra starts for the first time:

1. Save your **Base Currency** in **Settings**.
2. Confirm the active categorization mode (`local`, `openai`, or `gemini`).
3. Optionally configure Google Sheets sync.
4. Continue to **Import** and import your first statement.
5. Review categories and merchants before saving.

Spectra blocks imports until the base currency has been saved once. Google Sheets remains optional.

## Configuration

### Categorization providers

Set `AI_PROVIDER` in `.env`:

- `local`: fully offline, no API key required
- `openai`: requires `OPENAI_API_KEY`
- `gemini`: requires `GEMINI_API_KEY`

The local mode combines:

- merchant memory stored in SQLite
- fuzzy matching for similar merchant names
- a local ML classifier trained from seed data and your corrections

### Google Sheets sync

Google Sheets is optional.

To enable it:

1. Create a Google Cloud project
2. Enable Google Sheets API and Google Drive API
3. Create a service account
4. Download the JSON credentials file
5. Share your target spreadsheet with the service account email
6. Set `SPREADSHEET_ID`
7. For native runs, set `GOOGLE_SHEETS_CREDENTIALS_FILE` or
   `GOOGLE_SHEETS_CREDENTIALS_B64`. In Docker Compose, use `GOOGLE_SHEETS_CREDENTIALS_B64`;
   credential files are excluded from the image build context.

## CLI Usage

The command line imports files with the same steps as the web page, without the review. It works on the
same database whether Spectra is running or not:

```bash
# Preview without saving transactions
uv run spectra --file export.csv --dry-run

# Save (optional Sheets sync follows)
uv run spectra --file export.csv

# Process a folder
uv run python -m spectra --inbox inbox/
uv run python -m spectra --inbox inbox/ --dry-run

# With several accounts, name the one the file belongs to
uv run spectra --file export.csv --account "Credit Agricole"
```

### How statement columns are recognized

In `CSV` and `XLSX` files Spectra looks for the first row with a date, a description, and an amount
(or separate credit and debit) column, so title lines above the table are skipped. Columns are found
by name, in Italian and English, whatever their order: for example `Data operazione`, `Causale`,
`Importo`, or `Dare` and `Avere`. When two columns fit the same field, the first one is used; balance
columns are never read as amounts. A header equal to a name wins over one
that only contains it.

After an upload, the page shows how each column is read, with a few of its values. Pick another
meaning, or **Not used**, and Spectra remembers that name for every later file. If two columns of a file
have the same meaning, the one you chose last is read, and the other name stays known for other banks.
PDF files read as plain text and OFX files have no columns to check.

A statement can have a transaction, a booking, and a value date. Spectra saves one per transaction: the
transaction date, or the one chosen in **Settings → Imports**, whatever the column order. A row without it
uses the next one available. Choose before the first import: the date is part of what identifies a
transaction, so after a change the ones already saved can be imported again.

The names are stored in the database. Add or remove them in **Settings → Imports**, where you
can also restore the original ones (`src/spectra/defaults/column_labels.json`).

In a workbook, Spectra reads the first visible sheet with those columns, plus any other sheet with the
same columns. The older `.xls` format is not supported: save the file as `.xlsx` or `CSV` first.

### Several accounts

Create one entry in **Accounts** for each bank account or card you export, then pick it when you
upload a file. Duplicates are checked inside that account only, so the same fee charged by two
banks is kept twice. A file that names its account (for example with an IBAN column) is recognized
from the second import on; only a hash of that identifier is stored.

A debit card that draws straight from a current account is not a separate account: its payments are
already in the account's statement. Create an entry for a card only when it has its own balance
(prepaid) or is settled later (credit card).

Click the circle next to an account to choose its logo. Uploaded pictures are kept in the `logos` folder
next to the database (`data/logos` with Docker) and offered for other accounts; you can also copy PNG,
JPEG, or WebP files there. The folder is not part of the automatic backups, but each account keeps its
own copy of the logo in the database. To search logos by bank name, turn on **Settings → Data and
security → Logo.dev** and enter a [Logo.dev](https://logo.dev) secret key. Spectra then sends account
names, without generic words such as "account", to Logo.dev. A new account takes a logo by itself only
when the company name matches; the same name, `.it` sites, and sharp pictures are preferred. It is off
by default.

With Logo.dev on, **Merchant logos** adds a circle to the merchants in Transactions, Subscriptions, and the
dashboard. Spectra searches each merchant once and remembers the answer; Logo.dev receives the names of the
merchants you paid, not amounts or dates. Transfers, withdrawals, salaries, and rent are left out when the
statement says so, and so are small local shops such as bars and pharmacies. The browser loads the logos from
Logo.dev without using credits. Those of merchants with at least 3 transactions are downloaded and kept in the
database, for 2 credits each, up to the monthly limit you choose (50 by default).

For folder imports, use one subfolder per account, named after it: `inbox/credit-agricole/`.
Folders that match no account are left untouched. An import saved under the wrong account can be
undone from **Import → Recent imports**.

Money moved between your own accounts is not spending. Spectra suggests matching pairs in **Review**,
including card top-ups and the monthly credit card debit. When only one side is imported, set it
yourself in the row menu (⋯) of **Transactions**; the other side is linked if it arrives later.

**Accounts** also shows a balance: the opening balance plus every saved movement. Enter the balance
shown by the bank and its date to check it. A difference usually means a missing statement; once
you are sure none is missing, **Adjust opening balance** absorbs it.

The dashboard reminds you when an account has had no new statement for 30 days. Importing its latest
statement, even without new movements, or choosing **Nothing new** clears the reminder. Change the
interval or turn it off in **Settings → General**.

The interface is in English or Italian. It follows the browser unless you choose one in
**Settings → General**. Built-in categories are only shown translated: the database, CSV exports, and
command-line messages keep the English names. Translations are in `src/spectra/web/locales/`.

For an account marked as **Joint**, add the people who pay into it and, if you like, what each is
expected to pay per cycle; the amounts can differ. Payments are matched by the name in the bank
transfer, and can be corrected by hand. Unclear ones are left unassigned.

#### Automatic backups

Spectra copies its database to `data/backups` every day if something changed, and keeps the last 10
copies. Change the frequency and the number of copies, make one now, or restore one in **Settings → Data and security**. The
dashboard warns you when a backup fails.

By default the copies are on the same disk as the database. To protect against a disk failure, set
`SPECTRA_BACKUP_DIR` (Docker) or `BACKUP_DIR` (native Python) in `.env` to an existing folder on another
disk, writable by your user. See [restoring a backup](docs/data-and-currency-safety.md#automatic-backups).

## Project Structure

The process entrypoints and API ownership are documented in
[the service architecture](docs/architecture.md) and [the repository layout](docs/repository-layout.md).

Runtime data is stored locally in folders such as:

- `data/`
- `inbox/`
- `processed/`

By default the canonical ledger lives at `data/spectra.db`. Only the ledger process opens or
migrates it. Import review staging and exchange-rate cache each use a separate store; neither is
mounted into the ledger container. A legacy `data/prism.db` is migrated only when the ledger
starts. If both names exist, the ledger uses `data/spectra.db` and leaves `prism.db` untouched.

## Privacy

- Spectra does not connect directly to your bank account
- Import, normalization, storage, and review happen locally
- In `local` mode, categorization is fully offline
- In `openai` or `gemini` mode, transaction data needed for categorization is sent to the selected provider

## Development

Install the dev environment:

```bash
uv sync --locked
```

Run the app:

```bash
uv run python -m spectra --serve
```

Run tests:

```bash
uv run pytest          # in parallel, one worker per core
uv run pytest -n 0     # one at a time, to debug
uv run pytest --cov    # with coverage, which CI keeps above 88%
```

See also:

- [CONTRIBUTING.md](CONTRIBUTING.md)
- [docs/architecture.md](docs/architecture.md)
- [docs/repository-layout.md](docs/repository-layout.md)
- [docs/roadmap.md](docs/roadmap.md)

## License

Spectra is licensed under the GNU Affero General Public License v3.0.

If you modify Spectra and run it as a network service, you must make the source code available under the terms of the license.

For commercial licensing, contact [francesco.gabrieli.fg@gmail.com](mailto:francesco.gabrieli.fg@gmail.com).
