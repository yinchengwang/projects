---
project: sonic
feature: flusho-object-batch-erase
title: "把一个对象从 KV 里抹掉的三跳与一次写批：集合不在、对象号不在、只是取不到词表，这三种情形都回零；而写批失败只打日志"
page_type: feature
schema_version: 2
refs:
  - path: core/src/executor/flusho.rs
    symbols: [flusho, WriteBatch, lock_read_access, acquire, executor_kv_lock_write, access_read_write, get_oid_to_iid, get_iid_to_terms, batch_flush_bucket, write, count_flushed]
  - path: core/src/executor/types.rs
    symbols: [QuerySearchLimit, QuerySearchOffset, QueryGenericLang, QueryMatchScore, QueryResultScore, QueryMetaData, ListMetaData, PushAssumeNew]
  - path: core/src/executor/mod.rs
    symbols: [Executor, app_conf, kv_pool, fst_pool, dynamic_conf_store]
---

# 把一个对象从 KV 里抹掉的三跳与一次写批：集合不在、对象号不在、只是取不到词表，这三种情形都回零；而写批失败只打日志

## 先讲个场景

`FLUSHO` 的意思是「清空一个对象」。要从 KV 里抹掉的东西有：这个对象自己的几条映射（外部号 → 内部号、内部号 → 外部号、内部号 → 词表），以及它在每个词上挂的那条记录。

**它要读三次、写一次**：先读「外部号对应哪个内部号」、再读「这个内部号有哪些词」、然后交给一个批处理助手去生成要删的键、最后一次写批。


第二层麻烦在**「要删的键分布在好几处」**：外部号到内部号、内部号到外部号、内部号到词表、每个词上的记录——**四类键**。

而 `QueryMetaData` 里那个 `QueryGenericLang` 是三个元数据里唯一「不是数字」的——**它带两个变体**（启用某语言、或显式关闭）。

再补一句：这三跳的顺序不能换——**先拿到内部号才能查它的词表**。

再看一眼那条注释：「if it does not exist, there is nothing to be flushed」——**它把 `None` 解释成「没有东西需要清」。**

以及那条「缓存最近一个假定的新对象号」——**它只解决续写问题、与清空无关**。
## 一句话职责

`Executor::flusho(collection, bucket, oid)` 取 KV 池的读守卫、acquire 存储、取存储的写锁，`get_oid_to_iid` → `get_iid_to_terms` → `batch_flush_bucket(&mut batch, iid, oid, &iid_terms)` → `write(batch)`，返回被清掉的键数；**任一跳落空都返回 `Ok(0)`**。

## 机制是什么

### 两道门都用「拿不到就给零」

```
if let Ok(kv_store) = self.kv_pool.acquire(false, collection, None, |_| {}) {
    let Some(kv_store) = kv_store else { ...; return Ok(0); };
```

**`acquire` 返回的是一个 `Result<Option<...>, ...>`**——`Err` 与 `Ok(None)` 是两回事。**这段把它拆成两层**：`if let Ok(...)` 外层挡住错误，`let Some(...) else` 内层挡住「没有」。

**「集合不存在」被当成一种正常情形**（打一条 debug 日志「consider ... empty」、返回 0）——**不是错误**。

第二道门是对象号：

```
if let Ok(iid_value) = kv_action.get_oid_to_iid(oid) {
    if let Some(iid) = iid_value { ... }
```

**同样的两层**：读错误进 `else` 打错误日志、`None` 则只是跳过。**而整条函数在最后 `Err(())`**——那条 `Err` 只在两层都失败（读错误）时到达。

### 取词表那一跳的降级

```
let iid_terms = {
    if let Ok(iid_terms_value) = kv_action.get_iid_to_terms(iid) {
        iid_terms_value.unwrap_or_default()
    } else {
        tracing::error!("failed getting flusho executor iid-to-terms");
        Vec::new()
    }
};
```

**这里把「取不到词表」也降级成空表**——**不是回零、而是继续往下走**。

