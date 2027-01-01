---
project: postgres
feature: visibility-map
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/heap/visibilitymap.c
    symbols: [visibilitymap_set, visibilitymap_clear, visibilitymap_pin]
---

# Visibility Map

<figure class="wiki-viz" data-viz="postgres-c03-visibility-map" data-kind="flow-chart" data-title="可见性图（VM）：每堆页两位的保守摘要"></figure>

## 一句话职责


Visibility Map 为每个堆页保存保守的全可见与全冻结摘要，供 VACUUM 和 index-only scan 决定哪些堆页可免于检查。

可见性图是每堆页两个位的摘要，存在独立的 VM fork 里；`visibilitymap_set` 在临界区里设位，`visibilitymap_clear` 在改堆页时清位，`visibilitymap_pin` 负责第一步取页，`visibilitymap_get_status` 提供无锁的快速读取。

## 先讲个场景



对一张大表做索引扫描，如果一个索引项的可见性只靠堆页来判断，那么每取一个索引项都要去堆页确认「这一行我还看得到吗」。而实际上，对于一张很久没被改动的表，绝大多数页上的所有行都对该事务可见、并且都已经冻结，根本不需要去堆页看。如果能快速知道「这一页整体是干净的」，索引扫描就可以直接使用索引里的值（只要索引项覆盖了查询需要的列），跳过堆页的访问 —— 这就是 index-only scan 大幅减少 I/O 的原因。
承载这个「这一页干不干净」信息的就是可见性图（Visibility Map，简称 VM）。它不放在堆页里，而是每个关系旁边有一个单独的 fork（文件），按堆页的顺序，每页用两个位记录两件事：这一页上的所有行是不是对所有事务都可见，以及它们是不是都已经冻结（冻结意味着以后即使发生事务号回绕也不需要再动这一页）。它还有一个好处：VACUUM 可以看这两位的组合决定跳过一整页，也可以据此知道有多少页已经冻结，从而只报告「最老的未冻结事务号」。
这一页讲 VM 的位怎么排、在文件里的哪一页哪一字节、怎么先 pin 再设位、怎么清位、为什么读位可以不加锁、「坏页归零」为什么安全，以及它随主文件扩展和截断时怎样处理。它不负责 MVCC 的可见性判定（那是堆页和快照的事），也不替代堆页头的「所有可见」提示位。

## 数据结构长什么样



### 两个位

`visibilitymapdefs.h` 里定义：`VISIBILITYMAP_ALL_VISIBLE = 0x01`、`VISIBILITYMAP_ALL_FROZEN = 0x02`，两者合并成 `VISIBILITYMAP_VALID_BITS = 0x03`。`BITS_PER_HEAPBLOCK = 2`。每一位对应一个堆页的一个事实；把这两个值写成小写注释的助记：0x55 的二进制是 01010101，取每个 2 位对的低位；0xaa 是 10101010，取高位。所以一个字节里按「低位在前」的顺序放了四个堆页：第 0 个堆页占 bit 0 与 bit 1，第 1 个占 bit 2 与 bit 3，依此类推。

### 字节与页的映射

`MAPSIZE` 是一页能用来放位图的字节数：`BLCKSZ - MAXALIGN(SizeOfPageHeaderData)`。`HEAPBLOCKS_PER_BYTE` 是每个字节能表示的堆页数（`8 / 2 = 4`），`HEAPBLOCKS_PER_PAGE` 是 `MAPSIZE * HEAPBLOCKS_PER_BYTE`。于是三个宏：`HEAPBLK_TO_MAPBLOCK(x)` 是 `x / HEAPBLOCKS_PER_PAGE`（第几个 VM 页），`HEAPBLK_TO_MAPBYTE(x)` 是 `(x % HEAPBLOCKS_PER_PAGE) / HEAPBLOCKS_PER_BYTE`（该页内第几字节），`HEAPBLK_TO_OFFSET(x)` 是 `(x % HEAPBLOCKS_PER_BYTE) * BITS_PER_HEAPBLOCK`（该字节内的位移）。还有一个 `HEAPBLK_TO_MAPBLOCK_LIMIT` 处理边界（用于截断时计算需要的页数，向上取整）。

