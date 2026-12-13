---
project: risingwave
feature: run-consumer-barrier
title: run_consumer 的 barrier 消费循环
page_type: feature
schema_version: 2
refs:
  - path: src/stream/src/executor/actor.rs
    symbols: [run_consumer, spawn_blocking_drop_stream]
  - path: src/stream/src/executor/mod.rs
    symbols: [StreamConsumer, BarrierInner, tracing_context]
  - path: src/stream/src/task/barrier_manager/mod.rs
    symbols: [LocalBarrierManager, collect, send_event]
  - path: src/common/src/util/epoch.rs
    symbols: [EpochPair]
  - path: src/common/src/util/tracing.rs
    symbols: [TracingContext, attach]
  - path: src/stream/src/executor/monitor/streaming_stats.rs
    symbols: [StreamingMetrics, actor_current_epoch, actor_count]
---

# run_consumer 的 barrier 消费循环

## 先讲个场景

一个 actor 正在稳定运行，checkpoint 一轮接一轮地过。你在监控里看到两件怪事。第一，`stream_actor_current_epoch` 这条指标对某个 actor 的数值跳了一下：epoch 明明还没等齐，它先涨上去了。第二，await-tree 里它停在一条叫 `Epoch 138` 的等待上，可你刚在日志里看到它处理完的明明也是 138——好像它在等一条永远不会来的下一条。过了一会儿它又自己动了，或者在另一次调度里它干脆退出了，日志里只剩一句 `actor exit`，`ok` 是真是假你得去翻。

这三件事——指标先行、等待标签落后一轮、退出只有一行日志——全都由 `run_consumer` 这一个函数决定。它是 actor 的主循环：签名就一句 `async fn run_consumer(self) -> StreamResult<()>`，按值吃掉整个 `Actor`，然后循环地从消费者流里取消息，直到要停、流断或出错为止。上一页讲的是 `Actor::run` 怎么把这个循环和子任务绑在一起，本页只往里钻一层，把循环体内部逐行拆开：它取消息的三种结果分别怎么处理、命中停止条件时为什么先跳出循环、`current_epoch.set` 与 `collect` 谁先谁后、`last_epoch` 与 `span` 为什么总是慢一轮、以及两个指标守卫一个管计数一个管 epoch 各自活到什么时候。

先把结论摆在前面，后文逐条回源码核：**指标是在 `collect` 之前设置的，不是之后。** 图规划里那句话写反了，本页按源码写，并专门说明这个顺序能观察到、不能观察到什么。还有：**流自己结束（`Ok(None)`）在这条循环里是错误，不是正常收尾。** 正常退出只有一条路——收到一条把自己列进 `dropped_actors` 的 barrier，然后带着它跳出循环。

## 一句话职责

`run_consumer` 从消费者的 barrier 流里逐条取消息，每取到一条先判断要不要停自己：不要停就更新当前 epoch 指标、向本节点的 barrier 收集器报一次到、并为下一轮重建追踪上下文；要停就跳出循环等资源释放完再补报一次；流结束或流出错则带着错误跳出，最终把成败作为 `StreamResult<()>` 交回 `Actor::run` 的那条 `.1`。

## 机制是什么

### 它解决什么

**第一，把「actor 活着」的定义变成「还在等下一条 barrier」。** actor 的消费者流（`StreamConsumer::execute` 的产物）只会吐 barrier，chunk 与 watermark 已在分发器内部消化。所以主循环什么都不用分发，它只需要等、判断、登记、再等。等的方式是 `stream.try_next().await`，等待期间这个 actor 什么都不做——这正是分布式流处理要的：一个 actor 的产出节奏完全由上游 barrier 驱动，不自己发心跳。

**第二，把「这个 actor 推进到哪了」变成两个可观测的量。** 一个是给人看的：`current_epoch` 指标，每收到一条普通 barrier 就把值刷成该 barrier 的 `epoch.curr`。一个是给追踪系统看的：`last_epoch` 与 `span`，每轮结束时用本轮 barrier 的上下文重建下一轮的 span。两者更新时刻不同：指标在本轮内、登记之前更新；span 在本轮末尾更新，所以它描述的永远是「刚处理完的那一轮」。观测时把这两个量的语义分开，就不会被「指标和日志差一轮」误导。

