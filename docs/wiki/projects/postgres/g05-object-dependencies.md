---
project: postgres
feature: object-dependencies
page_type: feature
schema_version: 2
refs:
  - path: src/backend/catalog/dependency.c
    symbols: [performDeletion, findDependentObjects, deleteOneObject]
  - path: src/backend/catalog/pg_depend.c
    symbols: [recordDependencyOn]
---

# 对象依赖与删除

<figure class="wiki-viz" data-viz="postgres-g05-object-dependencies" data-kind="flow-chart" data-title="对象依赖与删除"></figure>

## 一句话职责


`pg_depend` 把数据库对象间“谁引用谁、引用关系是哪一类”持久化为目录行，DROP 时据此算出删除闭包、检查 RESTRICT/CASCADE 许可并按依赖顺序删除对象。

用 pg_depend 记录对象间的依赖边（带依赖类型），并在 DROP 时沿依赖图收集闭包、检查 RESTRICT/CASCADE、按依赖者先行的顺序删除。

## 先讲个场景



在数据库里执行 `DROP TABLE t` 时，如果有一张视图引用了 `t`，或者 `t` 上有一个索引、一个外键约束、一个触发器、一个序列默认值，会发生什么？默认的 `DROP TABLE t`（RESTRICT 语义）会报错说「有其他对象依赖它」，除非加 `CASCADE` 才会把这些依赖者一起删掉。这套行为背后是 PostgreSQL 的**依赖系统**：一张记录对象间依赖关系的有向图（系统目录 `pg_depend`），以及在 DROP 时沿这张图做遍历的算法。

依赖系统要解决两个层面的问题。记录层面：任何对象（表、列、索引、类型、函数、约束、扩展…）在创建或修改时，如果它引用了别的对象，就应往 `pg_depend` 写一条边，注明「依赖者」「被依赖者」以及「依赖类型」。执行层面：当 `DROP` 发生，要沿着这些边找出所有受影响的对象，按依赖类型决定是报错（RESTRICT）还是连带删除（CASCADE），并保证删除顺序正确（依赖者先删、被依赖者后删），还要处理并发 DDL 带来的竞态。

本页讲的就是这两件事：依赖行怎么登记，以及 `performDeletion`/`findDependentObjects` 这段递归算法如何工作。至于对象名字怎么解析、权限怎样检查、缓存怎样失效、各对象物理上怎样删除，都不在本页范围内。

## 数据结构长什么样



### `ObjectAddress`：依赖两端都用它表示

依赖的两端（依赖者与被依赖者）都用 `ObjectAddress` 表示：`classId`（对象所属目录的 OID，用来区分对象类别，如 `RelationRelationId` 表示“关系”这一类）、`objectId`（对象的 OID）、`objectSubId`（子对象号：0 表示对象本身，非 0 表示它的某一列）。`pg_depend` 的每一行就把这两个地址拆成六列：`classid`/`objid`/`objsubid` 与 `refclassid`/`refobjid`/`refobjsubid`，再加上 `deptype`（依赖类型）以及可选的 `deptype` 细化（在 `pg_depend` 里 `deptype` 是 char 列，编码了 `DEPENDENCY_NORMAL`、`DEPENDENCY_AUTO`、`DEPENDENCY_INTERNAL`、`DEPENDENCY_EXTENSION`、`DEPENDENCY_PARTITION_PRI`、`DEPENDENCY_PARTITION_SEC` 等取值）。

### `pg_depend` 上的两个索引

`findDependentObjects` 的遍历效率取决于 `pg_depend` 上的两个索引：`DependDependerIndexId` 以（依赖者 classid, objid, objsubid）为键 —— 用来找「这个对象作为依赖者依赖了谁」（特别是找它的 owner：INTERNAL/EXTENSION 的归属）；`DependReferenceIndexId` 以（被依赖者 refclassid, refobjid, refobjsubid）为键 —— 用来找「谁依赖这个对象」。这两个索引方向相反，正好对应递归遍历的两个方向。

### 递归与清单的数据结构

遍历过程中维护一个 `ObjectAddresses` 删除清单（收集要删的对象及它们各自被依赖的方式），以及一个 `findDependentObjects` 的递归栈（记录当前递归路径，用于检测循环、也用于「当前是否是从 owner 递归而来」的判断）。每个收集到的对象附带一组 flags（是否由 CASCADE、依赖类型等），用于最后的报告与删除。

