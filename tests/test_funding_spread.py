import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import funding_spread as fs

FIXTURE = os.path.join(os.path.dirname(__file__), "..", "examples",
                       "fixture.json")


def load_quotes():
    with open(FIXTURE, encoding="utf-8") as fh:
        raw = json.load(fh)
    quotes = []
    for venue, payload in raw.items():
        quotes.extend(fs.PARSERS[venue](payload))
    return quotes


class TestMath(unittest.TestCase):
    def test_apr_normalization(self):
        # 0.01% per 8h = 0.03%/day = 10.95% APR (the classic baseline)
        self.assertAlmostEqual(fs.apr_from_rate(0.0001, 8), 10.95)
        # Same daily rate paid hourly: 0.00125%/h -> also 10.95%
        self.assertAlmostEqual(fs.apr_from_rate(0.0000125, 1), 10.95)
        # Negative funding stays negative
        self.assertAlmostEqual(fs.apr_from_rate(-0.0002, 4), -43.8)

    def test_canonical_symbol(self):
        self.assertEqual(fs.canonical_symbol("kPEPE"), ("PEPE", 1000))
        self.assertEqual(fs.canonical_symbol("1000PEPE"), ("PEPE", 1000))
        self.assertEqual(fs.canonical_symbol("BTC"), ("BTC", 1))
        self.assertEqual(fs.canonical_symbol("KAVA"), ("KAVA", 1))


class TestParsers(unittest.TestCase):
    def setUp(self):
        self.quotes = load_quotes()
        self.by = {(q.venue, q.coin): q for q in self.quotes}

    def test_delisted_and_paused_skipped(self):
        coins = {q.coin for q in self.quotes}
        self.assertNotIn("XYZ", coins)
        self.assertNotIn("OLD", coins)
        self.assertNotIn("DEAD", coins)

    def test_intervals(self):
        self.assertEqual(self.by[("hyperliquid", "BTC")].interval_h, 1.0)
        self.assertEqual(self.by[("gate", "BTC")].interval_h, 8.0)
        self.assertEqual(self.by[("gate", "PEPE")].interval_h, 4.0)
        self.assertEqual(self.by[("aster", "ETH")].interval_h, 4.0)
        self.assertEqual(self.by[("dydx", "BTC")].interval_h, 1.0)

    def test_multiplier_mark_normalized(self):
        # HL kPEPE mark 12.0 and Gate 1000PEPE mark 11.9 are both
        # per-1000-PEPE prices -> normalized to per-PEPE.
        self.assertAlmostEqual(self.by[("hyperliquid", "PEPE")].mark, 0.012)
        self.assertAlmostEqual(self.by[("gate", "PEPE")].mark, 0.0119)


class TestSpreads(unittest.TestCase):
    def setUp(self):
        self.rows = fs.find_spreads(load_quotes(), notional=10000,
                                    fee_bps_per_fill=5.0)
        self.by_coin = {r["coin"]: r for r in self.rows}

    def test_pepe_pair_direction_and_spread(self):
        # HL PEPE: 0.01%/h = 87.6% APR (short, receive)
        # Gate PEPE: -0.02%/4h = -43.8% APR (long, receive)
        r = self.by_coin["PEPE"]
        self.assertEqual(r["short_venue"], "hyperliquid")
        self.assertEqual(r["long_venue"], "gate")
        self.assertAlmostEqual(r["spread_apr_pct"], 131.4)
        self.assertFalse(r["basis_risk"])  # 12.0 vs 11.9 per-1000 = 0.84%

    def test_daily_carry_and_break_even(self):
        r = self.by_coin["PEPE"]
        # 10000 * 131.4% / 365 = $36/day; 4 fills * 5bps = $20 round trip
        self.assertAlmostEqual(r["daily_carry_usd"], 36.0, places=2)
        self.assertAlmostEqual(r["round_trip_cost_usd"], 20.0)
        self.assertAlmostEqual(r["break_even_days"], 0.56, places=2)

    def test_btc_small_spread(self):
        # HL/Gate 10.95% vs Aster 5.475% -> 5.48% spread, ~13d break-even
        r = self.by_coin["BTC"]
        self.assertIn(r["short_venue"], ("gate", "hyperliquid"))
        self.assertEqual(r["long_venue"], "aster")
        self.assertAlmostEqual(r["spread_apr_pct"], 5.48, places=2)
        self.assertGreater(r["break_even_days"], 10)

    def test_basis_risk_flagged_and_sorted_last(self):
        quotes = [fs.Quote("a", "ZZZ", 0.001, 1, mark=100),
                  fs.Quote("b", "ZZZ", -0.001, 1, mark=90),   # 10.5% basis
                  fs.Quote("a", "BTC", 0.0001, 8, mark=45000),
                  fs.Quote("b", "BTC", 0.0, 8, mark=45010)]
        rows = fs.find_spreads(quotes)
        self.assertTrue(rows[-1]["basis_risk"])
        self.assertEqual(rows[-1]["coin"], "ZZZ")
        self.assertEqual(rows[0]["coin"], "BTC")

    def test_min_volume_filter(self):
        quotes = [fs.Quote("a", "BTC", 0.001, 1, mark=1, volume24h_usd=10),
                  fs.Quote("b", "BTC", 0.0, 1, mark=1, volume24h_usd=10**9)]
        self.assertEqual(fs.find_spreads(quotes, min_volume_usd=1000), [])

    def test_single_venue_coin_skipped(self):
        quotes = [fs.Quote("a", "ONLY", 0.001, 1, mark=1)]
        self.assertEqual(fs.find_spreads(quotes), [])


