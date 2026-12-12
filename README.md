# Stock Watcher

Open/close market emails, price + stop-loss + volume alerts, and news analysis for US stocks.
Free and open source stack: yfinance, pandas, pandas_market_calendars, VADER, and matplotlib.

## Setup
1. `pip install -r requirements.txt` (Python 3.9+)
2. If you don't have `config.json`, copy `config.example.json` to `config.json`. Set your email,
   stocks, and per-stock `low`, `high`, `stop_loss`
   (`buy_price` and `quantity` are optional and enable P/L and risk/size checks; use `null` to skip).
3. Create a Gmail **App Password** (Google Account > Security > 2-Step Verification > App passwords), then set:
   - Linux/Mac: `export GMAIL_ADDRESS="you@gmail.com"` and `export GMAIL_APP_PASSWORD="xxxx xxxx xxxx xxxx"`
   - Windows PowerShell: `$env:GMAIL_ADDRESS="you@gmail.com"; $env:GMAIL_APP_PASSWORD="xxxx xxxx xxxx xxxx"`
4. Test: `python monitor.py --test-email`, then `python monitor.py --now open` or
   `python monitor.py --now closed`
5. Run: `python monitor.py --dashboard` (leave it running; it sends reports and serves the local
   stock editor at `http://127.0.0.1:8765`).

## Local stock editor
Run `python dashboard.py` to start the editor by itself, or `python monitor.py --dashboard` to run it
alongside the watcher. Then visit `http://127.0.0.1:8765`. Add, update, search, or remove stocks and
edit their alert levels, buy price, and quantity. Blank fields mean no alert or position value is
set. Changes are saved to `config.json`; a running watcher reads them on its next cycle. The editor
only listens on this computer.

## What you get
- **Open email** (~2 min after 9:30 ET): price, gap, 52-week position, moving averages, RSI,
  earnings date, news sentiment, your levels, P/L, risk/reward, position-size check, and an inline
  3-month daily closing-price chart for each stock with data.
- **Close email** (~2 min after close): day range, volume vs 20-day average, plus the same analysis.
- **Closed-market email** (every `closed_market_report_hours`, default 4): latest available daily
  prices and indicators, recent news, and 3-month charts. Runs after hours, on weekends, and on
  market holidays; sends immediately on the first closed-market check, then follows the interval.
  Prices are not live while the market is closed.
- **Alerts** (checked every `check_interval_minutes`): low / high / stop-loss crossings (one email per
  crossing, re-arms when price returns to range), unusual volume, and all newly detected headlines.
- New-headline alerts are checked every `news_check_minutes` during market hours. Each check batches
  new headlines into an email with source, available summary, sentiment, keywords, and link. The
  first run records existing headlines without emailing them, to avoid an initial inbox flood. It
  checks up to 10 recent headlines per stock per check; Yahoo Finance may omit or delay articles.
- Closed-market digests also fetch recent available news every `closed_market_report_hours`.
- Open/close reports include up to 8 recent news articles and available summaries for each configured
  stock. Yahoo Finance may provide incomplete or no news for some symbols.
- Handles weekends, US holidays and early-close days automatically.
- `config.json` is re-read every cycle, so you can change levels without restarting.

## Keep it running
Your PC must stay on, or run it on a small always-on machine (Raspberry Pi, or a free cloud VM such as
Oracle Cloud Always Free). On Linux: `nohup python monitor.py > watcher.log 2>&1 &` or a systemd service.
The process must stay running to send both market-hour alerts and closed-market reports.

## Run with Docker
1. Install Docker Engine and the Docker Compose plugin.
2. Copy `.env.example` to `.env` and set `GMAIL_ADDRESS` and `GMAIL_APP_PASSWORD` to your Gmail
   address and App Password. Do not commit `.env`.
3. If needed, copy `config.example.json` to `config.json`, then set your recipient and watchlist
   before first startup. Docker copies it to a persistent volume the first time; after that, manage
   it with the browser editor.
4. Build the image locally: `docker build -t stock-watcher:latest .`.
5. Test email delivery: `docker compose run --rm stock-watcher python monitor.py --test-email`.
6. Start the watcher and editor: `docker compose up -d`.
7. On the Docker host, open `http://127.0.0.1:8765` to manage stocks.
8. View logs: `docker compose logs -f`.
9. Stop it: `docker compose down`. The named `watcher-data` and `watcher-config` volumes preserve
   alert state and edited configuration across container restarts and recreation.

The dashboard port is published on loopback only, so it is reachable from the Docker host but not
the public internet. The Docker image does not contain your personal `config.json`; Compose seeds a
persistent volume from the host file on first start. Later changes made in the dashboard take effect
on the watcher's next cycle. Keep the `.env` file and Docker volumes private.

To use an image from Docker Hub instead, build and push it with your Docker Hub name, then set
`STOCK_WATCHER_IMAGE=your-name/stock-watcher:latest` in `.env`. On another machine, provide that
`.env` and `config.json`, then run `docker compose pull` followed by `docker compose up -d`.

## Limits
- yfinance is unofficial and may break, rate-limit, or be delayed. For more reliable data, swap in a
  paid/official API (Finnhub, Polygon, etc.) inside `snapshot()` and `live_quote()`.
- VADER is a general-purpose sentiment tool; headlines can be misread. Treat it as a hint, not a signal.
- Indicators describe the past, not the future. Informational only, not financial advice.
