# FPL Coach Bot

The Telegram bot helps Fantasy Premier League managers check player stats, compare fixtures and get lineup or transfer advice for their own squad. It uses saved FPL data, a four-gameweek XGBoost forecast and a squad optimizer.

## Use the Telegram bot

Open [@MyFPLCoachBot](https://t.me/MyFPLCoachBot) in Telegram and send `/start`.

| What you want to do | How to do it |
| --- | --- |
| Import your squad | Send a full official FPL Transfers pitch as a photo or image file. The bot also supports the iPhone Points pitch for lineup advice. Review all 15 slots and correct any unmatched players before confirming. |
| Fix an import | Use `/edit` to correct a player. Use `/budget`, `/free_transfers` and `/sell` to correct the amounts needed for transfer advice. |
| Pick a lineup or compare a transfer | Use `/confirm` to get the starting XI, bench, captain and vice-captain. With confirmed financial inputs and a free transfer, the bot compares holding with up to one free move. |
| Look up a player | Use `/player <name or FPL ID>` for stats and expected points when available. |
| Compare players | Use `/rank season`, `/rank gw [number]`, or `/rank expected` for season points, gameweek points, or projected points. |
| Review fixtures and standings | Use `/fixtures <club>` for the next three gameweeks and `/table` for Premier League standings. |
| Read a linked squad | In deployments with manager linking enabled, use `/squad` for your confirmed squad and `/transfer` for advice tied to that exact squad version. |
| Inspect the saved recommendation | `/recommendation` is available to the configured Telegram account. |

A Points screenshot can supply the roster for lineup advice. Transfer comparisons need the bank, free transfers and each player's selling price. Importing a screenshot opens a draft. Confirming the draft returns advice in chat. Managers make transfers in FPL.

## How it works

1. **Collect and archive.** The collection code pulls FPL player, club, fixture and match data, validates each capture and archives raw responses. The research also uses additional historical FotMob defensive data.
2. **Store and restore.** Supabase PostgreSQL stores normalized season data and confirmed manager state. Private Supabase Storage holds capture archives, the frozen model and verified forecast bundles.
3. **Forecast.** A checksum-pinned XGBoost model projects points across four gameweeks. The pipeline applies a history cutoff and verifies the saved run before publication.
4. **Optimize.** The solver applies squad size, position, club and budget rules. It uses the forecast to select the XI, captain and bench, and to compare a transfer with holding when the required values are known.
5. **Update and serve.** GitHub Actions schedules capture refresh at 05:00 UTC (10:00 Almaty) and calls the forecast workflow when it finds an eligible target gameweek. The Railway polling worker verifies each new release before serving it and retains its previous verified bundle when a refresh fails.

## Repository guide

| Location | Contents |
| --- | --- |
| [telegram_bot.py](telegram_bot.py) | Telegram command routing, screenshot import and draft confirmation |
| [src/](src/) · [scripts/](scripts/) | Collection, forecasting, optimization, Telegram helpers and release tools |
| [supabase/](supabase/) · [config/](config/) | Database migrations, grants and runtime configuration |
| [.github/workflows/](.github/workflows/) · [Dockerfile.telegram](Dockerfile.telegram) | Scheduled refresh and forecasting, plus the Railway worker image |
| [tests/](tests/) | Automated checks for the public code |
| [docs/](docs/) | [Capture setup](docs/staging_capture_refresh.md), [collection](docs/fpl_collection_learning.md), [scoring rules](docs/fpl_rules.md) and [research results](docs/research.md) |
| [notebooks/](notebooks/) · [reports/public/](reports/public/) · [logos/](logos/) | Research notebooks, public result summaries and club emblems used in the analysis |

The public notebooks and result summaries can be explored without the live bot. Setup and evaluation details are in the [research guide](docs/research.md).

## License

Project code is available under the [MIT License](LICENSE). Third-party data and assets retain their own terms. FPL Coach Bot is independent of Fantasy Premier League and the Premier League.