### `Behavior` 与「依赖从哪里来」

登记依赖时使用的 `Behavior`（`DependencyType` 之外的一个小结构）除了依赖类型，还有 `deleteAction` 与 `updateAction`：目前主要用 `'d'` 之类的代码表示被依赖对象被删/被更新时依赖者该如何（历史上来自 SQL 标准设定的语义，实际在 DROP 时由依赖类型解释）。依赖登记函数还有几个变体：`recordDependencyOnExpr`（记录一个表达式里引用的所有对象依赖）、`recordDependencyOnSingleRelExpr`（限定在某个关系内的列引用）、`recordSharedDependencyOn`（共享对象的依赖，写入 `pg_shdepend`）、`shdepLockAndCheckObject`。它们的共同点是把「引用」翻译成行；而「哪些引用算依赖」由调用方（建索引、建视图、建约束的代码）决定 —— 依赖系统本身不推断。这也是为什么新增一种引用关系时，必须在对象创建的代码里显式调用登记函数。

### 删除清单与每个对象的「方式」

`performDeletion` 传递的 `flags` 控制级联策略（`PERFORM_DELETION_INTERNAL`、`PERFORM_DELETION_QUIET`、`PERFORM_DELETION_SKIP_ORIGINAL` 等）。收集到的每个对象在 `ObjectAddresses` 里还带有它「为什么被删」的信息（是否由 CASCADE 带入、依赖类型），用于向客户端报告；`reportDependentObjects` 会把这些信息汇总成 RESTRICT 错误消息中「依赖哪些对象」的列表。源码中还有一个 `ObjectAddresses` 的「排除列表」机制：某些对象（如由外部调用者自己负责删除的）可以在收集时被排除。

## 机制是什么



依赖记录以两个 `ObjectAddress` 表示：dependent（依赖者）由 `classid/objid/objsubid` 标识，被引用对象由 `refclassid/refobjid/refobjsubid` 标识，`deptype` 表示 NORMAL、AUTO、INTERNAL、EXTENSION、PARTITION 等关系类型。对象可由 class OID 区分目录类别，也可用 subid 表示列等子对象。`recordDependencyOn` 只是把这些字段写入 `pg_depend`，并不在登记时自动执行级联规则；指向系统 pinned 对象的依赖会被省略，因为它永远不应被删除，且省掉大量无必要目录行。

删除时 `performDeletion` 对目标取得 deletion lock，打开一次 `pg_depend` 并将其沿递归过程传递；`findDependentObjects` 同时沿 depender 索引查目标自身是否属于 owner（如 INTERNAL/EXTENSION），沿 referenced 索引找其所有依赖者。它构建 `ObjectAddresses` 删除清单并记录依赖类型/归属标志，循环依赖用递归 stack 防止无限回环，收集出的依赖者排序后先递归访问，确保依赖者先于被依赖对象删除。最终 `reportDependentObjects` 根据 RESTRICT/CASCADE 检查或报告，`deleteOneObject` 才调用对象类型专用删除函数并清理相应 `pg_depend` 行。

本文聚焦依赖行记录与 DROP 递归图算法，不负责对象名字解析、ACL/ownership 授权、缓存失效传播或各类对象具体物理删除实现。

依赖系统的语义可以概括成一句话：**「被依赖者不能在被依赖者还在时消失」**。所以删除时，被依赖者（ref）被删会连带它的依赖者（dependent）；而依赖者被删一般不影响被依赖者。依赖类型在 `pg_depend.deptype` 里编码了更细的规则：`NORMAL` 是普通依赖，被依赖者被删时依赖者必须跟着删；`AUTO` 类似但更弱；`INTERNAL` 表示依赖者是被依赖者内部实现的一部分（不能单独删）；`EXTENSION` 表示依赖者是某扩展的成员（随扩展一起删）；`PARTITION` 表示分区对父表的依赖。这些规则并不是在 `recordDependencyOn` 时执行的 —— 登记时只是写入行，真正解释这些类型的是 `DROP` 时对依赖图的遍历（`findDependentObjects` 把不同类型翻成不同的递归行为）。

