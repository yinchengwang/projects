---
project: chroma
feature: fragment-seqno
title: Fragment 分片与 FragmentSeqNo：写入顺序就是编号顺序
page_type: feature
schema_version: 2
refs:
  - path: rust/wal3/src/lib.rs
    symbols: [Fragment, FragmentSeqNo, FragmentUuid, FragmentIdentifier, prefixed_fragment_path, unprefixed_fragment_path, parse_fragment_path, LogPosition]
  - path: rust/wal3/src/manifest.rs
    symbols: [can_apply_fragment, apply_fragment, next_fragment_seq_no, scrub_fragment_identifier_uniformity]
  - path: rust/wal3/src/interfaces/s3/manifest_manager.rs
    symbols: [assign_timestamp, publish_fragment]
  - path: rust/wal3/src/writer.rs
    symbols: [append_batch_internal, handle_errors_and_contention, ensure_open]
  - path: rust/wal3/src/interfaces/batch_manager.rs
    symbols: [count_compatible_required_fragment_starts]
---

# Fragment 分片与 FragmentSeqNo：写入顺序就是编号顺序

## 先讲个场景

你给 chroma 集合灌一批向量，客户端看到的是一次 `add`。在服务端，这批记录被打成一个 parquet 文件上传到对象存储，路径长这样：`log/Bucket=0000000000000000/FragmentSeqNo=0000000000000001.parquet`。再灌一批，变成 `FragmentSeqNo=0000000000000002.parquet`。你也许以为这只是「给文件编号方便找」，但真正的问题在并发下才暴露：如果两个 writer 同时追加，谁来保证编号 1 的那批记录真的排在编号 2 前面？如果上传先后的顺序和编号顺序不一致，读方按编号拼接出来的日志就会把记录次序拼错。

chroma 的做法不是「先上传再抢编号」，而是反过来——`assign_timestamp` 在写之前就占住一个位点对 `(FragmentSeqNo, LogPosition)`，编号和位点一起递增。上传完成后 `publish_fragment` 把编号写进 manifest，并带一个 `required_fragment_start` 做校验：如果发布时发现位点已经被人占了，就返回 `LogContentionRetry`，writer 关掉当前 epoch 重试。这套机制让「写入顺序等于编号顺序」成为一个由构造保证的不变式，而不是事后校验出来的巧合。

这里还有第二条路：某些部署（复制模式）不用递增编号，而用 UUIDv7。`FragmentUuid` 用时间戳前缀编码创建时刻，`successor()` 对 UUID 变体返回 `None`——它不支持范围删除，但可以靠时间顺序排序。两种变体不能混用，`scrub_fragment_identifier_uniformity` 会在读取时把混装的清单判为损坏。这一页就把这两条编号路径、它们的分叉点、路径命名规则和争用重试讲清楚。

## 一句话职责

`Fragment` 是 wal3 日志的最小不可变分片，含 `path`、`seq_no`、`start`、`limit`、`num_bytes`、`setsum` 六个字段；`FragmentSeqNo` 是从 1 开始、按 4096 分桶的强类型递增编号，由 `assign_timestamp` 在写入前占号、`publish_fragment` 在写入后发布，并靠 `required_fragment_start` 与三次重试保证位点与编号同序；`FragmentIdentifier` 的 `Uuid` 变体给出按 UUIDv7 时间排序的替代路径，两者互斥。

## 机制是什么

### 为什么编号必须在写入之前分配

如果先上传文件、再决定编号，并发的两个 writer 可能产生这样的交错：A 先传到 S3 但还没拿编号，B 后传却先拿到编号 1。此时日志文件本身没错，但 manifest 里编号 1 指向 B、位点靠后，编号 2 指向 A、位点靠前，读方按编号顺序拼接就得到乱序日志。要修复只能再加一层重排，复杂度被推给读取侧。

wal3 选择把编号和位点捆在一起提前占住。`assign_timestamp(record_count)` 先看 `staging.next_log_position`，把它作为本批的起点；然后 `next_log_position.offset` 前进 `record_count`；同时取出 `next_seq_no_to_assign` 并调 `successor()` 推进。三者都在同一个 `staging.lock()` 临界区里完成，所以并发 writer 拿到的位点与编号天然同序。编号耗尽（`successor()` 返回 `None`）或位点到达 `u64::MAX` 时返回 `None`，拒绝继续写。

