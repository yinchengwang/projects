---
project: qdrant
feature: overwrite-payload
title: Payload 整份覆盖：OverwritePayload 换全文、不合并旧字段
page_type: feature
schema_version: 2
refs:
  - path: lib/shard/src/update/payload.rs
    symbols: [overwrite_payload, overwrite_payload_by_filter, PAYLOAD_OP_BATCH_SIZE]
  - path: lib/segment/src/segment/entry.rs
    symbols: [set_full_payload, handle_point_mutate]
  - path: lib/segment/src/index/struct_payload_index/payload_index.rs
    symbols: [overwrite_payload, update_index]
  - path: lib/segment/src/payload_storage/payload_storage_impl.rs
    symbols: [overwrite, set]
  - path: lib/shard/src/segment_holder/mod.rs
    symbols: [apply_points_with_conditional_move, bump_max_segment_version_overwrite]
  - path: src/common/update.rs
    symbols: [do_overwrite_payload, OverwritePayload]
---

# Payload 整份覆盖：OverwritePayload 换全文、不合并旧字段

## 先讲个场景

你有一个文档集合，每点存的是「当前版本」的元数据：`{"title": "设计稿 v2", "author": "alice", "status": "review", "tags": ["draft"]}`。文档定稿后，你希望这个点的 payload 精确变成 `{"title": "设计稿 v2", "author": "alice", "status": "published"}`——`status` 改了，`tags` 要彻底消失。

如果你用 `SetPayload` 提交 `{"status": "published"}`，`merge_map` 只会覆盖同名键，`tags` 因为没被显式删掉会**留在那里**。你还得再补一次 `DeletePayload` 才能删它——两次操作、两次 WAL 记录、两次段更新。`OverwritePayload` 就是为这种「我手里有完整的新 payload，不要旧字段」的场景准备的：一次提交把整份 map 换成新值，没出现在新 payload 里的字段全部丢弃。它把「更新一个字段」和「重填整份元数据」拆成两条独立接口，调用方按意图选，而不是靠一个布尔参数在内部切换语义。

这里有个容易混淆的边界：它只换 payload，**不换向量**。如果你连向量一起要换，那应该走 `UpsertPoints` 整点写。这一页从 `do_overwrite_payload` 拆到段内的 `set_full_payload`，再一路拆到 payload 存储的 `overwrite` 与字段索引的 `update_index`，讲清整份覆盖的语义落点、索引如何跟着全文重算，以及它和 Set 混用时字段保留行为的差异。

## 一句话职责

`OverwritePayload` 经 `do_overwrite_payload` 转成 `PayloadOps::OverwritePayload(SetPayloadOp)` 且强制 `key: None`，shard 层 `overwrite_payload` 按 `PAYLOAD_OP_BATCH_SIZE`（32）个点一批交给段内 `set_full_payload`；段内先按 id 定位行号，再由 `handle_point_mutate` 选路，调用 `StructPayloadIndex::overwrite_payload`——payload 存储走 `overwrite`（直接 put 新值、不做 merge），每个字段索引都按新全文重新取值并 `update_index`，向量文件完全不动。

## 机制是什么

### 整份覆盖的语义落点：overwrite 而不是 merge

`PayloadStorageImpl` 对「写整份」和「合并」提供了两个独立方法。`overwrite` 只有一句 `self.storage.put_value(point_id, payload, ...)`——把提交的那份 payload 直接写进行号对应的槽，旧值不读、不合。`set` 则先 `get_value::<Random>(point_id)` 读回旧值，`point_payload.merge(payload)` 之后才 `put_value` 写回；`None`（点还没有 payload）时直接写新值。

这两个方法的差别就是 Overwrite 与 Set 的全部语义分界：

| 维度 | OverwritePayload | SetPayload |
|---|---|---|
| 存储方法 | `overwrite` → 直接 `put_value` | `set` → 读旧值 → `merge` → 写回 |
| 旧字段 | 全部丢弃 | 全部保留 |
| key 参数 | 强制 None，忽略 | 可为 Some(JsonPath)，按路径合并 |
| 写入次数 | 一次 put | 一次 get + 一次 put |
| 索引刷新范围 | 所有字段索引都按新全文重算 | 只刷新受本次写入影响的索引 |

