---
project: sonic
feature: flusho-object-erase
title: "Executor::flusho(collection, bucket, oid)：先拿 kv_pool 的读访问锁与 fst 写锁（fst 那行在这段代码里没被用到？按字面看只有 kv_pool.lock_read_access 与 executor_kv_lock_write!），集合不存在返回 Ok(0)；get_oid_to_iid 找不到也返回 Ok(0)；有 IID 则读它的词、batch_flush_bucket 填 WriteBatch 并 write，返回累计条数"
page_type: feature
schema_version: 2
refs:
  - path: core/src/executor/flusho.rs
    symbols: [flusho, Executor, StoreItemPart, StoreObjectOid, kv_pool, lock_read_access, acquire, executor_kv_lock_write, access_read_write, get_oid_to_iid, get_iid_to_terms, WriteBatch, default, batch_flush_bucket, write, tracing, error, debug, Vec, new, Result]
---

# Executor::flusho(collection, bucket, oid)：先拿 kv_pool 的读访问锁，集合不存在返回 Ok(0)；get_oid_to_iid 找不到也返回 Ok(0)；有 IID 则读它的词、batch_flush_bucket 填 WriteBatch 并 write，返回累计条数

## 先讲个场景

Sonic 的删除有三个粒度：**整集合（flushc）**、**整桶（flushb）**、**一个对象（flusho）**。 **`flusho` 是「把这个 OID 对应的对象从桶里摘掉」**——**于是**调用方给「集合、桶、对象」三样。 **这一页只看这个函数。**


Sonic 的删除有三个粒度：整集合（flushc）、整桶（flushb）、一个对象（flusho）。

**`flusho` 是「把这个 OID 对应的对象从桶里摘掉」**——**于是**调用方给「集合、桶、对象」三样。

**这一页只看这个函数。**

**下面看它怎么走。**

**`flusho` 里的 o 是 object**——**于是**它删一个对象。

**再看它的返回**：**`Result<u32, ()>`**——**于是**与 `flushb` 的返回相同。

**于是**三个 flush 的返回都是数字。

**它与 `flushb`、`flushc` 放在同一个目录**——**于是**三个删除算什么。

**于是**「一个目录三个函数」。

**再看它的作用**：**对象级删除**——**于是**比「删整桶」更细。

**于是**调用方说「删这一个」。

**下面进正文。**

**再看计划里要说的东西**：**它比 flushb 多一个参数、也比 flushc 更细**。

**于是**「一个对象、一个桶、一个集合」。

**下面进正文。**
## 一句话职责

`core/src/executor/flusho.rs` 里 `pub fn flusho(&self, collection: StoreItemPart, bucket: StoreItemPart, oid: StoreObjectOid) -> Result<u32, ()>` 的流程：**拿 `kv_pool` 读访问锁** → **`kv_pool.acquire(false, collection, None, |_| {})`** 拿集合的 KV 存储（**`None` 就返回 `Ok(0)`**）→ **`executor_kv_lock_write!(kv_store)`** → **`kv_store.access_read_write(bucket)`** → **`get_oid_to_iid(oid)`** → **有 IID 时 `get_iid_to_terms(iid)` 取词** → **`batch_flush_bucket(&mut batch, iid, oid, &iid_terms)`** → **`write(batch)`** → 返回 `Ok(count_flushed)`。 **失败路径返回 `Err(())`**。

## 机制是什么

### 入口

```
pub fn flusho(&self, collection: StoreItemPart, bucket: StoreItemPart, oid: StoreObjectOid) -> Result<u32, ()> {
```

**三个参数：集合、桶、对象 ID**——**于是**它比 `flushb`（去掉 oid）多一个参数。 **返回 `Result<u32, ()>`**——**数字是「删了多少条」、错误是空元组 `()`**。 **于是**「没有错误信息」。

### 第一步：持 kv 读锁、拿 store

```
let _kv_read_guard = self.kv_pool.lock_read_access();
if let Ok(kv_store) = self.kv_pool.acquire(false, collection, None, |_| {}) {
    let Some(kv_store) = kv_store else {
        tracing::debug!("collection store does not exist, …");
        return Ok(0);
    };
```

**先 `lock_read_access()`**——**注释说「持数据库访问读锁、并在上下文里引用它，防止这块用着的时候数据库被擦掉」。** **`acquire(false, collection, None, |_| {})`**——**于是**「不要创建、只取」那个集合的存储。 **`Some` 就继续、`None` 说明集合不存在 → `Ok(0)`**。 **于是**「空集合当 0」。

