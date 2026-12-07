-- A call the agent handled without a message (the caller gave nothing worth passing on)
-- ends `resolved` (owner, 2026-11-19). Widen both resolution checks; no rows change.
ALTER TABLE calls DROP CONSTRAINT calls_resolution_check;
ALTER TABLE calls ADD CONSTRAINT calls_resolution_check CHECK (resolution IN (
    'connected', 'message_saved', 'delivery_resolved', 'resolved', 'declined', 'blocked',
    'unresolved'));

ALTER TABLE number_memory DROP CONSTRAINT number_memory_last_resolution_check;
ALTER TABLE number_memory ADD CONSTRAINT number_memory_last_resolution_check CHECK (
    last_resolution IN ('connected', 'message_saved', 'delivery_resolved', 'resolved',
    'declined', 'blocked', 'unresolved'));
