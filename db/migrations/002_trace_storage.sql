-- Trace storage (Plan 1b): every LLM call's input and output, spans, and pass/fail labels.
CREATE TABLE llm_calls (
  llm_call_id text PRIMARY KEY,
  call_id text REFERENCES calls ON DELETE CASCADE,
  role text NOT NULL,
  model text NOT NULL,
  prompt_version text NOT NULL,
  config_version text,
  system_text text NOT NULL,
  messages jsonb NOT NULL,
  output jsonb,
  result text NOT NULL CHECK (result IN ('ok', 'timeout', 'refusal', 'invalid_output', 'error', 'cancelled')),
  stop_reason text,
  latency_ms integer NOT NULL,
  first_token_ms integer,
  tokens_in integer NOT NULL,
  tokens_out integer NOT NULL,
  cache_read_tokens integer NOT NULL,
  fallback_used boolean NOT NULL,
  started_at timestamptz NOT NULL,
  seq bigserial NOT NULL
);
CREATE INDEX llm_calls_call_idx ON llm_calls (call_id, seq);

CREATE TABLE spans (
  span_id text PRIMARY KEY,
  call_id text,
  parent_span_id text,
  name text NOT NULL,
  attributes jsonb NOT NULL DEFAULT '{}',
  started_at timestamptz NOT NULL,
  ended_at timestamptz,
  error text
);
CREATE INDEX spans_call_idx ON spans (call_id, started_at);

CREATE TABLE trace_labels (
  label_id text PRIMARY KEY,
  call_id text NOT NULL REFERENCES calls ON DELETE CASCADE,
  verdict text NOT NULL CHECK (verdict IN ('pass', 'fail')),
  note text NOT NULL DEFAULT '',
  labeller text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  seq bigserial NOT NULL
);
CREATE INDEX trace_labels_call_idx ON trace_labels (call_id, seq);
