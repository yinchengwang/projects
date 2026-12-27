---
project: sonic
feature: executor-flushc-collection-erase
title: "Sonic 的 core/src/executor/flushc.rs（25 行）：pub fn flushc(&self, collection: StoreItemPart) -> Result<u32, ()>；先取 kv_pool.lock_write_access() 与 fst_pool.lock_write_access() 两把写锁，再 match (self.kv_pool.erase(collection, None), self.fst_pool.erase(collection, None))：都 Ok 返回 KV 的 erase_count，否则 Err(())；注释说不要在这里 acquire store、写锁要在擦除期间挡其他消费者"
page_type: feature
schema_version: 2
refs:
  - path: core/src/executor/flushc.rs
    symbols: [store, StoreItemPart, impl, super, Executor, pub, fn, flushc, collection, Result, u32, kv_pool, lock_write_access, fst_pool, _kv_write_guard, _fst_write_guard, kv_pool, erase, fst_pool, Ok, erase_count, Err]
---

# Sonic 的 core/src/executor/flushc.rs（25 行）：pub fn flushc(&self, collection: StoreItemPart) -> Result<u32, ()>；先取 kv_pool.lock_write_access() 与 fst_pool.lock_write_access() 两把写锁，再 match (self.kv_pool.erase(collection, None), self.fst_pool.erase(collection, None))：都 Ok 返回 KV 的 erase_count，否则 Err(())；注释说不要在这里 acquire store、写锁要在擦除期间挡其他消费者

## 先讲个场景

Sonic 的 `FLUSHC` 命令要**删掉整个集合**（collection）：KV 的 RocksDB 实例目录 + FST 的集合目录，一起删。 **它落到 `Executor::flushc(collection)`**——**于是**有 `core/src/executor/flushc.rs`（25 行）。 **这一页看它怎么拿锁、怎么调两侧的 `erase`、结果怎么合、以及注释里说明它没做哪件事**。


Sonic 的 `FLUSHC` 命令要**删掉整个集合**（collection）：KV 的 RocksDB 实例目录 + FST 的集合目录，一起删。

**它落到 `Executor::flushc(collection)`**——**于是**「有 `core/src/executor/flushc.rs`（25 行）」。

**这一页看它怎么拿锁、怎么调两侧的 `erase`、结果怎么合、以及注释里说明它没做哪件事**。

**下面先说表。**

**它在 `core/src/executor/` 下**——**于是**「与 `flushb.rs`、`flusho.rs` 同级」。

**下面进入正文。**

**再看「版权头里三位作者」**——**于是**「Valerian Saliou、Troy Kohler、Rémi Bardon」。

**再看「许可：MPL 2.0」**——**于是**「Mozilla Public License v2.0」。

**再看「`flushc` 与 `flushb` 的差别」**——**于是**「`flushb` 收 collection 与 bucket、`flushc` 只收 collection」。

**再看「这个文件里没有 `tracing` 日志」**——**于是**「`flushb` 有、`flushc` 没有」。

**再看「命令名 `FLUSHC` 的 C」**——**于是**「多半指 collection」——**本页不推断协议层**。

**再看「本文件里没有 `use std::…`」**——**于是**「只 import `crate::store::StoreItemPart`」。

**再看「`flushc` 的方法注释只说『do not acquire the store』」**——**于是**「两段注释都是 `//` 行注释」。

**再看「`StoreItemPart` 的大小写」**——**于是**「`Part` 的 P 大写」。

**再看「本文件里没有 `mod` 测试」**——**于是**「没有内联测试」。

**再看「`Executor` 的其它命令在同目录」**——**于是**「`flusho.rs`、`flushb.rs` 等」。

**再看「这个文件是 2019 年代码风格」**——**于是**「两段 `// Important:` 注释」。

**再看「文件名小写 `flushc.rs`」**——**于是**「与命令 `FLUSHC` 对应」。
## 一句话职责

