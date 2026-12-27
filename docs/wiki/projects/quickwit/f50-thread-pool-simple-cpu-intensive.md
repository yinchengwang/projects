---
project: quickwit
feature: thread-pool-simple-cpu-intensive
title: "Quickwit quickwit-common 的 thread_pool：mod.rs 定义两个 LazyGauge（ongoing_tasks、pending_tasks，subsystem thread_pool）与 Panicked（Display 为 scheduled task panicked）；simple.rs 的 SimpleThreadPool 持 Arc<rayon::ThreadPool> 与两个 Gauge，run_cpu_intensive 用 oneshot + GaugeGuard 返回 impl Future<Output=Result<R, Panicked>>，闭包先 drop pending guard 再判 tx.is_closed()；small_task_executor 用 LazyLock、线程数 (num_cpus()/3).max(2)；get_underlying_rayon_thread_pool 返回 Arc<ThreadPool>"
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-common/src/thread_pool/mod.rs
    symbols: [fmt, quickwit_metrics, LazyGauge, lazy_gauge, simple, with_priority, get_underlying_rayon_thread_pool, run_cpu_intensive, THREAD_POOL_ONGOING_TASKS, THREAD_POOL_PENDING_TASKS, ongoing_tasks, pending_tasks, name, subsystem, thread_pool, Panicked, Display, write, scheduled, task, panicked, std, error, Error]
  - path: quickwit/quickwit-common/src/thread_pool/simple.rs
    symbols: [std, sync, Arc, futures, Future, TryFutureExt, quickwit_metrics, Gauge, GaugeGuard, gauge, labels, tokio, oneshot, tracing, error, Panicked, THREAD_POOL_ONGOING_TASKS, THREAD_POOL_PENDING_TASKS, Clone, struct, SimpleThreadPool, thread_pool, ongoing_tasks, pending_tasks, impl, new, num_threads_opt, rayon, ThreadPoolBuilder, thread_name, format, panic_handler, num_threads, build, expect, labels, gauge, parent, run_cpu_intensive, cpu_intensive_fn, span, Span, current, pending_tasks_guard, GaugeGuard, new, oneshot, channel, spawn, drop, is_closed, enter, ongoing_tasks, result, tx, send, map_err, Panicked, small_task_executor, SMALL_TASK_EXECUTOR, LazyLock, new, num_cpus, max, must_use, get_underlying_rayon_thread_pool, thread_pool, clone]
---

# Quickwit quickwit-common 的 thread_pool：mod.rs 定义两个 LazyGauge（ongoing_tasks、pending_tasks，subsystem thread_pool）与 Panicked（Display 为 scheduled task panicked）；simple.rs 的 SimpleThreadPool 持 Arc<rayon::ThreadPool> 与两个 Gauge，run_cpu_intensive 用 oneshot + GaugeGuard 返回 impl Future<Output=Result<R, Panicked>>，闭包先 drop pending guard 再判 tx.is_closed()；small_task_executor 用 LazyLock、线程数 (num_cpus()/3).max(2)；get_underlying_rayon_thread_pool 返回 Arc<ThreadPool>

## 先讲个场景

Quickwit 有一批「**CPU 密集**」的小活要跑（< 200 毫秒）。 **跑在哪？不是 `tokio::spawn_blocking`，而是 Quickwit 自己管的 rayon 线程池**——**于是**有 `quickwit/quickwit-common/src/thread_pool/`。 **这一页看它的 `mod.rs`（36 行）与 `simple.rs`（154 行）：`run_cpu_intensive` 怎么把一个闭包扔进池、怎么用两个指标量出「排队中」与「正在跑」、任务 panic 时调用方拿到什么**。


Quickwit 有一批「**CPU 密集**」的小活要跑（< 200 毫秒）。

**跑在哪？不是 `tokio::spawn_blocking`，而是 Quickwit 自己管的 rayon 线程池**——**于是**「有 `quickwit/quickwit-common/src/thread_pool/`」。

**这一页看它的 `mod.rs`（36 行）与 `simple.rs`（154 行）：`run_cpu_intensive` 怎么把一个闭包扔进池、怎么用两个指标量出「排队中」与「正在跑」、任务 panic 时调用方拿到什么**。

**下面先说表。**

**它在 `quickwit-common/src/thread_pool/` 下**——**于是**「`simple.rs`、`with_priority.rs` 与 `mod.rs`」。

**下面进入正文。**

**再看「`mod.rs` 的 `mod simple; pub mod with_priority;`」**——**于是**「simple 私有、with_priority 公开」。

**于是**「它用 `pub use simple::{…}` 把两个函数抬上来」。

**再看「`mod.rs` 里 `use std::fmt;`」**——**于是**「`Display` 要用」。