**这条与第一、二跳不同**：前两跳拿不到就 `return Ok(0)`；这一跳拿不到反而用空表继续、仍然去生成那个批处理。**于是「读失败」在这里被当成「没有词」**。

### 单次写批返回一个数

```
let mut batch = WriteBatch::default();
let batch_count = kv_action.batch_flush_bucket(&mut batch, iid, oid, &iid_terms);
if kv_action.write(batch).is_ok() {
    count_flushed += batch_count;
} else {
    tracing::error!("...");
}
return Ok(count_flushed);
```

**四条**：新建一个空批次、让助手把它填满、写成功就把那个数累进 `count_flushed`、失败打日志。

**`count_flushed` 初始为 0，并且只加一次。**「累加」这个写法看着像循环、其实只跑一遍——**它来自「一个对象一个批」这个结构**。

<figure class="wiki-viz" data-viz="sonic-f24-flusho-hop-and-batch" data-kind="flow-chart" data-title="一个对象被清空，五步都在一个批次里"></figure>


把这两层放在一起看，这一页的主题是**「用小函数把四类键的删除塞进一个批次」**：解析在 `flusho` 里、拼键在助手里、写出由 `write(batch)` 做。

`batch_flush_bucket` 这个名字里带 `batch`——**它填一个批次而不是自己写**。写出那一步由调用方做。

`Result<Option<...>>` 那次 `acquire` 的返回值与「集合是否存在」是两层——**代码把它拆成外层 `Ok` 与内层 `Some`，这就是前面说的两道门**。

四类键的删除交给同一个助手——**这条「集中拼键」让 `flusho` 只管解析与计数**。
## 数据结构长什么样

### `flusho` 的三个参数与两个返回值

| 项 | 类型 | 含义 |
|---|---|---|
| `collection` | `StoreItemPart` | 集合名 |
| `bucket` | `StoreItemPart` | 桶名 |
| `oid` | `StoreObjectOid` | 外部对象号 |
| 返回 | `Result<u32, ()>` | 清掉的键数 / 语意错误 |

**错误类型就是 `()`**——**没有任何关于「为什么失败」的信息**。这在整个 executor 层是普遍形态（`counto`、`flushb`、`flushc` 都是 `Result<T, ()>`）。

**`u32` 这个计数的含义要注意**：它来自 `batch_flush_bucket` 的返回值——**那个助手它自己怎么数，这段代码没交代**。于是「这个数是不是等于被删的键数」要看那个助手的实现。

### 三个批次里被删的东西

那四样（对象号那几条映射与每个词上挂的记录）**并不是分四次删的**——它们都进了同一个 `WriteBatch`。**这条「一个对象一次写批」的好处在原子性**：批要么全写、要么全不写。

**而「助手拿走了 `iid`、`oid` 与词表三样」**——**这三样正是生成删除所需键所缺的信息**。助手内部怎么拼那些键，从这里看不到。

### `types.rs` 里的一批类型别名

```
pub type QuerySearchLimit = u16;
pub type QuerySearchOffset = u32;
pub type QueryMatchScore = f32;
pub type QueryResultScore = f32;
pub type QueryMetaData = (Option<QuerySearchLimit>, Option<QuerySearchOffset>, Option<QueryGenericLang>);
pub type ListMetaData = (Option<QuerySearchLimit>, Option<QuerySearchOffset>);
```

**它们全是「文档级别名」**——把 `u16`、`u32`、`f32` 这类语义模糊的原始类型细分到用途。**「limit 是 `u16`」这条说不清是为什么**（可能是协议里的字段宽度）。

**`QueryMetaData` 是一个三元组**——三个可选值各是「限、偏移、语言」。**用元组而不是结构体**：于是读它的人要按位置记。而 `ListMetaData` 是两个可选值的二元组（少了语言那一项）。**「查询多一个语言元数据、列表不需要」**是这两者的差别。


### `Result<u32, ()>` 这个签名的**两层**含义

`u32` 是「清掉了多少」，`()` 是「出错了、但说不出为什么」。**这条签名让调用方只能看到两个粗粒度结果**——于是「错误」在这里被压缩成一个布尔。

