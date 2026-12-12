---
project: rabbitmq_server
feature: a-m-q-p
title: AMQP 0-9-1 帧到信道的分派与状态机
page_type: feature
schema_version: 2
refs:
  - path: deps/rabbit/src/rabbit_channel.erl
    symbols: [init, handle_cast, handle_method, next_state, handle_exception, handle_queue_actions, record_sent, collect_acks]
  - path: deps/rabbit/src/rabbit_confirms.erl
    symbols: [init, insert, confirm, reject, smallest, next_smallest]
  - path: deps/rabbit/src/rabbit_queue_type.erl
    symbols: [init, deliver, settle, handle_event, handle_down]
  - path: deps/rabbit/src/rabbit_limiter.erl
    symbols: [new, limit_prefetch, unlimit_prefetch, ack, can_send, resume]
  - path: deps/rabbit_common/src/rabbit_channel_common.erl
    symbols: [do, do_flow, ready_for_close]
  - path: deps/rabbit/src/rabbit_reader.erl
    symbols: [handle_other, channel_cleanup]
---

# AMQP 0-9-1 帧到信道的分派与状态机

## 先讲个场景

一个 Python 应用连上 5672，在**一条 TCP 连接**上开了 4 个信道：信道 1 跑普通工作队列，信道 2 开了 publisher confirm，信道 3 开了事务（`tx.select`），信道 4 只在启动时声明了一下队列就闲置。四个信道共享一个 socket 和一个读者进程，但**各自**有一个 limiter、一个 writer、以及一份完整的 `#ch{}` 状态。这个「共享什么、不共享什么」的分界，就是本页大部分反直觉结论的来源。

现在发生三件事，每一件都会让「信道」这个词的含义露出不同侧面。

第一件：客户端在信道 2 上连续发了 100 条 `basic.publish`，然后开始收 `basic.ack`。收到的 ack 不是 100 条，而是 3 条——一条 `delivery_tag = 37, multiple = true`，一条 `delivery_tag = 88, multiple = true`，一条 `delivery_tag = 100, multiple = false`。客户端凭这三条就认定 100 条全部确认。为什么可以合并？合并的边界凭什么正好切在 37 和 88？

第二件：客户端在信道 3 上 `tx.commit` 的同时，在同一信道上又发了一条 `queue.declare`。服务端没有执行它，而是回了一个 `channel.close`，错误名是 `channel_error`，说明文字是「unexpected command while processing 'tx.commit'」。同一时刻，信道 1 上同样的 `queue.declare` 正常返回。**同一个连接、同一个读进程，一个信道拒了、一个信道照做**——这说明状态检查的粒度在信道，不在连接。

第三件：客户端对信道 4 发 `channel.close`。服务端回了 `channel.close_ok`，然后这个信道号立刻可以被重新 `channel.open`。但如果你在服务端抓住那个时间窗，会看到一条从信道进程发给 reader 的**私有消息** `{channel_closing, self()}`，reader 收到它之后先做 `channel_cleanup`，再反过来给信道进程发一条 `ready_for_close`，信道进程收到这条才真正写出 `channel.close_ok` 并退出。一次「关信道」在内部是**三步握手**，不是两步。

这三个现象分别对应本页要讲的三层东西：**序号账本**（`publish_seqno` 与 `#rabbit_confirms{}` 的两级映射）、**方法闸门**（`handle_method/3` 的子句顺序就是一部状态机）、**退出协议**（信道与 reader 之间那对私有消息，保证「信道号被回收」和「旧进程彻底闭眼」的先后顺序）。

上一页（a01）讲的是帧怎么从 socket 进到 `process_frame` 并被投给某个进程；这一页从「帧已经变成一条投递到信道进程的 `{method, Method, Content, Flow}` 消息」开始，讲进去之后发生什么。

## 一句话职责

`rabbit_channel` 是每条 AMQP 0-9-1 信道的独立 `gen_server`：`init/1` 用带 22 个字段的 `#ch{}` 记录把这条信道的全部私有状态建起来（未确认投递队列、消费者映射、事务缓冲、confirm 账本、limiter、队列类型上下文），然后在 `handle_cast({method, ...})` 里经 `handle_method/3` 的模式匹配闸门把方法推进成状态迁移或副作用，返回值只能是 `{reply, ...}`、`{noreply, ...}` 或 `stop` 三种；每一条 `{noreply, ...}` 都会先走 `next_state/1` 把攒下的 confirm/nack 一次性结算掉，最后用 `hibernate` 或 `?HIBERNATE_AFTER` 让空闲信道下沉。信道内部**没有**线程、没有定时循环、也没有自己的 socket，它的并发性全部来自「一个信道一个进程」。

## 机制是什么

### 它解决什么

**把「连接级共享」与「信道级私有」切开。** 一条连接上所有信道共用一个 socket 与一个 reader，但 limiter、writer、`#ch{}` 都是每信道一份。如果所有状态都挂在连接上，那么信道 3 的 `tx.commit` 会阻塞信道 1 的 `queue.declare`，一个信道的未确认投递表也会和另一个信道的混在一起，`basic.ack` 的 `delivery_tag` 就无法定位到具体某条投递。把信道做成独立进程 + 独立 `#ch{}` 之后，每个信道的 `delivery_tag` 序列（`next_tag`）和发布序号序列（`publish_seqno`）各自从 1 开始数，互不干扰；一个信道崩溃时的清理范围也被 `#ch{}` 的边界框死。

**把「协议规定的状态」落实成「模式匹配的顺序」。** AMQP 0-9-1 规定：信道必须先 `channel.open` 才能用；正在关闭的信道上除了关闭相关方法一律不理；`tx` 模式与 confirm 模式互斥；`tx.commit` 处理期间不许插队。这些规矩在代码里不是一堆 `if`，而是 `handle_method/3` 的**子句书写顺序**——Erlang 从上到下匹配，第一个匹配的子句生效。读这个函数的正确姿势是「从上往下读，每读一句就想：什么情况下会落到这一句」。

**把「一次确认」的记账保持成可合并的结构。** 一条消息可能被路由到 3 个队列，每个队列各自确认；只有 3 个队列**都**确认了，才能对客户端说「这条确认了」。`rabbit_confirms` 用一个两层映射表达这件事：外层键是发布序号，内层是「还欠哪些队列」。最后一个队列确认时删掉外层键，于是「外层键的最小值」天然就是「还没完全确认的最老一条」，批量 ack 的切点由它决定。

### 它不解决什么

- **不做切帧与解码**。`Method` 与 `Content` 进来时已经是解好的记录（`#'basic.publish'{}`、`#content{}`），切帧在 `rabbit_reader`、字段解码在 `rabbit_command_assembler`。信道进程完全不知道字节长什么样。
- **不写 socket**。所有出站方法经 `send/2`、`send_reply/2` 交给 `rabbit_writer`，信道进程只把「要发什么」放进去。唯一的例外是 `send_reply/2` 用 `send_command_and_ack` 时要自己维护 `pending_replies` 计数。
- **不做信道间调度**。一个信道进程忙，其他信道进程不受影响；但 reader 是串行读的，reader 忙则全体受影响。信道自己既不能让别的信道变快，也不能让别的信道变慢——`credit_flow` 是唯一跨信道的反馈通道。
- **不做真正的 `channel.flow`**。`channel.flow{active=false}` 在 `handle_method/3` 里直接 `not_implemented`；`channel.flow{active=true}` 只回一个 `flow_ok`。AMQP 0-9-1 规范里的信道级暂停语义在这个实现里没有兑现，实际背压走的是 `credit_flow` 与 `rabbit_limiter` 两条完全不同的路径。

### 上下游是谁

- **上游**：`rabbit_reader` 通过 `rabbit_channel_common:do/2`（无内容）与 `do_flow/3`（带内容，先 `credit_flow:send` 再投递）把方法塞进信道的邮箱；`rabbit_channel_sup_sup:start_channel` 负责创建进程树（信道本体 + limiter + writer）。
- **下游**：`rabbit_queue_type` 统一三种队列实现（classic / quorum / stream），信道只调 `deliver/4`、`settle/5`、`cancel/3`、`dequeue/5`，拿回 `{ok, QueueStates, Actions}`；`rabbit_confirms` 管 confirm 账本；`rabbit_limiter` 管 prefetch 与 volume；`rabbit_writer` 管出站。
- **邻居**：`rabbit_amqqueue` 的 `notify_down_all` 在信道关闭时通知所有 classic 队列；`rabbit_event` 管统计计时器；`pg`（`pg_scope_amqp091_channel`）用于按信道 pid 找本节点成员。

<figure class="wiki-viz" data-viz="rabbitmq-ch-record" data-kind="struct-layout" data-title="#ch 的 22 个字段按「谁写它」分区：reader 传进来的 cfg、信道自己攒的投递与账本、以及一次操作只动一格的热字段"></figure>

## 数据结构长什么样

### #ch 的 22 个字段

`#ch{}` 是这条信道的整个状态。字段按「谁在写」可以分四组：

| 组 | 字段 | 初值 | 谁改它 |
|---|---|---|---|
| 不可变配置 | `cfg`（`#conf{}`，19 字段） | `init/1` 一次填好 | `notify_queues` 与 `handle_exception` 会改其中的 `state`，`basic.qos` 改 `consumer_prefetch`，`update_user_state` 改 `user` |
| 投递与消费者 | `next_tag` `unacked_message_q` `consumer_mapping` `queue_consumers` `pending_consumer_cancels` | 1、空 lqueue、`#{}`、`#{}`、`#{}` | `record_sent`、`collect_acks`、`basic_consume`、`cancel_consumer` |
| publish confirm | `confirm_enabled` `publish_seqno` `unconfirmed` `confirmed` `rejected` `coalescing_confirms` | false、1、`rabbit_confirms:init()`、`[]`、`[]`、false | `basic.publish`、`process_routing_confirm`、`handle_queue_actions`、`send_confirms_and_nacks` |
| 资源与生命周期 | `limiter` `tx` `queue_states` `direct_reply` `delivery_flow` `interceptor_state` `stats_timer` `tick_timer` `publishing_mode` `pending_replies` | 见下 | `basic.qos`、`tx.*`、队列 action、`init/1`、`terminate/2` |

