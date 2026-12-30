---
project: sqlite
feature: schema-cookie
page_type: feature
schema_version: 2
refs:
  - path: src/build.c
    symbols: [sqlite3ChangeCookie]
---

# 模式版本与缓存失效

<figure class="wiki-viz" data-viz="sqlite-a04-schema-cookie" data-kind="flow-chart" data-title="SQLite 模式 cookie：写侧递增、读侧比对、失效后重编译"></figure>

## 一句话职责

模式 cookie 是 SQLite 用来判断「我缓存的模式是不是已经过期」的一个 32 位计数器：模式变更时递增它，其他连接在每次执行语句时比对它，不一致就丢弃自己的模式缓存并重编译语句。

## 先讲个场景

假设两个连接连着同一个库文件。A 先准备了一条 `SELECT * FROM t`，把它编译成一段 VDBE 程序，程序头里记着「基于第 17 版模式」。随后 B 执行 `ALTER TABLE t ADD COLUMN z`，模式变了 —— 文件头偏移 40 的 cookie 变成 18。A 下次 `sqlite3_step()` 时会先发现：我手里的程序是按 17 版编译的，磁盘上已经是 18，得把语句丢了重来。这就是模式 cookie 的全部作用：一个便宜到极点、但足够让每个连接的语句知道「世界变了」的版本号。

如果没有它，A 会拿着一段只为旧表结构生成的列偏移继续执行，读出错误的列、甚至越界。SQLite 有多连接共享一个文件、每连接各自缓存已编译语句这条设计，就必须有一个能被别的连接改动的标记，而且这个标记要放在一个所有连接都会读到的地方 —— 文件头第 40 字节。

这一页讲三件事：cookie 在哪、怎么写、怎么被比对；以及「失效之后」为什么不是直接重载模式、而是要条件性地重置，最后靠 `sqlite3Step` 的循环自动重编译。

## 数据结构长什么样

cookie 有两个副本、三种形态：

- **磁盘副本**：数据库文件头里偏移 36 开始是 meta 数组，共 16 项（`SQLITE_N_BTREE_META`），每项 4 字节大端。下标 1 即 `BTREE_SCHEMA_VERSION`，偏移就是 `36 + 1*4 = 40`。读用 `sqlite3BtreeGetMeta()`，写用 `sqlite3BtreeUpdateMeta()`，两者都是 `get4byte`/`put4byte` 按 `36 + idx*4` 取址。
- **内存副本**：每个连接每个库一个 `Schema`，里面有 `u32 schema_cookie` 和 `u32 iGeneration`。前者是磁盘上那个数的镜像，在 `sqlite3InitOne()` 读模式时从 `meta[BTREE_SCHEMA_VERSION-1]` 抄过来，在 `OP_SetCookie` 执行时同步更新；后者是进程内「模式被清空重载」的世代计数，由 `sqlite3SchemaClear()` 递增。
- **程序里的编译期常量**：每条语句编译时，把 `pSchema->schema_cookie` 放进 `OP_Transaction` 的 P3、把 `iGeneration` 放进 P4。运行时这两个值会被拿来和「现在文件头里的」比。

三者的关系是：磁盘 cookie 是跨连接的信号，内存 `iGeneration` 是本连接内部「清过缓存」的补充信号，程序里的常量是「我编译时看到的世界」。写侧在触发 `sqlite3ChangeCookie` 时改的是内存副本并生成指令，落盘发生在执行该指令时，改动还有 p5 这个「人为偏移」用来强制制造不一致（`PRAGMA schema_version` 写入就把 p5 置 1）。

结构一个直观的对应是：`sqlite3CodeVerifySchema()` 把库号记进 `pToplevel->cookieMask`，`sqlite3FinishCoding()` 对掩码里每个库发一条 `OP_Transaction` 带上 cookie 与 generation；所以「哪些库的 cookie 被比对」是编译期就定死的，不是运行期现查。

### 两个副本在什么时候会不一致

