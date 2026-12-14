---
project: chroma
feature: write-quorum
title: write_quorum 多副本法定写入：等齐法定数量才算落盘
page_type: feature
schema_version: 2
refs:
  - path: rust/wal3/src/quorum_writer.rs
    symbols: [write_quorum, FuturesUnordered, ok_count, deadline, pending]
  - path: rust/wal3/src/interfaces/repl/fragment_manager.rs
    symbols: [ReplicatedFragmentUploader, upload_parquet, compute_mask, compute_mask_from_counts, process_quorum_results, QuorumOutcome, QuorumWriteResult, StorageWrapper, minimum_allowed_replication_factor, slow_writer_tolerance, decimation_interval, minimum_failures_to_exclude_replica]
  - path: rust/wal3/src/lib.rs
    symbols: [FragmentUuid, Error]
  - path: rust/wal3/src/interfaces/mod.rs
    symbols: [UploadResult, FragmentUploader]
  - path: rust/wal3/src/interfaces/repl/mod.rs
    symbols: [ReplicatedFragmentOptions]
---

# write_quorum 多副本法定写入：等齐法定数量才算落盘

## 先讲个场景

复制模式下，一个 parquet 片段会同时上传到多个地域的存储。假设配置了三个副本，法定数量是二。理想情况三个副本都很快返回，你拿到三份一致的结果；现实中常见的却是：一个副本 20 毫秒返回成功，一个副本因网络抖动慢了十几秒，第三个副本直接报 503。这时你要回答三个问题：这次写入算成功还是失败？慢的那个副本要不要一直等？如果三个副本返回的内容不一致怎么办？

`write_quorum` 就是回答这三个问题的原语。它接收一组并发执行的 future，先把它们全部塞进 `FuturesUnordered` 并行推进，只数其中成功（`Ok`）的数量；一旦成功的个数达到调用方给的 `min_futures_to_wait_for`，就启动一个超时计时器，在剩余时间内继续收集结果，时间一到就把还没完成的 future 取消。它返回的结果向量与输入 future 一一对应：`Some(Ok(...))` 是成功、`Some(Err(...))` 是失败、`None` 是被超时取消。

调用方 `ReplicatedFragmentUploader::upload_parquet` 拿到这份结果后，还要做两件事：一是把成功的副本按路径、setsum、字节数两两比对，发现不一致就报 `ConsistencyError`；二是统计成功数是否达到法定数量，不够就报 `ReplicationError`。这一页就把"并行发起 → 等齐法定数 → 超时取消 → 一致性校验 → 结果归一"这条链拆开讲清。

## 一句话职责

`write_quorum` 是一个与业务无关的并发原语：并行跑一组 `Result` future，等到至少 `min_futures_to_wait_for` 个成功后再给剩余 future 一段 `timeout` 缓冲，超时即取消；`ReplicatedFragmentUploader` 用它把片段写到多个副本，再校验成功副本内容一致且数量达到法定值——两者合起来实现"少数副本故障不丢数据、多数成功才返回成功"。

## 机制是什么

### 它解决什么

**第一，把"部分失败"变成可控的等待策略。** 一个卡住的副本不该让整次写入无限等待。`write_quorum` 把等待分成两段：第一段无超时地等法定数量的成功，第二段只在有限窗口里等剩下的。慢副本在第二段超时后被取消（丢弃 `pending` 即可），写入照样返回。这正面回答了文件头部注释提出的难题——"down node that affirmatively fails is relatively easy"，真正难的是慢节点与部分失败。

**第二，让"法定成功"而非"全部成功"成为成功标准。** Phase 1 的循环只数 `result.is_ok()`，错误完全不计入 `ok_count`。三个副本里两个明确报错、一个慢速成功，法定数量是二时不会提前结束 Phase 1，而是继续等那个慢速成功——测试 `only_ok_responses_count_toward_min_futures` 专门锁住了这个行为。这保证"成功"是真的写进去了至少法定份，而不是靠一堆错误凑数。

**第三，把跨副本的一致性校验集中到一个函数。** `process_quorum_results` 把第一份成功结果当作 `canonical`，后续每个成功结果都与它比对路径、setsum、字节数；任何一项不同就返回 `ConsistencyError`。这防止"法定数量够但内容不一致"被误判为成功——三个副本里两份成功却写着不同数据，比一份成功更危险。

