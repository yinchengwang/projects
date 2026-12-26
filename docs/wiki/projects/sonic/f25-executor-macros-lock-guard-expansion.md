---
project: sonic
feature: executor-macros-lock-guard-expansion
title: "执行器里那三个宏：两个把「克隆存储 + 取读/写守卫」展开成三步、一个只把错误打成日志；以及它们展开之后为什么守卫能活到函数末尾"
page_type: feature
schema_version: 2
refs:
  - path: core/src/executor/macros.rs
    symbols: [executor_ensure_op, executor_kv_lock_read, executor_kv_lock_write, tracing]
  - path: core/src/executor/flushb.rs
    symbols: [flushb, lock_read_access, lock_write_access, acquire, batch_erase_bucket, access_read_write]
  - path: core/src/executor/flushc.rs
    symbols: [flushc, erase]
  - path: core/src/executor/list.rs
    symbols: [list]
---

# 执行器里那三个宏：两个把「克隆存储 + 取读/写守卫」展开成三步、一个只把错误打成日志；以及它们展开之后为什么守卫能活到函数末尾

## 先讲个场景

执行器里每个函数几乎都以同一句开头：拿到一个「守卫」，让它活到函数结束。**这句话有几种共通写法**，其中两种被做成了宏。

**而宏里为什么要先克隆一个引用？** 这一页讲的就是那三步展开与它的理由。


第二层麻烦是**「同一句取锁在三四个地方重复」**：`count.rs`、`flushb.rs`、`flusho.rs` 都以同一句开头。

**同一段三步被抄到几处，就成了宏。**

**一个宏省两句、一个宏吞掉一个错误。**

**两句被抄了几遍之后，就成了一个宏。**

**一行取锁、一行记错。**

**下面逐句看。**

**它们都不返回值。**

**下面拆它们。**

**一句取锁、一句记错，都在三五个地方重复。**

**这一页讲这两个句子展开之后的样子。**

**四个执行器、同一句开头。**

**三个宏、四句话。**

**它们占的篇幅很小。**

**一句话概括就是「三句展开成一件事」。**

**下面逐个看。**
## 一句话职责

`executor_kv_lock_read!($store)` 展开成「克隆一个 `Arc` 引用 → 取读守卫 → 把守卫绑到 `_kv_store_lock`」三步；`executor_kv_lock_write!` 同形、只把 `read()` 换成 `write()`；`executor_ensure_op!($operation)` 是一句 `match`：`Ok` 什么都不做、`Err` 打一条 `tracing::error!`。

## 机制是什么

### 两个取锁宏的三步展开

```
macro_rules! executor_kv_lock_read {
    ($store:ident) => {
        let kv_store_reference = $store.clone();
        let _kv_store_lock = kv_store_reference.lock.read().unwrap();
    };
}
```

**三步，每一句都有用**：

| 步骤 | 展开成什么 | 为什么要它 |
|---|---|---|
| 一 | `let kv_store_reference = $store.clone();` | 拿到一个**独立的引用**（`Arc` 克隆） |
| 二 | `.lock.read().unwrap()` | 在那个引用上取读守卫 |
| 三 | 绑到 `_kv_store_lock` | 下划线名让它不被使用告警、但活得够久 |

**「为什么要先克隆」是这三步里唯一一个不显然的**：若写成 `let _guard = $store.lock.read().unwrap();`，那个守卫就**借了 `$store`**——于是 `$store` 在整个守卫的生命周期里被不可变借用占住，而**守卫自己也是个借用**。**在跨作用域或返回位置时，借用检查器会对「同一个值既被借又被移动/再借」报错。**

**克隆一份 `Arc` 之后，守卫借的是那个临时引用（一个局部变量）**——它与调用处那个 `$store` **没有借用关系**，于是调用方可以继续用 `$store`、也可以在后面 `drop` 它。

**注意第二句的 `.lock.read()`**——`lock` 是存储内部那个 `RwLock<()>` 的字段名。**`read()` 给读守卫、`write()` 给写守卫。**

**而 `unwrap()` 让「锁中毒」变成 panic**——**没有 `Result`、没有 `?`。** **这条与执行器层「返回 `Result<_, ()>`」的整体风格并不一致**：**宏里的失败是 panic、函数里的失败是 `Err(())`。**

<figure class="wiki-viz" data-viz="sonic-f25-lock-macro-expansion" data-kind="flow-chart" data-title="三个宏：一个打日志、两个拿锁"></figure>

<figure class="wiki-viz" data-viz="sonic-f25-error-policy-two-macros" data-kind="matrix-grid" data-title="两种失败：一个记录、一个返回"></figure>

