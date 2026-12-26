---
project: quickwit
feature: wait-drop-guard-oneshot
title: "一个「等它完」的把手：一条只送一次的通道、发送端包进一个守卫（丢弃即关闭）、接收端只 await 并忽略结果；于是「守卫还活着」就是「还没完」，被提前丢弃与正常结束在等待方看来一样"
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-control-plane/src/ingest/wait_handle.rs
    symbols: [WaitHandle, WaitDropGuard, new, wait, rx, oneshot, channel, Receiver, Sender, TryRecvError, try_recv]
---

# 一个「等它完」的把手：一条只送一次的通道、发送端包进一个守卫（丢弃即关闭）、接收端只 await 并忽略结果；于是「守卫还活着」就是「还没完」，被提前丢弃与正常结束在等待方看来一样

## 先讲个场景

某一方在干活（比如一次 ingest 完成）——**另一方要怎么「等它完」？** **可以每次都手动发一个信号**——**但那样「提前返回」或「出错返回」的路径上很容易忘了发。**

**于是换一种：**拿住一个「守卫」，**它一被丢弃就自动把通道关掉**——**等的那边于是立刻醒。** **于是「还没完」这件事就等价于「守卫还活着」。**


第二层麻烦是**「等待的那边怎么知道另一个做完了」**：通道、或者别的。

**一句结束：守卫还活着，就还没完。**

**下面分两段来看。**

**一句结束：通道、守卫、把手三样。**

**这节到此。**


某一方在干活，另一方要等它完，这样的事在异步代码里很常见。


一个通用办法是出一条通道，干活的一方在结束那一刻把它关掉。


于是有了这个两半的小结构，一个叫守卫、一个叫把手，各拿通道一半。

**两样各一段。**
## 一句话职责

`WaitHandle` 是一个 `oneshot::Receiver<()>` 的包装；`WaitDropGuard` 是一个 `oneshot::Sender<()>` 的包装；`WaitHandle::new()` 开一条 `oneshot::channel()`、把发送端包进守卫、接收端包进把手、两个一起返回；`WaitHandle::wait(self)` 等那条通道、**把结果丢掉**。

## 机制是什么

### `new()` 开一条通道、分成两样

```
pub fn new() -> (WaitDropGuard, WaitHandle) {
    let (tx, rx) = oneshot::channel();
    let wait_drop_guard = WaitDropGuard(tx);
    let wait_handle = WaitHandle { rx };
    (wait_drop_guard, wait_handle)
}
```

**一条 `tokio::sync::oneshot` 通道**（只能送一次）——**发送端 `tx` 进守卫、接收端 `rx` 进把手。** **两个一起返回**——**于是调用方能「一个自己拿着、一个交给要等的人」。**

**「`oneshot::channel()`」**——**一种「一送一收」的通道**——**送的值是 `()`（空）。** **于是「这个通道只为通知、不为传数据」。**

### `wait(self)` 忽略结果

```
pub async fn wait(self) {
    let _ = self.rx.await;
}
```

**它 `await` 那条通道、把结果放进 `_` 丢掉。**

**「`rx.await` 的结果」有两种**：**`Ok(())`（有人送了那个空值）**或**`Err(RecvError)`（发送端在送之前就没了）。** **两种都被那个 `_` 吞掉**——**于是 `wait` 只是一个「等到通道有动静为止」的 await。**

**而 `wait(self)` 收的是 `self`（按值）**——**于是它消费那个把手；等待只能一次。**

### `WaitDropGuard` 什么都不做

```
pub struct WaitDropGuard(#[allow(dead_code)] oneshot::Sender<()>);
```

**它只是包着那个发送端、没有 `Drop` 实现。** **于是「它被丢弃」时那个 `Sender` 的默认丢弃行为生效：** **如果还没送过值、丢弃发送端会关闭通道**——**于是 `rx.await` 从「等待」变成「`Err`」。**

**「`#[allow(dead_code)]`」**——**那个字段在这个文件里从没被读过**——**于是加这个属性不告警。** **而它「被读到」就出在「丢弃」上（不是读字段、是析构）。**

**「不手动 `send`」**——**这个文件里没有一处 `tx.send`**——**于是匿名的「通道关」或「送值」不区分：** 反正 `wait` 不看结果。

### 于是「守卫还活着」=「还没完」

**因为「守卫被丢弃 ↔ 通道关闭 ↔ 等待结束」。** **于是把守卫放在「工作完成」那一刻才丢（比如作用域结束时），等待的人就在那一刻醒来。**

**这条的关键是「守卫的生命期 = 工作的生命期」**——**于是「忘了发信号」这种事不再可能：** 守卫的析构就是信号。

