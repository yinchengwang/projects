---
project: postgres
feature: btree-insertion-split
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/nbtree/nbtree.c
    symbols: [btinsert]
  - path: src/backend/access/nbtree/nbtinsert.c
    symbols: [_bt_doinsert, _bt_finish_split]
---

# B-tree 插入与分裂

<figure class="wiki-viz" data-viz="postgres-d04-btree-insertion-split" data-kind="flow-chart" data-title="B 树插入与页面分裂：downlink 向上传播与未完成的分裂"></figure>

## 一句话职责



B-tree 插入在有序树中安放新索引项，并在空间不足时通过可恢复的页分裂维持树结构。

`btinsert` 把要插的值组成索引元组并交给 `_bt_doinsert`：在树里定位目标叶页、做唯一性检查与页内插入；空间不足时 `_bt_split` 分裂页面，`_bt_insert_parent` 把新右页（的分隔键）向上写入父页，必要时一直到新建根；若分裂中途没能完成父级的更新，页上的 `BTP_INCOMPLETE_SPLIT` 标志会促使后续操作调用 `_bt_finish_split` 补上。

`btinsert` 把要插的值组成索引元组并交给 `_bt_doinsert`：在树里定位目标叶页、做唯一性检查与页内插入；空间不足时 `_bt_split` 分裂页面，`_bt_insert_parent` 把新右页（的分隔键）向上写入父页，必要时一直到新建根；若分裂中途没能完成父级的更新，页上的 `BTP_INCOMPLETE_SPLIT` 标志会促使后续操作调用 `_bt_finish_split` 补上。

## 先讲个场景


B 树里的每一个索引项都放在某个叶页里，叶页按索引键排好序，叶页之间用链相连。当要插入一个新的索引项时，首先要找到它应该落在哪一页，然后在那一页里按顺序把它放到正确的位置。如果那一页有空闲空间，这件事就完了。可如果它已经满了（或者放不下这个较大的项），就必须把这一页分裂成左右两页：把一部分项留在原页，一部分移到新的右兄弟页，然后在父页里添加一个新的分隔键指向新的右页。父页也可能因此放不下，于是继续向上分裂 —— 若一直被拆到根，就创建一个新根，整棵树长高一层。
这个过程听上去很直接，实际却有几个麻烦。第一，唯一性约束：在决定一个键能不能插入之前，要确认没有另一个活着的行有同样的键；但那个「同样的键」可能正由另一个尚未提交的事务插入 —— 所以要把页锁与事务层面的等待和重新检查结合起来。第二，并发：正在插入、又要去改父页的时候，不能一直把这一条路径上的所有页都锁住；而一旦放开了锁，就可能有人抢先改了页。B 树对此的办法是把分裂做成「可先做一半」：原页与新页先在结构上连起来并打上一个「分裂未完成」的标志，父页的更新留待下一步；如果中途不得不放下锁，稍后碰到这个页的人会替它把父页更新补上。
这一页讲 B 树索引的插入路径：如何定位与放入、唯一性检查为什么必须查堆行、页面分裂怎么做（选切分点、搬元组、设分隔键与兄弟链接）、如何把分隔键向上传播一直到根、以及那个「未完成的分裂」的标志与后续如何把它完成。它不展开去重（dedup）与自底向上的删除（bottom-up deletion）的具体算法，也不讲扫描键的预处理。

## 数据结构长什么样


### 插入路径用到的主要结构

`BTInsertStateData` 是插入时的临时状态：当前要插入的索引元组 `itup`、它的尺寸、它会在页里的位置（由搜索键 `itup_key` 决定，`itup_key` 是一个 `BTScanInsert`，比较规则与扫描共用）、当前缓冲与页、当前页的 high key（`_bt_getbuf` 之类读出来的页里），以及几个标志。`BTStackData` 是「从根下降到叶的路径」：每一层记录所在页的块号与在这一页里的位置（`bts_blkno`、`bts_offset`），最深一层是叶页。它用在分裂之后向上更新父页：因为分裂时可能已经释放了父页的锁，这个栈可能过期，所以有一个 `_bt_getstackbuf` 在栈失配时靠子页块号重新找到真正的父页。`BTCompositeInsert` 之类封装则构造「用于搜索与比较的键」。

### 页上的标志与结构