### VM 页的布局

它仍是一个标准的缓冲页：有页头（魔数、LSN、校验和等），但页头之后不再有行指针数组，而是直接把剩余空间当作一个字节数组，用 `PageGetContents(page)` 取出。这就是为什么 `MAPSIZE` 要从 `SizeOfPageHeaderData` 对齐之后开始算。因为不建行指针，所以 VM 页不能通过普通的元组接口读取，而只能按字节索引。

### 函数接口

对外有：`visibilitymap_pin`（准备 pin，可能扩展）、`visibilitymap_pin_ok`（检查已有 pin 是否覆盖该堆块）、`visibilitymap_set`（设位，返回旧值）、`visibilitymap_clear`（清位，返回是否真的清了）、`visibilitymap_get_status`（读位）、`visibilitymap_count`（统计置位数）、`visibilitymap_prepare_truncate` 与 `visibilitymap_truncation_length`（截断 VM 使其与主文件配套）。内部还有 `vm_readbuf`（读或扩展一个 VM 页，带 `extend` 参数）和 `vm_extend`。

### 为什么「坏页归零」安全

`vm_readbuf` 读页时用的读模式是 `RBM_ZERO_ON_ERROR`：如果这个 VM 页读不出来或校验和不对，就当作全零的页来用。注释解释了原因：清位（把某位当 0）永远是安全的，设位才需要确定的事实。所以损坏的 VM 页变成「全部未知」只会让系统多做几次堆页访问，而不会让它错误地跳过该看的页。反过来如果把损坏页当成全 1，index-only scan 就会跟着错误的位去跳过堆页，可能漏掉行。

### 位对的含义为什么要有「蕴含」关系

两个位并不是独立的两种标记。一位说「这一页上所有行对所有事务都可见」，另一位说「所有行都已冻结」。冻结是把行的事务号（插入它的、删除它的）替换成一个特殊值，表示「比任何在册事务都老」。如果一页上的行全都冻结了，那它们当然对所有事务可见 —— 所以「已冻结」成立蕴含「全可见」成立。代码用断言把这个蕴含钉死：设位时不允许只设冻结位；清位时如果清掉的是可见位，就必须连冻结位一起清（否则会出现「冻结着但不可见」这种自相矛盾的状态）。这也让读取方可以只检查全可见位就相信这一页可以跳过堆取，不必再单独看冻结位。

## 机制是什么


VM 位于关系独立的 visibility map fork，按堆块号映射到 VM 页中的紧凑位对。`VISIBILITYMAP_ALL_VISIBLE` 表示该堆页元组已知对所有事务可见，`VISIBILITYMAP_ALL_FROZEN` 表示其中元组均已冻结；all-frozen 必须同时满足 all-visible。位清零只表示未知或不再保证，不证明页上必然有不可见元组，因此它是“设位可信、清位不作结论”的保守摘要。

VM 本身不执行 MVCC 可见性判定，也不替代堆页的 `PD_ALL_VISIBLE` 提示。index-only scan 可根据 VM 信号跳过 heap fetch；VACUUM 可据此跳页或记录冻结进度。位更新必须与改变堆页事实的操作相协调：设位要在堆页锁保护下与相应 heap/WAL 修改同一关键区间完成，清位则必须确保该更新操作的 WAL 重放也会清掉 VM 位。

这里的关键约束不是「位怎么变」，而是「谁在什么时候可以改变位」。设位是一个正面结论（这一页确实全部可见/全部冻结），只有在持有堆页清理锁、确认了页上所有行、并且正处在写 WAL 的临界区里，才能给出这个结论；清位是一个负面结论的撤销（这一页不再保证干净），它只需要在修改堆页的同时把位清掉，并把两者放进同一条 WAL 记录。读位则被设计成无锁且允许陈旧 —— 因为陈旧的方向只可能是「以为还干净，其实已经被改了」，而这种风险由写入方对锁与内存屏障的遵守来排除。

