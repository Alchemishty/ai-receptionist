-- Eval scores table (Plan 4).
-- Stores the results of eval checks for each call. Upserts on (call_id, check_name).
CREATE TABLE eval_scores (
  score_id text PRIMARY KEY,
  call_id text NOT NULL REFERENCES calls(call_id),
  check_name text NOT NULL,
  verdict text NOT NULL CHECK (verdict IN ('pass', 'fail', 'skipped')),
  detail text NOT NULL DEFAULT '',
  scored_at timestamptz NOT NULL,
  seq bigserial,
  UNIQUE (call_id, check_name)
);
CREATE INDEX eval_scores_call_idx ON eval_scores (call_id, check_name);