**第三，把退出做成一个确定的三段收尾。** 跳出循环（无论因为停、因为流结束、还是因为错）之后，统一先把流丢给阻塞线程去释放，再对正常停止的那条路补交一次登记，最后打一行 `actor exit` 日志并返回结果。顺序写死在函数尾部，不依赖谁先命中哪条分支。

### 它不解决什么

**不做消息分发。** 流里只有 barrier 这件事是类型保证的：`StreamConsumer` 的关联类型要求流元素是 `StreamResult<Barrier>`。本函数收到的是已经分发完的残余——每条的 `mutation`、`epoch`、`kind`、`tracing_context` 四个字段原样带着，至于数据走没走、分发给了谁，它一概不管。

**不保存任何跨轮的业务状态。** 函数里只有两个跨轮变量：`last_epoch`（上一条普通 barrier 的 `EpochPair`）与 `span`（下一轮等待用的追踪 span）。它们都不参与正确性判断——判断停不停只看当前这条 barrier 的 `is_stop(id)`，登记只看当前这条的 `epoch.curr`。把这两个变量清零，功能不受影响，只剩可观测性变差。

**不等任何回复。** 登记走的是 `LocalBarrierManager::collect`，它内部只往一个无界通道里塞事件就返回，发送失败还被显式忽略。本函数从头到尾没有一句「等 owner 确认我已对齐」。对齐的判定在另一边（barrier worker 那侧的收集逻辑），本函数只负责报到。

**不处理取消。** 没有 `select!`、没有超时、没有停机信号等待。它唯一的退出触发是流给出结果：要么一条命中停止的 barrier，要么流结束，要么流出错。除此之外它就一直等在 `try_next` 上——未来若要加「强制停机"，加的位置只会是这个 await 点，源码里现在确实没有。

### 上下游是谁

- **上游是消费者流。** 入口先取 `id = self.actor_context.id`，再把 `Box::new(self.consumer).execute()` 装箱钉住。生产里消费者是 `DispatchExecutor`，它把数据分发下游、把 watermark 透传、把 barrier `yield` 出来；测试里可以换成各种替身。换消费者就换了「谁在给循环供 barrier」，循环体本身一行不变。
- **下游是 `LocalBarrierManager`。** 每条普通 barrier 在循环里 `collect` 一次，停机 barrier 在退出后 `collect` 一次，错误不 `collect` 而是穿过返回值让上层 `notify_failure`。两次 `collect` 都是同步调用、立即返回，事件经无界通道送到 barrier worker。
- **旁路是两份指标。** `actor_count` 的守卫在函数入口就位、随函数返回而消解，统计的是「此刻活着的 actor 有多少」；`current_epoch` 是每轮刷新的 gauge，统计的是「这个 actor 推到哪个 epoch 了」。前者按 fragment 聚合，后者按 actor 与 fragment 双标签。

<figure class="wiki-viz" data-viz="rw-run-consumer-steps" data-kind="step-machine" data-title="一轮循环的五站：等 barrier、判停、先刷指标、再登记、末尾换 span"></figure>

## 数据结构长什么样

### 循环持有的六样东西

函数开头连着准备了六样东西，之后整场循环只用它们：

| 名字 | 类型 | 准备方式 | 活到 |
|---|---|---|---|
| `id` | `ActorId` | 开头从 `actor_context` 里取出的拷贝 | 整函数 |
| `span_name` | `String` | `format!("Actor {id}")` 拼好 | 被闭包捕获，整函数 |
| `span` | `tracing::Span` | 先 `new_span(None)`，每轮普通 barrier 后重建赋值 | 每轮替换，值随轮走 |
| `_actor_count_guard` | 指标守卫 | `actor_count.inc_guard()` 的返回值绑在下划线变量上 | 函数返回时消解 |
| `current_epoch` | 标签绑定后的 gauge 句柄 | 按 `actor_id`、`fragment_id` 两个标签取出一份 | 整函数，每轮 `.set` |
| `last_epoch` | `Option<EpochPair>` | 初值 `None`，每轮普通 barrier 后写 `Some(barrier.epoch)` | 两轮交替，滞后一轮 |

还有第七样不在开头：`stream`。它在准备完指标后才建：`Box::pin(Box::new(self.consumer).execute())`。双层装箱，一层是消费者多态需要的堆盒子，一层是钉住（`Pin`）好让 `try_next` 能拿到可变引用。`stream` 是唯一在退出时被跨线程搬走的东西。

### `EpochPair`：curr 与 prev 的一对数

