CREATE TABLE web_rate_limits (
    user_id uuid NOT NULL REFERENCES users ON DELETE CASCADE,
    scope text NOT NULL CHECK (scope IN ('login', 'api')),
    hits integer NOT NULL CHECK (hits > 0),
    expires_at timestamptz NOT NULL,
    PRIMARY KEY (user_id, scope)
);

CREATE INDEX web_rate_limits_expiry_idx ON web_rate_limits (expires_at);
