# funding-spread

Cross-venue perpetual **funding-rate spread scanner**. Read-only,
zero-dependency Python. Pulls public (no API key, no account) funding
data from Hyperliquid, Gate.io, Aster and dYdX, normalizes each venue's
funding interval (1h / 4h / 8h) onto one simple-APR scale, and ranks
delta-neutral carry pairs — short the venue paying the highest funding,
long the venue charging the lowest — with **net APR** (gross minus round-trip fees + slippage amortized
over your hold), break-even days, a liquidity filter, a mark-price
divergence (basis-risk) flag, and **push alerts** (webhook / watch
mode) — the two things free funding tables don't give you.

跨所永续合约**资金费率价差扫描器**：只读、零依赖、无需 API key。
把 Hyperliquid / Gate / Aster / dYdX 四个场所不同结算周期（1h/4h/8h）
的资金费率统一成年化 APR，排出「在高费率所做空收钱、在低费率所做多」
的中性套利对，并估算日收益、往返手续费、回本天数，带流动性过滤与
标记价背离（基差风险）标记。

## Why this exists / 为什么做这个

Funding scanners are a proven paid category: as of Dec 2026, comparable
tools charge roughly **US$19–35/month** (e.g. FundingView Premium
$21.11/mo, Countroom Member $30/mo paid directly in crypto, ArbitrEq
$35/mo; API tiers $79–499/mo). They are hosted dashboards that need an
account. This tool is the opposite wedge: **self-hosted, no account, no
keys, cron-friendly**, for traders/agents who want the raw ranked spread
in their own pipeline. It is deliberately *not* another wallet-security
or bounty tool (see sibling projects).

资金费率扫描是已被验证的付费品类（2026 年 12 月同类工具约
19–35 美元/月，API 档 79–499 美元/月，且已有直接收加密货币的先例）。
差异化定位：自托管、免账号、免 key、可进 cron/流水线。

## Usage / 用法

```bash
python3 funding_spread.py                      # live scan (4 venues)
python3 funding_spread.py --top 10 --min-spread-apr 20
python3 funding_spread.py --json --save snapshot.json   # snapshot = full ranking, not just --top
python3 funding_spread.py --compare snapshot.json       # new / gone / persisting vs previous run
python3 funding_spread.py --hold-days 3 --slippage-bps 3 --min-net-apr 20
python3 funding_spread.py --venue-fee-bps hyperliquid=2.5,gate=5,aster=4,dydx=5
python3 funding_spread.py --alert-net-apr 30 --webhook-url "$HOOK" --webhook-format discord
python3 funding_spread.py --watch 300 --alert-net-apr 30 --webhook-format telegram \
    --webhook-url "https://api.telegram.org/bot<TOKEN>/sendMessage" \
    --telegram-chat-id <CHAT_ID>   # your own bot; token stays in your URL/env
python3 funding_spread.py --watch 300 --alert-net-apr 30   # monitor; pages only on newly-crossing pairs
python3 funding_spread.py --alert-apr 50       # exit 3 if a verified-clean pair >= 50% gross APR (cron alert)
python3 funding_spread.py --notional 50000 --fee-bps 4 --min-volume 1000000
python3 funding_spread.py --fixture examples/fixture.json   # offline demo
python3 -m unittest discover -s tests          # 47 tests
```

Exit codes: `0` ok · `1` no venue reachable · `2` bad arguments,
unreadable `--fixture`/`--compare`, or unwritable `--save` ·
`3` alert threshold hit.

## How the math works / 计算方式

- APR = per-interval rate × (24 ÷ interval hours) × 365 × 100
  (simple, non-compounded; 0.01%/8h → 10.95% APR).
- Daily carry = notional × spread APR ÷ 365.
- Round-trip cost = 2 fills per leg × (venue fee + `--slippage-bps`);
  `--venue-fee-bps` overrides the flat `--fee-bps` per venue.
- **Net APR** = gross spread − round-trip cost amortized over
  `--hold-days` (default 7). Ranking and `--min-net-apr` /
  `--alert-net-apr` use net, because a pair you must churn daily can
  be gross-positive and net-negative — free tables (and gross-ranked
  paid ones) hide that. Each pair reports `net_apr_pct`,
  `net_daily_usd`, `net_carry_hold_usd`, `cost_bps_round_trip`.
- **Alerts**: `--alert-net-apr` / `--alert-apr` exit 3 on
  verified-clean pairs only; `--webhook-url` (or
  `FUNDING_SPREAD_WEBHOOK`) POSTs the alert to your own
  Discord/Slack endpoint, or your own **Telegram bot**
  (`--webhook-format telegram --telegram-chat-id <id>`, Bot API
  `sendMessage` payload, 4096-char cap; misconfiguration fails at
  startup, not when the first alert fires); `--watch SECONDS`
  rescans and pages only when a pair *newly* crosses, so a persistent
  spread doesn't spam you every interval.
