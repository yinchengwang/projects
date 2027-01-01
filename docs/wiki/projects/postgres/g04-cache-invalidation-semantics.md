---
project: postgres
feature: cache-invalidation-semantics
page_type: feature
schema_version: 2
refs:
  - path: src/backend/utils/cache/inval.c
    symbols: [LocalExecuteInvalidationMessage, InvalidateSystemCaches, CacheInvalidateHeapTuple]
---

# 缓存失效语义

<figure class="wiki-viz" data-viz="postgres-g04-cache-invalidation-semantics" data-kind="flow-chart" data-title="缓存失效语义"></figure>

## 一句话职责


缓存失效语义决定“哪一次目录元组改动在什么时刻、以什么粒度让本进程与其它后端丢弃或重建哪些缓存条目”，覆盖消息登记、命令边界本地执行、提交时广播与缓冲区溢出后的整体重置。

把系统目录的改动翻译成失效消息，按命令/事务两级排队：命令末本地执行，提交时广播共享队列，接收方惰性执行；溢出则本地全量失效。

## 先讲个场景



设想两个会话：会话 A 执行 `ALTER TABLE t ADD COLUMN c int`，会话 B 之前在内存里缓存了表 `t` 的元数据（列定义）和 `pg_class`、`pg_attribute` 中相关的行。A 修改了系统目录之后，B 的缓存就是过期的了 —— 如果 B 继续用旧缓存，就会看不见新列。PostgreSQL 怎样让 B 知道？

答案是**缓存失效消息**（cache invalidation messages，简称 inval，源码在 `utils/cache/inval.c`）。A 在修改目录元组时不会直接去改 B 的内存，而是产生一条「失效声明」：例如「`pg_attribute` 的某个键哈希失效了」「关系 OID 为 X 的 relcache 条目失效了」。这些声明先在 A 自己进程里排队，命令结束时马上在本地执行一遍（保证 A 的同事务后续命令能看到自己的改动），到事务提交时再写入**共享失效队列**，供其他后端接收。别的后端并不是被“推送”通知，而是自己在合适的时机（`AcceptInvalidationMessages`）去读这个队列，把对应的条目作废，下次访问时重新读目录。

本页就讲这条「产生 → 排队 → 提交时广播 → 惰性接收 → 本地执行」的完整链路，以及队列溢出时的兜底策略（全量失效）。至于 syscache/relcache 具体怎么装载、作废后怎样重建，是邻页的事。

### 为什么「失效」不是简单地通知一下

很多人第一次听说缓存失效，会以为它只是一个「有变更就发消息」的简单广播。真正读源码会发现它解决的是三个相互牵扯的问题：**时序**（未提交的改动不能让别的会话看到，同事务的后续命令却必须立刻看到自己的改动）、**代价**（每改一行目录就精准地算出受影响的缓存键，消息不带数据）和**丢失**（共享内存里的队列有容量，满了以后无法知道丢了什么，只能让接收端整体重建）。把这三个问题分开看，就能理解为什么会有命令级与事务级两级队列、为什么消息只携带标识、以及为什么溢出时的处理是「本地全量失效」而不是发一条全局重置消息。

## 数据结构长什么样


### 共享失效消息里有什么

一条失效消息（`SharedInvalCatcacheMsg`、`SharedInvalRelcacheMsg` 等）只带**标识信息**，不带任何元数据内容。按类型不同它包含：数据库 OID（`dbId`，区分共享对象与某库对象）、目录 OID（`catId`）、catcache 的 ID 与键哈希值（`hashValue`）；或者 relcache 的关系 OID（`relId`）；或者 smgr 的 `RelFileLocator`；还有用于整体作废的「目录级」「快照」等专门 ID。共享内存里有一条环形队列并由 LWLocks 保护；写入端把消息追加进去，读取端按自己的读取位置顺序取出，满了或覆盖时给出溢出的信号。

### 进程内的两级消息队列

每个进程在自己的内存里维护两组失效消息：`CurrentCmdInvalidMsgs`（当前命令产生的）与 `PriorCmdInvalidMsgs`（本事务中更早命令产生的）。每组里又按类型分成几个子组：catcache 消息、relcache 消息、smgr 消息、relmap 消息等（由 `InvalidationList` 表示）。登记函数（`RegisterCatcacheInvalidation`、`RegisterRelcacheInvalidation` 等）把新消息追加到对应的子组里并做去重 —— 同一命令里对同一个哈希登记多次，只保留一条。事务提交时 `AtEOXact_Inval` 把 prior 组送给共享队列；命令结束时 `CommandEndInvalidationMessages` 先本地执行当前命令组再把它们并入 prior 组。

