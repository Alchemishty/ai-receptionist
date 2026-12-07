-- Runtime plan Task 11 (runtime design §8): tell the worker's directory snapshot to reload.
-- One notification per statement, and Postgres folds identical notifications within a
-- transaction into one, so a bulk import in one transaction notifies once. Listeners
-- coalesce the rest (snapshot_coalesce_ms).

CREATE FUNCTION notify_directory_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  PERFORM pg_notify('directory_changed', '');
  RETURN NULL;
END;
$$;

CREATE TRIGGER contacts_directory_changed
  AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON contacts
  FOR EACH STATEMENT EXECUTE FUNCTION notify_directory_changed();
CREATE TRIGGER contact_phones_directory_changed
  AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON contact_phones
  FOR EACH STATEMENT EXECUTE FUNCTION notify_directory_changed();
CREATE TRIGGER rules_directory_changed
  AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON rules
  FOR EACH STATEMENT EXECUTE FUNCTION notify_directory_changed();
CREATE TRIGGER owner_profile_directory_changed
  AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON owner_profile
  FOR EACH STATEMENT EXECUTE FUNCTION notify_directory_changed();
CREATE TRIGGER orgs_directory_changed
  AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON orgs
  FOR EACH STATEMENT EXECUTE FUNCTION notify_directory_changed();