`cfg` 里的 19 个字段值得单独看一眼，因为它们几乎全是 `init/1` 从**连接侧**抄过来的：`channel`（信道号）、`reader_pid`、`writer_pid`、`conn_pid`、`conn_name`、`user`、`virtual_host`、`queue_collector_pid`、`capabilities`、`trace_state`、`authz_context`。信道不自己决定「我是谁、在哪个 vhost、用哪个用户」——这些都是连接协商的产物，信道只是携带者。这就是「同一连接上的信道共享身份」在数据结构上的体现。

`most_recently_declared_queue` 也在 `cfg` 里，初值是 `<<>>`。它是「方法字段省略队列名」这条 AMQP 快捷方式的落地处：`expand_queue_name_shortcut/2` 在方法进入 `handle_method/3` **之前**把空串替换成这个字段，如果它也是空串就报 `not_found`「no previously declared queue」。

### #conf 的 state 注释与实际取值

`#conf` 里 `state` 上面那行注释写着 `starting | running | flow | closing`，四个取值。但把整个 `rabbit_channel.erl` 里所有写入点列出来，只有三处：

```erlang
%% init/1
State = #ch{cfg = #conf{state = starting, ...}}
%% channel.open 的子句
State1 = State#ch{cfg = Cfg#conf{state = running}}
%% notify_queues/1 的最后一行
State#ch{cfg = Cfg#conf{state = closing}}
```

`flow` 从来没有被写进 `#conf.state`。它来自 `i/2`——管理面查询 `state` 这个 info key 时的分支：`state = running` 时不直接返回 `running`，而是返回 `credit_flow:state()`，后者读的是**进程字典**里 `credit_blocked` 的当前值，可以返回 `running` 或 `flow`。所以「flow 态」是一个**读时算出来的视图**，不是存下来的状态。

这个区别很要紧。如果你按注释以为信道有四态并在 `#ch{}` 里找 `flow`，会找不到；如果你按 `i/2` 的返回值以为信道真的进入过 `flow` 态，那么「进入 flow 之后哪些方法合法」这个问题就无从回答——因为没有任何 `handle_method/3` 子句匹配 `flow`。真正的答案是：**`credit_flow` 阻塞不影响方法受理**，它只影响 reader 是否继续从 socket 主动读新数据。

顺带说清另一个容易撞名的字段：`#ch.delivery_flow`（取值 `flow | noflow`）与 `#conf.state` 里的 flow 毫无关系。它由 `rabbit.classic_queue_flow_control` 这个配置在 `init/1` 里算出来，之后被塞进 `DeliveryOptions` 的 `flow` 键传给 `rabbit_queue_type:deliver/4`，最终决定 classic 队列的投递要不要走 credit 通道。

### #pending_ack 的 5 个字段

每一条「投给了消费者但还没被 ack」的消息在 `unacked_message_q` 里对应一条 `#pending_ack{}`：

| 字段 | 含义 |
|---|---|
| `delivery_tag` | 给客户端看的确认号，来自 `#ch.next_tag`，逐条 +1 |
| `tag` | 消费者 tag（`basic.consume` 时协商的那个） |
| `delivered_at` | `erlang:monotonic_time(millisecond)`，当前无读取点（见下文第十一步） |
| `queue` | 队列资源名，`#resource{}` |
| `msg_id` | 队列侧的 message id，与客户端的 `delivery_tag` 完全无关 |

`tag` 与 `msg_id` 同时存在，是因为 `settle` 的调用形状是 `rabbit_queue_type:settle(QRef, Op, CTag, MsgIds, State)`——队列侧要 `CTag` 才认得出是哪个消费者的投递（quorum queue 的 consumer_key 就是 tag），而 ack 一个消息要的是 `msg_id`。`foreach_per_queue/3` 专门把 `#pending_ack` 列表按 `{QName, CTag}` 分组（用 `gb_trees` 累积），因为一次 `basic.ack{multiple=true}` 可能跨多个队列，每个队列要单独调一次 `settle`。

### #rabbit_confirms 的两层映射

confirm 账本是全页最值得盯住的结构：

```erlang
-record(?MODULE, {smallest  :: undefined | seq_no(),
                  unconfirmed = #{} :: #{seq_no() =>
                                         {exchange_name(),
                                          #{queue_name() => ok}}}
                  }).
```

外层是 `SeqNo -> {ExchangeName, QueuesMap}`，内层是 `QueueName -> ok`（值只是占位，用 map 是为了 O(1) 删）。三个操作的语义各不相同：

- `insert/4`：新序号进来，内层装**全部**目标队列。`smallest` 只在初值为 `undefined` 时被设成这个序号——注意它不会因为新序号更大而变。
- `confirm/3`：某个队列确认了一批序号。`confirm_one/4` 先看内层：如果内层 `map_size(QS) == 1` 且正好是这个队列，说明「最后一个队列也确认了」，删掉外层键并把 `{SeqNo, XName}` 收集起来；否则只删内层那个键，外层留着。收完如果删掉的里面包含 `smallest`，才调 `next_smallest/2` 重新扫。
- `reject/2`：队列拒了一条（例如超长被拒），直接删外层键，同样按需重算 `smallest`。

`next_smallest/2` 的实现值得一提：它不是「排序后取最小」，而是从旧 `smallest` 开始**逐个 +1 试探**，第一个还在 map 里的就是新的最小值。这在「确认基本按序发生」的常规情况下只走几步；最坏情况（一直不确认）会退化成 O(n)，代码里那条 `%% TODO: this is potentially infinitely recursive if called incorrectly` 注释就是承认这一点。

`smallest` 的用途在 `coalesce_and_send/4`：把要发的所有序号 `usort` 之后，切点取 `min(smallest(UC), 最后一个负序号)`，切点之前的全部合成一条 `multiple=true`，切点之后的逐条发。这解释了开篇第一件事——37 和 88 这两个切点不是凭感觉选的，而是「当时账本里还没完全确认的最小序号」决定的。

<figure class="wiki-viz" data-viz="rabbitmq-confirms-ledger" data-kind="collection-state" data-title="confirm 账本的两层 map：发布序号 → (exchange, 还欠哪些队列)，点开一条就能看到它欠了几个队列、smallest 此刻指谁"></figure>

### 三套计数器为什么不会串

一条信道里同时有三条独立的递增序列，它们各自服务不同的东西：

| 序列 | 字段 | 起点 | 谁消费它 | 语义 |
|---|---|---|---|---|
| 消费确认序列 | `next_tag` | 1 | 客户端 `basic.ack`/`nack`/`reject` 的 `delivery_tag` | 信道内唯一，与队列无关 |
| 发布确认序列 | `publish_seqno` | 1 | 客户端收到的 `basic.ack` 的 `delivery_tag` | 只在 confirm 或 tx 模式下才递增 |
| 队列消息 id | 队列侧 | 队列侧 | 队列内部 | 客户端永远看不到 |

前两个都叫 `delivery_tag`，都在信道内从 1 开始，但**方向相反**：`next_tag` 数的是「我从队列收到并投给客户端的消息」，`publish_seqno` 数的是「我从客户端收到并投给队列的消息」。它们能共存于同一条信道而不冲突，因为 AMQP 0-9-1 用**方法**区分方向——`basic.deliver`/`basic.get_ok` 里的 `delivery_tag` 属于前者，`basic.ack`/`basic.nack`（服务端发给客户端）里的 `delivery_tag` 属于后者。一个客户端如果在同一条信道上既消费又发布，它必须自己维护两套号。

### 三条与队列交互的返回值形态

信道对队列的所有调用都收敛到 `{ok, QueueStates, Actions}`，「动作」而不是「直接副作用」是这套接口的核心：

| 动作 | 由谁产生 | 信道怎么处理 |
|---|---|---|
| `{settled, QRef, MsgSeqNos}` | 队列确认了发布的持久化 | `confirm/3` 推进 confirm 账本 |
| `{rejected, QRef, Reason, MsgSeqNos}` | 队列拒收（超长、属性超限、队列已死） | `rabbit_confirms:reject/2` + `record_rejects` |
| `{released, QRef, CTag, MsgSeqNos, timeout}` | 消费者 ack 超时 | 取消消费者或按配置发 `basic.cancel` |
| `{deliver, CTag, AckRequired, Msgs}` | 队列有消息要投 | `handle_deliver/4` 分配 `delivery_tag` 并写 frame |
| `{queue_down, QRef}` | 队列进程死了 | 把该队列上的消费者全部取消 |
| `{block, QRef}` / `{unblock, QName}` | 队列要求信道暂停/恢复 | `credit_flow:block/1`、`unblock/1` |

`handle_queue_actions/2` 是一个 `lists:foldl`，把这份列表翻译成状态改动。它存在的意义是**顺序可控**：`deliver_to_queues/3` 里那句注释写得很明确——先处理 `mandatory` 的 `basic.return`，再登记 confirm，最后才跑 actions，因为 actions 里可能包含「刚发布的这条被拒了」这种反馈，它必须能在账本已经登记之后才生效。

## 怎么实现的

### 第一步：init/1 把 22 个字段一次填满