`do_overwrite_payload` 在构造 operation 时写死 `key: None`，源码注释直接写「overwrite operation doesn't support payload selector」。gRPC 层 `overwrite_payload` 也同样把 `key` 置 `None`。所以整份覆盖与「带 key 的路径写入」是互斥的——你不可能只对 payload 的一个子树做整份替换，那叫 Set。

### 一次 put：为什么不需要读旧值

`overwrite` 不读旧值，所以它天然幂等：同一个 payload 写两次，结果完全一样。相比之下 `set` 必须先读——因为要合并，读到的旧值参与计算。这也带来一个性能差异：整份覆盖省掉了一次 payload 读，对存储在大 mmap 文件里的冷点尤其明显。

但省掉读也意味着**无法做字段级判定**：既然旧值不入内存，就没法知道哪些字段被改动、哪些索引可以跳过。`StructPayloadIndex::overwrite_payload` 的处理方式是干脆遍历 `field_indexes` 的全部字段、全部索引，用新 payload 逐一对 `get_value(index.input_path(field))`，再调 `update_index`。这是 O(字段数 × 索引数) 的全量刷新，但每次只刷一个点的条目——与 Set 的「判定后局部刷新」形成对照。

### 索引如何跟着全文重算

`StructPayloadIndex::overwrite_payload` 的顺序是：

1. `self.payload.borrow_mut().overwrite(point_id, payload)?` —— 整份换掉存储。
2. 遍历 `self.field_indexes` 的每个 `(field, field_index)`、每个 `index`。
3. `payload.get_value(index.input_path(field))` 用**提交的 payload** 取值——不是回读，因为整份覆盖后存储与提交完全一致，回读是多余的。
4. `update_index(index, point_id, &values)`：值空就 `remove_point`，非空就 `add_point`。

这里没有 `is_affected_by_value_set` 之类的判定，也没有回读。原因是覆盖的语义决定了「所有字段都可能变」：提交里没有 `tags`，那 `tags` 索引里这个点必须被摘掉；提交里 `status` 变了，`status` 索引必须重新登记。全量遍历是唯一安全的做法，而且因为 `update_index` 自己处理空值摘除，不存在的字段自然被清掉——不需要写一条单独的「删除缺失字段索引」逻辑。

注意「先改存储、再刷索引」的顺序与 Delete 相同、与 Clear 相反。覆盖需要提交的 payload 作为索引输入，而它本来就在手上，所以先写存储没有问题；读者被段写锁挡住，看不到索引与存储不一致的中间态。

### 向量本体与 Upsert 的边界

整份覆盖全程不碰 `vector_data`：段内 `set_full_payload` 的闭包只调 `payload_index.borrow_mut().overwrite_payload(...)`，写时复制路径的 `snapshot_mutate` 闭包也只改 payload 快照，向量字节原样带到新行号。所以「向量不动」是结构性的，不是约定。

要连向量一起换必须走 `UpsertPoints`：`upsert_points` → `apply_points_with_conditional_replace` → `upsert_moved_point`，那条路会重写向量、重算向量索引。两条路的边界很清楚：**只换元数据用 OverwritePayload，换点本身用 Upsert**。

### 它不解决什么

- **不换向量、不重建 HNSW 图**。这是整份覆盖最容易误用的地方。
- **不创建点**。`set_full_payload` 在定位不到内部行号时返回 `OperationError::PointIdError { missed_point_id }`，覆盖从不新建点。
- **不支持 key 路径**。API 层强制 `key: None`，带 key 的语义属于 SetPayload。
- **不做字段级索引判定**。它对所有字段索引都做摘点重加，哪怕字段值没变——这是整份覆盖的固有成本。

### 上下游是谁

- **上游**：gRPC / REST 的 `SetPayloadPoints` 经 `overwrite_payload` / `do_overwrite_payload` 转成 `PayloadOps::OverwritePayload(SetPayloadOp)`，depth 校验 `JsonPath::check_new_payload_depth(None, ...)` 在写 WAL 之前拦下嵌套过深的 payload。
- **分片**：`lib/collection/src/operations/payload_ops.rs` 的 `split_by_shard` 按 id 分片，filter 形式广播。
- **本地执行**：`lib/shard/src/update/mod.rs` 分派到 `overwrite_payload` / `overwrite_payload_by_filter`。
- **下游**：`StructPayloadIndex::overwrite_payload` → `PayloadStorage::overwrite` + 各 `FieldIndex` 的 `remove_point` / `add_point`，最终由 `flusher` 落盘。

