-- Owner decision (2026-11-13): saved-contact rules beat company rules unless the owner opts in.
ALTER TABLE owner_profile ADD COLUMN org_rules_apply_to_contacts boolean NOT NULL DEFAULT false;
-- Org rules skipped because the caller is a saved contact (raises an owner review).
ALTER TABLE decisions ADD COLUMN overridden_rules text[] NOT NULL DEFAULT '{}';
