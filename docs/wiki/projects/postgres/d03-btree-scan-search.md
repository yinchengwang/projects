---
project: postgres
feature: btree-scan-search
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/nbtree/nbtree.c
    symbols: [btgettuple, btbeginscan]
  - path: src/backend/access/nbtree/nbtsearch.c
    symbols: [_bt_search, _bt_compare]
  - path: src/backend/access/nbtree/nbtreadpage.c
    symbols: [_bt_readpage, _bt_start_array_keys]
---

# B-tree 扫描与搜索

<figure class="wiki-viz" data-viz="postgres-d03-btree-scan-search" data-kind="flow-chart" data-title="B 树扫描：从根到叶的搜索与叶页上的顺序匹配"></figure>

## 一句话职责


B-tree 扫描把有序索引键约束转成叶页上的候选 heap TID，并按扫描方向逐项推进。

B 树扫描由 `btbeginscan` 建立私有状态，`btgettuple` 每次经 `_bt_first`/`_bt_next` 返回一个匹配的 TID；搜索由 `_bt_search` 自根向叶定位，`_bt_compare` 做键比较，`_bt_readpage` 在叶页里筛出匹配项，`_bt_steppage` 沿兄弟页推进。

## 先讲个场景


B 树索引是数据库里最常用的索引类型。它是一棵按索引键排好序的多层树：内部页里放着一组分隔键，指向子页；叶页里放的是按顺序排好的索引项（每条带着它指向的堆表位置 TID）。范围查询时，要做的第一件事是找到「符合条件的第一个索引项在哪一页的哪个位置」，然后从这个位置按顺序读出后面所有满足条件的项，直到越过了条件。
这个过程中有两个部分：一是沿着树从根走到正确的叶页（还要处理并发下页被分裂、键被移到了右边的页里的情况）；二是在叶页里检查每一项是否满足查询的条件（可能是一组扫描键，也可能有「同一行多个列按字典序比较」这样的复合比较），把满足的项的 TID 交给上层；一项不够再沿叶页之间的链走到右边的页或左边的页继续。
这一页讲的是 B 树索引的**读**这条路径：扫描的私有状态、_bt_search 如何下降、_bt_compare 如何比较键与页上的项、_bt_readpage 如何检查出匹配项、如何沿兄弟页推进、什么时候可以停下来，以及上面提到的并发与特殊情形。它不涉及插入、页分裂、去重（dedup）与 vacuum（那些是其它机制），也不涉及扫描键在进入 B 树之前怎么被规范化。

## 数据结构长什么样


### 扫描的私有状态与公开描述符

通用层分配给索引 AM 的是一个 `IndexScanDesc`（含快照、键数组等，见上一节），B 树在 `btbeginscan` 里给它配上自己的私有状态 `BTScanOpaqueData`，存在 `scan->opaque` 里。这个结构里有：当前页的缓冲（`bt_currbuf` 之类）、当前扫描的页内位置（`bt_curr` 与 `bt_numcurr`，后者是本次从该页收集到的匹配项数）、用于查找的搜索键（`BTScanInsertData`：称为 `itup_key`，由 `_bt_first` 从 `ScanKey` 构造的「插入型键」）、关于原语扫描与数组键的状态、mark/restore 保存的位置等。

### `BTScanInsert`：为何搜索用一个「插入型键」

`_bt_search` 拿到的键 `BTScanInsert` 是为「插入位置」设计的结构：里面有一个模拟的元组（只包含参与比较的那些属性，外加一个 heap TID），以及这个模拟元组的属性数、是否是 pivot 等。搜索时寻找的是「第一个大于等于这个键的项」的位置；在内部页上则找「子页的键范围可能包含这个键」的那一项。使用插入型键的好处是搜索与插入走同一套比较逻辑与二分函数，使「扫描该怎么定位」与「插入该放哪里」保持一致 —— 尤其是当键可能有前缀截断、多属性、DESC 与 NULL 顺序时。

### 页上的元组与 posting list

叶页里的索引项一般是普通的 `IndexTuple`，指向一个堆位置。在去重（dedup）做过的页里还有另一种项：posting tuple（一项里带一个 TID 数组，表示多个堆行在这一页里是一组相同的键）。`_bt_readpage` 遇到 posting tuple 会把它展开成多个 TID（`_bt_setuppostingitems` 等），因此上层的 `btgettuple` 仍然逐次给出一个 TID。pivot 元组则只在内部页上出现，描述各子页的键范围。这些元组类型由 `t_info` 里的 AM 保留位来区分。