### 标志与回调

登记 relcache 失效时可能设置一个标志 `RelcacheInitFileInval`：它表示这次失效影响到了 relcache init 文件（启动加速用的预建缓存文件），提交时必须先把那个文件删掉。另外系统提供了一组「回调」（`CacheRegisterRelcacheCallback`、`CacheRegisterSyscacheCallback` 等），让其他子系统能在某类缓存失效时顺便做自己的清理：收到消息执行本地失效后，会按类别调用这些回调。

### 失效消息的「标识」具体长什么样

共享内存里的消息结构 `SharedInvalidationMessage` 是一个带类型标签的联合体（union）：`id` 字段是类型代码（`SHAREDINVALCATALOG_ID`、`SHAREDINVALRELCACHE_ID`、`SHAREDINVALSMGR_ID`、`SHAREDINVALRELMAP_ID`、`SHAREDINVALSNAPSHOT_ID` 等），后面是按类型解释的字段。catcache 类型的消息有 `catId`（目录 OID）、`dbId`（数据库 OID）、`hashValue`（键哈希）；有的版本还带 cacheId，以便直接定位到具体缓存。relcache 类型的消息就是 `dbId` 与 `relId`。SMGR（存储管理器）消息带 `RelFileLocator`（表空间、库、关系文件号）。消息只写到共享队列里，接收方读出来后按 `id` 分派 —— 这就是 `LocalExecuteInvalidationMessage` 里那一串 `switch`。

### 进程内的组与阶段

`inval.c` 里维护了一个全局结构 `TransInvalidationInfo`（每个事务一个、子事务可嵌套），它里面有几组 `InvalidationList`：`CurrentCmdInvalidMsgs`（当前命令）、`PriorCmdInvalidMsgs`（先前命令）以及 `CurrentCmdRelcacheInitFileInval` 之类的标志。每个 `InvalidationList` 按消息类别分几个子链表（catcache、relcache、smgr、relmap…）。登记时就往当前命令对应的子链表追加；命令结束时当前命令组被「本地执行」后并入 prior 组；事务提交时 prior 组被发送到共享队列。子事务有自己的一层，提交时并入父事务的组，中止时只做本地执行然后丢弃。

## 机制是什么



共享失效消息是对失效对象/范围的声明，不携带新元数据内容：结构按类型仅包含数据库/目录/关系标识、catcache ID 与哈希值、smgr locator 等字段。`CacheInvalidateHeapTuple` 把被改动或已过时的目录元组翻译成失效事件：先按该目录的 catcache 键列登记哈希级失效，再根据目录种类判断这次改动是否牵连某个 relcache 条目（`pg_class` 行改的是它自己的 relid；`pg_attribute`、`pg_index` 用其引用列；`pg_constraint` 仅外键约束参与）。只对系统目录登记：用户表元组既不在 catcache，也不影响 relcache。

登记事件按**命令粒度**与**事务粒度**两级排队：命令结束时在本进程执行（同事务后续命令必须看到自己的改动），事务提交时才将排队消息写入共享失效队列供其它后端接收；事务中止时只本地执行此前命令的事件，不广播（其它后端本来也没看见这些改动）。整体队列溢出重置也只在接收后端本地清理缓存。

那「哪些改动会产生消息」？源把目录元组当作线索来翻译。对 catcache：按被改目录的索引键列算出受影响缓存条目的哈希值，登记「该缓存该哈希失效」。对 relcache：按目录的种类决定「被定义的关系」OID —— `pg_class` 用自己的 oid、`pg_attribute` 用 `attrelid`、`pg_index` 用 `indexrelid`、`pg_constraint` 只在它是外键约束时用 `conrelid`。还有一个特别事件 `SHAREDINVALSNAPSHOT_ID`：对「只使目录快照失效」的目录（`RelationInvalidatesSnapshotsOnly`），登记的是快照失效而不是哈希级事件。而「登记后何时执行」由两级队列决定：同事务后续命令必须看到自己的改动，所以命令结束时本地执行；其他会话不应看到未提交改动，所以提交时才广播。

