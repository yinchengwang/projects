---
project: postgres
feature: generic-xlog-api
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/transam/generic_xlog.c
    symbols: [GenericXLogStart, GenericXLogRegisterBuffer, GenericXLogFinish]
---

# Generic WAL API

<figure class="wiki-viz" data-viz="postgres-b19-generic-xlog-api" data-kind="flow-chart" data-title="Generic WAL API：用页镜像差异代替自定义记录格式"></figure>

## 一句话职责

`GenericXLog` 为索引等不想维护专属 redo payload 的代码提供一层页变更记录门面：调用者改一份私有页副本，finish 时框架比较原页与新页、生成可重放 delta 并统一提交 WAL。

## 先讲个场景


一个新的访问方法或者一个扩展模块，有时候只需要做很朴素的页改动：往页里塞一条记录、改一个元数据字段、删掉一些条目。按正统的路子，它得为自己的 rmgr 定义一个 record 结构、写一遍把改动编码进 WAL 的代码、再写一遍在恢复时从 record 还原页面的 redo 函数，还要考虑版本兼容。这套模板化的代码对改动简单、量又小的模块来说不成比例。
Generic WAL API 换了个角度：与其描述「我做了什么业务操作」，不如直接描述「这一页的哪些字节从什么变成了什么」。调用者在开始的时候告诉框架「我要改这几页」，拿到的是一份**私有副本**；在副本上随便改；结束时框架比较原页与副本，把差异编码成若干片段写进一条 WAL 记录，并把副本的内容拷回真实页。恢复时 `generic_redo` 只做一件事：把这些片段按偏移量覆盖到页上。调用者不需要设计任何记录格式，redo 也不需要理解任何业务语义。
这一页讲这套 API 的数据结构、注册与结束的步骤、差异编码的细节、redo 如何应用，以及调用者必须自己承担的责任（锁、pin、失败时的清理）。它不替代通用的 WAL 插入接口，也不改变页访问规则；它是建立在它们之上的一个通用封装。

## 数据结构长什么样


### `GenericXLogState`

```c
struct GenericXLogState
{
    PGIOAlignedBlock images[MAX_GENERIC_XLOG_PAGES];
    GenericXLogPageData pages[MAX_GENERIC_XLOG_PAGES];
    bool isLogged;
};
```

`images[]` 必须放在最前面，因为整个结构体是按 `PG_IO_ALIGN_SIZE` 对齐分配的，而这一区的起始地址要直接满足 I/O 对齐；每一条 `PGIOAlignedBlock` 本身也是对齐的一块。`pages[]` 与 `images[]` 一一对应，第 i 个页描述里的 `image` 指向第 i 块 `images[i].data`。`isLogged` 是 `GenericXLogStart` 时缓存的 `RelationNeedsWAL(relation)`，决定 `GenericXLogFinish` 走哪条分支。

### `GenericXLogPageData`

字段：`Buffer buffer`（注册的缓冲，`InvalidBuffer` 表示空槽）、`int flags`（调用者登记的标志，如整页模式）、`int deltaLen`（delta 区已用字节数）、`char *image`（可修改的页副本）、`char delta[MAX_DELTA_SIZE]`（差异编码）。`MAX_DELTA_SIZE` 等于 `BLCKSZ + 2 * FRAGMENT_HEADER_SIZE`：两段（lower 与 upper）各最多一个 fragment 头加整页数据，这是上界。

### 页数上限

`MAX_GENERIC_XLOG_PAGES` 在公共头文件里定义为 `XLR_NORMAL_MAX_BLOCK_ID`（即 4）。这个数不是随便选的：WAL 记录里块引用的编号是 0..3 的范围，通用记录也落在同一套块引用机制里。超过就会有 `elog(ERROR, "maximum number %d of generic xlog buffers is exceeded")`。

### 片段头与常数

`FRAGMENT_HEADER_SIZE` 是两个 `OffsetNumber` 的大小（4 字节）。`MATCH_THRESHOLD` 等于它：当一段未改动的字节不超过一个头的大小时，与其为它断开两个片段（多两个头），不如把它并进片段里。`writeFragment` 依次写入 offset、length 和数据，并断言不超出 `delta` 的容量。页的「有效区域」解释为 `pd_lower` 之前与 `pd_upper` 之后的字节；两者之间是空闲的 hole，其中内容不参与比较，也不被记录。

