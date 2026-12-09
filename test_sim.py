"""Check the simulator before trusting its numbers: one fault at a time, each design
must fail exactly where the reasoning says it should, and nowhere else.

Run:  python3 -m unittest -v
"""
import unittest

from sim import DESIGNS, simulate

N = 2000


def doubles(lost=0.0, overlap=0.0, crash=0.0):
    return {d: simulate(d, N, lost, overlap, crash, seed=7) for d in DESIGNS}


class OneFaultAtATime(unittest.TestCase):
    def test_no_faults_no_damage(self):
        for d, s in doubles().items():
            self.assertEqual((s["double"], s["never"], s["gave_up"]), (0, 0, 0), d)

    def test_lost_response_only_hurts_naive(self):
        r = doubles(lost=0.05)
        self.assertGreater(r["naive"]["double"], 0)
        for d in ["key-cache", "key-reserve", "key-reserve-strict", "intent-keyed", "one-transaction"]:
            self.assertEqual(r[d]["double"], 0, d)

    def test_overlap_beats_a_cached_key_but_not_a_reservation(self):
        r = doubles(overlap=0.03)
        self.assertGreater(r["naive"]["double"], 0)
        self.assertGreater(r["key-cache"]["double"], 0)
        for d in ["key-reserve", "key-reserve-strict", "intent-keyed", "one-transaction"]:
            self.assertEqual(r[d]["double"], 0, d)

    def test_crash_after_charge_beats_every_request_side_key(self):
        r = doubles(crash=0.02)
        for d in ["naive", "key-cache", "key-reserve"]:
            self.assertGreater(r[d]["double"], 0, d)
        for d in ["key-reserve-strict", "intent-keyed", "one-transaction"]:
            self.assertEqual(r[d]["double"], 0, d)

    def test_strict_reservation_trades_double_charges_for_silent_ones(self):
        r = doubles(crash=0.02)["key-reserve-strict"]
        self.assertEqual(r["double"], 0)
        self.assertGreater(r["charged_but_failed"], 0)

    def test_only_strict_leaves_anyone_hanging(self):
        r = doubles(lost=0.05, overlap=0.02, crash=0.01)
        for d, s in r.items():
            self.assertEqual(s["never"], 0, d)
            if d != "key-reserve-strict":
                self.assertEqual(s["gave_up"], 0, d)


if __name__ == "__main__":
    unittest.main()