那「哪些改动会产生消息」？源把目录元组当作线索来翻译。对 catcache：按被改目录的索引键列算出受影响缓存条目的哈希值，登记「该缓存该哈希失效」。对 relcache：按目录的种类决定「被定义的关系」OID —— `pg_class` 用自己的 oid、`pg_attribute` 用 `attrelid`、`pg_index` 用 `indexrelid`、`pg_constraint` 只在它是外键约束时用 `conrelid`。还有一个特别事件 `SHAREDINVALSNAPSHOT_ID`：对「只使目录快照失效」的目录（`RelationInvalidatesSnapshotsOnly`），登记的是快照失效而不是哈希级事件。而「登记后何时执行」由两级队列决定：同事务后续命令必须看到自己的改动，所以命令结束时本地执行；其他会话不应看到未提交改动，所以提交时才广播。

上述规则也解释了「如何保证不会读到未提交的元数据」：提交之前，A 的失效消息只存在于 A 自己的进程，B 的缓存保持不变；A 提交后消息才进入共享队列，B 在下一次 `AcceptInvalidationMessages` 时作废相应缓存并重读目录——而此时目录的改动已经提交、对快照可见。发生子事务中止时，A 把自己 prior 组本地执行一遍、丢弃当前组，其它后端从始至终没看到这次改动，也就无须通知。

## 怎么实现的



1. `CacheInvalidateHeapTuple` 进入 `CacheInvalidateHeapTupleCommon`：bootstrap 模式直接返回（此时没有别的后端依赖该机制）；非系统目录返回；系统目录的 TOAST 表也返回（它们不携带被缓存的目录元组）。
2. 然后分两路。catcache 路：若该目录被标记为“只使目录快照失效”（`RelationInvalidatesSnapshotsOnly`），登记 `SHAREDINVALSNAPSHOT_ID` 事件而不是哈希级事件；否则 `PrepareToInvalidateCacheTuple` 按该目录索引的键列算出每个受影响 cache 的哈希，逐个 `RegisterCatcacheInvalidation`。
3. relcache 路：按目录种类取“被定义的关系”OID——`pg_class` 用行内 oid 且按 `relisshared` 决定 databaseId，`pg_attribute` 用 `attrelid`，`pg_index` 用 `indexrelid`，`pg_constraint` 仅当 `contype == CONSTRAINT_FOREIGN` 且有 `conrelid`；其它目录直接返回。得到 OID 就 `RegisterRelcacheInvalidation`。源码注释明确：这里忽略 `newtuple`，因为假定一次 UPDATE 不会把某元组从“属于某个 relcache 条目”搬到另一个。
4. 登记函数把消息追加到 `CurrentCmdInvalidMsgs` 的 catcache/relcache 子组，并去重。`RegisterRelcacheInvalidation` 还额外 `GetCurrentCommandId(true)` 以保证下一个 `CommandCounterIncrement` 会触发命令末尾处理，并在 relId 为 InvalidOid 或该关系在 relcache init 文件里时把 `RelcacheInitFileInval` 置位，用在提交时先摘 init 文件再广播。
5. 命令边界：`CommandEndInvalidationMessages` 对 `CurrentCmdInvalidMsgs` 调 `LocalExecuteInvalidationMessage`（先 catcache 子组再 relcache 子组），若启用逻辑解码信息还调用 `LogLogicalInvalidations`，最后把本命令消息并入 `PriorCmdInvalidMsgs` 供事务结束时广播。
6. `LocalExecuteInvalidationMessage` 按消息 ID 分派：catcache 消息检查 `dbId` 是否为本库或共享，先 `InvalidateCatalogSnapshot` 再 `SysCacheInvalidate(id, hashValue)` 并回调 syscache 回调；目录级事件走 `CatalogCacheFlushCatalog`；relcache 事件在 relId 有效时 `RelationCacheInvalidateEntry`，否则整体 `RelationCacheInvalidate`，随后触发 relcache 回调；另有 smgr、relmap、snapshot、relsync 分支。它**只影响本进程**，不向其它后端发送。
7. 提交：`AtEOXact_Inval(true)` 把当前命令消息并入 prior 组，经 `SendSharedInvalidMessages` 写入共享失效队列（若需作废 init 文件则写入前后各做一次 `RelationCacheInitFilePre/PostInvalidate`）；接收者之后各自在本地执行消息。中止：`AtEOXact_Inval(false)` 只对 `PriorCmdInvalidMsgs` 本地执行，丢弃 `CurrentCmdInvalidMsgs` 并不广播。子事务提交把两组挂到父级，子事务中止只本地执行 prior 组后弹栈。
8. 溢出与兜底：`AcceptInvalidationMessages` 调 `ReceiveSharedInvalidMessages(LocalExecuteInvalidationMessage, InvalidateSystemCaches)`；当接收端发现共享队列溢出、无法知道具体丢了哪些消息时，仅在该接收进程调用 `InvalidateSystemCaches`。它执行 `InvalidateCatalogSnapshot`、`ResetCatalogCachesExt(false)`、`RelationCacheInvalidate(false)`（注释说明连带 smgr 与 relmap），再通知 syscache/relcache/relsync 回调，作全量失效，而不是广播一条“全局 reset”消息。

