#!/usr/bin/env python3
"""Dec-16 six-hour paper sprint bot.

The hello message fixes capital and caps, each batch carries events for one
slot, and every reply echoes that batch seq with its orders.  The bot only
buys a young coin after several distinct wallets have already pushed net
SOL into its curve, keeps tickets small against the real reserve, rotates
through at least two dozen coins, and exits mechanically on strength,
weakness, staleness or age.  No randomness is used anywhere.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000
WINDOW = 320
MAX_POSITIONS = 5
TARGET_COINS = 26


class Coin:
    __slots__ = (
        "mint", "born", "seen", "last_trade", "trades", "first_price",
        "price", "real_quote", "flow", "prices", "creator", "entries",
        "last_exit", "complete",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.born = slot
        self.seen = slot
        self.last_trade = slot
        self.trades = 0
        self.first_price = 0.0
        self.price = 0.0
        self.real_quote = 0
        self.flow = deque()
        self.prices = deque()
        self.creator = ""
        self.entries = 0
        self.last_exit = -10 ** 9
        self.complete = False

    def note_price(self, slot, virtual_quote, virtual_token, real_quote):
        if virtual_token > 0 and virtual_quote > 0:
            self.price = virtual_quote / virtual_token
            if self.first_price <= 0:
                self.first_price = self.price
            if not self.prices or self.prices[-1][0] != slot:
                self.prices.append((slot, self.price))
            while self.prices and self.prices[0][0] < slot - 900:
                self.prices.popleft()
        if real_quote > 0:
            self.real_quote = real_quote

    def recent(self, slot):
        while self.flow and self.flow[0][0] < slot - WINDOW:
            self.flow.popleft()
        buy_sol = 0
        sell_sol = 0
        buyers = set()
        sellers = set()
        biggest_buy = 0
        for _, amount, is_buy, user in self.flow:
            if is_buy:
                buy_sol += amount
                buyers.add(user)
                biggest_buy = max(biggest_buy, amount)
            else:
                sell_sol += amount
                sellers.add(user)
        return buy_sol, sell_sol, buyers, sellers, biggest_buy

    def momentum(self, slot):
        old = None
        for at, price in self.prices:
            if at <= slot - 180:
                old = price
            else:
                break
        if old and old > 0 and self.price > 0:
            return self.price / old - 1.0
        return 0.0


class Bot:
    def __init__(self):
        self.coins = {}
        self.cash = 10 * LAMPORTS
        self.first_slot = None
        self.counter = 0
        self.pending = {}
        self.held_since = {}
        self.peak_gain = {}
        self.traded = set()
        self.sold_once = set()

    def coin(self, mint, slot):
        found = self.coins.get(mint)
        if found is None:
            found = Coin(mint, slot)
            self.coins[mint] = found
        return found

    def ingest(self, message):
        slot = int(message.get("slot", 0))
        if self.first_slot is None:
            self.first_slot = slot
        for fill in message.get("fills", []):
            self.pending.pop(fill.get("client_id", ""), None)
            if fill.get("status") == "filled":
                mint = fill.get("mint", "")
                if fill.get("side") == "buy":
                    self.traded.add(mint)
                    self.held_since.setdefault(mint, slot)
                elif fill.get("side") == "sell":
                    self.sold_once.add(mint)
                    self.held_since.pop(mint, None)
                    self.peak_gain.pop(mint, None)
                    target = self.coins.get(mint)
                    if target is not None:
                        target.last_exit = slot
        for event in message.get("events", []):
            kind = event.get("event")
            mint = event.get("mint", "")
            if not mint:
                continue
            coin = self.coin(mint, slot)
            coin.seen = slot
            if kind == "CreateEvent":
                coin.born = int(event.get("slot", slot))
                coin.creator = event.get("creator", "")
                coin.note_price(
                    slot,
                    int(event.get("virtual_quote_reserves", 0)),
                    int(event.get("virtual_token_reserves", 0)),
                    0,
                )
            elif kind == "TradeEvent":
                coin.last_trade = slot
                coin.trades += 1
                coin.flow.append((
                    slot,
                    int(event.get("quote_amount") or event.get("sol_amount") or 0),
                    bool(event.get("is_buy")),
                    event.get("user", ""),
                ))
                coin.note_price(
                    slot,
                    int(event.get("virtual_quote_reserves", 0)),
                    int(event.get("virtual_token_reserves", 0)),
                    int(event.get("real_quote_reserves", 0)),
                )
            elif kind == "CompleteEvent":
                coin.complete = True
        for mark in message.get("marks", []):
            coin = self.coin(mark.get("mint", ""), slot)
            coin.note_price(
                slot,
                int(mark.get("virtual_quote_reserves", 0)),
                int(mark.get("virtual_token_reserves", 0)),
                int(mark.get("real_quote_reserves", 0)),
            )
        account = message.get("account") or {}
        if account.get("cash_lamports") is not None:
            self.cash = int(account["cash_lamports"])
        return slot, account.get("positions", [])


    def order_id(self, tag):
        self.counter += 1
        return "%s-%d" % (tag, self.counter)

    def busy(self, mint):
        return any(m == mint for m in self.pending.values())

    def exits(self, slot, positions, orders):
        held = {p["mint"]: p for p in positions}
        elapsed = slot - (self.first_slot or slot)
        for mint in sorted(held):
            if len(orders) >= 14 or self.busy(mint):
                continue
            position = held[mint]
            tokens = int(position.get("token_amount", 0))
            cost = int(position.get("cost_lamports", 0))
            coin = self.coins.get(mint)
            if tokens <= 0 or coin is None or coin.price <= 0:
                continue
            value = coin.price * tokens
            gain = value / cost - 1.0 if cost > 0 else 0.0
            self.peak_gain[mint] = max(self.peak_gain.get(mint, gain), gain)
            peak = self.peak_gain[mint]
            age = slot - self.held_since.get(mint, slot)
            quiet = slot - coin.last_trade
            sell = False
            if elapsed > 52500 or coin.complete:
                sell = True
            elif gain >= 0.30:
                sell = True
            elif peak >= 0.16 and gain <= peak - 0.10:
                sell = True
            elif gain <= -0.12:
                sell = True
            elif age > 950 and gain < 0.05:
                sell = True
            elif age > 500 and quiet > 320:
                sell = True
            elif age > 2600:
                sell = True
            if sell:
                cid = self.order_id("exit")
                orders.append({
                    "side": "sell", "client_id": cid, "mint": mint,
                    "token_amount": str(tokens), "max_slippage_bps": 900,
                })
                self.pending[cid] = mint
        return held

    def score(self, coin, slot, relaxed):
        age = slot - coin.born
        if coin.complete or coin.price <= 0 or coin.entries >= 2:
            return None
        if slot - coin.last_exit < 700 or slot - coin.last_trade > 70:
            return None
        if coin.real_quote < int(1.6 * LAMPORTS):
            return None
        buy_sol, sell_sol, buyers, sellers, biggest = coin.recent(slot)
        net = buy_sol - sell_sol
        rise = coin.price / coin.first_price - 1.0 if coin.first_price > 0 else 0.0
        drift = coin.momentum(slot)
        young = 25 <= age <= 5200
        second_wave = 5200 < age <= 26000
        if relaxed:
            ok = (
                coin.trades >= 7 and len(buyers) >= 4
                and net >= int(0.16 * LAMPORTS)
                and sell_sol <= buy_sol * 0.62
                and -0.05 <= rise <= 2.6 and age <= 30000
            )
        elif young:
            ok = (
                coin.trades >= 13 and len(buyers) >= 8
                and net >= int(0.50 * LAMPORTS)
                and buy_sol >= int(0.75 * LAMPORTS)
                and sell_sol <= buy_sol * 0.42
                and biggest <= buy_sol * 0.50
                and 0.10 <= rise <= 1.8
            )
        elif second_wave:
            ok = (
                coin.trades >= 24 and len(buyers) >= 9
                and net >= int(0.85 * LAMPORTS)
                and sell_sol <= buy_sol * 0.45
                and drift >= 0.05 and rise <= 4.0
            )
        else:
            ok = False
        if not ok:
            return None
        breadth = min(len(buyers), 18)
        pressure = net / LAMPORTS
        freshness = 1.0 if young else 0.72
        return (pressure * (0.55 + breadth / 22.0) * freshness
                + max(drift, 0.0) * 1.7 - len(sellers) * 0.012)

    def entries(self, slot, held, orders):
        elapsed = slot - (self.first_slot or slot)
        if elapsed > 49500:
            return
        open_slots = MAX_POSITIONS - len(held)
        if open_slots <= 0:
            return
        need_coins = len(self.traded) < TARGET_COINS
        relaxed = need_coins and elapsed > 30000
        ranked = []
        for mint, coin in self.coins.items():
            if mint in held or self.busy(mint):
                continue
            if mint in self.sold_once and not need_coins:
                continue
            value = self.score(coin, slot, relaxed)
            if value is not None:
                ranked.append((-value, mint))
        ranked.sort()
        for _, mint in ranked[:open_slots]:
            if len(orders) >= 15:
                break
            coin = self.coins[mint]
            reserve_cap = int(coin.real_quote * 0.0085)
            cash_cap = int(self.cash * 0.045)
            ticket = min(int(0.11 * LAMPORTS), reserve_cap, cash_cap)
            if relaxed and mint not in self.traded:
                ticket = min(ticket, int(0.035 * LAMPORTS))
            if ticket < int(0.021 * LAMPORTS):
                continue
            cid = self.order_id("enter")
            orders.append({
                "side": "buy", "client_id": cid, "mint": mint,
                "quote_lamports": str(ticket), "max_slippage_bps": 650,
            })
            self.pending[cid] = mint
            coin.entries += 1
            self.cash -= ticket

    def handle(self, message):
        if message.get("type") == "hello":
            capital = (message.get("capital") or {}).get("lamports")
            if capital is not None:
                self.cash = int(capital)
            caps = message.get("caps") or {}
            if caps.get("max_open_positions"):
                global MAX_POSITIONS
                MAX_POSITIONS = min(5, int(caps["max_open_positions"]))
            return None
        if message.get("type") != "batch":
            return None
        slot, positions = self.ingest(message)
        orders = []
        held = self.exits(slot, positions, orders)
        self.entries(slot, held, orders)
        return {"type": "reply", "seq": int(message.get("seq", 0)),
                "orders": orders[:16]}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        reply = bot.handle(message)
        if reply is not None:
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()


if __name__ == "__main__":
    main()
