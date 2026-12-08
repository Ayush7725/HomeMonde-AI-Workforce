# Security notes

## Row-level security (RLS)

Migration 0012 puts a `tenant_scope` policy on every table with `tenant_id`. Each transaction declares its scope:
a signed-in request gets its company, a worker job gets its company, and work across companies (sign-in, the queue)
runs as `system`.

RLS does not bind table owners or superusers, so the policy alone changes nothing. To turn it on:

```sql
CREATE ROLE workforce_app LOGIN PASSWORD '...' NOSUPERUSER NOBYPASSRLS;
GRANT USAGE ON SCHEMA public TO workforce_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO workforce_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO workforce_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO workforce_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO workforce_app;
```

Run migrations as the owner. Run `api` and `worker` with `WORKFORCE_DATABASE_URL` set to `workforce_app` and `WORKFORCE_RLS=true`.
Any new table with `tenant_id` needs a migration that calls `workforce.db.apply_rls`.

**What it guards against:** a query in our own code that forgets its tenant filter. **What it does not:** code in the
`system` scope, or anything with direct database access. With one company it adds little today; turn it on before a second.

## Secrets

- A pack refuses to load if a source option named like a secret, or a database URL, holds a literal value instead of `${ENV}`.
- API tokens travel in headers and are scrubbed from errors, logs and archived responses.
- Keys entered in the app are encrypted with `WORKFORCE_SECRET_KEY`.

## Personal data

- Bronze (`raw_records`, `records.raw`) and archived API responses hold customer names, phones and addresses from the
  source reports. Restrict database and archive access, and set retention (`workforce retention`).
- Fields marked `sensitive` never go to a model and are masked on the data screen. Documents are different: the whole
  text of a document goes to the model when AI extraction is used.
- The HRMS is read through a read-only user, totals only reach the AI. Nothing here ever contacts the COSEC readers.