**于是**「`quickwit_metrics::{LazyGauge, lazy_gauge}`」。

**再看「`simple.rs` 的 `use super::{Panicked, THREAD_POOL_ONGOING_TASKS, THREAD_POOL_PENDING_TASKS};`」**——**于是**「从父模块拿两样都没公开」。

**再看「doc 里那句 `num_cpus` cores」**——**于是**「说的是池的默认线程数」。

**再看「`run_cpu_intensive` 的 doc 里 `two important differences`」**——**于是**「两条：池是 Quickwit 管的、任务可取消」。

**再看「`simple.rs` 的版权头与 `mod.rs` 一样」**——**于是**「Apache-2.0」。

**再看「这个模块的 `with_priority` 是 `pub mod`」**——**于是**「本页没读它」

**再看「`small.rs` 里 `use futures::{Future, TryFutureExt};`」**——**于是**「`Future` 做返回类型」。

**再看「`mod.rs` 顶部 `use quickwit_metrics::{LazyGauge, lazy_gauge};`」**——**于是**「宏导入」。

**再看「`mod.rs` 的 `Panicked` 在 `Display` 里 `write!(f, "scheduled task panicked")`」**——**于是**「文案无池名」
## 一句话职责

`thread_pool/mod.rs`：`mod simple; pub mod with_priority;`、重导出 `simple::{get_underlying_rayon_thread_pool, run_cpu_intensive}`；**两个 `pub(super) static LazyGauge`**——`THREAD_POOL_ONGOING_TASKS`（name `ongoing_tasks`）与 `THREAD_POOL_PENDING_TASKS`（name `pending_tasks`），都 `subsystem: "thread_pool"`；**`pub struct Panicked;`**（`Display` 写 `scheduled task panicked`、实现 `std::error::Error`）。 `thread_pool/simple.rs`：**`struct SimpleThreadPool { thread_pool: Arc<rayon::ThreadPool>, ongoing_tasks: Gauge, pending_tasks: Gauge }`**；**`new(name, num_threads_opt)`** 用 `rayon::ThreadPoolBuilder::new().thread_name(…).panic_handler(…)`，按 `name` 取 `labels!` 建两个子 gauge；**`run_cpu_intensive<F, R>(&self, cpu_intensive_fn: F) -> impl Future<Output = Result<R, Panicked>>`**——建 `GaugeGuard::new(&self.pending_tasks, 1.0)`、`oneshot::channel()`、`thread_pool.spawn(move || { drop(pending_tasks_guard); if tx.is_closed() { return; } let _guard = span.enter(); …; let result = cpu_intensive_fn(); let _ = tx.send(result); })`，返回 **`rx.map_err(|_| Panicked)`**；**`small_task_executor()`** 用 `LazyLock` 建 `"small_tasks"` 池、线程数 **`(crate::num_cpus() / 3).max(2)`**；公开函数 **`run_cpu_intensive`** 带 `#[must_use = "run_cpu_intensive will not run if the future it returns is dropped"]`；**`get_underlying_rayon_thread_pool()`** 返回 `Arc<rayon::ThreadPool>` 克隆。

## 机制是什么

### 两个 LazyGauge 与 Panicked

```
pub(super) static THREAD_POOL_ONGOING_TASKS: LazyGauge = lazy_gauge!(
    name: "ongoing_tasks",
    description: "number of tasks being currently processed by threads in the thread pool",
    subsystem: "thread_pool",
);
pub(super) static THREAD_POOL_PENDING_TASKS: LazyGauge = lazy_gauge!(name: "pending_tasks", …);
pub struct Panicked;
impl fmt::Display for Panicked { fn fmt(…) { write!(f, "scheduled task panicked") } }
impl std::error::Error for Panicked {}
```

**两个 `LazyGauge` 都是 `pub(super)`**——**于是**「本模块可见」。 **`Panicked` 是单元结构体**——**于是**「`Display` 写一句、`Error` 空实现」。

### `run_cpu_intensive` 的流程

```
let pending_tasks_guard = GaugeGuard::new(&self.pending_tasks, 1.0);
let (tx, rx) = oneshot::channel();
self.thread_pool.spawn(move || {
    drop(pending_tasks_guard);
    if tx.is_closed() { return; }
    let _guard = span.enter();
    let _ongoing_task_guard = GaugeGuard::new(&ongoing_tasks, 1.0);
    let result = cpu_intensive_fn();
    let _ = tx.send(result);
});
rx.map_err(|_| Panicked)
```

