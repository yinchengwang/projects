---
project: risingwave
feature: actor-context-vnode-count
title: ActorContext 的创建与 vnode_count 解析
page_type: feature
schema_version: 2
refs:
  - path: src/stream/src/executor/actor.rs
    symbols: [ActorContext, create, vnode_count, VNODE_COUNT, for_test]
  - path: src/stream/src/task/actor_manager.rs
    symbols: [actor_vnode_bitmap, create_actor, ExecutorParams]
  - path: src/stream/src/task/stream_manager.rs
    symbols: [ActorEvalErrorReport, LocalStreamManager]
  - path: proto/stream_service.proto
    symbols: [BuildActorInfo]
  - path: src/common/src/bitmap.rs
    symbols: [Bitmap, PbBuffer, num_bits]
  - path: src/common/src/hash/consistent_hash/vnode.rs
    symbols: [VirtualNode, COUNT_FOR_COMPAT, to_vnode]
---

# ActorContext 的创建与 vnode_count 解析

## 先讲个场景

你在排查一条流式作业的重复输出。作业是 `SELECT user_id, count(*) FROM clicks GROUP BY user_id`，集群三个 compute node，`user_id` 上有分布键。聚合算子被切成 6 个 actor，每个 node 上跑两个。现象是：某一个 `user_id` 的计数被拆成了两份，两份分别落在两个不同 actor 的状态表里，加起来才等于真实值。

你会先去翻状态表的 key。每行 key 的前缀里都有一个两字节的整数，同一个 `user_id` 在两个 actor 上读到的这个整数**不一样**：一个是 `0x2f`，另一个是 `0x8f`。但按哈希分片的道理，同一个 key 应该只属于一个分片，另一个分片根本不该有它。

继续翻下去会发现两件事。第一，那个两字节整数叫 vnode，是「虚拟节点」编号，它不是一个固定值，而是 `hash(key) % vnode_count` 算出来的——**同一个 key，`vnode_count` 不同，算出来的 vnode 就不同**。第二，两个 actor 拿到的 `vnode_count` 竟然不一样：一个按 384 算，一个按 256 算。同一个 fragment 里的两个 actor，对「这个世界一共有多少个 vnode」这件事有不同看法，于是同一个 key 被算进了两个不同的格子，各自落进自己的状态表，谁也看不见谁。

那么这个 `vnode_count` 是谁发给 actor 的？它凭什么有时是 256、有时是 384？如果 actor 是单例（只有一个，不做哈希分片），它又该是多少？还有最要命的一问：一个 actor 手里明明只负责 128 个 vnode，为什么它的 `vnode_count` 可能是 256？

答案全在 `ActorContext::create` 这一个函数里，准确说是其中一行：

```rust
vnode_count: (stream_actor.vnode_bitmap.as_ref())
    // An unset `vnode_bitmap` means the actor is a singleton,
    // where only `SINGLETON_VNODE` is set.
    .map_or(1, |b| Bitmap::from(b).len()),
```

这一行只做两件事：**没有位图就给 1，有位图就取位图的长度**。但这两件事各自都藏着一个容易读错的地方，而读错的后果就是上面那种「同一个 key 被切成两份」的线上事故。这一页要讲的就是：上下文是在什么时刻、由谁、用什么材料造出来的；`vnode_count` 这个数到底表示「总共有多少格」还是「我负责多少格」；以及为什么它必须在 actor 启动的那一刻就定下来，之后再也不能变。

## 一句话职责

`ActorContext::create` 在 actor 被拉起时（meta 通过 barrier 下发 `BuildActorInfo` 之后、executor 树构建之前）把七份材料拼成一个 `Arc<ActorContext>`：`actor_id` 与 `fragment_id` 定位「我是谁、我在图的哪一块」，`vnode_count` 从 `vnode_bitmap` 的**位图长度**解析出来（无位图则记 1，代表单例），另加视图定义、上游 actor 表、初始 dispatcher 数、订阅者集合、时区、配置、指标与内存水位，供这个 actor 里的**所有算子共享只读**。

## 机制是什么

### 它解决什么

三个具体问题，每一个都能在 `create` 的函数体里指到对应的那几行：

1. **让「一条数据该去哪个 actor」有一个所有 actor 都同意答案。** 哈希分片的本体是 `hash(key) % vnode_count`。这个式子要成立，前提是同一个 fragment 里每个 actor 算出的 `vnode_count` 必须完全相同。如果让每个 actor 各自按「我负责多少个 vnode」去算，那么一个负责 128 格、一个负责 64 格的 fragment 会把同一个 key 映射到不同的格子里，聚合结果必然被切碎。`create` 的做法是把「总格数」这一个数钉进上下文，谁都不许自己猜。

2. **给「单例 actor」一个不需要分支的表示。** 广播型算子、source、sink 这类不做哈希分片的 actor，`vnode_bitmap` 在 proto 里就是 `None`。如果下游每处都写 `if let Some(bitmap)` 判断，那么 executor 树、状态表、表达式层全都要长出两条路径。`create` 用 `map_or(1, ...)` 把 `None` 折叠成 `1`，于是单例和非单例在上下文里长得一模一样：都是一个非零的 `usize`。配合 `actor_vnode_bitmap` 返回的「长度 1、只置位第 0 位」的位图，单例 actor 的 vnode 恒等于 `SINGLETON_VNODE`（也就是 0 号虚拟节点），字面上完全自洽。

3. **把「共享」这件事做成一次分配。** 一个 actor 里的算子可能几十个（`create_nodes` 会递归建出整棵树），每个算子都要读 `fragment_id`、读配置、读时区、上报内存。如果这些字段各存一份，改一处就得改几十处。`ActorContextRef` 就是 `Arc<ActorContext>`，`create` 返回一次，之后 `ExecutorParams.actor_context`、`Actor.actor_context`、`ActorEvalErrorReport.actor_context` 全是这一个 `Arc` 的克隆（引用计数加一，不是深拷贝）。

