#!/usr/bin/env python3
"""Steady Odds Carry: conservative favorite-carry bot for predicted-predictions-week-01.

Runs outside the make.fun sandbox against predicted.gg (paper) with prices
from Polymarket's public gamma API. Stdlib only.

Idea: gamma=10 scoring punishes variance hard, so this bot does not hunt
lottery tickets. It holds a diversified basket of heavy favorites (the side
of a binary contract priced roughly 0.90-0.99), sized small per name, and
lets time decay / settlement carry pull prices toward 1. A position is
trimmed into strength near 0.985 only when it was entered cheaply
(avg_cost <= 0.97) and resolves inside the race window, so a name bought
near par is never sold and deterministically re-bought next cycle (the
trim/rebuy churn this guard exists to prevent). Positions are cut if the
thesis breaks below 0.80.

Environment (no secrets in code or repo):
  PREDICTED_CRED_FILE  JSON file (mode 600) holding {"api_key": ...}
  CT_API_KEY           alternative: the key directly
  RACE_COMMIT8         first 8 hex chars of the submitted commit
  BOT_STATE_FILE       persistent JSON state (counter, start equity, ...)
  BOT_DRY_RUN=1        print planned orders, never POST
  POLL_INTERVAL_SEC    seconds between cycles (default 420)
"""

import gzip
import hashlib
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
GAMMA = "https://gamma-api.polymarket.com/markets"
UA = "steady-odds-carry/1.0"
# One cycle every ~7 minutes: favorites move slowly, churn only adds spread.
CYCLE_SEC = max(60, int(os.environ.get("POLL_INTERVAL_SEC", "420")))
DRY = os.environ.get("BOT_DRY_RUN") == "1"
NO_NEW_AFTER = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc).timestamp()
RACE_DEADLINE = datetime(2027, 1, 2, 23, 47, tzinfo=timezone.utc).timestamp()

# Basket construction.
BAND_LO, BAND_HI = 0.90, 0.965        # primary favorite band
CARRY_HI = 0.99                       # near-certain tier cap: never buy >0.99
MIN_HOURS_TO_END = 48                 # never open into a <48h binary jump
MAX_NAMES = 26
TARGET_INVESTED = 0.30                # fraction of equity across the basket
CAP_PER_NAME = 0.015                  # fraction of equity per contract
MIN_ORDER_USD = 250.0
TRIM_AT = 0.985                       # lock in carry near par ...
TRIM_AVG_COST_MAX = 0.97              # ... only if entered at/below this
EXIT_BELOW = 0.80                     # thesis broken: cut the tail
COOLDOWN_SEC = 3600                   # no repeat non-exit order per symbol/hour
# Correlated clusters: cap how many names share one story.
CLUSTERS = [
    ("cuba", ("CUBA", "CUBAN", "DIAZ", "DAZ_CANEL", "MADURO")),
    ("iran", ("IRAN", "HOUTHI")),
    ("btc", ("BITCOIN", "SATOSHI")),
    ("french", ("FRENCH_PR",)),
    ("fed", ("FED_", "FEDERAL")),
]
CLUSTER_CAP = 5


def log(msg):
    print(f"[{datetime.now(timezone.utc).isoformat()}] {msg}", flush=True)


def http_json(url, key=None, payload=None, tries=6):
    """JSON over HTTPS with gzip; the venue truncates plain chunked replies,
    so ask for gzip explicitly and retry transient drops with backoff."""
    last = None
    for attempt in range(tries):
        headers = {"Accept": "application/json", "User-Agent": UA,
                   "Accept-Encoding": "gzip"}
        if key:
            headers["Authorization"] = "Bearer " + key
        data = None
        if payload is not None:
            data = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method="POST" if data else "GET")
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return json.loads(raw.decode())
        except urllib.error.HTTPError as exc:
            body = exc.read().decode(errors="replace")[:300]
            raise RuntimeError(f"HTTP {exc.code} {url.split('?')[0]}: {body}")
        except Exception as exc:  # IncompleteRead, resets, timeouts
            last = exc
            time.sleep(min(20, 1.5 * (attempt + 1)))
    raise RuntimeError(f"request failed after {tries} tries: {last}")


