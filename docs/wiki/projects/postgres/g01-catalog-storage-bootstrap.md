---
project: postgres
feature: catalog-storage-bootstrap
page_type: feature
schema_version: 2
refs:
  - path: src/backend/catalog/catalog.c
    symbols: [IsCatalogRelation, GetNewOidWithIndex]
  - path: src/backend/bootstrap/bootstrap.c
    symbols: [BootstrapModeMain, boot_openrel]
  - path: src/backend/catalog/indexing.c
    symbols: [CatalogTupleInsert]
---

# 系统目录持久化与引导

<figure class="wiki-viz" data-viz="postgres-g01-catalog-storage-bootstrap" data-kind="flow-chart" data-title="系统目录的存储与引导"></figure>

## 一句话职责


系统目录就是一组用普通 heap 关系保存的元数据表；引导阶段在没有完整目录与索引的状态下先把它们创建并填入初始行，正常运行期再通过固定约定与索引维护读写这些表。

把系统目录作为普通 heap 关系来持久化：讲 bootstrap 引导初始化、pinned OID 约定、目录行的写入与索引同步、新 OID 分配。

## 先讲个场景


安装 PostgreSQL（`initdb`）时会遇到一个先有鸡还是先有蛋的问题：PostgreSQL 要管理表，就需要 `pg_class`、`pg_attribute` 这些系统目录来描述表；可是要创建这些目录，又得有一套已经能用的系统。PostgreSQL 的答案是让系统目录本身也是普通的堆表，并在一个很特殊的「引导模式」里，用一份脚本来创建它们的最初内容。

于是有两个世界。**引导世界**：`postgres --boot` 进程在 bootstrap processing mode 下读取 `postgres.bki` 脚本，逐句建表、插入初始行、建索引，期间系统索引不参与扫描、OID 直接分配。**正常世界**：数据库运行时，任何人（`CREATE TABLE`、加列、创建类型）对目录的修改，都通过 `CatalogTupleInsert`/`Update`/`Delete` 这类包装完成 —— 它们先改堆里的行，再逐个同步该目录的索引。

本页讲的就是这个「目录作为普通关系」的持久化方式、bootstrap 初始化路径，以及几个关键约定：pinned 的 OID 区间（哪些对象永远不能被删）、哪些关系算系统目录（`IsCatalogRelation` 靠什么判定）、新 OID 怎么分配（`GetNewOidWithIndex`）。理解这些，才能明白后面页里的 syscache/relcache 为什么可以在「目录还没准备好」的时候就开始工作。

## 数据结构长什么样



### 相关的几个关键标识

`FirstUnpinnedObjectId`（以及配套的 `FirstNormalObjectId`、`FirstBootstrapObjectId` 等常量，见 `access/transam.h`）把 OID 空间划成几段：极小的 OID 留给 bootstrap 阶段定义的初始对象（BKI 里的那些行）；其上一段是「pinned」范围（initdb 后续创建、但永远不会被删除的系统对象）；再往上才是正常的对象 OID。`IsCatalogRelation` 判断的正是 `relid < FirstUnpinnedObjectId`：小于它的关系被视为系统目录。`IsPinnedObject` 用同一个边界回答「这个对象是否因系统需要而不可删除」。这些判断都只看数字，不查任何表 —— 这就是为什么它们可以在 relcache/syscache 还没准备好时调用。

### bootstrap 期用到的结构

引导进程有一个 `attrtypes` 数组（按属性序号存「这个属性的类型信息」：`atttypid`、`attlen`、`attbyval`、`attalign`、`attstorage` 等，来自 `Form_pg_attribute` 的固定字段），它在 `boot_openrel` 执行 `OPEN` 时由目标关系的 `rd_att` 填充；BKI 的 `INSERT` 就靠它把文本值按列类型解码成 Datum。`Nulls` 是当前行各列的 NULL 标志数组。`Typ`（类型缓存表）在第一次需要时由 `populate_typ_list` 从 `pg_type` 填好，供 `DEFINEATTR`/`gettype` 查类型的长度与对齐。此外 BKI 解释器的词法状态（`yytext`、`yylineno` 等）与「当前打开的引导关系」一起构成引导期的全局工作区。