<figure class="wiki-viz" data-viz="chroma-fs-flow-chart" data-kind="flow-chart" data-title="一次追加从占号到发布的分叉：SeqNo 与 Uuid 两条路径在哪分流、争用在哪重试"></figure>

### 两条编号路径：SeqNo 与 Uuid

`FragmentIdentifier` 是 `#[serde(untagged)]` 的枚举，两个变体：`SeqNo(FragmentSeqNo)` 和 `Uuid(FragmentUuid)`。`SeqNo` 按内层 `u64` 排序，支持 `successor()` 与基于范围的 GC——`Manifest::next_fragment_seq_no` 取出当前最大编号的下一个值，GC 靠 `max_dropped.successor()` 计算要保留的起点。`Uuid` 按字节排序，UUIDv7 的高位编码时间戳，所以字节序近似时间序，但 `successor()` 返回 `None`，无法做范围删除。

UUID 路径存在的原因与 GC 安全有关：`cutoff_for_grace_period(grace_period)` 用「当前时间减宽限期」算出最早可能的 UUIDv7，任何 UUID 大于等于这个值的片段都可能是刚创建、还没链进 manifest 的在途片段，GC 不能删。换句话说，UUID 变体用时间信息换掉了显式编号协调，代价是失去 `successor()`。一条日志必须二选一：清单里混装两种变体会被 `scrub_fragment_identifier_uniformity` 拒绝。

### 路径命名：编号写在文件名里

`unprefixed_fragment_path(fragment_id)` 为两种变体生成不同格式。`SeqNo` 用 `log/Bucket={bucket:016x}/FragmentSeqNo={seq:016x}.parquet`，其中 `bucket()` 是 `(seq / 4096) * 4096`，把编号向下取整到 4096 的倍数，形成分桶前缀；`Uuid` 用 `log/Uuid={uuid}.parquet`，不加桶前缀。`prefixed_fragment_path` 只是在前面拼上日志前缀。`parse_fragment_path` 从文件名反解出 `FragmentIdentifier`：看 basename 去掉 `.parquet` 后是以 `FragmentSeqNo=` 开头还是 `Uuid=` 开头，分别解析十六进制数字或 UUID 字符串。

桶前缀那段注释很有意思：作者说明这么做本来是为了分散读取，但 2018 年之后对象存储按更多字符分片，这个理由已经站不住——格式保留只是为了兼容。这是一个「历史决策留在数据格式里」的例子，读代码时别把它当成还在生效的优化。

### 它不解决什么

它不保证一次 `add` 的所有记录都在同一个片段里。`assign_timestamp(record_count)` 只占一段连续位点，实际切分成几个 parquet 文件由批管理器决定。它也不保证上传成功就等于日志可查——上传完还要 `publish_fragment` 把 `Fragment` 写进 manifest，只有清单里的片段才会被 `LogReader` 看到。它更不做跨 writer 的分布式锁：争用靠比较位点、关 epoch、重试三次来化解，而不是互斥。

### 上下游是谁

- **上游**：`LogWriter::append_batch_internal` 上传 parquet 后调 `publish_fragment`；位点对由 `assign_timestamp` 提前分配，`required_fragment_start` 来自 `AppendOptions`。
- **下游**：`Manifest::apply_fragment` 把 `Fragment` 累加进清单；`LogReader::scan_from_manifest` 按 `start`/`limit` 位点区间筛选片段。
- **邻居**：`GarbageCollector` 用 `successor()` 计算范围删除的起点；`cutoff_for_grace_period` 给 UUID 变体算 GC 保护线。

## 数据结构长什么样

### FragmentSeqNo 的强类型封装

```rust
pub struct FragmentSeqNo(u64);
pub const BEGIN: FragmentSeqNo = FragmentSeqNo(1);
pub const ZERO: FragmentSeqNo = FragmentSeqNo(0);
```

