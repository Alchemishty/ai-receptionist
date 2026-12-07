-- Small fixes Task 1: a review answer is applied in one transaction (core/learning_plan.py).
-- The stored ApplyResult lets a retried or concurrent answer return the first result.
ALTER TABLE review_items ADD COLUMN result jsonb;
-- The latest owner answer for a target replaces the earlier rule; this names the replacement.
ALTER TABLE rules ADD COLUMN replaced_by text NULL REFERENCES rules (rule_id);