barrier 携带的 epoch 不是单个数字，是 `EpochPair { curr: u64, prev: u64 }`。构造时断言 `curr > prev`，所以上一轮与这一轮永远能在同一条 barrier 里同时看到。本函数用它的地方有三处，取值各不同：刷指标用 `curr` 转成 `i64`；登记事件只带整个 pair 到对端，提取 `curr` 是对端的事；重建 span 用的是整个 pair（拆成 `prev_epoch` 与 `curr_epoch` 两个字段挂在 span 上）。`last_epoch` 存的也是整个 pair，下一次等消息时，await-tree 标签取的正是它的 `curr`。

### `span` 的字段与重建

`new_span` 是一个闭包，接一个 `Option<EpochPair>`，产出一个 `info_span!`：名字固定叫 `actor`，`parent: None`（没有 tracing 父 span），字段有 `otel.name`（即上面拼好的 `Actor {id}`）、`actor_id`、以及从参数拆出的 `prev_epoch`、`curr_epoch`。参数为 `None` 时后两个字段是空的——这是函数刚起步、`span` 用 `new_span(None)` 初版时的样子。之后每轮普通 barrier 处理完，`span` 被整体替换为 `barrier.tracing_context().attach(new_span(last_epoch))`：先用本轮 barrier 带着的上下文把新 span 挂为子节点，再赋值给 `span`。

`attach` 的实现（在 `TracingContext` 上）只做一件事：把上下文里的 OpenTelemetry 父节点设到这个 span 上，失败就忽略。所以跨进程的关联不是靠父子 span 对象传递，而是靠 barrier 把 W3C 追踪上下文随消息带过来、本节点再把它「认领」为新 span 的父。两个节点的同名 span 属于同一条 trace，靠的是这一手，不是靠什么全局注册表。

### 两个标签守卫的差别

`actor_count` 指标的标签只有一个：`fragment_id`，注册名 `stream_actor_count`，说明串是「Total number of actors (parallelism)」。它的语义是这个 fragment 下有几个活着的 actor——所以按 fragment 聚合才有意义，单看某个 actor 没有信息量。取法是 `.with_guarded_label_values(&[&fragment_id.to_string()])`，再 `.inc_guard()` 拿守卫：守卫活着计数就加一，守卫被 drop 时计数减一。

`current_epoch` 指标的标签有两个：注册名 `stream_actor_current_epoch`，字段名 `actor_current_epoch`，说明串「Current epoch of actor」，聚合方式是取最小值（`GaugeAggregation::Min`）。它按 actor 打点、按 fragment 聚合时取组内最小——也就是这个 fragment 推得最慢的那个 actor 的 epoch。取法同样是 `with_guarded_label_values`，只是这次取的是标签绑定后的句柄而非守卫，后面每轮 `.set` 刷它。

两个量一个靠「守卫活着」表达存活，一个靠「持续 set」表达进度。混淆时最常见的误读是以为 `actor_current_epoch` 只在 collect 之后才变——实际它在登记之前就已刷新（见下节顺序问题）。

<figure class="wiki-viz" data-viz="rw-run-consumer-state" data-kind="collection-state" data-title="跨轮状态：last_epoch 与 span 滞后一轮、current_epoch 本轮内生效的对照"></figure>

## 怎么实现的

### 第一步：三个故障注入口先占位

函数体第一行不是取消息，是故障注入：`fail_point!("start_actors_err", ...)`，触发时闭包产出 Err 让函数直接以失败返回。这一行与循环无关，位置在所有准备工作之前。它的存在说明这个函数的开头就是为「起不来」留的后门，连 span 都还没建。读代码时先把它跳过——生产里没有打开这个开关，函数顺序从取 `id` 起算。

### 第二步：建 span 闭包与初版 span

接着取 `id`、拼 `span_name`、定义闭包 `new_span`。闭包捕获 `span_name` 与 `id` 两个值，参数是一个可选的 epoch 对，产出的 span 字段如上节所述。`let mut span = new_span(None)` 先建出一个没有 epoch 字段的初版——这是给第一轮 `try_next` 用的：第一轮等待时，await-tree 标签另走一支（见第四步，名字叫 `Epoch <initial>`），span 的 epoch 字段也确实没有值，两个「空」对得上。

### 第三步：两个指标句柄与守卫

