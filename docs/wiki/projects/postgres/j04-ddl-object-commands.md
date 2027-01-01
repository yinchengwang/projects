---
project: postgres
feature: ddl-object-commands
page_type: feature
schema_version: 2
refs:
  - path: src/backend/commands/tablecmds.c
    symbols: [DefineRelation, ATController]
  - path: src/backend/commands/indexcmds.c
    symbols: [DefineIndex]
  - path: src/backend/commands/typecmds.c
    symbols: [DefineType]
---

# 对象 DDL 命令域

<figure class="wiki-viz" data-viz="postgres-j04-ddl-object-commands" data-kind="flow-chart" data-title="对象 DDL 命令域"></figure>

## 一句话职责


对象 DDL 命令域把「创建一个数据库对象」落到系统目录上：分配 OID、写入 `pg_class`/`pg_attribute`/`pg_type` 等目录元组、登记依赖与权限，并在语义要求时重写底层存储。

讲对象 DDL 命令域（DefineRelation、ATController、DefineIndex、DefineType 等）如何在一个事务内创建/修改系统目录项、登记依赖并返回 ObjectAddress。

## 先讲个场景


在 SQL 里执行 `CREATE TABLE t (id int PRIMARY KEY)`，表面上看只是创建了一张表；但在 PostgreSQL 内部，这条命令要做的事远不止「往 `pg_class` 里插一行」：它要在目标命名空间中占一个名字（还要校验权限）、分配一个 OID、写 `pg_class` 描述这个关系、写 `pg_attribute` 描述它的列、为它的行类型创建 `pg_type` 条目、可能还要写继承关系（`pg_inherits`）、默认值、约束、索引（主键）、依赖记录……这些**系统目录的改动**就是「对象 DDL 命令域」的范围。

这一域有几个共同特征。第一，所有改动都在**当前事务内**完成：如果命令失败，目录里的这些行都会随事务回滚；而一旦命令成功，同事务内的后续步骤要靠 `CommandCounterIncrement` 才能看到这些新行。第二，很多命令是「**一次性把对象写进目录**」：`DefineRelation` 会用一次 `heap_create_with_catalog` 调用同时落入 `pg_class`、`pg_attribute` 和对应的 `pg_type`。第三，它们遵循共同的约定：解析命名空间并检查权限、创建目录项、登记依赖、设置属主/权限/选项、推进命令计数器，并返回一个 `ObjectAddress` 标识这个新对象 —— 这个返回的对象地址随后被事件触发器、依赖系统、权限系统共用。

本页讲这一域：`DefineRelation`（表/视图/分区表）、`ATController`（ALTER TABLE 的三阶段）、`DefineIndex`（含并发建索引）、`DefineType`（含 shell type）等。语法解析与重写、ACL 判定算法、依赖图的遍历与级联删除、各索引访问方法内部的算法、WAL 的屏障语义，都不在本页。

## 数据结构长什么样



### `ObjectAddress`：对象标识的通用形式

`ObjectAddress` 只有三个字段：`classId`（对象所属系统目录的 OID，用来区分对象类别：`RelationRelationId` 表示关系、`ProcedureRelationId` 表示函数、`TypeRelationId` 表示类型…）、`objectId`（对象本身的 OID）、`objectSubId`（子对象号：0 表示对象本身，非 0 表示它的一列等）。`DefineRelation` 返回的是 `ObjectAddressSet(address, RelationRelationId, relationId)`。这个简单的三元组被广泛复用：登记依赖时（depender 与被依赖者都是它）、事件触发器收集命令对象时、`DROP` 时都是它。理解「DDL 命令的产物就是一个 ObjectAddress」很重要。

### `AlteredTableInfo`：ALTER TABLE 的工作单元

`ATController` 的 Phase 1 会建立一个「工作队列」`wqueue`，它的元素是 `AlteredTableInfo`（每个被改的表一个）：`relid`（表 OID）、`relkind`、`oldDesc`（改动前的 `TupleDesc`）、`newDesc`（改动后的）、`subcmds[AT_NUM_PASSES]`（每个 pass 要执行的子命令列表）、`constraints`（要重建的约束）、`rewrite`（是否需要重写整表）、`chgPersistence`、`partition_constraint`、`locks` 等。这个结构把「要做的改动」按表、按 pass 组织起来，后续 Phase 2/3 就遍历它来执行。

