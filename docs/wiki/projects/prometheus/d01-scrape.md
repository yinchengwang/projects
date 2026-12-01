---
project: prometheus
feature: scrape
title: 拉取采集循环
page_type: feature
schema_version: 1
refs:
  - path: ./scrape/scrape.go
    symbols: [scrapeLoop]
---
## 一句话职责

`scrapeLoop` 是 Prometheus 对每个 target 的「心跳」：`scrape/scrape.go`（3270 行）里它实现 `loop` 接口（`run(errc)` / `setForcedError` / `setScrapeFailureLogger` / `stop` / `getCache` / `disableEndOfRunStalenessMarkers`），按 `interval` 定时拉取 HTTP 指标端点、解析文本协议、把样本追加到存储，并写入 `up`、`scrape_duration_seconds` 等自监控样本。它不负责发现 target（那是 `scrapePool.Sync` 的职责），不负责 PromQL 查询，也不负责远端写入。源码对 `scrapeAndReport` 的注释点出核心约束「performs a scrape and then appends the result to the storage together with reporting metrics, by using as few appenders as possible. In the happy scenario, a single appender is used.」

## 机制是什么

`scrapeLoop` 结构体本身是一张配置表：三个上下文 `ctx`（本地可取消，用来同步 `run()`/`stop()`）、`parentCtx`（进程级 shutdown）、`appenderCtx`（父上下文加额外 appender 信息，注释说「Potentially remove-able with removal of AppenderV1」）；`cache *scrapeCache`；`interval` / `timeout`；三个 mutator（`sampleMutator`、`sampleMutatorWithMetadata`、`reportSampleMutator`）；`scraper scraper`；appendable 与 appendableV2；`buffers *pool.Pool`；`offsetSeed`；`symbolTable *labels.SymbolTable`；以及从 `config.ScrapeConfig` 抄来的 `sampleLimit`、`bucketLimit`、`labelLimits`、`fallbackScrapeProtocol`、`mrc`（metric relabel configs）、`honorLabels`、`honorTimestamps`、`trackTimestampsStaleness`、`enableNativeHistogramScraping`、`enableCompression` 等。`scrape.Options` 侧还有 `synthesizeST`、`enableSTZeroIngestion`、`parseST`（注释：`parseST` 是后来新增的，旧行为用 `EnableStartTimestampZeroIngestion` 兼顾，待移除）、`enableTypeAndUnitLabels`、`enableOpenMetrics2`、`reportExtraMetrics`、`appendMetadataToWAL`、`passMetadataInContext`、`skipJitterOffsetting`、`scrapeOnShutdown`、`initialScrapeOffset` 等开关。`newScrapeLoop` 的注释特意说明「Technically this could be a scrapePool method, but it's a standalone function to make it clear scrapeLoop can be used outside scrapePool lifecycle (e.g. in tests).」

`scrapeCache` 是每次采集之间的状态记忆，注释原话「tracks mappings of exposed metric strings to label sets and storage references. Additionally, it tracks staleness of series between scrapes. Cache is meant to be used per a single target.」它用 `series map[uint64]cacheEntry` 以 `xxhash.Sum64` 的 metric 字符串哈希为键，注释解释「Keyed by hash and stored by value to avoid retaining a heap-allocated metric string and *cacheEntry pointer per active series」；`seriesCur` / `seriesPrev []uint64` 只存哈希，注释强调「Storing uint64 hashes keeps both slices pointer-free (noscan) at ~16 B/series across both slices」。此外还有 `droppedSeries`、`movedRefs`、`replacedPrev` / `extraPrev` / `extraCur` 等惰性分配的字段，分别处理中途删除 series、ref 轮换和元数据 relabel 的场景；`metaMtx` 保护 `metadata map[string]*metaEntry`，注释说明「Mutex is needed due to api touching it when metadata is queried」。

`targetScraper` 实现 `scraper` 接口（`scrape` / `readResponse` / `Report` / `offset`）：持有 `http.Client`、`req`、超时、gzip reader、bodySizeLimit、acceptHeader、acceptEncodingHeader；`zstdMaxWindowSize = 8 << 20` 与池化的 zstd decoder 支持 `zstd,gzip` 压缩协商。`acceptHeader` 按 `ScrapeProtocolsHeaders` 权重生成 `q=0.N` 参数并追加 `*/*` 兜底。`errBodySizeLimit = errors.New("body size limit exceeded")` 与 `errZstdNotEnabled` 是两条常见失败原因。

## 怎么实现的