实现里有几处值得留意的细节。**去重**：登记消息时如果同一命令里已有相同的条目，就跳过，不追加重复消息。**命令边界与主动推进**：`RegisterRelcacheInvalidation` 调 `GetCurrentCommandId(true)` 让下一个命令计数器自增时必定触发命令末尾的处理，避免消息一直挂在当前命令组里。**只关心旧元组**：`CacheInvalidateHeapTuple` 取 `tuple` 而不看 `newtuple` 来判断它属于哪个关系，源码注释说这是基于「一次 UPDATE 不会把元组从属于某个 relcache 条目搬到另一个」的假设。**relcache init 文件的作废**：只有 relId 为无效（整体作废）或该关系在 init 文件里时，才设 `RelcacheInitFileInval`，且这一步必须在提交时（而非命令结束时）做，因为文件是给启动用的加速数据。

实现里有几处值得留意的细节。**去重**：登记消息时如果同一命令里已有相同的条目，就跳过，不追加重复消息。**命令边界与主动推进**：`RegisterRelcacheInvalidation` 调 `GetCurrentCommandId(true)` 让下一个命令计数器自增时必定触发命令末尾的处理，避免消息一直挂在当前命令组里。**只关心旧元组**：`CacheInvalidateHeapTuple` 取 `tuple` 而不看 `newtuple` 来判断它属于哪个关系，源码注释说这是基于「一次 UPDATE 不会把元组从属于某个 relcache 条目搬到另一个」的假设。**relcache init 文件的作废**：只有 relId 为无效（整体作废）或该关系在 init 文件里时，才设 `RelcacheInitFileInval`，且这一步必须在提交时（而非命令结束时）做，因为文件是给启动用的加速数据。

实现上还要注意「全量失效」的粒度：`InvalidateSystemCaches` 调用的 `RelationCacheInvalidate(false)` 会重建所有 non-nailed 的 relcache 条目，而 `ResetCatalogCachesExt(false)` 清空所有 catcache；这与单条消息触发的局部作废形成对比。源码注释也说明，共享队列溢出时接收端只能知道「有消息丢了」，无法知道具体丢了什么，所以除了全量失效别无选择。好在这种情况不常见；正常情况下消息是「点对点」精确到哈希值或关系 OID 的。

## 一次操作里数据怎么变


看一次 `UPDATE` 改到 `pg_attribute` 一行的过程。

会话 A 执行这条语句时，修改 `pg_attribute` 的目录写入函数（`CatalogTupleUpdate`）在把新元组写进堆的同时调用 `CacheInvalidateHeapTuple`，传入 `pg_attribute` 的关系、旧元组与新元组。该函数先排除不相关的（非系统目录、bootstrap 等），然后分两路登记：catcache 路根据 `pg_attribute` 的目录索引键列（如 `(attrelid, attname)`）算出各个受影响 catcache 的键哈希，登记「这些哈希失效」；relcache 路看 `pg_attribute` 是「属性」目录，用行里的 `attrelid` 得到被定义的关系 OID，登记「这个关系的 relcache 条目失效」。

