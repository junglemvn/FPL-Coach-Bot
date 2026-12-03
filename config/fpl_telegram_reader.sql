-- Run as the database owner in the bot's target database after the Telegram migration.
BEGIN;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fpl_telegram_reader') THEN
        CREATE ROLE fpl_telegram_reader LOGIN;
    END IF;
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO fpl_telegram_reader', current_database());
END $$;
GRANT USAGE ON SCHEMA fpl_manager_api TO fpl_telegram_reader;
GRANT EXECUTE ON FUNCTION fpl_manager_api.read_telegram_state(bigint, text) TO fpl_telegram_reader;
COMMIT;
