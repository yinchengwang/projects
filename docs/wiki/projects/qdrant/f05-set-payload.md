---
project: qdrant
feature: set-payload
title: Payload 局部更新：SetPayload 只改字段、合并旧值与索引同步
page_type: feature
schema_version: 2
refs:
  - path: lib/shard/src/update/payload.rs
    symbols: [set_payload, set_payload_by_filter, PAYLOAD_OP_BATCH_SIZE]
  - path: lib/shard/src/segment_holder/mod.rs
    symbols: [apply_points_with_conditional_move, bump_max_segment_version_overwrite]
  - path: lib/segment/src/segment/entry.rs
    symbols: [set_payload, set_full_payload, handle_point_mutate]
  - path: lib/segment/src/index/struct_payload_index/payload_index.rs
    symbols: [set_payload, update_index]
  - path: lib/segment/src/types.rs
    symbols: [Payload, merge, merge_by_key]
  - path: lib/segment/src/json_path/mod.rs
    symbols: [value_set, value_set_map, is_affected_by_value_set]
---

# Payload 局部更新：SetPayload 只改字段、合并旧值与索引同步

## 先讲个场景

你有一个商品集合，每个点的 payload 长这样：`{"name": " Bike", "price": 1200, "color": "red", "tags": ["sale", "new"], "stock": {"warehouse_a": 5, "warehouse_b": 2}}`。现在运营把价格改成 999，你的第一反应可能是「把这个点重新 upsert 一遍」。但 upsert 要求你把向量也带上——一个 768 维的浮点数组，为了改一个数字就要重传一遍，既浪费带宽，又让整点替换把 payload 里其他字段一起暴露在「必须重填」的风险下：漏写 `color`，它就没了。

`SetPayload` 给的是另一条路：只提交 `{"price": 999}` 和点的 id 列表，服务端在段内把这个字段合并进旧 payload，`name`、`color`、`tags`、`stock` 一个不动，向量文件完全不碰。更关键的是，如果 `price` 上建过数值索引，索引里那个点的条目也要跟着从 1200 挪到 999——否则按 `price < 1000` 过滤会漏掉这条刚改过的数据。**改 payload 存储和改字段索引是同一次操作里的两件事**，这正是这一页的主线。

这里有三个容易踩空的地方。第一，`SetPayload` 默认是**合并**而不是替换：给一个已存在的键赋新值会覆盖它，但没给的键全部保留——这和 `OverwritePayload` 的「整份换掉」是两种语义。第二，key 参数会把写入限定到 payload 树的一个分支，此时用的是 `value_set` 而不是根上的 `merge`，覆盖行为更细。第三，字段索引并非每次都全量重建：`is_affected_by_value_set` 会先判断这次写入是否碰到了某个被索引的路径，没碰到就完全跳过那个索引。这一页从 `set_payload` 一路拆到 `update_index`，把这三层讲清楚。

## 一句话职责

`set_payload` 按 `PAYLOAD_OP_BATCH_SIZE`（32）个点一批，经 `apply_points_with_conditional_move` 逐个把更新交给段内 `set_payload`；段内先用 `internal_id_with_behavior` 把外部 id 定位到内部行号，再由 `handle_point_mutate` 选择原地写或写时复制路径，调用 `StructPayloadIndex::set_payload` 完成「payload 存储合并 + 受影响字段索引增量为该点重新取值」；若一批点一个都没命中，用 `bump_max_segment_version_overwrite` 把操作号推给 WAL 确认，避免恢复期重放这些空操作。

## 机制是什么

### 局部更新只碰 payload 三份结构中的两份

一个段里的点由三样东西拼出来：向量存储、payload 存储、字段索引。`SetPayload` 只动后两样。向量既不读也不写——这也是它比整点 upsert 便宜的根本原因：`upsert_moved_point` 要走一遍向量字节搬运，而 payload 更新的写时复制路径虽然也会把向量原样带到新行号，但那是为了保持行对齐，不是为了让向量参与这次变更。

