# CBB_trader

Prices men's college basketball spreads and totals, compares them with Kalshi
quotes, and lists the strikes that pass the trading rules. Standard-library
Python only. Nothing here places an order yet.

## Layout

| File | What it does |
|---|---|
| `cbbtrader/pricing.py` | Fair price for any spread or total strike from one fair number per game, and edge after Kalshi's fee. |
| `cbbtrader/oddsapi.py` | Sportsbook spreads and totals from The Odds API. |
| `cbbtrader/consensus.py` | One vig-free fair center per game from the sportsbook lines. |
| `cbbtrader/kalshi.py` | Open Kalshi spread and total ladders with bid, ask and size. Public data, no key. |
| `cbbtrader/matching.py` | Pairs a Kalshi game with its sportsbook game by team names and time. |
| `cbbtrader/feed.py` | One run: fetch both, price every strike, write the log, list signals. |
| `cbbtrader/dashboard/` | The board and the tracker: the web page, the step that publishes it, and the log of flagged plays with grading. |
| `cbbtrader/backtest/` | The replay: past model numbers, sportsbook lines and Kalshi prices run through the rules and graded. |
| `.github/workflows/backtest.yml` | Runs the replay on demand and keeps its data and report on the `backtest-data` branch. |
| `.github/workflows/feed.yml` | Every 10 minutes: runs the feed, commits the log to the `feed-data` branch, and publishes the board. |

## Running it

```
ODDS_API_KEY=... python3 -m cbbtrader.feed
python3 -m unittest discover -s tests
```

Without `ODDS_API_KEY` the feed still logs Kalshi's quotes, centered on
Kalshi's own prices, and lists no signals.

Each run starts the next one itself, 10 minutes later, because GitHub's own
schedule fired only every 4 to 8 hours. An hourly schedule restarts the chain
if it breaks. Sportsbook lines and Kalshi quotes are pulled together in every
run. To pause it, disable the "Daily feed" workflow on the Actions page.

The scheduled run reads the key from a repository secret named
`ODDS_API_KEY` (Settings, Secrets and variables, Actions). Each run costs 2
Odds API credits, so a run every 10 minutes uses 288 a day, about 8,900 a
month.

## The board

The board is a web page. Every 10-minute run rebuilds it and publishes it
with GitHub Pages, so opening it is a bookmark:

**https://kms368.github.io/CBB_trader/**

Nothing to install and no Terminal. It needs Pages turned on once: in the
repository on GitHub, Settings, Pages, Source: **GitHub Actions**. The page
is public, like this repository. It holds prices only, never a key.

- **Plays right now.** At the top: the best bet on every side that passes
  the rules, with what it costs on Kalshi, the edge after the taker fee, and
  **Buy up to**, the highest price that still meets the rule. If Kalshi's
  live price is at or below that, the play is still on.
- **Slate.** One row per game: the market line, the ratings model's number,
  the fair number, the center of Kalshi's own prices, and the count of plays.
  Spreads are written the usual way, favorite -7.5 and underdog +7.5.
- **Game.** Click a game for its ladders, one line per bet: price, buy-up-to
  price and edge. Plays are green. The "full detail" box adds fair price,
  size, volume, resting-order edges, overs and Kalshi's other markets
  (winner, team totals, first half), none of which is ever flagged.
- **Filters.** A play needs at least 10 contracts offered at its price, and
  the price range box can leave out long shots and near-certainties. Games
  with no sportsbook line (mostly lower-division opponents) are hidden unless
  you tick their box.
