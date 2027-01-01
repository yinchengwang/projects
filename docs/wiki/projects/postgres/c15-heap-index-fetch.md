---
project: postgres
feature: heap-index-fetch
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/heap/heapam_indexscan.c
    symbols: [heapam_index_scan_begin]
---

# Heap 回表取行

<figure class="wiki-viz" data-viz="postgres-c15-heap-index-fetch" data-kind="flow-chart" data-title="堆表回表：从索引 TID 到可见行与 HOT 链搜索"></figure>

## 一句话职责


Heap index fetch 消费索引 AM 提供的 TID，读取对应 heap 页并沿 HOT 链寻找符合当前 snapshot 的 tuple。

堆表的索引扫描回调（`heapam_index_scan_begin`、`heapam_index_getnext_slot`、`heap_hot_search_buffer` 等）把索引 AM 给出的 TID 变成堆表里的可见行：必要时读堆页、沿 HOT 链找可见版本；对 index-only 扫描，先在可见性图确认整页全可见时就不读堆页。

## 先讲个场景


一次索引扫描的执行过程大致是：索引访问方法在索引里沿着树找到符合条件的项，每调用一次就给出一个「堆表里的位置」—— 由块号与页内偏移组成的 TID。但索引项里通常并没有整行的数据，所以接下来要把这个 TID 变成一个真正的行：按块号找到堆表的那一页，按偏移找到那一行，还要判断这一行对本查询的快照是否可见。这个把索引给的 TID 换成堆表行（或确认不需要换）的过程叫回表。
听起来只是「读一页、取一行」，实际有几个复杂之处。第一，TID 指向的可能是某个更新链的根：因为有一种叫 HOT（Heap-Only Tuple）的优化，如果更新出来的新版本放在同一页、而且没有修改任何被索引的列，索引项就不必新增，原来那个 TID 继续指向旧版本，新版本靠行头的 `ctid` 与旧版本连成一条链。回表时要沿着这条链找到第一个对本快照可见的版本。第二，有一类索引扫描叫仅索引扫描（index-only scan）：如果它能从索引里直接拿到所需的全部列，并且能确认这一页上的所有行对所有事务都可见（用上一页讲的可见性图），它就可以完全不读堆表。第三，读到的行如果已经死了且可以确认，可以让索引在下一次经过时顺手把它那个索引项标记掉。
这一页讲堆表的索引扫描回调：它保存的扫描状态、取下一行的循环、页缓冲的缓存与锁、HOT 链的遍历规则、index-only 的分支与访问页限额、以及 kill-entry 优化。它不讲索引内部如何搜索和产生 TID，也不重讲 MVCC 可见性的算法本身。

## 数据结构长什么样


### `IndexScanHeapData`：堆表这一侧的扫描状态

五个字段：`Buffer xs_cbuf` 与 `BlockNumber xs_blk` —— 当前在堆表的那一页的缓冲与块号（注释说：只要 `xs_blk` 不是无效块号，就持有 `xs_cbuf` 的 pin）；`Buffer xs_vmbuffer` —— 可见性图页的缓冲；`bool xs_readonly` —— 本次扫描是否只读（由标志 `SO_HINT_REL_READ_ONLY` 得出）；`uint16 xs_blkswitch_count` —— 一共换过多少次堆页，供 index-only 的访问页限额判断。它由 `heapam_index_scan_begin` 分配并清零，指针存在索引扫描描述符的 `xs_table_opaque` 字段里。

### `IndexScanDesc` 里与回表有关的字段

索引扫描描述符是索引 AM 与堆表共享的结构。回表用到它的：`xs_heaptid`（索引刚给出的、待取下一行的 TID）、`xs_heap_continue`（是否还在继续一条 HOT 链）、`xs_snapshot`（判断可见性的快照）、`xs_want_itup`（index-only 要索引返回值）、`xs_getnext_slot`（当前选定的取下一行的函数指针）、`heapRelation`（堆表关系）、`xs_visited_pages_limit`（index-only 允许换多少堆页）、`kill_prior_tuple`（上次调用指示索引可以杀哪一项）、`xactStartedInRecovery`（本事务是否在恢复中开始）。`begin` 在末尾设好 `xs_getnext_slot`：`xs_want_itup` 为真用 index-only 的版本，否则用普通版本。

### 结果与状态枚举

