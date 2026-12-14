---
project: qdrant
feature: payload-clear
title: Payload 清除：DeletePayload 按名摘键、ClearPayload 清空与索引回收
page_type: feature
schema_version: 2
refs:
  - path: lib/shard/src/update/payload.rs
    symbols: [delete_payload, delete_payload_by_filter, clear_payload, clear_payload_by_filter, PAYLOAD_OP_BATCH_SIZE]
  - path: lib/segment/src/segment/entry.rs
    symbols: [delete_payload, clear_payload, handle_point_mutate]
  - path: lib/segment/src/index/struct_payload_index/payload_index.rs
    symbols: [delete_payload, clear_payload, update_index]
  - path: lib/segment/src/index/struct_payload_index/build.rs
    symbols: [clear_index_for_point]
  - path: lib/segment/src/types.rs
    symbols: [Payload, remove]
  - path: lib/segment/src/json_path/mod.rs
    symbols: [value_remove, is_affected_by_value_remove, compatible]
---

# Payload 清除：DeletePayload 按名摘键、ClearPayload 清空与索引回收

## 先讲个场景

你的商品集合里每个点都有 `{"price": 999, "color": "red", "discount": 0.8, "stock": {"a": 5, "b": 2}}`。业务规则变了：`discount` 这个促销字段要彻底下线，同时一批下架商品要抹掉全部元数据、只保留向量做相似召回。

第一种需求对应 `DeletePayload`：提交 `keys = ["discount"]`，只把这一个键从每个点的 payload 里摘掉，`price`、`color`、`stock` 留着。第二种需求对应 `ClearPayload`：提交点 id 列表，把整份 payload 换成空 map——不是删掉 `discount` 一个键，而是所有键一起清空，但**点本身仍在**，向量仍在，按 id 仍能 retrieve 到。

清除看起来是「删除字段」，实际比 `SetPayload` 的合并更需要注意索引：字段一旦从 payload 里消失，挂在它上面的字段索引条目也必须摘掉，否则 `price < 1000` 之类的过滤会命中一个已经不含 `price` 的点。更隐蔽的是，清空 payload 后「这个字段为空」本身变成一个可查询状态——null 索引会接管这些点。这一页把清除这条路从 `delete_payload` / `clear_payload` 拆到段内的索引回收，讲清按名删与全清的粒度差别、索引如何跟着走，以及为什么清除是点级的小操作。

## 一句话职责

`delete_payload` 按 `PAYLOAD_OP_BATCH_SIZE`（32）个点一批，对每个 key 调段内 `delete_payload`，段内先 `Payload::remove` 摘掉路径再按 `is_affected_by_value_remove` 判定哪些字段索引需要为该点重新取值；`clear_payload` 则先 `clear_index_for_point` 把该点从所有字段索引摘掉、再把 payload 换成 `Payload::default()`；两者都按点 id 经 `internal_id_with_behavior` 定位行号，向量本体一律不碰。

## 机制是什么

### 两种粒度：按名摘键与整份清空

`DeletePayloadOp` 带一个 `keys: Vec<PayloadKeyType>`，每个 key 是一个 `JsonPath`。`delete_payload` 的原地闭包对一批里的每个点、每个 key 调一次 `write_segment.delete_payload(op_num, id, key)`——注意是多次独立调用，一次删除多个键就是多次单键删除，返回 bool 用 `&=` 汇总。快照闭包则对每个 key 调 `payload.remove(key)`。

`ClearPayload` 没有 keys，它只带点 id 列表（`ClearPayload { points }`）或 filter（`ClearPayloadByFilter(Filter)`）。原地闭包是一句 `write_segment.clear_payload(op_num, id)`，快照闭包是 `payload.0.clear()`——直接把底层的 `Map<String, Value>` 清空。所以两种操作的语义差别非常干脆：一个是「从 map 里摘走指定的路径」，一个是「把 map 倒空」。

| 维度 | DeletePayload | ClearPayload |
|---|---|---|
| 选择器 | keys 列表 + points 或 filter | points 或 filter |
| 对 payload 的动作 | 每个 key 走 `value_remove` | `Map::clear()` 整份倒空 |
| 其他字段 | 保留 | 全部丢弃 |
| 索引动作 | 只对受影响索引重新取值 | 对所有索引 `remove_point` |
| 点是否保留 | 保留 | 保留 |
| 向量是否动 | 不动 | 不动 |