索引页（无论内部页还是叶页）的页头 **opaque（`BTPageOpaque`）** 里有：页的层级 `btpo_level`（叶页为 0）、上一页与下一页的块号 `btpo_prev`、`btpo_next`、以及标志 `btpo_flags`：`BTP_LEAF`、`BTP_ROOT`、`BTP_INCOMPLETE_SPLIT`、`BTP_DELETED`、`BTP_HALF_DEAD`、`BTP_SPLIT_END` 等。high key 是页上的第一个元组（如果页不是最右）：它是这一页里所有键的上界（内部页的 high key 是最后一个时也这样约定）。最右页没有 high key（用 `BTP_RIGHTMOST` 或层级相关的标志识别），这是 B-link 树的约定，让最右的边界可以是无穷大。

### 元组的角色：pivot、downlink 与 posting

内部页里的元组是 pivot 元组：它的键是子页中键的一个下界，其 `t_tid` 被解释为子页的块号（而不是堆行位置）。新右页产生时，要用它的最小索引项形成一个 pivot 元组（把 `t_tid` 改成新右页的块号）插进父页，这被称为「向父页插一个 downlink」。叶页里除了普通索引项，还可能有去重形成的 posting 元组（一个键带着多个 TID）。

### 页头 opaque 里与分裂有关的标志

B 树的页在页头之后紧跟着一个 `BTPageOpaqueData`（由 `BTPageGetOpaque(page)` 取得），它保存了普通索引页所没有的字段：层级、左右兄弟块号、以及标志位。层级（叶页为 0）让搜索过程知道何时到达底部，也让插入时判断某页是不是根。左右兄弟并非对称：右邻块号写在每页的 opaque 里，左邻是「谁指向我」，在并发分裂时下这层关系会变——分裂时会把右邻页的左邻改指向新页，这是同一条记录的一部分。标志中 `BTP_INCOMPLETE_SPLIT` 是本文的重点：它只放在左页（被分裂的那一页）上，表示「我已经把右半搬走了，但父页里的 downlink 可能还没插」。`BTP_ROOT` 标记当前根页；`BTP_RIGHTMOST` 一类标志标记最右页；还有删除相关的标志（页被真空整理删掉时）。high key 是页里被当作上界的那个特殊元组：它不是普通数据项，只带键（有时是复制第一项）。

### 唯一性检查要读的行内信息

`_bt_check_unique` 对每个同键的索引项要到堆里看这一行是否仍可见。它需要知道那个堆元组插入的事务是否已提交、是否被删。最直接的办法是取堆页（`ReadBuffer`）并按可见性的规则判断这一行还「活着」与否（包括用 `HeapTupleSatisfiesVacuum` 那样的状态判定），并在需要时等那个事务。因此唯一性检查既可能花很多时间（读堆页），也可能进入等待 —— 但它必须在释放叶页锁的情况下等待，否则会把别人卡住。这让「检查—等待—重新定位—再检查」成为这段代码的固定结构。

## 机制是什么



公开 AM 回调 `btinsert` 将输入值形成 IndexTuple、构造搜索键，再交给 `_bt_doinsert` 执行定位、唯一性检查和页内插入。若目标页空间不足，递归插入逻辑拆分页面并将分隔信息向父层传播；父层处理未完成时，页面标志让后续访问能够继续完成 split。

本页聚焦插入与 split 完成，不涵盖扫描键规整、metapage 初始化策略、dedup 与 bottom-up deletion 的完整策略。唯一性检查会通过扫描冲突键和 heap 可见性相关判断协调并发插入，不是单纯在叶页比较等值键；页面锁保护结构修改，事务锁/等待用于唯一性冲突处理。

B 树的分裂是「局部修改 + 向上传播」：在叶层，一次分裂只是把一页变成两页并改几条链接；但它必须让父页知道多了一个孩子，父页可能因此再分。如果把整条从叶到根的路径一直锁着做完，正确性容易保证，但并发会变得很糟（所有深入这条路径的操作都被阻塞）。B-link 树的做法是把分裂分成两步，并允许第二步晚点做：第一步把两页和它们的链接做好（这是原子可见的），同时在左页打上「未完成」标记；第二步是把 downlink 插进父页并清标记。在第二步之前的任何时候，搜索都能通过该标记发现这一情况并触发完成。