### 它不解决什么

四条边界，都是读代码时最容易高估它的地方：

- **不校验 `vnode_count` 的合法性。** `map_or(1, ...)` 只处理了 `None`。如果一个 `Some` 的位图解码出来的长度是 0（比如一个只有长度字节、没有任何数据字节的畸形 `Buffer`），`create` 会老老实实返回 `vnode_count = 0`，一句话都不说。真正会炸的地方在下游：`to_vnode` 里是 `self.value() % vnode_count as u64`，除零直接 panic。也就是说这个校验的空档被推迟到了「第一条数据进来」的时刻，而不是「actor 启动」的时刻。
- **不在运行时更新。** `vnode_count` 是 `usize`，不是 `AtomicUsize`，也没有 setter。上下文里另一个字段的注释把这条纪律写得很直白：`initial_dispatch_num` 是「actor 创建时的 dispatcher 数量，运行时新增下游时不会更新」。`vnode_count` 同理——扩缩容时 meta 会重新算 `vnode_bitmap` 并通过 `Mutation::Update` 下发给状态表和 executor，但 `ActorContext.vnode_count` 不会被改写。这是有意的：一个 fragment 的总 vnode 数一旦定了，就该跟着作业走，不该跟着某次 reschedule 走。
- **不负责位图的语义。** 上下文只知道「这张位图有 N 位」，不知道「哪些位是 1 表示我负责」。后者由 executor 层自己从 `ExecutorParams.vnode_bitmap` 拿，`Bitmap::iter_vnodes()` 才是有语义的那个入口。把上下文里的 `vnode_count` 当成「我负责的 vnode 列表」是这一页要重点拆掉的误解。
- **不解析 fragment 结构与上游拓扑。** `fragment_upstreams` 是原样克隆一份 `HashMap<FragmentId, UpstreamActors>`，`create` 不检查上游 fragment 是否存在、不检查 dispatcher 和上游 actor 数是否对得上。这些都是 meta 侧 `ActorGraphBuilder` 的职责，compute node 只负责照单执行。

### 上下游是谁

- **上游**：`PartialGraphState::transform_to_issued`。meta 把 barrier 塞进 `InjectBarrierRequest`，其中的 `actors_to_build` 是按 fragment 分组的：`FragmentBuildActorInfo` 里有 `fragment_id`、`node` 和一串 `BuildActorInfo`。`transform_to_issued` 把它展平成 `(node, fragment_id, actor)` 三元组，再调 `spawn_actor`，`spawn_actor` 里才调 `create_actor`，`create_actor` 里才调 `ActorContext::create`。**注意 `fragment_id` 是在这一层作为参数传进去的，不在 `BuildActorInfo` 里**——因为一个 fragment 下的所有 actor 共享同一个 `fragment_id`，把它放进每个 actor 的消息体是纯冗余。
- **下游**：`create_actor` 拿到上下文后做两件事。第一，用 `actor_vnode_bitmap(&actor)` 把 `Option<Buffer>` 变成一张真位图（`None` 就返回 `Bitmap::singleton()`），传给 `create_nodes`，让 executor 树和状态表知道「我负责哪些格」。第二，把上下文塞进 `ExecutorParams` 和 `Actor::new`。所以 `vnode_count`（总格数）和 `vnode_bitmap`（我负责的格）是在同一个函数里分两路下发的：**一个进上下文，一个进参数**，这条分叉是理解整页的关键。
- **邻居**：`Actor::run` 是 `vnode_count` 的第一个真实消费者。它在启动时把这个数从上下文里取出来，用 `VNODE_COUNT::scope(vnode_count, run)` 包住整个 actor 的 future，于是 actor 里任何一次 `vnode(...)` 表达式求值都能通过 task-local 读到它。`LocalBarrierManager` 不在这里——它是 `Actor` 的字段，不是 `ActorContext` 的字段。

<figure class="wiki-viz" data-viz="rw-actor-context-fields" data-kind="struct-layout" data-title="BuildActorInfo 的字段怎么投影成 ActorContext 的 15 个字段：vnode_count 不是搬运而是从位图长度算出来的"></figure>

## 数据结构长什么样

### BuildActorInfo：七个字段的消息体

`create` 的唯一输入是 `&BuildActorInfo`，它是 `InjectBarrierRequest` 里的嵌套 message。字段编号就是 proto 里的顺序，这里按语义重排成一张表：

| 字段 | 类型 | proto 编号 | 在 `create` 里的去向 |
|---|---|---|---|
| `actor_id` | `uint32` | 1 | `ctx.id`，直接搬 |
| `fragment_upstreams` | `map<uint32, UpstreamActors>` | 2 | `ctx.initial_upstream_actors`，整份克隆 |
| `dispatchers` | `repeated Dispatcher` | 3 | 只取 `.len()` 当 `ctx.initial_dispatch_num`，消息本身丢掉 |
| `vnode_bitmap` | `common.Buffer` | 4 | 解码成 `Bitmap` 后取 `.len()` 当 `ctx.vnode_count` |
| `mview_definition` | `string` | 5 | `ctx.mview_definition`，整份克隆 |
| `expr_context` | `plan_common.ExprContext` | 6 | 只取 `time_zone`，解析成 `Tz` |
| `initial_subscriber_ids` | `repeated uint32` | 7 | 收成 `HashSet<SubscriberId>` |
| `config_override` | `string` | 9 | **不在这里用**，`create` 之前已被 `get_overridden_config` 解析成 `Arc<StreamingConfig>` 传进来 |

两条值得单独说。第一，`dispatchers` 是「用完就扔」：上下文只记下**当时有几个**，不记是谁。原因写在同一份结构体的注释里——运行时会新增下游，记下来也会过期。第二，`config_override` 的编号是 9 而不是 8，说明这个字段是后来插进去的；它没进 `create` 的输入，是因为「字符串解析成配置」这件事有缓存（`ConfigOverrideCache`，容量 256），必须发生在 `create` 之前、且按作业粒度做一次，不能每个 actor 各解析一遍。

