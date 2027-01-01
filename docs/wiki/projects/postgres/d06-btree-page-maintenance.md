---
project: postgres
feature: btree-page-maintenance
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/nbtree/nbtpage.c
    symbols: [_bt_initmetapage, _bt_vacuum_needs_cleanup]
  - path: src/backend/access/nbtree/nbtsplitloc.c
    symbols: [_bt_findsplitloc]
  - path: src/backend/access/nbtree/nbtutils.c
    symbols: [_bt_mkscankey, _bt_killitems]
  - path: src/backend/access/nbtree/nbtdedup.c
    symbols: [_bt_dedup_pass, _bt_bottomupdel_pass]
---

# B-tree 页维护与去重

<figure class="wiki-viz" data-viz="postgres-d06-btree-page-maintenance" data-kind="flow-chart" data-title="B 树页维护：元数据页、分裂点、去重与 kill items"></figure>

## 一句话职责


B-tree 页维护初始化索引元数据、为写入选择分裂边界，并在页内回收或压缩索引项以控制空间增长。

B 树页维护关注叶页内容的健康：`_bt_initmetapage` 与 `_bt_vacuum_needs_cleanup` 管元数据页里的统计与清理触发，`_bt_findsplitloc` 为分裂挑选把空间分得合理的切分点，`_bt_dedup_pass` 把重复键合并为 posting tuple，`_bt_bottomupdel_pass` 在插入时请堆表判断已死的 TID 并删除，`_bt_killitems` 把扫描观察到的死项标记为 `LP_DEAD`。

## 先讲个场景

B 树索引里的每一页都承载着一批有序的索引项。除了树结构本身的变化（分裂、根增高），页的内容也会随着数据的更新而「变脏」：一行的旧版本死了之后，指向它的索引项并不会立刻消失（只有 vacuum 才会删除它）；还有一种更常见的情况 —— 大量行有相同的键（比如一个“状态”列只有几个取值），于是同一页里出现成堆的键相同的索引项。前一种让页里堆着死项、后一种让键被重复存了很多遍。两者都让页能装的有效索引项变少：树更高、扫描要检查的项更多、I/O 也更多。
针对这些问题，B 树有几条维护路径。**去重**（dedup）把同一页里键相同的索引项合并成一个「posting tuple」：键只存一份，后面跟一串堆位置（TID）。**插入时自底向上的删除**：当一页放不下新项时，B 树不立刻分裂，而是请堆表看看这一页里那些 TID 是否对应的堆行都已经死了；死了的索引项可以删掉，腾出空间，可能就不必分裂了。**杀掉已死的项**（kill items）：扫描读一项时发现它指向的堆行已经对任何人不可见，就在离开页之前试着把它标成死（`LP_DEAD`），这样后面的扫描直接跳过。此外元数据页（文件第 0 块）记录着根的位置、树的高度、上次清理的统计与一个「能否去重」的标志，供这些维护与定位使用。
这一页讲这些维护路径：元数据页的字段与清理触发、分裂点怎么选、去重与自底向上删除、以及扫描时的 kill items 与它的安全核对。它不讲插入的完整流程与向上传播（上一页），也不展开 vacuum 扫描整棵树的细节。

## 数据结构长什么样

### 元数据页 `BTMetaPageData`

B 树文件的第一个块（块号 0）是元数据页，它没有普通的索引项，页里存的是一个结构：`btm_magic`（魔数，检查文件是否损坏）、`btm_version`（版本，目前为 4；版本 3 及以前不支持 heap TID 作为键的一部分，读旧版本时要兼容处理）、`btm_root` 与 `btm_level`（根页块号与树的层数）、`btm_fastroot` 与 `btm_fastlevel`（「fast root」：当根只有一个子页时，可以沿着唯一的孩子往下走，直接从一个更高的层开始查找，避免多读那几层）、`btm_last_cleanup_num_delpages`（上次清理删除了多少不能回收的页）、`btm_last_cleanup_num_heap_tuples`（上次清理时估计的堆元组数，已弃用，仍保留兼容）、`btm_allequalimage`（这个索引的所有列是否都是“等值即同图”的，即数据类型与操作符是否满足可以安全地合并相同键的条件）。访问宏 `BTPageGetMeta(page)` 取得这个结构。元数据页自己的 opaque 标为 `BTP_META`。

### 页内的 `LP_DEAD`、posting tuple 与普通项