**guard 建在 `spawn` 之前**——**于是**「排队就已计入 pending」。 **闭包第一句 `drop(pending_tasks_guard)`**——**于是**「开始跑就不再算排队」。 **`tx.is_closed()`**——**于是**「future 被丢掉就不干活」。 **`span.enter()`**——**于是**「tracing span 跨线程」。 **`GaugeGuard::new(&ongoing_tasks, 1.0)` 绑 `_ongoing_task_guard`**——**于是**「跑时 ongoing 计」。 **`tx.send(result)`**。 **`rx.map_err(|_| Panicked)`**——**于是**「接收端通道关（闭包 panic）映射成 `Err(Panicked)`」。

### `small_task_executor` 与两个公开函数

```
static SMALL_TASK_EXECUTOR: LazyLock<SimpleThreadPool> = LazyLock::new(|| {
    let num_threads: usize = (crate::num_cpus() / 3).max(2);
    SimpleThreadPool::new("small_tasks", Some(num_threads))
});
pub fn run_cpu_intensive(…)-> impl Future<…> { small_task_executor().run_cpu_intensive(cpu_intensive_fn) }
pub fn get_underlying_rayon_thread_pool() -> Arc<rayon::ThreadPool> { small_task_executor().thread_pool.clone() }
```

**`LazyLock`**——**于是**「第一次用才建」。 **线程数是 vCPU 的三分之一、至少 2**——**于是**「很小」。 **`get_underlying_rayon_thread_pool`**——**于是**「拿底层 rayon 池的 `Arc`」。

<figure class="wiki-viz" data-viz="quickwit-f50-thread-pool-simple-cpu-intensive" data-kind="flow-chart" data-title="Quickwit 的 thread_pool：simple 池、Panicked 与两个 LazyGauge"></figure>

## 数据结构长什么样

### 三个类型

| 名字 | 形态 | 说明 |
|---|---|---|
| `THREAD_POOL_ONGOING_TASKS` | `LazyGauge` | `ongoing_tasks` |
| `THREAD_POOL_PENDING_TASKS` | `LazyGauge` | `pending_tasks` |
| `Panicked` | 单元结构体 | `Display` 为 `scheduled task panicked` |
| `SimpleThreadPool` | 结构体 | `thread_pool`、`ongoing_tasks`、`pending_tasks` |

**于是**「两个 gauge 共享、两个类型」。 **于是**「`SimpleThreadPool` 三个字段」。

### 函数一览

| 函数 | 可见性 | 作用 |
|---|---|---|
| `run_cpu_intensive(&self, f)` | `fn` | 池上的跑法 |
| `run_cpu_intensive(f)` | `pub fn` | 用 `small_task_executor()` |
| `get_underlying_rayon_thread_pool()` | `pub fn` | 返回 `Arc<rayon::ThreadPool>` |
| `small_task_executor()` | `fn` | `LazyLock` 静态池 |
| `SimpleThreadPool::new` | `fn` | 建池 |

**于是**「两个 `pub`」。 **于是**「`run_cpu_intensive` 同名两层（一个方法、一个函数）」。 **于是**「`#[must_use]` 只标在公开的那个」。

### 指标

| 指标 | 含义 |
|---|---|
| `ongoing_tasks` | 正在被线程处理的 |
| `pending_tasks` | 在队列里等着的 |

**于是**「两个都带 `labels!(pool => name)` 子 gauge」。 **于是**「`small_tasks` 这个池的 labels 是 `pool = small_tasks`」。


**读完这一节**：**一张类型表、一张函数表、一张指标表**——**于是**形状清楚。

**「两个 gauge 共享、两个类型」**——**于是**「`LazyGauge` 与 `Panicked`」。

**「两个 `pub`」**——**于是**「`run_cpu_intensive` 与 `get_underlying_rayon_thread_pool`」。

**再看「类型表里 `SimpleThreadPool` 三个字段」**——**于是**「`thread_pool`、`ongoing_tasks`、`pending_tasks`」。

**于是**「三个都是可克隆的」。

**再看「函数表里两个同名」**——**于是**「一个是方法、一个是自由函数」。

**于是**「签名相同、接收者不同」。

**再看「指标表那两行」**——**于是**「都带 `pool => name` 子 gauge」。

**于是**「`small_tasks` 的 label 就是 `pool = small_tasks`」。

**于是**「指标按池分组」。

**于是**「表里写清楚了」。

**再看「函数表里 `run_cpu_intensive` 方法那一行」**——**于是**「收 `&self` 与 `cpu_intensive_fn`」。

**于是**「泛型 `F`、`R`」。

**于是**「返回 `impl Future<Output = Result<R, Panicked>>`」。

**再看「类型表里 `Panicked` 那行」**——**于是**「单元结构体、`Display` 写 `scheduled task panicked`」。

**于是**「`impl std::error::Error for Panicked {}`」。

**于是**「没写 `source`」。

**于是**「无内部错误」。