依赖系统的语义可以概括成一句话：**「被依赖者不能在被依赖者还在时消失」**。所以删除时，被依赖者（ref）被删会连带它的依赖者（dependent）；而依赖者被删一般不影响被依赖者。依赖类型在 `pg_depend.deptype` 里编码了更细的规则：`NORMAL` 是普通依赖，被依赖者被删时依赖者必须跟着删；`AUTO` 类似但更弱；`INTERNAL` 表示依赖者是被依赖者内部实现的一部分（不能单独删）；`EXTENSION` 表示依赖者是某扩展的成员（随扩展一起删）；`PARTITION` 表示分区对父表的依赖。这些规则并不是在 `recordDependencyOn` 时执行的 —— 登记时只是写入行，真正解释这些类型的是 `DROP` 时对依赖图的遍历（`findDependentObjects` 把不同类型翻成不同的递归行为）。

另外，`pg_depend` 只是「用户对象之间」的依赖；系统共享对象（角色、表空间等集群级对象）的依赖记录在 `pg_shdepend` 里，由 `recordSharedDependencyOn` 写入。两者在 DROP 时都会参与，但清理路径与加锁方式不同（共享对象的删除需要不同的锁策略）。本页以 `pg_depend` 为主；`pg_shdepend` 只在删除流程里出现。

## 怎么实现的



1. `recordDependencyOn(depender, referenced, behavior)` 转到 `recordMultipleDependencies`。bootstrap 模式直接不写 `pg_depend`（目录可能尚未存在且引导对象通常 pinned）；正常情况下以 RowExclusiveLock 打开 `pg_depend`，跳过 pinned referenced 对象，对其余对象先 `dependencyLockAndCheckObject` 确保引用目标在写依赖时未被并发 DROP。
2. 依赖行按批次组装成 virtual tuple：每行写 `refclassid/refobjid/refobjsubid`、`deptype`、`classid/objid/objsubid`。多个引用对象共用一类 behavior 时批量写入，只有确实有非 pinned 依赖才打开索引状态，最后通过目录 multi-insert 保持 `pg_depend` heap 与索引一致；重复依赖不去重，源码认为无害。
3. `performDeletion` 只打开一次 `pg_depend`，以 RowExclusiveLock 传给整个递归树；先 `AcquireDeletionLock` 锁目标对象，再 `findDependentObjects` 构建 `targetObjects`，随后 `reportDependentObjects` 按 RESTRICT/CASCADE 给出错误或级联提示，最后才对清单逐项 `deleteOneObject`。
4. `findDependentObjects` 首先检查当前递归 stack 与已收集清单，避免循环和重复对象； pinned 目标直接报“系统需要，不能 drop”。它先查 `DependDependerIndexId` 找对象本身依赖的 owner：遇到 INTERNAL/EXTENSION 且当前不是从 owner 递归而来，会释放当前对象锁、锁 owner 并重查依赖行是否仍存在，再反向递归到 owner，避免并发删除竞态与锁序死锁。
5. 接着查 `DependReferenceIndexId` 找所有依赖目标的 dependent，对每个候选先取 deletion lock，再用 `systable_recheck_tuple` 确认等待锁期间依赖行仍有效；若依赖者属于 shared catalog，当前路径不支持删除并报错。普通/AUTO/INTERNAL/partition/extension 依赖被翻成递归 flags，先放进数组再按 `ObjectAddress` 排序，保证 DROP CASCADE 报告与删除顺序确定。
6. `performDeletion` 收集完整闭包后先调用报告/RESTRICT 检查。`deleteOneObject` 每个对象先运行 DROP hook，调用 `doDeletion` 按对象 classId 分派到 `index_drop`、`heap_drop_with_catalog`、`RemoveFunctionById`、`RemoveTypeById` 等对应实现，然后通过 `DependDependerIndexId` 删除从该对象发出的依赖行，清 shared dependency、comments、安全标签和初始权限，最后 `CommandCounterIncrement` 使前一步删除对后续清理可见。
7. Concurrent drop 是窄特例：只有索引 drop 当前支持。`deleteOneObject` 在触发会提交当前事务的 `doDeletion` 前关闭 `pg_depend`，回来再打开；因此不能把它泛化成任意对象都可并发删除。