### `heap_create_with_catalog` 的参数与 `Relation` 的诞生

`heap_create_with_catalog` 是「建表落目录」的核心调用，它的参数大致说明了「一张表在目录里需要哪些信息」：`relname`（名字）、`relnamespace`（命名空间 OID）、`reltupdesc`（列的 `TupleDesc`）、`relkind`（表种类）、`relpersistence`（永久/非日志/临时）、`relam`（表访问方法 OID，堆表默认）、`relfilenumber`/`reltablespace`（物理位置，若为 0 表示新建）、`ownerid`、`oldrangetype`（是否为了分区/继承的旧行类型）、`oncommit`（临时表的 ON COMMIT 行为）、`reloptions`（表选项）、`passing_constraints`（解析好的 CHECK 约束列表）等。它在内部会创建 `pg_class` 行、用 `AddNewAttributeTuples` 创建 `pg_attribute` 行、用 `AddNewRelationType` 创建该表对应的复合类型（`pg_type`）及其数组类型、并登记「表 → 类型」等依赖。

### `AlteredTableInfo` 与 `AlterTablePass`

`AlteredTableInfo` 是 ALTER TABLE 的工作单元（每个表一个），其中有 `relid`、`relkind`、`oldDesc`、`newDesc`、`subcmds[AT_NUM_PASSES]`（`AlterTableCmd` 列表数组，按 pass 分）、`constraints`/`fkconstraints`（要重建的约束）、`rewrite`（是否重写整表，以及重写的原因）、`chgPersistence`（持久性是否要改）、`partition_constraint`、`verify_new_notnull`、`resetexprs`（要清除的默认表达式）等。`AlterTablePass` 枚举（如 `AT_PASS_OLD_INDEX`、`AT_PASS_OLD_CONSTR`、`AT_PASS_COL_ATTRS`、`AT_PASS_ADD_COL`、`AT_PASS_ADD_INDEXCONSTR`、`AT_PASS_ADD_INDEX`、`AT_PASS_ADD_CONSTR`、`AT_PASS_MISC`…）规定了同一张表内各类子命令的执行顺序，而「某张表某类子命令要传播到另一张表」就通过把该子命令放到目标表相应 pass 来实现。

### 一个更具体的结构：`CreateStmt` 与 `ColumnDef`

经过解析、分析后的 `CREATE TABLE` 语句在 `utilityStmt` 里是一个 `CreateStmt`（或者扩展后的 `IndexStmt`、`CreateForeignTableStmt` 等）：它包含 `relation`（一个 `RangeVar`：schema 名、表名）、`tableElts`（列定义与约束的列表）、`inhRelations`（要继承的父表）、`partbound`/`partspec`（分区边界/分区键）、`ofTypename`（`CREATE TABLE ... OF type`）、`options`（reloptions）、`oncommit`（ON COMMIT 行为）、`tablespacename`、`if_not_exists` 等。列表里的每一项可能是 `ColumnDef`（列名、类型名、默认表达式、约束、collation、生成表达式等）或 `Constraint`（CHECK、PRIMARY KEY、UNIQUE、FOREIGN KEY、EXCLUSION 等）。在 `DefineRelation` 里，这些会被转化成列的 `TupleDesc`、cooked 约束与默认值表达式。分析阶段（`transformCreateStmt`）还会把 `LIKE` 子句展开、把内联的约束翻成单独条目、为可能的主键/唯一约束生成索引定义等。`DefineRelation` 拿到的是已经过这份变换的 `CreateStmt`。

## 机制是什么


这一域覆盖的是**目录状态变更**，不是 SQL 语法解析，也不是执行器计划执行：解析与语义分析在解析阶段完成，语句如何被分派到本域由 utility 分派层负责（见 j03）。本域内部按对象种类分成若干族：表/视图/外表/分区表走 `DefineRelation`，索引走 `DefineIndex`，类型（base type、domain、enum、range、composite）走 `DefineType`；函数、序列各有自己的命令文件，但共享同一套约定——建目录项、记依赖、赋权限、推进命令计数器、返回 `ObjectAddress`。

共同的形状是「先在事务内拿到命名空间与权限，再一次性把对象写进目录」。「一次性」体现在 `DefineRelation` 用单个 `heap_create_with_catalog` 调用同时落 `pg_class`、`pg_attribute`、复合类型的 `pg_type`；「事务内」意味着所有目录变更都随当前事务回滚，跨事务可见性靠命令计数器推进。