payload 存储本身是一张 `Map<String, Value>` 包成的 `Payload`。`merge` 方法调 `merge_map` 把新 map 合并进旧 map：顶层键逐个覆盖，同名的标量直接换新值，同名的对象递归合并，数组通常整体替换。这就是「只改字段」的语义落点——**没出现在提交 payload 里的顶层键不会被删**，它们继续留在 map 里。相比之下，`set_full_payload`（`OverwritePayload` 走的路）是一次 `overwrite`，把整张 map 换成给定的那一份。

字段索引是另一个维度。`StructPayloadIndex` 里 `field_indexes` 是一张按 `JsonPath` 分组的表，每个字段可能挂多个索引（数值、关键词、全文、地理，外加一个补位的 null 索引）。每次 payload 写入之后，代码遍历这张表，对每个索引调用 `input_path(field)` 算出它实际读的路径，再用 `is_affected_by_value_set` 判断这次提交会不会影响到它。只有回答「会」的索引才会重取该点的值并调 `update_index`。

### 合并写入与按 key 写入是两条不同的路

`SetPayloadOp` 里有一个 `key: Option<JsonPath>`。它为 `None` 时，`set_payload` 走 `payload.borrow_mut().set(point_id, payload)`，底层是 `Payload::merge`；它为 `Some(k)` 时走 `set_by_key(point_id, payload, key)`，底层是 `JsonPath::value_set(Some(key), &mut self.0, &value.0)`。后者的语义不是「把 payload 里的 k 键设成这个对象」，而是「把这个对象的各顶层键合并进 k 指向的子树」——`value_set_map` 沿着路径走，遇到不存在的中间键就用 `Value::Null` 起一个节点再往下铺。

这个区别在「字段不存在时怎么办」上尤其明显：根级 `merge` 对不存在的键是直接插入一个新键；带 key 的 `value_set` 对不存在的中间节点会沿路创建，最后在叶子上 `merge_map`。所以两者都不要求目标预先存在，但一个作用在根 map、一个作用在子树内。这也解释了为什么文档里说 Set 与 Overwrite 的差异要看 key：Overwrite 忽略 key，整份替换；Set 尊重 key，按路径合并。

### 为什么要先写存储、再回读、再更新索引

`StructPayloadIndex::set_payload` 的顺序是固定的：

1. 改 payload 存储（`set` 或 `set_by_key`）。
2. 从存储里**重新读回**该点的完整 payload（`self.payload.borrow().get(point_id)`），注释明确写「Re-read the payload after the write so field indexes see the merged value」。
3. 遍历 `field_indexes`，对每个受影响的索引用回读到的值算 `get_value(input_path)`，再调 `update_index`。

回读这一步不能省。假如索引直接用调用方提交的 `payload` 片段去更新，带 key 的写入就只会看到片段而不是合并后的全貌——被索引的字段可能在旧值里而不在新片段里，索引就会被错误地清掉。回读保证索引看到的是「写入生效后的那一行」，而不是「这次写了什么」。

`update_index` 本身极简：取到的值切片为空就 `index.remove_point(point_id)`，非空就 `index.add_point(point_id, field_value)`。也就是说，字段索引的增量维护不是「在旧条目上改数字」，而是**先把这个点从索引里摘掉，再按新值加回去**。同一个点在一个字段上可能有多个索引（含 null 索引），每个都会各自经历这一次摘除与重加。

### 索引失效窗口为什么短

写入与索引更新在同一把段写锁下、同一个函数里顺序完成，中间没有 WAL 往返、没有 flush。所以从读者视角看，不存在「payload 已改、索引还是旧值」的可观测状态：读路径要么在写之前拿到锁、看到旧值配旧索引，要么在写之后拿到锁、看到新值配新索引。所谓窗口只存在于函数内部的两条语句之间，而且被写锁挡住。真正需要时间的是持久化：`flusher` 收集所有字段索引的 flusher 加一个 payload 存储 flusher，最后统一落盘——那已经是操作返回之后的事。

### 它不解决什么

- **不重算向量，也不碰向量索引**。改完 payload 后，HNSW 图的连接结构不变，向量文件不变。要改向量必须走 upsert。
- **不创建点**。`entry.rs` 的 `set_payload` 在 `internal_id_with_behavior` 返回 `None` 时直接报 `OperationError::PointIdError { missed_point_id }`。
- **不保证过滤立即命中新值之外的语义**。它保证索引条目跟着 payload 走，但过滤估选与 bitset 缓存属于读路径，不在本操作内。
- **不合并数组元素**。`value_set_map` 对数组索引的写入是按下标定位后递归合并；数组长度变化、通配符下标等行为由 `JsonPathItem` 的那套规则决定，不是「按元素 id 合并」。

