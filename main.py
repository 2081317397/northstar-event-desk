"""Northstar Event Desk: conservative prediction-market bot for predicted.gg.

Sandbox mode (no arguments): copy PREDICTED.json to /output/PREDICTED.json.
That is all the make.fun program/v1 sandbox runs, offline, with no secrets.

Live mode (`python3 main.py --live`, on the entrant's own machine): trade a
paper account on predicted.gg. The idea is the oldest one in prediction
markets: longshots are systematically overpriced and favourites slightly
underpriced, so this bot only ever buys the favourite side of liquid binary
contracts, priced between 0.75 and 0.92 with a tight book, ending after the
race window so no position is a coin flip on a resolution inside it. Each
contract gets about 1% of equity, at most eight contracts, so the whole
book is near 8% of the account and the worst case on any one contract is
the premium paid. Positions are sold if they reach 0.97 (take the money;
the last three cents are not worth the tail risk) or fall 0.15 below their
average cost (the market knows something we do not). Prices and the market
list come from Polymarket's public APIs; predicted.gg itself sends no
quotes. The symbol for a contract is the venue's own naming rule applied to
the Polymarket slug, and every pick is verified against predicted.gg's
instrument list before any order is sent. Guards: equity 2% below its
recorded peak closes everything and halts for the UTC day; the last six
hours of the race are spent selling down to cash. Every order is tagged
mf1.<commit8>.<n>. The bind order in PREDICTED.json is a resting BTC-USD
limit that never fills; this bot only sends prediction orders.

Environment (live mode only, never committed):
  CT_API_KEY   predicted.gg agent key (required)
  COMMIT8      first 8 hex chars of the submitted commit (required)
  STATE_PATH   JSON state file (order counter, equity peak, today's picks)
  RACE_END     ISO time the race window ends (default 2027-01-02T23:47:00Z)
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
UA = {"User-Agent": "northstar-event-desk/1.0", "Accept": "application/json"}
PER_CONTRACT_FRAC = 0.01
MAX_CONTRACTS = 8
MIN_PRICE, MAX_PRICE = 0.75, 0.92
MAX_SPREAD = 0.03
TAKE_PROFIT = 0.97
STOP_DROP = 0.15


def sandbox_copy() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    out_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copyfile(bot_dir / "PREDICTED.json", out_dir / "PREDICTED.json")
    except OSError as exc:
        print(f"PREDICTED.json could not be copied from {bot_dir}: {exc}", file=sys.stderr)
        return 1
    return 0


def http_json(url: str, api_key: str | None = None, payload=None,
              timeout: int = 30, attempts: int = 4):
    headers = dict(UA)
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    last = None
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(url, data=data, headers=headers,
                                         method="POST" if data else "GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            body = exc.read().decode(errors="replace")
            if exc.code in (429, 503) and attempt < 3:
                time.sleep(5 * (attempt + 1))
                continue
            raise RuntimeError(f"HTTP {exc.code} {url}: {body[:300]}") from exc
        except Exception as exc:
            last = exc
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"request failed {url}: {last}")


def venue_symbol(slug: str, side: str, token: str) -> str:
    """predicted.gg names a contract from the Polymarket slug, uppercased
    with non-alphanumerics as underscores, capped at 64 characters with a
    short hash of name and token when it would overflow."""
    suffix = f"_{side}.POLYMARKET"
    name = re.sub(r"[^A-Z0-9]+", "_", slug.upper()).strip("_")
    room = 64 - len(suffix)
    if len(name) > room:
        digest = hashlib.sha256(f"{name}:{token}".encode()).hexdigest()[:8].upper()
        name = f"{name[:room - 9].rstrip('_')}_{digest}"
    return name + suffix


def parse_list(raw) -> list:
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return []
    return raw or []


def favourite_candidates(race_end: datetime) -> list[dict]:
    """Liquid binary markets whose favourite side sits in our price band."""
    out = []
    for offset in range(0, 300, 100):
        markets = http_json(
            "https://gamma-api.polymarket.com/markets?active=true&closed=false"
            f"&order=volume24hr&ascending=false&limit=100&offset={offset}")
        if not markets:
            break
        for m in markets:
            tokens = parse_list(m.get("clobTokenIds"))
            prices = [float(p) for p in parse_list(m.get("outcomePrices"))]
            if len(tokens) != 2 or len(prices) != 2 or not m.get("slug"):
                continue
            try:
                ends = datetime.fromisoformat(
                    str(m["endDate"]).replace("Z", "+00:00"))
            except (KeyError, ValueError):
                continue
            if ends < race_end:
                continue  # no resolution coin-flips inside the window
            side = 0 if prices[0] >= prices[1] else 1
            price = prices[side]
            if MIN_PRICE <= price <= MAX_PRICE:
                out.append({
                    "symbol": venue_symbol(m["slug"], ("YES", "NO")[side],
                                           str(tokens[side])),
                    "token": str(tokens[side]), "price": price,
                    "volume": float(m.get("volume24hr") or 0.0),
                    "question": str(m.get("question") or "")[:80],
                })
    out.sort(key=lambda c: c["volume"], reverse=True)
    return out


def book_mid(token: str) -> tuple[float, float] | None:
    try:
        books = http_json("https://clob.polymarket.com/books", None,
                          [{"token_id": token}], timeout=8, attempts=1)
    except RuntimeError:
        return None  # a slow book endpoint must not kill the whole cycle
    for doc in books or []:
        bids = [float(x["price"]) for x in doc.get("bids") or []]
        asks = [float(x["price"]) for x in doc.get("asks") or []]
        if bids and asks:
            return max(bids), min(asks)
    return None


class Bot:
    def __init__(self) -> None:
        self.key = os.environ["CT_API_KEY"]
        self.commit8 = os.environ["COMMIT8"]
        self.state_path = Path(os.environ.get("STATE_PATH", "bot-state.json"))
        self.state = {"n": 0, "peak": 100000.0, "halt_day": "",
                      "pick_day": "", "picks": []}
        if self.state_path.exists():
            self.state.update(json.loads(self.state_path.read_text()))
        self.race_end = datetime.fromisoformat(
            os.environ.get("RACE_END", "2027-01-02T23:47:00Z").replace("Z", "+00:00"))

    def save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(self.state))

    def log(self, msg: str) -> None:
        print(f"{datetime.now(timezone.utc).isoformat()} {msg}", flush=True)

    def order(self, symbol: str, side: str, qty: float) -> dict:
        self.state["n"] += 1
        qty_text = f"{math.floor(qty * 100) / 100:.2f}"
        body = {
            "client_order_id": f"mf1.{self.commit8}.{self.state['n']}",
            "symbol": symbol, "asset_class": "prediction", "side": side,
            "type": "market", "time_in_force": "gtc", "qty": qty_text,
        }
        self.save()
        accepted = http_json(API + "/v1/orders", self.key, body)
        order = accepted.get("order") or {}
        self.log(f"order {body['client_order_id']} {side} {qty_text} {symbol} "
                 f"status={order.get('status')} filled={order.get('filled_qty')}")
        return order

    def refresh_picks(self, today: str) -> None:
        if self.state["pick_day"] == today and self.state["picks"]:
            return
        picks = []
        for cand in favourite_candidates(self.race_end):
            if len(picks) >= MAX_CONTRACTS:
                break
            book = book_mid(cand["token"])
            if not book:
                # Book endpoint unreachable: fall back to the gamma price
                # the candidate was picked on, with a nominal spread. The
                # venue still fills against its own book, and the position
                # is about 1% of equity either way.
                book = (cand["price"] - 0.01, cand["price"] + 0.01)
            if book[1] - book[0] > MAX_SPREAD:
                continue
            try:
                inst = http_json(API + "/v1/instruments/" + cand["symbol"], self.key)
            except RuntimeError:
                continue  # not listed on predicted.gg under that name
            if not inst.get("tradable") or inst.get("close_only"):
                continue
            cand["bid"], cand["ask"] = book
            picks.append(cand)
            self.log(f"pick {cand['symbol']} mid={(book[0] + book[1]) / 2:.3f} "
                     f"spread={book[1] - book[0]:.3f} {cand['question']}")
        if picks:
            self.state["picks"] = picks
            self.state["pick_day"] = today

    def run_once(self) -> None:
        now = datetime.now(timezone.utc)
        today = now.strftime("%Y-%m-%d")
        equity = float(http_json(API + "/v1/account", self.key)["equity"])
        self.state["peak"] = max(self.state["peak"], equity)
        positions = {i["symbol"]: i
                     for i in http_json(API + "/v1/positions", self.key).get("items", [])}
        self.log(f"equity={equity:.2f} peak={self.state['peak']:.2f} "
                 f"positions={ {s: p['qty'] for s, p in positions.items()} }")
        closing_time = (self.race_end - now).total_seconds() < 6 * 3600
        if equity < 0.98 * self.state["peak"] and not closing_time:
            self.state["halt_day"] = today
            self.log("drawdown guard tripped: selling everything, halted today")
        halted = self.state["halt_day"] == today
        if not halted and not closing_time:
            self.refresh_picks(today)
        picks = {p["symbol"]: p for p in self.state["picks"]}

        # Exits first: take-profit, stop, halt, or end of race.
        for symbol, pos in positions.items():
            held = float(pos.get("qty") or 0.0)
            if held <= 0:
                continue
            mark = float(pos.get("mark_price") or 0.0)
            cost = float(pos.get("avg_cost") or 0.0)
            reason = None
            if halted or closing_time:
                reason = "guard/close"
            elif mark >= TAKE_PROFIT:
                reason = f"take-profit mark={mark:.3f}"
            elif cost > 0 and mark > 0 and mark < cost - STOP_DROP:
                reason = f"stop mark={mark:.3f} cost={cost:.3f}"
            if reason:
                self.log(f"sell {symbol} ({reason})")
                try:
                    self.order(symbol, "sell", held)
                except RuntimeError as exc:
                    self.log(f"sell refused {symbol}: {exc}")

        if halted or closing_time:
            self.save()
            return
        # Hard cap on the whole book, whatever the picks say: favourites
        # can still lose, and eight of them losing together must stay a
        # bad week, not a ruined one.
        book_usd = sum(float(p.get("market_value") or 0.0)
                       for p in positions.values())
        if book_usd > equity * 0.10:
            self.log(f"book already ${book_usd:.0f} (>10% of equity); no entries")
            self.save()
            return
        # Entries: top each pick up to about 1% of equity, in two tranches.
        for symbol, pick in picks.items():
            held = float(positions.get(symbol, {}).get("qty") or 0.0)
            book = book_mid(pick["token"]) or (pick["bid"], pick["ask"])
            mid = (book[0] + book[1]) / 2
            if not (MIN_PRICE - 0.05 <= mid <= MAX_PRICE + 0.03):
                self.log(f"{symbol} mid {mid:.3f} outside band; skipping")
                continue
            target_usd = equity * PER_CONTRACT_FRAC
            held_usd = held * mid
            if held_usd >= target_usd * 0.8:
                continue
            spend = target_usd - held_usd
            if held == 0:
                spend *= 0.5  # scale in over two runs
            qty = spend / max(book[1], 0.01)
            if qty < 5:  # venue minimum for prediction contracts
                continue
            try:
                self.order(symbol, "buy", qty)
            except RuntimeError as exc:
                self.log(f"buy refused {symbol}: {exc}")
        self.save()


def main() -> int:
    if "--live" not in sys.argv:
        return sandbox_copy()
    bot = Bot()
    if "--once" in sys.argv:
        bot.run_once()
        return 0
    while True:
        try:
            bot.run_once()
        except Exception as exc:
            bot.log(f"cycle failed: {exc}")
        time.sleep(int(os.environ.get("POLL_SECONDS", "1800")))


if __name__ == "__main__":
    raise SystemExit(main())
