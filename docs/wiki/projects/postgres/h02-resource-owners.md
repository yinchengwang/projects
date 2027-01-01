---
project: postgres
feature: resource-owners
page_type: feature
schema_version: 2
refs:
  - path: src/backend/utils/resowner/resowner.c
    symbols: [ResourceOwnerCreate, ResourceOwnerRemember, ResourceOwnerRelease, ResourceOwnerDelete]
---

# 资源所有者与错误期回收

<figure class="wiki-viz" data-viz="postgres-h02-resource-owners" data-kind="flow-chart" data-title="资源所有者与错误期回收"></figure>

## 一句话职责


ResourceOwner 为查询与事务范围内的非内存资源登记所有权，并在完成或中止时按依赖顺序批量释放。

讲 ResourceOwner 这一可嵌套的资源归属机制：登记 buffer pin/锁/文件等非内存资源，按阶段在正常或错误路径上统一释放。

## 先讲个场景


设想一条查询在执行中途被取消，或者遇到错误。此时它可能已经：从缓冲区读了好几页（持有 buffer pin）、锁了几张表、打开了一个临时文件、在 syscache 里引用了几个元组。正常结束时会按部就班地把这些一个个释放掉；可是报错会通过长跳转（`siglongjmp`）直接跳回事务处理循环，中途那些「释放」语句一行都不会执行。如果没人兜底，pin 会一直占着缓冲区、锁会一直不放 —— 数据库很快就无法工作。

PostgreSQL 的答案是 **ResourceOwner**（资源所有者）：一个记录「当前操作持有哪些非内存资源」的可嵌套节点。资源被获取时会登记到当前 owner 上（如 `ResourceOwnerRememberBuffer` 记录一个 buffer pin）；正常路径释放资源后把它从记录里移除（forget）；如果出错跳过了正常路径，事务清理会调用 `ResourceOwnerRelease`，让 owner 按阶段把所有已登记的资源统一释放。于是无论从哪条路径退出，资源都能被回收。

本页讲 ResourceOwner 的结构、登记与释放协议（尤其是「先预留空间、再获取资源」的约定）、三阶段释放，以及它怎样与事务、子事务嵌套。内存的管理是另一套（内存上下文）；具体每种资源怎样释放由各自的回调实现。

## 数据结构长什么样


### `ResourceOwnerData` 与 `ResourceOwnerDesc`

一个 `ResourceOwnerData`（`utils/resowner.h`）包含：`parent`（父 owner）与 `firstchild`/`nextchild`（子 owner 链，构成一棵嵌套树）、`name`（调试名）、`releasing`（是否正在释放）、`narr`/`narr_items`（一个固定大小的数组，用于保存近期频繁登记的资源，数组满时溢出到哈希表）、`hash`/`nhash`/`nhash_items`（哈希表，保存大量长持有的资源）、`locks`（锁引用的专用缓存，与锁管理器的本地锁表对接）、以及各类计数（如持有的锁数量）。每个资源项由两部分组成：一个 `Datum`（资源句柄，例如 buffer 号、文件号、指针）与一个 `ResourceOwnerDesc *`（描述符）。`ResourceOwnerDesc` 里声明了 `name`（名字）、`release_phase`（释放阶段）、`release_priority`（优先级）、`ReleaseResource`（释放回调，接收 `Datum` 并真正释放该资源）、`DebugPrint`、`ShowLeakWarning` 等。

### 两种存储：小数组与哈希表

`ResourceOwner` 对资源的记录采用了「两级存储」：刚登记的资源先放进固定大小的小数组（线性查找，对少量项非常快）；数组满时把其中的项移入开放寻址哈希表，之后的新项进哈希表。这样常见的「刚获取、马上释放」的场景走的是数组的快速路径，而「持有大量资源」（例如一个事务锁了很多表）则靠哈希表扩展。锁引用还有更专门的缓存（与锁管理器的本地锁表配合）。哈希表在满时扩容 —— 这也是为什么在获取资源之前要先调用 `ResourceOwnerEnlarge` 预留空间：扩容可能失败并抛错，若资源已拿到就漏了。