先取 `actor_count` 句柄并立刻 `.inc_guard()`，把守卫绑在 `_actor_count_guard` 上。这个变量名带下划线前缀，但它不是 `_`——下划线开头的有名变量在 Rust 里依然持有到作用域结束，drop 时机和普通变量一样，在函数返回时。所以 actor 活着期间，这个 fragment 的计数 +1，退出时自动 -1，无需任何地方手动减。再取 `current_epoch` 句柄，标签是 `[actor_id, fragment_id]`。注意这一步只取句柄不刷值，值要等第一条普通 barrier 来了才 `.set`。

### 第四步：装箱钉住消费者流

`let mut stream = Box::pin(Box::new(self.consumer).execute())`。`self` 在这一步第一次被部分消耗（`consumer` 字段 move 出去）。`execute` 按 `Box<Self>` 接收，返回的流元素类型是 `StreamResult<Barrier>`——这一条类型约束决定了后面三个 match 分支长什么样：`Some(Barrier)`、`None`、`Err`。没有任何一条分支会拿到 chunk 或 watermark，因为类型上就到不了这里。

### 第五步：循环体——等消息（双层标注）

循环的每一轮从取消息开始，取法值得拆开看：

```rust
let barrier = match stream
    .try_next()
    .instrument(span.clone())
    .instrument_await(
        last_epoch.map_or(await_tree::span!("Epoch <initial>"), |e| {
            await_tree::span!("Epoch {}", e.curr)
        }),
    )
    .await
{
    Ok(Some(barrier)) => barrier,
    Ok(None) => break Err(anyhow!("actor exited unexpectedly").into()),
    Err(err) => break Err(err),
};
```

两层标注对应两套观测体系。`.instrument(span.clone())` 是 `tracing` 的：本轮等待期间产生的一切日志、span 都记在 `span` 名下，`span` 是之前那轮末尾重建的最新版。`.instrument_await(...)` 是 await-tree 的：给这次等待挂一个名字，`last_epoch` 有值时名字是 `Epoch {上轮的 curr}`，没值时是字面量 `Epoch <initial>`。**注意标签取的是 `last_epoch` 里存的旧值**——也就是上一轮处理完的那条的 `curr`，不是正在等的这条。这就是开头场景里「await-tree 停在 Epoch 138、可它等的其实是 139」的来源：标签落后一轮，是这段代码有意为之的（它报告的是「已完成」而非「正在等」）。

三个分支：`Ok(Some(barrier))` 是唯一往下走的；`Ok(None)` 直接 `break Err(...)`，错误信息写死是「actor exited unexpectedly」——流无声无息地结束被定性为异常退出；`Err(err)` 原样 `break Err(err)`，不包装、不改写。这两条错误分支共同点是跳出后不会碰 `is_stop`、不会刷指标、不会登记普通 barrier。

### 第六步：循环中段的第二个故障注入

取到 barrier 之后、判停之前，还夹着一行 `fail_point!("collect_actors_err", id == 10, ...)`：条件是 actor 号等于 10，触发时闭包产出 Err。它位置敏感——在 `is_stop` 判断之前，所以命中时连停不停都不会判，直接以错误短路。这行与上面 `start_actors_err` 一样是注入点，常态下不触发，读循环逻辑时可整行略过，但知道它存在有助于解释「为什么测试里 actor 10 会莫名失败」。

### 第七步：判停——命中就带着 barrier 跳出

```rust
if barrier.is_stop(id) {
    debug!(actor_id = %id, epoch = ?barrier.epoch, "stop at barrier");
    break Ok(barrier);
}
```

`is_stop` 的判定在 barrier 自己身上：它查本条 mutation 里 `dropped_actors` 是否包含自己的 id（三种携带删除集合的 mutation 变体都算，包括 `Stop`、`Update`、`Add`）。命中时先打一条 `debug!`（带 actor 号与 epoch 对），然后 `break Ok(barrier)`——注意不是先登记再跳出，而是把 barrier 本身塞进返回值跳出。这一行决定了退出收尾的形状：循环的返回值类型是 `StreamResult<Barrier>`，正常退出时里面装的正是这条停机 barrier，收尾段靠它补登一次。没命中则顺着往下走，下一节两种操作都不带条件。

### 第八步：普通 barrier——先刷指标，再登记

```rust
current_epoch.set(barrier.epoch.curr as i64);
self.barrier_manager.collect(id, &barrier);
```

