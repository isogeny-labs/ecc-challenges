-- Key scopes (security review 2026-12, finding 1).
-- 'worker': register runs, upload, heartbeat, read the account.
-- 'account': all of the above, plus create and revoke keys.
-- Keys that exist before this migration keep every right they had, so they
-- become 'account'; the service issues 'worker' keys unless asked otherwise.
ALTER TABLE ecc_public.api_keys
  ADD COLUMN IF NOT EXISTS scope text NOT NULL DEFAULT 'account'
  CHECK (scope IN ('worker','account'));