### ActorContext：十五个字段，三种寿命

| 字段 | 类型 | 来自哪里 | 寿命 |
|---|---|---|---|
| `id` | `ActorId` | `BuildActorInfo.actor_id` | 与 actor 同生共死 |
| `fragment_id` | `FragmentId` | **函数参数**，不在消息体里 | 同上 |
| `vnode_count` | `usize` | 位图长度，或 `None` 时的常量 1 | 同上，且永不更新 |
| `mview_definition` | `String` | 消息体，整份克隆 | 同上，只用于日志与 identity |
| `last_mem_val` | `Arc<AtomicUsize>` | 新建，初值 0 | 同上，`store_mem_usage` 写 |
| `cur_mem_val` | `Arc<AtomicUsize>` | 新建，初值 0 | 同上，当前值 |
| `total_mem_val` | `Arc<TrAdder<i64>>` | **函数参数**，全 node 共享 | 比 actor 长，跨 actor |
| `streaming_metrics` | `Arc<StreamingMetrics>` | 函数参数，全 node 共享 | 比 actor 长 |
| `initial_dispatch_num` | `usize` | `dispatchers.len()` | 与 actor 同生共死，不更新 |
| `initial_subscriber_ids` | `HashSet<SubscriberId>` | 消息体，收成集合 | 同上 |
| `initial_upstream_actors` | `HashMap<FragmentId, UpstreamActors>` | 消息体，整份克隆 | 同上 |
| `meta_client` | `Option<MetaClient>` | 函数参数，`None` 仅测试 | 比 actor 长 |
| `config` | `Arc<StreamingConfig>` | 函数参数，可能是 override 后的 | 比 actor 长，按 override 串缓存 |
| `time_zone` | `Tz` | 消息体的 `expr_context.time_zone` | 与 actor 同生共死 |
| `stream_env` | `StreamEnvironment` | 函数参数，clone | 比 actor 长 |

三种寿命对应三种所有权：`Arc<...>` 共享的（指标、总内存、配置、meta client、环境）比 actor 活得久，`Arc<AtomicUsize>` 新建的（当前/上次内存）跟着 actor，纯标量（id、fragment_id、vnode_count、dispatch 数）是拷贝进来的死值。**`vnode_count` 属于第三类**，这一点决定了它不可能被运行时改写——要改就得换一个 `Arc<ActorContext>`，而那是重建 actor，不是 reschedule。

### 位图长什么样：长度与置位数是两个量

`vnode_bitmap` 在 proto 里是 `common.Buffer`，序列化格式是「第一个字节存 `num_bits % 8`，后面是紧凑排布的位」。解码侧的关键三行：

```rust
let last_byte_num_bits = buf.body[0];
let num_bits = ((buf.body.len() - 1) * 8) - ((8 - last_byte_num_bits) % 8) as usize;
Self::from_bytes_with_len(&buf.body[1..], num_bits)
```

以 256 个 vnode、其中 128 个置位为例：`num_bits % 8 == 0`，所以首字节是 0，`(8 - 0) % 8 == 0`，`num_bits = (33 - 1) * 8 = 256`。反算得干净利落。再看 `Bitmap` 结构体本身：

| 字段 | 类型 | 含义 | 256 位、128 置位时的值 |
|---|---|---|---|
| `num_bits` | `usize` | 位图总位数 = 这个 fragment 的总 vnode 数 | 256 |
| `count_ones` | `usize` | 置位个数 = 这个 actor 负责的 vnode 数 | 128 |
| `bits` | `Option<Box<[usize]>>` | 紧凑位；**全 0 或全 1 时必须是 `None`** | `Some(...)` |

`create` 取的是 `len()`，而 `len()` 返回 `num_bits`。**这是全页最容易读错的一处**：`vnode_count` 是「全世界一共多少格」，不是「我占了多少格」。想拿后者要用 `count_ones()`，`state_table` 里那两行日志用的正是 `vnode_bitmap.count_ones()`，所以日志里的 `vnode_count` 和上下文里的 `vnode_count` 常常不是同一个数——同名字段、不同语义，这是本项目里一个真实的命名坑。

`bits` 为 `None` 的优化也值得留意：单例位图是「长度 1、唯一一位是 1」，`count_ones == num_bits`，于是 `bits` 是 `None`，一个字节都不存。所以单例 actor 的位图在内存里是 `num_bits = 1, count_ones = 1, bits = None` 三个字段，`len()` 照样返回 1。

### 三个「1」的来历

单例路径上同时出现三个 1，它们不是同一个东西，读代码时必须分清：

| 写法 | 出处 | 含义 |
|---|---|---|
| `map_or(1, ...)` 的 `1` | `ActorContext::create` | 没有位图时，总 vnode 数记作 1 |
| `Bitmap::singleton()` | `actor_vnode_bitmap` | 长度 1 的位图，只有 0 号位是 1 |
| `Distribution::Singleton => 1` | meta 的 `schedule.rs` | 调度结果里单例 fragment 的 vnode 数为 1 |

三处必须一致，否则「单例 actor 的 `vnode_count` 是 1」这件事就只在 compute 侧成立、在 meta 侧不成立，落盘的表描述里会写出一个和运行时对不上的数。它们能对上的根本原因是 `SINGLETON_VNODE` 就是 `VirtualNode::ZERO`，即 0 号虚拟节点，而长度 1 的位图只有一个格子，正好放下它。

<figure class="wiki-viz" data-viz="rw-vnode-bitmap-cases" data-kind="state-diff" data-title="有 vnode_bitmap 与无 vnode_bitmap 两条路径：256 位取长度得 256，无位图 map_or 给 1；count_ones 才是「我负责多少」"></figure>

## 怎么实现的

### 第一步：时区先解析，失败就退回 UTC