**再看「函数表里 `get_underlying_rayon_thread_pool`」**——**于是**「返回 `Arc<rayon::ThreadPool>` 克隆」。

**于是**「用的是 `small_task_executor()` 的池」。

**于是**「不是任意池」。

**于是**「只这一个」。

**再看「测试里那四个名字」**——**于是**「`test_run_cpu_intensive`、`…_panicks`、`…_panicks_do_not_shrink_thread_pool`、`…_abort`」。

**于是**「名字里有拼写 `panicks`」。

**再看「指标表那两列」**——**于是**「指标名与含义」。

**于是**「两行」。

**再看「类型表里两个 `LazyGauge`」**——**于是**「常量名大写、名字小写」。

**于是**「`THREAD_POOL_ONGOING_TASKS` ↔ `ongoing_tasks`」。

**再看「函数表里 `SimpleThreadPool::new`」**——**于是**「收 `name` 拿到 `static str` 与可选的线程数」。

**于是**「`name` 是 `&` 静态 `str` 类型」。

**于是**「进 `format!` 与 `labels!`」。


**再看「函数表里 `small_task_executor`」**——**于是**「`fn small_task_executor` 返回一个静态引用」。

**于是**「`static` 字段名 `SMALL_TASK_EXECUTOR`」。

**再看「两个常量名 `pub(super)`」**——**于是**「只有父模块能看到」。

**于是**「`simple.rs` 用 `super::THREAD_POOL_…`」。

**于是**「不是 `pub`」。

**于是**「别处拿不到这两个 gauge」。

**再看「`SimpleThreadPool` 的 `#[derive(Clone)]`」**——**于是**「三个字段都克隆」。

**于是**「`Arc<rayon::ThreadPool>` 克隆只加计数」。

**于是**「`Gauge` 克隆也便宜」。

**于是**「表里没标 derive」。

**再看「类型表里 `SimpleThreadPool` 的可见性」**——**于是**「`struct` 不是 `pub`、只在 `simple.rs` 内用」。

**于是**「表里只写名字与字段」。

**于是**「函数表里 `SimpleThreadPool::new` 也是私有」。

**再看「三张表之外」**——**于是**「没有别的表」。

**于是**「函数表之外只列了几个私有函数」。

**再看「`Panicked` 还实现了 `Error`」**——**于是**「可当 `Box<dyn Error>`」。

**于是**「能进 `anyhow`」。
## 怎么实现的

**再看「`tests` 里最后一个断言」**：**`assert!(counter.load(Ordering::SeqCst) < 100)`。**

**于是**「1000 个任务里活的少于 100 个」。


### 为什么不用 `tokio::spawn_blocking`

**doc 注释说 `spawn_blocking` 只该用于 IO、因为它不限线程数**——**于是**「CPU 密集另管一个 rayon 池」。 **于是**「线程数可控」。 **于是**「`small_tasks` 只给 `(num_cpus()/3).max(2)`」。 **于是**「超过 200ms 或占用超三分之一 vCPU 的，用别的执行器」。

### 为什么 `pending_tasks_guard` 在 `spawn` 前建、在闭包里 drop

**建在调用方**——**于是**「任务入队时就 +1」。 **`drop` 在闭包开头**——**于是**「轮到它跑时就 -1、转成 ongoing」。 **`GaugeGuard::new(&self.pending_tasks, 1.0)`**——**于是**「drop 减 1.0」。 **于是**「两个 gauge 一增一减」。

### 为什么先 `tx.is_closed()` 再干活

**doc 说「还没真正调度前，先看 spawner 是否还关心结果」**——**于是**「`await` 之前 future 被丢、就跳过 CPU 活」。 **于是**「`#[must_use]` 提示不 `await` 就不跑」。 **于是**「让已调度但未运行的任务可被取消」。 **于是**「`tx.is_closed()` 真则直接 `return`」。

### 为什么 `span.enter()` 放闭包开头

**`let span = tracing::Span::current();` 在外面取**——**于是**「捕获当前 span」。 **`span.enter()` 在闭包内**——**于是**「rayon 线程上那一段也在这个 span 下」。 **于是**「`_guard` 一直作用到 `cpu_intensive_fn()` 结束」。

### 为什么 Panicked 在 `map_err` 里造

**`rx.map_err(|_| Panicked)`**——**于是**「`oneshot::Receiver` 出错（发送端被 drop、通常是 panic）映射成 `Panicked`」。 **于是**「调用方得到 `Err(Panicked)`」。

### 为什么 `new` 要有 `panic_handler`

**`panic_handler(move |_my_panic| { error!("task running in the quickwit {name} thread pool panicked"); })`**——**于是**「线程里 panic 会记 error 日志」。 **于是**「线程不会因为 panic 而缩池」——**这也是测试 `test_run_cpu_intensive_panicks_do_not_shrink_thread_pool` 验证的**。