字段是私有的，只能通过 `from_u64`、`as_u64`、`successor`、`bucket` 访问。`Ord` 直接比较内层 `u64`，`Display` 打印数字。`successor()` 在 `u64::MAX` 时返回 `None`，这是编号耗尽的信号；`BEGIN = 1` 意味着第一条有效片段编号从 1 开始，0 保留给「没有任何片段」的语义。

### FragmentUuid 的时间序封装

`FragmentUuid(Uuid)` 同样包着私有的 uuid。`generate()` 用 `Uuid::now_v7()` 生成，UUIDv7 的前 48 位是毫秒时间戳。`as_u128_le()` 返回小端表示，`successor()` 在 `u128::MAX` 之外返回 `Some(Uuid::from_u128(val+1))`——这与 `FragmentIdentifier::Uuid` 的 `successor()` 不同，后者恒返回 `None`。这是两层 API 的语义差异：底层 UUID 可以加一，但作为片段标识符时故意不支持范围操作。

### Fragment 的六字段与体积估计

`Fragment` 的 `JSON_SIZE_ESTIMATE = 256`。`path` 是对象存储键，`seq_no` 是上面两种标识符之一，`start` 与 `limit` 是半开位点区间，`num_bytes` 是文件大小，`setsum` 是内容校验和。`possibly_contains_position(position)` 用 `LogPosition::contains_offset(start, limit, offset)` 做判定。这个结构体既是清单里的指针，也是 `publish_fragment` 的入参来源——写方和读方看到的是同一个类型。

| 字段 | 类型 | 谁写它 | 谁读它 |
|---|---|---|---|
| `path` | `String` | `upload_parquet` 的返回 | `read_parquet` |
| `seq_no` | `FragmentIdentifier` | `assign_timestamp` 的编号 | `next_fragment_seq_no` / GC |
| `start` / `limit` | `LogPosition` | `assign_timestamp` + 记录数 | `scan_from_manifest` |
| `num_bytes` | `u64` | 上传结果 | `post_process_fragments` 的限额 |
| `setsum` | `Setsum` | 上传时计算 | `scrub` 对账 |

### 位点与编号是两条独立的轴

`LogPosition` 只有 `offset: u64`，严格递增无空洞；`FragmentSeqNo` 也是递增 `u64`，但两者不是同一个数。`assign_timestamp` 同时推进它们：位点按 `record_count` 跳跃，编号每次加一。所以一个编号对应的片段可能覆盖几百条记录，位点跨度是几百而编号只走一步。混淆这两条轴会导致「按 offset 当编号」这类错误——路径里的 `FragmentSeqNo=0001` 是编号，不是 offset 1。

### 桶大小的历史取舍

`bucket()` 把编号向下取整到 4096 的倍数，给 SeqNo 路径生成 `Bucket=` 目录前缀，让 4096 个编号共享一个前缀目录。这个决策的取舍形状是通用的：桶越小，前缀目录越多、对象存储的列举成本越高；桶越大，单目录里的片段越挤、前缀分散越没意义。源码注释说，分桶当初是为了分散读取，但 2018 年之后对象存储已按更多字符分片，这个理由不再成立——4096 更像历史遗留而非精调结果。Uuid 变体干脆不加桶前缀，直接用 `log/Uuid={uuid}.parquet`，因为 UUIDv7 的时间前缀本身就能分散前缀。

<figure class="wiki-viz" data-viz="chroma-fs-curve-plot" data-kind="curve-plot" data-title="桶大小与分桶数、路径前缀长度的取舍曲线：为什么 4096 是个折中"></figure>

### 编号在路径里的两种写法

`FragmentIdentifier` 的 untagged 序列化让 SeqNo 变体在 JSON 里就是一个整数，Uuid 变体是一个 UUID 字符串，没有额外的标签字段。这也意味着 `parse_fragment_path` 必须靠文件名的前缀（`FragmentSeqNo=` 还是 `Uuid=`）来判定变体，而不是靠某个显式的类型标记。十六进制格式（`{:016x}`）让编号按字典序排列时与数值序一致——固定 16 位补零是关键，否则 `0x10` 会排在 `0x9` 前面。这个细节保证了「按文件名排序」与「按编号排序」在 SeqNo 变体上等价。

### apply_fragment 为什么不做去重

