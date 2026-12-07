-- IDs only: tabs refetch rows through the Brain API, never through notifications.
CREATE FUNCTION notify_ui_changed() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  changed_row jsonb;
BEGIN
  IF TG_OP = 'DELETE' THEN
    changed_row := to_jsonb(OLD);
  ELSE
    changed_row := to_jsonb(NEW);
  END IF;
  PERFORM pg_notify('ui_changed', json_build_object(
    'table', TG_TABLE_NAME,
    'op', TG_OP,
    'id', changed_row ->> TG_ARGV[0],
    'call_id', CASE WHEN TG_NARGS > 1 THEN changed_row ->> TG_ARGV[1] ELSE NULL END
  )::text);
  RETURN NULL;
END;
$$;

CREATE TRIGGER calls_ui_changed AFTER INSERT OR UPDATE OR DELETE ON calls
  FOR EACH ROW EXECUTE FUNCTION notify_ui_changed('call_id', 'call_id');
CREATE TRIGGER call_turns_ui_changed AFTER INSERT OR UPDATE OR DELETE ON call_turns
  FOR EACH ROW EXECUTE FUNCTION notify_ui_changed('seq', 'call_id');
CREATE TRIGGER decisions_ui_changed AFTER INSERT OR UPDATE OR DELETE ON decisions
  FOR EACH ROW EXECUTE FUNCTION notify_ui_changed('seq', 'call_id');
CREATE TRIGGER owner_notices_ui_changed AFTER INSERT OR UPDATE OR DELETE ON owner_notices
  FOR EACH ROW EXECUTE FUNCTION notify_ui_changed('notice_id', 'call_id');
CREATE TRIGGER review_items_ui_changed AFTER INSERT OR UPDATE OR DELETE ON review_items
  FOR EACH ROW EXECUTE FUNCTION notify_ui_changed('review_id', 'call_id');
CREATE TRIGGER rules_ui_changed AFTER INSERT OR UPDATE OR DELETE ON rules
  FOR EACH ROW EXECUTE FUNCTION notify_ui_changed('rule_id', 'origin_call_id');
CREATE TRIGGER owner_rings_ui_changed AFTER INSERT OR UPDATE OR DELETE ON owner_rings
  FOR EACH ROW EXECUTE FUNCTION notify_ui_changed('ring_id', 'call_id');
CREATE TRIGGER owner_profile_ui_changed AFTER INSERT OR UPDATE OR DELETE ON owner_profile
  FOR EACH ROW EXECUTE FUNCTION notify_ui_changed('id');
CREATE TRIGGER number_memory_ui_changed AFTER INSERT OR UPDATE OR DELETE ON number_memory
  FOR EACH ROW EXECUTE FUNCTION notify_ui_changed('number_e164');

CREATE FUNCTION notify_owner_answer() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  PERFORM pg_notify('owner_answer', NEW.ring_id);
  RETURN NULL;
END;
$$;
CREATE TRIGGER owner_ring_answered AFTER UPDATE OF status ON owner_rings
  FOR EACH ROW WHEN (OLD.status = 'ringing' AND NEW.status IN ('accepted', 'declined'))
  EXECUTE FUNCTION notify_owner_answer();
