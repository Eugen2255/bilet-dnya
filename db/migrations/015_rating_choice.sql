-- The latest applied /rating command. A command retried after a later one, for example after a worker restart,
-- must not undo it.
ALTER TABLE users
    ADD COLUMN rating_choice_at timestamptz,
    ADD COLUMN rating_choice_update_id bigint,
    ADD CONSTRAINT users_rating_choice_complete
        CHECK ((rating_choice_at IS NULL) = (rating_choice_update_id IS NULL));
