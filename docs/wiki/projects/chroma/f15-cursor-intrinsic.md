---
project: chroma
feature: cursor-intrinsic
title: Cursor 游标与 INTRINSIC_CURSOR：每个消费方各自记住日志位点
page_type: feature
schema_version: 2
refs:
  - path: rust/wal3/src/cursors.rs
    symbols: [CursorName, CursorWitness, Cursor, CursorStore, INTRINSIC_CURSOR, from_string_unchecked, from_path]
  - path: rust/wal3/src/lib.rs
    symbols: [CursorStoreOptions, LogPosition]
  - path: rust/wal3/src/reader.rs
    symbols: [LogReader, load_intrinsic_cursor, update_intrinsic_cursor]
  - path: rust/wal3/src/interfaces/s3/manifest_manager.rs
    symbols: [load_intrinsic_cursor]
  - path: rust/wal3/src/interfaces/repl/manifest_manager.rs
    symbols: [load_intrinsic_cursor, update_intrinsic_cursor]
  - path: rust/wal3/src/writer.rs
    symbols: [garbage_collection_cutoff]
  - path: rust/log-service/src/lib.rs
    symbols: [cache_key_for_cursor, cache_key_for_verified_cursor, _update_collection_log_offset]
---

# Cursor 游标与 INTRINSIC_CURSOR：每个消费方各自记住日志位点

## 先讲个场景

一条 chroma 集合日志被许多消费方同时盯着：compact 合拢任务要按位点把旧片段并成新片段，附加函数执行器要按位点重放函数，外部同步程序要按位点把变更灌到别处。每个消费方都问同一个问题——"上次我读到哪了？"如果所有消费方共用一个位点，一个消费方读快了就会把其他人的进度推过头，导致漏读；读慢了又会拖住整条日志的回收。

chroma 的做法是给每个消费方一个按名字区分的游标。消费方用一个 `CursorName` 命名自己，在 `CursorStore` 里读写一份 `Cursor`：里面记着 `position`（位点）、`epoch_us`（时间戳）、`writer`（最后写入者）。名字不同，文件不同，位点互不干扰。此外还有一条系统内建的游标 `INTRINSIC_CURSOR`，名字固定为 `compaction`，专门服务 gc 的位点下界计算。

这一页要回答三个问题。第一，一个游标名字怎样变成对象存储上的文件路径、又怎样被校验。第二，`load`/`init`/`save` 三个操作怎样靠 ETag 做乐观并发，谁更新了别人的游标会被拦下。第三，`INTRINSIC_CURSOR` 为什么特殊——它不在普通 `CursorStore` 的文件堆里，而是由清单后端直接持有，并且在复制模式下走 Spanner 事务。把这三点讲清，就理解了为什么多个消费方能各自记住位点、互不干扰。

## 一句话职责

`Cursor` 是一条日志上一个具名消费方的位点记录，`CursorName` 把消费方名字映射成 `cursor/{name}.json` 路径，`CursorStore` 提供带 ETag 乐观并发的 load/init/save，`INTRINSIC_CURSOR` 是名字固定为 `compaction` 的系统内建游标，由清单后端直接持有并参与 gc 位点下界计算——三者一起让每个消费方独立记位点、又让系统有一条权威游标兜底。

## 机制是什么

### 它解决什么

**第一，把"读到哪"从消费方内存搬到共享存储。** 消费方进程重启后不能丢掉进度，所以位点必须落在对象存储或 Spanner 上。`CursorStore::load` 从 `cursor/{name}.json` 读出 `CursorWitness`（ETag 加 Cursor），`save` 用 `PutMode::IfMatch(witness.e_tag)` 做 CAS 写回。位点不再是一次性内存值，而是一份可持久化、可校验的记录。

**第二，让每个消费方用名字隔离。** `CursorName` 校验名字是"非空、全 ASCII 字母数字或下划线"，`path()` 拼出 `cursor/{name}.json`。不同名字落到不同文件，`list()` 枚举 `cursor/` 前缀下的所有名字。`INTRINSIC_CURSOR` 就是一个合法的具名游标，只是名字约定为 `compaction`。