### 它不解决什么

**不替调用方决定法定数量与超时值。** `min_futures_to_wait_for` 与 `timeout` 都是参数。复制层从 `ReplicatedFragmentOptions` 里取：`minimum_allowed_replication_factor` 与 `slow_writer_tolerance()`。

**不做重试。** `write_quorum` 只跑传入的 future 一遍，失败的副本由调用方在下一批写入时通过错误计数与 mask 机制间接剔除，不在同一次写入里重发。

**不保证返回结果的顺序等于完成顺序。** 结果按输入 future 的索引归位——测试 `preserves_order_of_results` 验证：完成快的第二个 future 的结果仍放在 `results[1]`。调用方要靠 `indices` 向量把结果映射回具体存储副本。

### 上下游是谁

- **上游**：`ReplicatedFragmentUploader::upload_parquet` 先用 `compute_mask()` 选出本轮可写的副本，为每个副本构造一个上传 future，再调用 `write_quorum`。
- **下游**：`process_quorum_results` 把 `Vec<Option<Result<...>>>` 归一成 `QuorumOutcome`，`upload_parquet` 再转成 `UploadResult` 或 `Error::ReplicationError`/`Error::ReplicationConsistencyError`。
- **邻居**：`StorageWrapper` 持有一个 `AtomicU64` 错误计数器，写失败时 `fetch_add(1)`，供 `compute_mask_from_counts` 做统计剔除；`FragmentUploadFaultInjector` 在测试中注入延迟或不可用故障。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="chroma-wq2-state" data-kind="collection-state" data-title="write_quorum 此刻的 pending、results 与 ok_count 状态"></figure>

### write_quorum 的返回类型

```rust
pub async fn write_quorum<S, E, F: Future<Output = Result<S, E>> + Send + 'static>(
    futures: Vec<F>,
    min_futures_to_wait_for: usize,
    timeout: Duration,
) -> Vec<Option<Result<S, E>>>
```

返回类型是理解整页的钥匙：外层 `Vec` 与输入 future 等长，`Option` 表示"这个 future 是否完成"，内层 `Result` 才是业务结果。三态设计让调用方无需额外元数据就能区分三种结局：成功、失败、被取消。`None` 不是错误——注释明确说取消的 future 既不算错误也不算成功。

### FuturesUnordered 与索引包装

```rust
type IndexedFuture<S, E> = Pin<Box<dyn Future<Output = (usize, Result<S, E>)> + Send>>;
let mut pending: FuturesUnordered<IndexedFuture<S, E>> = FuturesUnordered::new();
for (idx, fut) in futures.into_iter().enumerate() {
    pending.push(Box::pin(async move { (idx, fut.await) }));
}
```

每个 future 被包成一个带上原始索引的异步块，全部推进 `FuturesUnordered`。这个容器不按插入顺序轮询，而是哪个 future 先就绪就先返回哪个——这正是"并行"的落点。索引随结果一起返回，让调用方能写回 `results[idx]`，保住输入顺序。

### results 与 ok_count

`results` 初始化为一个与 future 数量等长的 `Vec<Option<Result<S, E>>>`，全部元素是 `None`。`ok_count` 从零开始，只在 Phase 1 里累加成功的个数。注意它只统计 Phase 1：一旦进入 Phase 2，后续成功虽然写进 `results`，但不再影响 `ok_count`——因为法定数量已经满足了。

### QuorumOutcome 的三态归一

```rust
enum QuorumOutcome {
    Success((String, Setsum, usize)),
    ConsistencyError(String),
    InsufficientQuorum,
}
type QuorumWriteResult<E> = Option<Result<(String, Setsum, usize), E>>;
```

`Success` 携带路径、setsum、字节数三元组；`ConsistencyError` 携带不一致的描述；`InsufficientQuorum` 是不带信息的哨兵。`QuorumWriteResult` 是 `write_quorum` 返回向量元素的类型别名，读代码时把这两个类型对上，就看懂了从并发原语到业务结果的转换。

### ReplicatedFragmentOptions 的四个旋钮

```rust
pub struct ReplicatedFragmentOptions {
    pub minimum_allowed_replication_factor: usize,
    pub minimum_failures_to_exclude_replica: usize,
    pub decimation_interval_secs: u64,
    pub slow_writer_tolerance_secs: u64,
    pub enable_read_repair: bool,
    pub max_concurrent_read_repairs: usize,
}
```