B 树的分裂是「局部修改 + 向上传播」：在叶层，一次分裂只是把一页变成两页并改几条链接；但它必须让父页知道多了一个孩子，父页可能因此再分。如果把整条从叶到根的路径一直锁着做完，正确性容易保证，但并发会变得很糟（所有深入这条路径的操作都被阻塞）。B-link 树的做法是把分裂分成两步，并允许第二步晚点做：第一步把两页和它们的链接做好（这是原子可见的），同时在左页打上「未完成」标记；第二步是把 downlink 插进父页并清标记。在第二步之前的任何时候，搜索都能通过该标记发现这一情况并触发完成。

## 怎么实现的




1. `btinsert` 依索引 descriptor 调用 `index_form_tuple` 构造记录并填入 heap TID，建立用于搜索的 `BTScanInsert` 键后进入 `_bt_doinsert`。
2. `_bt_doinsert` 搜索目标叶页并建立插入状态；若唯一性检查需要执行，会检查相同键对应项并可能等待并发事务，等待后重新验证，确保并发提交不会绕过唯一约束。
3. 在叶页插入前先处理已标记 dead 的项；当页面有空间时直接放入新 tuple 并记录 WAL。页面空间不足时，尝试 bottom-up deletion 或 dedup 等调用方维护路径后再判断是否仍需 split（本页不展开其算法）。
4. split 路径以 `_bt_findsplitloc` 选择切分点，分配新右页，调整旧页、右页的 high key、sibling link 与页面内容，并通过 WAL 原子记录结构变化。页锁保护同时修改的页面；父页沿搜索栈逐层更新。
5. 如果父页面也需要分裂，插入过程递归向上；根页分裂会创建新根并更新 metapage 根位置。分裂若中途未完成，页标记 `BTP_INCOMPLETE_SPLIT` 留待后续完成。
6. 后续搜索遇到 incomplete split 时调用 `_bt_finish_split`，把缺失的 downlink 写入父页并清除待完成状态；若再次遇到父页空间不足，继续递归 split。这样即使先前操作未完成整条传播，后续操作仍可恢复结构一致性。

再补充几个实现上的细节。一是插入新页之后，右邻页的左链接（`btpo_prev`）也要改指向新页：它是在同一条 WAL 记录里被记录的（`_bt_split` 处理三个页）。二是在插入前查找 `lp_dead` 项时可以把它改写成未用空间，这叫简单的死项回收；更复杂的情况（页面中途有 posting 元组、页被并发读等）则由去重与 vacuum 处理。三是唯一性检查在等待别人事务之后要重做完整的检查，因为在这段时间里索引页可能已被分裂、目标页可能变了 —— 所以 `_bt_check_unique` 返回后调用者会重新获取页并重新走定位。四是新元组若是所有事务可见的插入（比如某个版本的老事务），页的 `btpo_flags` 中有相应的位，供后续判断这一页是否可以标记成「有全可见元组」。

再补充几个实现上的细节。一是插入新页之后，右邻页的左链接（`btpo_prev`）也要改指向新页：它是在同一条 WAL 记录里被记录的（`_bt_split` 处理三个页）。二是在插入前查找 `lp_dead` 项时可以把它改写成未用空间，这叫简单的死项回收；更复杂的情况（页面中途有 posting 元组、页被并发读等）则由去重与 vacuum 处理。三是唯一性检查在等待别人事务之后要重做完整的检查，因为在这段时间里索引页可能已被分裂、目标页可能变了 —— 所以 `_bt_check_unique` 返回后调用者会重新获取页并重新走定位。四是新元组若是所有事务可见的插入（比如某个版本的老事务），页的 `btpo_flags` 中有相应的位，供后续判断这一页是否可以标记成「有全可见元组」。

再补充几个实现上的细节。一是分裂之后，右邻页的左链接（`btpo_prev`）也要改指向新页：它是在同一条 WAL 记录里被记录的（同时修改三个页）。二是在插入前查找已经标死的项（`LP_DEAD`）时可以把它改写成未用空间，这叫简单的死项回收；更复杂的情况（页里有 posting 元组、页正被人读等）则由去重与 vacuum 处理。三是唯一性检查在等待别人事务结束之后要重做完整的检查，因为在这段时间里索引页可能已被分裂、目标页可能变了 —— 所以 `_bt_check_unique` 返回后调用者会重新获取页并重新走定位。四是新插入的项若由现在之后的事务可见，要按需要更新页上的最大偏移提示；对「所有事务可见」的项，页上也有相应的标志位供后续判断。

