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
        self.assertEqual(self.by[("gate", "BTC")].next_funding_unix, 1897609600)
        self.assertEqual(self.by[("gate", "PEPE")].next_funding_unix, 1897613200)
        self.assertEqual(self.by[("aster", "BTC")].next_funding_unix, 1897609600)
        # Payloads without the field stay unknown, never synthesized.
        self.assertIsNone(self.by[("hyperliquid", "BTC")].next_funding_unix)
        self.assertIsNone(self.by[("dydx", "BTC")].next_funding_unix)

    def test_hours_to_next_settlement_and_stale(self):
        now = 1897609600 - 3600  # 1h before Gate/Aster BTC settlement
        rows = {r["coin"]: r for r in fs.find_spreads(self.quotes, now=now)}
        # BTC legs: HL (unknown) vs Aster (known, +1h)
        self.assertAlmostEqual(rows["BTC"]["hours_to_next_settlement"], 1.0)
        self.assertFalse(rows["BTC"]["settlement_stale"])
        # PEPE long leg is Gate at +2h; short leg HL unknown
        self.assertAlmostEqual(rows["PEPE"]["hours_to_next_settlement"], 2.0)
        later = {r["coin"]: r for r in
                 fs.find_spreads(self.quotes, now=1897609600 + 7200)}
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


