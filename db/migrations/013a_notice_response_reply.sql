-- Task 11: preserve the outcome of a response, including a stale auto-mode notice.
ALTER TABLE owner_notices ADD COLUMN response_reply text;
