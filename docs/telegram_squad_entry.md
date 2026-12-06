# Squad entry and saved squads

## First release

Both entry paths use the same temporary squad and verified advice helper.

- A screenshot keeps the names it matched. **Fix N players** goes straight to the
  first unresolved slot and advances after each choice. **Edit player** opens any
  slot. The preview shows how many of the 15 names are ready.
- `/select` lets a manager use the same editor without a screenshot. Start with
  two goalkeepers, then pick five defenders, five midfielders, and three
  forwards. Search filters by position and shows the club with each result.
- Confirming a valid squad can produce lineup advice before financial details
  are available. **Transfer details** lets the manager enter bank and free
  transfers and select a player to enter only their selling price. The preview
  shows how many prices are known. Prices are not copied to replacement players.
- The editor is private to the sender and only one draft is active. Buttons from
  an old draft or screen cannot modify a newer draft. The current draft is held
  in memory and the user can confirm again after editing it.

### Staging smoke test

1. Privately upload a supported screenshot with two deliberately unreadable
   names. Use **Fix 2 players**, complete the two slots, verify the other 13
   stayed in place, and request lineup advice. Try a button from an old screen
   and verify it cannot change the current roster.
2. Start `/select` without a draft and fill the squad by position. Verify that a
   duplicate and a fourth player from the same club cannot be added. Confirm and
   check that the recommendation does not rely on unknown selling prices.
3. Use **Transfer details** to add a bank and free transfer count, including zero,
   and to set a price by tapping a player. Update a different slot and verify that
   existing prices stay intact. Try a price reply from a superseded prompt.

Measure time to first recommendation, the number of already-correct players
re-entered, and whether users can recover a failed screenshot without slash
commands. A good initial pilot is 10 managers, with a valid screenshot, a partly
readable one, and manual entry represented across the group.

## Follow-up: save and reopen a squad

After advice, offer **Save squad** as an explicit choice. On return, offer **Use
saved squad** and let the manager review it against the current roster before
confirmation. Provide **Delete saved squad** in the same flow. Start with one
record per Telegram user and season, containing only the confirmed player IDs,
an update timestamp and a revision. Keep screenshots, bank, free transfers and
selling prices out of the first saved version. Reconfirm current financial
details before giving transfer advice.

Put storage behind a separate restricted database role with owner-scoped save,
load and delete operations. Keep this separate from the activity writer. Verify
replacement, delete, and access between two independent Telegram users in staging.
Also verify that a saved squad survives a bot restart, that missing or changed
players are flagged for review, and that a database outage leaves manual entry
and screenshot advice usable.