本域**不负责**：语句的语法与重写、权限判定算法本身（ACL 判定在 G 组）、依赖图遍历与级联删除（目录依赖页）、索引访问方法内部的算法实现（B-tree/GIN 等在 D 组）、以及 WAL 屏障语义。它向这些机制提供的是「对象已存在且已登记依赖」这一前提。

把这一域看成一个总体流程：一条 DDL 命令（已经被 utility 层分派到对应函数）主要做五件事。**第一**，解析目标命名空间并检查权限（`RangeVarGetAndCheckCreationNamespace` 之类），可能还要锁住命名空间或父表。**第二**，构造这个对象在系统目录里的表示：一个 `TupleDesc`、若干属性、reloptions、默认值等。**第三**，调用「落目录」的核心函数（`heap_create_with_catalog`、`index_create`、`TypeCreate` 等），把对象写进 `pg_class`、`pg_attribute`、`pg_type`、`pg_index`、`pg_proc` 等目录并分配 OID；在需要的地方登记依赖（`recordDependencyOn` 写到 `pg_depend`）。**第四**，处理附带的语义：继承、分区、约束、索引、触发器的克隆、属主与权限。**第五**，`CommandCounterIncrement` 让本事务后续步骤可见，并返回一个 `ObjectAddress`。不同的命令差异在于：对象种类不同、需要的锁不同、是否有「多阶段/多 pass」的需要（ALTER TABLE）、是否有特殊的分步（shell type、并发建索引）。

## 怎么实现的


1. `DefineRelation` 先做参数一致性检查：`ON COMMIT` 只允许临时表；带分区规格时 relkind 被改成 `RELKIND_PARTITIONED_TABLE`；分区表不能是 unlogged。接着用 `RangeVarGetAndCheckCreationNamespace` 解析目标命名空间、校验 `CREATE` 权限并把命名空间锁住；在 security-restricted 操作中禁止建临时表，避免不可信临时表出现在 `pg_temp` 的搜索路径前面。
2. 父表加锁模式按语义分流：普通继承用 `ShareUpdateExclusiveLock`，源码注释说明原因是两个后端同时给一个尚无子表的父表加子表时都会去改父表的 `relhassubclass`，会撞上 "tuple concurrently updated"，该锁同时挡住并发的 `ANALYZE`；分区 attach 则用 `AccessExclusiveLock`，因为父表的 partition descriptor 会被改。
3. 表空间先按显式指定 → 分区继承父表 → 默认值的顺序解析，非默认表空间要过 `ACL_CREATE`，且任何用户关系都不允许放进 `pg_global`。
4. 核心落盘是 `heap_create_with_catalog`：把 `TupleDesc`、cooked defaults、继承来的 CHECK 约束、relkind、persistence、oncommit、reloptions、ownerId 一次性交给它，由它写 `pg_class`、`pg_attribute` 以及复合类型的 `pg_type`。随后立刻 `CommandCounterIncrement()`，让新元组对自己可见到可以 `relation_open` 的程度。
5. `DefineRelation` 接着 `relation_open(relationId, AccessExclusiveLock)`。源码注释明确说这不是为了挡住别的后端（新关系提交前别人看不见），而是为了让锁管理器不报死锁风险。列默认值与生成表达式必须推迟到这一步才做 parse 变换，因为 `transformExpr` 需要一个已存在的 relation 才能构造命名空间上下文；分区边界同理要先 `transformPartitionSpec` 再 `ComputePartitionAttrs`/`StorePartitionKey`。
6. 继承关系由 `StoreCatalogInheritance` 写 `pg_inherits` 并对父子登记 `DEPENDENCY_NORMAL` 依赖；建分区时还要克隆父表的索引、行级触发器与外键（`CloneRowTriggersToPartition`、`CloneForeignKeyConstraints`），源码说明顺序原因——`DefineIndex` 需要父表的分区键已经落库。
7. `DefineRelation` 返回 `ObjectAddressSet(address, RelationRelationId, relationId)`；`ObjectAddress` 只有 `classId`/`objectId`/`objectSubId` 三个字段，正是 event trigger、依赖登记与权限改写共用的对象标识形式。
8. `ATController` 是 ALTER TABLE 的三段骨架：Phase 1 用 `ATPrepCmd` 做权限、relkind 检查与向子表的递归，生成工作队列 `wqueue`（元素是 `AlteredTableInfo`，含 `relid`/`relkind`/`oldDesc`/`subcmds[AT_NUM_PASSES]`/`rewrite`/`chgPersistence` 等字段）；Phase 1 结束时 `relation_close(rel, NoLock)` 关闭关系但保留锁到提交；Phase 2 的 `ATRewriteCatalogs` 按 `AlterTablePass` 分趟逐表执行 `ATExecCmd`；Phase 3 的 `ATRewriteTables` 在 `tab->rewrite > 0` 时建临时关系拷数据。
9. `DefineIndex` 的入口动作是建立 GUC 嵌套层并 `RestrictSearchPath()`，索引函数被限制在受控搜索路径下求值；`index_create` 落 `pg_class`/`pg_index` 与对列类型的依赖后，用 `AtEOXact_GUC(false, root_save_nestlevel)` 回滚索引函数造成的 GUC 变更。并发建索引被拆成多事务：建出 `indisvalid=false` 的索引并提交、`WaitForLockers` 等到没有事务还持有旧索引列表、`index_concurrently_build` 用新快照灌数据、`validate_index` 补齐并发期间漏掉的元组，最后才把索引标为有效。
10. `DefineType` 先要求 base type 的创建者是 superuser，再用 `QualifiedNameGetCreationNamespace` 解析名字；若同名类型已存在且是自动生成的数组类型，先把它改名腾地方，否则报重复。参数列表为空的 `CREATE TYPE` 只建一个 shell type（`TypeShellMake`）并立刻返回，因为 I/O 函数必须先于完整类型存在；带参数时要求 shell type 已存在。最后由 `TypeCreate` 完成真正的类型与数组类型创建，`TypeCreate` 内部负责 `GenerateTypeDependencies` 登记类型依赖。