### 为什么页副本要单独放在最前面并对齐

`PGIOAlignedBlock` 里的缓冲区是按磁盘页的对齐要求准备的：这种内存既可以被当作普通的页来读写，也可以直接交给底层 I/O 例程去写。通用 WAL 的状态里虽然不直接对副本做磁盘写入，但它沿用了这一对齐，原因写在 `image` 字段的注释里 —— 不要在别处原地改页，而是用一块对齐的内存来做修改。于是整个 `GenericXLogState` 也必须按 `PG_IO_ALIGN_SIZE` 分配，而数组放在结构体最前面，才能保证第一块的起始地址是对齐的，后续每块也自然对齐。

### 副本与真实页之间不是「双份」而是「计划」

真实 buffer 里的页在 `Finish` 之前始终是原样。副本只代表「我想让它变成什么样」。所以描述一个页需要的两类信息是分开的：一是「它是哪个 buffer、用什么标志」（`buffer` 与 `flags`），二是「它变成了什么」（`image` 的内容）。`delta` 不属于输入，它是 `Finish` 时由这两份镜像**算出来**的中间产物，算完立刻挂到 WAL 记录上，之后就不再需要。`deltaLen` 也只是在算的过程中记账用。

### `flags` 的两档语义

调用者传给注册函数、并被保存下来的 `flags`，在本页的实现里只区分一种情况：是否带 `GENERIC_XLOG_FULL_IMAGE`。带上它，`Finish` 就不算差异，而是把整页作为映像注册进去；不带它才走比较并写片段的路子。其它可能出现在通用 buffer 注册里的标志（比如 `REGBUF_STANDARD`、`REGBUF_WILL_INIT`）是由 `Finish` 自己补上的，而不是调用者在这个参数里传的。理解这一点就不会误以为传什么标志都会原样进入记录。

## 机制是什么



常规 rmgr 需要为每种页面修改定义自己的 record 结构、插入/redo 代码与兼容逻辑；对小型或扩展型 AM 来说，这笔开发成本可能大于其记录量。Generic WAL API 把工作形式化为一组页副本变更：调用者开始一个 `GenericXLogState`，为需要改的 buffer 注册工作副本，在副本上执行页面操作，然后 finish。框架比较原 buffer 与副本，编码「哪些 offset 区域要覆盖」的 fragments；redo 把 fragments 应用回页面，因此调用者不必自行设计一套 rmgr payload schema。

它是**专用 rmgr 之外的通用封装门面**，不是 WAL record 插入流程的通用替代，也不改变 buffer 锁/pin 的责任：调用者仍需按页面访问规则持锁、pin，并在失败时释放它们。本文不讲通用 XLog insert 公共入口（b01）或 rmgr 表注册（b15）；GenericXLog 本身使用 `RM_GENERIC_ID` 并提供固定的 `generic_redo`。是否适合读者/扩展使用取决于工作负载：没有真实的 generic_xlog caller，源码本身也只展示 API 定义与实现，清单把它作为「确有读者需求时保留」的有条件页是合理的边界提醒。

核心状态 `GenericXLogState` 持对齐的 `images[MAX_GENERIC_XLOG_PAGES]`、对应 `GenericXLogPageData pages[]` 与 `isLogged`；每个 page data 记录 buffer、flags、deltaLen、私有修改 image 与 delta 缓冲。`MAX_GENERIC_XLOG_PAGES` 在公共头中等于 `XLR_NORMAL_MAX_BLOCK_ID`，不是一个随业务页数无限增长的列表。API 不替 caller 获取/释放 buffer 锁 pin；`GenericXLogAbort` 的注释明确要求 caller 自行 release pins/locks。

从更抽象的角度看，它把「页面修改」这件事标准化为「两份页镜像之间的差异」，从而把记录格式的设计问题变成了一个字节比较问题。代价是 redo 对页面内容一无所知，因此它无法做业务层面的检查或优化，只能机械覆盖；收益是任何只改页面的模块都不必再写一遍模板代码。