正常情况下内存 `schema_cookie` 与磁盘文件头的那个数相等。但在 `PRAGMA schema_version=N` 写入时，语句把 `OP_SetCookie` 的 `p5` 置 1，于是内存副本被写成 `p3 - p5`，特意与磁盘值错开一格 —— 下一次事务开始的比对必然命中，从而强制触发一次模式重置。这是「人为制造不一致」的用法，也是为什么 `OP_SetCookie` 的注释要专门解释 `p5` 的含义。

### meta 数组与版本号下标

文件头偏移 36 之后是 16 个 4 字节 meta 项（`SQLITE_N_BTREE_META`），其中 `BTREE_SCHEMA_VERSION` 是下标 1（偏移 40），其余是文件格式号、最大页数、变更计数、丢失与损坏计数等。它们共用 `sqlite3BtreeGetMeta` / `sqlite3BtreeUpdateMeta` 这两个按 `36 + idx*4` 取址的函数，cookie 只是其中一格，所以读写 API 是通用的、没有为 cookie 单独开接口。

### 一个连接会同时拥有多个 Schema

`db->aDb[]` 里每个数据库（main、temp 以及 ATTACH 进来的库）各有一个 `Schema`，所以 cookie 与 `iGeneration` 都是 per-database 的。`sqlite3CodeVerifySchema(db, iDb)` 登记的是库号而不是指针，校验时也按 `pOp->p1` 这个库号去取 `db->aDb[pOp->p1].pSchema`；把一个库的缓存重置不会波及其他库，`sqlite3ResetOneSchema(db, iDb)` 正是只清一个库的入口，而 `sqlite3ResetAllSchemasOfConnection` 才清全部。

## 一次操作里数据怎么变

以 `ALTER TABLE t ADD COLUMN z` 为例，一次模式变更从触发到别的连接察觉，完整的数据流动是：

① 执行 DDL 的连接在 `src/build.c` 里走到 `sqlite3ChangeCookie(pParse, iDb)`，它生成一条 `OP_SetCookie(iDb, BTREE_SCHEMA_VERSION, old+1)`；② VDBE 执行这条指令，调 `sqlite3BtreeUpdateMeta()` 把新值写进文件头偏移 40，同时把内存 `pSchema->schema_cookie` 更新为 `p3 - p5`，置 `DBFLAG_SchemaChange`，并清外键触发器缓存；③ 若改的是 TEMP 库（`pOp->p1==1`），还会 `sqlite3ExpirePreparedStatements` 把本连接已编译语句作废；④ 另一连接 A 的语句下次执行到 `OP_Transaction` 时，`sqlite3BtreeBeginTrans` 把文件头偏移 40 的 4 字节读进 `iMeta`；⑤ 比对 `iMeta != pOp->p3 || pSchema->iGeneration != pOp->p4.i`，不相等就设 `SQLITE_SCHEMA`，并在 `pSchema->schema_cookie != iMeta` 时调 `sqlite3ResetOneSchema` 清掉这一个库的模式缓存；⑥ `sqlite3_step()` 捕获到 `SQLITE_SCHEMA`，循环调用 `sqlite3Reprepare()` 重编译，`sqlite3VdbeSwap()` 换上新程序，`sqlite3_reset` 后重新 step，直到成功或超过 `SQLITE_MAX_SCHEMA_RETRY`。

这条链里真正改了持久状态的是第②步的一个 4 字节整数；其余全是内存里的标记与重编译。

### 为什么程序里的常量能代表「编译时的世界」

`sqlite3CodeVerifySchema()` 只记库号，真正的校验指令是在 `sqlite3FinishCoding()` 里统一发出的：对 `cookieMask` 中每个置位的库发一条 `OP_Transaction`，把当时 `pSchema` 里的 cookie 与 `iGeneration` 塞进 P3/P4。因此常量取的是「编译这条语句那一刻」的快照；之后若有别的连接改了模式，快照与磁盘就分叉了，分叉在运行时那次比对才被发现，而不是在编译时。

### 失效之后不是立刻重来

发现 `SQLITE_SCHEMA` 后，先走的是 `sqlite3ResetOneSchema()`；但该函数在 `nSchemaLock!=0` 或有别的活跃 VDBE 占用该库时只打 `DB_ResetWanted` 标记。也就是说，模式缓存的清理是被推迟的，真正需要重来的是当前这条语句：`sqlite3_step` 重新编译它、`sqlite3VdbeSwap` 换程序、再 step 一遍。被延迟的重置由后续访问该库的路径补上。