实现中几个值得注意的点。**锁的模式**：建表时对父表加 `ShareUpdateExclusiveLock`（普通继承）或 `AccessExclusiveLock`（分区 attach），源码注释解释了并发改 `relhassubclass` 会撞 `tuple concurrently updated`。**把可见性拆分**：`heap_create_with_catalog` 之后立刻 `CommandCounterIncrement` 是为了让新元组对同事务可见（以便 `relation_open`），而跨事务的可见性要等提交。**默认值/分区表达式延迟变换**：`transformExpr` 需要已有关系的命名空间上下文，所以必须等关系打开后才做；分区边界也是。**`ATController` 的三个阶段与 `AlterTablePass`**：Phase 1 收集工作队列（并递归子表）、Phase 2 逐 pass 执行、Phase 3 重写表。源码注释里说明了 pass 存在的原因（跨表传播）。**`DefineIndex` 的搜索路径限制**：建索引时会调用索引函数（如比较函数）来灌数据，这些函数在受控的 `search_path` 下求值，以免受用户设置影响；结束后 `AtEOXact_GUC` 回滚在索引函数里误改的 GUC。**并发建索引的多事务流程**：`indisvalid=false` 先提交、`WaitForLockers`、`index_concurrently_build`、`validate_index`、标有效。

## 一次操作里数据怎么变


以 `CREATE TABLE t (id int PRIMARY KEY)` 的目录变化为主线。

`DefineRelation` 开始时先做参数检查与命名空间解析：`RangeVarGetAndCheckCreationNamespace` 作用在目标 schema 上，检查当前用户是否有 `CREATE` 权限、把该命名空间锁住（`AccessExclusiveLock` 或 `RowExclusiveLock` 视情况），并返回命名空间 OID。接着处理表空间、表选项、列定义等。

然后调用 `heap_create_with_catalog`：它接收一个 `TupleDesc`（已经由列的列表构造好）、relkind（普通表）、relpersistence（永久）、ownerId、表空间、reloptions，以及 `cooked constraints`（解析好的 CHECK 约束）等。这个函数一口气把表在目录里「造」出来：分配 OID（还会分配 `reltype` 的 OID）、写 `pg_class` 行（包含 `relnamespace`、`relname`、`reltype`、`relam`、`relfilenumber` 等）、写 `pg_attribute` 的每一列、为这个表的行类型写 `pg_type` 行、登记这些目录行的依赖（例如表的复合类型依赖表本身）——然后返回 OID。

