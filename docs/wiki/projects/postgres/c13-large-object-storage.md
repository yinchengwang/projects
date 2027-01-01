---
project: postgres
feature: large-object-storage
page_type: feature
schema_version: 2
refs:
  - path: src/backend/storage/large_object/inv_api.c
    symbols: [inv_create, inv_open, inv_write]
---

# 大对象存储

<figure class="wiki-viz" data-viz="postgres-c13-large-object-storage" data-kind="flow-chart" data-title="大对象：用系统表实现的可随机访问字节流"></figure>

## 一句话职责


大对象接口把一个逻辑 OID 映射为 `pg_largeobject` 中按页号分片的事务性字节流，并提供带权限与游标状态的读写描述符。

大对象把数据存成 `pg_largeobject` 表里按 `(loid, pageno)` 组织、每块 `LOBLKSIZE` 字节的行，`pg_largeobject_metadata` 存存在与权限；`inv_create`/`inv_open`/`inv_read`/`inv_write`/`inv_truncate` 提供按 OID 与偏移访问的类文件接口。

## 先讲个场景


有一种数据，访问模式不像表里的列：它是一整块字节，用户想从中间任意位置开始读、想覆盖其中某一段、想把它截短，只关心「总的字节流」而不关心它内部被切成多少块。最典型的用途是客户端应用把文件上传进数据库、或者某些驱动/扩展需要在数据库里保存一个可随机访问的二进制对象。数据库的办法是提供一种叫**大对象**（Large Object，简称 LO）的对象：它有自己的 OID、所有者与访问权限，对外表现为一个连续的字节流，可以像文件一样打开、定位、读、写、截断。
它的物理实现相当朴素：把一个对象按固定大小的块切开，每一块作为一行插入一个系统表 `pg_largeobject`，主键是「对象号 + 页号」；另有一张表 `pg_largeobject_metadata` 记录每个对象的存在、所有者与权限。因为数据页就是普通行，所以大对象的读写完全落在普通事务的语义里：写了一半出错回滚，刚写的那些行一起撤销。
这一页讲大对象的两张系统表、块大小为什么选成页的四分之一、一个打开句柄里保存了什么、打开时的快照与权限检查、创建时只建元数据、以及读写如何在「可能缺页」的页序列上推进。它不讲大值的 TOAST 外置（另一种机制，服务的是表内的列），也不讲客户端协议如何包装这些调用。

## 数据结构长什么样


### 系统表 `pg_largeobject`

它是数据的实际所在。三列：`loid`（对象 OID）、`pageno`（页号，从 0 起）、`data`（`bytea`，这一页的字节）。主键是 `(loid, pageno)` 上的一个 B 树索引，既保证唯一，也让「按对象号顺序取所有页」成为一次有序索引扫描。一个对象的所有数据行共享这一个表，没有每对象一张表 —— 早年的实现曾为每个对象建自己的表，现在已经统一了。

### 系统表 `pg_largeobject_metadata`

每个存在的大对象一行：对象号、所有者、ACL 等。权限检查（打开时）看的就是这里的 ACL。`inv_create` 只往这里插入一行，不建任何数据行 —— 所以零长度的对象自然合法。对象在存储上的存在性（有没有数据行）与它在逻辑上的存在性（metadata 里有没有）是两码事。

### 块大小 `LOBLKSIZE`

`large_object.h` 定义 `LOBLKSIZE` 为 `BLCKSZ / 4`，8KB 页时等于 2048 字节。注释详细说明了为什么不用接近整页的值：页里的这一行在每次写入时要被重写一次，块小一些就能把「只改了其中一小段」造成的重写浪费控制住；而且块大小是 2 的幂，客户端往往也按 2 的幂的块来发送数据，这样多数写入正好落在页边界之内，不会导致额外的跨页更新；另外这个大小对元组的「是否尝试行内压缩」来说足够大，所以压缩会有机会生效（但它不会被外置，除非用户自己给那张表建 TOAST 表）。对象的最大长度由 `MAX_LARGE_OBJECT_SIZE` 限制，原因之一就是页号字段的宽度。

### 句柄 `LargeObjectDesc`

打开的大对象用一个小结构表示：`Oid id`（对象号）、`Snapshot snapshot`（读的时候用哪个快照，写句柄为 NULL）、`SubTransactionId subid`（属于哪个子事务）、`uint64 offset`（当前游标，字节数）、`int flags`（`IFS_RDLOCK`、`IFS_WRLOCK` 两个位）。注释强调，从 v11 起权限检查挪到了打开的时候，所以这两个位同时表示「请求了读或写」与「相应的权限已经检查过」。它不保存任何表或索引的指针 —— 所有大对象共用同一对系统关系，真正用到时才打开。句柄由调用方在指定内存上下文里分配，释放也是调用方的事（`inv_close` 只释放这一个结构）。

