# Repository layout

```text
src/spectra/
  web/server.py               Pages and API routes
  pipeline.py                 Command line
  services/
    ledger/                   The only code that opens the financial database
    importer/                 Statement imports, review drafts, and confirmation
    enrichment/               Categories, exchange rates, and their cache
    contracts.py              Validated requests between these parts
    errors.py                 Failures explained to the user
  db.py                       Database schema and operations, used through the ledger
  import_service.py           Preparation of an import, without saving
tests/
  running_app.py              Spectra in a thread, for tests over HTTP
  test_process.py             Spectra as a separate process
docs/                         Architecture, currency safety, roadmap
docker-compose.yml            One container
```

## Runtime data

- `DB_PATH` defaults to `data/spectra.db`: the financial database.
- `IMPORT_DB_PATH` defaults to `data/imports.sqlite`: review drafts, deleted after seven days.
- `FX_DB_PATH` defaults to `data/fx-rates.sqlite`: exchange rates that can be downloaded again.
- Docker Compose keeps the last two in `data/import-staging/` and `data/enrichment-cache/`, where earlier
  versions saved them.

`data/`, `inbox/`, and `processed/` are local folders. `.dockerignore` keeps them, environment files, and
credentials out of the image.

See [Architecture](architecture.md) for how the parts work together.