### 两个阶段常被忽略的细节

**局部数组是「未排序」的**。`ResourceOwnerData` 里的数组项按登记顺序存放，当数组满时，新登记的资源会转进 `hash`；已进入哈希的项不会回到数组。数组的容量在源码里有固定的宏（`RESOWNER_ARRAY_SIZE`），这意味着一个「短期只持有少量资源」的操作（比如扫描一行时取一个 pin 就放）走的是纯数组路径，查找是线性比较 `Datum` —— 对十几项以内的数组，这比哈希还快。哈希表用开放寻址（`ResourceOwnerHash` 结构），负载高时通过 `ResourceOwnerEnlarge` 提前扩容。

**per-type 的「Desc」是静态常量**。每种资源（buffer、relation 引用、snapshot、catcache 元组、临时文件、tupdesc 等）都有一个在源码里静态定义的 `ResourceOwnerDesc`，其中 `release_phase` 表明它属于三阶段中的哪一个，`release_priority` 决定同一阶段内的相对顺序（数字小的先放），`ReleaseResource` 是释放回调。由于 `Desc` 是静态的，`Remember` 时只需把指针存进记录项即可；排序时按这些字段比较。这也意味着新增一种可登记的资源，只需提供一个 `ResourceOwnerDesc` 与对应的 Remember/Forget 包装，无需修改 ResourceOwner 的通用代码。

### `ResourceReleasePhase` 三个枚举值与含义

`RESOURCE_RELEASE_BEFORE_LOCKS`（锁之前）：这一阶段放掉的资源在「别的后端看来」是事务持有状态的可见部分 —— 比如 buffer pin、以及一些需要在放锁前清理的文件/临时对象；`RESOURCE_RELEASE_LOCKS`（锁）：由锁管理器按 `isCommit` 与是否顶层事务决定是保留锁（提交时顶层事务持有的某些锁可以留到事务结束）还是释放（中止则释放）；`RESOURCE_RELEASE_AFTER_LOCKS`（锁之后）：放掉其余的、纯 backend 内部的资源，它们不影响其他后端。

## 机制是什么



ResourceOwner 是可嵌套的资源归属节点；每种资源由 `ResourceOwnerDesc` 定义释放阶段、优先级与释放回调。资源 owner 记录 buffer pin、引用类资源、临时文件等类型，并以局部数组、hash table 和独立锁缓存兼顾近期频繁 remember/forget 与大量长持有资源。

它不替代资源本身的常规释放 API，也不负责分配这些对象的内存；正常路径可以及时 forget/release，owner 主要保证异常退出时仍可回收。释放被拆成锁前、锁阶段、锁后多个 phase，以便先清理对其他 backend 可见的资源，再释放锁，最后清理 backend 内部资源。

ResourceOwner 解决的是「资源生命周期」问题，与内存上下文解决「内存生命周期」是并行的两条线。它们有共同的设计哲学：**不要指望每个调用点都正确释放，而是把归属集中起来，由上层统一回收**。区别在于：内存上下文能整片回收，是因为内存不需要「释放顺序」；而 buffer pin、锁、文件这些资源有顺序与并发可见性要求（先放 pin 再放锁），所以 ResourceOwner 必须分阶段释放，并且每种资源要有一个「怎样释放我」的回调（`ResourceOwnerDesc.ReleaseResource`）。另一个区别是 ResourceOwner 的登记/撤销是显式的（`Remember`/`Forget`），正常路径上你仍要写释放代码；owner 是兜底。

ResourceOwner 解决的是「资源生命周期」问题，与内存上下文解决「内存生命周期」是并行的两条线。它们有共同的设计哲学：**不要指望每个调用点都正确释放，而是把归属集中起来，由上层统一回收**。区别在于：内存上下文能整片回收，是因为内存不需要「释放顺序」；而 buffer pin、锁、文件这些资源有顺序与并发可见性要求（先放 pin 再放锁），所以 ResourceOwner 必须分阶段释放，并且每种资源要有一个「怎样释放我」的回调（`ResourceOwnerDesc.ReleaseResource`）。另一个区别是 ResourceOwner 的登记/撤销是显式的（`Remember`/`Forget`），正常路径上你仍要写释放代码；owner 是兜底。

