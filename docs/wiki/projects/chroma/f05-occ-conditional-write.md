---
project: chroma
feature: occ-conditional-write
title: 条件写 OCC：从 OccReadToken 到 PushLogsCondition
page_type: feature
schema_version: 2
refs:
  - path: rust/api-types/src/get.rs
    symbols: [OccReadToken, OccReadMode, StaleReadError, try_new, log_upper_bound_offset]
  - path: rust/types/src/conditional_transaction.rs
    symbols: [ConditionalTransactionState, ConditionalCommitRequest, ConditionalCommitAction, prepare_commit, record_get_response, validate_write_precondition]
  - path: rust/frontend/src/impls/service_based_frontend.rs
    symbols: [conditional_commit_append, conditional_commit_observed_offset, PushLogsCondition]
  - path: idl/chromadb/proto/logservice.proto
    symbols: [PushLogsCondition, observed_log_offset, read_ids]
  - path: rust/log-service/src/lib.rs
    symbols: [ConditionalWriteRequest, create_conditional_write_request, validate_committed_log_for_conditional_write, conditional_admission_predicate, CONDITIONAL_WRITE_CONFLICT_MESSAGE]
  - path: rust/api-types/src/error.rs
    symbols: [CONDITIONAL_WRITE_CONFLICT_MESSAGE]
---

# 条件写 OCC：从 OccReadToken 到 PushLogsCondition

## 先讲个场景

两个客户端几乎同时对一个集合提交同一组"读后写"：它们各自先 `get` 一个 id `doc-1`，发现它不在快照里，于是都准备 `add` 一条 id 为 `doc-1` 的记录。如果没有并发控制，两次 `add` 都会变成日志里的 `OperationRecord`，`doc-1` 出现两条关于"它是否存在"的互相矛盾的操作，最终状态由谁后追加决定——而两个客户端都相信自己读到了一个干净的空位。这类"我读到的和我写到的不是同一个版本"的静默覆盖，是读后写模式最典型的失效方式；在向量库里它尤其危险，因为一次写入往往同时带 metadata 与 embedding，覆盖的不只是一个字段，而是一整条记录的语义。

更麻烦的是，这两个客户端之间没有共享锁、没有共享事务上下文，甚至可能跑在不同机器上：一个通过 HTTP 打 frontend，另一个走 Python 绑定直连 Rust。它们之间唯一的共同语言就是日志的位点与 id。要让"读后写"在这种分布式环境下仍然安全，就必须把读的那一刻做成可重验的断言，而不是靠调用方自觉排队。

Chroma 的解法不是加锁，而是把读到的那一刻编码进一个令牌：捕获快照的那次读会返回一个 `OccReadToken`，它内部只有一个非零的 `log_upper_bound_offset`。后续读必须复用同一个令牌；提交时，前端把这个令牌翻译成 `PushLogsCondition`，里面装着预期位点 `observed_log_offset` 和读过的 id 集合 `read_ids`。日志服务在真正追加之前做两件校验：重扫已提交日志尾部，看有没有别的事务在这段区间里动过这些 id；再检查在途 append 的元数据，看有没有并发写入碰到同一个集合。任一命中，整批写入返回 `Aborted`，消息是 `conditional write conflict`——不是覆盖，也不是部分成功。

于是有三个问题必须讲清楚。第一，那个位点是怎么来的、为什么零不合法。第二，读过的 id 是怎么被累积成 `read_ids` 的，为什么 `Add` 要求"已知不存在"、`Update` 与 `Delete` 要求"已知存在"。第三，位点相同就够了吗——如果另一个事务刚好位点相同但写了同一个 id，凭什么拦住它。这一页就沿着 `OccReadToken` → `ConditionalTransactionState` → `PushLogsCondition` → `ConditionalWriteRequest` 这条链，把这三层翻译与两道校验一次讲透。

## 一句话职责

条件写把"我在位点 T 读到的那份快照上做的这批写"压缩成一个可重验的断言：`observed_log_offset`（预期位点）加 `read_ids`（读集），日志服务在追加前重扫已提交日志与在途 append，冲突就整批 `Aborted(CONDITIONAL_WRITE_CONFLICT_MESSAGE)`。它用一次乐观校验换掉两阶段锁，代价是冲突时调用方必须重新读、重新铸造令牌。

## 机制是什么

### OCC 的三段：捕获快照、缓存写意图、条件提交

整个机制可以分成三段。第一段是**捕获**：一次带 `OccReadMode::Capture` 的 `get` 执行在当前侦察到的日志上界，把那个上界作为 `OccReadToken` 悄悄塞进 `GetResponse` 的内部字段。第二段是**缓冲**：`ConditionalTransactionState` 记住这个令牌，把每次读返回的 id 记入 `read_ids`，把"见过/没见过"记入 `known_present` 与 `known_absent`，把后续 `add`/`update`/`upsert`/`delete` 按调用顺序暂存进 `buffered_writes`，一个都不立即下发。第三段是**提交**：`prepare_commit` 把状态压成 `ConditionalCommitRequest`，前端把它翻译成 `PushLogsCondition` 随 `PushLogsRequest` 发到日志服务，服务重验后要么整批追加、要么整批拒绝。