def load_key():
    path = os.environ.get("PREDICTED_CRED_FILE", "")
    if path:
        with open(os.path.expanduser(path)) as fh:
            return json.load(fh)["api_key"]
    key = os.environ.get("CT_API_KEY", "").strip()
    if not key:
        raise RuntimeError("set PREDICTED_CRED_FILE or CT_API_KEY")
    return key


class State:
    """Persistent bits that must survive restarts: the order counter (tags
    must never repeat), the equity rails' reference point, halt flag, and
    per-symbol last-order times for the anti-churn cooldown. Everything
    else is re-derived from the positions API each cycle."""

    def __init__(self, path):
        self.path = path
        self.counter = 0
        self.start_equity = None
        self.halted = False
        self.trimmed = False
        self.last_order = {}
        if path and os.path.exists(path):
            try:
                doc = json.load(open(path))
                self.counter = int(doc.get("counter", 0))
                self.start_equity = doc.get("start_equity")
                self.halted = bool(doc.get("halted", False))
                self.trimmed = bool(doc.get("trimmed", False))
                self.last_order = doc.get("last_order", {})
            except Exception as exc:
                log(f"state file unreadable ({exc}); reseeding counter from clock")
        if self.counter <= 0:
            # Fresh or lost state: start from a clock-based value so a
            # restarted bot can never reuse an earlier client_order_id.
            self.counter = int(time.time()) % 1_000_000

    def save(self):
        if not self.path:
            return
        tmp = self.path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({"counter": self.counter,
                       "start_equity": self.start_equity,
                       "halted": self.halted, "trimmed": self.trimmed,
                       "last_order": self.last_order}, fh)
        os.replace(tmp, self.path)

    def next_tag(self, commit8):
        self.counter += 1
        self.save()
        return f"mf1.{commit8}.{self.counter}"


def symbol_for(slug, side, token):
    """predicted.gg symbol for one side of a Polymarket market: slug upper-
    cased with non-alphanumerics folded to '_', truncated with a hash tail
    when the 64-char budget (including _YES.POLYMARKET) would overflow."""
    suffix = f"_{side}.POLYMARKET"
    name = re.sub(r"[^A-Z0-9]+", "_", slug.upper()).strip("_")
    room = 64 - len(suffix)
    if len(name) > room:
        tail = hashlib.sha256(f"{name}:{token}".encode()).hexdigest()[:8].upper()
        name = name[:room - 9].rstrip("_") + "_" + tail
    return name + suffix


def cluster_of(symbol):
    for name, needles in CLUSTERS:
        if any(n in symbol for n in needles):
            return name
    return symbol  # singleton cluster


def fetch_universe(key):
    """Open prediction instruments joined with Polymarket gamma prices."""
    listed, cursor = [], ""
    while True:
        path = "/v1/instruments?asset_class=prediction&resolution_status=open&limit=500"
        if cursor:
            path += "&cursor=" + urllib.parse.quote(cursor)
        page = http_json(API + path, key)
        listed.extend(page.get("items", []))
        if not page.get("has_more") or not page.get("next_cursor"):
            break
        cursor = page["next_cursor"]
    tradable = {i["symbol"] for i in listed
                if i.get("tradable") and not i.get("close_only")}
    priced = {}
    for offset in range(0, 2000, 100):
        markets = http_json(
            f"{GAMMA}?active=true&closed=false&order=volume24hr"
            f"&ascending=false&limit=100&offset={offset}")
        if not markets:
            break
        for m in markets:
            tokens = m.get("clobTokenIds") or []
            if isinstance(tokens, str):
                tokens = json.loads(tokens)
            prices = m.get("outcomePrices") or []
            if isinstance(prices, str):
                prices = json.loads(prices)
            if not m.get("slug") or len(tokens) != 2 or len(prices) != 2:
                continue
            if m.get("umaResolutionStatus") in ("proposed", "disputed"):
                continue
            ends = 0.0
            if m.get("endDate"):
                try:
                    ends = datetime.fromisoformat(
                        m["endDate"].replace("Z", "+00:00")).timestamp()
                except ValueError:
                    ends = 0.0
            for idx, side in enumerate(("YES", "NO")):
                sym = symbol_for(m["slug"], side, tokens[idx])
                if sym in tradable:
                    priced[sym] = {
                        "price": float(prices[idx]),
                        "ends": ends,
                        "volume": float(m.get("volume24hr") or 0),
                        "liquidity": float(m.get("liquidity") or 0),
                    }
        if len(priced) >= len(tradable):
            break
    return priced