<figure class="wiki-viz" data-viz="quickwit-f35-wait-handle-oneshot" data-kind="flow-chart" data-title="一个只等「关掉」的信号：拿住守卫就是没完"></figure>

<figure class="wiki-viz" data-viz="quickwit-f35-wait-two-halves-fields" data-kind="matrix-grid" data-title="两半各一个字段：接收端与发送端"></figure>

### 那个 `rx` 与 `oneshot::Receiver`

**`WaitHandle` 里那个字段是 `rx: oneshot::Receiver<()>`**——**私有**。**于是外面只能用 `wait`、看不到那个接收端。**

**而测试里能看（同一个模块里、能访问私有字段）**——**于是测试里能 `wait_handle.rx.try_recv()` 检查「此刻还没结果」。** **那个 `try_recv` 对空通道给的是 `TryRecvError::Empty`。**


把这两层放在一起看，这一页的主题是**「用守卫的生命期表示一个工作的完成」**。

**那个 `oneshot::channel()` 返回的是一个 `(Sender, Receiver)` 元组**——**于是正好拆成两份。**

**那个 `WaitHandle::new()` 不返回 `Result`**——**于是开通道不会失败。**

**那个 `wait(self)` 返回 `()`**——**于是调用方「等完」就接着往下。**

**那个 `rx.await` 在 tokio 里让出当前任务**——**于是等的时候别人能继续跑。**

**那个 `oneshot` 通道是 tokio 提供的**——**于是这是一个异步原语。**
## 数据结构长什么样

### `WaitHandle` 一个字段

```
pub struct WaitHandle { rx: oneshot::Receiver<()> }
```

**一个接收端、类型参数是 `()`**——**于是没人送「内容」。**

### `WaitDropGuard` 一个字段

**一个 `oneshot::Sender<()>`。** **标了 `#[allow(dead_code)]`。** **它是公开的元组结构体**——**于是外面能构造（整个元组公开）。**

### 两个类型「各拿一半」

**守卫拿发送端、把拿接收端。** **两者分开返回**——**于是「谁该拿哪一个」由调用方定。**

### 那个 `()` 值

**通道的「值类型」是 `()`**——**于是送进去的只能是「空」。** **这条说明这个通道的用途是「信号」、不是「数据」。**


### 没有别的字段

**两个结构各只一个字段**——**于是它们都是「薄包装」。** **没有别的状态、没有计时、没有错误。**

### 两个类型都是 `pub`

**`WaitHandle` 与 `WaitDropGuard` 都公开**——**于是模块外能用。** **而那个 `rx` 字段私有。**

### 那个 `()` 不是 `Sender<()>` 的「空」

**`oneshot::Sender<()>`**——**它的类型参数是 `()`**——**于是「送的东西」就是「什么也没有」。**

**两个薄包装、一条单次通道。**

**一个包接收端、一个包发送端。**

**一个接收端、一个发送端。**

**没有计时、没有透传。**

**两个结构各自一个字段。**

**一个 `Receiver`、一个 `Sender`。**

**一个包发送端的、一个包接收端的。**

**两样各一份、没有别的。**

**两个薄薄的类型、各一字段。**

**字段类型不同、各拿通道一半。**

**一个把手、一个守卫。**

### 两个类型没有其它方法

**`WaitDropGuard` 一个方法也没有**——**于是它全靠「被丢」干活。**

### `WaitHandle` 只有两个方法

**`new` 与 `wait`**——**于是「造一对」与「等完」各一个。**


它的形状就是一条通道的两半，一半交给守卫，一半交给把手。


两者各只有一个字段，除此之外没有别的东西。


看守卫的那一半是谁在手里、把手那一半交给谁，都由调用方安排。


若有多个工作要等，就为每个工作各开一对这样的两半。


下面看这两个类型各自的字段、以及这条通道的类型参数是怎么定的。


那个类型的参数是空元组，所以它只承载「有动静」这一件事，不传数据。


读完这一节后要记住的就一句话：一条通道、两个薄结构、各占一半。


那两半之间没有别的耦合，全靠底层那条单次通道联系起来。

**那两个结构都不存任何别的数据**——**于是「一个把手」就是「一个接收端」。**
## 怎么实现的

### 为什么 `wait` 忽略 `Err`

**「发送端被丢弃」也是一种「等待结束」**——**于是等待方不必区分「有人送了」与「通道没了」。** **于是 `let _ =`。**

**这句 `let _ =` 值得记**——**它把两种结果都吞掉。** **于是「提前丢弃守卫」在等的那边与「正常结束」看起来一样。**

### 为什么 `WaitDropGuard` 没有 `Drop` 实现

**因为要做的正是「什么都不做、让 `Sender` 的默认丢弃生效」。** **于是不需要手写析构。** **那个 `#[allow(dead_code)]` 说明它连读都不读。**