值得注意的是「谁拥有资源」与「谁登记资源」并不总是一回事：owner 记录的是「在当前这个操作的名义下取得的资源」。一个子事务自身的 owner 可以登记它自己获取的 pin，而父事务的 owner 登记父层取得的资源；资源释放时沿父子递归分阶段处理。还有一个重要约定是 `CurrentResourceOwner` 是全局变量，与 `CurrentMemoryContext` 类似，调用者可以在进入某段代码时切换 owner，于是公共代码不必知道自己是在事务、portal 还是子事务的名义下工作。

## 怎么实现的



1. `ResourceOwnerCreate` 在 `TopMemoryContext` 分配并清零 owner，设置 parent-child 链与调试名称。`CurrentResourceOwner` 等全局指针指示当前操作归属层级。
2. 资源获取方先调用 `ResourceOwnerEnlarge` 预留记录空间，再获取资源并用 `ResourceOwnerRemember` 记录 `Datum` 与 `ResourceOwnerDesc`；预扩容先于资源获取，避免资源已取得后记录扩容 OOM 导致泄漏。
3. 少量近期对象进入固定数组，数组满时移入开放寻址 hash；锁引用有专用小缓存，超出后由 lock manager 的本地表路径处理。`ResourceOwnerForget` 在正常释放后移除一项记录。
4. `ResourceOwnerRelease` 对当前 owner 及后代逐 phase 递归执行；首次释放时按 `ResourceOwnerDesc.release_phase` 和优先级排序，并设置 releasing 状态，阻止回调期间新增/forget 记录破坏遍历。
5. BEFORE_LOCKS 阶段先释放 buffer pins 等资源，避免释放锁后其他 backend 观察到事务仍持有可见资源；LOCKS 阶段依顶层/子事务及 commit/abort 语义释放或转移锁；AFTER_LOCKS 阶段处理剩余内部资源。每个资源从表中移除后才调用释放回调，避免回调报错后重复释放。
6. 完成所有资源释放后，调用者才能 `ResourceOwnerDelete`；它要求资源已清空，递归删除子 owner、从父树摘除再释放 owner 内存。错误中止路径会运行释放 phase，避免错误退出留下 pins、文件或其他已登记资源。

实现里几个关键点。**先 Enlarge 后获取**：`ResourceOwnerEnlarge` 在获取资源之前预留好记录空间，这样如果扩容失败（OOM）就不会出现「资源已到手但记不下」的泄漏窗口 —— 这是 API 的硬约定，调用点必须遵守。**两级存储**：近期少量资源放固定数组，数组满后溢出到开放寻址哈希表；释放时再按阶段/优先级排序，所以登记快、释放有序。**释放时先摘除再回调**：每个资源在调用其释放回调之前先从记录中移除，这样即使回调里报错，也不会再次尝试释放同一个资源。**releasing 标志**：释放期间禁止新增或 forget，避免遍历被打断。**与锁管理器的配合**：锁引用有自己的缓存，锁的实际释放由锁管理器按事务语义（提交保留还是中止释放）处理。

实现里几个关键点。**先 Enlarge 后获取**：`ResourceOwnerEnlarge` 在获取资源之前预留好记录空间，这样如果扩容失败（OOM）就不会出现「资源已到手但记不下」的泄漏窗口 —— 这是 API 的硬约定，调用点必须遵守。**两级存储**：近期少量资源放固定数组，数组满后溢出到开放寻址哈希表；释放时再按阶段/优先级排序，所以登记快、释放有序。**释放时先摘除再回调**：每个资源在调用其释放回调之前先从记录中移除，这样即使回调里报错，也不会再次尝试释放同一个资源。**releasing 标志**：释放期间禁止新增或 forget，避免遍历被打断。**与锁管理器的配合**：锁引用有自己的缓存，锁的实际释放由锁管理器按事务语义（提交保留还是中止释放）处理。