### 三张结构之间的关系

`pg_largeobject_metadata` 的一行定义「有一个对象」；`pg_largeobject` 的若干行定义「这个对象有哪些内容」。对象号在两个表里是同名的列（`loid`/`oid`）：metadata 的主键对象号，在数据表里是索引的第一列。可以只看 metadata 而完全不知道数据页的布局，也可以只按对象号扫数据表而不查 metadata —— 只是丢失去重与权限信息。把「存在性与权限」和「内容」分开成两张表的好处是：权限检查的查询只读那张小的元数据表（按对象号一次索引查找），而内容部分可以很大而无需复制权限列。对外的句柄里只存对象号、快照、游标与权限标志，读写时再按对象号到数据表里找页。

## 机制是什么


`inv_create` 建立大对象 metadata 记录，不立即分配数据页；数据按 `(loid, pageno)` 存在 `pg_largeobject`，页数据是 `bytea`。`LargeObjectDesc` 保存对象 OID、当前 offset、访问标志和读取快照，`inv_open` 做存在性与 ACL 检查后构造描述符，后续读写通过 catalog heap 和其 B-tree 索引访问这些分片。

大对象接口适合需要独立 OID、随机 seek/read/write 的内容；它不等同于普通行内字段，也不由 TOAST 的自动行内值外置机制代替。虽然大对象分片的 `bytea` 数据可能被压缩，但逻辑对象的页号、offset、权限与事务接口由 large-object API 管理。本页不讲 TOAST 内部 tuple 压缩/外置，也不讲 SQL 客户端协议包装。

大对象的思路是「把数据库表当作存储介质来实现一个文件抽象」。它利用的正是表已有的几件事：主键保证唯一的页、有序索引扫描让页按顺序读出、事务让写入可回滚、快照决定读到哪个版本、ACL 做权限。代价是它的每个数据结构都是行 —— 所以有行头的开销、索引项的开销，随机定位依赖索引查找，连续读要把多行凑起来。收益是它不需要任何新的存储设施就能获得完整的并发与恢复语义。

## 怎么实现的



1. `inv_create` 调 `LargeObjectCreate` 在 `pg_largeobject_metadata` 插入 metadata 与 owner/ACL，再记录依赖、调用对象创建 hook 并推进 command counter；数据页保持空，因此对象可存在且长度为零。
2. `inv_open` 将读写请求转换为 descriptor flags：写标志同时允许读取描述符，写请求使用瞬时快照，纯读使用当前活动快照；随后检查对象存在与 SELECT/UPDATE 权限，按调用方指定 memory context 分配 `LargeObjectDesc` 并将 offset 置零。
3. `open_lo_relation` 在事务内懒打开 `pg_largeobject` 与 `(loid,pageno)` 索引，并把 relation 引用归属到 top transaction resource owner。由此多个 API 调用共享 relation 引用，事务提交时关闭，abort 清理由资源所有权路径处理。
4. `inv_write` 检查写权限、请求长度与最大偏移，按当前 offset 得到 pageno 和页内 offset；有序扫描从 `(loid, pageno >= 当前页)` 取后续分片。覆盖已有页时读出并填补中间空洞，再更新该 tuple；没有对应页则零填空洞并插入新 tuple。
5. 每次循环最多写当前页剩余空间，然后推进 offset 与页号继续；写完关闭系统扫描与索引状态并 `CommandCounterIncrement`，使本事务后续大对象操作看到刚刚写入/更新的数据。
6. `inv_read` 同样按页号有序读取；遇到缺页时向输出缓冲补零，遇到有数据页时按页内 offset 拷贝可用部分并前移描述符游标。读取/写入底层 tuple 使用 heap/catalog 更新，因此受事务提交回滚语义管理。

关于 `open_lo_relation` 与关闭：它懒打开 `pg_largeobject` 和它的索引，把它们交给顶层事务的资源拥有者管理。这样的效果是：同一事务内多次大对象操作共享同一对已打开的关系，而在事务结束（提交或回滚）时由资源拥有者机制统一关闭，不会漏关。`inv_close` 只释放描述符结构而不关这两张关系 —— 原因是描述符可能有多个，且关系是共享的。

还有一点是读写的扫描键选择：都用 `loid = ?` 与 `pageno >= ?` 的有序扫描，而不是对每个页单独做一次索引查找。因为一次读写通常要跨很多页，一次有序扫描顺序取后续页比每次查找便宜；而且有序扫描能自然地告诉我们「下一个已有页」是谁，从而判断中间缺了哪些页（空洞）。