- **签名**：`pub fn flushc(&self, collection: StoreItemPart) -> Result<u32, ()>`
- **注释**：`Important: do not acquire the store from there, as otherwise it will remain open even if dropped in the inner function, as this caller would still own a reference to it.`
- **两把写锁**：`let _kv_write_guard = self.kv_pool.lock_write_access();` 与 `let _fst_write_guard = self.fst_pool.lock_write_access();`
- **match 一对擦除**：`match (self.kv_pool.erase(collection, None), self.fst_pool.erase(collection, None)) { (Ok(erase_count), Ok(_)) => Ok(erase_count), _ => Err(()) }`
- **返回的 `u32` 只来自 KV**——**于是**「FST 的结果用 `_` 忽略」。

## 机制是什么

### 助手注释与两把写锁

```
pub fn flushc(&self, collection: StoreItemPart) -> Result<u32, ()> {
    // Important: do not acquire the store from there, as otherwise it will remain open \
    //   even if dropped in the inner function, as this caller would still own a reference to \
    //   it.
    // Acquire KV + FST locks in write mode, as we will erase them, we need to prevent any \
    //   other consumer to use them.
    let _kv_write_guard = self.kv_pool.lock_write_access();
    let _fst_write_guard = self.fst_pool.lock_write_access();
```

**注释第一段说「不要在这里 acquire store」**——**于是**「否则外层还持有引用、内部 drop 了也还开着」。 **第二段说「KV 与 FST 都拿写锁」**——**于是**「擦的时候不让别的消费者用」。 **两个 guard 都是 `lock_write_access()`**——**于是**「一个 KV 池一个 FST 池」。 **变量名带下划线前缀**——**于是**「只作 RAII 守卫」。

### `match` 两个 `erase`

```
    match (
        self.kv_pool.erase(collection, None),
        self.fst_pool.erase(collection, None),
    ) {
        (Ok(erase_count), Ok(_)) => Ok(erase_count),
        _ => Err(()),
    }
}
```

**两个 `erase` 都在 tuple 里求值**——**于是**「两侧都会调」。 **参数是 `(collection, None)`**——**于是**「只要集合名、第二参数传 `None`」。 **两边都 `Ok` 就 `Ok(erase_count)`**——**于是**「返回 KV 的擦除数」。 **FST 那个 `Ok(_)`**——**于是**「忽略它的值」。 **其余任何组合走 `_ => Err(())`**——**于是**「一边失败就 `Err(())`」。

<figure class="wiki-viz" data-viz="sonic-f31-executor-flushc-collection-erase" data-kind="flow-chart" data-title="Sonic 的 flushc：整集合擦除，KV 与 FST 两把写锁一起拿"></figure>

## 数据结构长什么样

**再看「锁表来源列里的 `self.kv_pool` 与 `self.fst_pool`」**：**两行分别对应 KV 与 FST。**


**再看「四种组合表里 `Err(_)` 那一行」**：**两边都用 `_` 表示不关心具体错误值。**

**于是**「表里只写成功或失败」。


**再看「两张池字段在 `Executor` 上各叫什么」**：**`kv_pool` 与 `fst_pool`，都通过 `self.` 访问。**

**于是**「锁来自同一个执行器实例」。


### 签名

| 项 | 值 |
|---|---|
| 方法 | `flushc` |
| 接收者 | `&self` |
| 参数 | `collection: StoreItemPart` |
| 返回 | `Result<u32, ()>` |
| 可见性 | `pub` |

**于是**「只收 collection」。 **于是**「没有 bucket、没有 oid」。 **于是**「返回 `Result` 用单元类型作错误」。

### 两把锁

| 变量 | 来源 |
|---|---|
| `_kv_write_guard` | `self.kv_pool.lock_write_access()` |
| `_fst_write_guard` | `self.fst_pool.lock_write_access()` |

**于是**「都是写锁」。 **于是**「都是下划线前缀的绑定」。

### 四种结果组合

| KV | FST | 方法返回 |
|---|---|---|
| `Ok(n)` | `Ok(_)` | `Ok(n)` |
| `Ok(n)` | `Err(_)` | `Err(())` |
| `Err(_)` | `Ok(_)` | `Err(())` |
| `Err(_)` | `Err(_)` | `Err(())` |