### 目录写入用的索引状态

`CatalogTupleInsert` 通过 `CatalogOpenIndexes(rel)` 得到一个 `CatalogIndexState`（`catalog/indexing.h`）：它是「这次写入要同步的全部目录索引」的小对象，含一个 `IndexInfo` 数组、每个索引的 `Relation` 指针及 `indexInfo`。`CatalogIndexInsert` 遍历它，对每个索引依据索引定义里的列号取元组中的 Datum（不需要 EState/表达式求值，因为目录索引只允许简单列索引），构造 `IndexTuple` 后调 `index_insert`。最后 `CatalogCloseIndexes` 关闭这些索引关系并释放。写入的全过程还配合 `CatalogOpenIndexes` 之外的一个轻量描述（`CatalogIndexInsertState` 的 `indexUnchanged` 提示，允许索引在值未变时跳过更新）。

### 目录行的存放与「目录本身」的元数据

`pg_class` 的一行（`Form_pg_class`）描述一个关系：`oid`、`relname`、`relnamespace`、`reltype`（对应的复合类型 OID）、`relowner`、`relam`（表访问方法，对磁盘表通常是 heap AM 的 OID）、`relfilenumber`（存储文件号）、`relkind`（表的种类：普通表 `r`、索引 `i`、视图 `v`、复合类型 `c`…）、`relnatts`（列数）、`relhastriggers`、`relhasindex` 等。`pg_attribute` 的一行（`Form_pg_attribute`）描述一列：`attrelid`、`attname`、`atttypid`、`attnum`（列号，系统列为负）、`attlen`/`attbyval`/`attalign`/`attstorage`（类型在磁盘上的长度、传值方式、对齐、存储类别）、`attnotnull`、`atthasdef` 等。`pg_type` 的一行（`Form_pg_type`）描述类型：长度、对齐、输入/输出函数、数组类型等。目录的「源码」（表定义与初始行）既写在 `src/include/catalog/pg_*.h`（用 `CATALOG(...)` 宏与 `DATA(...)` 声明），也体现在生成出来的 BKI 脚本中。

### 生成脚本与「目录清单」的关系

每个目录的头文件（例如 `pg_class.h`）既声明了这个目录的结构（属性列表），也列出了初始数据行，还会用一组组合宏生成对应的 C 结构体、OID 常量与 BKI 条目。构建时这些声明被工具加工成两样东西：一是编译进服务端的结构定义与少量常量，二是 `postgres.bki` 脚本里的建表与初始数据。换句话说，目录的「模式」在源码里是一份声明，而引导阶段运行时的表（`pg_class` 自身等）则是执行这份脚本的结果。这也解释了为什么修改目录结构需要特殊流程（`catversion` 递增、升级脚本），因为目录的磁盘布局会被所有已安装的数据库共享，不能像用户表那样随意变更。

### 引导期的进程与共享状态

引导进程同样经过常规的启动步骤：解析命令行、加载配置、校验并进入数据目录、创建数据目录锁文件、初始化共享内存与信号处理，然后建立一个最小的数据库环境（此时还没有完整的系统目录可用，许多初始化步骤要跳过或走简化分支）。共享内存里的锁表、缓冲池、WAL 缓冲都在此时就绪，因为后续的 BKI 建表与插行需要写 WAL、需要缓冲区。引导事务结束后，`RelationMapFinishBootstrap` 依据 BKI 中登记的映射关系写出初始的 relmap 文件，供之后的正常启动使用。

## 机制是什么



