#!/usr/bin/env python3
"""funding-spread: cross-venue perpetual funding-rate spread scanner.

Read-only, zero-dependency. Pulls public (no API key) funding data from
Hyperliquid, Gate.io, Aster and dYdX, normalizes every venue's funding
interval (1h / 4h / 8h ...) onto one simple-APR scale, and ranks
delta-neutral carry pairs: short the venue paying the highest funding,
long the venue charging the lowest. Estimates daily carry, round-trip
taker-fee cost and break-even days, and flags mark-price divergence
(basis risk) between the two legs.

It never holds keys, never places orders and never moves funds.
Not financial advice. Funding rates change every interval; a spread
shown now can vanish or invert before the next settlement.

Usage:
    python3 funding_spread.py                 # live scan, table
    python3 funding_spread.py --json          # machine-readable
    python3 funding_spread.py --top 10 --min-spread-apr 20
    python3 funding_spread.py --alert-apr 50  # exit 3 if any pair >= 50% APR
    python3 funding_spread.py --fixture examples/fixture.json   # offline
    python3 funding_spread.py --save snap.json                  # full snapshot
    python3 funding_spread.py --compare snap.json               # vs previous run
"""
import argparse
import json
import math
import re
import sys
import time
import urllib.request

VERSION = "0.2.0"
USER_AGENT = "funding-spread/0.2 (read-only public market data)"

# ---------------------------------------------------------------------------
# Symbol normalization
# Venues disagree on contract multipliers: Hyperliquid lists kPEPE
# (1000 PEPE), Gate/Aster list 1000PEPE, dYdX lists PEPE. Funding rate is
# multiplier-invariant, mark price is not, so we canonicalize the base
# asset and divide the mark price by the multiplier before comparing.
# ---------------------------------------------------------------------------
_MULT_RE = re.compile(r"^(10000|1000|100|k)([A-Z][A-Z0-9]*)$")


def canonical_symbol(raw):
    """Return (base_asset, multiplier). 'kPEPE' -> ('PEPE', 1000).

    Only a lowercase 'k' is a multiplier (Hyperliquid style); an
    uppercase K is part of the ticker (KAVA must stay KAVA).
    """
    s = raw.strip()
    m = _MULT_RE.match(s)
    if m and len(m.group(2)) >= 2:
        mult = 1000 if m.group(1) == "k" else int(m.group(1))
        return m.group(2).upper(), mult
    return s.upper(), 1


def apr_from_rate(rate, interval_hours):
    """Simple (non-compounded) APR in percent for a per-interval rate."""
    if interval_hours <= 0:
        raise ValueError("interval_hours must be positive")
    return rate * (24.0 / interval_hours) * 365.0 * 100.0


class Quote:
    __slots__ = ("venue", "coin", "rate", "interval_h", "apr", "mark",
                 "volume24h_usd", "next_funding_unix")

    def __init__(self, venue, coin, rate, interval_h, mark=None,
                 volume24h_usd=None, next_funding_unix=None):
        self.venue = venue
        self.coin = coin
        self.rate = rate
        self.interval_h = interval_h
        self.apr = apr_from_rate(rate, interval_h)
        self.mark = mark
        self.volume24h_usd = volume24h_usd
        # Venue-reported next settlement (unix seconds) or None when the
        # payload does not carry one (Hyperliquid/dYdX hourly payloads
        # don't); never synthesized, so None means "unknown", not "soon".
        self.next_funding_unix = next_funding_unix

    def to_dict(self):
        return {"venue": self.venue, "coin": self.coin, "rate": self.rate,
                "interval_h": self.interval_h, "apr_pct": round(self.apr, 4),
                "mark": self.mark, "volume24h_usd": self.volume24h_usd,
                "next_funding_unix": self.next_funding_unix}


def _f(value):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _ts(value, divisor=1.0):
    """Positive unix timestamp in seconds, or None."""
    v = _f(value)
    if v is None or v <= 0:
        return None
    return int(v / divisor)


# ---------------------------------------------------------------------------
# Venue parsers: raw public payload -> list[Quote]. Pure functions so they
# can be unit-tested offline against fixtures.
# ---------------------------------------------------------------------------
def parse_hyperliquid(payload):
    """metaAndAssetCtxs: [meta, ctxs], index-aligned; funding is hourly."""
    meta, ctxs = payload[0], payload[1]
    out = []
    for asset, ctx in zip(meta["universe"], ctxs):
        if asset.get("isDelisted"):
            continue
        rate = _f(ctx.get("funding"))
        if rate is None:
            continue
        coin, mult = canonical_symbol(asset["name"])
        mark = _f(ctx.get("markPx"))
        out.append(Quote("hyperliquid", coin, rate, 1.0,
                         mark=mark / mult if mark else None,
                         volume24h_usd=_f(ctx.get("dayNtlVlm"))))
    return out