`run(errc)` 是定时循环：先创建 `ticker = time.NewTicker(sl.interval)`；若 `getScrapeOffset()` 算出初始偏移（由 `scraper.offset(interval, offsetSeed)` 加 `initialScrapeOffset` 组成，`skipJitterOffsetting` 可关掉抖动），就 `select` 等 offset 或 `sl.ctx.Done()`；随后 `ticker.Reset(sl.interval)` 让抓取时间对齐到 offset+interval。每轮先做一次 `default:` 非阻塞 ctx 检查，再取 `scrapeTime := time.Now().Round(0)`；`AlignScrapeTimestamps` 开启时，容差 `min(sl.interval/100, ScrapeTimestampTolerance)`（后者是 `2 * time.Millisecond`），若 tick 被跳过就循环把 `alignedScrapeTime` 加上 interval 追赶，容差内的时间被对齐。注释明确这是「Temporary workaround for a jitter in go timers that causes disk space increase in TSDB」并附 issue 7846；`Round(0)` 则保证使用 wall clock，避免 `.Sub`/`.Add` 与单调时钟混用产生偏差。`defer` 里若 `scrapeOnShutdown` 会再抓一次，然后 `close(sl.stopped)`，并在父上下文未取消且未禁用 staleness marker 时调 `endOfRunStaleness`。

`scrapeAndReport(last, appendTime, errc)` 是事务骨架。它先创建 `otel` span「scrape」，若非首次抓取则记录 `targetIntervalLength`；强制错误（`setForcedError`）直接走失败路径，否则用 `context.WithTimeout(trace.ContextWithSpan(sl.parentCtx, span), sl.timeout)` 限制抓取，调 `sl.scraper.scrape(scrapeCtx)`，再从 `sl.buffers.Get(sl.lastScrapeSize + bytes.MinRead)` 取复用缓冲，由 `readResponse` 读入并解压，注释说明「Avoid copying the body when bytes.Buffer.ReadFrom grows before reading EOF」。关键顺序写在注释里：「Acquire the storage appender only after the HTTP scrape and body read finish so slow or blocked targets do not hold open storage appenders during network I/O.」两个 defer 分别负责 `Commit`/`Rollback` 与 `report`：出错则 `Rollback`，成功则 `Commit` 并记录 `targetScrapeDuration`。抓取失败时仍用空 body 调一次 `app.append`，注释「A failed scrape is the same as an empty scrape, we still call sl.append to trigger stale markers」；解析失败或超限时先 `Rollback`，换新 appender 再以空 scrape 触发 staleness。

解析与追加在 `scrapeLoopAppender.append(b, contentType, ts)` 里完成。`len(b) == 0` 时只调 `updateStaleMarkers` 与 `cache.iterDone(false)`；否则 `textparse.New(b, contentType, sl.symbolTable, ParserOptions{...})` 根据 `Content-Type` 选择 Prometheus/OpenMetrics 解析器，并传入 native histogram、classic→NHCB 转换、OpenMetrics 2 等开关；`p == nil` 时记录「Failed to determine correct type of scrape target.」并返回错误。`app := appenderWithLimits(sl.Appender, sl.sampleLimit, sl.bucketLimit, sl.maxSchema)` 把裸 appender 包成 `timeLimitAppender`（`maxAheadTime = 10 * time.Minute`）、`limitAppender`、`bucketLimitAppender`、`maxSchemaAppender` 的叠加层，注释指出 `sampleLimit` 在 relabel 丢弃之后生效。逐条 `p.Next()` 处理 `EntryType` / `EntryHelp` / `EntryUnit`（更新 metadata 缓存）、`EntryComment`（跳过）、`EntryHistogram` 与普通 series；`honorTimestamps` 关闭时把解析出的时间戳置 nil，强制用抓取时间。新 series 会经 `sl.sampleMutator(lset)`（honor labels + metric relabel）、空 labelset 丢弃、必须有 `__name__`、`IsValid(validationScheme)`、`verifyLabelLimits` 等检查。缓存命中则复用 `cacheEntry.ref` 与 `lset`，从而把暴露字符串映射到既有 series 引用。

staleness 的收尾很讲究：`updateStaleMarkers` 对 `forEachStale` 里的 series 设 `aOptionRejectEarlyOOO = storage.AppendOptions{DiscardOutOfOrder: true}`，追加 `math.Float64frombits(value.StaleNaN)`，并吞掉 `ErrOutOfOrderSample` / `ErrDuplicateSampleForTimestamp`（注释：目标消失又回来时属于预期）。`endOfRunStaleness` 会等两个 tick 再加 10% interval，注释解释「the target may be recreated」且若父上下文被取消就假定进程关闭、不写 marker；写完还会检查 `disabledEndOfRunStalenessMarkers`，避免与重建后的抓取产生乱序样本。自监控样本由 `reportSample` 定义，名字后缀 `\xff` 以避免与真实指标冲突（注释原话「suffixed with the invalid \xff unicode rune to avoid collisions with scraped metrics in the cache」），包括 `up`、`scrape_duration_seconds`、`scrape_samples_scraped`、`scrape_samples_post_metric_relabeling`、`scrape_series_added`、`scrape_timeout_seconds`、`scrape_sample_limit`、`scrape_body_size_bytes`。

## 关键取舍