catalog 的“特殊”不在于另一种存储引擎：它们在磁盘上同样是 heap relation，靠 `pg_class` 行、`pg_attribute` 行与相应索引描述自己。真正特殊的是硬编码约定：哪些 OID 属于不可删除的 pinned 区间、哪些关系由 initdb 的 bootstrap 阶段创建、哪些关系允许就地更新、以及更新目录时必须同步维护目录索引。`IsCatalogRelation` 只回答“这个关系是否属于 bootstrap 期创建的系统目录集合”，判定依据是 relid 是否小于 `FirstUnpinnedObjectId` 这个 pinned OID 边界（边界值本身不包含在内），不做任何目录访问，因此它可以在 relcache 构建、syscache 填充等极早或递归敏感路径上安全调用。

引导阶段是另一套运行形态：`BootstrapModeMain` 进入 bootstrap processing mode 并置 `IgnoreSystemIndexes = true`，这使普通系统目录扫描（如 `systable_beginscan`）不会打开索引，而改走 heap scan；它与 `GetNewOidWithIndex` 在 bootstrap mode 下直接分配 OID、不做索引查重，是相关但不同的机制。目录索引按 BKI 的定义在引导事务中建立，初始化后首个正常启动会补齐/验证其余结构。

本页只讲目录作为普通关系的持久化约定与 bootstrap 初始化/写入路径。缓存策略（syscache/relcache 的命中与失效）不是这里的职责；目录内容的语义约束（依赖、权限、命名空间可见性）也在其余页。

配套的还有一组「不用查表」的判定函数。`IsPinnedObject(oid)` 依据 `FirstUnpinnedObjectId` 边界回答一个对象是不是「因系统需要而不可删除」；`IsSystemRelation(rel)` 则在 `IsCatalogRelation` 的基础上放宽，把用户表的 TOAST 表等也算作「系统关系」，用于 `allow_system_table_mods` 一类的保护性判断。这几个函数刻意都不访问目录 —— 这是它们能被 relcache 构建、syscache 填充、权限检查等「极早」路径安全调用的前提。反过来，真正的「这个关系是不是分区/有没有索引」等问题必须查目录，就不能在这个阶段问。

配套的还有一组「不用查表」的判定函数。`IsPinnedObject(oid)` 依据 `FirstUnpinnedObjectId` 边界回答一个对象是不是「因系统需要而不可删除」；`IsSystemRelation(rel)` 则在 `IsCatalogRelation` 的基础上放宽，把用户表的 TOAST 表等也算作「系统关系」，用于 `allow_system_table_mods` 一类的保护性判断。这几个函数刻意都不访问目录 —— 这是它们能被 relcache 构建、syscache 填充、权限检查等「极早」路径安全调用的前提。反过来，真正的「这个关系是不是分区/有没有索引」等问题必须查目录，就不能在这个阶段问。

还须强调：这里的「硬编码」是有限且有意为之的 —— 哪些关系是目录（OID 边界）、哪些对象不可删（pinned 区间）、初始目录由哪份脚本建立（BKI）。除此之外目录内容的几乎所有语义（依赖、权限、可见性、约束）都不在本页，而分别由各自的子系统负责。

## 怎么实现的



