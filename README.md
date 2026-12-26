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
| `.github/workflows/feed.yml` | Runs the feed every 15 minutes and commits the log to the `feed-data` branch. |

## Running it

```
ODDS_API_KEY=... python3 -m cbbtrader.feed
python3 -m unittest discover -s tests
```

Without `ODDS_API_KEY` the feed still logs Kalshi's quotes, centered on
Kalshi's own prices, and lists no signals.

The scheduled run reads the key from a repository secret named
`ODDS_API_KEY` (Settings, Secrets and variables, Actions). Each run costs 2
Odds API credits, so a run every 15 minutes uses 192 a day, about 5,800 a
month.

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

The ratings model is not blended in yet, so fair value is the sportsbook
consensus alone.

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

## Not built yet

Order placement, position sizing, first-half markets, a pre-tip closing
capture, and grading of past signals.
