---
project: tantivy
feature: segment-manager-two-registers
title: "段管理器把候选段分成两个登记表：提交前是 uncommitted，提交时才整体换到 committed"
page_type: feature
schema_version: 2
refs:
  - path: src/indexer/segment_manager.rs
    symbols: [SegmentManager, SegmentRegisters, SegmentsStatus, segments_status, add_segment, end_merge, committed_segment_metas, remove_empty_segments, remove_all_segments, commit, start_merge]
  - path: src/indexer/segment_register.rs
    symbols: [SegmentRegister, get_mergeable_segments, segment_entries, segment_metas, contains_all, add_segment_entry, remove_segment, get, new]
  - path: src/indexer/segment_entry.rs
    symbols: [SegmentEntry, new, alive_bitset, set_meta, delete_cursor, segment_id, meta]
---

# 段管理器把候选段分成两个登记表：提交前是 uncommitted，提交时才整体换到 committed

## 先讲个场景

写完一批文档、还没 commit 时，段文件其实已经落在磁盘上了：`SegmentWriter::finalize` 会把倒排、列存、行存都写完。此时如果别人去读 `meta.json`，看到的还是上一次提交的段清单——新段根本不在里面。于是同一个进程里同时存在两类段：一类已经写进 `meta.json`，另一类只是文件存在、清单里还没有。

这就带来一个具体问题：合并要挑一批段时，怎么知道这批段是不是「同一个世代」？若把一批只写进磁盘、还没提交的段和一批已提交段混在一次替换里，替换完成后登记表就同时少了两边的旧段、多了一段新段，而清单要么漏掉新段、要么把已提交的旧段提前抹掉。tantivy 的答案是把「这批段属于哪个表」显式判定出来，再按那张表替换，而不是让合并自己去猜。

tantivy 用两个登记表来区分它们：`SegmentManager` 内部是 `uncommitted` 与 `committed` 两个 `SegmentRegister`。写入完成的段先进 `uncommitted`；提交时把两个表都清空、再把这一批段整体放进 `committed`；合并既可以发生在未提交段上，也可以发生在已提交段上，替换时按原来所在的表回填。为了确认一批段都在同一状态，管理器还提供 `segments_status`：一批段要么全在 `uncommitted`、要么全在 `committed`，否则返回 `None` 并打日志。这条约束是合并能安全替换的前提。

## 一句话职责

`SegmentManager` 持有一把 `RwLock<SegmentRegisters>`，`add_segment` 只往 `uncommitted` 加；`commit` 清空两张表再灌入 `committed`；`end_merge` 先用 `segments_status` 判定这批段属于哪张表，再从那张表删旧段、加新段；`committed_segment_metas` 在导出前丢掉已提交的空段（`num_docs() == 0`）。`SegmentRegister` 就是一张 `HashMap<SegmentId, SegmentEntry>`，提供按 id 取、按 id 删、以及把整表导出成 meta 或 entry 的方法。

## 机制是什么

### 两张表与一次状态判定

`SegmentRegisters` 只有两个字段，`segments_status` 的判断顺序是先看 `uncommitted.contains_all`、再看 `committed.contains_all`，都不满足就 `warn!` 并返回 `None`，日志里把两边的 id 都打出来。这个顺序对「同一批 id 同时出现在两张表」是宽容的：只要未提交表里齐全就按未提交处理。实现上没有为这种情况加独立分支，也没有断言禁止，所以它只影响合并回填到哪张表，不影响最终正确性——两张表里同名段在提交后都会被重整。

`contains_all` 用的是 `segment_ids.iter().all(|id| contains_key(id))`，因此空切片会返回真。这一点在本路径上不成问题，因为 `start_merge` 与 `end_merge` 都由调用方传入非空的段 id 列表；但若有人用空列表去问状态，会得到「全部在未提交表」的答复，而不是「无段可判」。

`SegmentRegister` 的 `get_mergeable_segments` 接收一个「正在合并的段 id 集合」，过滤掉这些 id 后返回其余段的 `SegmentMeta` 克隆。这个集合由 `SegmentUpdater` 侧维护，登记表本身不记录合并状态；也就是说「谁在合并」不属于段管理器的职责，它只负责按传入集合剔除候选。合并候选的这层过滤是唯一的排除来源，登记表里没有任何「状态」字段表示段正在被合并。