**第三，给系统一条不依赖消费方文件的权威位点。** 普通游标存在 `cursor/` 目录里，但 `INTRINSIC_CURSOR` 在 S3 模式下也用 CursorStore 读同一个文件，在复制模式下却存在 Spanner 的 `manifest_regions.intrinsic_cursor` 列里。这条游标由 `update_collection_log_offset` 这样的内部调用维护，充当"集合已确认到哪"的系统级水位线。

### 它不解决什么

**不决定位点该推进到哪。** `Cursor` 只存一个 `position`，推进逻辑在消费方（compact、附加函数、外部同步）手里。`CursorStore::save` 只保证"你拿到的 witness 还是最新的，我就写"，不判断新位点是否合法或是否跳跃。

**不做访问控制。** 任何知道名字与前缀的人都能 load/save 一个游标；隔离靠名字与前缀的约定，不靠鉴权。

**不负责消费进度与数据一致性的绑定。** 位点推进与数据处理不是原子事务：消费方先处理数据再 save 游标，崩溃窗口内可能重复处理。这是 at-least-once 语义，不是 exactly-once。

### 上下游是谁

- **上游**：`LogService::update_collection_log_offset` 更新 `INTRINSIC_CURSOR`；各消费方（compact、附加函数、s3heap 的 heap tender）用 `CursorStore::init/load/save` 维护具名游标。
- **下游**：`OnceLogWriter::garbage_collection_cutoff` 遍历所有游标取位点最小值，作为 gc 可删片段的上界；没有游标时报 `NoSuchCursor`。
- **邻居**：`LogReader::load_intrinsic_cursor`/`update_intrinsic_cursor` 把游标操作代理给清单后端；`chroma_cache` 的 `PersistentCache` 在 LogService 里缓存 CursorWitness。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="chroma-cursor-space" data-kind="space-scale" data-title="Cursor、CursorWitness 的字段与不同规模下游标条目的空间占用"></figure>

### CursorName：受约束的名字

```rust
pub struct CursorName<'a>(Cow<'a, str>);

impl CursorName<'_> {
    pub fn new(name: &str) -> Option<Self> { /* validate 后构造 */ }
    pub fn path(&self) -> String { format!("cursor/{}.json", self.0) }
    fn validate(name: &str) -> bool {
        !name.is_empty() && name.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')
    }
}
```

`Cow<'a, str>` 让名字既能借用（`from_string_unchecked` 用 `Cow::Borrowed`）也能拥有（`new` 用 `to_string().into()`）。校验拒绝空串、连字符与任何非 ASCII 字母数字下划线的字符——测试里 `some-cursor` 与 `""` 都返回 `None`。`from_path` 是 `path` 的逆操作：剥掉 `cursor/` 前缀与 `.json` 后缀再校验。这个可逆性让 `list()` 能把存储里的路径还原成名字。

`INTRINSIC_CURSOR` 用 `unsafe { CursorName::from_string_unchecked("compaction") }` 在编译期构造——绕过校验是因为字面量 `compaction` 已被确认合法，测试 `intrinsic_cursor_is_valid` 与 `path() == "cursor/compaction.json"` 锁住了这一点。

### Cursor：三个字段的位点记录

```rust
pub struct Cursor {
    pub position: LogPosition,
    pub epoch_us: u64,
    pub writer: String,
}
```

`position` 是消费位点，`epoch_us` 是写游标时刻的 Unix 微秒时间戳，`writer` 是最后写入者的成员 ID。`Default` 给出 position=1、epoch_us=1、writer="default-cursor"——注意位置从 1 开始而不是 0。三个字段都用 `serde` 序列化成 JSON，因此 `CursorStore::put` 直接 `serde_json::to_vec` 写字节，`load` 用 `from_slice` 读回。

### CursorWitness：带 ETag 的乐观并发票据

```rust
pub struct CursorWitness {
    e_tag: ETag,
    pub cursor: Cursor,
}
```

`e_tag` 是私有的，`cursor` 是公有的。witness 把"读到的内容"与"内容的版本"绑在一起：`save(name, cursor, witness)` 用 witness 的 e_tag 做 `IfMatch`，只有存储上的版本没变才写得进去。`default_etag_with_cursor` 造一个 e_tag 为 "NO MATCH" 的 witness——它的注释说"构造一个很可能失败、但含新游标的 witness，测试里有用"，因为 "NO MATCH" 永远匹配不上真实 ETag，任何 `save` 都会失败。复制模式在拒绝回退时也用它构造返回值。