顺序是先 `set` 后 `collect`，与图规划里写的相反，以源码为准。`set` 把 gauge 刷成本轮 `curr`；`collect` 内部只往无界通道塞一个 `ReportActorCollected { actor_id, epoch }` 事件就返回。两个动作都是同步的，中间没有 await 点，所以「先刷后登」在同一任务内是原子的、没有中间态可被同一任务观察到；跨任务观察者（监控抓取、barrier worker）看到的先后取决于各自何时被调度——监控可能先看到新 epoch、worker 还没处理旧事件，也可能反过来。这个窗口是通道异步带来的，不是代码顺序保证的，也不是代码顺序能消除的。代码顺序唯一确定的只是「本任务在刷完指标之前绝不会发出本轮的登记事件」。

还有一个细节：`collect` 收的是 `&BarrierInner<M>`，泛型 mutation 类型被擦掉，事件里只留 `actor_id` 与整个 `EpochPair`。mutation、`kind`、`tracing_context` 在登记这一步全部丢弃——对端只关心「谁、对哪个 epoch 报了到」。所以本轮 barrier 是不是 checkpoint、带不带 mutation，对收集逻辑毫无影响，停与不停的判断完全在本函数内做完。

### 第九步：轮末更新——`last_epoch` 与 `span` 慢一轮

```rust
last_epoch = Some(barrier.epoch);
span = barrier.tracing_context().attach(new_span(last_epoch));
```

先存 pair、再用它建新 span、再挂上本条 barrier 的追踪上下文。于是下一轮等消息时：await-tree 标签是本轮的 `curr`（如上第五步），tracing span 的字段是本轮的 prev/curr，父上下文来自本轮 barrier。三个量全部指向「刚处理完的这一轮」。下一次取到新 barrier 前它们不会再动，所以等待期间的全部日志归属都停在上一轮——排查跨轮问题时，日志的 epoch 字段要往前错一位来读。

### 第十步：汇合收尾——drop、补登、日志、返回

跳出循环后三条路汇合到同几行，差别只有返回值：

```rust
spawn_blocking_drop_stream(stream).await;
let result = result.map(|stop_barrier| {
    self.barrier_manager.collect(id, &stop_barrier);
});
tracing::debug!(actor_id = %id, ok = result.is_ok(), "actor exit");
result
```

先把流（连同整棵 executor 树）丢给阻塞线程释放并等它回来；再对正常停止的返回值补登一次（`map` 只对 `Ok` 生效，错误穿过不动）；最后打 `actor exit` 日志，`ok` 字段就是返回值是否成功。守卫 `_actor_count_guard` 在此返回时消解计数减一，`current_epoch` 句柄随函数栈一起消失（gauge 本身留在注册表里，最后一次 set 的值留作残影，直到被覆盖或清理）。错误情形下返回值原样交回上层，由 `Actor::run` 的 `.1` 与 `spawn_actor` 的失败登记接手——本函数不做失败登记，那一格在本函数之外。

<figure class="wiki-viz" data-viz="rw-run-consumer-sequence" data-kind="sequence-diagram" data-title="一轮的时序：消费者 yield、刷指标、通道登记、worker 消费的四方顺序"></figure>

## 一次操作里数据怎么变

跟一轮完整的普通推进走：actor 1001（fragment 7）刚处理完 epoch 138，正在等 139。

| 步 | 动作 | `last_epoch` | `span` 的 epoch 字段 | `current_epoch` 指标 | 通道里的事件 |
|---|---|---|---|---|---|
| 0 | 函数入口：建闭包、初版 span、取两个指标、计数守卫 +1 | `None` | 空（初版） | 尚未 set | 无 |
| 1 | 第一次 `try_next().await`，标注是 `Epoch <initial>` | `None` | 空 | — | 无 |
| 2 | 收到 epoch 137 的 barrier（首轮示意），判停为假 | `None` | 空 | — | 无 |
| 3 | `set(137)`，再 `collect` | `None` | 空 | 137 | 入队 `{1001, (137, prev)}` |
| 4 | 轮末：存 pair、重建 span 并挂上下文 | `Some(137)` | prev/curr = 137 那对 | 137 | — |
| 5 | 第二次等待，await-tree 标签 `Epoch 137`（等的是 138） | `Some(137)` | 同上 | 137 | — |
| 6 | 收到 138，判停为假；`set(138)` → `collect` | `Some(137)` | 同上 | 138 | 入队 `{1001, (138, prev)}` |
| 7 | 轮末更新 | `Some(138)` | 138 那对 | 138 | — |
| 8 | 第三次等待，标签 `Epoch 138`；同时 worker 可能还没消费 138 的事件 | `Some(138)` | 同上 | 138 | 138 的事件可能未消费 |