### 上下游是谁

- **上游**：gRPC / REST 的 `SetPayloadPoints` 转成 `PayloadOps::SetPayload(SetPayloadOp)`，再由 `lib/collection/src/operations/payload_ops.rs` 的 `split_by_shard` 按 id 分到各 shard；filter 形式则 `to_all` 广播。
- **本地执行**：`lib/shard/src/update/mod.rs` 把 `SetPayload` 分派到 `set_payload`（按 id）或 `set_payload_by_filter`（先 `points_by_filter` 求点集再复用前者）。
- **下游**：`StructPayloadIndex::set_payload` → `Payload::merge` / `value_set` → `update_index` → 各 `FieldIndex` 的 `remove_point` / `add_point`，最终由 `flusher` 落盘。

<figure class="wiki-viz" data-viz="qdrant-set-payload-field-segments" data-kind="array-segments" data-title="Payload 对象按字段分段：只有提交的字段段被换值，其余段原地不动"></figure>

## 数据结构长什么样

### Payload 是一张可递归合并的 map

`Payload(pub Map<String, Value>)` 是 `types.rs` 里的新类型。它的方法很少：`merge`、`merge_by_key`、`remove`、`len`、`is_empty`、`contains_key`、`keys`，以及 `PayloadContainer::get_value`。`merge` 走 `utils::merge_map`，`merge_by_key` 走 `JsonPath::value_set(Some(key), &mut self.0, &value.0)`，`remove` 走 `path.value_remove(&mut self.0).to_vec()`。

这三个方法的分工正好对应三种 payload 写操作：`SetPayload` 用前两个，`DeletePayload` 用 `remove`，`ClearPayload` 直接把 `Payload::default()`（空 map）写回去。所以「局部更新」「按名删除」「清空全部」在数据结构层其实是同一张 map 上的三种操作：合并、按路径摘除、整体清空。

| 操作 | 调到的方法 | 对 map 做了什么 | 其他字段 |
|---|---|---|---|
| SetPayload（无 key） | `merge` → `merge_map` | 顶层键逐个覆盖、对象递归合并 | 保留 |
| SetPayload（带 key） | `merge_by_key` → `value_set` | 沿 key 找到子树再合并 | 保留，路径外不动 |
| DeletePayload | `remove` → `value_remove` | 摘掉指定路径 | 保留其余 |
| ClearPayload | `Payload::default()` | 换成空 map | 全部丢弃 |
| OverwritePayload | `overwrite` | 换成提交的那份 map | 全部丢弃 |

### JsonPath 的四段式路径与受影响判定

`JsonPath` 由 `first_key` 加一串 `JsonPathItem` 组成，item 有三种：`Key`、`Index`、`WildcardIndex`。`value_set` 在 `None` 路径下退化为 `merge_map`，在 `Some` 路径下调 `value_set_map`：若 `dest_map` 已有该 key 就递归 `value_set`，否则插入 `Value::Null` 作为起点再递归。数组下标 `Index(i)` 只对已存在的下标生效（拿不到就什么也不做）；`WildcardIndex` 对数组每个元素递归，若目标不是数组则建一个空数组——注意这里它**不会**为通配符创建任何元素，所以对一个不存在的数组做 `a[].b` 写入只是把它变成空数组。

`is_affected_by_value_set` 是索引增量的门卫。它的规则可以从源码注释还原出来：无 key 时只需判断 `payload` 是否包含索引路径的 `first_key`；带 key 时先看 `first_key` 是否相同，再逐段比较——索引路径是写入路径的前缀就返回真（索引在写入子树内）；路径分叉但类型兼容（两个 `Key` 不同、两个 `Index` 不同）就返回假（各写各的子树）；类型不兼容（`Key` 对 `Index`/`WildcardIndex`）返回真，因为写入可能用对象覆盖数组、把索引字段连带删掉。这套判定让「改 price 不重建 color 的索引」成为常态，而不是每次都全表重建。

### SegmentHolder 的批处理与写时复制分流