1. `BootstrapModeMain` 先解析 `--boot`/`--check` 及 `-D`、`-B`、`-c` 等选项并加载配置，`checkDataDir` 与 `ChangeToDataDir` 校验并进入数据目录，建立数据目录锁文件；随后 `SetProcessingMode(BootstrapProcessing)` 并设 `IgnoreSystemIndexes = true`。后者使 `systable_beginscan` 在 bootstrap 期间不打开系统索引、改用 heap scan；这不是 `GetNewOidWithIndex` 直接分配 OID 的原因，后者独立依据 `IsBootstrapProcessingMode()` 分支。
2. 引导进程初始化共享内存与信号处理，`BootStrapXLOG` 建立初始 WAL，`InitPostgres` 以 bootstrap 身份建立最小数据库环境；之后初始化 `attrtypes`、`Nulls` 数组和 BKI 词法扫描器，进入一次 `StartTransactionCommand` / `boot_yyparse` / `CommitTransactionCommand` 的引导事务，BKI 脚本即在此事务内建表、填初始行、建索引与视图。
3. `boot_openrel` 执行 BKI 的 `OPEN` 命令：先保证 `pg_type` 已填充（`Typ` 为空则 `populate_typ_list`），关闭先前打开的引导关系，再用 `makeRangeVar(NULL, relname, -1)` + `table_openrv` 打开目标关系，把其 `rd_att` 中每个属性的固定字段拷进 `attrtypes`，供后续 `INSERT` 按列类型编码。`DEFINEATTR` 反向构造属性，靠 `gettype` 拿到类型 OID 与 typlen/typbyval/typalign/typstorage。
4. 引导结束时 `boot_yyparse` 返回，外层提交事务，随后 `RelationMapFinishBootstrap` 依据已登记的映射关系写出初始 relmap 文件，最后清理退出。引导后的第一次正常启动会再次补齐目录索引等结构。
5. 正常运行期写目录用 `CatalogTupleInsert`（及其 WithInfo/Multi 变体）：它先做（断言构建下的）目录约束检查，`CatalogOpenIndexes` 打开该目录的全部索引，`simple_heap_insert` 插入 heap 行，`CatalogIndexInsert` 为每个可插入索引构造索引项并 `index_insert`，最后关闭索引状态。目录索引不支持部分/表达式索引、排他约束与延迟唯一性，因此这里不建 EState，直接按索引定义取列。
6. catalog 中需要新 OID 的地方调用 `GetNewOidWithIndex`：bootstrap 模式下没有索引可用，直接 `GetNewObjectId()`；正常模式下循环 `GetNewObjectId()` 并借助目录索引以 `SnapshotAny` 查重，直到未命中为止，用 `SnapshotAny` 是为了看见未提交行、避免同事务内重复。重试次数超过阈值时按指数退避打日志，避免日志被刷爆。
7. `IsCatalogRelation` 只需 relid 比较；其配套的 `IsPinnedObject` 用同一 OID 边界回答“该对象是否因系统需要而不可删除”，而 `IsSystemRelation` 在此基础上放宽到用户表的 TOAST 表等，用于 `allow_system_table_mods` 一类保护判断。这些函数都刻意不访问目录，调用者可以依赖这一点。

实现里有一条贯穿始终的分界：**引导期走脚本与直接分配，正常期走目录行与索引查重**。bootstrap 时系统还没有可用的索引、也没有完整的缓存与事务机制，所以 `boot_yyparse` 直接解释 BKI 文本，`boot_openrel`/`DEFINEATTR` 直接把行写进堆，`GetNewOidWithIndex` 也直接取号不查重；而正常期则一切都走 `CatalogTuple*` 和带 `SnapshotAny` 查重的 `GetNewOidWithIndex`。把这两条路径对照着看，就能明白为什么 `BootstrapModeMain` 要设置 bootstrap processing mode、要置 `IgnoreSystemIndexes`，以及为什么 `GetNewOidWithIndex` 里对两种模式有不同的分支。

实现里有一条贯穿始终的分界：**引导期走脚本与直接分配，正常期走目录行与索引查重**。bootstrap 时系统还没有可用的索引、也没有完整的缓存与事务机制，所以 `boot_yyparse` 直接解释 BKI 文本，`boot_openrel`/`DEFINEATTR` 直接把行写进堆，`GetNewOidWithIndex` 也直接取号不查重；而正常期则一切都走 `CatalogTuple*` 和带 `SnapshotAny` 查重的 `GetNewOidWithIndex`。把这两条路径对照着看，就能明白为什么 `BootstrapModeMain` 要设置 bootstrap processing mode、要置 `IgnoreSystemIndexes`，以及为什么 `GetNewOidWithIndex` 里对两种模式有不同的分支。