<figure class="wiki-viz" data-viz="qdrant-overwrite-sequence" data-kind="sequence-diagram" data-title="OverwritePayload 下发到段内的时序：payload 存储整份顶替、向量文件完全不动"></figure>

## 数据结构长什么样

### OverwritePayload 复用的 SetPayloadOp

`PayloadOps::OverwritePayload(SetPayloadOp)` 与 `SetPayload(SetPayloadOp)` 用的是同一个结构：`payload`、`points: Option<Vec<PointIdType>>`、`filter: Option<Filter>`、`key: Option<JsonPath>`。区别不在结构，而在入口处理：`do_overwrite_payload` 把 `key` 解构后丢弃（`key: _`），重建 operation 时写 `key: None`。所以同一个 `SetPayloadOp` 结构承载了两种语义，真正的分派点在 `PayloadOps` 的枚举变体上。

### payload 存储的两种写入原语

`PayloadStorage` trait 里 `overwrite`、`set`、`set_by_key`、`delete`、`clear` 并列。`PayloadStorageImpl<S>` 的实现有一层值得注意的分工：

- `overwrite`：`storage.put_value(point_id, payload, HwMetric::PayloadIoWrite)`。
- `set`：`get_value::<Random>(...)` → `merge` → `put_value`，两次 I/O 带硬件计量。
- `set_by_key`：同样先读，再 `merge_by_key`，点没有 payload 时从一个空的 `Payload::default()` 起手。

`HwMetric::PayloadIoRead` / `PayloadIoWrite` 让写入的 I/O 成本进入遥测——整份覆盖只有写、Set 有读写两次，这个差异在指标上是可见的。

### `input_path` 与全量索引刷新

`FieldIndex` 的 `input_path(field)` 把一个字段的索引映射到它实际读的 payload 路径（例如嵌套索引读的是 `a.b` 而不是 `a`）。`overwrite_payload` 对每个索调用它再 `get_value`，这样全文里嵌套字段的新值也能被正确登记。多个索引可能读同一个路径（数值 + null），各自独立 `update_index`。

`update_index` 是三种 payload 写操作共用的收尾：值切片空就 `index.remove_point(point_id)`，非空就 `index.add_point(point_id, field_value)`。整个字段索引表的更新都压缩在这一个函数里——覆盖路径的特殊之处只在「对所有索引都调它」，而不是调用方式本身。

### 段内入口与写时复制

`entry.rs` 的 `set_full_payload` 和另外三个 payload 入口同构：先 `internal_id_with_behavior(point_id, DeferredBehavior::WithDeferred)` 定位，再 `handle_point_mutate`。原地闭包调 `payload_index.borrow_mut().overwrite_payload(internal_id, full_payload)` 并 `version_tracker.set_payload(Some(op_num))`；快照闭包是 `*snapshot_payload = full_payload.clone()`——**直接赋值**，不是 merge。这一行是写时复制路径上「整份覆盖」语义的落点：无论快照里旧 payload 是什么，赋完值后只剩新的一份。

`handle_point_mutate` 按 `is_append_only()` 选路：普通段原地写；纯追加段走 `clone_and_mutate_point`，把新 payload 写到新行号、`set_link` 重指并把旧行号 tombstone。两条路的向量都不被改写——快照里的向量字节原样搬到新行，只为保持行对齐。

### 与 Set / Delete / Clear 共用一套段入口骨架

`entry.rs` 里四个 payload 方法（`set_full_payload`、`set_payload`、`delete_payload`、`clear_payload`）结构同构：同样的行号定位、同样的 `handle_point_mutate` 封装、同样的版本检查。它们的差异只在两个闭包：覆盖的原地闭包整份 `overwrite`，快照闭包直接赋值；Set 的闭包做 merge；Delete 的闭包按 key 摘值；Clear 的闭包倒空 map。把「定位 + 版本 + 原地/写时复制分流 + 盖章」抽成公共封装后，每种操作只需描述自己那份 map 怎么变——这既减少了重复代码，也保证四种操作在版本记账、deferred 点处理、失败态恢复上完全一致。

