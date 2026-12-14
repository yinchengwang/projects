---
project: milvus
feature: alias-namespace
title: 别名与数据库：命名空间层级与别名解析
page_type: feature
schema_version: 2
refs:
  - path: internal/proxy/ddl/task_alias.go
    symbols: [CreateAliasTask, DropAliasTask, AlterAliasTask, PreExecute, Execute]
  - path: internal/proxy/ddl/util_ddl.go
    symbols: [resolveCollectionAlias]
  - path: internal/proxy/metacache/meta_cache.go
    symbols: [ResolveCollectionAlias, getCollection, GetCollectionInfo]
  - path: internal/rootcoord/meta_table.go
    symbols: [CheckIfAliasCreatable, CheckIfAliasAlterable, CheckIfAliasDroppable, AlterAlias, DropAlias, DescribeAlias, ListAliases, IsAlias]
  - path: internal/rootcoord/name_db.go
    symbols: [nameDb, db2Name2ID, get, insert, remove, listCollections]
  - path: internal/metacache/collection_source.go
    symbols: [GetCollectionByName, CollectionSource]
---

# 别名与数据库：命名空间层级与别名解析

## 先讲个场景

你维护着一个商品搜索集群，线上有一张集合叫 `products_v3_20241120`，里面沉淀了几个月的索引数据。现在要上线新版本，做法是新建 `products_v4_20241210`，双写一段时间后把流量切过去。问题来了：业务侧几十个应用都把集合名写死在配置里，逐个改配置再发版，风险大、周期长。

Milvus 的解法是给集合起别名。你建一个别名叫 `products_online`，先指向 v3；等 v4 数据就绪，一条 `AlterAlias` 把别名改指向 v4。业务侧配置从头到尾没动，只是查询用的名字从真实集合名换成了别名。切换发生在元数据层——**别名只是一个指向集合 ID 的名字，改指向不需要搬任何一行数据**。

这件事里藏着三层命名空间。最外层是**数据库**（`db_name`），它把集合名隔开：数据库 A 的 `orders` 和数据库 B 的 `orders` 是两个集合。中间层是**集合的真实名字与它背后的整数 ID**，改名（`RenameCollection`）改的是这一层。最内层是**别名**，它挂在数据库下面、指向某个集合 ID。三层的修改互不干扰：给集合改名不会影响指向它的别名，因为别名存的是 ID 不是名字；切换别名也不会动集合本身。

这一页沿"三层结构 → 建/改/删别名 → 解析链 → 删集合后的悬空别名"把这条路径走完。重点放在"用户看到的是名字，内部路由靠的是 ID"这个转换点。

## 一句话职责

别名是数据库内指向集合 ID 的可变名字：`nameDb` 维护"库 → 名字 → 集合 ID"的映射，`aliases` 单独维护别名到 ID 的指向；Proxy 的 `CreateAliasTask` / `AlterAliasTask` 先把用户传来的名字（可能是别名）解析成真实集合名，再由 RootCoord 的 `CheckIfAliasCreatable` / `CheckIfAliasAlterable` 做合法性判定，最终由 `AlterAlias` / `DropAlias` 改元数据；查询侧 `ResolveCollectionAlias` 负责把别名归一化成真实名，后续路由仍按集合 ID 进行。

## 机制是什么

### 它解决什么

**第一，把"流量切换"变成一次元数据改写。** 别名与集合之间是名字到 ID 的一条指针。切换只需要把指针的 ID 换掉，不涉及数据拷贝、索引重建或客户端改配置。`AlterAlias` 在 RootCoord 里做的正是一次 catalog 写入加一次内存 map 的 `insert`——整个操作与集合的数据量无关。

**第二，用数据库隔开同名集合。** `nameDb` 的映射是两层 map：`db2Name2ID[dbName][collectionName]`。同名集合在不同数据库下各有各的 ID，互不冲突。`CheckIfAliasCreatable` 建别名前先判 `mt.names.exist(dbName)`，库不存在直接报 `ErrDatabaseNotFound`——**别名这个名字只在它所属的库里有意义**。

