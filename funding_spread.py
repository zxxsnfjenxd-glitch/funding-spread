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
    python3 funding_spread.py --hold-days 3 --slippage-bps 3 --min-net-apr 20
    python3 funding_spread.py --alert-net-apr 30 --webhook-url $HOOK  # push alert
    python3 funding_spread.py --watch 300 --alert-net-apr 30          # monitor, deduped
    python3 funding_spread.py --alert-net-apr 30 --webhook-format telegram \
        --webhook-url "https://api.telegram.org/bot<TOKEN>/sendMessage" \
        --telegram-chat-id <CHAT_ID>   # your own bot; token stays in your URL
"""
import argparse
import json
import math
import os
import re
import sys
import time
import urllib.request

VERSION = "0.5.1"
USER_AGENT = "funding-spread/0.5.1 (read-only public market data)"

# ---------------------------------------------------------------------------
# Symbol normalization
# Venues disagree on contract multipliers: Hyperliquid lists kPEPE
# (1000 PEPE), Gate/Aster list 1000PEPE, dYdX lists PEPE. Funding rate is
# multiplier-invariant, mark price is not, so we canonicalize the base
# asset and divide the mark price by the multiplier before comparing.
# ---------------------------------------------------------------------------
# Longest prefixes first. Binance-style venues (Aster) also list
# 1MBABYDOGE-style million-multiplier contracts; without the 1M /
# 1000000 forms those never matched the plain ticker on other venues
# and their mark price was never divided down.
_MULT_RE = re.compile(
    r"^(1000000|100000|10000|1000|100|1M|k)([A-Z][A-Z0-9]*)$")
_MULT_VALUES = {"k": 1000, "1M": 1000000}


def canonical_symbol(raw):
    """Return (base_asset, multiplier). 'kPEPE' -> ('PEPE', 1000).

    Only a lowercase 'k' is a multiplier (Hyperliquid style); an
    uppercase K is part of the ticker (KAVA must stay KAVA). '1M' is
    the Binance/Aster million multiplier (1MBABYDOGE -> BABYDOGE).
    """
    s = raw.strip()
    m = _MULT_RE.match(s)
    if m and len(m.group(2)) >= 2:
        mult = _MULT_VALUES.get(m.group(1)) or int(m.group(1))
        return m.group(2).upper(), mult
    return s.upper(), 1


def _valid_coin(coin):
    """Canonical ticker must contain a letter.

    Corrupt rows like Gate "_USDT" / "1000_USDT" canonicalize to "" /
    "1000"; without this they formed a phantom coin that could pair
    across venues. Real tickers are alphanumeric with a letter.
    """
    return bool(coin) and any(ch.isalpha() for ch in coin)


def apr_from_rate(rate, interval_hours):
    """Simple (non-compounded) APR in percent for a per-interval rate."""
    if interval_hours <= 0:
        raise ValueError("interval_hours must be positive")
    return rate * (24.0 / interval_hours) * 365.0 * 100.0


# A per-interval funding rate beyond +/-100% is corrupt data, not a
# market: real venue caps are a few percent at most. Rejecting it here
# also keeps APR finite (1e308 used to annualize to inf and poison
# the JSON snapshot with a bare Infinity token).
MAX_ABS_RATE = 1.0
# Funding intervals run 1h-8h in practice; a week is a generous ceiling
# that still catches unit mix-ups (seconds read as hours and friends).
MAX_INTERVAL_H = 24.0 * 7
# Floor as well as ceiling: a corrupt/unit-mixed interval (Gate
# funding_interval=1 second, Aster fundingIntervalHours=0.0001)
# annualizes a normal rate to millions of percent APR -- finite
# enough to rank and alert, or, at the extreme, inf that poisons
# the JSON snapshot. Real intervals are >= 1h; 15 minutes is a
# generous floor that still catches the mix-up.
MIN_INTERVAL_H = 0.25


def _clean_positive(value):
    """Finite float > 0, else None (unknown). JSON true is not 1."""
    if isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and v > 0 else None


def _clean_nonnegative(value):
    if isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and v >= 0 else None


class Quote:
    __slots__ = ("venue", "coin", "rate", "interval_h", "apr", "mark",
                 "volume24h_usd", "next_funding_unix", "interval_assumed")

    def __init__(self, venue, coin, rate, interval_h, mark=None,
                 volume24h_usd=None, next_funding_unix=None,
                 interval_assumed=False):
        if (not isinstance(rate, (int, float)) or isinstance(rate, bool)
                or not math.isfinite(rate) or abs(rate) > MAX_ABS_RATE):
            raise ValueError(f"implausible funding rate: {rate!r}")
        cleaned_interval = _clean_positive(interval_h)
        if (cleaned_interval is None
                or cleaned_interval < MIN_INTERVAL_H
                or cleaned_interval > MAX_INTERVAL_H):
            raise ValueError(f"implausible interval_h: {interval_h!r}")
        interval_h = cleaned_interval
        self.venue = venue
        self.coin = coin
        self.rate = float(rate)
        self.interval_h = float(interval_h)
        self.apr = apr_from_rate(self.rate, self.interval_h)
        # A non-positive mark is corrupt, not a price: treating it as
        # unknown (basis_unknown) beats the old behaviour, where
        # opposite-signed marks made the basis mid-price zero and
        # crashed find_spreads with ZeroDivisionError.
        self.mark = _clean_positive(mark)
        self.volume24h_usd = _clean_nonnegative(volume24h_usd)
        # Venue-reported next settlement (unix seconds) or None when the
        # payload does not carry one (Hyperliquid/dYdX hourly payloads
        # don't); never synthesized, so None means "unknown", not "soon".
        self.next_funding_unix = (int(next_funding_unix)
                                  if _clean_positive(next_funding_unix)
                                  else None)
        # True when the payload carried no interval and the 8h default
        # was assumed: the APR scale is then unverified (a real 1h
        # interval would make it 8x), so such pairs must not alert.
        self.interval_assumed = bool(interval_assumed)

    def to_dict(self):
        return {"venue": self.venue, "coin": self.coin, "rate": self.rate,
                "interval_h": self.interval_h, "apr_pct": round(self.apr, 4),
                "mark": self.mark, "volume24h_usd": self.volume24h_usd,
                "next_funding_unix": self.next_funding_unix,
                "interval_assumed": self.interval_assumed}


def _f(value):
    if isinstance(value, bool):  # JSON true is not the number 1
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _rate(value):
    """Plausible per-interval funding rate, or None to skip the row."""
    v = _f(value)
    return v if v is not None and abs(v) <= MAX_ABS_RATE else None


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
    if (not isinstance(payload, (list, tuple)) or len(payload) != 2
            or not isinstance(payload[0], dict)
            or not isinstance(payload[0].get("universe"), list)
            or not isinstance(payload[1], list)):
        raise ValueError("hyperliquid payload is not [meta, ctxs]")
    meta, ctxs = payload
    universe = meta["universe"]
    if len(universe) != len(ctxs):
        # Index-aligned arrays of different lengths mean every pairing
        # after the gap would attribute one asset's funding to another.
        # Fail the venue loudly instead of silently truncating (zip).
        raise ValueError(
            f"hyperliquid universe/ctxs length mismatch: "
            f"{len(universe)} vs {len(ctxs)}")
    out = []
    for asset, ctx in zip(universe, ctxs):
        if not isinstance(asset, dict) or not isinstance(ctx, dict):
            continue
        if asset.get("isDelisted"):
            continue
        name = asset.get("name")
        rate = _rate(ctx.get("funding"))
        if rate is None or not isinstance(name, str) or not name.strip():
            continue
        coin, mult = canonical_symbol(name)
        if not _valid_coin(coin):
            continue
        mark = _clean_positive(ctx.get("markPx"))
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
    if not isinstance(payload, list):
        raise ValueError("gate contracts payload is not a list")
    volumes = {}
    if isinstance(tickers_payload, list):
        for t in tickers_payload:
            if not isinstance(t, dict):
                continue
            v = _clean_nonnegative(t.get("volume_24h_quote"))
            if v is not None and isinstance(t.get("contract"), str):
                volumes[t["contract"]] = v
    out = []
    for c in payload:
        if not isinstance(c, dict) or c.get("in_delisting"):
            continue
        name = c.get("name", "")
        if not isinstance(name, str) or not name.endswith("_USDT"):
            continue
        rate = _rate(c.get("funding_rate"))
        if rate is None:
            continue
        # Missing interval -> assume 8h but flag it (APR scale
        # unverified). A present-but-invalid interval (negative, zero,
        # non-numeric) used to crash the whole scan or silently fall
        # back; skip the row instead of guessing its APR scale.
        if c.get("funding_interval") is None:
            interval_h, assumed = 8.0, True
        else:
            interval_s = _clean_positive(c.get("funding_interval"))
            if interval_s is None or not (MIN_INTERVAL_H
                                          <= interval_s / 3600.0
                                          <= MAX_INTERVAL_H):
                continue
            interval_h, assumed = interval_s / 3600.0, False
        coin, mult = canonical_symbol(name[:-len("_USDT")])
        if not _valid_coin(coin):
            continue
        mark = _clean_positive(c.get("mark_price"))
        out.append(Quote("gate", coin, rate, interval_h,
                         mark=mark / mult if mark else None,
                         volume24h_usd=volumes.get(name),
                         next_funding_unix=_ts(c.get("funding_next_apply")),
                         interval_assumed=assumed))
    return out


def parse_aster(premium_payload, funding_info_payload=None,
                ticker24_payload=None):
    """Binance-style premiumIndex + fundingInfo (per-symbol interval)."""
    if not isinstance(premium_payload, list):
        raise ValueError("aster premiumIndex payload is not a list")
    volumes = {}
    if isinstance(ticker24_payload, list):
        for t in ticker24_payload:
            if not isinstance(t, dict):
                continue
            v = _clean_nonnegative(t.get("quoteVolume"))
            if v is not None and isinstance(t.get("symbol"), str):
                volumes[t["symbol"]] = v
    # symbol -> interval hours, or None when fundingInfo lists the
    # symbol with an invalid interval (present-but-broken: skip the
    # row rather than assume). Absent symbol -> assume 8h, flagged.
    intervals = {}
    if isinstance(funding_info_payload, list):
        for row in funding_info_payload:
            if not isinstance(row, dict) \
                    or not isinstance(row.get("symbol"), str):
                continue
            h = _clean_positive(row.get("fundingIntervalHours"))
            intervals[row["symbol"]] = \
                h if h is not None and MIN_INTERVAL_H <= h \
                <= MAX_INTERVAL_H else None
    out = []
    for row in premium_payload:
        if not isinstance(row, dict):
            continue
        sym = row.get("symbol", "")
        if not isinstance(sym, str) or not sym.endswith("USDT") \
                or len(sym) <= len("USDT"):
            continue
        rate = _rate(row.get("lastFundingRate"))
        if rate is None:
            continue
        if sym in intervals:
            if intervals[sym] is None:
                continue
            interval_h, assumed = intervals[sym], False
        else:
            interval_h, assumed = 8.0, True
        coin, mult = canonical_symbol(sym[:-len("USDT")])
        if not _valid_coin(coin):
            continue
        mark = _clean_positive(row.get("markPrice"))
        out.append(Quote("aster", coin, rate, interval_h,
                         mark=mark / mult if mark else None,
                         volume24h_usd=volumes.get(sym),
                         # premiumIndex nextFundingTime is milliseconds
                         next_funding_unix=_ts(row.get("nextFundingTime"),
                                               divisor=1000.0),
                         interval_assumed=assumed))
    return out


def parse_dydx(payload):
    """GET /v4/perpetualMarkets; nextFundingRate settles hourly."""
    markets = payload.get("markets") if isinstance(payload, dict) else None
    if not isinstance(markets, dict):
        raise ValueError("dydx payload has no markets object")
    out = []
    for ticker, m in markets.items():
        if not isinstance(m, dict) or m.get("status") != "ACTIVE" \
                or not isinstance(ticker, str) \
                or not ticker.endswith("-USD") or len(ticker) <= 4:
            continue
        rate = _rate(m.get("nextFundingRate"))
        if rate is None:
            continue
        coin, mult = canonical_symbol(ticker[:-len("-USD")])
        if not _valid_coin(coin):
            continue
        mark = _clean_positive(m.get("oraclePrice"))
        out.append(Quote("dydx", coin, rate, 1.0,
                         mark=mark / mult if mark else None,
                         volume24h_usd=_f(m.get("volume24H"))))
    return out


PARSERS = {
    "hyperliquid": lambda raw: parse_hyperliquid(raw),
    "gate": lambda raw: (parse_gate(raw["contracts"], raw.get("tickers"))
                         if isinstance(raw, dict) else parse_gate(raw)),
    "aster": lambda raw: (parse_aster(raw["premiumIndex"],
                                      raw.get("fundingInfo"),
                                      raw.get("ticker24hr"))
                          if isinstance(raw, dict) else parse_aster(raw)),
    "dydx": lambda raw: parse_dydx(raw),
}


# ---------------------------------------------------------------------------
# Fetching (public endpoints, no keys)
# ---------------------------------------------------------------------------
def _http_json(url, payload=None, timeout=20, retries=2):
    # Public endpoints occasionally truncate a body (IncompleteRead)
    # or 502; one venue hiccup should not drop it from the scan.
    # Retries are for these idempotent public reads only.
    last = None
    for attempt in range(retries + 1):
        try:
            data = json.dumps(payload).encode() if payload is not None else None
            req = urllib.request.Request(
                url, data=data,
                headers={"Content-Type": "application/json",
                         "User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            last = exc
            if attempt < retries:
                time.sleep(0.5 * (attempt + 1))
    raise last


def _optional_json(url, timeout):
    """Best-effort fetch for enrichment payloads (volumes, intervals).

    Losing Gate tickers or Aster fundingInfo used to discard the whole
    venue, funding rates included. Degrade instead: quotes survive
    with volume_unknown / interval_assumed flags, which also keep
    them from triggering --alert-apr until the data is verifiable.
    """
    try:
        return _http_json(url, timeout=timeout)
    except Exception:
        return None


def fetch_venue(venue, timeout=20):
    if venue == "hyperliquid":
        raw = _http_json("https://api.hyperliquid.xyz/info",
                         {"type": "metaAndAssetCtxs"}, timeout)
    elif venue == "gate":
        raw = {"contracts": _http_json(
                   "https://api.gateio.ws/api/v4/futures/usdt/contracts",
                   timeout=timeout),
               "tickers": _optional_json(
                   "https://api.gateio.ws/api/v4/futures/usdt/tickers",
                   timeout)}
    elif venue == "aster":
        raw = {"premiumIndex": _http_json(
                   "https://fapi.asterdex.com/fapi/v1/premiumIndex",
                   timeout=timeout),
               "fundingInfo": _optional_json(
                   "https://fapi.asterdex.com/fapi/v1/fundingInfo",
                   timeout),
               "ticker24hr": _optional_json(
                   "https://fapi.asterdex.com/fapi/v1/ticker/24hr",
                   timeout)}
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
                 max_basis_pct=2.0, min_volume_usd=0.0, now=None,
                 hold_days=7.0, slippage_bps_per_fill=0.0,
                 venue_fee_bps=None):
    """Rank best short-high / long-low funding pair per coin.

    Round-trip cost assumes 4 taker fills (open+close on both legs),
    each charged fee+slippage bps (per-venue fee overrides via
    venue_fee_bps). Net APR amortizes that round-trip cost over
    hold_days: free funding tables rank gross spread, but a pair you
    must churn every day can be gross-positive and net-negative.
    Ranking is by net APR within each data-quality tier.
    Pairs whose leg mark prices diverge by more than max_basis_pct are
    flagged basis_risk (different asset, stale book, or a real dislocation
    that will likely eat the carry) and sorted below clean pairs. Pairs
    whose basis cannot be checked at all (a leg has no mark price) are
    flagged basis_unknown and sorted between clean and basis_risk pairs:
    unverifiable is not the same as verified-clean.
    """
    if now is None:
        now = time.time()
    elif _f(now) is None:
        # NaN now made hours_to_next_settlement NaN, which then
        # crashed --json/--save (allow_nan=False) mid-scan.
        raise ValueError("now must be a finite unix timestamp")
    for label, value in (("notional", notional),
                         ("fee_bps_per_fill", fee_bps_per_fill),
                         ("max_basis_pct", max_basis_pct),
                         ("min_volume_usd", min_volume_usd),
                         ("slippage_bps_per_fill", slippage_bps_per_fill)):
        if _clean_nonnegative(value) is None:
            raise ValueError(f"{label} must be finite and >= 0")
    if notional <= 0:
        raise ValueError("notional must be positive")
    if _clean_positive(hold_days) is None:
        raise ValueError("hold_days must be finite and > 0")
    venue_fee_bps = venue_fee_bps or {}
    for venue, fee in venue_fee_bps.items():
        if _clean_nonnegative(fee) is None:
            raise ValueError(f"venue_fee_bps[{venue!r}] must be >= 0")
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
        # 2 fills per leg (open+close), each leg at its venue's fee.
        cost_bps = sum(
            2 * (venue_fee_bps.get(leg.venue, fee_bps_per_fill)
                 + slippage_bps_per_fill)
            for leg in (short_leg, long_leg))
        round_trip_cost = notional * cost_bps / 10000.0
        net_carry_hold = daily_carry * hold_days - round_trip_cost
        net_apr = spread_apr - (round_trip_cost / notional) * 100.0 \
            * 365.0 / hold_days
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
            "net_apr_pct": round(net_apr, 2),
            "net_daily_usd": round(net_carry_hold / hold_days, 4),
            "net_carry_hold_usd": round(net_carry_hold, 4),
            "hold_days": hold_days,
            "cost_bps_round_trip": round(cost_bps, 2),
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
            # Either leg's settlement time unknown: hours_to_next_
            # settlement is then only the earlier *known* leg.
            "settlement_unknown": len(settle) < 2,
            # Either leg's APR rests on an assumed 8h interval.
            "interval_assumed": bool(short_leg.interval_assumed
                                     or long_leg.interval_assumed),
            # Liquidity of the weaker leg; None if either leg's volume
            # is unknown (such legs pass --min-volume unverified).
            "min_leg_volume_usd": (min(leg_volumes)
                                   if all(v is not None
                                          for v in leg_volumes) else None),
            "volume_unknown": any(v is None for v in leg_volumes),
            "extreme": spread_apr > 1000,
            "venues": sorted(seen),
        })
    # Unverifiable pairs (unknown basis, assumed interval, stale
    # settlement) rank below verified-clean ones: their headline APR
    # may be an artifact of missing data, not carry.
    rows.sort(key=lambda r: (2 if r["basis_risk"]
                             else 1 if (r["basis_unknown"]
                                        or r["interval_assumed"]
                                        or r["settlement_stale"]) else 0,
                             -r["net_apr_pct"]))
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
    elif _f(now) is None:
        raise ValueError("now must be a finite unix timestamp")
    if not isinstance(prev, dict) or not isinstance(prev.get("spreads"), list):
        raise ValueError("not a funding-spread snapshot (no spreads list)")
    if prev.get("tool") not in (None, "funding-spread"):
        raise ValueError(f"snapshot tool is {prev.get('tool')!r}, "
                         "not funding-spread")

    def key(r):
        return (r.get("coin"), r.get("short_venue"), r.get("long_venue"))

    prev_by = {}
    for r in prev["spreads"]:
        if (not isinstance(r, dict)
                or not all(isinstance(r.get(k), str) and r.get(k)
                           for k in ("coin", "short_venue", "long_venue"))
                or _f(r.get("spread_apr_pct")) is None):
            raise ValueError(f"malformed spread row in snapshot: {r!r:.120}")
        if key(r) in prev_by:
            raise ValueError(f"duplicate spread row in snapshot: {key(r)}")
        prev_by[key(r)] = r
    cur_by = {key(r): r for r in rows}
    persisting = []
    for k in sorted(set(prev_by) & set(cur_by), key=lambda k: str(k)):
        cur, old = cur_by[k], prev_by[k]
        persisting.append({
            "coin": k[0], "short_venue": k[1], "long_venue": k[2],
            "spread_apr_pct": cur["spread_apr_pct"],
            "prev_spread_apr_pct": old.get("spread_apr_pct"),
            "delta_pp": round(cur["spread_apr_pct"]
                              - old["spread_apr_pct"], 2),
        })
    persisting.sort(key=lambda r: -r["spread_apr_pct"])
    prev_ts = _f(prev.get("generated_at_unix"))
    return {
        "prev_generated_at_unix": prev_ts,
        "age_h": (round((now - prev_ts) / 3600.0, 3)
                  if prev_ts is not None else None),
        # A snapshot timestamped in the future (clock skew, hand-edited
        # file) makes persistence look fresher than it is; say so.
        "prev_from_future": bool(prev_ts is not None and prev_ts > now),
        "new": [cur_by[k]["coin"] for k in
                sorted(set(cur_by) - set(prev_by), key=lambda k: str(k))],
        "gone": [prev_by[k]["coin"] for k in
                 sorted(set(prev_by) - set(cur_by), key=lambda k: str(k))],
        "persisting": persisting,
    }


def alertable(row, min_volume_usd=0.0):
    """Verified-clean pair: unverifiable data must not page anyone."""
    return (not row["basis_risk"] and not row["basis_unknown"]
            and not row["settlement_stale"] and not row["interval_assumed"]
            and not (min_volume_usd > 0 and row["volume_unknown"]))


def alert_hits(rows, alert_apr=None, alert_net_apr=None,
               min_volume_usd=0.0):
    """Clean pairs crossing the gross and/or net alert threshold."""
    hits = []
    for r in rows:
        if not alertable(r, min_volume_usd):
            continue
        if alert_apr is not None and r["spread_apr_pct"] < alert_apr:
            continue
        if alert_net_apr is not None and r["net_apr_pct"] < alert_net_apr:
            continue
        if alert_apr is None and alert_net_apr is None:
            continue
        hits.append(r)
    return hits


def alert_text(hits):
    lines = [f"funding-spread alert: {len(hits)} pair(s)"]
    for r in hits[:10]:
        lines.append(
            f"{r['coin']}: short {r['short_venue']} "
            f"{r['short_apr_pct']:.1f}% / long {r['long_venue']} "
            f"{r['long_apr_pct']:.1f}% = gross {r['spread_apr_pct']:.1f}% "
            f"net {r['net_apr_pct']:.1f}% APR "
            f"(${r['net_daily_usd']:.2f}/day net, "
            f"break-even {r['break_even_days']}d)")
    lines.append("Not financial advice; funding resets every interval.")
    return "\n".join(lines)


def send_webhook(url, hits, fmt="generic", timeout=15,
                 telegram_chat_id=None):
    """POST an alert to the user's own webhook (Telegram/Discord/Slack).

    Only ever called with a URL the user passed on the command line;
    the tool has no default destination and sends no keys or balances,
    just the public spread rows that crossed the threshold. For
    Telegram the URL is the user's own bot endpoint
    (https://api.telegram.org/bot<TOKEN>/sendMessage) and the chat id
    is theirs: the token never leaves their command line / environment.
    """
    text = alert_text(hits)
    if fmt == "telegram":
        if telegram_chat_id in (None, ""):
            raise ValueError("telegram format needs a chat id "
                             "(--telegram-chat-id)")
        # Bot API sendMessage: text capped at 4096 chars.
        payload = {"chat_id": telegram_chat_id, "text": text[:4096],
                   "disable_web_page_preview": True}
    elif fmt == "discord":
        payload = {"content": text[:1900]}
    elif fmt == "slack":
        payload = {"text": text}
    else:
        payload = {"text": text, "tool": "funding-spread",
                   "version": VERSION, "alerts": hits}
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json",
                 "User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        resp.read()
        return resp.status


def format_table(rows, notional):
    lines = [f"{'coin':<10} {'short@venue':<22} {'long@venue':<22} "
             f"{'grossAPR':>10} {'netAPR':>9} {'net$/day':>9} "
             f"{'brk-even':>9} {'basis':>7} {'next-settle':>11}",
             "-" * 114]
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
        if r.get("interval_assumed"):
            flag += " !INT"
        lines.append(
            f"{r['coin']:<10} "
            f"{r['short_apr_pct']:>7.1f}% {r['short_venue']:<13} "
            f"{r['long_apr_pct']:>7.1f}% {r['long_venue']:<13} "
            f"{r['spread_apr_pct']:>9.1f}% {r['net_apr_pct']:>8.1f}% "
            f"{r['net_daily_usd']:>9.2f} "
            f"{be:>9} {basis:>7} {settle:>11}{flag}")
    hold = rows[0]["hold_days"] if rows else 7
    lines.append(f"\nPer ${notional:,.0f} notional per leg. Net = gross "
                 f"minus round-trip fees+slippage amortized over "
                 f"{hold:g}d hold. Simple APR, not a forecast. "
                 "Not financial advice.")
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
                    help="exit 3 if any clean pair gross spread >= this APR %%")
    ap.add_argument("--hold-days", type=float, default=7.0,
                    help="assumed hold for net APR (fees amortized over it)")
    ap.add_argument("--slippage-bps", type=float, default=0.0,
                    help="slippage per fill in bps, added to the fee")
    ap.add_argument("--venue-fee-bps", default="",
                    help="per-venue taker fee overrides, e.g. "
                         "hyperliquid=2.5,gate=5,aster=4,dydx=5")
    ap.add_argument("--min-net-apr", type=float, default=None,
                    help="drop pairs whose net APR is below this")
    ap.add_argument("--alert-net-apr", type=float, default=None,
                    help="exit 3 / webhook if any clean pair net APR >= this")
    ap.add_argument("--webhook-url", default=os.environ.get(
                        "FUNDING_SPREAD_WEBHOOK"),
                    help="POST alerts to your own webhook (Discord/Slack/"
                         "own bot); or set FUNDING_SPREAD_WEBHOOK")
    ap.add_argument("--webhook-format", choices=("generic", "discord",
                                                 "slack", "telegram"),
                    default="generic")
    ap.add_argument("--telegram-chat-id",
                    default=os.environ.get(
                        "FUNDING_SPREAD_TELEGRAM_CHAT_ID"),
                    help="chat id for --webhook-format telegram (your "
                         "own bot); or set "
                         "FUNDING_SPREAD_TELEGRAM_CHAT_ID")
    ap.add_argument("--watch", type=float, default=None, metavar="SECONDS",
                    help="rescan every SECONDS; alert only on pairs newly "
                         "crossing the threshold (Ctrl-C to stop)")
    ap.add_argument("--watch-runs", type=int, default=0,
                    help="stop after N watch scans (0 = forever)")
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
    # Dedupe (gate,gate used to double-count quotes) and accept case
    # variants; order preserved for deterministic error reporting.
    venues = list(dict.fromkeys(
        v.strip().lower() for v in args.venues.split(",") if v.strip()))
    unknown = [v for v in venues if v not in PARSERS]
    if unknown or not venues:
        ap.error(f"unknown venue(s): {unknown or venues}; "
                 f"choose from {sorted(PARSERS)}")
    if args.top < 1:
        ap.error("--top must be >= 1")
    # argparse happily parses nan/inf as floats, and NaN comparisons
    # are all False, so --notional nan used to sail through and emit
    # invalid JSON (bare NaN). Every numeric knob must be finite.
    for label, value in (("--notional", args.notional),
                         ("--fee-bps", args.fee_bps),
                         ("--min-spread-apr", args.min_spread_apr),
                         ("--max-basis-pct", args.max_basis_pct),
                         ("--min-volume", args.min_volume),
                         ("--timeout", args.timeout),
                         ("--hold-days", args.hold_days),
                         ("--slippage-bps", args.slippage_bps),
                         ("--min-net-apr", args.min_net_apr),
                         ("--watch", args.watch),
                         ("--alert-apr", args.alert_apr),
                         ("--alert-net-apr", args.alert_net_apr)):
        if value is not None and not math.isfinite(value):
            ap.error(f"{label} must be finite")
    if args.notional <= 0 or args.notional > 1e15:
        ap.error("--notional must be in (0, 1e15]")
    if not 0 <= args.fee_bps <= 10000:
        ap.error("--fee-bps must be in [0, 10000]")
    if args.min_volume < 0 or args.max_basis_pct < 0 \
            or args.min_spread_apr < 0:
        ap.error("--min-volume/--max-basis-pct/--min-spread-apr "
                 "must be >= 0")
    if args.alert_apr is not None and args.alert_apr < 0:
        ap.error("--alert-apr must be >= 0")
    if args.alert_net_apr is not None and args.alert_net_apr < 0:
        ap.error("--alert-net-apr must be >= 0")
    if not 0 < args.hold_days <= 3650:
        ap.error("--hold-days must be in (0, 3650]")
    if not 0 <= args.slippage_bps <= 10000:
        ap.error("--slippage-bps must be in [0, 10000]")
    if args.watch is not None and not 1 <= args.watch <= 86400:
        ap.error("--watch must be in [1, 86400] seconds")
    if args.watch_runs < 0:
        ap.error("--watch-runs must be >= 0")
    if args.webhook_url and not args.webhook_url.startswith(
            ("https://", "http://")):
        ap.error("--webhook-url must be http(s)")
    if args.webhook_format == "telegram":
        # Fail at startup, not at 3am when the first alert fires.
        if not args.webhook_url:
            ap.error("--webhook-format telegram needs --webhook-url "
                     "https://api.telegram.org/bot<TOKEN>/sendMessage "
                     "(your own bot)")
        if not args.telegram_chat_id:
            ap.error("--webhook-format telegram needs "
                     "--telegram-chat-id")
    elif args.telegram_chat_id:
        ap.error("--telegram-chat-id only applies with "
                 "--webhook-format telegram")
    # Per-venue fee overrides: venue=bps pairs, venue must be known.
    args.venue_fee_map = {}
    for part in args.venue_fee_bps.split(","):
        part = part.strip()
        if not part:
            continue
        name, sep, value = part.partition("=")
        name = name.strip().lower()
        fee = _f(value.strip()) if sep else None
        if name not in PARSERS or fee is None or not 0 <= fee <= 10000:
            ap.error(f"bad --venue-fee-bps entry: {part!r} "
                     "(want venue=bps, venue known, bps in [0,10000])")
        args.venue_fee_map[name] = fee
    if not 0 < args.timeout <= 300:
        ap.error("--timeout must be in (0, 300]")
    if args.save and args.fixture and os.path.abspath(args.save) \
            == os.path.abspath(args.fixture):
        ap.error("--save must not overwrite the --fixture input")
    if args.watch:
        seen, runs, code = set(), 0, 0
        try:
            while True:
                code, seen = scan_once(args, venues, seen)
                runs += 1
                if args.watch_runs and runs >= args.watch_runs:
                    return code
                time.sleep(args.watch)
        except KeyboardInterrupt:
            return code
    code, _ = scan_once(args, venues, None)
    return code


def scan_once(args, venues, seen_alert_keys):
    quotes, errors = [], {}
    if args.fixture:
        try:
            with open(args.fixture, encoding="utf-8") as fh:
                fixture = json.load(fh)
            if not isinstance(fixture, dict):
                raise ValueError("fixture top level is not an object "
                                 "{venue: raw payload}")
            for venue in venues:
                if venue not in fixture:
                    errors[venue] = "missing from fixture"
                    continue
                quotes.extend(PARSERS[venue](fixture[venue]))
        except (OSError, ValueError, TypeError, KeyError) as exc:
            print(f"error: --fixture: {exc}", file=sys.stderr)
            return 2, seen_alert_keys
    else:
        for venue in venues:
            try:
                quotes.extend(fetch_venue(venue, args.timeout))
            except Exception as exc:  # one venue down must not kill the scan
                errors[venue] = f"{type(exc).__name__}: {exc}"

    if not quotes:
        print(f"error: no quotes collected; venue errors: {errors}",
              file=sys.stderr)
        return 1, seen_alert_keys

    rows = [r for r in find_spreads(
                quotes, args.notional, args.fee_bps, args.max_basis_pct,
                args.min_volume, hold_days=args.hold_days,
                slippage_bps_per_fill=args.slippage_bps,
                venue_fee_bps=args.venue_fee_map)
            if r["spread_apr_pct"] >= args.min_spread_apr
            and (args.min_net_apr is None
                 or r["net_apr_pct"] >= args.min_net_apr)]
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
                        "min_volume_usd": args.min_volume,
                        "hold_days": args.hold_days,
                        "slippage_bps_per_fill": args.slippage_bps,
                        "venue_fee_bps": args.venue_fee_map},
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
            return 2, seen_alert_keys
    if args.save:
        try:
            with open(args.save, "w", encoding="utf-8") as fh:
                json.dump(snapshot, fh, indent=2, allow_nan=False)
        except (OSError, ValueError) as exc:
            print(f"error: --save: {exc}", file=sys.stderr)
            return 2, seen_alert_keys
    if args.json:
        print(json.dumps(snapshot, indent=2, allow_nan=False))
    else:
        if errors:
            print(f"warning: venue errors: {errors}", file=sys.stderr)
        print(format_table(rows[:args.top], args.notional))
        comp = snapshot.get("comparison")
        if comp:
            print(f"\nvs previous snapshot ({comp['age_h']}h old): "
                  f"{len(comp['persisting'])} persisting, "
                  f"new={comp['new'] or '-'} gone={comp['gone'] or '-'}")
    # Alert only on verified-clean pairs (see alertable()).
    hits = alert_hits(rows, args.alert_apr, args.alert_net_apr,
                      args.min_volume)
    if seen_alert_keys is not None:
        # Watch mode: page only on pairs newly crossing; a pair that
        # drops out and crosses again alerts again.
        keys = {(r["coin"], r["short_venue"], r["long_venue"])
                for r in hits}
        fresh = [r for r in hits
                 if (r["coin"], r["short_venue"], r["long_venue"])
                 not in seen_alert_keys]
        seen_alert_keys = keys
    else:
        fresh = hits
    if fresh and args.webhook_url:
        try:
            send_webhook(args.webhook_url, fresh, args.webhook_format,
                         telegram_chat_id=args.telegram_chat_id)
        except Exception as exc:
            print(f"warning: webhook failed: {type(exc).__name__}: {exc}",
                  file=sys.stderr)
    if fresh and not args.json:
        print("\n" + alert_text(fresh))
    return (3 if hits else 0), seen_alert_keys

if __name__ == "__main__":
    sys.exit(main())