### 零命中与失败态

和 Set / Delete 一样，覆盖在整批零命中时调 `bump_max_segment_version_overwrite(op_num)`，用 `fetch_max` 把操作号推上去让 WAL 确认，避免重启时反复重放一次「找不到任何点」的覆盖。段处于失败态且上次失败版本更旧时，`handle_point_version_and_failure` 会报「未从上一次错误恢复」，而不是静默跳过——这保证了覆盖这条会丢弃旧字段的操作绝不会在半恢复状态下执行。

<figure class="wiki-viz" data-viz="qdrant-overwrite-vs-set" data-kind="state-diff" data-title="OverwritePayload 与 SetPayload 混用时的字段保留差异"></figure>

## 怎么实现的

### 第一步：入口转换与 depth 校验

`overwrite_payload`（tonic 层）解构 `SetPayloadPoints`，用 `extract_points_selector` 拆出 points 与 filter，构造 `collection::operations::payload_ops::SetPayload` 并把 `key` 写死为 `None`。`do_overwrite_payload`（common 层）再调 `JsonPath::check_new_payload_depth(None, &payload.0)`，嵌套过深就在写 WAL 之前拒绝——这是覆盖路径独有的前置校验，防止写入一份读不回来的深结构。

### 第二步：转成 PayloadOps 变体

校验通过后构造 `CollectionUpdateOperations::PayloadOperation(PayloadOps::OverwritePayload(SetPayloadOp { payload, points, filter, key: None }))`，然后走统一的 `update(...)` 提交。变体本身决定后续分派：同一个 `SetPayloadOp` 若包在 `SetPayload` 里就走合并，包在 `OverwritePayload` 里就走覆盖。

### 第三步：分片与批循环

`split_by_shard` 按 id 分到各 shard，filter 形式广播。`overwrite_payload` 按 32 点一批循环，原地闭包 `write_segment.set_full_payload(op_num, id, payload)`，快照闭包 `*old_payload = payload.clone()`。批末 `check_unprocessed_points(batch, &updated_points)` 核对未命中 id；整批零命中时 `bump_max_segment_version_overwrite(op_num)` 推版本让 WAL 确认。

### 第四步：段内定位与版本检查

`set_full_payload` 用 `internal_id_with_behavior(..., WithDeferred)` 定位行号，找不到报 `PointIdError`。`handle_point_mutate` 再包 `handle_point_version_and_failure`：旧操作号跳过，段失败态报错。这层保证 WAL 回放重复执行同一条覆盖时不会重复刷索引。

### 第五步：payload 存储整份写入

原地路径的闭包调 `StructPayloadIndex::overwrite_payload`，它第一句是 `self.payload.borrow_mut().overwrite(point_id, payload)`。`PayloadStorageImpl::overwrite` 直接 `put_value`——不读旧值、不 merge。这是「整份换掉」的物理动作；旧 payload 里那些不在新提交中的键，在这一刻就从存储里消失了。

### 第六步：全量索引刷新

存储写完后遍历全部 `field_indexes`，对每个索引取 `payload.get_value(index.input_path(field))` 再 `update_index`。提交的 payload 就是新全文，不需要回读。新 payload 里没有的字段取值为空，`update_index` 就 `remove_point`——旧索引条目被自然清掉；新字段有值就 `add_point` 登记。所有字段、所有索引都被访问一遍，这是覆盖相比 Set 多付出的成本。

### 第七步：版本戳与落盘

`entry.rs` 的闭包写 `version_tracker.set_payload(Some(op_num))`；写时复制路径由 `clone_and_mutate_point` 在写整点后统一盖章。`flusher` 在段 flush 时把每个字段索引的 flusher 与 payload 存储 flusher 一起落盘——与 Set / Delete / Clear 共用同一套持久化纪律。

<figure class="wiki-viz" data-viz="qdrant-overwrite-shard-fork" data-kind="flow-chart" data-title="整份覆盖按点 id 分片下发与缺点的分叉判定：不存在的点跳过、存在的点整份替换"></figure>

## 一次操作里数据怎么变