### 搜索键为何长成「插入键」的样子

`_bt_search` 的第三个参数是 `BTScanInsert`。它本来是给插入用的：里面装着一个「虚构的」索引项（只含键列的 Datum 与一个堆 TID 占位），配合属性个数与若干标志（是否为 pivot、是否比较堆 TID 等）。扫描复用它是为了两点：一是范围条件（比如 `a > 5`）需要一个起始点，「从哪个键开始」正是一个插入位置问题 —— 找到「第一个大于等于 5 的项」就意味着 `a > 5` 的第一个可能匹配项往后（还需要在页检查时确认严格大于）；二是与插入共用同一套 `_bt_compare`，因此扫描对「排序」的理解与插入数据的顺序不可能不一致。

### 页上的两种元组与 `t_info` 的 AM 位

内部页里的是 pivot 元组：它们的键是子页中键的一个下界（或上界），不指向堆行；`t_tid` 字段被用来存子页的块号（对最右页是特殊的最大标记）。叶页里的是普通索引项，或去重后形成的 posting tuple（`t_info` 里的 AM 保留位用来标记它是 posting tuple，它的尾部带一个 `ItemPointerData` 数组）。这些区分由 B 树自己的宏（`BTreeTupleIsPosting`、`BTreeTupleIsPivot` 一类）完成，通用索引层只看到「索引元组」。

### 收藏匹配项的数组

`_bt_readpage` 不是立即把匹配项交给上层，而是先把它们（准确说是它们在页里的位置或元组指针）放进 `BTScanOpaque` 里的一个数组，`btgettuple` 之后逐次取。这样做的原因是页的锁与 pin 可以在一次读页后被释放（`btgettuple` 返回给上层后，上层会去回表、可能很久才回来要下一项）—— 但注意释放是有条件的，若还要从同一页继续取下一项，就必须保留 pin 与锁直到那一页的项取完。这也是「何时可以提前放 pin」这一条件讨论的由来。

## 机制是什么



扫描入口分为 AM 私有初始化、键规整、根到叶定位和叶页匹配读取。`_bt_search` 负责找到可能包含目标键的第一张叶页，`_bt_compare` 按 opclass 比较函数、排序方向、NULL 规则及必要时 heap TID 比较页内键；`_bt_readpage` 收集当前叶页符合 scan keys 的 TID。后续通过右/左 sibling 页面推进，键约束允许时可停止扫描。

扫描机制不负责插入、页分裂或键预处理本身；预处理由相邻机制规整键，插入另有写路径。B-tree AM 的普通 tuple 扫描声明非 lossy；executor 随后仍须按 snapshot 对 heap tuple 做可见性判断。数组键可能驱动多个 primitive scan，bitmap 回调则由专门路径输出 TID。

把 B 树扫描拆成两半会更好记：**定位**（树内下降）与**走页**（叶层上的顺序读）。定位只需要一次，它把「键的范围应该落在哪一页」回答出来；走页则可能跨很多页，每一步都在「这一页还有没有匹配项、要不要去右/左兄弟、什么时候可以停」之间判断。两个部分都依赖同一套 `_bt_compare`，所以「排序是什么」这件事只有一个实现。

把 B 树扫描拆成两半会更好记：**定位**（树内下降）与**走页**（叶层上的顺序读）。定位只需要一次，它把「键的范围应该落在哪一页」回答出来；走页则可能跨很多页，每一步都在「这一页还有没有匹配项、要不要去右/左兄弟、什么时候可以停」之间判断。两个部分都依赖同一套 `_bt_compare`，所以「排序是什么」这件事只有一个实现。

`btgetbitmap` 与 `btgettuple` 的分工也值得说清：前者把满足的 TID 一次性加入一个 `TIDBitmap`，不需要逐项交给上层，也不需要维护「页内的下一项排到哪」与「还能不能提前放 pin」这些状态；后者要能随时在两次调用之间暂停、恢复，并且支持按方向的扫描（正向与反向），所以有原语扫描、页内数组、步页这些状态。两者都从同一个 `_bt_first`/`_bt_search` 定位，都靠同一套 `_bt_checkkeys` 判断匹配。