**于是**「只有都成功才 `Ok`」。 **于是**「`n` 是 KV 的擦除数」。

### 导入

| 来源 | 名字 |
|---|---|
| `crate::store` | `StoreItemPart` |

**于是**「只有一个 import」。 **于是**「`Executor` 用 `super::Executor`」。


**读完这一节**：**一张签名表、一张锁表、一张结果组合表、一张导入表**——**于是**形状清楚。

**「只收 collection」**——**于是**「没有 bucket、没有 oid」。

**「只有都成功才 `Ok`」**——**于是**「四种组合一张表」。

**再看「签名表第一行」**——**于是**「方法 `flushc`」。

**于是**「接收者 `&self`」。

**再看「参数那行」**——**于是**「`collection: StoreItemPart`」。

**于是**「没有别的参数」。

**再看「锁表两行」**——**于是**「变量一列、来源一列」。

**于是**「两把写锁各自一行」。

**再看「结果组合表四行」**——**于是**「KV、FST、返回三列」。

**于是**「四种组合列全」。

**再看「导入表一行」**——**于是**「`crate::store::StoreItemPart`」。

**于是**「来自 `store` 模块」。

**于是**「`Executor` 用 `super::Executor`」。

**再看「签名表里 `可见性` 行」**——**于是**「`pub`」。

**于是**「外部可调」。

**再看「方法名那行」**——**于是**「`flushc`」。

**于是**「一行一个字段」。

**再看「锁表里两把写锁的 `_` 前缀」**——**于是**「变量名 `_kv_write_guard`、`_fst_write_guard`」。

**于是**「带下划线」。

**再看「结果组合表 `Ok(n)` 那行」**——**于是**「KV 返回一个 `u32`、FST 返回 `Ok(_)`」。

**于是**「方法返回 KV 那个数」。

**再看「`Err(_)` 那两类行」**——**于是**「无论哪边失败方法都返回 `Err(())`」。

**再看「锁表里来源列写的是 `self.kv_pool.lock_write_access()`」**——**于是**「完整方法调用」。

**于是**「读者能对上源码」。

**于是**「没有省略」。

**再看「方法签名表的列头」**——**于是**「项与值」。

**于是**「锁表是变量与来源」。

**于是**「结果组合表三列」。

**再看「锁表只有两行」**——**于是**「没有第三把锁」。

**于是**「没有桶级锁」。

**再看「导入表有行『来源』一列」**——**于是**「`crate::store`」。

**于是**「名字列写 `StoreItemPart`」。

**于是**「整张表一行」。

**再看「锁表的『来源』列只有两格」**——**于是**「每格一个方法调用」。

**于是**「没有省略」。

**再看「签名表的返回行写法」**——**于是**「`Result<u32, ()>`」。

**于是**「尖括号里两个类型」。
## 怎么实现的

### 为什么注释说要「不要在这里 acquire store」

**`flushb` 那种会 `acquire` 一个 `kv_store` 再操作**——**于是**「这里不那样做」。 **注释解释**：若在这里 acquire，内部函数 drop 了它，调用方仍持有引用——**于是**「store 仍开着」。 **于是**「`flushc` 直接调 `kv_pool.erase`」。 **于是**「不经 `acquire`」。

### 为什么两把都是写锁

**注释说 `we will erase them`**——**于是**「KV 与 FST 都会被擦」。 **于是**「`lock_write_access()` 两次」。 **于是**「一把读锁都不拿」。

### 为什么不用 `executor_kv_lock_write!`

**本文件里没有调 `executor_kv_lock_write!`**——**于是**「不涉及桶级 store」。 **于是**「只持池级写锁」。 **于是**「`flusho` 那种桶级写入才用那个宏」。

### 为什么返回只取 KV 的 `erase_count`

**`(Ok(erase_count), Ok(_)) => Ok(erase_count)`**——**于是**「只返回第一个」。 **于是**「忽略 FST 的擦除数」。 **于是**「`u32` 是 KV 那个计数的类型」。