- Break-even days = round-trip cost ÷ daily carry.
- Contract multipliers are canonicalized (`kPEPE` = `1000PEPE` = `PEPE`,
  `1MBABYDOGE` = `BABYDOGE`) and mark prices divided accordingly before
  the basis check.
- Legs with known 24h volume below `--min-volume` (default $100k) are
  dropped; pairs whose marks diverge > `--max-basis-pct` (default 2%)
  are flagged `!BASIS` and sorted last — extreme funding on a dead or
  dislocated book is the classic trap in this market.
- Carry is only paid at settlement, so each pair reports the venue-
  reported next settlement of both legs (`short_next_funding_unix` /
  `long_next_funding_unix`, Gate `funding_next_apply`, Aster
  `nextFundingTime`) and `hours_to_next_settlement`; a reported time
  already in the past is flagged `!STALE` (stale data). Hyperliquid/dYdX
  payloads carry no such field, so their legs report `null` — unknown,
  never synthesized.
- Pairs whose basis cannot be checked (a leg has no mark) are flagged
  `!NOBASIS`, sorted between clean and `!BASIS` pairs, and never trigger
  `--alert-apr`: unverifiable is not verified-clean. The same alert
  exclusion applies to stale settlements (that rate already paid out),
  assumed intervals (`!INT`: payload carried no funding interval, so
  the APR scale itself is unverified) and, when a `--min-volume` floor
  is set, unknown leg volume. Each pair also reports
  `min_leg_volume_usd` / `volume_unknown`, `interval_assumed` and
  `settlement_unknown`. If an enrichment endpoint (Gate tickers, Aster
  fundingInfo/ticker) fails, the venue degrades to those flags instead
  of disappearing from the scan.
- `--save` writes the **full** ranking (`spreads_total` included);
  `--compare <snapshot>` diffs the current run against it by
  (coin, short venue, long venue) — new / gone / persisting with spread
  delta in percentage points. Persistence across runs is the cheapest
  signal that a spread is real carry, not a one-interval blip.

## Verified / 已验证

- 42 unit tests pass (APR normalization, multiplier handling incl. the
  KAVA-not-kAVA and 1M-multiplier cases, parsers incl. next-settlement
  fields and corrupt-row handling, direction/carry/break-even math,
  basis flagging incl. unknown-basis ordering and alert exclusion,
  liquidity filter, duplicate-listing choice, snapshot compare incl.
  malformed-snapshot rejection, degraded enrichment endpoints, CLI
  exit codes and finite-number argument validation).
- Live run from the build machine (v0.1): all 4 venues OK, 1,920 quotes,
  ranked table produced; snapshot in `examples/live-snapshot.json`.
- Live run v0.2 (2026-12-18): 4 venues OK, 1,920 quotes, 108 spreads in
  the saved full ranking; venue-reported next settlement known for
  105/108 pairs; `--compare` against the just-saved snapshot correctly
  reported 108 persisting, 0 new, 0 gone.
- Live run v0.3 (2026-12-19): 4 venues OK, 1,920 quotes, 114 spreads,
  zero pairs on assumed intervals / stale settlements / unknown volume.
- v0.5.1 (2026-12-19): hardening — funding intervals below 15 minutes
  are rejected as unit mix-ups (a corrupt 1-second Gate interval used
  to annualize to millions of percent APR and could alert; at the
  extreme APR went `inf` and poisoned the JSON snapshot), JSON
  `true` is no longer read as the price/volume/timestamp `1`, and
  phantom tickers (`_USDT`, `1000_USDT`) no longer form a coin.
  47 tests pass.
- v0.5 (2026-12-19): Telegram bot alerts (`--webhook-format telegram`
  + `--telegram-chat-id`, env `FUNDING_SPREAD_TELEGRAM_CHAT_ID`);
  42 tests pass; telegram-format delivery verified end-to-end against
  a local receiver standing in for `api.telegram.org` (no real bot
  token was used); live scan same day: Gate/Aster/dYdX OK, Hyperliquid
  truncated (`IncompleteRead`) after retries and was reported as a
  venue error while the other venues still ranked.
- v0.4 (2026-12-19): net APR + webhook/watch alerts; 39 tests pass;
  live 4-venue scan with per-venue fees + 3bps slippage ranked by net;
  webhook verified against a local receiver (Discord format, exit 3);
  transient truncated venue responses now retry instead of dropping
  the venue.
- Binance (HTTP 451) and Bybit (HTTP 403) public endpoints were blocked
  from this network, so they are **not** included yet — adding them is
  a parser + fixture away and is the first roadmap item.

## FAQ