这三段的分工很关键：本地状态只做"事务内部自洽"的判断（读了什么、能不能写这个 id），跨客户端的并发判断全部推迟到日志服务。本地不持有任何锁，也不知道别的客户端存在。

### 位点是指针，不是时间戳

`OccReadToken` 唯一的数据是 `log_upper_bound_offset: u64`，它指向日志的一个上界偏移，而不是墙上时钟。`try_new` 明确拒绝零——源码注释写明零被保留给"没有钉在调用方可见 OCC 快照上"的读。这解释了为什么事务里的读一定要么带捕获模式、要么带一个已铸造的令牌，而不能悄悄退化成普通读：普通读没有位点，条件写就失去断言的锚点。

同一个位点可以在两次不同的读里出现，这正是"快照"的含义：只要日志上界没变，两次读看到的是同一个逻辑视图。位点变了呢？日志服务会用 `validate_conditional_log_bounds` 一类校验拒绝越界的位点；前端也会在 `StaleReadError` 里区分 `VersionTooOld`（集合已压缩过这个位置）与 `VersionPurged`（日志已被清理），告诉调用方这个快照已经无法重建。

### 冲突来自两个方向

位点相同并不能保证安全。设想两个事务都在位点 42 读到空位，随后各自提交一个 `add doc-1`：它们的 `observed_log_offset` 都是 42，`read_ids` 都是空（点读没返回东西，但请求的 id 仍被记入读集）。如果服务只看位点，第二个就会顺利追加。所以 Chroma 同时检查两条线：

**已提交日志线**——`validate_committed_log_for_conditional_write` 从 `validation_start` 扫到当前已提交尾部，把每条记录的 `id` 与 `conflict_ids` 比对，命中就返回 `Aborted`。这里的 `conflict_ids` 是 `read_ids` 与本次 `write_ids` 的并集，因此"别人写了我读过的 id"和"别人写了我要写的 id"都会被拦。

**在途 append 线**——`conditional_admission_predicate` 交给 wal3 一个谓词，它检查所有更早入队但尚未发布的 append 元数据，只要其中含有 `conflict_ids` 里的字节就返回 false，让追加以 `AdmissionRejected` 失败。这条线专门对付"还没提交、但已经排队"的写，是位点扫描看不到的。

两道校验分别覆盖"过去"与"正在发生"，这就是两个客户端不会静默互相覆盖的根本原因。

### 它不解决什么

它不是锁：不会阻塞另一个事务，冲突的一方直接失败。它不做重试决策：`Aborted` 之后要不要重读、重新提交，由调用方决定。它不保证令牌不过期：`VersionTooOld`/`VersionPurged` 明确告诉调用方快照已经无法物化。它也不检查业务语义——`Update` 的新值是什么、向量维度对不对，这些在缓冲写之前就由正常的写准备路径处理，事务层只守"读集与前置条件"这一条。

### 上下游是谁

**上游**是 `GetResponse` 与 `ConditionalCommitPayload`：`GetResponse` 用 `with_occ_read_token`/`occ_read_token` 承载令牌，且 `occ_read_token` 不参与序列化；`ConditionalCommitPayload` 携带 `read_token` 与 `read_ids`。**下游**是 `PushLogsCondition` 与 wal3 的 `AppendOptions`，后者挂上准入谓词与必需的 fragment 起点。**邻居**是 quota 与 metering：条件提交里每个缓冲写仍要过 `enforce_conditional_write_quota`，写日志的字节数仍要按 `WriteAction` 计量，OCC 不改变准入与计费的时序。

<figure class="wiki-viz" data-viz="chroma-occ-relate" data-kind="graph-relate" data-title="条件写里的指向关系：谁持有位点、谁翻译位点、谁用位点比对冲突"></figure>

## 数据结构长什么样

### OccReadToken：一个非零 u64 的新类型

`rust/api-types/src/get.rs` 里的定义几乎是最小的：

```rust
pub struct OccReadToken {
    log_upper_bound_offset: u64,
}
```

字段私有，只能通过 `try_new(log_upper_bound_offset: u64) -> Result<Self, StaleReadError>` 构造，零会返回 `StaleReadError::InvalidReadToken`。读取用 `log_upper_bound_offset(self) -> u64`。派生了 `Clone/Copy/Debug/Eq/Hash/PartialEq`，所以它可以被按值复制进多个请求，也能作为集合键。但它不实现 `Serialize`——`GetResponse` 的 `occ_read_token` 字段被特意排除在序列化之外，令牌只在进程内部的事务管线里流动，不暴露给 HTTP 客户端的 JSON。

### OccReadMode：读如何参与 OCC

`OccReadMode` 是三态枚举：`None`（默认，普通读不产出也不消费令牌）、`Capture`（按当前侦察到的日志上界执行并返回令牌）、`AtToken(OccReadToken)`（钉在已有令牌指向的快照上）。`GetRequest` 通过 `with_occ_read_token`/`with_occ_read_token_generation` 设置模式，前者给 `AtToken`，后者给 `Capture`。事务状态在 `prepare_get_request` 里决定用哪一个：还没有令牌时用 generation，已有令牌时必须复用旧的。