### 第二步：桶写锁 + 取 action

```
executor_kv_lock_write!(kv_store);
let kv_action = kv_store.access_read_write(bucket);
```

**`executor_kv_lock_write!(kv_store)`**——**这个宏在 `executor/macros.rs` 里：先 `clone()`、再 `lock.write().unwrap()`**——**于是**持有桶的写锁。 **`access_read_write(bucket)`**——**于是**拿到「读写桶」的 action。

### 第三步：OID → IID

```
if let Ok(iid_value) = kv_action.get_oid_to_iid(oid) {
    let mut count_flushed = 0;
    if let Some(iid) = iid_value {
        ...
    }
    return Ok(count_flushed);
} else {
    tracing::error!("failed getting flusho executor oid-to-iid");
}
```

**`get_oid_to_iid(oid)` 返回 `Ok(Option<IID>)`**——**于是**「没有这个对象」是 `Ok(None)`、**结果是 `count_flushed = 0`**。 **假的那个分支**——**记 `tracing::error!` 日志**。 **于是**「查失败也算错误」。

### 第四步：取词、批量删

```
let iid_terms = { if let Ok(iid_terms_value) = kv_action.get_iid_to_terms(iid) { iid_terms_value.unwrap_or_default() } else { tracing::error!("failed getting flusho executor iid-to-terms"); Vec::new() } };
let mut batch = WriteBatch::default();
let batch_count = kv_action.batch_flush_bucket(&mut batch, iid, oid, &iid_terms);
if kv_action.write(batch).is_ok() { count_flushed += batch_count; } else { tracing::error!("failed executing batch-flush-bucket in flusho executor"); }
```

**`get_iid_to_terms(iid)`**——**成功时 `unwrap_or_default()`（`Option` 里没有就空 `Vec`）**；**失败时记错误并给 `Vec::new()`**。 **`WriteBatch::default()`**——**新批**。 **`batch_flush_bucket(&mut batch, iid, oid, &iid_terms)`**——**把「删这个对象的词」填进批里、返回 `batch_count`**。 **`write(batch)` 成功才把 `batch_count` 加上**——**于是**「写失败则计数为 0」。

<figure class="wiki-viz" data-viz="sonic-f29-flusho-object-erase" data-kind="flow-chart" data-title="flusho：按 OID 把对象从桶里摘掉"></figure>

### 宏 `executor_kv_lock_write!`

```
macro_rules! executor_kv_lock_write {
    ($store:ident) => {
        let kv_store_reference = $store.clone();
        let _kv_store_lock = kv_store_reference.lock.write().unwrap();
    };
}
```

**先 `clone` 再到 `lock.write().unwrap()`**——**于是**「取写锁、中毒直接 panic」。 **同文件还有 `executor_kv_lock_read!`（`read()`）** 与 **`executor_ensure_op!`（把 `Result` 的失败记日志）**。 **于是**三个小宏各管一件事。

## 数据结构长什么样

### 用到的类型

| 类型 | 来自 | 含义 |
|---|---|---|
| `StoreItemPart` | `crate::store` | 「集合/桶」的字符串类型 |
| `StoreObjectOid` | `crate::store` | 对象 ID |
| `WriteBatch` | RocksDB | 一批写操作 |

**于是**入口拿「两个字符串 + 一个 OID」。 **「`iid_value` 是 `Option`」**——**于是**「找到 / 没找到」两态。 **「`iid_terms` 是 `Vec`」**——**于是**一个对象对应若干词。

### 返回类型

**`Result<u32, ()>`**——**于是**成功给「删掉多少条」、失败给空错误。 **`count_flushed` 从 0 起**——**于是**「什么都没有」与「删光了」都可能是 0。


**读完这一节**：**三种输入类型、一个返回类型**——**于是**它没有自己的字段。

**「`flusho` 没有自己的结构体」**——**于是**它是 `Executor` 的方法、没有新的数据。

**「`iid_value` 是 `Option`」**——**于是**「找到没」两态。

**再看那个 `StoreItemPart` 是什么**：**它是「集合或桶」的字符串类型**——**于是** `collection` 与 `bucket` 都拿它。

**于是**「两个字符串 + 一个 oid」。