class TestV3BlindSpots(unittest.TestCase):
    def _run(self, argv):
        import io
        from contextlib import redirect_stdout, redirect_stderr
        buf = io.StringIO()
        with redirect_stdout(buf), redirect_stderr(io.StringIO()):
            code = fs.main(argv)
        return code, buf.getvalue()

    def test_million_multiplier_canonicalized(self):
        self.assertEqual(fs.canonical_symbol("1MBABYDOGE"),
                         ("BABYDOGE", 1000000))
        self.assertEqual(fs.canonical_symbol("1000000MOG"), ("MOG", 1000000))
        self.assertEqual(fs.canonical_symbol("100000LADYS"), ("LADYS", 100000))
        # And the mark is divided down so the pair can form at all.
        quotes = fs.parse_aster(
            [{"symbol": "1MBABYDOGEUSDT", "lastFundingRate": "0.001",
              "markPrice": "2000"}],
            [{"symbol": "1MBABYDOGEUSDT", "fundingIntervalHours": 8}],
            [{"symbol": "1MBABYDOGEUSDT", "quoteVolume": "9999999"}])
        quotes += fs.parse_gate(
            [{"name": "BABYDOGE_USDT", "funding_rate": "-0.001",
              "funding_interval": 28800, "mark_price": "0.00202"}],
            [{"contract": "BABYDOGE_USDT", "volume_24h_quote": "9999999"}])
        rows = fs.find_spreads(quotes)
        self.assertEqual(rows[0]["coin"], "BABYDOGE")
        self.assertFalse(rows[0]["basis_risk"])

    def test_invalid_interval_skipped_missing_interval_flagged(self):
        gate = fs.parse_gate([
            {"name": "NEG_USDT", "funding_rate": "0.001",
             "funding_interval": -28800, "mark_price": "1"},
            {"name": "ZERO_USDT", "funding_rate": "0.001",
             "funding_interval": 0, "mark_price": "1"},
            {"name": "MISS_USDT", "funding_rate": "0.001",
             "mark_price": "1"}])
        self.assertEqual([q.coin for q in gate], ["MISS"])
        self.assertTrue(gate[0].interval_assumed)
        self.assertEqual(gate[0].interval_h, 8.0)
        aster = fs.parse_aster(
            [{"symbol": "BADUSDT", "lastFundingRate": "0.001",
              "markPrice": "1"},
             {"symbol": "MISSUSDT", "lastFundingRate": "0.001",
              "markPrice": "1"}],
            [{"symbol": "BADUSDT", "fundingIntervalHours": -8}])
        self.assertEqual([q.coin for q in aster], ["MISS"])
        self.assertTrue(aster[0].interval_assumed)

    def test_corrupt_rows_do_not_crash_parsers(self):
        with self.assertRaises(ValueError):
            fs.parse_hyperliquid([{"universe": [{"name": "BTC"},
                                                {"name": "ETH"}]},
                                  [{"funding": "0.0001"}]])
        hl = fs.parse_hyperliquid([{"universe": [{"szDecimals": 5},
                                                 {"name": "BTC"}]},
                                   [{"funding": "0.0001", "markPx": "1"},
                                    {"funding": "0.0001", "markPx": "1"}]])
        self.assertEqual([q.coin for q in hl], ["BTC"])
        self.assertEqual(fs.parse_dydx({"markets": {"BTC-USD": "junk"}}), [])
        with self.assertRaises(ValueError):
            fs.parse_dydx({"markets": []})
        # Bool / absurd rates are corrupt, not 100%-per-interval carry.
        self.assertEqual(fs.parse_gate([
            {"name": "BOOL_USDT", "funding_rate": True,
             "funding_interval": 28800},
            {"name": "HUGE_USDT", "funding_rate": "1e308",
             "funding_interval": 28800}]), [])

    def test_negative_mark_is_unknown_basis_not_crash(self):
        quotes = [fs.Quote("a", "BTC", 0.001, 8, mark=100,
                           volume24h_usd=10**9),
                  fs.Quote("b", "BTC", -0.001, 8, mark=-100,
                           volume24h_usd=10**9)]
        row = fs.find_spreads(quotes)[0]
        self.assertTrue(row["basis_unknown"])
        self.assertIsNone(row["basis_pct"])

    def test_alert_excludes_stale_assumed_and_unknown_volume(self):
        import tempfile
        stale = {"gate": [{"name": "ZZZ_USDT", "funding_rate": "0.01",
                           "funding_interval": 3600, "mark_price": "100",
                           "funding_next_apply": 1000000000}],
                 "aster": {"premiumIndex": [{
                     "symbol": "ZZZUSDT", "lastFundingRate": "-0.01",
                     "markPrice": "100", "nextFundingTime": 1000000000000}],
                     "fundingInfo": [{"symbol": "ZZZUSDT",
                                      "fundingIntervalHours": 1}],
                     "ticker24hr": [{"symbol": "ZZZUSDT",
                                     "quoteVolume": "99999999"}]}}
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "fx.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(stale, fh)
            # Stale settlement + gate volume unknown: no page.
            code, out = self._run(["--fixture", path,
                                   "--venues", "gate,aster",
                                   "--alert-apr", "10", "--json"])
            self.assertEqual(code, 0)
            row = json.loads(out)["spreads"][0]
            self.assertTrue(row["settlement_stale"])
            self.assertTrue(row["volume_unknown"])
            # Even with the liquidity floor off, stale still blocks.
            code, _ = self._run(["--fixture", path, "--venues", "gate,aster",
                                 "--min-volume", "0", "--alert-apr", "10"])
            self.assertEqual(code, 0)

    def test_optional_payload_failure_degrades_not_kills_venue(self):
        orig = fs._http_json

        def fake(url, payload=None, timeout=20):
            if "tickers" in url:
                raise OSError("tickers down")
            return [{"name": "BTC_USDT", "funding_rate": "0.0001",
                     "funding_interval": 28800, "mark_price": "100"}]
        fs._http_json = fake
        try:
            quotes = fs.fetch_venue("gate", timeout=1)
        finally:
            fs._http_json = orig
        self.assertEqual(len(quotes), 1)
        self.assertIsNone(quotes[0].volume24h_usd)

    def test_compare_rejects_malformed_rows_and_flags_future(self):
        for prev in ({"spreads": ["junk"]},
                     {"tool": "other", "spreads": []},
                     {"spreads": [{"coin": "BTC", "short_venue": "gate",
                                   "long_venue": "aster",
                                   "spread_apr_pct": True}]},
                     {"spreads": [{"coin": "BTC", "short_venue": "gate",
                                   "long_venue": "aster",
                                   "spread_apr_pct": 1.0}] * 2}):
            with self.assertRaises(ValueError):
                fs.compare_snapshots(prev, [], now=1000000)
        comp = fs.compare_snapshots(
            {"generated_at_unix": 2000000, "spreads": []}, [], now=1000000)
        self.assertTrue(comp["prev_from_future"])
        self.assertLess(comp["age_h"], 0)

    def test_cli_rejects_nan_and_bad_fixture_cleanly(self):
        import io
        from contextlib import redirect_stderr
        for argv in (["--fixture", FIXTURE, "--notional", "nan"],
                     ["--fixture", FIXTURE, "--alert-apr", "-5"],
                     ["--fixture", FIXTURE, "--fee-bps", "inf"],
                     ["--fixture", FIXTURE, "--save", FIXTURE]):
            with redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    fs.main(argv)
            self.assertEqual(cm.exception.code, 2)
        code, _ = self._run(["--fixture", "/nonexistent/fx.json"])
        self.assertEqual(code, 2)
        # Duplicate / upper-case venues do not double-count quotes.
        code, out = self._run(["--fixture", FIXTURE, "--json",
                               "--venues", "Gate,gate,ASTER,hyperliquid,dydx"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["quotes"], 8)


class TestNetAndAlerts(unittest.TestCase):
    def _pair(self, **kw):
        qs = [fs.Quote("gate", "BTC", 0.0003, 8, mark=100,
                       volume24h_usd=10**7),
              fs.Quote("aster", "BTC", 0.0001, 8, mark=100,
                       volume24h_usd=10**7)]
        return fs.find_spreads(qs, notional=10000, **kw)[0]

    def test_net_apr_amortizes_round_trip(self):
        # Gross 21.9% APR; 4 fills x 5bps = 20bps round trip.
        r = self._pair(fee_bps_per_fill=5, hold_days=7)
        self.assertAlmostEqual(r["spread_apr_pct"], 21.9, places=1)
        # 0.20% cost over 7d -> 10.43pp APR drag.
        self.assertAlmostEqual(r["net_apr_pct"], 21.9 - 0.2 * 365 / 7,
                               places=1)
        self.assertAlmostEqual(r["net_carry_hold_usd"],
                               r["daily_carry_usd"] * 7 - 20, places=2)
        # Longer hold -> less drag; 1-day churn can go net-negative.
        self.assertGreater(self._pair(hold_days=30)["net_apr_pct"],
                           r["net_apr_pct"])
        self.assertLess(self._pair(hold_days=1)["net_apr_pct"], 0)

    def test_slippage_and_venue_fees(self):
        base = self._pair(fee_bps_per_fill=5)
        slipped = self._pair(fee_bps_per_fill=5,
                             slippage_bps_per_fill=5)
        self.assertAlmostEqual(slipped["round_trip_cost_usd"],
                               base["round_trip_cost_usd"] * 2)
        cheap = self._pair(fee_bps_per_fill=5,
                           venue_fee_bps={"gate": 0, "aster": 0})
        self.assertEqual(cheap["round_trip_cost_usd"], 0)
        self.assertAlmostEqual(cheap["net_apr_pct"],
                               cheap["spread_apr_pct"])
        with self.assertRaises(ValueError):
            self._pair(venue_fee_bps={"gate": -1})
        with self.assertRaises(ValueError):
            self._pair(hold_days=0)

    def test_ranking_by_net_not_gross(self):
        # Same gross, but the pair on expensive venues nets less.
        qs = [fs.Quote("gate", "AAA", 0.0004, 8, mark=1,
                       volume24h_usd=10**7),
              fs.Quote("aster", "AAA", 0.0001, 8, mark=1,
                       volume24h_usd=10**7),
              fs.Quote("hyperliquid", "BBB", 0.0004, 8, mark=1,
                       volume24h_usd=10**7),
              fs.Quote("dydx", "BBB", 0.0001, 8, mark=1,
                       volume24h_usd=10**7)]
        rows = fs.find_spreads(qs, venue_fee_bps={"gate": 50,
                                                  "aster": 50})
        self.assertEqual(rows[0]["coin"], "BBB")

    def test_alert_net_threshold_and_clean_only(self):
        r = self._pair()
        self.assertEqual(len(fs.alert_hits([r], alert_net_apr=1)), 1)
        self.assertEqual(fs.alert_hits([r], alert_net_apr=999), [])
        self.assertEqual(fs.alert_hits([r]), [])  # no threshold set
        dirty = dict(r, basis_unknown=True)
        self.assertEqual(fs.alert_hits([dirty], alert_net_apr=1), [])

    def test_webhook_payload_formats(self):
        import io
        from unittest import mock
        r = self._pair()
        captured = {}

        class Resp(io.BytesIO):
            status = 204
            def __enter__(self): return self
            def __exit__(self, *a): pass

        def fake_open(req, timeout=None):
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data)
            return Resp(b"")

        with mock.patch("urllib.request.urlopen", fake_open):
            fs.send_webhook("https://example.invalid/hook", [r],
                            fmt="discord")
            self.assertIn("BTC", captured["body"]["content"])
            fs.send_webhook("https://example.invalid/hook", [r])
            self.assertEqual(captured["body"]["alerts"][0]["coin"], "BTC")

    def test_cli_net_filter_and_bad_venue_fee(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        out = io.StringIO()
        with redirect_stdout(out):
            code = fs.main(["--fixture", FIXTURE, "--json",
                            "--min-net-apr", "100000"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["spreads"], [])
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                fs.main(["--fixture", FIXTURE,
                         "--venue-fee-bps", "binance=5"])
            with self.assertRaises(SystemExit):
                fs.main(["--fixture", FIXTURE, "--hold-days", "0"])

    def test_watch_dedupes_alerts(self):
        import io
        from contextlib import redirect_stdout
        from unittest import mock
        sent = []
        with mock.patch.object(fs, "send_webhook",
                               lambda *a, **k: sent.append(a)):
            with redirect_stdout(io.StringIO()):
                code = fs.main(["--fixture", FIXTURE, "--watch", "1",
                                "--watch-runs", "3",
                                "--alert-net-apr", "0",
                                "--webhook-url",
                                "https://example.invalid/h"])
        self.assertEqual(code, 3)
        self.assertEqual(len(sent), 1)  # same pairs: page once


class TestTelegramAlerts(unittest.TestCase):
    """v0.5: Telegram is where funding traders actually read alerts."""

    def _pair(self):
        qs = [fs.Quote("gate", "BTC", 0.0003, 8, mark=100,
                       volume24h_usd=10**7),
              fs.Quote("aster", "BTC", 0.0001, 8, mark=100,
                       volume24h_usd=10**7)]
        return fs.find_spreads(qs, notional=10000)[0]

    def test_telegram_payload_shape(self):
        import io
        from unittest import mock
        captured = {}

        class Resp(io.BytesIO):
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): pass

        def fake_open(req, timeout=None):
            captured["body"] = json.loads(req.data)
            return Resp(b'{"ok":true}')

        with mock.patch("urllib.request.urlopen", fake_open):
            status = fs.send_webhook(
                "https://api.telegram.org/botX/sendMessage",
                [self._pair()], fmt="telegram",
                telegram_chat_id="-100123")
        self.assertEqual(status, 200)
        self.assertEqual(captured["body"]["chat_id"], "-100123")
        self.assertIn("BTC", captured["body"]["text"])
        self.assertLessEqual(len(captured["body"]["text"]), 4096)
        self.assertTrue(captured["body"]["disable_web_page_preview"])

    def test_telegram_needs_chat_id(self):
        with self.assertRaises(ValueError):
            fs.send_webhook("https://api.telegram.org/botX/sendMessage",
                            [self._pair()], fmt="telegram")

    def test_cli_telegram_validation_fails_fast(self):
        import io
        from contextlib import redirect_stderr
        bad = [
            # telegram without bot URL
            ["--fixture", FIXTURE, "--webhook-format", "telegram",
             "--telegram-chat-id", "1"],
            # telegram without chat id
            ["--fixture", FIXTURE, "--webhook-format", "telegram",
             "--webhook-url", "https://api.telegram.org/botX/sendMessage"],
            # chat id with the wrong format is a typo, not a no-op
            ["--fixture", FIXTURE, "--telegram-chat-id", "1"],
        ]
        for argv in bad:
            with redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    fs.main(argv)


class TestV051Hardening(unittest.TestCase):
    """v0.5.1: interval floor, bool-is-not-a-number, phantom coins."""

    def test_tiny_interval_rows_skipped_not_annualized(self):
        # Gate funding_interval is seconds: 1s is a unit mix-up, and
        # annualizing it gave millions of percent APR that could alert.
        gate = fs.parse_gate([
            {"name": "BTC_USDT", "funding_rate": 0.001,
             "funding_interval": 1, "mark_price": 100},
            {"name": "ETH_USDT", "funding_rate": 0.001,
             "funding_interval": 1800, "mark_price": 100}])
        self.assertEqual([q.coin for q in gate], ["ETH"])  # 0.5h ok
        aster = fs.parse_aster(
            [{"symbol": "BTCUSDT", "lastFundingRate": 0.001,
              "markPrice": "100"}],
            [{"symbol": "BTCUSDT", "fundingIntervalHours": 0.0001}])
        self.assertEqual(aster, [])
        with self.assertRaises(ValueError):
            fs.Quote("gate", "BTC", 0.001, 1e-9)  # was APR=inf

    def test_bool_is_not_a_price_volume_or_timestamp(self):
        q = fs.Quote("gate", "BTC", 0.001, 8, mark=True,
                     volume24h_usd=True, next_funding_unix=True)
        self.assertIsNone(q.mark)
        self.assertIsNone(q.volume24h_usd)
        self.assertIsNone(q.next_funding_unix)
        with self.assertRaises(ValueError):
            fs.Quote("gate", "BTC", 0.001, True)

    def test_phantom_coins_skipped_on_every_venue(self):
        self.assertEqual(fs.parse_gate([
            {"name": "_USDT", "funding_rate": 0.001,
             "funding_interval": 28800},
            {"name": "1000_USDT", "funding_rate": 0.001,
             "funding_interval": 28800}]), [])
        self.assertEqual(fs.parse_aster(
            [{"symbol": "1000USDT", "lastFundingRate": 0.001}]), [])
        self.assertEqual(fs.parse_dydx({"markets": {
            "1000-USD": {"status": "ACTIVE",
                         "nextFundingRate": 0.001}}}), [])
        self.assertEqual(fs.parse_hyperliquid(
            [{"universe": [{"name": "1000"}]},
             [{"funding": 0.001}]]), [])

    def test_nonfinite_now_rejected(self):
        qs = [fs.Quote("gate", "BTC", 0.001, 8, mark=100),
              fs.Quote("aster", "BTC", 0.0, 8, mark=100)]
        with self.assertRaises(ValueError):
            fs.find_spreads(qs, now=float("nan"))
        with self.assertRaises(ValueError):
            fs.compare_snapshots({"spreads": []}, [], now=float("inf"))

    def test_string_interval_rejected_cleanly(self):
        with self.assertRaises(ValueError):
            fs.Quote("gate", "BTC", 0.001, "8h")
