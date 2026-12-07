-- Triage Task 9 (spec §7.5, §9): owner notices, owner declines, the automatic mode step,
-- forward grants, decline holds, and the triage fields of calls and decisions.
CREATE TABLE owner_notices (
  notice_id text PRIMARY KEY,  -- the deterministic notice key, so a retried finish is a no-op
  call_id text REFERENCES calls ON DELETE CASCADE,  -- null for a system notice
  number_e164 text,  -- null for a withheld number or a system notice
  level text NOT NULL CHECK (level IN ('priority', 'standard')),
  kind text NOT NULL CHECK (kind IN ('missed_call', 'message', 'error', 'flagged',
                                     'mode_changed', 'mode_suggestion', 'system')),
  text text NOT NULL,
  flags text[] NOT NULL DEFAULT '{}',
  brief jsonb,
  options text[] NOT NULL DEFAULT '{}',
  created_at timestamptz NOT NULL DEFAULT now(),
  seen_at timestamptz,
  superseded_at timestamptz,
  response text CHECK (response IN ('keep', 'revert', 'switch_to_dnd', 'dismiss'))
);
CREATE INDEX owner_notices_pending_idx ON owner_notices (number_e164)
  WHERE seen_at IS NULL AND superseded_at IS NULL;

CREATE TABLE owner_declines (
  call_id text PRIMARY KEY REFERENCES calls ON DELETE CASCADE,
  declined_at timestamptz NOT NULL
);

ALTER TABLE owner_profile
  ADD COLUMN mode_source text NOT NULL DEFAULT 'owner' CHECK (mode_source IN ('owner', 'auto')),
  ADD COLUMN mode_expires_at timestamptz,
  ADD CONSTRAINT owner_profile_auto_mode_expires
    CHECK (mode_source = 'owner' OR mode_expires_at IS NOT NULL);

ALTER TABLE number_memory
  ADD COLUMN forward_grant_expires_at timestamptz,
  ADD COLUMN forward_grant_importance jsonb,
  ADD COLUMN forward_grant_call_id text REFERENCES calls ON DELETE SET NULL,
  ADD COLUMN decline_hold_expires_at timestamptz;

ALTER TABLE calls
  ADD COLUMN importance_score double precision,
  ADD COLUMN importance_reasons jsonb,
  ADD COLUMN relationship text,
  ADD COLUMN need text;

ALTER TABLE decisions
  ADD COLUMN relationship text,
  ADD COLUMN need text,
  ADD COLUMN importance double precision,
  ADD COLUMN mode text,
  ADD COLUMN actions jsonb NOT NULL DEFAULT '[]';

-- A pending-message flag becomes an unseen standard message notice on the number's latest call.
INSERT INTO owner_notices (notice_id, call_id, number_e164, level, kind, text)
SELECT 'legacy:' || m.number_e164,
       (SELECT c.call_id FROM calls c WHERE c.number_e164 = m.number_e164
        ORDER BY c.started_at DESC LIMIT 1),
       m.number_e164, 'standard', 'message',
       'A message from before this update; open the call log'
FROM number_memory m
WHERE m.has_pending_message;

ALTER TABLE number_memory DROP COLUMN has_pending_message;