`PAYLOAD_OP_BATCH_SIZE = 32` 把点列表切成 32 个一批。`apply_points_with_conditional_move` 对每批做两件事：先在 `find_points_to_update_and_delete` 挑出的最新副本上尝试原地写（`point_operation`）；若目标段不可追加或是代理段，就走写时复制——从源段 `retrieve_raw` 读出点（含 deferred 头，用 `DeferredBehavior::WithDeferred`），交给 `point_cow_operation` 在内存里改，再 `upsert_moved_point` 一次写到可追加段，并在源段 `delete_point` 打标。两条路径都通过 `flush_dependency.add_dependency` 保证「新段先落盘、旧段才删」的顺序。

传给 `apply_points_with_conditional_move` 的两个闭包必须语义一致：第一个直接在段上调用 `write_segment.set_payload(...)`，第二个在快照 payload 上调 `merge_by_key` 或 `merge`。源码里两处写的是同一套合并逻辑，只是作用对象不同——这正是写时复制路径能保持与原地路径相同语义的原因。

### 段内入口：handle_point_mutate 的两条臂

`entry.rs` 的四个 payload 方法（`set_full_payload`、`set_payload`、`delete_payload`、`clear_payload`）结构完全一致：先用 `internal_id_with_behavior(point_id, DeferredBehavior::WithDeferred)` 取行号，取不到就返回 `PointIdError`；然后调 `handle_point_mutate(op_num, point_id, internal_id, in_place, snapshot_mutate)`。这个封装根据 `is_append_only()` 选路：可原地写的段执行 `in_place` 闭包（里面调 `payload_index.borrow_mut().set_payload(...)` 并 `version_tracker.set_payload(Some(op_num))`）；纯追加段执行 `snapshot_mutate` 闭包（只在传进来的 payload 快照上合并），由 `clone_and_mutate_point` 把整点写到新行号并统一盖版本戳。

注意版本戳只记「payload 被改过」这一个事实，不记改了哪个字段。`version_tracker.set_payload(Some(op_num))` 与 `set_vector` 并列，供部分快照判断哪些文件需要重新上传。这也是为什么写时复制路径上 payload 变更要显式盖章、而 entry point 不再重复盖——重复盖同一个版本会让追踪值塌回 `None`。

<figure class="wiki-viz" data-viz="qdrant-set-payload-index-sync" data-kind="step-machine" data-title="SetPayload 写入并同步字段索引的六步推进：写存储、回读、按路径筛选索引、摘点重加"></figure>

## 怎么实现的

### 第一步：分派与分片

`PayloadOps::SetPayload(SetPayloadOp)` 到达 collection 层，`split_by_shard` 看 `points` 与 `filter`：`points` 有值就按 `split_iter_by_shard(points, |id| *id, ring)` 把 id 分到各 shard；只有 filter 就 `OperationToShard::to_all` 广播；两者都空则 `to_none`。本地 shard 的 `update/mod.rs` 再把按 id 的 `set_payload` 与按 filter 的 `set_payload_by_filter` 分开——后者只是先用 `points_by_filter` 把符合条件的点求出来，然后复用前者。

### 第二步：批循环与空操作确认

`set_payload` 按 32 个一批循环。每批调一次 `apply_points_with_conditional_move`，传两个闭包：原地闭包 `write_segment.set_payload(op_num, id, payload, key)`；快照闭包按 `key` 选 `old_payload.merge_by_key(payload, key)` 或 `old_payload.merge(payload)`。批结束用 `check_unprocessed_points(chunk, &updated_points)` 核对——它找第一个不在已处理集合里的 id，有就报 `PointIdError`。整批一个都没命中时，`bump_max_segment_version_overwrite(op_num)` 用 `fetch_max` 把建议版本推上去，让 WAL 确认这条空操作，避免重启重放时反复跑一遍昂贵但无效的过滤。

### 第三步：段内定位与版本检查

`entry.rs` 的 `set_payload` 用 `internal_id_with_behavior(..., DeferredBehavior::WithDeferred)` 定位，注意它把 deferred 点也算进来——优化期暂对读隐藏的点仍然可以接收 payload 更新，否则批量导入中途改字段会丢更新。`handle_point_mutate` 再套一层 `handle_point_version_and_failure`：操作号旧于点版本就跳过，段处于失败态且版本更旧就报「未从上一次错误恢复」。这层版本比较是幂等性的来源——同一个 op_num 重放两次，第二次会直接跳过。