### 按路径删除：value_remove 的三种收尾

`Payload::remove` 转调 `JsonPath::value_remove`。它按路径 item 递归：中间层是 `Key` 就在对象 map 里往下走，是 `Index(i)` 就在数组里按下标走，是 `WildcardIndex` 就对数组每个元素递归。走到最后一段时，三种 item 的收尾不同：

- `Key(k)`：从对象 map 里 `remove(k)`，返回被摘掉的值。
- `Index(i)`：**不支持**。源码注释写明「Deleting array indices is not idempotent, so we don't support it」——按下标删会改变后续元素的位置，重放一次就删错元素，所以直接什么都不做。
- `WildcardIndex`：把整个数组 `std::mem::take` 出来作为返回值——即清空整个数组，而不是删某个元素。

这解释了为什么 `DeletePayload` 对「字段路径」是好用的、对「数组第几个元素」是无力的：路径语义按 JSON 结构定义，而不是按「值匹配」定义。想按值删数组元素得用 filter 选中点再整体操作，不是靠下标路径。

### 索引回收的两条不同路径

这是清除最核心的机制，两种操作走的是两条完全不同的代码路径。

`StructPayloadIndex::delete_payload` 先 `payload.borrow_mut().delete(point_id, key)` 拿到被删掉的值，然后遍历 `field_indexes`。对每个索引先 `input_path(field)` 得到它读的路径，再问 `is_affected_by_value_remove(key)`。这个方法内部只有一句 `path_to_remove.compatible(self)`——`compatible` 逐段比较两条路径，Key 要相等、Index 要相等、Wildcard 与 Index 互相兼容、类型不同则false。注释解释得很清楚：如果建了索引 `a.b`，那么删除 `a`、`a.b`、`a.b.c` 都不安全，都得算受影响。命中的索引会**回读**该点 payload（懒建 `updated_payload`），用新值调 `update_index`——值空就 `remove_point`，非空就 `add_point`。

`StructPayloadIndex::clear_payload` 则不判定、不回读、不问路径：直接 `clear_index_for_point(point_id)` 对该点**所有** `field_indexes` 的每个索引调 `remove_point`，然后才 `payload.borrow_mut().clear(point_id)`。顺序是先摘索引、再清存储——这样任何时刻都不会出现「payload 已空但索引还挂着旧值」的可观测态。这里的「全量摘除」是清空语义的直接后果：所有字段都没了，所有索引对该点的条目都该消失。

### null 索引与「空字段」的可查询性

`build.rs` 的 `field_builders` 给每个字段索引额外补一个 null 索引（`null_builder`），并用 `total_point_count` 播种。注释点明这是为了 `iter_falses()` 能返回 payload 里根本没这个值、以及被 `clear_payload` 清空后的点——对应 issue 8723。这段设计让清除后的状态不是「不可查询」，而是**翻转成另一种可查询状态**：原来按 `price > 500` 命中的点，清空后不再命中数值条件；但按 `IsEmpty(price)` 或 `IsNull(price)` 反而会命中，因为 null 索引把该点登记为「无值」。所以清除改变的是可检索面的形状，不是把点从检索里抹掉。

### 它不解决什么

- **不删点、不删向量**。`clear_payload` 之后点仍可 retrieve、仍可被向量搜索命中，只是没有 payload 过滤条件可用（除空值条件外）。
- **不删字段索引的定义**。摘掉的是「该点在索引里的条目」，不是 `field_indexes` 里这个字段的索引本身；索引定义要 `drop_index` 才会删。
- **不按下标删数组元素**。`value_remove` 明确不支持 `Index` 的非幂等删除；`WildcardIndex` 只做整体清空。
- **不特殊处理 filter 形式的删除**。`delete_payload_by_filter` / `clear_payload_by_filter` 先用 `points_by_filter` 求点集，然后复用按 id 的路径。

### 上下游是谁

- **上游**：`PayloadOps::DeletePayload` / `ClearPayload` / `ClearPayloadByFilter` 经 `split_by_shard` 分发——按 id 的分片，filter 形式 `to_all` 广播。
- **本地执行**：`lib/shard/src/update/mod.rs` 把三种操作分派到 `delete_payload`、`clear_payload` 及各自的 `_by_filter` 版本。
- **下游**：段内 `delete_payload` / `clear_payload` → `StructPayloadIndex` 的两个方法 → `Payload::remove` / `Map::clear` + 各 `FieldIndex` 的 `remove_point` / `add_point`，最后 `flusher` 落盘。