## 怎么实现的



1. `HEAPBLK_TO_MAPBLOCK`、`HEAPBLK_TO_MAPBYTE`、`HEAPBLK_TO_OFFSET` 将堆块号转成 VM fork 的页、字节与位对位置；每页摘要由两个状态位组成。VM 页直接以 `PageGetContents` 存位图，不建立普通 line pointer 项。
2. 修改者先呼叫 `visibilitymap_pin` 取得覆盖目标 heap block 的 VM buffer pin；如果原 pin 已指向同一 VM 页就复用，否则释放旧 pin 并读取/必要时扩展 fork。读取用 `RBM_ZERO_ON_ERROR`，坏页可安全归零，因为清除摘要比错误地保留设位安全。
3. `visibilitymap_pin` 不要求持有堆页锁，因为读取 VM 页可能触发 I/O。调用者随后锁住堆 buffer 并确认页状态；`visibilitymap_set` 需要 VM buffer 已 pin 且排他锁定，调用方同时持有堆页 pin/排他锁，并在关键区段中更新摘要与写 WAL。
4. 清位路径要求传入正确且排他锁定的 VM buffer，不做 I/O；`visibilitymap_clear` 对请求的状态位做按位清除并标记 VM buffer dirty。清除 all-visible 时必须同时清 all-frozen，避免留下非法状态。heap 插入/更新/删除等操作把 VM 清除与主页变更纳入同一 WAL 语义。
5. `visibilitymap_get_status` 为读取复用正确 pin 或读取已有 VM 页，单字节读取不加 VM 页锁，结果可能短暂陈旧；一致性依赖调用方与 heap/index 页的锁顺序。VM fork 扩页则在 buffer 管理路径创建零页并广播 smgr cache invalidation。

再补一个关于可见性图与堆页头 `PD_ALL_VISIBLE` 提示位的关系。堆页头也有「这一页全可见」的标志位，它在设 VM 位时被一并置上，作用是让 VACUUM 在扫描时不必每次都去查 VM 就能知道此页的提示；两者是同一事实的两种记录。但堆页头的位在修改页时只能随页一起清掉（修改就是改页本身），而 VM 位可以被更早地清掉。这也是为什么修改页的代码路径都要显式清 VM 位：只清了页头标志，索引扫描仍可能凭 VM 跳过堆页。

另一个实现上的注意点是「设位之后要不要更新空闲空间映射」。VACUUM 或剪枝让一页新变成全可见时，这一页上可能腾出了空间（比如之前有死行），所以要把该页的空闲空间报告给 FSM；但如果是机会式剪枝且只是把行标为死（还没回收空间），则不需要。这个判断依赖 `visibilitymap_set` 返回的旧状态值 —— 只有从「不是全可见」变成「全可见」的那一次才需要。

还有一个细节是「何时把页头的全可见提示位与 VM 位一起设置」。页头的提示位与 VM 位记的是同一件事，但它们的工作方式不同：页头位存在堆页里，随页一起被重放与刷盘；VM 位存在另一个文件里，需要单独的 WAL 记录或者与堆记录合并。源码里两者的设置发生在同一个临界区里（`heap_page_prune_and_freeze` 同时在堆页与 VM 页上操作，并在同一条记录里同时注册两个缓冲），这就保证了重放之后两者一致。反过来，修改堆页时清位也要两边都清。

读位的调用者还要负责释放它拿到的 pin：`visibilitymap_get_status` 若需要读 VM 页会把缓冲放到 `*vmbuf` 里，调用者用完要 `ReleaseBuffer`，或者把这个 pin 留给后续的设位/清除操作复用。扫描时往往会把这个缓冲放在扫描描述符里（堆表的 `rs_vmbuffer`），每次换块时检查是否仍是同一个 VM 页，是则复用 —— 因为一张 VM 页覆盖几千个堆页，复用能省掉大量 pin 与查找。

## 一次操作里数据怎么变



### 设位：分两步，因为第一步可能读盘