**而在 executor 层这是统一形态**：`counto`、`flushb`、`flushc`、`flusho` 都返回 `Result<..., ()>`。**错误的细节全在日志里、不在返回值里。**

### `Executor` 的字段与这一个函数用到的

`Executor` 有四个主要字段（`app_conf`、`kv_pool`、`fst_pool`、`dynamic_conf_store`）与一个「最近那个假定的新对象号」缓存。**`flusho` 只用 `kv_pool`**——它不碰 FST、也不碰动态配置。

**那条 `last_assumed_new_oid` 的注释**提到了 issue #405：用 `NEW` 推的数据若大于缓冲区会被拆成多个内部号，于是记下「最后一个假定的新对象号」让它续写能复用。**这条与 `flusho` 无关，但它是这个结构上的另一个状态。**

`Execute::flusho` 的这个签名里没有 `limit`、没有 `offset`——**它是一个「全量清」的操作，不参数化范围**。

两个 `StoreItemPart` 类型的参数——**它们带生命周期、是借用的**（与 `StoreObjectOid` 一样）。

`flusho` 不碰 FST——**它只删 KV**。**FST 那边的词表由 consolidate 处理**（见 `e02`）。

那几个 `Option` 字段里只有语言是枚举——**其余全是数字**。
## 怎么实现的

### 三个守卫的取得顺序

取词表与 aquire 之间隔着一个 `executor_kv_lock_write!` 宏——**它取得的是「存储的写锁」，而最上面那行 `let _kv_read_guard = self.kv_pool.lock_read_access();` 取得的是「池的读守卫」**。两条锁的粒度不同：

- **池的读守卫**：防止池里的东西被整体抹掉；
- **存储的写锁**：防止同时有别的写者改这个存储。

**「池读 + 存储写」这个组合与 `flushb` 相同**——因为两者都是「不删池、只写存储」。

### 那句注释说明了为什么要这道读守卫

「Important: acquire database access read lock, and reference it in context. This prevents the database from being erased while using it in this block.」

**大意**：把守卫绑成 `_` 开头的局部变量、只为让它活到函数结束——**于是这个块被使用期间，数据库不会被别的操作抹掉**。

<figure class="wiki-viz" data-viz="sonic-f24-guard-combination" data-kind="matrix-grid" data-title="池的读守卫与存储的写锁"></figure>


`flusho` 里那句 `if let Ok(iid_terms_value) = ... { iid_terms_value.unwrap_or_default() }`——**两层都兜到了**：`Ok(None)` 变空表、`Err` 也变空表。**于是一个干干净净的「取不到」在两者上无法区分。**

`count_flushed` 那个数来自 `batch_flush_bucket` 的返回值——**那段代码把它当成「清掉的键数」**。

那条 `tracing::debug` 的消息「collection store does not exist, consider ... from ... empty」——**它顺带给了建议（把它当成空的）**。

`admin` 的那两行——`executor_kv_lock_write!` 与 `access_read_write`——**都是「拿可写的」**。
## 一次操作里数据怎么变

设集合在、桶在、对象 `oid` 在。`get_oid_to_iid(oid)` 得到 `Some(iid)` → `get_iid_to_terms(iid)` 得到那个词表（比如三项）→ `batch_flush_bucket` 把批次填满、返回某个数（比如 7）→ `write(batch)` 成功 → `count_flushed = 7` → 返回 `Ok(7)`。

若对象不存在：`get_oid_to_iid` 返回 `Ok(None)` → 不写批 → `count_flushed` 仍是 0 → 返回 `Ok(0)`。**这次调用什么也没做、也没报错。**

若集合不存在：`acquire` 给出 `Ok(None)` → 打 debug 日志 → 立即 `return Ok(0)`。**这时连对象号都没读。**

若取词表那一跳是 `Err`：打一条 error、用空 `Vec` 继续 → 仍然调 `batch_flush_bucket` → **于是它拿到的是一个「没有任何词」的词表**——那个助手仍可能删掉对象自己的那几条映射。

