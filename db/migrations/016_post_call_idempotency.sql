-- Small fixes Task 3: post-call runs at least once. The analysis is checkpointed per call
-- (reused while its prompt version is current), and each call is counted in number memory
-- once. No backfill: existing call_count values are left as they are (deferred D6).
ALTER TABLE calls ADD COLUMN post_call_analysis jsonb;
ALTER TABLE calls ADD COLUMN post_call_prompt_version text;
CREATE TABLE number_memory_calls (
  call_id text PRIMARY KEY,
  number_e164 text NOT NULL,
  recorded_at timestamptz NOT NULL DEFAULT now()
);