### ConditionalTransactionState：七个字段的分工

`rust/types/src/conditional_transaction.rs` 里的结构体是这个机制的中枢，七个字段各管一件事：

| 字段 | 类型 | 作用 |
|---|---|---|
| `read_ids` | `BTreeSet<String>` | 读过的 id，提交时变成 `read_ids` 交给日志服务 |
| `read_token` | `Option<OccReadToken>` | 第一个被观察到的令牌，后续读必须复用 |
| `known_present` | `BTreeSet<String>` | 快照中确认存在的 id |
| `known_absent` | `BTreeSet<String>` | 快照中确认不存在的 id，只有无过滤点读能证明 |
| `buffered_writes` | `Vec<ConditionalBufferedWrite>` | 按调用顺序暂存的写，保留各自的 id 顺序 |
| `buffered_write_ids` | `BTreeSet<String>` | 上面那批写涉及的 id 的成员索引，用于快速拦截 |
| `closed` | `bool` | 事务是否已关闭，关闭后读写都拒绝 |

`known_present`/`known_absent` 与 `buffered_write_ids` 都不是"再存一份数据"，而是为了 O(1) 判断而维护的集合镜像。源码注释明确说 `buffered_write_ids` 不替代 `buffered_writes` 里按顺序保存的载荷——前者只回答"这个 id 有没有被缓冲写过"，后者才是真正发往日志的内容。

### 从请求到 proto 的两层翻译

同一个"预期位点"在链上换三次名字：

1. `OccReadToken.log_upper_bound_offset()`：`u64`，在 api-types 层，只存在于进程内存。
2. `ConditionalCommitRequest.observed_log_offset`：`Option<i64>`，在 types 层，由 `prepare_commit` 用 `observed_log_offset(read_token)` 做 `i64::try_from` 转换，超范围报 `ReadTokenOutOfRange`。
3. `PushLogsCondition.observed_log_offset`：`int64`，在 proto 层，随 gRPC 跨进程传输，日志服务入口再校验非负并转回 `u64`。

`read_ids` 也换了容器：事务层是 `BTreeSet<String>`（有序、去重），`ConditionalCommitRequest` 里是 `Vec<String>`，proto 里是 `repeated string`，到日志服务变成 `HashSet<Arc<str>>`，最后在准入谓词里变成 `HashSet<Vec<u8>>` 做字节比对。每一次换容器都有明确目的：BTreeSet 便于增量维护，Vec 便于序列化，HashSet 便于冲突查询，字节集便于和 wal3 的元数据对齐。

### ConditionalCommitAction：提交的两个出口

`prepare_commit` 只返回两种动作：`NoOp(ConditionalCommitResult)` 用于缓冲写为空的情况，直接给一个 `first_inserted_record_offset: None`、`record_count: 0` 的结果并把状态关闭；`Append(ConditionalCommitRequest)` 才是真正要走日志的路径。这个分叉意味着"一个只读的事务"不会制造一条空日志，也不会消耗位点——它只是干净地关掉。

<figure class="wiki-viz" data-viz="chroma-occ-layers" data-kind="layer-graph" data-title="同一个观测位点在五层的副本：u64 令牌、Option&lt;i64&gt; 请求、proto int64、服务 u64、fragment 起点"></figure>

## 怎么实现的

### 第一步：捕获模式把位点塞进内部响应字段

`GetResponse` 有两个方法：`with_occ_read_token_generation()` 把 `occ_read_mode` 设为 `Capture`，`with_occ_read_token(token)` 设为 `AtToken(token)`。`occ_read_token()` 从内部字段读回令牌，而 `set_occ_read_token` 写入它。关键纪律是这个字段带 `#[serde(skip)]` 语义——测试 `test_get_response_occ_read_token_is_not_serialized` 专门守着这一点：序列化后的 JSON 里不该出现 `occ_read_token`。令牌是事务管线的内部凭据，一旦能被客户端伪造，`observed_log_offset` 的断言就失去意义。

### 第二步：record_get_response 把读结果变成读集

`ConditionalTransactionState::record_get_response` 先校验请求合法（`validate_get_request`），再按 `occ_read_mode` 取令牌：`Capture` 时响应必须带回令牌，否则报 `MissingReadToken`；`AtToken` 时直接用请求里的令牌；`None` 直接报错。接着它做三件事：

1. 校验令牌一致——如果状态里已有令牌且与这次的不同，返回 `ReadTokenMismatch`，附带期望与实际的上界偏移。
2. 检查读-after-写——若响应里的任何 id 已在 `buffered_write_ids` 中，报 `ReadAfterBufferedWrite`。事务不允许"写了再读"，因为缓冲写还没提交，读到的不可能是它的结果。
3. 更新读集——请求的 id 全部进 `read_ids`；响应返回的 id 进 `known_present` 并从 `known_absent` 移除；若是**无过滤**的点读（`r#where` 为 `None`），请求了但没返回的 id 被记入 `known_absent`。过滤读不能证明缺失——一个 id 没被过滤查询返回，可能只是不满足条件，而不是不存在。这个区分直接决定了下一步能写什么。

