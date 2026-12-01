-- Accounts that sign in through WorkOS AuthKit (OAuth). They have no usable password.
ALTER TABLE user_accounts ADD COLUMN workos_user_id text UNIQUE;
