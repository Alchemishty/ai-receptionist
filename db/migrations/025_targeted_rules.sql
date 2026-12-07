-- Targeted rules (owner, 2026-11-18): every rule has exactly one target (a saved contact, an
-- E.164 number, or a word/phrase the caller says), and one of four actions. Company and
-- global rules, allow levels, Block and Custom rules are gone; the manual block is its own
-- list, above every rule.

-- The old checks allow neither the new scope nor the new actions; the new ones are added once
-- every row is converted.
ALTER TABLE rules DROP CONSTRAINT rules_allow_level_only_on_put_through;
ALTER TABLE rules DROP CONSTRAINT rules_scope_check;
ALTER TABLE rules DROP CONSTRAINT rules_action_check;
ALTER TABLE rules DROP CONSTRAINT rules_check;

-- The manual block list. A blocked number is never answered.
CREATE TABLE blocked_numbers (
  number_e164 text PRIMARY KEY,
  origin_call_id text,
  blocked_at timestamptz NOT NULL DEFAULT now()
);
CREATE TRIGGER blocked_numbers_directory_changed
  AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON blocked_numbers
  FOR EACH STATEMENT EXECUTE FUNCTION notify_directory_changed();
CREATE TRIGGER blocked_numbers_ui_changed AFTER INSERT OR UPDATE OR DELETE ON blocked_numbers
  FOR EACH ROW EXECUTE FUNCTION notify_ui_changed('number_e164', 'origin_call_id');

-- Number and contact Block rules become manual blocks (a contact's block covers its numbers).
INSERT INTO blocked_numbers (number_e164, origin_call_id)
SELECT r.target, r.origin_call_id FROM rules r
WHERE r.action = 'block' AND r.status = 'active' AND r.scope = 'number'
ON CONFLICT (number_e164) DO NOTHING;
INSERT INTO blocked_numbers (number_e164, origin_call_id)
SELECT p.number_e164, r.origin_call_id FROM rules r
JOIN contact_phones p ON p.contact_id = r.target
WHERE r.action = 'block' AND r.status = 'active' AND r.scope = 'contact'
ON CONFLICT (number_e164) DO NOTHING;
-- `decisions.rules_fired` keeps the text ids, so history stays traceable after a delete; a
-- `replaced_by` pointer to a deleted rule becomes NULL (migration 020).
DELETE FROM rules WHERE action = 'block' AND scope IN ('number', 'contact');

-- Company rules become word rules on the company's name (whole words, casefolded; combining
-- marks such as Devanagari vowel signs are kept, as `core.rule_words.word_text` keeps them).
UPDATE rules r SET scope = 'word',
  target = btrim(regexp_replace(lower(o.name), '[[:punct:][:space:]]+', ' ', 'g'))
FROM orgs o WHERE r.scope = 'org' AND r.target = o.org_id;

-- The one known global rule (landlord): the owner chose the word "landlord".
UPDATE rules SET scope = 'word', target = 'landlord'
WHERE scope = 'global' AND target IS NULL AND instruction ILIKE '%landlord%';

-- Anything still untargeted (other global rules, company rules for a missing company) can't
-- apply exactly; there is no silent global fallback, so it is removed.
DELETE FROM rules WHERE scope NOT IN ('contact', 'number', 'word') OR target IS NULL
  OR action = 'custom';

-- Every allow (either level) becomes Always ring; a remaining word Block becomes Decline.
UPDATE rules SET action = 'always_ring' WHERE action = 'put_through';
UPDATE rules SET action = 'decline' WHERE action = 'block';
ALTER TABLE rules DROP COLUMN allow_level;

ALTER TABLE rules ALTER COLUMN target SET NOT NULL;
ALTER TABLE rules ADD CONSTRAINT rules_scope_check
  CHECK (scope IN ('contact', 'number', 'word'));
ALTER TABLE rules ADD CONSTRAINT rules_action_check
  CHECK (action IN ('always_ring', 'never_ring', 'take_message', 'decline'));
ALTER TABLE rules ADD CONSTRAINT rules_target_not_blank CHECK (btrim(target) <> '');

-- Company rules no longer exist, so neither does their precedence over saved contacts.
ALTER TABLE owner_profile DROP COLUMN org_rules_apply_to_contacts;
ALTER TABLE owner_profile DROP COLUMN contact_precedence_confirmed;

-- Decisions now record same-precedence rules that disagreed (the call took a message).
ALTER TABLE decisions RENAME COLUMN overridden_rules TO conflicting_rules;

-- Open review questions about company-rule precedence and aliases (which existed only to widen
-- company rules) are dismissed; the other open questions' old choices map to the new ones
-- ("Allow (notify me)" is gone).
UPDATE review_items SET status = 'dismissed'
WHERE status = 'open' AND (options && ARRAY['contacts_first', 'company_rules_first',
  'alias_yes', 'alias_no', 'alias_never']);
UPDATE review_items SET options = coalesce((
  SELECT array_agg(o ORDER BY n) FROM (
    SELECT DISTINCT ON (o) o, n FROM (
      SELECT replace(replace(replace(o, 'always_ring_org', 'always_ring_company'),
        'decline_org', 'decline_company'), 'put_through', 'always_ring') AS o, n
      FROM unnest(options) WITH ORDINALITY AS t(o, n)
      WHERE o <> 'put_through_org') mapped
    ORDER BY o, n) deduped), '{no_change}')
WHERE status = 'open';
