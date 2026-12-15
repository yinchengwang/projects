---
project: chroma
feature: ordered-blockfile-writer
title: OrderedBlockfileWriter 有序块写入：块间键序如何靠栈与分割维持
page_type: feature
schema_version: 2
refs:
  - path: rust/blockstore/src/arrow/ordered_blockfile_writer.rs
    symbols: [ArrowOrderedBlockfileWriter, Inner, complete_current_delta, swap_current_delta, advance_current_delta_and_get_inner, set, delete, commit]
  - path: rust/blockstore/src/arrow/block/delta/ordered_block_delta.rs
    symbols: [OrderedBlockDelta, add, skip, copy_up_to, copy_to_end, split_off_half, min_key, get_size]
  - path: rust/blockstore/src/arrow/sparse_index.rs
    symbols: [SparseIndexWriter, add_block, replace_block, set_count, remove_block, apply_updates]
  - path: rust/blockstore/src/types/writer_options.rs
    symbols: [BlockfileWriterOptions, BlockfileWriterMutationOrdering, ordered_mutations]
  - path: rust/blockstore/src/types/writer.rs
    symbols: [BlockfileWriter, commit, set, delete]
  - path: rust/blockstore/src/arrow/provider.rs
    symbols: [BlockManager, fork, commit, max_concurrent_block_loads]
---

# OrderedBlockfileWriter 有序块写入：块间键序如何靠栈与分割维持

## 先讲个场景

有个段的写入者手里已经排好了一批记录：prefix 从 `a` 到 `z`，同一 prefix 下 key 从小到大，一批几百万条。它要通过一个 blockfile writer 把这些数据写进去。此时它有两条路可选：`unordered_mutations()` 或 `ordered_mutations()`。前者不保证调用顺序，writer 内部要在内存里攒一个可乱序的 delta，随时二分插入、随时分裂；后者要求调用方按升序喂数据，writer 就可以「一路向右推进」，只维护一个当前块，写满就封块、换下一块。

换来的收益是真实的：有序路径不需要对每个 key 做稀疏索引定位（也就是省掉了 `get_target_block_id` 那次 BTreeMap 查找），也不需要把旧块转成可乱序 delta 后逐条插入。它的代价是把顺序责任推给了调用方——一旦喂进来的 key 倒退，块内有序不变量就被破坏，后续所有二分查找都会静默给出错误结果。更微妙的是，块间边界不是写之前就算好的：writer 只知道每个旧块的「结束键」，写入过程中靠一个双端队列逐段弹出，写满了就按中点切开，把后半段留作新的当前块。

这一页讲清楚这条有序路径的状态机：`Inner` 的三个字段各管什么、每次 `set` 如何推进块间边界、分裂时 `split_off_half` 如何把旧块未复制的部分一并带走，以及为什么 `delete` 在有序 writer 里叫 `skip`——它不是去旧块里删一行，而是「复制时跳过它」。最后说明有序契约在代码里到底靠什么检查，以及这个检查的边界在哪里。

<figure class="wiki-viz" data-viz="chroma-obw-steps" data-kind="step-machine" data-title="OrderedBlockfileWriter 每次 set 推进的六个状态：字段逐个怎么变"></figure>

## 一句话职责

`ArrowOrderedBlockfileWriter` 用 `Inner` 里的 `remaining_block_stack`（待改写的块及其结束键）、`current_block_delta`（当前可写 delta 及其结束键）与 `completed_blocks`（已封块）三段状态，把「按升序到达的 set/delete」顺序引导到正确的块：`advance_current_delta_and_get_inner` 判断键是否越过当前块结束键，越过就把当前 delta 封存并从栈里换下一个块；写满时 `split_off_half` 切出后半段继续写，`commit` 统一设置 count 并交给 flusher。

## 机制是什么

### 有序写入的契约：结束键是开区间上界

代码开头定义了两个类型别名：`BlockIdAndEndKey = (Uuid, Option<CompositeKey>)` 和 `CurrentDeltaAndEndKey = (OrderedBlockDelta, Option<CompositeKey>)`，紧接着一行注释——**end key 是排他的（exclusive），`None` 表示块/ delta 无上界（open-ended）**。这行注释解释了后面所有比较：只有当待写键 `>= end_key` 时才算「越界」，等于上界的键属于下一个块，不属于当前块。

