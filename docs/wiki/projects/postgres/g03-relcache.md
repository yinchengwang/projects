---
project: postgres
feature: relcache
page_type: feature
schema_version: 2
refs:
  - path: src/backend/utils/cache/relcache.c
    symbols: [RelationBuildDesc, RelationIdGetRelation, RelationClearRelation]
---

# 关系缓存生命周期

<figure class="wiki-viz" data-viz="postgres-g03-relcache" data-kind="flow-chart" data-title="关系缓存 relcache"></figure>

## 一句话职责


relcache 为每个后端保存关系描述符（`Relation`），从系统目录把 `pg_class`、`pg_attribute`、`pg_index`、重写规则、约束等元数据组装成可直接使用的结构，并按引用计数决定何时原地重建或整体销毁。

进程内缓存关系的完整元数据（RelationData）：装载、引用计数、失效后的原地重建或销毁。

## 先讲个场景



一条查询在开始时要把涉及的关系都「打开」：规划器要读表的列类型、统计信息，执行器要扫描表、访问索引。每次真正去读 `pg_class`、`pg_attribute`、`pg_index` 这些系统目录是昂贵的，而且一条查询里同一个关系会被反复引用。PostgreSQL 为此准备了 relcache（relation cache）：它把**一个关系的全部元数据**读进来缓存在进程内存里，之后「打开这个关系」就只是在本进程的哈希表里找到它、把引用计数加一。

relcache 里的一个条目不是简单地复制 `pg_class` 的一行。它是一个「关系的完整档案」：除了 `pg_class` 的行（`rd_rel`）与列描述（`rd_att`），还包括这个关系是索引时的索引访问信息、是表时的表访问方法、它的规则、触发器、行级安全策略、分区键与分区描述、锁的标签、物理文件定位等等。有了这份档案，执行器、规划器、各种子系统都能直接读它，而不用每次去查目录。

这一页的重点是这份档案**怎么被装载、引用计数怎样管它、收到失效通知后怎样重建或销毁**。最后一个话题尤其重要：很多代码手里拿着的是 `Relation` 的裸指针，所以当元数据变了，relcache 不能简单地把它删掉重新分配 —— 被引用的条目只能**原地换内容**。这一约束贯穿了整个 relcache 的设计。至于「哪种目录变化产生什么失效消息、消息怎样分派」，属于缓存失效语义那一页，这里不重复。

## 数据结构长什么样



### `RelationData` 里几个与生命周期有关的标记

与「何时能删、何时要留」直接相关的是几个子事务 ID 字段。`rd_createSubid` 记录这个关系是在哪个子事务里被创建的（非零表示本事务内新建）；`rd_newRelfilelocatorSubid` 记录 relfilenumber 是本事务里刚换过的（如 TRUNCATE）；`rd_firstRelfilelocatorSubid` 记录该关系首次分配的 relfilenumber 所属子事务；`rd_droppedSubid` 记录它是在哪个子事务里被删除的。这些标记让失效处理能够区分「一个全新、尚未提交的关系」「一个正在被删除的关系」「一个普通旧关系」—— 对前两者，即使收到失效通知也不能把条目直接丢掉，否则回滚时会丢状态。`rd_isnailed` 表示这是一个 pinned（系统）关系，`rd_refcnt` 是引用计数，`rd_isvalid` 表示条目内容是否最新。

### 延迟装载的元数据

`rd_att`（`TupleDesc`）在 `RelationBuildDesc` 里由 `RelationBuildTupleDesc` 从 `pg_attribute` 读出来并构建；它包含每列的属性（名字、类型、长度、对齐、默认值表达式等），是规划器/执行器最常用的信息。与此相对，一些不常用的结构是**按需**装载的：外键（`rd_fkeylist`）通过 `RelationGetFKeyList` 延迟读取，TOAST 的 chunk 类型与值（`rd_toastoid`）在需要时决定，分区键与分区描述（`rd_partkey`/`rd_partdesc`）在首次用到时才读取，`rd_partcheck` 也类似。这些字段在未装载时置为 `NIL`/`NULL` 或带「未初始化」的标记，由 `RelationGetPartitionKey` 一类的访问函数负责在需要时装入。

### 索引与表的分支

