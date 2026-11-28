ALTER TABLE memberships
    ADD COLUMN telegram_member_at timestamptz,
    ADD COLUMN telegram_member_update_id bigint,
    ADD CONSTRAINT memberships_telegram_member_observation_complete
        CHECK ((telegram_member_at IS NULL) = (telegram_member_update_id IS NULL));
