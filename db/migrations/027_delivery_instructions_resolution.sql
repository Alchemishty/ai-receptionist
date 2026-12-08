ALTER TABLE calls DROP CONSTRAINT calls_resolution_check;
ALTER TABLE calls ADD CONSTRAINT calls_resolution_check CHECK (resolution IN (
    'connected', 'message_saved', 'delivery_resolved', 'delivery_instructions_given', 'resolved', 'declined', 'blocked',
    'unresolved'));

ALTER TABLE number_memory DROP CONSTRAINT number_memory_last_resolution_check;
ALTER TABLE number_memory ADD CONSTRAINT number_memory_last_resolution_check CHECK (
    last_resolution IN ('connected', 'message_saved', 'delivery_resolved', 'delivery_instructions_given', 'resolved',
    'declined', 'blocked', 'unresolved'));