关于 `open_lo_relation` 与关闭：它懒打开 `pg_largeobject` 和它的索引，把它们交给顶层事务的资源拥有者管理。这样的效果是：同一事务内多次大对象操作共享同一对已打开的关系，而在事务结束（提交或回滚）时由资源拥有者机制统一关闭，不会漏关。`inv_close` 只释放描述符结构而不关这两张关系 —— 原因是描述符可能有多个，且关系是共享的。

还有一点是读写的扫描键选择：都用 `loid = ?` 与 `pageno >= ?` 的有序扫描，而不是对每个页单独做一次索引查找。因为一次读写通常要跨很多页，一次有序扫描顺序取后续页比每次查找便宜；而且有序扫描能自然地告诉我们「下一个已有页」是谁，从而判断中间缺了哪些页（空洞）。

在写入时更新已有页、插入新页都通过目录堆的接口（目录元组的更新同时维护索引项），因此读方通过索引扫描看到的就是更新之后的结果。而 `CommandCounterIncrement` 让同一事务中后续语句能看到本次写入 —— 没有它，同事务内的下一次读可能看不到刚才写的行。

## 一次操作里数据怎么变


### 创建：只写元数据

`inv_create(lobjId)`：如果调用者给的 OID 无效就自动分配一个，有效则要保证没被占用（`LargeObjectCreate` 会检查）。然后往 `pg_largeobject_metadata` 里插一行（包含 owner 与 ACL）。接着 `recordDependencyOnOwner` 记录这个对象对 owner 的依赖 —— 注释说这里用的是 `LargeObjectRelationId` 而不是新的 metadata 关系号，纯粹为兼容旧工具（pg_dump 等）。再调对象创建后的钩子（扩展可以挂在这里），最后 `CommandCounterIncrement`，这样同一事务中接下来的语句（尤其是打开它）就能看到新行。此时 `pg_largeobject` 里一条数据行都没有。

`inv_drop(lobjId)` 删除对象：删 metadata 行、删相关依赖，通过依赖机制与后续的清理把数据行一并删除。`inv_getsize(obj_desc)` 计算对象的大小：从页号 0 开始按有序索引扫描，跟踪最大的页号与它的数据长度，最后返回 「最大页号 × 块大小 + 这一页的长度」；没有任何页则是 0。

### 打开：快照与权限

`inv_open(lobjId, flags, mcxt)` 先把请求标志翻译成描述符标志：`INV_WRITE` 设置 `IFS_WRLOCK | IFS_RDLOCK`（历史上写句柄同时允许读，实现上沿用这个约定），`INV_READ` 只设 `IFS_RDLOCK`；两个都没有则报「无效的打开标志」。然后决定快照：如果要写，`snapshot = NULL`，也就是用瞬时快照；如果只是读，则 `snapshot = GetActiveSnapshot()`（当前活动的快照）。注释要求调用者若需要快照活得更久（跨语句或跨函数），要自己负责把它注册或延长。

接着用 `LargeObjectExistsWithSnapshot(lobjId, snapshot)` 检查对象是否存在（不能用默认的 `LargeObjectExists`，因为它用的是另一个快照）。然后按权限查 ACL：需要读的，查当前用户对对象是否有 `ACL_SELECT`；需要写的，查 `ACL_UPDATE`。若打开了兼容开关 `lo_compat_privileges` 则跳过 ACL 检查。两处检查都用同一个指定快照。全部通过后，在 `mcxt` 里分配描述符，填上 id、`offset = 0`、flags、snapshot，`subid` 置为无效（由调用方设置，这里不用），返回。

### 读写：按页顺序走

写 `inv_write(obj_desc, buf, nbytes)`：先确认句柄带了写标志（否则报无权限，注释说因为不是写句柄的话快照很可能不对）；`nbytes <= 0` 返回 0；若 `offset + nbytes` 超过 `MAX_LARGE_OBJECT_SIZE` 报错。然后 `open_lo_relation()` 在事务里懒打开 `pg_largeobject` 与它的索引，并把这两个关系引用登记在顶层事务的资源拥有者里（事务提交时关闭）。`CatalogOpenIndexes(lo_heap_r)` 打开索引的目录状态以便更新索引项。

