---
project: quickwit
feature: tower-rate-change-and-mod-reexports
title: "一个「多少活每多长时间」的率：接口两个方法、常量实现的两条 panic 与一次跨周期换算，以及一个「零活就不必除」的分支；再加上 tower 模块那二十个 re-export 与一个可克隆的变更枚举"
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-common/src/tower/rate.rs
    symbols: [Rate, work, work_bytes, period, ConstantRate, new, bytes_per_period, bytes_per_sec, rescale, ByteSize]
  - path: quickwit/quickwit-common/src/tower/change.rs
    symbols: [Change, Insert, Remove]
  - path: quickwit/quickwit-common/src/tower/mod.rs
    symbols: [BoxError, BoxFuture, BoxLayer, BoxService, Buffer, BufferError, BufferLayer, Change, CircuitBreaker, CircuitBreakerEvaluator, CircuitBreakerLayer, Delay, DelayLayer, EstimateRate, EstimateRateLayer, EventListener, EventListenerLayer, LoadShed, LoadShedLayer, MakeLoadShedError, GrpcMetrics, GrpcMetricsLayer, Rate, ConstantRate, RateEstimator, SmaRateEstimator, RateLimit, RateLimitLayer, RetryLayer, RetryPolicy, Timeout, TimeoutExceeded, TimeoutLayer, BalanceChannel, warmup_channel, OneTaskPerCallLayer, TaskCancelled, Pool]
---

# 一个「多少活每多长时间」的率：接口两个方法、常量实现的两条 panic 与一次跨周期换算，以及一个「零活就不必除」的分支；再加上 tower 模块那二十个 re-export 与一个可克隆的变更枚举

## 先讲个场景

限流要回答「每秒钟能做多少」。**光一个整数不够**——**还得知道「这段时间有多长」。** **于是「率」被定义成两个数。

另一个细节：**tower 有一个自带的「变更枚举」，但它不可克隆**——**而这个项目需要能克隆的，于是复制了一份。


第二层麻烦是**「限流器要一个率、但不同地方的记账窗口不同」**：有的按秒、有的按更长的窗口。

**一个是参数、一个是通道里的消息。**

**两件事都小。**

**一句话：两个数、两次断言、一份复制。**

**下面分三段看。**

**一句是「多少」、一句是「多久」。**

**所以这一页其实是在讲「单位」。**

**一条一条来。**

**下面逐条看。**

**两件小事。**

**其中第二件是一个只为「可克隆」而生的复制品。**

**而那个率是限流的参数。**

**而那个复制品是通道里的消息。**

**两样都值一页。**

**下面是细节。**

**两句都是小东西。**
## 一句话职责

`Rate` 是一个 `trait`（`Clone` 超集）：`work()`、`period()`，外加一个默认的 `work_bytes()`。`ConstantRate` 是「两个字段 + 三个构造 + 一个 `rescale`」。`Change<K, V>` 是一个两变体的枚举，`#[derive(Debug, Clone)]`。

## 机制是什么

### `Rate` 的两个必需方法与一个默认方法

```
pub trait Rate: Clone {
    fn work(&self) -> u64;
    fn work_bytes(&self) -> ByteSize { ByteSize(self.work()) }
    fn period(&self) -> Duration;
}
```

**两个必需、一个有默认实现**——**于是任何实现只需要给「活」与「周期」。

**`work_bytes()` 的默认实现是「把那个数当成字节」**——**于是「以字节为单位的率」只要 `work()` 是字节数就够了。** **而「以条数为单位的率」若调 `work_bytes()` 就会得到一个语义错的 `ByteSize`**——**这条默认值是把「字节」当成默认计量单位。

**`Rate: Clone` 让实现必须可克隆**——**于是限流器能拿着「一份率」到处传、而不必共享。

**两个方法都是 `&self`**——**于是率的读取不改状态。

<figure class="wiki-viz" data-viz="quickwit-f34-rate-two-numbers" data-kind="flow-chart" data-title="一个率：多少活、多长时间"></figure>

<figure class="wiki-viz" data-viz="quickwit-f34-rescale-four-steps" data-kind="matrix-grid" data-title="换周期：先放大再乘、再除"></figure>

### `ConstantRate` 的两个字段与两条断言