设一位是个「两阶段」操作。第一阶段 `visibilitymap_pin(rel, heapBlk, &vmbuf)`：在进入叫它之前，调用者的 `*vmbuf` 应是无效缓冲或之前由 pin / get_status 得到的有效缓冲。若它已经指向这个堆块所在的 VM 页，直接返回；否则先 `ReleaseBuffer(*vmbuf)`（它属于另一张 VM 页，已经没用了），再 `*vmbuf = vm_readbuf(rel, mapBlock, true)`。`vm_readbuf` 会先确认这个 VM 文件的块数是否已缓存（若没缓存，先 `smgrexists` 再取块数，没有这个 fork 就把缓存值当成 0），然后在缓冲管理里按 `RBM_ZERO_ON_ERROR` 和按需初始化的方式取得目标页；若它还不存在就调 `vm_extend`：用 `ExtendBufferedRelTo` 带着「必要时建 fork」「清掉大小缓存」等标志扩展到这个块号，新页初始化为一个只带页头的空页。扩展之后还要 `CacheInvalidateSmgr` 给其他后端发一条失效消息，让它们丢掉可能已经过时的 `smgr` 缓存。这一步不应在持有堆页锁时做，因为读 VM 页可能触发磁盘 I/O。

第二阶段 `visibilitymap_set(heapBlk, vmBuf, flags, rlocator)`：调用者必须已经把 VM 页排他锁住，并且处在「要写 WAL 的临界区里」（函数里的断言是 `InRecovery || CritSectionCount > 0`）。断言检查 flags 合法、且不允许只设 `ALL_FROZEN`（那会违反「已冻结必已全可见」的约束）；检查 vmBuf 有效、页号正是 `HEAPBLK_TO_MAPBLOCK(heapBlk)`、由本进程排他锁着。然后取 `map = PageGetContents(page)`，读当前位 `status = (map[mapByte] >> mapOffset) & VISIBILITYMAP_VALID_BITS`。若 `flags != status`：把 `flags << mapOffset` 或进该字节，并 `MarkBufferDirty(vmBuf)`。最后返回设置之前的 `status` 供调用者参考（例如用来判断这是否是一次「新变成全可见」的转变，从而决定要不要更新空闲空间映射）。

堆页那边的改动与这里的设位是在同一个临界区里完成的：比如 VACUUM 把一页上该冻结的行都冻结了、页现在全可见了，它在改堆页与设可见性图位时写同一条（或同一组）WAL 记录，重放时两者一起生效。

### 清位：不做 I/O，边清边标脏

`visibilitymap_clear(rlocator, heapBlk, vmbuf, flags)` 的参数里必须有正确的 VM 页缓冲。若传入的缓冲无效，或它的块号不等于要清的那一位所在的 VM 页，直接 `elog(ERROR, "wrong buffer passed to visibilitymap_clear")` —— 因为它不做 I/O，不会替你去换页。断言里还有一条：`flags != VISIBILITYMAP_ALL_VISIBLE`，即调用者不能只清 all-visible 而留下 all-frozen，必须把 `VISIBILITYMAP_VALID_BITS` 一起传进来。`mask = flags << mapOffset`；若 `map[mapByte] & mask` 非零，就 `map[mapByte] &= ~mask`、标脏、返回 true；否则返回 false，不标脏。清位通常发生在插入、更新、删除时：往一页上写入新行会让它不再「对所有事务可见」，所以这些操作在改堆页、写 WAL 的同时把 VM 位清掉。

### 读位：不加 VM 页锁，靠写方的顺序

