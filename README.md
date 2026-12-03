# Price Alert Bot

Watches crypto and stock prices and pings you in **Discord** when:
- a price breaks out of its recent range (e.g. "Tesla broke above its 30-day high"),
- a price crosses a level you set (e.g. "Bitcoin above $65,000"), or
- a price moves a lot in a short time (e.g. "Solana moved 5% in an hour").

**Cost: $0.** It uses Coinbase's free public price API for crypto and Yahoo Finance (via `yfinance`) for stocks.

> ⚠️ This bot only *reads* prices. It never trades or touches your money. Alerts are information, not advice.

---

## Setup (one time)

### 1. Python libraries
This was already done for you. If you ever need to redo it, run these in Terminal from this folder:
```bash
python3 -m venv .venv
```
```bash
.venv/bin/pip install -r requirements.txt
```
*What this does:* `.venv` is a private box of Python libraries just for this project, so it can't clash with anything else on your Mac.

### 2. Make a Discord webhook (about 2 minutes)
A **webhook** is a secret web address that lets a program post messages into one Discord channel.

1. In Discord, create a server for yourself if you don't have one (the **+** button on the left → *Create My Own*).
2. Right-click the channel you want alerts in → **Edit Channel** → **Integrations** → **Webhooks** → **New Webhook**.
3. Give it a name like "Price Alerts", then click **Copy Webhook URL**.
4. In this folder, make a copy of `.env.example` named `.env`, open it, and paste the URL after `DISCORD_WEBHOOK_URL=`.

Treat that URL like a password: anyone who has it can post in your channel.

### 3. Test the connection
```bash
.venv/bin/python bot.py --test-discord
```
You should see "✅ Price Alert Bot is connected!" in your channel.

---

## Using it

**Set your alerts:** open `watchlist.yaml` and edit the symbols and levels. The comments at the top explain each setting.

**Do one check (good for testing):**
```bash
.venv/bin/python bot.py --once
```

**Run it continuously:**
```bash
.venv/bin/python bot.py
```
It checks every 5 minutes (change `check_every_minutes` in `watchlist.yaml` to adjust). Press **Ctrl + C** to stop it.

---

## Running 24/7 in the cloud (GitHub Actions, free)
The file `.github/workflows/price-alerts.yml` tells GitHub to run `bot.py --once` about every 5 minutes on its servers. Your Mac can be off.

- **Discord link:** stored as a GitHub **Secret** named `DISCORD_WEBHOOK_URL` (repo → Settings → Secrets and variables → Actions). It's encrypted and never shown in logs.
- **See runs:** repo page → **Actions** tab. Green ✓ = worked, red ✗ = something failed (click it to see why).
- **Run it now:** Actions → *Price alerts* → **Run workflow**.
- **Change your alerts:** edit `watchlist.yaml`, then commit and push it. The next run uses the new settings.
- **Pause it:** Actions → *Price alerts* → **⋯** → *Disable workflow*.
- **Timing:** GitHub treats schedules as "best effort", so runs often come 5–15 minutes apart, not exactly every 5.
- **60-day rule:** GitHub pauses schedules in public repos after 60 days with no activity. `.github/workflows/keepalive.yml` prevents that: on the 1st of each month it re-enables all workflows and commits a heartbeat to `keepalive.txt`. Because the bot commits to the repo, run `git pull` before pushing your own changes.
- **Don't run it on your Mac at the same time**, or you'll get every alert twice.

## Which channel gets what (no overlap)
| Channel | What |
|---|---|
| Price alerts (`DISCORD_WEBHOOK_URL`) | Sudden big % moves, plus any fixed `above`/`below` levels you add in `watchlist.yaml` |
| #signals (`DISCORD_SIGNALS_WEBHOOK_URL`) | Strategy BUY/SELL cards (including 30-day range breakouts, with a 📢 badge when on high volume), the Monday scorecard, the daily digest |
| #scanner (`DISCORD_SCANNER_WEBHOOK_URL`) | High-volume breakouts that did **not** trigger a strategy signal (so nothing repeats), plus a weekly scanner scorecard showing how past breakouts turned out 10 days later. If this secret isn't set, scanner cards aren't sent anywhere. |

