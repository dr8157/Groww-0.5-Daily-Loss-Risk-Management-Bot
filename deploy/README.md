# Running the risk guard on a VPS (no laptop)

**One-time setup (about 15 minutes, over SSH):**
1. `git clone <this repo> && cd <repo>`
2. `sudo sh deploy/install.sh`, then `sudo nano /etc/risk-guard.env` (Groww key/secret, a seal string, a UI password, optional Telegram).
3. Dry run first: `sudo systemctl enable --now risk-guard risk-ui` with `--live` removed from `/etc/systemd/system/risk-guard.service`; watch `journalctl -u risk-guard -f` for a day. Then add `--live`, `daemon-reload`, `restart`.
4. HTTPS for the phone page: install Caddy, put your domain in `deploy/Caddyfile`, point the domain's DNS at the VPS. Open `https://your-domain` on your phone, log in, set today's limits.
5. Whitelist the VPS public IP in Groww's API settings (IP whitelisting).

**Every day:** nothing for the guard itself. systemd keeps it running 24x7, restarts it if it crashes or the VPS reboots, it mints its own Groww token, sleeps outside market hours, and rolls the day itself. Change limits from your phone before 09:15 only if you want to.

**Known human step (Groww side):** Groww has asked for a daily approval of the API session in its dashboard (without it, token minting returns 403 "Session approval required"). If that applies to your account, approve it once each morning from the Groww app/web before 09:15. The guard sends a PREFLIGHT alert (Telegram) if it cannot get a token, so you find out before the market opens. Whether this approval can be skipped is a Groww account setting I could not verify.

**Security notes:** keep `/etc/risk-guard.env` root-owned (mode 600); the phone page refuses edits after 09:15 on the server, so a stolen password cannot raise limits mid-day; do not reuse the UI password anywhere else. The freeze is a speed bump for you, not protection against someone with root on the VPS.