**第三，让改名与别名解耦。** 别名指向的是整数 ID（`CollectionID`），不是字符串名字。`RenameCollection` 改的是 `nameDb` 里的名字键和集合模型里的 `Name` 字段，别名那张表完全不动。反过来切换别名也只是改指针，集合的真实名字不变。这正是"改名与别名互不干扰"的根源。

### 它不解决什么

- **不做跨库别名。** 别名与集合必须在同一个 `dbName` 下，查别名时都先按库名取表。
- **不复制数据。** 一个集合可以有多个别名，一个别名同一时刻只指向一个集合；别名切换不搬数据。
- **不保证别名解析的实时强一致。** `MetaCache.ResolveCollectionAlias` 先查本地缓存，未命中才走 `GetCollectionInfo` 回填；别名切换后缓存可能短暂滞后。
- **不把别名暴露成集合名。** 别名在元数据里是独立的一张表，`ListAliases` 单独列出；集合的真实名始终在 schema 的 `Name` 字段里。

### 上下游是谁

- **上游**：客户端的 `CreateAlias` / `AlterAlias` / `DropAlias` / `DescribeAlias` / `ListAliases` 调用，请求里带 `db_name`、别名与集合名。
- **下游**：Proxy 的 DDL 任务（`task_alias.go`）做参数校验与别名解析，再把请求转给 `mixCoord`；RootCoord 的 `MetaTable` 做合法性判定与元数据落地。
- **邻居**：RBAC 权限层——`privilege_interceptor.go` 用 `ResolveCollectionAlias` 把用户传来的名字归一化，再按真实集合名做授权判断。

<figure class="wiki-viz" data-viz="milvus-alias-layers" data-kind="arch-layers" data-title="数据库、集合名、集合 ID 与别名四层的命名依赖"></figure>

## 数据结构长什么样

### nameDb：库 → 名字 → 集合 ID

`internal/rootcoord/name_db.go` 的 `nameDb` 是 RootCoord 元数据表里的核心索引。`db2Name2ID` 是一个 `map[string]map[string]UniqueID`：第一层键是库名，第二层键是集合名，值是集合 ID。它的几个方法对应不同操作：

- `exist(dbName)` 判库是否存在；
- `get(dbName, collectionName)` 按库名加名字取 ID；
- `insert(dbName, collectionName, collectionID)` 发布一个名字（空库名会补成 `DefaultDBName`）；
- `removeIfMatched(db, collection, collectionID)` 只在这个键确实指向给定 ID 时才删除——**这条"按 ID 校验归属"的规则防止了老集合的 GC 误删重建后占用同名的新集合**。
- `listCollections(dbName)` 列出这个库下的所有名字到 ID 的映射。

### aliases：别名到集合 ID 的独立表

`MetaTable` 里还有一张 `aliases *nameDb`（`meta_table.go`），结构与 `names` 相同，但第二层键放的是别名。也就是说，别名与集合名各有各的"库 → 名字 → ID"表，同名不冲突的前提是它们在不同的表里。`CheckIfAliasCreatable` 先判 `mt.names.get(dbName, alias)`——**如果用户想用的别名恰好是某个真实集合名，会被 `merr.WrapErrAliasCollectionNameConflict` 拒绝**，除非那个集合已经在删除状态。

### 别名解析的缓存路径

`MetaCache.ResolveCollectionAlias`（`internal/proxy/metacache/meta_cache.go`）的注释写得很关键："no dedicated alias RPC, no separately-lifecycled alias state"——**没有专门的别名 RPC，也没有独立生命周期的别名状态**。它先调 `getCollection(database, nameOrAlias, 0)` 查本地缓存；命中且 schema 有名字就返回真实名。未命中则调 `GetCollectionInfo` 回填，把结果连同声明的别名提示缓存起来，下次直接命中。若名字解析不出任何集合（垃圾输入或 RootCoord 不认识的别名），原样返回——**让后续任务自然报 not-found，而不是在这里提前失败**。这个"原样返回"的选择很重要：解析函数只负责归一化，不替调用它的 DDL/DML 任务做"这个输入是否有意义"的判断，后者在各自的任务里以 not-found 的形式失败，错误信息更贴近具体操作。

### 两张表为什么要分开