既然编号是递增且唯一的，清单里的片段天然按编号顺序追加，`apply_fragment` 没有必要去重或排序。`can_apply_fragment` 在入口挡住不接续的编号，`apply_fragment` 就可以放心地只做三次累加。读取侧 `post_process_fragments` 再按 `start.offset()` 排序一次——那是为了应对快照展开后片段来源混杂的情况，而不是因为写入时会乱序。把排序成本放在读取路径的末端，是因为写入是热点、读取可以摊销。

<figure class="wiki-viz" data-viz="chroma-fs-tree-ops" data-kind="tree-ops" data-title="FragmentIdentifier 逐层推进：编号从分配到路径、清单再被解析回来走过的节点"></figure>

## 怎么实现的

### 第一步：assign_timestamp 在同一个锁里占号与位点

`S3ManifestManager::assign_timestamp` 的步骤是：锁住 `staging`，读 `next_log_position` 作为返回位点；把 `next_log_position.offset` 用 `saturating_add(record_count as u64)` 向前推；读 `next_seq_no_to_assign`，取其 `successor()` 并写回 staging；若位点仍小于 `u64::MAX`，返回 `Some((seq_no, position))`。三个动作共用一个临界区，所以不会出现「位点推进了但编号没推进」的中间态。

这个设计把「顺序」变成了构造期属性：任何成功返回的位点对都已经排好序，后续发布只是把结果落进清单。写方不需要在发布时再比较谁先谁后。

### 第二步：publish_fragment 用 required_fragment_start 兜底

发布时，`publish_fragment` 先检查 `required_fragment_start`：如果不等于本次的 `log_position`，打一条 info 日志（含两个位点），返回 `Error::LogContentionRetry`。通过检查才构造 `Fragment`，调用 `push_work` 排进后台应用队列，并等一个 oneshot 回执。回执为 `Ok(None)` 表示成功，`Err` 表示后台应用失败，通道关闭表示别的线程在退避重试中失败了。这个位点比较是「占号之后到发布之前没有别人插入」的最终确认——占号时的顺序还不够，因为批管理器可能拆分批次，拆出来的子批带着各自的 `required_fragment_start`。

`count_compatible_required_fragment_starts` 负责把待上传的工作按位点分组：遍历队列，若两个相邻工作的 `required_fragment_start` 不同就断开，只选前缀里位点一致的那批。这样一次上传不会把两个不同位点的批次混进同一个片段。

### 第三步：can_apply_fragment 在清单侧再验一次

`Manifest::can_apply_fragment` 判定 SeqNo 变体必须等于 `next_fragment_seq_no()`、Uuid 变体无条件通过，并且 `start.offset() < limit.offset()`（区间非空）。注释说早期 wal3 有更多并行，这个函数曾经更复杂，现在大部分时候只返回真。它是发布之后的最后一道防线：即使批管理器或后台队列出了错，编号不连续的片段也不会被写进清单。

### 第四步：写满三次仍争用就放弃

`handle_errors_and_contention` 把一个闭包包装进 `for _ in 0..3` 循环。每次 `ensure_open()` 拿到当前 writer 和 epoch，执行闭包；成功直接返回；`LogContentionDurable` 关掉 epoch 后尝试重开，重开失败报 `LogContentionFailure`；`LogContentionFailure` 直接关 epoch 返回；`LogContentionRetry` 关 epoch 后按 `retry_contention_internally` 决定重试还是立即返回；`Backoff` 与其他错误也直接返回。三次循环走完报 `LogContentionFailure`。

`ensure_open()` 自己也有三次循环：检查当前 writer 没结束就复用，否则调 `writer.shutdown()`、epoch 加一、尝试 `OnceLogWriter::open`；开成功且 epoch 未变就把新 writer 装进 inner。epoch 是一个单调计数，用来确认「我拿到的 writer 还是我打开的那个」——期间若别人换了 writer，装回去的 compare 会失败，循环重来。用 epoch 而不是指针相等，是因为 writer 可能被多次替换，指针会 ABA，计数不会。

### 第五步：apply_fragment 的累加是 O(1)

