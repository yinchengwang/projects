---
project: risingwave
feature: actor-run
title: Actor::run 的子任务与消费者并发驱动
page_type: feature
schema_version: 2
refs:
  - path: src/stream/src/executor/actor.rs
    symbols: [Actor, run, run_consumer, spawn_blocking_drop_stream]
  - path: src/stream/src/executor/subtask.rs
    symbols: [wrap, SubtaskHandle, SubtaskRxExecutor]
  - path: src/stream/src/task/actor_manager.rs
    symbols: [spawn_actor, create_actor, wrap_executor, is_stateful_executor]
  - path: src/stream/src/executor/mod.rs
    symbols: [StreamConsumer, is_stop, all_stop_actors]
  - path: src/expr/core/src/expr_context.rs
    symbols: [expr_context_scope, vnode_count, VNODE_COUNT]
  - path: src/stream/src/lib.rs
    symbols: [CONFIG]
---

# Actor::run 的子任务与消费者并发驱动

## 先讲个场景

集群在做一次 reschedule，meta 决定把某个 fragment 从 node A 挪到 node B。流程是：先给 A 上的 actor 发一条带 `Stop` mutation 的 barrier，等它退出，再在 B 上建新的。你盯着 dashboard，看到的却是另一种景象：`barrier_latency` 从平时的 40 毫秒涨到三秒多，`actor_count` 那条曲线在 A 上迟迟不降，checkpoint 卡在同一个 epoch 上反复重试。meta 的日志说「waiting for actors to stop」，但 CPU 不高、IO 不忙、网络也正常。

你 ssh 上去看 await tree。RisingWave 给每个 actor 注册了一个 await-tree 的 key（`await_tree_key::Actor(actor_id)`），把当前的 await 栈打出来，会看到这个 actor 停在：

```
Actor 1001: `materialize_mv_xxx`
  Epoch 138
```

`Epoch 138` 是 `run_consumer` 里给当前这一轮 barrier 挂的 await-tree span 的名字。也就是说 actor 还活着，还在等消费者交出下一条消息——不是死锁，不是 panic，就是「还没轮到它退出」。

继续往下问三个问题，答案会一层层把这一页讲的东西揭开：

1. **这条 stop barrier 到底谁收的？** 是 `DispatchExecutor` 的 `StreamConsumer::execute` 那条流。actor 自己不做消息处理，它只驱动这条流，把流里吐出来的 barrier 交回 `LocalBarrierManager`。
2. **除了这条流，actor 里还有别的东西在跑吗？** 有，但不是一个「tokio 任务」，而是同一条 future 里被 `tokio::join!` 并排 poll 的第二支：`join_all(self.subtasks)`。子任务的通道容量是 1，所以它和主链之间是有背压的。
3. **退出为什么要那么久？** 因为 `run_consumer` 在 `break` 之后还要做两件事：把整棵 executor 树连同它缓存的数据交给 blocking 线程去 drop（`spawn_blocking_drop_stream`），以及把手里那条 stop barrier 补交一次（`result.map(...)` 里的 `collect`）。这两步都在 actor 自己的 future 里，所以「actor 退出慢」不等于「actor 卡住」。

这一页讲的就是 `Actor::run` 这三十行：它怎么把两支 future 绑在一起、`join!` 的返回值为什么只要 `.1`、四层 `scope` 是怎么套上去的、以及退出路径上那三个「先做什么后做什么」的顺序为什么不能换。还有一个必须说清的现实：**当前源码里子任务这条路径是空的**——`wrap_executor` 里那两行 `subtask::wrap` 被注释掉了，`subtasks` 恒为 `vec![]`。不理解这件事，读这一页会读出一个不存在的行为。

## 一句话职责

`Actor::run` 把两件事绑在一条 future 上并发推进：**消费者主循环**（`run_consumer`，把 executor 树吐出的 barrier 逐条交回 `LocalBarrierManager`）与**若干子任务**（`join_all(subtasks)`，每个子任务把一段有状态算子链搬进自己的一条 future，用容量 1 的 `mpsc` 通道与主链相连），以消费者的结果作为 actor 的成败，并把时区与严格模式、`FRAGMENT_ID`、`VNODE_COUNT`、`CONFIG` 四份上下文注入到这两支的运行作用域里。

## 机制是什么

### 它解决什么

三个具体问题，每个都能在 `run` 的函数体里指到对应那几行。

**第一，让「一个 actor 内的多段算子链」能并发推进，而不用为每段开一个 tokio 任务。** 一个 actor 是一棵 executor 树的实例，树是单链串起来的：上游算子的输出就是下游算子的输入。大部分算子只是转发，但**有状态算子**（`is_stateful_executor` 里点名的 `HashAgg`、`HashJoin`、`DeltaIndexJoin`、`Lookup`、`StreamScan`、`StreamCdcScan`、`DynamicFilter`、`GroupTopN`、`Now`）会持续大量读状态存储，一次读可能要等远端。如果整条链都在一个 future 里串行 poll，那么一个算子等 IO 的时候整条链都停住——包括那些本来可以继续算的算子。`subtask::wrap` 的做法是：把这段子链包成一条独立 future 塞进 `subtasks`，主链那侧换成一个 `SubtaskRxExecutor`（只是 `ReceiverStream` 的薄壳），两边靠容量 1 的通道传消息。于是「IO 等待」和「CPU 计算」在同一个线程上交替推进，而不是互相堵住。

**第二，把「actor 怎么退出」写成一个有确定步骤的过程，而不是靠流自然结束。** 分布式流处理里，一个 actor 的退出必须和 barrier 对齐：它得先收到通知（stop barrier），再停止产出，再把这条 barrier 交回去让 owner 知道「我已经停了」，最后才释放资源。这四步里任何一步漏掉，meta 侧就会一直等。`run` 通过 `join!` 把「主循环返回」这件事变成一个**可观察的返回值**，然后由 `run_consumer` 里的三步收尾（drop 流、补 collect、`debug!` 日志）和一个 `.map()` 统一处理。

**第三，让算子代码不用背上下文参数。** `run` 把四个值套成 task-local：`expr_context_scope`（时区 + 严格模式）、`FRAGMENT_ID`、`VNODE_COUNT`、`CONFIG`。于是表达式求值里的 `vnode(..)`、`now()`、`chunk_size()` 都能直接读到，不必从 `ExecutorParams` 一路当实参传到表达式工厂。

### 它不解决什么

四条边界，都是读代码时最容易高估 `run` 的地方。

**不做取消。** `tokio::join!` 是「等两支都完成」，不是「一支完成就砍掉另一支」。如果子任务卡在某个 await 上永远不返回，`run_consumer` 即使已经 `break` 出了循环，`join!` 仍然不会返回——actor 就永远不退出。这正是 `select!` 与 `join!` 的分水岭：`select!` 会在 `.1` 先完成时丢掉 `.0`（顺带 drop 掉那些 future），`join!` 不会。这里选 `join!` 是有意的，因为子任务里握着状态存储的写缓冲，半路砍掉比等它收尾更危险。