### 第三步：写前置条件把"读后写"变成可验证的断言

`validate_write_precondition` 按操作类型要求不同的前置知识：`Add` 要求 id 在 `known_absent` 里（先读证明不存在），`Update` 与 `Delete` 要求 id 在 `known_present` 里（先读证明存在），`Upsert` 无条件放行，`BackfillFn` 直接报 `UnsupportedWriteOperation`。`buffer_write` 还会在写之前查 `DuplicateWriteIdInRequest`（同一批请求里重复 id）与 `DuplicateBufferedWrite`（事务里已缓冲过这个 id），并把 id 加进 `buffered_write_ids`。

这一层完全在本地：它只保证"事务自己没有自相矛盾"，不保证别的客户端没动过这个 id。后者是日志服务的职责。

### 第四步：prepare_commit 把七个字段压成一个请求

`prepare_commit` 先检查 `closed`，再处理空缓冲，然后用 `self.read_token.map(observed_log_offset).transpose()?` 把令牌转成 `Option<i64>`，最后构造 `ConditionalCommitRequest { buffered_writes, observed_log_offset, read_ids }`。注意它只带 `read_ids`，不带 `known_present`/`known_absent`——后两者只是本地写前置条件的依据，提交时不需要传到服务。这个收敛把"事务内部状态"与"跨进程校验所需的断言"清楚分开。

`finish_commit` 则在追加成功后把 `first_inserted_record_offset` 与 `record_count` 打包成 `ConditionalCommitResult`，并把状态关闭。关闭是不可逆的：`close()` 之后任何读或写都会拿到 `Closed`。

### 第五步：HTTP 层把 read_token 解成 i64 并挡住半截请求

`frontend/src/server.rs` 的 `conditional_commit` handler 从 `ConditionalCommitPayload` 取 `read_token`，用 `OccReadToken::try_new` 铸造后转成 `i64`；超范围报 `ValidationError::InvalidArgument`，消息里带真实的上界偏移。紧接着有一条容易漏掉的守卫：如果 `read_token` 为空但 `read_ids` 非空，直接返回 `invalid_argument`（"conditional commit with read_ids requires read_token"）。没有位点的读集是一串没有锚点的 id，服务无法重验，必须在入口挡下。

随后每个 operation 先转成 `ConditionalBufferedWrite`，再逐个过 `enforce_conditional_write_quota`。也就是说，OCC 并不绕过配额：超限的条件写在进入 `buffered_writes` 之前就被拒。若缓冲为空，handler 直接返回一个全空的 `ConditionalCommitResult`，不调用前端的 `conditional_commit`。

### 第六步：前端在缺失位点时回退到 scout

`ServiceBasedFrontend::conditional_commit_observed_offset` 有一个兜底：若请求带了 `observed_log_offset` 就直接用；否则调用 `log_client.scout_logs(tenant_id, database_name, collection_id, 0)` 拿侦察到的上界，再 `i64::try_from` 转换，超范围报 `InvalidArgument`。这意味着即使上游只给了 `read_ids` 而没给位点（前提是读集也为空），前端仍能自己补一个位点。scout 的第四个参数是 0，表示不设起始位点，侦察当前尾部。

### 第七步：构造 PushLogsCondition 并进入重试闭包

`conditional_commit_append` 先校验 scope（`validate_conditional_commit_scope`），取缓存集合拿到 `size_bytes_post_compaction`，逐写做提交前校验，再把每个缓冲写转成 `OperationRecord` 并累计 `write_metering`。接着组装：

```rust
let condition = PushLogsCondition {
    observed_log_offset,
    read_ids: request.read_ids,
};
```

真正下发用 `push_logs_with_result`，并把它包在一个重试闭包 `commit_to_retry` 里：每次重试都克隆前端、tenant、database、records、cmek 和 condition。这里克隆 condition 是有意的——重试不应改变断言，位点必须保持不变，否则就等于偷偷换了一个快照。

### 第八步：create_conditional_write_request 造出冲突集合

日志服务收到 `PushLogsCondition` 后，`create_conditional_write_request` 做三件事：`observed_log_offset < 0` 报 `invalid_argument`；用 `normalize_conditional_ids` 把 `read_ids` 与本批每条记录的 `id` 规范化成 `HashSet<Arc<str>>`，空 id 分别报不同消息；然后 `conflict_ids = read_ids ∪ write_ids`。结果是一个私有的 `ConditionalWriteRequest`，四个字段：`observed_log_offset: u64`、`read_ids`、`write_ids`、`conflict_ids`。这个结构不出现在 proto 里，只在日志服务进程内流转。

### 第九步：validate_committed_log_for_conditional_write 扫已提交尾部