- **Orders tab.** The resting orders the risk rules identify, game by game:
  at most $100 a game split by edge across its spread and under lines, tails
  first, orders that would post one cent above the best bid and cancel at
  tip, and never more than $400 filled or resting for a game day. Nothing is placed. Each order is
  written once, as first identified, to `data/orders/<day>.csv` on the
  `feed-data` branch, with empty columns for the re-check after the game.
  Trades are identified only from sportsbook lines pulled in the same run as
  the Kalshi prices. If the sportsbook pull failed, or the two pulls are more
  than five minutes apart, the sheet is empty and says why.
  Fair prices are centered on the model's number as the median (the model
  file's blend of EvanMiya 45%, KenPom 35% and Torvik 20%), with the same
  curve around it. A game with no model number gets no orders.
  For spreads the model's number is used as it stands up to 13 points. Beyond
  that the center moves toward the favorite by 0.18 points per extra point
  (model -18 is priced as -18.9, model -25 as -27.2), up to a 30 point spread,
  because favorites that big have beaten the model's number by that much over
  two seasons. The board shows the corrected number.
  An order needs at least 3 cents of edge after the maker fee, on spreads and
  unders alike, and an edge of 15 cents or more is left out as a likely
  pricing or quote error. A strike whose bid and ask are more than 6 cents
  apart, or that lacks either, is skipped. Nothing priced below 6 cents is
  shown as a play. The Tracker tab and the Orders tab's totals show
  only bets on games from Dec 30 on. Earlier ones stay in the log files
  on the `feed-data` branch. The board and the tracker use the
  same limits, and the board lists plays game by game in tip order.
  The model's median is shown beside each bet for reference.
  No order is posted below 6 cents, and below 50 cents an order risks only
  what would win $100 (about $14 at 12 cents). Only sides marked consensus yes get
  orders: all three ratings systems in the model file (KenPom, EvanMiya,
  Barttorvik) on that side of the sportsbook line, worked out each run against
  the lines just pulled. The mark is measured against the sportsbook
  line, not against the model's own number. The log is re-priced on every
  pull, the way a program working resting orders would: an order still wanted
  at the same price stays, and one that is no longer wanted, or wanted at a
  new price, is cancelled and replaced, keeping whatever had filled. Filled
  plus resting dollars never pass $100 for a game.
  Orders are posted in priority order: tails first, then the largest edge.
  An order is posted only while the day's filled dollars plus resting dollars
  stay within $400, in part when only part fits. The rest wait, and go up
  when a posted order expires unfilled at its tip. A posted order is never
  pulled to make room for a better one. Every run works this out again from
  the start of the log and checks each posted order against Kalshi's public
  trades: it counts as filled when someone sold at its price or lower between
  the time it was posted and tip. Results come from Kalshi's settlement. The
  log's `posted_at`, `posted`, `filled`, `fill_time`, `result` and `profit`
  columns hold the outcome, and the Orders tab shows each order's status and
  the totals by day. A game paired with the
  sportsbooks on only one team name gets no orders and no tracker plays.
- **Tracker tab.** The record of the paper orders, built from the same log as
  the Orders tab and so under the same rules. Every identified order is
  listed with what was posted, what filled, Kalshi's price for the same side
  just before tip, the result and the profit. Totals are split by market, by
  distance from the line, by edge and by price. Two records sit side by side:
  the orders that filled, and every identified order graded at its posted
  price as if all had filled. An older play log (`data/tracker/plays.csv`,
  bought at the ask off the sportsbook line) is kept on the `feed-data`
  branch but is no longer added to or shown.
- **Model weight.** Two sliders set how far the fair number moves from the
  market line toward the ratings model (read from the public
  trashduty/cbb output file, never written to). At 0 the fair number is the
  market alone.
- **Sample data.** A bundled example for days with no games.

Quotes are as of the last run, shown at the top right. The page re-reads the
latest run every 2 minutes. For fresh numbers now, **Run the feed now** opens
the feed on GitHub: press Run workflow there and the page updates in about a
minute.

The same board can also run on your own machine with
`python3 -m cbbtrader.dashboard`, which reads Kalshi directly on each refresh
and can replay any logged run. That path takes the Odds API key from a local
`.env` file (`ODDS_API_KEY=...`, ignored by git).

## How a strike gets its fair price

1. **Each sportsbook's line becomes a center.** The two prices are stripped
   of vig in proportion. The center is the fair margin or median total at
   which the pricing curves give that book's vig-free chance at its own line.
   Books hanging different lines land on one scale, and whole-number lines
   count pushes as refunds.
2. **The consensus is the median across books.** At least 3 books quoted in
   the last 3 hours are required, otherwise the game gets no signals.
3. **The pricing curves turn the center into a fair Yes price per strike**,
   and the edge is that price against Kalshi's ask (or bid, for No), less the
   taker fee.

The feed does not blend in the ratings model, so its fair value is the
sportsbook consensus alone. The board can, with its weight sliders.

## Rules applied

Edge is dollars per contract after the taker fee, so 0.01 is 1%.

- Spreads: either side at 0.01 or better.
- Totals: unders only (the No side of "over X") at 0.03 or better.
- No signals once a game has tipped, or when the game has no sportsbook match.

Thresholds are flags: `--spread-min`, `--under-min`, `--min-books`,
`--max-age-hours`.

## Output

- `data/snapshots/<date>/strikes_<time>.csv.gz`: every open strike on every run,
  with quotes, sizes, the sportsbook center and its range across books,
  Kalshi's own implied center, fair price, and edge for taking and for
  resting on each side. This is the record for judging the rules later.