**不传播子任务的错误。** `SubtaskHandle` 的类型是 `impl Future<Output = ()> + Send + 'static`。输出是 `()`，不是 `StreamResult<()>`。子任务内部的错误在 `wrap` 里就被 `tracing::error!` 消化掉了，而且它只区分两种情况打日志：「下游子任务失败了」和「下游子任务失败后又出了另一个错」。所以 actor 的成败**只由消费者决定**。

**不做背压决策。** 通道容量 1 是 `wrap` 里写死的 `mpsc::channel(1)`，`run` 只是把它驱动起来。真正的背压发生在子任务 `tx.send(item).await` 那一刻——发不进去就挂在那里等。`run` 不参与这个判断，也不给「子任务落后多少」这类指标。

**不管任务怎么起来。** `run` 拿到的 `self` 已经是构造好的 `Actor`。真正 `runtime.spawn` 的地方在 `spawn_actor` 里，`run` 只是被 `.and_then(|actor| actor.run())` 接到那条 future 后面。`Actor::new` 的第三个参数 `_metrics: Arc<StreamingMetrics>` 甚至是**没被使用**的（前缀下划线就是证据），指标全走 `actor_context.streaming_metrics`。

### 上下游是谁

- **上游**：`spawn_actor`。它准备三样东西：`barrier_manager`（`LocalBarrierManager` 的克隆，每个 actor 一份）、`new_output_request_rx`（下游新增请求的接收端）、`actor_config`（可能是 override 之后的）。然后按 node body 分两条路：`SyncLogStore` 走 `create_actor_with_log_store_dispatcher`，其余走 `create_actor`，两者最后都落到 `Actor::new(consumer, subtasks, metrics, actor_context, expr_context, local_barrier_manager)`。再往后是 `runtime.spawn(...)`，外面还裹了 await-tree 的 `register` 和可选的 `tokio_metrics::TaskMonitor`。
- **下游**：`run_consumer` 把 barrier 交给 `self.barrier_manager.collect(id, &barrier)`。这条调用是同步的（不是 async），所以它在主循环里就完成了。actor 的最终结果再回到 `spawn_actor` 那个 `.map()`，`Err` 走 `barrier_manager.notify_failure(actor_id, err)`，把错误登记到这个 actor 名下，让 owner（barrier 的收集者）知道该失败。
- **邻居**：`SubtaskRxExecutor` 与 `DispatchExecutor` 都是 `StreamConsumer` 的实现。`Actor::run` 里 `Box::new(self.consumer).execute()` 这一句就是多态点：传进来的消费者是什么，actor 就驱动什么。生产里是 `DispatchExecutor`，测试里是 `MockConsumer` / `SenderConsumer`。

<figure class="wiki-viz" data-viz="rw-actor-run-join-timeline" data-kind="timeline-gantt" data-title="run_consumer 与 join_all(subtasks) 在同一 future 里的交替推进：join! 等两支都收尾，drop 流搬到 blocking 线程"></figure>

## 数据结构长什么样

### Actor 的五个字段

`Actor<C>` 是一个泛型结构体，`C: StreamConsumer`。字段只有五个：

| 字段 | 类型 | 谁给的 | 在 `run` 里的命运 |
|---|---|---|---|
| `consumer` | `C` | `create_actor` 里构造的 `DispatchExecutor` | `Box::new(self.consumer).execute()` 变成 `BoxedMessageStream` |
| `subtasks` | `Vec<SubtaskHandle>` | `create_nodes` 递归收集 | `std::mem::take` 拿走，送进 `join_all` |
| `actor_context` | `ActorContextRef`（`Arc<ActorContext>`） | `ActorContext::create` | 被读三次：`fragment_id`、`vnode_count`、`config` |
| `expr_context` | `ExprContext` | `BuildActorInfo.expr_context` | `clone()` 后交给 `expr_context_scope` |
| `barrier_manager` | `LocalBarrierManager` | `spawn_actor` 克隆进来 | 循环里 `collect`，收尾时再 `collect` 一次 |

值得单独说的是 `subtasks` 的所有权变化：`run` 的签名是 `pub async fn run(mut self)`，`mut` 就是为了 `std::mem::take(&mut self.subtasks)`。这个 `take` 把 `Vec` 换成一个空的，于是 `self` 之后可以整份 move 进 `run_consumer`（`run_consumer` 的签名是 `async fn run_consumer(self)`，按值拿）。**顺序不能反**：如果先调 `run_consumer(self)`，`self` 已经被 move 走，`take` 就没有对象了。

### SubtaskHandle：一个返回 `()` 的 future

```rust
pub type SubtaskHandle = impl Future<Output = ()> + Send + 'static;
```

这一行类型别名决定了三件事。第一，`Send + 'static`——它能被放到任意线程上 poll（虽然实际上不会被搬走，见下面「不是 spawn」那条）。第二，`Output = ()`——没有错误通道，`join_all` 的结果是 `Vec<()>`，信息量为零。第三，它用 `#[define_opaque(SubtaskHandle)]` 声明成不透明类型，所以 `wrap` 能返回一个「具体类型不可写」的 future，调用方只能把它当 `SubtaskHandle` 用。

配套的 `SubtaskRxExecutor` 更简单，只有一个字段：

```rust
pub struct SubtaskRxExecutor {
    rx: mpsc::Receiver<MessageStreamItem>,
}
```

它的 `Execute` 实现就一行：`ReceiverStream::new(self.rx).boxed()`。**这个壳子存在的唯一理由是让主链看起来和普通 executor 链一样**——下游算子不知道它的上游其实在另一条 future 里跑。

### `wrap` 的通道与两侧

`wrap(input: Executor, actor_id: ActorId) -> (SubtaskHandle, SubtaskRxExecutor)` 建一个 `mpsc::channel(1)`，一侧是 `rx_executor`，另一侧是子任务 future：

```rust
let handle = async move {
    let mut input = input.execute();
    while let Some(item) = input.next().await { ... }
    spawn_blocking_drop_stream(input).await;
}
.instrument_await("Subtask");
```

子任务循环体里有三个判断，顺序是死的：

1. 先算 `to_stop`：`Ok(Message::Barrier(b))` 且 `b.is_stop(actor_id)` 为真、或者消息本身是 `Err(_)`。
2. 再 `tx.send(item).await`。发失败（`SendError`）说明下游已经死了——`Ok(_)` 的那种「下游正常结束」只打 `error!` 一条日志，`Err(e)` 的那种还要再打一条「失败后又出错」。
3. 最后看 `to_stop`，为真就 `break`。

