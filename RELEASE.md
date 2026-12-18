# funding-spread — 发布包（未发布 / NOT PUBLISHED）

> 本文件只是发布前的准备材料。未经用户批准，不推送、不建仓、不发布。
> 收款只收加密货币：捐赠地址由用户在发布时提供，发布前不写任何地址
> （占位符 `<OWNER_TO_FILL_AT_PUBLISH>`，见 README）。

## GitHub 仓库建议

- **仓库名**：`funding-spread`
- **Description（英文）**：
  `Cross-venue perpetual funding-rate spread scanner: Hyperliquid, Gate, Aster, dYdX public data, no API key, APR-normalized carry pairs with break-even, basis-risk and next-settlement flags, snapshot diffing, cron exit codes. Stdlib-only Python, read-only.`
- **Topics**：`crypto` `perpetuals` `funding-rate` `arbitrage`
  `hyperliquid` `cli` `python` `no-dependencies`
- **License**：MIT（已有 LICENSE）
- **默认分支**：`main`；建议开启 Issues，关闭 Wiki/Projects

## 发布说明 / Release notes（v0.2.0 草稿）

### funding-spread v0.2.0

Read-only, zero-dependency scanner for cross-venue perpetual funding
spreads (Hyperliquid / Gate / Aster / dYdX public endpoints, no account,
no API key). Normalizes 1h/4h/8h funding intervals onto one simple-APR
scale and ranks short-high / long-low carry pairs with daily carry,
round-trip taker cost and break-even days. It never holds keys and
cannot place orders. Not financial advice.

**New in v0.2**
- **Next-settlement timing**: venue-reported next funding time per leg
  (Gate `funding_next_apply`, Aster `nextFundingTime`), hours to first
  settlement, `!STALE` flag when the reported time is already past.
  Hyperliquid/dYdX payloads don't carry the field, so those legs report
  `null` rather than a synthesized time.
- **Snapshot persistence diff**: `--save` now writes the full ranking
  (not just `--top`); `--compare <snapshot>` reports new / gone /
  persisting pairs with spread delta — persistence is the cheapest
  signal a spread is real carry, not a one-interval blip.
- **Alert quality**: pairs whose basis cannot be verified (a leg has no
  mark) are flagged `!NOBASIS`, sorted between clean and `!BASIS`
  pairs, and never trigger `--alert-apr`. Pairs also report
  `min_leg_volume_usd` / `volume_unknown`.
- Duplicate same-venue listings of one canonical coin (PEPE vs
  1000PEPE) now keep the more liquid listing, not the first seen.
- Argument validation: unknown venue / non-positive notional / `--top 0`
  etc. fail cleanly with exit 2 instead of a traceback or nonsense math;
  unreadable `--compare` snapshot also exits 2.

**Already in v0.1**
- Four venue parsers, contract-multiplier canonicalization
  (`kPEPE` = `1000PEPE` = `PEPE`, KAVA stays KAVA), liquidity filter,
  mark-divergence basis flag, `--json` / `--alert-apr` cron exit codes,
  offline `--fixture` mode.

**Verified 2026-12-18**: 24 unit tests pass; live run 4 venues OK,
1,920 quotes, 108 spreads, next settlement known for 105/108 pairs,
`--compare` self-diff 108 persisting / 0 new / 0 gone. Binance (451)
and Bybit (403) endpoints are blocked from the build network and are
not included yet.

**Honest limits**: not financial advice; funding resets every interval
and a spread can vanish or invert before settlement; no order-book
depth/slippage, borrow, transfer or liquidation model; single taker-fee
assumption; same ticker is not guaranteed same asset (basis flag catches
price dislocation, not identity fraud).

中文：跨所永续资金费率价差扫描器，只读、零依赖、免 key；v0.2 新增
下次结算时间、快照持久性对比（新/消失/持续）、不可验证基差不触发
告警。局限见上，不构成投资建议。

## CHANGELOG

### v0.2.0 — 2026-12-18（本地，未发布）
- 下次结算时间（Gate/Aster 实网字段核实；HL/dYdX 无字段报 null）+ !STALE
- --save 全量排行 + --compare 新/消失/持续 diff（方向翻转算消失+新）
- !NOBASIS 不可验证基差排序居中且不触发告警；min_leg_volume/volume_unknown
- 同所重复上市取流动性更高者；参数校验退出码 2
- 测试 13 → 24 全过；实网 1920 报价 / 108 价差 / 105 对有结算时间

### v0.1.0 — 2026-12-18（本地，未发布）
- 四场所公开接口、APR 归一、倍数归一、流动性过滤、基差标记、cron 退出码

## 发布检查清单（用户批准后执行）

- [ ] 用户批准发布并提供加密货币捐赠地址（替换占位符）
- [ ] 建仓、推送、打 v0.2.0 tag、贴上方发布说明
- [ ] 仓库描述/topics 按上设置；确认 README 无真实地址/密钥
- [ ] 发布后实网再跑一遍并更新 Verified 日期