这是"过去"那道校验。它先拿 `manifest_and_witness`；若日志为空，用 `LogPosition::from_offset(1)` 作为空日志位置，走一遍边界校验就返回。边界校验 `validate_conditional_log_bounds` 拒绝三种情况：`validation_start < observed_log_offset`（校验起点倒退）、`observed_log_offset > current_committed_tail`（位点超过当前尾部）、`validation_start < readable_lower_bound`（起点已被清理；若恰好等于观测位点则报 "observed_log_offset is before the readable log lower bound"）。

若 `validation_start == current_committed_tail`，说明没有新记录，直接返回当前尾部。否则用 `scan_from_manifest` 圈出 `[validation_start, current_committed_tail)` 的 fragment，`Limits` 里 `max_records` 设为两者之差，逐条解码 `OperationRecord`，遇到 `conflict_ids` 中的 id 就记指标并返回 `Status::aborted(CONDITIONAL_WRITE_CONFLICT_MESSAGE)`；最后若实读条数不等于预期条数，返回 `failed_precondition`，不允许"漏读几条就当没冲突"。

### 第十步：admission_predicate 拦在途 append

这是"正在发生"那道校验。`conditional_admission_predicate` 把 `conflict_ids` 转成字节集，返回一个闭包：遍历 wal3 给的所有更早入队 append 的元数据，只要某个元数据字节在集合里就返回 false。它挂在 `AppendOptions` 上，与 `with_required_fragment_start(validated_tail)` 一起交给 `append_many_with_options`。前者管"有没有并发写碰到同一批 id"，后者管"这个 append 必须从校验过的尾部开始"，避免校验与追加之间被别人插队。

### 第十一步：重试循环的四种结局

条件写循环上限来自 `config.conditional_push_retry_attempts()`（兜底常量是 `DEFAULT_CONDITIONAL_PUSH_MAX_RETRIES = 3`）。纯 S3 日志在校验前先 `acquire_fragment_pin(message_bytes)` 占住 fragment；`LogContentionRetry` 且未到上限就继续重试；topology 日志跳过 pin，靠 Spanner 串行化。追加有四种结局：

- `Ok(offset)`：成功并拿到位点，跳出循环。
- `LogContentionDurable`：追加已持久化但服务无法确定起始位点，记为"成功但无位点"，`first_inserted_record_offset` 为 `None`。
- `AdmissionRejected`：在途冲突，返回 `Aborted("conditional write conflict")`。
- `LogContentionRetry`：已提交日志尾部在校验后变了，把 `validation_start` 更新成 `validated_tail` 再试一次。

### 第十二步：常量消息如何跨越进程

`CONDITIONAL_WRITE_CONFLICT_MESSAGE` 定义在 `rust/api-types/src/error.rs`，值是固定字符串 `"conditional write conflict"`。日志服务用它构造 `Aborted`，`rust/log/src/log.rs` 的 `PushLogsError::ConditionalWriteConflict` 用同一常量做精确匹配，`rust/frontend-core/src/errors.rs` 把它映射成错误名 `ConditionalWriteConflictError`，Python 绑定再把它转成 `chromadb.errors.ConditionalWriteConflictError`。整条链上没有数值错误码，靠字符串常量对齐——这是这份协议的一个工程约束：改这个常量必须同时改所有匹配点。

### 第十三步：重试闭包为什么克隆整个条件

`conditional_commit_append` 里的 `commit_to_retry` 是一个 `Arc<AtomicUsize>` 计数加一个异步闭包。每次调用都重新克隆前端 `self_clone`、tenant、database、`records_clone`、`cmek_clone` 与 `condition_clone`。克隆 condition 看似冗余，实则关键：重试只应发生在日志争用或尾部变化上，绝不能改变事务的断言本身。如果重试时重新侦察位点，就等于偷偷把事务挪到另一个快照——本地累积的 `read_ids` 与 `known_present`/`known_absent` 都还是在旧快照上得到的，换位点会让前置条件失效。所以位点在闭包外算好一次，闭包内只读不写。

这也是为什么 `observed_log_offset` 在缺失时要回退到 `scout_logs`：scout 发生在构造 condition **之前**，属于"确定本次事务快照"的一部分，而不是重试的一部分。把这个动作放进闭包内是错的，会把"同一个事务的不同尝试"变成"不同快照上的不同事务"。

### 第十四步：两道校验的顺序与不可交换性

`push_logs` 的条件分支里，顺序是先 `acquire_fragment_pin`（纯 S3 日志）、再 `validate_committed_log_for_conditional_write`、最后 `append_many_with_options`。这个顺序不能交换：pin 必须在校验前拿到，否则"校验完到追加前"会留下一个窗口，让另一个条件写插进来，使校验结果失效。校验又必须在追加前完成，否则冲突记录已经进日志，再拒绝也没用。

`with_required_fragment_start(validated_tail)` 是第三层保险：即便校验与追加之间真的插进了别的写（例如非条件写的并发追加），append 也会因为 fragment 起点不再等于 `validated_tail` 而失败，触发 `LogContentionRetry` 把 `validation_start` 推进到新的 `validated_tail` 再试。三层叠起来，把"校验—追加"这段临界区从"靠锁保护"变成"靠位置约束保护"。

