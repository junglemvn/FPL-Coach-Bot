# Save a confirmed Telegram squad

After the bot sends advice, tap **Save squad** to remember your confirmed 15
players. Send `/saved` to open your current season's squad card, then tap **Get
lineup advice** after reviewing the 15 players. If your working draft already
has the same players and remains valid for the current forecast, the bot keeps
its financial details. If it differs, **Replace draft** and **Keep draft** let
you choose on the same card. A newly opened saved draft starts with unknown
finances. Players who are missing, removed, in a different position, or exceed
the club limit are flagged for repair. Use **Transfer details** to enter
current values when needed. **Delete saved squad** requires confirmation on the
same card and keeps any open draft.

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
   **Save squad** and confirm the bot acknowledges it. Use `/saved` while the
   same squad is open. It should open directly and keep entered financial
   details. The advice should arrive only when you tap **Get lineup advice**.
2. With a different draft open, use `/saved` and choose **Keep draft**. Confirm
   the working draft is still there. Open `/saved` again and choose **Replace
   draft**. The same message should update with the saved players, and the
   replacement should have unknown bank, free transfers and prices.
3. Restart the staging bot and verify `/saved` can still reopen the same squad.
   A second account should see its own saved squad or an empty state. From the
   first account, delete with confirmation and verify `/saved` is empty.

To disable the feature, remove the saved-squad variable from the Railway bot
service and deploy the change. That disables the menu and saved-squad calls
without deleting existing saved entries.