实现里有几处特别值得看。**「先规划后执行」**：`performDeletion` 先调用 `findDependentObjects` 把整棵受影响的对象树收集到 `targetObjects`，`reportDependentObjects` 再根据 RESTRICT/CASCADE 报错或提示，最后才逐个 `deleteOneObject` —— 这样错误路径干净、输出顺序确定。**递归的顺序与去重**：`findDependentObjects` 用递归栈与已收集清单防循环与重复，对依赖者先排序再递归，保证依赖者先于被依赖者删除。**并发保护**：对每个候选依赖者先取得 deletion lock，再用 `systable_recheck_tuple` 重查依赖行是否仍有效；遇到 INTERNAL/EXTENSION 的 owner 时会释放当前对象的锁、转去锁 owner、重查依赖后再递归，避免锁序死锁。**`doDeletion` 的分派**：`deleteOneObject` 按 `classId` 调不同对象的删除函数，并在前后做 DROP hook、删除依赖行与附属目录行、推进命令计数。

实现里有几处特别值得看。**「先规划后执行」**：`performDeletion` 先调用 `findDependentObjects` 把整棵受影响的对象树收集到 `targetObjects`，`reportDependentObjects` 再根据 RESTRICT/CASCADE 报错或提示，最后才逐个 `deleteOneObject` —— 这样错误路径干净、输出顺序确定。**递归的顺序与去重**：`findDependentObjects` 用递归栈与已收集清单防循环与重复，对依赖者先排序再递归，保证依赖者先于被依赖者删除。**并发保护**：对每个候选依赖者先取得 deletion lock，再用 `systable_recheck_tuple` 重查依赖行是否仍有效；遇到 INTERNAL/EXTENSION 的 owner 时会释放当前对象的锁、转去锁 owner、重查依赖后再递归，避免锁序死锁。**`doDeletion` 的分派**：`deleteOneObject` 按 `classId` 调不同对象的删除函数，并在前后做 DROP hook、删除依赖行与附属目录行、推进命令计数。

另外，依赖系统的实现刻意把「图遍历」与「对象删除」分开：`dependency.c` 只负责遍历与顺序，具体如何删一个对象由各对象自己的删除函数（在各自源文件里）负责，通过 `doDeletion` 的 `switch (classId)` 分派。这样新增对象类别时，只需在 `doDeletion` 加一个分支、在 `pg_depend.h` 的对象类枚举里登记，而不必改动遍历算法。这也是为什么 PostgreSQL 能支持如此多的对象类型而不让依赖代码变得不可维护。

## 一次操作里数据怎么变




以 `DROP TABLE t CASCADE`（`t` 上有一个索引 `idx` 和一张引用它的视图 `v`）为例。

入口 `performDeletion` 先打开 `pg_depend`（一次，RowExclusiveLock，整个递归共用），并取得对 `t` 的删除锁。接着调用 `findDependentObjects(t)`。它先在 `pg_depend` 中沿 `DependReferenceIndexId` 查「谁依赖 `t`」：找到索引 `idx` 和视图 `v`。对每个依赖者它先取得 deletion lock，再重查确认依赖行在等锁期间仍有效；然后把它们按 `ObjectAddress` 排序，逐个递归。递归到 `idx` 时，同样找它依赖谁、谁依赖它（没有），于是把 `idx` 加入删除清单；递归到 `v` 时同理。两个依赖者都处理完后，把 `t` 自身加入清单。这样清单的顺序是「依赖者在前、被依赖者在后」。

接着 `reportDependentObjects` 根据 DROP 的行为（这里是 CASCADE）检查：如果是 RESTRICT，发现存在依赖者就报错并终止（此时还没有删任何东西）；CASCADE 则继续，并可能在客户端消息里列出将连带删除的对象。然后对清单逐项调用 `deleteOneObject`：先运行 DROP hook，再 `doDeletion` 按对象类别分派 —— `idx` 走索引删除、`v` 走视图/关系删除、`t` 走 `heap_drop_with_catalog`；每个对象还要删掉它发出的 `pg_depend` 行、注释、安全标签、初始权限等，最后 `CommandCounterIncrement` 使这一步的删除对后续清理可见。整个过程里，`findDependentObjects` 还会检查每个对象是否属于某个 owner（比如扩展成员、内部对象）：若属于，会先释放当前对象的锁、去锁它的 owner，并重新验证依赖行，再从 owner 那一端递归 —— 这是为了防止与并发的 DROP 产生竞态。