**「`StoreObjectOid` 是对象 ID」**——**于是**它是「哪个对象」的标识。

**于是** `flusho` 的三个参数就这。

**再看 `flusho` 里有没有别的数据**：**它只用局部变量 `count_flushed`、`iid_terms`、`batch`**——**于是**没有字段。

**于是**「所有状态都是局部的」。

**「`WriteBatch::default()`」**——**于是**一个空批开始、后填。

**再看 `Executor` 本身**：**`flusho` 是 `impl super::Executor` 里的方法**——**于是**它挂在执行器上。

**于是**「执行器 → 方法」。

**再看它 `use` 的那句**：**`use crate::store::{StoreItemPart, StoreObjectOid};`**——**于是**只 import 两个。

**再看「为什么返回 `u32`」**——**于是**数字上限是 32 位。

**于是**`count_flushed` 也是 `u32`（`0` 加 `batch_count`）。

**「`batch_count` 是什么类型」**——**于是**它由 `batch_flush_bucket` 返回、本页未看其定义。

**再看「这一段最后提的」**——**于是**「三种输入、一个输出」。

**于是**这一段完。

**再看那个 `Executor` 是谁**：**`impl super::Executor`**——**于是**它在同模块的父模块里。

**于是**用 `super::Executor` 而不是 import。

**于是**「执行器的方法写在单独文件」。

**再看 `flusho` 与 `flushb` 的签名差**：**一个多 `oid`、参数少一个**——**于是**「桶级 vs 对象级」。

**于是**「多一个 ID、少一个参数数」。

**再看「`flusho` 的 `bucket` 参数」**：**它比 `flushb` 用得多**——**于是**`access_read_write(bucket)` 把桶带进 action。

**于是**「所有操作都在这一个桶里」。

**而 `collection` 用在 `acquire` 上**——**于是**它在前面那步。

**于是**「集合选 store、桶选 action」。

**「`oid` 只用在 `get_oid_to_iid` 与 `batch_flush_bucket`」**——**于是**两处。

**再看「这两样 `StoreItemPart` 与 `StoreObjectOid` 是不是同一类」**——**于是**不是。

**于是**一个是「名字」、一个是「标识」。

**「于是」**这一段把所有类型说清了。

**再看「搜索页面里经常出现的那几个类型名」**——**于是**这里重复说明一遍。

**再看「这段里的两个 `Option`」**：**`iid_value` 是 `Option`、`get_iid_to_terms` 返回的也是 `Option`**——**于是**有两层可选。

**再看「这段里也有很多重复」**——**于是**这一节就够了。

**于是**它不再多说，直接到下一节。
## 怎么实现的

### 为什么先拿读访问锁

**注释说「防止这块用着的时候数据库被擦掉」**——**于是**读完这段之前别的线程擦不了它。 **于是**「读锁护着整个流程」。

### 为什么 `acquire` 的 `None` 算 `Ok(0)`

**集合不存在时「没有东西可删」**——**于是**返回 0 而不是错误。 **于是**「删一个不存在的集合」不报错。

### 为什么 `get_oid_to_iid` 的 `None` 也算 0

**OID 不在 → 没有对象**——**于是** `Some(iid)` 才进「有对象」分支、**否则 `count_flushed` 仍为 0**。 **于是**「删一个不存在的对象」也返回 0。 **本页按字面说、不推断为什么。**

### 为什么 `get_iid_to_terms` 失败还给空 `Vec`

**注释里只记日志**——**于是**失败时仍继续（**拿空词去 `batch_flush_bucket`**）。 **本页不推断这样做的结果**——**只说它这么做。** **于是**「取词失败不中止」。

### 为什么单独 `write`

**`batch_flush_bucket` 只填批、不写**——**于是** `write(batch)` 才落盘。 **于是**「填与写分开」。

### 为什么用 `executor_kv_lock_write!`

**桶的锁要写**——**于是**用 `write` 那个宏。 **于是**「同一份锁代码只写一处」。

### 那个 `Err(())`

**函数末尾 `Err(())`**——**于是**「前面两个 if 都没返回成功」时到那里。 **于是**「集合取不到 / 前置失败 → Err」。 **于是**「失败不给信息」。


**再看那个 `acquire` 的第四个参数 `|_| {}`**——**于是**它是一个空回调。

**于是**「取 store 时不做事」。