这些登记只是把消息追加到本进程的 `CurrentCmdInvalidMsgs` 里，并没有立刻发给别人。语句结束时（命令边界）调用 `CommandEndInvalidationMessages`：它把刚才登记的消息逐条交给 `LocalExecuteInvalidationMessage`，在这里 A 自己的 syscache 条目（`pg_attribute` 的相应键）与该关系的 relcache 条目被作废；然后这批消息被并入 `PriorCmdInvalidMsgs`。若 A 的同一事务还有后续语句，此时重读 `pg_attribute` 就会读到新行、重建正确的缓存 —— 这是“命令末本地执行”的意义。

当 A 的整个事务提交时，`AtEOXact_Inval(true)` 把 `PriorCmdInvalidMsgs` 里积累的所有消息通过 `SendSharedInvalidMessages` 写入共享失效队列。如果过程中设置了 `RelcacheInitFileInval`，提交前后还会分别调用 `RelationCacheInitFilePreInvalidate`/`PostInvalidate`，把 relcache init 文件删掉，让新启动或重建的后端不会读到旧内容。会话 B 在下一次需要元数据的时刻调用 `AcceptInvalidationMessages`，从共享队列里读到这些消息；它逐条走 `LocalExecuteInvalidationMessage`：catcache 的哈希消息让它把 `pg_attribute` 的对应条目作废，relcache 的关系消息让它走 `RelationCacheInvalidateEntry` 把那个关系的缓存重建或标无效。之后 B 的下一次查询就会看到新列。

还可以换个角度，看**接收方** B 的一步。B 在某个时刻（比如准备扫描 `pg_class` 前，或等待锁之前）调用 `AcceptInvalidationMessages`。它先看共享队列里有没有新消息（读取位置与写入位置比较），有就逐条读出来交给 `LocalExecuteInvalidationMessage`：这条是 catcache 的哈希消息时，它调用 `SysCacheInvalidate(catId, hashValue)`，把 B 自己缓存里哈希相符的条目作废（标记 dead 或摘除）；这条是 relcache 的关系消息时，调用 `RelationCacheInvalidateEntry(relId)`，把 B 的 relcache 条目重建或标无效。处理完后，B 的下一次查询读取的将是更新后的元数据。如果队列溢出，`ReceiveSharedInvalidMessages` 会回调 `InvalidateSystemCaches`，B 把全部 syscache 与 relcache 都作废并从目录重建。

## 边界与常见误解


- **误解：失效消息会携带新的元数据。** 不会。消息只是一个「声明」：哪个缓存、哪个键或哪个关系失效了。新内容由接收方下次访问时重新从系统目录读取。
- **误解：改了目录会立刻通知所有其他会话。** 不是。消息在命令结束时只在本地执行，事务提交时才写入共享队列；其他会话则在下次调用 `AcceptInvalidationMessages` 时才惰性地收到并处理。
- **误解：缓存失效就是「让整个缓存清空」。** 正常情况下是按哈希值、按关系 OID 的细粒度作废；只有队列溢出这种不知道丢了什么的情况下才做全量失效（`InvalidateSystemCaches`）。
- **误解：溢出时发送一条「全局重置」消息给大家。** 不是。源码的做法是接收端发现溢出后，只在自己进程里做全量失效；每个进程各自清理自己的缓存。
- **边界**：本页只讲消息的产生、排队、广播、接收与本地执行。syscache/relcache 条目如何装载、如何原地重建、消息如何按 cacheId 映射到具体条目（`SysCacheInvalidate` 等）是邻页的内容；逻辑解码与复制相关的失效消息也不在此展开。

## 关键取舍

