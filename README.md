# idempotency-demo

A fault-injection simulation of payment endpoints, companion to:
**[Idempotency Keys Dedupe Requests, Not Charges](https://harrisonsec.com/blog/idempotency-keys-vs-idempotent-operations/)**

10,000 orders, each retried until it gets an answer. The same seeded fault schedule is replayed against six server designs, and the payment provider's own ledger is used to count who was really charged.

```
$ python3 sim.py
10,000 orders | per attempt: lost 5%, overlap 2%, crash-after-charge 1% | seed 42

design               charged twice  charged, told failed  never charged
naive                          864                     0              0
key-cache                      312                     0              0
key-reserve                    102                     0              0
key-reserve-strict               0                   102              0
intent-keyed                     0                     0              0
one-transaction                  0                     0              0
```

## The designs

| design | what it does | which fault beats it |
|---|---|---|
| `naive` | no key, just retry | all three |
| `key-cache` | look the key up, charge, store key and response | overlap (check-then-act race), crash |
| `key-reserve` | insert the key as `pending` first, take over stale reservations | crash: the takeover charges again |
| `key-reserve-strict` | same, but never take over | crash: the card is charged and the client is told it failed |
| `intent-keyed` | reservation, plus a key derived from the intent is sent **to the provider** | none |
| `one-transaction` | the effect and its record commit in one SQLite transaction | none |

## The faults

Drawn per attempt from `random.Random(f"{seed}-{order}-{attempt}")`, so every design sees exactly the same sequence:

- **lost**: the server finishes, the response is lost, the client retries.
- **overlap**: the client times out early and its retry runs between the server's key check and its charge.
- **crash**: the server dies after the provider charged the card, before writing anything down.

## Run it

```bash
python3 sim.py                       # the table above
python3 sim.py --crash 0.001         # try your own rates
python3 sim.py --seed 7 --orders 50000
python3 -m unittest -v               # one fault at a time: each design fails exactly where expected
```

Python 3.8+, standard library only.

## What it shows

After a crash between "the money moved" and "we wrote it down", nothing on the request side can know whether the charge happened. A request-side design can only choose how to be wrong: charge again (`key-reserve`) or report a failure for a charge that went through (`key-reserve-strict`). In this run the two numbers are identical, because every crash lands in one column or the other.

Exactly-once is a property of the place the effect lands. Either that place recognises a repeat (`intent-keyed`), or the effect and its record commit together (`one-transaction`).

## Limits

It is a simulation: one process, SQLite, a fake provider, faults injected at chosen points, and fault rates far higher than a healthy system so the effect is visible in 10,000 orders. It demonstrates the logic of the failure, not the behaviour of any real payment network.

## License

MIT