### 第十五步：指标埋点暴露了冲突的真实分布

日志服务为条件写埋了十几个 OTel 指标：`conditional_write_observed_offset`、`conditional_write_validated_tail`、`conditional_write_scanned_records` 三个直方图记录位点与扫描规模；`conditional_write_committed_conflicts`、`conditional_write_in_flight_conflicts`、`conditional_write_admission_rejections` 三个计数器分别对应"已提交线命中"、"在途线命中"与"准入谓词拒绝"；`conditional_write_fragment_pin_wait_us` 与 `conditional_write_fragment_pin_hold_us` 记录 pin 的等待与持有时间。

这组指标把前面讲的抽象分类落到了可观测的数字上：如果 `committed_conflicts` 很高，说明热点 id 上有多客户端读后写；如果 `in_flight_conflicts` 高而 `committed_conflicts` 低，说明冲突集中在尚未发布的 append 上，校验窗口之外的问题更突出；`scanned_records` 随位点距离线性增长，提示长事务的读集越大、校验代价越高。`success_with_offset` 与 `success_without_offset` 两个计数器则量化了 `LogContentionDurable` 出现的频率——这正是"写成功但没位点"这条分支在生产上有多常见的答案。

### 第十六步：与 scout 位点的配合

`scout_logs` 返回的是 `first_uninserted_record_offset` 与 `first_uncompacted_record_offset` 两个位点。`conditional_commit_observed_offset` 取的是前者（第四个参数传 0 表示从零开始侦察），即"第一条还没插入日志的偏移"，也就是当前上界。worker 侧的 `FetchLogOperator` 则从集合的 `log_position + 1` 开始拉——注意这是另一个位点来源，由 compactor 写回集合。三个位点概念要分清：`OccReadToken` 指向**读上界**，`scout` 给出**写端点**，`log_position` 记录**已压缩位置**。OCC 的断言用的是前两者，`VersionTooOld` 的判定用的是第三个。把它们混为一谈，就会误判"为什么我的令牌过期了"。

### 第十七步：条件写与普通 add 的三处实质差异

把条件提交和普通的 `collection_add` 放在一起看，能确认 OCC 到底改变了什么。第一处是**下发方式**：普通 `add` 在 handler 里直接构造 `AddCollectionRecordsRequest` 调 `frontend.add`；条件提交先把每个写暂存进 `buffered_writes`，直到 `prepare_commit` 才一次性转成 `ConditionalCommitRequest`。第二处是**伴随字段**：普通 `add` 的 `PushLogsRequest` 里 `condition` 为 `None`；条件提交一定带一个由位点与读集铸成的 `PushLogsCondition`。第三处是**失败语义**：普通 `add` 的冲突靠 wal3 的内部重试与 `backoff-reason` 消化，最终可能作为成功返回；条件提交把跨客户端冲突显式暴露成 `Aborted(CONDITIONAL_WRITE_CONFLICT_MESSAGE)`，要求调用方重新读。

这三处差异解释了为什么条件写不能简单地"在普通 add 外面包一层"：它改变了写从缓冲到下发的整个时序，也改变了错误的可见性。好消息是两者共用同一条准入链——配额、metering、日志位点、scout 都是共享的，所以 f06 与 f04 讲的那套机制对条件写同样成立。条件写只是在这条链上多挂了一个"快照断言"，而不是另起一条独立的写路径。

<figure class="wiki-viz" data-viz="chroma-occ-steps" data-kind="step-machine" data-title="一次条件事务的逐步推进：每步只改一个字段，从令牌铸造到整批 Aborted"></figure>

## 一次操作里数据怎么变

把两个客户端的并发提交放在一起，只看六个量：`read_token`、`read_ids`、`known_absent`、`buffered_writes`、`observed_log_offset`、日志尾部。

| 步 | 动作 | A 的状态 | B 的状态 | 日志尾部 |
|---|---|---|---|---|
| 0 | 各自 `get(doc-1)`，Capture | token=42，read_ids={doc-1}，known_absent={doc-1} | token=42，read_ids={doc-1}，known_absent={doc-1} | 42 |
| 1 | A `add(doc-1)` | buffered_writes=[Add]，buffered_write_ids={doc-1} | 不变 | 42 |
| 2 | B `add(doc-1)` | 不变 | buffered_writes=[Add]，buffered_write_ids={doc-1} | 42 |
| 3 | A `prepare_commit` | Append{observed=42, read_ids=[doc-1]} | 不变 | 42 |
| 4 | B `prepare_commit` | 不变 | Append{observed=42, read_ids=[doc-1]} | 42 |
| 5 | A 追加成功 | finish_commit(43) | 不变 | 43 |
| 6 | B 到达日志服务 | 不变 | 扫 [42,43) 命中 doc-1 → Aborted | 43 |