`BlockfileWriterMutationOrdering::Ordered` 的公开文档说得更严：mutations 必须按键升序提供；实现可以因为「顺序不连续」或「同一个键出现多次（set 与 delete 都算）」返回错误。这是调用方与 writer 之间的契约。值得注意的是实现层的选择：真正的顺序检查写在 `OrderedBlockDelta::add` 的 `#[cfg(debug_assertions)]` 块里，检测到 `last_added_key > this_key` 就 `panic!`，注释里还留着 `TODO: errors?`。也就是说，release 构建下这条检查不存在——契约主要靠调用方自觉，debug 构建才给一道保险。这是读这份代码最容易误判的一点：文档说「可能返回错误」，实际路径上是 debug 断言，不是运行时错误分支。

### 三段状态各管一件事

`Inner` 只有三个字段，但把「已写完 / 正在写 / 还没轮到」三段时间切得清清楚楚：

| 字段 | 类型 | 含义 | 谁改它 |
|---|---|---|---|
| `remaining_block_stack` | `VecDeque<(Uuid, Option<CompositeKey>)>` | 构造时装入全部已有块 ID 与各自结束键，按结束键升序；写入时从队头弹出 | `from_root` 初始化，`advance` 里 `pop_front` |
| `current_block_delta` | `Option<(OrderedBlockDelta, Option<CompositeKey>)>` | 当前唯一可写的 delta 及其结束键；`None` 表示还没有 | `new`/`swap`/`set` 的分裂逻辑 |
| `completed_blocks` | `Vec<Block>` | 已经封存、等待 commit 的块 | `complete_current_delta` 与分裂路径 |

新建 blockfile 与从已有 root 派生走两条不同初始化：`new` 通过 `block_manager.create::<K,V,OrderedBlockDelta>()` 造一个初始块，把它放进 `current_block_delta: Some((initial_block, None))`，栈和完成列表都是空；`from_root` 则遍历新 root 的 `sparse_index.forward`，用 `zip_longest` 把相邻两个 delimiter 配对——遇到 `SparseIndexDelimiter::Key(end_key)` 就生成 `(block_id, Some(end_key))`，最后一个块生成 `(block_id, None)`；如果配对里出现「下一个块是 Start」这种非法情况直接 panic，注释标为「不变量被破坏」。

### 从栈换块：complete → fork → replace

`swap_current_delta` 是块间推进的核心三步：先把当前 delta 交给 `complete_current_delta` 封存；再用 `block_manager.fork::<K,V,OrderedBlockDelta>(new_delta_block_id, prefix_path)` 把要写入的目标块读出来、变成一个新的 delta（新 UUID）；然后 `sparse_index.replace_block(old_id, new_id)` 把稀疏索引里该块的 ID 换成新 delta 的 ID；最后把 `current_block_delta` 设成 `(new_delta, new_delta_end_key)`。

顺序很讲究：**先 fork 再 replace**——新 delta 已经在 `BlockManager` 的 cache 里准备好了，索引才指向它，不会出现「索引指向一个还取不到的块」。而 `complete_current_delta` 里同样有「先 add_block 再 commit」的顺序注释——分裂出的新块先登记进稀疏索引，再把 delta 提交成 Block，避免悬空引用。

### 判断是否换块：一次比较，两条捷径

`advance_current_delta_and_get_inner` 先拿 `tokio::sync::Mutex<Inner>` 的写锁，然后看当前 delta：

1. 若 `end_key` 是 `Some(k)`，且待写 `(prefix, key) < (k.prefix, k.key)`（先比 prefix，相等再比 key），说明还在当前块范围内，直接返回锁守卫，什么也不做。
2. 若 `end_key` 是 `None`（开放块），也直接返回——开放块能接收任何更大的键。
3. 否则进入循环 `pop_front`：弹出 `(block_id, Some(end_key))` 时若待写键小于这个 end_key，就 `swap_current_delta(block_id, Some(end_key))` 并 break；弹出 `(block_id, None)` 时无条件 swap 并 break；栈空则 panic "Invariant violated: no blocks left in the stack"。

三条路径合起来保证「当前 delta 总是包含待写键的那个块」。注意这里**没有任何二分查找**：栈是按结束键升序排好的，写入又是升序的，所以只需要从队头顺序弹出，每次推进 O(1)。这就是有序模式相对无序模式省掉 `get_target_block_id` 的地方——代价是前置条件极强。