`DefineRelation` 此时已经拿到了 `relationId`，但还要做几件事。它 `relation_open(relationId, AccessExclusiveLock)` 打开刚建的关系：这一步（在注释里说明）并不是为了挡住别的后端（新关系在提交前对别人不可见），而是为了让锁管理器知道这个关系上持有的锁，避免死锁检测时的误报。然后它才做列默认值与生成表达式的 parse 变换（`transformExpr` 需要 `relation_open` 后的关系，因为表达式里可能引用本表的列）、分区边界的处理后，写继承（`StoreCatalogInheritance` 写 `pg_inherits`、登记 `DEPENDENCY_NORMAL` 依赖）、把父表的索引/触发器/外键克隆给分区（如果是分区表）。最后它执行 `CommandCounterIncrement()`，让这些新行对同一事务的后续操作可见（后续才能 `relation_open`、建索引等），并返回 `ObjectAddress`。

紧接着（仍在同一条 `CREATE TABLE` 命令里）主键约束被处理：创建索引（`DefineIndex`）、为该约束写 `pg_constraint` 行、登记依赖等。事件触发器会把这一个命令的对象收集起来，供 `ddl_command_end` 阶段使用。全部完成后，`exec_simple_query` 结束该语句的命令事务：如果不在显式事务块里，就提交 —— 此时其他后端才可能看见这张新表。

### 并发建索引的中间状态

`CREATE INDEX CONCURRENTLY` 会在 `pg_index` 里留下 `indisvalid=false` 的中间状态：普通查询的规划器不会使用这种索引（但 `pg_index.indisvalid` 为假的索引仍会维护数据 —— 对写入有一些额外开销）。流程分多事务：第一个事务里 `index_create` 建出索引并把它设为无效后提交；第二个事务 `WaitForOldestXminIsSeeen`/`WaitForLockers` 等待所有可能还持有「旧索引列表」的快照的事务结束；随后 `index_concurrently_build` 扫描表灌入索引项；`validate_index` 再扫一遍表的当前快照，把在灌数据期间插入/更新的行补齐；最后把 `indisvalid` 改为真。这一路径要求索引必须支持 `aminsert` 与并发构建（`ambuild` 的相应支持），且不能用于表达式/部分索引之外的某些特殊情况（视版本而定）。

## 边界与常见误解


- **误解：`CREATE TABLE` 只是往 `pg_class` 插一行。** 它还要写 `pg_attribute`、`pg_type`（行类型）、`pg_inherits`（如有继承）、约束、索引、依赖等；而且在 `heap_create_with_catalog` 之后还要打开关系做默认值等表达式的 parse 变换。
- **误解：`ALTER TABLE` 是一条命令只做一件事。** `ATController` 把它拆成多阶段：准备（生成 `AlteredTableInfo` 工作队列，递归子表并保留锁）、目录改写（按 pass 逐表执行子命令）、必要时整表重写（建临时关系拷数据、删旧、改名）。分 pass 是为了处理跨表的依赖传播（比如外键在主键列类型改变之后才重建）。
- **误解：`CREATE INDEX CONCURRENTLY` 跟普通建索引一样在一个事务里完成。** 它被拆成多个事务：先建一个 `indisvalid=false` 的索引并提交、等到不再有事务持有旧索引列表、用新快照灌数据、`validate_index` 补齐并发期间的漏项，最后把索引标为有效。
- **误解：`CREATE TYPE` 一次就能建好一个完整类型。** 当这个类型的 I/O 函数还没建出来时，第一次 `CREATE TYPE` 只创建一个 shell type 占位（`TypeShellMake`），之后再补 I/O 函数并最终用 `TypeCreate` 完成。`DefineType` 也要求 base type 的创建者是超级用户。
- **误解：建新表时锁父表是为了挡住别人看见新表。** 新表在提交前对别人不可见，锁父表是为了防止并发更新 `relhassubclass` 等字段与锁顺序问题。
- **边界**：本页只讲这些 DDL 命令怎么改目录。语法解析与重写、ACL 判定算法、依赖图遍历与级联删除、索引 AM 的内部算法、WAL 的屏障语义都不在本页。

## 关键取舍