```
pub const fn new(work: u64, period: Duration) -> Self {
    assert!(!period.is_zero() || work == 0u64);
    Self { work, period }
}
```

**那条断言的形状是「周期不为零、或者活为零」**——**于是唯一允许的「零周期」是「零活」。

**这条断言的意义在 `rescale` 里看得出来**：**那个函数要把 `work / period` 这个比例换算到新周期上**——**周期为零就除零。** **而「零活」那条不参与除法、于是允许。

**`new` 是 `const fn`**——**于是它能被用来初始化常量。** **而 `assert!` 在 `const fn` 里是编译期可见的（若参数是常量）。

**注意它没有「活为负」这种情形**——`u64` 无符号。

### `rescale`：跨周期换算的那一段

```
pub fn rescale(&self, new_period: Duration) -> Self {
    if self.work == 0u64 { return Self::new(0u64, new_period); }
    assert!(!new_period.is_zero());
    let new_work = self.work() as u128 * new_period.as_nanos() / self.period().as_nanos();
    Self::new(new_work as u64, new_period)
}
```

**四步，每一步都可以单独讲**：

| 步骤 | 做什么 | 为什么 |
|---|---|---|
| 一 | 零活直接返回零 | 避开除法断言 |
| 二 | 断言新周期非零 | 否则下面要除零 |
| 三 | 用 `u128` 算中间值 | 两个 `u64` 相乘会溢出 |
| 四 | 把结果转回 `u64` | 目标类型 |

**第三步是这条函数里最值得记的一处**：**`work as u128 * new_period_nanos / old_period_nanos`**——**先放大成 `u128` 再乘、再除。** **若直接用 `u64`，`work * nanos` 几乎必然溢出（纳秒量级是十的九次方）。

**而「先乘后除」这个顺序保住了精度**——**若先除后乘，「五兆字节每五秒」换成「每秒」会先算 `5 / 5` 再乘、那当然也对；但「三字节每七秒」换成每秒、先除就得到 0。** **这条正是「先乘后除」的理由。

**第四步的 `as u64` 是一次可能截断的转换**——**本页只确认它是显式的、不判断是否会真的截断。

### 三个构造捷径

| 构造 | 输入 | 说明 |
|---|---|---|
| `new(work, period)` | 两个数 | 主构造、带断言 |
| `bytes_per_period(bytes, period)` | `ByteSize` + 周期 | 把字节取出当 `work` |
| `bytes_per_sec(bytes)` | `ByteSize` | 周期固定一秒 |

**三个都是 `const fn`**——**于是「每秒五兆」这种率可以写成常量。

**`bytes_per_sec` 只是「把周期填成 `Duration::from_secs(1)`」**——**于是它是 `bytes_per_period` 的一行包装。

### `Change`：为什么复制一份

```
/// A change enum similar to `tower::discover::Change` but cloneable.
// TODO: Remove when the next version of tower (0.4.14?) is released.
#[derive(Debug, Clone)]
pub enum Change<K, V> { Insert(K, V), Remove(K) }
```

**两变体**：插一个 `(K, V)`、删一个 `K`。

**注释把理由写得很直接**：**「类似 `tower::discover::Change`、但可克隆」**——**而 `TODO` 写着「等下一个 tower 版本就删掉它」。**

**于是这是一个「临时的复制品」**——**它存在的原因是上游那个类型不够用（不可克隆）。** **这条「复制一个上游类型、标一个 TODO 等它改」是常见做法、代价是两份语义要同步。


把这两层放在一起看，这一页的主题是**「一个两数的率 + 一个临时的复制类型」**。

`ConstantRate` 的名字里「常量」——**它不是「编译期常量」、而是「率不变」。** **不变的是「活与周期的比例」、不是那两个数本身。**

`Change` 两个变体里 `Insert` 带两个类型参数、`Remove` 只带一个——**于是「加」与「删」的信息量不同。**

`BoxError` 的两个约束 `Send` 与 `Sync`——**于是那种错误能跨线程传。**

而 `BoxFuture` 用 `Pin<Box<...>>`——**这是 Rust 异步里最常见的「装箱未来」形式。**

`mod.rs` 里那行 `pub use change::Change;` 与 `pub use rate::{ConstantRate, Rate};` 相邻——**这一页讲的两样恰好挨着导出。**
## 数据结构长什么样