### 那个测试的断言方式

**测试里 `wait_handle.rx.try_recv()` 期望 `TryRecvError::Empty`**——**于是能断言「此刻还没结果」。** **那个 `mut wait_handle` 是可变的、因为 `try_recv` 要 `&mut self`。**

### 本页不展开的

**谁在业务里用这个 `WaitHandle`、以及它等的是哪个 ingest 流程**——**本页没读。** **也**`WaitDropGuard` 被丢弃的具体位置。


**整个文件才四十多行**——**结构非常小。**

**那种「守卫」在别的语言里叫「drop guard」**——**于是靠语言自身的丢弃语义。**

**那种「守卫」与「把手」各拿一半**——**于是「掉了」与「等着」各在一处。**

**那个 `WaitDropGuard` 的元组字段是 `pub`**——**于是别人也能构造它。**

**那个测试文件尾巴在 `#[cfg(test)] mod tests` 里**——**于是只在测试时编。**

**那个 `wait` 用一个 `async fn`**——**于是它在 tokio 或任何运行时里能 `.await`。**

**那个「请勿显式发送」这事没在代码里写**——**本页只按「没有一处 `send`」说。**
## 一次操作里数据怎么变

**开一对**：`WaitHandle::new()` → 通道开出、`tx` 进守卫、`rx` 进把手。

**在还没有结果时试收**：`rx.try_recv()` → `TryRecvError::Empty`。

**守卫被丢弃（还没送过值）**：通道被关闭 → 等待方 `self.rx.await` 得到 `Err(RecvError)` → `let _` 吞掉 → `wait` 返回。

**顺序反过来**（先 `wait`）：它一直 `await` 到守卫被丢弃为止。

**先丢守卫再等**：等的时候立刻得到 `Err` → 返回。


**再看一次幂等性**：**`wait` 只能调一次**——**因为它收 `self`。** **于是「等两次」做不到、也不需要。**

**一个细节是 `WaitHandle::new()` 每次开新通道**——**于是「每对守卫与把手」是一条独立的信号。**

**再看「守卫被 `drop` 掉、然后再 `wait`」**：**退出来立刻**——**于是「先丢再等」也安全。**

**一个细节是「等」是异步的**——**于是它不阻塞线程**——**而等不到的时候它就挂在那里。**

**再看「同一个把手被两个任务同时 `wait`」**：**做不到**——**因为 `wait` 收 `self`、只能移动给一个。** **于是「一等一」由类型保证。**

**一个细节是那种「一个发送端多个接收端」的通道（`broadcast`）**——**本页用的是 `oneshot`、一个接收端。**

**再看「把守卫存进一个 Vec」**：**它增加引用计数？**——**不、`Sender` 不可克隆**——**于是它只能移动到一个位置。**

**一个细节是「守卫被丢」是有序的**：**先丢的哪个守卫、后丢的哪个**——**本页只按单个守卫说。**

**再看「一个 `WaitHandle` 被 drop 掉」**：**它收的是一个接收端**——**于是「等的人不要了」。** **本页不推断那之后守卫那边会怎样。**

**一个细节是「actor 的 mailbox 里那个消息」**——**本页不展开它的调用场景。**

**再看「守卫在某个作用域结束才丢」**：**作用域结束 → 丢 → 通道关 → 等的人醒。** **这是「守卫生命期 = 工作生命期」的用法。**

**一个细节是「`wait` 里的 `self`」**：**它消费之后、原来的变量不能再用了**——**于是类型系统挡住重复等待。**

**再看「一个异步任务里等它」**：**`tokio::spawn(async move { handle.wait().await; … })`**——**类型上 `handle` 被移进那个任务。**

**一个细节是「等完了再做什么」**——**那是调用方的事、不在这个文件。**

**再看「一个没有守卫的把手」**：**不可能——`new` 总是成对返回两者。** **本页只按那一个构造器说。**

**再看「测试里那个 `mut`」**：**要 `mut` 才能 `try_recv`**——**于是那行测试写的是 `mut wait_handle`。**
## 关键取舍

- **用 `oneshot::channel::<()>()` 当「完成信号」。** 只等一次；代价是「值类型是空、不传数据」。
- **发送端包进守卫、不手动 send。** 信号随析构；代价是「提前丢弃也被当成完成」。
- **`wait` 吞掉 `Result`。** 等的人只关心「完没完」；代价是「不知道是不是正常结束」。
- **`WaitDropGuard` 无 `Drop` 实现。** 靠默认丢弃；代价是「它不是显式发送」。
- **`#[allow(dead_code)]`。** 字段不读不警告；代价是「看上去像没用」。
- **`wait(self)` 按值。** 等一次；代价是「不能重复等」。
- **`rx` 私有。** 外界只能 `wait`；代价是「想看状态得在模块内」。
- **守卫是元组、字段公开。** 外面能构造；代价是「字段也公开」。