- 源码事实：`ATController` 把 ALTER TABLE 拆成准备、目录改写、整表重写三段，`ATRewriteCatalogs` 又按 pass 分趟处理多张表，注释写明原因是「ALTER TYPE 作用在某张表外键所引用的主键上时，必须把重建该外键的工作派发到另一张表，而工作只能传播到后面的 pass」。架构推论：把跨表传播编码进 pass 序号，换取子命令执行顺序与依赖一致；替代方案（一次性顺序执行所有子命令）会让外键在主键列类型已经改变之后才被重建，约束表达式与列类型失配。
- 源码事实：`ATPrepCmd` 里对每张表都执行 `cmd = copyObject(cmd)`，注释解释为不同子表需要不同的 parse 变换（例如同一列在不同子表里列号不同）。架构推论：用一次树拷贝换取每张子表的命令树可独立改写；不拷贝的话，同一棵命令树在递归过程中被就地改写，会让兄弟子表拿到错误的列号。
- 源码事实：`DefineRelation` 在建完目录后仍用 `AccessExclusiveLock` 打开新关系，注释说这不是必需、只是为了「不让锁管理器抱怨死锁风险」。架构推论：放弃省掉一次加锁，换取锁管理器不做保守的顺序推断；这属于纯粹为工具链让路的成本。
- 源码事实：`DefineIndex` 对临时表强制关闭并发模式，判断条件是 `get_rel_persistence(tableId) != RELPERSISTENCE_TEMP`，注释给出的理由是别的后端访问不到临时关系，加更强的锁没有坏处，且非并发 DROP 更高效。架构推论：这是一条显式的退化路径，caller 就是 `DefineIndex` 自己（在 `src/backend/commands/indexcmds.c` 中调用 `get_rel_persistence`）；替代方案（对临时表也走三阶段并发流程）会白白承担两次 `WaitForLockers` 与多次事务提交。
- 源码事实：`DefineType` 遇到无法识别的类型属性时只发 `WARNING` 而不是报错，注释写明是「出于历史向后兼容」。架构推论：放弃严格拒绝未知属性，换取旧脚本与旧 dump 的可恢复性；替代方案（升级为 ERROR）会让包含已废弃属性的历史备份无法恢复。
- 源码事实：`DefineIndex` 用 `NewGUCNestLevel()` + `AtEOXact_GUC(false, root_save_nestlevel)` 把索引函数造成的 GUC 变更整段回滚，注释强调这对 `search_path` 这类影响行为的 GUC 是必需的。架构推论：放弃「索引表达式函数可以改变会话配置」，换取表达式索引求值环境的确定性；不隔离的话，同一会话里先后创建的两个表达式索引可能用不同的搜索路径解析同名对象。
- 源码事实：`DefineType` 对 base type 要求 superuser，注释给出的理由是错误的类型定义有太多破坏系统的方式（表示参数与 C 代码预期不符），且实际上创建 I/O 函数本身也需要 superuser 权限。架构推论：把风险判断前置成权限门槛，代价是普通用户无法定义 base type。