`RelationBuildDesc` 在读完 `pg_class` 行后按 `relkind` 分流。如果这是一个索引，它调 `RelationInitIndexAccessInfo` 读 `pg_index`，填 `rd_index`、`rd_indclass`、`rd_opfamily`、`rd_opcintype`、`rd_support` 与 `rd_indexcxt`（这些子结构的分配上下文），便于后续的连接类/操作符类查找；如果是一个表（或物化视图、分区表），它调 `RelationInitTableAccessMethod`，按 `relam` 取出对应的 `TableAmRoutine` 填进 `rd_tableam`。普通表用堆 AM，其他 AM（如列存/自定义）由插件注册。

### 哈希表与「nailed」的系统关系

relcache 的索引是 `RelationIdCache`：一个以 Oid 为键的哈希表，存放 `RelationData` 指针（`hash_create` 建，初值约一千个条目、允许增长），所以按 OID 找关系通常是一次哈希。系统启动时会预先把一批核心系统目录（`pg_class`、`pg_attribute`、`pg_proc` 以及它们的索引等）建入 relcache 并标记为 `rd_isnailed`：它们在整个 backend 生命周期被钉住，不参与摘除，失效时只重建。为什么要钉住？因为几乎任何一次读目录、建条目都要先用这些目录；如果它们能被摘掉，下一次构建又会需要它们，形成递归。钉住它们让最基础的查找永远命中。

### `TableAmRoutine` 与表的访问方法

表的访问方法由一个函数表 `TableAmRoutine` 描述（`rd_tableam` 指向它）。它包含 `slot_callbacks`（给出该 AM 的槽位类型）、`scan_begin`/`scan_getnextslot`/`scan_end`（扫描）、`tuple_insert`/`tuple_update`/`tuple_delete`（写入）、`tuple_lock`、`index_fetch_tuple` 等接口。`RelationInitTableAccessMethod` 按 `pg_class.relam` 找到对应的访问方法 OID，再从注册表取出 `TableAmRoutine` 填进 `rd_tableam`。索引关系则用 `IndexAmRoutine`。执行器里 `table_tuple_insert`、`index_getnext` 这类调用最终都经由这些函数指针到达具体 AM。relcache 缓存它们，使热路径上访问表/索引不必再查系统表。

## 机制是什么



一个 relcache 条目不只是 `pg_class` 行：`RelationBuildDesc` 先按 relid 扫到 `pg_class` 行，复制成 `rd_rel`，再据 relkind 走不同分支填充 `rd_att`（TupleDesc）、索引访问信息、reloptions、规则与触发器、行级安全、分区键、锁信息与物理定位（`rd_locator`），并初始化物理文件句柄为空。因此它是“关系的一次完整元数据快照”，热路径上打开关系只需查哈希表并加引用计数。

条目生命周期由 `rd_refcnt` 与有效性位 `rd_isvalid` 共同表达：引用计数为零且已失效的条目可以整体摘除；被引用中的条目在收到变更通知时必须重建，并且必须原地换内容而不是换地址，因为持有者手里是裸指针。`RelationClearRelation` 只在 refcnt 为零、且该关系不是本事务内新建、且未标记 dropped 时才被允许执行。本页讲条目的内容与装载、引用计数、以及收到 flush 后如何重建/销毁；“哪些目录元组的变化会产生什么失效消息、消息如何在本进程分派执行”属于缓存失效语义页，本页不重复定义消息语义与传输。

理解 relcache 的关键是把它和 syscache 区分开。syscache 缓存的是「**某一张目录的某一行**，按索引键查」，键是（目录、索引、键值）；relcache 缓存的是「**一个关系的全部元数据**」，按 OID 直接索引，内容是从多张目录表合成的 `RelationData`。前者是通用缓存机制的一个实例，后者有一个专门的构建过程（`RelationBuildDesc`）和一套专门的生命周期管理（引用计数 + 原地重建）。两者都会受缓存失效消息影响，但处理方式不同：syscache 把条目作废，下次查询重新装载；relcache 被引用的条目必须保留地址、就地换内容。