八条取舍的共同背景是**一个只有两个结构的等待信号**。

**它没有「超时」**——**于是等多久由外面的 `tokio::time::timeout` 之类管。**

**它没有 `Debug`/`Clone` 之类的 derive**——**本页只按代码确认。**

**它没有「值」**——**于是这个通道只做「通知」、不做「传递」。**
## 边界与常见误解

- **守卫被丢弃会使等待结束。** 没送过值也结束。
- **`wait` 吞掉 `Err`。** 于是分不出「正常」与「没了」。
- **`wait(self)` 按值。** 等待只能一次。
- **通道值类型是 `()`。** 不传数据。
- **`WaitDropGuard` 没有 `Drop` 实现。** 靠 `Sender` 默认丢弃。
- **测试里能 `try_recv`。** 同一个模块、能看私有。

- **`wait` 只能调一次。** 收 `self`。
- **每次 `new` 开一条新通道。** 两者一一对应。
- **先丢守卫再等没问题。** 立即返回。
- **`wait` 是异步的。** 不阻塞线程。
- **一个把手只能给一个任务等。** `self` 移动。
- **这里是一条单次通道。** 不是广播。
- **`Sender` 不克隆。** 守卫只能移动。
- **本页只讲单个守卫。** 不展开多个。
- **把把手丢弃是「不等了」。** 接收端没了。
- **调用场景本页不展开。** 只看这个文件。
- **守卫在作用域结束才丢。** 那是一个用法。
- **`wait` 后用不了原把手。** 被消费了。
- **`wait` 返回 `()`。** 等完接着做。
- **`let _` 处没有别的语句。** 等完就返回。
- **`WaitDropGuard` 没有方法。** 靠析构。
- **`new` 总是一对返回。** 不会分开造。
- **测试里那个把手要 `mut`。** `try_recv` 要可变借用。

- **两个类型的字段都是私有的。** 外面读不到。


- **两个类型的字段都是私有的。** 外面读不到里面。

- **没有别的状态。** 只有那一个字段。
## 源码落点

- [`WaitHandle` 与那个 `rx` 字段](/D:/opensource-repos/search/quickwit/quickwit/quickwit-control-plane/src/ingest/wait_handle.rs#L16-L18)：`pub struct WaitHandle { rx: oneshot::Receiver<()> }`。
- [`new()`：开一条 `oneshot::channel::<()>()`、分成守卫与把手两样返回](/D:/opensource-repos/search/quickwit/quickwit/quickwit-control-plane/src/ingest/wait_handle.rs#L20-L28)：`let (tx, rx) = oneshot::channel();`、`WaitDropGuard(tx)`、`WaitHandle { rx }`。
- [`wait(self)` 的 `let _ = self.rx.await`](/D:/opensource-repos/search/quickwit/quickwit/quickwit-control-plane/src/ingest/wait_handle.rs#L30-L32)：`pub async fn wait(self) { let _ = self.rx.await; }`。
- [`WaitDropGuard` 与 `#[allow(dead_code)]`](/D:/opensource-repos/search/quickwit/quickwit/quickwit-control-plane/src/ingest/wait_handle.rs#L35)：`pub struct WaitDropGuard(#[allow(dead_code)] oneshot::Sender<()>);`。
- [测试里的 `try_recv()` 断言 `TryRecvError::Empty`](/D:/opensource-repos/search/quickwit/quickwit/quickwit-control-plane/src/ingest/wait_handle.rs#L37-L45)：`use tokio::sync::oneshot::error::TryRecvError;`、`wait_handle.rx.try_recv().unwrap_err()`、`TryRecvError::Empty`。

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit/quickwit-control-plane/src/ingest/wait_handle.rs`，本页所有符号的出处。
- [`tokio::sync::oneshot` 文档](https://docs.rs/tokio/latest/tokio/sync/oneshot/index.html)：本页用它确认「`oneshot` 只送一次、发送端丢弃后接收端会得到错误」这条语义。

## 与主核 / AI 的关系

这一页是一个 43 行的小文件：一条只送一次的通道，发送端包进「守卫」、接收端包进「把手」，等的一方 `await` 并吞掉结果。需要记住的三条边界是——守卫被丢弃就会让等待结束（即便没送过值）、`wait` 把 `Err` 也吞掉所以分不出「正常」与「没了」、以及 `wait(self)` 按值所以只能等一次。把第二条当成「能区分成功」，会在需要区分的地方拿不到信号。
