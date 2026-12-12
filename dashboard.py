#!/usr/bin/env python3
"""Local-only browser editor for the stock watcher's config.json."""
import html
import json
import logging
import math
import os
import re
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

CONFIG_FILE = Path(os.environ.get("CONFIG_FILE", Path(__file__).with_name("config.json")))
HOST = os.environ.get("DASHBOARD_HOST", "127.0.0.1")
PORT = 8765
MAX_FORM_BYTES = 16_384
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
CONFIG_LOCK = threading.Lock()
FORM_TOKEN = secrets.token_urlsafe(32)
log = logging.getLogger("watcher.dashboard")

STOCK_FIELDS = ("low", "high", "stop_loss", "buy_price", "quantity")
SYMBOL_PATTERN = re.compile(r"[A-Z0-9.^=\-]{1,20}")


def _read_config():
    with CONFIG_FILE.open() as config_file:
        config = json.load(config_file)
    if not isinstance(config.get("stocks"), list):
        raise ValueError("config.json must contain a stocks list.")
    return config


def _write_config(config):
    temp_file = CONFIG_FILE.with_name("config.json.tmp")
    try:
        with temp_file.open("w") as config_file:
            json.dump(config, config_file, indent=2)
            config_file.write("\n")
        temp_file.replace(CONFIG_FILE)
    finally:
        temp_file.unlink(missing_ok=True)


def _form_value(values, key):
    return values.get(key, [""])[0].strip()


def _number(values, key, integer=False):
    raw = _form_value(values, key)
    if not raw:
        return None
    try:
        number = float(raw)
    except ValueError as exc:
        raise ValueError(f"{key.replace('_', ' ').title()} must be a number.") from exc
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{key.replace('_', ' ').title()} must be greater than zero.")
    if integer:
        if not number.is_integer():
            raise ValueError("Quantity must be a whole number.")
        return int(number)
    return number


def _parse_symbol(values):
    symbol = _form_value(values, "symbol").upper()
    if not SYMBOL_PATTERN.fullmatch(symbol):
        raise ValueError("Enter a valid ticker symbol using letters, numbers, '.', '^', '=' or '-'.")
    return symbol


def _parse_stock_fields(values):
    fields = {key: _number(values, key, integer=(key == "quantity")) for key in STOCK_FIELDS}
    if fields["low"] is not None and fields["high"] is not None and fields["low"] >= fields["high"]:
        raise ValueError("Low alert must be below the high alert.")
    return fields


def update_config(action, values):
    with CONFIG_LOCK:
        config = _read_config()
        stocks = config["stocks"]
        symbol = _parse_symbol(values)

        if action == "add":
            if any(stock.get("symbol", "").upper() == symbol for stock in stocks):
                raise ValueError(f"{symbol} is already in your watchlist.")
            stock = {"symbol": symbol}
            stock.update(_parse_stock_fields(values))
            stocks.append(stock)
            message = f"Added {symbol}."
        elif action == "update":
            stock = next((item for item in stocks if item.get("symbol", "").upper() == symbol), None)
            if stock is None:
                raise ValueError(f"{symbol} is not in your watchlist.")
            stock.update(_parse_stock_fields(values))
            message = f"Updated {symbol}."
        elif action == "delete":
            filtered = [stock for stock in stocks if stock.get("symbol", "").upper() != symbol]
            if len(filtered) == len(stocks):
                raise ValueError(f"{symbol} is not in your watchlist.")
            config["stocks"] = filtered
            message = f"Removed {symbol}."
        else:
            raise ValueError("Unknown stock action.")

        _write_config(config)
    return message


def _input(label, name, value=None, integer=False):
    escaped_value = "" if value is None else html.escape(str(value), quote=True)
    step = "1" if integer else "any"
    minimum = "1" if integer else "0"
    return (
        f"<label>{label}<input type='number' min='{minimum}' step='{step}' "
        f"name='{name}' value='{escaped_value}'></label>"
    )


def _stock_card(stock):
    symbol = str(stock.get("symbol", "")).upper()
    escaped_symbol = html.escape(symbol, quote=True)
    fields = "".join(
        _input(label, key, stock.get(key), integer=(key == "quantity"))
        for key, label in (
            ("low", "Low alert"),
            ("high", "High alert"),
            ("stop_loss", "Stop-loss"),
            ("buy_price", "Buy price"),
            ("quantity", "Quantity"),
        )
    )
    token = html.escape(FORM_TOKEN, quote=True)
    return f"""
    <details class="stock" data-symbol="{escaped_symbol.lower()}">
      <summary>{escaped_symbol}</summary>
      <form method="post" action="/stock/update">
        <input type="hidden" name="token" value="{token}">
        <input type="hidden" name="symbol" value="{escaped_symbol}">
        <div class="fields">{fields}</div>
        <button type="submit">Save changes</button>
      </form>
      <form method="post" action="/stock/delete" class="delete-form"
            onsubmit="return confirm('Remove {escaped_symbol} from your watchlist?')">
        <input type="hidden" name="token" value="{token}">
        <input type="hidden" name="symbol" value="{escaped_symbol}">
        <button class="delete" type="submit">Remove stock</button>
      </form>
    </details>"""