`create` 的第一段不是构造结构体，而是解析时区：

```rust
let time_zone = &stream_actor.expr_context.as_ref().unwrap().time_zone;
let time_zone = match Timestamptz::lookup_time_zone(time_zone) {
    Ok(time_zone) => time_zone,
    Err(err) => { tracing::warn!(...); UTC }
};
```

两个细节。`expr_context.as_ref().unwrap()` 是硬解包：meta 侧构造 `BuildActorInfo` 时确实总是填了 `expr_context`（从作业的 `StreamContext` 转出来），但一旦哪天漏填，这里就是 panic 而不是报错——`create` 返回的是 `ActorContextRef`，没有 `Result`，所以它连报错的通道都没有。而 `lookup_time_zone` 失败只 warn 不失败，因为时区错顶多让 `now()`、`to_char` 这类函数算错，不该让整个 actor 起不来。

### 第二步：`vnode_count` 走 `map_or`，一条表达式两个分支

```rust
vnode_count: (stream_actor.vnode_bitmap.as_ref())
    .map_or(1, |b| Bitmap::from(b).len()),
```

`Some` 分支是「解码 + 取长度」。解码是 `Bitmap::from(&PbBuffer)`，走前面那三行算术；取长度是 `len()`，返回 `num_bits`。`None` 分支是常量 1。**这里没有第三个分支，也没有任何错误处理**：解码畸形 `Buffer` 会不会 panic，取决于 `pb.body` 是否为空（`buf.body[0]` 会越界）或长度是否自相矛盾（`(len-1)*8` 减出一个负数再转 `usize`，在 debug 下溢出、在 release 下变成天文数字）。

### 第三步：七个 `Arc` 与三个原子量的装配

结构体字面量里剩下十三行，可以按「谁出钱」分三组：

- **从消息体搬**：`id`、`mview_definition`、`initial_upstream_actors`（`fragment_upstreams.clone()`）、`initial_subscriber_ids`（`.iter().copied().collect()`）。
- **从函数参数搬**：`fragment_id`、`total_mem_val`、`streaming_metrics`、`meta_client`、`config`、`stream_env`、`time_zone`。
- **就地新建**：`cur_mem_val: Arc::new(0.into())`、`last_mem_val: Arc::new(0.into())`，以及 `initial_dispatch_num: stream_actor.dispatchers.len()`。

「就地新建」这三个是每个 actor 私有的：内存水位要各记各的（`store_mem_usage` 算的是「本次减上次」的差值，再累加到共享的 `total_mem_val`），dispatcher 数是每个 actor 自己的下游条数。`total_mem_val` 反过来是全 node 一份 `TrAdder`，所有 actor 往里加，这样 `MemoryManager` 看到的是总量而不是某个 actor 的量。

### 第四步：`for_test` 是另一条构造路径，不是 `create` 的简化版

测试用的 `for_test_with_config` 不经过 `create`，直接手搓一个结构体。两者的差异是一张「哪些字段可以随便填」的清单：

| 字段 | `create` | `for_test` | 差异的原因 |
|---|---|---|---|
| `fragment_id` | 参数传入 | `0.into()` | 测试里没有 fragment 概念 |
| `vnode_count` | 位图长度或 1 | `VirtualNode::COUNT_FOR_TEST`（256） | 测试要一个「像生产」的哈希空间 |
| `initial_dispatch_num` | `dispatchers.len()` | **1** | 注释写着：设 1 是为了让状态表的 sanity check 生效 |
| `meta_client` | 参数，生产为 `Some` | `None` | 测试不连 meta |
| `time_zone` | 消息体解析，失败退 UTC | `UTC` | 无消息体可解析 |
| `stream_env` | 参数 | `StreamEnvironment::for_test()` | 无真环境 |

`vnode_count` 这一行最值得看：`COUNT_FOR_TEST` 的定义是 `Self::COUNT_FOR_COMPAT`，而 `COUNT_FOR_COMPAT = 1 << 8 = 256`。所以测试里的「默认世界大小」和兼容模式下的默认值是同一个数——生产里新作业的 vnode 数由 meta 的 `Scheduler` 按 `max_parallelism` 决定，只有老作业和单例才落到 256 和 1。

### 第五步：`Actor::run` 把 `vnode_count` 注入 task-local

上下文造好只是「存着」，真正让它生效的是 `Actor::run` 的头四行：

```rust
let fragment_id = self.actor_context.fragment_id;
let vnode_count = self.actor_context.vnode_count;
let config = self.actor_context.config.clone();
```

然后一层层包 future：

```rust
let run = expr_context_scope(expr_context, run);
let run = FRAGMENT_ID::scope(fragment_id, run);
let run = VNODE_COUNT::scope(vnode_count, run);
let run = CONFIG.scope(config, run);
run.await
```

四层 `scope` 对应四个 task-local：时区与严格模式、fragment id、vnode 总数、配置。包装顺序是「外层先包、内层先生效」——`VNODE_COUNT` 在 `FRAGMENT_ID` 里面、`CONFIG` 外面，实际读的时候四者都可见，顺序只影响销毁次序，不影响可见性。

`scope` 的价值在于**表达式层不用改签名**。`vnode(...)` 是一个标量函数，`build` 时它拿不到 actor 上下文；求值时它调 `expr_context::vnode_count()`，那个函数就是 `VNODE_COUNT::try_with(|&x| x)`。如果没有这层 task-local，`compute_chunk(chunk, keys, vnode_count)` 里的 `vnode_count` 就得从 executor 一路当参数传到表达式工厂，链路上每个签名都要加一个 `usize`。

### 第六步：表达式层的兜底顺序是「显式参数优先」

`VnodeExpression` 有两个来源：内部的 `vnode(...)`（`vnode_count: None`）和用户可见的 `rw_vnode(count, ...)`（`vnode_count: Some(n)`）。求值时：

