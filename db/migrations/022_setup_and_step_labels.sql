-- Web app redesign (redesign spec §6, §9).
-- Onboarding is complete once this is set (by the final step or Use the demo owner); a reload
-- mid-onboarding keeps showing the steps. Reset to demo deletes the profile row.
ALTER TABLE owner_profile ADD COLUMN setup_completed_at timestamptz NULL;

-- A label may name one step of the call. A label with no step is the call's verdict, so labels
-- written before this migration keep their meaning.
ALTER TABLE trace_labels
  ADD COLUMN step_kind text NULL
    CHECK (step_kind IN ('turn', 'screening', 'decision', 'llm_call', 'post_call')),
  ADD COLUMN step_ref text NULL,
  ADD CONSTRAINT trace_labels_step_pair CHECK ((step_kind IS NULL) = (step_ref IS NULL));
CREATE INDEX trace_labels_step_idx ON trace_labels (call_id, step_kind, step_ref, seq);