`instrument_await("Subtask")` 是 await-tree 的标注，所以一个卡住的子任务在 await tree 里会显示成 `Subtask` 这一层——这也是排查时区分「卡在主链」还是「卡在子任务」的唯一线索。

### `join!` 的返回值：一个二元组，只有一个值有用

```rust
let run = async move {
    tokio::join!(
        join_all(std::mem::take(&mut self.subtasks)),
        self.run_consumer(),
    )
    .1
}
.boxed();
```

`tokio::join!` 的返回类型是 `(Vec<()>, StreamResult<()>)`。`.1` 取第二个，也就是 `run_consumer` 的结果；`.0` 那个 `Vec<()>` 被直接丢掉。这不是疏忽——`Vec<()>` 里确实没有可用信息（见上面的类型别名）。但它带来一个容易被忽略的后果：**子任务的返回值语义是「结束了」，不是「成功结束了」**。

`.boxed()` 是 `futures::FutureExt` 的方法，把 `async move` 块变成一个 `BoxFuture`。为什么需要它：这个 `async move` 捕获了整个 `self`（一棵 executor 树 + 一个消费者），编译器为它生成的 future 类型可能有几百字节甚至更大，而后面还要套四层 `scope`，每层都会再包一层泛型 future。装箱把这个类型的增长速度从「线性叠加」压成「常数」，代价是一次堆分配和一次虚调用——对一个 actor 只执行一次的 `run` 来说，这个代价可以忽略。

### 五个 task-local，不是四个

`run` 里写了四行 `scope`，但它们并不对应四个 task-local：

| 写法 | 实际注入的 task-local | 类型 |
|---|---|---|
| `expr_context_scope(expr_context, run)` | `TIME_ZONE` + `STRICT_MODE`（两层嵌套） | `String` / `bool` |
| `FRAGMENT_ID::scope(fragment_id, run)` | `FRAGMENT_ID` | `FragmentId` |
| `VNODE_COUNT::scope(vnode_count, run)` | `VNODE_COUNT` | `usize` |
| `CONFIG.scope(config, run)` | `CONFIG` | `Arc<StreamingConfig>` |

前四个由 `define_context!` 宏在 `expr_context` 模块里生成，每个都展开成一个同名的小模块，里面有 `pub type Type`、一个私有的 `tokio::task_local! { static LOCAL_KEY }`、以及 `try_with` / `scope` / `sync_scope` 三个函数。`CONFIG` 不是这套宏生成的，它是 `stream/src/lib.rs` 里直接写的 `tokio::task_local!`，可见性是 `pub(crate)`，因为它要给 `crate::config::chunk_size()` 和 `crate::consistency::enable_strict_consistency()` 两个内部函数用。

宏生成的 `try_with` 有个关键细节：

```rust
pub fn try_with<F, R>(f: F) -> Result<R, ExprError> {
    LOCAL_KEY.try_with(f)
        .map_err(|_| ContextUnavailable::new(stringify!(#name)))
        .map_err(Into::into)
}
```

`tokio::task_local!` 的 `try_with` 在「当前作用域里没设这个值」时返回 `AccessError`，宏把它转成 `ContextUnavailable::new("VNODE_COUNT")` 这种带名字的错误。**所以漏了 scope 的失败模式是显式的 `Err`，不是静默读到默认值**——这一点比全局变量安全，但也意味着错误信息只说「context unavailable」，不会告诉你该去哪补 scope。

<figure class="wiki-viz" data-viz="rw-actor-run-scopes" data-kind="layer-graph" data-title="run 外面套的五层 task-local：CONFIG 在最外，expr_context_scope 内部还有 TIME_ZONE 与 STRICT_MODE 两层"></figure>

## 怎么实现的

### 第一步：开头抠出四个值，注意哪个是 clone

```rust
let expr_context = self.expr_context.clone();
let fragment_id = self.actor_context.fragment_id;
let vnode_count = self.actor_context.vnode_count;
let config = self.actor_context.config.clone();
```

四个值只有两个需要 `clone`。`ExprContext` 里装着时区字符串和严格模式开关，是 `String + bool`，不能 Copy；`config` 是 `Arc<StreamingConfig>`，`clone` 只是引用计数加一，很便宜。另外两个是 `Copy`：`FragmentId` 是 `u32` 的新类型包装，`vnode_count` 是 `usize`。

**为什么必须先把它们抠出来，而不是在 `async move` 块里现读？** 因为 `self` 马上要被 move 进那个异步块（`join!` 的第二个参数是 `self.run_consumer()`）。一旦 move 进去，`self.actor_context` 就跟着走了，外面那四层 `scope` 再想读就读不到了。所以顺序是：先读数、再 move、再用读出来的数去包 scope。这是 Rust 所有权规则逼出来的写法，不是风格选择。

### 第二步：`async move` 块 + `join!` + `mem::take`

```rust
let run = async move {
    tokio::join!(
        join_all(std::mem::take(&mut self.subtasks)),
        self.run_consumer(),
    )
    .1
}
```

这个块第一次被 poll 时，会按顺序求值两个参数：先 `std::mem::take(&mut self.subtasks)` 拿走子任务向量（借用在此结束），再 `self.run_consumer()`（把 `self` 按值 move 进去）。`join!` 拿到两支 future 后，每次被 poll 会**轮流 poll 两支**，谁先 ready 就先记下谁的结果，直到两支都 ready 才整体 ready。

这里有个不显眼但很要紧的性质：**`join!` 是「并发」不是「并行」**。两支 future 在同一个 task 里、同一个线程上跑，只是交替推进。所以子任务省下的不是线程，而是「一个算子等 IO 时另一个算子被饿住」的那段时间。`subtask.rs` 里 `wrap` 的文档注释说的是同一件事：「These subtasks can be concurrently executed to improve the I/O performance, while the computing resource can be still bounded to a single thread.」——**并发是为了让 IO 与计算重叠，而计算资源仍然被限制在一个线程里**。这两句话必须一起读，只读前半句会以为它在开线程。

### 第三步：`.1` 只留消费者结果

前面说过 `.0` 是 `Vec<()>`、`.1` 是 `StreamResult<()>`。这一行代码的实际效果是：**子任务无论怎么结束（正常退出、发不出去、下游死了），都不会影响 actor 的成败判定**。如果哪天有人把 `.1` 改成 `.0.into_iter().collect::<Result<Vec<_>,_>>()`，那 `SubtaskHandle` 的类型也得跟着改成 `Output = StreamResult<()>`，`wrap` 里的错误处理也要重写成「不吞掉、往外抛」。三处改动必须同时做，否则编译都过不去——这是类型系统在保护这个设计。

### 第四步：`.boxed()` 与 `#[inline(always)]`