页里的行指针可以是：普通项（指向一个索引元组）、`LP_DEAD`（曾是一个索引项，已知已死，等待 vacuum 物理回收，读取时跳过）、`LP_UNUSED`（未用空间）、`LP_REDIRECT`（重定向到同页的另一个偏移；见于某些旧格式或特殊操作）。posting tuple（去重后的结果）是一个索引元组，但它的 `t_info` 中 AM 保留位标记了它是 posting，并且尾部还带了一个 `ItemPointerData` 数组（附加的一组 TID），键列只存一遍。页头里也带着 `pd_lower`/`pd_upper` 等通用字段，B 树另用页的 opaque 存层级与链接等。`BTScanOpaque` 里则有 `killedItems`（上次读页时观察到死项的数组）与 `numKilled`，它们把「扫描观察到的」与「随后去核对的」分开，因为扫描时只持有页的读锁，不能当时就改页。

### 分裂点的选择要看的量

`_bt_findsplitloc` 在页上枚举候选位置时，需要页面上的项大小与空闲空间、新项的尺寸与它插入的位置，以及「这个页是不是最右页」（若是，会用到关系选项里的 `fillfactor`）。它还会生成两个「边界」结果：空白空间在两个页之间的各种分配情况下，两页各自剩余字节数。比较的目标函数是让两边余量的较小者尽量大（均衡），而最右页的目标是给右端留出某个目标空闲。后缀截断则是在内部页做 pivot 时，把键截成「足以区分左右」的最短前缀以省空间。

## 机制是什么



叶页既承载键与 heap TID，也可能带有 dead line pointer 或把重复键 TID 合并为 posting tuple；metapage 保存根位置、层级和清理历史等结构信息。split 选择需考虑插入项、左右页空间和后缀截断，dedup 与 bottom-up deletion 则是减缓叶页因重复值或 UPDATE 版本 churn 而膨胀的维护路径。

本机制不覆盖完整的树插入传播与扫描过程。`_bt_mkscankey` 虽在 `nbtutils.c` 构造扫描/插入比较用键，本页只把它作为页维护相关的键表示工具提及；`_bt_killitems` 根据扫描观察到的 TID 可回收状态设置 dead hint，真正安全删除仍需依靠 vacuum/table-AM 与可见性规则，不能仅凭扫描命中就物理删除。

这些维护路径有一个共同的主题：**在物理层腾空间，同时不破坏并发读者与可见性规则**。去重是「无损压缩」，它减少的是键的重复存储；bottom-up deletion 与 kill items 是「回收已死项」，但决定「死」的权威不在 B 树而在堆表（可见性是堆元组与快照的事），所以 B 树要么请堆表判断（插入时），要么只把扫描观察与提示记下来并小心核对（kill items）。分裂点的选择则是为了「不要刚分完又满」：按剩余空间而不是项数来评价。

这些维护路径有一个共同的主题：**在物理层腾空间，同时不破坏并发读者与可见性规则**。去重是「无损压缩」，它减少的是键的重复存储；bottom-up deletion 与 kill items 是「回收已死项」，但决定「死」的权威不在 B 树而在堆表（可见性是堆元组与快照的事），所以 B 树要么请堆表判断（插入时），要么只把扫描观察与提示记下来并小心核对（kill items）。分裂点的选择则是为了「不要刚分完又满」：按剩余空间而不是项数来评价。

还有一层是「何时值得做」：这些路径都发生在已经有压力的时候（插入放不下了才去重与请堆表删；扫描已经读到死项才标记；vacuum 发现上次之后有变化才扫全树）。也就是说，维护不是常态的定期动作，而是嵌在其他操作的缝隙里、以「不做白不做、做不成也没关系」的姿态进行，只有代价明显大于收益时才主动投入。

## 怎么实现的


1. `_bt_initmetapage` 初始化 page header、`BTMetaPageData` 中 root/level、fast root/level、cleanup 统计及等值图像标志，并将 page opaque 标为 metapage。
2. vacuum cleanup 可通过 `_bt_vacuum_needs_cleanup` 读取 metapage 当前版本与上次清理统计，决定在没有 bulk-delete 删除项时是否仍需执行清理；旧版本元数据在读取时需兼容升级。
3. 写入空间不足时 `_bt_findsplitloc` 枚举可能的分割位置，估算新 tuple 纳入后的左右可用空间，并在空间均衡优先的前提下考虑 suffix truncation；最右页还参考 leaf fillfactor，避免递增键插入产生不合适的填充状态。
4. 扫描在离开叶页前可将确认不可见的 TID 记录在 `BTScanOpaque.killedItems`，`_bt_killitems` 重新获取目标页写锁并核对 item 是否仍在原位；若 tuple 已移动或页面变化便放弃标记，避免错标并发修改后的记录。
5. 插入遇到页面空间压力时，`_bt_bottomupdel_pass` 把重复键形成的候选区间交给 table-AM 判断哪些 heap TID 已可删；空间目标只是建议，随后按剩余空间决定是否跳过去重。
6. `_bt_dedup_pass` 将重复键的多个 heap TID 收拢为 posting list tuple，保留键值并压缩 TID 存储；涉及页修改时按 B-tree WAL 与页锁协议写回。若回收不足，调用方仍可继续 split。