```rust
fn vnode_count(&self) -> Result<usize> {
    if let Some(vnode_count) = self.vnode_count { Ok(vnode_count) }
    else { expr_context::vnode_count() }
}
```

显式的 `Some` 优先，没有才去读 task-local。这条兜底解释了为什么同一个表达式在 batch 模式下会报错：`expr_context::vnode_count()` 的注释写着「流模式下总是返回 Ok，batch 模式下返回 Err」——batch 没有 `VNODE_COUNT` 这层 scope，`try_with` 自然失败。而 `rw_vnode` 的 `Some` 分支在建表达式时就校验过 `1..=VirtualNode::MAX_COUNT`（32768），所以用户传 0 会在建表达式时被拦下，不会走到 `% 0`。

### 第七步：位图另走一路，进的是 `ExecutorParams`

`create_actor` 里紧接着 `create` 的下一行是：

```rust
let vnode_bitmap = actor_vnode_bitmap(&actor);
```

```rust
fn actor_vnode_bitmap(actor: &BuildActorInfo) -> Bitmap {
    actor.vnode_bitmap.as_ref()
        .map_or_else(|| Bitmap::singleton().clone(), Bitmap::from)
}
```

这个函数和 `create` 里那行是**同一份消息、两种解码**：一个取 `len()` 得总格数，一个给出整张位图。`None` 的处理也不同：`create` 给标量 1，这里给 `Bitmap::singleton()`——长度 1、0 号位置位的静态位图（`LazyLock<Arc<Bitmap>>`，全进程一份，clone 只加引用计数）。两者语义等价，但用途不同：上下文要的是「总格数」这个标量，executor 要的是「迭代我负责的格子」这个集合。

这张位图接着被塞进 `ExecutorParams.vnode_bitmap`，然后随 `create_executor` 分发给每一个算子。状态表拿它做前缀扫描（`iter_vnodes()` 逐格查），`ChangeLogExecutor` 拿它和 `actor_context.vnode_count` 一起构造行 ID 生成器（`ChangelogExecutor::new(..., vnode_count, vnodes, ...)`），`DispatchExecutor` 则完全不用它——分片是上游的事，下游只看 `hash_mapping`。

### 第八步：`initial_dispatch_num` 为什么宁可过期也要存

`initial_dispatch_num` 只在一处被认真使用：交换层的 sanity check（`expect_first_barrier_from_aligned_stream` 那条链路上，检查「对齐后收到的上游数是否等于建 actor 时的 dispatcher 数」）。这个检查的目的是尽早发现「meta 以为发了 N 路，compute 只收到 N-1 路」这类不一致。

代价写在注释里：运行时新增下游时它不会更新。所以这个检查只在**第一轮 barrier** 有意义，之后就该失效——这正好是它需要的语义。把「一个会过期的快照」明确命名成 `initial_` 前缀，比叫 `dispatch_num` 再靠注释解释要诚实得多。

<figure class="wiki-viz" data-viz="rw-actor-ownership" data-kind="graph-relate" data-title="Actor 与 ActorContext 的持有关系：上下文带 fragment_id 与 stream_env，LocalBarrierManager 与 ExprContext 在 Actor 上不在上下文里"></figure>

## 一次操作里数据怎么变

拿一次真实的冷启动走完：meta 决定新建一个 fragment，并行度 2，fragment 总 vnode 数 256，于是两个 actor 各拿 128 个 vnode 的位图。下表只跟一个 actor（`actor_id = 1001`）走。

| 步 | 动作 | `vnode_bitmap` | `vnode_count` | `fragment_id` | `initial_dispatch_num` |
|---|---|---|---|---|---|
| 0 | 起点：`ActorGraphBuilder` 排出分布 `Hash(256)` | — | — | — | — |
| 1 | `seal_fragment`：fragment 落 `VnodeCount::set(256)` | — | — | 7 | — |
| 2 | 建 actor：`StreamActor.vnode_bitmap = Some(位图, 长度 256, 128 位置位)` | 256 位 / 128 置位 | — | 7 | — |
| 3 | `to_protobuf`：位图编成 `Buffer`（首字节 `num_bits % 8`） | 同上，序列化 | — | 7 | — |
| 4 | `InjectBarrierRequest.actors_to_build` 带上 `FragmentBuildActorInfo` | `Some(Buffer)` | — | 7（在这一层） | — |
| 5 | `transform_to_issued` 展平成 `(node, fragment_id, actor)` | `Some(Buffer)` | — | 7 | — |
| 6 | `spawn_actor` → `create_actor`，取 `actor_config` | `Some(Buffer)` | — | 7 | — |
| 7 | `ActorContext::create` 解析：`Bitmap::from` + `len()` | `Some(Buffer)` | **256** | 7 | 3 |
| 8 | `actor_vnode_bitmap`：同一份 `Buffer` 解成位图 | 256 位 / 128 置位 | 256 | 7 | 3 |
| 9 | `create_nodes` 递归建 executor，每个算子拿同一张位图 | 同上 | 256 | 7 | 3 |
| 10 | `Actor::new`：上下文 + `expr_context` + `LocalBarrierManager` | 同上 | 256 | 7 | 3 |
| 11 | `Actor::run`：`VNODE_COUNT::scope(256, run)` | 同上 | 256（task-local） | 7 | 3 |
| 12 | 第一条数据进 `vnode(...)` 表达式：`hash % 256` → 0..255 | 同上 | 256 | 7 | 3 |

四点值得留意。

**第一，第 3 步和第 7 步之间隔着一次完整的序列化往返。** meta 侧手里的位图是 `Bitmap`（`num_bits` + `count_ones` + `bits`），落进 proto 只剩「首字节 + 紧凑位」，`num_bits` 要靠在第 7 步反算回来。所以 `vnode_count` 的权威值其实是**编码在首字节里那个 `num_bits % 8` 的余数**加上字节数推出来的，不是谁显式传的一个数。这也是为什么编码时必须保证 `num_bits` 一致——一个 `num_bits` 被写错的位图，解码出来的 `vnode_count` 会跟着错，而 `count_ones` 仍然是对的，很难从现象上看出问题。