反过来看一个**登记**依赖的瞬间：创建视图 `CREATE VIEW v AS SELECT * FROM t` 时，`DefineView` 在把视图行写入 `pg_class` 之后，会通过 `recordDependencyOnExpr` 把视图查询树中引用的每个对象（表 `t`、它的列、用到的函数、操作符、类型…）都登记为 `v` 的依赖（NORMAL 类型，`v` 依赖它们）。于是 `pg_depend` 里多了若干行：`classid = pg_class 的 OID, objid = v 的 OID` → `refclassid = pg_class 的 OID, refobjid = t 的 OID` 等。之后 `DROP TABLE t`（RESTRICT）时，`findDependentObjects` 沿 `DependReferenceIndexId` 就能找到视图 `v`，从而报告错误。如果 `v` 被显式 `DROP`，它发出的依赖行也在 `deleteOneObject` 中被清掉。

### 一张图看清删除的「先规划后执行」

把上面的过程画成依赖图：`v → t`（视图依赖表）、`idx → t`（索引依赖表）、`att → t`（表的列依赖表本身，内部依赖）。DROP `t` 时，`findDependentObjects` 从 `t` 出发，沿“谁依赖 t”找到 `v`、`idx`、`att` 等；对每个依赖者它又继续找“谁依赖这个依赖者”，直到叶子节点（没有人依赖的对象）才把它加入删除清单，然后回溯把上一层加入。这样清单的顺序天然是“叶子优先”，即依赖者先于被依赖者。

如果同一对象被多条路径到达（例如 `idx` 既依赖 `t` 又依赖列 `att`），收集清单时会去重，保证它只删一次；如果依赖图存在环，递归 stack 会发现并避免无限递归。最后 `deleteOneObject` 按清单顺序逐项删除，并在删除后推进命令计数，让后续对象清理（例如删除依赖行时的索引维护）能看到前面已删的对象。

## 边界与常见误解



- **误解：`DROP` 是一边遍历依赖边一边删除。** 源码是「先收集完整闭包、再做 RESTRICT/CASCADE 报告、最后才逐个删除」。若发现依赖者就立刻删，既可能在删到一半才发现 RESTRICT 冲突（难以回滚），也会让报告顺序依赖目录的物理顺序。
- **误解：`pg_depend` 里记了所有依赖。** 指向 pinned 系统对象的依赖会被省略（它们永不删除），`recordMultipleDependencies` 在写之前就跳过了这些边。另外共享对象（角色、表空间等）的依赖记在 `pg_shdepend` 里。
- **误解：任意对象都能并发删除。** 源码的并发删除是一个窄特例，目前只支持索引（`DROP INDEX CONCURRENTLY`）；`deleteOneObject` 为了它会在 `doDeletion` 前关闭再打开 `pg_depend`，因为该路径可能提交当前事务。
- **误解：依赖记录时不需要锁。** `recordMultipleDependencies` 会先对非 pinned 的引用对象 `dependencyLockAndCheckObject`，确认目标在写依赖时未被并发 DROP。
- **边界**：本页只讲依赖行的记录与 DROP 的图算法。对象名字如何解析成 OID、权限/所有权如何检查、元数据变化后缓存如何失效、各类对象物理上如何删除，分别属于其它页。
- **误解：依赖类型 AUTO 与 NORMAL 完全一样。** 它们都让依赖者随被依赖者被删，但差别在于依赖者被单独删除时 `AUTO` 允许自动处理（用于“自动创建的依赖对象”），`INTERNAL` 则根本不允许单独删除依赖者。
- **误解：`recordDependencyOn` 会检查被引用对象是否存在。** 它会调 `dependencyLockAndCheckObject` 确认目标没被并发删除，但「该不该记依赖」是调用方的责任。

## 关键取舍