<figure class="wiki-viz" data-viz="tantivy-f23-segment-registers" data-kind="state-diff" data-title="未提交与已提交两张登记表：写入只进 uncommitted，提交时整体重排"></figure>

### 空段在导出清单时被丢掉

`committed_segment_metas` 先调 `remove_empty_segments()`，再返回 `committed.segment_metas()`。`remove_empty_segments` 遍历已提交表，把 `num_docs() == 0` 的段删掉。这意味着「零文档的段永远进不了 meta.json」：如果一批文档全被删成零文档，段在下次导出清单时就会消失；如果某次合并产出了空段，它同样不会被写进清单。未提交表不受这一步影响。

## 数据结构长什么样

### 登记表只存条目，条目自己带删除游标

| 对象 | 持有内容 | 本页关注的边界 |
|---|---|---|
| `SegmentManager` | `registers: RwLock<SegmentRegisters>` | 所有改动都走写锁；导出走读锁，但导出的语义依赖调用前先做一次写锁操作（清理空段）。 |
| `SegmentRegisters` | `uncommitted`、`committed` 两个 `SegmentRegister` | 只有这两张表；没有第三张「合并中」的表。 |
| `SegmentRegister` | `segment_states: HashMap<SegmentId, SegmentEntry>` | 按段 id 去重；同名段插入会覆盖旧条目而不是并存。 |
| `SegmentEntry` | `meta`、`alive_bitset: Option<BitSet>`、`delete_cursor: DeleteCursor` | 注释写明后两者是「瞬态」：位图反映本次提交时存活情况，游标之前的删除已体现在 `.del` 文件或位图里。 |

`SegmentEntry` 的字段注释交代了一条容易误读的语义：`delete_cursor` 表示「游标之前的删除已被反映」，而不是「这条游标指向的删除还没应用」。因此重建登记表时（`SegmentRegister::new`）直接给每个段配一份传入的游标克隆、位图设为 `None`，等于声明「这些段的删除状态已经完全落在文件里」，不需要再重放更早的删除操作。

`SegmentEntry` 还提供 `set_meta`：段的 `SegmentMeta` 可以被替换，而 `segment_id()` 是 `meta.id()` 的即时读取。于是「更新一个段的元数据」不需要删了再插，改完 `meta` 后 id 不变；插入同名段则直接覆盖整条条目，旧的 `alive_bitset` 与 `delete_cursor` 会一起被替换掉。

`SegmentRegister` 的读取接口分成「取 id」「取条目」「取 meta」三种粒度：`segment_ids()` 返回键的克隆，`segment_entries()` 与 `segment_metas()` 返回值的克隆或其中一部分的克隆。这三种都返回克隆而不是引用，原因是它们的结果要在释放读锁后继续使用——调用方拿到的是快照，登记表之后的增删不会影响它。`contains_all` 则是唯一一个只返回布尔的批量查询，供状态判定使用。

`SegmentRegister::new` 从一批 `SegmentMeta` 重建整张表，给每段配一份传入游标的克隆、位图设为 `None`。这条路径用在「刚从 `meta.json` 读出来」的场合：清单里的段在磁盘上已有 `.del` 文件，寄存器不需要再知道更早的删除，游标从头开始即可。它反过来也说明：登记表里的位图只在「本次提交前的未提交段」上有意义，加载已有索引时永远是空的。

### 登记表没有「正在合并」这一列

`SegmentEntry` 的三个字段里没有状态位，`SegmentRegister` 的 `HashMap` 也只按 id 索引。合并中的概念完全在段管理器之外：候选过滤靠外部传入的 id 集合，合并操作的存活靠 inventory 的 `TrackedObject`。因此同一个 `SegmentEntry` 在合并前后都是普通条目，只是被换到了另一张表或换成了新段的条目。这种分工让登记表保持为纯粹的「当前段清单」，代价是「某段是否正在合并」无法从登记表本身查到，得另问合并侧。

## 怎么实现的

### 提交是一次整表重建

`commit` 的顺序是 `committed.clear()`、`uncommitted.clear()`，然后对每个传入的 `SegmentEntry` 执行 `committed.add_segment_entry`。它不把未提交段「搬迁」过去，而是丢弃两张表的旧内容后重建已提交表。这样一来，提交前那些从未写进清单的段、以及已提交表里被合并掉的旧段，都会在这次重建中消失；传入的条目是新的事实来源。