`heapam_index_heap_fetch` 从 `heap_hot_search_buffer` 得到是否找到；后者返回布尔并可选择输出 `all_dead`（整条链是否都对任何快照都不可见且可回收）。访问页限额的比较是 `xs_blkswitch_count > xs_visited_pages_limit`（限额为 0 视为不限）。这些标志与计数没有复杂的结构，重要的是它们的清除时机：换页时清零还是累计、重扫时是否重置、扫描结束时释放什么。

### 位置、行与结果

这页涉及三类不同的东西，容易混。**TID**（`ItemPointerData`）只是两个数：块号与页内偏移 —— 索引里存的就是它，它不代表具体某个版本。**行指针**（`ItemId`）是堆页内数组的一项，它可以是正常行、重定向（指向同一个块内的另一个偏移）、死了（`LP_DEAD`）或未用；一次 TID 到页内后先看到的就是行指针。**行**（`HeapTupleData`）是把行指针、行头与行长度组合起来的一个句柄，它带 `t_self`（自己的 TID）与 `t_ctid`（在链中指向下一个版本或指向自己）。回表的整个过程就是「TID → 行指针 → 行 → 顺着 `t_ctid` 到下一个行指针」的反复。

### 两种取行函数

`heapam_index_scan_begin` 给 `scan->xs_getnext_slot` 选的是两套包装中的一套：普通索引扫描用类似 `heapam_index_plain_tuple_getnext_slot` 的版本，index-only 用 `heapam_index_only_tuple_getnext_slot`；两者都以 `index_only` 的布尔参数调同一个 `heapam_index_getnext_slot`。这个函数指针是被上层（`table_index_getnext_slot`）直接调用的，所以选择发生在扫描开始时、由 `xs_want_itup`（上层是否希望从索引直接拿到值）决定。

### 谓词锁与限额

若扫描处在可串行化事务里，普通索引扫描在读堆页时会通过页面访问取得谓词锁；而 index-only 命中全可见页时**不读堆页**，所以必须显式调用 `PredicateLockPage` 为那一块加页级谓词锁。访问页限额不是一个结构体而是 `IndexScanDesc` 里的一个整数，计数在 `IndexScanHeapData` 的 `xs_blkswitch_count` 里；比较时看它是否已经超过限额。这些字段的具体语义比字段本身更重要。

## 机制是什么



索引访问方法负责返回下一条索引 TID；heap AM 的 index-scan callback 保存每次扫描的页 pin、当前 block 与 VM pin，并把 TID 转成 heap tuple 或可验证的 index-only 结果。普通 index scan 要将找到的 heap tuple 放入 buffer-backed slot；index-only scan 先查 VM，只有 page 未 all-visible 时才回表检查 tuple 可见性。

本页只讲 TID 到 heap 页/tuple 的取回、HOT 链遍历及必要的可见性过滤，不负责索引如何搜索键或产生/排序 TID，也不负责通用 MVCC 可见性算法本身。TID 可能指向 HOT chain 根：`heap_hot_search_buffer` 读取 line pointer，跟随 redirect 或 `t_ctid` 链，找到首个 snapshot 可见成员；如果链上全都不可见且确认 globally dead，plain index scan 可以把 kill-entry 标记返回给 index AM 的后续调用。

索引与堆表之间的契约是「索引给出 TID，堆表负责解释它」。这个解释包括找页、找行、跟随链、判可见性，以及必要时的清理提示（kill entry）。之所以把这一切都放在堆表这一侧，是因为索引并不知道也不该知道堆表里如何组织版本：HOT 链的物理结构是堆表的事，索引只存了一个指向链根的 TID。index-only 扫描是这条契约的一个特例：堆表不仅负责找行，还被允许「确认不需要找行」—— 当可见性图说整页全可见时，堆表只做确认，然后把索引里的值交给上层。

索引与堆表之间的契约是「索引给出 TID，堆表负责解释它」。这个解释包括找页、找行、跟随链、判可见性，以及必要时的清理提示（kill entry）。之所以把这一切都放在堆表这一侧，是因为索引并不知道也不该知道堆表里如何组织版本：HOT 链的物理结构是堆表的事，索引只存了一个指向链根的 TID。index-only 扫描是这条契约的一个特例：堆表不仅负责找行，还被允许「确认不需要找行」—— 当可见性图说整页全可见时，堆表只做确认，然后把索引里的值交给上层。

