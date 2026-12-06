-- Run as the database owner in the bot's target database after the saved-squad migration.
-- Set the squad-store password separately.
BEGIN;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'fpl_telegram_squad_store') THEN
        CREATE ROLE fpl_telegram_squad_store LOGIN;
    END IF;
    EXECUTE pg_catalog.format(
        'GRANT CONNECT ON DATABASE %I TO fpl_telegram_squad_store',
        pg_catalog.current_database()
    );
END $$;

GRANT USAGE ON SCHEMA fpl_telegram_squads TO fpl_telegram_squad_store;
GRANT EXECUTE ON FUNCTION fpl_telegram_squads.save_squad(bigint, text, integer[]),
    fpl_telegram_squads.load_squad(bigint, text),
    fpl_telegram_squads.delete_squad(bigint, text)
    TO fpl_telegram_squad_store;

COMMIT;
