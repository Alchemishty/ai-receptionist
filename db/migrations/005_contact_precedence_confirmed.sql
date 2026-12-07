-- The owner has answered "company rules vs saved contacts": don't ask again.
ALTER TABLE owner_profile ADD COLUMN contact_precedence_confirmed boolean NOT NULL DEFAULT false;