从更抽象的角度看，它把「页面修改」这件事标准化为「两份页镜像之间的差异」，从而把记录格式的设计问题变成了一个字节比较问题。代价是 redo 对页面内容一无所知，因此它无法做业务层面的检查或优化，只能机械覆盖；收益是任何只改页面的模块都不必再写一遍模板代码。

## 怎么实现的



1. **开始并判断关系是否 WAL-logged。** `GenericXLogStart(Relation relation)` 以 `PG_IO_ALIGN_SIZE` 对齐分配 state，把 `RelationNeedsWAL(relation)` 缓存成 `isLogged`，并将各 pageData 的 image 指向对齐 images 区、buffer 设成 invalid。这个标志决定 finish 走 logged 或 unlogged 分支。
2. **注册 buffer 并复制页面。** `GenericXLogRegisterBuffer(state, buffer, flags)` 在线性扫描固定页数组时先复用已注册同一 buffer 的 image；遇到第一个空槽，就记录 buffer/flags 并把 `BufferGetPage(buffer)` 的 `BLCKSZ` 字节复制到私有 image，返回该 image 给 caller 修改。若槽位用尽则报错，不会悄悄覆盖已有 page。
3. **logged 分支先算差异、再把新 image 应用到实际 buffer。** `GenericXLogFinish` 对 WAL-logged relation 先 `XLogBeginInsert` 并进入 critical section；每个已注册页在原 buffer 仍未被改写时计算 delta（除 `GENERIC_XLOG_FULL_IMAGE` 外），然后将 image 的 lower 部分复制到真实页、把 `pd_lower..pd_upper` 的 hole 清零、再复制 upper 部分并标脏。full-image 模式注册 `REGBUF_FORCE_IMAGE | REGBUF_STANDARD`；delta 模式注册 standard buffer 与 `XLogRegisterBufData` 的 fragments。
4. **统一插入并回填页面 LSN。** 所有 buffer refs 与 delta 都准备完后插入单条 `RM_GENERIC_ID` record，得到 LSN，再将同一 LSN 写到全部实际页面，结束 critical section。这样同一 API 调用涉及的多页变更处在一个 WAL record 的 redo 单元里。
5. **delta 编码和回放规则。** 每个 fragment 由 `OffsetNumber offset`、`OffsetNumber length` 和 length 字节数据组成；未变化区域不写。`MATCH_THRESHOLD` 等于 fragment header（两个 OffsetNumber 的大小），当未改区域不大于 header 时把相邻差异合并，避免为省下少量 payload 反而多存一个 header。计算分 lower 与 upper 两段，不跨中间 hole 合并。redo 对每个 block ref 取 buffer，只有 `BLK_NEEDS_REDO` 时读取 delta 并逐 fragment memcpy；然后同样把 hole 置零并设置 record end LSN。
6. **unlogged 路径不发 WAL。** `isLogged == false` 时 finish 仍 critical-section 保护地把 image 全页复制回 buffer 并标脏，但不生成 WAL、也不设置页面 LSN，返回 `InvalidXLogRecPtr`。成功 finish 会释放 state；若构造中止，`GenericXLogAbort` 只释放 state，不应用任何 image，并把锁/pin 清理责任留给调用者。

再补充两点实现细节。第一，整个 `Finish` 的 logged 分支是在临界区里进行的：一旦开始把副本写回真实页，就要求这条 WAL 记录一定能写出去，否则可能出现「页已经改了但没有对应的日志」的不一致状态，崩溃恢复后这页就回不去。所以顺序是先算好差异、把块引用与数据都登记好，然后才改页，最后插入记录并回填 LSN。

第二，注册方式与普通 rmgr 完全一致，用的还是同一套接口：`XLogRegisterBuffer(block_id, buffer, REGBUF_STANDARD)` 登记块引用，`XLogRegisterBufData(block_id, delta, deltaLen)` 挂上该块的数据。也就是说通用记录并没有另走一条插入路径，它只是在「格式设计」这一层省掉了调用者的工作。差别在于：普通 rmgr 的块数据是它自己设计的结构，恢复时由它自己的 redo 函数解释；通用记录的块数据就是片段列表，由 `generic_redo` 解释。