<figure class="wiki-viz" data-viz="chroma-obw-timeline" data-kind="timeline-gantt" data-title="一次有序批量写入里锁、delta、封块、fork 四条工作线的时间重叠"></figure>

## 数据结构长什么样

### Inner 的三段状态与顺序不变量

`Inner` 派生 `Default`，三个字段都是空。真正的不变量有两条：其一，`remaining_block_stack` 按结束键升序排列，且每个元素的 end key 就是下一个块的 start key（由 root 的 `forward` delimiter 配对得来）；其二，`current_block_delta` 若存在，其 end key 必须大于已写入的所有键。任一被破坏，`advance` 的 `pop_front` 就会走到 panic 分支。`from_root` 里对 `Start` delimiter 的 panic 检查、栈空的 panic 都是对这两条不变量的显式守护。

### OrderedBlockDelta：有序写入的内存载体

`OrderedBlockDelta` 有五个字段：`builder: BlockStorage`、`id: Uuid`、`copied_up_to_row_of_old_block: usize`、`old_block: Option<Block>`，以及 debug 构建下的 `last_added_key: Option<(String, KeyWrapper)>`。前两个和 unordered delta 一样；后三个是有序路径特有。

`old_block` 是「被 fork 出来的原块」，不会整块复制进 builder，而是按需复制：`copy_up_to(prefix, key)` 从 `copied_up_to_row_of_old_block` 这个游标开始扫原块的行，把 `(prefix, key) < 目标` 的行通过 `K::ReadableKey::add_to_delta` 追加进 builder，遇到相等键就把游标 +1 并 break，遇到更大的键就 break。`add` 在追加新值前先调 `copy_up_to`，于是原块里排在前面的旧行先进入 builder，新值随后进入，builder 里的顺序天然保持升序。`skip`（delete 的实际动作）只调 `copy_up_to` 不追加新值——旧键被游标跳过，等于在结果里被删除。`copy_to_end` 在封块时把原块游标之后剩下的行全部复制进 builder。

### 游标为什么能单向推进

`copied_up_to_row_of_old_block` 只会增加、永不回退。因为写入是升序的，每个新键都要求「原块里小于它的行都该复制」，上一次已经复制过的行不可能被再次需要。`split_off_half` 把这个游标原样交给新 delta（`copied_up_to_row_of_old_block: self.copied...`），同时把原 delta 的游标清零——因为新 delta 接手了原块的后半段，从它自己的视角看，前半段已经在老 delta 里了。这个字段的传递是分裂正确性的关键：若漏传，新 delta 会把原块前半段重复复制一遍。

### get_size 的陷阱：不含待复制的旧块数据

`OrderedBlockDelta::get_size` 的注释明确写着：它只反映 builder 的当前大小，**不包含 old_block 中还没复制过来的数据**；想知道完整大小必须先调 `copy_to_end`。这一点直接影响分裂时机——`set` 里的判断用的是 `delta.add` 后的 builder 大小，所以阈值衡量的是「已显式写入 + 已复制的旧行」，未复制的旧行暂时不占估算。这是性能取舍：如果每次 `set` 都先 `copy_to_end`，那有序写入就退化成每写一行复制整块，失去意义。

### 稀疏索引的三个写操作

`SparseIndexWriter` 在这条路径上用到三个方法：`add_block(start_key, block_id)` 在 `Key(start_key)` 处登记新块，`replace_block(old_id, new_id)` 原子替换块 ID，`set_count(block_id, count)` 在 commit 时批量回填条目数。还有 `remove_block`——commit 时空块会从索引里移除，但源码注释说明「只保留一个 dummy 块」，因为段的 open 逻辑无法处理「部分索引已初始化、部分未初始化」的中间态。这与无序 writer 的 commit 有同一条约束。

### 与无序 writer 的对照