**第二，第 7 步和第 8 步解码了同一份 `Buffer` 两次。** 一次在 `create` 里取长度，一次在 `actor_vnode_bitmap` 里取集合。这不是笔误，是接口分层的结果：`create` 只需要一个标量，不该把整张位图塞进上下文（那会让上下文持有 32 字节的位数据，而它只想要一个 `usize`）。代价是位图数据被复制两份，256 位是 32 字节，可以忽略；如果哪天 vnode 数涨到 32768（`MAX_COUNT`），一份位图是 4KB，这个「两份」才开始值得算。

**第三，第 12 步的 `% 256` 用的是 task-local 里的值，不是 `ExecutorParams` 里的位图。** 这一点很容易搞混：算子手里明明有一张位图，为什么不用 `bitmap.len()` 算 vnode？因为 `vnode(...)` 是标量函数，它拿不到位图，只能读 task-local。两者能对上，是因为它们同源（都从第 7、8 步那份 `Buffer` 来）。如果哪天有人给 `ActorContext` 加了个「按位图重新算 `vnode_count`」的 setter，这条同源关系就断了。

**第四，表里没有「reschedule 之后 `vnode_count` 变了」这一行。** 因为不会变。扩缩容会换 `vnode_bitmap`（`Mutation::Update` 里的 `vnode_bitmaps` 映射），会让 actor 重新持有不同的格子，但 `ActorContext.vnode_count` 那个 `usize` 从头到尾是 256。只有「重建 actor」才会重新走一遍 `create`，那时才可能拿到新值——而重建意味着一份新的 `Arc<ActorContext>`，旧的那份被所有旧 executor 一起丢掉。

### 单例 actor 在表里长什么样

把上面那张表的第 2 步换成「`vnode_bitmap = None`」，其余步骤不变，变化只有三处：

- 第 3 步不编码位图，proto 里就是 `None`；
- 第 7 步走 `map_or` 的 `None` 分支，`vnode_count = 1`；
- 第 8 步走 `Bitmap::singleton()`，得到「长度 1、0 号位置位、`bits` 为 `None`」的静态位图。

于是第 12 步的式子变成 `hash % 1`，恒等于 0，而 `SINGLETON_VNODE` 也确实是 0。单例 actor 的全部数据都落在 0 号虚拟节点上，状态表里那个两字节前缀永远是 `0x0000`——这就是「广播型算子不需要按虚拟节点分片」在字节层面的样子。

### 为什么必须在启动时定型，而不是第一次用时再算

一个自然的替代方案是：上下文里不存 `vnode_count`，每次用时从位图算。这样能省掉一个字段，也能避免「上下文和位图不一致」的风险。但代价是：`vnode(...)` 表达式在求值时要能拿到位图——而它只能拿 task-local，task-local 存的是一个值不是一个 `Arc<Bitmap>`。把 `Arc<Bitmap>` 塞进 task-local 会让每层 `scope` 都多一次引用计数操作，而这个值在一次 actor 生命周期里几百万次求值中会被读上百万次。

所以选择是：**在启动时做一次解码，把结果存成一个 `usize`，之后所有求值只读这一个标量**。定型不是目的，把「一次解码」摊到「百万次读取」上才是。

## 关键取舍

### 取舍一：`vnode_count` 从位图长度解析，而不是在 proto 里单独带一个字段

代价是必须完整解码位图才能知道总格数，而解码要读 `body[0]` 和字节长度，任何一处畸形都可能崩。更要紧的是：这个数没有独立来源，所以「位图编码错了」和「vnode_count 错了」是同一个故障，排查时无法交叉验证。

换成「`BuildActorInfo` 里加一个 `uint32 vnode_count`」会怎样：多一个字段，就多一处「两个字段可能不一致」的破口。meta 侧要同时填位图和数字，compute 侧要决定信谁；一旦有人只更新了一个，就是这一页开头那种「同一个 key 被切成两份」的事故。**用一个可推导的量换掉一个可独立出错的量**，这个取舍在分布式系统里通常划算——哪怕推导过程本身有点绕。

### 取舍二：无位图用 `map_or(1)`，而不是保留 `Option<usize>`

代价是把「meta 没设位图」和「fragment 总共只有 1 个 vnode」压成了同一个值 `1`，从此再也分不出来。这对下游是有利的（不用判空），对排查是不利的：看到一个 actor 的 `vnode_count` 是 1，你无法直接判断它是单例，还是一个真的只有 1 个 vnode 的哈希 fragment。

换成 `Option<usize>` 一路传会怎样：`ExecutorParams`、`StateTable`、`ChangeLogExecutor`、`vnode(...)` 表达式全都要处理 `None` 分支。而 `None` 分支的唯一合理语义就是「当作 1」，于是每个地方都会写一遍 `unwrap_or(1)`——把一次折叠变成 N 次折叠，还给了 N 个地方各自写错的机会。**在边界处折叠一次，比在每个使用点折叠 N 次更安全**，代价是丢掉一个区分度。

### 取舍三：`create` 收七个参数，而不是自己去 `stream_env` 里取

代价是调用点很长：`create_actor` 里那七行实参，每一个都要从 `self.env` 或参数里现取。而且 `total_mem_val`、`streaming_metrics`、`meta_client`、`config` 这四项其实都能从 `stream_env` 推出来，看起来是冗余。

换成「只传 `&BuildActorInfo` + `fragment_id` + `StreamEnvironment`」会怎样：少四个参数，但 `config` 就不能是 override 之后的那一份——`config_override` 的解析有缓存、有日志、有回退到全局配置的分支，这些逻辑必须发生在 `create` 外面。同理 `meta_client` 在测试里要是 `None`，而从 `stream_env` 取会拿到 `Some`。**用四个冗余参数换掉「一个函数内部偷偷做了配置解析」，**这笔交易的实质是让 `create` 保持成一个纯粹的装配函数：给什么装什么，不查环境、不做决策。