<figure class="wiki-viz" data-viz="qdrant-payload-clear-semantics" data-kind="matrix-grid" data-title="按名删字段与清空全部字段的语义矩阵：DeletePayload 摘指定键、ClearPayload 摘全部键"></figure>

## 数据结构长什么样

### DeletePayloadOp 与 ClearPayload 的形状

`DeletePayloadOp` 有 `keys: Vec<PayloadKeyType>`、`points: Option<Vec<PointIdType>>`、`filter: Option<Filter>`——与 `SetPayloadOp` 对称，只是把 `payload + key` 换成 `keys`。`SetPayloadShadow` / `DeletePayloadShadow` 的 `TryFrom` 实现保证 points 与 filter 至少有一个，否则报 `PointsSelectorValidationError`。

`ClearPayload { points }` 只带 id 列表；`ClearPayloadByFilter(Filter)` 只带 filter。`PayloadOps::point_ids` 对前者返回 `Some(points.clone())`，对后者返回 `None`——因为 filter 形式在运行前并不知道会命中哪些 id。

### Payload map 与它的三种写方法

`Payload(pub Map<String, Value>)` 的写方法分工清晰：`merge` 给 Set，`merge_by_key` 给带 key 的 Set，`remove` 给 Delete，`Payload::default()`（空 map）给 Clear，`overwrite` 给 Overwrite。清除这一页关心 `remove` 和空 map：前者沿 JsonPath 摘值，后者是整个 map 归零。

`value_remove` 返回的 `MultiValue<Value>` 是被摘掉的值集合——`delete_payload` 的返回值就是它，段内 entry point 把它透传出去。调用方可以据此知道「这次到底删掉了几个值」，不过 shard 层的批量循环只看返回 bool 汇总出的命中点数。

### 字段索引表与 null 索引补位

`StructPayloadIndex.field_indexes` 是 `AHashMap<PayloadKeyType, Vec<FieldIndex>>`。一个字段通常挂 2–3 个索引（例如数值索引 + 全文索引）再加一个 null 索引。`field_builders` 在 `build.rs` 里把 null 索引追加到 builder 列表，用 `total_point_count` 初始化，使 `iter_falses()` 覆盖从未写过该字段、以及被清空的点。

这个补位直接决定清除后的查询行为：清空 `price` 后，数值索引里该点被 `remove_point` 摘掉，而 null 索引知道这个行号存在但无值。`IsEmpty`/`IsNull` 条件正是通过 null 索引命中这些点的——不然清空 payload 就会让点从所有过滤里彻底消失，这并不符合「点还在、只是没元数据」的语义。

### entry.rs 四个 payload 方法的同构骨架

段内 `set_full_payload`、`set_payload`、`delete_payload`、`clear_payload` 四个方法的结构几乎逐字相同：先用 `internal_id_with_behavior(point_id, DeferredBehavior::WithDeferred)` 取行号，取不到就返回 `OperationError::PointIdError { missed_point_id }`；再调 `handle_point_mutate(op_num, point_id, internal_id, in_place, snapshot_mutate)`。区别只在两个闭包里做什么：删除的原地闭包调 `payload_index.borrow_mut().delete_payload(internal_id, key)`，清空调 `clear_payload(internal_id)`；快照闭包分别是 `payload.remove(key)` 与 `payload.0.clear()`。四个方法都在闭包末尾写 `version_tracker.set_payload(Some(op_num))`。这种同构不是冗余，而是把「定位 + 版本检查 + 原地/写时复制分流 + 盖章」这四件公用事抽成了一个封装，让每个 payload 操作只描述自己那一份 map 变化。

### 删除值的返回与批量计数

`StructPayloadIndex::delete_payload` 的返回值是被摘掉的 `Vec<Value>`，段入口透传出去。`shard` 层的批量循环并不关心具体删了哪些值，它只汇总每批的命中点数：原地闭包对每个 key 调一次段方法，用 `res &= ...` 累积布尔，只要有一个 key 的删除失败整批就算未完全处理，`check_unprocessed_points` 随后会找出未命中的 id 报错。清空则没有 key 循环，闭包一句 `clear_payload` 就够。两个函数末尾都有同一段 `total_* == 0` 判断：整批零命中时把操作号推给 `bump_max_segment_version_overwrite`，让 WAL 确认这条操作，避免重启重放时反复重算。

