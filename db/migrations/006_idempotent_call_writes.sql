-- Runtime plan Task 6 (runtime design §7.4, §13): idempotent call writes and the split outcome.
-- call_events.event_id and llm_calls.llm_call_id are already primary keys (001, 002).

-- The phase's outcome, split in two. calls.outcome stays, filled by legacy_outcome().
ALTER TABLE calls
  ADD COLUMN resolution text CHECK (resolution IN (
    'connected', 'message_saved', 'delivery_resolved', 'declined', 'blocked', 'unresolved')),
  ADD COLUMN ended_by text CHECK (ended_by IN (
    'agent', 'caller_hung_up', 'caller_silent', 'error')),
  -- False for a blocked number's attempt: never answered (the call log's "Blocked" filter).
  ADD COLUMN was_answered boolean NOT NULL DEFAULT true;

-- Per-call write counters, distinct from the global seq keys. Caller and agent turns share
-- turn_index, so turns need their own counter.
ALTER TABLE call_turns ADD COLUMN turn_seq integer;
ALTER TABLE decisions ADD COLUMN decision_seq integer;

UPDATE call_turns AS t SET turn_seq = numbered.n
FROM (
  SELECT seq, row_number() OVER (PARTITION BY call_id ORDER BY seq) AS n FROM call_turns
) AS numbered
WHERE t.seq = numbered.seq;

UPDATE decisions AS d SET decision_seq = numbered.n
FROM (
  SELECT seq, row_number() OVER (PARTITION BY call_id ORDER BY seq) AS n FROM decisions
) AS numbered
WHERE d.seq = numbered.seq;

ALTER TABLE call_turns ALTER COLUMN turn_seq SET NOT NULL;
ALTER TABLE decisions ALTER COLUMN decision_seq SET NOT NULL;

CREATE UNIQUE INDEX call_turns_call_turn_seq_key ON call_turns (call_id, turn_seq);
CREATE UNIQUE INDEX decisions_call_decision_seq_key ON decisions (call_id, decision_seq);
