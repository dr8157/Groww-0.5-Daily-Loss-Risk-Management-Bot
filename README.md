# Groww 0.5% Daily Loss Risk Management Bot

**A safety net for your trading account.** It watches your Groww account all day. If you lose more than a limit you set in advance (for example 0.5% of your capital in a day), it closes your open trades automatically and stops you from opening new ones until the next trading day.

You do not need to be technical to understand it. This page explains it in plain language. Setup and developer details are in the links at the bottom.

> **Important:** this bot reduces risk. It does **not** remove it. It can fail, it can be slow in a fast market, and it cannot guarantee that your loss stops exactly at the limit. Read "What it cannot do" below. This is not financial advice.

---

## The idea in one minute

Imagine you are a trader with a rule: *"I will never lose more than ₹5,000 in a day."*

Rules are easy to make and hard to keep. When a trade goes against you, it is tempting to hold on, add more, or change the rule ("just make it ₹10,000 today"). That is how a bad day becomes a terrible one.

This bot is like a **strict friend sitting next to you**. It does not get emotional, it does not argue, and it does not let you change the rule in the middle of the day:

1. It checks your account every 1–2 seconds.
2. If your loss for the day reaches the limit, it **cancels your pending orders and closes your positions**.
3. For the rest of the day it **closes any new position you try to open**.
4. Tomorrow it starts fresh.

## An everyday analogy

Think of the bot as a **circuit breaker** in your home. You do not touch it normally. But if too much current flows, it cuts the power before the wiring burns. Your loss limit is the breaker's rating. The bot can't make you earn money. It only stops a bad day from becoming a disaster.

---

## What it does

| What | How it helps |
|---|---|
| **Watches everything it can** | Shares, futures and options (closed automatically), and commodities (MCX): their profit or loss counts toward the one combined limit and an open commodity position is flagged in red, **but Groww does not allow API orders for commodities, so the bot cannot close them. You must close those yourself** |
| **Daily loss limit** (default 0.5% of capital, ₹5,000 on ₹10 lakh) | Stops one bad day from damaging your account |
| **Monthly loss limit** (default ₹30,000) | Stops a bad month from snowballing. If you have already lost a lot this month, today's limit shrinks automatically |
| **Auto square-off** | Cancels your pending orders and closes open positions, **short (sold) positions first**, because those can lose the most |
| **Entry blocking** | After the limit is hit, any new position you open is closed within seconds |
| **Early warnings** | Notes in the log and on the page when you pass 50% and 80% of your limit |
| **A "safety buffer"** | It acts a little *before* the limit (for example at 95% or 90%), because prices can jump while it is closing your trades |
| **Phone control page** | See the status and set your limits from your phone, before the market opens |
| **Health check** | A green or red line on the page tells you if the bot is working and can place orders |

## The 9:15 "bell"

This is the part that protects you from **yourself**.

- **Before 9:15 AM** (market open), you can change your limits freely, on your phone or in the settings file.
- **At 9:15 the bell rings.** The day's limits are locked.
- After that, if you try to raise the limit (say from ₹5,000 to ₹15,000 because you are losing), **the bot ignores the change**. It tells you it did, and the new number only counts from the next trading morning.
- Restarting the bot or deleting its files does not get around this. The limits for the day are stored with a digital seal, and the loss is rebuilt from Groww's own records.

You can also make limit *increases* wait extra days (a setting called "loosening delay"), so a loosened limit never applies on an emotional day.

## A typical day

| Time | What happens |
|---|---|
| Before 9:15 | You open the phone page. Check it is green. Set limits if you want a change. |
| 9:15 | The bell. Limits are frozen. The bot starts watching. |
| 9:15 – 3:30 | The bot checks your account every second or two. You trade as you like. |
| If you reach your limit | The bot cancels pending orders, closes positions, and locks the day. |
| After the limit | Any new position is closed within seconds. |
| After 3:30 | The day's result is saved. Tomorrow starts fresh. |

You do **not** need to open a laptop or run anything each morning. The bot runs on a small always-on server (a VPS) and keeps itself logged in to Groww.