### 从 `sqlite3_step` 返回看这条链的终点

对应用来说，整条链的终点只有两种：语句最终成功，或者重编译耗尽上限后 `sqlite3_step` 返回 `SQLITE_SCHEMA`。`SQLITE_MAX_SCHEMA_RETRY` 默认为 50，循环体里每转一次就 `sqlite3Reprepare` 并 `sqlite3_reset`；如果别的连接不停地改模式，这条语句就可能在重试里来回打转，所以「上限」本身就是这条链的兜底。

## 边界与常见误解

- **以为 cookie 是内容哈希**：它是单值递增，理论上会绕回旧值，源码注释承认这一点并以 2^32 的碰撞概率作为可接受依据。所以不要用它来判断「模式内容是否不同」，它只表达「有变化」。
- **以为 cookie 变了就会重载模式**：比对失败只报 `SQLITE_SCHEMA`，`sqlite3ResetOneSchema` 也只在内存 cookie 与磁盘不一致时才调。源码注释给的理由是虚表模块把数据放在普通表里、会在 `xNext()` 里查询，模式不能在被虚表方法用到时被作废。
- **以为写 cookie 会立即落成一次独立提交**：`sqlite3BtreeUpdateMeta` 要求 `inTrans==TRANS_WRITE`，它随所在写事务一起提交或回滚，所以不存在「cookie 加了但模式没改成」的中间态。
- **以为应用会立刻看到 `SQLITE_SCHEMA`**：`sqlite3_prepare_v2` 系列语句由 `sqlite3_step` 自动重编译重跑，最多 `SQLITE_MAX_SCHEMA_RETRY`（默认 50）次，只有一直失败才把错误抛给应用。
- **以为 `iGeneration` 多余**：只比 cookie 会漏掉「模式被整体清空重载但 cookie 没变」（如 `PRAGMA schema_version` 的绕过场景），两者是取或关系，互相补偿。
- **以为重置会立刻发生**：`nSchemaLock!=0` 或有活跃 VDBE 占用该库时，只置 `DB_ResetWanted` 推迟，由后续再触发。

- **以为 `OP_ParseSchema` 是唯一的重载入口**：它确实会先 `sqlite3SchemaClear` 再 `sqlite3InitOne`，但 `sqlite3ResetOneSchema`、`sqlite3ResetAllSchemasOfConnection` 也能清模式；重载走哪条路取决于触发原因，而不是一个统一入口。
- **以为校验要每次事务都付代价**：只有「编译期登记过需要校验」的库号才在 `cookieMask` 里，`p5` 也只在 `db->init.busy==0` 时置位，初始化读模式阶段不做比对。

## 机制是什么

### 边界：只管版本号

边界（依据条目 `boundary`）：负责模式变更时递增 cookie 值，并让其他连接据此判定自己缓存的模式是否过期；不负责模式本身的增删（K/N 组），不负责语句的重新编译（E 组）。

### cookie 存在两个地方

cookie 存在两个地方：

- **磁盘上**：数据库文件头第 40 字节起的 4 字节大端整数。文件头里 `BTREE_SCHEMA_VERSION` 的下标是 `1`，而 `sqlite3BtreeGetMeta()` 用 `get4byte(&pBt->pPage1->aData[36 + idx*4])` 取值，代入 `idx=1` 正好是偏移 40，与文件格式文档一致。
- **内存里**：每个连接每个库各有一份 `Schema.schema_cookie`（`sqliteInt.h` 的 `struct Schema`），以及配套的 `Schema.iGeneration` 世代计数。

`sqlite3ChangeCookie()` 本身只做一件事：把「当前 cookie + 1」编译进 VDBE 指令流，指令是 `OP_SetCookie`，cookie 槽位是 `BTREE_SCHEMA_VERSION`。真正落盘发生在该指令执行时。

### sqlite3ChangeCookie 只编译指令

