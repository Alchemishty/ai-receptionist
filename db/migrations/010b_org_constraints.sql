-- Triage Task 4: constraints after the org-key backfill (010 + its Python data step).
ALTER TABLE orgs DROP COLUMN aliases;
ALTER TABLE orgs ALTER COLUMN name_key SET NOT NULL;
ALTER TABLE orgs ADD CONSTRAINT orgs_name_key_unique UNIQUE (name_key);

-- Allow levels (spec §7.8): company and global allows notify; number and contact allows ring.
ALTER TABLE rules ADD COLUMN allow_level text NULL
  CHECK (allow_level IN ('notify', 'always_ring'));
UPDATE rules SET allow_level = CASE WHEN scope IN ('org', 'global') THEN 'notify'
                                    ELSE 'always_ring' END
  WHERE action = 'put_through';
ALTER TABLE rules ADD CONSTRAINT rules_allow_level_only_on_put_through
  CHECK ((action = 'put_through') = (allow_level IS NOT NULL));  -- U8

-- A confirmed alias changes what the directory snapshot matches (migration 007 covers orgs).
CREATE TRIGGER org_alias_keys_directory_changed
  AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON org_alias_keys
  FOR EACH STATEMENT EXECUTE FUNCTION notify_directory_changed();