两条路径之外还有第三个细节：**目录索引的建立时机**。BKI 脚本在引导事务内就为若干目录建立了索引（`BUILD INDEX` 或由 `DECLARE_INDEX` 产生的条目），但并不是全部；引导结束后的第一次正常启动会补齐/验证其余结构。这解释了为什么 bootstrap 期 `systable_beginscan` 可以依赖 `IgnoreSystemIndexes` 退回 heap scan 而不影响正确性，以及为什么正常期必须严格遵守「写堆 + 同步索引」两件事。

## 一次操作里数据怎么变



以「运行中的数据库插入一行到 `pg_class`（比如 CREATE TABLE）」为例，看数据如何一步步变化。

起初，调用方已经分配好了 OID（通过 `GetNewOidWithIndex`：`GetNewObjectId()` 取一个新号 → 用 `pg_class` 的 OID 索引在 `SnapshotAny` 下查是否已存在 → 不存在就采用，存在就重试）。接着构造一个 `pg_class` 行：这又是一个 `HeapTuple`，各列按 `Form_pg_class` 填好值（`relname` 是名字、`relnamespace` 是命名空间 OID、`relkind` 是 `RELKIND_RELATION`、`relfilenumber` 是新分配的关系文件号……）。

然后调用 `CatalogTupleInsert(pg_class, tup)`。第一步它（在断言构建下）检查目录约束 —— 最主要的检查是 `Oid` 列必须非空、且目录行必须满足该目录的 CHECK 约束。第二步 `CatalogOpenIndexes` 打开 `pg_class` 的全部目录索引（`pg_class_oid_index`、`pg_class_relname_nsp_index` 等），并建好一个「索引状态」。第三步 `simple_heap_insert` 把元组放进 `pg_class` 的堆里（会做事务标记、写 WAL、分配页空间）。第四步 `CatalogIndexInsert` 对每一个打开的索引，按索引定义取出对应的列值，构造 `IndexTuple`，调用 `index_insert` 把索引项插进 B 树（或其他索引 AM）。最后关闭索引状态。

这样，`pg_class` 堆里多了一行，它的各索引也一致地多了一项。后续的 `pg_attribute` 行、`pg_type` 行同理。缓存（syscache/relcache）此刻可能仍持有旧版本 —— 它们通过事务提交时发出的缓存失效消息来作废，这属于缓存失效机制，而不是本页的目录写入路径。

如果把视角换成 bootstrap 阶段，这条路径完全不同：`postgres --boot` 读 BKI 脚本，对 `pg_class` 的一行是 `INSERT` 语句，此时没有索引查重、没有 `CatalogTupleInsert`，而是 `boot_openrel` 打开关系（把各列的 `atttypid`/`attlen`/`attbyval` 等固定字段抄入 `attrtypes`）后用 `gettype` 等解码文本值，直接堆插入。表本身（`pg_class` 的堆）也是在这同一个事务里由 BKI 的 `CREATE` 语句通过 `heap_create_with_catalog` 一类底层例程建立的 —— 也就是说，引导期创建 `pg_class` 时只有极少量的结构可依赖，建立顺序由 BKI 脚本明确规定。引导结束、事务提交后，`RelationMapFinishBootstrap` 写出初始的 relmap，第一次正常启动再补齐索引、视图等。

另外，整个写入过程中，堆插入与索引插入是先后两步而非一个原子动作：如果在这一步之间出错，语句所在的事务会回滚，堆里的行与索引里的项一起被清理（或者留在页上但标记为不可见）。对目录来说这一点尤其重要：缓存失效消息是在事务提交时发出的，所以别的后端不会在提交前看到「堆里有行、索引里没有」的中间状态。此外，写入目录时还要考虑约束：例如 `pg_attribute` 上有关于列号的约束、`pg_class` 上关于关系种类的约束；这些检查在写入路径上执行，违反即报错。

## 边界与常见误解