把 `names` 与 `aliases` 做成两张独立的 `nameDb`，是因为它们的键集合语义不同。`names` 的第二层键是集合的权威名字，一个集合同一时刻只有一个真实名（`RenameCollection` 改的就是它）；`aliases` 的第二层键是别名，同一个集合可以有多个别名，`ListAliasesByID` 就是遍历整张别名表找出指向同一个 ID 的所有名字。如果合并成一张表，就得额外用标志位区分"这是真名还是别名"，每次查名都要先判标志——分开两张表让"查权威名"与"查别名"各走各的索引，互不干扰。

代价是维护时要同时更新两处。删集合的 `removeAllNamesIfMatchedInternal` 就体现了这一点：同一个名字要先后从 `names` 和 `aliases` 里删，而且两次都带 ID 校验。这个重复是刻意的——它换来了"改名只动 names、切换只动 aliases"的独立性。

### 集合模型里的 DbName 与 ID

集合的完整身份是三元组 `(DbName, Name, CollectionID)`。`model.Collection` 里同时存着库名、真实名和整数 ID；`MetaTable` 用 `dbName2Meta` 库表、`names` 名字表、`collID2Meta` 模型表三份索引分别按不同维度查。`DescribeAlias` 的链路正好穿过这三层：先用 `aliases.get(dbName, alias)` 拿到 ID，再用 `collID2Meta[ID]` 拿到模型，最后读模型里的 `Name` 字段返回真实名——**别名解析的本质就是从一个维度跳到另一个维度的两次查表**。

<figure class="wiki-viz" data-viz="milvus-alias-resolve-chain" data-kind="graph-relate" data-title="查询名字经缓存解析到真实集合名再到集合 ID 的指向链"></figure>

## 怎么实现的

### 第一步：Proxy 的 CreateAliasTask 先解析输入

`CreateAliasTask.PreExecute`（`internal/proxy/ddl/task_alias.go`）先校验别名格式（`ValidateCollectionAlias` 与集合名同规则）和集合名格式，然后做一件容易被忽略的事：`dbName := t.GetDbName()`，再调 `resolveCollectionAlias(ctx, t.GetMetaCache(), dbName, collName)` 把用户传来的 `CollectionName` 解析成真实集合名。注释解释了原因：RootCoord 的 `CheckIfAliasCreatable` 只看 `mt.names`，如果用户传的本来就是另一个别名，直接透传会失败。**Proxy 先把别名折叠成真实名，RootCoord 才不用理解别名**。

`resolveCollectionAlias` 是个很薄的包装：metaCache 为空就返回内部错误，否则转发给 `metaCache.ResolveCollectionAlias`。

### 第二步：RootCoord 的 CheckIfAliasCreatable 判合法性

`CheckIfAliasCreatable`（`meta_table.go`）持读锁做四组检查。先把空库名补成默认库；库不存在报 `ErrDatabaseNotFound`。然后判别名是否与已有集合名冲突：从 `mt.names.get(dbName, alias)` 取 ID，如果命中且对应集合不是 Dropping/Dropped 状态，报 `merr.WrapErrAliasCollectionNameConflict`。接着用 `mt.names.get(dbName, collectionName)` 找目标集合，找不到报 `merr.WrapErrCollectionNotFoundWithDB`——**不能给不存在的集合建别名**。

最后判别名是否已存在：从 `mt.aliases.get(dbName, alias)` 取 ID，若已指向同一个集合，返回 `errIgnoredAlterAlias`（幂等成功）；若指向别的集合，报 `ErrAliasAlreadyExist`，错误信息里还带上原集合的名字。别名不存在且目标集合可用时返回 nil。

### 第三步：广播完成后由 MetaTable 落地

`AlterAlias`（`meta_table.go`）持写锁：先调 `mt.catalog.AlterAlias` 把别名模型（`Name`、`CollectionID`、`DbID`、`State`）写进持久化 catalog，再调 `mt.aliases.insert(header.DbName, header.Alias, header.CollectionId)` 更新内存表。注释写着"alias switch to another collection anyway"——**切换就是不解释地换 ID**。`DropAlias` 对称：先 `catalog.DropAlias`，再 `mt.aliases.remove(header.DbName, header.Alias)`。两者都是"先持久化、后改内存"的顺序。

