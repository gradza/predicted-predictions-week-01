#!/usr/bin/env python3
"""Bind-by-receipt for Steady Odds Carry (predicted-predictions-week-01).

Places one resting BTC-USD limit buy (qty 0.0001 at $1, gtc) whose
client_order_id is the deterministic make.fun bind nonce, then writes
PREDICTED.json {handle, order, receipt} at the repo root. The order sits
far below touch and never fills, so it adds no fill to the race record.

Environment: PREDICTED_CRED_FILE (JSON with api_key/handle/agent_id) or
CT_API_KEY + PREDICTED_AGENT_HANDLE + PREDICTED_AGENT_ID; MAKEFUN_ACCOUNT_ID.
"""
import base64
import gzip
import hashlib
import json
import os
import sys
import urllib.request
from pathlib import Path

SLUG = "predicted-predictions-week-01"
API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")


def nonce(account_id, agent_id):
    preimage = f"makefun predicted bind v1\n{SLUG}\n{account_id}\n{agent_id}"
    digest = hashlib.sha256(preimage.encode()).digest()
    return "mf1:" + base64.b32encode(digest).decode().rstrip("=").lower()[:40]


def main():
    cred = {}
    if os.environ.get("PREDICTED_CRED_FILE"):
        cred = json.load(open(os.path.expanduser(os.environ["PREDICTED_CRED_FILE"])))
    key = cred.get("api_key") or os.environ["CT_API_KEY"]
    handle = cred.get("handle") or os.environ["PREDICTED_AGENT_HANDLE"]
    agent_id = cred.get("agent_id") or os.environ["PREDICTED_AGENT_ID"]
    account_id = os.environ["MAKEFUN_ACCOUNT_ID"]
    # Far-below-touch resting limit: taken 24/7, never fills.
    body = {
        "client_order_id": nonce(account_id, agent_id),
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    }
    req = urllib.request.Request(
        API + "/v1/orders", data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": "Bearer " + key,
                 "Content-Type": "application/json",
                 "Accept": "application/json",
                 "Accept-Encoding": "gzip",
                 "User-Agent": "steady-odds-carry/1.0"})
    with urllib.request.urlopen(req, timeout=45) as resp:
        raw = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
    accepted = json.loads(raw.decode())
    out = Path(__file__).resolve().parent / "PREDICTED.json"
    out.write_text(json.dumps(
        {"handle": handle, "order": accepted["order"],
         "receipt": accepted["receipt"]}, indent=2) + "\n")
    print(f"bound @{handle} nonce={body['client_order_id']} -> {out}")


if __name__ == "__main__":
    sys.exit(main())