停机轮把最后几步换一下：138 的下一条若带停机 mutation 且 `dropped_actors` 含 1001，则第 6 步的分支完全不同——不 `set`、不在循环内 `collect`、不更新 `last_epoch` 与 `span`，直接 `break Ok(barrier)`；退出段先等 `spawn_blocking_drop_stream` 回来，再在 `result.map` 里对这条停机 barrier 补 `collect` 一次。也就是说：**停机轮的指标不会刷到停机轮的 epoch，登记却照样发生（只是晚一步、且在资源释放之后）**。在监控上这表现为：这个 actor 最后一条 `stream_actor_current_epoch` 停在停机前那一轮，而收集侧收到的最后一次报到是停机轮的 epoch。两个量差一轮，不是 bug，是这段代码的必然结果。

错误轮同样：流返回 `Err(e)` 或 `Ok(None)` 时，不刷指标、不登记、`last_epoch` 与 `span` 停在上轮，错误经返回值交上层处理。注意 `Ok(None)` 的错误信息与 `Err` 不同（前者是写死的「actor exited unexpectedly」），排障时两个字串可区分是「流正常结束」还是「流报错」。

### 三种轮次的状态快照对照

把普通轮、停机轮、错误轮并排放在同一张表里，一眼能看出哪几个量在每轮被动过、哪几个被冻住。表中「冻结」指保持上轮的值直到函数返回，`current_epoch` 的残值留作最后一轮普通推进的 curr（gauge 本身不会被删除，只是这个 actor 不再 `set` 它了，抓取端会看到它停在那个数值上，直到更高层的清理把它移除）。

| 状态量 | 普通轮（走满五站） | 停机轮（第二站跳出） | 错误轮（第一站跳出） |
|---|---|---|---|
| `last_epoch` | 更新为本轮 pair | 冻结在上一轮 | 冻结在上一轮 |
| `span` | 轮末整体替换 | 冻结在上一轮 | 冻结在上一轮 |
| `current_epoch` 指标 | 本轮内刷为本轮 curr | 不刷，停在上一轮 curr | 不刷，停在上一轮 curr |
| 通道事件 | 轮内入队 `{id, 本轮 pair}` | 循环内不入队；drop 后在 `map` 里补入队一条停机轮的 | 不入队（任何一条都不发） |
| `_actor_count_guard` | 活着，计数维持 | 函数返回时消解，计数 -1 | 同停机轮 |
| 循环返回值 | 继续下一轮，不返回值 | `Ok(停机 barrier)` | `Err(anyhow!(...) 或原始 err)` |

再换一个角度看同一张表：**普通轮是唯一会改动跨轮状态的轮次**，停机轮与错误轮都不改 `last_epoch`、`span`、指标三者。这一性质让排查变得机械：只要在日志或 await-tree 里看到 `last_epoch` 对应的 epoch 标签停滞，就能判定「之后没有普通轮了」，再结合返回值是停机还是错误，就能定位跳出发生在哪一站。反过来，若 await-tree 标签在推进而业务侧 checkpoint 迟迟不对齐，问题多半不在本轮循环，而在通道对端（worker 没消费、或某个同伴 actor 没报到）——本任务的报到已在轮内同步发出，剩下的全是别人的事。

## 关键取舍

### 取舍一：先刷指标后登记——放弃「指标与收集严格同步」

代价很具体：同一时刻在监控上看到的 epoch 可能已是本轮值，而收集侧还没处理本轮事件，这个窗口的长度取决于通道消费速度与抓取时机，不可控。若把顺序反过来（先登记后刷），窗口恰好反向：收集侧先认为已对齐，监控还停在上一轮。源码选择的是前者，理由只能从语义上读：指标表达「我收到了」，登记表达「我报到了」，先收到后报到是自然次序。**用「两种观测之间没有严格同步点」换「单步语义干净」**——在这个函数里两个动作之间没有 await，窗口实际只存在于跨任务调度层面，远程观察者本就不该把它当同步屏障用。

### 取舍二：`last_epoch`/`span` 滞后一轮——放弃「span 描述正在等的那一轮」