关于并发安全还有两点。一，去重与 bottom-up deletion 都在调用者已持页写锁的情况下运行，并且要把页的改动以 B 树自己的 WAL 记录写出（记录里包含被改的那一页与改动后的偏移布局）；这让重放可以一致地重建出同样的页。二，kill items 之所以要「重新拿写锁并核对」，是因为扫描读页时只持有读锁，而把「已死」记下来到真正去改页之间可能已经过了很久（上层回表取行、执行器处理、甚至等锁），这期间页可能被其他写入改变。核对的方法是比较若干层信息：页号是否一致、页的 LSN 或「被删除的项计数」是否表明有人改过（源里用 `btpo_flags`、`maxoff`、以及 `_bt_kill_prior_item` 之类的比较）、以及那个偏移处的行指针是否还是普通项。只要有一点不对，就放弃该批标记 —— 这不是错误，只是错过一次回收机会。

## 一次操作里数据怎么变

### 元数据页的初始化与清理判断

`_bt_initmetapage(page, rootbknum, level, allequalimage)` 在新建索引时初始化第 0 块：清零、设 `BTMetaPageData` 的魔数与版本、根块号与层数（通常根就是 1、层数为 1），fastroot 与 fastlevel 与根相同，清理统计置零，`allequalimage` 取当前索引的「全列等值即同图」性质；把页头设成普通的干净页并把 opaque 置 `BTP_META`。

`_bt_vacuum_needs_cleanup(rel)` 是 vacuum 结束时的决策：是否需要对这个索引跑一次完整的清理扫描（`btvacuumscan`）。它读元数据页里的清理统计（`btm_last_cleanup_num_delpages` 等）与目录里的 `reltuples`，若上次清理后没有删除多少页、并且近期没有明显的死项（比如这一版本的删除计数为 0），就认为不需要扫描整棵树。返回布尔值。

### 分裂点的选择

`_bt_findsplitloc(rel, origpage, newitemoff, newitemsz, newitem, isrightmost, ...)`：它先确定页上各项的尺寸（从行指针里取），并决定新项插入后的「有效序列」。然后它把页看作一个可能的切分点序列（对每个合法位置 i，左边的项是 0..i、右边是 i+1..末尾，如果新项属于左/右就把它算进去）。对每个候选，估算两边各剩多少空闲空间（要扣掉页头和高键的开销；若右边要放一个高键，它也会占空间）。**普通页**的目标是让「较小的一侧剩余空间」尽可能大（也就是两边较均衡）；**最右页**则希望右边留出一个填充目标（`fillfactor` 决定的余量）以方便后续在右端追加。选择时还要保证两边都不会剩下少于最低限度的空间（否则放了新项以后一侧可能完全空或太空）。内部页的分隔键可以应用后缀截断：选中的分隔键尽可能短（只保留区分左右的列）。最后把选中的位置返回（`firstrightoff` 就是这个偏移：从这个偏移开始的项移到新右页）。

### 去重

`_bt_dedup_pass(rel, buf, newitem, newitemsz, is_bottomup, ...)`：在调用者持页写锁时运行。它扫描页里的项，识别出「键相等」的连续区间（等值区间）。对每个区间里长度超过阈值的一组，可以把它们的 heap TID（普通项一个，posting 项多个）集中进一个 posting list，成一个 posting tuple 放到区间的开头或第一个位置。注意这个操作会改变页内偏移：被合并的那些项被删掉、由新的 posting tuple 取代。页的空间因此被腾出来。去重的前提是这个索引能安全使用去重（`allequalimage` 与版本），否则等价键的存储可能有跨类型等值的不一致。如果传入了一个新项（插入时的去重优化），它也可能被纳入去重。若去重后仍没有足够空间，调用方仍会选择分裂（去重并不保证避免分裂）。

### 自底向上的删除