### 为何下划线名字仍然有效

`_kv_store_lock` 与 `_kv_store_reference` 都以下划线开头——**在 Rust 里，下划线开头的绑定仍然是一个真正的绑定**（与单独的 `_` 不同）。

**于是它的生命周期与普通局部变量一样**：**到它所在作用域的末尾才 `drop`。**

**而「以下划线开头」只是让「未使用变量」这条告警不出现。**

**这一对（`_` 开头的名字与单独的 `_`）在 Rust 里差得很远**：**单独的 `_` 是「立即丢弃」**——**若把这个宏写成 `let _ = ...`，守卫会在那一行结束就被放掉，锁等于没拿。** **这条是这类宏最容易写错的地方。**

### 第三个宏：只看结果

```
macro_rules! executor_ensure_op {
    ($operation:expr) => {
        match $operation {
            Ok(_) => {}
            Err(err) => tracing::error!("executor operation failed: {:?}", err),
        }
    };
}
```

**成功分支是空的 `{}`、失败分支打一条日志**——**于是它不中断流程、也不把错误往外传。**

**`{:?}` 用的是 `Debug` 而不是 `Display`**——**于是日志里是调试格式的那个样子。**

**这个名字 `ensure_op` 读起来像「保证操作成功」，而实际只是「记下不成功」**——**名字与行为之间有落差。**

**它不返回值**（展开后是一个 `match` 语句、类型是 `()`）。

### 两个宏的参数是 `$store:ident`

**`ident` 表示它接受的是一个「标识符」**——**不是任意表达式**。**于是 `executor_kv_lock_write!(kv_store)` 只能传一个变量名**，不能传 `self.kv_store` 这样的路径。

**这条限制在调用处是可见的**：`flushb` 与 `flusho` 里都是先 `acquire` 到局部变量 `kv_store`、再传进去。


把这两层放在一起看，这一页的主题是**「用宏消除两处重复、再顺手绕开一个借用检查」**。

`executor_ensure_op` 的名字里 `ensure`——**读起来像「确保成功」，实际是「记下失败」。**

而那两个取锁宏都只有两句——**两句里第一句是为了第二句能编译**。
## 数据结构长什么样

### 这三个宏没有「结构」

**它们都没有类型、没有字段**——**只是三份 `macro_rules!` 的展开模板。** **于是「数据结构」这一节只能讲它们展开出的那些局部变量。**

**两个取锁宏各展开出两个绑定**（引用与守卫）、**第三个宏展开出一个 `match` 表达式。**

### 展开后那两个绑定的类型

| 名字 | 类型（推断） | 生命周期 |
|---|---|---|
| `kv_store_reference` | 存储的引用（`Arc` 的克隆） | 到作用域末尾 |
| `_kv_store_lock` | `RwLockReadGuard` 或 `RwLockWriteGuard` | 到作用域末尾 |

**两者的 drop 顺序是「后声明的先 drop」**——**于是守卫先放、引用后放。** **这条顺序不能反**：**若引用先被放掉，守卫借的东西就没了。**

**Rust 的局部变量 drop 顺序正好是「后声明者先 drop」**——**于是这个宏的两句写法天然成立。**

### `lock` 是存储里的一个字段

**两处都用 `.lock`**——**那是存储结构里 `RwLock<()>` 的字段名。** **本页按两处的用法确认它在；它的定义不在这个文件里**（在 `store/kv.rs` 那一侧）。


### 宏与函数的边界在哪

**宏只做「取锁」与「记错误」两件事**，其余（`acquire`、`access_read_only`/`access_read_write`）都是函数。**于是「哪些是宏」这条分界不按语义、按「是否要展开成多句」。**

**两个取锁宏各展开两句**——**这正是「必须展开」的理由**：一个宏无法返回值里的守卫（守卫的类型依赖 `.lock.read()` 的返回），而若写成函数、那个守卫会借住参数。

### `macro_rules!` 的 `$store:ident` 限制

**只接受标识符**意味着它**不能接受 `self.kv_pool` 这种字段访问**——于是调用处必须先 `let kv_store = ...` 落成局部变量。**这条限制与「先克隆」是配套的**：**克隆的目标必须是一个具名的变量。**

**展开后是两个局部变量加一次方法调用。**

**三个宏共 25 行**——**它们占全部执行器代码里最小的一块。**

**两句展开、两个绑定。**

### 一个对照：池级守卫是手写的

`let _kv_read_guard = self.kv_pool.lock_read_access();` 这一句在 `flushb`、`list`、`count` 里各写一遍——**它没有被做成宏。** **理由是它没有那三步的麻烦**（`lock_read_access` 返回的守卫不借调用方的变量）。