**About the scanner:** strategy-lab's `scanner_study.py` tested 3 "unusual activity" ideas. Volume spikes and volatility squeezes were no better than a random day. Breakouts on 2×+ volume were followed by a jump up 19% of the time vs 10% normally, but only 14% in recent years, so the edge is weak and fading. The scanner cards always show those odds. `scanners.py` and `scanner_summary.json` are copied from strategy-lab.

## Whole-market scanner (`market_scan.py` + `surges.py`)
`.github/workflows/market-scan.yml` runs every 30 minutes (at :15 and :45) over the **S&P 500 + the 100 most-traded Coinbase coins**:
- **⚡ Live surges → #signals** (every run): a coin up **15%+ in 24 hours**, or an S&P 500 stock up **7%+ today** (during market hours), on 2×+ normal volume. Each fired about 1–2 times a day last year. One alert per symbol per day, plus a "still climbing" alert each time it climbs another level (+30%, +45%… for coins).
- **🔭 Crypto breakout hits → #signals**, **stock hits → #scanner** (after each market's day closes): a new **52-week high** or **30-day high** on 2×+ normal volume, up to 5 cards per market. Crypto goes to #signals because it's the only pattern that showed an edge in testing. Every card shows its tested odds. Tiny coins get a ⚠️ thin-trading warning.
- **Daily market summary**: top 5 gainers, losers and volume surges, plus how many symbols rose or fell.
- **How past hits turned out**: each hit is followed for 10 days, then its real result is posted. That's the honest scorecard.

The 8 watchlist symbols are skipped here (signals.py covers them), so nothing repeats. `universe.py`, `scanners.py` and `market_scan_summary.json` are copied from strategy-lab (`market_study.py`).