源码里 `ResourceOwnerRelease` 还有一个「一次排序、多次释放」的做法：第一次为某个 owner 释放时（`sorted` 为假），会遍历所有登记资源，按 `release_phase` 和 `release_priority` 排序，并记录一个「下一次从哪里继续」的游标信息；后续的 release 调用（切换到下一个 phase 时）不再重排，而是接着走。`ResourceOwnerReleaseAll` 是「一次性跑完所有阶段」的便捷入口，供 `ResourceOwnerDelete` 之前或部分特定场景使用。此外，`ResourceOwnerForget` 在找不到对应记录时会 `elog(ERROR)`，帮助在开发期发现不平衡的 Remember/Forget。

## 一次操作里数据怎么变



看一次「读缓冲区」的登记与释放：某个节点调用 `ReadBuffer` 得到一页的 pin，调用方在取 pin 之前先 `ResourceOwnerEnlarge(currentOwner)`（为即将记录的这个资源预留空间），拿到 buffer 之后调用 `ResourceOwnerRememberBuffer(currentOwner, buffer)`，把（buffer 号，buffer 的 `ResourceOwnerDesc`）记入当前 owner。此后这页一直被 pin 住；直到某次用完了，调用 `ReleaseBuffer(buffer)`，并在释放之后 `ResourceOwnerForgetBuffer(currentOwner, buffer)` 撤销记录。如果代码忘了 Forget，释放时 owner 仍认为持有它 —— 这在调试构建下会给出泄漏警告。

现在设想这条路径中途出错：读取下一页时遇到错误，长跳转把控制权交回事务循环。`AbortTransaction` 会找到当前事务的 `ResourceOwner`，调用 `ResourceOwnerRelease(owner, RESOURCE_RELEASE_BEFORE_LOCKS, false, true)`。release 开始时它会把 owner 上登记的资源按各自的 `release_phase` 与 `release_priority` 排序（第一次释放时），并设 `releasing` 标志。在 `BEFORE_LOCKS` 阶段，它遍历所有属于该阶段的资源（如 buffer pin、临时文件等），对每个资源先从表中移除，再调用其 `ReleaseResource` 回调 —— 于是那个一直没被释放的 buffer pin 在这里被放掉。随后 `LOCKS` 阶段处理锁（按 abort 语义释放），`AFTER_LOCKS` 处理剩余的内部资源。全部阶段结束后，这个 owner 的资源已经清空，调用者才能 `ResourceOwnerDelete` 它。

还要说明两种方向的「转移」。子事务提交时，子 owner 持有的资源并不消失，而是**并入父 owner**（或按类型释放），这样在父事务结束前这些资源仍被正确记录；子事务中止时，只对本子 owner 跑一遍 release（`isCommit=false`），它的资源被释放而父 owner 的资源保持不变 —— 这正是 `SAVEPOINT` 回滚的资源语义。另外，一个 owner 就算「没有登记任何资源」，release 也要对它的子 owner 递归执行（子 owner 先处理），所以嵌套结构在释放时是自底向上的。

### 反过来：正常完成时资源的记录是怎样清空的

如果查询顺利执行完，情况很简单：每一个 GetBuffer 都有配对的 ReleaseBuffer，并且释放之后都会调用对应的 Forget，于是数组/哈希表里的记录被逐个移除。到事务提交时，`ResourceOwnerRelease` 面对的是一个基本空的 owner，只是走一遍流程。

真正需要 ResourceOwner 兜底的是「有资源还没忘掉」的那种状态。假设某段代码在取到 pin 之后、释放之前收到一个错误，长跳转跳过释放；又或者某处代码忘了写 Forget。此时提交/中止的释放阶段仍然会发现这个记录，并按 `ResourceOwnerDesc.release_phase` 把它归到对应阶段放掉。也就是说，兜底路径与正常路径用的是同一套「从记录到释放」的机制：正常路径每释放一个就 Forget 一个，结果列表为空；异常路径不 Forget，列表非空，释放阶段把它们处理掉。正因为这两者是同一条路径，泄漏的可能性被压到很低。

