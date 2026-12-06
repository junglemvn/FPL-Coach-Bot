# Save a confirmed Telegram squad

After the bot sends advice, tap **Save squad** to remember your confirmed 15
players. Send `/saved` to reopen your current season's squad or delete it.
Loading a saved squad opens a new draft for review. It does not confirm the
lineup or replace a working draft without a choice. Players missing from the
current roster, removed players, position changes and excess players from one
club are flagged for repair. Bank, free transfers and selling prices start
unknown. Use **Transfer details** to supply current values when needed.

The store keeps a Telegram user ID, season, 15 player IDs and an update time.
It saves the user's confirmed squad even if the advice proposes a transfer.
There is one saved squad per user per season. Saving again replaces that
season's entry. `/saved` shows and deletes only the current season's entry.
The database is optional. When disabled or unavailable, users can still get
advice with `/select` and screenshots.

## Staging setup

1. Apply `supabase/migrations/20261206000100_add_telegram_saved_squads.sql` in
   the staging project through the existing migration process. Check before
   applying it again if it was run manually. As database owner, run
   `config/fpl_telegram_squad_store.sql` after the migration.
2. Set a password for `fpl_telegram_squad_store` using the owner's interactive
   `psql` command `\password fpl_telegram_squad_store`, if the login does not yet
   have a password. Use the **staging** Supabase **Connect → Session pooler**
   hostname and project reference. Build the connection URL with the writer's
   password, URL-encoding its reserved characters if needed:

   ```text
   postgresql://fpl_telegram_squad_store.PROJECT_REF:STORE_PASSWORD@POOLER_HOST:5432/postgres?sslmode=require
   ```

3. In GitHub, add `FPL_TELEGRAM_SQUAD_DATABASE_URL` as an environment secret
   under **Settings → Environments → fpl-staging**. With the workflow on `main`,
   run **Actions → Staging Telegram saved squad check** on `main`. The check
   uses a synthetic account and rolls back all changes. Expect `Staging saved
   squad check passed. Synthetic writes rolled back.`
4. On the staging Telegram service in Railway, add the same connection URL as
   a sealed variable named `FPL_TELEGRAM_SQUAD_DATABASE_URL`, then deploy the
   staged changes. Keep activity, linked-manager and forecast secrets in their
   existing variables. Check the deployed revision and bot username in logs.

## Telegram smoke test

1. From a private chat, enter or upload a valid squad and receive advice. Tap
   **Save squad** and confirm the bot acknowledges it. Use `/saved` and reopen
   it. The same 15 player IDs should appear and financial inputs should be
   unknown. Advice should appear only after a new confirmation.
2. With a different draft open, initiate saved-squad loading and cancel it.
   Confirm the working draft is still there. Try the expired replacement button.
3. Restart the staging bot and verify `/saved` can still reopen the same squad.
   A second account should see its own saved squad or an empty state. From the
   first account, delete with confirmation and verify `/saved` is empty.

To disable the feature, remove the saved-squad variable from the Railway bot
service and deploy the change. That disables the menu and saved-squad calls
without deleting existing saved entries.