默认值分别是 1、1000、30 秒、15 秒、true、128。法定副本数默认是 1——这意味着默认配置下"一个副本成功就算成功"，多副本一致性校验仍会做，但法定门槛极低；生产配置里会调高。`slow_writer_tolerance_secs` 通过 `slow_writer_tolerance()` 转成 `Duration` 传给 `write_quorum` 的 `timeout`。

### StorageWrapper 与错误计数器

```rust
pub struct StorageWrapper {
    pub region: String,
    pub storage: Storage,
    pub prefix: String,
    pub counter: Arc<AtomicU64>,
}
```

一个副本对应一个 `StorageWrapper`，`counter` 是跨线程共享的累计错误数。每次该副本写失败就加一；`compute_mask` 定期把这些计数减半（decimation），实现"时间衰减"——临时故障的副本能随错误数衰减逐步重新进入写集合，而不是被永久排除。

### QuorumOutcome 与 UploadResult 的对应

`QuorumOutcome::Success((path, setsum, num_bytes))` 里的三元组直接填进 `UploadResult` 的同名字段，再加上 `successful_regions`（本轮写成功的地域名向量）。`UploadResult` 定义在 `interfaces/mod.rs`，是 `FragmentUploader` trait 的统一返回类型——S3 单副本上传与复制多副本上传都返回它，上层 `append_batch_internal` 不关心背后写了几个副本，只用它的 `path`、`num_bytes`、`setsum` 去 `publish_fragment`。这个归一化是多副本对上层透明的关键。

### 法定数、法定数与 future 数的关系

三件事要分清：`futures.len()` 是本轮真正尝试的副本数（已排除的副本不构造 future），`min_futures_to_wait_for` 来自 `minimum_allowed_replication_factor`（默认 1），`timeout` 来自 `slow_writer_tolerance()`（默认 15 秒）。测试覆盖了各种组合：`min=0` 立即进 Phase 2、`min=5` 超过 future 数时等 pending 空提前返回、`min` 等于 future 数时全部完成才算。`assert_eq!(indices.len(), results.len())` 把"尝试的副本"与"返回的结果"绑定——被 mask 排除的副本根本不出现在任一向量里。

### 故障注入的两个变体

`FragmentUploadFaultInjector::fault_for_replica_upload(idx)` 让测试按副本索引注入故障：`Delay(delay)` 让该副本睡一段指定时长（模拟慢写），`Unavailable` 让它直接返回 `TonicError(Status::unavailable)`（模拟明确失败）。测试 `only_ok_responses_count_toward_min_futures` 与 `slow_future_cancelled_after_timeout` 就靠这两个变体验证"只数成功"和"超时取消"。故障注入器是 `Option<Arc<dyn ...>>`，生产路径传 `None`，不引入额外开销。

## 怎么实现的

### 第一步：空输入与结果向量初始化

`write_quorum` 先取 `num_futures = futures.len()`；为零就直接返回空向量，不启动任何计时器。否则把 `results` 初始化成等长的 `None` 向量。这个提前返回让"没有副本可写"成为一个干净的边界——测试 `empty_futures_returns_empty_vec` 用 `min=0` 验证它返回空而不是报错或挂住。

### 第二步：把全部 future 推进 FuturesUnordered

每个 future 用 `enumerate` 拿索引，包装成返回 `(idx, result)` 的异步块，`Box::pin` 后推进 `FuturesUnordered`。从这一刻起所有副本的上传都在并发执行——不是顺序等待。索引包装是后续保序的唯一依据，容器本身不保证顺序。

### 第三步：Phase 1 等法定数量的成功

```rust
while ok_count < min_futures_to_wait_for {
    if let Some((idx, result)) = pending.next().await {
        if result.is_ok() { ok_count += 1; }
        results[idx] = Some(result);
    } else {
        break;
    }
}
```

循环条件只看 `ok_count`。每次 `pending.next()` 返回任一已完成的 future——成功则加一，失败则只写结果不加计数。若 `pending` 先空了（所有 future 都完成但成功数不够），`next()` 返回 `None`，循环 break。这个 break 很关键：法定数量永远达不到时不能挂死，而是带着现有结果进入 Phase 2（此时 pending 已空，直接结束）。测试 `min_greater_than_futures_len_returns_all_available` 用 `min=5`、两个 future 验证了这点。