**这条对照说明「哪些被收成宏」不是按重复次数、而是按「是否需要绕开借用检查」。**

**三个宏、两种形态。**

**一个省两句、一个吞掉一个结果。**

**这一节的三个数量：两句、一个 `match`、两个绑定。**

**这一节到此为止。**

**三个宏、两个形态、一个省句子、一个吞结果。**
## 怎么实现的

### `flushb` 与 `flushc` 里的两种用法

**`flushb`**：先 `let _kv_read_guard = self.kv_pool.lock_read_access();`（池的读守卫），再 `acquire` 拿到 `kv_store`，再 `executor_kv_lock_write!(kv_store)`（存储的写守卫）。

**`flushc`**：两把池写锁（KV 与 FST），**完全没有用那两个宏**——因为它走的是 `erase(...)`、不 `acquire` 单个存储。

**于是「三个宏用不用」取决于「有没有 `acquire` 出一个存储」**：**有就取存储级守卫、没有就只用池级守卫。**

### `executor_ensure_op!` 的调用位置

它用在「写批提交」那类操作上——**比如 `push` 里 `kv_action.write(batch)` 外面套一层。** **于是「写失败」被记进日志、流程继续往下走。**

**这与 `flusho` 的处理不同**：**`flusho` 里 `write(batch)` 失败是显式 `else` 分支打 error**、**不是用这个宏**。**两种写法在同一层里并存。**


`list.rs`（26 行）也以池级读守卫开头——**它比 `flushb` 更轻，不取存储级锁。**

`flushb` 里那句 `executor_kv_lock_write!(kv_store)` 前面紧跟着 `acquire`——**变量名 `kv_store` 就是宏的参数。**
## 一次操作里数据怎么变

`flushb` 里走到 `executor_kv_lock_write!(kv_store)`：先克隆一份引用、在它上面 `lock.write()`、得到写守卫并绑到 `_kv_store_lock`。

**接下来这个函数余下的所有读写都在那把写锁里**——**直到函数末尾，`_kv_store_lock` 先放、`kv_store_reference` 后放。**

若另一个线程此时也在 `executor_kv_lock_read!(同一存储)`：**它的 `read()` 会等写守卫放掉。** 若两个都是 `read()`：**都能拿到、并发执行。**

再看 `executor_ensure_op!(kv_action.write(batch))`：写成功 → 展开成 `Ok(_) => {}` → 什么都不发生。**写失败 → 打一条 `executor operation failed: <Debug 格式的错误>` → 函数继续。**

若有人在宏调用处传一个非标识符（比如 `executor_kv_lock_write!(self.kv_store)`）：**编译失败**——因为参数是 `ident`。**这条限制把「必须先 `acquire` 到局部变量」这个习惯钉进了调用处。**


第六条是「同一函数里连取两次读守卫」：**第二次是同一个 `RwLock` 的第二个读者**——两者可共存。**但宏里那句 `clone` 各自克隆一次。**

第七条是「写守卫被提前放掉」：若把它绑成 `_`（不带名字），它在那一行结束就被放——**后续读写就没有锁了**。**这条正是宏不能写错的地方。**

第八条是「`ensure_op` 收到 `Err` 之后」：日志一条、流程继续——**若那个操作是写批提交、失败后批没落地，后续的读会看到旧状态。**

第九条是「宏在 `if let` 块里调用」：**守卫活在那个块的作用域**——于是块一结束锁就放。

第十条是「`ensure_op` 里的操作返回 `Ok(值)`」：那个值被丢掉（`Ok(_) => {}`）——**于是宏不能用来取值。**

第十一条是「两个宏在同一函数里先后调用」：**先取的守卫活到末尾、后取的也活到末尾**——**于是「先读后写」在同一函数内会自己跟自己死锁。**

第十二条是「写守卫在函数里被 `drop` 显式放掉」：**之后的读写就没有它了**——显式放与提前结束作用域是同一回事。

第十三条是「`ensure_op` 用在 `delete` 上」：同形——`Ok(_)` 丢弃那个被删的计数。

第十四条是「两个读守卫同时存在」：**都拿得到**——`RwLock` 允许多读者。**于是并发查询是它的设计前提。**

第十五条是「读守卫未放、另一个线程要写」：写者等待——**于是长事务的读会拖住写。**
## 关键取舍

