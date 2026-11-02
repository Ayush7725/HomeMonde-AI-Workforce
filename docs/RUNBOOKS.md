# Runbooks

Numbered steps for whoever is on call. Commands run inside the worker container: `docker compose exec worker <command>`.

## A source stopped on a changed report (missing column)
1. App → Data sources: the refused file shows why. The data task names the missing column and lists the file's columns.
2. If the column was renamed: add the new name under `aliases` for that field in the tenant pack.
3. Deploy the pack (`docker compose up -d api worker`). The next pass reads the file. Earlier figures stayed in use meanwhile.

## Many rows set aside
1. App → Data sources → Waiting for a person. Read the most common reason in the data task.
2. One bad row: correct it, or dismiss it with a reason.
3. A pattern (a new date format, a new status word): fix the pack (`map`, `aliases`, `format`), then `workforce replay --tenant homemonde_live --dataset <name> --dry-run`, check, and run without `--dry-run`.

## A whole file was refused (over the bad-row limit)
1. The previous data is still in use and marked out of date.
2. Get a corrected export from the owner, or upload it in the app.

## Apply a new cleaning rule or a bug fix to history
1. `workforce replay --tenant homemonde_live --dataset order_lines --dry-run`
2. Check the counts of changed and removed rows.
3. Run without `--dry-run`. Add `--since YYYY-MM-DD` to limit it. Figures update in the same transaction.

## Figures look wrong, and you need to know which export caused an alert
1. `GET /api/work/<id>/lineage` names the run, file name and sha256 behind each dataset.
2. `SELECT * FROM raw_records WHERE raw_hash = (SELECT raw_hash FROM records WHERE key = '...')` gives the row exactly as received.

## Rotate a marketplace or API key
1. Issue the new key at the provider.
2. Change it in `.env`, then `docker compose up -d api worker`.
3. Revoke the old key. Check the source goes green under Data sources.

## Change a prompt or a model
1. `workforce eval --tenant homemonde_live --gate --baseline baseline.json` (billed; needs a key).
2. Do not release if it fails. To accept new quality, `--write-baseline`.

## Add a company
1. Write `tenants/<id>/tenant.yaml`; `workforce check --tenant <id>`.
2. Add the id to `WORKFORCE_TENANTS`, restart, and `workforce user-add`.

## Remove a company
1. Back up first.
2. `workforce tenant-delete --tenant <id> --confirm <id>`: every row, in one transaction.

## Old raw data
1. `workforce retention --tenant homemonde_live --months 36 --keep marketing_spend=12` shows what would go.
2. Add `--apply`: rows are written to `WORKFORCE_ARCHIVE_DIR`, read back and only then removed.

## Restore from a backup
1. Backups are in `./backups` (daily `pg_dump -Fc`, 14 days). Copy them off the server too.
2. `scripts/restore_test.sh <dump>` restores to a scratch container and runs the checks. Do this every quarter.
3. To restore for real: stop `api` and `worker`, `pg_restore --clean --if-exists -d workforce <dump>`, `workforce migrate`, `workforce verify-audit --tenant <id>`, start again.

## Worker looks stuck
1. `docker compose ps`: the worker health check fails after 3 minutes without a loop and restarts itself after 15.
2. Work leased by a dead worker returns to the queue by itself. Amazon report pulls legitimately take minutes.