`prepare_commit` 交上来的条目列表通常就是「当前仍活着的段」：已提交段加上本次写出的新段，空段在导出前会被剔除。这与「增量迁移」的差别在于语义：重建模式下，没有被列进去的段等同于不存在，而增量模式下漏掉一段只是它保留在旧表里。前者要求调用方把清单准备正确，后者会让错误悄悄累积。

`SegmentUpdater::save_metas` 与它配合：`committed_segment_metas()` 取的是已提交表，排序后装进 `IndexMeta` 再落盘。于是「清单里有什么」完全由 `committed` 决定，`uncommitted` 在清单层面不可见。

<figure class="wiki-viz" data-viz="tantivy-f23-segment-manager-flow" data-kind="flow-chart" data-title="新增段只进未提交表，提交时整表重建，合并则按原表回填"></figure>

### 合并按段所在的那张表回填

`end_merge` 先用 `segments_status` 判定这批旧段全在未提交表还是全在已提交表，拿不到判定就返回 `InvalidArgument`，注释说明这句错误「不一定代表 bug，也可能发生在 rollback 之后」。判定之后按那张表删掉旧段、并把新段条目加进**同一张**表。因此合并不会让段在表之间移动：合并在未提交段上做，结果仍在未提交表里等着下次提交；在已提交段上做，结果直接落在已提交表，等 `save_metas` 写清单。

`start_merge` 走的是同一把写锁：先调 `segments_status`，再把段条目的克隆取出来交给合并线程。取出的是克隆而不是引用，意味着合并期间对登记表的改动不会破坏合并方持有的数据；真正替换发生在新段就绪后的 `end_merge`。

## 一次操作里数据怎么变

设有两个已提交段 A、B，正在写入的段 C 还没提交。写入完成时 `add_segment` 把 C 放进未提交表，此时未提交表是 `{C}`、已提交表是 `{A, B}`。

这个状态本身要持续一段时间：`SegmentUpdater::schedule_add_segment` 把「加入条目 + 看要不要合并」作为一个任务递交到线程池，`FutureResult` 的 `wait()` 让写端 worker 阻塞到任务完成。所以在 C 被接纳之前，`finalize` 出来的段文件已经存在但登记表还看不到它；这一小段窗口里若进程崩溃，重启后读到的是旧清单，C 的段文件成为孤儿，由后续垃圾回收识别并删除。

用户调用 `commit`：`prepare_commit` 会先让写端 finalize，再把段条目交给 `commit`。`commit` 清空两张表，把 A、B、C 一起写进已提交表（若其中某段 `num_docs` 为 0，它在这一步仍在表里，要到导出时才被丢掉）。随后 `save_metas` 读已提交表、按 `max_doc` 降序排序，写进新的 `meta.json`。

若在一次未提交合并里把 C 与另一个未提交段 D 合并成 E：`end_merge` 判定这批 id 全在未提交表，于是从未提交表删去 C、D 并加入 E，已提交表不动。再提交时，已提交表重建为 `{A, B, E}`。

若在一次已提交合并里把 A、B 合成 F：`end_merge` 判定为已提交，直接在已提交表里删 A、B、加 F，未提交表不动；下一次 `save_metas` 写出的清单就从「A、B」变成「F」。这两种落点不同，但对外都只有当 `committed_segment_metas` 被导出时才成为事实。

`remove_all_segments` 是第三个破坏性操作：它直接清空两张表。`SegmentUpdater` 在 rollback 路径上调用它，于是登记表回到「什么都没有」，后续再由调用方重新登记；这也是为什么 `end_merge` 的错误文案会提到 rollback——合并期间旧段可能已经被整体清掉了。

还有一处容易忽略的时序：`end_merge` 与 `start_merge` 都在同一把 `RwLock` 上取写锁，所以「判定状态、删旧段、加新段」三步在一段临界区内完成，不存在别的线程看到「旧段已删、新段未加」的空档。合并线程实际写文件的时间不在这把锁里——它只持有条目克隆，写完后才回来做替换。

## 关键取舍