拿 `id=42`（内部行号 7）的文档点看一次完整覆盖。旧 payload 是 `{"title":"设计稿 v2","author":"alice","status":"review","tags":["draft"]}`，新提交是 `{"title":"设计稿 v2","author":"alice","status":"published"}`。

| 步 | 动作 | payload 存储 | status 索引 | tags 索引 | 向量 |
|---|---|---|---|---|---|
| 0 | 覆盖前 | 四字段，status=review | 42 → review | 42 → draft | 不变 |
| 1 | 定位行号 7、版本检查通过 | 未改 | 42 → review | 42 → draft | 不变 |
| 2 | `overwrite` 直接 put | 三字段，status=published，tags 没了 | 42 → review | 42 → draft | 不变 |
| 3 | 遍历索引：`status` 取值 published | — | 摘 42 → 加 42→published | 42 → draft | 不变 |
| 4 | 遍历索引：`tags` 取值为空 | — | — | 摘掉 42 | 不变 |
| 5 | `set_payload(Some(op_num))`、等待 flush | 版本戳更新 | 已对齐 | 已清空该点条目 | 不变 |

关键点在第 2 步与第 4 步：`tags` 不是被某条 `DeletePayload` 单独删掉的，而是因为新全文里没有它、`update_index` 取到空值顺手 `remove_point`。整份覆盖的「不合并旧字段」不是靠一条删除指令实现，而是靠「用新全文重算所有索引」自然达成的。

如果把同一个新 payload 通过 `SetPayload` 提交，结果会不同：`set` 读回旧值再 `merge`，`status` 覆盖成 published，但 `tags` 因为不在提交里被保留；索引判定只刷新 `status`，`tags` 索引不动。两种操作的最终数据差异就在这一处——**选哪种更新，先看你要不要保留旧元数据**。

版本戳只记「payload 被改过」，不区分是覆盖还是合并。所以从 flush 与部分快照角度看，Overwrite 与 Set 完全一样：payload 存储文件变了就重传整份。差异只发生在写入那一刻的语义与索引刷新范围上。

再补一个容易忽略的时序细节。覆盖路径「先写存储、再刷索引」之所以安全，是因为它的索引输入就是调用方手上的新全文——不需要读回存储。`StructPayloadIndex::overwrite_payload` 用提交的 `payload` 直接 `get_value`，写完存储后索引与存储天然一致。这与 Delete 路径相同（也是先改存储再刷新）、与 Clear 路径相反（先摘索引再倒空存储）——三种顺序都由「索引更新需要的数据从哪来」决定，而不是随意排的。

最后看写时复制段上的表现。纯追加段走 `clone_and_mutate_point`：先快照旧行的向量字节与 payload，闭包把 payload 换成新的一份，再把整点写到新行号、旧行号 tombstone。这里向量字节虽然被「搬运」了一次，但内容完全没变——搬运只是为了让新 payload 有行可放。所以「向量不动」在写时复制路径上也要按内容理解：字节被复制了，但没有任何一个向量值被覆盖或重新编码。

## 关键取舍

### 一次 put 换掉读-改-写

`overwrite` 不读旧值，省掉一次 payload I/O，并且天然幂等。代价是无法做字段级判定——所有索引都要刷新。qdrant 选择让「整份覆盖」走一条独立的存储原语，而不是复用 `set` 再加一个「删掉未提交字段」的步骤，这样语义更干脆：你给什么就存什么。

### 全量索引刷新换简单正确性

覆盖路径没有 `is_affected_by_value_set` 那种路径判定，因为旧值根本没读进来，无从判定。用「所有索引都按新全文取值」换掉一套复杂的差异计算，`update_index` 的空值摘除又把「字段消失」的情况一并覆盖。这是用一点多余的计算换代码路径的统一。

### 只换 payload，不换向量

整份覆盖刻意不碰向量，让「改元数据」保持为点级小操作。代价是调用方必须自己判断：要换向量就走 Upsert，别指望 Overwrite 代劳。把两条路分开反而让各自的语义更可预测——Overwrite 永远不动向量，Upsert 永远整点替换。

### depth 校验前置

`check_new_payload_depth` 在写 WAL 之前跑。写得进去但读不回来的 payload 是最糟的一类数据损坏，宁可在入口多一次遍历也要挡住。

## 边界与常见误解