def parse_gate(payload, tickers_payload=None):
    """GET /api/v4/futures/usdt/contracts; funding_interval is seconds.

    Optional tickers payload adds 24h quote volume (USD) per contract,
    used by the liquidity filter: extreme funding on a dead book is the
    classic trap in this market.
    """
    volumes = {}
    for t in tickers_payload or []:
        v = _f(t.get("volume_24h_quote"))
        if v is not None:
            volumes[t.get("contract")] = v
    out = []
    for c in payload:
        if c.get("in_delisting"):
            continue
        name = c.get("name", "")
        if not name.endswith("_USDT"):
            continue
        rate = _f(c.get("funding_rate"))
        interval_s = _f(c.get("funding_interval")) or 28800
        if rate is None:
            continue
        coin, mult = canonical_symbol(name[:-len("_USDT")])
        mark = _f(c.get("mark_price"))
        out.append(Quote("gate", coin, rate, interval_s / 3600.0,
                         mark=mark / mult if mark else None,
                         volume24h_usd=volumes.get(name),
                         next_funding_unix=_ts(c.get("funding_next_apply"))))
    return out


def parse_aster(premium_payload, funding_info_payload=None,
                ticker24_payload=None):
    """Binance-style premiumIndex + fundingInfo (per-symbol interval)."""
    volumes = {}
    for t in ticker24_payload or []:
        v = _f(t.get("quoteVolume"))
        if v is not None:
            volumes[t.get("symbol")] = v
    intervals = {}
    for row in funding_info_payload or []:
        h = _f(row.get("fundingIntervalHours"))
        if h:
            intervals[row.get("symbol")] = h
    out = []
    for row in premium_payload:
        sym = row.get("symbol", "")
        if not sym.endswith("USDT"):
            continue
        rate = _f(row.get("lastFundingRate"))
        if rate is None:
            continue
        coin, mult = canonical_symbol(sym[:-len("USDT")])
        mark = _f(row.get("markPrice"))
        out.append(Quote("aster", coin, rate, intervals.get(sym, 8.0),
                         mark=mark / mult if mark else None,
                         volume24h_usd=volumes.get(sym),
                         # premiumIndex nextFundingTime is milliseconds
                         next_funding_unix=_ts(row.get("nextFundingTime"),
                                               divisor=1000.0)))
    return out


def parse_dydx(payload):
    """GET /v4/perpetualMarkets; nextFundingRate settles hourly."""
    out = []
    for ticker, m in (payload.get("markets") or {}).items():
        if m.get("status") != "ACTIVE" or not ticker.endswith("-USD"):
            continue
        rate = _f(m.get("nextFundingRate"))
        if rate is None:
            continue
        coin, mult = canonical_symbol(ticker[:-len("-USD")])
        mark = _f(m.get("oraclePrice"))
        out.append(Quote("dydx", coin, rate, 1.0,
                         mark=mark / mult if mark else None,
                         volume24h_usd=_f(m.get("volume24H"))))
    return out


PARSERS = {
    "hyperliquid": lambda raw: parse_hyperliquid(raw),
    "gate": lambda raw: (parse_gate(raw["contracts"], raw.get("tickers"))
                         if isinstance(raw, dict) else parse_gate(raw)),
    "aster": lambda raw: parse_aster(raw["premiumIndex"],
                                     raw.get("fundingInfo"),
                                     raw.get("ticker24hr")),
    "dydx": lambda raw: parse_dydx(raw),
}


