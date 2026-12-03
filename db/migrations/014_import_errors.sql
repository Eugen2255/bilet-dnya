-- Failed imports are recorded too, so the operator can see why a file was not accepted.
ALTER TABLE operation_errors DROP CONSTRAINT operation_errors_provider_check;
ALTER TABLE operation_errors ADD CONSTRAINT operation_errors_provider_check
    CHECK (provider IN ('model', 'telegram', 'import'));
