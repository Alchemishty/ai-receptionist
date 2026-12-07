-- Notification levels no longer exist; preserve the notices and their message content.
ALTER TABLE owner_notices DROP COLUMN level;
UPDATE calls SET saved_message = saved_message - 'level'
WHERE saved_message IS NOT NULL AND saved_message ? 'level';
