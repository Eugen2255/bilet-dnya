-- The deletion ledger this database was paired with. A dump carries it, so restoration can refuse
-- a ledger that does not cover the dump, such as a fresh ledger on a new server.
CREATE TABLE privacy_ledger_binding (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    ledger_id text NOT NULL CHECK (length(ledger_id) BETWEEN 1 AND 64),
    bound_at timestamptz NOT NULL DEFAULT now()
);