### CursorStore：一把信号量管住并发

```rust
pub struct CursorStore {
    storage: Arc<Storage>,
    prefix: String,
    writer: String,
    semaphore: tokio::sync::Semaphore,
}
```

`CursorStoreOptions` 只有一个字段 `concurrency`，默认 10。`new` 用它造一个 `Semaphore`，`load` 与 `put` 各在开头 `acquire()` 一个 permit。注释说这把信号量"让 cursor store 只占全部流量的一定比例"——游标的读写不该淹没对象存储，10 是默认上限。`writer` 在 `put` 里会覆盖传入 Cursor 的 `writer` 字段，保证记录的是真正的写入者而不是调用方自称的名字。

### INTRINSIC_CURSOR 的两种落点

S3 模式下 `ManifestPublisher::load_intrinsic_cursor` 构造一个 CursorStore、load `&INTRINSIC_CURSOR`、取 `cursor.position`。复制模式下则查 Spanner：`SELECT intrinsic_cursor FROM manifest_regions WHERE log_id = @log_id AND region = @region`，值大于 0 才返回 `Some(LogPosition::from_offset(...))`。同一个逻辑游标，在两种部署里落在两种完全不同的存储介质上，但对外都只暴露一个 `Option<LogPosition>`。

### 位点、时间戳与写入者的分工

三个字段各有明确用途，缺一不可。`position` 是消费进度本身，决定 gc 能删到哪；`epoch_us` 是"这条游标是什么时候被谁推进的"的时间戳，供诊断与背压判断使用——LogService 在更新内建游标时取 `SystemTime::now()` 的 Unix 微秒，`garbage_collection_cutoff` 构造 CursorStore 时用固定的 writer 名做标记。`writer` 记录最后写入者，这让运维能回答"是谁把这个游标往前推了"。三者一起序列化进同一个 JSON 文件，读一次就拿到完整上下文，不必跨文件关联。

### 名字空间与路径的可逆性

`CursorName::new` 把任意用户输入收敛到 `[A-Za-z0-9_]+` 的安全集合，这不只是洁癖：`path()` 直接把名字拼进文件路径，若允许斜杠或点号，恶意名字就能跳出 `cursor/` 目录。`from_path` 的逆变换配合 `list()`，让存储里的每个文件都能还原成一个合法名字；还原失败就报 `CorruptCursor`，宁可让 gc 停下也不静默忽略一个游标。这个"校验—拼路径—还原"的闭环，是具名游标能安全地落在共享对象存储上的前提。

## 怎么实现的

### 第一步：load 把路径解析与 NotFound 归一化

`CursorStore::load` 先拿信号量 permit，拼出 `{prefix}/cursor/{name}.json`，再用 `get_with_e_tag` 以 `StorageRequestPriority::P0` 读取。NotFound 错误被单独转成 `Ok(None)`——这是关键：游标不存在是正常状态（消费方还没开始），不是错误。其他存储错误原样上抛。读到数据后要求 ETag 必须存在，缺失就报 `CorruptCursor("Missing ETag for cursor ...")`；再 `serde_json::from_slice` 反序列化，解析失败也报 `CorruptCursor`。最后返回 `CursorWitness { e_tag, cursor }`。

### 第二步：init 用 IfNotExist 做抢占

`CursorStore::init` 转调 `put`，传入 `PutOptions::default().with_priority(P0).with_mode(PutMode::IfNotExist)`。`IfNotExist` 保证只有文件不存在时才写——两个消费方同时 init 同名游标，只有一个成功，另一个收到 Precondition 错误。这让"游标的第一次初始化"天然幂等且无覆盖。`put` 里把 `cursor.writer` 改成 store 自己的 `writer`，再序列化、上传、拿 ETag，返回新的 witness 给调用方用于后续 save。

### 第三步：save 用 IfMatch 做乐观并发

`CursorStore::save` 同样转调 `put`，但 mode 是 `PutMode::IfMatch(witness.e_tag.clone())`。这是整页最关键的并发保证：消费方 load 得到 witness，处理数据，再拿这个 witness 去 save；若期间有其他写入者更新了游标，存储上的 ETag 变了，`IfMatch` 失败，本次 save 被拒。消费方必须重新 load、重新处理，而不是盲目覆盖别人的进度。`e_tag` 字段是私有的正是为了不让调用方伪造版本——只能通过 load 或 init 获得合法 witness。