需要注意的是这个 cookie 的失效语义是「单值递增」：源码注释明确写出，模式可能被反复改动而 cookie 绕回旧值，撞回同一值的概率是 2^32 分之一，SQLite 认为这个概率足够低，可以接受。

### 单值递增的失效语义

需要注意的是这个 cookie 的失效语义是「单值递增」：源码注释明确写出，模式可能被反复改动而 cookie 绕回旧值，撞回同一值的概率是 2^32 分之一，SQLite 认为这个概率足够低，可以接受。

## 怎么实现的

### 写侧：递增 cookie

`sqlite3ChangeCookie(Parse *pParse, int iDb)` 在 `src/build.c`，函数体只有一条有效语句：

```c
sqlite3VdbeAddOp3(v, OP_SetCookie, iDb, BTREE_SCHEMA_VERSION,
                 (int)(1+(unsigned)db->aDb[iDb].pSchema->schema_cookie));
```

即新值 = 当前内存 cookie 加一。`(unsigned)` 转换让 `INT_MAX` 加一后回绕成 `INT_MIN`，不会溢出成未定义行为。

调用方（全部经 grep 在 `src/` 下确认）：

| 调用点 | 语义 |
|---|---|
| `src/build.c` 的 `sqlite3CreateTable` 相关路径 | 表创建后写入 `sqlite_schema` 行，紧接着递增 cookie |
| `src/build.c` 的 `sqlite3DropTable` 路径 | 删表前递增 cookie |
| `src/build.c` 的 `sqlite3CreateIndex` 路径 | 建索引并 `sqlite3RefillIndex()` 后递增 cookie |
| `src/build.c` 的 `sqlite3DropIndex` 路径 | 删索引后递增 cookie |
| `src/alter.c` 的 `renameReloadSchema` | 重命名后重新加载模式时递增 cookie |
| `src/trigger.c` 的建触发器路径 | 触发器写入 `sqlite_schema` 后递增 cookie |
| `src/trigger.c` 的 `sqlite3DropTrigger` 路径 | 删触发器后递增 cookie |
| `src/vtab.c` 的虚拟表销毁路径 | 销毁虚表后递增 cookie |

### 执行侧：OP_SetCookie

`src/vdbe.c` 的 `case OP_SetCookie:` 做三件事：

1. `sqlite3BtreeUpdateMeta(pDb->pBt, pOp->p2, pOp->p3)` 把新值写回文件头。`sqlite3BtreeUpdateMeta()` 内部用 `put4byte(&pP1[36 + idx*4], iMeta)` 落盘，要求 `p->inTrans==TRANS_WRITE`。
2. 当 `pOp->p2==BTREE_SCHEMA_VERSION` 时更新内存副本：`*(u32*)&pDb->pSchema->schema_cookie = *(u32*)&pOp->p3 - pOp->p5;`，并置 `db->mDbFlags |= DBFLAG_SchemaChange`，同时调 `sqlite3FkClearTriggerCache(db, pOp->p1)`。
3. `pOp->p1==1`（TEMP 库）时调 `sqlite3ExpirePreparedStatements(db, 0)`，把本连接所有已编译语句作废（源码注释标为 Ticket #1644）。

这里 `p5` 是「内部 cookie 与数据库 cookie 的偏移量」。`OP_SetCookie` 的注释写明：`PRAGMA schema_version=N` 会把 `p5` 置 1，于是内部 schema version 与数据库里的 schema version 不相等，从而强制触发一次模式重置。

### 读侧：比对与作废

**编译期埋点。** `sqlite3CodeVerifySchema()`（`src/build.c`）把库号记进 `pToplevel->cookieMask`。真正生成校验代码的是 `sqlite3FinishCoding()` 里的一段循环：对 `cookieMask` 中每个置位的库，发一条 `OP_Transaction`，把 `pSchema->schema_cookie` 放进 P3、`pSchema->iGeneration` 放进 P4。

**运行期比对。** `src/vdbe.c` 的 `case OP_Transaction:` 先调 `sqlite3BtreeBeginTrans(pBt, pOp->p2, &iMeta)`。`sqlite3BtreeBeginTrans()` 在 `src/btree.c`，它把当前文件头偏移 40 处的 4 字节读进 `*pSchemaVersion`：