**源码事实：** `scrape/scrape.go`（3270 行）`scrapeAndReport` 注释「by using as few appenders as possible. In the happy scenario, a single appender is used.」以及「A scrape should only be cancelled on shutdown, not on reloads.」另一处注释「Acquire the storage appender only after the HTTP scrape and body read finish so slow or blocked targets do not hold open storage appenders during network I/O.」

**源码事实：** `run` 注释「Temporary workaround for a jitter in go timers that causes disk space increase in TSDB.」`scrapeCache` 注释「Keyed by hash and stored by value to avoid retaining a heap-allocated metric string and *cacheEntry pointer per active series.」以及「Storing uint64 hashes keeps both slices pointer-free (noscan) at ~16 B/series across both slices.」`endOfRunStaleness` 注释「the target may be recreated, so we wait just over 2 scrape intervals before creating them.」`reportSample` 注释「suffixed with the invalid \xff unicode rune to avoid collisions with scraped metrics in the cache.」

**架构推论：** 其一，先网络 I/O 后拿 appender，避免慢目标长期占用存储写事务。其二，缓存以哈希而非原始字符串为键，把每 series 的堆占用压到常数级。其三，时间对齐与容差是对 Go timer 抖动妥协，牺牲少量精确性换 TSDB 磁盘稳定。其四，失败抓取也走追加路径写 staleness，保证查询侧不会把消失的目标误判为「一直静止」。其五，`\xff` 后缀用「非法字符」为内部指标保留命名空间。

而有一处主核明显更强：**主核 `engine/db/` 的事务有明确的 `COPY` 批导入路径、`pg_stat_progress_copy` 进度视图与 `pg_stat_activity.wait_event_type` 等待事件；Prometheus 的 `scrapeLoop` 虽然把抓取与追加分段计时并记录了 target 级指标，但「这次抓取里哪个 series 被 relabel 丢掉、哪个 bucket 超限」只能从 `scrape_samples_post_metric_relabeling` 这类聚合计数反推**——缺少逐 series 的可观测轨迹。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `scrape/scrape.go` | `scrapeLoop` | 每 target 的采集状态机（3270 行） |
| `scrape/scrape.go` | `newScrapeLoop` | 构造与配置抄写 |
| `scrape/scrape.go` | `run` | 定时、抖动对齐、关闭收尾 |
| `scrape/scrape.go` | `scrapeAndReport` | HTTP + appender + report 事务骨架 |
| `scrape/scrape.go` | `scrapeCache` | series/ref/metadata 缓存与 staleness |
| `scrape/scrape.go` | `scrapeLoopAppender.append` | 文本解析与样本追加 |
| `scrape/scrape.go` | `appenderWithLimits` | 时间/样本/bucket/schema 限额叠加 |

## 参考

- [Prometheus 源码：scrape/scrape.go](https://github.com/prometheus/prometheus/blob/main/scrape/scrape.go)
- [Prometheus 文档：Scrape configuration](https://prometheus.io/docs/prometheus/latest/configuration/configuration/#scrape_config)
- [Prometheus 文档：OpenMetrics 格式](https://openmetrics.io/)
- [Prometheus issue #7846：Go timer jitter](https://github.com/prometheus/prometheus/issues/7846)

## 与主核 / AI 的关系

Prometheus 的 `scrapeLoop` 对应主核 `engine/db/` 的 **批量导入 + 事务提交路径**：`scrapeAndReport` 的「一次抓取一个 appender」≈ 主核 `COPY` 的单批导入事务；`appenderWithLimits` 的层层包装 ≈ 主核对导入行的约束检查与 `statement_timeout`；`scrapeCache` 的哈希→ref 映射 ≈ 主核的 catalog / 系统表缓存，把名字解析成内部 oid；`updateStaleMarkers` 写 `StaleNaN` ≈ 主核用 MVCC 删除标记表示元组不可见，但语义相反（Prometheus 靠写特殊值而非事务可见性）；`up` / `scrape_duration_seconds` ≈ `pg_stat_progress_copy` / `pg_stat_activity` 的自监控。**具体对照**：`ScrapeTimestampTolerance` 的时间对齐 ≈ 主核对 `synchronous_commit` 的取舍；`\xff` 后缀的保留命名空间 ≈ 主核 `pg_catalog` 与用户表的隔离。**主核更强的一处是导入过程逐行可观测且失败可精确回滚到保存点**，Prometheus 只能通过顶层 Rollback + 空 scrape 间接恢复。

对 agent 工程有五条启示。其一，**慢 I/O 不要持有写事务**：agent 调外部工具后再开数据库事务。其二，**用哈希缓存降内存**：agent 的会话状态以内容哈希索引。其三，**失败也要留下显式状态**：agent 的工具失败应写「不可用」标记而非沉默。其四，**内部指标与用户数据要命名空间隔离**：避免命名碰撞。其五，**收尾逻辑要防重建竞态**：agent 的后台任务取消时要等待并二次确认，避免写脏状态。