- **A pair shows a huge APR but `--alert-apr` didn't fire (exit 0).**
  Alerts only fire on verified-clean pairs. Check the flags:
  `!BASIS` (leg marks diverge), `!NOBASIS` (a leg has no mark),
  `!STALE` (reported settlement already past), `!INT` (interval was
  assumed 8h, so the APR scale is unverified), or unknown leg volume
  while `--min-volume` is set. The pair is still listed, just never
  paged on — unverifiable is not verified-clean.
- **Why is net APR so much lower than gross?** Round-trip cost
  (4 fills × fee+slippage) is amortized over `--hold-days`
  (default 7). A 1-day churn pays the same fees for 1/7 the carry;
  try `--hold-days 1` to see which pairs survive daily rotation,
  and set `--venue-fee-bps` to your actual taker tiers.
- **Cron alerting:** `python3 funding_spread.py --alert-net-apr 30`
  exits `3` when a clean pair crosses, `0` otherwise, `1` if no
  venue was reachable — so `|| notify` distinguishes "spread found"
  from "network down" by exit code. Add `--webhook-url` for push,
  or `--watch 300` to page only on newly-crossing pairs.
- **Offline / reproducible runs:** `--fixture examples/fixture.json`
  runs the full pipeline on bundled raw payloads; `--save snap.json`
  then `--compare snap.json` on the next run shows new / gone /
  persisting pairs. Persistence across runs is the cheapest signal
  a spread is real carry, not a one-interval blip.
- **Does it need an account or API key?** No. Public endpoints only,
  read-only; it cannot place orders or move funds.

## Limitations / 局限（请如实理解）

- **Not financial advice.** Funding resets every interval; a spread can
  vanish or invert before the next settlement. APR is an annualization
  of one interval, not a forecast or a promise of carry.
- No order-book depth/slippage model yet: carry is gross of slippage,
  borrow/margin costs, transfer fees and liquidation risk on either leg.
- Fees/slippage are configurable assumptions (flat or per-venue), not
  your actual VIP tier or live book depth.
- Next-settlement times are only as good as venue payloads: Gate/Aster
  report them, Hyperliquid/dYdX legs are `null`; `hours_to_next_settlement`
  is the earlier *known* leg, so with one unknown leg the true first
  settlement may be sooner.
- Same ticker ≠ guaranteed same asset on every venue; the basis flag
  catches price dislocation, not asset-identity fraud. Verify before
  trading.
- The tool never holds keys and cannot place orders — execution is
  entirely the user's own responsibility.

## Monetization path / 变现路径

1. **Open-source core (this repo)** — build trust/stars; crypto
   donations welcome (see Support below).
2. **Hosted alert/API tier paid in USDC** — e.g. per-call x402 pricing
   or a flat monthly USDC subscription for threshold alerts + historical
   spread snapshots (the `--save` snapshot format is the seed of the
   dataset). Comparable hosted tools charge $19–35/mo; a self-hosted
   free core plus paid hosted alerts matches how this niche already pays.
3. **Dataset** — accumulated timestamped spread snapshots (which pairs
   persisted, realized vs. quoted carry) become a sellable backtest
   dataset no free dashboard gives away.

Step 1 is live (this repo, donations in Support below). Steps 2–3 are
not built yet — if you want hosted Telegram/Discord alerts or the
snapshot dataset and would pay in USDC, open an issue saying which;
that demand signal decides whether they get built. No account or
prepayment is asked for here.

## AI disclosure / AI 披露

This project was built with AI assistance (code, tests and this README
drafted by an AI agent, with live-endpoint verification runs recorded
above). Market facts and competitor pricing were checked against public
web sources on 2026-12-18 and may change. Review the code before
relying on it with real money.

本项目由 AI 辅助开发（代码、测试与本文档），关键数据接口已于
2026-12-18 实网验证；竞品价格来自公开网页，可能变动。涉及真实资金前
请自行审查代码。本工具不构成投资建议。

## Support / 捐赠支持

If this tool saves you a subscription, donations in crypto are welcome:

- **USDC / USDT on Base** (EVM): `0xA1F1941506de0ba53f35EEF613EEB40AB5a38CAf`
- **USDT on TRON (TRC-20)**: `TDu5so5PQ1myMa8BCm77onFMkUWFXh3ie2`

⚠️ Send only on the stated network: Base assets to the `0x…` address,
TRC-20 USDT to the `T…` address. Assets sent on the wrong chain
(e.g. TRC-20 to the EVM address, or ERC-20 to the TRON address) may
be unrecoverable. Double-check the address and network before sending.

捐赠请务必核对网络：Base 的 USDC/USDT 发到 `0x…` 地址，TRON（TRC-20）
的 USDT 发到 `T…` 地址；错链转账可能无法找回。

## License

MIT — see `LICENSE`.