`run` 带着 `#[inline(always)]` 属性，而它的函数体是一个被 `.boxed()` 过的 future。两者看似矛盾（一个要内联、一个要装箱），其实各管一段：内联提示是给 `spawn_actor` 那条 `.and_then(|actor| actor.run())` 用的——`run` 本身只是「建 future + 套 scope + await」三步，内联进调用点能省掉一次函数调用和一次返回；装箱是给 future 的类型宽度用的。两件事的粒度不同，不冲突。

### 第五步：四层 scope 的套法

```rust
let run = expr_context_scope(expr_context, run);
let run = FRAGMENT_ID::scope(fragment_id, run);
let run = VNODE_COUNT::scope(vnode_count, run);
let run = CONFIG.scope(config, run);
run.await
```

每一行都把上一行的 future 整个包进去，最后 `run` 的类型是 `TaskLocalFuture<..., TaskLocalFuture<..., ...>>` 这样的五层嵌套（`expr_context_scope` 内部还有两层）。`scope` 的语义是「这个值在 `f` 的整个生命周期内可见」：进入 poll 时把值压进 task-local 的栈、future 完成或 drop 时弹出。

**包装顺序影响什么、不影响什么**：只要这五层都在同一个 await 链上，算子执行时五个值都可见，顺序不影响可见性。顺序只影响**弹出次序**（`CONFIG` 在最外层，所以最后弹出）和 panic 时的清理顺序。源码里没有一句话解释为什么选这个次序，能确认的只是：`expr_context_scope` 被放在最内层（第一个套），`CONFIG` 被放在最外层（最后一个套）。**这层顺序没有语义作用，不要从它推导出「谁比谁长寿」之类的设计意图**——`CONFIG` 是 node 级 `Arc`，时区是作业级 `String`，两者寿命谁长谁短取决于调用方，跟套的顺序无关。

### 第六步：`run_consumer` 的循环骨架

```rust
let mut stream = Box::pin(Box::new(self.consumer).execute());
let result = loop {
    let barrier = match stream.try_next().instrument(span.clone())
        .instrument_await(...).await {
        Ok(Some(barrier)) => barrier,
        Ok(None) => break Err(anyhow!("actor exited unexpectedly").into()),
        Err(err) => break Err(err),
    };
    ...
};
```

三个 `match` 分支各有讲究。`Ok(Some(barrier))` 是唯一正常路径——注意 `StreamConsumer::execute` 的 item 类型就是 `StreamResult<Barrier>`，所以「流里只有 barrier」是类型层面保证的，chunk 和 watermark 在 `DispatchExecutor` 内部就被消化掉了（它把数据分发给下游、把 watermark 透传，只有 barrier 会 `yield`）。`Ok(None)` 意味着流结束了但没给 stop 通知，这被当成错误：`anyhow!("actor exited unexpectedly")`。`Err(err)` 原样上抛。

`Box::pin(Box::new(...))` 是双保险的装箱：`execute()` 返回的 `BoxedMessageStream` 本身已经是 `BoxStream`，外面再 `Box::pin` 一次是为了让它在两个 `instrument` 之后仍然满足 `Unpin`（`try_next` 来自 `tokio_stream::StreamExt`，需要 `&mut self`）。两层装箱在性能上只多一次指针跳转，换来的是类型上不用推导。

### 第七步：`is_stop` 命中就先 break，barrier 留在返回值里

```rust
if barrier.is_stop(id) {
    debug!(actor_id = %id, epoch = ?barrier.epoch, "stop at barrier");
    break Ok(barrier);
}
```

`Barrier::is_stop(actor_id)` 的实现是 `self.all_stop_actors().is_some_and(|actors| actors.contains(&actor_id))`，而 `all_stop_actors()` 走 `self.mutation.as_deref()?.all_stop_actors()`——对 `Mutation::Stop` / `Update` / `Add` 三种变体取 `dropped_actors` 集合，其他变体返回 `None`。所以：

- **一个 barrier 可以停一批 actor**：`dropped_actors` 是集合，不是单个 id。
- **`Mutation::Update` 和 `Mutation::Add` 也可能包含「要停的 actor」**：扩缩容时旧 actor 是被 Update/Add 里带的 dropped 集合带走的，不一定有独立的 Stop barrier。
- **`None` 不等于「不停」**：`is_some_and` 对 `None` 返回 `false`，所以没有 mutation 的纯 checkpoint barrier 一律不停。

命中之后 `break Ok(barrier)`——把**这条 stop barrier 本身**作为循环的返回值带出去。这是整段代码里最容易看漏的一处：stop barrier 没有在循环里 `collect`，因为 actor 还没准备好（资源还没释放）。它要在 `result.map` 里补交。

### 第八步：先 `set` 指标，再 `collect`

```rust
current_epoch.set(barrier.epoch.curr as i64);
self.barrier_manager.collect(id, &barrier);
```

顺序是「先更新指标、再回报」。这两句都在主循环里、都是同步调用，看起来很接近，但语义不同：`current_epoch` 是 Prometheus 的 gauge（注册名 `stream_actor_current_epoch`，文档串「Current epoch of actor」，带 `actor_id` 和 `fragment_id` 两个标签），它反映的是「这个 actor 已经推进到哪个 epoch」；`collect` 是把这个 actor 对这个 epoch 的应答登记进 `LocalBarrierManager`，让 owner 有机会凑齐所有 actor。

先 set 后 collect 的实际效果是：**观测者看到的 epoch 永远是「已经收到但可能还没被 owner 凑齐」的那一个**。如果反过来（先 collect 再 set），就会出现一个短暂窗口：owner 已经认为这个 actor 对齐了，但 dashboard 上它的 epoch 还停在上一轮。这个顺序没有正确性问题，只是让指标和实际进度保持单向领先。

顺带说一句 `last_epoch` 与 `span` 的配合：

```rust
last_epoch = Some(barrier.epoch);
span = barrier.tracing_context().attach(new_span(last_epoch));
```

`span` 每轮重建，父 span 是 `None`（`info_span!(parent: None, "actor", ...)`），但它被 `barrier.tracing_context()` 的上下文重新 attach 过。所以日志里的 epoch 关联是**跨进程**的：同一个 epoch 在 meta、上游 actor、这个 actor 上的 span 属于同一条 trace，而不是靠父子关系串起来。

### 第九步：退出前把流丢给 blocking 线程

```rust
spawn_blocking_drop_stream(stream).await;
```

这个函数的全部内容是：

```rust
pub async fn spawn_blocking_drop_stream<T: Send + 'static>(stream: T) {
    let _ = tokio::task::spawn_blocking(move || drop(stream))
        .instrument_await("drop_stream")
        .await;
}
```

为什么不能就地 drop：`stream` 底下是整棵 executor 树，树里每个有状态算子都握着缓存（memtable、hash table、chunk buffer）。drop 这些结构是纯 CPU 活，缓存放得越多越久。如果就地 drop，这段时间里**同一个 runtime worker 线程上的其他 actor 全都停摆**——不是变慢，是彻底不动，因为 tokio 的 worker 是抢占式调度 future 的，一个 future 里连续的同步 CPU 活没有任何让出点。