class TestCli(unittest.TestCase):
    def test_fixture_json_and_alert_exit_code(self):
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = fs.main(["--fixture", FIXTURE, "--json",
                            "--alert-apr", "100"])
        self.assertEqual(code, 3)  # PEPE spread 131.4% >= 100
        snap = json.loads(buf.getvalue())
        self.assertEqual(snap["spreads"][0]["coin"], "PEPE")
        self.assertEqual(snap["venue_errors"], {})

    def test_alert_not_triggered(self):
        import io
        from contextlib import redirect_stdout
        with redirect_stdout(io.StringIO()):
            code = fs.main(["--fixture", FIXTURE, "--alert-apr", "500"])
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()


class TestSettlementAndQuality(unittest.TestCase):
    def setUp(self):
        self.quotes = load_quotes()
        self.by = {(q.venue, q.coin): q for q in self.quotes}

    def test_next_funding_parsed_gate_seconds_aster_ms(self):
        self.assertEqual(self.by[("gate", "BTC")].next_funding_unix, 1797609600)
        self.assertEqual(self.by[("gate", "PEPE")].next_funding_unix, 1797613200)
        self.assertEqual(self.by[("aster", "BTC")].next_funding_unix, 1797609600)
        # Payloads without the field stay unknown, never synthesized.
        self.assertIsNone(self.by[("hyperliquid", "BTC")].next_funding_unix)
        self.assertIsNone(self.by[("dydx", "BTC")].next_funding_unix)

    def test_hours_to_next_settlement_and_stale(self):
        now = 1797609600 - 3600  # 1h before Gate/Aster BTC settlement
        rows = {r["coin"]: r for r in fs.find_spreads(self.quotes, now=now)}
        # BTC legs: HL (unknown) vs Aster (known, +1h)
        self.assertAlmostEqual(rows["BTC"]["hours_to_next_settlement"], 1.0)
        self.assertFalse(rows["BTC"]["settlement_stale"])
        # PEPE long leg is Gate at +2h; short leg HL unknown
        self.assertAlmostEqual(rows["PEPE"]["hours_to_next_settlement"], 2.0)
        later = {r["coin"]: r for r in
                 fs.find_spreads(self.quotes, now=1797609600 + 7200)}
        self.assertTrue(later["BTC"]["settlement_stale"])
        self.assertLess(later["BTC"]["hours_to_next_settlement"], 0)

    def test_basis_unknown_sorted_between_clean_and_risk(self):
        quotes = [fs.Quote("a", "UNK", 0.001, 1, mark=None),
                  fs.Quote("b", "UNK", -0.001, 1, mark=100),
                  fs.Quote("a", "BAD", 0.001, 1, mark=100),
                  fs.Quote("b", "BAD", -0.001, 1, mark=90),
                  fs.Quote("a", "OKK", 0.0001, 8, mark=100),
                  fs.Quote("b", "OKK", 0.0, 8, mark=100.1)]
        rows = fs.find_spreads(quotes)
        self.assertEqual([r["coin"] for r in rows], ["OKK", "UNK", "BAD"])
        self.assertTrue(rows[1]["basis_unknown"])
        self.assertFalse(rows[1]["basis_risk"])

    def test_duplicate_venue_keeps_more_liquid(self):
        quotes = [fs.Quote("a", "PEPE", 0.0, 8, mark=1, volume24h_usd=10),
                  fs.Quote("a", "PEPE", 0.001, 8, mark=1, volume24h_usd=999),
                  fs.Quote("b", "PEPE", -0.001, 8, mark=1, volume24h_usd=500)]
        r = fs.find_spreads(quotes)[0]
        self.assertAlmostEqual(r["short_apr_pct"], fs.apr_from_rate(0.001, 8),
                               places=2)
        self.assertEqual(r["min_leg_volume_usd"], 500)
        self.assertFalse(r["volume_unknown"])

    def test_volume_unknown_flagged(self):
        quotes = [fs.Quote("a", "BTC", 0.001, 1, mark=1),
                  fs.Quote("b", "BTC", 0.0, 1, mark=1, volume24h_usd=10**9)]
        r = fs.find_spreads(quotes, min_volume_usd=1000)[0]
        self.assertTrue(r["volume_unknown"])
        self.assertIsNone(r["min_leg_volume_usd"])