## 一次操作里数据怎么变


### 入口与定位

`btinsert(rel, values, isnull, heap_t_ctid, heapRel, checkUnique, indexUnchanged, indexInfo)`：先按索引的描述符把 `values`/`isnull` 用 `index_form_tuple` 组成索引元组（索引里不存堆元组的事务头，见 d02），把 `heap_t_ctid` 填进它的 `t_tid`（即它指向的堆行位置）；构造一个 `BTScanInsert` 用于搜索。然后调用内部的 `_bt_doinsert(rel, itup, checkUnique, heapRel, ...)`。

`_bt_doinsert` 会先看这是否是一个唯一性检查需要做的插入（`checkUnique != UNIQUE_CHECK_NO` 且索引是唯一索引）。然后 `_bt_search(rel, heapRel, &itup_key, &buf, BT_WRITE, ...)`：自根向叶下降，把路径存入 `BTStack`，返回的叶页 `buf` 持有 pin 且已加写锁。若唯一性检查要做，调 `_bt_check_unique(rel, &insertstate, heapRel, ...)`（见下）。然后调 `_bt_findinsertloc(rel, &insertstate, ...)` 寻找真正的位置：

- 先在当前页里按搜索键找到第一个 ≥ 新键的项（`PageGetItemId` 等）。若页上没有这样的项（新键是这一页最大的），看这一页是不是最右：如果不是，说明并发分裂把更大的键移到了右边，需要跟着右移（`_bt_stepright`）。`_bt_stepright` 时会释放当前页但保持对路径的追踪；它在右页重新查看 high key 等。
- 页上若有 `LP_DEAD` 的项，会尝试回收（简单情形下把它改成未用），让出空间。
- 若页剩余空间不够放新元组（`PageGetFreeSpace` 比较），就要进入分裂路径（或者在更上层的某些优化之后才分，见后）。定位函数把所需空间与页的情况都记录在 `insertstate` 里，返回的 `loc` 是新元组该放的位置。

### 唯一性检查

`_bt_check_unique` 在当前页上从新键的位置向后扫，找键相等（`_bt_compare` 返回 0）的索引项。对每一项：取它指向的堆行（`t_tid`），去判断那一行是否还「活着」（有没有一个提交了的插入且没有被删除）。这里的判断要用事务状态：它可能直接读堆页的元组头（带 hint bits），也可能需要去查提交日志。这一行现在的情况可能是：
- 活着的（已提交且未删）：重复键 → 报错，报告的键值与提示信息由 `_build_index_value_description` 之类的函数构造（它会在必要时隐藏值，见 d01）。
- 已被删除（对任何快照都不可见，即死行）：这个索引项本身也是可回收的，B 树不认为它是冲突；还可以顺手把这个死掉的索引项标记成可回收（设为 `LP_DEAD`）让后续插入可用其空间。
- 那个插入或删除它的事务尚未结束：这时不能断定 —— 必须等那个事务的结果。于是释放页的锁（同时保持 pin 或按需重取），调用事务等待功能等那个事务结束（拿到它的事务锁），醒来后重新取叶页、重新检查（因为期间页可能被分裂等）。

还有个细节：`UNIQUE_CHECK_PARTIAL`（可延迟的唯一性检查的第一次插入）只要求「看起来唯一」就返回真，不真正做完整等待与报错；`UNIQUE_CHECK_EXISTING` 时被检查的索引项已经存在，不重复插入，只做冲突检查。这些模式由调用方（约束机制）指定。

### 放入页面或分裂

`_bt_insertonpg` 是插入落地的函数。若 `insertstate` 表明空间足够，它会把元组建在 `insertstate` 的缓冲区里（可能是把插入的元组拷贝进一个临时的页，因页需要排序与空间管理），调用 `_bt_pgaddtup`（它知道怎么处理新页与插入位置的顺序），更新页头（如 `pd_lsn` 与提示），`XLogInsert` 写一条 `XLOG_BTREE_INSERT_LEAF`（或内部页插入）记录，把页的 LSN 设好，标记脏。这样这次插入就完成，函数返回。