**误解一：以为 OverwritePayload 会重写向量。** 它只换 payload，向量与 HNSW 图完全不动。要连向量一起换必须走 `UpsertPoints` 整点写。

**误解二：以为它和 SetPayload 一样会合并旧字段。** 不会。`overwrite` 直接 `put_value`，新 payload 里没有的字段全部丢弃；`set` 才先读旧值再 `merge`。

**误解三：以为带 key 的写入也能整份覆盖。** API 层强制 `key: None`——overwrite 不支持 payload selector。要按路径写只能走 SetPayload。

**误解四：以为不存在的点会被新建。** `set_full_payload` 定位不到行号就报 `PointIdError`，覆盖从不创建点。整批零命中走 `bump_max_segment_version_overwrite` 让 WAL 确认，不报错。

**误解五：以为索引只刷新改动过的字段。** 覆盖路径遍历所有字段的所有索引，用新全文取值再 `update_index`。没出现在新 payload 里的字段取值为空，由 `remove_point` 摘掉旧条目。

**误解六：以为覆盖与 Set 混用时字段会累积保留。** 顺序不同结果不同：先 Set 再 Overwrite，最终只剩 Overwrite 提交的那份；先 Overwrite 再 Set，则在覆盖后的全文上合并 Set 的字段。把 Overwrite 当「最后一次清空重填」用才是正确心智模型。

**误解七：以为整份覆盖省掉读旧值就能跳过索引更新。** 恰恰相反——因为旧值没读进来，无法判定哪些字段变了，覆盖路径只能对所有字段的所有索引做 `update_index`。省掉的是一次 payload I/O，付出的是全量索引刷新。

**误解八：以为写时复制路径上的向量搬运等于改了向量。** `clone_and_mutate_point` 会把向量字节原样搬到新行号只为保持行对齐，向量值一个都没变。要真正换向量必须走 Upsert 那条整点替换路径。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/common/update.rs` | `do_overwrite_payload` | depth 校验、构造 `OverwritePayload` 变体、强制 key=None |
| `lib/shard/src/update/payload.rs` | `overwrite_payload` / `overwrite_payload_by_filter` | 32 点一批的覆盖循环与两条闭包 |
| `lib/segment/src/segment/entry.rs` | `set_full_payload` | 行号定位、`handle_point_mutate` 分派、快照直接赋值 |
| `lib/segment/src/index/struct_payload_index/payload_index.rs` | `overwrite_payload` / `update_index` | 全量索引刷新与空值摘点 |
| `lib/segment/src/payload_storage/payload_storage_impl.rs` | `overwrite` / `set` | 直接 put 与读-合并-写两种原语的语义分界 |
| `lib/shard/src/segment_holder/mod.rs` | `apply_points_with_conditional_move` / `bump_max_segment_version_overwrite` | 原地/写时复制分流与空操作确认 |

## 参考

- [Qdrant 官方文档：Payload](https://qdrant.tech/documentation/concepts/payload/)：SetPayload 与 OverwritePayload 的用户级语义对照。
- [Qdrant 官方仓库](https://github.com/qdrant/qdrant)：`lib/shard/src/update/payload.rs`、`lib/segment/src/payload_storage/payload_storage_impl.rs` 与 `lib/segment/src/index/struct_payload_index/payload_index.rs` 的源码出处。
- [Qdrant 官方文档：Points API](https://qdrant.tech/documentation/concepts/points/)：整点 upsert 与 payload 更新的接口边界。

## 与主核 / AI 的关系

主核同样区分「字段合并」与「整份替换」，这里给出三点可借鉴的经验。

1. **把「给什么就存什么」做成独立原语。** `overwrite` 与 `set` 是两条存储方法、两个接口变体，调用方不必靠参数切换语义。接口的清晰分叉比一个布尔开关更难用错。
2. **没有旧值时如何判定增量。** 覆盖路径不读旧值，就用「全量重算」代替差异计算，并让 `update_index` 的空值摘除承担字段清理。删掉一类复杂度前，要先确认另一条路径能兜住它。
3. **校验放在写前，而不是读时。** depth 校验在 WAL 之前跑，避免把一份读不回来的数据落盘。对 agent 生成的数据写入路径，这类「入口即拒」的护栏比事后修复便宜得多。