- `data/signals/<date>.csv`: the rows that passed, appended on each run.

The scheduled runs write these two folders to a separate `feed-data` branch,
so `main` holds only code. Read a snapshot with
`pandas.read_csv(path)` or `gzip -dc path`.

- `data/team_aliases.csv` (on `main`): fixed name pairings for games the matcher misses.
  The run prints any Kalshi game it could not pair.

## Backtest

The replay rebuilds, for each past game, what was known at a fixed time
before tip, applies the rules mechanically, and grades each bet at a price
Kalshi really quoted, with Kalshi's fee and Kalshi's own settlement.

**To run it with no Terminal:** on GitHub open Actions, pick **Backtest**,
press **Run workflow**. The report appears on that run's Summary page. The
first run downloads the season from Kalshi and takes over an hour; later runs
only add new games.

**What goes in**

| Record | Source | Cost |
|---|---|---|
| Model number and opening sportsbook line, frozen about a day before tip | `data/cbb_opening_snapshots.csv` in the public trashduty/cbb repository, read only | free |
| Bid, ask and traded range for every Kalshi strike, hour by hour | Kalshi's public price history | free |
| Results | Kalshi's settlement of each strike | free |
| Sportsbook lines at chosen times of day | The Odds API's history | 20 credits per snapshot of the slate |

The sportsbook history is the only part that costs anything. The Backtest
workflow spends nothing unless a number is typed into its "Odds API credits
to spend" box, never spends more than that number, and stops before the
key's balance falls under 3,000. Six snapshots a day costs about 120 credits
a day of history. Snapshots already downloaded are never paid for twice.

**What it tries.** The fair number for a game is
`base + weight x (model - base)`. The base is one of:

- `kalshi`: Kalshi's own center at the decision time. Any edge then comes
  from the model alone.
- `opener`: the opening sportsbook line. It is hours old by the decision
  time, and the replay measures what that staleness costs.
- `books`: the sportsbook consensus at the decision time, as the daily feed
  computes it (needs the sportsbook history).

Each base is run at weights 0 to 1, at six entry times (as soon as Kalshi's
quotes and the model number both exist, then 18, 12, 6, 3 and 1 hours before
tip), and with two ways of getting filled: `take` pays the ask plus the taker fee;
`rest` bids one cent above the best bid, pays the maker fee, and counts as
filled only if a later trade before tip went through that price. One order
per side per game, on the strike with the largest edge. Thresholds are the
live rules: spreads 0.01, unders 0.03, no overs.

**How to read the report**

0. *Is Kalshi's own price right?* How often Yes wins against its price, and
   how close results land to Kalshi's center compared with the opening line.
1. *The current rules at the opening sportsbook price*: the public tracker's
   flags, with profit and with line value in points against Kalshi's center
   just before tip. The sides the model passed on are shown beside them,
   because both groups were taken at the best sportsbook number.
2. *Does a number known in advance beat Kalshi's price?* The slope of what
   happened next on how far the number sat from Kalshi. 1 means the number
   was right, 0 means it added nothing.
3. *Trading replay*: one row per variation and period, with profit per unit
   risked, closing line value in cents (Kalshi's mid for the same contract at
   the last hourly bar before tip, less the price paid) and how the win rate
   compares with the stated chance.

Every ± is one standard error with a day of games as one observation, since
bets on one slate win and lose together. Variations are chosen on games
through `--split` (default 2026-12-07) and judged on the games after it. The
report counts the variations it ran, because the best of many looks good by
luck.

**Limits.** Bars are hourly, so the price used is the one at the end of the
last full hour before the decision time, and "closing" means the last hourly
bar before tip. Kalshi's history has prices but no past order sizes, so the
replay says nothing about how much could have been bought. The model number
is the single frozen opening capture. One partial season is a small sample.

From a command line the same three steps are:

```
python3 -m cbbtrader.backtest.kalshi_history --out backtest-data
ODDS_API_KEY=... python3 -m cbbtrader.backtest.oddsapi_history --out backtest-data --max-credits 6000
python3 -m cbbtrader.backtest.replay --data backtest-data
python3 -m cbbtrader.backtest.tails --data backtest-data
```

The last line is the tail test. It checks Kalshi's prices away from the
main line against results, by how many strikes out, which side, and long
shot or favourite, and writes `tails-report.md` next to the replay report.
The Backtest workflow runs it too.

## Not built yet

Order placement, position sizing, first-half markets, a pre-tip closing
capture, and grading of the live feed's own logged signals.