空间不够时：`_bt_insertonpg` 会走分裂路径 `_bt_split`。在此之前，有些可选优化（如在页上做去重 / 自底向上删除）可能被尝试以减少分裂 —— 本页不展开它们。

### 分裂

`_bt_split(rel, heapRel, itup_key, buf, ...)`：在持有原页写锁、并分配了新右页（用 `_bt_getbuf`，从空闲空间或扩展得到）之后：

1. 调用 `_bt_findsplitloc(rel, origpage, newitemoff, newitemsz, ...)` 选出切分点 `firstrightoff`：在原页上，从这一个偏移开始之后的所有项将移到新右页。选择算法要保证两页都有足够空间（要留出本页的最小填充余量），还要考虑新元组会落在哪一侧（它若属于右侧，那这一侧不能留得太满，否则放不进）。最右页的切分以「填充因子」为目标（留出余量方便后续的右端插入），其他页则更偏向均分。对于键重复的情况，同一键的项可能被分到两页（或 posting 元组被切开），这由切分查找与随后的调整处理。
2. 分配新页并初始化为一个 B 树页：层级、兄弟链接（新页的 `btpo_next` = 原页的 `btpo_next`；新页的 `btpo_prev` = 原页），原页的 `btpo_next` = 新页。新页的标志（`BTP_LEAF`、`BTP_RIGHTMOST` 若原页是最右）同理。
3. 把原页从 `firstrightoff` 起的项拷贝到新页；新插入的项按它该在的位置放入原页或新页（需考虑新的 `newitemoff` 已因删除死项等而变化）。按需更新两页的 high key：新页的 high key 是原页原来的 high key（如果原页本来有）；原页的 high key 变成新页里的第一项（一个复制或 pivot 副本，不含载荷或只含必要的键）。对于最右页：原页变成非最右（要设 high key），新页成为最右。
4. 把原页标志上加上 `BTP_INCOMPLETE_SPLIT`（在写 WAL 之前设到页的 opaque 里），这样一旦我们在后续需要释放它的锁，别人看到这个标志就知道父页的 downlink 还没有加。
5. 在临界区里把原页、新页、原页的右邻页（为维护左向链接的 `btpo_prev`）的变化写进一条 WAL 记录（`_bt_split` 构造的 `XLOG_BTREE_SPLIT_*` 记录）。设置各页的 LSN、标脏；释放锁（保留原页的 pin 与锁直到向上传播时可能需要它，或者按内部交接）。

### 向上传播

`_bt_insert_parent(rel, buf, rbuf, stack, rel, is_root, is_only)`：拿到原页与新右页之后，需要把新右页的最小项（形成 pivot 元组，`t_tid` 设为新页块号）插入父页。它用 `stack` 里记录的父页位置；若栈已失效（因为期间父页可能已经分裂或被改动），就调用 `_bt_getstackbuf(rel, heapRel, stack, childblkno)`：它从栈里的较高层沿下重新定位到那个「downlink 指向 `childblkno`（或者指向其右邻）」的父页 —— 借助子页的 high key 与右链来修正。找到了父页，锁住它，把分隔项插入；如果父页放不下，就对父页也做一次 `_bt_split`，再让它自己的父页更新……如此递归。函数 `_bt_insert_parent` 是递归或循环做完这一整条链的。

若原页是根（`BTP_ROOT`）：分裂产生了两个子页，需要一个新的根。`_bt_newroot`：分配一个新页置为根（层级 +1），把原根与新右页各自的第一个元组（或 pivot）复制成两个 downlink 放进新根；更新 `metapage` 里的 `btm_root` 指向新根；原根与新页都不再是根。新根写一条 `XLOG_BTREE_NEWROOT` 记录。这样树长高一层。

向下传播结束后，清除原页的 `BTP_INCOMPLETE_SPLIT` 标志（在最后一次修改原页的 WAL 记录里）。若原页的修改与上面不同步（例如在向上传播的时候释放了原页的锁），那这个标志会留着，由后续访问处理。

### 未完成的分裂如何收尾