def candidates(universe, now):
    """Rank favorite sides: in-band first (more carry per name), then the
    near-certain settlement tier; inside a tier prefer sooner resolution
    (carry realized inside the race) and deeper volume."""
    rows = []
    for sym, info in universe.items():
        price, ends = info["price"], info["ends"]
        if ends and ends - now < MIN_HOURS_TO_END * 3600:
            continue
        if BAND_LO <= price <= BAND_HI:
            tier = 0
        elif BAND_HI < price <= CARRY_HI and ends and ends - now <= 14 * 86400:
            tier = 1
        else:
            continue
        rows.append((tier, ends or now + 365 * 86400, -info["volume"], sym, info))
    rows.sort(key=lambda r: (r[0], r[1], r[2]))
    return rows


def avg_cost_of(item, qty):
    """Per-unit average entry cost from a positions-API row, or None.

    The venue reports it as avg_cost; accept the obvious aliases too. A
    value above 1 can only be a total cost basis for a binary contract,
    so divide by qty in that case. Unknown cost returns None, and the
    trim rule treats None as not eligible (fail-safe: never churn)."""
    for field in ("avg_cost", "average_cost", "avg_price", "average_price",
                  "entry_price", "cost_basis", "total_cost"):
        raw = item.get(field)
        if raw is None:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if value <= 0:
            continue
        if value > 1.0 and qty > 0 and value / qty <= 1.0:
            value = value / qty
        return value
    return None