# ---------------------------------------------------------------------------
# Fetching (public endpoints, no keys)
# ---------------------------------------------------------------------------
def _http_json(url, payload=None, timeout=20):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/json",
                 "User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_venue(venue, timeout=20):
    if venue == "hyperliquid":
        raw = _http_json("https://api.hyperliquid.xyz/info",
                         {"type": "metaAndAssetCtxs"}, timeout)
    elif venue == "gate":
        raw = {"contracts": _http_json(
                   "https://api.gateio.ws/api/v4/futures/usdt/contracts",
                   timeout=timeout),
               "tickers": _http_json(
                   "https://api.gateio.ws/api/v4/futures/usdt/tickers",
                   timeout=timeout)}
    elif venue == "aster":
        raw = {"premiumIndex": _http_json(
                   "https://fapi.asterdex.com/fapi/v1/premiumIndex",
                   timeout=timeout),
               "fundingInfo": _http_json(
                   "https://fapi.asterdex.com/fapi/v1/fundingInfo",
                   timeout=timeout),
               "ticker24hr": _http_json(
                   "https://fapi.asterdex.com/fapi/v1/ticker/24hr",
                   timeout=timeout)}
    elif venue == "dydx":
        raw = _http_json("https://indexer.dydx.trade/v4/perpetualMarkets",
                         timeout=timeout)
    else:
        raise ValueError(f"unknown venue: {venue}")
    return PARSERS[venue](raw)


# ---------------------------------------------------------------------------
# Spread math
# ---------------------------------------------------------------------------
def find_spreads(quotes, notional=10000.0, fee_bps_per_fill=5.0,
                 max_basis_pct=2.0, min_volume_usd=0.0, now=None):
    """Rank best short-high / long-low funding pair per coin.

    Round-trip cost assumes 4 taker fills (open+close on both legs).
    Pairs whose leg mark prices diverge by more than max_basis_pct are
    flagged basis_risk (different asset, stale book, or a real dislocation
    that will likely eat the carry) and sorted below clean pairs. Pairs
    whose basis cannot be checked at all (a leg has no mark price) are
    flagged basis_unknown and sorted between clean and basis_risk pairs:
    unverifiable is not the same as verified-clean.
    """
    if now is None:
        now = time.time()
    by_coin = {}
    for q in quotes:
        if (min_volume_usd and q.volume24h_usd is not None
                and q.volume24h_usd < min_volume_usd):
            continue
        by_coin.setdefault(q.coin, []).append(q)

    rows = []
    for coin, qs in by_coin.items():
        # One quote per venue. A venue can list the same canonical coin
        # twice (PEPE and 1000PEPE); keep the more liquid listing instead
        # of whichever happened to come first (unknown volume ranks last).
        best = {}
        for q in qs:
            cur = best.get(q.venue)
            if cur is None or ((q.volume24h_usd or -1)
                               > (cur.volume24h_usd or -1)):
                best[q.venue] = q
        uniq = list(best.values())
        seen = set(best)
        if len(uniq) < 2:
            continue
        short_leg = max(uniq, key=lambda q: q.apr)   # receive funding
        long_leg = min(uniq, key=lambda q: q.apr)    # pay least / receive
        spread_apr = short_leg.apr - long_leg.apr
        if spread_apr <= 0:
            continue
        daily_carry = notional * (spread_apr / 100.0) / 365.0
        round_trip_cost = notional * 4 * fee_bps_per_fill / 10000.0
        break_even_days = (round_trip_cost / daily_carry
                           if daily_carry > 0 else math.inf)
        basis_pct = None
        if short_leg.mark and long_leg.mark:
            mid = (short_leg.mark + long_leg.mark) / 2
            basis_pct = abs(short_leg.mark - long_leg.mark) / mid * 100
        # Settlement timing: carry is only paid at settlement, so how
        # soon the first leg settles (and whether the venue's reported
        # time is already past, i.e. stale data) is decision-relevant.
        settle = [q.next_funding_unix for q in (short_leg, long_leg)
                  if q.next_funding_unix]
        hours_to_settle = ((min(settle) - now) / 3600.0) if settle else None
        leg_volumes = [short_leg.volume24h_usd, long_leg.volume24h_usd]
        rows.append({
            "coin": coin,
            "short_venue": short_leg.venue,
            "short_apr_pct": round(short_leg.apr, 2),
            "long_venue": long_leg.venue,
            "long_apr_pct": round(long_leg.apr, 2),
            "spread_apr_pct": round(spread_apr, 2),
            "daily_carry_usd": round(daily_carry, 4),
            "round_trip_cost_usd": round(round_trip_cost, 4),
            "break_even_days": (round(break_even_days, 2)
                                if math.isfinite(break_even_days) else None),
            "basis_pct": round(basis_pct, 4) if basis_pct is not None else None,
            "basis_risk": bool(basis_pct is not None
                               and basis_pct > max_basis_pct),
            "basis_unknown": basis_pct is None,
            "short_next_funding_unix": short_leg.next_funding_unix,
            "long_next_funding_unix": long_leg.next_funding_unix,
            "hours_to_next_settlement": (round(hours_to_settle, 3)
                                         if hours_to_settle is not None
                                         else None),
            "settlement_stale": bool(hours_to_settle is not None
                                     and hours_to_settle < 0),
            # Liquidity of the weaker leg; None if either leg's volume
            # is unknown (such legs pass --min-volume unverified).
            "min_leg_volume_usd": (min(leg_volumes)
                                   if all(v is not None
                                          for v in leg_volumes) else None),
            "volume_unknown": any(v is None for v in leg_volumes),
            "extreme": spread_apr > 1000,
            "venues": sorted(seen),
        })
    rows.sort(key=lambda r: (2 if r["basis_risk"]
                             else 1 if r["basis_unknown"] else 0,
                             -r["spread_apr_pct"]))
    return rows