`init/1` 的参数有 12 个：信道号、reader pid、writer pid、连接 pid、连接名、用户、vhost、capabilities、queue collector pid、limiter pid、AMQP 参数、以及 `PendingReplies`。前十个几乎原样进 `#conf{}`，后面几个决定了三个动态部分。

`pending_replies` 值得单说。它的形态是 `{Count, Bytes}` 或原子 `untracked`，由 reader 传进来。如果是 `{0, 0}`，说明这条连接要跟踪「已交给 writer 但还没写完的回复」的数量与字节数；`send_reply/2` 每发一条就 `Count + 1`，writer 写完后由 `handle_info({writer_acks, ...})` 减回去。`check_pending_replies/1` 在每次 `{method, ...}` 进来时查一次，超过 `?MAX_PENDING_REPLIES`（4000）或字节数超过阈值就报 `resource_error`「N replies (M bytes) are pending delivery to the client」——这是防止「信道疯狂产出回复、客户端不读」把服务端内存打爆的闸门。传 `untracked` 时全部跳过，这条路径给内部调用方用。

limiter 的初始化有三个分支，写在 `init/1` 里而不是 `basic.qos` 里：

```erlang
{ok, {Global0, Prefetch}} = application:get_env(rabbit, default_consumer_prefetch),
Limiter0 = rabbit_limiter:new(LimiterPid),
Global = Global0 andalso is_global_qos_permitted(),
Limiter = case {Global, Prefetch} of
              {true, 0} -> rabbit_limiter:unlimit_prefetch(Limiter0);
              {true, _} -> rabbit_limiter:limit_prefetch(Limiter0, Prefetch, 0);
              _         -> Limiter0
          end,
```

`rabbit_limiter:new/1` 是一次 `gen_server:call(Pid, {new, self()}, infinity)`——注释说明这个 call 的目的是「保证最多被调用一次」：`handle_call({new, ChPid}, _From, State = #lim{ch_pid = undefined})` 只在 `ch_pid` 还是 `undefined` 时接住，之后的调用没有匹配子句会崩。返回的 `#lstate{pid, prefetch_limited}` 是**信道侧的手柄**，真正的 limiter 进程由 `rabbit_channel_sup` 与信道、writer 一起拉起——**每信道一个**。所以「一条连接上的 100 个信道共享一个 limiter」是错的：共享的是连接与 socket，不是 limiter。

`queue_states = rabbit_queue_type:init()` 返回的是 `#STATE{ctxs = #{}}`，一个空 map。它按队列名索引每个队列类型的私有上下文（`#ctx{module, state}`）。信道的 `#ch.queue_states` 就是这个 map，随每次 `deliver`/`settle` 的返回值整体替换。

`tick_timer` 由 `init_tick_timer/1` 起一个 `erlang:send_after(Interval, self(), tick)`，`Interval` 来自 `rabbit.channel_tick_interval`。`tick` 消息的唯一作用是清权限缓存（`clear_permission_cache/0` 同时清 `permission_cache` 与 `topic_permission_cache` 两个进程字典键）。缓存的容量是 `?MAX_PERMISSION_CACHE_SIZE`（12），`check_resource_access/3` 命中就不查库，未命中就查完塞进列表头、砍掉尾巴。

`init/1` 的最后一行是 `{ok, State3, ?HIBERNATE_AFTER}`，其中 `?HIBERNATE_AFTER` 是 6000 毫秒。这条信道如果 6 秒没有消息，`gen_server` 会发一条 `timeout`，`handle_info(timeout, State)` 调 `hibernate/1`：清权限缓存、取消 tick 定时器、若统计开着就补一次 `idle_since`，然后让进程进入 hibernate。一个连接开 100 个信道、其中 90 个闲置，这 90 个进程的堆会被压到最小。

### 第二步：一条方法进来先过三道预处理

`handle_cast({method, Method, Content, Flow}, State)` 是这个进程的主入口。它在 `try` 之前做三件事：

```erlang
case Flow of
    flow   -> credit_flow:ack(Reader);
    noflow -> ok
end,
ok = check_pending_replies(State),
handle_method(rabbit_channel_interceptor:intercept_in(
                expand_shortcuts(Method, State), Content, IState),
              State)
```

第一件是**信用回执**。`rabbit_channel_common:do_flow/3` 在投递前调了 `credit_flow:send(Pid)`，这里是配对的 `ack`。`flow` 与 `noflow` 的区别是「这条方法来自 reader 的哪条路径」：带内容的方法（`basic.publish` 走完三帧）走 `do_flow`，因为它意味着 reader 刚消耗了一条消息的信用；不带内容的走 `do/2`。用 `noflow` 的方法不还信用。

第二件是回复积压检查，前面说过。

第三件是两个**改写钩子**，顺序不能反：`expand_shortcuts/2` 先把空队列名/空 routing key 替换成 `most_recently_declared_queue`，然后 `rabbit_channel_interceptor:intercept_in/3` 过一遍拦截器链。拦截器能改方法内容，所以它必须看到「已经展开」的方法；反过来如果先拦截再展开，拦截器看到的空串和最终执行时的不一致。

`try` 的主体只有一行 `handle_method(...)`，`of` 分支处理三种返回值：`{reply, Reply, NewState}` 走 `send_reply/2` 再 `noreply/1`；`{noreply, NewState}` 直接 `noreply/1`；`stop` 变成 `{stop, normal, State}`。`catch` 分两支：`exit:Reason = #amqp_error{}` 走 `handle_exception/2`，把协议错误翻译成 `channel.close`；其他任何异常（`_:Reason:Stacktrace`）直接 `{stop, {Reason, Stacktrace}, State}`——**非协议异常不翻译，直接死**。这是有意的：协议错误是客户端的问题，该回一个可读的关闭原因；代码 bug 是服务端的问题，让它带着栈崩掉比假装正常更安全。

### 第三步：noreply/1 是唯一的结算点

这是整个模块最容易漏看的设计。`noreply/1` 不是 `{noreply, State, Timeout}` 的简单包装：

```erlang
noreply(NewState) -> {noreply, next_state(NewState), ?HIBERNATE_AFTER}.

next_state(State) ->
    ensure_timers(send_confirms_and_nacks(not_coalescing(State))).
```

`handle_cast({method, ...})` 的 `of` 分支把两种正常返回都收进 `noreply/1` 与 `send_reply/2`，所以**经 `handle_method/3` 正常返回的每一次**都会：先把 `coalescing_confirms` 复位成 false，再把 `confirmed` 与 `rejected` 两个列表里攒的东西发出去，最后确保 stats 与 tick 两个定时器在跑。这意味着 `basic.publish` 里那句「登记 confirm」不需要自己发包；它只要把序号塞进 `#ch.confirmed`，返回时自然会被 `send_confirms_and_nacks/1` 结算。

有三个出口不走这条路，必须点名，否则「统一结算」会被读成「绝对结算」：`noreply_coalesce/1`（队列事件路径，改成延后一次再结算，见第五步）、`handle_exception/2`（直接向 `gen_server` 返回 `{noreply, State1}`，故意不结算——信道都要关了）、以及 `handle_cast` 的 `catch _:Reason:Stacktrace` 分支（`{stop, ...}`，进程直接死）。

`send_confirms_and_nacks/1` 只有三个子句：头两个只在 `tx = none` 时匹配（一个是彻底无事可做的快路径，一个才是真正干活），第三个是兜底：

```erlang
send_confirms_and_nacks(State = #ch{tx = none, confirmed = [], rejected = []}) -> State;
send_confirms_and_nacks(State = #ch{tx = none, confirmed = C, rejected = R}) -> ...;
send_confirms_and_nacks(State) -> maybe_complete_tx(State).
```

兜底子句意味着 `tx =/= none` 时不发 confirm 也不发 nack，改走 `maybe_complete_tx/1`。这是事务模式与 confirm 模式互斥在**发送层**的落地——事务里的确认不能提前发给客户端，得等 `tx.commit` 整体完成。

### 第四步：合并发送的切点由账本决定

`send_confirms_and_nacks/1` 的第二子句把 `confirmed` 里的 `{MsgSeqNo, XName}` 拆成序号列表，`rejected` 拆成序号列表，然后分别调 `send_confirms/3` 与 `send_nacks/3`。两者都走 `coalesce_and_send/4`：

```erlang
coalesce_and_send(MsgSeqNos, NegativeMsgSeqNos, MkMsgFun, State = #ch{unconfirmed = UC}) ->
    SMsgSeqNos = lists:usort(MsgSeqNos),
    UnconfirmedCutoff = case rabbit_confirms:is_empty(UC) of
                 true  -> lists:last(SMsgSeqNos) + 1;
                 false -> rabbit_confirms:smallest(UC)
             end,
    Cutoff = lists:min([UnconfirmedCutoff | NegativeMsgSeqNos]),
    {Ms, Ss} = lists:splitwith(fun(X) -> X < Cutoff end, SMsgSeqNos),
    case Ms of
        [] -> ok;
        _  -> ok = send(MkMsgFun(lists:last(Ms), true), State)
    end,
    [ok = send(MkMsgFun(SeqNo, false), State) || SeqNo <- Ss],
    State.
```

三个细节决定了它的正确性。

**切点取 `min(最小未确认序号, 最小被拒序号)`。** 只用「最小未确认」不够：被拒的序号在账本里已经被删掉了，它可能比当前 `smallest` 小；如果把它也并进 `multiple=true` 的那一段，客户端会以为它也确认了。

**`usort` 之后切点之前的取 `lists:last`。** `multiple=true` 的语义是「这个 tag 及之前的所有」，所以必须发这一段里最大的那个，不是最小的。