`spawn_blocking` 把它挪到 tokio 专门为阻塞操作留的线程池，`await` 等它完成。注意那个 `let _ =`：`JoinError`（blocking 任务 panic 或被取消）被显式忽略。理由是此时 actor 已经在退出路径上，drop 里 panic 不值得让整个退出流程失败。

顺带提醒一点：blocking 池不是无限的。tokio 的默认上限是 512 个线程，而本项目在若干**专用** runtime 上显式收紧了它——比如存储侧给 file cache 建 runtime 时，`build_file_cache_spawner` 会读 `FileCacheTokioRuntimeConfig.max_blocking_threads` 并在非 0 时调用 `builder.max_blocking_threads(...)`。所以「把重活丢给 blocking 池」有一个全局并发上限，池满时 `spawn_blocking` 的任务要排队——这也是它不能当万能解的原因。

`.instrument_await("drop_stream")` 是 await-tree 的标注，所以「actor 退出慢」在 await tree 里能直接看出是不是卡在 drop 上。回到开头那个场景：如果 await tree 显示的是 `Epoch 138` 而不是 `drop_stream`，那说明慢的不是释放资源，而是还在等消息。

### 第十步：`result.map` 补交 stop barrier

```rust
let result = result.map(|stop_barrier| {
    self.barrier_manager.collect(id, &stop_barrier);
});
```

`result` 的类型是 `StreamResult<Barrier>`：`Ok` 里是那条 stop barrier，`Err` 里是错误。`Result::map` 只对 `Ok` 生效，所以这一句的语义是「**只有正常停下来的 actor 才补交这条 barrier**」。错误退出的路径不补交——因为 actor 已经失败了，owner 应该走失败处理（`notify_failure`），而不是收到一条「我停好了」的应答。

**为什么补交必须发生在 drop 之后**：commit message 里的理由写在代码注释里——「ensure that all resources」被释放。反过来说，如果先 collect 再 drop，owner 收到应答后会立刻认为这个 actor 已经让出了所有资源，可能马上开始下一步（比如在同一个 node 上建新 actor，或者调度下一轮 reschedule），而实际上旧 actor 还占着内存和状态存储的句柄。在内存紧张的 node 上，这会直接把「优雅退出」变成 OOM。

最后一行 `tracing::debug!(actor_id = %id, ok = result.is_ok(), "actor exit")` 是给「actor 到底怎么退的」留的日志锚点。

### 第十一步：`spawn_actor` 把 `Err` 变成 `notify_failure`

```rust
.and_then(|actor| actor.run())
.map(move |result| {
    if let Err(err) = result {
        tracing::error!(%actor_id, error = ?err.as_report(), "actor exit with error");
        barrier_manager.notify_failure(actor_id, err);
    }
})
```

`and_then` 在这里是 `TryFutureExt::and_then`，不是 `Result::and_then`：前者接受一个返回 future 的闭包，把 `create_actor(...)` 的成功值和 `run()` 串起来，任何一步 `Err` 都直接短路到 `.map`。`as_report()` 来自 `thiserror_ext`，作用是打印错误时**带上 backtrace**（源码注释里明确写了「Intentionally use `?` on the report to also include the backtrace」）。

`notify_failure` 是这个 actor 的错误的唯一出口。它把失败登记进 `LocalBarrierManager`，owner 在凑齐 barrier 时会看到「某个 actor 失败了」而不是「某个 actor 一直没应答」。这两种情况在运维上的处理完全不同：前者要重启作业，后者要等超时。

### 第十二步：子任务这条路径当前是空的

`create_nodes_inner` 一路往下传 `has_stateful: bool` 和 `subtasks: &mut Vec<SubtaskHandle>`，看起来子任务会被收集起来。但真正决定要不要 wrap 的地方是 `wrap_executor`：

```rust
if has_stateful {
    // TODO(bugen): subtask does not work with tracing spans.
    // let (subtask, executor) = subtask::wrap(executor, actor_context.id);
    // subtasks.push(subtask);
    // executor.boxed()

    let _ = subtasks;
}
```

三行 wrap 被注释，只留一个 `let _ = subtasks;` 把未使用参数压掉。注释写的理由是「subtask 和 tracing span 不兼容」。所以**当前生产里 `subtasks` 永远是空 `Vec`**，`join_all(vec![])` 立刻 ready，`join!` 实际只等 `run_consumer` 一支。

这件事值得单列一节而不是塞进边角，因为它决定了怎么读这一页：

- 讲「子任务并发驱动」时，讲的是**这条机制的设计与结构**，不是当前的运行时行为。
- `subtask.rs` 里的 `wrap`、`SubtaskRxExecutor`、容量 1 的通道、`Subtask` 的 await-tree 标注，都是真实代码、能被编译，但只有一个调用点，而那个调用点被注释掉了。
- `is_stateful_executor` 那张九种 node body 的名单目前**只是被计算、被向下传递，没有产生后果**（`has_stateful || is_stateful` 一路传到底，最后落在 `let _ = subtasks;` 旁边）。

这三处只有一起读才成立：单看任一文件都会得出错误结论——只看 `actor.rs` 会以为有子任务在跑；只看 `subtask.rs` 会以为它被广泛使用；只看 `wrap_executor` 会以为 `has_stateful` 是个死参数。

<figure class="wiki-viz" data-viz="rw-actor-run-exit-fork" data-kind="flow-chart" data-title="run_consumer 的三条出口与退出后的三步收尾：stop barrier 在 drop 之后才补 collect"></figure>

## 一次操作里数据怎么变

拿一次真实的缩容走完：actor `1001` 属于 fragment `7`，正在处理 epoch `138` 的数据，meta 决定停掉它。下表只跟这一个 actor。

