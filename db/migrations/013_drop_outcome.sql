-- Triage Task 10 (Decision 9): the legacy outcome is gone. Calls keep `resolution` and
-- `ended_by` (006); number memory keeps the last call's resolution. Post-call no longer
-- records a message (`saved_message`, 011, is written during the call). The reviews'
-- dedupe key (one alias question per company per day) was added by 010.

-- An outcome this migration can't map stops it, naming the values (nothing is guessed).
DO $$
DECLARE unknown text;
BEGIN
  SELECT string_agg(DISTINCT v, ', ') INTO unknown FROM (
    SELECT outcome AS v FROM calls WHERE outcome IS NOT NULL
    UNION ALL SELECT last_outcome FROM number_memory WHERE last_outcome IS NOT NULL
  ) AS stored
  WHERE v NOT IN ('connected_to_owner', 'message_taken', 'delivery_resolved', 'declined',
                  'blocked', 'caller_hung_up', 'caller_silent', 'error_fallback');
  IF unknown IS NOT NULL THEN
    RAISE EXCEPTION 'migration 013: unknown legacy outcome(s) %', unknown;
  END IF;
END $$;

-- Calls finished before 006 have an outcome only. Rows with neither are crashed calls: they
-- stay NULL, and post-call keeps refusing them by name.
UPDATE calls SET
  resolution = CASE outcome
    WHEN 'connected_to_owner' THEN 'connected'
    WHEN 'message_taken' THEN 'message_saved'
    WHEN 'delivery_resolved' THEN 'delivery_resolved'
    WHEN 'declined' THEN 'declined'
    WHEN 'blocked' THEN 'blocked'
    WHEN 'caller_hung_up' THEN 'unresolved'
    WHEN 'caller_silent' THEN 'unresolved'
    WHEN 'error_fallback' THEN 'unresolved' END,
  ended_by = CASE outcome
    WHEN 'caller_hung_up' THEN 'caller_hung_up'
    WHEN 'caller_silent' THEN 'caller_silent'
    WHEN 'error_fallback' THEN 'error'
    WHEN 'connected_to_owner' THEN 'agent'
    WHEN 'message_taken' THEN 'agent'
    WHEN 'delivery_resolved' THEN 'agent'
    WHEN 'declined' THEN 'agent'
    WHEN 'blocked' THEN 'agent' END
WHERE resolution IS NULL AND ended_by IS NULL AND outcome IS NOT NULL;

ALTER TABLE number_memory
  ADD COLUMN last_resolution text CHECK (last_resolution IN (
    'connected', 'message_saved', 'delivery_resolved', 'declined', 'blocked', 'unresolved'));

UPDATE number_memory SET last_resolution = CASE last_outcome
    WHEN 'connected_to_owner' THEN 'connected'
    WHEN 'message_taken' THEN 'message_saved'
    WHEN 'delivery_resolved' THEN 'delivery_resolved'
    WHEN 'declined' THEN 'declined'
    WHEN 'blocked' THEN 'blocked'
    WHEN 'caller_hung_up' THEN 'unresolved'
    WHEN 'caller_silent' THEN 'unresolved'
    WHEN 'error_fallback' THEN 'unresolved' END
WHERE last_outcome IS NOT NULL;

ALTER TABLE calls DROP COLUMN outcome, DROP COLUMN message;
ALTER TABLE number_memory DROP COLUMN last_outcome;