因此注意「索引扫描」这个词在这里指的是两个分工不同的部分：索引访问方法决定顺序与筛选（按索引键找到满足条件的 TID）；堆表访问方法决定每个 TID 最终对应哪一行（或者是否可见）。本页只讲后者，但阅读代码时要知道调用者是索引访问方法，而它每次调用只给一个 TID。

## 怎么实现的



1. `heapam_index_scan_begin` 分配 `IndexScanHeapData`，初始化 heap/VM buffer 为无效并记录只读状态；按 `xs_want_itup` 选择普通 tuple 或 index-only 的 `xs_getnext_slot` callback。
2. 每次取行先由 table/index 层获取下一条 TID，保存在 `scan->xs_heaptid`。普通 index scan 进入 heap fetch；index-only scan 先用 TID block 查询 VM，如果 all-visible 就直接把 index 返回的值写入 slot、并取 page predicate lock，不读 heap tuple。
3. 需要 heap page 时，`heapam_index_heap_fetch` 比较目标 block 与缓存的 `xs_blk`；换块时释放旧 pin、`ReadBuffer` 新页并首次 pin 时可尝试 on-access prune。之后持 buffer share lock 调用 `heap_hot_search_buffer`，检查 line pointer、chain 关联和 snapshot 可见性。
4. `heap_hot_search_buffer` 仅在链起点允许跟随 LP_REDIRECT；对 normal tuple 检查前后版本 xmin/xmax 关系及 snapshot。若 tuple 标为 HOT-updated，则使用其 `t_ctid` 的 offset 继续同一 block 链；不满足条件、链断裂或到达非 normal item 即停止。
5. 找到可见版本时把 tuple header、长度、table OID 与实际 chain member TID 写入结果。普通 scan 的 slot 保留 buffer pin，后续调用或 scan end 才释放；index-only 仅需验证并立刻释放内容锁，VM 命中则完全不取 heap tuple。
6. 整条 HOT 链都不可见且 `all_dead` 成立时，plain scan 设置 `kill_prior_tuple`，下次向 index AM 请求下一条 TID 时让 AM 处理 kill hint。恢复过程中不做此优化，以免错误删除仍需由 MVCC/standby 读取的 index entry。

关于 `continuescan` 与 `all_dead` 的区别：一个说「扫描还能不能接着做」（例如失败是因为链上有未提交的版本，但这不是错误），一个说「这一条链上的所有版本是否已经可以确定为全局死亡」（只有这样才能建议索引杀掉索引项）。当链上有「对当前快照不可见但可能对别的快照可见」的版本时，`all_dead` 必须是假。

另一个是 index-only 的限额为何必要：如果可见性图的位大面积没设（比如刚做完大量更新），index-only 就会一个 TID 一个 TID 地回表，每次可能读不同的堆页 —— 变成了比普通索引扫描更糟的随机 I/O。限额（由上层如规划器或执行器依据代价设置的访问页数）让它在超出时及时退出，让上层有机会换一种扫描方式。

关于 `continuescan` 与 `all_dead` 的区别：一个说「扫描还能不能接着做」（例如失败是因为链上有未提交的版本，但这不是错误），一个说「这一条链上的所有版本是否已经可以确定为全局死亡」（只有这样才能建议索引杀掉索引项）。当链上有「对当前快照不可见但可能对别的快照可见」的版本时，`all_dead` 必须是假。

另一个是 index-only 的限额为何必要：如果可见性图的位大面积没设（比如刚做完大量更新），index-only 就会一个 TID 一个 TID 地回表，每次可能读不同的堆页 —— 变成了比普通索引扫描更糟的随机 I/O。限额（由上层如规划器或执行器依据代价设置的访问页数）让它在超出时及时退出，让上层有机会换一种扫描方式。

还有一点是 `heapam_index_scan_reset` 保留 pin 的做法依赖调用者遵守 API 约定：reset 之后扫描器仍会重用这个已 pin 的缓冲，换页时才释放。若调用者以为 reset 清空了所有状态、或者在同一 scan 上并发使用，这个假设就会出问题 —— 所以这类「故意不清理」的优化必须在注释里写清并由调用者配合。

## 一次操作里数据怎么变


### 开始扫描

