# Telegram activity metrics

Tracking starts when the bot runs with `FPL_TELEGRAM_ACTIVITY_DATABASE_URL` set.
Each person who sends a private message or uses a private bot button gets one
row. The row stores the Telegram user ID, the first and latest recorded activity,
and the first time Telegram accepted a screenshot recommendation reply. This
last timestamp records delivery to Telegram, which does not tell us if the
person read the advice. Group activity and bot accounts are excluded. The table
stores no usernames, chat messages, or screenshots.

## Enable tracking

1. In the bot's Supabase database, apply
   `supabase/migrations/20261205000100_add_telegram_activity.sql` through the
   project's migration process. As the database owner, run
   `config/fpl_telegram_activity_writer.sql`.
2. Set a password for `fpl_telegram_activity_writer`. From an owner's `psql`
   session, `\password fpl_telegram_activity_writer` prompts for it without
   putting it in the command. Use that login in the connection URL for the bot.
   Use a TLS connection and the session pooler if the service requires IPv4.
   See [Supabase connection instructions](https://supabase.com/docs/guides/database/connecting-to-postgres).
3. In the Railway bot service, set the URL as the secret
   `FPL_TELEGRAM_ACTIVITY_DATABASE_URL`, then deploy the code. The role can call
   the activity function but has no access to the underlying rows or report.

## Read the counts

Run `config/fpl_telegram_activity_metrics.sql` as the activity table owner in
Supabase. It returns unique users since tracking began, users within the last
168 hours, and unique users who received screenshot advice since tracking began.
There is no backfill. If a write fails, the bot can still respond and logs only
the failure type. Counts can understate usage during an outage.

To smoke test in staging, record the aggregate counts, send `/start` twice
from a fresh private account, then upload and confirm a valid squad screenshot.
The two `/start` calls should add one unique and one active user. A successful
recommendation should add one advice recipient. Confirming again should leave
the recipient count unchanged. Use an unused account so previous tests do not
affect the before-and-after comparison.