| 步 | 动作 | `subtasks` | `span` | `last_epoch` | `result` |
|---|---|---|---|---|---|
| 0 | 起点：`spawn_actor` 建好 `Actor`，`runtime.spawn` 那条 future | `vec![]`（wrap 被注释） | — | — | — |
| 1 | `run` 开头抠四个值：`expr_context` clone、`fragment_id = 7`、`vnode_count`、`config` clone | `vec![]` | — | — | — |
| 2 | `mem::take(&mut self.subtasks)` 拿走空向量 | 变成 `vec![]`（`self` 里的那份被换空） | — | — | — |
| 3 | `join!` 第一次 poll：`join_all([])` 立刻 ready，`run_consumer` 开始跑 | 已 move 进 future | `Actor 1001`（`new_span(None)`） | `None` | 未产出 |
| 4 | 五层 scope 套好，`run.await` 进入 | — | 同上 | `None` | — |
| 5 | 循环收到 epoch 138 的普通 barrier | — | `Actor 1001`，`prev_epoch=137`、`curr_epoch=138` | `Some(138)` | — |
| 6 | `is_stop(1001)` 为假（138 的 mutation 是 `None` 或别的） | — | 同上 | 同上 | — |
| 7 | `current_epoch.set(138)` | — | 同上 | 同上 | — |
| 8 | `barrier_manager.collect(1001, &barrier)` | — | 同上 | 同上 | — |
| 9 | `last_epoch = Some(138)`，`span` 用 `tracing_context` 重建 | — | 重建后仍叫 `Actor 1001`，epoch 标签换成 138 | `Some(138)` | — |
| 10 | 下一轮 `try_next()`，收到 epoch 139 的 barrier，mutation 里 `dropped_actors` 含 1001 | — | 同上 | `Some(138)` | — |
| 11 | `is_stop(1001)` 为真：`debug!("stop at barrier")` | — | 同上 | `Some(138)` | `Ok(barrier139)` |
| 12 | 跳出循环，`spawn_blocking_drop_stream(stream).await` | — | await tree 显示 `drop_stream` | `Some(138)` | `Ok(barrier139)` |
| 13 | blocking 线程 drop 完整棵 executor 树，主线程恢复 | — | 回到 `Actor 1001` | `Some(138)` | 同上 |
| 14 | `result.map` 里补 `collect(1001, &barrier139)` | — | 同上 | 同上 | 同上 |
| 15 | `debug!("actor exit")`，`run` 返回 `Ok(())` | — | — | — | — |
| 16 | `spawn_actor` 的 `.map`：`Ok` 分支什么都不做（不 `notify_failure`） | — | — | — | — |

五点值得留意。

**第一，第 9 步之后 `last_epoch` 和第 10 步收到的 barrier 是错位的。** `last_epoch` 记的是「上一轮处理过的」，而 `try_next()` 正在等的可能是下一轮。这解释了为什么 `span` 的 epoch 标签总是落后一条：它描述的是「我处理完的那个 epoch」，不是「我正在等的那个」。await tree 里看到的 `Epoch 138` 就是这个语义——actor 停在这里等 139。

**第二，`subtasks` 在第 2 步之后就不再属于 `self` 了。** 它被 move 进 `join_all` 的 future，而 `self` 被 move 进 `run_consumer`。这两支 future 之间**没有任何共享的可变状态**——它们唯一的联系是构造之前就建好的 `mpsc` 通道（在 `wrap` 里）。所以「子任务和主链并发安全」不是靠锁保证的，是靠所有权在编译期就分开了。

**第三，第 12 到 13 步之间是唯一的跨线程点。** 整个 `run` 除了这一段全在 runtime worker 线程上；只有 drop 流这一下跳到 blocking 线程池，再 `await` 回来。这也是为什么 `spawn_blocking_drop_stream` 要求 `T: Send + 'static`——跨线程 move 需要 `Send`，放进 blocking 池需要 `'static`。

**第四，第 14 步的补交只有一次，而且在 drop 之后。** 循环里那条 `collect`（第 8 步）交的是**普通 barrier**，第 14 步交的是**stop barrier**。同一个 actor 在一个 epoch 上只交一条，但退出时会多交一条「我停了」的消息——这两条 barrier 的 epoch 不同（138 和 139），所以 owner 侧不会把它们当成重复。

**第五，表里没有「子任务先结束然后主链继续」这一行。** 因为 `join!` 是两个都等，不存在「一支先结束就整体结束」。如果哪天 `subtasks` 非空，第 3 步到第 12 步之间就会多出一条并行轨：子任务的 `Subtask` span 和主链的 `Actor 1001` span 交替出现在 await tree 里，谁被 poll 取决于谁先 ready。

### 换成错误退出，表里改哪几行

把第 10 步换成「`try_next()` 返回 `Err(e)`」（比如上游的 remote input 断了），后面全变：

- 第 11 步变成 `break Err(e)`，不动 `current_epoch`、不 `collect`；
- 第 12 步照做（流还是要 drop）；
- 第 14 步 `result.map` **不执行**——`Err` 直接穿过 `map`；
- 第 15 步的 `debug!` 打印 `ok = false`；
- 第 16 步 `spawn_actor` 的 `.map` 里 `Err` 分支执行：`tracing::error!` + `notify_failure(1001, err)`。

再换一种：把第 10 步换成「流结束了但没给 stop 通知」（`try_next()` 返回 `Ok(None)`），得到的是 `Err(anyhow!("actor exited unexpectedly"))`。**这条分支是这一页最容易被误读的地方**：流的自然结束不是正常退出，而是异常。原因是 `DispatchExecutor::execute` 的循环只有在 `try_batch_barriers` 返回 `None`（输入流结束）时才 `break`，而输入流结束意味着上游全没了——这在流式作业里只能是错误。

### 为什么 `join!` 不能换成 `select!`

一个自然的简化是：既然只关心 `.1`，为什么不写成 `self.run_consumer().await`？答案是子任务。如果 `subtasks` 非空而只 await 主链，那子任务的 future 从来没被 poll 过——它们不会跑，`SubtaskRxExecutor` 的通道永远是空的，主链第一个 `try_next()` 就永久挂起。所以 `join_all` 无论如何都得被驱动。

那为什么不用 `select!`？`select!` 会在 `.1` 先完成时立刻返回，把 `.0` 那个 `join_all` future drop 掉。drop 一个 `JoinAll` 会 drop 里面所有还没完成的子任务 future，也就 drop 掉它们持有的 executor 树——**就在当前 runtime worker 线程上就地 drop**，正是 `spawn_blocking_drop_stream` 想避免的那件事。用 `join!` 等它们自己走完 `wrap` 结尾那个 `spawn_blocking_drop_stream(input).await`，才把这笔 CPU 活挪对地方。

所以 `join!` 的选择和 `spawn_blocking_drop_stream` 是一套的：前者保证子任务有机会自己收尾，后者保证收尾不阻塞别人。单独看任何一个都觉得「多此一举」，合起来才成立。

## 关键取舍

### 取舍一：`join!` 而不是 `select!`——放弃「一支结束就立刻返回」

代价很具体：如果某个子任务因为 bug 卡在一个永不完成的 await 上，actor 就永远不退出，`run_consumer` 已经 `break` 也没用。meta 侧只能靠超时来兜底，超时之后是更重的恢复动作（重建整个 fragment），而不是「杀掉这个 actor 重来」。

换成 `select!` 呢？`select!` 会让 actor 在消费者返回的那一刻立刻结束，看起来更「及时」。但它同时会 drop 掉没跑完的子任务——在一棵还握着未提交写缓冲的 executor 树上做这件事，等于把「可能已经写进 memtable 但还没上传」的数据留在半路。`join!` 的语义是「等你自己走完 `spawn_blocking_drop_stream`」，这个等待是有价值的等待。**用「可能挂住」换「不会丢状态」**，在流处理里这笔交易通常划算；代价是 `join!` 的两支都必须自己保证会终止，而这正是 `wrap` 里那个 `to_stop` 判断存在的理由。