若 `write(batch)` 失败：打 error → `count_flushed` 仍是 0 → 返回 `Ok(0)`。**这条与「对象不存在」得到相同的返回值。**


第六条是「`oid` 在、但它的词表是空」：`get_iid_to_terms` 返回 `Some(空表)` → 助手拿空表 → 仍可能删掉对象那几条映射。**这次清空仍然会动到键，只是没有词上的记录可删。**

第七条是「`get_oid_to_iid` 返回 `Err`」：进 `else` 打一条 `failed getting flusho executor oid-to-iid` → **不 `return`，而是落到函数末尾的 `Err(())`**。**于是读错误走的是那条路径。**

第八条是「`acquire` 返回 `Err`」：外层 `if let Ok(...)` 不成立、落到函数末尾 `Err(())` → 打也没打日志。**这条路径连错误日志都没有。**

第九条是「`acquire` 返回 `Ok(None)`」：内层 `let Some(...) else` 执行、打 debug、立即 `return Ok(0)`。**这条路径与上一条的分界就是那个 `Result<Option<...>>` 的两层。**

第十条是「一次 `flusho` 被调用两次、同一个对象」：第二次 `get_oid_to_iid` 得 `None` → `Ok(0)`。**第一次已经把它删掉了。**

第十一条是「桶本来就不存在」：`acquire(false, collection, None, |_| {})` 那里第三个参数是 `None`——**容器是「集合级」的，桶在后面按名取**。

第十二条是「`bulk` 走同一条路吗」：本页没讲——**`flusho` 只管单对象**，桶级或集合级各有自己的函数（`flushb`/`flushc`）。

第十三条是「`count_flushed` 在写入之前就已加过？」：**不**——那行 `count_flushed += batch_count` 在 `write` 成功的分支里。**于是写失败时它没加。**

第十四条是「助手就会返回多少」——**这个数由助手决定**，本页不展开它的内部计数方式。

第十五条是「`count_flushed` 的零」：若对象在、词表也在、但助手没生成任何键，返回的就是 `Ok(0)`。
## 关键取舍

- **两道门都「拿不到给零」。** 对象不存在是正常结果；代价是调用方分不清「没东西」与「删了但删掉零个」。
- **集合不存在时提前回零。** 省掉了后续读；代价是「有没有打开过存储」从返回值看不出来。
- **取词表失败降级成空表继续。** 不中断整条；代价是会拿着一份空词表去生成删除键。
- **一个对象一个写批。** 原子性；代价是逐对象提交而不是逐桶批量。
- **`count_flushed` 只加一次。** 结构上只跑一遍；代价是那个名字让人以为在累加多次。
- **写批失败只打日志。** 不 panic；代价是返回值与「什么都没发生」相同。
- **错误类型是 `()`。** 简单；代价是无法从返回值区分失败原因。
- **元数据用元组。** 简短；代价是按位置读、没有字段名。


八条取舍的共同背景是**这是一条少见的写路径**：它要读三跳才能知道该删什么。于是「解析结果缺失就回零」比「报错」更省——**但代价是不同原因落到同一个返回值上**。

另有一条：`flusho` 的写走的是 `access_read_write`（读写视图）——**与 `counto` 的 `access_read_only` 不同**。

上面八条里最有意思的一条是**「同一个返回值覆盖了四种情形」**：对象不存在、词表空、写失败、以及写成功但助手返回零。**调用方只能看到 `Ok(0)`。**

这也解释了为什么这个函数被标成「`Result<_, ()>`」——**一旦决定「错误没有细分信息」，日志就承担了全部诊断责任**，而日志有四处：debug 两、error 两。
## 边界与常见误解

- **对象不存在返回 `Ok(0)`。** 不是 `Err`。
- **取词表失败时用空表继续。** 与第一、二跳的「回零」不同。
- **写批失败后仍返回 `Ok(0)`。** 与「没东西可删」结果相同。
- **`count_flushed` 只加一次。** 它不是循环累加。
- **`QueryMetaData` 是三元组。** 按位置分别是限、偏移、语言。
- **`ListMetaData` 没有语言那一项。** 列表不需要它。
- **错误类型就是 `()`。** 没有原因信息。