```c
*pSchemaVersion = get4byte(&pBt->pPage1->aData[40]);
```

（已处于事务中时走 `sqlite3BtreeBeginTrans` 的快速路径，同样读这一处。）

随后 `OP_Transaction` 的校验条件是：

```c
if( rc==SQLITE_OK && pOp->p5 && (iMeta!=pOp->p3 || pDb->pSchema->iGeneration!=pOp->p4.i) )
```

命中即：设错误消息 `"database schema has changed"`，若 `db->aDb[pOp->p1].pSchema->schema_cookie!=iMeta` 则调 `sqlite3ResetOneSchema(db, pOp->p1, p)`，并把 `p->expired = 1`、`rc = SQLITE_SCHEMA`。源码注释里给出了不重载模式的理由：虚表模块常把数据存在普通表里并在 `xNext()` 中查询，如果因为这种过期就丢弃模式，虚表实现方就得随时准备应对 `sqlite3_vtab` 结构被作废。

`pOp->p5` 由 `sqlite3FinishCoding()` 通过 `sqlite3VdbeChangeP5(v, 1)` 置位（条件是 `db->init.busy==0`），所以「初始化读模式」阶段不做这个比对。

### 失效后的重载链路

- `sqlite3ResetOneSchema()`（`src/build.c`）：置 `DB_ResetWanted`、清 `DBFLAG_SchemaKnownOk`；在 `db->nSchemaLock==0` 且没有别的活跃 VDBE 占用该库时，遍历各库调 `sqlite3ExpireStmtsUsingSchema(db, i, pSafe)` 与 `sqlite3SchemaClear(db->aDb[i].pSchema)`。若 `db->nSchemaLock!=0`，重置被推迟，函数注释写明可用 `iDb<0` 再次调用重试。
- `sqlite3ResetAllSchemasOfConnection()`（`src/build.c`）：清所有附加库的 `sqlite3SchemaClear()`，调 `sqlite3ExpirePreparedStatements(db, 0)`，并清 `DBFLAG_SchemaChange|DBFLAG_SchemaKnownOk`。
- `sqlite3SchemaClear()`（`src/callback.c`）在 `DB_SchemaLoaded` 已置位时执行 `pSchema->iGeneration++`，这就是 `iGeneration` 这个「世代计数」的来源。
- `OP_ParseSchema`（`src/vdbe.c`）：`pOp->p4.z==0` 的分支里调 `sqlite3ExpireStmtsUsingSchema()`、`sqlite3SchemaClear()`、`sqlite3InitOne()`，最后置 `DBFLAG_SchemaChange`。
- `sqlite3InitOne()`（`src/prepare.c`）：从文件头读回全部 meta 值，其中 `pDb->pSchema->schema_cookie = meta[BTREE_SCHEMA_VERSION-1]`，把当前磁盘上的 cookie 同步进内存。

### 上层如何处理 SQLITE_SCHEMA

`sqlite3_step()`（`src/vdbeapi.c`）是一个循环：

```c
while( (rc = sqlite3Step(v))==SQLITE_SCHEMA && cnt++ < SQLITE_MAX_SCHEMA_RETRY ){
    ...
    rc = sqlite3Reprepare(v);
    ...
    sqlite3_reset(pStmt);
}
```

`SQLITE_MAX_SCHEMA_RETRY` 在 `src/vdbeInt.h` 中默认定义为 `50`。重编译由 `sqlite3Reprepare()`（`src/prepare.c`）完成，它调 `sqlite3LockAndPrepare()` 重新编译 SQL 文本并用 `sqlite3VdbeSwap()` 换上新程序。

因此实际效果是：`sqlite3_prepare_v2()` 系列的语句遇到模式变更会自动重编译并重跑；只有反复失败超过 `SQLITE_MAX_SCHEMA_RETRY` 次后，`SQLITE_SCHEMA` 才会从 `sqlite3_step()` 返回给应用。

### 顺带一提：PRAGMA schema_version