### 第四步：list 把路径还原成名字

`CursorStore::list` 列举 `{prefix}/cursor/` 前缀下的所有路径，对每个路径剥掉 `{prefix}/` 再 trim 前导斜杠，交给 `CursorName::from_path`。能解析就收进结果，不能解析就报 `CorruptCursor("do not understand cursor at {path}")`——宁可报错也不静默跳过一个看不懂的游标文件，因为漏掉一个游标会让 gc 位点算错。这个函数是 gc 遍历全部游标的入口。

### 第五步：INTRINSIC_CURSOR 的 S3 读取路径

`ManifestPublisher::load_intrinsic_cursor` 在 S3 实现里构造一个 `CursorStore`（默认 options、同一 storage、同一 prefix、同一 writer），load `&INTRINSIC_CURSOR`，把 witness 映射成 `cursor.position`。也就是说在 S3 模式下，内建游标并没有单独的存储结构，它就是 `cursor/compaction.json` 这个文件——"内建"体现在名字约定与调用路径，不体现在存储介质。

### 第六步：INTRINSIC_CURSOR 的复制模式读取路径

复制模式的 `ManifestConsumer::load_intrinsic_cursor` 完全不同：起一个只读 Spanner 事务，查 `manifest_regions` 表的 `intrinsic_cursor` 列，值大于 0 才返回位点。这里没有 CursorStore、没有文件、没有 ETag——位点直接是 Spanner 表里的一列。两条实现路径对外签名一致，调用方（如 `LogReader::load_intrinsic_cursor`）无需知道部署形态。这就是接口把"默认行为"与"后端实现"分开的价值。

### 第七步：update_intrinsic_cursor 的代理链

`LogReader::load_intrinsic_cursor` 与 `update_intrinsic_cursor` 都只是代理：前者调 `self.manifest_consumer.load_intrinsic_cursor()`，后者调 `self.manifest_consumer.update_intrinsic_cursor(position, epoch_us, writer, allow_rollback)`。真正的逻辑在清单消费者里。`update` 的签名带 `allow_rollback`，这是与 S3 `save` 最大的不同——Spanner 实现会检查位点是否回退，S3 的 CursorStore 则不判断位点大小。

### 第八步：复制模式的回退拒绝

复制模式 `update_intrinsic_cursor` 在读写事务里先读当前 `intrinsic_cursor`。若 `!allow_rollback && current > new_offset`，直接返回 `Ok(None)`——既不写也不报错，用一个 `None` 告诉调用方"这次更新被忽略了"。这个 None 会沿 `update_collection_log_offset` 一路上传，最终让那段逻辑提前返回，相当于静默放弃这次过期的位点推进。注意它返回的 witness 是 `CursorWitness::default_etag_with_cursor(cursor)`（ETag "NO MATCH"），因为 Spanner 本来就没有 ETag，这个 witness 只是满足类型契约。

### 第九步：复制模式的 ABORTED 重试

同一个事务在 Spanner 报 `Code::Aborted`（写冲突）时，用 `ExponentialBackoff::new(2_000.0, 1_500.0)` 算退避时长——注意这里第一个参数是 2000、第二个 1500，与批写的 2000/1500 吞吐参数同源但用途不同，它是退避基数。每次退避上限 10 秒，最多三轮。三轮后仍冲突就记 warn 日志并返回 `Error::Backoff`。这个退避让多个更新 `INTRINSIC_CURSOR` 的写入者在 Spanner 层面错开，而不是同时撞进同一个事务。

<figure class="wiki-viz" data-viz="chroma-cursor-timeline" data-kind="timeline-gantt" data-title="多个具名游标与 INTRINSIC_CURSOR 在时间轴上的位点推进与 GC 下界"></figure>

### 第十步：LogService 更新内建游标的完整链

`LogService::_update_collection_log_offset` 先 `next_write_timestamp()` 确认日志已初始化（否则报 collection not found），取当前 Unix 微秒作 `epoch_us`，用 `my_member_id` 作 writer，调 `log_reader.update_intrinsic_cursor(LogPosition::from_offset(adjusted_log_offset), epoch_us, writer, allow_rollback)`。整个调用包在 `retry` 里：仅当错误是 `StorageError::Precondition`（对应 S3 的 IfMatch 失败）才重试，用 `ExponentialBuilder` 最小 20ms、最大 200ms、最多 3 次。重试成功后，若配置了 cache，先删 `cache_key_for_verified_cursor`（失效 compaction backpressure 的验证缓存），再把新 witness 序列化成 `CachedBytes` 写进 `cache_key_for_cursor`；序列化失败则删缓存键。