### 取舍四：`vnode_count` 走 task-local 注入，而不是当参数层层传

代价是隐式上下文。读 `VnodeExpression::vnode_count()` 时你看不到这个数从哪来，得跳到 `Actor::run` 才知道有 `VNODE_COUNT::scope`；如果哪天有人在 `scope` 外面求值（比如在一个 spawned task 里），`try_with` 会失败并返回 `Err`，而错误信息只会说「context not found」，不会告诉你该去哪补 scope。

换成显式传参会怎样：`compute_chunk(chunk, keys, vnode_count)` 这条链上的每一层——`DispatchExecutor`、`ChangelogExecutor`、`RowIdGenerator`、表达式工厂——签名都要多一个 `usize`。而绝大多数层根本不关心这个数，只是转发。**用一层隐式作用域换掉一条贯穿全栈的参数**，是所有 task-local 设计的共同取舍；它的失败模式（忘了 scope）是显式的 `Err` 而不是静默算错，这一点让它比「全局变量」安全得多。

## 边界与常见误解

**误解一：以为 `vnode_count` 是这个 actor 负责的 vnode 个数。** 实际是**整个分布的总 vnode 数**（位图的 `num_bits`）。一个 256 位、只置了 128 位的位图，`vnode_count` 是 256，「我负责 128 个」这件事要用 `count_ones()`。`create` 里那行 `Bitmap::from(b).len()` 取的是长度不是置位数，这是全页最容易读错的一处。反过来验算：如果一个 actor 的 `vnode_count` 真是它负责的个数，那么并行度 4 的 fragment 里四个 actor 会分别按 64、64、64、64 算哈希，同一个 key 在四个 actor 上算出四个不同的 vnode，分片当场失效。

**误解二：以为 `BuildActorInfo` 里带着 `fragment_id`。** 实际没有。`fragment_id` 在上一层 `FragmentBuildActorInfo`（和 `node`、`actors` 并列），由 `transform_to_issued` 展平时带下来，作为 `create` 的第二个参数传进去。所以一个 fragment 下的所有 actor 共享同一个 `fragment_id` 值，但这个消息体里一个字都不存它——去 proto 里找这个字段会找不到。

**误解三：以为 `create` 会校验 `vnode_count ≥ 1`。** 实际只有 `map_or(1, ...)` 处理 `None`，`Some` 分支完全不校验。一个长度解析为 0 的畸形位图会得到 `vnode_count = 0`，然后在下游 `to_vnode` 的 `self.value() % vnode_count as u64` 处除零 panic。用户侧的 `rw_vnode(count, ...)` 才有 `1..=MAX_COUNT` 的校验，那是建表达式时的事，和 `create` 无关。

**误解四：以为 `expr_context` 缺失会被兜底。** 实际是 `stream_actor.expr_context.as_ref().unwrap()`，硬解包。只有时区**字符串解析失败**才退回 UTC 并 warn；整个 `expr_context` 为 `None` 是 panic。原因是 `create` 的返回类型是 `ActorContextRef`，不是 `Result`——它没有报错通道，只能崩。

**误解五：以为 `vnode_count` 会随扩缩容更新。** 实际是 `usize` 且无 setter，`create` 那一刻定死。运行时新增下游只影响 `initial_dispatch_num`（而那也明确不更新）、更换 vnode 归属只影响 `ExecutorParams.vnode_bitmap`（走 `Mutation::Update` 的 `vnode_bitmaps`）。要让 `vnode_count` 变，只能重建 actor。

**误解六：以为单例 actor 的 `vnode_count` 是某个「特殊标记值」。** 实际就是普通的 `1`，没有任何哨兵值。三处独立的 1 必须一致：`map_or(1)`、`Bitmap::singleton()` 的 `num_bits = 1`、meta 侧 `Distribution::Singleton => 1`。它们能对上是因为 `SINGLETON_VNODE` 就是 0 号虚拟节点，长度 1 的位图正好只装它一个。

**误解七：以为 `for_test` 的 `vnode_count = 256` 是生产默认值。** 实际 `256` 是 `COUNT_FOR_COMPAT`（`1 << 8`），语义是「兼容值」：老作业、以及没显式指定 vnode 数的场景才落到它。生产新作业的 vnode 数由 meta 的 `Scheduler` 按 `max_parallelism` 决定，落进 `Distribution::Hash(n)`；单例则是 `1`。测试用 256 只是为了有一个「像真的」的哈希空间。

**误解八：以为 `LocalBarrierManager` 挂在 `ActorContext` 上。** 实际它是 `Actor` 的独立字段。上下文里与「图」相关的只有 `fragment_id` 和 `stream_env`；barrier 的收集通道（`Actor::run_consumer` 里那句 `self.barrier_manager.collect(id, &barrier)`）走的是 `Actor` 自己的字段。把两者混在一起会导致「上下文应该能被单独构造」这个前提失效——而 `for_test` 正是靠这个前提工作的。

**误解九：以为 `vnode_bitmap` 的解码和 `len()` 是两件独立的事。** 实际 `len()` 的值完全由解码过程算出来，而解码用的 `num_bits % 8` 是编码时存进首字节的。所以「位图内容对不对」和「`vnode_count` 对不对」在数据上耦合：`count_ones` 错说明位内容坏了，`num_bits` 错说明编码时的长度就错了，后者更隐蔽。