## 怎么实现的



1. `btbeginscan` 经 `RelationGetIndexScan` 建立通用描述符，并分配 `BTScanOpaqueData` 保存当前位置、数组键和标记位置等私有状态；扫描键副本在 rescan 阶段准备。
2. `btgettuple` 首次调用 `_bt_first`，之后按方向调用 `_bt_next`；若先前返回项被 executor 标为 kill prior tuple，则暂存页内位置，离开页前再尝试标记 dead hint。
3. `_bt_first` 使用已规整的 scan keys 构造插入型搜索键，调用 `_bt_search` 自根向叶下降。搜索期间持有目标页 pin 和读锁；父页锁在下降完成后释放。并发分裂时根据 high key/right-link 右移重新定位。
4. `_bt_compare` 逐个比较搜索键和 index tuple 属性，处理 NULL、DESC 方向、截断属性及必要的 heap TID 次序；它依赖调用者提供按索引列顺序组织的键。
5. `_bt_readpage` 在调用者已 pin 并持有当前页读锁时检查页内 tuple 和 scan keys，将匹配项装入 `BTScanOpaque` 的当前位置数组，更新还能否向左/右继续的标志；数组键状态会触发 primitive scan 切换。
6. 页面无更多匹配项时扫描沿 sibling 链移动并再次读取，遇到必需边界约束已不可能匹配时停止。完成后 `btendscan` 释放页 pin 与 AM 私有状态，公共 indexam 层结束 descriptor 生命周期。

关于并发安全再具体一点：B 树的内部页与叶页都带一个 high key（这一页里最大的键，最右页除外）。在页内搜索时，若发现要找的键比 high key 大，说明在到达这一页之后它已被分裂、目标已搬到右边的兄弟里 —— `_bt_moveright` 就顺着 `btpo_next` 一页页往右找。而反向走时更麻烦：左兄弟是「谁指向我」这一信息，并发分裂可能让某个页的「左邻」变化 —— 所以 `_bt_lock_and_validate_left` 会重新确认左邻与当前页的关系，不对就重新判断。这就是 B 链（B-link）结构的要义：每个页有一个向右的链与一个（相对稳定的）左邻关系，下降时不需要一直持锁。

另外，扫描键在进入 B 树之前会被「规范化」：某个条件的比较函数不满足时可能会被剥掉、加上隐含的边界等。这是另一个机制，不属于这里的代码；读 `_bt_first` 与 `_bt_checkkeys` 时只须假定拿到手的 `ScanKey` 已经是所需形态。

关于并发安全再具体一点：B 树的内部页与叶页都带一个 high key（这一页里最大的键，最右页除外）。在页内搜索时，若发现要找的键比 high key 大，说明在到达这一页之后它已被分裂、目标已搬到右边的兄弟里 —— `_bt_moveright` 就顺着 `btpo_next` 一页页往右找。而反向走时更麻烦：左兄弟是「谁指向我」这一信息，并发分裂可能让某个页的「左邻」变化 —— 所以 `_bt_lock_and_validate_left` 会重新确认左邻与当前页的关系，不对就重新判断。这就是 B 链结构的要义：每个页有一个向右的链与一个相对稳定的左邻关系，下降时不需要一直持锁。

另外，扫描键在进入 B 树之前会被规范化：某个条件的比较函数不满足时可能会被剥掉、加上隐含的边界等。这是另一个机制，不属于这里的代码；读 `_bt_first` 与 `_bt_checkkeys` 时只须假定拿到手的 `ScanKey` 已经是所需形态。

还有一个容易在阅读时漏掉的点：`btgettuple` 处理「上一个返回的项被标为已死」的提示（`kill_prior_tuple`）时会记住那个位置，在离开那一页之前把它标成 dead。这个动作发生在上一次返回的项上，而不是当前要返回的项上；所以代码需要把上次的位置暂存起来。这解释了为什么扫描状态里不只有「下一项在哪」，还有「上一项在哪」。

## 一次操作里数据怎么变


### 开始的几步

`btbeginscan(rel, nkeys, norderbys)` 调 `RelationGetIndexScan(rel, nkeys, norderbys)` 得到通用描述符，再分配 `BTScanOpaqueData` 存进 `scan->opaque`，初始化它（当前页缓冲无效、当前位置为空）。真正的键副本在 `btrescan` 里准备（第一次取下一项前，上层会先 rescan 或由开始扫描的流程确保键已就位）。