### 取舍二：子任务用容量 1 的通道，而不是直接放回主链

`mpsc::channel(1)` 这个 1 是写死的，没有配置项。为什么是 1 而不是 0（rendezvous）或 16：容量 1 意味着子任务可以**领先主链一条消息**——它算完一条就能立刻去算下一条的准备，但不至于攒出一堆消息把内存撑起来。容量 0 会让子任务每发一条都必须等主链接住，IO 与计算完全串行，等于没做子任务；容量 16 会让一个慢下游导致子任务侧积压 16 条 chunk。

代价是**主链和子任务之间没有「批次」概念**：一条消息一个来回，`tx.send().await` 的唤醒开销摊在每条 chunk 上。对于小 chunk（`stream_chunk_size` 默认 256 行）这个开销不可忽略。这是「有界内存」换「每条消息一次同步」的交易。

### 取舍三：成败只看 `.1`，子任务的错误下沉到日志

代价是**可观测性上的不对称**：actor 因为消费者出错而失败时，`notify_failure` 会把错误登记给 owner，触发恢复；actor 因为子任务出错而「少了一段算子」时，什么都没有发生——只有一条 `tracing::error!("actor downstream subtask failed")`。第二类问题的现象是「output 变少 / 某个算子不产出」，而不是「作业报错」。

这个取舍的合理性在于：子任务的错误几乎都来自「下游不接消息了」（`SendError`），而下游不接消息通常意味着下游自己已经出错了——那个错误会从主链上冒出来。所以子任务的错误是**衍生错误**，报出来只会掩盖根因。代价是万一有「子任务自己出错但下游还活着」的情况，就只剩一条 error 日志。

### 取舍四：drop 搬到 blocking 线程，而不是就地 drop

代价是**退出路径多一次跨线程往返**（`spawn_blocking` + `await`），以及一个 `JoinError` 被忽略的洞。就地 drop 会省掉这两样，但会把「释放一个大状态 actor」变成「整个 node 的一次停顿」——这个代价由**所有其他 actor** 承担，不只这一个。

值得算一笔（数量级示意，不是实测值）：一个 `HashAgg` executor 的 hash table 可能装着上百万个分组，drop 它要遍历所有桶并逐项释放。tokio worker 线程数默认等于 CPU 核数，而一个 node 上跑着几十上百个 actor，共享这几个 worker。**一个 actor 的退出**换来**全 node 的一次停顿**，这笔交易显然不划算。

### 取舍五：五层 task-local，而不是把参数传进每个算子

代价是隐式上下文：读 `vnode_count()` 时看不出这个值从哪来，得跳到 `Actor::run` 才知道有个 `VNODE_COUNT::scope`。而且 task-local 的作用域是「future 的 poll 期间」，如果哪天有人在 `scope` 外面 spawn 了一个 task（比如 `tokio::spawn` 一个后台任务），那个 task 里读不到这些值，`try_with` 会返回 `ContextUnavailable`。

换成显式传参会怎样：`vnode(...)` 是标量表达式，`compute_chunk(chunk, keys, vnode_count)` 这条链上的每一层——`DispatchExecutor`、`ChangelogExecutor`、`RowIdGenerator`、表达式工厂——签名都要多一个 `usize`。而绝大多数层根本不关心这个数，只是转发。**用一层隐式作用域换掉一条贯穿全栈的参数**，这是所有 task-local 设计的共同取舍。它的失败模式（忘了 scope）是显式的 `Err` 而不是静默算错，这一点让它比全局变量安全得多。

## 边界与常见误解

**误解一：以为 `run` 里 `tokio::spawn` 了子任务。** 实际一次 `spawn` 都没有。`run` 里只有 `tokio::join!` 和 `futures::join_all`，两者都是**在同一个 task 里并发 poll**，不产生新的 tokio task、不跨线程。全仓库唯一真正 `runtime.spawn` 这个 actor 的地方在 `spawn_actor` 里。所以「子任务并发」的准确含义是「交替推进」，不是「并行执行」。

**误解二：以为子任务的错误会传播成 actor 失败。** 实际不会。`SubtaskHandle` 的类型是 `impl Future<Output = ()>`，输出是 `()`；`join_all` 的结果 `Vec<()>` 被 `.1` 那一步直接丢掉；`wrap` 里的错误只打日志。actor 的成败完全由 `run_consumer` 的 `StreamResult<()>` 决定。想让子任务错误传播，得同时改类型别名、改 `wrap` 的错误处理、改 `run` 里取 `.0`——三处缺一不可。

**误解三：以为生产里 `subtasks` 真的有内容。** 实际恒为空。`wrap_executor` 里调用 `subtask::wrap` 的三行被注释掉了（注释理由是 subtask 与 tracing span 不兼容），只剩 `let _ = subtasks;`。所以 `join_all(vec![])` 立刻 ready，`is_stateful_executor` 那张九种 node body 的名单目前不产生任何行为后果。读这一页时把「设计意图」和「当前行为」分开看，否则会以为有并行子在跑。

**误解四：以为 `join!` 会在任一支完成时结束。** 实际是等两支都完成。`.1` 只是「取第二个结果」，不是「提前返回」。这就是为什么 `join!` 和 `select!` 不能互换：`select!` 会 drop 掉另一支，`join!` 不会。

**误解五：以为 `current_epoch.set` 发生在 `barrier_manager.collect` 之后。** 实际顺序相反：先 `set` 再 `collect`。所以任何在 `collect` 期间做观测的人，看到的 epoch 已经是本轮生效值。这个顺序让指标「单向领先」实际进度，不会出现「owner 已对齐但指标还停在上一轮」的窗口。

**误解六：以为 stop barrier 在循环里就 `collect` 了。** 实际没有。循环里那条 `collect` 处理的是普通 barrier；命中 `is_stop` 时是 `break Ok(barrier)`，把 stop barrier 留在返回值里，等到 `spawn_blocking_drop_stream` 完成之后才由 `result.map` 补交。理由写在注释里：要「ensure that all resources」先被释放。

**误解七：以为 `Actor::run` 里写了四层 `scope` 就是四个 task-local。** 实际是五个。`expr_context_scope` 内部是 `TIME_ZONE::scope(...)` 套 `STRICT_MODE::scope(...)`，两层都在。剩下三个是 `FRAGMENT_ID`、`VNODE_COUNT`、`CONFIG`。`CONFIG` 还不走 `define_context!` 宏，它是 `stream/src/lib.rs` 里手写的 `tokio::task_local!`，可见性 `pub(crate)`。

**误解八：以为流自然结束（`Ok(None)`）是正常退出。** 实际是一个错误：`anyhow!("actor exited unexpectedly")`。正常退出只有一条路——收到含自己的 stop barrier。流结束意味着上游全没了，在流式作业里只能是异常。