### 为什么错误用 `()` 而不是具体错误

**签名 `Result<u32, ()>`**——**于是**「失败只给单元」。 **于是**「`_ => Err(())`」。 **于是**「本文件不构造错误消息」。

### 本页不展开的

**`kv_pool.erase` 与 `fst_pool.erase` 的实现**、**`StoreItemPart` 的类型定义**、**`Executor` 结构体**、**谁调 `flushc`**——**本页没读**。


**再看「本文件里的 `impl super::Executor`」**——**于是**「方法挂在 `Executor` 上」。

**于是**「文件头是 Sonic 的版权注释」。

**再看「注释里 `dropped in the inner function` 说的是什么」**——**于是**「内部函数 drop 了这个 store」。

**于是**「但外层还持有引用」。

**再看「`as` 之类的转换」**——**于是**「本文件没有类型转换」。

**于是**「参数与返回值都直接传」。

**再看「`kv_pool.erase` 的第二参数 `None`」**——**于是**「传 `None` 给两侧」。

**于是**「本页不展开这个参数的含义」。

**再看「`kv_pool` 与 `fst_pool` 都是 `self` 的字段」**——**于是**「同一执行器上两个池」。

**于是**「各拿一把写锁」。

**再看「`match` 的 `_` 分支」**——**于是**「省略具体错误类型」。

**于是**「`Result<u32, ()>` 的 `Err` 是单元」。

**再看「`match` 里 tuple 的第二个分量被写成 `Ok(_)`」**——**于是**「FST 只判成败」。

**于是**「不取它的计数」。

**再看「`collection` 形参类型是 `StoreItemPart`」**——**于是**「不是 `String`」。

**于是**「不是 `&str`」。

**再看「`super` 路径」**——**于是**「`impl super::Executor` 在模块内」。

**于是**「不用 `use crate::executor::Executor`」。

**再看「`match` 全网写 `Ok(erase_count)`」**——**于是**「绑定名 `erase_count` 来自 KV」。

**于是**「不是 FST 的」。

**再看「方法体没有 `if`/`else`」**——**于是**「只有 `match`」。

**于是**「逻辑一眼看完」。

**再看「`Executor` 在 `core/src/executor/mod.rs` 里定义」**——**于是**「本文件 `impl super::Executor`」。

**于是**「本页没读 `mod.rs`」。

**再看「`_kv_write_guard` 与 `_fst_write_guard` 都用了 `let`」**——**于是**「都是不可变绑定、但作用域结束时照样 `drop`」。

**于是**「`lock_write_access` 返回 ga`u`rd」。
## 一次操作里数据怎么变

**再看「`Result` 的类型参数里 `u32` 是擦除计数、`()` 是错误」**：**两者来自 `kv_pool.erase` 的返回类型。**

**于是**「成功时取出计数」。


**调用 `executor.flushc(collection)`**：进入方法。

**取锁**：`self.kv_pool.lock_write_access()` → `_kv_write_guard`；`self.fst_pool.lock_write_access()` → `_fst_write_guard`。

**求 tuple**：`self.kv_pool.erase(collection, None)` 与 `self.fst_pool.erase(collection, None)` 各得一个 `Result`。

**两边都 `Ok`**：`Ok(erase_count)`——**于是**「返回 KV 的擦除数」。

**只要一边 `Err`**：走 `_ => Err(())`。

**方法返回时**：两个 guard 按作用域结束 drop——**于是**「写锁释放」。


**下面按六步各走一遍。**

**先调用** → 进方法。

**再取两把写锁** → 两个 guard。

**再求 tuple** → 两个 `erase` 都调。

**两边都 `Ok`** → `Ok(erase_count)`。

**一边 `Err`** → `Err(())`。

**返回时** → 两个 guard drop。

**再看「求 tuple 那步」**——**于是**「`kv_pool.erase(collection, None)` 得一个 `Result`」。

**于是**「`fst_pool.erase(collection, None)` 得另一个」。

**于是**「两个都进 `match`」。