- **词表为空时仍会删掉对象自身的映射。** 那几条映射与词无关。
- **`get_oid_to_iid` 的读错误会落到 `Err(())`。** 与「没有这个对象」的 `Ok(0)` 不同。
- **`acquire` 出错时无日志。** 落到末尾的 `Err(())`。
- **`Ok(None)` 与 `Err` 是两回事。** 前者 `Ok(0)`、后者 `Err(())`。
- **同一对象二次清空得 `Ok(0)`。** 已经删过。
- **`acquire` 先拿「集合级」的容器。** 桶在之后按名取。
- **`count_flushed` 只在写成功后累加。** 写失败分支不碰它。
- **桶级/集合级有各自的函数。** `flusho` 只管单对象。
- **那个计数由助手决定。** 本页不展开它怎么数。
- **助手没生成任何键时返回值也是 0。** 与「没东西可删」不分。
- **`executor_kv_lock_write!` 是「拿可写的」。** 与读守卫是两把锁。
- **「不存在」与「清空」在这个返回值里同形。** 这段话的注释也说明了这点。
- **同一次清空里四次读：两道门、两跳。** 第三次读失败只降级。
## 源码落点

- [两道门：集合与对象号](/D:/opensource-repos/search/sonic/core/src/executor/flusho.rs#L23-L45)：`let Some(kv_store) = kv_store else { ... return Ok(0) }`、`if let Ok(iid_value) = kv_action.get_oid_to_iid(oid)`。
- [取词表的降级](/D:/opensource-repos/search/sonic/core/src/executor/flusho.rs#L47-L55)：`get_iid_to_terms` 的 `unwrap_or_default()` 与 `else` 里 `Vec::new()` 加 error 日志。
- [一次写批与计数](/D:/opensource-repos/search/sonic/core/src/executor/flusho.rs#L57-L68)：`WriteBatch::default()`、`batch_flush_bucket(&mut batch, iid, oid, &iid_terms)`、`if kv_action.write(batch).is_ok()`。
- [失败的两条路](/D:/opensource-repos/search/sonic/core/src/executor/flusho.rs#L69-L76)：`else` 里打 error、`Err(())` 的到达条件。
- [三个守卫的取得](/D:/opensource-repos/search/sonic/core/src/executor/flusho.rs#L17-L37)：`let _kv_read_guard = self.kv_pool.lock_read_access();`、`executor_kv_lock_write!(kv_store);`、`access_read_write(bucket)`。
- [类型别名与元数据元组](/D:/opensource-repos/search/sonic/core/src/executor/types.rs#L10-L24)：`QuerySearchLimit` 等六个别名、`QueryMetaData` 三元组、`ListMetaData` 二元组。
- [Executor 的四个字段](/D:/opensource-repos/search/sonic/core/src/executor/mod.rs#L24-L40)：`app_conf`、`kv_pool`、`fst_pool`、`dynamic_conf_store` 与 `last_assumed_new_oid` 的 issue #405 注释。

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)：`core/src/executor/flusho.rs`、`core/src/executor/types.rs`、`core/src/executor/mod.rs`，本页所有符号的出处。
- [RocksDB `WriteBatch`](https://github.com/facebook/rocksdb/wiki/Basic-Operations)：本页只用它确认「一个 `WriteBatch` 里的操作作为一个整体写出」这条语义。

## 与主核 / AI 的关系

这是「把一个对象从 KV 里清掉」的一条短路径：两层门、三次读（其中第三次只降级）、一次写批。需要记住的三条边界是——三道门落空都得到 `Ok(0)`（其中取词表失败是继续而不是回零）、写批失败也只返回 0、以及错误类型是 `()` 不携带原因。把第一条当成「返回 0 代表对象不存在」，会在一次写批失败后把「删掉了零个」与「写失败」看成同一件事。