**账本空时切点设成 `last + 1`。** 这时所有序号都小于切点，全部并进一条——这正是开篇那个例子里「100 条只回 1 条 ack」的理想情况。实际回了 3 条，是因为中间两次 flush 时账本里还有更老的未确认项，切点被压低了。

### 第五步：coalescing 是「延后一次」而非「攒着不发」

上面说的是「一次结算内怎么合并」。还有一层「什么时候结算」：

```erlang
noreply_coalesce(#ch{confirmed = [], rejected = []} = State) ->
    {noreply, ensure_timers(not_coalescing(State)), ?HIBERNATE_AFTER};
noreply_coalesce(#ch{} = State) ->
    {noreply, ensure_timers(State#ch{coalescing_confirms = true}), 0}.
```

`noreply_coalesce/1` 用在「队列事件」这条路径上（`handle_cast({queue_event, ...})`、`handle_info({{'DOWN', QName}, ...})`、`handle_eol/2`）。它的逻辑是：如果这次事件没有攒下任何 confirm/reject，正常返回；如果攒下了，就把 `coalescing_confirms` 置真并把 **timeout 设成 0**。

timeout 0 会让 `gen_server` 立刻给自己投一条 `timeout` 消息，而 `handle_info(timeout, #ch{coalescing_confirms = true} = State) -> noreply(State)` 只做一件事：走 `noreply/1`，也就是真正结算一次，并顺手把 `coalescing_confirms` 复位。

效果是：**同一批队列事件里攒下的 confirm 只在第一次 `noreply_coalesce` 之后结算一次**，而不是每个事件结算一次。这不是定时窗口（没有「等 N 毫秒」），而是消息队列的「让一次」——如果邮箱里还有别的队列事件排在前面，它们会先把 `confirmed` 继续加厚，直到那条 `timeout` 消息被取到。

`handle_info(timeout, State)` 的另一个子句是 `hibernate(State)`。两个子句靠 `coalescing_confirms` 区分，注释明确写了「两者都用 legacy gen_server 的 timeout，都以 `timeout` 消息到达」，所以顺序很重要：`coalescing_confirms = true` 的子句必须写在前面。

### 第六步：handle_method 的子句顺序就是状态机

`handle_method/3` 有 48 个 arity-3 子句（另有 12 处 `handle_method/6` 是管理面 HTTP 用的独立入口，与协议路径无关），但**最前面 11 个子句**决定状态机骨架，之后的才是各方法本体。按顺序读（第 0 行是 arity-2 的转发子句 `handle_method({Method, Content}, State)`，它只把元组拆开）：

| 序 | 匹配 | 行为 |
|---|---|---|
| 1 | `#'channel.open'{}` 且 `state = starting` | 状态推 `running`，回 `channel.open_ok` |
| 2 | `#'channel.open'{}` 且其他状态 | `channel_error`「second 'channel.open' seen」 |
| 3 | 任意方法且 `state = starting` | `channel_error`「expected 'channel.open'」 |
| 4 | `#'channel.close_ok'{}` 且 `state = closing` | `stop` |
| 5 | `#'channel.close'{}` 且 `state = closing` | 直接发 `channel.close_ok`，`noreply` |
| 6 | 任意方法且 `state = closing` | `{noreply, State}`（静默吞掉） |
| 7 | `#'channel.close'{}` 且其他状态 | `notify_queues` 把状态改 `closing`，给 reader 发 `{channel_closing, self()}` |
| 8 | 任意方法且 `tx = committing` 或 `tx = failed` | `channel_error`「unexpected command while processing 'tx.commit'」 |
| 9 | `#'access.request'{}` | 回 `request_ok{ticket = 1}`（兼容旧客户端） |
| 10 | `#'basic.publish'{immediate = true}` | `not_implemented`「immediate=true」 |
| 11 | `#'basic.qos'{prefetch_size = Size}` 且 `Size /= 0` | `not_implemented` |
| 12 | 其余各方法 | 见下文各步 |

这张表最反直觉的是第 3 行。任何方法在 `starting` 状态（除了 `channel.open`）都报「expected 'channel.open'」，包括 `channel.close`——一个客户端在信道刚建好、还没 `channel.open` 就发 `channel.close`，得到的是 `channel_error` 而不是礼貌的关闭确认。这是规范的严格读法：`starting` 状态下唯一合法的方法就是 `channel.open`。

第 7 行与第 3 行的相对位置值得对一下：`channel.close` 在 `starting` 下**不会**命中第 7 行，因为第 3 行在前，把 `starting` 下的一切非 `channel.open` 方法都截走了。「关信道」只有在 `running` 之后才走第 7 行那条正规路径。

第 6 行同样值得注意。状态是 `closing` 时，除了 `close` 与 `close_ok`，所有方法都走 `{noreply, State}`——**不报错、不回包、不记日志**。这不是遗漏，是与「关闭中的连接丢弃帧」同一套设计：对端已经在关闭流程里，再给它回一个错误只会让它更困惑。注意第 5、6 行的顺序：`channel.close` 在 `closing` 状态下命中第 5 行（重发一次 `close_ok`），而其他方法命中第 6 行。

<figure class="wiki-viz" data-viz="rabbitmq-channel-states" data-kind="step-machine" data-title="信道状态机：starting、running、closing 三态之间每条边由哪个方法触发，以及 flow 为什么不在状态里"></figure>

### 第七步：关闭信道是与 reader 的三步握手

第 7 行只做两件事：`notify_queues/1` 与 `ReaderPid ! {channel_closing, self()}`，然后返回 `{noreply, State1}`——此时并没有发 `channel.close_ok`。真正的 `close_ok` 在几个步骤之后：

```erlang
handle_cast(ready_for_close,
            State = #ch{cfg = #conf{state = closing, writer_pid = WriterPid}}) ->
    try
        ok = rabbit_writer:send_command_sync_timeout(
               WriterPid, #'channel.close_ok'{}, ?CLOSE_OK_TIMEOUT)
    catch _Class:Reason -> ?LOG_DEBUG(...) end,
    {stop, normal, State};
```

`ready_for_close` 是 `rabbit_channel_common:ready_for_close/1` 投的一条 `gen_server:cast`，投递方是 reader 的 `handle_other({channel_closing, ChPid}, State)`：它先 `ready_for_close(ChPid)`，再 `channel_cleanup(ChPid, State)` 把进程字典里的 `{channel, N}` 与 `{ch_pid, Pid}` 两条记录删掉、`credit_flow:peer_down/1`、`channel_count` 减一；随后 `handle_other` 再调 `maybe_close(control_throttle(State1))`。

为什么要绕这一圈？源码注释写得很清楚：如果信道进程自己直接发 `close_ok` 然后退出，客户端收到 `close_ok` 后有权**立刻**用同一个信道号发新的 `channel.open`；这条新帧可能比「旧信道进程已退出」的消息更早到达 reader，于是 reader 会把它投给那个将死未死的旧进程，然后**丢掉**。三步握手把顺序钉死：reader 先忘记这个信道号，之后才允许 `close_ok` 出门，于是客户端再发 `channel.open` 时，reader 一定把它当成新信道。

`send_command_sync_timeout` 用的是 `?CLOSE_OK_TIMEOUT`（5000 毫秒），失败只记 debug 日志——连接可能已经没了，这时候再抛异常没有意义，进程照样要正常退出。

### 第八步：出错时先关队列再决定骂谁

`handle_exception/2` 是协议错误的统一出口：

```erlang
%% something bad's happened: notify_queues may not be 'ok'
{_Result, State1} = notify_queues(State),
case rabbit_binary_generator:map_exception(Channel, Reason) of
    {Channel, CloseMethod} ->
        ?LOG_ERROR(...),
        ok = rabbit_writer:send_command(WriterPid, CloseMethod),
        {noreply, State1};
    {0, _} ->
        ReaderPid ! {channel_exit, Channel, Reason},
        {stop, normal, State1}
end.
```

`notify_queues/1` 先跑，把状态改成 `closing` 并 `rabbit_amqqueue:notify_down_all(QPids, self(), Timeout)` 通知所有 classic 消费者队列「这个信道没了」。注释那句「may not be 'ok'」是在提醒：出错路径上队列可能已经不在了，所以返回值被忽略。

`map_exception/2` 的返回值决定错误归属：`{Channel, CloseMethod}` 说明这个错误是**信道级**的，发一个 `channel.close` 就够了，连接继续活着；`{0, _}` 说明错误严重到必须关**连接**（协议规定某些错误只能连接级处理），于是给 reader 发 `{channel_exit, Channel, Reason}`，reader 的 `handle_other` 会把它交给连接级的 `handle_exception`。

这里有一处注释掉的代码值得抄进笔记：`% {noreply, State1#ch{cfg = Cfg#conf{state = closing}}};`。状态已经由 `notify_queues` 改成 `closing` 了，这行是重复的，所以被注释掉。读到这里要能自己推出「`State1` 的 state 已经是 closing」，否则会以为信道出错后还停在 `running`。

`handle_exception/2` 在 `terminate/2` 之前还会被 `handle_cast({message_too_large, ...})` 用到：reader 侧发现消息体超过 `max_message_size` 时投这条消息过来，信道在这里造一个 `precondition_failed` 的 `#amqp_error{}` 走同一条路。

### 第九步：basic.publish 的十七道检查与记账

`#'basic.publish'{}` 的子句是全模块最长的一个。按函数体里的书写顺序拆开：