### 测试

四个 `#[tokio::test]`：`test_run_cpu_intensive`（`|| 1` 得 `Ok(1)`）、`test_run_cpu_intensive_panicks`（panic 回来 `is_err()`）、`test_run_cpu_intensive_panicks_do_not_shrink_thread_pool`（100 次 panic 都 `is_err()`）、`test_run_cpu_intensive_abort`（1000 个 future 各带 1ms timeout、任务睡 5ms 后 `counter.fetch_add`，断言 `counter < 100`）。

### 本页不展开的

**`quickwit_metrics` 的 `Gauge`/`GaugeGuard`/`lazy_gauge!`**、**`with_priority` 模块**、**谁调 `run_cpu_intensive`**——**本页没读**。


**再看「`SimpleThreadPool` 的 `#[derive(Clone)]`」**——**于是**「可克隆」。

**于是**「字段都是 `Arc` 与 `Gauge`（可克隆）」。

**于是**「静态池可被多处引用」。

**再看「`SimpleThreadPool::new` 的 `rayon::ThreadPoolBuilder::new()`」**——**于是**「链式设 `thread_name`、`panic_handler`、可选 `num_threads`」。

**于是**「最后 `.build().expect("failed to spawn thread pool")`」。

**再看「`rayon_pool_builder` 是 `mut`」**——**于是**「给了 `num_threads` 就重新赋值」。

**于是**「`if let Some(num_threads) = num_threads_opt { … }`」。


**再看「`rx.map_err(|_| Panicked)` 的闭包」**——**于是**「忽略错误内容、一律 `Panicked`」。

**于是**「`TryFutureExt` 提供 `map_err`」。


**再看「`test_run_cpu_intensive_panicks_do_not_shrink_thread_pool`」**——**于是**「循环 100 次 panic 都 `is_err()`」。

**于是**「断言池没缩」。

**再看「为什么 `test_run_cpu_intensive_abort` 断言 `counter < 100`」**——**于是**「1000 个 future 都带 1ms timeout」。

**于是**「任务睡 5ms」，**于是**「多数被取消」。

**再看「`let _guard = span.enter();`」**——**于是**「拿到 `Entered` 守卫」。

**于是**「变量名前缀 `_` 但绑定名 `_guard` 会活到作用域结束」。

**再看「`tiny` 的 `_ongoing_task_guard`」**——**于是**「解构的 `_` 与下划线命名是两回事」。

**于是**「`GaugeGuard::new(&ongoing_tasks, 1.0)`」。


**再看「测试里 `assert_eq!(run_cpu_intensive(|| 1).await, Ok(1))`」**——**于是**「`Result` 比较用 `PartialEq`」。

**于是**「`Panicked` 得 `PartialEq`? 本页没确认」。

**再看「`tests` 模块里 `use super::*;`」**——**于是**「能调 `run_cpu_intensive`」。

**于是**「`AtomicU64` 计数」。


**再看「`test_run_cpu_intensive_abort` 里 `futures.push(tokio::time::timeout(Duration::from_millis(1), fut))`」**——**于是**「每个 future 1 毫秒超时」。

**于是**「`join_all` 等全部结束」。

**再看「`span.enter()` 要用到哪个 crate」**——**于是**「`tracing::Span::current()`」。

**于是**「`use tracing::error;` 也在」。

**再看「闭包里 `let result = cpu_intensive_fn();`」**——**于是**「`cpu_intensive_fn()` 消费掉」。

**于是**「`result` 进 `tx.send`」。

**再看「`thread_name` 的 `move |thread_id| format!("quickwit-{name}-{thread_id}")`」**——**于是**「`name` 被 `move` 进去」。

**于是**「一条线程一个名字」。

**再看「`panic_handler` 参数 `_my_panic`」**——**于是**「不用它、只记日志」。

**于是**「`_my_panic` 是 panic 载荷」。

**再看「`let _ = tx.send(result);`」**——**于是**「`oneshot::Sender::send` 返回 `Result`」。

**于是**「被 `let _ =` 丢弃」。

**再看「`SimpleThreadPool::new` 两处 `move`」**——**于是**「`panic_handler` 与 `thread_name` 都捕获 `name`」。

**于是**「`name` 是 `Copy`」。
## 一次操作里数据怎么变

**调用 `run_cpu_intensive(f)`**：**`small_task_executor()`** 首次调用建静态池 → **`SimpleThreadPool::run_cpu_intensive(f)`**。

**建 guard 与通道**：**`GaugeGuard::new(&self.pending_tasks, 1.0)`** → **`pending_tasks` +1** → **`oneshot::channel()`** 得 `(tx, rx)`。