## 边界与常见误解



- **误解：有了 ResourceOwner 就不用显式释放资源了。** 不是。正常路径仍应及时释放（并 Forget）；owner 主要保证异常退出时兜底。把大量资源长期挂在 owner 上而不释放，会让释放阶段变得很慢，也占着资源不放。
- **误解：可以先拿到资源，再调用 `ResourceOwnerRemember`（让它自动扩容）。** 不行，API 要求先 `ResourceOwnerEnlarge` 预留空间再取资源。若先取资源后扩容失败，资源就会泄漏。
- **误解：释放顺序无所谓。** 释放分 `BEFORE_LOCKS`、`LOCKS`、`AFTER_LOCKS` 三个阶段，buffer pin 等必须在释放锁之前放掉，否则别的后端可能在锁释放后看到旧事务仍持有 pin 的短暂不一致。
- **误解：ResourceOwner 只用于事务。** 它也可以嵌套用于子事务、portal、执行器等；子事务中止时只释放它自己那一层的资源，外层的资源不受影响。
- **误解：释放回调里可以随便增删记录。** 释放期间 owner 处于 `releasing` 状态，禁止新增或 forget 记录，以免破坏正在进行的遍历。
- **边界**：本页讲 ResourceOwner 的结构与协议。每种资源真正的释放逻辑由各自的 `ResourceOwnerDesc` 回调实现；内存由内存上下文管理；锁管理器的内部实现另有其页。
- **误解：`ResourceOwnerEnlarge` 只是性能优化。** 它是正确性要求：扩容会分配内存、可能抛错，若放在取得资源之后，就会在「资源已拿到、记录失败」的瞬间造成泄漏。

### 资源所有者「覆盖不到」的东西

ResourceOwner 管的是那些在获取时就显式 Remember 的资源。如果一个资源从始至终都没被 Remember（比如某些临时 palloc 出来的结构、或某些没有登记的资源），它就不在 Release 的视野里 —— 那类东西的清理责任要么归内存上下文，要么归别的机制。这也提示了一个实现纪律：新增一种需要兜底的非内存资源时，必须定义好它的 `ResourceOwnerDesc`，并确保获取后立即 Remember、释放后立即 Forget；漏掉 Remember，资源所有者就保护不到它。

## 关键取舍


- **源码事实：**近期资源先存固定数组，满后进入 hash；释放前将资源按 phase/priority 排序，子 owner 先于父 owner 递归处理。**架构推论：**以释放时排序开销换取常见 remember/forget 的低成本与一致释放顺序；若每次操作都维护全局有序结构，快路径需要更多搬移/平衡开销。
- **源码事实：**调用者必须先 `ResourceOwnerEnlarge` 再取资源，再 `ResourceOwnerRemember`，错误时可释放已登记资源。**架构推论：**把可能失败的空间预留放在获得外部资源之前，降低错误处理时“资源已到手、登记失败”的泄漏窗口；若先获取后扩容，需要额外逐调用点回滚逻辑。
- **源码事实：**release phase 分为锁前、锁、锁后三段，锁前阶段释放对其他 backend 可见的 pins 等资源。**架构推论：**避免另一 backend 在锁被释放后观察到旧事务仍持有 buffer pin 等状态；若不分阶段而随意释放，可能暴露短暂不一致的并发状态。