def _page(config, message="", error=False):
    stocks = config.get("stocks", [])
    cards = "".join(_stock_card(stock) for stock in stocks)
    token = html.escape(FORM_TOKEN, quote=True)
    notice = ""
    if message:
        notice = (
            f"<p class='notice {'error' if error else 'success'}'>"
            f"{html.escape(message)}</p>"
        )
    add_fields = "".join(
        _input(label, key, integer=(key == "quantity"))
        for key, label in (
            ("low", "Low alert"),
            ("high", "High alert"),
            ("stop_loss", "Stop-loss"),
            ("buy_price", "Buy price"),
            ("quantity", "Quantity"),
        )
    )
    count = len(stocks)
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Stock Watcher</title>
  <style>
    body {{ font: 16px system-ui, sans-serif; max-width: 900px; margin: 2rem auto; padding: 0 1rem; color: #202124; }}
    h1 {{ margin-bottom: .25rem; }}
    .hint {{ color: #5f6368; }}
    .notice {{ padding: .8rem; border-radius: 6px; }}
    .success {{ background: #e6f4ea; color: #137333; }}
    .error {{ background: #fce8e6; color: #b3261e; }}
    form {{ margin: .75rem 0; }}
    .add-form, details {{ border: 1px solid #dadce0; border-radius: 8px; padding: 1rem; margin: .75rem 0; }}
    details summary {{ cursor: pointer; font-weight: 650; }}
    .fields {{ display: flex; flex-wrap: wrap; gap: .75rem; margin: .75rem 0; }}
    label {{ display: grid; gap: .25rem; font-size: .9rem; color: #5f6368; }}
    input {{ box-sizing: border-box; padding: .55rem; border: 1px solid #bdc1c6; border-radius: 5px; font: inherit; }}
    #search {{ width: 100%; margin: .5rem 0; }}
    button {{ padding: .55rem .85rem; border: 0; border-radius: 5px; background: #1a73e8; color: white; font: inherit; cursor: pointer; }}
    button.delete {{ background: #a50e0e; }}
    .delete-form {{ margin-bottom: 0; }}
  </style>
</head>
<body>
  <h1>Stock Watcher</h1>
  <p class="hint">Manage your {count} stocks. Blank price fields mean that alert or position value is unset.
  Changes are saved to config.json and the watcher loads them automatically.</p>
  {notice}
  <section class="add-form">
    <h2>Add a stock</h2>
    <form method="post" action="/stock/add">
      <input type="hidden" name="token" value="{token}">
      <div class="fields">
        <label>Ticker symbol<input name="symbol" required maxlength="20" placeholder="e.g. MSFT"></label>
        {add_fields}
      </div>
      <button type="submit">Add stock</button>
    </form>
  </section>
  <h2>Your watchlist</h2>
  <input id="search" type="search" placeholder="Search tickers">
  <div id="stocks">{cards}</div>
  <script>
    document.getElementById("search").addEventListener("input", function () {{
      const query = this.value.trim().toLowerCase();
      document.querySelectorAll(".stock").forEach(function (stock) {{
        stock.hidden = !stock.dataset.symbol.includes(query);
      }});
    }});
  </script>
</body>
</html>"""


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "StockWatcher"
    sys_version = ""

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
            "form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
        )
        super().end_headers()

    def _respond(self, status, body):
        encoded = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _local_request(self):
        if self.headers.get("Host") not in ALLOWED_HOSTS:
            self._respond(403, "Local access only.")
            return False
        origin = self.headers.get("Origin")
        if origin and origin not in {f"http://{host}" for host in ALLOWED_HOSTS}:
            self._respond(403, "Invalid request origin.")
            return False
        return True

    def do_GET(self):
        if not self._local_request():
            return
        if urlsplit(self.path).path != "/":
            self._respond(404, "Not found.")
            return
        try:
            config = _read_config()
        except (OSError, json.JSONDecodeError, ValueError):
            log.exception("Could not load config.json for the dashboard")
            self._respond(500, "Could not read config.json; check the watcher terminal.")
            return
        query = parse_qs(urlsplit(self.path).query)
        self._respond(200, _page(config, query.get("saved", [""])[0]))

    def do_POST(self):
        if not self._local_request():
            return
        if urlsplit(self.path).path not in {"/stock/add", "/stock/update", "/stock/delete"}:
            self._respond(404, "Not found.")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._respond(400, "Invalid request size.")
            return
        if length <= 0 or length > MAX_FORM_BYTES:
            self._respond(413, "Invalid or oversized form.")
            return
        try:
            values = parse_qs(self.rfile.read(length).decode("utf-8"), keep_blank_values=True)
            supplied_token = _form_value(values, "token")
            if not secrets.compare_digest(supplied_token, FORM_TOKEN):
                self._respond(403, "Invalid form token. Reload the page and try again.")
                return
            action = urlsplit(self.path).path.rsplit("/", 1)[-1]
            message = update_config(action, values)
        except (OSError, json.JSONDecodeError):
            log.exception("Could not update config.json from the dashboard")
            self._respond(500, "Could not save config.json; check the watcher terminal.")
            return
        except ValueError as exc:
            try:
                config = _read_config()
            except (OSError, json.JSONDecodeError, ValueError):
                log.exception("Could not reload config.json after a dashboard validation error")
                self._respond(500, "Could not read config.json; check the watcher terminal.")
                return
            self._respond(400, _page(config, str(exc), error=True))
            return
        self.send_response(303)
        self.send_header("Location", "/?" + urlencode({"saved": message}))
        self.end_headers()


class LocalDashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def create_dashboard_server():
    return LocalDashboardServer((HOST, PORT), DashboardHandler)


def start_dashboard():
    server = create_dashboard_server()
    threading.Thread(target=server.serve_forever, name="stock-dashboard", daemon=True).start()
    log.info("Local stock editor: http://127.0.0.1:%d", PORT)
    return server


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    server = create_dashboard_server()
    log.info("Local stock editor: http://127.0.0.1:%d", PORT)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Stock editor stopped.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