1. `check_tx_size/2`：事务里攒的 publish 超过 `channel_tx_message_max`（默认 `?MAX_CHANNEL_TX_MESSAGES` = 10000）报 `precondition_failed`。注释解释了为什么需要这条：事务里的发布不进 credit flow 背压，缓冲区必须有上界。
2. `maybe_increase_global_publishers/1`：`publishing_mode` 从 false 变 true 时给全局计数器 +1。这个布尔只在 `terminate/2` 里被读回去减一，用来统计「当前有多少条信道处于发布模式」。
3. `rabbit_global_counters:messages_received(amqp091, 1)`：先记账再校验，所以被拒的发布也会被计入「收到」。
4. `check_msg_size/2`：`persistent_term:get(max_message_size)` 与消息大小比较，超了报 `message_too_large_error`。它会先调 `rabbit_basic:maybe_gc_large_msg/2`——大消息先强制 GC 一次再量，避免把「因为没 GC 所以显得大」判成超限。
5. `rabbit_misc:r(VHostPath, exchange, ExchangeNameBin)` 拼出 `#resource{}` 名字。
6. `check_write_permitted/3`：这个 exchange 的写权限，走权限缓存。
7. `rabbit_exchange:lookup_or_die/1` 与 `check_internal_exchange/1`：exchange 必须存在且不是 internal 的（命中 internal 报 `access_refused`）。
8. `rabbit_binary_parser:ensure_content_decoded/1`：注释说「几乎肯定要看 delivery-mode 与 priority」，所以在这里就把 content 解出来。
9. `override_reply_to/2`：`reply_to` 恰好是 `<<"amq.rabbitmq.reply-to">>` 时替换成 `#ch.direct_reply` 里的真实伪队列名；没有 `direct_reply` 就报 `precondition_failed`「fast reply consumer does not exist」。
10. `check_expiration_header/1`：`expiration` 必须能被 `rabbit_basic:parse_expiration/1` 解析，否则报 `precondition_failed`「invalid expiration」。
11. `check_routing_headers/1`：`?ROUTING_HEADERS` 里的每个头如果是数组且元素个数超过 `?MAX_ROUTING_HEADER_ENTRIES`，报 `precondition_failed`。它管的是**条数上限**，不是保留键。
12. `DoConfirm = Tx =/= none orelse ConfirmEnabled`：决定这条要不要序号。要的话 `SeqNo = publish_seqno` 并 +1，同时把 `correlation => SeqNo` 放进 `DeliveryOptions`。
13. `mc_amqpl:message/3`：把 exchange / routing key / content 组装成协议无关的 `#message{}`，失败报 `precondition_failed`「invalid message」。
14. `check_write_permitted_on_topics/4` 与 `check_user_id_header/2`：topic 级写权限，以及 `user_id` 属性必须与登录用户一致。
15. `rabbit_msg_interceptor:intercept_incoming/2`：入站拦截器链。
16. `rabbit_exchange:route/3` 拿目标队列名（带 `return_binding_keys`），`rabbit_db_queue:get_targets/1` 拿队列句柄，再 `rabbit_trace:tap_in/6` 上报 firehose。
17. 事务里塞进 `{Msgs, Acks}` 的 `Msgs` 队列，否则直接 `deliver_to_queues/3`。

十七道里绝大多数是**校验**与**记账**，真正写队列只有最后一道。写队列在 `deliver_to_queues/3`：

```erlang
case rabbit_queue_type:deliver(Qs, Message, Options, QueueStates0) of
    {ok, QueueStates, Actions} ->
        ok = process_routing_mandatory(Mandatory, RoutedToQueues, Message, XName, State0),
        MsgSeqNo = maps:get(correlation, Options, undefined),
        State1 = process_routing_confirm(MsgSeqNo, QueueNames, XName, State0),
        State = handle_queue_actions(Actions, State1#ch{queue_states = QueueStates}),
        ...
```

三段顺序被注释钉住：`mandatory` 的 `basic.return` 必须在 confirm 之前发（客户端要先看到「没路由到」再看到「确认了」），而 actions 必须在 confirm 登记之后跑（actions 里可能有「这条被拒了」，它得能在账本里找到这条）。

### 第十步：一条 publish 的序号什么时候进账本

`process_routing_confirm/4` 有三个子句，覆盖三种命运：

- `MsgSeqNo = undefined`（没有开 confirm 也没有开 tx）：直接返回状态，什么都不记。
- 目标队列为空 `[]`：**立刻** `record_confirms([{MsgSeqNo, XName}])`。这条消息没人要，但它仍然要被确认——客户端开了 confirm 就有权知道它被处理了，哪怕是被丢弃。
- 有目标队列：`rabbit_confirms:insert(MsgSeqNo, QRefs, XName, unconfirmed)`，进两层账本等队列回执。

第二条是很多人踩过的坑：mandatory=false 且路由不到的 publish，在 confirm 模式下**会**收到 ack。丢掉的是消息，不是确认。

队列确认回来时走 `handle_queue_actions/2` 的 `{settled, QRef, MsgSeqNos}` 分支，调 `confirm/3`：

```erlang
confirm(MsgSeqNos, QRef, State = #ch{unconfirmed = UC}) ->
    {ConfirmMXs, UC1} = rabbit_confirms:confirm(MsgSeqNos, QRef, UC),
    %% NB: don't call noreply/1 since we don't want to send confirms.
    record_confirms(ConfirmMXs, State#ch{unconfirmed = UC1}).
```

那句注释是**关键**：这里故意不调 `noreply/1`，因为它由调用方（`handle_queue_actions` 的调用者）负责。如果这里也调一次，就会在中途把 confirm 发出去，而那条路径上可能还有别的队列的确认要一起合并。整个模块里所有 `send_confirms_and_nacks` 的调用点都集中在 `next_state/1`，就是为了让「一帧处理完」成为唯一的结算边界。

### 第十一步：投递侧用 next_tag 分配，ack 用 tag 定位

`handle_deliver0/4` 是「队列有消息给消费者」的落地处。它做的事按顺序是：取 exchange 与第一个 routing key、`outgoing_content/2` 过出站拦截器并转成 writer 能用的形态、构造 `#'basic.deliver'{consumer_tag, delivery_tag = next_tag, redelivered, exchange, routing_key}`、交给 writer。

分叉点在队列类型：classic 队列用 `rabbit_writer:send_command_and_notify(WriterPid, QPid, self(), Deliver, Content)`，其他类型用普通的 `send_command/3`。`_and_notify` 多带一个 `QPid`，是为了让 writer 在写完这一帧之后**反向通知队列进程**——classic 队列靠这个通知来算 credit，quorum 队列不需要。

最后 `record_sent/6` 把这条投递记进 `unacked_message_q`，并把 `next_tag` 加一。它同时把 `erlang:monotonic_time(millisecond)` 写进 `#pending_ack.delivered_at`——但在当前这份源码里，`delivered_at` 只有写入点（`record_sent`）、没有任何读取点，也没有任何 `#pending_ack{}` 模式匹配会用它。消费者超时其实不由信道判定：`consumer_timeout_SUITE` 的注释写得很直白「Consumer timeouts are only supported for quorum queues. Classic queues and stream queues do not support consumer timeouts」，而判定发生在 `rabbit_fifo` 里（`get_consumer_timeout/2` + `next_consumer_timeout/1`），到期的消息以 `{released, QName, Tag, MsgIdsSorted, timeout}` 这个 action 回到信道。所以 `#conf.consumer_timeout` 与 `#pending_ack.delivered_at` 是一个**为将来预留、当前未接线**的字段组合——这一对很容易被读成「信道自己在给消费者计时」。

`basic.ack` 进来时走 `collect_acks/3`。它对 `unacked_message_q`（一个 `lqueue`）从头往后扫，边扫边分两堆：`delivery_tag` 等于目标、或 `multiple=true` 时所有 `<=` 目标的进「已确认」堆，其余进「保留」堆，扫到目标就停。

有一个特例写得非常直白：

```erlang
collect_acks(UAMQ, 0, true) ->
    {lists:reverse(?QUEUE:to_list(UAMQ)), ?QUEUE:new()};
```

`delivery_tag = 0` 且 `multiple = true` 表示「确认全部」。规范里这是唯一一次允许 tag 为 0。

扫不到目标时抛 `precondition_failed`「unknown delivery tag」——注意这是**连接可见的信道错误**，客户端 ack 一个不存在的 tag 会直接关掉信道。

`collect_acks/3` 返回的第一个列表是**从新到旧**排的（它从头扫 `unacked_message_q`，边扫边往累加器头部 cons，而队列本身是按投递顺序排的）。两条消费路径对这个顺序的处理**不一样**，这点很容易读漏：

- 非事务的 `basic.ack`/`nack`/`reject` 直接把这份列表交给 `settle_acks/2` / `internal_reject/4`，不做二次排序。
- `tx.commit` 里先 `lists:sort` 再 `lists:reverse`，把 `Acks` 里每一组变成**从旧到新**才调 settle。

最终真正决定到达队列的顺序的是 `foreach_per_queue/3`：它先用 `rabbit_misc:gb_trees_cons/3` 按 `{QName, CTag}` 累积（每个键下是 `[Value | Values]`，即插入序的逆序），再用 `rabbit_misc:gb_trees_fold/3` 按键升序遍历，所以**每队列内部的 msg_id 顺序与传入顺序相反，队列之间按 `{QName, CTag}` 的项序**。源码没有为这两条路径的顺序差异写理由，这里也不替它编一个。

### 第十二步：ack 之后先通知队列，再通知 limiter

`settle_acks/2` 的结构是「按队列分组、每组调一次 settle、最后统一通知 limiter」：

```erlang
{QueueStates, Actions} = foreach_per_queue(
  fun ({QRef, CTag}, MsgIds, {Acc0, ActionsAcc0}) ->
          case rabbit_queue_type:settle(QRef, complete, CTag, MsgIds, Acc0) of
              {ok, Acc, ActionsAcc} -> incr_queue_stats(QRef, MsgIds, State),
                                        {Acc, ActionsAcc0 ++ ActionsAcc};
              {protocol_error, ...} -> rabbit_misc:protocol_error(...)
          end
  end, Acks, {QueueStates0, []}),
ok = notify_limiter(State#ch.limiter, Acks),
```