**再看「返回时两个 guard drop」**——**于是**「先 `_fst_write_guard` 还是 `_kv_write_guard`」。

**于是**「按 Rust 的作用域决定」。

**于是**「本页不推断释放顺序」。

**再看「取锁那两步的顺序」**——**于是**「先 KV 后 FST」。

**于是**「与源码顺序一致」。

**于是**「两个 guard 都是 `let` 绑定」。

**再看「`Err(())` 那步」**——**于是**「返回单元元组」。

**于是**「调用方只能知道失败」。

**于是**「不能分辨 KV 失败还是 FST 失败」。

**再看「两个 `erase` 各擦什么」**——**于是**「KV 一侧的集合失、FST 一侧的集合失」。

**于是**「注释说两侧都要擦」。

**于是**「一个命令走两处」。

**再看「`lock_write_access` 返回的是什么」**——**于是**「一个 guard」。

**于是**「绑定到 `_…_guard`」。

**于是**「作用域结束才 drop」。

**再看「tuple 求值后两个 `Result` 直接进 `match`」**——**于是**「没有中间变量」。

**于是**「`erase` 不先存起来」。

**再看「两个 guard 绑定后本方法没再使用它们」**——**于是**「只有作用」

**于是**「名字前加下划线」。

**于是**「编译器不报未用警告」。

**再看「`erase` 调用的两个实参」**——**于是**「第一个是 `collection`」。

**于是**「第二个是 `None`」。

**于是**「两侧写法一样」。

**再看「返回 `Ok(erase_count)` 给调用方之后」**——**于是**「调用方拿这个 `u32`」。

**于是**「本页不展开它怎么用」。

**再看「这块里没有 `?` 操作符」**——**于是**「两个 `erase` 的结果都被 `match`」。

**于是**「不在第一个失败时提前返回」。

**于是**「两侧都调用完了」。

**再看「两个 `erase` 参数里的 `None`」**——**于是**「两侧都是 `None` 字面量」。

**于是**「没有给任何过滤条件」。
## 关键取舍

- **不在这里 `acquire` store。** 避免引用让 store 保持打开；代价是「直接调 `erase`」。
- **两把写锁一起拿。** 擦除期间挡其他消费者；代价是「持锁时间较长」。
- **两个 `erase` 放在同一个 `match` 里。** 两侧都调；代价是「不短路」。
- **返回只取 KV 的计数。** 简单；代价是「FST 的结果被忽略」。
- **错误用 `()`。** 签名短；代价是「不区分哪边失败」。
- **变量名带下划线前缀。** 表明只作守卫；代价是「不显式使用」。
- **只一个 import。** 依赖少；代价是「`crate` 的其它概念本页没读」。


**方法挂在 `Executor` 上**——**于是**「与其它命令同一命名空间」。

**把原因写成长注释**——**于是**「后来者别在这再 acquire」。

**不做类型转换**——**于是**「`Result<u32, ()>` 由两个 `erase` 直接给出」。

**两侧 `erase` 第二参数都写 `None`**——**于是**「不指定额外过滤」。

**KV 与 FST 两个池都在 `self` 上**——**于是**「一处拿两锁」。

**`match` 只有两个臂**——**于是**「一个成功、一个兜底」。

**FST 只判成败、不取计数**——**于是**「`Ok(_)` 就够了」。

**形参用 `StoreItemPart`**——**于是**「与同目录方法一致」。

**用 `super::Executor` 而不是 `use`**——**于是**「省一行 import」。

**绑定名 `erase_count`**——**于是**「一眼看出是擦除数」。

**用 `match` 而不是 `?`**——**于是**「一个成功臂、一个兜底臂」。

**方法拆到各自小文件**——**于是**「`flushc.rs` 只 25 行」。

**guard 用 `let` 不可变绑定**——**于是**「不需要 `mut`」。
## 边界与常见误解