第 5、6 步是整页的关键：B 的 `observed_log_offset` 与 A 完全相同，如果没有 `read_ids` 参与冲突判定，B 会被当成"同一个快照上的合法写"放行。正是 `conflict_ids = read_ids ∪ write_ids` 让 A 那条 `doc-1` 记录撞进 B 的冲突集合，才有了整批拒绝。

### 第 2 步之后 B 不能"再读一次"来救场

`record_get_response` 里的 `validate_get_request` 会查 `buffered_write_ids`：B 已经缓冲了对 `doc-1` 的写，再点读 `doc-1` 会触发 `ReadAfterBufferedWrite`。事务不允许先写后读，因为缓冲写尚未提交，读到的一定不是自己的结果。要恢复，B 必须丢弃整个事务、重新读、重新铸造令牌。这条限制把"边写边试探"的写法挡在门外：事务要求先把所有读做完、把快照固定下来，再集中写。

### 第 3 步的空缓冲分支不产生日志

如果 A 只读不写，`prepare_commit` 返回 `NoOp`，`finish_commit` 从未被调用，日志尾部不变。这保证了"探索性读"不会污染位点序列——后面提交的令牌仍然指向同一个稳定的上界。反过来，如果 A 在缓冲写之后才发现前置条件不满足（比如 `Update` 的 id 不在 `known_present` 里），`buffer_write` 当场就报错，根本走不到 `prepare_commit`，也不会留下半截状态。

### 第 6 步的失败是整批的

B 的那批请求里若有五条写，只要其中一条 id 命中 `conflict_ids`，整个 `append_many_with_options` 就不会执行。不存在"前四条写进去、第五条冲突"的部分成功——这是与逐条追加最本质的区别，也是 OCC 能被当作事务用的前提。对调用方来说，重试的单位也是整批：放下旧的 `ConditionalCommitResult`，回到第 0 步重新读、重新组装所有写，而不是只补写失败的那一条。

### 位点在成功这条线上的推进

A 成功时拿到的 `first_inserted_record_offset` 是 43（假设追加从位点 43 起），但 `OccReadToken` 指向的是**读的上界** 42，不是写的终点。这意味着下一次读若想看到 A 刚写进去的记录，必须铸造一个新令牌，其 `log_upper_bound_offset` 至少到 43。旧令牌 42 仍然可以被用来发起 `AtToken` 读——只要那段日志还没被压缩或清理——它看到的是 A 写入之前的那份快照。这正是"快照可重放"与"冲突可检测"能同时成立的原因：位点既是读的锚点，也是写的校验起点。

<figure class="wiki-viz" data-viz="chroma-occ-state" data-kind="collection-state" data-title="此刻 ConditionalTransactionState 的四个集合各装了什么：read_ids、known_present、known_absent、buffered_write_ids"></figure>

## 关键取舍

### 用冲突检测换掉锁

两阶段锁要在读阶段就持有锁直到提交，_writer_ 会阻塞读者，也阻塞其他 writer。OCC 让所有读与缓冲写都无锁，直到提交瞬间才校验。代价是冲突时必须整批重来——在读多写少、冲突概率低的负载下这笔交易划算；在热点 id 上高并发写时，重试次数会明显上升。

### 用位点加读集，而不是只用位点

只比较 `observed_log_offset` 的实现更简单，但会把"同一快照上的两个写"误判为安全。加上 `read_ids`（以及本次的 `write_ids`）后，校验从"版本是否变了"升级为"我关心的 id 是否被碰过"。代价是读集随读的次数线性增长，日志服务要扫描并比对这些 id。

### 本地集合镜像换 O(1) 判断

`known_present`/`known_absent`/`buffered_write_ids` 都是从主数据推导出来的镜像，维护它们要在每次读与每次写时多写几处。换来的是写前置条件与读-after-写检查的一次集合查询。源码注释明确它们不替代 `buffered_writes` 的顺序载荷——镜像只服务判断，不服务提交。

### 用字符串常量对齐跨进程错误

`CONDITIONAL_WRITE_CONFLICT_MESSAGE` 让 Rust 服务、Rust 客户端、Python 绑定共享一个错误身份，不需要维护枚举编号的跨语言映射。代价是任何一处改文案而别处没改，冲突就会被降级成"未知错误"，调用方失去重试线索。

## 边界与常见误解

