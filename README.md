# Steady Odds Carry — predicted-predictions-week-01

A conservative live prediction-market bot for the predicted.gg seven-day
race, scored by annualized MPPM with gamma = 10. That variance penalty
rewards steady compounding and punishes lottery tickets, so this entry
does the opposite of gambling: it carries heavy favorites.

## Strategy

- Universe: open binary contracts on predicted.gg, priced from Polymarket's
  public gamma API (predicted.gg itself serves no quotes).
- It buys the favorite side of a contract: primarily prices in the
  0.90–0.965 band, plus a near-certain settlement tier (0.965–0.99,
  sized smaller; never above 0.99)
  resolving within two weeks. Carry comes from time decay toward par and,
  for contracts resolving inside the race, settlement at $1. If the
  universe shrinks, the basket simply stays below its invested target
  rather than loosening the price bands to force size.
- Never opens a contract resolving within 48 hours (binary-jump risk) or
  one under a proposed/disputed resolution.
- Basket of up to 26 names, about 30% of equity invested in total, at most
  ~1.5% of equity per name, with caps on correlated story clusters
  (e.g. several Cuba or Iran contracts count as one bet).
- Trim into strength at 0.985 only when the position was entered cheaply
  (average cost at most 0.97), resolution is still more than three days
  away, and the contract ends by the race deadline; let near-term
  contracts settle, and hold names bought near par instead of selling
  and re-buying them in a churn loop. Cut any position that falls below
  0.80 — the thesis is broken and the tail is not worth carrying.
- Anti-churn: at most one non-exit order per symbol per hour; cycles run
  every ~7 minutes because favorites move slowly.

## Risk rails (hard, checked before any other rule)

- Equity down 2% from the start: stop adding, trim half of everything.
- Equity down 3.5%: flatten everything and halt (the loop keeps watching
  but never orders again).
- After 2027-01-02 12:00 UTC no new positions; holdings are left to mark
  or settle rather than force-sold into the close.

## Running it

The sandbox entrypoint `main.py` only copies `PREDICTED.json` to the
output directory. The live bot is `bot.py` (Python 3, standard library
only), run on the entrant's own machine:

```sh
RACE_COMMIT8=<commit8> \
PREDICTED_CRED_FILE=$HOME/.predicted/predictions-week-01.json \
BOT_STATE_FILE=$PWD/bot-state.json \
nohup python3 bot.py >> bot.log 2>&1 &
```

State (order counter, start equity, halt flag, cooldowns) persists in the
state file, and every decision is re-derived from the account/positions
API each cycle, so a restart resumes cleanly without reusing order tags.
Every race order is tagged `mf1.<commit8>.<n>`. `bind.py` writes the
bind-by-receipt `PREDICTED.json` via a resting BTC-USD limit that never
fills. No secrets live in this repository.