`src/pragma.c` 的 `case PragTyp_HEADER_VALUE:` 用 `OP_Transaction` + `OP_ReadCookie` / `OP_SetCookie` 实现 `PRAGMA schema_version` 的读写。写入分支把 `aOp[1].p5 = 1`，注释写明这是为了让内部 schema version 与数据库 schema version 不同从而触发一次模式重置。防御模式（`SQLITE_Defensive`）下，写 `BTREE_SCHEMA_VERSION` 会被改成 `OP_Noop`，即被忽略。官方文档在这一节明确标注该 pragma 属于「仅供测试使用，不建议在应用程序中使用」。

## 关键取舍

**取舍一：单值递增而不是内容哈希。** 用一个计数器而不是模式内容的哈希，代价是可能撞回旧值。`sqlite3ChangeCookie()` 上方的注释直接承认这一点，并给出 2^32 的碰撞概率作为可接受依据。换成哈希会让每次模式变更都要重算全部模式内容，成本远高于加一。

**取舍二：cookie 与 iGeneration 双条件。** 校验条件是 `iMeta!=pOp->p3 || pDb->pSchema->iGeneration!=pOp->p4.i`，两者取或。仅靠 cookie 无法发现「模式内容变了但 cookie 没变」的情况（例如 `PRAGMA schema_version` 被绕过，或模式被整体清空重载）；`iGeneration` 由 `sqlite3SchemaClear()` 递增，补偿了这一类。

**取舍三：比对失败时是否重载模式是有条件的。** 只有 `db->aDb[pOp->p1].pSchema->schema_cookie!=iMeta` 才调 `sqlite3ResetOneSchema()`。源码注释给出了理由：虚表模块的数据常存于普通表并在 `xNext()` 内被查询，这种情况下不能让 `sqlite3_vtab` 结构在虚表方法调用中被作废。

**取舍四：重置可被推迟。** `sqlite3ResetOneSchema()` 在 `db->nSchemaLock!=0` 或有别的活跃 VDBE 使用该库时只打 `DB_ResetWanted` 标记，不立即清缓存。这避免了正在运行的语句踩到半清空的状态，代价是需要后续再触发一次重置。

**取舍五：自动重编译有次数上限。** `SQLITE_MAX_SCHEMA_RETRY` 默认为 `50`（`src/vdbeInt.h`）。超过后 `SQLITE_SCHEMA` 直接抛给应用，而不是无限重试。这避免了模式被反复改动时的活锁。

