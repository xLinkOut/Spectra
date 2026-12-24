# Architecture

Spectra is one Python process: a FastAPI web app that calls the rest of the code directly. The same code
serves the command line. Inside it, each part owns its data, and only that part opens its database.

```mermaid
flowchart LR
    Browser[Browser] --> Web[Web app]
    Terminal[Command line] --> Importer
    Terminal --> Ledger
    Web --> Importer[Importer]
    Web --> Ledger[Ledger]
    Importer --> Ledger
    Importer --> Enrichment[Enrichment]
    Enrichment -->|optional| Providers[(OpenAI or Gemini)]
    Importer -->|optional export| Sheets[(Google Sheets)]
    Importer --- Stage[(Import drafts)]
    Ledger --- Finance[(Financial database)]
    Enrichment --- Cache[(Exchange rates)]
```

## Parts and their data

| Part | Code | What it does | Data it owns |
|---|---|---|---|
| Web app | `spectra.web.server` | Pages, API routes, input checks, login, automatic backups | None |
| Importer | `spectra.services.importer.service` | Reads files, prepares and confirms reviews, optional Sheets export | `IMPORT_DB_PATH`: drafts, kept seven days |
| Ledger | `spectra.services.ledger.service` | Accounts, transactions, budgets, settings, atomic import commit | `DB_PATH`, default `data/spectra.db` |
| Enrichment | `spectra.services.enrichment.service` | Local or cloud categories, exchange rates that fail closed | `FX_DB_PATH`: cached rates |

The rest of the code uses `Ledger`, never SQL or table names; a test checks it. Opening the ledger also
creates it, updates its tables, and renames the old `prism.db`; reading the settings does not touch files.

Drafts and cached rates can be lost without harm: an unconfirmed statement is uploaded again, and rates are
downloaded again. Backups contain only the financial database.

AI keys and Google credentials are in the memory of the same process that serves the pages. The
configuration decides the provider: with `local`, no code path sends statement data to a cloud provider.

## Import and commit

1. The web app receives the file and passes it to the importer, which checks its type and size.
2. A worker thread reads the file, looks for duplicates in the ledger, asks for categories and rates, and
   saves a draft. At most two imports run at once. The page receives the progress as a stream of events.
3. The browser receives the `job_id` and the suggestions. Nothing is in the ledger yet.
4. On confirmation the importer merges the reviewed fields with the original ones, which cannot change, and
   the ledger saves transactions, duplicate markers, transfers, and learned merchants in one database
   transaction.
5. Each import has a key, so repeating a confirmation saves nothing twice.

`spectra --file` follows the same steps without the review. Its key comes from the content of the file. It
needs no running web app; SQLite coordinates the two when both are open.

## Errors and health

`ServiceUnavailable` means that something may work later, and becomes HTTP 503. `ImportRejected` carries
the reason and status of a refused import. `/health/live` answers while the process runs;
`/health/ready` also checks the three databases and the integrity of the ledger.

## Running it

`docker compose up -d --build` starts one container, published on `127.0.0.1:8080` by default, with a
read-only filesystem except for `data/` and the backup folder. `./spectra start --build` does the same and
opens the browser. Without Docker, use `uv run spectra --serve`; add `--host` only to expose Spectra on a
trusted network, after turning on the login.

A heavy import shares the process with the pages, which can take a couple of seconds longer meanwhile. If that ever becomes a problem, or files from
untrusted people must be read, the importer is the part to move to a process of its own.