`CheckIfAliasAlterable` 与建别名类似，但多了一条：别名必须已存在，否则 `ErrAliasNotFound`；若已指向目标集合则幂等返回 `errIgnoredAlterAlias`。`CheckIfAliasDroppable` 只判 `mt.aliases.get(dbName, alias)` 是否存在，不存在就报 `ErrAliasNotFound`。

### 第四步：DropAliasTask 把 not-found 归为用户错误

`DropAliasTask.Execute` 调 `mixCoord.DropAlias`，失败时用 `merr.WrapErrAsInputErrorWhen(err, merr.ErrAliasNotFound, merr.ErrCollectionNotFound, merr.ErrDatabaseNotFound)` 把三类 not-found 包装成输入错误。注释说明：别名、集合、库名都是调用方给的，RootCoord 返回 not-found 是用户输入有误，不是系统故障。**这条分类决定了对客户端暴露的错误语义**。

### 第五步：DescribeAlias 反查真实名字

`DescribeAlias`（`meta_table.go`）先判库存在，再从 `mt.aliases.get(dbName, alias)` 取集合 ID，然后去 `mt.collID2Meta[collectionID]` 找集合模型。这里有一个关键判断：只有集合状态是 `CollectionCreated` 才返回真实名字，否则报 `ErrAliasNotFound`。也就是说，**别名指向的集合一旦不在可用状态，别名就从读取视角消失了**——即使 `aliases` 表里那条记录还在。

### 第六步：ListAliases 的两种列法

`ListAliases` 支持两种查询：不传集合名时，遍历 `mt.aliases.listCollections(dbName)`，只保留状态为 `CollectionCreated` 的集合对应的别名；传了集合名时，先用 `mt.names.get` 找到集合 ID，再调 `listAliasesByID` 遍历整张别名表筛出指向该 ID 的别名。后者是一次全表遍历——`listAliasesByID` 用 `mt.aliases.iterate` 扫所有库的所有别名。别名数量通常不大，所以这个成本可以接受。

`IsAlias` 是最轻的判定：只查 `mt.aliases.get(db, name)` 是否存在，用于快速判断一个名字是不是别名。

### 第七步：删集合时如何清掉悬空别名

`removeAllNamesIfMatchedInternal`（`meta_table.go`）在删集合时逐个处理名字：对每个名字，先用 `mt.names.removeIfMatched(dbName, name, collectionID)` 从名字表删，再用 `mt.aliases.removeIfMatched(dbName, name, collectionID)` 从别名表删。两个删除都带 ID 校验——**只有确实指向被删集合 ID 的条目才会被清掉**，重建同名集合后老集合的 GC 不会误删新条目。

这正是"删除后别名立即失效"的落实点：集合被删时，指向它的别名记录一并从 `aliases` 表移除。之后再用这个别名查询，`DescribeAlias` 在 `mt.aliases.get` 就找不到，报 `ErrAliasNotFound`。如果因为某种路径别名记录残留，而指向的集合已不在 `collID2Meta` 或状态不是 Created，`DescribeAlias` 也会报 `ErrCollectionIDOfAliasNotFound` 或 `ErrAliasNotFound`——**两条路径都保证悬空别名在解析期报错，而不是路由到不存在的集合**。

### 第八步：为什么别名切换瞬间无需搬数据

把整条链串起来：查询进来带的是别名，`metaCache.ResolveCollectionAlias` 把它归一化成真实集合名，后续 DDL/DML 任务按真实名去 `MetaCache` 取 `CollectionInfo`，从中拿到集群唯一的集合 ID；所有分区缓存、段路由、消息通道都按这个 ID 寻址。别名切换时只改了 `aliases` 表里"别名 → ID"的那一条指针，**集合 ID 没变、数据没动、缓存里的集合信息也没变**——变的只是"这个名字该解析到哪个 ID"。这就是切换能瞬间完成的全部原因：它是一次指针改写，不是一次数据迁移。

## 一次操作里数据怎么变

一次别名切换：把 `products_online` 从 v3 切到 v4。