### 第四步：payload 存储写入

原地路径上，`StructPayloadIndex::set_payload` 先改存储：`key` 为 `Some` 走 `set_by_key`，为 `None` 走 `set`。底层分别是 `JsonPath::value_set` 与 `utils::merge_map`。对 `{"price": 999}` 这样的根级提交，`merge_map` 递归合并顶层 map，`price` 覆盖、`color` 保留；对带 `key = "stock.warehouse_a"` 的提交，`value_set_map` 沿 `stock` 找到对象再把 `warehouse_a` 合并进去。

### 第五步：回读与受影响索引筛选

存储写完后立刻 `self.payload.borrow().get(point_id)` 回读整行。然后遍历 `field_indexes`：对每个 `(field, field_index)`、每个 `index`，先 `input_path(field)` 得到它读的路径，再问 `is_affected_by_value_set(&payload.0, key.as_ref())`。这里传的是**调用方提交的 payload**、不是回读值——因为判定关心的是「这次写入触及了哪些路径」，提交片段就是答案。无 key 时只看提交片段的顶层键是否命中索引的 `first_key`；带 key 时逐段比较写入路径与索引路径，按前缀、分叉、类型兼容三种情况决定。

### 第六步：索引条目摘除重加

判定为受影响的索引，`updated_payload.get_value(input_path)` 取出新值切片，交给 `update_index`。切片为空（字段被覆盖成不存在、或路径不再产出值）就 `remove_point`；非空就 `add_point(point_id, field_value)`。`add_point` 内部对同一路径的多个值会分别登记——这是 qdrant 支持数组字段多值匹配的基础。回读值在这里再次派上用场：索引登记的是合并后的完整结果，而不是提交片段。

### 第七步：版本戳与落盘

`entry.rs` 的闭包在调完 `payload_index.set_payload` 后写 `version_tracker.set_payload(Some(op_num))`。写时复制路径则由 `clone_and_mutate_point` 在把整点写到新行号后统一盖章。操作返回之后，`flusher` 在段 flush 时依次调用每个字段索引的 flusher 和 payload 存储的 flusher——注意它捕获的是调用时刻的 flusher 列表，字段索引被并发删掉时 `Cancelled` 错误会被跳过而不是中断整个 flush，避免索引文件比 payload 存储「更超前」导致 WAL 回放误判。

<figure class="wiki-viz" data-viz="qdrant-set-payload-key-branch" data-kind="flow-chart" data-title="字段不存在与 key 有无的分叉：无 key 走根合并、带 key 沿路径建节点、索引按受影响判定决定是否重加"></figure>

## 一次操作里数据怎么变

拿前面那件商品 `id=42` 举例，改动 `price` 从 1200 到 999，`price` 上挂着数值索引，`color` 上挂着关键词索引。段是可原地写的普通段，提交里不带 key。

| 步 | 动作 | payload 存储 | price 数值索引 | color 关键词索引 | 向量 |
|---|---|---|---|---|---|
| 0 | 写入前 | `price=1200, color=red, tags=[...]` | 42 → 1200 | 42 → red | 不变 |
| 1 | `set_payload(42, {"price":999}, None)` 进段 | 尚未改 | 42 → 1200 | 42 → red | 不变 |
| 2 | `set` → `merge_map` | `price=999`，其余原样 | 42 → 1200 | 42 → red | 不变 |
| 3 | 回读整行 | 得到合并后全量 | 42 → 1200 | 42 → red | 不变 |
| 4 | `input_path("price")` 受影响判定 | — | 命中（`first_key=price`） | 不命中（`first_key=color`） | 不变 |
| 5 | `update_index` | — | 先 `remove_point(42)` 再 `add_point(42, 999)` | 完全不碰 | 不变 |
| 6 | `set_payload(Some(op_num))` | 版本戳更新 | — | — | 不变 |