### 第四步：只把 Ok 计入法定数量

测试 `only_ok_responses_count_toward_min_futures` 把这条规则讲得最透：三个 future 里两个快速报错、一个慢速成功，法定数量设为二。若错误也计入，两个错误一完成就满足 min，慢速成功会在超时后被取消；实际实现只数成功，于是 Phase 1 一直等到慢速成功返回。这个设计把"法定数量"锚定在真实写入成功上，避免错误凑数造成假成功。

### 第五步：Phase 2 启动超时计时器

若 `pending` 非空，用 `tokio::time::sleep(timeout)` 造一个 deadline 并 `tokio::pin!`。`min=0` 时 Phase 1 循环根本不进，直接进入 Phase 2——测试 `min_zero_starts_timeout_immediately` 验证了计时器立即开始，两个 future 只要在超时内完成就都有结果。

### 第六步：biased select 的收集与取消

Phase 2 用 `tokio::select!` 加 `biased;` 关键字，优先处理 `pending.next()` 的完成事件，其次才是 deadline 到期。每个完成的结果写回 `results[idx]`；`pending.next()` 返回 `None`（全部完成）就 break；deadline 先到也 break。循环退出后 `pending` 被 drop，剩余未完成的 future 随之被取消——注释明确写着"Dropping pending cancels any remaining futures"。函数最后返回 `results`，那些从未被写入的位置仍是 `None`。

### 第七步：biased 的语义与冲突处理

为什么 `biased;` 把完成事件排在超时前面？在 deadline 与某个 future 同时就绪的边界上，优先取结果能让"刚好在超时点返回"的副本被记录，而不是被判为取消。这是吞吐与确定性的细微取舍：超时不是硬中断，而是"没有更多结果时结束"的上界。测试 `slow_future_cancelled_after_timeout` 用一个睡 60 秒的 future 与 5 秒超时，确认它得到 `None`，而快速 future 得到 `Some(Ok)`。

### 第八步：compute_mask 筛掉问题副本

调用方一侧，`ReplicatedFragmentUploader::upload_parquet` 先调 `compute_mask()`。它锁住 `bookkeeping`，若距上次 decimation 已超过 `decimation_interval()`（默认 30 秒），就把每个副本的错误计数减半，再取所有计数交给 `compute_mask_from_counts`。减半让临时故障副本能逐步回归；门槛 `minimum_failures_to_exclude_replica` 默认 1000，避免只有零星失败的副本被误剔除。

### 第九步：均值加两倍标准差的剔除规则

`compute_mask_from_counts` 先算计数的均值与标准差，阈值是 `mean + 2.0 * stddev`。副本被排除要同时满足两个条件：计数超过阈值，且阈值本身不小于 `minimum_failures_to_exclude`。第二个条件是防误伤——当所有副本错误数都很低时阈值也很低，若没有这个下限，一个只有几次失败的副本也会被统计规则踢出去。返回的布尔掩码中 `true` 表示这一轮要尝试该副本。

### 第十步：为每个副本构造上传 future

`upload_parquet` 遍历 `mask` 与 `storages`，只给 `should_try == true` 的副本构造 future，同时把索引压进 `indices`。future 里先检查 `fault_injector`：测试可注入 `Delay`（睡一段指定时长）或 `Unavailable`（直接返回 `TonicError(unavailable)`）；随后调用真正的 `upload_parquet`。最后把 `futures` 与法定数量、慢写容忍时长一起交给 `write_quorum`，并断言 `indices.len() == results.len()`。

<figure class="wiki-viz" data-viz="chroma-wq2-matrix" data-kind="matrix-grid" data-title="write_quorum 结果三态与法定数量、一致性校验的判定矩阵"></figure>

### 第十一步：结果三态的分类处理

拿到 `results` 后，调用方用 `zip(indices, results)` 逐个分类：`Some(Ok(_))` 把该副本的 `region` 压进 `successful_regions`；`Some(Err(err))` 对该副本的 `counter` 做 `fetch_add(1)` 并把错误收进 `errors` 供日志；`None` 既不计数也不报错——注释称它为慢写被取消，"don't count as error but also not successful"。这三态映射把并发原语的抽象结果翻译成了运维可见的副本健康信息。