def compare_snapshots(prev, rows, now=None):
    """Diff current spread rows against a previous --save snapshot.

    Identity is (coin, short_venue, long_venue): the same coin flipping
    direction or venue counts as gone+new, not persisting. Persistence
    across runs is the cheapest signal that a spread is real carry
    rather than a one-interval blip.
    """
    if now is None:
        now = time.time()
    if not isinstance(prev, dict) or not isinstance(prev.get("spreads"), list):
        raise ValueError("not a funding-spread snapshot (no spreads list)")

    def key(r):
        return (r.get("coin"), r.get("short_venue"), r.get("long_venue"))

    prev_by = {key(r): r for r in prev["spreads"]}
    cur_by = {key(r): r for r in rows}
    persisting = []
    for k in sorted(set(prev_by) & set(cur_by), key=lambda k: str(k)):
        cur, old = cur_by[k], prev_by[k]
        persisting.append({
            "coin": k[0], "short_venue": k[1], "long_venue": k[2],
            "spread_apr_pct": cur["spread_apr_pct"],
            "prev_spread_apr_pct": old.get("spread_apr_pct"),
            "delta_pp": (round(cur["spread_apr_pct"]
                               - old["spread_apr_pct"], 2)
                         if isinstance(old.get("spread_apr_pct"),
                                       (int, float)) else None),
        })
    persisting.sort(key=lambda r: -r["spread_apr_pct"])
    prev_ts = prev.get("generated_at_unix")
    return {
        "prev_generated_at_unix": prev_ts,
        "age_h": (round((now - prev_ts) / 3600.0, 3)
                  if isinstance(prev_ts, (int, float)) else None),
        "new": [cur_by[k]["coin"] for k in
                sorted(set(cur_by) - set(prev_by), key=lambda k: str(k))],
        "gone": [prev_by[k]["coin"] for k in
                 sorted(set(prev_by) - set(cur_by), key=lambda k: str(k))],
        "persisting": persisting,
    }