这张表最值得看的是第 4、5 步：`color` 索引从头到尾没有被读也没有被写，而 `price` 索引经历了一次「摘掉 42、按 999 重新加回」。所以字段索引的「增量维护」准确说是**按点增量的重建**：重建的单位是一个点在一个索引里的条目，不是整个索引文件，也不是在旧条目上做加法。32 个一批的循环里，每个点都各自走一遍这条链，一批 32 个点就产生最多 32 次这样的摘除重加——次数看着不少，但每次只碰一个点在一个索引里的那一条记录，比重建整份索引文件便宜几个数量级。

如果把提交换成带 key 的 `{"stock": {"warehouse_a": 8}}` 配 `key = "stock.warehouse_a"`，过程会有两处明显不同。第一，第 2 步走 `value_set` 而非 `merge_map`：`value_set_map` 沿 `stock` 找到对象，再把 `warehouse_a` 合并进去，`warehouse_b` 仍在——这是「按路径合并」与「根级合并」在存储上的分界。第二，第 4 步的受影响判定会认为索引路径 `stock.warehouse_a` 是写入路径的前缀，命中并重加；而索引路径 `stock.warehouse_b` 与写入路径在同一层分叉、类型兼容，`is_affected_by_value_set` 返回假，那个索引完全不碰。于是一次深层写入只动了它真正触及的那一个索引，连同一个父路径下的兄弟字段索引都不打扰。

再看版本戳这一列。第 6 步写下的 `op_num` 只表示「payload 被改过」，不区分改的是 price 还是 stock。这个粗粒度有两个后果：好处是 flush 判断简单，payload 存储文件变了就整份重传；坏处是无论改多小一个字段，部分快照都要重传整份 payload 文件。对 qdrant 来说这已经是文件粒度下最细可行的一档——payload 本来就是一份行式文件，没有按字段切开。

最后把「一次操作里向量为什么完全不动」再钉一遍。整张表里向量那一列从头到尾都是同一个值：原地路径上，段内只调 `payload_index.borrow_mut().set_payload`，没有任何一行走到 `vector_storage`；写时复制路径上确实会把向量字节原样搬到新行号，但那是为了让 payload 新行与向量行对齐，不是为了让向量参与变更。读者若想确认「我这次只改了字段、向量没被重写」，看的就是这条：向量既没被新值覆盖，也没被重新编码。

## 关键取舍

### 回读整行换正确性

多一次 `payload.borrow().get(point_id)` 显然有成本，但它让索引看到合并后的全貌。不回读就必须把合并逻辑在索引侧重做一遍，带 key 的深层写入几乎一定会出错。这里选择的是「多读一次、少写一套逻辑」。

### 按路径判定换增量成本

`is_affected_by_value_set` 的复杂度不高（逐段比较路径 item），但它把「改一个字段要重建这个点挂的所有索引」降级成「只重建真正受影响的索引」。代价是判定逻辑本身有一堆边界：类型不兼容要保守返回真、通配符要兼容下标、索引路径是写入前缀也要返回真。这些规则集中在 `json_path/mod.rs`，而不是散落在每个索引实现里。

### 一个 payload 版本戳，而不是字段级版本

`version_tracker` 只记 payload 最后一次被改的操作号，不记哪个字段。这让部分快照的判断很简单：payload 存储文件变了就重传。代价是无法做字段级的增量同步——改 `price` 仍要重传整份 payload 文件。对 qdrant 的文件粒度（payload 存储是一份行式文件）来说，这已经是最细的可行粒度。

### 空操作也要推进版本

`bump_max_segment_version_overwrite` 看起来违背「没改数据就别记版本」，但它避免的是一种真实的启动灾难：按 filter 的 `SetPayload` 命中零个点时，如果不推进版本，WAL 回放会在每次启动都把这次过滤重算一遍。用一次 `fetch_max` 换掉启动期的重复计算，是典型的「为恢复路径买单」。

## 边界与常见误解

**误解一：以为 SetPayload 是整份替换。** 根级无 key 时它走 `Payload::merge`，未提交的键全部保留；只有 `OverwritePayload` 走 `set_full_payload` → `overwrite` 才整份换掉。两者的语义差别在源码里是两条不同的方法调用。