### SegmentHolder 的批处理与空操作确认

和 Set 一样，`delete_payload` / `clear_payload` 都按 32 一批走 `apply_points_with_conditional_move`，都在一批零命中时调 `bump_max_segment_version_overwrite(op_num)`。后者用 `fetch_max` 把操作号推上去，让 WAL 确认这条空操作——否则每次重启重放都要把「删一个不存在的字段」重新算一遍，启动会随空操作累积而变慢。`check_unprocessed_points` 在每批末核对未命中的 id，有就报 `PointIdError`。

<figure class="wiki-viz" data-viz="qdrant-payload-clear-filter-state" data-kind="state-diff" data-title="清除 payload 前后过滤命中集合的差异：旧字段条件落空、空值条件接管"></figure>

## 怎么实现的

### 第一步：分派与分片

`PayloadOps::DeletePayload` / `ClearPayload` / `ClearPayloadByFilter` 进入 collection 层。`split_by_shard` 对 `DeletePayloadOp` 看 points / filter：有 points 就按 id 分片，只有 filter 就 `to_all`，都空就 `to_none`；`ClearPayload { points }` 用 `split_iter_by_shard` 按 id 分，`ClearPayloadByFilter` 直接 `to_all`。本地 shard 再分派到 `delete_payload` / `clear_payload` 及 `_by_filter` 版本。

### 第二步：批循环与两条闭包

`delete_payload` 的 32 点批循环里，原地闭包对每个 key 调 `write_segment.delete_payload(op_num, id, key)` 并用 `&=` 汇总；快照闭包对每个 key 调 `payload.remove(key)`。`clear_payload` 的原地闭包是 `write_segment.clear_payload(op_num, id)`，快照闭包是 `payload.0.clear()`。两条路径语义一致：原地路径直接调段入口，写时复制路径在快照 payload 上做同样的 map 操作。

### 第三步：段内定位

`entry.rs` 的 `delete_payload` 与 `clear_payload` 结构一致：先用 `internal_id_with_behavior(point_id, DeferredBehavior::WithDeferred)` 取行号，取不到返回 `OperationError::PointIdError { missed_point_id }`；然后调 `handle_point_mutate`，由它按 `is_append_only()` 选原地写或 `clone_and_mutate_point` 写时复制。这层还套着版本检查，旧操作号直接跳过，保证 WAL 重放幂等。

### 第四步：按名删的索引判定

`StructPayloadIndex::delete_payload` 先删存储拿到被删值，再遍历 `field_indexes`。对每个索调用 `input_path(field)`，然后 `is_affected_by_value_remove(key)` —— 内部是 `path_to_remove.compatible(self)`，逐段比较两条路径。命中才懒回读该点 payload（`updated_payload` 用 `insert` 惰性建），取 `get_value(input_path)` 交给 `update_index`。所以删除一个字段时，只有路径与该字段相交的索引被刷新，兄弟字段的索引不碰。

### 第五步：清空的索引全量摘除

`StructPayloadIndex::clear_payload` 走另一条路：`clear_index_for_point(point_id)` 遍历所有字段的所有索引调 `remove_point`，然后 `payload.borrow_mut().clear(point_id)`。没有路径判定、没有回读——因为清空之后所有字段都没了，每个索引对该点的条目都该消失。顺序是先索引后存储，保证读者不会看到「payload 空了索引还挂着」。

### 第六步：版本戳与空操作

段入口的闭包在写完 payload 后调 `version_tracker.set_payload(Some(op_num))`，与 Set 共用同一套版本记账。一批零命中时 `bump_max_segment_version_overwrite` 推版本让 WAL 确认。之后 `flusher` 在段 flush 时把字段索引与 payload 存储的 flusher 一起落盘。

<figure class="wiki-viz" data-viz="qdrant-payload-clear-locate-path" data-kind="trace-path" data-title="清除操作按点 id 定位并改 payload 存储的轨迹：id_tracker 定位行号、索引与存储依次改写"></figure>

## 一次操作里数据怎么变

拿 `id=42`（内部行号 7）的两次清除分别看。先看 `DeletePayload` 删 `discount`：

