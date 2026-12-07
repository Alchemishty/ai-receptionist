from pathlib import Path

MIGRATIONS = Path(__file__).resolve().parents[3] / "db" / "migrations"


def test_migration_files_sort_in_intended_order() -> None:
    """Fails if a migration's name sorts out of its intended place (X7): the runner applies
    `sorted(*.sql)`, so a stray `007A_` or `10_` would run before the migration it needs."""
    assert [path.name for path in sorted(MIGRATIONS.glob("*.sql"))] == [
        "001_core_schema.sql",
        "002_trace_storage.sql",
        "003_drop_llm_usage.sql",
        "004_contact_precedence.sql",
        "005_contact_precedence_confirmed.sql",
        "006_idempotent_call_writes.sql",
        "007_directory_notify.sql",
        "007a_name_token_notify.sql",
        "007b_decision_weak_signals.sql",
        "008_owner_mode_normal.sql",
        "009_delivery_faq.sql",
        "010_org_entities.sql",
        "010b_org_constraints.sql",
        "011_saved_message.sql",
        "012_notices_grants.sql",
        "013_drop_outcome.sql",
        "013a_notice_response_reply.sql",
        "014_review_application.sql",
        "015_job_leases.sql",
        "016_post_call_idempotency.sql",
        "017_owner_rings_worker_status.sql",
        "018_call_entry_point.sql",
        "019_ui_changed.sql",
        "020_owner_pages.sql",
        "021_public_demo.sql",
        "022_setup_and_step_labels.sql",
        "023_eval_scores.sql",
        "024_four_outcomes.sql",
        "025_targeted_rules.sql",
        "026_resolved_resolution.sql",
    ]