- 源码事实：`recordMultipleDependencies` 对 pinned referenced 对象不写 pg_depend；普通对象写入前先取得依赖锁，DROP 则反过来锁对象再读取依赖图。架构推论：省略永不删除对象的边可显著压缩目录，锁则确保“建立引用”与“被删除”不会并发穿越；若所有系统对象边都存储，会增加大量永远不会参与 DROP 规划的行。
- 源码事实：依赖者先收集再排序，然后递归，再把当前对象加入删除清单；`performDeletion` 在真正 doDeletion 前才做 RESTRICT/CASCADE 报告。架构推论：先规划完整闭包避免边走边删造成一半删除后才发现 RESTRICT 冲突；排序也让级联结果稳定。若发现一条边就立即删除，会让错误路径难回滚且输出依赖目录物理顺序。
- 源码事实：依赖扫描遇到 INTERNAL/EXTENSION owner 时释放现有对象锁、取得 owner 锁并重验依赖行后再递归；普通依赖者也在等待 deletion lock 后重验依赖 tuple。架构推论：这是以重复一次索引查找换取并发 DDL 下图仍有效；若锁等待后沿用扫描前的旧依赖行，可能递归到已删除或不再拥有它的对象。
- 源码事实：循环通过 stack 与已收集对象集合处理，依赖者排序后递归；`deleteOneObject` 按对象 classId 分派各自删除实现，且 `pg_depend` 仅在对象主体删除后清除 outgoing rows。架构推论：图规则统一、实际销毁保持对象类型专属，能避免依赖模块承载所有物理删除逻辑；若由 dependency.c 直接清每类目录，将强耦合到所有对象目录格式。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/catalog/pg_depend.c` | `recordDependencyOn` | 将 dependent 与 referenced 地址及 deptype 交给批量写入实现，建立持久依赖边。 |
| `src/backend/catalog/dependency.c` | `performDeletion` | 单对象 DROP 外层编排：锁目标、打开 pg_depend、规划、报告，再执行删除闭包。 |
| `src/backend/catalog/dependency.c` | `findDependentObjects` | 双向解析 owner/依赖者，处理递归环、并发锁重验与依赖顺序。 |
| `src/backend/catalog/dependency.c` | `deleteOneObject` | 对计划对象调用类型专属删除，并清理相关依赖、共享依赖、注释与安全标签。 |

- `src/backend/catalog/dependency.c`：`performDeletion`、`performDeletionIgnoringDependencies`、`findDependentObjects`、`reportDependentObjects`、`deleteOneObject`、`doDeletion`、`AcquireDeletionLock`。
- `src/backend/catalog/pg_depend.c`：`recordDependencyOn`、`recordMultipleDependencies`、`recordDependencyOnExpr`、`dependencyLockAndCheckObject`。
- `src/include/catalog/dependency.h`：`ObjectAddress`、`DependencyType`、`Behavior`、`performDeletion` 的接口。
- `src/include/catalog/pg_depend.h`：`Form_pg_depend` 与依赖目录的定义。

## 与主核 / AI 的关系


主核元数据与对象生命周期不采用 PostgreSQL `pg_depend` 对象地址图和 `DROP ... CASCADE` 通用递归器的直接同构实现。可借鉴把引用边类型化、把删除规划与物理删除分离；不能把 PostgreSQL 的 deptype 或级联行为推断为主核已实现能力。

PostgreSQL 的依赖系统是「元数据自洽」的核心：它让 DDL 之间的约束（不能删除仍被引用的对象、级联删除、扩展成员归属）由数据驱动，而不是靠每个命令各自写特例判断。对自研内核的启发是：如果你有多类元数据对象、彼此引用，那么「一张统一的依赖表 + 一次删除时的图遍历」比在每个 DROP 命令里硬编码检查更可靠，也更易于扩展。代价是每次 DDL 都要维护依赖行、删除时要做一次可能很大的图遍历并处理并发。

## 参考


- [PostgreSQL 文档：依赖跟踪](https://www.postgresql.org/docs/current/ddl-depend.html) —— 说明对象间依赖及 DROP 时的 RESTRICT/CASCADE 规则。
- [PostgreSQL 文档：系统目录 pg_depend](https://www.postgresql.org/docs/current/catalog-pg-depend.html) —— 说明依赖边的目录字段与类型。
- [PostgreSQL 官方源码：dependency deletion](https://github.com/postgres/postgres/blob/master/src/backend/catalog/dependency.c) —— 支撑递归查找与对象删除顺序。

- [PostgreSQL 源码：dependency.c](https://github.com/postgres/postgres/blob/master/src/backend/catalog/dependency.c)
- [PostgreSQL 源码：pg_depend.c](https://github.com/postgres/postgres/blob/master/src/backend/catalog/pg_depend.c)
- [PostgreSQL 文档：依赖跟踪](https://www.postgresql.org/docs/current/ddl-depend.html)