- **源码事实：**近期资源先存固定数组，满后进入哈希；释放前将资源按 phase/priority 排序，子 owner 先于父 owner 递归处理。**架构推论：**以释放时的排序开销换取常见 remember/forget 的低成本与一致释放顺序；若每次操作都维护全局有序结构，快路径需要更多搬移开销。
- **源码事实：**调用者必须先 `ResourceOwnerEnlarge` 再取资源，再 `ResourceOwnerRemember`，错误时可释放已登记资源。**架构推论：**把可能失败的空间预留放在获得外部资源之前，降低错误处理时「资源已到手、登记失败」的泄漏窗口。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/utils/resowner/resowner.c` | `ResourceOwnerCreate` | 在顶层内存上下文创建 owner 并接入父子树。 |
| `src/backend/utils/resowner/resowner.c` | `ResourceOwnerRemember` | 将资源标识及资源类型描述登记到 owner。 |
| `src/backend/utils/resowner/resowner.c` | `ResourceOwnerRelease` | 按 release phase 递归释放 owner 与后代资源。 |
| `src/backend/utils/resowner/resowner.c` | `ResourceOwnerDelete` | 确认资源清空后删除 owner 节点及其子节点。 |

- `src/backend/utils/resowner/resowner.c`：`ResourceOwnerCreate`、`ResourceOwnerEnlarge`、`ResourceOwnerRemember`、`ResourceOwnerForget`、`ResourceOwnerRelease`、`ResourceOwnerDelete`、`ResourceOwnerReleaseAll` 等。
- `src/backend/utils/resowner/resowner.c` 中各类 `ResourceOwnerRememberBuffer`/`ResourceOwnerRememberRelationRef`/`ResourceOwnerRememberSnapshot` 等类型化包装。
- `src/include/utils/resowner.h`：`ResourceOwner`、`ResourceOwnerDesc`、`ResourceReleasePhase` 的定义。
- `src/backend/utils/resowner/resowner.c` 里的锁释放部分与 `src/backend/storage/lmgr/lock.c` 的本地锁表。

- `src/backend/utils/resowner/resowner.c`：`ResourceOwnerCreate`、`ResourceOwnerEnlarge`、`ResourceOwnerRemember`、`ResourceOwnerForget`、`ResourceOwnerRelease`、`ResourceOwnerDelete`、`ResourceOwnerReleaseAll` 等。
- `src/backend/utils/resowner/resowner.c` 中各类 `ResourceOwnerRememberBuffer`/`ResourceOwnerRememberRelationRef`/`ResourceOwnerRememberSnapshot` 等类型化包装。
- `src/include/utils/resowner.h`：`ResourceOwner`、`ResourceOwnerDesc`、`ResourceReleasePhase` 的定义。
- `src/backend/utils/resowner/resowner.c` 里的锁释放部分与 `src/backend/storage/lmgr/lock.c` 的本地锁表。

- `src/backend/utils/resowner/resowner.c`：`ResourceOwnerReleaseAll` 等辅助入口。

## 参考


- [PostgreSQL 源码文档：资源所有者说明](https://github.com/postgres/postgres/blob/master/src/backend/utils/resowner/README) —— 介绍 ResourceOwner 的使用约定。
- [PostgreSQL 官方源码：ResourceOwner 实现](https://github.com/postgres/postgres/blob/master/src/backend/utils/resowner/resowner.c) —— 对照登记结构、释放顺序与异常回收路径。

- [PostgreSQL 源码：resowner.c](https://github.com/postgres/postgres/blob/master/src/backend/utils/resowner/resowner.c)
- [PostgreSQL 源码：resowner.h](https://github.com/postgres/postgres/blob/master/src/include/utils/resowner.h)

## 与主核 / AI 的关系


暂无直接对应。主核可借鉴“资源类别声明释放阶段/优先级、事务错误路径统一兜底”的设计；不能以 ResourceOwner 代替内存上下文或资源自身的正常关闭协议。

在 C 语言里没有 RAII，错误路径的资源释放一直是难题：要么在每个可能出错的地方写清理代码（重复且易漏），要么依赖 `setjmp`/`longjmp` 的全局错误处理。PostgreSQL 的 ResourceOwner 是后者的配套：错误处理负责跳到安全点，ResourceOwner 负责在安全点把已登记的资源收回来。对自研内核的启发是：把「内存」与「非内存资源」分开管理，前者用上下文/arena，后者用一个可嵌套的登记表加分阶段释放；并记住登记前要先预留空间，否则「资源已拿到、记录失败」就是泄漏。