- 源码事实：事件按命令与事务两级分别执行：命令末本地执行，提交才广播，中止只本地执行不广播。架构推论：同事务后续命令必须立即看到自己的元数据改动，而其它后端不应看到未提交改动；若命令末就广播，并发后端会按未提交状态重建缓存并读到不该看到的结果；若提交才首次本地执行，同事务内后续语句会用到过期缓存。
- 源码事实：`RegisterRelcacheInvalidation` 用 `GetCurrentCommandId(true)` 主动推进“命令需要处理”的标志，并只对“关系在 init 文件里或整体作废”设置 `RelcacheInitFileInval`。架构推论：relcache init 文件是提交时才能安全摘除的加速结构，把它只绑定到真正相关的失效事件；若每次任何失效都摘，提交路径会频繁做文件删除而失去该优化意义。
- 源码事实：`CacheInvalidateHeapTuple` 只取 `tuple` 不取 `newtuple` 来判断 relcache 关联，源码注释说明这是基于“UPDATE 不会换归属”假设。架构推论：该假设让每条事件只需一次判断、省去对两版本的比较；若某类目录将来允许改 `conrelid`/`attrelid`，就必须补处理，否则旧关系的缓存会漏失效。
- 源码事实：接收端一旦发现消息丢失就调 `InvalidateSystemCaches` 整体作废，而不是尝试补齐。架构推论：细粒度补发需要可回放的完整历史，与固定容量环冲突；整体重置把正确性责任从“追平消息”降为“全量重建”，代价是一次昂贵的冷启动式重载。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/utils/cache/inval.c` | `CacheInvalidateHeapTuple` | 把一次目录元组变更（含 update 的旧版本）翻译成 catcache 哈希事件与可能的一条 relcache 事件。 |
| `src/backend/utils/cache/inval.c` | `LocalExecuteInvalidationMessage` | 单条消息在**本进程**内的对象级分派：目录快照、syscache、目录整体、relcache、smgr、relmap、snapshot、relsync。 |
| `src/backend/utils/cache/inval.c` | `InvalidateSystemCaches` | 接收端队列溢出时本地全量失效：目录快照、catcache、relcache（包含 smgr/relmap）及注册回调；不广播 reset 消息。 |
| `src/backend/utils/cache/inval.c` | `AtEOXact_Inval` | 命令/事务消息在提交广播或中止本地执行的边界处理。 |
| `src/backend/utils/cache/inval.c` | `SendSharedInvalidMessages` | 将提交事务的失效消息写入共享失效队列，供各接收后端分别处理。 |

- `src/backend/utils/cache/inval.c`：`CacheInvalidateHeapTuple`、`CacheInvalidateHeapTupleCommon`、`PrepareToInvalidateCacheTuple`、`RegisterCatcacheInvalidation`、`RegisterRelcacheInvalidation`、`CommandEndInvalidationMessages`、`LocalExecuteInvalidationMessage`、`AtEOXact_Inval`、`AcceptInvalidationMessages`、`InvalidateSystemCaches`。
- `src/backend/storage/ipc/sinval.c`：`SendSharedInvalidMessages`、`ReceiveSharedInvalidMessages`。
- `src/backend/storage/ipc/sinvaladt.c`：共享失效队列（SI 消息段）的实现。
- `src/include/storage/sinval.h`：`SharedInvalidationMessage` 的结构与消息类型。

## 与主核 / AI 的关系


主核的缓存失效不采用“目录元组 → 哈希事件 → 命令/事务两级执行”的语义模型。可借鉴的是把“谁在什么时刻看到失效”显式分成命令边界与事务边界；不要把这页讲成共享环传输，也不要把“消息已登记”说成“所有后端缓存已失效”。

这是 PostgreSQL 多进程架构下「缓存一致性」的关键机制：每个后端有私有的 syscache/relcache，却要共同反映同一份系统目录。它用「声明式失效消息 + 提交时广播 + 惰性接收 + 溢出全量兜底」的方案，避免了共享缓存所需的全局锁与复杂同步，代价是缓存可能短暂过期、且必须有一套正确的失效语义。对任何带元数据缓存的自研内核，这套机制都是值得对照的设计：什么时候失效、通知谁、丢失了怎么办。

## 参考


- [PostgreSQL 文档：系统目录](https://www.postgresql.org/docs/current/catalogs.html) —— 说明被缓存与失效的系统目录表。
- [PostgreSQL 文档：开发者选项](https://www.postgresql.org/docs/current/runtime-config-developer.html) —— 说明强制丢弃缓存的调试选项，用于验证失效路径。
- [PostgreSQL 官方源码：缓存失效实现](https://github.com/postgres/postgres/blob/master/src/backend/utils/cache/inval.c) —— 支撑消息登记、命令边界本地执行与整体重置。

- [PostgreSQL 源码：inval.c](https://github.com/postgres/postgres/blob/master/src/backend/utils/cache/inval.c)
- [PostgreSQL 源码：sinval.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/ipc/sinval.c)
- [PostgreSQL 源码：sinval.h](https://github.com/postgres/postgres/blob/master/src/include/storage/sinval.h)

