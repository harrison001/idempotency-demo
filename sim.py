#!/usr/bin/env python3
"""Idempotency keys vs idempotent operations: a fault-injection simulation.

A client places N orders against a payment endpoint. Each order is retried until it
gets an answer. The same deterministic fault schedule is replayed against five server
designs, and we count how many orders the payment provider actually charged twice.

Faults, drawn per attempt from a seeded RNG (identical for every design):
  lost     the server finishes, the response is lost on the way back, client retries
  overlap  the client times out while the server is still working and sends a retry
           that runs between the server's key check and its charge
  crash    the server process dies after the provider charged the card, before it
           wrote anything down

Standard library only:  python3 sim.py   (see --help)
"""
import argparse
import os
import random
import sqlite3
import tempfile

LEASE = 60      # seconds a 'pending' reservation is honoured before a retry takes over
BACKOFF = 30    # seconds the client waits between attempts
MAX_ATTEMPTS = 8


class Crash(Exception):
    """The server process died."""


class InProgress(Exception):
    """409: another attempt holds the reservation."""


class Provider:
    """External payment processor. Its ledger is the ground truth: money that moved."""

    def __init__(self):
        self.charges = []      # (charge_id, order_id)
        self.by_key = {}       # provider-side idempotency keys

    def charge(self, order_id, idem_key=None):
        if idem_key is not None and idem_key in self.by_key:
            return self.by_key[idem_key]
        cid = f"ch_{len(self.charges) + 1}"
        self.charges.append((cid, order_id))
        if idem_key is not None:
            self.by_key[idem_key] = cid
        return cid

    def times_charged(self, order_id):
        return sum(1 for _, o in self.charges if o == order_id)


class Server:
    """Each handler is a generator. It yields at two points so the harness can inject
    faults exactly there: 'checked' (after the key check) and 'charged' (after the
    money moved, before the server recorded it)."""

    def __init__(self, design, provider):
        self.design, self.provider = design, provider
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.db.execute("CREATE TABLE idem (key TEXT PRIMARY KEY, status TEXT, response TEXT, at INTEGER)")
        # one-transaction keeps its ledger in a real file so every request can open its
        # own connection, the way separate server workers would.
        self.path = os.path.join(tempfile.mkdtemp(), "ledger.db")
        c = sqlite3.connect(self.path, isolation_level=None)
        c.execute("CREATE TABLE ledger (order_id TEXT UNIQUE, charge_id TEXT)")
        c.close()

    def handle(self, key, order_id, now):
        return getattr(self, self.design.replace("-", "_"))(key, order_id, now)

    # 1. No key. "Retry until it works."
    def naive(self, key, order_id, now):
        yield "checked"
        cid = self.provider.charge(order_id)
        yield "charged"
        return cid

    # 2. The common pattern: look the key up, do the work, cache the response.
    def key_cache(self, key, order_id, now):
        row = self.db.execute("SELECT response FROM idem WHERE key=?", (key,)).fetchone()
        if row:
            return row[0]
        yield "checked"
        cid = self.provider.charge(order_id)
        yield "charged"
        self.db.execute("INSERT OR IGNORE INTO idem VALUES (?, 'done', ?, ?)", (key, cid, now))
        return cid

    # 3. Reserve the key atomically first, so concurrent retries see 'pending'.
    def key_reserve(self, key, order_id, now, provider_key=None, takeover=True):
        try:
            self.db.execute("INSERT INTO idem VALUES (?, 'pending', NULL, ?)", (key, now))
        except sqlite3.IntegrityError:
            status, response, at = self.db.execute(
                "SELECT status, response, at FROM idem WHERE key=?", (key,)).fetchone()
            if status == "done":
                return response
            if now - at < LEASE or not takeover:
                raise InProgress()
            # The holder looks dead. Take the reservation over and redo the work.
            self.db.execute("UPDATE idem SET at=? WHERE key=?", (now, key))
        yield "checked"
        cid = self.provider.charge(order_id, idem_key=provider_key)
        yield "charged"
        self.db.execute("UPDATE idem SET status='done', response=? WHERE key=?", (cid, key))
        return cid

    # 3b. Same reservation, but never take over a stale one. No double charge is
    #     possible, so the cost shows up elsewhere: the card was charged and the
    #     client was never told.
    def key_reserve_strict(self, key, order_id, now):
        return (yield from self.key_reserve(key, order_id, now, takeover=False))

    # 4. Same as 3, but the dedup also happens where the effect lands: the provider
    #    receives a key derived from the caller's intent and collapses repeats.
    def intent_keyed(self, key, order_id, now):
        return (yield from self.key_reserve(key, order_id, now, provider_key=f"intent-{key}"))

    # 5. The effect and its record commit in one transaction (local ledger, no
    #    external provider). A crash rolls both back; UNIQUE(order_id) blocks repeats.
    def one_transaction(self, key, order_id, now):
        db = sqlite3.connect(self.path, isolation_level=None, timeout=0)
        try:
            db.execute("BEGIN IMMEDIATE")      # a concurrent attempt fails here: "locked"
        except sqlite3.OperationalError:
            db.close()
            raise InProgress()
        try:
            row = db.execute("SELECT charge_id FROM ledger WHERE order_id=?", (order_id,)).fetchone()
            if row:
                db.execute("COMMIT")
                return row[0]
            yield "checked"
            cid = f"ledger_{order_id}"
            db.execute("INSERT INTO ledger VALUES (?, ?)", (order_id, cid))
            yield "charged"
            db.execute("COMMIT")
            return cid
        except BaseException:
            db.execute("ROLLBACK")
            raise
        finally:
            db.close()

    def times_charged(self, order_id):
        if self.design == "one-transaction":
            c = sqlite3.connect(self.path)
            n = c.execute("SELECT COUNT(*) FROM ledger WHERE order_id=?", (order_id,)).fetchone()[0]
            c.close()
            return n
        return self.provider.times_charged(order_id)