### 第十二步：process_quorum_results 的一致性校验

`process_quorum_results` 遍历结果，把第一份成功结果设为 `canonical`；之后每个成功结果都与它比对三个字段：路径 `r.0`、setsum `r.1`、字节数 `r.2`。任一项不同立即返回 `ConsistencyError`，并把差异写进消息（setsum 用 `hexdigest()` 显示）。错误与取消都跳过。这个比较是逐字母的严格相等——同一个片段写到不同地域，路径、内容摘要与长度必须完全一致，否则就是数据不一致。

### 第十三步：法定数量的最终裁决

`success_count >= minimum_replication_factor` 且 `canonical` 存在时返回 `Success((path, setsum, num_bytes))`；否则返回 `InsufficientQuorum`。注意 consistency 检查发生在 success count 检查之前：只要出现不一致，即便成功数够多也先报一致性错误。调用方收到 `Success` 就组装 `UploadResult`（带上 `successful_regions`）；收到 `ConsistencyError` 报 `Error::ReplicationConsistencyError`；收到 `InsufficientQuorum` 就把收集到的错误逐个以 ERROR 级别记日志，再报 `Error::ReplicationError`。

### 第十四步：一条完整写入的状态推进

把十四步串起来：三副本，法定数二，慢写容忍 15 秒。mask 判定三个副本都可用，构造三个 future 并行上传。A 在 20ms 返回 `Ok`，`ok_count=1`；C 在 30ms 返回 `Err(503)`，错误计数加一但不计入法定数；B 卡住。Phase 1 继续等 B；15 秒后 deadline 到，B 被取消落为 `None`。`process_quorum_results` 看到一份成功（A），`success_count=1 < 2`，报 `InsufficientQuorum`。这次写入失败——少数副本故障确实没让写入成功，但绝不会静默地只写一份就返回。若 B 也在 15 秒内成功，两份成功且内容一致，写入成功返回。

<figure class="wiki-viz" data-viz="chroma-wq2-steps" data-kind="step-machine" data-title="write_quorum 从并行发起到法定裁决的逐步状态变化"></figure>

## 一次操作里数据怎么变

三副本 A/B/C，法定数量二，慢写容忍 15 秒，本轮 A、B、C 都在 mask 里。

| 步 | 事件 | ok_count | results（A/B/C） | 后续动作 |
|---|---|---|---|---|
| 0 | 初始化 | 0 | `[None, None, None]` | 三个 future 进 FuturesUnordered |
| 1 | A 成功（20ms） | 1 | `[Some(Ok), None, None]` | 继续 Phase 1 |
| 2 | C 失败（30ms） | 1 | `[Some(Ok), None, Some(Err)]` | 错误不计入，C 计数 +1 |
| 3 | B 成功（40ms） | 2 | `[Some(Ok), Some(Ok), Some(Err)]` | 达法定数，进 Phase 2 |
| 4 | Phase 2 收尾 | 2 | 不变 | pending 已空，直接结束 |
| 5 | 一致性校验 | — | A 与 B 的 path/setsum/bytes 相同 | canonical 成立 |
| 6 | 归一 | — | success_count=2 ≥ 2 | `Success` → `UploadResult` |

把第 3 步换成"B 卡住 60 秒"：Phase 1 一直等不到第二个成功，但 `pending` 里 B 还没完成，`next()` 阻塞。15 秒 deadline 只在 Phase 2 启动——这意味着若法定数量始终达不到，Phase 1 会一直等下去，直到 pending 空（B 最终完成或被上层取消）。这里必须看清一个边界：`timeout` 只在"已经达到法定数量"之后才生效，它不是整个调用的总超时。这是设计与直觉最容易冲突的一点。

另一种失败是内容不一致：假设 A 与 B 都成功，但 B 的 setsum 与 A 不同。`process_quorum_results` 在看到 B 时立即返回 `ConsistencyError("setsum mismatch: ...")`，即便 success_count 已经够二。调用方报 `Error::ReplicationConsistencyError` 而不是成功——这个顺序保证了"两个成功但数据不同"不会被当成"法定成功"。

