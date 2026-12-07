-- Identity plan Task 2 (identity design §3.2): the name index is built from the token
-- tables, so a finished transliteration job (or re-tokenised contact) reloads the worker's
-- directory snapshot without waiting for the 60 s refresh. Same trigger as migration 007.

CREATE TRIGGER name_tokens_directory_changed
  AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON name_tokens
  FOR EACH STATEMENT EXECUTE FUNCTION notify_directory_changed();
CREATE TRIGGER contact_name_tokens_directory_changed
  AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON contact_name_tokens
  FOR EACH STATEMENT EXECUTE FUNCTION notify_directory_changed();