一旦通过检查，`apply_fragment` 只做三件事：`setsum += fragment.setsum`、`acc_bytes = acc_bytes.saturating_add(fragment.num_bytes)`、`fragments.push(fragment)`。不排序、不验连续性——`can_apply_fragment` 已经在入口把住了。写热路径因此极薄，瓶颈留在 parquet 上传和对象存储往返上。

### 第六步：路径的双向转换

`unprefixed_fragment_path` 与 `parse_fragment_path` 互为正反。前者按变体分叉生成两种文件名；后者从 basename 的前缀判断变体，十六进制解析 SeqNo、字符串解析 UUID。注意 SeqNo 文件名里写的是编号的十六进制，不是位点；`bucket()` 把编号向下取整到 4096 的倍数做目录前缀。这条命名规则让「从文件名恢复编号」成为可能，排障时不用打开 manifest 也能大致判断片段的先后。

### 第七步：变体一致性在读取时兜底

`scrub_fragment_identifier_uniformity(manifest_name, fragments)` 用第一个片段的变体作基准，逐个检查其余片段，不一致就报 `contains mixed FragmentIdentifier variants`。它同时被 `Manifest::scrub` 与 `Snapshot::scrub` 调用。混装之所以危险，是因为排序规则不同：SeqNo 比 `u64`，Uuid 比字节序，混在一起「按序拼接」就没有统一定义。空列表直接通过。这一检查放在读取侧而非写入侧，是因为清单可能被多个版本的 writer 写过，读取时统一把关更稳妥。

### 第八步：编号耗尽与位点耗尽的边界

`assign_timestamp` 有两处返回 `None`：编号的 `successor()` 为 `None`（到 `u64::MAX`），或位点不小于 `u64::MAX`。两者都是「日志满了」的信号，调用方必须停写。`FragmentSeqNo::ZERO = 0` 保留给「还没有片段」的场景，`BEGIN = 1` 是第一条有效编号。生成快照时的「保留末片段」规则正是为了避免低流量日志把所有片段折走后 `next_fragment_seq_no()` 只能回退到 ZERO，导致后续写入从头开始编号而与旧片段冲突。

## 一次操作里数据怎么变

一次带 1000 条记录的追加，从占号到可查，字段变化如下。

1. **占号**：`assign_timestamp(1000)` 在 staging 锁里读 `next_log_position = offset 41`、`next_seq_no_to_assign = 7`，返回 `(SeqNo(7), LogPosition(41))`，然后把位点推到 1041、编号推到 8。
2. **上传**：`upload_parquet` 把 1000 条记录写成 `log/Bucket=0000000000000000/FragmentSeqNo=0000000000000007.parquet`（7 的桶是 0），返回路径、字节数与 setsum。
3. **发布**：`publish_fragment` 收到 `required_fragment_start = LogPosition(41)`，与占号位点一致，构造 `Fragment { path, seq_no: SeqNo(7), start: 41, limit: 1041, num_bytes, setsum }` 排进后台应用。
4. **应用**：`apply_fragment` 把 setsum 累加、字节数加到 `acc_bytes`、片段 push 进清单；`can_apply_fragment` 确认 7 等于 `next_fragment_seq_no()` 且 `41 < 1041`。
5. **争用**：若另一个 writer 已经把位点 41 用在别的片段上，`publish_fragment` 返回 `LogContentionRetry`，`handle_errors_and_contention` 关掉 epoch 重试，最多三次。
6. **可查**：`scan_from_manifest(from=LogPosition(500))` 发现 `start=41 <= 500 < limit=1041`，命中该片段；`read_parquet` 按路径拉文件。

整个过程里，「编号 7」这个数字从占号开始就没变过：它先出现在位点对里，再出现在文件路径里，最后出现在 `Fragment.seq_no` 里。三处一致，才让「写入顺序等于编号顺序」不只是口号。