还有一个容易被忽略的细节：`Finish` 把副本写回真实页时，并不是无条件整页覆盖，而是分 lower 与 upper 两段写，中间清空。这样写的结果也与 delta 的重放结果一致 —— 如果哪天两边不一致，redo 之后的页就与主库当时看到的页不同了。

关于 `generic_mask`：一致性检查（例如 `pg_amcheck` 的页检查）在比较页时应忽略那些「不承载逻辑内容」的字节。通用的页掩码函数把页头里的 LSN 与校验和掩掉，并把 `pd_lower` 与 `pd_upper` 之间的空闲区掩掉 —— 这与 `applyPageRedo` 把 hole 清零是同一个道理的两种表现：hole 里的残留字节不是数据，不能被用来判断两页是否一致。

另外一个实际的考虑是性能。差异计算在 `Finish` 时对每个注册页做一次全页比较，这在大页上不是零成本，但相比写一条整页记录所带来的 WAL 体积与 I/O，通常更划算。注释里称它为热点，并强调了比较循环要尽量紧凑 —— 这也是为什么它用逐字节的手写循环而不是调用现成的内存比较函数：需要的是「找出每一段连续的差异」，而这正是现成函数不提供的。

## 一次操作里数据怎么变


### 从开始到结束

`GenericXLogStart(relation)`：`palloc_aligned(sizeof(GenericXLogState), PG_IO_ALIGN_SIZE, 0)` 分配；`isLogged = RelationNeedsWAL(relation)`；把每个 `pages[i].image` 指向 `images[i].data`，`buffer` 设为 `InvalidBuffer`（标志空槽）。

`GenericXLogRegisterBuffer(state, buffer, flags)`：从 0 到上限线性扫描。碰到第一个空槽，就填 `buffer` 与 `flags`，把 `BufferGetPage(buffer)` 的 `BLCKSZ` 字节复制进 `page->image`，返回这个副本的指针。若碰到的是已经登记的同一个 buffer，直接返回已有的副本（注释承认这时 flags 怎么办并不明确，暂时沿用首次的）。扫描完没有空槽就报错。调用者在此之前必须已经把这个 buffer 锁住并 pin 住。

`GenericXLogFinish(state)`：若 `isLogged`，先 `XLogBeginInsert()` 再进入临界区。对每个已登记的页，在原 buffer 还没被改写的时候 `computeDelta` 算出差异；然后有两种注册方式：整页模式（`flags & GENERIC_XLOG_FULL_IMAGE`）注册 `REGBUF_FORCE_IMAGE | REGBUF_STANDARD`，普通模式注册 `REGBUF_STANDARD` 并用 `XLogRegisterBufData` 把 delta 挂上（`XLogRegisterBuffer(block_id, buffer, flags)` 里也带上 `REGBUF_STANDARD`）。接着把副本的内容写到真实页上：先写 `pd_lower` 之前的部分，把 `pd_lower..pd_upper` 的 hole 清零，再写 `pd_upper` 之后的部分，然后 `MarkBufferDirty`。所有页处理完，插一条 `RM_GENERIC_ID`、info 为 0 的记录，拿到 LSN；把同一个 LSN 写到每一页上，退出临界区。最后一个 `pfree(state)`。

若关系不需要 WAL，走另一条路：仍然在临界区里把副本全页拷回真实页并标脏，但不写 WAL、不设置页 LSN，返回 `InvalidXLogRecPtr`。这样日志关闭的关系（临时表、unlogged 表）也能复用同一套 API。

### delta 怎么算出来

`computeDelta(pageData, curpage, targetpage)` 取两个页头的 `pd_lower` 与 `pd_upper`，分两段调用 `computeRegionDelta`：lower 段从 0 到目标 `pd_lower`，upper 段从目标 `pd_upper` 到 `BLCKSZ`，两段的「有效范围」来自原页的页头。`computeRegionDelta` 逐字节比较：遇到不同的字节就开一个片段；连续相同的字节先记为「可能结束」，直到相同的字节数超过 `MATCH_THRESHOLD` 才真正收尾（把尾部那些相同的字节也包含进来），否则继续延展。函数开头的注释说它是热点，所以写法尽量紧凑。源码里还有 `#ifdef WAL_DEBUG` 下的自检：把算出的 delta 应用到一个临时拷贝上，与目标页比较，不等就报错。

