# funding-spread — 发布记录

> 仓库已发布：github.com/zxxsnfjenxd-glitch/funding-spread（用户已授权推送更新）。
> 收款只收加密货币：捐赠地址已挂 README Support 节与
> `.github/FUNDING.yml`（Base USDC/USDT + TRON USDT，含错链提醒）。

## GitHub 仓库建议

- **仓库名**：`funding-spread`
- **Description（英文）**：
  `Cross-venue perpetual funding-rate spread scanner: Hyperliquid, Gate, Aster, dYdX public data, no API key, APR-normalized carry pairs with break-even, basis-risk and next-settlement flags, snapshot diffing, cron exit codes. Stdlib-only Python, read-only.`
- **Topics**：`crypto` `perpetuals` `funding-rate` `arbitrage`
  `hyperliquid` `cli` `python` `no-dependencies`
- **License**：MIT（已有 LICENSE）
- **默认分支**：`main`；建议开启 Issues，关闭 Wiki/Projects

## CHANGELOG 追加
### v0.5.1 — 2026-12-19
- 边界修复：结算周期下限 15 分钟（Gate funding_interval=1 秒/Aster 0.0001h 这类单位错位此前年化出百万级 APR 且可触发告警，极端时 APR=inf 毒化 JSON 快照）；JSON true 不再被当作价格/成交量/时间戳 1；`_USDT`/`1000_USDT` 等幻影币种不再成对；find_spreads/compare 的 now 非有限值干净报错
- README 补 FAQ（告警为何不触发、net 与 gross 差、cron 退出码、离线 fixture）
- 测试 42→47 全过，fixture 离线冒烟正常
### v0.5.0 — 2026-12-19
- Telegram 告警：--webhook-format telegram + --telegram-chat-id（或环境变量 FUNDING_SPREAD_TELEGRAM_CHAT_ID），用户自有 bot 的 sendMessage 端点，token 只在用户自己的 URL 里；配置错误启动即报错
- 测试 39→42 全过；telegram 格式对本地接收端端到端验通（未用真实 bot token）；实网扫描 Gate/Aster/dYdX 正常、Hyperliquid 截断重试后报 venue error 其余照常排行
### v0.4.0 — 2026-12-19
- 净费率差异化：net APR（往返手续费+滑点按 --hold-days 摊销）、逐所费率 --venue-fee-bps、按净值排序、--min-net-apr 过滤
- 告警差异化：--alert-net-apr、--webhook-url 推送（generic/discord/slack）、--watch 监控只报新穿越不刷屏
- 实网截断响应重试，不再丢场所；测试 32→39 全过；实网四场所按净排序验通，webhook 本地接收验通

## 发布说明 / Release notes（v0.3.0 草稿）

### funding-spread v0.3.0

Read-only, zero-dependency scanner for cross-venue perpetual funding
spreads (Hyperliquid / Gate / Aster / dYdX public endpoints, no account,
no API key). Normalizes 1h/4h/8h funding intervals onto one simple-APR
scale and ranks short-high / long-low carry pairs with daily carry,
round-trip taker cost and break-even days. It never holds keys and
cannot place orders. Not financial advice.

**New in v0.3**
- **Million-multiplier contracts**: `1MBABYDOGE` / `1000000MOG` now
  canonicalize to the plain ticker (mark divided accordingly); before,
  they never matched the same asset on other venues.
- **Unverifiable data cannot alert**: pairs on a stale settlement
  (rate already paid out), an assumed 8h interval (`!INT`, payload
  carried no interval so the APR scale is unverified) or unknown leg
  volume (when a `--min-volume` floor is set) join `!NOBASIS` in never
  triggering `--alert-apr`, and rank below verified-clean pairs.
- **Degraded, not dead**: if Gate tickers or Aster fundingInfo/ticker
  endpoints fail, the venue's quotes survive with
  `volume_unknown`/`interval_assumed` flags instead of the whole
  venue vanishing.
- **Corrupt-row hardening**: negative/zero/non-numeric funding
  intervals, bool or absurd (>100%/interval) rates, non-positive
  marks (opposite-signed marks used to crash the basis math),
  Hyperliquid universe/ctxs length mismatch, and malformed snapshot
  rows for `--compare` are skipped or rejected cleanly. CLI numeric
  arguments must be finite (`--notional nan` used to emit invalid
  JSON); unreadable `--fixture` / unwritable `--save` exit 2 instead
  of a traceback; `--save` refuses to overwrite the fixture input.

**Already in v0.2**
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

**Verified**: 32 unit tests pass. Live run v0.3 (2026-12-19): 4 venues
OK, 1,920 quotes, 114 spreads, zero pairs on assumed intervals / stale
settlements / unknown volume. (v0.2, 2026-12-18: 108 spreads,
`--compare` self-diff 108 persisting / 0 new / 0 gone.) Binance (451)
and Bybit (403) endpoints are blocked from the build network and are
not included yet.

**Honest limits**: not financial advice; funding resets every interval
and a spread can vanish or invert before settlement; no order-book
depth/slippage, borrow, transfer or liquidation model; single taker-fee
assumption; same ticker is not guaranteed same asset (basis flag catches
price dislocation, not identity fraud).

中文：跨所永续资金费率价差扫描器，只读、零依赖、免 key；v0.3 新增
1M 倍数合约归一、过期结算/假设间隔/未知量不触发告警、富集接口失败
降级不丢场所、畸形数据与 NaN 参数干净拒绝。局限见上，不构成投资建议。

## CHANGELOG

### v0.3.0 — 2026-12-19（本地，未发布）
- 1M/1000000/100000 倍数合约归一（1MBABYDOGE 此前永不匹配其他场所）
- 过期结算/假设间隔(!INT)/未知腿量与 !NOBASIS 一样不触发 --alert-apr
- Gate tickers / Aster fundingInfo·ticker 失败降级标记，不再丢整个场所
- 畸形行硬化：负/零间隔、bool/荒谬费率、非正标记价（曾崩基差计算）、
  HL universe/ctxs 长度不一致、--compare 畸形快照、NaN/inf 参数、
  --fixture/--save 干净退出 2、--save 拒绝覆盖 fixture 输入
- fixture 结算时间改远期（原固定时间已成定时炸弹）+ 补成交量字段
- 测试 24 → 32 全过；实网四场所 1920 报价 / 114 价差
- README 挂双捐赠地址（含错链提醒）+ .github/FUNDING.yml

### v0.2.0 — 2026-12-18（本地，未发布）
- 下次结算时间（Gate/Aster 实网字段核实；HL/dYdX 无字段报 null）+ !STALE
- --save 全量排行 + --compare 新/消失/持续 diff（方向翻转算消失+新）
- !NOBASIS 不可验证基差排序居中且不触发告警；min_leg_volume/volume_unknown
- 同所重复上市取流动性更高者；参数校验退出码 2
- 测试 13 → 24 全过；实网 1920 报价 / 108 价差 / 105 对有结算时间

### v0.1.0 — 2026-12-18（本地，未发布）
- 四场所公开接口、APR 归一、倍数归一、流动性过滤、基差标记、cron 退出码

## 发布检查清单（用户批准后执行）

- [ ] 用户批准发布（捐赠地址已挂 README + FUNDING.yml）
- [ ] 建仓、推送、打 v0.3.0 tag、贴上方发布说明（RELEASE.md 不推）
- [ ] 仓库描述/topics 按上设置；确认无密钥（捐赠地址为公开收款地址）
- [ ] 发布后实网再跑一遍并更新 Verified 日期