理解 relcache 的关键是把它和 syscache 区分开。syscache 缓存的是「**某一张目录的某一行**，按索引键查」，键是（目录、索引、键值）；relcache 缓存的是「**一个关系的全部元数据**」，按 OID 直接索引，内容是从多张目录表合成的 `RelationData`。前者是通用缓存机制的一个实例，后者有一个专门的构建过程（`RelationBuildDesc`）和一套专门的生命周期管理（引用计数 + 原地重建）。两者都会受缓存失效消息影响，但处理方式不同：syscache 把条目作废，下次查询重新装载；relcache 被引用的条目必须保留地址、就地换内容。

另外，relcache 的「引用计数」与「有效性」是两种正交的状态：一个条目可以既有效又被引用（正常使用中），也可以无效但被引用（刚收到失效，等下次用到时重建），还可以无效且未被引用（下次失效处理时被删除）。代码里很多分支就是在区分这几种情形：`RelationClearRelation` 处理的是「无效且未被引用」的可删除情形；`RelationRebuildRelation` 处理的是「必须立即给被引用条目新内容」的情形。

## 怎么实现的



1. `RelationIdGetRelation` 先查 `RelationIdCache`。命中且 `rd_droppedSubid` 有效则返回 NULL（关系已在本事务内被删除）；否则先 `RelationIncrementReferenceCount` 再按需重建。未命中则调用 `RelationBuildDesc(relid, true)` 建立并插入哈希，成功后再加一次引用。调用方必须持有至少 AccessShareLock，且最终通过 `RelationClose` 递减计数。
2. `RelationBuildDesc` 在 `in_progress_list` 里登记本次构建（`in_progress_offset`），随后 `ScanPgRelation` 找到 `pg_class` 行；`AllocateRelationDesc` 复制 `Form_pg_class` 到 `rd_rel`，设置 `rd_id`、把 `rd_refcnt`、`rd_isnailed`、`rd_createSubid`、`rd_newRelfilelocatorSubid`、`rd_firstRelfilelocatorSubid`、`rd_droppedSubid` 全部置初值，并按 `relpersistence` 决定 `rd_backend`/`rd_islocaltemp`。
3. 接着 `RelationBuildTupleDesc` 填 `rd_att`；外键、TOAST chunk 类型、分区键/分区描述、partcheck 均延迟到需要时才装载（先置 NIL/NULL 与失效标记）。索引类关系走 `RelationInitIndexAccessInfo`（含 `rd_index`、`rd_indclass`、support 函数与 `rd_indexcxt`），表类关系走 `RelationInitTableAccessMethod` 设置 `rd_tableam`。随后解析 reloptions，并按 `relhasrules`/`relhastriggers`/`relrowsecurity` 装载规则、触发器与行安全描述，最后初始化锁 tag 与 `RelFileLocator`。
4. 构建末尾专门检查“构建期间是否收到针对本 relid 的失效”：`in_progress_list[offset].invalidated` 为真就 `RelationDestroyRelation` 后 `goto retry` 重建。该检查之后到函数结束的代码被约定为“不得读系统目录”，这段区间对 `insertIt=false` 必须无失效处理，否则换内容会与重入失效交错。
5. `insertIt` 为真时 `RelationCacheInsert(relation, true)`：允许覆盖已存在的同 OID 条目，因为装载系统目录（如 `pg_class` 自身索引）可能在构建过程中递归创建同一 relcache 条目；覆盖时若旧条目 refcnt 非零会记 WARNING 并泄漏旧条目。最后置 `rd_isvalid = true`。
6. 收到针对某关系的 flush 请求时（`RelationCacheInvalidateEntry`）走 `RelationFlushRelation`：本事务内新建或刚换过 relfilenumber 的关系只能重建不能丢弃（否则会丢掉“新”状态）；其他关系 refcnt 为零就 `RelationClearRelation` 整体摘除，非事务态下无法读目录则只标 invalid，nailed 且 refcnt==1 的条目只标 invalid，其余走 `RelationRebuildRelation`。
7. `RelationRebuildRelation` 为被引用条目构造一个临时新条目（`RelationBuildDesc(relid, false)`），比较 `rd_att`、规则、行安全描述是否等价，再整体 swap 字段，尽力保留 `rd_att`、`rd_rel`、规则、分区键等子结构地址不变；失败路径保留旧条目且仍为 invalid，下次访问重试。`RelationInvalidateRelation` 会先关掉 smgr 句柄并释放 `rd_amcache`。
8. `RelationCacheInvalidate`（SI 队列溢出等场景）分两阶段：第一遍摘除可删条目并就地更新映射关系的 `rd_locator`，第二遍按“先 `pg_class`、再其索引、再其他 nailed 关系、最后其余”的顺序重建，保证用系统目录重建其他关系时目录已是最新。

