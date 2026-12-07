-- Triage Task 7: the message saved during the call by `save_message` (spec §7.5, §9), separate
-- from post-call's `calls.message` until Task 10 removes that.
ALTER TABLE calls ADD COLUMN saved_message jsonb;
