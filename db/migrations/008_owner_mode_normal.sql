-- Triage Task 1: the owner mode "available" is renamed "normal" (spec §7.5, owner decision 8).
DO $$
DECLARE
  check_name text;
BEGIN
  SELECT con.conname INTO check_name
  FROM pg_constraint con
  JOIN pg_class rel ON rel.oid = con.conrelid
  JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
  WHERE rel.relname = 'owner_profile' AND nsp.nspname = current_schema()
    AND con.contype = 'c' AND pg_get_constraintdef(con.oid) LIKE '%mode%available%';
  IF check_name IS NULL THEN
    RAISE EXCEPTION 'migration 008: owner_profile mode check constraint not found';
  END IF;
  EXECUTE format('ALTER TABLE owner_profile DROP CONSTRAINT %I', check_name);
END $$;

UPDATE owner_profile SET mode = 'normal' WHERE mode = 'available';

ALTER TABLE owner_profile
  ADD CONSTRAINT owner_profile_mode_check CHECK (mode IN ('normal', 'busy', 'dnd'));