`notify_limiter/2` 有一个提前返回：`rabbit_limiter:is_active(Limiter)` 为 false 就什么都不做。这省掉了一次 fold。真正要通知时它数的是「会真正释放 prefetch 额度的确认条数」——把 `tag` 是整数的条目跳过，因为 quorum queue 用整数当 consumer tag 且**不参与 limiter**，把它们的 ack 也算进 prefetch 恢复会多给额度。

`rabbit_limiter:ack(Limiter, Count)` 的语义是「有 Count 条投递被确认了，可能可以让被挡住的队列继续投」。limiter 进程收到之后会遍历 `#lim.queues`（`QPid -> {MonitorRef, Notify}`），对标记了 `Notify` 的队列调 `resume`——注释说 resume 的**顺序是随机的**，目的是避免多个队列总按固定顺序被唤醒而造成某个队列长期饥饿。

### 第十三步：basic.qos 改的是手柄，不是 limiter 进程

`basic.qos` 有四个子句，第一个管 `prefetch_size`，后三个覆盖 `global` 与 `prefetch_count` 的组合：

`global = false`（默认）时，先 `rabbit_limiter:unlimit_prefetch/1` 把默认值抹掉，然后在 `is_active` 为真时调 `rabbit_amqqueue:deactivate_limit_all/2` 通知所有 classic 消费者队列「这个信道不再受 limiter 限制」，最后把 `consumer_prefetch` 写进 `cfg` 并返回新的 `#lstate{prefetch_limited = false}`。

`global = true` 时先查 `is_global_qos_permitted()`——它读的是 `rabbit_deprecated_features:is_permitted(global_qos)`。不允许时**把方法改写成 `global = false` 再递归调用自己**，这就是「老客户端用了废弃特性，悄悄降级而不报错」。允许时走 `limit_prefetch(Limiter, PrefetchCount, ?QUEUE:len(UAMQ))`，第三个参数是「当前已有多少条未确认」——这样刚设 qos 时不会因为历史未确认数超限而立刻卡死。状态从「不受限」变「受限」的那一瞬间才调 `activate_limit_all/2`。

`prefetch_size /= 0` 时直接 `not_implemented`（这个子句排在 `global` 的几条前面，所以只要 `prefetch_size` 非 0，`global` 的取值根本没机会被看）。AMQP 0-9-1 规范里的 `prefetch_size` 是按字节的预取，rabbit 只实现了按条数。

一个必须说清的事实：`basic.qos` 改的全部是 `#ch.cfg.consumer_prefetch` 与 `#ch.limiter` 这两个**信道侧**字段，`rabbit_limiter` 进程里的 `#lim.prefetch_count` 与 `#lim.volume` 也一起变。`#lim.volume` 数的是这条**信道**上「已投出但未确认」的条数，不是整个连接的。所以「global qos」这个名字里的 global 指的是「本信道所有消费者共享同一个 prefetch 额度」，而不是「整个连接共享」——它靠 `rabbit_amqqueue:activate_limit_all/2` 把同一个信道上的多条 classic 队列的限流器都指到**本信道的** limiter pid 上，而不是把多个信道合到一个 limiter 里。

### 第十四步：tx 模式把 confirm 的结算推迟到最后

`tx.select` 只做一件事：`tx = new_tx()`，而 `new_tx()` 是 `{?QUEUE:new(), []}`——一个空的发布队列加一个空的确认列表（`Msgs, Acks`）。它有两个互斥守卫：`confirm_enabled = true` 时报 `precondition_failed`「cannot switch from confirm to tx mode」。

`tx.commit` 的主体是两步：

```erlang
State1 = ?QUEUE:fold(fun deliver_to_queues/2, State, Deliveries),
...
State3 = handle_queue_actions(Actions2, State2),
{noreply, maybe_complete_tx(State3#ch{tx = committing})},
```

先把攒下的每一条发布真的投给队列（`deliver_to_queues/2` 正好是二元函数，可以直接当 fold 的回调），再按从旧到新的顺序 settle 所有 ack/nack。然后把 `tx` 置成 `committing`，交给 `maybe_complete_tx/1`。

`maybe_complete_tx/1` 是「什么时候回 `tx.commit_ok`」的判定：`tx = {_, _}`（还有活没干完）时什么都不做；`tx = committing` 且 `unconfirmed` 非空时也什么都不做——**必须等所有目标队列都确认了才回**；`unconfirmed` 空了才 `complete_tx/1` 发 `tx.commit_ok` 并把 `tx` 复位成 `new_tx()`。

这就是为什么第 8 行那个守卫存在：`tx = committing` 期间如果客户端又发了个方法，它没法安全地插进这条正在收尾的事务里，只能报错。

`tx.rollback` 更简单也更粗暴：把 `Acks` 里所有 tag 对应的消息**塞回** `unacked_message_q`（`?QUEUE:from_list(lists:usort(AcksL ++ ?QUEUE:to_list(UAMQ)))`），`tx` 复位，回 `tx.rollback_ok`。注意它用的是 `usort` 合并——同一个 tag 不会重复出现，但顺序被打乱了。回滚后的 `unacked_message_q` 不再严格按 `delivery_tag` 递增，而 `collect_acks/3` 假设的正是递增序。这是一个真实的、被 `usort` 掩盖的宽松假设：只要客户端回滚后按老 tag 重新 ack，`collect_acks/3` 会因为扫描顺序不对而报「unknown delivery tag」。实践里很少触发，因为回滚的典型用法是「重新投递后重消费」。

### 第十五步：terminate 的清理顺序与「未确认账本不为空」

`terminate/2` 被 `try ... catch` 整个包住，任何一步失败都只记一条 warning「Channel ~tp termination cleanup failed with reason: ~tp」，不阻断后面的清理。顺序是：

1. `rabbit_queue_type:close(QueueCtxs)`：让每种队列类型释放自己的上下文。
2. `notify_queues(State)`：通知所有 classic 消费者队列「我没了」。注意它在 `state = closing` 时直接 `{ok, State}` 返回——已经通知过了就别通知两次。
3. `pg:leave/3`：从 `pg_scope_amqp091_channel` 组里退出。
4. `emit_stats/1`：补一次统计。
5. `[delete_stats(Tag) || {Tag, _} <- get()]`：把 `?INCR_STATS` 宏在进程字典里留下的键全删掉，否则核心指标会残留。
6. `maybe_decrease_global_publishers/1`：与 `maybe_increase_global_publishers/1` 配对。
7. 消费者计数、`channel_closed` 事件。
8. 最后检查 `rabbit_confirms:size(unconfirmed)`：不为 0 就记一条 warning「Channel is stopping with ~b pending publisher confirms」。

第 8 步这条 warning 是本模块最诚实的自白：信道被关掉时，账本里可能还压着没被任何队列确认的发布。这些消息的最终命运（被队列收下还是随队列一起消失）在信道这一层已经不可知了。它不试图「补发一批 nack」，因为这时候已经没法判断每一条到底落没落地——记一条 warning 让人知道有这回事，比造一批可能骗人的 nack 更负责。

## 一次操作里数据怎么变

拿已经 `channel.open` 成功（`state = running`）、开了 `confirm.select`（`confirm_enabled = true`）、prefetch 为 10 的信道，发一条 `basic.publish` 到 topic exchange，路由到 2 个队列，两个队列先后确认。看 `#ch` 里几个字段的变化。

| 步 | 事件 | `publish_seqno` | `unconfirmed` | `confirmed` | 其他 |
|---|---|---|---|---|---|
| 0 | 初始 | 1 | 空 | `[]` | `next_tag = 1`，`tx = none` |
| 1 | `basic.publish` 方法帧到达 | 1 | 空 | `[]` | reader 侧 assembler 记账，信道还没收到 |
| 2 | 三帧拼完，`do_flow` 投递 | 1 | 空 | `[]` | `credit_flow:send` 已扣一条信用 |
| 3 | `handle_cast({method,...})` 取值 | 1 | 空 | `[]` | `credit_flow:ack(Reader)` 还信用 |
| 4 | `DoConfirm = true`，`SeqNo = 1` | **2** | 空 | `[]` | 序号已发出，还没登记账本 |
| 5 | `route` 得 2 个队列 | 2 | `#{1 => {XName, #{Q1 => ok, Q2 => ok}}}` | `[]` | `insert/4`，`smallest = 1` |
| 6 | Q1 确认 | 2 | `#{1 => {XName, #{Q2 => ok}}}` | `[]` | 内层删 Q1，外层留 |
| 7 | 第一步的 `next_state` 结算 | 2 | 同上 | `[]` | `confirmed` 空 → 不发包 |
| 8 | Q2 确认 | 2 | **空** | `[{1, XName}]` | `map_size(QS) == 1` → 删外层，`smallest = undefined` |
| 9 | 结算 | 2 | 空 | `[]` | `is_empty(UC)` 为真 → 切点 = 2，发一条 `ack{1, multiple=false}` |

七点值得留意。

**第一，第 4 步与第 5 步之间有一个「半登记」窗口。** `publish_seqno` 已经加一，但账本里还没有这条。如果这时进程崩溃，客户端既收不到 ack 也收不到 nack。这个窗口内没有任何代码能观测到它（同一进程内顺序执行），但它解释了「为什么 `terminate/2` 里要查 `unconfirmed` 是否为空」——那个检查查的是「已有账本项」，抓不到这个窗口。