`heapam_index_scan_begin(scan, flags)`：`palloc0_object` 分配 `IndexScanHeapData`，`xs_cbuf`、`xs_vmbuffer` 置为无效缓冲，`xs_blk` 置为无效块号；`xs_readonly` 记下标志；然后按 `scan->xs_want_itup` 选定 `xs_getnext_slot` 指向哪个函数（按文档，真正的实现里 `heapam_index_plain_tuple_getnext_slot` 与 `heapam_index_only_tuple_getnext_slot` 两个包装分别以 `index_only = false/true` 调用同一个 `heapam_index_getnext_slot`）；最后把状态结构挂到 `scan->xs_table_opaque`。

`heapam_index_scan_reset(scan)` 用于重扫（例如嵌套循环连接中外层换了一行、内层要重新扫）：它只把 `xs_blkswitch_count` 归零，**故意不释放** `xs_cbuf` 与 `xs_vmbuffer` 的 pin。注释说这样能在某些紧密的嵌套循环里省掉对同一页反复 pin 与 unpin 的开销；真正需要换页时自然会释放旧的。

`heapam_index_scan_end(scan)`：若 `xs_cbuf` 有效则 `ReleaseBuffer`；若 `xs_vmbuffer` 有效则释放它；然后 `pfree` 状态结构。这是扫描结束时必须做的收尾 —— pin 必须归还给缓冲管理。

### 取下一行

`heapam_index_getnext_slot(scan, direction, slot, index_only)` 是一个循环：
1. 除非是在继续一条 HOT 链（`xs_heap_continue` 为真；index-only 不会有这种情况，普通扫描的非 MVCC 快照才可能），否则先 `tableam_index_getnext_tid(scan, direction)` 向索引要下一条 TID；返回假表示索引耗尽，函数返回假。
2. 取 `hscan = scan->xs_table_opaque`。
3. 普通扫描（`!index_only`）：调 `heapam_index_heap_fetch(scan, hscan, slot, false)`；若返回假（这个 TID 没有可见行），`continue` 取下一条索引项。
4. index-only 扫描：先 `VM_ALL_VISIBLE(scan->heapRelation, 块号, &hscan->xs_vmbuffer)` 查可见性图。注释提醒这个查询不加锁，结果可能略旧，但对该用途是安全的（上一页解释过为什么）。若**全可见**：不回表，但要对这一堆页加一个页级谓词锁（因为原本靠访问堆页获得的锁这里没有了），然后 `tableam_index_fill_ios_slot(scan, slot)` 把索引 AM 返回的值放进 slot。若**不全可见**：调 `heapam_index_only_heap_fetch(scan)`（内部就是 `heapam_index_heap_fetch`，slot 传 NULL、`index_only` 为真）；若也找不到可见行，就看访问页限额是否已超过：超过则直接返回假（放弃这次扫描的后续，把控制权交还上层，上层可能把它转成普通索引扫描或位图扫描），否则 `continue`。
5. 找到后返回真。

### 回表取堆页

`heapam_index_heap_fetch(scan, hscan, slot, index_only)`：先比较目标块号与 `hscan->xs_blk`。若相同，直接用现有的 `xs_cbuf`；若不同，若旧缓冲有效就释放它，然后 `ReadBuffer`（可能把页读进来）；第一次 pin 这一页时可以尝试在访问时剪枝（`heap_page_prune_opt`，机会主义）。再以共享内容锁锁住缓冲，调 `heap_hot_search_buffer(scan->xs_heaptid, relation, buffer, snapshot, &hscan->xs_blkswitch_count, &continuescan, &all_dead)`。普通扫描：若找到可见行，把行头、长度、表号与成员的 TID 填到结果里并装进调用者的 slot（slot 因此持有对这块缓冲的 pin）；返回真。index-only：slot 为空，只需验证；找到可见行返回真，内容锁随即释放。若没找到且 `all_dead` 为真（整条链都已真正死亡），调 `heapam_index_kill_item(scan)` —— 若本事务不是在恢复中开始的，就设 `scan->kill_prior_tuple = true`；下一次向索引要 TID 时索引 AM 会看到它并把自己的这一项标死。若在恢复中则什么也不做，返回假。内容锁在取到行后释放还是等 slot 释放，取决于 slot 生命周期：普通扫描里 slot 持有 buffer pin，而内容锁只短暂持有。

### HOT 链的搜索规则