- **用两张表而不是一张表加状态字段。** 提交与合并都是「整批替换」，用两张表让「这批段属于哪个世代」变成一个可以直接判定的事实，判定函数只是两次 `contains_all`。代价是同一批 id 同时存在于两表时的判定只按顺序取先满足者，语义依赖调用方保证不出现这种情形。
- **提交做整表重建而不是增量迁移。** 一次提交里哪些段在、哪些不在，由传入条目一次性决定，避免「搬迁了一半」的中间态；代价是提交时 `commit` 必须持有全表写锁，重建期间所有读取被挡住。
- **导出前顺手清理空段。** 空段不进清单，省掉搜索时的无效打开；代价是这一步要拿写锁，于是 `committed_segment_metas` 名义上「读」，实际上先做了写操作；它也因此不能在一个只读持锁期间被调用。

## 边界与常见误解

- **未提交表里的段不是「还没落盘」。** 段文件在 `finalize` 时已经完整写出，未提交只是指「清单里还没有」；把 uncommitted 当成「内存中的段」会误判磁盘占用与崩溃恢复的起点。
- **`segments_status` 返回 `None` 不等于数据丢失。** 它表示这批 id 在两张表里都不齐全，常见于 rollback 之后或调用方传错了 id；`end_merge` 把这个情况当作参数错误返回，而不会尝试「尽量合并已有的那些」。
- **提交不会把未提交表里的段搬到已提交表的事实告诉任何观察者。** `commit` 是一次整表清空加重建，原有的条目对象被丢弃；只在未提交表里存在的段，如果没被传入这次提交，就彻底从登记表消失，尽管它的文件可能还在磁盘上。
- **`committed_segment_metas()` 名义上是读，实际先写。** 它先调 `remove_empty_segments`，而后者要拿写锁改已提交表；因此在一个只持有读锁的期间调它，会与外层锁冲突或触发锁升级，不能当作纯查询使用。
- **空列表问状态会得到「全在未提交表」。** `contains_all` 对空切片返回真，`segments_status` 先问未提交表，于是空输入被判为 `Uncommitted` 而不是「无段可判」；调用方必须自己保证传入的 id 列表非空且确有段。

## 源码落点

- [段管理器的两张表与状态判定](/D:/opensource-repos/search/tantivy/src/indexer/segment_manager.rs#L11-L53)：`SegmentRegisters`、`SegmentsStatus` 与 `segments_status` 的判定顺序。
- [新增、提交与空段清理](/D:/opensource-repos/search/tantivy/src/indexer/segment_manager.rs#L117-L144)：`remove_empty_segments`、`remove_all_segments`、`commit` 的整表重建。
- [合并的开始与收尾](/D:/opensource-repos/search/tantivy/src/indexer/segment_manager.rs#L146-L221)：`start_merge` 取条目克隆、`end_merge` 按原表回填、`committed_segment_metas` 的导出。
- [登记表的增删查与候选剔除](/D:/opensource-repos/search/tantivy/src/indexer/segment_register.rs#L42-L101)：`HashMap` 结构、`get_mergeable_segments` 的集合过滤与 `new` 的游标初始化。
- [段条目的瞬态字段语义](/D:/opensource-repos/search/tantivy/src/indexer/segment_entry.rs#L8-L63)：`alive_bitset` 与 `delete_cursor` 的注释，以及 `set_meta` 不改 id 的写法。

## 参考

- [tantivy 源码：segment_manager.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/indexer/segment_manager.rs)：本页依据的源码位置；未在本机编译 tantivy，未运行其 Rust 测试。
- [tantivy 架构说明](https://github.com/quickwit-oss/tantivy/blob/main/ARCHITECTURE.md)：段、清单与写入器的总体分工；本页只用它做交叉核对，不引用未验证的性能结论。

## 与主核 / AI 的关系

「一批新数据什么时候对外可见」在 tantivy 里对应两个不同的表：写入完成的段进入未提交表，清单只从已提交表导出。任何依赖「提交后即可读」的流程都必须把这两级分开看，而不是把段文件存在当成索引已更新。对以检索索引为上下文来源的模型流程而言，这一区分意味着一次提交与一次 reload 之间仍可能有段时间只能看到旧段；判断数据新鲜度应看清单里的 opstamp 与段集合，而不是看磁盘上有多少段目录。