- **误解：系统目录用的是另一种存储引擎。** 系统目录就是 heap relation，使用同样的堆页、元组、缓冲区、WAL 与扫描代码；区别只在硬编码的 OID 约定、引导阶段和必须同步索引的写入包装。
- **误解：`IsCatalogRelation` 内部会查 `pg_class`。** 它只做 `relid < FirstUnpinnedObjectId` 的比较，不访问任何目录，因此可在 relcache 构建、syscache 填充等极早或递归敏感的路径上安全调用。
- **误解：bootstrap 期 OID 直接分配是因为 `IgnoreSystemIndexes = true`。** 两者相关但不同：`IgnoreSystemIndexes` 让系统索引扫描退回 heap scan；`GetNewOidWithIndex` 直接分配则是独立依据 `IsBootstrapProcessingMode()` 分支的。
- **误解：目录索引什么都能建。** 目录索引不支持部分索引、表达式索引、排他约束和延迟唯一性，因此 `CatalogIndexInsert` 可以不走 EState、直接按索引定义的列取 Datum。
- **误解：引导完成后目录结构就齐了。** BKI 建立初始表与索引，第一次正常启动还会补齐/验证其余结构（如 relmap 文件由 `RelationMapFinishBootstrap` 写出）。
- **误解：引导期的 `INSERT` 与运行期的 `CatalogTupleInsert` 等价。** 引导期没有可用的目录索引与快照/事务机制，走的是 BKI 解释器直接写堆；运行期才走 `CatalogTuple*` 的索引同步路径。理解两者不同，才能解释为什么引导期 OID 可直接分配、为什么目录索引可以稍后再建。
- **边界**：目录索引的「构造」与「查重」在正常期；`IgnoreSystemIndexes` 只影响系统索引是否被用来做扫描，它与目录是否可见、目录行语义无关。

最后一点边界是「目录」与「系统表」这两个说法并不完全等同：`IsCatalogRelation` 只认 OID 边界以下、由 bootstrap 创建的目录集合；用户表的 TOAST 表、索引等虽然也是系统内部管理的关系，但在判断里通过 `IsSystemRelation` 这类更宽的谓词处理。

理解了这三层（存储靠 heap、约定靠 OID 与脚本、语义靠各自子系统），再看后面几页的 syscache 与 relcache，就不会把它们和「目录的存储」混淆：那两页讲的是怎样把频繁读取的目录行缓存在内存里、以及元数据变化时怎样作废缓存，而不是目录行本身怎样落盘。

## 关键取舍