### `ConstantRate` 的两个字段

| 字段 | 类型 | 说明 |
|---|---|---|
| `work` | `u64` | 每周期能做多少活 |
| `period` | `Duration` | 周期多长 |

**两个字段都是私有的**——**于是外面只能经 `Rate` 的两个方法与三个构造。** **派生的是 `Debug, Copy, Clone`**——**`Copy` 说明它足够小、可平凡复制。

**「`Copy` + `Clone`」两者都存在**——**`Copy` 蕴含 `Clone`，但 `derive` 两个是常见写法（`Copy` 需要一个 `Clone` 实现）。

### `mod.rs` 的二十个 re-export

那个模块文件里两件事：**十七个 `mod` 声明、二十多个 `pub use`、以及两个类型别名。

**两个别名**：

```
pub type BoxError = Box<dyn error::Error + Send + Sync + 'static>;
pub type BoxFuture<T, E> = Pin<Box<dyn Future<Output = Result<T, E>> + Send + 'static>>;
```

**`BoxError` 是「装箱的错误、可跨线程、可跨静态」**——**`BoxFuture` 是「装箱的、被固定住的未来、可跨线程」。**

**这两个别名把「tower 里到处要用的一对类型」缩短成两个短名字**——**于是签名能读。

**二十多个 `pub use` 让外部只 `use tower::X`、不必知道 `X` 在哪个子模块**——**于是「模块的物理组织」与「对外的名字」解耦。** **其中有一个 `pub use rate::{ConstantRate, Rate};`——这一页讲的两样都在这里。

**注意 `mod change;` 与 `pub use change::Change;` 这两行**——**于是「那个可克隆的变更」是这一层对外的名字之一。

### 十七个 `mod` 与二十多个 `pub use` 的对照

**外层模块有十七个子模块**（`box_layer`、`box_service`、`buffer`、`change`、`circuit_breaker`、`delay`、`estimate_rate`、`event_listener`、`load_shed`、`metrics`、`one_task_per_call_layer`、`pool`、`rate`、`rate_estimator`、`rate_limit`、`retry`、`timeout`、`transport`）。

**而 `pub use` 的条目比十七个模块多**（一个模块能导出多个名字）——**于是「模块数」与「对外名字数」不是一一对应。


### `ByteSize` 是一个新类型的包装

`work_bytes()` 返回 `ByteSize(self.work())`——**`ByteSize` 是 `bytesize` 那个库的类型、包着一个 `u64`。**

**于是「多少兆」这种量有一个专门的类型**、不必靠注释说明单位。** 本页只按用法确认它包的是那个数。

### `Duration` 的两个访问器

`rescale` 里用了 `as_nanos()` 两次——**它把「秒」与「纳秒」之间的关系交给标准库。** **而 `is_zero()` 用于两次断言。**

**于是这个类型不自己算时间单位**、全交给 `Duration`。

**两个字段、一个别名、一个枚举。**

### 三个构造都是 `const fn`

**`new`、`bytes_per_period`、`bytes_per_sec` 都标 `const`**——**于是「每秒五兆」这种率能出现在常量位置、甚至在数组长度之类的场景里（若能转成整型）。**

**两个字段 + 三个常量构造 + 一个换算。**

**这一节完。**

### `ByteSize` 与 `Duration` 都不是本项目定义的

**两个类型都来自外部库**（`bytesize` 与标准库）——**于是这个文件对「单位」这件事不自己造词。**

**这一节收尾。**

### 这一节的两个类型

**一个包着数、一个包着时长。**

**两个类型、两个字段。**

**一个数、一个时长。**

**一句话：两个数定义一个率。**

**两个数。**

**完成。**
## 怎么实现的

### 三条测试各自钉住一条断言

`rate.rs` 末尾的三条测试（本页只按函数名与断言读）：

| 测试 | 钉住什么 |
|---|---|
| 零周期应当 panic | `new` 的第一条断言 |
| 零活时零周期可以接受 | 那条断言的「或」分支 |
| `rescale` 的换算 | 五兆每五秒 → 每秒一兆 |

**第三条是最有说服力的一条**：**五兆除以五等于一兆**——**于是「先乘后除」那条顺序立住了。