| 维度 | 无序 writer | 有序 writer |
|---|---|---|
| 定位块 | 每次 `get_target_block_id` 在 BTreeMap 查找 | `pop_front` 顺序推进，无查找 |
| delta 类型 | `UnorderedBlockDelta`，可乱序插入 | `OrderedBlockDelta`，单向游标复制 |
| 并发控制 | `AysncPartitionedMutex<Uuid>` 按块分区加锁 | 单个 `tokio::sync::Mutex<Inner>` |
| 分裂 | `delta.split` 后 `apply_updates` 一次批量登记 | `split_off_half` + `add_block`，当前 delta 连续 |
| 顺序检查 | 不需要 | debug 断言 `last_added_key` |

一张表就能看出为什么有序模式「可能更高效」：它把查找换成队列弹出，把分区锁换成单锁，把可乱序结构换成单向游标。这些简化全部建立在「调用方按升序喂数据」这一条前提上。

<figure class="wiki-viz" data-viz="chroma-obw-matrix" data-kind="matrix-grid" data-title="有序写入路径上四个判定条件的真值格：越界、封块、删除、栈空分别落到哪一格"></figure>

## 怎么实现的

### 新建：从 root 到第一段 delta

`ArrowOrderedBlockfileWriter::new` 接收 `id`、`prefix_path`、`block_manager`、`root_manager`、`max_block_size_bytes`、`cmek`。它先 `block_manager.create::<K,V,OrderedBlockDelta>()` 造出初始块，用这个块 ID 建 `SparseIndexWriter::new(initial_block.id)`，再包一个 `RootWriter::new(CURRENT_VERSION, id, sparse_index, prefix_path, max_block_size_bytes)`。最后把 initial_block 放进 `current_block_delta: Some((initial_block, None))`——**开放上界**，意味着新建的 blockfile 的第一个块可以接收任意键。`remaining_block_stack` 与 `completed_blocks` 为空。

### 派生：从已有 root 重建块栈

`from_root` 不调用 create，而是从 `new_root.sparse_index.data.lock().forward` 重建 `remaining_block_stack`：把 forward 迭代器与它自己 `skip(1)` 的版本 `zip_longest`，`Both(block, next_block)` 时检查下一个 delimiter 不能是 `Start`（否则 panic），是 `Key(end_key)` 就生成 `(block.1, Some(end_key.clone()))`；`Left(block)`（最后一个块）生成 `(block.1, None)`。这样得到的队列天然按结束键升序，`current_block_delta` 为 `None`——第一次 `set` 会触发 `swap_current_delta` 从栈里取出第一个块。

### set：推进 → 追加 → 必要时分裂

`set` 三步。第一步 `advance_current_delta_and_get_inner(prefix, &key)` 拿锁并确保当前 delta 覆盖这个键。第二步在 `current_block_delta` 上 `delta.add(prefix, key, value)`，取 `get_size`。第三步判大小：若超过 `max_block_size_bytes`，把当前 delta take 出来，调 `split_off_half` 切成两半；新 delta 用 `min_key()` 作为 start key 调 `sparse_index.add_block`，老 delta 若仍超限则继续 `split` 成多块（每块 `add_block` 后 commit 进 `completed_blocks`），最后老 delta 本身也 commit 进 `completed_blocks`；`current_block_delta` 被设成 `(new_delta, current_end_key)`——注意结束键保持不变，因为后半段沿用原来块的上界。

### delete：不删，只跳过

`delete` 同样先 `advance`，然后 `delta.skip::<K,V>(prefix, key)`。`skip` 内部就是 `copy_up_to`——把原块里排在目标键之前的行复制进 builder，游标停在目标键之后，目标行永远不会被复制。这与无序 writer 的 `delta.delete` 语义等价，但实现方式完全不同：有序路径不做「在已攒好的行里找并删除」，而是在复制时跳过。若目标键不在原块里，`copy_up_to` 只会把小于它的行复制过来，没有副作用。

### commit：封尾、回填计数、迁移、交给 flusher

`commit` 先把 `Inner` 整个 take 出来（`std::mem::take(&mut *self.inner.lock().await)`），调 `complete_current_delta` 封存最后一段——它会 `delta.copy_to_end()` 把原块剩余行全部复制，再按大小 `split` 并逐块 `add_block` + commit。接着遍历 `completed_blocks`：非空块（或虽然在索引里但 `remove_block` 返回 false 的块）调 `set_count` 后收集；空块从稀疏索引移除。然后 `apply_migrations_to_blockfile` 对新块做版本迁移，`count` 从稀疏索引 `counts` 求和，最后构造 `ArrowBlockfileFlusher::new(...)` 返回。上层 `BlockfileWriter::commit` 把它包成 `BlockfileFlusher::ArrowBlockfileFlusher`。