class TestCompare(unittest.TestCase):
    def _row(self, coin, short, long_, spread):
        return {"coin": coin, "short_venue": short, "long_venue": long_,
                "spread_apr_pct": spread}

    def test_new_gone_persisting_delta(self):
        prev = {"generated_at_unix": 1000000, "spreads": [
            self._row("BTC", "gate", "aster", 10.0),
            self._row("OLD", "gate", "aster", 50.0),
            self._row("FLIP", "gate", "aster", 30.0)]}
        rows = [self._row("BTC", "gate", "aster", 12.5),
                self._row("NEW", "gate", "aster", 80.0),
                self._row("FLIP", "aster", "gate", 30.0)]  # direction flip
        comp = fs.compare_snapshots(prev, rows, now=1000000 + 7200)
        self.assertEqual(comp["age_h"], 2.0)
        self.assertEqual(comp["new"], ["FLIP", "NEW"])
        self.assertEqual(comp["gone"], ["FLIP", "OLD"])
        self.assertEqual(len(comp["persisting"]), 1)
        self.assertEqual(comp["persisting"][0]["delta_pp"], 2.5)

    def test_compare_rejects_bad_snapshot(self):
        with self.assertRaises(ValueError):
            fs.compare_snapshots({"nope": 1}, [])


class TestCliV2(unittest.TestCase):
    def _run(self, argv):
        import io
        from contextlib import redirect_stdout, redirect_stderr
        buf = io.StringIO()
        with redirect_stdout(buf), redirect_stderr(io.StringIO()):
            code = fs.main(argv)
        return code, buf.getvalue()

    def test_save_writes_full_ranking_not_just_top(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "snap.json")
            code, _ = self._run(["--fixture", FIXTURE, "--top", "1",
                                 "--save", path])
            self.assertEqual(code, 0)
            with open(path, encoding="utf-8") as fh:
                snap = json.load(fh)
            self.assertGreater(len(snap["spreads"]), 1)
            self.assertEqual(snap["spreads_total"], len(snap["spreads"]))
            # And the saved snapshot compares cleanly against itself.
            code, out = self._run(["--fixture", FIXTURE,
                                   "--compare", path, "--json"])
            self.assertEqual(code, 0)
            comp = json.loads(out)["comparison"]
            self.assertEqual(comp["new"], [])
            self.assertEqual(comp["gone"], [])
            self.assertEqual(len(comp["persisting"]),
                             snap["spreads_total"])

    def test_compare_bad_file_exit_2(self):
        code, _ = self._run(["--fixture", FIXTURE,
                             "--compare", "/nonexistent/snap.json"])
        self.assertEqual(code, 2)

    def test_alert_ignores_basis_unknown_pair(self):
        import tempfile
        # Huge spread but no marks anywhere -> basis unverifiable.
        fixture = {"gate": [{"name": "ZZZ_USDT", "funding_rate": "0.01",
                             "funding_interval": 3600, "in_delisting": False}],
                   "dydx": {"markets": {"ZZZ-USD": {
                       "status": "ACTIVE", "nextFundingRate": "-0.01"}}}}
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "fx.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(fixture, fh)
            code, out = self._run(["--fixture", path, "--venues", "gate,dydx",
                                   "--min-volume", "0", "--alert-apr", "10",
                                   "--json"])
        self.assertEqual(code, 0)  # not alerted: basis unknown
        self.assertTrue(json.loads(out)["spreads"][0]["basis_unknown"])

    def test_unknown_venue_and_bad_numbers_rejected(self):
        import io
        from contextlib import redirect_stderr
        for argv in (["--fixture", FIXTURE, "--venues", "binance"],
                     ["--fixture", FIXTURE, "--notional", "0"],
                     ["--fixture", FIXTURE, "--top", "0"]):
            with redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    fs.main(argv)
            self.assertEqual(cm.exception.code, 2)
