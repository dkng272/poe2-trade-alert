# PoE2 trade alert

A small program that watches Path of Exile 2 trade searches for you and alerts you when something gets cheap. It runs on your own computer and shows a dashboard in your browser.

- Pick a unique from a list (with its poe.ninja price), or paste any trade site search URL with your own filters.
- Get an alert when a listing is at or under your target, when a new listing lands near it, or when the cheapest price drops.
- Alerts pop up on your desktop with a sound, and can also go to Discord.
- Each watch shows its 10 cheapest listings and a chart of the lowest price over time. Uniques also show poe.ninja's daily price for the whole league.
- **Open search** takes you to the trade site to buy.

## Setup (once)

1. Install **Python 3.11 or newer** from https://www.python.org/downloads/. On Windows, tick **"Add python.exe to PATH"** in the installer.
2. Get the files: on the GitHub page click **Code → Download ZIP** and unzip it anywhere, or run `git clone https://github.com/dkng272/poe2-trade-alert.git`.

Nothing else to install.

## Start it

- **Windows:** double-click `start.bat`.
- **macOS:** double-click `start.command`. The first time, macOS may refuse to open it: right-click it, choose **Open**, then **Open** again.
- **Any system:** in a terminal in this folder, run `python3 poe2_alert.py` (`py poe2_alert.py` on Windows).

The dashboard opens in your browser at http://127.0.0.1:8765. Keep the window that started it open; closing it stops the alerts.

## Use it

1. Click **Add watch**.
2. Either **Pick a unique** (type part of its name) or **Paste trade URL**: build a search on https://www.pathofexile.com/trade2 with the filters you want, click Search, and copy the address bar.
3. Set **Alert at or below** to your target price and save. Prices are in chaos by default.

Watches are checked every 5 minutes. Use the **Chaos / Divine** switch at the top to change the currency for prices and targets; your targets and price history are converted for you. **Check now** checks one right away. **Pause**, **Edit** and **Remove** are on each card.

Click **Test alert** once to make sure desktop notifications show up. On Windows, check that notifications are allowed for Windows PowerShell; on macOS, for Script Editor.

## Good to know

- **Trade site limits.** The trade site allows each internet connection about 600 searches every 6 hours, and going over locks you out for up to an hour. The program paces itself and shows its usage at the top of the dashboard. Up to about 7 watches can keep the 5-minute pace; more watches just get checked less often. Heavy use of the trade site in your browser at the same time counts toward the same limit.
- **Asking prices, not sales.** It sees what people list items for. It can't see what actually sold.
- **poe.ninja prices** are a typical asking price across all listings, updated daily, so they usually sit above the cheapest listing.
- **Your data stays on your computer**, in this folder: `watches.toml` (your watches and settings), `watches.state.json` and `watches.history.db` (price history). Delete those to start fresh.

## Settings

`watches.toml` is created on first start. Things you might change there:

- `league`: the trade league, written exactly as on the trade site.
- `base_currency`: `chaos`, `exalted` or `divine`.
- `every`: seconds between checks (300 = 5 minutes).
- `discord_webhook`: paste a Discord webhook URL to also get alerts in a Discord channel.
- `contact`: your email or Discord name. GGG asks shared tools to identify themselves when they call the trade site.

Restart the program after editing the file by hand.

## Troubleshooting

- **"Port 8765 is busy":** it's probably already running in another window. Open http://127.0.0.1:8765, or start a second copy with `--port 8766`.
- **"needs Python 3.11 or newer":** install a newer Python from python.org.
- **A watch shows an error mentioning 429 or rate limit:** you hit the trade site limit. It waits and continues on its own.
