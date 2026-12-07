# FPL Coach Bot

The Telegram bot helps Fantasy Premier League managers check player stats, compare fixtures and get lineup or transfer advice for their own squad. It uses saved FPL data, a four-gameweek XGBoost forecast and a squad optimizer.

## Use the Telegram bot

Open [@MyFPLCoachBot](https://t.me/MyFPLCoachBot) in Telegram and send `/start`.

| What you want to do | How to do it |
| --- | --- |
| Import your squad | Send a full official FPL Transfers pitch as a photo or image file. The bot also supports the iPhone Points pitch for lineup advice. Review all 15 slots and correct any unmatched players before confirming. |
| Fix an import or enter a squad manually | Tap **Fix players** to work through unreadable names, or **Edit player** to correct any slot. Use `/select` to pick a squad by position. |
| Pick a lineup or compare a transfer | Tap **Get lineup advice** or use `/confirm` to see the starting XI, bench, captain and vice-captain. Add the bank, free transfers and selling prices through **Transfer details** to compare holding with up to one free move when available. |
| Reopen a squad | If saved squads are enabled, tap **Save squad** after receiving advice. Use `/saved` to reopen or delete your current season’s squad. Review current prices, bank and free transfers if you want transfer advice. |
| Look up a player | Use `/player <name or FPL ID>` for stats and expected points when available. |
| Compare players | Use `/rank season`, `/rank gw [number]`, or `/rank expected` for season points, gameweek points, or projected points. |
| Review fixtures and standings | Use `/fixtures <club>` for the next three gameweeks and `/table` for Premier League standings when the standings feed is available. |
| Read a linked squad | In deployments with manager linking enabled, use `/squad` for your confirmed squad and `/transfer` for advice tied to that exact squad version. |
| Inspect the saved recommendation | `/recommendation` is available to the configured Telegram account. |

A Points screenshot can supply the roster for lineup advice. Transfer comparisons need the bank, free transfers and each player's selling price. Importing a screenshot opens a draft. Confirming the draft returns advice in chat. Managers make transfers in FPL.

## How it works

1. **Collect and archive.** The collector pulls FPL player, club, fixture and match data, checks each capture and archives the raw responses. Supabase PostgreSQL stores the normalized records, while private Supabase Storage keeps the raw archives. The research also uses historical FotMob defensive data for reviewed scoring adjustments.
2. **Choose an eligible forecast.** GitHub Actions schedules capture refresh at **05:00 UTC (10:00 Almaty)**. After the capture is committed, the workflow checks the next deadline and whether earlier results are settled and past the 24-hour cutoff. It calls the forecast workflow only when those checks pass.
3. **Predict and aggregate.** The workflow downloads and verifies the frozen model and its manifest. The model predicts FPL points per player per fixture. The pipeline combines those predictions into gameweek totals across a four-gameweek planning window, including both fixtures in a double gameweek where applicable.
4. **Optimize and verify.** The solver applies squad size, position, club and budget constraints. It chooses the XI, captain, vice-captain and bench. With the required prices and bank, it compares holding with up to one free transfer. The forecast workflow verifies the saved run before publishing its bundle to private Storage.
5. **Serve in Telegram.** The Railway worker verifies each new bundle before switching to it and keeps the previous verified bundle if a refresh fails. The Telegram bot uses that bundle for forecasts and solves advice against the squad the user confirms.

## Model and results

The forecast uses **XGBoost v4**, a gradient-boosted tree model. It combines recent player performance, team and opponent context, home or away venue, and the availability information known at the forecast cutoff. The model was fitted on **2022/23–2024/25** and evaluated with fixed settings on **29,747 player-fixture records from 2025/26**. The recent-five benchmark uses a player’s recent results as a simpler forecast. MAE measures the average absolute error. RMSE gives larger misses more weight. Both are in FPL points per player-fixture, and lower values are better. [Model results](reports/public/model_results.json)

| Forecast | RMSE | MAE |
| --- | ---: | ---: |
| Recent-five benchmark | 2.1182 | 1.0581 |
| Frozen XGBoost v4 | **1.9014** | **0.9604** |

In the separate **2026/27 retrospective replay through GW10**, a virtual manager using a preseason starting squad and XGBoost forecasts from GW2 scored **593 net points**, **30 above** the sum of the archived weekly manager averages (**563**). The replay used no chips or paid transfers. That comparison includes the starting squad and the solver’s decisions, and the archived average includes managers using chips. It’s a useful historical comparison, with related limitations documented in the [research guide](docs/research.md#rolling-squad-replay) and the [replay results](reports/public/squad_results.json).

The standalone **Verify frozen model download** workflow is a manual check for model storage, signed URLs and checksums. Each forecast run already verifies the model it uses. Run the standalone check when replacing the model or changing its storage or access setup.

## Repository guide

| Location | Contents |
| --- | --- |
| [main.py](main.py) · [telegram_bot.py](telegram_bot.py) | Forecast pipeline and Telegram bot entry points |
| [src/](src/) | Reusable collection, forecasting, optimization, storage and Telegram modules |
| [scripts/](scripts/) | Operator commands, Telegram helpers and forecast release tools |
| [supabase/](supabase/) · [config/](config/) | Database migrations, grants and runtime configuration |
| [.github/workflows/](.github/workflows/) · [Dockerfile.telegram](Dockerfile.telegram) | Scheduled refresh and forecasting, plus the Railway worker image |
| [tests/](tests/) | Automated checks for the public code |
| [docs/](docs/) | [Capture setup](docs/staging_capture_refresh.md), [collection](docs/fpl_collection_learning.md), [scoring rules](docs/fpl_rules.md) and [research results](docs/research.md) |
| [notebooks/](notebooks/) · [reports/public/](reports/public/) · [logos/](logos/) | Research notebooks, public result summaries and club emblems used in the analysis |

The public notebooks and result summaries can be explored without the live bot. Setup and evaluation details are in the [research guide](docs/research.md).

## License

Project code is available under the [MIT License](LICENSE). Third-party data and assets retain their own terms. FPL Coach Bot is independent of Fantasy Premier League and the Premier League.