class Bot:
    def __init__(self):
        self.key = load_key()
        self.commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{8}", self.commit8):
            raise RuntimeError("RACE_COMMIT8 must be 8 hex chars")
        self.state = State(os.environ.get("BOT_STATE_FILE", ""))

    def order(self, symbol, side, notional=None, qty=None):
        tag = self.state.next_tag(self.commit8)
        body = {"client_order_id": tag, "symbol": symbol,
                "asset_class": "prediction", "side": side,
                "type": "market", "time_in_force": "gtc"}
        if notional is not None:
            body["notional"] = f"{notional:.2f}"
        else:
            body["qty"] = qty
        size = body.get("notional") or body.get("qty")
        if DRY:
            log(f"DRY {side} {size} {symbol} tag={tag}")
            self.state.last_order[symbol] = time.time()
            self.state.save()
            return {"dry": True}
        accepted = http_json(API + "/v1/orders", self.key, body)
        self.state.last_order[symbol] = time.time()
        self.state.save()
        order = accepted.get("order", {})
        log(f"{side} {size} {symbol} tag={tag} status={order.get('status')}")
        return accepted

    def cycle(self):
        now = time.time()
        account = http_json(API + "/v1/account", self.key)
        equity = float(account.get("equity") or 0)
        if equity <= 0:
            raise RuntimeError("equity unavailable")
        if self.state.start_equity is None:
            self.state.start_equity = equity
            self.state.save()
            log(f"start equity recorded: {equity:.2f}")
        positions = {}
        for item in http_json(API + "/v1/positions", self.key).get("items", []):
            qty = float(item.get("qty") or 0)
            if qty > 0:
                positions[item["symbol"]] = (qty, str(item.get("qty")),
                                             avg_cost_of(item, qty))
        universe = fetch_universe(self.key)
        invested = sum(q * universe.get(s, {}).get("price", 0)
                       for s, (q, _, _) in positions.items())
        drawdown = (self.state.start_equity - equity) / self.state.start_equity
        log(f"equity={equity:.2f} positions={len(positions)} "
            f"invested~{invested:.0f} ({invested / equity:.1%}) "
            f"dd={drawdown:.2%} halted={self.state.halted}")

        # Risk rails first: they override every other rule.
        if drawdown >= 0.035 and not self.state.halted:
            log("RAIL: -3.5% reached, flattening and halting")
            for sym, (_, qty_text, _) in list(positions.items()):
                self.order(sym, "sell", qty=qty_text)
            self.state.halted = True
            self.state.save()
            return
        if self.state.halted:
            return
        if drawdown >= 0.02 and not self.state.trimmed:
            log("RAIL: -2% reached, trimming half of every position")
            for sym, (qty, _, _) in list(positions.items()):
                half = math.floor(qty * 50) / 100.0
                if half > 0:
                    self.order(sym, "sell", qty=f"{half:.2f}")
            self.state.trimmed = True
            self.state.save()
            return
        no_add = drawdown >= 0.02 or now >= NO_NEW_AFTER

        # Exits and trims on what we hold (cooldown does not block exits).
        for sym, (qty, qty_text, avg_cost) in list(positions.items()):
            info = universe.get(sym)
            if not info:
                continue
            if info["price"] < EXIT_BELOW:
                log(f"exit {sym}: price {info['price']:.3f} below {EXIT_BELOW}")
                self.order(sym, "sell", qty=qty_text)
                positions.pop(sym)
            elif info["price"] >= TRIM_AT and avg_cost is not None and \
                    avg_cost <= TRIM_AVG_COST_MAX and info["ends"] and \
                    info["ends"] - now > 3 * 86400 and \
                    info["ends"] <= RACE_DEADLINE:
                # Bank carry only on a cheap entry resolving inside the
                # race. A name bought near par (avg_cost > 0.97) is held:
                # trimming it would just re-buy it next cycle at the same
                # price, paying spread/fees each loop. Contracts ending
                # after the race deadline, or within 3 days, are likewise
                # left alone (the latter settle at 1).
                log(f"trim {sym}: price {info['price']:.3f} near par, "
                    f"avg_cost {avg_cost:.3f}")
                self.order(sym, "sell", qty=qty_text)
                positions.pop(sym)

        if no_add:
            log("no new positions (rail or late-window rule)")
            return

        # Fill the basket toward the invested target, respecting caps.
        held_value = {s: q * universe.get(s, {}).get("price", 0)
                      for s, (q, _, _) in positions.items()}
        total = sum(held_value.values())
        cluster_count = {}
        for sym in positions:
            cluster_count[cluster_of(sym)] = cluster_count.get(cluster_of(sym), 0) + 1
        for tier, ends, _negvol, sym, info in candidates(universe, now):
            if len(positions) >= MAX_NAMES or total >= TARGET_INVESTED * equity:
                break
            if sym in positions:
                continue
            if cluster_count.get(cluster_of(sym), 0) >= CLUSTER_CAP:
                continue
            if now - self.state.last_order.get(sym, 0) < COOLDOWN_SEC:
                continue
            # In-band names earn more carry; the near-certain tier
            # (0.965-0.99, capped by CARRY_HI) is steadier and smaller.
            if tier == 0:
                frac = CAP_PER_NAME
            else:
                frac = CAP_PER_NAME * 0.8
            notional = min(frac * equity, TARGET_INVESTED * equity - total)
            if notional < MIN_ORDER_USD:
                continue
            log(f"open {sym} @~{info['price']:.3f} tier={tier} "
                f"ends={datetime.fromtimestamp(ends, timezone.utc).date()}")
            try:
                self.order(sym, "buy", notional=notional)
            except Exception as exc:
                log(f"buy refused {sym}: {exc}")
                continue
            positions[sym] = (notional / max(info["price"], 0.01), "",
                              info["price"])
            cluster_count[cluster_of(sym)] = cluster_count.get(cluster_of(sym), 0) + 1
            total += notional


def main():
    bot = Bot()
    log(f"Steady Odds Carry starting commit8={bot.commit8} dry={DRY} "
        f"cycle={CYCLE_SEC}s counter={bot.state.counter}")
    while True:
        try:
            bot.cycle()
        except Exception as exc:
            log(f"cycle error (continuing): {exc}")
        if os.environ.get("ONCE") == "1":
            break
        time.sleep(CYCLE_SEC)
    return 0


if __name__ == "__main__":
    sys.exit(main())