把争用那一步再拆开看，能看清位点校验到底防住了什么。假设 writer A 占到了 `(SeqNo(7), LogPosition(41))`，但上传 parquet 花了较长时间；这期间 writer B 也写了一批，占到了 `(SeqNo(8), LogPosition(1041))` 并先把它的片段发布进 manifest。此时 A 再调 `publish_fragment`，`required_fragment_start = 41` 与 A 占号时的位点一致，但 manifest 里已经有一段覆盖 `[41, ...)` 的片段了吗？不一定——B 的起点是 1041，不覆盖 41，所以 A 其实仍可发布。真正会被拒的情形是：另一个 writer 用同样的位点 41 发布了片段（比如 A 自己重开 writer 后又从 41 开始占号）。这时 `publish_fragment` 发现位点对不上，就返回 `LogContentionRetry`。换句话说，这道校验防的不是「编号跳跃」，而是「同一个位点被发布两次」——编号可以因为争用而跳过（7 失败后重试可能拿到 8），但位点绝不能重叠。编号的接续性则由 `can_apply_fragment` 在清单侧把关，两道检查各管一条轴。

还有一处容易被忽略的细节：`staging.next_seq_no_to_assign` 在 `assign_timestamp` 里就已经推进，即使这次上传最终失败、片段从未发布，编号也已经被消耗掉。所以 manifest 里的编号可能出现空洞（例如 7 失败、8 成功，`next_fragment_seq_no()` 期望的下一个是 9）。这不是 bug——`can_apply_fragment` 只检查新片段的编号是否等于「当前最大编号的下一个」，不要求绝对连续。空洞是乐观并发的正常产物，位点才是不能重叠的稀缺资源。

### 从编号回到路径的排障捷径

因为编号写进了文件名，`parse_fragment_path` 让排障多了一条不依赖 manifest 的捷径。你在对象存储里看到一个片段路径，不必加载清单就能反解出它的编号与变体；把一批路径按文件名排序，SeqNo 变体下这个顺序与编号顺序一致（固定 16 位补零的十六进制），于是能快速看出哪一段缺失、哪一段重复。Uuid 变体下文件名按 UUID 字节序排列，UUIDv7 的时间前缀让这个顺序近似创建时间序——这正是它虽然失去 `successor()` 仍可用的原因。两条路径的排序语义不同，但都支持「从文件名恢复顺序」这件事。

## 关键取舍

**占号 + 位点校验 vs 先写后编号。** 前者把顺序变成构造期不变量，代价是发布时发现争用要重试；后者实现简单，但读取侧要重排。wal3 选前者，因为对象存储上传昂贵，宁可在上传后丢弃一次也要保证拼出来的日志有序。

**递增编号 vs UUIDv7。** SeqNo 支持 `successor()` 与范围 GC，但需要 writer 之间协调占号；UUIDv7 无协调、天然按时间排序，但失去范围删除、需要宽限期保护在途片段。两条路径对应「集中分配」与「去中心生成」两种部署形态。

**出错时关 epoch vs 原地重试。** `handle_errors_and_contention` 遇到争用会 `shutdown_epoch`，让整个 writer 重建，而不是只重试当前批次。原因是争用意味着 writer 持有的清单视图已经陈旧，继续用它只会重复冲突；重建让它重新加载最新清单。代价是一次争用就要重新打开 writer，比单纯重发 RPC 贵。

**Read 时校验变体一致性 vs Write 时校验。** 放在 `scrub` 里让所有版本的 writer 产出的清单都过同一道关，代价是损坏要到读取时才暴露。考虑到 wal3 的写入路径已经有 `can_apply_fragment`，这是「入口轻、出口严」的分工。

## 边界与常见误解

**误解一：以为 `FragmentSeqNo` 是位点。** 它是片段编号，从 1 开始每次加一；位点 `LogPosition.offset` 按记录数跳跃。路径里的 `FragmentSeqNo=0007` 是编号，不是 offset 7。

**误解二：以为 `FragmentUuid::successor()` 和 `FragmentIdentifier::Uuid` 的 `successor()` 一样。** 前者对 UUID 加一返回 `Some`，后者对 Uuid 变体恒返回 `None`。片段标识符层面不支持范围操作，底层 UUID 类型仍可递增。

**误解三：以为上传成功就能查到。** 还要经过 `publish_fragment` 把 `Fragment` 写进 manifest 并应用成功；`scan_from_manifest` 只认清单里的片段。上传后、发布前的文件对读方不存在。