### redo 怎么应用

`generic_redo(record)`：`Assert(XLogRecMaxBlockId(record) < MAX_GENERIC_XLOG_PAGES)`；对 `block_id` 从 0 到最大块号，没被引用的槽记为无效并跳过；有引用的调 `XLogReadBufferForRedo`。若返回 `BLK_NEEDS_REDO`，取页面与块数据，`applyPageRedo(page, blockDelta, blockDeltaSize)`：循环从 delta 里读出 offset、length，把接下来的 length 字节 `memcpy` 到页上。之后按页头把 hole 清零（delta 里不含 hole 的内容，清零是为了让恢复出来的页与应用时产生的页完全一致），`PageSetLSN(page, lsn)`（lsn 是 `record->EndRecPtr`），`MarkBufferDirty`。最后再遍历一遍把所有取到的 buffer 释放解锁。

### 中止

如果注册或修改过程中出了错，调用者调 `GenericXLogAbort(state)`：它只 `pfree(state)`，不碰任何真实 buffer。因为所有修改都发生在副本上，真实页从未被改过 —— 这正是这条设计带来的对称性。但锁与 pin 已经在 `GenericXLogRegisterBuffer` 之前由调用者拿了，abort 不管它们，调用者要自己释放。

## 边界与常见误解


- 以为 Generic WAL 会替调用者拿锁或 pin：不会。源码注释明确说调用者要自己处理锁与 pin，包括失败时的释放。
- 以为 `GenericXLogAbort` 会回滚真实页：不会。它只释放 state；真实页根本没被改过，所以不需要回滚。
- 以为 delta 一定比整页小：不一定。最坏情况下 delta 是 BLCKSZ 再加两个片段头。改动很大时应当用整页模式。
- 以为修改会立即反映到共享缓冲：不会。修改只在私有副本上，`Finish` 时才拷回去。
- 以为可以一次注册任意多页：不行。上限是 `MAX_GENERIC_XLOG_PAGES`（4），超过就报错。
- 以为同一 buffer 注册两次会得到两份：只返回同一个副本，flags 取第一次的。
- 以为 unlogged 关系会写 WAL：不会。仍走临界区保护地拷回副本并标脏，但不产生记录。
- 以为 delta 包含页的 hole：不包含。redo 会显式把 hole 清零，以保证与应用时看到的一致。
- 以为调用者可以直接改 `BufferGetPage(buffer)` 的内容：那样改动不在副本里，不会被记录，也不受 abort 保护。
- 以为 generic 记录需要自己注册 rmgr：不需要。它用内建的 `RM_GENERIC_ID`，redo 固定在 `generic_redo`。
- 以为 delta 记录的是「页的最终内容由谁负责」：不是，它只记录若干覆盖指令，页上没被覆盖的字节保持原样，因此原页必须与生成 delta 时的原页一致。

## 关键取舍


**记 page delta，而不是对所有修改一律记整页 image。** `computeRegionDelta` 仅保留变化 fragment，变化稀疏时记录能比 full page image 小；代价是 finish 要扫描页面比较，并在 redo 时重放多个变长 fragment。源码明确 `MAX_DELTA_SIZE` 上界为 `BLCKSZ + 2 * FRAGMENT_HEADER_SIZE`，最坏时两段各一个 header 加完整页数据，所以它不承诺 delta 总是更小。对于页面改动范围大或 caller 指定 `GENERIC_XLOG_FULL_IMAGE` 的情况，直接强制 full image，放弃压缩以避免计算 delta 与小幅压缩收益不成比例。

**caller 改私有 copy，而不是直接原地改 buffer 后再尝试撤销。** 放弃的是额外分配与一次页复制；换来 abort 时不会留下未记录的部分修改，且框架能对比原页与目标页计算 redo 数据。`GenericXLogAbort` 因此只需 free state，但它不替 caller unlock/unpin。替代方案要在每一个错误点保存 undo copy 或标记 buffer 状态，事务异常路径更复杂。