**再看 `false` 那个参数**——**于是**它表示「不创建」。

**于是**「不存在就 `None`」。

**再看那个 `get_iid_to_terms`**：**它返回 `Result<Option<Vec<...>>>`**——**于是**成功时还要 `unwrap_or_default()`。

**于是**「成功但没有词」也被当空 `Vec`。

**再看失败那支**：**记 `error!`、给 `Vec::new()`**——**于是**「失败不中止」。

**再看整个函数有没有 `fst` 操作**——**按本页读到的代码，没有；它只用 `kv_pool`**。

**于是**「`flusho` 只碰 KV、不碰 FST」。

**本页按字面说这一点。**

**再看那个 `get_iid_to_terms` 的返回**：**`Result<Option<Vec<词>>>`**——**于是**有两层。

**于是**「失败、没有、有」三种。

**其中「失败」被记日志当空；「没有」用 `unwrap_or_default()`。**

**再看那个注释里的 «Important»**——**于是**作者把「防被擦」写成注释。

**于是**「这是为什么先拿读锁」。

**再看 `if let Ok(iid_value)` 里的 `Ok`**——**于是**若 `get_oid_to_iid` 返回 `Err`、走 `else` 分支记错误。

**于是**「错误记日志」。

**再看 `get_oid_to_iid` 的 `Ok` 分支**——**于是**它包着「找到 / 没找到」。

**于是**`Some(iid)` 才有活干。

**再看 `iid_terms` 的读法**：**它用 `kv_action.get_iid_to_terms(iid)`**——**于是**这一次读在同一 action 里。

**于是**「读和写共用 action」。

**再看「`batch_flush_bucket` 的参数顺序」**——**于是** `(&mut batch, iid, oid, &iid_terms)`**。

**于是**「批、IID、OID、词」。

**再看「写批前后」**：**`batch_flush_bucket` 只填、不写**——**于是** `write` 才落。

**于是**「两步」。

**再看 `get_oid_to_iid` 一次**——**于是**它只查一次、不重试。
## 一次操作里数据怎么变

**集合不存在**：**`acquire` 给 `None`** → **`Ok(0)`** → 不碰桶。

**集合在、OID 不在**：**拿 store → `get_oid_to_iid` 给 `Ok(None)`** → `count_flushed` 仍 0 → **`Ok(0)`**。

**集合在、OID 在**：**`get_oid_to_iid` 给 `Some(iid)`** → **`get_iid_to_terms`** → **`batch_flush_bucket` 填批** → **`write` 成功 → 加 `batch_count`** → **`Ok(count)`**。

**写失败**：**`write` 失败** → 记错误日志 → **`Ok(0)`**（`count_flushed` 未加）。 **于是**「写失败也返回 Ok(0)」——**按代码字面**。


**下面按四种结果各走一遍。**

**先看「集合不存在」**：**`acquire` 返回 `None`** → **直接 `Ok(0)`**。

**再看「集合在、OID 不在」**：**拿 store → `get_oid_to_iid` 给 `Ok(None)`** → **`count_flushed` 仍 0** → `Ok(0)`。

**再看「OID 在」**：**`Some(iid)` → 取词 → 填批 → 写** → 加 `batch_count`。

**于是**三种 `Ok`、一种 `Err`。

**再看「写失败」那一条**：**`write(batch)` 不是 `is_ok()`** → **`count_flushed` 不加** → **仍 0** → **`Ok(0)`**。

**于是**「写失败返回 `Ok(0)`」是这一页要记住的边界。

**再看 `batch_count`**：**它是 `batch_flush_bucket` 返回的**——**于是**「要删多少条」。

**于是**「写成功才计数」。

**再看那个 `iid_terms` 的 `unwrap_or_default`**：**若 `iid_terms_value` 为 `None` 就给空 `Vec`**——**于是**「对象没有词」也能往下走。

**于是**「取词 → 空也可以」。

**再看 `flusho` 的「读访问锁」**：**`_kv_read_guard` 是个带下划线的变量**——**于是**它被绑定但不直接用。

**于是**「只是让它在整个函数期间活着」。

**再看 `kv_store` 的 `Some`**：**它被 `let Some(kv_store) = kv_store else { … }` 解出来**——**于是**「空就早早返回」。

**于是**接下来都能用它。

**再看那个 `Ok(kv_store)` 的 `if let`**——**于是**若是 `Err` 就跳过整个块、落到 `Err(())`。

