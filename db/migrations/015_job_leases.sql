-- Small fixes Task 2: a claimed job holds a lease with a fencing token. A running job whose
-- lease expired (its worker crashed) is claimed again; complete/fail must present the token.
ALTER TABLE jobs ADD COLUMN lease_until timestamptz;
ALTER TABLE jobs ADD COLUMN lease_token text;
CREATE INDEX jobs_status_lease_idx ON jobs (status, lease_until);
-- A job already running at upgrade has no lease; give it an expired one so it is reclaimed
-- (its worker may have died before the upgrade).
UPDATE jobs SET lease_until = now() WHERE status = 'running';
