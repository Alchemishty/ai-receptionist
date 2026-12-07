-- Triage Task 4 (spec §7.8): companies become entities with confirmed aliases, and org rules
-- point at them by org_id. The Python data step `backfill_org_keys` (registered in
-- adapters/postgres/migrate.py: DATA_STEPS) runs right after this file, in the same
-- transaction, so every key is computed by `normalise_org_name` only. 010b then adds the
-- constraints the backfill makes true.
ALTER TABLE orgs
  ADD COLUMN name_key text,
  ADD COLUMN rejected_aliases text[] NOT NULL DEFAULT '{}',
  ADD COLUMN alias_questions_enabled boolean NOT NULL DEFAULT true;

ALTER TABLE review_items ADD COLUMN dedupe_key text UNIQUE;  -- alias questions (Task 10)

CREATE TABLE org_alias_keys (
  org_id text NOT NULL REFERENCES orgs ON DELETE CASCADE,
  alias text NOT NULL,
  alias_key text NOT NULL UNIQUE
);