| 步 | 动作 | payload map | discount 索引 | price 索引 | 向量 |
|---|---|---|---|---|---|
| 0 | 清除前 | 五字段齐全 | 42 → 0.8 | 42 → 999 | 不变 |
| 1 | `delete_payload(42, "discount")` 定位行号 7 | 未改 | 42 → 0.8 | 42 → 999 | 不变 |
| 2 | `value_remove` 摘掉 discount | 四字段，discount 没了 | 42 → 0.8 | 42 → 999 | 不变 |
| 3 | `is_affected_by_value_remove("discount")` | — | 命中 | 不命中 | 不变 |
| 4 | `update_index` | — | 摘掉 42 | 不碰 | 不变 |

再看 `ClearPayload` 清空同一个点：

| 步 | 动作 | payload map | 各字段索引 | null 索引 | 向量 |
|---|---|---|---|---|---|
| 0 | 清除前 | 五字段齐全 | 42 各字段有条目 | 42 记为有值 | 不变 |
| 1 | 定位行号 7 | 未改 | 同上 | 同上 | 不变 |
| 2 | `clear_index_for_point(42)` | 未改 | 所有索引 `remove_point(42)` | 42 翻为「无值」 | 不变 |
| 3 | `payload.borrow_mut().clear(42)` | 空 map | 已无 42 | 42 记为无值 | 不变 |
| 4 | 盖版本戳、等待 flush | 空 | — | — | 不变 |

两张表对照，最关键的差别在第 2–4 步：`DeletePayload` 是「判定后精修」——只动 `discount` 一个索引，而且是把该点从那个索引里摘掉（值空则 `remove_point`）；`ClearPayload` 是「无条件全摘」——对所有索引 `remove_point`，再倒空 map。两者都不碰向量。

清空后的检索面变化也值得单独说。原来 `price > 500` 命中 42；清空后数值索引里没有 42，这条过滤落空。但 null 索引把 42 记成「无值」，所以 `IsEmpty(price)` 会命中它。这就是「清除改变可检索面」的准确含义：不是从检索里删除点，而是把它从「有值集合」移到「空值集合」。

两张表的批次维度也不能忽略。32 个点一批的循环里，每个点各自走一遍「定位 → 索引处理 → 存储改写 → 盖章」；一批零命中时 `bump_max_segment_version_overwrite` 会把操作号推上去，让 WAL 不必在重启时重放这些清理操作。对「下线一个全库都有的促销字段」这种场景，首个 32 点批次通常全部命中，后续批次的索引判定会越来越少地触及 `discount` 索引——因为大部分点的 discount 已经被摘掉了。

还有一个细微但重要的时序：清空路径的索引回收发生在存储改写之前，删除路径的索引判定发生在存储改写之后。两个顺序看起来相反，其实都由各自的语义决定——删除需要「删完之后的值」来判定索引，所以必须先删存储再回读；清空是所有值都归零，不需要回读，先摘索引反而能避免读者看到索引与存储不一致。同一套字段索引，两种操作用了两种顺序，正是为了各自的正确性。

## 关键取舍

### 先摘索引再清存储，用顺序换一致性

`clear_payload` 把 `clear_index_for_point` 放在 `payload.clear` 之前。反过来的顺序会短暂出现「payload 已空、索引还挂着旧值」，若有并发读者在这一瞬命中索引，会返回该点其实已经没有的字段。用一条固定的语句顺序就消除了这个窗口，代价是清空那几微秒里索引先于存储变化——但因为都在同一把写锁内，读者看不到中间态。

### 按路径判定 vs 无条件全摘

`delete_payload` 判定路径、`clear_payload` 不判定，这不是不一致，而是由语义决定的：删除只影响一个字段，判定能省掉兄弟字段索引的读写；清空影响所有字段，判定没有任何可省的东西，直接全摘最省代码也最不容易出错。

### 数组下标删除的幂等性优先

`value_remove` 明确拒绝按下标删除，因为 WAL 重放会让下标漂移。宁可让「按数组下标删元素」这个能力缺失，也不引入一个重放两次就删错元素的机制。这是把恢复正确性置于表达力之上——与 `SetPayload` 里 `value_set` 对下标写入的保守处理一脉相承。

### 空操作也要推进版本

删一个不存在的字段、清一批本来就没 payload 的点，都会走 `bump_max_segment_version_overwrite`。用一次 `fetch_max` 换掉启动期反复重放昂贵过滤的成本，是和 Set 一致的设计。