- **源码事实：`ATController` 把 ALTER TABLE 拆成准备、目录改写、整表重写三段，`ATRewriteCatalogs` 又按 pass 分趟处理多张表，注释写明原因是「ALTER TYPE 作用在某张表外键所引用的主键上时，必须把重建该外键的工作派发到另一张表，而工作只能传播到后面的 pass」。**架构推论：**把跨表传播编码进 pass 序号，换取子命令执行顺序与依赖一致；替代方案（一次性顺序执行所有子命令）会让外键在主键列类型改变之后才被重建，约束表达式与列类型失配。
- **源码事实：`DefineRelation` 对父表加锁的用途被注释明确为「避免 tuple concurrently updated 与死锁风险」，而不是阻止别人看到新表。**架构推论：**新表提交前本来就不可见，但父表的 `relhassubclass` 等共享字段会被并发修改，锁是必需的；选 `ShareUpdateExclusiveLock` 而非 `AccessExclusiveLock` 还能少挡一些并发（如 ANALYZE）。
- **源码事实：`CREATE INDEX CONCURRENTLY` 拆成多个事务、先建无效索引再灌数据补漏最后标有效。**架构推论：**用「暂时无效」的可见状态换取不阻塞写入；代价是流程复杂，中途失败可能留下无效索引需要清理。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/commands/tablecmds.c` | `DefineRelation` | CREATE TABLE 主流程：命名空间与权限检查、父表加锁、表空间选择、`heap_create_with_catalog` 落目录、延迟做默认值与分区边界的 parse 变换、写继承关系、克隆分区索引与触发器，最后返回 `ObjectAddress`。 |
| `src/backend/commands/tablecmds.c` | `ATController` | ALTER TABLE 三段骨架：Phase 1 准备并生成工作队列、Phase 2 按 pass 改写目录、Phase 3 按需重写整表；Phase 1 结束时关关系留锁。 |
| `src/backend/commands/indexcmds.c` | `DefineIndex` | CREATE INDEX 主流程：受控搜索路径与 GUC 嵌套层、临时表强制非并发、`index_create` 落目录与依赖、回滚索引函数的 GUC 变更、分区表递归建索引、并发建索引的多事务三阶段。 |
| `src/backend/commands/typecmds.c` | `DefineType` | CREATE TYPE 主流程：superuser 门槛、命名空间解析、同名类型与自动数组类型的冲突处理、shell type 的建/查两条路径、类型属性解析（未知属性仅告警）、`TypeCreate` 落类型与数组类型并由其登记类型依赖。 |

- `src/backend/commands/tablecmds.c`：`DefineRelation`、`ATController`、`ATPrepCmd`、`ATRewrites`、`ATRewriteTables`、`StoreCatalogInheritance`、`CloneRowTriggersToPartition`。
- `src/backend/commands/indexcmds.c`：`DefineIndex`、`index_create`、`index_concurrently_build`、`validate_index`。
- `src/backend/commands/typecmds.c`：`DefineType`、`TypeShellMake`、`TypeCreate`。
- `src/backend/catalog/heap.c`：`heap_create_with_catalog`。
- `src/include/catalog/objectaddress.h`：`ObjectAddress`。

## 与主核 / AI 的关系


主核 `engine/db` 的目录层没有 PostgreSQL 这套「三段式 ALTER + 依赖登记 + OID 空间」结构：`catalog_create_table` 是一次性写 `sys_table` 行与逐列 `sys_column` 行并建空堆，只接受列定义清单，没有 ALTER 的分趟与整表重写，也没有 `pg_depend` 式的对象依赖。可借鉴的是 `DefineRelation` 里「原始 parse 树必须等到对象已存在才能做语义变换」这条次序约束，以及 `ATController` 把「准备—改目录—重写物理」切成三段以容纳跨对象传播的做法；不要把 PostgreSQL 的 `ObjectAddress`、pass 序号或 shell type 两步走当作主核已有的目录语义。

对象 DDL 命令域展示了「元数据即数据」的实践：表的定义、列、索引、约束、依赖关系全都是系统目录里的行，用普通的事务性写入来维护。它的好处是目录变更也享受事务的回滚、WAL 与 MVCC 可见性语义；代价是每个 DDL 命令都要处理大量目录表之间的协同（一次性写好、登记依赖、更新统计/缓存失效），以及一些特殊情况（并发建索引、shell type、ALTER TABLE 的多阶段）。对自研内核的启发是：把元数据也当作表来改，用事务包住；把「对象标识」（类似 `ObjectAddress`）作为依赖、权限、触发器等系统共用的一等结构。

## 参考


- [PostgreSQL 文档：CREATE TABLE](https://www.postgresql.org/docs/current/sql-createtable.html) —— 说明 CREATE TABLE 的对象级语义与参数面，与 `DefineRelation` 的输入相对应。
- [PostgreSQL 文档：ALTER TABLE](https://www.postgresql.org/docs/current/sql-altertable.html) —— 说明 ALTER TABLE 的子命令集合，与 `ATController` 的分派面相对应。
- [PostgreSQL 官方源码：表命令实现](https://github.com/postgres/postgres/blob/master/src/backend/commands/tablecmds.c) —— 支撑 `DefineRelation`/`ATController` 三段结构与锁、依赖、权限处理的事实。
- [PostgreSQL 官方源码：索引命令实现](https://github.com/postgres/postgres/blob/master/src/backend/commands/indexcmds.c) —— 支撑并发建索引多事务阶段与 GUC 隔离的事实。

- [PostgreSQL 源码：tablecmds.c](https://github.com/postgres/postgres/blob/master/src/backend/commands/tablecmds.c)
- [PostgreSQL 文档：CREATE TABLE](https://www.postgresql.org/docs/current/sql-createtable.html)
- [PostgreSQL 文档：CREATE INDEX](https://www.postgresql.org/docs/current/sql-createindex.html)