`btgettuple(scan, dir)`：若这是第一次调用（尚未定位）就调 `_bt_first(scan, dir)`，否则调 `_bt_next(scan, dir)`。若上一次返回的索引项已被上层标为 `kill_prior_tuple`，在此处（离开那一页之前）处理「把这个项标为 dead」的请求（这就是「killed item」提示）。

### 定位：_bt_first 到 _bt_search

`_bt_first(scan, dir)` 检查扫描键，为每个键找出一个「起始值」—— 对范围条件（如 `a > 5`）要给出一个键值，然后构造一个搜索用的插入型键。若正向扫描，用它去 `_bt_search`；若是反向或从尾部开始，则先到最右的叶页再往回找（`_bt_get_endpoint`、`_bt_endpoint` 一类）。`_bt_search(rel, heaprel, key, &bufP, dir)` 从根页（第 1 块的 meta 页记录着根块号）开始：在当前页上用 `_bt_binsrch` 二分找到第一个键 ≥ 搜索键的子项；若搜索键大于本页所有项（要落在最右分支），要检查 `P_RIGHTMOST` 与 high key，必要时 `_bt_moveright` 沿右链走到实际包含它的页；然后下降到该项指向的子页，并释放当前（父）页的缓冲锁和 pin。到叶页时返回，页的 pin 与读锁都在 `bufP` 里交给调用者。

并发为什么正确：B 树的每一页都有指向右兄弟的链接（以及一个 high key，即右边的内容都比它大）；下降过程中父页被放锁之后，页可能被并发分裂、项被移到右边的新页里。所以到达某页后先看它的 high key：如果搜索键比 high key 还大，这个页已经不包含目标了，需要沿 `btpo_next` 向右走（`_bt_moveright`）再重新判断。这个「右移」循环保证最终落到的页在当前时刻确实覆盖搜索键的位置，代价是下降的路上不保持一条完整的锁链。### 比较：_bt_compare

`_bt_compare(rel, key, page, offnum)` 把「搜索键」与「页上第 offnum 个元组」比较，返回小于/等于/大于。对搜索键里的每个键属性（最多 `indnkeyatts` 个），取页上元组的对应属性，调该列在操作符类里的排序比较函数（`OrderingProc`）。NULL 参与比较的方式：NULL 被排在同类型的最后（除非该列的排序方式指定 NULLS FIRST，或该列是 DESC）。DESC 列的比较结果取相反数。逐列比较直到有一列不相等；若所有键列都相等，一般返回 0。对于唯一索引或键就是全部列的索引，还会把 heap TID 作为最后的比较依据（`_bt_compare` 里会处理在键全部相等时比较堆位置）；这样同一组键的多个索引项有了确定的相对顺序。若元组是截断键（某些情况下长键被截成前缀），比较时会按它实际有多少属性来判断。

### 在叶页上找匹配：_bt_readpage

从 `_bt_first` 定位到一份起始位置后，要收集这一页上匹配的项。`_bt_readpage(scan, dir, offnum)` 在调用者已经 pin 并持有读锁的页上，从 `offnum` 开始按方向遍历索引项。每个项由 `_bt_checkkeys`（内部调 `_bt_check_compare`、`_bt_check_rowcompare`）逐键检查：谓词是「等于」「大于」「大于等于」之类的策略号，返回的比较结果与要求的值比较；行比较（`(a,b) < (c,d)`）逐列按字典序比较。满足条件的索引项把其 TID（从 `t_tid` 取）存进 `so` 里的当前位置数组；posting tuple 会展开成多个。检查还会返回「扫描是否还要继续」的指征：例如条件是 `a < 10`，而当前项已经大于等于 10，则向右的大方向上都只会更大，扫描可以停了（对 LEFT 方向也类似地判断）。（数组键的情形更复杂：当扫描键是 `a = ANY(...)`，B 树把数组元素排序后依次做若干「原语扫描」，`_bt_start_prim_scan` 负责在切换数组下标时重新定位。）

### 取下一个、沿页推进与退出