**第二条钉住的是「零活 + 零周期」这个边界**——**于是「零活不参与除法」这件事被测试守住。


`rescale` 的文档块也有一节 `# Panics`——**它说「新周期为零时 panic」**，与函数体里的第二条断言对应。

`rate.rs` 的测试模块用 `use super::*;`——**于是测试与实现共享文件里的名字。**

`mod.rs` 里 `use std::error;` 与 `use std::pin::Pin;` 两行——**它们只为那两个别名服务。**
## 一次操作里数据怎么变

造 `ConstantRate::bytes_per_sec(ByteSize::mib(5))`：`bytes_per_period` 把 5 兆取成 `work`、周期填一秒 → 得 `(5MiB, 1s)`。

`rescale` 到两秒：零活？否 → 断言两秒非零 → `5MiB * 2s_nanos / 1s_nanos` = 10MiB → 得 `(10MiB, 2s)`。**率不变。

`rescale` 到「零活 + 零周期」：直接返回 `(0, 零周期)`——**那条断言被绕过。

若对一个零周期非零活的率调 `rescale`：**它根本构造不出来**（`new` 已经 panic）。

再看 `Change`：`Change::Insert(k, v)` 或 `Change::Remove(k)` 两种——**可克隆、可 Debug。


第六条是「`rescale` 到一个更小的周期」：`(5MiB, 5s)` 换到 `250ms` → `5MiB * 250ms / 5s` = 0.25MiB → **那条 `as u64` 会把小数截掉。**

第七条是「`rescale` 到一个更大的周期」：`(5MiB, 1s)` 换到 `10s` → 50MiB——**于是「同一份带宽、换了记账窗口」。**

第八条是「两条测试各钉一条断言」：**零周期 panic 那条与「零活 + 零周期」那条**——**它们合起来把 `new` 的断言的两侧都覆盖了。**

第九条是「同一个率被两个限流器各用一次」：**`Copy` 让每次传的都是副本**——于是两者互不影响。

第十条是「`Change` 被克隆」：派生让我们能进需要克隆的通道——**这正是它被复制一份的理由。**

第十一条是「一个 `Rate` 的实现只给两个方法」：默认的 `work_bytes` 把那个数当字节——**于是「条数率」若调它会得到错的字节数。**

第十二条是「`rescale` 的中间值用 `u128`」：**五兆字节 × 纳秒数远超 `u64` 范围**——**这条不是防御性的、是必需的。**

第十三条是「换到一个不能被整除的周期」：`(3B, 7s)` 换到每秒 → `3 * 1e9 / 7e9` 得 0（整数除法）——**于是「小率换到小窗口」会归零。**

第十四条是「同一份率换回原周期」：`rescale(原周期)` → 得原样的两个数。**这条是它的自反性。**

第十五条是「一个零活的率被 `rescale` 到零周期」：**返回零活零周期**——于是「零」这件事在这种率上可以自由缩放。

第十六条是「两个不同周期的率相乘」：**本页不涉及乘法**——率的组合不在这个文件里。

第十七条是「`work_bytes` 被覆盖」：某个实现可以自己给字节语义——**于是「条数率」也能定义一个正确的字节换算。**

第十八条是「零活的率永远不 panic」。**这条正是断言里那个「或」的意义。**
## 关键取舍

- **率定义成「活 + 周期」两个数。** 不假设「每秒」；代价是消费方要自己乘除。
- **`work_bytes` 有默认实现。** 字节率的实现省一行；代价是「非字节率」默认值是语义错的。
- **零活允许零周期。** 避开除法；代价是「零周期」有两种含义（零活时合法、否则非法）。
- **两条断言而不是返回 `Result`。** 简单；代价是「配错了就 panic」而不是「报错」。
- **`rescale` 用 `u128` 中转。** 不溢出；代价是一次类型转换。
- **`rescale` 先乘后除。** 保精度；代价是范围上更紧。
- **三个构造都是 `const fn`。** 能定义常量；代价是 `assert!` 要在编译期求值（常量参数下）。
- **复制一份 `Change`。** 上游不可克隆；代价是两份语义、一个 `TODO`。