用两个扫描键做一次有序扫描：`loid = 对象号`（等值）与 `pageno >= 当前页号`（大于等于）。这样扫出的页按页号升序，只会看到当前页及之后的。循环里从扫描中取下一个已有页：如果它正好是当前页，就把它的 data 取出（放入栈上的工作缓冲），把本次能写的那一段填进去，更新这一行（`CatalogTupleUpdate`）；如果取到的已有页比当前页更靠后，说明中间的页都没有数据行 —— 这些页是「空洞」。要写入当前页时，先把工作缓冲清零（空洞读出来就是零），填上数据，再插入新行。每次写完这一页的剩余空间（到 `LOBLKSIZE` 边界）或写完全部字节，推进 `offset` 与 `pageno`，再去取下一页（已经取到的那个「更靠后」的页不能丢，要保留作为下一轮的比较对象，这就是源码里那个 `neednextpage` 标志与 `olddata` 的作用）。全部写完，关闭扫描与索引状态，`CommandCounterIncrement()` 让本事务的后续大对象操作能看到刚写入的数据。

读 `inv_read(obj_desc, buf, nbytes)` 是镜像的过程：同样按 `(loid, pageno >= 起点)` 有序扫描；遇到缺页（扫描到的下一个页号大于当前页）就向输出缓冲补零并推进；遇到有数据的页就按页内偏移把可用的一段拷入输出，若读的比这一页的剩余部分多就继续下一页。读到需要数量或到达对象末尾（之后不再有页且空洞也可能有数据的结尾 —— 具体结束条件是读够或碰到一个比当前页更远的页）。

截断 `inv_truncate(obj_desc, len)`：算出新长度对应的页号与页内位置。若该页的数据比需要的新长度长，就更新这一页把超出的字节截掉；把它后面的所有页依次删除。若新长度正好落在页边界（不需要保留任何一部分），后面的页全部删除即可。

### 为什么可以在大对象上做事务

因为 `pg_largeobject` 里就是普通行，所有写入都是通过目录堆的插入、更新与索引更新完成的，并且都带的是当前事务的事务号。回滚时这些行的改动一并撤销。也正因为如此，读的时候走的是索引扫描 + 快照（由 `inv_open` 决定），写的时候用瞬时快照定位要改的行 —— 这与其他系统表的访问方式完全一致。

## 边界与常见误解


- 以为大对象是一种特殊的大字段：不是。它是独立对象（有 OID 与权限），通过 seek/read/write 接口访问，与表列里的 TOAST 值是两套机制。
- 以为创建大对象时会分配数据页：不会，创建只写 metadata 行，对象可以是零长度，数据页等第一次写入才出现。
- 以为数据在文件的某个区域：不是，它在 `pg_largeobject` 表的行里。
- 以为读一个从未写过的范围会报错：不会，空洞按字节零返回。
- 以为写入总是从页边界开始：不是。当前 `offset` 可以在页中间，代码会把页内偏移纳入计算，页的其余部分保留原来的数据。
- 以为块的边界就是写入的边界：写入确实在每个块末尾断开（一次写操作可能跨多块），这是实现中的自然分段。
- 以为 `INV_WRITE` 的句柄不能读：能读，历史约定如此，写标志同时包含读标志。
- 以为 `inv_open` 用的总是当前活动快照：写句柄不是，它用瞬时快照（`snapshot = NULL`），以便定位要更新的行时不看旧版本。
- 以为权限检查发生在每次读写：从 v11 起在打开时就检查了，描述符的 flags 表示「已经获准」。
- 以为大对象大小可以任意：受 `MAX_LARGE_OBJECT_SIZE` 限制，与页号字段的宽度有关。
- 以为每次读写都要重新打开两张系统表：事务内第一次用时会懒打开并挂在顶层资源拥有者上，同一事务内复用。
- 以为改了就要另开事务才看得到：写完调用了 `CommandCounterIncrement`，本事务后续操作已可见。

## 关键取舍


- **稀疏页表表示大对象，而非一条连续、必须完整分配的存储对象。** `inv_read` 将缺失页区读作零，`inv_write` 可跨空洞写入并只创建实际涉及的分片。放弃连续文件式直接寻址的简单性，以利用 catalog 行、索引与事务更新；缺点是随机定位依赖索引扫描，且每个页块有 tuple/index 元数据开销。
- **写描述符用瞬时快照，读描述符保留活动快照。** 源码事实：`inv_open` 对写请求将 snapshot 设为 NULL；读请求取 `GetActiveSnapshot()`，API 注释还要求 snapshot 若需跨调用存活必须注册/延长生命周期。此区分避免写操作用旧快照来定位要更新的数据，同时让读语义由调用者的活动快照决定。
- **每个大对象数据页的逻辑块大小取 `LOBLKSIZE`，而非尽量填满堆页。** `large_object.h` 定义其为 `BLCKSZ / 4`，源码注释说明此选择有利于部分页写入减少 tuple 更新，并且页 tuple 足以触发 inline compression 机会；代价是页内留白和较多分片条目，换来更新局部化与客户端常用幂次块传输的适配。