- **`OccReadToken::try_new(0)` 一定失败。** 零保留给未钉在 OCC 快照上的读；文档示例里明确断言它返回 `InvalidReadToken`。
- **`occ_read_token` 不进 JSON。** `GetResponse` 序列化时不含这个字段，测试 `test_get_response_occ_read_token_is_not_serialized` 守着它；不能指望从 HTTP 响应里拿到令牌给客户端自己用。
- **过滤读不能证明 id 不存在。** 只有 `r#where` 为 `None` 的无过滤点读才会把未返回的 id 写进 `known_absent`；这是 `Add` 前置条件成立的前提。
- **`Upsert` 没有写前置条件。** `validate_write_precondition` 对 `Upsert` 直接放行，它既不需要 known_absent 也不需要 known_present。
- **`read_ids` 为空但 `read_token` 非空是合法的。** 反过来的组合（有 read_ids 无 token）才在 HTTP 入口被拒，因为后者没有任何位点锚点。
- **位点相同不等于没有冲突。** 两个事务可以在同一个位点读到同一份快照；冲突判定靠 `read_ids ∪ write_ids` 扫已提交日志与在途 append 完成。
- **`LogContentionDurable` 是成功而不是失败。** 追加已持久化，但 `first_inserted_record_offset` 为空；调用方不能假设有位点就代表成功、没位点就代表失败。
- **`AdmissionRejected` 与"已提交日志冲突"是两条不同路径。** 前者来自在途 append 的准入谓词，后者来自 `validate_committed_log_for_conditional_write`，但都映射成同一个 `Aborted` 消息。
- **条件写不等于自动重试。** 日志服务内部有 `conditional_push_retry_attempts()` 的循环，但那是处理日志争用与尾部变化；拿回 `Aborted` 之后要不要重读重提，由调用方决定。
- **S3 与 topology 日志走两套串行化。** 纯 S3 日志用 `acquire_fragment_pin` 钉住 fragment，topology 日志跳过 pin 靠 Spanner；不能把 pin 当成所有后端共有的步骤。
- **`closed` 不可撤销。** `close()` 后任何 `prepare_get_request` 或 `buffer_write` 都返回 `Closed`，没有重新打开的路径。
- **位点可能是"太旧"而不是"冲突"。** `StaleReadError::VersionTooOld` 与 `VersionPurged` 分别表示集合已压缩过、日志已清理，它们不是 `ConditionalWriteConflictError`，调用方的处理动作不同。

## 源码落点

| 文件 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/api-types/src/get.rs` | `OccReadToken`、`OccReadMode`、`StaleReadError` | 非零位点令牌、三种读模式与过期分类 |
| `rust/types/src/conditional_transaction.rs` | `ConditionalTransactionState`、`prepare_commit` | 读集/存在性集合/缓冲写与提交收敛 |
| `rust/frontend/src/server.rs` | `conditional_commit` | HTTP 层解 token、配额检查与半截请求拦截 |
| `rust/frontend/src/impls/service_based_frontend.rs` | `conditional_commit_append` | 构造 `PushLogsCondition` 与重试闭包 |
| `idl/chromadb/proto/logservice.proto` | `PushLogsCondition` | `observed_log_offset` 与 `read_ids` 的跨进程契约 |
| `rust/log-service/src/lib.rs` | `ConditionalWriteRequest`、`validate_committed_log_for_conditional_write` | 冲突集合、边界校验与已提交日志扫描 |
| `rust/api-types/src/error.rs` | `CONDITIONAL_WRITE_CONFLICT_MESSAGE` | 跨 Rust/Python 的统一冲突消息常量 |

## 参考

- [Chroma 官方仓库：api-types 的 OCC 读令牌](https://github.com/chroma-core/chroma/tree/main/rust/api-types/src)：`OccReadToken` 与 `OccReadMode` 的定义和文档示例。
- [Chroma 官方仓库：条件事务状态机](https://github.com/chroma-core/chroma/blob/main/rust/types/src/conditional_transaction.rs)：`ConditionalTransactionState` 的字段、前置条件与提交动作。
- [Chroma 官方仓库：LogService 条件写实现](https://github.com/chroma-core/chroma/blob/main/rust/log-service/src/lib.rs)：冲突集合构造、已提交日志校验与在途准入谓词。
- [使用乐观并发控制避免写偏斜](https://en.wikipedia.org/wiki/Optimistic_concurrency_control)：OCC 的一般原理与读集/写集校验的经典模型。

## 与主核 / AI 的关系

**其一，把"读到的版本"做成一等公民。** 主核的事务靠显式事务 ID 与可见性规则表达快照，Chroma 把一个整数位点封进 `OccReadToken`。给 agent 设计带"读后写"的工具链时，应该让读操作显式返回可回传的快照凭据，而不是让 agent 靠记忆"我刚才看到的状态"。

**其二，读集是断言，不是日志。** `read_ids` 告诉服务"我关心哪些 id"，服务据此重验。agent 执行多步计划时，同样应当把"我依赖了哪些事实"显式列出，才能在事实被别人改动时发现计划已失效，而不是默默基于过期前提继续行动。

**其三，两道校验覆盖过去与现在。** 只看已提交日志会漏掉在途写，只看在途写会漏掉刚提交的写。任何并发控制设计都要问一句"我的校验窗口之外还有什么"，否则就会留下一个窄而真实的竞态窗口。

**其四，整批失败比部分成功更好编排。** `Aborted` 让调用方明确知道"这批都没生效"，重放逻辑只需重读重提。对 agent 而言，一个原子失败的接口比一个"成功了一半"的接口更容易写出正确重试。

**其五，内部凭据不要外泄。** `occ_read_token` 不序列化，是因为它代表快照锚点。agent 系统里凡是"证明我曾观察到某状态"的凭据，都要明确它是内部令牌还是可交给用户的句柄；混用会让校验退化成客户端自证。