`visibilitymap_get_status(rel, heapBlk, &vmbuf)`：如果 `*vmbuf` 有效但不是需要的 VM 页，就释放它并置为无效；无效时调 `vm_readbuf(rel, mapBlock, false)`（不扩展），若 VM 页不存在（比如这个关系还没有任何页被冻结过），直接返回 0 表示未知。否则取 `map[mapByte]`、右移、按位与 3，返回。函数没有拿任何锁：注释明说单字节读是原子的，内存序问题留给调用者。至于为什么对最主要的用途（index-only scan 决定是否跳过堆页）足够安全，注释给了一段论证：**插入**时清位发生在索引更新之前，而读索引页的 TID 是在索引页的共享锁下，与更新索引的排他锁互斥，锁的释放与获取提供完整的内存屏障，所以只要扫描看到了新插入的 TID，就一定看到已被清掉的 VM 位；**删除**时清位不与索引页访问同步（删除并不改索引页，只有 VACUUM 才删索引项），因此可能看到相当陈旧的值，但被删的行要到删除事务提交（或语句结束）才变得不可见，而清位时对 VM 缓冲的解锁是写屏障，扫描者若拿到包含该删除事务的快照则必然在此之后获取了 `ProcArrayLock`（读屏障），所以也不会错误地跳过仍然可见的行。

### 扩展与截断

扩展走 `vm_extend`（上面已述）。截断则由主文件的截断驱动：`visibilitymap_prepare_truncate(rel, nheapblocks)` 用 `HEAPBLK_TO_MAPBLOCK_LIMIT` 算出新主文件长度对应的 VM 应有页数；若 VM 文件比这个长，就需要把最后一页里超出的字节与位清零 —— 取最后一个缓冲区、锁定、`START_CRIT_SECTION`，`MemSet` 清掉 `truncByte + 1` 之后的全部字节，并用 `map[truncByte] &= (1 << truncOffset) - 1` 掩掉末字节里多余的高位；`MarkBufferDirty`；若关系需要 WAL 且启用了校验和（怕在截断记录之前这个页被刷出去而撕裂），还会用 `log_newpage_buffer` 记一条整页镜像。`visibilitymap_count` 则按同样的映射遍历，数出置位数量，供统计信息使用。

## 边界与常见误解



- 以为 VM 位是精确的：不是。位为 0 只表示「不知道或不保证」，实际可能仍然全可见。只有置位是有保证的。
- 以为 all-frozen 可以单独设：不可以。`visibilitymap_set` 断言不允许只设 all-frozen；清 all-visible 时必须同时清 all-frozen。
- 以为 `visibilitymap_get_status` 会拿锁：不会。它不加 VM 页锁，结果可能短暂陈旧，调用方要自己保证并发正确。
- 以为可以把读到的 VM 位当成「这一页一定有不可见行」的证据：不能。0 只是保守的未知。
- 以为在持有堆页锁时调用 `visibilitymap_pin`：不应当。第一阶段可能要读盘，设计上放在锁堆页之前。
- 以为 `visibilitymap_clear` 会替你取页：不会。它不做 I/O，传入的缓冲页号不对就直接报错。
- 以为 VM 文件里的坏页会导致报错：不会。读取用「出错即归零」模式，坏页等价于全部未知。
- 以为设位不需要临界区：不是。`visibilitymap_set` 断言调用者正在临界区里（或正在恢复），因为它必须与堆页改动在同一条 WAL 记录里生效。
- 以为 VM 页像普通页那样有行指针：没有。页头之后就是裸的字节数组。
- 以为截断主文件后 VM 的位可以不管：不行，末字节里多出来的位必须掩掉，页外的字节必须清零，否则会留下指向不存在堆页的位。

## 关键取舍


- 源码事实：VM 只保证 set bit 为真，clear bit 允许“实际全可见但摘要未知”；损坏 VM 页读取时采用 `ZERO_ON_ERROR`。架构推论：以可能多做 heap I/O 换取不因过时或损坏摘要漏读、不正确跳过；若把清位解释为精确“不可见”，就需要每次改动都维护更昂贵的反向事实。
- 源码事实：pin VM 页与锁堆页分两阶段，`visibilitymap_set` 要求两边相关保护并进入 WAL critical section；读取/扩展 VM 可能 I/O，故不能持堆页锁做第一步。架构推论：此顺序在避免锁跨 I/O 与维护原子语义之间折中；反过来持 heap lock 再取 VM 页可能造成长时间锁占用及锁序风险，拆开设位则会出现摘要与页事实不匹配的窗口。
- 源码事实：`visibilitymap_get_status` 不锁 VM 页，允许读到瞬时陈旧位；源码对 index-only scan 的安全性依赖插入先清 VM、再发布 index TID 的锁同步，以及删除事务提交与快照建立的屏障。架构推论：无锁读降低 VM 热页竞争，但仅在调用方遵守这些写入顺序时成立；若其他路径绕开排序，读到旧 all-visible 就可能跳过必要 heap fetch。