**误解二：以为带 key 的写入是「把 key 设成提交的对象」。** `value_set` 是把提交对象的各顶层键合并进 key 指向的子树，不是把整个对象塞进那个键。对 `key="stock"` 提交 `{"warehouse_a": 8}` 得到的是 `stock.warehouse_a=8` 而不是 `stock={"warehouse_a":8}` 覆盖掉 `warehouse_b`。

**误解三：以为不存在的点会被静默跳过。** `entry.rs` 的 `set_payload` 在定位不到内部行号时返回 `OperationError::PointIdError`，`check_unprocessed_points` 也会把未命中的 id 报出来。唯一「一个都没命中也不报错」的情况是 filter 形式命中零个点，此时走 `bump_max_segment_version_overwrite`。

**误解四：以为字段索引是在旧条目上改数字。** `update_index` 对受影响索引先 `remove_point` 再 `add_point`，是一次按点的摘除重加。数组字段的多值匹配也靠 `add_point` 对每个值分别登记。

**误解五：以为写 payload 会顺手刷新 HNSW 图连接。** 完全不会。`SetPayload` 只碰 payload 存储与字段索引，向量与图结构原封不动；想改向量只能走 upsert。

**误解六：以为索引在 payload 改完后有一段时间是旧值。** 写入与索引更新在同一把段写锁内顺序完成，读路径要么在写之前、要么在写之后。真正的异步发生在之后 flush，那只影响持久化，不影响可见性。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/shard/src/update/payload.rs` | `set_payload` / `set_payload_by_filter` | 32 点一批的更新循环，两种闭包分别对应原地与写时复制 |
| `lib/shard/src/update/payload.rs` | `PAYLOAD_OP_BATCH_SIZE` | 批大小 32 |
| `lib/shard/src/segment_holder/mod.rs` | `apply_points_with_conditional_move` | 最新副本选取、写时复制分流与 flush 依赖 |
| `lib/shard/src/segment_holder/mod.rs` | `bump_max_segment_version_overwrite` | 空操作推进 WAL 确认版本 |
| `lib/segment/src/segment/entry.rs` | `set_payload` | 行号定位、`handle_point_mutate` 分派、缺失点报错 |
| `lib/segment/src/segment/entry.rs` | `set_full_payload` | OverwritePayload 对应的整份写入，用于语义对照 |
| `lib/segment/src/index/struct_payload_index/payload_index.rs` | `set_payload` | 写存储、回读、按受影响判定遍历索引 |
| `lib/segment/src/index/struct_payload_index/payload_index.rs` | `update_index` | 值空则摘点、非空则重新登记 |
| `lib/segment/src/types.rs` | `Payload` / `merge` / `merge_by_key` | map 结构、根级合并、按路径合并 |
| `lib/segment/src/json_path/mod.rs` | `value_set` / `value_set_map` / `is_affected_by_value_set` | 子树写入与索引受影响判定 |

## 参考

- [Qdrant 官方文档：Payload 更新](https://qdrant.tech/documentation/concepts/payload/)：SetPayload、DeletePayload、ClearPayload 与 OverwritePayload 的用户级语义。
- [Qdrant 官方仓库](https://github.com/qdrant/qdrant)：`lib/shard/src/update/payload.rs`、`lib/segment/src/index/struct_payload_index/payload_index.rs` 与 `lib/segment/src/json_path/mod.rs` 的源码出处。
- [JSON Pointer 规范 RFC 6901](https://tools.ietf.org/html/rfc6901)：路径式字段定位的通用语义，可对照 `JsonPath` 的 Key/Index 设计。

## 与主核 / AI 的关系

主核的多模态记录同样支持字段级更新，但这里给出三点可直接借鉴的工程经验。

1. **局部更新要带着索引一起改。** 只改 payload 不改字段索引，过滤立刻返回旧结果；qdrant 把两件事塞进同一个函数、同一把写锁，是最小的正确实现。
2. **判定比重建便宜时就判定。** `is_affected_by_value_set` 把索引重建从「所有字段」压到「被这次写入触及的字段」，这是局部更新能保持低成本的关键，而它的规则集中在一个文件里。
3. **默认值要写进文档也要写进测试。** `SetPayload` 默认是合并而不是覆盖，这一条如果只靠调用方记忆，迟早会有人漏掉字段导致元数据被清空；用 `OverwritePayload` 显式表达「我要整份换」才是安全设计。