def format_table(rows, notional):
    lines = [f"{'coin':<10} {'short@venue':<22} {'long@venue':<22} "
             f"{'spreadAPR':>10} {'$/day':>8} {'brk-even':>9} {'basis':>7} "
             f"{'next-settle':>11}",
             "-" * 106]
    for r in rows:
        be = (f"{r['break_even_days']:.1f}d"
              if r["break_even_days"] is not None else "  -")
        basis = f"{r['basis_pct']:.2f}%" if r["basis_pct"] is not None else "?"
        hrs = r.get("hours_to_next_settlement")
        settle = f"{hrs:.1f}h" if hrs is not None else "?"
        flag = (" !BASIS" if r["basis_risk"]
                else " !NOBASIS" if r.get("basis_unknown")
                else " !EXTREME" if r["extreme"] else "")
        if r.get("settlement_stale"):
            flag += " !STALE"
        lines.append(
            f"{r['coin']:<10} "
            f"{r['short_apr_pct']:>7.1f}% {r['short_venue']:<13} "
            f"{r['long_apr_pct']:>7.1f}% {r['long_venue']:<13} "
            f"{r['spread_apr_pct']:>9.1f}% {r['daily_carry_usd']:>8.2f} "
            f"{be:>9} {basis:>7} {settle:>11}{flag}")
    lines.append(f"\nPer ${notional:,.0f} notional per leg. Simple APR, "
                 "not a forecast. Not financial advice.")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--venues", default="hyperliquid,gate,aster,dydx",
                    help="comma-separated subset")
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--notional", type=float, default=10000.0)
    ap.add_argument("--fee-bps", type=float, default=5.0,
                    help="taker fee per fill in bps (4 fills round trip)")
    ap.add_argument("--min-spread-apr", type=float, default=0.0)
    ap.add_argument("--max-basis-pct", type=float, default=2.0)
    ap.add_argument("--min-volume", type=float, default=100000.0,
                    help="drop legs with known 24h volume below this (USD)")
    ap.add_argument("--alert-apr", type=float, default=None,
                    help="exit 3 if any clean pair spread >= this APR %%")
    ap.add_argument("--fixture", help="offline JSON: {venue: raw payload}")
    ap.add_argument("--save", help="write full JSON snapshot (all spreads, "
                                   "not just --top) to this path")
    ap.add_argument("--compare", metavar="SNAPSHOT",
                    help="diff against a previous --save snapshot: "
                         "new / gone / persisting pairs")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--timeout", type=float, default=20)
    ap.add_argument("--version", action="version",
                    version=f"funding-spread {VERSION}")
    args = ap.parse_args(argv)
    venues = [v.strip() for v in args.venues.split(",") if v.strip()]
    unknown = [v for v in venues if v not in PARSERS]
    if unknown or not venues:
        ap.error(f"unknown venue(s): {unknown or venues}; "
                 f"choose from {sorted(PARSERS)}")
    if args.top < 1:
        ap.error("--top must be >= 1")
    if args.notional <= 0:
        ap.error("--notional must be positive")
    if args.fee_bps < 0 or args.min_volume < 0 or args.max_basis_pct < 0:
        ap.error("--fee-bps/--min-volume/--max-basis-pct must be >= 0")
    if args.timeout <= 0:
        ap.error("--timeout must be positive")
    quotes, errors = [], {}
    if args.fixture:
        with open(args.fixture, encoding="utf-8") as fh:
            fixture = json.load(fh)
        for venue in venues:
            if venue not in fixture:
                errors[venue] = "missing from fixture"
                continue
            quotes.extend(PARSERS[venue](fixture[venue]))
    else:
        for venue in venues:
            try:
                quotes.extend(fetch_venue(venue, args.timeout))
            except Exception as exc:  # one venue down must not kill the scan
                errors[venue] = f"{type(exc).__name__}: {exc}"

    if not quotes:
        print(f"error: no quotes collected; venue errors: {errors}",
              file=sys.stderr)
        return 1

    rows = [r for r in find_spreads(quotes, args.notional, args.fee_bps,
                                    args.max_basis_pct, args.min_volume)
            if r["spread_apr_pct"] >= args.min_spread_apr]
    snapshot = {
        "tool": "funding-spread", "version": VERSION,
        "generated_at_unix": int(time.time()),
        "venues_ok": sorted({q.venue for q in quotes}),
        "venue_errors": errors,
        "quotes": len(quotes),
        "assumptions": {"notional_usd": args.notional,
                        "fee_bps_per_fill": args.fee_bps,
                        "fills_round_trip": 4,
                        "max_basis_pct": args.max_basis_pct,
                        "min_volume_usd": args.min_volume},
        # Full ranking, not just --top: the snapshot is the dataset
        # seed, and --compare needs pairs below the display cutoff.
        "spreads_total": len(rows),
        "spreads": rows,
        "disclaimer": "Read-only market data. Not financial advice. "
                      "Funding rates reset every interval.",
    }
    if args.compare:
        try:
            with open(args.compare, encoding="utf-8") as fh:
                snapshot["comparison"] = compare_snapshots(json.load(fh), rows)
        except (OSError, ValueError) as exc:
            print(f"error: --compare: {exc}", file=sys.stderr)
            return 2
    if args.save:
        with open(args.save, "w", encoding="utf-8") as fh:
            json.dump(snapshot, fh, indent=2)
    if args.json:
        print(json.dumps(snapshot, indent=2))
    else:
        if errors:
            print(f"warning: venue errors: {errors}", file=sys.stderr)
        print(format_table(rows[:args.top], args.notional))
        comp = snapshot.get("comparison")
        if comp:
            print(f"\nvs previous snapshot ({comp['age_h']}h old): "
                  f"{len(comp['persisting'])} persisting, "
                  f"new={comp['new'] or '-'} gone={comp['gone'] or '-'}")
    # Alert only on verified-clean pairs: basis_risk and basis_unknown
    # (no mark to check same-asset) must not page anyone at 3am.
    if args.alert_apr is not None and any(
            not r["basis_risk"] and not r["basis_unknown"]
            and r["spread_apr_pct"] >= args.alert_apr
            for r in rows):
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