### 第十一步：游标的缓存键与缓存搬运

`cache_key_for_cursor(collection_id, name)` 拼出 `{collection_id}::cursor::{name.path()}`，`cache_key_for_verified_cursor` 在它后面加 `:verified` 后缀。rollup 路径 `load_witness` 先查缓存，命中就直接反序列化 witness 返回，不碰存储；未命中才 `cursor_store.load(cursor)` 并把结果写回缓存（不存在则删缓存键）。`refresh=true` 时强制绕过缓存、重新 load 并记录新位点。这条缓存链让高频读取游标不必每次都打对象存储，而写入后立刻删 verified 缓存保证了失效正确。

### 第十二步：gc 位点下界如何取所有游标

`OnceLogWriter::garbage_collection_cutoff` 构造一个 writer 名为 "garbage_collection_cutoff" 的 CursorStore，`list()` 出所有游标名，逐个 `load()`。任一游标 load 出 `None`（文件存在但读不到）就报 `LogContentionFailure`——这是不变量：列出的游标必须都能读到。它从所有游标的 `cursor.position` 里取最小值 `collect_up_to`，再把 `manifest_manager.load_intrinsic_cursor()` 的结果也纳入取最小。若两者都没有（没有任何游标），报 `NoSuchCursor("there is no cursor for this log")`。这个最小值就是"所有消费方中最慢的那个读到哪"，超过它的片段才能被安全删除。

### 第十三步：半开区间与位点语义的一致性

位点用 `LogPosition` 表示，游标存的是"已处理到哪里"。结合 f13 讲的半开区间 `[start, limit)`，`Cursor.position` 通常指"下一个要读的位点"——位点 position 之前的记录都已被消费。gc 用最小值做上界，删除终点不超过该值的片段。理解这一点才能明白为什么 `Default` 从 1 开始：位点 0 是日志起点之前，没有意义。

### 第十四步：并发路径的对照

把 S3 与 Spanner 两条路径并排看：S3 靠 ETag 的 `IfMatch` 拦住并发写，回退无语义（位点可以变小，只要 ETag 对）；Spanner 靠事务 + `allow_rollback` 显式拦回退，冲突靠 ABORTED 退避。前者是"版本对了就写"，后者是"版本对了且位点不倒退才写"。这反映两种后端的差异：对象存储只能做单键 CAS，Spanner 能做带条件的多字段事务。

<figure class="wiki-viz" data-viz="chroma-cursor-cache" data-kind="cache-hierarchy" data-title="CursorWitness 从 LogService 缓存经 CursorStore 到对象存储或 Spanner 的搬运层级"></figure>

## 一次操作里数据怎么变

假设集合有两个具名游标 `compactor`（位点 100）与 `func_runner`（位点 150），内建游标 `compaction`（位点 120）。

| 步 | 动作 | 存储状态 | 结果 |
|---|---|---|---|
| 0 | compactor load | `cursor/compactor.json` = {100, t1, w1} | 得 witness(etag=A, cursor=100) |
| 1 | compactor save(pos=110, witness A) | ETag 仍 A → IfMatch 成功 | 文件变 {110, t2, w1}，新 etag=B |
| 2 | func_runner save(pos=160, 旧 witness) | ETag 不匹配 | Precondition 失败，LogService retry |
| 3 | gc 计算 cutoff | list 得三个游标 | min(110, 150, 120) = 110 |
| 4 | update_collection_log_offset(80) | Spanner current=120 > 80 | allow_rollback=false → Ok(None)，位点不动 |

若第 4 步 `allow_rollback=true`，位点会被写成 80——这在某些恢复场景是允许的，但正常路径关闭它以防倒退。若第 2 步重试时重新 load 得到最新 witness，save 就能成功，位点推进到 160。