**What the testing found (5 years, ~500 stocks + 90 coins):** on S&P 500 stocks, both patterns were **no better than a random day**. On crypto, 30-day breakouts on volume were followed by bigger moves, up 19% of the time vs 10% normally, but only 13% in recent years. Survivorship bias also flatters these numbers (today's coins are the ones that survived). Treat hits as "unusual activity worth a look", not predictions.

**@mentions:** if the `DISCORD_MENTION_USER_ID` secret is set (your Discord user ID), every post in every channel pings you, so you get a notification even if the channel is muted.

#signals uses Discord cards with a green or red side stripe, and 🟢 / 🔴 on every stat (`discord_cards.py`).

## Strategy signals (`signals.py`)
Twice an hour (at :12 for crypto bars and :42 for stock bars, ~12 minutes after each bar closes), a second workflow (`.github/workflows/signals.yml`) checks 3 strategy rules (range breakout, moving-average cross, RSI dip-buying) on daily and hourly prices for each symbol in `signals.yaml`. When a rule flips to BUY or SELL, it posts to Discord with:
- **why** it fired (e.g. "closed above its 30-bar high"),
- **how that rule did in the backtest** on data it had never seen (`backtest_summary.json`, from strategy-lab),
- for sells, the **paper-trade result** (fake money, fees included).

Every Monday it posts a **scorecard** comparing the paper trades to buy & hold.

- Signals go to the webhook in the `DISCORD_SIGNALS_WEBHOOK_URL` secret, or to the price-alerts channel if that's not set.
- Expect about 4–5 signals a day, mostly hourly ones.
- ⚠️ These are rules firing, not advice or predictions. Most of these rules lost to buy & hold in the backtest. The paper scorecard is there to show whether they do any better live.

## Position updates (`position.py`)
Every 5 minutes (every `tick.yml` run; for now, while tracking the SOL trade), **#coinbase** (`DISCORD_COINBASE_WEBHOOK_URL`, falling back to #signals) gets a 💼 card for each of your own holdings: price, last-hour and 24-hour change, what your position is worth now, your gain or loss in % and $, and the high/low since you bought. Your holdings are private, so they live in the `MY_POSITIONS` secret (and `.env` locally), never in this public repo. Format:
`[{"symbol": "SOL", "invested": 64, "entry": 65.10, "bought": "2026-12-03T13:30:00Z"}]`
**Automatic from Coinbase:** set `MY_POSITIONS` to `["SOL"]` and add a **View-only** Coinbase API key (secrets `COINBASE_API_KEY_NAME` + `COINBASE_API_SECRET`; locally the git-ignored `cdp_api_key.txt`). The bot then reads your balance, cost (fees included) and buy time from Coinbase every hour. It checks the key's permissions on every run and refuses to use a key that can trade or transfer.
**🚨 Drop alert:** if a holding falls **10% below your break-even price** (`POSITION_DROP_ALERT`, default 0.10), a red 🚨 card pings you in #coinbase. It fires once per drop and re-arms after the price recovers to within 8%. Memory: `position_state.json`, cached between runs.
Facts only: it never says buy or sell.

## 🤖 Paper-trading robot (`paper_trader.py`)
A robot that trades **fake money** in an **Alpaca paper account** ($100,000 of practice money at real market prices), so you can see whether a rule works before risking anything.
- **The rule:** range breakout on **daily** bars (same as signals.py) on the 8 symbols in `signals.yaml`. When the rule says "own it", the bot buys **$10,000** (fake) of that symbol; when it says "be out", it sells all of it.
- **Runs:** at :12 and :42 (from `tick.yml`). Alpaca is its memory: it only trades when the rule disagrees with what the account holds, so most runs do nothing, and a missed run fixes itself on the next one. Stock orders placed after the close fill at the next market open.
- **Discord:** a 🤖 card for every trade, and every **Monday** a scoreboard of **the bot vs. just buying $10,000 of each and holding**. That comparison is the real test, and it needs a few months to mean much. Posts go to `DISCORD_PAPER_WEBHOOK_URL` (#paper-bot), or #signals if that's not set.
- **Safety:** it only talks to `paper-api.alpaca.markets` and refuses to run on an account that isn't a paper account (paper account numbers start with "PA").
- **Keys:** Alpaca **paper** keys in the `ALPACA_API_KEY_ID` + `ALPACA_API_SECRET_KEY` secrets (and `.env` locally).
- **Memory:** `paper_state.json` (start date + starting prices for the buy & hold comparison), cached between runs.
- **Try it:** `.venv/bin/python paper_trader.py --dry-run` shows what it would do without placing orders.

## 🗂️ Trading desk (`desk.py`)
Four rule-based "agents" (free, no AI API) review every find from the whole-market scanner, 24/7:
1. 🔭 **Volume scout**: `market_scan.py` + `surges.py` drop each new surge and top daily hit in the desk's inbox.
2. 📰 **News reporter**: the latest headlines that name the coin/company (Yahoo Finance for stocks, Google News search for crypto) and a keyword guess at the reason: earnings, listing, deal, upgrade, hack, lawsuit, share sale…
3. 📐 **Trade planner**: entry = now, stop = 2 average daily swings (ATR) below, target = 2× the risk, max 10 days.
4. 🤨 **Skeptic**: a checklist that tries to kill the trade (no tested edge, thin trading, chasing a big jump, red-flag news or no clear reason, a stop too far away, the whole market in a downtrend, too many open trades) → **BUY / WAIT / SKIP**.

Every candidate, BUYs and SKIPs alike, is followed with $1,000 of fake money until its stop, target or 10 days, and the closes are posted. Every **Monday**, a scorecard compares BUYs with WAITs/SKIPs. If the skipped trades do as well, the skeptic's rules need work. Rules are written by Claude; ask for a "desk review" in a chat to go over the results.
- **💰 Paper trading:** BUYs spend **$200** on the desk's own Alpaca **paper** account, which starts at $1,000, so 5 trades at most (`ALPACA_DESK_KEY_ID` / `ALPACA_DESK_SECRET_KEY`). This is separate from the 🤖 robot's account, so the two scorecards never mix. Every 30 minutes the desk sells at the live price when a position hits its stop, its target or 10 days. Coins Alpaca can't trade (it has about 28 of the top 100) are tracked on paper only. It refuses to run on a non-paper account.
- **📊 Daily recap** after the US close (first run after 21:00 UTC): today's reviews, BUY/WAIT/SKIP, trades closed, and the $1,000 account.
- Posts only to `DISCORD_DESK_WEBHOOK_URL` (#trade-desk). Without it, the desk still tracks everything but stays quiet.
- Memory: the `desk` section of `market_state.json` (same cache as the scanner).
- Google News' feed is for personal, non-commercial use. If this ever becomes a paid product, switch to a news API that allows commercial use.
- Facts and rules firing, not advice. Nothing here touches real money.

### 📈 MA crossover scout (`ma_scout.py`, settings in `ma_cross.yaml`)
After each daily close, the scout downloads the last 100 completed trading days of each symbol in
`ma_cross.yaml` (default: **AAPL, 20-day vs 50-day, 1 share**) and looks for a **real crossover**: the fast
average moving from one side of the slow average to the other between two consecutive days.

- **Golden cross** (fast crosses above slow): goes to the desk like any other find. The reporter and planner
  review it, and **the skeptic can veto it**. Its "tested edge" check is a live backtest of your exact settings on
  that stock's last 4 years. AAPL 20/50 made +42% vs +138% for just holding, so today the skeptic says SKIP.
- **Death cross** (fast crosses below slow): the desk closes any MA trade it has open in that stock. It sells only
  the shares it bought, and it never short-sells.
- On a BUY it buys `trade_size` shares on the desk's $1,000 Alpaca **paper** account. Each crossover is acted on once.

Change the stock, averages or share count in `ma_cross.yaml`, then commit and push. Check it by hand with
`.venv/bin/python ma_scout.py`, which only prints what it sees.

### 🔭 Watchlist coins go to the desk too
The scan leaves out your 8 watchlist symbols so nothing posts twice. But when one of the **watchlist coins**
(BTC, ETH, SOL, DOGE) makes a 30-day breakout or 52-week high on heavy volume, it still goes to the desk for a full review.
It gets a desk card only, no scanner card. That has happened about once a month over the past year.

### 📒 Permanent trade journal (`journal/desk_journal.csv`)
Every desk trade gets one row, BUYs, WAITs and SKIPs alike: what the scout saw, the news, the skeptic's passed checks,
deal-breakers and worries, the market mood, and later how the trade ended. Rows are never deleted. The cloud job commits the file
after any run that changed it, so a "desk review" can look at the full history, not just the last 90 days.
Open it in any spreadsheet app, or view it on GitHub.

## Daily market digest (`digest.py`)
Every day at 13:00 UTC (8am New York in winter), `.github/workflows/digest.yml` posts plain facts for each symbol in `signals.yaml`:
- price and 1-day change
- price vs its **200-day average** (a common long-term trend gauge)
- distance from its **52-week high**
- **daily swing**: its typical daily move over the last 30 days (higher = bumpier ride)
- what **$1,000 invested 1, 3 and 5 years ago** is worth today
- "worth noticing" facts: biggest movers, 200-day crossings, 52-week highs and lows

It shows the same facts for every symbol and recommends nothing. To cover more symbols, add them to `signals.yaml`. It goes to the same channel as signals.

## Good to know
- **Memory:** `state.json` remembers which alerts already fired, so you aren't spammed. In the cloud it's carried between runs automatically.
- **"% move" alerts** compare against real 5-minute price history from Coinbase/Yahoo, so they work right away, with no warm-up.
- **Stock prices** only change during US market hours (9:30am–4pm ET, weekdays) and may be ~15 minutes delayed.
- **Level alerts fire once** when a price crosses your line, then stay quiet until the price crosses back. That keeps you from getting spammed.
- **Rate limits:** checking every few minutes is well within the free limits. Don't set `check_every_minutes` below 1.

## Files
| File | What it is |
|---|---|
| `bot.py` | The program |
| `watchlist.yaml` | Your symbols and alert rules (edit this) |
| `.env` | Your secret Discord webhook (never share or commit) |
| `.env.example` | Template for `.env` |
| `requirements.txt` | List of Python libraries the bot needs |
| `.github/workflows/price-alerts.yml` | The cloud schedule for GitHub Actions |
| `state.json` | The bot's memory (created automatically, not committed) |

## Ideas for later
- RSI / volume-spike alerts
- Meme coin tracking with rug-pull red flags
- A daily summary message