### 分裂：split_off_half 与 split 的分工

`split_off_half` 把 builder 按当前大小的一半切开（`builder.split::<K>(half_size)`），返回的新 delta 继承原 `old_block` 与游标值，原 delta 的游标清零。它用于 `set` 过程中的「当前块写满」：后半段还要继续接收后续键，所以必须保留原块未复制的部分。`split` 则用于封块时的一次性切分：它按 `max_block_size_bytes / 2` 反复把超限块对半切，每次把切出的后半段作为新块登记，直到所有块都小于上限。两者共享同一个 `builder.split`，但生命周期不同——一个是「继续写」，一个是「不再写」。

### 换块时的 write-ahead 顺序

`swap_current_delta` 里 `fork` 先于 `replace_block`，`complete_current_delta` 里 `add_block` 先于 `block_manager.commit`。两处都是「让读侧先看到可用的目标，再让索引指向它」。反过来做会有一瞬窗口：稀疏索引指向一个还没进缓存的块 ID，此时并发 reader 按索引取块会拿到 `BlockNotFound`。有序 writer 用单把 `tokio::Mutex` 串行化自己的写入，但 reader 并不拿这把锁，所以顺序本身就是同步协议。

## 一次操作里数据怎么变

设一个 blockfile 已有两个块：B1 覆盖 `[Start, k10)`，B2 覆盖 `[k10, None)`（开放块）。`remaining_block_stack = [(B1, Some(k10)), (B2, None)]`，`current_block_delta = None`，`completed_blocks = []`。现在按升序写入 `k05`、`k12`，然后 commit。

| 步 | 动作 | stack（队头→队尾） | current delta（end key） | completed |
|---|---|---|---|---|
| 0 | 构造完成 | `(B1,k10),(B2,None)` | `None` | `[]` |
| 1 | `set(k05,v)` | `(B2,None)` | fork(B1) 的 delta，`Some(k10)` | `[]` |
| 2 | `set(k12,v)` | `()` | fork(B2) 的 delta，`None` | `[封存后的 B1']` |
| 3 | `commit()` | `()` | `None`（take 后封存） | `[B1', B2']` + flusher |

第 1 步：`current_block_delta` 是 `None`，跳过短路判断，直接 `pop_front` 弹出 `(B1, Some(k10))`；`k05 < k10` 命中，`swap_current_delta(B1, Some(k10))`——`complete_current_delta` 此时无事可做（没有当前 delta），`fork` 把 B1 变成新 delta 并进缓存，`replace_block(B1, B1')` 更新索引。然后 `delta.add("p", k05, v)` 触发 `copy_up_to`：B1 里 key < k05 的旧行被复制到 builder，游标停在 k05 对应行之后，新值随后追加。