另一个值得看的时间线：两个消费方同时 load 到 witness A，都处理完数据，都想 save 到不同位点。第一个 save 成功把 ETag 推到 B，第二个拿 A 去 IfMatch 失败——它必须重新 load 到 B，基于最新位点决定新的推进值。这就是"各自记住位点、互不干扰"的代价：并发推进同一游标时后写者要重读。不同名字的游标则完全没有这个竞争——compactor 与 func_runner 写不同文件，各自 CAS 互不影响。

把这五步连起来看，变化发生在三个不同的层面。第一层是文件内容：compactor 的 JSON 从位点 100 变成 110，writer 字段被 store 改写为真正的写入成员，epoch_us 记下推进时刻。第二层是版本：ETag 从 A 变成 B，任何还握着 A 的写入者都会被视为过期。第三层是系统水位：内建游标的 Spanner 列因为 80 小于当前 120 且不允许回退而保持不动，于是 gc 的下界仍由三个游标里最慢的 compactor（110）决定。三层各自独立，又通过"取最小值"这条规则在 gc 处汇合。

还要看清冲突重试的边界。func_runner 拿旧 witness 写 160 被拒后，重试的不是"再发一次同样的 PUT"，而是回到 load 重新取一份带最新 ETag 的 witness，再依照新的位点决定推进值。如果它盲目把位点直接写成 160，可能会越过别的消费方刚写入的中间进度；正确做法是拿到最新 witness 后重新计算目标位点。这正是乐观并发与"覆盖写"的根本区别：冲突不是错误，而是提醒你世界已经变了、需要重新决策。

最后注意位点与片段的关系。gc 用 110 做 cutoff，只删除终点不超过 110 的片段——位点 110 之后的数据仍被至少一个消费方需要，不能被回收。若有某个消费方长时间不推进游标，它就会把整条日志的回收下界钉在旧位点，造成存储堆积。这也是为什么 `INTRINSIC_CURSOR` 要由内部路径主动维护：它提供一条不依赖外部消费者进度的系统级水位线，避免某个卡住的消费方独自拖住整条日志的回收。

## 关键取舍

### ETag CAS vs 无冲突写

`save` 用 `IfMatch` 保证并发安全，代价是冲突时要重试并重新 load。若改成无条件写，吞吐更高但会静默覆盖别人的进度——对这个场景不可接受。Inner cursor 的 Spanner 路径则用事务 + 回退检查，把并发控制做得更严。

### 具名多游标 vs 单一位点

每个消费方一个游标让它独立推进、互不拖累，代价是 gc 必须取所有游标的最小值，最慢的消费者会拖住回收。`INTRINSIC_CURSOR` 作为系统级水位线，提供一条不完全依赖外部消费者的回收依据。

### S3 文件 vs Spanner 列

同一个逻辑游标在 S3 存文件、在复制模式存 Spanner 列，接口统一而实现分离。好处是调用方无需关心部署形态，代价是两套实现的行为有细微差异（回退检查只在 Spanner 侧）。

### 信号量限流 vs 无限制

`CursorStore` 用 semaphore 把并发游标操作数限制在 10，避免游标流量淹没存储。代价是高负载消费方会在 permit 上排队——但游标操作本就低频，这个取舍是合理的。

## 边界与常见误解

**误解一：以为 `INTRINSIC_CURSOR` 存在专门的表或文件里。** S3 模式下它就是 `cursor/compaction.json`，与其他游标同构；特殊的是名字与调用路径。复制模式下它才单独存在 Spanner 的 `manifest_regions.intrinsic_cursor` 列里。

**误解二：以为 `save` 会检查位点是否倒退。** `CursorStore::save` 只看 ETag，不管新位点是前进还是后退。回退检查只在复制模式的 `update_intrinsic_cursor` 里有（`allow_rollback` 参数）。

**误解三：以为游标不存在是错误。** `load` 把 NotFound 转成 `Ok(None)`，这是消费方还没开始游标的正常状态。只有 gc 的 `garbage_collection_cutoff` 在"一个游标都没有"时才报 `NoSuchCursor`。

**误解四：以为 `update_intrinsic_cursor` 的 `None` 返回值是失败。** 复制模式下 `!allow_rollback && current > new_offset` 返回 `Ok(None)`，表示这次过期更新被静默忽略，不是错误。调用方据此提前返回。

**误解五：以为 `INTRINSIC_CURSOR` 的构造走了校验。** 它用 `unsafe from_string_unchecked("compaction")`，绕过了 `validate`——合法性靠测试 `intrinsic_cursor_is_valid` 保证，不靠运行时校验。