**第二，第 6 步之后 `smallest` 仍是 1。** `confirm_one/4` 只在「删掉的是 `smallest` 本身」时才重算。第 6 步删的是内层键，外层还在，`smallest` 不动。这是刻意的：重算 `smallest` 要扫 map，而绝大多数确认不会动到最小值。

**第三，第 8 步的 `smallest` 变成 `undefined`。** `next_smallest(_S, U) when map_size(U) == 0 -> undefined` 是第一个子句，账本空时直接返回。`coalesce_and_send/4` 里 `rabbit_confirms:is_empty(UC)` 为真时走的是另一条分支（`lists:last(SMsgSeqNos) + 1`），所以这个 `undefined` 不会被当成整数用。

**第四，第 7 步没有发包，是因为 `confirmed` 是空的。** 这是常见误解的来源：有人以为「队列确认了就马上给客户端发 ack」。实际是「队列确认 → 记进 `#ch.confirmed` → 本次方法处理结束 → `next_state` 结算时发」。第 6 步那次确认发生在 `handle_queue_actions` 里，它自己**不**结算，所以第 7 步的 `next_state` 是那次结算点；只是 `confirmed` 此时为空，发了等于没发。

**第五，第 9 步只发了一条 `multiple=false`。** 因为只有一条。如果 Q1 与 Q2 几乎同时确认了一批序号，第 9 步可能发出一条 `multiple=true` 加若干条 `multiple=false`——切点就是 `smallest`。

**第六，全程 `next_tag` 没变。** 这是发布方向，不涉及投递。`next_tag` 只在 `record_sent/6` 里动。

**第七，`tx = none` 贯穿全程。** 如果这条信道开的是事务而不是 confirm，第 4 步**照样**加 `publish_seqno`——因为 `DoConfirm = Tx =/= none orelse ConfirmEnabled`，事务模式下这个表达式也是真。差别在后面：`send_confirms_and_nacks/1` 的第一个子句要求 `tx = none`，事务模式下落到第三个子句，改走 `maybe_complete_tx/1`，只有 `tx.commit` 收尾完才真正对外发确认。

### 为什么消费者 tag 与发布序号能共存

开篇那个「三套计数器」的问题在这里有了完整答案：`next_tag` 与 `publish_seqno` 分处两个不同的字段、被两组不同的方法递增、并且**在同一条信道上同时活跃**。一个客户端如果既 `basic.consume` 又 `basic.publish`（confirm 模式），它会同时收到两种 `delivery_tag`：`basic.deliver` 里的是 `1, 2, 3...`（`next_tag` 序列），`basic.ack` 里的是 `1, 2, 3...`（`publish_seqno` 序列）。两个序列都从 1 开始，都连续，但**毫不相干**。客户端库必须按方法类型分开记账，混在一起就会把「我确认了第 3 条投递」错当成「服务端确认了我的第 3 条发布」。

<figure class="wiki-viz" data-viz="rabbitmq-channel-close" data-kind="sequence-diagram" data-title="关一次信道的三步握手：客户端、信道进程、reader、writer 四个参与者，以及「reader 先忘记信道号」这个顺序为什么是支点"></figure>

### 为什么关闭要走三步

再看一遍三步的时序，这次关注「谁先忘记谁」：

1. 客户端发 `channel.close` → 信道进程 `notify_queues`（state → closing）→ 给 reader 发 `{channel_closing, self()}`。
2. reader 收到 → `ready_for_close(ChPid)`（cast 给信道）→ `channel_cleanup(ChPid, State)`（删字典记录、`credit_flow:peer_down`、`channel_count` 减一）→ `maybe_close`。
3. 信道进程收到 `ready_for_close` → `send_command_sync_timeout(WriterPid, #'channel.close_ok'{}, 5000)` → `{stop, normal, State}`。

第 2 步的 `channel_cleanup` 在第 3 步的 `close_ok` **之前**完成，这是整个设计的支点。反过来说，如果让信道进程自己先发 `close_ok` 再退出，那么在「`close_ok` 已发出」与「reader 收到进程退出」之间，客户端的新 `channel.open` 会被投给旧进程。旧进程此时状态是 `closing`，第 6 行会静默吞掉这个 `channel.open`——客户端永远等不到 `open_ok`，只能等超时。

## 关键取舍

### 取舍一：一个信道一个进程，不做「连接内多路复用单进程」

代价是进程数与信道数线性相关。一条连接开 1000 个信道就是 1000 个 `rabbit_channel` 加 1000 个 `rabbit_limiter` 加 1000 个 `rabbit_writer`，每个至少带着 `unacked_message_q`、`consumer_mapping`、`queue_states` 三份可能不小的结构。`?HIBERNATE_AFTER`（6 秒）与 hibernate 只能压 heap，不能消灭进程。此外每个信道都有自己的 limiter 进程，`basic.qos`、`can_send`、`ack` 三类调用都要跨进程走 `gen_server:call` 或 `cast`，一条连接上信道越多，这类跨进程往返越多。

换成「一个连接进程处理所有信道」会怎样：进程数降到 1，但所有信道的状态要挤在一张 map 里，一次 `basic.ack` 的 `delivery_tag` 要连带信道号一起查；更致命的是**没有失败隔离**——信道 3 的一个 bug 会带走整条连接上所有信道。**用「N 个轻量进程 + 每信道一套 limiter/writer」换掉「单进程多路复用」，代价是进程开销与跨进程调用，收益是崩溃隔离与独立 GC**。Erlang 进程的创建成本让这个交易在 1000 信道量级上依然划算。

### 取舍二：confirm 账本用两层 map，不做单一序号计数器

代价是内存与 CPU 都和「未确认条数 × 目标队列数」成正比。一条消息路由到 10 个队列，内层就多 10 个键；`confirm/3` 每次要动内层 map，`next_smallest/2` 最坏要线性试探。

换成「只记一个最大已确认序号」会怎样：内存降到 O(1)，但只能支持「所有队列都按序确认」这一种情况。真实场景里队列会乱序确认（一个队列慢、一个队列快），只记最大值会让慢队列的确认被误当成已完成，客户端拿到假 ack。**用「每条未确认消息一份内层 map」换掉「一个整数计数器」，代价是内存，收益是「多队列确认必须全部到齐」这个语义能被精确表达**。而这个语义正是 publisher confirm 的价值所在。

### 取舍三：noreply 统一结算，不在每个方法里发包

代价是「什么时候发 confirm」这件事变得隐晦。读 `handle_queue_actions/2` 的人看不到任何发送代码，必须知道「所有 `{noreply, ...}` 都过 `next_state/1`」才能理解 confirm 在哪发。`confirm/3` 里那句 `%% NB: don't call noreply/1 since we don't want to send confirms` 就是给这种隐晦打的补丁。

换成「每个方法自己决定何时发」会怎样：代码局部更直白，但合并发送就做不到了——`handle_queue_actions` 一次处理 20 条 `{settled, ...}`，逐条发就是 20 个 `basic.ack` 帧，而统一结算能合并成 1 到 2 个。**用「发送时机集中在 `next_state/1`」换掉「每处自发」，代价是可读性，收益是帧数与 syscall 数的量级下降**。在高吞吐场景里，这个量级差就是吞吐差。

### 取舍四：关闭信道绕 reader 一圈，不做「信道自答」

代价是一次关信道多两次消息传递（`channel_closing` 上行、`ready_for_close` 下行），以及一个必须靠 `send_command_sync_timeout` 兜底的超时（5000 毫秒）。如果 reader 恰好卡在别的地方，`close_ok` 会被推迟，客户端看到的是「关信道很慢」。

换成「信道进程直接发 `close_ok` 然后 stop」会怎样：少两次消息，代码少 15 行。但正如前面推过的，那会打开一个「新 `channel.open` 被投给将死进程」的窗口，而这个窗口的失败现象是「客户端偶发地开不了信道，只能超时重连」——一种极难复现的线上问题。**用「多一次往返 + 一个超时兜底」换掉「一个只在压力下出现的丢帧窗口」，这是典型的「用确定的复杂度换不确定的故障」**。

## 边界与常见误解

**误解一：以为 `#conf.state` 有四个取值，`flow` 是其中之一。** 实际只写三个：`starting`、`running`、`closing`。`#conf` 里那行 `%% starting | running | flow | closing` 注释里的 `flow` 是**读时视图**——`i(state, #ch{cfg = #conf{state = running}})` 会返回 `credit_flow:state()` 的结果，后者可能是 `flow`。没有任何 `handle_method/3` 子句匹配 `flow`，所以「进入 flow 后哪些方法合法」这个问题不成立：信用阻塞不影响方法受理，只影响 reader 是否继续读 socket。

**误解二：以为 `channel.flow{active=false}` 会暂停信道。** 实际是 `not_implemented`，直接抛协议错误。`channel.flow{active=true}` 只回 `flow_ok`。AMQP 0-9-1 规范里的信道级暂停在这个实现里没有兑现，真正的背压是 `credit_flow`（进程间信用）与 `rabbit_limiter`（prefetch 计数）两条独立机制。一个客户端指望用 `channel.flow` 做限流，会发现它根本走不通。

**误解三：以为一条连接上所有信道共享一个 `rabbit_limiter` 进程。** 实际是**每信道一个**：`rabbit_channel_sup:child_specs/1` 里 `limiter` 与 `writer`、`channel` 三个子进程同属一个 `one_for_all` 监督树，`rabbit_channel_sup_sup:start_channel` 每建一个信道就 `supervisor:start_link` 一棵新树。`rabbit_limiter:new/1` 里那次 `gen_server:call(Pid, {new, self()}, infinity)` 的注释「确保最多被调用一次」是给这个「一进程一手柄」模型加护栏——`handle_call({new, ChPid}, ...)` 只在 `ch_pid = undefined` 时接住。

