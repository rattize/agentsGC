-- Bind browser sessions to the credential digest that created them.
-- Token rotation in the operator configuration therefore invalidates the
-- corresponding sessions on the next request, as required by docs/SECURITY.md.

ALTER TABLE sessions ADD COLUMN credential_digest TEXT;