实现里还有几个值得注意的细节。其一，`RelationBuildDesc` 用 `in_progress_list` 记录「正在构建的关系」：如果构建期间（例如在反 toast 或读目录时）触发了失效处理，它会发现对应的 relid 在构建中，就把标记记在 `invalidated` 上；构建末尾检查这个标记，命中就丢掉本轮成果重新来。其二，构建末尾到函数返回之间约定「不得再读系统目录」，否则可能再次触发重入失效，把正在换入的新内容搞乱。其三，`RelationCacheInsert` 允许覆盖已存在的同 OID 条目 —— 因为装载系统目录本身（比如 `pg_class` 的索引）可能在构建过程中递归地先建出同一关系的条目，后到的覆盖先到的。这些保护措施都是为了让「读目录 → 建条目」这条看起来简单的路径在可重入的环境里保持正确。

实现里还有几个值得注意的细节。其一，`RelationBuildDesc` 用 `in_progress_list` 记录「正在构建的关系」：如果构建期间（例如在反 toast 或读目录时）触发了失效处理，它会发现对应的 relid 在构建中，就把标记记在 `invalidated` 上；构建末尾检查这个标记，命中就丢掉本轮成果重新来。其二，构建末尾到函数返回之间约定「不得再读系统目录」，否则可能再次触发重入失效，把正在换入的新内容搞乱。其三，`RelationCacheInsert` 允许覆盖已存在的同 OID 条目 —— 因为装载系统目录本身（比如 `pg_class` 的索引）可能在构建过程中递归地先建出同一关系的条目，后到的覆盖先到的。这些保护措施都是为了让「读目录 → 建条目」这条看起来简单的路径在可重入的环境里保持正确。

还可以对照 `RelationIdCache` 的查找与构建顺序来看「为什么构建可能要 retry」：`RelationBuildDesc` 在读 `pg_attribute`、索引信息、规则等目录表时，可能会反 toast、可能需要读取其它关系的 relcache（比如类型、索引 AM 的 support 函数），这一路都可能触发 `AcceptInvalidationMessages`，从而重入失效逻辑。若重入的失效正好针对正在构建的关系，构建完成后的内容就可能是基于旧目录的一部分加新目录的另一部分，源码用 `in_progress_list` 的 `invalidated` 标记拦住这种混搭，要求重来一遍。

## 一次操作里数据怎么变




把上面这些串起来，看一次典型的「打开关系 → 查询 → 关闭」，以及其间发生的变化。

开始时，某个节点或规划器调用 `RelationIdGetRelation(oid)`。如果本进程的 relcache 里已有这个 OID 的条目（命中），它就检查这个关系是否在本事务里被删过（`rd_droppedSubid`），没删则把引用计数加一—— 此时并没有读任何磁盘元数据，非常快。如果没命中，就进入 `RelationBuildDesc`：扫 `pg_class` 读到那一行，复制到 `rd_rel`；然后填列描述、按类型填索引或表的访问信息、解析选项、装规则/触发器/行安全描述，最后把条目登记进 `RelationIdCache` 并置有效。

在使用过程中，调用方的裸指针有效。如果此时系统目录变化产生了一条针对这个关系的失效消息，本进程处理它时会进入 `RelationFlushRelation`：因为该条目被引用（`rd_refcnt > 0`），它不能删除，于是走 `RelationRebuildRelation` —— 新建一个临时条目读最新元数据，逐一比较新旧的内容，能保留原地址的子结构（如 `rd_att`）就保留，然后换进旧条目，最后释放临时条目。若构建过程中又收到新的失效消息，新条目可能被作废；函数比较后若发现结果不合格就保留旧条目（仍标 invalid），下次访问再重建。使用完以后，调用方调 `RelationClose`，引用计数减一。当计数归零、且这个条目此前被标记为无效时，它就可以在下一次失效处理时被整体摘掉释放。