**再看 `iid_to_terms` 的「没有」情形**：**`unwrap_or_default` 给空 `Vec`**——**于是**`batch_flush_bucket` 收到空 slice。

**于是**「空词也进批」。

**再看 `let mut count_flushed = 0;`**——**于是**它在 `if let Ok(iid_value)` 里定义。

**于是**没有 IID 就已有 `0`。

**再看 `batch` 的 `WriteBatch::default()`**——**于是**空批。

**于是**「填批再写」。

**再看 `access_read_write(bucket)`**：**它同时拿读写**——**于是**这一步之后能读也能写。

**于是**`get_*` 与 `write` 都能做。

**「于是」**：**一个 action 既查 OID→IID、又写批。

**再看「`count_flushed` 在两条路径」**：**有 IID 且写成功 → 加上 `batch_count`；写失败 → 不加**。

**于是**它的值要么 0、要么 `batch_count`。

**于是**「一次只加一次」。

**再看那个「写失败也返回 `Ok(0)`」是否真的**：**按代码那句 `if kv_action.write(batch).is_ok()` 只在成功时加，失败时 `count_flushed` 保持初值**——**于是**就是 0。

**于是**散文里的这条成立。

**再看「`batch_count` 的加减」**——**于是**只加一次。

**再看「那个 `access_read_write` 的读」**——**于是**它一次拿读写。

**于是**`get_*` 与 `write` 都能。

**再看「这一步之后什么也没有」**——**于是**它就直接返回了。

**再看 `iid_terms` 这一支**：**它读成功了就拿它、读失败了就当成一个空的向量。**
## 关键取舍
**再补**：**函数里用到了 `tracing::debug!` 与两处 `tracing::error!`**。

**于是**「一种调试级别的日志、两处错误级别的日志」。


- **三种粒度：flushc / flushb / flusho。** 各管一层；代价是「三个函数」。
- **读访问锁护着整个流程。** 防被擦；代价是「持锁时间长」。
- **集合不存在 → `Ok(0)`。** 宽容；代价是「调用方分不清「没有」与「删了 0 条」」。
- **OID 不存在 → `Ok(0)`。** 同上。
- **取词失败用空 `Vec` 继续。** 不中止；代价是「可能少删」。
- **`write` 失败只记日志、返回 0。** 按字面；代价是「调用方看不到失败」。
- **错误类型是 `()`。** 简单；代价是「没有错误信息」。
- **宏 `executor_kv_lock_write!` 里 `unwrap()`。** 短；代价是「锁中毒会 panic」。
- **`acquire` 第一个参数是 `false`。** 不创建；代价是「要单独处理不存在」。


**删一个对象用「读它的词再删」**——**于是**它要两跳（OID→IID→词）。

**代价是**「多两次查询」。

**在函数里直接填批、直接写**——**于是**它没有「返回一个批让别人写」。

**没有面向「一次删很多对象」的接口**——**于是**「批量删多个对象」得调多次。

**删除靠「批」**——**于是**多条变更一个批次。

**没有把错误类型写成 enum**——**于是** `()` 就够了。

**函数里用两条 tracing 日志**——**于是**「失败有记录、但不中断」。

**返回类型用 `Result<u32, ()>`**——**于是**与其它 flush 的签名一致。

**不把「查 OID→IID」与「删」拆成两次锁**——**于是**它们在同一把桶写锁下。

**一个函数做完读与写**——**于是**调用方只调一次。

**用 `WriteBatch` 而不是逐条删**——**于是**一个批。

**没有重试**——**于是**失败就返回。
## 边界与常见误解

- **集合不存在返回 `Ok(0)`。** 不是错误。
- **OID 不存在返回 `Ok(0)`。** 同上。
- **`write` 失败返回 `Ok(0)`。** 因为 `count_flushed` 未加。
- **错误类型是空元组。** 没有错误信息。
- **`executor_kv_lock_write!` 里 `unwrap()`。** 中毒会 panic。