`_bt_bottomupdel_pass(rel, buf, heapRel)`：在插入发现空间不足时调用（如果索引与堆的关系允许这种操作）。它找出页里「重复键」的区间（键相同的连续项 —— 这些项往往是同一逻辑行的多个版本或者热点值），把这些区间里候选的 TID 交给堆表访问方法的一个回调，让堆表判断这些 TID 指向的堆行「现在是否能被删」（从可见性角度：对所有快照都不可见、且不再被任何需要的事务引用）。堆表返回一个结果集（哪些 TID 可以删）。B 树根据这个结果把这些 TID 从索引项里删去（整项删掉，或从 posting list 中去掉相应 TID），从而释放空间。注释强调了这个结果是建议性的：堆表不一定要给出所有可删的；即使删了可能还不足够让新项放入（此时走分裂）。这条路径不产生「索引认为某行已死」的独立判断 —— 判断由堆表做。

### 杀掉已死的索引项（killed items）

扫描在叶页上一边读索引项一边（通过堆表回表）发现某个 TID 的行已经不可见且已经死（不是「刚死」或还有快照可见）。`heapam` 这侧会在确认之后通过 `scan->kill_prior_tuple` 之类的提示通知索引 AM（见 c15）。B 树把这种「上一个返回项已死」的请求记在自己的状态里（`BTScanOpaque` 的 `killedItems` 数组与 `numKilled`）。在离开这一页（或需要换页）之前，它调用 `_bt_killitems(scan)` 来落实：先释放读锁再用写锁重新获取那一页；核对页内那些被记录的偏移上的行指针仍然是普通项，而且对应的索引项还是原来那个（块号与偏移仍匹配、页没有被重新整理）；确认无误才把相应的行指针置为 `LP_DEAD`，并记一条 WAL 记录（页的 LSN 更新、标脏）。如果在重新取锁后页已变化（分裂过、被 vacuum 整理过、项被移走），就放弃这一批的标记。注释说这是「宁可漏掉一次，也不能错标」的保守策略。另外，事务若在恢复中开始（`xactStartedInRecovery`）则不做这个动作。

## 边界与常见误解

- 以为扫描发现一项死了就把它删掉：不会。扫描只在确认之后把它标成 `LP_DEAD`（一个提示），物理删除要等 vacuum。
- 以为 `_bt_killitems` 不需要核对：需要。它会重新拿写锁并检查页有没有变、偏移上的项是否还是原来的那个；变了就放弃。
- 以为 kill items 在任何事务里都能做：恢复中开始的事务不能做，以免与恢复中其他状态的判断冲突。
- 以为去重会丢信息：不会，所有 TID 都保留在 posting list 里；只是键只存了一份。
- 以为任何索引都能去重：不是。需要索引的列都满足「等值即同图」（`allequalimage`），否则同值但不同表示的键不会被合并。
- 以为插入时页满一定分裂：会先尝试去重或请堆表判断删除已死 TID；空间实在不够才分裂。
- 以为 bottom-up deletion 的判断是 B 树做的：不是，是堆表按可见性规则作答，B 树只按答案删除。
- 以为分裂点是页的中点：不是。按「放入新项后两边剩余空间」来评价，最右页还看填充因子。
- 以为元数据页与根页是同一个页：不是。第 0 块是元数据，根通常在块 1（但根分裂后根块号会变，记录在元数据里）。
- 以为 fastroot 是另一棵树：不是，是沿着「根只有一个孩子」的链往下得到的更矮的起点。
- 以为 vacuum 每次都会扫描整棵 B 树：不是，`_bt_vacuum_needs_cleanup` 会根据上次清理的统计决定是否需要。
- 以为 posting tuple 的 TID 在堆里相邻：不是，它们只是「同一个键的若干堆位置」，与堆中的顺序无关。

## 关键取舍


- **源码事实：**bottom-up deletion 让 table-AM 判断可删除 TID，并且其返回对是否避免 split 是 advisory；dedup 在没有足够空间时可继续让调用方 split。**架构推论：**把 heap tuple 可见性裁决留给 table-AM，避免索引 AM 自行推断 MVCC；代价是要跨层协作，若 B-tree 自行判定删除会缺少 heap/table-AM 的完整安全语义。
- **源码事实：**dead hint 先按扫描记录的位置回访页面，若 TID 已移动或不再匹配则放弃处理。**架构推论：**宁可漏掉一次可回收机会，也不因并发 split/插入而误标有效项；无条件按旧 offset 写 dead 标记实现更省检查，但可能破坏索引内容。
- **源码事实：**split 点平衡插入后的空闲空间，并对最右页另行考虑 fillfactor 与后缀截断。**架构推论：**目标不是让两边 tuple 数相等，而是减少新项所在一侧很快再次分裂的风险；固定中点拆分更简单，但会忽略 tuple 尺寸与右端追加负载。