**误解六：以为 `default_etag_with_cursor` 的 witness 能正常 save。** 它的 ETag 是 "NO MATCH"，任何 IfMatch 都会失败。它只用于测试与"拒绝回退时返回占位 witness"的场景。

**误解七：以为游标位点从 0 开始。** `Cursor::default()` 的 position 是 1。位点 0 在半开区间语义里没有意义。

**误解八：以为 `writer` 字段记录的是调用方传进 Cursor 的值。** `CursorStore::put` 会用 store 自己的 `writer` 覆盖它，所以记录的是真正执行写入的成员，不是调用方自称的名字。

**误解九：以为 `CursorWitness` 的 `e_tag` 可以直接构造。** 它是私有字段，只能通过 `load`/`init` 或 `CursorWitness::default_etag_with_cursor` 得到；后者造的 "NO MATCH" 是故意让 save 失败的占位值。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/wal3/src/cursors.rs` | `CursorName` / `from_path` / `INTRINSIC_CURSOR` | 名字校验、路径映射与内建游标常量 |
| `rust/wal3/src/cursors.rs` | `Cursor` / `CursorWitness` | 位点记录与带 ETag 的票据 |
| `rust/wal3/src/cursors.rs` | `CursorStore` | load/init/save 的乐观并发与信号量限流 |
| `rust/wal3/src/lib.rs` | `CursorStoreOptions` | 并发度配置（默认 10） |
| `rust/wal3/src/reader.rs` | `LogReader::load_intrinsic_cursor` / `update_intrinsic_cursor` | 游标操作代理到清单后端 |
| `rust/wal3/src/interfaces/s3/manifest_manager.rs` | `load_intrinsic_cursor` | S3 模式读 `cursor/compaction.json` |
| `rust/wal3/src/interfaces/repl/manifest_manager.rs` | `load_intrinsic_cursor` / `update_intrinsic_cursor` | Spanner 列读写与回退检查 |
| `rust/wal3/src/writer.rs` | `garbage_collection_cutoff` | 遍历所有游标取最小位点 |
| `rust/log-service/src/lib.rs` | `cache_key_for_cursor` / `_update_collection_log_offset` | 游标缓存与内建游标更新链 |

## 参考

- [Chroma 官方源码仓库](https://github.com/chroma-core/chroma)：`rust/wal3/src/cursors.rs` 中本页符号出处。
- [Chroma 官方文档：集合与日志位点](https://docs.trychroma.com/)：位点游标与集合更新接口的使用背景。
- [Amazon S3 PutObject 条件写文档](https://docs.aws.amazon.com/AmazonS3/latest/API/API_PutObject.html)：`IfMatch`/`IfNoneMatch` 与 ETag 乐观并发的背景。
- [Cloud Spanner 事务文档](https://cloud.google.com/spanner/docs/transactions)：复制模式下读写事务与 Aborted 重试的背景。

## 与主核 / AI 的关系

主核的 WAL 用 LSN 标识位点，消费方各自记住读到的 LSN，与 Chroma 的具名游标是同一个模式：位点属于消费方，不属于日志。对照这一页，五条工程启示：

1. **让每个消费者拥有自己的位点。** 具名游标让消费方独立推进， gc 取最小值兜底。给 agent 设计流式消费时，把位点按消费者命名存储，比共享一个全局位点更安全。

2. **用版本票据做乐观并发。** `CursorWitness` 把内容与版本绑定，写回时校验版本没变。agent 编排"读—处理—写"流水线时，让写回携带读到的版本，能拦住大部分静默覆盖。

3. **把"不存在"与"错误"分开。** load 把 NotFound 转成 `None`，只有真正异常才报错。agent 处理外部资源时，把"还没创建"作为正常状态返回，比抛异常再捕获更清晰。

4. **同一逻辑概念可以有多种后端实现。** 内建游标在 S3 是文件、在 Spanner 是列，接口统一。给 agent 设计存储抽象时，把行为差异封装在实现里、对外只暴露稳定契约，部署切换就不用改调用方。

5. **显式声明是否允许回退。** `allow_rollback` 把一个容易出错的策略变成调用方必须回答的参数。agent 写位点推进逻辑时，把"能否倒退"显式化，能避免恢复场景里的意外数据回退。