另一种情况是大量失效（例如共享失效队列溢出），此时会触发 `RelationCacheInvalidate` 重建整个 relcache。它分两遍：第一遍清理可以删的条目，第二遍按「先 `pg_class`、再它的索引、再其它 pinned 系统关系、最后其余关系」的顺序重建 —— 因为用系统目录重建别的条目时，目录本身必须先是最新的。

需要强调的是，整个过程中**条目的地址不变**：调用者手里的 `Relation` 指针自始至终指向同一块 `RelationData`。重建只是把它的字段（`rd_rel` 的内容、`rd_att`、规则、分区描述等）换成新读到的版本；子结构若内容相同，连地址也保留。这既保证了持有者不受失效影响，也减少了不必要的内存复制。

### 在「引用计数为零」时收到失效会怎样

假设某条查询结束后已经把关系关闭（引用计数归零），此时一条针对它的失效消息到来。`RelationFlushRelation` 会看这个关系的状态：若不是本事务内新建、没有刚换过文件号、也没有标记为已删除，并且不是 pinned 系统关系，那么它就可以直接调用 `RelationClearRelation` 把条目从哈希表和内存中彻底摘除。之后别的会话再次打开这个关系，会走一次完整的 `RelationBuildDesc` 重新装载。这与「被引用时只能原地重建」形成对照：前者省内存、后者保指针。两种处理最终都保证下一次访问能看到最新元数据。

## 边界与常见误解



- **误解：`rd_refcnt` 是锁的持有数。** 它是「有多少人持有这个 `Relation` 指针」的计数，与加在关系上的表锁（`AccessShareLock` 等）不是一回事；锁由锁管理器维护。
- **误解：失效的 relcache 条目可以直接删除。** 被引用的条目不能删 —— 调用者拿着裸指针。只能原地替换内容（`RelationRebuildRelation`），或仅标记为无效等下次重建。能整体摘除的只有引用计数为零的条目。
- **误解：打开一个关系总会读系统目录。** 命中 relcache 时不会；只有未命中或条目无效、需要重建时才读目录。
- **误解：relcache 条目只是 `pg_class` 的一行。** 它是关系完整元数据的快照，合成自 `pg_class`、`pg_attribute`、`pg_index`，以及规则、触发器、RLS 等目录表。
- **边界**：这些元数据在收到失效消息后**怎样**被通知、消息如何产生与分派，是缓存失效语义页的内容；本页只处理收到通知后 relcache 自己的动作。另外 `RelationData` 里的 `rd_amcache`（AM 私有缓存）何时清空也与 AM 有关，本页只说明失效时要释放它。

- **误解：relcache 的失效就是删条目。** 大多时候（条目正被引用）是原地重建；只有引用计数为零的条目才会真正被摘除。系统目录（nailed）更是永不摘除。
- **误解：`rd_att` 等子结构可以随时替换成新分配的副本。** 重建时尽量保留它们的地址（内容等价就不换），因为有些调用者可能缓存了 `TupleDesc` 指针。

## 关键取舍

