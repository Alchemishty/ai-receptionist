-- Durable owner handoffs and voice worker presence (web design §4.4–4.5).
CREATE TABLE owner_rings (
  ring_id text PRIMARY KEY,
  call_id text NOT NULL REFERENCES calls ON DELETE CASCADE,
  attempt integer NOT NULL,
  card jsonb NOT NULL,
  status text NOT NULL CHECK (status IN ('ringing', 'accepted', 'declined', 'cancelled')),
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  answered_at timestamptz,
  delivered_at timestamptz
);
CREATE INDEX owner_rings_status_idx ON owner_rings (status);

CREATE TABLE worker_status (
  worker_id text PRIMARY KEY,
  agent_name text NOT NULL,
  last_seen_at timestamptz NOT NULL
);
