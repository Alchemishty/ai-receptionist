-- Triage Task 2: the owner's shareable delivery FAQ (spec §7.5 Delivery, §9; Decision 10).
ALTER TABLE owner_profile ADD COLUMN delivery_faq text NOT NULL DEFAULT '';