- **设位可信、清位不作结论**：读取方可以放心相信 1；代价是 0 的含义只是未知。
- **坏页归零**：损坏的 VM 页当作全部未知，最坏是多做堆页访问；代价是不会因此出错。
- **读位不加锁**：热路径无锁竞争；代价是正确性由写入顺序与屏障来保证，任何绕开顺序的新路径都要自己论证。
- **先 pin 后设位、分两阶段**：避免持堆页锁做可能 I/O 的读页；代价是调用方要管理一个跨两阶段的缓冲 pin。
- **设位要求临界区**：保证与 WAL 一起生效；代价是调用方必须把设位嵌入已有的临界区里，而不是单独调用。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/heap/visibilitymap.c` | `visibilitymap_set` | 在调用方已 pin/排他锁住 VM 页且持有堆页保护时设置摘要位，并返回修改前状态。 |
| `src/backend/access/heap/visibilitymap.c` | `visibilitymap_clear` | 对既有 VM buffer 清指定摘要位，不做 I/O，供改变堆页可见性事实的写入路径同步撤销保证。 |
| `src/backend/access/heap/visibilitymap.c` | `visibilitymap_pin` | 取到覆盖目标 heap block 的 VM 页 pin，允许同页复用并在跨 VM 页时释放旧 pin。 |

- `src/include/access/visibilitymap.h`：`visibilitymap_pin`、`visibilitymap_set`、`visibilitymap_clear`、`visibilitymap_get_status` 等声明。
- `src/backend/access/heap/heapam.c` 与 `pruneheap.c`、`vacuumlazy.c`：设位与清位的实际调用点。
- `src/include/storage/bufmgr.h`：`ExtendBufferedRelTo` 与读取标志。

## 与主核 / AI 的关系


主核没有按 heap block 记录 all-visible/all-frozen 位的直接同构结构。可以借鉴 VM 将昂贵检查结果做成保守摘要、读取时只以“可信置位”跳过工作；不能把该提示类比为主核的事务快照、对象可见性或持久化状态。

可见性图是「无锁读 + 放宽的单调摘要」的教科书式例子：读者不加锁，读到的值可能旧，但设计保证「旧」的方向永远是保守的（把 1 看成 0 无害，把 0 看成 1 才有害），再配合写方的顺序与屏障，让最关键的用途也安全。在任何有「只读摘要 + 写者并发更新」的场合，都可以检查是否具备这两条：摘要单调可信、陈旧方向安全。

## 参考


- [PostgreSQL 文档：Visibility Map](https://www.postgresql.org/docs/current/storage-vm.html) —— 说明 VM 的 all-visible/all-frozen 位与其在 index-only scan 中的用途。
- [PostgreSQL 官方源码：Visibility Map 实现](https://github.com/postgres/postgres/blob/master/src/backend/access/heap/visibilitymap.c) —— 支撑位图映射、pin/锁顺序与 WAL 协作事实。

- [PostgreSQL 官方文档：VACUUM 与可见性图](https://www.postgresql.org/docs/current/routine-vacuuming.html)
- [PostgreSQL 官方文档：Index-Only Scans 与可见性图](https://www.postgresql.org/docs/current/indexes-index-only-scans.html)
- [PostgreSQL 源码：visibilitymap.c](https://github.com/postgres/postgres/blob/master/src/backend/access/heap/visibilitymap.c)
- [PostgreSQL 源码：visibilitymapdefs.h](https://github.com/postgres/postgres/blob/master/src/include/access/visibilitymapdefs.h)