**`pd_lower` 与 `pd_upper` 之间的页内 hole 一律归零，不尝试在 delta 中保留其原值。** delta 不携带 hole 内容，redo 和本地 finish 都把 hole 清零以保证两边结果逐字节一致。放弃的是保留 hole 中可能存在的旧字节，换来不让未定义/已删除的页内残留内容导致 replay 与原 buffer 分叉；这种 canonicalization 也避免 WAL 泄露无关旧内容。

**固定最大页数，不动态扩容。** `MAX_GENERIC_XLOG_PAGES` 沿用 XLog record 可引用的 block 上限，state 数组静态包含每页 image 和最大 delta。放弃的是一次操作可登记任意多页，代价是超限时报 `ERROR`；换来 record block-id 与 API 状态数组边界一致、无 finish 期动态扩容。真实 fail path 是 `GenericXLogRegisterBuffer` 找不到空槽后直接 `elog(ERROR)`，caller 必须把操作分批或改用专属 rmgr。

- **记录差异而不是整页**：改动稀疏时显著更小；代价是 Finish 时要扫页比较，最坏时反而多两个头。
- **改副本而不是原地改**：放弃了省一次复制；换来 abort 的天然安全与差异计算的可能。
- **最多 4 页**：与通用块引用编号范围一致，实现简单；代价是大型批量修改要拆成多条记录。
- **不接管锁与 pin**：框架保持纯粹；代价是调用者必须自己保证页访问规则与错误路径的清理。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/transam/generic_xlog.c` | `GenericXLogStart` | 创建对齐的状态对象、初始化页槽与 `RelationNeedsWAL` 分支标志，为一次事务式页面修改提供私有副本容器 |
| `src/backend/access/transam/generic_xlog.c` | `GenericXLogRegisterBuffer` | 将 buffer 放入固定槽并快照到可修改 image；重复 buffer 返回原 image，超出页槽上限时报错 |
| `src/backend/access/transam/generic_xlog.c` | `GenericXLogFinish` | 对 logged relation 计算 delta、应用 image、登记 buffers/data、插入 generic record 并设置页 LSN；unlogged relation 则只写回脏页并返回 invalid LSN |

- `src/include/access/generic_xlog.h`：对外 API 声明、`MAX_GENERIC_XLOG_PAGES` 与 `GENERIC_XLOG_FULL_IMAGE` 标志。
- `src/backend/access/rmgrdesc/genericdesc.c`：`pg_waldump` 里对通用记录的描述输出。

## 参考



- [PostgreSQL 官方源码：generic_xlog.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/generic_xlog.c) —— GenericXLog 页副本、delta 与 redo 实现
- [PostgreSQL 官方源码：generic_xlog.h](https://github.com/postgres/postgres/blob/master/src/include/access/generic_xlog.h) —— 扩展可见 API 与最大 page 数边界
- [PostgreSQL 官方源码：genericdesc.c](https://github.com/postgres/postgres/blob/master/src/backend/access/rmgrdesc/genericdesc.c) —— generic record 的 block delta 人类可读描述

- [PostgreSQL 官方文档：Generic WAL Records](https://www.postgresql.org/docs/current/generic-wal.html)
- [PostgreSQL 源码：generic_xlog.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/generic_xlog.c)
- [PostgreSQL 源码：generic_xlog.h](https://github.com/postgres/postgres/blob/master/src/include/access/generic_xlog.h)

- [PostgreSQL 官方文档：Generic WAL Records](https://www.postgresql.org/docs/current/generic-wal.html)
- [PostgreSQL 源码：generic_xlog.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/generic_xlog.c)
- [PostgreSQL 源码：generic_xlog.h](https://github.com/postgres/postgres/blob/master/src/include/access/generic_xlog.h)

## 与主核 / AI 的关系


暂无直接对应。

这是「把变化描述为差异而非操作」的一个典型例子：用一个统一的通用表示（这里是片段列表）替换掉每种业务各自定义的一套操作语言。它的适用前提是「重放方只要能机械地应用差异就够」；一旦需要在重放时做语义判断（比如条件不满足就跳过），通用差异就无能为力了。