`_bt_finish_split(rel, heapRel, lbuf, stack)`：输入持有 `BTP_INCOMPLETE_SPLIT` 的左页（`lbuf`）与一个栈。它做两件事：确保父页里有指向这个左页的 downlink（用 `_bt_getstackbuf` 找到父页，必要时插入——如果那里其实已经有一个 downlink 指向该页，就不用再插），然后清除标志。这个函数会在 `_bt_search`（搜索中发现 incomplete split 的页时）、`_bt_insertonpg`、`_bt_split` 等路径被调用。由于插入父页可能导致父页自身分裂，`_bt_finish_split` 本身也会触发向上传播（递归调用 `_bt_split`/`_bt_insert_parent`）。

## 边界与常见误解


- 以为索引项一插进去马上所有扫描都能看到：插入时会持页锁，扫描需要读锁，所以物理上是一致的；但事务可见性仍由堆行决定，回表时会判。
- 以为唯一性检查只在叶页上比键：不够。它还要看同键索引项指向的堆行是否仍然活着，并可能等待仍在进行的事务。
- 以为持有页锁就足以防止并发插入同一个键：不够。页锁只管页内的物理一致；两个事务的插入可能不在同一时刻到达同一页，需要事务级的锁与等待。
- 以为插入到满页就会立刻分裂：一般会先尝试一些优化（回收页上已死的项、去重、自底向上删除），本页不展开；空间实在不足才分裂。
- 以为分裂总是把页对半分：不是。切分点按可用空间、新项落在哪侧、以及最右页的填充因子目标来选。
- 以为分裂是一条原子操作：结构修改在一条 WAL 记录里是原子的，但「向上更新父页」可能发生得晚（被标记为未完成的分裂），需要后续补上。
- 以为根分裂会让某个现有页升级为根：是新建一个根页，把旧根与新右页作为它的两个子页，并更新元数据页里的根块号。
- 以为高键是页的最大键：high key 是这一页的上界（更大），最后一页没有 high key 代表没有上界。
- 以为 `BTStack` 一定有效：并发下可能失效，需要用 `_bt_getstackbuf` 重新定位父页。
- 以为完成分裂之后所有父级都一定更新了：可能有多个层级都未完成，需要逐层处理（递归）。

## 关键取舍



- **源码事实：**B-link 页保留 sibling link 和 high key，搜索可右移；split 被标记 incomplete 后由后续操作完成父级链接。**架构推论：**允许 split 暂时分阶段完成，减少持有多层页锁的时间；若必须一次锁住整条根到叶路径直到所有父级更新，锁竞争和死锁风险都会增加，但 split 中断后就需要另设全局恢复机制。
- **源码事实：**`_bt_doinsert` 对唯一性冲突使用事务冲突检查并在需要时等待、重查，而不是只依赖页面锁。**架构推论：**页面锁只保护物理页，无法阻止另一事务在不同时间插入相同逻辑键；若不等待并重验，就可能错误接受并发重复键。
- **源码事实：**split 选择会考虑插入项尺寸、两侧空间与后缀截断机会；最右页还按填充因子目标处理。**架构推论：**牺牲绝对均分或只按 tuple 数平分，换取实际可用空间更平衡，并避免递增键插入时后续页过度填满；纯等量拆分可能让新 tuple 所在侧很快再次分裂。

- **B-link 结构与未完成分裂**：降低持锁时间（不必沿路径一直持锁）；代价是搜索/插入还要处理「未完成」的页。
- **页内先尝试优化再分裂**：让页更耐用（更少分裂）；代价是插入路径更长、更复杂（本页未展开）。
- **切分点按空间与填充目标选择**：不机械平分，给频繁插入的一侧留空间；代价是切分算法复杂。
- **唯一性检查结合事务等待与重验**：能处理并发提交；代价是可能阻塞。
- **high key + 右链**：使搜索可以右移；代价是每页多一个键（可能复制最小项）。

