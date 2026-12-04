# Groww risk guard

Auto square-off and lock-out when the day's loss reaches your daily limit (default Rs5,000 = 0.5% of Rs10L) or the month's loss reaches the monthly limit (Rs30,000 = 3%).
Code: `groww_risk_guard.py` (stdlib only, Python 3.9+). Tests: `python3 groww_risk_guard.py --selftest` (local mock of the Groww API, 6 scenarios).

## Rules
1. Poll orders, positions and live prices every 2 s; day P&L = realised + open P&L from today's fills, minus estimated charges.
2. Warn at 50% and 80% of the limit (log + Telegram if configured).
3. Trip at `limit x (1 - trip_buffer)` (default 90%, i.e. Rs4,500) so slippage during the exit lands you near Rs5,000, not far past it.
4. On trip: cancel all open / pending / trigger-pending orders, buy back shorts first, then sell longs (MARKET, aggressive LIMIT if the exchange rejects), verify flat, retry up to 4 rounds, alert if still not flat.
5. After the trip the day is LOCKED: every second the guard cancels any new order and flattens any new position. It cannot stop you pressing the button; it undoes it within about 1-3 s.
6. Monthly: the day's limit is `min(daily limit, monthly limit - month loss so far)`. With Rs27,000 already lost, today's limit is Rs3,000; when the month is used up the guard stays locked until the 1st.
7. The lock clears automatically next trading day (day limit) or next month (month limit). There is deliberately no unlock command.
8. P&L is rebuilt from Groww's order list every cycle, so a restart loses nothing; only the lock flag and the daily ledger (`state/`) are stored locally.

## Setup
```
cp config.example.json config.json        # edit limits if you like
export GROWW_KEY=...  GROWW_SECRET=...              # or GROWW_TOKEN=...   (optional: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)
python3 groww_risk_guard.py --selftest          # must say ALL PASSED
python3 groww_risk_guard.py --check             # read-only: shows your positions and the P&L it computes; compare with the Groww app
python3 groww_risk_guard.py --seed-month -12000 # only if you already lost money this month before starting the guard
python3 groww_risk_guard.py                     # DRY RUN for a few sessions: logs what it would do
python3 groww_risk_guard.py --live              # LIVE (asks you to type YES)
```
Run `--check` once while holding a small open position and confirm the open quantity and P&L match the app before going live.

## Run it all day, every day
* It must run on the machine whose IP is whitelisted in the Groww API settings, and keep running 09:15 to 15:30 IST.
* Groww requires the API session to be approved in the dashboard every day (token creation returns 403 until you do). Approve it before 09:00.
* Cron (weekdays 08:55 IST) so you hear about a missing approval before the market opens; it exits 1 and sends a Telegram alert on failure:
  `55 8 * * 1-5  cd /path/to/repo && python3 groww_risk_guard.py --preflight`
* systemd unit (restart on crash):
```
[Service]
WorkingDirectory=/path/to/repo
Environment=GROWW_KEY=... GROWW_SECRET=... TELEGRAM_BOT_TOKEN=... TELEGRAM_CHAT_ID=...
ExecStart=/usr/bin/python3 groww_risk_guard.py --live --yes
Restart=always
RestartSec=5
```
  (`--yes` skips the typed confirmation; use it only in the service file.)
* Status for monitoring: `state/status.json` (updated every cycle), log in `state/guard.log`, daily results in `state/ledger.csv`.

## Limits you should know
* Cannot block order entry; flattens after the fact. A fast option spike can overshoot before the exit fills; the 10% buffer and your position size are the defence.
* Protects only while running and able to reach Groww. If it cannot read the account for 60 s it alerts ("GUARD BLIND").
* Smart orders / GTT are not cancelled by the API calls used here; do not leave them running. Carried-over (overnight) positions are flattened on a trip but their P&L is not counted in the day total.
* Loss uses last traded prices; charges are estimated. The guard flattens the whole FNO and CASH intraday book, including manual trades.
* The positions endpoint's field meanings (credit / debit, quantity) were taken from the docs; the guard derives positions from the fills instead and cross-checks nothing live, which is why `--check` against a real open position is required once.

## The bell: config is frozen from 09:15

- **Before 09:15** the guard tracks `config.json`; every change is written to a signed commit file `state/commit_<day>.json`. Edit freely.
- **At 09:15** the commit is frozen and an alert fires. After that, editing the config does nothing: the guard logs `Config file was edited after the bell: IGNORED` and keeps today's limits. Limits stay frozen through restarts and deleted state files (the day lock is rebuilt from Groww's order list).
- **Started late** (after 09:15, no commit): uses the *previous day's* committed limits, never the config. First-ever run uses the config as found.
- **Commit tampering** (hand-edited commit file) fails its HMAC seal, is alerted and ignored. Seal key: `RISK_GUARD_SEAL` (else `GROWW_SECRET`); set your own secret that is not on the same login as your trading.
- **Optional loosening delay**: `"loosen_delay_days": 1` means raising a limit only takes effect after N trading days; tightening is immediate.
- **Optional OS lock**: `os_lock.sh` (root cron, `chattr +i`) makes the file read-only 09:14-15:40.

Honest limit: this stops in-the-moment edits and restarts, but anyone with shell access can still kill the guard, edit the code or the seal key. For real immutability run the guard as another user / on a server you cannot sudo into.