**误解四：以为 `delivery_tag` 在一条信道上只有一个序列。** 实际有两个方向相反的序列：`next_tag` 数「投给客户端的消息」，`publish_seqno` 数「客户端投进来的消息」，两者都从 1 开始、都叫 `delivery_tag`。客户端在同一条信道上既消费又发布（confirm 模式）时，必须按方法类型分开记账。

**误解五：以为 `basic.ack{multiple=true}` 的 `delivery_tag` 可以随便填。** 实际它必须**精确命中** `unacked_message_q` 里的某一条，否则 `collect_acks/3` 抛 `precondition_failed`「unknown delivery tag」并关掉信道。唯一的例外是 `delivery_tag = 0` 且 `multiple = true`——规范规定这是「确认全部」，代码里有专门一个子句处理它。

**误解六：以为事务模式（`tx.select`）与 confirm 模式可以自由切换。** 实际双向都禁止：`confirm_enabled = true` 时 `tx.select` 报「cannot switch from confirm to tx mode」；`tx = {_, _}` 时 `confirm.select` 报「cannot switch from tx to confirm mode」。而且 `tx.commit` 处理期间（`tx = committing` 或 `failed`）任意方法都会被拒，报「unexpected command while processing 'tx.commit'」。

**误解七：以为信道关闭时会把未确认的发布补发一批 nack。** 实际不会。`terminate/2` 只检查 `rabbit_confirms:size(unconfirmed)`，不为 0 就记一条 warning「Channel is stopping with ~b pending publisher confirms」。这些发布的最终命运在信道这一层已经不可知，造一批可能骗人的 nack 比留一条 warning 更危险。

**误解八：以为 `starting` 状态下发 `channel.close` 会被礼貌处理。** 实际报 `channel_error`「expected 'channel.open'」。`handle_method/3` 第 3 行是一个通配子句，把 `starting` 状态下除 `channel.open` 外的**所有**方法都判成错误，包括关闭方法。规范对 `starting` 的定义就是「唯一合法方法是 `channel.open`」。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `deps/rabbit/src/rabbit_channel.erl` | `init` | 22 字段 `#ch{}` 的构造，limiter 三分支、queue_states 初值、tick 定时器 |
| `deps/rabbit/src/rabbit_channel.erl` | `handle_cast` | `{method, ...}` 三道预处理（信用回执、回复积压、两个改写钩子）与异常分派 |
| `deps/rabbit/src/rabbit_channel.erl` | `handle_method` | 48 个 arity-3 子句，最前 11 个构成状态机骨架 |
| `deps/rabbit/src/rabbit_channel.erl` | `next_state` | 唯一的 confirm/nack 结算点：`not_coalescing` + `send_confirms_and_nacks` + `ensure_timers` |
| `deps/rabbit/src/rabbit_channel.erl` | `handle_exception` | `map_exception` 判定信道级还是连接级，`{0, _}` 走 `channel_exit` |
| `deps/rabbit/src/rabbit_channel.erl` | `handle_queue_actions` | 七类 action 的 fold（含兜底），`settled`/`rejected`/`released`/`deliver`/`queue_down`/`block`/`unblock` 各自落地 |
| `deps/rabbit/src/rabbit_channel.erl` | `record_sent` | 分配 `next_tag`、写入 `#pending_ack{}`（含当前无读取点的 `delivered_at`） |
| `deps/rabbit/src/rabbit_channel.erl` | `collect_acks` | `multiple` 语义、`tag = 0` 全确认、未知 tag 报 `precondition_failed` |
| `deps/rabbit/src/rabbit_confirms.erl` | `init` | 空账本 `#rabbit_confirms{smallest = undefined, unconfirmed = #{}}` |
| `deps/rabbit/src/rabbit_confirms.erl` | `insert` | 外层键首次出现时设 `smallest`，之后不动 |
| `deps/rabbit/src/rabbit_confirms.erl` | `confirm` | 内层删键，`map_size == 1` 时删外层并重算 `smallest` |
| `deps/rabbit/src/rabbit_confirms.erl` | `reject` | 直接删外层键，同样按需重算 |
| `deps/rabbit/src/rabbit_confirms.erl` | `smallest` | 批量 ack 的切点来源 |
| `deps/rabbit/src/rabbit_confirms.erl` | `next_smallest` | 从旧值逐个 +1 试探的实现与它的最坏情况 |
| `deps/rabbit/src/rabbit_queue_type.erl` | `init` | 空 `#STATE{ctxs = #{}}`，按队列名索引类型上下文 |
| `deps/rabbit/src/rabbit_queue_type.erl` | `deliver` | 统一投递接口，返回 `{ok, QueueStates, Actions}` |
| `deps/rabbit/src/rabbit_queue_type.erl` | `settle` | `complete`/`requeue`/`discard`/`modify` 四种 op |
| `deps/rabbit/src/rabbit_queue_type.erl` | `handle_event` | 队列事件入口，跨队列过错时防御性返回 `undefined` 分支 |
| `deps/rabbit/src/rabbit_queue_type.erl` | `handle_down` | 队列进程 DOWN 的转译，`eol` 与 `ok` 两条路 |
| `deps/rabbit/src/rabbit_limiter.erl` | `new` | 每信道一个 `#lstate` 手柄，`gen_server:call` 保证只调一次 |
| `deps/rabbit/src/rabbit_limiter.erl` | `limit_prefetch` | `#lim.prefetch_count` 与 `ch_pid` 的写入 |
| `deps/rabbit/src/rabbit_limiter.erl` | `unlimit_prefetch` | `basic.qos{global=false}` 的前置动作 |
| `deps/rabbit/src/rabbit_limiter.erl` | `ack` | 按确认条数恢复被挡队列，`resume` 顺序随机化 |
| `deps/rabbit/src/rabbit_limiter.erl` | `can_send` | 队列侧问「还能不能投」，决定是否登记 `Notify` |
| `deps/rabbit/src/rabbit_limiter.erl` | `resume` | 被限队列的唤醒入口 |
| `deps/rabbit_common/src/rabbit_channel_common.erl` | `do` | 无内容方法的投递，`Flow = noflow` |
| `deps/rabbit_common/src/rabbit_channel_common.erl` | `do_flow` | 带内容方法的投递，先 `credit_flow:send` 再 cast，`Flow = flow` |
| `deps/rabbit_common/src/rabbit_channel_common.erl` | `ready_for_close` | 关闭三步握手的第二步：`gen_server:cast(Pid, ready_for_close)` |
| `deps/rabbit/src/rabbit_reader.erl` | `handle_other` | `{channel_closing, ChPid}` 分支：先 `ready_for_close` 再 `channel_cleanup` |
| `deps/rabbit/src/rabbit_reader.erl` | `channel_cleanup` | 删进程字典两条记录、`credit_flow:peer_down`、`channel_count` 减一 |

## 参考

- [AMQP 0-9-1 规范（RabbitMQ 整理版）](https://www.rabbitmq.com/amqp-0-9-1-reference)：`channel.open`/`channel.close`/`channel.flow` 的状态约束、`basic.qos` 的 `global` 与 `prefetch_size` 语义、`basic.ack` 的 `multiple` 与「tag 0 表示全部」规则。
- [RabbitMQ publisher confirms 文档](https://www.rabbitmq.com/docs/confirms)：confirm 模式的序号机制、`multiple=true` 的批量确认语义、以及「路由不到的消息仍会被确认」这条行为说明。
- [RabbitMQ consumer prefetch 文档](https://www.rabbitmq.com/docs/consumer-prefetch)：`basic.qos` 的 per-consumer 与 per-channel 两种作用范围，以及为什么 `global` 在 4.x 里被标为废弃特性。
- [RabbitMQ channels 文档](https://www.rabbitmq.com/docs/channels)：信道是连接内的多路复用单元、每个信道独立的 `delivery_tag` 命名空间、以及信道级错误与连接级错误的区别。
- [Erlang/OTP gen_server 文档](https://www.erlang.org/doc/man/gen_server.html)：`{noreply, State, Timeout}` 的 `timeout` 消息语义、`hibernate` 的内存效果、以及 legacy timeout 与 `erlang:start_timer` 的区别（本页 coalescing 依赖前者）。

## 与主核 / AI 的关系

主核（`engine/db/`）没有网络层，也没有「一条连接上开多个逻辑通道」这个概念——它的并发单元是会话/事务，不是协议信道。但这一页讲的四件事对任何要在主核上叠一层协议入口的人都有直接参考价值。

1. **多路复用单元必须是独立进程，不能是连接进程里的一张表。** rabbit 把每条信道做成 `gen_server`，代价是进程数线性增长，收益是崩溃隔离与独立 GC。主核如果要接多客户端，把「每个会话一个进程」写死比事后加隔离容易得多。
2. **序号账本要能表达「一条消息欠多个下游」这个偏序。** `rabbit_confirms` 的两层 map 是一个极简的向量时钟：外层是发布序号，内层是「还欠谁」。任何「一写多副本、全部到齐才算成功」的场景（quorum 写入、多索引写入）都能直接套这个形状。
3. **状态机写成模式匹配的顺序，而不是一堆 if。** `handle_method/3` 最前 11 个子句就是 `starting → running → closing` 的完整定义，每个子句的 `when` 就是「这条边在什么状态合法」。这种写法的可读性来自「从上往下读」，可维护性来自「加一条边就在正确的位置插一个子句」。
4. **关闭流程的顺序要显式设计，而不是靠「反正会退出」。** 三步握手的全部价值在于把「谁先忘记谁」钉死。主核里任何有「id 回收」的路径（事务 id、页 id、会话 id）都该问同样的问题：回收发生在旧持有者闭眼之前还是之后？