`heap_hot_search_buffer(tid, relation, buffer, snapshot, blkno_p, continuescan_p, all_dead)`：调用者已 pin 缓冲并至少持共享锁，函数不改变这一点。它从 TID 所指的偏移开始循环：取行指针。如果是在链的起点且这一项是重定向指针（`LP_REDIRECT`），就跳到它的目标偏移并继续；若是正常行，判定它对快照是否可见：可见则把 `*tid` 改为这个成员的偏移、把行头输出给调用者并返回真；不可见时，如果它是被 HOT 更新的（堆内元组标志 + `xmax` 有效 + `t_ctid` 指向本块内的另一个偏移），就把当前偏移设为那个 `t_ctid` 的偏移并继续；否则链条走到头，返回假。遇到已删除、未用的行指针也停。`continuescan` 表示扫描还能继续（没遇到致命状态）；`all_dead` 为假表示链上有不可见但尚未确认全局死亡的版本（比如某个还在运行的事务可能看到它），此时不能杀索引项。

## 边界与常见误解


- 以为一个索引项一定对应一行：不一定，HOT 更新后一个 TID 可以对应链上的多个版本，要找的是其中对本快照可见的那个。
- 以为回表每次都要读盘：不必。同一页上连续的 TID 会复用已 pin 的缓冲（比较块号）。
- 以为缓冲的内容锁会一直持有：不会，只是读取时短暂加共享锁；保留到更久的是 pin。
- 以为 pin 在每次取行后释放：不是。普通扫描的 slot 持有 pin，直到下一次取行或扫描结束。
- 以为重扫前一定要释放所有 pin：不必，`reset` 故意保留以省开销。
- 以为 index-only 从不读堆页：不是。只有该页在可见性图里是全可见的才不回表；否则要回表确认可见性。
- 以为 index-only 回表失败就是错误：不是，取下一个 TID 继续；若访问的堆页数超过限额则放弃扫描，由上层处理。
- 以为 index-only 跳过堆页不用考虑权限与锁：它会为那一页加谓词锁（可串行化事务）。
- 以为 HOT 链可以跨页：不能，只能在同一块内按 `t_ctid` 走；跨页的链在 `ctid` 指向别处时就停了。
- 以为只从链的起点才能跟随重定向指针：是的，重定向只在起点处理；后面遇到重定向指针视为链结束。
- 以为发现链全死了立刻删索引项：不是。只是设一个标志，让索引 AM 在下一次要 TID 时处理。
- 以为在任何情况下都能杀索引项：恢复中开始的事务不能，以免删掉可能还被需要的项。

## 关键取舍


- **索引 entry 指向 HOT chain root，heap fetch 负责找当前可见版本。** 这让 HOT 更新不必为每个新版本增加索引项，代价是一次 index hit 可能要检查多个 heap tuple/line pointer；若索引为每个版本都记 entry，更新索引维护成本更高，但可减少链遍历。此页不讲 HOT 链如何生成，只消费其存储链接。
- **普通 index scan 在 slot 生命周期内保留 heap buffer pin，内容锁只在读取时短持。** pin 防止页被回收/替换，share content lock 仅保护访问时的页内容；放弃把 tuple 复制到独立内存的成本较低路径，换取 buffer-backed slot 直接引用页面数据。代价是 slot/扫描器必须按生命周期释放 pin，scan end 是兜底清理点。
- **index-only 依 VM all-visible 跳过 heap 访问，但 VM 未命中则回退回表。** 源码 caller 是 `heapam_index_getnext_slot`：VM 标志为 false 时调用 `heapam_index_only_heap_fetch`，访问失败会继续下一个 TID或在访问页限额下退出。放弃无条件只依赖索引内容的路径，以避免 page 不能保证全局可见时返回不合 snapshot 的结果；回退仍需一次 heap I/O 与 tuple 检查。
- **kill-entry 是延迟提示并避开恢复期。** 全链 globally dead 时只设置 index scan descriptor 标志，由下一次 index AM getnext 消费；恢复期直接跳过。代价是 dead entry 不一定在当前步骤立即清掉；立即修改索引会让 heap AM 越过 index AM 接口边界，也可能在 recovery/MVCC 状态下不安全。