最后看时间序列外的副作用。C 的失败让它的 `counter` 加一；下次 `compute_mask` 时若已过 30 秒 decimation 间隔，这个计数会先减半。若 C 持续失败，计数会越过 `mean + 2*stddev` 且高于下限 1000，被本轮掩码排除——于是后续写入只发给 A、B，法定数量二仍能达成。这就是"少数副本故障不丢数据"的完整闭环：单次写入靠法定数容错，长期靠错误计数与 decimation 把坏副本移出写集合，恢复后再逐步放回。

这个闭环有一个时间尺度上的分工要讲清。单次写入的容错发生在毫秒到秒级——Phase 1 等法定成功、Phase 2 给慢写 15 秒窗口，快的副本早就返回了，调用方不用等最慢的那个。副本的剔除与恢复发生在分钟级——错误计数累积到 1000 以上、越过两倍标准差才被排除，decimation 每 30 秒减半让恢复的副本逐步回归。两个尺度解耦：短时抖动靠 quorum 吸收，不触发剔除；长期故障才靠统计掩码处理，不拖慢每次写入。若把两者混在一起（例如每次失败就立刻拉黑），一次网络抖动就会永久缩小写集合，法定数可能再也无法达成。

还要看清 `None` 与 `Err` 在副作用上的差别。被超时取消的 B 落为 `None`，调用方"什么都不做"——不增加错误计数、不进成功列表。明确报错的 C 落为 `Some(Err)`，才让 `counter` 加一。这个区分很重要：慢写往往只是暂时拥塞，不是副本坏了；若把超时当失败累加计数，拥塞中的副本会被误判为故障节点而遭剔除。源码注释刻意强调"don't count as error but also not successful"，正是为了让统计掩码只反映真实错误，不被慢写污染。

## 关键取舍

### 只数成功 vs 数所有完成

Phase 1 只把 `Ok` 计入 `ok_count`。好处是法定数量锚定真实写入成功，代价是一个明确报错的副本不会影响等待时长——两个错误加一个慢速成功，法定数二时仍要等那个慢的。源码用专门的测试锁住这个行为，说明它是有意设计而非遗漏。

### 两段等待 vs 单一总超时

第一段无限等法定成功，第二段限时收尾。好处是"达不成法定"时给足机会、"已达成"时不被慢副本拖住；代价是 `timeout` 不是总超时，若法定永远达不到且某 future 永不完成，调用会一直挂住。使用方需要保证 future 本身有取消机制。

### biased select vs 公平轮询

Phase 2 用 `biased;` 让完成事件优先于 deadline。好处是超时边界上的结果能被保住，代价是若完成事件持续就绪（大量副本同时返回），deadline 会被推迟——但 pending 是有限的，这个推迟有上界。

### 严格一致性校验 vs 接受多数结果

`process_quorum_results` 遇到任何不一致就整体报错。好处是绝不让"两份不同的数据"被当成成功，代价是一份写错的副本就能让整次写入失败，即便其他副本完全一致。对日志片段这种要求逐字节一致的数据，这个取舍是合理的。

### 统计剔除 vs 固定黑名单

`compute_mask_from_counts` 用均值加两倍标准差并配合 decimation。好处是坏副本能自动移出、恢复后自动回归，代价是统计规则在副本数很少时不够稳健——这也是 `minimum_failures_to_exclude` 下限存在的原因。

## 边界与常见误解

**误解一：以为 `timeout` 是整个 `write_quorum` 的总超时。** 不是。它只在 Phase 1 已经凑够法定成功之后才启动，用于收集剩余结果。法定数达不到时 Phase 1 会一直等。

**误解二：以为错误也计入法定数量。** 不计入。只有 `result.is_ok()` 才加 `ok_count`；错误只写进 `results` 并让调用方累加副本错误计数。

**误解三：以为 `None` 表示失败。** `None` 表示 future 被超时取消，既不算成功也不算失败。调用方对它的处理是"什么都不做"，既不进 `successful_regions` 也不加错误计数。

**误解四：以为结果按完成顺序返回。** 按输入顺序。`FuturesUnordered` 乱序完成，但每个结果带着原始 `idx`，写回 `results[idx]`，调用方再用 `indices` 映射回副本。

**误解五：以为成功数够就一定成功。** 还要过一致性校验。`process_quorum_results` 先比对 path、setsum、字节数，任何不一致都优先报 `ConsistencyError`，即便成功数已达标。

**误解六：以为 `min_futures_to_wait_for` 大于 future 数会挂住。** 不会。`pending.next()` 返回 `None` 时 Phase 1 提前 break，最终返回所有已完成的结果。测试 `min_greater_than_futures_len_returns_all_available` 锁住了这点。

