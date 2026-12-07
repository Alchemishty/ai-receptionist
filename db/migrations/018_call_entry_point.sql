-- Store the originating transport independently of the policy/model configuration.
ALTER TABLE calls ADD COLUMN entry_point text NOT NULL DEFAULT 'text'
  CHECK (entry_point IN ('text', 'text_web', 'voice_console', 'voice_room', 'scripted'));
UPDATE calls SET entry_point = 'voice_console' WHERE config_version LIKE '%+voice-1';