`btgettuple` 从 `_bt_first`/`_bt_next` 拿到下一个匹配项的 TID，填到 `scan->xs_heaptid` 并返回真；若没有更多则返回假。`_bt_next` 先从当前页里存的匹配项数组中取下一个；取完了就要读下一页：正向读右兄弟，反向读左兄弟。`_bt_steppage` 做这一步：对当前页释放 pin/锁，取得兄弟页（读 `btpo_next` 或反方向）、pin 并加读锁、验证它确实是应去的页（`_bt_lock_and_validate_left` 对左移情形做验证，防并发分裂后判断错），再 `_bt_readpage` 收集那一页的匹配项。若检查表明条件已经在某个方向上不可能满足（`continuescan` 为假），或者没有兄弟页（到了最右/最左端），就停止。可以提前释放叶页 pin 的情形：普通 MVCC 扫描在取完一页的匹配项之后可以先放掉这一页的 pin（只要不再需要它），让 VACUUM 等能拿到清理锁；index-only、非 MVCC 快照与位图扫描则各有不同条件，不能一律这么做。

### 位图与并行

`btgetbitmap(scan, tbm)` 不需要保留位置，它从起点读起，把满足的每一项的 TID 加进 `TIDBitmap`（`tbm_add_tuples`），直到条件不满足或读到尾；过程中不需要记住每一页的匹配数组，可以直接边走边加。并行扫描时，B 树用共享的并行扫描描述符：各 worker 用 `_bt_parallel_seize` 领取这个扫描尚未被其他 worker 覆盖的页范围，扫完 `_bt_parallel_release` 释放。`btrescan` 重置扫描状态（保留已持有的页缓冲），并准备新的扫描键。`btendscan` 释放持有的页 pin、释放 `opaque`。

## 边界与常见误解


- 以为 B 树扫描每次都在根上做查找：不是。只有第一次（或换原语扫描、重定位时）从根搜索；之后在同一叶页内推进或沿兄弟页走。
- 以为扫描一直持有从根到叶的锁链：不是。下降时释放父页，靠每页的 high key 与右链来处理并发移动。
- 以为叶页之间是数组：不是，它们由 right link 串成链；反向走需要另有验证（防止并发分裂导致的错页）。
- 以为一个索引项总对应一个 TID：不一定。去重后的 posting tuple 含多个 TID，读页时会展开成多个。
- 以为满足条件的项已经确认对快照可见：没有。B 树扫描只负责键的匹配，可见性由堆表回表时判断（见 c15）。
- 以为扫描返回的 TID 可以无序：B 树按索引序返回，这也是它支持有序输出的原因。
- 以为检查键的代价只是相等与否：还要处理 NULL 的位置、DESC 的反转、前缀截断、行比较与 heap TID 次序。
- 以为任何扫描都可以提前放掉叶页 pin：只有普通 MVCC 索引扫描在某些条件下可以；其它类型需保持 pin 直到读完。
- 以为数组键（= ANY）是每遇到一个数组元素就重新从根搜索：B 树把它拆成若干「原语扫描」，按排序后的数组元素依次进行，每次可能重新定位。
- 以为找到「条件不再满足」只是当前项的事：看到某一项已经超过上界时，后面的页都在这之上，可以结束整个方向上的扫描。

## 关键取舍


- **源码事实：**内部页搜索返回可能含首个匹配项的叶页，并通过 high key 与右链处理并发移动；找到叶页时不保留父页锁。**架构推论：**缩短下降路径上同时持有的锁数量，但正确性依靠 B-link sibling 结构和重新检查边界；若持有整条根到叶锁链，更新可能被长扫描阻塞。
- **源码事实：**`btgettuple` 对 heap 扫描维护 killed item 提示，且 rescan 决定是否可提前 drop leaf pin；index-only、非 MVCC snapshot 和 bitmap 扫描不采用同一释放条件。**架构推论：**普通 MVCC heap scan 能尽早释放叶页 pin，降低 VACUUM 等 cleanup lock 的等待；一概提前释放会破坏其他扫描类别所需的并发安全条件。
- **源码事实：**GIN 采用 bitmap 接口，而 B-tree 支持逐 TID 的 `amgettuple`，B-tree bitmap 路径也会把 TID 加入 TIDBitmap。**架构推论：**保留逐项接口便于有序扫描与 index-only 行为；若只返回 bitmap，将失去直接按索引序输出的接口语义。