**误解九：以为 `Actor::new` 的第三个参数在统计指标。** 实际参数名是 `_metrics`，带下划线前缀，函数体里完全没用。指标全走 `actor_context.streaming_metrics`（`ActorContext::create` 时就注入了），以及 `spawn_actor` 里单独起的 `tokio_metrics::TaskMonitor` 监控任务。这个参数是历史遗留，保留是为了不动调用点。

**误解十：以为 `spawn_blocking_drop_stream` 会等 drop 成功。** 实际是 `let _ = ...await`，`JoinError`（blocking 任务 panic 或被取消）被显式忽略。此时 actor 已经在退出路径上，drop 里 panic 不值得让整个退出流程再失败一次。代价是「drop 里 panic」这件事在日志里可能只留一条 blocking 池的 panic 记录。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/stream/src/executor/actor.rs` | `Actor` | 五个字段：`consumer` / `subtasks` / `actor_context` / `expr_context` / `barrier_manager` |
| `src/stream/src/executor/actor.rs` | `run` | 全页主角：抠四个值、`join!` + `mem::take`、`.1`、`.boxed()`、五层 scope |
| `src/stream/src/executor/actor.rs` | `run_consumer` | 主循环：`try_next` 三分支、`is_stop`、`set` 后 `collect`、drop 后补 `collect` |
| `src/stream/src/executor/actor.rs` | `spawn_blocking_drop_stream` | 把流的 drop 搬到 blocking 线程池，`JoinError` 被忽略 |
| `src/stream/src/executor/subtask.rs` | `SubtaskHandle` | `impl Future<Output = ()> + Send + 'static`，无错误通道 |
| `src/stream/src/executor/subtask.rs` | `wrap` | 建容量 1 的 `mpsc`，子任务循环里的 `to_stop` 判断与 `SendError` 处理 |
| `src/stream/src/executor/subtask.rs` | `SubtaskRxExecutor` | 主链那侧的薄壳，`ReceiverStream` 的 `boxed()` |
| `src/stream/src/task/actor_manager.rs` | `spawn_actor` | 真正 `runtime.spawn` 的地方，`Err` 走 `notify_failure` |
| `src/stream/src/task/actor_manager.rs` | `create_actor` | 建 `ActorContext`、`create_nodes` 收 `subtasks`、`Actor::new` |
| `src/stream/src/task/actor_manager.rs` | `wrap_executor` | `subtask::wrap` 调用被注释的地方，`let _ = subtasks;` |
| `src/stream/src/task/actor_manager.rs` | `is_stateful_executor` | 九种「会大量读状态存储」的 node body 名单 |
| `src/stream/src/executor/mod.rs` | `StreamConsumer` | `execute(self: Box<Self>) -> Self::BarrierStream`，actor 驱动的多态点 |
| `src/stream/src/executor/mod.rs` | `is_stop` | `all_stop_actors().is_some_and(contains)`，`None` 一律为假 |
| `src/stream/src/executor/mod.rs` | `all_stop_actors` | 从 `Stop` / `Update` / `Add` 三种 mutation 里取 `dropped_actors` |
| `src/expr/core/src/expr_context.rs` | `expr_context_scope` | `TIME_ZONE` 套 `STRICT_MODE`，两层一次注入 |
| `src/expr/core/src/expr_context.rs` | `VNODE_COUNT` | `define_context!` 生成的小模块，`try_with` 失败映射成 `ContextUnavailable` |
| `src/expr/core/src/expr_context.rs` | `vnode_count` | 表达式层读 `VNODE_COUNT` 的唯一入口，batch 模式下返回 `Err` |
| `src/stream/src/lib.rs` | `CONFIG` | 手写的 `tokio::task_local!`，`Arc<StreamingConfig>`，`pub(crate)` |

## 参考

- [RisingWave 官方仓库](https://github.com/risingwavelabs/risingwave)：本文所有符号的出处。`src/stream/src/executor/actor.rs` 的 `Actor::run` 与 `run_consumer` 覆盖整条驱动链，`src/stream/src/executor/subtask.rs` 的 `wrap` 覆盖子任务那一侧。
- [RisingWave 架构总览](https://docs.risingwave.com/architecture)：actor 是执行层最小单位，barrier 是控制消息，`LocalBarrierManager` 负责本 node 上所有 actor 的应答收集。
- [tokio `join!` 宏文档](https://docs.rs/tokio/latest/tokio/macro.join.html)：明确写了「waits on multiple concurrent branches, returning when **all** branches complete」，以及它与 `select!` 在取消语义上的差别。
- [tokio `task_local!` 文档](https://docs.rs/tokio/latest/tokio/macro.task_local.html)：`scope` 的「值在 future 整个生命周期内可见」语义，以及 `try_with` 在作用域外返回 `AccessError` 的行为。
- [await-tree 文档](https://docs.rs/await-tree)：`InstrumentAwait` 与 `instrument_await("...")` 标注，解释了为什么「actor 停在哪个 await 上」可以被 dump 出来。

## 与主核 / AI 的关系

主核的查询执行也有「一条 future 里并发驱动多段子计划」的需求，但用的是线程池 + 任务队列，不是 task-local + `join!`。对照这一页，五条工程启示：

1. **「并发」和「并行」必须在命名上分开。** `join!` 常被读成「同时做」，实际是「交替做」。给 agent 描述这类结构时，说「同一 task 内的并发 poll」比说「并发执行」准确得多——后者会让人以为有独立线程，进而误判锁的必要性。
2. **类型即契约，`Output = ()` 是一个决定。** `SubtaskHandle` 返回 `()` 不是笔误，是「子任务错误不传播」这个决定的编码。想改行为就得改类型，编译器会拦住所有半途而废的修改。这种「把语义写进类型」的做法，比注释可靠一个量级。
3. **被注释掉的代码是最危险的文档。** `subtask::wrap` 的调用点注释掉了，但 `subtask.rs` 整个文件还在、还能编译、`is_stateful_executor` 还在算。任何人只读其中一个文件都会得出错误结论。给 agent 做代码理解时，要显式要求它「找到一个调用点再下结论」，而不是「看到一个定义就认为它在被用」。
4. **退出路径的顺序是有语义的，不是任意的。** 「先 drop 再 collect」这个顺序保护的是「owner 不会在资源还没释放时就调度下一步」。这类顺序在代码里通常只留一句注释，很容易在重构时被换掉。要求 agent 写这类代码时，必须写出「顺序换了会怎样」。
5. **把 CPU 活挪出调度线程，是一个跨模块的约定。** `spawn_blocking_drop_stream` 只在两处被调用（`run_consumer` 收尾、`wrap` 的子任务收尾），但它的存在约束了「谁可以在哪里做重活」。这种约定不会体现在任何接口签名里，只能靠读调用点发现。