**`thread_pool.spawn(move \|\| …)`**：**`drop(pending_tasks_guard)`** → **`pending_tasks` -1** → **`tx.is_closed()`** 真就 `return` → 否则 **`span.enter()`** → **`ongoing` +1** → **`cpu_intensive_fn()`** → **`tx.send(result)`**。

**调用方 `await`**：**`rx.map_err(|_| Panicked)`** → 成功 `Ok(R)`；panic 后 `Err(Panicked)`。

**future 被丢**：**`tx.is_closed()` 真** → 闭包直接 `return` → **`pending` guard 已 drop**、**`ongoing` 没加**。


**下面按五步各走一遍。**

**先调用 `run_cpu_intensive(f)`** → 取静态池。

**再建 guard 与通道** → pending +1。

**再 `spawn`** → 闭包 drop guard、判 `tx.is_closed()`。

**再 `await`** → `Ok(R)` 或 `Err(Panicked)`。

**最后 future 被丢** → 跳过后半。

**再看「调用那步」**——**于是**「`small_task_executor()` 首次建静态池」。

**于是**「`LazyLock` 只建一次」。

**于是**「之后的调用拿同一个」。

**再看「建 guard 那步」**——**于是**「`GaugeGuard::new(&self.pending_tasks, 1.0)` 后 pending +1」。

**于是**「`oneshot::channel()` 得 `(tx, rx)`」。

**于是**「`tx` 被 `move` 进闭包」。

**再看「`spawn` 那步」**——**于是**「闭包第一句 `drop(pending_tasks_guard)`」。

**于是**「再 `tx.is_closed()`」。

**于是**「真就 `return`」。

**再看「`await` 那步」**——**于是**「`rx.map_err(|_| Panicked)` 得 `Result<R, Panicked>`」。

**于是**「成功 `Ok(R)`、失败 `Err(Panicked)`」。

**于是**「调用方匹配」。


**再看「`tx.is_closed()` 在下游 future 被丢时」**——**于是**「返回 `true`」。

**于是**「闭包第一个 `if` 就 `return`」。

**于是**「`tx.send` 没被调用」。

**再看「`tx.send(result)` 之后」**——**于是**「`let _ = tx.send(result);` 忽略错误」。

**于是**「接收端已被丢也不管」。

**于是**「`_guard` 与 `_ongoing_task_guard` 在闭包结束时 drop」。

**再看「`ongoing` guard 的 drop」**——**于是**「`cpu_intensive_fn()` 返回后 `tx.send(result)` 才执行」。

**于是**「闭包结束、`_ongoing_task_guard` drop」。

**再看「用 `small_task_executor()` 那一步」**——**于是**「`LazyLock::new(|| { … })` 闭包只调一次」。

**于是**「`SimpleThreadPool::new("small_tasks", Some(num_threads))`」。

**再看「`GaugeGuard::new(&self.pending_tasks, 1.0)` 的参数」**——**于是**「`&Gauge` 与 `1.0`」。

**于是**「drop 时 gauge 减 1.0」。

**再看「`span.enter()` 之后」**——**于是**「`_guard` 要到闭包结束才 drop」。

**于是**「`_ongoing_task_guard` 同理」。

**于是**「两个都在闭包末尾释放」。


**再看「`thread_pool.spawn(move || { … })` 里的 `move`」**——**于是**「捕获 `pending_tasks_guard`、`tx`、`span`、`ongoing_tasks`、`cpu_intensive_fn`」。

**于是**「全是按值移进去」。

**再看「`dropped future` 那步的结果」**——**于是**「`tx` 被丢、`rx` 也早没了」。

**于是**「闭包直接 return」。

**于是**「两个 guard 都减回来了」。

**再看「`cpu_intensive_fn()` 抛 panic 之后」**——**于是**「`tx.send` 不会执行」。

**于是**「`tx` 被 drop」。

**于是**「接收端 `rx` 报错、`map_err` 成 `Panicked`」。

**再看「`let span = tracing::Span::current();`」**——**于是**「在调用方线程取 span」。

**于是**「`move` 进闭包、rayon 线程里 `enter`」。

**于是**「日志这一段归同一个 span」。

**再看「`rx.map_err` 是惰性的」**——**于是**「只有 `await` 时才运行」。

**于是**「不 `await` 就既不调闭包也不调 `map_err`」。

**再看「`pending_tasks_guard` 被 `drop` 之后」**——**于是**「`pending` 计数减 1.0」。

**于是**「若 `tx.is_closed()` 真、就直接返回、不再加 ongoing」。

**于是**「两个计数的边界清楚」。

**下面进入下一节。**

**再看「正常路径结束时 `_ongoing_task_guard` 的 drop」**——**于是**「`ongoing_tasks` 减 1.0」。