- 源码事实：重建被引用中的条目时采用“另建一份再整体 swap、并尽量保留 rd_att/rd_rel/规则/分区键子结构”的策略，而非销毁重建指针。架构推论：调用者持有裸 `Relation` 指针，换地址会立刻失效；因此宁可付出一次额外构建与比较成本。若允许换地址，就必须把所有持有者改成间接句柄，改动面远大于一次 swap。
- 源码事实：`RelationBuildDesc` 用 `in_progress_list` 标记并支持 `retry`，`RelationCacheInvalidate` 用两阶段遍历并明确说明 `hash_seq_search` 只能容忍删除当前元素。架构推论：装载期间可能因反 toast、目录访问而重入失效处理，必须让构建可被作废重启、让遍历不破坏后续元素；不做这些保护会得到随机脏条目或崩溃。
- 源码事实：`rd_createSubid`/`rd_firstRelfilelocatorSubid`/`rd_droppedSubid` 让本事务内新建、换文件号、已删除的关系走“只标记或只重建、不摘除”分支。架构推论：事务回滚需要这些状态存活，提前摘除会丢失新关系或已删除标记，导致回滚语义错误；代价是多几个子事务 ID 字段与多处判断。
- 源码事实：外键、分区描述、partcheck 等延迟装载并带 `rd_*valid` 标记。架构推论：把冷门元数据的目录读推迟到实际需要，减少打开常见表时的目录 I/O 与内存；若一次性全装，热路径装载成本随关系复杂度上升。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/utils/cache/relcache.c` | `RelationBuildDesc` | 从 `pg_class` 行出发装配完整 `Relation`，含 `rd_att`、AM 信息、reloptions、规则等，并处理构建期失效重试。 |
| `src/backend/utils/cache/relcache.c` | `RelationIdGetRelation` | 缓存命中/未命中的统一入口：命中校验已删除标记并加引用，未命中触发构建。 |
| `src/backend/utils/cache/relcache.c` | `RelationClearRelation` | 在引用为零、非本事务新建且未 dropped 的情况下，先失效再摘哈希并释放存储。 |

- `src/backend/utils/cache/relcache.c`：`RelationIdGetRelation`、`RelationBuildDesc`、`RelationBuildTupleDesc`、`RelationInitIndexAccessInfo`、`RelationInitTableAccessMethod`、`RelationClose`、`RelationClearRelation`、`RelationFlushRelation`、`RelationRebuildRelation`、`RelationCacheInvalidate`、`RelationCacheInvalidateEntry`。
- `src/include/utils/rel.h`：`RelationData` 结构。
- `src/include/utils/relcache.h`：relcache 对外的接口（`RelationIdGetRelation`、`RelationClose` 等）。

- `src/backend/utils/cache/relcache.c`：`RelationIdGetRelation`、`RelationBuildDesc`、`RelationBuildTupleDesc`、`RelationInitIndexAccessInfo`、`RelationInitTableAccessMethod`、`RelationClose`、`RelationClearRelation`、`RelationFlushRelation`、`RelationRebuildRelation`、`RelationCacheInvalidate`、`RelationCacheInvalidateEntry`。
- `src/include/utils/rel.h`：`RelationData` 结构。
- `src/include/utils/relcache.h`：relcache 对外的接口（`RelationIdGetRelation`、`RelationClose` 等）。

- `src/include/access/tableam.h`：`TableAmRoutine` 函数表。
- `src/include/access/amapi.h`：`IndexAmRoutine` 函数表。

## 与主核 / AI 的关系


主核没有“每后端一份关系描述符 + 裸指针 + 引用计数”的 relcache 同构物。可借鉴的是把元数据快照的构建期失效重试、被引用条目原地重建这两点作为并发缓存设计模板；不要把 relcache 说成共享缓存，也不要把它等同于 syscache。

relcache 是 PostgreSQL 元数据体系里「按对象缓存」的那一半（另一半是按行键缓存的 syscache）。它把分散在 `pg_class`、`pg_attribute`、`pg_index` 等多张目录表的信息对齐成一个关系的完整视图，让上层代码可以只跟 `Relation` 打交道。对自研内核的启发是：元数据缓存的难点不在「存」而在「变更时怎样让持有者看到新值」—— PostgreSQL 选择的答案是“原地换内容 + 引用计数 + 失效消息”，这比给每个持有者发新指针要复杂但改动面更小。

## 参考


- [PostgreSQL 文档：系统目录](https://www.postgresql.org/docs/current/catalogs.html) —— 说明 relcache 所读取的 `pg_class`、`pg_attribute` 等目录来源。
- [PostgreSQL 官方源码：relcache 实现](https://github.com/postgres/postgres/blob/master/src/backend/utils/cache/relcache.c) —— 支撑条目构建、引用计数与重建策略。
- [PostgreSQL 文档：开发者选项](https://www.postgresql.org/docs/current/runtime-config-developer.html) —— 说明调试期强制丢弃缓存的开发选项。

- [PostgreSQL 源码：relcache.c](https://github.com/postgres/postgres/blob/master/src/backend/utils/cache/relcache.c)
- [PostgreSQL 源码：rel.h](https://github.com/postgres/postgres/blob/master/src/include/utils/rel.h)
- [PostgreSQL 文档：系统目录](https://www.postgresql.org/docs/current/catalogs.html)