- **宏里先克隆再取守卫。** 绕开借用检查；代价是一次 `Arc` 克隆（一次原子加）。
- **守卫绑到 `_` 开头的名字。** 不告警、活得久；代价是「与单独的 `_` 差一个字符就毁了这把锁」，而这个差别不明显。
- **`unwrap()` 而不是 `?`。** 简单；代价是锁中毒直接 panic。
- **`ensure_op` 只记日志。** 流程不中断；代价是「写失败」被记录而不被上报。
- **`ensure_op` 用 `Debug` 打印。** 信息全；代价是日志里是调试格式。
- **两个取锁宏只接受 `ident`。** 调用处必须先落成局部变量；代价是不能直接传字段访问。
- **宏只覆盖「取锁」这一件事。** 池级守卫仍是手写；代价是两种写法在同一层并存。


七条取舍的共同背景是**这是一层薄薄的执行器**：它把存储细节收在宏与几个方法里。

再一条：**`ensure_op` 与 `flusho` 的显式 `else` 分支并存**——同一层里两种「写失败怎么办」。
## 边界与常见误解

- **`_kv_store_lock` 是真正的绑定。** 只有单独的 `_` 才是立即丢弃。
- **`unwrap()` 让锁中毒 panic。** 不是返回 `Err`。
- **`ensure_op` 不中断流程。** 只打日志。
- **两个取锁宏的参数是 `ident`。** 不能传任意表达式。
- **`flushc` 不用这两个宏。** 它不 `acquire` 单个存储。
- **宏里那句 `clone` 是必须的。** 不克隆会让守卫借住调用方的变量。

- **宏只做两件事。** 取锁与记错。
- **`ident` 限制与克隆配套。** 必须先落成局部变量。
- **宏在块里调用则锁在块末放。** 作用域决定。
- **`ensure_op` 丢弃 `Ok` 里的值。** 不能用来取值。
- **同一函数里先读后写会自锁。** 两个守卫都活到末尾。
- **显式 `drop` 与作用域结束等价。** 都是提前放锁。
- **`ensure_op` 丢弃删除的计数。** `Ok(_)`。
- **多读者可共存。** `RwLock` 的语义。
- **读不放在拖写。** 长读会挡住写者。
- **池级守卫是手写的。** 没做成宏。
- **宏的选择按借用检查的麻烦、不按重复次数。**
- **宏有两种形态。** 取锁型与记录型。
- **取锁型各展开两句。** 记录型展开一个 `match`。
- **三个宏都展开成语句、不是表达式。** 因此不能放在「需要一个值」的位置。
- **`ident` 限制让宏只能接受变量名。** 例如不能传 `self.kv_store`；要先把它绑定为局部变量。
## 源码落点

- [`executor_ensure_op` 的 `match`](/D:/opensource-repos/search/sonic/core/src/executor/macros.rs#L8-L15)：`Ok(_) => {}`、`Err(err) => tracing::error!("executor operation failed: {:?}", err)`。
- [`executor_kv_lock_read` 的三步](/D:/opensource-repos/search/sonic/core/src/executor/macros.rs#L17-L23)：`$store:ident`、`$store.clone()`、`.lock.read().unwrap()`、`_kv_store_lock`。
- [`executor_kv_lock_write` 与读版只差一个词](/D:/opensource-repos/search/sonic/core/src/executor/macros.rs#L25-L31)：`$store.clone()`、`.lock.write().unwrap()`、`_kv_store_lock`。
- [`flushb` 里两种守卫并存](/D:/opensource-repos/search/sonic/core/src/executor/flushb.rs#L11-L13)：`let _kv_read_guard = self.kv_pool.lock_read_access();`、`let _fst_write_guard = self.fst_pool.lock_write_access();`。
- [`flushc` 不用那两个宏](/D:/opensource-repos/search/sonic/core/src/executor/flushc.rs#L12-L29)：两把池写守卫与 `(self.kv_pool.erase(...), self.fst_pool.erase(...))` 的配对。

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)：`core/src/executor/macros.rs`、`flushb.rs`、`flushc.rs`、`list.rs`，本页所有符号的出处。
- [Rust 参考：模式与绑定](https://doc.rust-lang.org/reference/patterns.html)：本页只用它确认「`_` 不绑定值、而以下划线开头的标识符仍是一个绑定」这条语义。

## 与主核 / AI 的关系

这是一组「把取锁的三步收成一句」的宏。需要记住的三条边界是——下划线开头的名字仍是绑定（只有单独的 `_` 才立即丢弃）、宏里的 `unwrap` 会把锁中毒变成 panic、以及参数是 `ident` 因而调用处必须先落成局部变量。把第一条里那一个字符的差别丢掉，写出来的锁等于没拿——而这个错误不会报、只会静默地少一把锁。
