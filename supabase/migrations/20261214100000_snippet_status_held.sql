-- VER-540: status 'Held' for a snippet kept out of Stage 3 by its station's setting (20261214100100).
-- Own file: a new enum value cannot be used in the transaction that adds it.
-- No rollback: Postgres cannot drop an enum value. Unused, it is inert.

SET lock_timeout = '3s';

ALTER TYPE public.processing_status ADD VALUE IF NOT EXISTS 'Held';

RESET lock_timeout;