**误解七：以为 `min=0` 表示不等待。** `min=0` 跳过 Phase 1，立即进入带 timeout 的 Phase 2；在超时内完成的 future 仍会被收集。

**误解八：以为错误计数只增不减。** `compute_mask` 每隔 `decimation_interval`（默认 30 秒）把所有计数减半，让临时故障副本能重新进入写集合。

**误解九：以为法定副本数默认是三。** `minimum_allowed_replication_factor` 默认是 1；`minimum_failures_to_exclude_replica` 默认 1000、`slow_writer_tolerance_secs` 默认 15、`decimation_interval_secs` 默认 30。多副本部署必须显式调高法定数。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/wal3/src/quorum_writer.rs` | `write_quorum` | 两阶段等待、超时取消与保序返回 |
| `rust/wal3/src/quorum_writer.rs` | `FuturesUnordered` / `ok_count` / `deadline` | 并行推进、法定计数与 Phase 2 计时 |
| `rust/wal3/src/interfaces/repl/fragment_manager.rs` | `ReplicatedFragmentUploader::upload_parquet` | 为各副本构造上传 future 并调用法定写入 |
| `rust/wal3/src/interfaces/repl/fragment_manager.rs` | `compute_mask` / `compute_mask_from_counts` | 错误计数的统计剔除与周期减半 |
| `rust/wal3/src/interfaces/repl/fragment_manager.rs` | `process_quorum_results` / `QuorumOutcome` | 一致性校验与法定裁决 |
| `rust/wal3/src/interfaces/repl/fragment_manager.rs` | `StorageWrapper` | 副本封装与共享错误计数 |
| `rust/wal3/src/interfaces/repl/fragment_manager.rs` | `minimum_allowed_replication_factor` / `slow_writer_tolerance` | 法定数与慢写容忍参数 |
| `rust/wal3/src/lib.rs` | `UploadResult` / `Error` | 成功结果与 ReplicationError 等错误类型 |

## 参考

- [Chroma 官方源码仓库](https://github.com/chroma-core/chroma)：`rust/wal3/src/quorum_writer.rs` 与 `rust/wal3/src/interfaces/repl/fragment_manager.rs` 中本页符号出处。
- [Rust FuturesUnordered 文档](https://docs.rs/futures/latest/futures/stream/struct.FuturesUnordered.html)：并行推进多个 future 并按完成顺序返回所用容器。
- [Tokio tokio::select! 文档](https://docs.rs/tokio/latest/tokio/macro.select.html)：`biased;` 优先级与 deadline 分支的并发选择机制。
- [分布式系统中的 Quorum 机制](https://en.wikipedia.org/wiki/Quorum)：法定数量读写在分布式复制中的背景。

## 与主核 / AI 的关系

主核事务提交走同步复制：等所有备机确认才返回，任何备机故障都会拖住提交。Chroma 的 `write_quorum` 用的是更宽松的法定数——等齐多数即可，少数副本故障不阻塞。对照这一页，五条工程启示：

1. **把部分失败当一等公民设计。** `write_quorum` 的三态结果（成功/失败/取消）让调用方能分别决策，而不是把所有非成功都塞进一个错误码。给 agent 设计并行写入时，先把"结果的三态"定义清楚，再写编排逻辑。

2. **法定数量锚定真实成功。** 只有 `Ok` 才计数，错误不能凑数。agent 做多分支确认时，把"什么算成功"写成显式谓词，比默认"完成就算"更安全。

3. **超时是分段的，不是一刀切。** Phase 1 等法定、Phase 2 限时收尾，两段语义不同。agent 编排"等多数 + 尽力收尾"的任务时，把两段等待分开表达，比一个总超时更贴合意图。

4. **成功之前先校验一致性。** `process_quorum_results` 先看内容是否一致再看数量是否够。agent 合并多路结果时，先比对结果本身的兼容性，再统计数量，能避免"数量够但数据矛盾"被误判成功。

5. **让坏节点能自动回归。** decimation 把错误计数减半，统计掩码把持续故障副本暂时移出、恢复后再放回。给 agent 设计健康剔除机制时，加入时间衰减比永久黑名单更稳健，但要配一个下限防止误伤冷启动节点。