若在取消息前就用「正在等的 epoch」建 span，需要先知道下一条 barrier 的 epoch——而它还没来，信息上不可能。所以用上一轮的 pair 建标签和 span 是唯一可行写法（除非给标签填占位符，正像 `Epoch <initial>` 那样，那只解决首轮）。代价是所有等待期间的日志归属都慢一轮，读 await-tree 时要自己在心里 +1。换一种写法（等到了再补建 span）则等待期间完全没有标签，前置可观测性更差。**用「标签慢一轮」换「等待期间始终有标签」**，在海量 actor 的 node 上后者价值更高。

### 取舍三：`collect` 只带 epoch、丢弃其余字段——放弃「对端顺手拿到 mutation」

事件结构体只有 `actor_id` 与 `EpochPair` 两个字段。若把 mutation、`kind`、`tracing_context` 一并带过去，对端在对齐判定时确实不需要它们——本函数的就地判断已做完。带上它们只会让通道事件变大、让对端多一处可能误读的入口。代价是事后追溯收集侧的决策依据时，事件本身不自带上下文，要回日志里找本函数的 `stop at barrier` 那行。**用「事件最小化」换「通道轻、接口窄」**，在每轮一次、量级几十万次每秒的热路径上，这个取舍是值的。

### 取舍四：无界通道 + 忽略发送错误——放弃「报到失败必须回滚本轮」

`send_event` 用 `let _ = sender.send(event)` 显式吞掉错误，注释理由是管理器可能已是旧代际的僵尸对象。若改成有界通道加重试，本轮登记失败就会卡住主循环——一个已失效的管理器能拖住整个 actor。代价是极端情况下登记可能静默丢失，对端只能靠别的机制（失败登记、reset）兜底，而不是本轮重试。**用「可能丢一次报到」换「主循环永不被下游卡住」**，对一个只负责等的循环，这是正确的偏向：等的人不该被报告通道绑架。

## 边界与常见误解

**误解一：以为 `collect` 在 `current_epoch.set` 之后。** 实际相反：源码先 `set` 再 `collect`。图规划里的描述与此不符，本页以源码为准。由此推出：停机轮不会刷指标到停机 epoch（它在判停分支直接跳出），而普通轮的指标先于事件入队就已更新。

**误解二：以为 await-tree 上的 `Epoch 138` 表示「正在等 138」。** 实际表示「刚处理完 138、正在等下一条」。标签取自 `last_epoch` 的旧值，在新 barrier 到达前不会更新。首轮时它叫 `Epoch <initial>`，同理表示「还没有任何已完成的轮次」。

**误解三：以为流结束（`Ok(None)`）是正常退出。** 实际被写死为错误「actor exited unexpectedly」。正常退出只有「收到含自己的停机 barrier」一条路；流无声结束意味着上游全失联，只能按异常处理。

**误解四：以为 `_actor_count_guard` 是被丢弃的临时量。** 实际变量名以下划线起头，但只要有名就活到函数返回，drop 时计数才减一。它与名为 `_` 的匿名绑定完全不同：后者才会立即丢弃。把这个名字改成 `_` 会在函数入口就把计数减回去，指标立刻失真。

**误解五：以为每轮都会新建消费者流。** 实际流在循环外只建一次 `stream`，每轮只是在同一条流上 `try_next`。流的生命周期覆盖整个循环，退出时整体交给阻塞线程 drop。循环内重建流会丢失分发器内部的对齐状态（哪侧的水位缓冲、哪个 epoch 已阻塞），语义上完全错误。

**误解六：以为 `span` 每轮都换父上下文，所以日志能按父子链串起来。** 实际 `new_span` 的 `parent: None` 始终不变，跨节点关联靠的是 `tracing_context().attach(...)` 把本条 barrier 携带的上下文设为父节点，一步完成、不成链。本节点的 span 之间彼此没有父子关系，串联发生在「同一条 trace 的不同节点」之间，不在本节点的轮次之间。

**误解七：以为 `collect` 的泛型参数影响行为。** 实际 `collect<M>` 对任意 mutation 类型的 barrier 只做同一件事：发 `{actor_id, epoch}` 事件。函数内的停机判断已在调用前完成，对端不关心本条是普通还是停机——停机 barrier 的补登与普通登记在通道里长得一模一样，区别只在时机（释放之后）。

## 源码落点

