-- Core schema (spec §9). Extensions live in `public` so per-schema test runs can share them.
CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public;
CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public;

CREATE TABLE owner_profile (
  id smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),
  display_name text NOT NULL,
  spoken_name text NOT NULL,
  pronoun_subject text NOT NULL,
  pronoun_object text NOT NULL,
  assistant_name text NOT NULL,
  mode text NOT NULL CHECK (mode IN ('available', 'busy', 'dnd')),
  delivery_instructions text NOT NULL DEFAULT '',
  updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE contacts (
  contact_id text PRIMARY KEY,
  display_name text NOT NULL,
  aliases text[] NOT NULL DEFAULT '{}',
  spoken_form_override text,
  relationship text,
  tags text[] NOT NULL DEFAULT '{}',
  is_vip boolean NOT NULL DEFAULT false,
  notes text,
  call_frequency integer NOT NULL DEFAULT 0,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE contact_phones (
  number_e164 text PRIMARY KEY CHECK (number_e164 ~ '^\+[1-9][0-9]{6,14}$'),
  contact_id text NOT NULL REFERENCES contacts ON DELETE CASCADE,
  label text,
  source text NOT NULL CHECK (source IN ('import', 'learned'))
);

CREATE TABLE name_tokens (
  token text PRIMARY KEY,
  is_name boolean NOT NULL,
  devanagari text,
  spoken_form text NOT NULL,
  phonetic_key text NOT NULL,
  source text NOT NULL CHECK (source IN ('llm', 'owner', 'eval_fix', 'romanised_fallback')),
  verified boolean NOT NULL DEFAULT false
);
CREATE INDEX name_tokens_devanagari_idx ON name_tokens (devanagari);

CREATE TABLE contact_name_tokens (
  contact_id text NOT NULL REFERENCES contacts ON DELETE CASCADE,
  position integer NOT NULL,
  token text NOT NULL,
  phonetic_key text NOT NULL,
  is_alias boolean NOT NULL DEFAULT false,
  PRIMARY KEY (contact_id, position)
);
CREATE INDEX contact_name_tokens_key_idx ON contact_name_tokens (phonetic_key);
CREATE INDEX contact_name_tokens_trgm_idx ON contact_name_tokens USING gin (token gin_trgm_ops);

CREATE TABLE rules (
  rule_id text PRIMARY KEY,
  scope text NOT NULL CHECK (scope IN ('global', 'contact', 'number', 'org')),
  target text,
  action text NOT NULL CHECK (action IN ('put_through', 'take_message', 'block', 'decline', 'custom')),
  instruction text NOT NULL DEFAULT '',
  status text NOT NULL CHECK (status IN ('proposed', 'active', 'disabled')),
  source text NOT NULL,
  origin_call_id text,
  version integer NOT NULL DEFAULT 1,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CHECK (scope = 'global' OR target IS NOT NULL)
);
CREATE INDEX rules_scope_target_idx ON rules (scope, target) WHERE status = 'active';

CREATE TABLE orgs (
  org_id text PRIMARY KEY,
  name text NOT NULL UNIQUE,
  aliases text[] NOT NULL DEFAULT '{}',
  linked_numbers text[] NOT NULL DEFAULT '{}'
);

CREATE TABLE number_memory (
  number_e164 text PRIMARY KEY,
  first_seen_at timestamptz NOT NULL DEFAULT now(),
  last_seen_at timestamptz NOT NULL DEFAULT now(),
  call_count integer NOT NULL DEFAULT 0,
  identity_claims text[] NOT NULL DEFAULT '{}',
  org_name text,
  last_outcome text,
  has_pending_message boolean NOT NULL DEFAULT false,
  embedding public.vector(1024)
);

CREATE TABLE calls (
  call_id text PRIMARY KEY,
  number_e164 text,
  raw_number text NOT NULL,
  contact_id text,
  config_version text NOT NULL,
  started_at timestamptz NOT NULL,
  ended_at timestamptz,
  outcome text,
  category text,
  summary_line text,
  summary text,
  entities jsonb,
  message jsonb,
  cost_usd numeric(10, 6),
  trace_id text
);
CREATE INDEX calls_started_idx ON calls (started_at DESC);

CREATE TABLE call_events (
  event_id text PRIMARY KEY,
  call_id text NOT NULL REFERENCES calls ON DELETE CASCADE,
  kind text NOT NULL,
  payload jsonb NOT NULL,
  occurred_at timestamptz,
  seq bigserial NOT NULL
);
CREATE INDEX call_events_call_idx ON call_events (call_id, seq);

CREATE TABLE call_turns (
  seq bigserial PRIMARY KEY,
  call_id text NOT NULL REFERENCES calls ON DELETE CASCADE,
  turn_index integer NOT NULL,
  speaker text NOT NULL CHECK (speaker IN ('caller', 'agent')),
  text text NOT NULL,
  language text NOT NULL,
  was_interrupted boolean NOT NULL,
  latency_ms jsonb NOT NULL DEFAULT '{}'
);

CREATE TABLE decisions (
  seq bigserial PRIMARY KEY,
  call_id text NOT NULL REFERENCES calls ON DELETE CASCADE,
  turn_index integer NOT NULL,
  goal text NOT NULL,
  say_hint text NOT NULL,
  rules_fired text[] NOT NULL,
  identity_status text NOT NULL,
  verification text NOT NULL,
  risk_score double precision NOT NULL,
  risk_flags text[] NOT NULL,
  purpose text,
  purpose_confidence double precision
);

CREATE TABLE llm_usage (
  seq bigserial PRIMARY KEY,
  call_id text NOT NULL REFERENCES calls ON DELETE CASCADE,
  role text NOT NULL,
  model text NOT NULL,
  tokens_in integer NOT NULL,
  tokens_out integer NOT NULL,
  cache_read_tokens integer NOT NULL
);

CREATE TABLE review_items (
  review_id text PRIMARY KEY,
  call_id text NOT NULL REFERENCES calls ON DELETE CASCADE,
  question text NOT NULL,
  options text[] NOT NULL,
  context jsonb NOT NULL DEFAULT '{}',
  status text NOT NULL CHECK (status IN ('open', 'answered', 'applied', 'dismissed')),
  answer jsonb,
  created_at timestamptz NOT NULL DEFAULT now(),
  answered_at timestamptz
);

CREATE TABLE pronunciation_entries (
  entry_id text PRIMARY KEY,
  token text REFERENCES name_tokens ON DELETE CASCADE,
  free_text text,
  spoken_form text NOT NULL,
  is_synced boolean NOT NULL DEFAULT false,
  CHECK (token IS NOT NULL OR free_text IS NOT NULL)
);

CREATE TABLE jobs (
  job_id text PRIMARY KEY,
  kind text NOT NULL CHECK (kind IN ('post_call', 'transliterate')),
  payload jsonb NOT NULL,
  status text NOT NULL CHECK (status IN ('queued', 'running', 'done', 'retrying', 'dead')),
  attempts integer NOT NULL DEFAULT 0,
  available_at timestamptz NOT NULL DEFAULT now(),
  last_error text,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX jobs_claimable_idx ON jobs (available_at) WHERE status IN ('queued', 'retrying');