def run_to(gen, stop=None):
    """Advance a handler generator to checkpoint `stop`, or to completion."""
    try:
        while True:
            point = next(gen)
            if point == stop:
                return ("paused", None)
    except StopIteration as done:
        return ("done", done.value)


DESIGNS = ["naive", "key-cache", "key-reserve", "key-reserve-strict", "intent-keyed", "one-transaction"]


def simulate(design, orders, p_lost, p_overlap, p_crash, seed):
    provider = Provider()
    server = Server(design, provider)
    now = 0
    gave_up = 0
    gave_up_orders = set()
    for i in range(orders):
        key, order_id = f"k{i}", f"o{i}"
        for attempt in range(MAX_ATTEMPTS):
            r = random.Random(f"{seed}-{i}-{attempt}")   # same faults for every design
            fault = r.random()
            now += 1
            try:
                gen = server.handle(key, order_id, now)
                if fault < p_crash:
                    run_to(gen, "charged")
                    gen.throw(Crash())                    # process dies, nothing after runs
                if fault < p_crash + p_overlap:
                    state, _ = run_to(gen, "checked")
                    if state == "paused":
                        try:                              # the client's early retry
                            run_to(server.handle(key, order_id, now + 1))
                        except InProgress:
                            pass
                    run_to(gen)
                    break                                 # original finishes, client gets it
                state, _ = run_to(gen)
                if fault < p_crash + p_overlap + p_lost:
                    raise TimeoutError()                  # done, but the response was lost
                break
            except (Crash, InProgress, TimeoutError):
                now += BACKOFF
        else:
            gave_up += 1
            gave_up_orders.add(order_id)
    counts = [server.times_charged(f"o{i}") for i in range(orders)]
    return {
        "design": design,
        "double": sum(c > 1 for c in counts),
        "never": sum(c == 0 for c in counts),
        "gave_up": gave_up,
        "charged_but_failed": sum(1 for o in gave_up_orders if server.times_charged(o) > 0),
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--orders", type=int, default=10_000)
    ap.add_argument("--lost", type=float, default=0.05, help="P(response lost) per attempt")
    ap.add_argument("--overlap", type=float, default=0.02, help="P(early retry overlaps) per attempt")
    ap.add_argument("--crash", type=float, default=0.01, help="P(crash after charge) per attempt")
    ap.add_argument("--seed", type=int, default=42)
    a = ap.parse_args()
    print(f"{a.orders:,} orders | per attempt: lost {a.lost:.0%}, overlap {a.overlap:.0%}, "
          f"crash-after-charge {a.crash:.0%} | seed {a.seed}\n")
    print(f"{'design':19} {'charged twice':>14} {'charged, told failed':>21} {'never charged':>14}")
    for d in DESIGNS:
        s = simulate(d, a.orders, a.lost, a.overlap, a.crash, a.seed)
        print(f"{d:19} {s['double']:>14,} {s['charged_but_failed']:>21,} {s['never']:>14,}")


if __name__ == "__main__":
    main()