- **B-link 结构与未完成分裂**：降低持锁时间（不必沿路径一直持锁）；代价是搜索/插入还要处理「未完成」的页。
- **页内先尝试优化再分裂**：让页更耐用（更少分裂）；代价是插入路径更长、更复杂（本页未展开）。
- **切分点按空间与填充目标选择**：不机械平分，给频繁插入的一侧留空间；代价是切分算法复杂。
- **唯一性检查结合事务等待与重验**：能处理并发提交；代价是可能阻塞。
- **high key + 右链**：使搜索可以右移；代价是每页多一个键（可能复制最小项）。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/nbtree/nbtree.c` | `btinsert` | 构造 B-tree 插入 tuple 与搜索键并进入核心插入。 |
| `src/backend/access/nbtree/nbtinsert.c` | `_bt_doinsert` | 执行唯一性处理、目标页插入和必要的结构更新。 |
| `src/backend/access/nbtree/nbtinsert.c` | `_bt_finish_split` | 恢复 incomplete split 并完成父级 downlink 传播。 |

- `src/backend/access/nbtree/nbtree.c`：`btinsert`。
- `src/backend/access/nbtree/nbtinsert.c`：`_bt_doinsert`、`_bt_check_unique`、`_bt_findinsertloc`、`_bt_stepright`、`_bt_insertonpg`、`_bt_split`、`_bt_insert_parent`、`_bt_finish_split`、`_bt_getstackbuf`。
- `src/backend/access/nbtree/nbtpage.c`：`_bt_getbuf`、`_bt_newroot` 等页管理函数。
- `src/include/access/nbtree.h`：`BTPageOpaqueData`、`BTP_INCOMPLETE_SPLIT`、`BTStackData`、`BTInsertStateData`。

- `src/backend/access/nbtree/nbtree.c`：`btinsert`。
- `src/backend/access/nbtree/nbtinsert.c`：`_bt_doinsert`、`_bt_check_unique`、`_bt_findinsertloc`、`_bt_stepright`、`_bt_insertonpg`、`_bt_split`、`_bt_insert_parent`、`_bt_finish_split`、`_bt_getstackbuf`。
- `src/backend/access/nbtree/nbtpage.c`：`_bt_getbuf`、`_bt_newroot` 等页管理函数。
- `src/include/access/nbtree.h`：`BTPageOpaqueData`、`BTP_INCOMPLETE_SPLIT`、`BTStackData`、`BTInsertStateData`。

## 参考



- [PostgreSQL 文档：B-tree 索引](https://www.postgresql.org/docs/current/btree.html) —— 说明 B-tree 键排序与索引行为。
- [PostgreSQL 官方源码：B-tree 插入与分裂](https://github.com/postgres/postgres/blob/master/src/backend/access/nbtree/nbtinsert.c) —— 对照叶页插入及 incomplete split 完成路径。

- [PostgreSQL 源码：nbtinsert.c](https://github.com/postgres/postgres/blob/master/src/backend/access/nbtree/nbtinsert.c)
- [PostgreSQL 源码：nbtree.c](https://github.com/postgres/postgres/blob/master/src/backend/access/nbtree/nbtree.c)
- [PostgreSQL 官方文档：B 树索引](https://www.postgresql.org/docs/current/indexes-types.html)
- [PostgreSQL 官方文档：索引唯一性检查（非正式说明）](https://www.postgresql.org/docs/current/index-unique-checks.html)

- [PostgreSQL 源码：nbtinsert.c](https://github.com/postgres/postgres/blob/master/src/backend/access/nbtree/nbtinsert.c)
- [PostgreSQL 源码：nbtree.c](https://github.com/postgres/postgres/blob/master/src/backend/access/nbtree/nbtree.c)
- [PostgreSQL 官方文档：B 树索引](https://www.postgresql.org/docs/current/indexes-types.html)
- [PostgreSQL 官方文档：索引唯一性检查（非正式说明）](https://www.postgresql.org/docs/current/index-unique-checks.html)

## 与主核 / AI 的关系



暂无直接对应。可参照其“分阶段结构修改 + 后续修复”的并发维护思路；主核是否采用类似策略需以自身页格式、日志协议和恢复约束为准。

B 树的插入路径把「结构修改」与「对上层可见的完成」分成两步，并留下一个标记让任何人可以补完 —— 这种「可恢复的中间状态 + 幂等的完成步骤」的模式在并发数据结构里很常见。它的意义在于：不必持有跨多层的锁就能维持树结构的正确性，代价是每个读路径都要检查这个标记。

B 树的插入路径把「结构修改」与「对上层可见的完成」分成两步，并留下一个标记让任何人可以补完 —— 这种「可恢复的中间状态 + 幂等的完成步骤」的模式在并发数据结构里很常见。它的意义在于：不必持有跨多层的锁就能维持树结构的正确性，代价是每个读路径都要检查这个标记。