---

## What you need

- A **Groww account** with API trading access (a key plus a TOTP token from Groww's API page).
- An **always-on server** (a VPS) with a fixed IP address. Groww only accepts orders from an IP address you register.
- About **15 minutes** for the one-time setup (see [deploy/README.md](deploy/README.md)).

## What it cannot do (please read)

Being honest about the limits is part of risk management.

1. **It cannot guarantee your loss stops at the limit.** Option prices can jump in seconds. If the market jumps, you can lose more than the limit before the bot's orders are filled. That is why there is a buffer, and why position size matters.
2. **It only protects while it is running and connected.** If the server is down, or Groww's service is down, or Groww stops accepting its orders, there is no protection. The page's green or red line shows this.
3. **It cannot close commodity (MCX) positions.** Groww's API currently refuses orders for the commodity segment. The bot shows a red warning and logs an alert, and you must close the position by hand in the Groww app. It also only watches the account segments it is set up for. A segment missing from its settings is not protected, so check the settings if you start trading something new. It also only counts today's trades. A position carried over from an earlier day is closed if the limit is hit, but yesterday's price move on it is not added to today's loss.
4. **The loss it sees is an estimate.** It rebuilds your profit and loss from your orders and an estimate of charges, so it can differ a little from Groww's own number.
5. **It does not give trading advice.** It does not decide what to buy or sell. It only enforces your limit.
6. **Someone with full access to the server can switch it off.** The bell is a strong speed bump against your own impulses, not a vault.
7. **Alerts are optional.** Without Telegram alerts set up, a serious problem only appears in the log and on the page. Check the page before you trade.

### A real example of why testing matters

On the first live day, the bot noticed the limit was hit and tried to close a position, but Groww refused every order because the server's requests were arriving from an address that was not on your registered list. The position stayed open and the loss grew from about ₹5,100 to about ₹13,500 before it was closed by hand. It was fixed the same day, and the bot now **checks every few minutes that Groww will accept its orders** and shows a red warning if not. The story is kept here on purpose: trust a safety net only after it has been tested against the real thing, and start with small position sizes.

---

## Words you may not know

| Word | Plain meaning |
|---|---|
| **Position** | A trade you currently hold |
| **Square off** | Close a position (sell what you bought, or buy back what you sold) |
| **Short position** | You sold something you do not own, hoping to buy it back cheaper. Losses can be large, so the bot closes these first |
| **P&L** | Profit and loss |
| **Limit / loss limit** | The most you allow yourself to lose |
| **Market hours** | 9:15 AM to 3:30 PM on trading days |
| **API** | A way for a program to talk to Groww on your behalf |
| **TOTP** | A six-digit code that changes every 30 seconds, like an authenticator app |
| **VPS** | A small rented computer that stays on all day |
| **Whitelisted IP** | The address Groww trusts to send orders for your account |
| **Dry run** | A practice mode: it logs what it *would* do without placing orders |

## Frequently asked questions

**Does it make me money?** No. It only limits how much you can lose in a day or a month.

**Can I turn it off?** Yes, but only the owner of the server can, and doing so is deliberate. The point is to take away the in-the-moment option.

**What if I want to trade after the limit is hit?** It will close the position within seconds. That is the design. Come back tomorrow.

**Can I try it without risk?** Yes. Start in *dry run* mode. It logs what it would do and places no orders. Then go live with small position sizes, and test it once with the order check described in the technical notes.

**What happens if the internet or server goes down?** The bot stops protecting you until it is back. It restarts itself after a crash or reboot. The page shows a red warning when it has not checked in.

---

## More detail

- [Setup on a VPS](deploy/README.md): step by step
- [Technical notes](docs/TECHNICAL.md): commands, how the limits and the bell work, files and tests
- Run the self-tests with `python3 groww_risk_guard.py --selftest` (they run against a simulated Groww, not your account)

## Disclaimer

This software is provided as is, without warranty. Trading in options and futures carries a high risk of loss. You are responsible for your own trades, your API keys and the settings you choose. Nothing here is investment advice.