第 2 步：`k12 >= k10`（当前 end key），越界；`pop_front` 弹出 `(B2, None)`，无条件 swap。这次 `complete_current_delta` 会 `copy_to_end` 把 B1 里游标之后的剩余行全部复制，然后 commit 成 B1' 放进 `completed_blocks`；`fork(B2)` 得到开放 delta，`replace_block(B2, B2')`。`k12` 写入 B2'。若此时 builder 超过块大小阈值，`split_off_half` 会把已写内容对半切，后半段继续留在 `current_block_delta`，前半段 commit 进 `completed_blocks`，并用 `min_key()` 登记到稀疏索引。

### 删除即时序上的样子

若第 2 步改成 `delete(k12)`，动作几乎一样：`advance` 到 B2' 后调 `skip("p", k12)`。`copy_up_to` 从 B2 游标开始复制 key < k12 的旧行，遇到 k12 时游标 +1 然后 break，k12 这一行不进 builder。后续若有 `set(k13, v)`，仍在同一 delta 上，`copy_up_to` 从 k12 之后继续——k12 被彻底跳过，不会再出现。有序路径的删除不需要「先找到再标记删除」，它靠游标跳过实现，因此删除与新增在内存里是同一种单向推进。

### commit 时的最终封尾

第 3 步 `commit` 对整个 `Inner` 做 take，`complete_current_delta` 把 B2' 的 `old_block` 剩余行 `copy_to_end`，若超限则 `split` 成多块。每块在 `completed_blocks` 里被判空：空块调 `remove_block`（块数大于 1 时才真删），非空块 `set_count` 回填条目数。`apply_migrations_to_blockfile` 对新块做版本迁移后，`count` 求和交给 flusher。至此稀疏索引的 `forward` 与 `counts` 与磁盘上的块完全一致。

还有一个容易漏掉的时序：第 1 步的 `swap_current_delta` 里，`fork(B1)` 发生在 `replace_block(B1, B1')` 之前。也就是说，稀疏索引指向新 delta 的那一刻，新 delta 的字节已经在 `BlockManager` 的缓存里可用了。反过来先改索引再 fork 的话，并发读者可能按索引取到一个尚未就绪的块 ID，拿到 `BlockNotFound`。第 2 步换到 B2 时同理。reader 不拿 `Inner` 的锁，所以这条 write-ahead 顺序就是有序 writer 与并发读者之间唯一的同步协议——`Inner` 的单锁只串行化 writer 自己，保护不了读侧。

把这两点连起来看，有序 writer 的正确性其实压在三条不变量上：栈按结束键升序、游标只增不减、先让目标可用再让索引指向它。前两条由「调用方升序喂数据」这一前提支撑，第三条写死在 `swap_current_delta` 与 `complete_current_delta` 的语句顺序里。任何重构挪动了这三条，破坏的都不是性能而是查询结果本身。

## 关键取舍

**升序契约换掉查找与分区锁。** 无序 writer 每次 `set` 都要查稀疏索引、拿对应块的分区锁；有序 writer 只拿一把 `Inner` 锁、从队头弹出。收益是 O(1) 推进与更简单的并发模型，代价是调用方必须预排序。适合 compaction 这类天然按 key 顺序输出的场景，不适合随机更新的写入路径。

**debug 断言换掉运行时校验。** 顺序检查只写在 `#[cfg(debug_assertions)]` 里，release 构建不检查。这让热路径零开销，但意味着生产环境里倒序或重复键会静默破坏块内有序性，进而让所有二分查找给出错误结果。注释里的 `TODO: errors?` 说明这是已知欠账。

**单锁串行 vs 分区并发。** `Inner` 用一把 `tokio::sync::Mutex`，所有块的推进与写入被串行化；无序 writer 用 `AysncPartitionedMutex<Uuid>` 允许不同块并发写。有序模式牺牲并发度换状态一致性——三个字段必须作为一个整体原子推进，分成多把锁会让「换块」变成跨锁协议。

**游标传递 vs 整块复制。** `split_off_half` 把 `old_block` 与游标一起交给新 delta，避免重复复制；代价是这个字段的传递路径极易漏改。任何新分裂路径若不继承游标，都会让新 delta 重复写入前半段数据，且因为 builder 有序，重复键不会报错——只会静默产生双份。

## 边界与常见误解

**误解一：以为有序 writer 会检查每次 set 的顺序并报错。** 公开文档说「可能返回错误」，但实现里顺序检查是 `#[cfg(debug_assertions)]` 下的 `panic!`，release 构建完全没有这道检查。`TODO: errors?` 注释明说了这是待办。

**误解二：以为 `end_key` 是包含的。** 源码首行注释写明 end key is exclusive；比较条件也是「待写键 >= end_key 才换块」。等于上界的键属于下一个块，这个差一语义决定了分裂边界的正确性。

**误解三：以为 `delete` 会在已攒好的数据里找到并删除。** 实际是 `skip` → `copy_up_to`：目标键之前的行被复制，目标键被游标跳过，之后的键继续正常写。删除是「复制时不带上它」，不是「事后移除」。

**误解四：以为 `get_size` 反映块的完整大小。** 它只算 builder 已装入的部分，不含 `old_block` 尚未复制的行；注释明确要求先 `copy_to_end` 才能得到完整大小。`set` 的分裂判断刻意用这个不完整值，避免每写一行就复制整块。

**误解五：以为空块在 commit 时一定从稀疏索引删除。** `remove_block` 只在索引块数大于 1 时才真删，始终保留一个 dummy 块——注释解释这是为了兼容段的 open 逻辑（它只接受「全部初始化」或「全部未初始化」，不接受混合态）。

**误解六：以为 `from_root` 从 root 里读出了当前可写块。** 它只重建 `remaining_block_stack`，`current_block_delta` 设为 `None`；第一次写入通过 `swap_current_delta` 从栈里 fork 出目标块。这个延迟初始化让「打开后只读不写」的读者不必碰任何块。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/blockstore/src/arrow/ordered_blockfile_writer.rs` | `ArrowOrderedBlockfileWriter` | 有序 writer 主体：持有 Inner、block/root manager 与 id |
| `rust/blockstore/src/arrow/ordered_blockfile_writer.rs` | `Inner` | 三段状态：待写块栈、当前 delta、已封块 |
| `rust/blockstore/src/arrow/ordered_blockfile_writer.rs` | `advance_current_delta_and_get_inner` | 判断越界并从栈换块，含两条捷径与栈空 panic |
| `rust/blockstore/src/arrow/ordered_blockfile_writer.rs` | `swap_current_delta` | complete → fork → replace 的换块三步 |
| `rust/blockstore/src/arrow/ordered_blockfile_writer.rs` | `complete_current_delta` | copy_to_end + split + commit，封存当前 delta |
| `rust/blockstore/src/arrow/ordered_blockfile_writer.rs` | `set` / `delete` / `commit` | 有序写入、skip 删除、收尾回填计数 |
| `rust/blockstore/src/arrow/block/delta/ordered_block_delta.rs` | `OrderedBlockDelta` | 单向游标复制的有序 delta，debug 顺序断言 |
| `rust/blockstore/src/arrow/block/delta/ordered_block_delta.rs` | `split_off_half` / `min_key` | 当前块写满时切半，后半段继承 old_block 与游标 |
| `rust/blockstore/src/arrow/sparse_index.rs` | `add_block` / `replace_block` / `set_count` | 新块登记、块 ID 原子替换、commit 计数回填 |
| `rust/blockstore/src/types/writer_options.rs` | `BlockfileWriterMutationOrdering` | Ordered/Unordered 模式枚举与顺序契约文档 |
| `rust/blockstore/src/types/writer.rs` | `BlockfileWriter` | 上层枚举把 set/delete/commit 分派到有序 writer |

## 参考

- [Chroma 官方仓库](https://github.com/chroma-core/chroma)：`rust/blockstore/src/arrow/ordered_blockfile_writer.rs` 与 `ordered_block_delta.rs` 是有序写入的直接出处。
- [Arrow IPC 文件格式说明](https://arrow.apache.org/docs/python/ipc.html)：delta 提交时 `RecordBatch` 如何序列化成块文件。
- [Chroma Blockstore 源码目录](https://github.com/chroma-core/chroma/tree/main/rust/blockstore)：块、delta、provider 三层结构的入口。

## 与主核 / AI 的关系

主核的存储写入同样有「调用方保证有序，内部用游标推进」这类路径，对照这一页，五条工程启示：

1. **把前置条件写进类型或构造器。** Ordered 模式要求升序，但只在 debug 断言里检查；生产环境里错误输入会静默破坏不变量。给 agent 生成这类接口时，最好让类型系统表达「已排序」（例如 newtype 包装的 SortedIterator），而不是靠文档约定。

2. **单锁串行能极大简化状态机。** `Inner` 三个字段作为一个整体推进，一把 `tokio::Mutex` 就够了；拆成多把锁会引入跨锁协议。若状态本身是一个不可分割的概念，就让锁的粒度对齐它。

3. **write-ahead 顺序是并发协议。** `fork` 先于 `replace_block`、`add_block` 先于 `commit`，都是「先让目标可用，再让索引指向它」。给 agent 写缓存与索引双写逻辑时，这条顺序应当被抽成不可绕过的函数，而不是靠调用方记得。

4. **游标传递要显式建模。** `split_off_half` 继承 `old_block` 与游标，是分裂正确性的核心；这类「随对象一起搬走的状态」最好放进构造函数参数，避免后续新增路径时漏传。

5. **估算值与真实值分开命名。** `get_size` 刻意不含未复制的旧块数据，注释写得很清楚；把它命名成 `builder_size` 会更不容易误用。给 agent 的 API 里，字段与函数名应当直接暴露语义边界，而不是把约束藏在注释里。