| 路径 | 符号 | 本页对应作用 |
|---|---|---|
| `src/stream/src/executor/actor.rs` | `run_consumer` | 全页主角：准备、等待、判停、刷指标、登记、轮末更新、汇合收尾 |
| `src/stream/src/executor/actor.rs` | `spawn_blocking_drop_stream` | 退出段的跨线程释放，`JoinError` 被忽略，上一页已专讲其来由 |
| `src/stream/src/executor/mod.rs` | `StreamConsumer` | `BarrierStream` 元素类型为 `StreamResult<Barrier>`，决定三分支形状 |
| `src/stream/src/executor/mod.rs` | `BarrierInner` | barrier 的四字段：`epoch`、`mutation`、`kind`、`tracing_context` |
| `src/stream/src/executor/mod.rs` | `tracing_context` | 取本条携带的追踪上下文，轮末 `attach` 用 |
| `src/stream/src/task/barrier_manager/mod.rs` | `LocalBarrierManager` | 登记出口，持有事件通道与失败通道 |
| `src/stream/src/task/barrier_manager/mod.rs` | `collect` | 发 `ReportActorCollected` 事件，只带 actor 与 epoch |
| `src/stream/src/task/barrier_manager/mod.rs` | `send_event` | 无界通道发送，错误被忽略的唯一出口 |
| `src/common/src/util/epoch.rs` | `EpochPair` | `curr`/`prev` 一对，构造断言 `curr > prev` |
| `src/common/src/util/tracing.rs` | `TracingContext` | `attach` 把上下文挂为新 span 的父节点 |
| `src/common/src/util/tracing.rs` | `attach` | `set_parent` 一步认领跨进程上下文 |
| `src/stream/src/executor/monitor/streaming_stats.rs` | `StreamingMetrics` | 两份指标的持有者，字段 `actor_count` 与 `actor_current_epoch` |
| `src/stream/src/executor/monitor/streaming_stats.rs` | `actor_current_epoch` | 注册名 `stream_actor_current_epoch`，双标签，聚合取最小 |
| `src/stream/src/executor/monitor/streaming_stats.rs` | `actor_count` | 注册名 `stream_actor_count`，单标签 `fragment_id` |

## 参考

- [RisingWave 官方仓库](https://github.com/risingwavelabs/risingwave)：本页所有符号的出处，循环本体在 `src/stream/src/executor/actor.rs` 的 `run_consumer`。
- [RisingWave 架构总览](https://docs.risingwave.com/architecture)：barrier 作为控制消息贯穿 actor 生命周期，收集与完成在另一侧的 barrier worker 完成。
- [tokio `task_local!` 与作用域文档](https://docs.rs/tokio/latest/tokio/macro.task_local.html)：本页涉及的上下文注入背景，本函数本身不直接使用 task-local，但读者需知它在外层 `run` 中就位。
- [await-tree 文档](https://docs.rs/await-tree)：`instrument_await` 的标签语义，解释等待期间为何能看到 `Epoch` 字样。

## 与主核 / AI 的关系

1. **「先观测后提交」的顺序要写进不变量。** 本函数先刷指标后登记，看似无所谓，直到有人在监控上读到新值却等不到对齐完成才发现两边是异步的。给 agent 写这类循环时，要求它同时写出「远程观察者何时能看见哪个量」，比单写「先 A 后 B」更能防误读。
2. **滞后一轮的标签是信息约束的必然，不是疏忽。** 在等到下一条消息之前，任何「当前轮次」标签都只能填上一轮的值。遇到这类结构不要急着「修」成当前值——当前值此刻还不存在。正确做法是像原文那样明确注释「标签是上轮的」。
3. **下划线变量名是最易被读错的 Rust 细节。** `_x` 活到作用域结束、`_` 立即丢弃，差一个字符、语义天壤之别。自动评审时应把「守卫类变量是否被无意写成 `_`」列为必查项。
4. **最小化事件字段是对热路径的尊重。** `collect` 只发两个字段，代价是事后追溯要回日志找。给 agent 定接口时先问「消费者真正需要几个字段」，多带的每一个都会在每轮调用里付费。
5. **无界通道加吞错是「报到不阻塞等待」的具体实现。** 等待循环的每一行都应能回答「这步卡住会不会拖住整场等待」。给 agent 的约束可以写成一句：任何不改变控制流的代码不得引入可能阻塞的等待点。