- **去重（posting tuple）**：省空间、减少页数；代价是读时要展开、写时要维护合并与拆分。
- **bottom-up deletion 请堆表判断**：判断权威放在有 MVCC 知识的那一侧；代价是跨层回调、插入变慢。
- **kill items 只在核对通过时标记**：不会错标并发修改后的项；代价是可能错过回收机会。
- **按剩余空间而不按项数选切分点**：新项所在一侧不会很快又满；代价是算法复杂。
- **最右页按填充因子留空**：递增键的追加更快；代价是右端页平均更空。
- **元数据页上的清理统计**：vacuum 可以跳过无必要的全树扫描；代价是统计滞后时可能多做或少做一次。
- **fastroot**：读路径不必走那些只有一个孩子的顶层；代价是维护 fastroot 的更新（在根变化时要一并更新）。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/nbtree/nbtpage.c` | `_bt_initmetapage` | 写入初始 metapage 内容与 page opaque 标志。 |
| `src/backend/access/nbtree/nbtpage.c` | `_bt_vacuum_needs_cleanup` | 根据 metapage 版本和上次清理状态判断额外 cleanup 需求。 |
| `src/backend/access/nbtree/nbtsplitloc.c` | `_bt_findsplitloc` | 根据空间、填充目标和截断机会选择切分位置。 |
| `src/backend/access/nbtree/nbtutils.c` | `_bt_mkscankey` | 从 tuple/关系元数据构造 B-tree 比较键，供定位代码使用。 |
| `src/backend/access/nbtree/nbtutils.c` | `_bt_killitems` | 重核扫描记录的页内位置并设置可回收 dead hint。 |
| `src/backend/access/nbtree/nbtdedup.c` | `_bt_dedup_pass` | 把重复键项转为更紧凑的 posting list 表示。 |
| `src/backend/access/nbtree/nbtdedup.c` | `_bt_bottomupdel_pass` | 将候选重复键 TID 交由 table-AM 安全删除以回收页空间。 |

## 参考



- [PostgreSQL 文档：B-tree 索引](https://www.postgresql.org/docs/current/btree.html) —— 说明 B-tree 键、重复项与索引行为。
- [PostgreSQL 官方源码：B-tree 去重](https://github.com/postgres/postgres/blob/master/src/backend/access/nbtree/nbtdedup.c) —— 对照 posting list 与 bottom-up deletion 的页空间回收实现。

- [PostgreSQL 源码：nbtpage.c](https://github.com/postgres/postgres/blob/master/src/backend/access/nbtree/nbtpage.c)
- [PostgreSQL 源码：nbtsplitloc.c](https://github.com/postgres/postgres/blob/master/src/backend/access/nbtree/nbtsplitloc.c)
- [PostgreSQL 源码：nbtdedup.c](https://github.com/postgres/postgres/blob/master/src/backend/access/nbtree/nbtdedup.c)
- [PostgreSQL 源码：nbtutils.c](https://github.com/postgres/postgres/blob/master/src/backend/access/nbtree/nbtutils.c)

- [PostgreSQL 源码：nbtpage.c](https://github.com/postgres/postgres/blob/master/src/backend/access/nbtree/nbtpage.c)
- [PostgreSQL 源码：nbtsplitloc.c](https://github.com/postgres/postgres/blob/master/src/backend/access/nbtree/nbtsplitloc.c)
- [PostgreSQL 源码：nbtdedup.c](https://github.com/postgres/postgres/blob/master/src/backend/access/nbtree/nbtdedup.c)
- [PostgreSQL 源码：nbtutils.c](https://github.com/postgres/postgres/blob/master/src/backend/access/nbtree/nbtutils.c)

## 与主核 / AI 的关系


暂无直接对应。可借鉴“索引维护提出候选、heap/table-AM 决定可删性”的职责切分，具体删除条件需由主核自身事务与可见性协议定义。

这一组机制共同展示了「把判断留给知道的人、把改动留给能负责的人」的分工：B 树知道页怎么布局，堆表知道行是否还活着，vacuum 知道什么时候可以物理回收。kill items 与 bottom-up deletion 都把「这个 TID 是否已死」的判断交给堆表或扫描时的可见性检查，而索引只负责在核对无误的前提下应用。另一个值得借鉴的是「按最坏情况保守」：宁可漏掉一次标记，也不错标一个可能还有用的索引项。