- 源码事实：系统目录用与用户表相同的 heap 存储，靠 pinned OID 区间做硬编码分类（`IsCatalogRelation` 判 `relid < FirstUnpinnedObjectId`）。架构推论：选择“同一套存储 + 约定”而非独立的目录存储引擎，换来目录与普通表共用缓冲、WAL、元组与扫描代码；代价是分类知识散落在若干硬编码函数中，新增目录或改变边界要同步多处。
- 源码事实：`IgnoreSystemIndexes` 在 bootstrap 置真，`systable_beginscan` 因此不打开系统索引；`GetNewOidWithIndex` 则因 bootstrap mode 单独直接调用 `GetNewObjectId()`，不是因该 GUC/标志造成。BKI 初始化脚本为目录初始对象提供定义与 OID。架构推论：引导期既允许在系统索引不参与扫描时继续进行目录访问，也避免依赖索引进行 OID 查重；若把两条分支混为因果，会误以为关闭系统索引本身决定 OID 策略。
- 源码事实：`CatalogTupleInsert` 每次都 `CatalogOpenIndexes`/`CatalogCloseIndexes`，并为此单独提供 `CatalogTupleInsertWithInfo` 与 multi-insert 变体。架构推论：单行便利接口把“heap 插入 + 索引维护”封装成不可分割的一步，避免调用者漏更新索引；代价是批量插入要学会改用带状态的变体，否则索引信息构建开销按行重复。
- 源码事实：`GetNewOidWithIndex` 用 `SnapshotAny` 而非普通 MVCC snapshot 查重，并在 bootstrap 下不查重。架构推论：接受“理论上的 OID 环回竞态”以换取一次扫描即可看全所有行；改用需提交才能结束竞态的快照会把风险推得更高，源码注释明确点出这一点。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/catalog/catalog.c` | `IsCatalogRelation` | 以 pinned OID 上界判定关系是否属于 bootstrap 创建的系统目录集合，全程不访问目录，供极早路径安全使用。 |
| `src/backend/catalog/catalog.c` | `GetNewOidWithIndex` | 正常模式下用目录索引查重分配 OID，bootstrap 模式下退化为直接分配。 |
| `src/backend/bootstrap/bootstrap.c` | `BootstrapModeMain` | 引导进程主流程：切换 bootstrap mode、置 `IgnoreSystemIndexes` 使系统目录扫描避开索引、跑 BKI 脚本并提交。 |
| `src/backend/bootstrap/bootstrap.c` | `boot_openrel` | 处理 BKI `OPEN`，从已打开关系的 TupleDesc 抽出属性定义供后续行插入使用。 |
| `src/backend/catalog/indexing.c` | `CatalogTupleInsert` | 目录单行写入的合成入口：约束检查、heap 插入与逐索引项插入。 |

- `src/backend/catalog/catalog.c`：`IsCatalogRelation`、`IsPinnedObject`、`IsSystemRelation`、`GetNewOidWithIndex`、`GetNewOidWithIndex` 用的 `GetNewObjectId`。
- `src/backend/bootstrap/bootstrap.c`：`BootstrapModeMain`、`boot_openrel`、`populate_typ_list`、`gettype`。
- `src/backend/bootstrap/bootparse.y` 与 `bootscanner.l`：BKI 的语法与词法（`INSERT`、`OPEN`、`DEFINEATTR` 等）。
- `src/backend/catalog/indexing.c`：`CatalogTupleInsert`、`CatalogTupleUpdate`、`CatalogTupleDelete`、`CatalogOpenIndexes`、`CatalogIndexInsert`。
- `src/include/access/transam.h`：`FirstUnpinnedObjectId` 等 OID 边界常量。

## 与主核 / AI 的关系


主核的对象与模态元数据没有 PostgreSQL 这样“目录本身就是 heap 表 + pinned OID 约定 + BKI 引导脚本”的结构。可借鉴的是把引导期的受限写入路径与正常运行期路径显式分开；不要把 `IsCatalogRelation` 的 OID 区间判定当作主核的类型/对象分类依据。

在 PostgreSQL 里，元数据（表、列、类型、权限…）不是放在独立的「数据字典文件」里的，而是用和用户数据一样的堆表保存 —— 这一点和很多自研数据库用专门的内存/磁盘结构存元数据形成对比。对学习自研内核的读者来说，这篇也提供了「引导数据」的思路：在没有任何目录可查的时候，必须有一份代码里写死的初始数据（这里是 BKI 脚本）与硬编码的约定（pinned OID 边界），系统才能从空目录启动到能读目录的状态。

## 参考


- [PostgreSQL 文档：系统目录](https://www.postgresql.org/docs/current/catalogs.html) —— 说明系统目录表与用户表同构的关系。
- [PostgreSQL 文档：initdb](https://www.postgresql.org/docs/current/app-initdb.html) —— 说明数据库簇初始化与引导文件的作用。
- [PostgreSQL 官方源码：bootstrap 主流程](https://github.com/postgres/postgres/blob/master/src/backend/bootstrap/bootstrap.c) —— 支撑引导模式切换与 BKI 处理顺序。

- [PostgreSQL 源码：catalog.c](https://github.com/postgres/postgres/blob/master/src/backend/catalog/catalog.c)
- [PostgreSQL 文档：系统目录](https://www.postgresql.org/docs/current/catalogs.html)
- [PostgreSQL 文档：initdb](https://www.postgresql.org/docs/current/app-initdb.html)