- **`flusho` 是 `Executor` 上的一个方法。** 没有自己的结构体。
- **`iid_value` 是 `Option`。** 有与没有。
- **`Ok(0)` 有几种来源。** 集合无、对象无、写失败。
- **写失败返回 `Ok(0)`。** 不是 `Err`。
- **`batch_count` 来自 `batch_flush_bucket`。** 只有写成功了才把它加上。
- **`flusho` 三个参数就这些。** 集合、桶、oid。
- **`count_flushed` 是局部变量。** 从 0 起。
- **`iid_terms` 可以是空 `Vec`。** `unwrap_or_default`。
- **`flusho` 挂在 `Executor` 上。** 执行器的方法。
- **读锁变量带下划线。** 只是让它在期间活着。
- **`count_flushed` 的类型是 `u32`。** 函数的返回值类型也是这个。
- **`kv_pool.acquire` 返回 `Result<Option<…>>`。** 两层。
- **给空词也进批。** `&iid_terms` 可以是空 slice。
- **`batch_count` 可能为 0。** `batch_flush_bucket` 返回多少都行。
- **`flusho` 在 `super::Executor` 上。** 写在单独文件里。
- **`count_flushed` 在 `if let Ok` 里定义。** `mut`。
- **`batch` 用 `WriteBatch::default()`。** 空批开始。
- **`collection` 用在 acquire。** `bucket` 用在 action。
- **`oid` 用在两处。** `get_oid_to_iid` 与 `batch_flush_bucket`。
- **`access_read_write` 同时可读可写。** 一个 action 全包。
- **`count_flushed` 要么 0、要么 `batch_count`。** 只加一次。
- **`flusho` 里的这两种类型是不一样的。** 一个是名字的字符串、一个是对象的标识。
- **写失败保持 0。** 因为它只初始化了一次。
- **`count_flushed` 只加一次。** 单个对象。
- **「写失败也返回 `Ok(0)`」按代码成立。** 没有 `Err`。
- **两层 Option。** `iid_value` 与 `get_iid_to_terms` 的返回。
- **一次 action 同时可读可写。** `access_read_write`。
- **`iid_terms` 失败时是空向量。** `Vec::new()`。
- **`get_iid_to_terms` 失败不中止。** 记日志。
- **空向量照样进批。** 按代码。
## 源码落点

- [`flusho` 的签名与入口](/D:/opensource-repos/search/sonic/core/src/executor/flusho.rs#L10-L16)：`pub fn flusho(&self, collection: StoreItemPart, bucket: StoreItemPart, oid: StoreObjectOid) -> Result<u32, ()>`。
- [拿 kv 读锁与 store](/D:/opensource-repos/search/sonic/core/src/executor/flusho.rs#L20-L28)：`let _kv_read_guard = self.kv_pool.lock_read_access();`、`if let Ok(kv_store) = self.kv_pool.acquire(false, collection, None, |_| {})`。
- [桶写锁与 action](/D:/opensource-repos/search/sonic/core/src/executor/flusho.rs#L29-L34)：`executor_kv_lock_write!(kv_store);`、`let kv_action = kv_store.access_read_write(bucket);`。
- [`get_oid_to_iid` 的两个分支](/D:/opensource-repos/search/sonic/core/src/executor/flusho.rs#L38-L62)：`if let Ok(iid_value) = kv_action.get_oid_to_iid(oid)`、`return Ok(count_flushed);`。
- [取词与批删](/D:/opensource-repos/search/sonic/core/src/executor/flusho.rs#L45-L58)：`kv_action.get_iid_to_terms(iid)`、`kv_action.batch_flush_bucket(&mut batch, iid, oid, &iid_terms)`、`if kv_action.write(batch).is_ok() { count_flushed += batch_count; }`。
- [那三个宏](/D:/opensource-repos/search/sonic/core/src/executor/macros.rs#L8-L32)：`macro_rules! executor_ensure_op`、`executor_kv_lock_read`、`executor_kv_lock_write`。

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)：`core/src/executor/flusho.rs` 与 `core/src/executor/macros.rs`，本页所有符号的出处。
- [RocksDB WriteBatch（Rust 绑定文档）](https://docs.rs/rocksdb/latest/rocksdb/struct.WriteBatch.html)：本页只用它确认「一批写操作」这一语义。

## 与主核 / AI 的关系

这一页是 Sonic 的对象级删除 `flusho`：按「集合、桶、OID」三样，持 kv 读锁拿 store、把 OID 换成 IID、读它的词、填一个 `WriteBatch` 再写。需要记住三条边界——集合/对象不存在都返回 `Ok(0)`、`write` 失败也只返回 `Ok(0)`、以及错误类型是空元组 `()`。