**取舍六：写入必须落在写事务内。** `sqlite3BtreeUpdateMeta()` 断言 `p->inTrans==TRANS_WRITE`，`OP_SetCookie` 也断言 `p->readOnly==0`。cookie 的持久化因此天然受事务原子性保护，不存在「cookie 已递增但模式改动未提交」的中间态。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| src/build.c | `sqlite3ChangeCookie` | 生成「cookie 加一」的 `OP_SetCookie` 指令，cookie 槽位为 `BTREE_SCHEMA_VERSION` |
| src/build.c | `sqlite3CodeVerifySchema` | 把需要校验 cookie 的库号记入 `cookieMask` |
| src/build.c | `sqlite3CodeVerifySchemaAtToplevel` | `cookieMask` 的实际写入点，并按需打开 TEMP 库 |
| src/build.c | `sqlite3ResetOneSchema` | 重置单个库的模式缓存，必要时推迟 |
| src/build.c | `sqlite3ResetAllSchemasOfConnection` | 重置本连接全部附加库的模式缓存 |
| src/build.c | `sqlite3CommitInternalChanges` | 提交后清除 `DBFLAG_SchemaChange` |
| src/vdbe.c | `OP_SetCookie` | 落盘新 cookie、更新内存副本、置 `DBFLAG_SchemaChange`、清外键触发器缓存 |
| src/vdbe.c | `OP_ReadCookie` | 读指定 cookie 值到寄存器 |
| src/vdbe.c | `OP_Transaction` | 读回文件头 cookie 并与编译期常量比对，不符则报 `SQLITE_SCHEMA` |
| src/vdbe.c | `OP_ParseSchema` | 模式重载：`sqlite3SchemaClear()` + `sqlite3InitOne()` |
| src/vdbe.c | `OP_Savepoint` | 回滚到保存点时若发生模式变更，作废语句并重置模式 |
| src/vdbeapi.c | `sqlite3_step` | 捕获 `SQLITE_SCHEMA` 后调 `sqlite3Reprepare()` 重编译重跑 |
| src/vdbeaux.c | `sqlite3ExpirePreparedStatements` | 给所有已编译语句置 `expired` 标记（1 立即、2 建议） |
| src/vdbeaux.c | `sqlite3ExpireStmtsUsingSchema` | 只作废使用指定库模式的语句 |
| src/btree.c | `sqlite3BtreeGetMeta` | 按 `36 + idx*4` 偏移从文件头读 meta 值 |
| src/btree.c | `sqlite3BtreeUpdateMeta` | 按 `36 + idx*4` 偏移把 meta 值写回文件头 |
| src/btree.c | `sqlite3BtreeBeginTrans` | 事务开始时把文件头偏移 40 的 cookie 读给调用方 |
| src/btree.h | `BTREE_SCHEMA_VERSION` | 模式 cookie 在 meta 数组中的下标，值为 `1` |
| src/btree.h | `SQLITE_N_BTREE_META` | meta 项总数，值为 `16`，决定 cookie 下标合法上界 |
| src/sqliteInt.h | `Schema` | 持有 `schema_cookie` 与 `iGeneration` 两个内存态字段 |
| src/callback.c | `sqlite3SchemaClear` | 清模式哈希表，并在已加载时递增 `iGeneration` |
| src/prepare.c | `sqlite3InitOne` | 从文件头读回 cookie 同步进 `pSchema->schema_cookie` |
| src/prepare.c | `sqlite3Reprepare` | 重新编译 SQL 文本并替换原 VDBE 程序 |
| src/vdbeInt.h | `SQLITE_MAX_SCHEMA_RETRY` | 自动重编译次数上限，默认 `50` |
| src/pragma.c | `PragTyp_HEADER_VALUE` | `PRAGMA schema_version` 读写；防御模式下禁止写 cookie |

## 与主核 / AI 的关系

**架构推论：** 主核 `engine/db/` 是从零手写的多模态数据库内核，其目录分层（`storage/`、`wal/`、`index/`、`txn/`、`catalog/`、`query/`、`spi/`）里没有一个与 SQLite 的模式 cookie 对位。SQLite 的 cookie 解决的是「多连接共享一个文件、每个连接各自缓存模式」的问题；主核是单进程内的自有内核，模式由 `catalog/` 层独占持有。

**架构推论：** 若主核未来要支持多连接共享同一存储，需要一个等价的失效信号。最接近的现成参照是 SQLite 的双保险设计——`schema_cookie` 负责跨进程可见的版本号，`iGeneration` 负责进程内清空模式时不被漏掉；只做前者会漏掉「模式被整体重载但版本号没变」的情况。

**架构推论：** AI 侧（AI 应用层）很少直接接触 cookie，但它的影响会以「语句执行时抛出 SQLITE_SCHEMA」的形式出现。嵌入式 SDK（`engine/src/sdk/`）只依赖 SQLite 一个外部库，AI 生成的 SQL 若长期持有 prepared statement，在他人执行 DDL 后会命中这条失效路径，SDK 层若把 `SQLITE_SCHEMA` 直接当错误抛给上层，就会把一次「自动重编译本可解决」的抖动变成硬失败。

## 参考

- [SQLite Database File Format（模式 cookie 位于文件头偏移 40）](https://sqlite.org/fileformat2.html)
- [SQLite Result and Error Codes（`SQLITE_SCHEMA` 与 `SQLITE_MAX_SCHEMA_RETRY`）](https://sqlite.org/rescode.html#schema)
- [SQLite PRAGMA 文档（`PRAGMA schema_version`，标注为仅供测试使用）](https://sqlite.org/pragma.html#pragma_schema_version)
- [sqlite/sqlite 源码：src/build.c](https://github.com/sqlite/sqlite/blob/master/src/build.c)
- [sqlite/sqlite 源码：src/vdbe.c](https://github.com/sqlite/sqlite/blob/master/src/vdbe.c)