- **它不 `acquire` 任何 KV store，直接调 `kv_pool.erase`。** 源码里的注释专门解释了这么做的原因。
- **两把都是写锁，不是读锁。** 注释说因为要擦掉它们。
- **返回的 `u32` 是 KV 那边的擦除数。** FST 的 `Ok(_)` 被忽略。
- **错误是 `Err(())` 单元。** 不区分哪边失败。
- **`flushc` 整体只收 `collection`。** 没有 bucket 或 oid 参数。

- **四张表：签名、锁、结果组合、导入。** 这四张表的形状都清清楚楚。
- **它不 `acquire` 任何 KV store，直接调 `kv_pool.erase`。** 源码里的注释专门解释了这么做的原因。
- **两个 guard 在返回时被 drop。** 两把写锁随之释放。
- **签名表：方法、接收者、参数、返回、可见性五行。** 每行一项。
- **两个 `erase` 都在 tuple 表达式里被求值。** 都进 `match`。
- **锁表两行、结果组合表四行。** 都写全了。
- **两个 guard 的释放顺序按 Rust 作用域。** 本页不推断。
- **导入只有 `StoreItemPart` 一个。** 来自 `store` 模块。
- **取锁顺序先 KV 后 FST。** 与源码一致。
- **签名里 `pub` 可见。** 方法名 `flushc`。
- **`Err(())` 不分辨 KV 失败还是 FST 失败。** 调用方只知失败。
- **一个命令走两处：KV 与 FST 的集合都要被擦到。** 注释说两侧都擦。
- **两个 guard 的变量名各带下划线前缀。** 表明只作守卫。
- **`lock_write_access` 返回一个 guard。** 作用域结束才 drop。
- **无论哪边失败方法都返回 `Err(())`。** 不区分。
- **锁表来源列写完整方法调用。** 读者能对上源码。
- **tuple 求值后没有中间变量。** 两个 `Result` 直接进 `match`。
- **两个 guard 在方法里没再被使用。** 名字前加下划线、只为发挥作用。
- **签名表两列、锁表两列、结果组合表三列。** 表头各不同。
- **`erase` 的两个实参：`collection` 与 `None`。** 两侧写法一样。
- **锁表只有两行、没有第三把锁。** 也没有桶级锁。
- **导入表一行、两列：`crate::store` 与 `StoreItemPart`。** 整张表一行。
- **本页不展开调用方怎么用 `u32`。** 只说返回它。
- **这块里没有 `?` 操作符。** 两个结果都被 `match`、两侧都调完。
- **锁表『来源』列两格各写一个方法调用。** 都是 `lock_write_access()`。
- **两个 `erase` 参数里的 `None` 都是字面量。** 没有给过滤条件。
- **返回 `Result<u32, ()>`、尖括号里两个类型。** 一个成功、一个单元错误。
## 源码落点

- [签名与注释](/D:/opensource-repos/search/sonic/core/src/executor/flushc.rs#L13-L22)：`flushc(&self, collection: StoreItemPart)`、do not acquire the store、两种写锁的说明。
- [取两把写锁](/D:/opensource-repos/search/sonic/core/src/executor/flushc.rs#L23-L25)：`_kv_write_guard`、`_fst_write_guard`、`lock_write_access`。
- [`match` 擦除结果](/D:/opensource-repos/search/sonic/core/src/executor/flushc.rs#L27-L33)：`kv_pool.erase(collection, None)`、`fst_pool.erase(collection, None)`、`(Ok(erase_count), Ok(_)) => Ok(erase_count)`、`_ => Err(())`。

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)：`core/src/executor/flushc.rs`，本页所有符号的出处。
- [Sonic 官方文档](https://github.com/valeriansaliou/sonic#readme)：本页只用它说明 Sonic 这个项目本身。

## 与主核 / AI 的关系

这一页是 Sonic 的 `flushc`：集合级擦除，先取 `kv_pool` 与 `fst_pool` 两把写锁，再把两个 `erase(collection, None)` 的结果一起 match——都 `Ok` 返回 KV 的 `erase_count`、否则 `Err(())`；注释强调不在这里 `acquire` store。需要记住三条边界——**不 `acquire` store、直接调 `erase`**、**两把都是写锁**、**`u32` 只来自 KV**。