**误解十：以为 `map_or_else` 和 `map_or` 在这两处可以互换。** 语义上确实等价（都是 `None` 时给默认值），但 `actor_vnode_bitmap` 用 `map_or_else` 是因为默认值要现算（`Bitmap::singleton().clone()`），而 `create` 用 `map_or` 是因为默认值是个常量 `1`。这是 Rust 的两个不同 API：`map_or` 先算默认值再传，`map_or_else` 传入闭包惰性求值。混用不会错，只是多一次或省一次分配。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/stream/src/executor/actor.rs` | `ActorContext` | 十五个字段的结构体定义，共享给一个 actor 的所有算子 |
| `src/stream/src/executor/actor.rs` | `create` | 全页主角：时区解析、`map_or(1, len())`、七参数装配 |
| `src/stream/src/executor/actor.rs` | `for_test` | 另一条构造路径，`vnode_count = COUNT_FOR_TEST`（256） |
| `src/stream/src/executor/actor.rs` | `run` | `VNODE_COUNT::scope` 把 `vnode_count` 注入 task-local |
| `src/stream/src/executor/actor.rs` | `VNODE_COUNT` | 表达式层读 `vnode_count` 的唯一入口 |
| `src/stream/src/task/actor_manager.rs` | `actor_vnode_bitmap` | 同一份 `Buffer` 的第二次解码，`None` 给 `Bitmap::singleton()` |
| `src/stream/src/task/actor_manager.rs` | `create_actor` | 调 `create`，再分两路下发：上下文进 `ExecutorParams`，位图进参数 |
| `src/stream/src/task/actor_manager.rs` | `ExecutorParams` | `vnode_bitmap` 与 `actor_context` 在此汇合，流向每个 executor |
| `src/stream/src/task/stream_manager.rs` | `ActorEvalErrorReport` | 持有 `actor_context`，把表达式错误汇到 `on_compute_error` |
| `src/stream/src/task/stream_manager.rs` | `LocalStreamManager` | `ActorEvalErrorReport` 的宿主，也是 actor 操作的入口 |
| `proto/stream_service.proto` | `BuildActorInfo` | 七个字段的消息体，`vnode_bitmap` 是编号 4 的 `common.Buffer` |
| `src/common/src/bitmap.rs` | `Bitmap` | `num_bits` / `count_ones` / `bits` 三字段，`len()` 返回前者 |
| `src/common/src/bitmap.rs` | `PbBuffer` | 位图的序列化载体，首字节存 `num_bits % 8` |
| `src/common/src/bitmap.rs` | `num_bits` | 解码时反算出的总位数，就是 `create` 取的 `vnode_count` |
| `src/common/src/hash/consistent_hash/vnode.rs` | `VirtualNode` | vnode 类型本体，`u16` 内部表示 |
| `src/common/src/hash/consistent_hash/vnode.rs` | `COUNT_FOR_COMPAT` | `1 << 8 = 256`，测试与兼容模式的默认值 |
| `src/common/src/hash/consistent_hash/vnode.rs` | `to_vnode` | `hash % vnode_count`，`vnode_count = 0` 时除零 panic |
| `src/common/src/hash/consistent_hash/bitmap.rs` | `singleton` | 长度 1、0 号位置位的静态位图，`bits` 为 `None` |
| `src/meta/src/stream/stream_graph/schedule.rs` | `Distribution` | `Singleton => 1`、`Hash(n) => n`，与 compute 侧口径对齐 |


## 参考

- [RisingWave 官方仓库](https://github.com/risingwavelabs/risingwave)：本文所有符号的出处，`src/stream/src/executor/actor.rs` 的 `ActorContext` 与 `src/stream/src/task/actor_manager.rs` 的 `actor_vnode_bitmap` 覆盖了整条创建链。
- [RisingWave 架构总览](https://docs.risingwave.com/architecture)：actor、fragment、barrier 三者的关系，以及「执行层最小单位是 actor」这一设计的动机。
- [RisingWave 文档：一致性哈希与 vnode](https://docs.risingwave.com/architecture#consistent-hashing)：vnode 作为最小分片单元的说明，解释了为什么哈希要先映射到 vnode 再映射到 actor。
- [Go 标准库 `sync` 与 Rust 的 `Arc`/`LazyLock` 对照](https://doc.rust-lang.org/std/sync/struct.LazyLock.html)：`Bitmap::singleton()` 用的 `LazyLock<Arc<Bitmap>>` 语义，以及「全进程一份、clone 只加引用计数」的保证。

## 与主核 / AI 的关系

主核的状态表也有「分片键前缀」，但没有一个统一的 `vnode_count` 权威字段，每层各自推断前缀宽度。对照这一页，五条工程启示：

1. **「总格数」和「我占几格」必须是两个名字。** 本项目里两者都叫 `vnode_count`（上下文里是总格数，`state_table` 日志里是 `count_ones()`），结果就是排查时对不上号。给 agent 生成这类结构时，宁可名字长一点，也不要让同一个标识符在两层表示两个量——命名混淆的成本会在第一次线上事故时一次性收回来。
2. **可推导的量不要落成字段，但要在唯一的边界处折叠。** `vnode_count` 不落 proto 字段（避免两处不一致），却在 `create` 里折叠一次 `None → 1`（避免 N 处折叠）。这两条看似矛盾，其实是一回事：**推导只做一次，折叠也只做一次，都在边界上**。
3. **启动时定型的值要写成不可变，而不是靠纪律。** `vnode_count: usize` 而不是 `AtomicUsize`，连 setter 都不给，于是「运行时改它」在类型层面就不可能。相比之下 `initial_dispatch_num` 靠注释说明「不会更新」，就弱了一档——注释会被下一个提交忽略，类型不会。
4. **校验的空档要显式写出来（或显式补上）。** `map_or(1)` 只处理 `None`，`Some(空位图)` 会得到 0 并在下游除零。这不是「不可能发生」所以不管，而是「发生了会 panic 在离现场很远的地方」。给 agent 定这类契约时，要明确要求它写出「这个值域由谁保证」。
5. **同一份消息解两次，是分层的结果不是冗余。** `create` 取标量、`actor_vnode_bitmap` 取集合，各自只要自己需要的那一半。判断一次重复解码是否可接受，看的是「两份结果会不会各自演化」——这里不会，因为都从同一个 `Buffer` 来。会演化的重复才是 bug。