- **索引项指向 HOT 链根、由回表找可见版本**：HOT 更新不必新增索引项；代价是一次命中可能要走链上的多个版本。
- **保留缓冲 pin、短暂持有内容锁**：取代把行拷到独立内存；代价是调用方必须按生命周期释放 pin。
- **重扫时保留 pin**：省嵌套循环里反复挂/摘的开销；代价是页被 pin 的时间更长。
- **index-only 依赖可见性图，未全可见则回表**：能大量减少读堆页；代价是 VM 位未设时可能退化，并需要访问页限额来及时止损。
- **kill-entry 只在确认全死且不在恢复中时**：减少索引里指向死行的项；代价是保守（有怀疑就不杀）。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/heap/heapam_indexscan.c` | `heapam_index_scan_begin` | 建立 per-scan heap/VM pin 状态并绑定普通或 index-only callback |
| `src/backend/access/heap/heapam_indexscan.c` | `heapam_index_getnext_slot` | 消费 index TID、选择普通回表或 VM 驱动的 index-only 分支 |
| `src/backend/access/heap/heapam_indexscan.c` | `heapam_index_heap_fetch` | 缓存当前 heap block、持 share lock 搜 HOT 链并填充 slot/可见性结果 |
| `src/backend/access/heap/heapam_indexscan.c` | `heap_hot_search_buffer` | 从 root TID 跟随 redirect/HOT ctid 链，返回 snapshot 可见 tuple |
| `src/backend/access/heap/heapam_indexscan.c` | `heapam_index_kill_item` | 在非恢复期把全 dead 链的 kill hint 交给后续 index AM 调用 |
| `src/backend/access/heap/heapam_indexscan.c` | `heapam_index_scan_end` | 释放扫描末尾仍持有的 heap 与 VM page pins |

- `src/include/access/heapam.h`：`IndexScanHeapData` 的定义。
- `src/include/access/genam.h`：`IndexScanDescData` 的字段与 `xs_getnext_slot` 回调类型。
- `src/backend/access/table/tableam.c`：`table_index_getnext_tid`、`table_index_fetch_tuple` 等包装。
- `src/backend/access/heap/heapam_indexscan.c`：`heapam_index_getnext_slot`、`heapam_index_heap_fetch`、`heapam_index_only_heap_fetch`、`heapam_index_kill_item`。

- `src/include/access/heapam.h`：`IndexScanHeapData` 的定义。
- `src/include/access/genam.h`：`IndexScanDescData` 的字段与 `xs_getnext_slot` 回调类型。
- `src/backend/access/table/tableam.c`：`table_index_getnext_tid`、`table_index_fetch_tuple` 等包装。
- `src/backend/access/heap/heapam.c`：`heap_hot_search_buffer` 的实现（声明在 `heapam.h`）。
- `src/backend/access/heap/heapam_indexscan.c`：`heapam_index_getnext_slot`、`heapam_index_heap_fetch`、`heapam_index_only_heap_fetch`、`heapam_index_kill_item`。

## 与主核 / AI 的关系


暂无直接对应。主核的索引扫描应将“索引给出定位符”与“heap 侧取回并按 snapshot 验证”分层；只有明确满足 index-only 可见性条件时才可以跳过 heap 访问。

回表是「查找与取物分离」的一个实例：索引给的是引用（TID），取物的一方负责解释引用并处理被引用对象的所有版本。当被引用对象有版本链时，引用可以只指向链的起点，取物的一方沿链寻找适用的版本 —— 这种设计用「取物时多做一点」换来了「更新时少写索引」。index-only 则是反过来：当有一份可信的全局摘要（可见性图）能证明取物不必要时，就省掉这一跳。

## 参考


- [PostgreSQL 官方源码：heap index scan](https://github.com/postgres/postgres/blob/master/src/backend/access/heap/heapam_indexscan.c) —— 支撑 TID 回表、HOT 链与 index-only VM 分支
- [PostgreSQL 官方源码：table access method 索引接口](https://github.com/postgres/postgres/blob/master/src/include/access/tableam_indexscan.h) —— 支撑 heap AM 消费 index TID 的边界
- [PostgreSQL 官方文档：索引与 index-only scan](https://www.postgresql.org/docs/current/indexes-index-only-scans.html) —— 支撑 VM all-visible 使 index-only 扫描免于 heap 访问的条件

- [PostgreSQL 官方文档：仅索引扫描（Index-Only Scans）](https://www.postgresql.org/docs/current/indexes-index-only-scans.html)
- [PostgreSQL 官方文档：HOT（Heap-Only Tuples）](https://www.postgresql.org/docs/current/storage-hot.html)
- [PostgreSQL 源码：heapam_indexscan.c](https://github.com/postgres/postgres/blob/master/src/backend/access/heap/heapam_indexscan.c)
- [PostgreSQL 源码：heapam.c（heap_hot_search_buffer）](https://github.com/postgres/postgres/blob/master/src/backend/access/heap/heapam.c)