## 边界与常见误解

**误解一：以为 ClearPayload 会删掉点。** 它只清空 payload map，点与向量都保留，`retrieve` 仍能取到点。要删点得走 `delete_points`。

**误解二：以为 DeletePayload 能删数组里的第 i 个元素。** `value_remove` 的 `Index(i)` 分支什么都不做——下标删除不幂等，源码刻意不支持。通配符下标 `[]` 是整体清空数组，不是逐元素删除。

**误解三：以为清空字段后该点从所有过滤里消失。** 数值条件会落空，但 null 索引接管这些点，`IsEmpty` / `IsNull` 条件反而命中它们。`field_builders` 用 `total_point_count` 播种 null 索引正是为了这一点。

**误解四：以为删除字段会重建整个索引。** `delete_payload` 只对路径受影响（compatible）的索引做该点的摘除重加，兄弟字段索引不碰。`clear_payload` 才对所有索引 `remove_point`，但那也只是摘除该点条目，不是重建索引定义。

**误解五：以为 `clear_payload` 先清存储再清索引。** 顺序相反：先 `clear_index_for_point` 再 `payload.clear`，用顺序保证读者看不到「payload 空了索引还在」的中间态。

**误解六：以为 filter 形式的清除走单独的执行路径。** `delete_payload_by_filter` / `clear_payload_by_filter` 只是先用 `points_by_filter` 求点集，然后复用按 id 的 `delete_payload` / `clear_payload`，`points_by_filter` 内部还会按 filter 排除 deferred 点。

**误解七：以为删除字段后再次删除同一个字段会报错。** 不会。`value_remove` 对不存在的键返回空的多值集合，`delete_payload` 仍返回成功；整批零命中走 `bump_max_segment_version_overwrite` 让 WAL 确认。所以「重复删除」是幂等的——这也是 WAL 重放能安全重跑同一条删除记录的前提。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/shard/src/update/payload.rs` | `delete_payload` / `clear_payload` | 32 点一批的删除与清空循环，两条闭包 |
| `lib/shard/src/update/payload.rs` | `delete_payload_by_filter` / `clear_payload_by_filter` | 先求点集再复用按 id 路径 |
| `lib/segment/src/segment/entry.rs` | `delete_payload` / `clear_payload` | 行号定位、`handle_point_mutate` 分派、缺失点报错 |
| `lib/segment/src/index/struct_payload_index/payload_index.rs` | `delete_payload` | 删存储、路径判定、受影响索引重新取值 |
| `lib/segment/src/index/struct_payload_index/payload_index.rs` | `clear_payload` | 先摘所有索引条目、再倒空存储 |
| `lib/segment/src/index/struct_payload_index/build.rs` | `clear_index_for_point` | 对该点所有字段索引 `remove_point` |
| `lib/segment/src/types.rs` | `Payload` / `remove` | map 结构与按路径摘值 |
| `lib/segment/src/json_path/mod.rs` | `value_remove` / `is_affected_by_value_remove` / `compatible` | 路径删除的三种收尾与索引受影响判定 |

## 参考

- [Qdrant 官方文档：Payload](https://qdrant.tech/documentation/concepts/payload/)：DeletePayload、ClearPayload 的用户级语义与点选择器说明。
- [Qdrant 官方仓库](https://github.com/qdrant/qdrant)：`lib/shard/src/update/payload.rs` 与 `lib/segment/src/index/struct_payload_index/payload_index.rs` 的源码出处。
- [JSON Pointer 规范 RFC 6901](https://tools.ietf.org/html/rfc6901)：路径式字段定位的通用语义，可对照 `JsonPath::value_remove` 的路径规则。

## 与主核 / AI 的关系

主核的字段删除同样要保证「存储与索引一起变」，这里给出三点可借鉴的经验。

1. **删除的粒度决定索引的判定范围。** 按名删除只需判定路径相交的索引，全清则无条件全摘——让操作的语义直接决定索引维护范围，既不多做也不漏做。
2. **顺序即一致性。** `clear_payload` 先摘索引再清存储，用一条固定顺序消除中间态，比加锁之外的任何补偿都便宜。
3. **不支持的操作也要有明确理由。** `value_remove` 拒绝按下标删除是因为重放不幂等——把「为什么不做」写进注释，能防止后来者好心补上一个会在恢复期出错的实现。