**于是**「`pending` 与 `ongoing` 最后都回到 0」。

**再看「`_guard` 与 `_ongoing_task_guard` 的先后」**——**于是**「`_guard` 是 span 的。

**于是**「`_ongoing_task_guard` 是 gauge 的」。

**于是**「drop 顺序由作用域决定」。

**再看「这一节里的 `+1` 与 `-1`」**——**于是**「全是用 `1.0` 的 `GaugeGuard` 做的」。

**于是**「没有手写 `inc`/`dec`」。
## 关键取舍

- **自管 rayon 池而不是 `tokio::spawn_blocking`。** 线程数可控；代价是「池要建」。
- **`small_tasks` 只 `(num_cpus()/3).max(2)` 个线程。** 很小；代价是「doc 要求任务 < 200ms」。
- **`pending_tasks_guard` 建在 `spawn` 前。** 入队即计；代价是「要在闭包开头手动 drop」。
- **`tx.is_closed()` 提前返回。** 可取消；代价是「不 `await` 就不干活」。
- **`#[must_use]` 提示必须 await。** 编译器提醒；代价是「只是警告」。
- **`Panicked` 是单元结构体。** 表示任务 panic；代价是「不区分哪种 panic」。
- **`span.enter()` 跨线程携带。** 日志有上下文；代价是「每个任务一次」。
- **`LazyLock` 静态池。** 进程内单例；代价是「线程数固定」。
- **两个 gauge 带 `pool` 标签。** 按池分；代价是「多一个 label」。
- **`get_underlying_rayon_thread_pool` 给外部。** 能拿底层池；代价是「暴露 rayon 类型」。


**`SimpleThreadPool` 带 `Clone` 派生**——**于是**「静态池的引用能再借」。

**`.build()` 失败就 `expect` panic**——**于是**「建不了池就直接崩」。

**`num_threads_opt` 用 `Option`**——**于是**「不给就 rayon 默认」。

**代价是**「两种行为」。

**`map_err` 忽略具体错误**——**于是**「`oneshot` 的错误只有『发送端没了』。

**任务睡 5ms 但 timeout 1ms**——**于是**「测取消」。

**`_guard` 命名带下划线但仍是绑定**——**于是**「不在语句末 drop」。

**用 `GaugeGuard` 的 drop 来做 -1**——**于是**「不用手动减」。

**测试用 `AtomicU64` 计数**——**于是**「闭包跨线程也能加」。

**用 `tracing` 的 span 而不是自己传 id**——**于是**「跨线程自动带」。

**闭包里只调 `cpu_intensive_fn()` 一次**——**于是**「`FnOnce`」。

**线程名带池名与线程号**——**于是**「日志里能看出来自哪个池」。

**`panic_handler` 忽略 panic 内容**——**于是**「日志不带上载荷」。

**`tx.send` 结果被丢弃**——**于是**「接收端已没也不报错」。

**`name` 要 `static` 是因为两个闭包都要它**——**于是**「不借局部」。
## 边界与常见误解

**再看「这一节最后一条」**：**`Panicked` 是单元结构体、不携带任何字段。**

**于是**「显示文案固定」。


- **不 await 返回的 future，闭包不会被调用。** `tx.is_closed()` 直接 return。
- **任务 panic 变成 `Err(Panicked)`，线程池不缩小。** 有专门测试验证。
- **`pending_tasks` 在入队时 +1、开始跑时 -1。** 不是跑完才减。
- **`small_tasks` 池线程数 `(num_cpus()/3).max(2)`。** 不是等于核心数。
- **`#[must_use]` 只在公开的 `run_cpu_intensive` 上。** 不在方法上。
- **`ongoing_tasks` 与 `pending_tasks` 是两个 `LazyGauge`。** 都有带 `pool` label 的子 gauge。