- **下降时不保留父页锁**：并发更新不被长扫描阻塞；代价是到达叶页后要用 high key/右链重新确认。
- **单次返回一个 TID（amgettuple）而非只给位图**：支持按索引序输出与 index-only 扫描；代价是逐项调用与堆表回表的开销。
- **去重后的 posting tuple**：重复键不重复存 TID，页更紧凑；代价是读时展开。
- **扫描键中的数组被拆成原语扫描**：把「`= ANY`」这种任意集合交给 B 树时仍能利用顺序；代价是状态复杂、可能多次重定位。
- **能提前放 pin 时尽量放**：让清理更容易拿到页；代价是不同扫描类型对能否放 pin 的条件不同。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/nbtree/nbtree.c` | `btgettuple` | 驱动 primitive scan、推进并返回下一条 heap TID。 |
| `src/backend/access/nbtree/nbtree.c` | `btbeginscan` | 建立通用 descriptor 并初始化 B-tree 私有扫描状态。 |
| `src/backend/access/nbtree/nbtsearch.c` | `_bt_search` | 从根下降并在并发右移后定位目标叶页。 |
| `src/backend/access/nbtree/nbtsearch.c` | `_bt_compare` | 用 opclass 比较规则比较搜索键与页内 index tuple。 |
| `src/backend/access/nbtree/nbtreadpage.c` | `_bt_readpage` | 检查当前叶页并缓存匹配 TID 及方向边界。 |
| `src/backend/access/nbtree/nbtreadpage.c` | `_bt_start_array_keys` | 根据数组键状态启动/调整后续数组扫描位置。 |

- `src/backend/access/nbtree/nbtree.c`：`btbeginscan`、`btgettuple`、`btgetbitmap`、`btrescan`、`btendscan`、`_bt_start_prim_scan`。
- `src/backend/access/nbtree/nbtsearch.c`：`_bt_search`、`_bt_moveright`、`_bt_binsrch`、`_bt_compare`、`_bt_first`、`_bt_next`、`_bt_steppage`。
- `src/backend/access/nbtree/nbtreadpage.c`：`_bt_readpage`、`_bt_checkkeys`、`_bt_check_compare`、`_bt_advance_array_keys`。
- `src/backend/access/nbtree/nbtutils.h`：`BTScanOpaqueData` 与相关类型。

## 参考



- [PostgreSQL 文档：索引扫描类型](https://www.postgresql.org/docs/current/index-scanning.html) —— 解释 tuple 与 bitmap 索引扫描接口及其执行差异。
- [PostgreSQL 官方源码：B-tree 搜索](https://github.com/postgres/postgres/blob/master/src/backend/access/nbtree/nbtsearch.c) —— 对照根到叶搜索、页间移动和键比较实现。

- [PostgreSQL 源码：nbtree 目录](https://github.com/postgres/postgres/tree/master/src/backend/access/nbtree)
- [PostgreSQL 源码：nbtsearch.c](https://github.com/postgres/postgres/blob/master/src/backend/access/nbtree/nbtsearch.c)
- [PostgreSQL 源码：nbtreadpage.c](https://github.com/postgres/postgres/blob/master/src/backend/access/nbtree/nbtreadpage.c)
- [PostgreSQL 官方文档：B 树索引](https://www.postgresql.org/docs/current/indexes-types.html)

- [PostgreSQL 源码：nbtree 目录](https://github.com/postgres/postgres/tree/master/src/backend/access/nbtree)
- [PostgreSQL 源码：nbtsearch.c](https://github.com/postgres/postgres/blob/master/src/backend/access/nbtree/nbtsearch.c)
- [PostgreSQL 源码：nbtreadpage.c](https://github.com/postgres/postgres/blob/master/src/backend/access/nbtree/nbtreadpage.c)
- [PostgreSQL 官方文档：B 树索引](https://www.postgresql.org/docs/current/indexes-types.html)

## 与主核 / AI 的关系


暂无直接对应。B-tree 的有序页搜索可以作为主核索引路径参照，但扫描返回 TID 不等同于主核执行器完成行可见性过滤。

B 树扫描展示了两种常见的数据结构技巧：一是「树用于定位、兄弟链用于遍历」，搜索路径是随机的，而范围扫描是顺序的，两者用同一棵结构满足；二是「每个节点自带它的边界与右链接」，这让下降时可以不锁住父路径而仍能处理并发改动 —— 代价是到叶页后要按边界再确认一次。