| 步 | 动作 | `names` 表 | `aliases` 表 | 数据 |
|---|---|---|---|---|
| 0 | 起点 | `{products_online 不存在}` | `products_online → 101 (v3)` | v3/v4 各有数据 |
| 1 | Proxy 解析输入 | 未动 | 未动 | 未动 |
| 2 | RootCoord 判可改 | 未动 | 未动 | 未动 |
| 3 | catalog 写入 | 未动 | 持久化层改为指向 102 | 未动 |
| 4 | 内存表 insert | 未动 | `products_online → 102 (v4)` | 未动 |
| 5 | 查询解析 | 未动 | 命中新 ID 102 | 路由到 v4 段 |

1. **建别名**：`CreateAliasTask.PreExecute` 校验 `products_online` 名字合法，`resolveCollectionAlias` 把 `products_v3_20241120` 解析成真实名；`CheckIfAliasCreatable` 确认库存在、别名没和真实集合名冲突、v3 集合可用，落地后 `aliases` 表多一条 `products_online → 101`。
2. **开始切换**：客户端发 `AlterAlias(db, products_online, products_v4_20241210)`。Proxy 的 `AlterAliasTask.PreExecute` 同样先把 v4 的真实名解析出来。
3. **判可改**：`CheckIfAliasAlterable` 确认别名存在、目标集合存在且可用；若别名已指向 102 则直接幂等返回。
4. **落地**：`AlterAlias` 先写 catalog，再 `mt.aliases.insert(db, products_online, 102)`，内存表里的 ID 从 101 换成 102。
5. **查询**：`ResolveCollectionAlias(db, products_online)` 返回真实名 `products_v4_20241210`，任务按这个名字取集合 ID 102，路由到 v4 的段。**整个过程没有一行数据被复制**。

这里最值得停下来的观察点是第 3 步和第 4 步的分工：`CheckIfAliasAlterable` 只读不写，`AlterAlias` 只写不判。判定与落地分开，是因为 DDL 走的是"广播 + ack"流程——Proxy 提前判是为了快速失败，RootCoord 在广播结果回来时又一次判定并落地，保证即使 Proxy 配置不一致，闸门也成立。

另一个观察点是，别名切换对 `MetaCache` 里已缓存的集合信息毫无影响。`ResolveCollectionAlias` 缓存的是"别名 → 真实名"，切换后下次解析会拿到新名字；而集合 ID、分区、段这些按 ID 寻址的状态完全不变。这正是"切换瞬间完成"的另一半原因——**需要失效的只有一个名字映射的缓存项，不是整个集合的状态**。

<figure class="wiki-viz" data-viz="milvus-alias-drop-diff" data-kind="state-diff" data-title="删集合前后别名解析结果的差异"></figure>

### 删集合后的悬空别名

如果直接删掉 v3（ID 101）而不是先切别名，`removeAllNamesIfMatchedInternal` 会同时清掉 `names` 里 v3 的真实名条目和 `aliases` 里所有指向 101 的别名条目。于是 `products_online` 这条记录消失，后续查询在 `DescribeAlias` 的 `mt.aliases.get` 就找不到，报 `ErrAliasNotFound`。**别名不是"留着等修"，而是随目标集合一起被回收**——这让别名永远不会长期悬空。

## 关键取舍

**别名指向 ID 而不是名字。** 好处是集合改名不影响别名，切换只改一条指针；代价是 `DescribeAlias` 必须反查 `collID2Meta` 才能给出真实名字，多一次查表。

**名字表与别名表分开。** 好处是集合名与别名可以同名不冲突（实际会被 `CheckIfAliasCreatable` 拒绝，但数据结构上分离），并且各自独立增删；代价是两个索引要同步维护，`removeIfMatched` 必须在删集合时同时清两处。

**MetaCache 只做解析、不维护别名状态。** 好处是没有第二份需要保证一致的别名元数据；代价是缓存可能短暂滞后，且 `ResolveCollectionAlias` 对未知名字"原样返回"——把失败推迟到后续任务，而不是在解析期拦住。

**判定与落地分两个函数。** `CheckIfAlias*` 只读、`AlterAlias`/`DropAlias` 只写，配合广播流程快速失败又能保证最终一致；代价是规则写在两个地方，改规则时要同步。

## 边界与常见误解

**误解一：以为别名切换会搬数据。** 不会。别名只是"别名 → 集合 ID"的一条指针，`AlterAlias` 改的是元数据里的 ID，集合 ID 与数据都不变。