- **用系统表存数据（每块一行）**：直接获得事务、快照、权限与恢复语义；代价是行与索引的开销、随机访问要查索引。
- **块大小取页的四分之一**：更新时改动的范围小、与客户端常见的块大小对齐、行内压缩有机会；代价是每对象的数据行更多。
- **稀疏页表**：允许空洞与不连续写入；代价是读时必须补零，且要处理「下一个已有页更靠后」的情形。
- **写句柄用瞬时快照**：定位要更新的行不能用旧快照；代价是写句柄的可见性与读句柄不同。
- **打开时一次检查权限**：避免每次读写重复查 ACL；代价是权限在句柄存活期间即使被撤销也不会立即发现。
- **关系懒打开并挂到顶层资源拥有者**：一次事务的多次调用共享；代价是生命周期的管理靠资源拥有者而不是描述符自己。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/storage/large_object/inv_api.c` | `inv_create` | 创建逻辑对象 metadata、owner 依赖并推进 command counter |
| `src/backend/storage/large_object/inv_api.c` | `inv_open` | 选择读/写 snapshot、验证存在与 ACL，并初始化游标描述符 |
| `src/backend/storage/large_object/inv_api.c` | `inv_write` | 按页号更新或插入分片，处理页内位置与间隙零填充 |
| `src/backend/storage/large_object/inv_api.c` | `inv_read` | 有序读取页分片、对稀疏缺页输出零并推进游标 |
| `src/backend/catalog/pg_largeobject.c` | `LargeObjectCreate` | 在 metadata catalog 中建立无数据页的逻辑对象记录 |
| `src/include/catalog/pg_largeobject.h` | `FormData_pg_largeobject` | 定义数据页 tuple 的 OID、页号与变长 bytea 字段及唯一索引键 |

- `src/include/storage/large_object.h`：`LargeObjectDesc`、`IFS_RDLOCK`/`IFS_WRLOCK`、`LOBLKSIZE` 与 `MAX_LARGE_OBJECT_SIZE`。
- `src/backend/storage/large_object/inv_api.c`：`inv_create`、`inv_open`、`inv_read`、`inv_write`、`inv_truncate`、`inv_drop`、`inv_getsize`、`open_lo_relation`。
- `src/backend/catalog/pg_largeobject.c`：`LargeObjectCreate` 与 metadata 表的操作。
- `src/backend/commands/largeobject.c` 与 `src/backend/libpq/be-fsstubs.c`：SQL/协议层的调用入口。

## 与主核 / AI 的关系


暂无直接对应。大型内容若选择显式对象 API，调用方必须管理 OID、ACL 与事务游标；不要把它和自动 TOAST 外置混称为同一存储路径。

大对象是「用现成的持久化抽象搭出上层结构」的一个好例子：能回滚、能并发、能鉴权、能恢复的文件系统，全部由「把文件和它的块放进表」得到，没有为它开发新的日志或缓冲机制。它的代价也很清楚：每个结构都是一行，于是有了行头、索引和行数的一切开销。判断某种新数据该不该这样存放，关键看它能否接受「一个元素一行」的元数据/行数据代价，以及它是否真的需要把每个元素都纳入事务。

## 参考


- [PostgreSQL 官方源码：大对象 API](https://github.com/postgres/postgres/blob/master/src/backend/storage/large_object/inv_api.c) —— 支撑打开权限、游标读写、稀疏页与事务 catalog 更新
- [PostgreSQL 官方源码：大对象 catalog 结构](https://github.com/postgres/postgres/blob/master/src/include/catalog/pg_largeobject.h) —— 支撑分片 tuple 字段与 `(loid,pageno)` 索引
- [PostgreSQL 官方源码：大对象 metadata 创建](https://github.com/postgres/postgres/blob/master/src/backend/catalog/pg_largeobject.c) —— 支撑逻辑对象从 metadata 记录起始

- [PostgreSQL 官方文档：大对象](https://www.postgresql.org/docs/current/largeobjects.html)
- [PostgreSQL 源码：inv_api.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/large_object/inv_api.c)
- [PostgreSQL 源码：large_object.h](https://github.com/postgres/postgres/blob/master/src/include/storage/large_object.h)
- [PostgreSQL 源码：pg_largeobject.c](https://github.com/postgres/postgres/blob/master/src/backend/catalog/pg_largeobject.c)