**误解四：以为 `required_fragment_start` 是可选优化。** 它是并发正确性的核心：占号到发布之间可能被别的 writer 插入位点，没有这道比较就可能写出两条起点相同的片段。

**误解五：以为 `Bucket=` 前缀是为了加速读取。** 源码注释明说这个理由在 2018 年后已不成立，格式只是为兼容保留。不要把它当成仍在生效的优化去解释性能。

**误解六：以为编号可以无限增长。** `successor()` 在 `u64::MAX` 返回 `None`，`assign_timestamp` 随即拒绝写入。编号耗尽是硬边界，不是会自动回绕的计数器。

**误解七：以为编号出现空洞就是数据损坏。** 不是。`assign_timestamp` 在占号时就推进了 `next_seq_no_to_assign`，上传失败的批次会消耗编号却不发布片段，所以清单里可能出现 7 失败、8 成功的空洞。`can_apply_fragment` 只要求新片段编号等于当前最大编号的 successor，不要求绝对连续。

**误解八：以为 `required_fragment_start` 防的是编号跳跃。** 它防的是同一位点被发布两次。编号可以因争用跳过，但位点不能重叠。两道检查各管一条轴：位点靠 `required_fragment_start`，编号靠 `can_apply_fragment`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/wal3/src/lib.rs` | `Fragment` / `FragmentSeqNo` / `FragmentUuid` / `FragmentIdentifier` | 三种强类型与不可变分片结构 |
| `rust/wal3/src/lib.rs` | `unprefixed_fragment_path` / `parse_fragment_path` | 路径命名与从文件名反解编号 |
| `rust/wal3/src/manifest.rs` | `can_apply_fragment` / `next_fragment_seq_no` | 编号接续校验与下一个编号 |
| `rust/wal3/src/manifest.rs` | `scrub_fragment_identifier_uniformity` | 读取时拒绝变体混装 |
| `rust/wal3/src/interfaces/s3/manifest_manager.rs` | `assign_timestamp` / `publish_fragment` | 占号与位点校验发布 |
| `rust/wal3/src/writer.rs` | `append_batch_internal` / `handle_errors_and_contention` / `ensure_open` | 上传后发布、三次争用重试与 epoch 重建 |
| `rust/wal3/src/interfaces/batch_manager.rs` | `count_compatible_required_fragment_starts` | 按位点把待上传工作分组 |

## 参考

- [Chroma 官方源码仓库](https://github.com/chroma-core/chroma)：`rust/wal3/src/lib.rs` 与 `manifest.rs` 中 Fragment、FragmentSeqNo、FragmentUuid 的定义，本页符号出处。
- [UUIDv7 规范（RFC 9562）](https://www.rfc-editor.org/rfc/rfc9562.html)：UUIDv7 的时间戳编码与字节序排序语义。
- [Chroma 官方文档：分布式部署](https://docs.trychroma.com/)：对象存储日志与多 writer 争用处理的背景。

## 与主核 / AI 的关系

主核的 WAL 用单调递增的 LSN 表达写入顺序，Chroma 用 `FragmentSeqNo` 在对象存储上做同样的事，但把「编号分配」提前到写入之前并用位点校验兜底。对照这一页，五条工程启示：

1. **顺序要在构造期建立，不要在读取期修复。** 占号与位点同锁推进，让顺序成为不变量。给 agent 设计并发写入时，先问「顺序是谁保证的」，别指望事后重排。
2. **强类型编号能挡住一整类混淆。** `FragmentSeqNo` 是私有字段的 `u64` 封装，不能当位点用。给 agent 的接口里，语义不同的整数应当是不同类型。
3. **冲突处理要包含状态重建。** 争用后关 epoch 重建 writer，而不是原地重试陈旧视图。agent 遇到乐观并发失败时，也要重新读最新状态而不是复用旧快照。
4. **格式里的历史决策要标注。** `Bucket=` 前缀的注释说明优化理由已失效。给 agent 的文档里，遗留设计要写清「当初为什么、现在还算不算」。
5. **两种编号路径要显式互斥。** SeqNo 与 Uuid 各有适用部署，混用会破坏排序定义；`scrub` 在读取侧统一把关。给 agent 的可配置系统，互斥选项要有强制校验，不能靠约定。