**误解二：以为别名与集合名共用一个命名空间。** 不是。RootCoord 里 `names` 与 `aliases` 是两张独立的 `nameDb`，但 `CheckIfAliasCreatable` 会拒绝用已有集合名当别名，所以在用户视角二者仍然冲突。

**误解三：以为改名会影响别名。** 不会。别名指向整数 ID，`RenameCollection` 改的是名字键与模型里的 `Name`，别名表完全不动。

**误解四：以为别名可以跨库。** 不行。`CheckIfAliasCreatable` 先判 `mt.names.exist(dbName)`，所有别名查找都带库名，别名只在所属库内有意义。

**误解五：以为 `ResolveCollectionAlias` 有专门的别名 RPC。** 没有。它就是集合缓存加一次未命中回填，注释明确写着"no dedicated alias RPC, no separately-lifecycled alias state"。

**误解六：以为解析不出别名会立刻报错。** 不会。`ResolveCollectionAlias` 对未知名字原样返回，让后续任务以 not-found 失败——这保持了"解析函数只读、不替任务做决定"的边界。

**误解七：以为删集合后别名会变成悬空指针。** 不会。`removeAllNamesIfMatchedInternal` 在删集合时用 `removeIfMatched` 按 ID 校验并清掉所有指向该 ID 的别名，别名随之消失。

**误解八：以为 `ListAliases` 一次查完很快。** 传集合名时会走 `listAliasesByID` 全表遍历整张别名表；别名数量通常小，但这是 O(别名总数) 而不是 O(1)。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/proxy/ddl/task_alias.go` | `CreateAliasTask` / `AlterAliasTask` / `DropAliasTask` | Proxy 侧别名 DDL 任务：校验、解析输入、转发 |
| `internal/proxy/ddl/util_ddl.go` | `resolveCollectionAlias` | 薄包装：转发给 MetaCache 解析别名 |
| `internal/proxy/metacache/meta_cache.go` | `ResolveCollectionAlias` | 缓存优先的别名归一化，无专门 RPC |
| `internal/rootcoord/meta_table.go` | `CheckIfAliasCreatable` / `CheckIfAliasAlterable` / `CheckIfAliasDroppable` | 建/改/删别名的只读判定 |
| `internal/rootcoord/meta_table.go` | `AlterAlias` / `DropAlias` / `DescribeAlias` / `ListAliases` | 别名元数据落地与反查 |
| `internal/rootcoord/meta_table.go` | `removeAllNamesIfMatchedInternal` | 删集合时按 ID 清掉名字表与别名表 |
| `internal/rootcoord/name_db.go` | `nameDb` / `db2Name2ID` / `removeIfMatched` | 库到名字到 ID 的两层映射与归属校验 |
| `internal/metacache/collection_source.go` | `GetCollectionByName` | 按库名与 schema 名解析集合，不识别别名 |

## 参考

- [Milvus 官方仓库](https://github.com/milvus-io/milvus)：别名 DDL、MetaTable 与 MetaCache 解析的全部符号出处。
- [Milvus 数据库与集合文档](https://milvus.io/docs/manage_databases.md)：数据库的命名空间语义与集合归属说明。
- [Milvus 别名文档](https://milvus.io/docs/manage-collections.md)：`CreateAlias` / `AlterAlias` 的用户侧用法与切换场景。

## 与主核 / AI 的关系

主核 `engine/db/` 的 catalog 用 `table_id` 加列序号标识对象，视图名到 `table_id` 的映射与别名到集合 ID 的映射是同一种"名字到整数身份"的解耦。Milvus 把这个映射做成了用户可见的别名层，并允许运行时改写指针来支持无缝切流。

四条工程启示：其一，**用整数 ID 而不是字符串名字做内部身份**，改名才能与引用解耦；其二，**把流量切换做成一次指针改写**，代价与数据量无关，这是蓝绿切换能被"瞬间"完成的根本原因；其三，**判定与落地分开**，让快速失败与最终一致可以同时获得；其四，**清理时按 ID 校验归属**，避免老对象的回收误删重建后占用同名的新对象——这条规则在别名表与名字表上都成立。
