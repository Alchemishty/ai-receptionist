-- Plan 3d: shared concurrent-call capacity across typed and voice calls.
-- One row per slot; the cap is enforced by row locks on these rows, never by counting calls.
-- free → reserved (a start or a voice ticket, with a deadline) → active (claimed by the call's
-- runtime) → free. An active slot never lapses by time; only release or the operator's
-- reconciliation frees it.
CREATE TABLE call_slots (
  slot_number smallint PRIMARY KEY CHECK (slot_number >= 1),
  phase text NOT NULL DEFAULT 'free' CHECK (phase IN ('free', 'reserved', 'active')),
  permit_id text UNIQUE,
  transport text CHECK (transport IN ('text_web', 'voice_room')),
  owner_id text,
  reserved_at timestamptz,
  pending_expires_at timestamptz,
  claimed_at timestamptz,
  CONSTRAINT call_slots_phase_fields CHECK (
    (phase = 'free' AND permit_id IS NULL AND transport IS NULL AND owner_id IS NULL
      AND reserved_at IS NULL AND pending_expires_at IS NULL AND claimed_at IS NULL)
    OR (phase = 'reserved' AND permit_id IS NOT NULL AND transport IS NOT NULL
      AND owner_id IS NULL AND reserved_at IS NOT NULL AND pending_expires_at IS NOT NULL
      AND claimed_at IS NULL)
    OR (phase = 'active' AND permit_id IS NOT NULL AND transport IS NOT NULL
      AND owner_id IS NOT NULL AND reserved_at IS NOT NULL AND pending_expires_at IS NOT NULL
      AND claimed_at IS NOT NULL)
  )
);

-- The public demo's two slots; `PostgresCallAdmission.provision` adds rows for a larger cap.
INSERT INTO call_slots (slot_number) VALUES (1), (2);
