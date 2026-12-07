-- Plan 3c (web design §5.7, §6): rule edits as proposed replacements, hard rule delete, and
-- live updates for the Rules & Memory page.
-- A proposed replacement names the rule it would replace. Deleting a rule deletes its pending
-- (or discarded) replacements; a confirmed replacement clears `replaces`, so deleting the old
-- rule never deletes the rule now in force (the link lives on in the old rule's replaced_by).
ALTER TABLE rules ADD COLUMN replaces text NULL REFERENCES rules (rule_id) ON DELETE CASCADE;
-- History stays traceable after a delete: `decisions.rules_fired` holds text ids, the delete is
-- a `rules.delete` span, and a replaced rule's pointer to a deleted rule becomes NULL.
ALTER TABLE rules DROP CONSTRAINT rules_replaced_by_fkey;
ALTER TABLE rules ADD CONSTRAINT rules_replaced_by_fkey
  FOREIGN KEY (replaced_by) REFERENCES rules (rule_id) ON DELETE SET NULL;
-- At most one pending replacement per rule; a new edit disables the earlier one first.
CREATE UNIQUE INDEX rules_one_pending_replacement ON rules (replaces) WHERE status = 'proposed';

CREATE TRIGGER contacts_ui_changed AFTER INSERT OR UPDATE OR DELETE ON contacts
  FOR EACH ROW EXECUTE FUNCTION notify_ui_changed('contact_id');
CREATE TRIGGER orgs_ui_changed AFTER INSERT OR UPDATE OR DELETE ON orgs
  FOR EACH ROW EXECUTE FUNCTION notify_ui_changed('org_id');
CREATE TRIGGER name_tokens_ui_changed AFTER INSERT OR UPDATE OR DELETE ON name_tokens
  FOR EACH ROW EXECUTE FUNCTION notify_ui_changed('token');