八条取舍的共同背景是**这是一个「给限流器喂参数」的值类型**：它越简单、越容易被组合。

再看 `Change` 那个 `TODO`——**它把「这段代码是临时工」写在了类型上。**
## 边界与常见误解

- **零周期只在活为零时合法。** 否则 `new` panic。
- **`rescale` 对零活先返回、不检查新周期。** 于是「零活 + 零周期」能被造出来。
- **`work_bytes` 的默认实现把那个数当字节。** 非字节率要自己覆盖。
- **`rescale` 先乘后除。** 反过来会丢精度。
- **`ConstantRate` 是 `Copy`。** 不只是可克隆。
- **`Change` 是一个临时的复制品。** 有 `TODO` 等上游改。
- **`mod.rs` 的 `pub use` 比子模块多。** 与模块数不一一对应。

- **`as u64` 会截断小数。** 换到更小周期时要注意。
- **换算不假设「每秒」。** 周期是任意的。
- **两条测试覆盖断言的两侧。** panic 与允许。
- **`Copy` 让传参是副本。** 互不影响。
- **`Change` 可克隆。** 这是它存在的理由。
- **条数率不该调 `work_bytes`。** 默认值假设单位是字节。
- **`u128` 是必需的。** 不是防御。
- **小率换到小窗口可能归零。** 整数除法。
- **`rescale` 对原周期是自反的。** 换回去得原值。
- **零活可在任意周期上缩放。** 包括零周期。
- **率的组合不在这个文件。** 本页只讲单个率。
- **`ByteSize`/`Duration` 来自外部。** 不自己造单位。
- **`work_bytes` 可覆盖。** 每个实现自己决定。
- **零活永远不 panic。** 那条断言的后半。
- **本页不涉及率的组合。** 只讲单个率。
## 源码落点

- [`Rate` 的两个必需方法与默认 `work_bytes`](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/tower/rate.rs#L19-L31)：`fn work(&self) -> u64;`、`fn work_bytes(&self) -> ByteSize`、`fn period(&self) -> Duration;`。
- [`ConstantRate` 的两个私有字段与派生](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/tower/rate.rs#L33-L40)：`#[derive(Debug, Copy, Clone)]`、`work: u64`、`period: Duration`。
- [`new` 的那条断言](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/tower/rate.rs#L42-L58)：`assert!(!period.is_zero() || work == 0u64);` 与 `# Panics` 那段文档。
- [`rescale` 的四步](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/tower/rate.rs#L74-L84)：零活分支、`assert!(!new_period.is_zero())`、`as u128` 的乘除、`as u64`。
- [三条测试各自钉住的断言](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/tower/rate.rs#L94-L118)：`test_rescale_zero_duration_panics`、`test_rescale_zero_duration_accepted_if_no_work`、`test_rescale`（5MiB/5s → 1MiB/1s）。
- [`Change` 的两个变体与那段 TODO](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/tower/change.rs#L15-L21)：`similar to tower::discover::Change but cloneable`、`#[derive(Debug, Clone)]`、`Insert(K, V)`/`Remove(K)`。
- [`BoxError` 与 `BoxFuture` 两个别名](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/tower/mod.rs#L56-L60)：`Box<dyn error::Error + Send + Sync + 'static>` 与 `Pin<Box<dyn Future<Output = Result<T, E>> + Send + 'static>>`。
- [十七个子模块与那批 `pub use`](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/tower/mod.rs#L14-L52)：`mod delay;` 等十七行，以及 `pub use rate::{ConstantRate, Rate};` 等导出。

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit/quickwit-common/src/tower/` 下 `rate.rs`、`change.rs`、`mod.rs`，本页所有符号的出处。
- [`Duration::as_nanos` 说明](https://doc.rust-lang.org/std/time/struct.Duration.html)：本页只用它确认「该返回 `u128` 的纳秒数」这条语义。

## 与主核 / AI 的关系

这是限流之前的一小块：一个率就是两个数，而「换算周期」这件事靠 `u128` 中转与「先乘后除」。需要记住的三条边界是——零周期只在零活时合法、`rescale` 对零活先返回（于是它不检查新周期）、以及 `work_bytes()` 的默认实现把数当字节。把第三条当成通用做法，会在「每秒条数」这种率上报出一个语义错的字节数。
