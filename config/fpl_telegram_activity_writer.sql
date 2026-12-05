-- Run as the database owner in the bot's target database after the activity migration.
-- Set the writer password separately.
BEGIN;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'fpl_telegram_activity_writer') THEN
        CREATE ROLE fpl_telegram_activity_writer LOGIN;
    END IF;
    EXECUTE pg_catalog.format(
        'GRANT CONNECT ON DATABASE %I TO fpl_telegram_activity_writer',
        pg_catalog.current_database()
    );
END $$;

GRANT USAGE ON SCHEMA fpl_telegram_activity TO fpl_telegram_activity_writer;
GRANT EXECUTE ON FUNCTION fpl_telegram_activity.record_activity(bigint, boolean)
    TO fpl_telegram_activity_writer;

COMMIT;