- **三张表：类型表、函数表、指标表。** 形状清楚。
- **`ongoing_tasks` 与 `pending_tasks` 是两个 `LazyGauge`。** 一个在跑、一个在等。
- **两个公开函数：`run_cpu_intensive` 与 `get_underlying_rayon_thread_pool`。** 其余是私有。
- **类型表里 `SimpleThreadPool` 三个字段都是可克隆的。** `Arc` 与 `Gauge`。
- **`small_task_executor()` 的池只建一次。** `LazyLock`。
- **指标表两行都带 `pool` 子 gauge。** 按池分。
- **`pending_tasks` 是 `spawn` 之前就 +1 的。** 不是进闭包后才加。
- **`run_cpu_intensive` 方法收 `&self` 与闭包。** 返回 `impl Future`。
- **闭包第一句是 `drop(pending_tasks_guard)`。** 不是先判 `tx.is_closed()`。
- **`Panicked` 实现 `std::error::Error` 的 `impl` 只是一段空体。** 没有 `source`。
- **`await` 得 `Result<R, Panicked>`。** 成功 `Ok`、失败 `Err(Panicked)`。
- **`get_underlying_rayon_thread_pool` 只返回 `small_tasks` 这个池的 `Arc`。** 不是任意池。
- **`tx.send(result)` 的返回值被 `let _ =` 忽略。** 接收端没了也不管。
- **测试名字里有 `panicks` 这种拼写。** 这里照源码原样抄。
- **`tx.send(result)` 在 `cpu_intensive_fn()` 之后。** 不是之前。
- **指标表两列、两行：`ongoing_tasks` 与 `pending_tasks`。** 都有含义说明。
- **常量名大写、指标名小写。** `THREAD_POOL_ONGOING_TASKS` ↔ `ongoing_tasks`。
- **`new` 的 `name` 参数类型是 `&` 静态 `str`。** 它被传给 `format!` 与 `labels!`。
- **`GaugeGuard::new` 的第二个参数是 `1.0`。** drop 时减 1.0。
- **两个 `LazyGauge` 常量是 `pub(super)`。** 别处拿不到。
- **`_guard` 与 `_ongoing_task_guard` 在闭包末尾才 drop。** 不在语句末。
- **`SimpleThreadPool` 带 `#[derive(Clone)]` 派生。** 三个字段都可克隆。
- **future 被丢时 `tx` 与 `rx` 都没了。** 闭包直接 return。
- **`cpu_intensive_fn` panic 时 `tx.send` 不会执行。** `tx` 被 drop、`rx` 出错。
- **`SimpleThreadPool` 不是 `pub` 类型。** 只在 `simple.rs` 里用。
- **`span` 在外层线程取、`enter` 在 rayon 线程。** 这是跨线程的。
- **本页只有三张表，没有别的表。** 函数表外列了私有函数。
- **`rx.map_err` 是惰性的。** 不 `await` 就不运行。
- **`Panicked` 实现 `std::error::Error`。** 能进 `anyhow`。
## 源码落点

- [`THREAD_POOL_ONGOING_TASKS` 与 `THREAD_POOL_PENDING_TASKS`](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/thread_pool/mod.rs#L30-L39)：两个 `lazy_gauge!`、`ongoing_tasks`、`pending_tasks`、`subsystem: "thread_pool"`。
- [`Panicked`](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/thread_pool/mod.rs#L42-L52)：`Display` 写 `scheduled task panicked`、`impl std::error::Error`。
- [`SimpleThreadPool` 与 `new`](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/thread_pool/simple.rs#L29-L56)：三个字段、`rayon::ThreadPoolBuilder::new()`、`thread_name`、`panic_handler`、`num_threads`。
- [`SimpleThreadPool::run_cpu_intensive`](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/thread_pool/simple.rs#L75-L96)：`GaugeGuard::new(&self.pending_tasks, 1.0)`、`oneshot::channel()`、`spawn`、`drop(pending_tasks_guard)`、`tx.is_closed()`、`span.enter()`、`rx.map_err(|_| Panicked)`。
- [`small_task_executor` 与两个公开函数](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/thread_pool/simple.rs#L99-L126)：`LazyLock`、`(crate::num_cpus() / 3).max(2)`、`#[must_use = "run_cpu_intensive will not run if the future it returns is dropped"]`、`get_underlying_rayon_thread_pool()`。
- [测试](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/thread_pool/simple.rs#L129-L201)：`test_run_cpu_intensive`、`test_run_cpu_intensive_panicks`、`test_run_cpu_intensive_panicks_do_not_shrink_thread_pool`、`test_run_cpu_intensive_abort`。

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit/quickwit-common/src/thread_pool/`，本页所有符号的出处。
- [Quickwit 官方文档](https://quickwit.io/docs)：本页只用它说明 Quickwit 这个项目本身。

## 与主核 / AI 的关系

这一页是 Quickwit 的 `thread_pool`：`mod.rs` 两个 `LazyGauge`（`ongoing_tasks`、`pending_tasks`）与 `Panicked`（`Display` 为 `scheduled task panicked`）；`simple.rs` 的 `SimpleThreadPool` 用 rayon 池、`run_cpu_intensive` 以 `oneshot` + 两个 `GaugeGuard` 返回 `impl Future<Output = Result<R, Panicked>>`，闭包先 drop pending guard 再判 `tx.is_closed()`；`small_task_executor` 是 `LazyLock` 静态池、线程数 `(num_cpus()/3).max(2)`。需要记住三条边界——**不 await 不干活**、**panic 变 `Err(Panicked)` 且池不缩**、**`#[must_use]` 只在公开函数上**。
