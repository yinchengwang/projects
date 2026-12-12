---
project: redpanda
feature: dispatch-method-once-key
title: dispatch_method_once 的按 key 分派与调度组覆盖
page_type: feature
schema_version: 2
refs:
  - path: src/v/kafka/server/connection_context.cc
    symbols: [dispatch_method_once, get_scheduling_group_override, throttle_request, reserve_request_units]
  - path: src/v/kafka/server/connection_context.h
    symbols: [request_data, request_resources, connection_context]
  - path: src/v/kafka/server/handlers/handler_interface.cc
    symbols: [handler_base, handler_holder, make_lut, handler_for_key]
  - path: src/v/kafka/server/handlers/handler_interface.h
    symbols: [handler_interface, handler, scheduling_group_override]
  - path: src/v/kafka/server/handlers/handler.h
    symbols: [handler_template, default_scheduling_group_provider, scheduling_group_provider_fn]
  - path: src/v/kafka/server/requests.cc
    symbols: [process_generic, do_process, process_request, track_latency]
---

# dispatch_method_once 的按 key 分派与调度组覆盖

## 先讲个场景

一个 Kafka 集群上跑着两种截然不同的客户端。第一种是几百个消费者，每个都在长轮询 fetch，一次请求可以在 broker 里挂上几百毫秒甚至几秒；第二种是一个刚上线的批处理作业，produce 请求像机关枪一样打进来，每个只花几微秒就把批次塞进 raft。

这两类请求在协议层长得一样：都是四字节长度、十字节头、一段 body。它们唯一的区别是头里那两字节的 api key——fetch 是 1，produce 是 0。可是这两字节决定了太多东西：谁该处理它、它的版本上限是多少、它该占多少内存配额、它该在哪个调度组里跑。如果 fetch 和 produce 挤在同一个调度组里，长轮询的 fetch 会把 produce 需要的 CPU 时间片占住，反过来 produce 的突发流量也会让 fetch 的延迟抖动。

Redpanda 的解法是把"这两字节之后的一切"集中在一个函数里决定。这个函数是 `connection_context::dispatch_method_once`。它接手的时候，请求头已经解析完、请求体还躺在 socket 缓冲区里没读；它交出去的时候，一个构造好的 `request_context` 已经进了分派队列，而这次请求占用的内存单元、队列单元、延迟测量、指标探针都已经挂在同一个 `request_resources` 上，等着响应写完才释放。

所以这一页要回答的问题很具体：**一个两字节的整数，是怎么变成"某个 handler 的某次执行"的**。中间隔着四次查找、一次调度组切换、两道资源关卡，以及一条只有虚拟连接才会走的分叉。看清这条链，才能解释为什么未知 api key 不是"分派到默认 handler"而是报错，为什么调度组覆盖必须在读 body 之前发生，以及为什么 produce 和 fetch 能被隔离到自己的调度组而 metadata 不能。

## 一句话职责

`dispatch_method_once` 拿已解析的 `request_header` 和声明的请求总长，先把 key 与 client_id 抄成 `request_data`，用 `get_scheduling_group_override` 按 key 查 handler 并取其调度组覆盖（有就切、没有就兜底切回默认请求处理组），再经 `throttle_request` 完成限流与内存/队列预留，然后用 `size` 减去头三段长度算出剩余量并读入 body，构造 `request_context` 后交 `client_protocol_state::process_request`（虚拟连接则先拆 client_id 再交给对应虚拟连接状态）——**按 key 定位 handler 只在这里发生一次，真正的版本校验与 handler 调用发生在下游 `process_generic`**。

## 机制是什么

### 它解决什么

四个问题，每一个都在真实运维里咬过人：

1. **两字节的 key 要变成一次具体的函数调用**。Kafka 协议有几十个 api，每个 api 有自己的请求结构、自己的响应结构、自己支持的版本区间。分派要做的事就是"用 key 换一个能处理它的对象"。Redpanda 没有用哈希表，用了一张按 key 直接索引的稠密数组——key 是 int16，取值空间不大，一次数组下标就够，比查哈希表少一次取模和一次比较。
2. **同一台机器上不同类型的请求要能互相隔离**。fetch 的等待时间和 produce 的突发流量对调度器的要求完全不同。Seastar 的调度组（scheduling group）就是干这个的：每个组有自己的权重和运行队列。分派是唯一知道"这是哪类请求"的地方，所以切换调度组的动作必须在这里做，而且必须在读 body 之前——否则读 body 那段 I/O 等待就已经跑在错误的组里了。
3. **一次请求的资源要活到响应写完**。内存单元、队列单元、延迟计时器、指标探针这些东西的寿命不是"handler 返回"，而是"响应字节写进 socket"。它们被打包进一个 `request_resources`，用 `lw_shared_ptr` 穿过 `request_context` 一路带到写响应的后台协程里。
4. **虚拟连接要把一条物理连接拆成多条逻辑连接**。MPX 扩展允许一个 TCP 连接上跑多个虚拟集群的流量，办法是把虚拟连接 id 编进 client_id。分派是最后一个能改 client_id 的地方——`override_client_id` 之后，下游 handler 看到的 client_id 已经是"真实客户端 id"，配额、审计、指标都按真实身份归属。

### 它不解决什么

四条边界：

- **不校验版本**。`dispatch_method_once` 只拿到 key，版本校验在 `process_generic` 里：`ctx.header().version < handler->min_supported() || > handler->max_supported()` 就抛 `kafka_api_version_not_supported_exception`。例外是 api_versions 自己——客户端还没问过版本，不能按版本卡它。所以"分派成功"不等于"版本合法"。
- **不选 handler 的执行路径**。它只负责把 `request_context` 交给 `process_request`；单阶段 handler 还是两阶段 handler、dispatched 阶段在前台还是后台，都由 `process_result_stages` 和 `client_protocol_state` 决定。
- **不重试、不降级**。未知 key 没有兜底 handler，直接在下游抛 `std::runtime_error("Unsupported API ...")`。这是有意的：一个 broker 收到自己不认识的 api key，唯一正确的反应是拒绝，而不是猜一个 handler 去执行。
- **不保证请求体完整**。`read_iobuf_exactly` 短读不抛异常，它返回一个不足长度的 `iobuf`；短读的后果被推迟到 handler 的 `decode`。

### 上下游是谁

- **上游**：`process_one_request`。它在读完头、落完探针（`handler_probe(h->key).add_bytes_received`、`record_api_version`、`in_flight_requests.record_begin_request`）之后，把 `h.value()` 和 `sz.value()` 一起交过来，并且只用 try/catch 包住这一次调用。
- **下游**：`client_protocol_state::process_request`（普通连接）或 `virtual_connection_state::process_request`（虚拟连接），两者最终都进 `kafka::process_request`。
- **邻居**：`throttle_request` 负责限流与资源预留，`server` 提供三个调度组和 `get_request_unit`，`handler_for_key` 提供那张分派表，`request_context` 是它造出来的载体。

<figure class="wiki-viz" data-viz="dmo-sg-switch-ladder" data-kind="step-machine" data-title="定位 handler、取调度组、预留资源、读 body、构造 request_context 的推进"></figure>

## 数据结构长什么样

### handler_interface 是一张手写的虚表

`handler_interface` 是纯虚基类，八个虚函数：`min_supported`、`max_supported`、`name`、`key`、`memory_estimate`、`handle`、`scheduling_group_override`、`has_latency_histogram`。为什么要有这层类型擦除：handler 本身是模板（`handler_template` 有七个模板参数），模板类型没法塞进同一个数组；擦成一个指针之后，`handler` 就是 `const handler_interface*`，一张 `api_key_table<handler>` 就能装下所有 api。

实现只有一个模板：`handler_base<bool is_two_pass>`。它持有一个 `handler_info`（key、name、min/max 版本、`memory_estimate_fn*`、`scheduling_group_provider_fn*`、是否要延迟直方图）和一个 `handle` 函数指针。`is_two_pass` 为真时 `handle` 返回 `process_result_stages`，为假时把 `ss::future<response_ptr>` 用 `process_result_stages::single_stage` 包一层——**单阶段和两阶段在类型上是同一件事，只是单阶段的 dispatched 和 response 是同一个 future**。

两个函数指针的签名值得单独记：

- `memory_estimate_fn = size_t(size_t, connection_context&)`：拿请求大小和连接上下文估算内存。
- `scheduling_group_provider_fn = std::optional<ss::scheduling_group>(const connection_context&)`：**返回 optional**。空表示"这个 handler 不要特殊调度组"，不是错误。

`handler_holder<H>` 用一个 `static inline const handler_base<...> instance` 给每个 handler 类型造一个单例，`make_lut` 再用折叠表达式把 `&handler_holder<H>::instance` 填进表里。整张表是 `static constexpr`，编译期就定死了。

### api_key_table 是两段稠密数组拼起来的

`api_key_table<T>` 是 `api_key_indexed_array<T, 70, 1>` 的别名。两个区段：标准区下标 0 到 69，保留区基址是 `redpanda_api_key_base`（15000），长度 1。索引分派靠两个判断：`in_standard_range`（`key >= 0 && key < 70`）和 `in_reserved_range`（`key >= 15000 && key - 15000 < 1`）。

为什么要分两段而不是一个 15001 长的数组：那个数组里有 14930 个永远不会被用到的槽，`api_key_table<handler_probe>` 这种每槽几十字节的表会被撑到几百 KB。两个 `std::array` 拼起来的总量是 71 个槽。

三个访问接口的语义完全不同，这是最容易读错的地方：

| 接口 | 越界行为 | 谁在用 |
|---|---|---|
| `operator[]` | 无检查，越界是未定义行为（常量求值下变编译错误） | `make_lut` 填表、`handler_probe_manager` 内部 |
| `at` | 两个区段都不命中就抛 `std::out_of_range` | `_kafka_throughput_controlled_api_keys().at(key)` |
| `find` | 不命中返回 `nullptr` | `handler_for_key` |

`handler_for_key` 用的是 `find` 加一次空指针判断：`if (auto* slot = handlers().find(key); slot != nullptr && *slot)` 才返回。**这一步的 `*slot` 不能省**——`find` 只保证"这个 key 在区段范围内"，不保证"这个槽里注册了 handler"。api key 34（AlterReplicaLogDirs）就在标准区段里，但 Redpanda 不支持它，槽里是空指针。

`api_key_table.h` 里的两个字面量 70 和 1 不是手写常量那么简单：`messages.h` 用 `static_assert` 拿 `max_key(request_types{}) + 1` 和 `max_key(redpanda_request_types{}) - redpanda_api_key_base() + 1` 去对，对不上就编译失败。所以新增一个 api 时，忘记改字面量会在编译期被拦下，不会变成运行时的静默越界。还有第二组 `static_assert` 守着稀疏度：区段长度必须小于该区段里 api 数量的十倍，防止将来某个 api 的 key 突然跳到很远处，把稠密数组变成大半个空洞。

### request_data 只有两个字段

`request_data` 是 `{api_key request_key; std::optional<ss::sstring> client_id;}`。两个字段各有讲究：

- `request_key` 被反复使用——限流用它区分 fetch/produce，内存估算用它查 handler 的估算函数，吞吐控制位图用它查是否受控，响应侧还要用它记账（fetch 的响应字节要回灌到 fetch 的令牌桶里）。所以它必须是个能跨协程长期持有的值，而不是一个指向 header 的引用。
- `client_id` 从 `std::optional<std::string_view>` 变成了 `std::optional<ss::sstring>`。**这个拷贝是被迫的**：header 里的 `client_id` 是指向 `client_id_buffer` 的视图，而 `client_id_buffer` 在 `dispatch_method_once` 里被 move 进 `request_context`；如果 `request_data` 还持有视图，等 `request_resources` 活到响应阶段时视图早就悬空了。

### request_resources 是这次请求的账本

八个字段，每个都对应一个"活到响应写完"的东西：

- `backpressure_delay`：这不是实际睡的时间，而是要回给客户端的 `throttle_time_ms`。实际执行的延迟在 `throttle_request` 里已经睡完了。
- `memlocks`、`queue_units`：两个信号量单元。前者按内存估算从 `_server.memory()` 抢，后者从 `get_request_unit()` 抢（只有开启队列深度控制时才有非空单元）。
- `method_latency`、`handler_latency`：两个测量对象，前者只对 fetch 和 produce 开（`track_latency` 里写死了这两个 key），后者看 handler 有没有开直方图。
- `tracker`：`request_tracker`，构造时给 `server_probe` 记 `request_received`、给 `handler_probe` 记 `request_started`，析构时配对地记 completed 或 errored。**它是一个 RAII 对象，用寿命保证计数不泄漏**，所以必须挂在 `request_resources` 上而不是局部变量里。
- `request_data`：上面那个。
- `response_resource_deleter`：`ss::deleter`，handler 可以把响应体需要的额外资源（比如 fetch 的内存单元）追加进来，靠这个 deleter 在响应写完时释放。

### request_context 持有的是指针不是副本

`request_context` 的构造函数收五个东西：`lw_shared_ptr<connection_context>`、`lw_shared_ptr<request_resources>`、`request_header&&`、`iobuf&&`、`throttle_delay`。前两个是共享指针，后两个是移动进来，最后一个是值。

关键在 `_request_resources` 这个成员：handler 通过它拿 `memlocks`、往 `response_resource_deleter` 里追加东西、在 `respond` 时把 `backpressure_delay` 转成 `throttle_time_ms`。**所以 `request_context` 不是"一次请求的数据"，而是"一次请求的数据加它的账本句柄"**。

<figure class="wiki-viz" data-viz="dmo-context-relate" data-kind="graph-relate" data-title="connection_context、request_resources、request_context 与 handler 之间的指向关系"></figure>

## 怎么实现的

### 第一步：把 header 抄成 request_data

函数第一段只有三行实质代码：用 `request_header` 的 `key` 和 `client_id` 造一个 `request_data`，`client_id` 那一步做可空转换。这段代码短到容易被略过，但它决定了后面所有的资源归属：**限流按 `request_data.client_id` 找客户端配额，内存估算按 `request_data.request_key` 找 handler**，两者都从这一个结构里读。

为什么不在需要时直接从 `hdr` 读：因为 `hdr` 马上要被 move 进 `request_context`，而 `throttle_request` 内部会把 `request_data` 再 move 进 `request_resources`。数据的所有权一路往"更长寿"的方向搬：header（栈上）→ request_data（函数内）→ request_resources（堆上共享）→ 响应写出后随 `lw_shared_ptr` 一起释放。

### 第二步：按 key 查表，查表入口只有一处

`get_scheduling_group_override(api_key)` 的实现只有一次查表加一次分支：`handler_for_key(api_key)` 拿 handler，没有就返回 `std::nullopt`，有就返回 `(*handler)->scheduling_group_override(*this)`。注意它把 `*this`（也就是 `connection_context`）传下去了——**调度组覆盖不是 handler 的静态属性，而是"这个 handler 面对这条连接时想用哪个组"的函数**。这个签名留出了按连接状态决策的余地：现在两个 provider 都只读 `server` 的配置，但接口本身允许将来按 client_id、按认证身份、按连接上的历史流量去选组。

为什么这一步要单独抽成函数而不是内联：`reserve_request_units` 里也要 `handler_for_key(key)` 拿 handler 的 `memory_estimate`。两处都需要"key 到 handler"的映射，抽出来之后 `handler_for_key` 成了唯一入口，`get_scheduling_group_override` 只负责"有 handler 时问它要覆盖"。这不是复用，是**收口**——保证"没有 handler"这件事只在一个地方被判断成 `nullopt`。

### 第三步：有覆盖就切组，没有就兜底

紧接着是一个两分支的 `if`：

- `sg_override` 有值：`co_await ss::coroutine::switch_to(*sg_override)`。
- 没有值，且 `_server.get_request_handler_sg().active()` 为假：`co_await ss::coroutine::switch_to(_server.get_request_handler_sg())`。
- 其余情况：什么都不做。

第二个分支的存在理由不直观。`process()` 的开头已经切到 `get_request_handler_sg()` 了，为什么这里还要再切一次？因为那个函数读的是配置 `use_kafka_handler_scheduler_group`（默认 true，`needs_restart = no`、`visibility = tunable`，可以运行时改）。如果运维在连接活着的期间把它关掉，`get_request_handler_sg()` 就会开始返回 `ss::default_scheduling_group()`，而这条协程还跑在旧组上——所以这里要**按当前配置重新对齐一次**。代码注释把这件事写成了 "check if the default scheduling group is active, and switch the group if needed"：条件是 `active()`，动作是 `switch_to`。

`active()` 本身是 seastar 的调度组状态查询。写成 `!active()` 而不是无条件切换，是为了在正常情况下省掉一次 `switch_to`——切换调度组会插入一个调度点，每个请求都付这个代价不划算。**这是从代码形状推出的意图，不是注释里的原话**：注释只说了"需要时切换"，没说为什么用 `active()` 当判据。

顺序上有一点必须点明：**切组发生在 `throttle_request` 之前**。限流里有 `sleep_abortable`，内存预留里有信号量等待，这两处都可能挂起很久。如果切组放在它们之后，这段挂起就发生在错误的调度组里，produce 的突发就会被 fetch 的长轮询拖住——而切组的目的正是让它们不互相拖。

### 第四步：throttle_request 先算延迟再预留资源

`throttle_request(std::move(r_data), size)` 返回一个 `request_resources`（按值，随后被包进 `lw_shared_ptr`）。它内部三步：

1. `record_tp_and_calculate_throttle` 算延迟。fetch 走 `quota_mgr().throttle_fetch_tp`，produce 走 `record_produce_tp_and_throttle` 再和 `get_datalake_producer_throttle` 取 max；然后如果 key 在 `kafka_throughput_controlled_api_keys` 位图里（默认就是 produce 和 fetch 两个名字），再算一遍分片级的 SNC 延迟。最后两类延迟各自取 max，得到 `request` 与 `enforce` 一对值。
2. `enforce` 大于零就 `ss::sleep_abortable(delay.enforce, abort_source().local())` 真的睡。
3. `reserve_request_units` 抢内存单元，`get_request_unit` 抢队列单元，造 `request_tracker`，按 `track_latency` 决定要不要开 `method_latency`，最后把 `handler_probe` 的延迟测量挂上。

为什么 `request` 和 `enforce` 要分成两个值：`request` 是要写进响应 `throttle_time_ms` 字段告诉客户端的"你该慢一点"，`enforce` 是"客户端上次没听话、这次 broker 自己补上"。注释里写得很直白：第一次判定限流时请求是放行的，只惩罚后续请求——这样客户端才能把限流延迟和真实处理延迟区分开。这个设计对应 Kafka 2.0 的客户端配额语义。

### 第五步：reserve_request_units 是第二道内存关卡

`reserve_request_units` 是 `throttle_request` 内部的最后一段（不是 `dispatch_method_once` 里的独立一步）：它拿 `handler_for_key(key)` 再查一次表，有 handler 就用它的 `memory_estimate(size, *this)`，没有就用 `default_memory_estimate(size)`（`size * 2 + 8000`，注释说这是"允许额外拷贝和记账"）。

然后一道硬上限：估算值大于等于 `int32_t` 最大值就抛 `runtime_error("request too large > 1GB ...")`。**为什么是 int32 而不是 `size_t`**：信号量的计数是带符号的，超过 2^31 就溢出了。这条上限的存在说明"估算函数是 handler 自己写的"这件事本身有风险——一个写错乘法顺序的估算函数可以轻松算出天文数字。

最后 `ss::get_units(_server.memory(), mem_estimate)`，如果信号量上已经有人排队，就给 `waiting_for_available_memory` 探针加一。**注意这里是等而不是拒**：内存不够的表现形式是"请求变慢"，而不是"请求失败"。这个选择把内存压力转成了延迟压力，和 Kafka 客户端超时重试的语义是兼容的。

另外要注意 `_kafka_throughput_controlled_api_keys().at(hdr.key)` 这一次调用——它在 `record_tp_and_calculate_throttle` 里就发生了，用的是带检查的 `at`。**api key 是客户端给的 int16，两个区段都不命中时 `at` 会抛 `std::out_of_range`**。按代码顺序读下来，一个 key 为负、或落在 70 到 14999 的空洞、或大于等于 15001 的请求会在算限流的时候就把这个异常抛出来；它不在 `process_one_request` 的 catch 白名单里，会冒泡到 `server::apply`，被 `net::is_disconnect_exception` 归成 "short read" 记 debug 日志。这是"用 `at` 而不是 `find`"的必然结果，读这段代码时值得记住。

### 第六步：读 body 之前先把 remaining 算出来

```
remaining = size - request_header_size - hdr.client_id_buffer.size() - hdr.tags_size_bytes
```

四项相减，前三项来自头（固定 10 字节、client_id 实际字节数、tag 段实际字节数），差值就是 body 的应有长度。然后 `read_iobuf_exactly(conn->input(), remaining)`。

这里有两个必须点明的性质：

- **两个变长被减数是"实际消费量"而不是"声明量"**。`client_id_buffer.size()` 是真正读进来的字节数，`tags_size_bytes` 是 `parse_tags` 精确记下的字节数（`request_header_size` 那边是常量 10，因为固定区就是 `read_exactly` 读掉的 10 字节）。这两个数错一个字节，body 就会整体错位——不是少读一段，而是所有字段都从错误的偏移开始解。
- **减法全无符号，没有 `size >= request_header_size` 的断言**。一个声明长度为 5 的请求，前三项加起来大于 5，减法下溢成一个巨大的数，`read_iobuf_exactly` 会一直读到流结束。这条路径靠"协议客户端不会这么发"避免，不是靠代码兜底。

读完 body 之后还有一次 `abort_requested()` 检查。**这个检查不能省**：读 body 是个可能挂起很久的操作，期间连接可能已经被关闭（`abort_source` 触发），此时 `_server` 上的成员可能已经不在了，继续往下构造 `request_context` 会碰到已销毁的对象。注释原话是 "`_server._cntrl` etc might not be alive"。

### 第七步：构造 request_context，把账本交出去

`auto rctx = request_context(self, rres, std::move(hdr), std::move(buf), rres->backpressure_delay);`

五个参数里 `rres` 同时出现两次：一次作为资源句柄，一次取出 `backpressure_delay` 作为独立的值参数。为什么不用 `rres->backpressure_delay` 现取：`request_context::throttle_delay_ms()` 要在 `respond` 时把这个值转成毫秒写进响应，存成值比每次解引用更省事，也避免 `request_resources` 被提前释放时的悬空读。

`self` 是 `shared_from_this()` 的结果。这一步把连接的寿命绑到请求上：只要还有请求在飞，`connection_context` 就不会被析构。

### 第八步：虚拟连接在最后一步分叉

分派走到这里只剩一个 `if`：

```
if (!_is_virtualized_connection || rctx.header().client_id == multi_proxy_initial_client_id)
    co_return co_await _protocol_state.process_request(shared_from_this(), std::move(rctx), rres);
```

三个条件组合出两条路。普通连接直接进 `_protocol_state`；虚拟化连接里 client_id 仍然等于 `"__redpanda_mpx"` 的那条请求也走普通路（那是打开虚拟化模式的引导请求本身）；其余虚拟化连接则调 `parse_virtual_connection_id(rctx.header())`。

`parse_virtual_connection_id` 的规则写在注释里：client_id 前 20 个字符是 xid 形式的虚拟集群 id，接着 8 个十六进制字符是虚拟连接 id，**剩下的是真实 client_id**。长度不够 28 就抛 `invalid_virtual_connection_id`；那 8 个字符不匹配 `^[a-f0-9A-F]{8}$` 也抛同一个异常。解析成功之后 `rctx.override_client_id(client_connection_id.client_id)`——**注意这一步改的是 `request_context` 里的 header 副本，不是连接上的状态**，所以每条虚拟连接的请求都要单独解析一次，代价是一次正则匹配。

然后 `_virtual_states.find(v_connection_id)`，找不到就 `emplace` 一个 `virtual_connection_state`，最后 `co_await it->second->process_request(...)`。`virtual_connection_state` 内部有一把 `ssx::mutex`：同一条虚拟连接上的请求必须串行，不同虚拟连接之间可以并发。**这是"一条物理连接上的多条逻辑连接互不阻塞"的实现方式**——锁的粒度是虚拟连接而不是物理连接。

### 第九步：process_request 里按 key 查第二次表

`client_protocol_state::process_request` 先给请求分配序号（`_seq_idx` 自增），再调 `kafka::process_request(std::move(rctx), smp_group, *rres)`。

`process_request` 是这个函数的名字冲突高发区，得看清它做了几件事：拿到 `ctx.header().key`；处理 SASL 重认证的特殊分支；认证未完成时把请求劫去 `handle_auth`；`sasl_handshake` 和 `sasl_authenticate` 在认证完成后再收到时回错误码；会话过期就抛 `sasl_session_expired_exception`；最后才 `if (auto handler = handler_for_key(key))` → `process_generic(*handler, ...)`，否则抛 `std::runtime_error("Unsupported API ...")`。

**所以"按 key 分派"在这条链上发生了两次**：第一次在 `dispatch_method_once` 里，为了拿调度组覆盖和内存估算；第二次在这里，为了真正调 handler。两次都用 `handler_for_key`，两次都必须成功——第一次失败会导致调度组走兜底、内存估算走默认值，第二次失败就直接抛异常。这个重复不是浪费：第一次查询发生在"还不知道版本"的时候，第二次发生在"所有前置校验都过了"的时候，中间隔了限流、预留、读 body 三段可能失败的逻辑。

### 第十步：版本校验和未知 key 是两种不同的出口

`process_generic` 做版本校验：`ctx.header().key != api_versions_api::key` 且版本不在 `[min_supported, max_supported]` 区间内，就抛 `kafka_api_version_not_supported_exception`。跳过 api_versions 的理由写在注释里：客户端还不知道 broker 支持哪些版本，用版本卡它是循环依赖。

版本越界和未知 key 的结局不同：

- 版本越界抛 `kafka_api_version_not_supported_exception`，它**在 `process_one_request` 的 catch 白名单里**，处置是 `shutdown_input()` 关读方向，同时记一条 warn 日志带上客户端地址。
- 未知 key 抛 `std::runtime_error`，**不在白名单里**，会一路冒泡到 `server::apply` 的 `catch (...)`，在那里 `request_abort_ex(eptr)` 点着整条连接的中止源。

为什么一个关读方向、一个掀整条连接：版本越界是"客户端太新或太旧"，属于可恢复的配置问题，把这条读方向关掉让它重连就行；未知 key 是"客户端在发 broker 不认识的东西"，多半是协议违规或中间设备改包，没有继续对话的基础。

顺带说清楚 `do_process` 和 `process_generic` 的关系：前者是模板版本，`Request::min_supported` 在编译期就是常量，只有认证路径（`handle_auth` 里那几个 `do_process<sasl_handshake_handler>` 之类的调用）用它；后者是运行时版本，从 `handler_interface` 的虚函数取上下界，普通请求走它。两条路的校验逻辑一模一样，区别只是上下界的来源。

### 第十一步：三个调度组的 fallback 链

把调度组的决策完整串一遍，一共三层：

1. `produce_scheduling_group_provider` / `fetch_scheduling_group_provider` 分别返回 `conn_ctx.server().produce_scheduling_group()` / `fetch_scheduling_group()`。这两个函数读 `use_produce_scheduler_group` / `use_fetch_scheduler_group`（都默认 true、都 tunable），为真返回专用组，为假返回 `ss::default_scheduling_group()`。
2. 其余所有 handler 用 `default_scheduling_group_provider`，恒返回 `std::nullopt`——包括 metadata、api_versions、offset_commit 这些明确传了这个默认值的 handler。
3. 拿到 `nullopt` 之后，`dispatch_method_once` 检查 `get_request_handler_sg().active()`，必要时切回默认请求处理组。

于是实际落点有四种：produce 专用组、fetch 专用组、默认请求处理组、`ss::default_scheduling_group()`。**只有 produce 和 fetch 有专用组，这不是遗漏而是取舍**——这两个 api 的延迟特征最极端（一个是长等待、一个是高吞吐突发），隔离它们收益最大；给每个 api 都开一个组，调度器要在几十个组之间做加权，切换开销会吃掉隔离的收益。

`handler_interface::scheduling_group_override` 的注释也印证了这一点：它说"目前 produce 和 fetch 使用独立的调度组"，方法返回空 optional 表示用默认请求处理组。

<figure class="wiki-viz" data-viz="dmo-key-handler-grid" data-kind="matrix-grid" data-title="api key 与 handler、版本区间、调度组覆盖的对照格"></figure>

## 一次操作里数据怎么变

拿一个具体的请求走完全程：客户端发 produce（api key 0）、version 7、correlation 9、client_id 是 7 字节的 `rdkafka`、body 24 字节。四字节长度前缀的值是 10 + 7 + 0 + 24 = 41。`use_produce_scheduler_group` 是默认的 true，`kafka_throughput_controlled_api_keys` 是默认的 `{produce, fetch}`，内存信号量上没人排队，客户端配额没超。

| 步 | 动作 | `request_data` | handler 命中 | 调度组 | 资源 |
|---|---|---|---|---|---|
| 0 | 起点：头已解析，body 未读 | 无 | 未查 | 请求处理组 | 无 |
| 1 | 抄出 `request_data{0, "rdkafka"}` | key 0、client_id 有值 | 未查 | 同上 | 无 |
| 2 | `get_scheduling_group_override(0)` | 同上 | `produce_handler` | 同上 | 无 |
| 3 | provider 返回 produce 专用组，切过去 | 同上 | 同上 | produce 专用组 | 无 |
| 4 | 算延迟：produce 配额与 SNC 都为零 | 同上 | 同上 | 同上 | 无 |
| 5 | 内存估算 41 乘 2 加 8000 等于 8082，抢到单元 | 同上 | 同上（第二次查表） | 同上 | `memlocks` 8082 |
| 6 | 抢队列单元、造 tracker、开 `method_latency` | 同上 | 同上 | 同上 | 再加 `queue_units`、`tracker`、`method_latency` |
| 7 | 剩余量 41 减 10 减 7 减 0 等于 24，读 body | 同上 | 同上 | 同上 | 同上 |
| 8 | 构造 `request_context`，账本句柄交出去 | 同上 | 同上 | 同上 | 同上 |
| 9 | 非虚拟连接，进 `client_protocol_state`，序号 0 | 同上 | 同上 | 同上 | 同上 |
| 10 | `process_request` 查表命中 produce，版本 7 在区间内 | 同上 | `produce_handler`（第三次查表） | 同上 | 同上 |
| 11 | `handle` 返回两阶段结果，dispatched 在前台等待 | 同上 | 同上 | 同上 | 同上 |
| 12 | 响应写回后 `request_resources` 析构，单元归还 | 随资源释放 | — | — | 全部释放 |

四点值得留意。**第二步的查表和第十步的查表结果是同一个 handler，但用途完全不同**：前者只为了拿调度组和内存估算，后者才真的调 `handle`。**第三步是整个函数里唯一一次主动让出调度点去换组**，它之后的所有挂起点（限流睡眠、信号量等待、读 body）都落在 produce 专用组里。**第五步的 8082 不是请求大小**：它是 `size * 2 + 8000` 的估算，比真实占用保守得多，注释承认这是"允许额外拷贝和记账"。**第七步的减法是唯一的对账点**：41 是客户端声明的总数，10 和 7 是服务端实际消费的头字节数，差值 24 是 body 的应有长度。

### 同一个请求换几个字段会怎样

- **api key 换成 3（metadata）**：第二步 `get_scheduling_group_override` 返回 `nullopt`（metadata 传的是 `default_scheduling_group_provider`），第三步检查默认请求处理组 active 为真，不切换。其余步骤一样，只是内存估算换成 `metadata_memory_estimator`——它不用 `size * 2 + 8000`，因为 metadata 请求很小而响应可能很大，默认估算完全不合适。
- **api key 换成 34（AlterReplicaLogDirs）**：这个 key 在标准区段 0 到 69 之内，但槽里是空指针。第二步返回 `nullopt`；第五步的内存估算走 `default_memory_estimate`；第七步照样读 body；第十步 `handler_for_key` 返回 `nullopt`，抛 `std::runtime_error("Unsupported API 34")`，冒泡到 `server::apply` 掀整条连接。**它读完了 body 才失败**，这是"先分派后校验"的代价。
- **api key 换成 -1**：`at(-1)` 在两个区段都不命中，`record_tp_and_calculate_throttle` 里就抛 `std::out_of_range`。按路径读下来，这个异常会被 `net::is_disconnect_exception` 归成 short read 记 debug 日志——一个协议违规被记成了"客户端断开"。
- **版本改成 8**：produce 的 `max_supported` 是 7，第十步抛 `kafka_api_version_not_supported_exception`，`process_one_request` 接住，`shutdown_input()` 关读方向。此时 body 已经被读进来了，资源也已经预留，析构时会正常归还。
- **client_id 改成 30 字节的 `__redpanda_mpx` 加三段式编码**：只在 `enable_mpx_extensions` 为真且这是第一条请求时，`process_one_request` 才会把 `_is_virtualized_connection` 置真。置真之后，本条请求仍然走普通路（client_id 等于那个常量），下一条带合法虚拟连接 id 的请求才会进 `virtual_connection_state`。

## 关键取舍

### 取舍一：按 key 查稠密数组，而不是哈希表或虚函数表

代价是**一张手写尺寸的表**。`standard_api_key_table_size` 那个 70 不是从代码里推出来的，是一个要先知道"当前最大的标准 api key 是 69"才能填对的字面量。`messages.h` 用两组 `static_assert` 补上了这个缺口（尺寸对齐 + 稀疏度上限），但代价是新增 api 时错误信息出现在 `messages.h` 而不是 `api_key_table.h`，读的人要先跳一次才知道该改哪里。

换成 `absl::flat_hash_map<api_key, handler>` 会怎样：不必维护尺寸常量，但要为每个请求付一次哈希和一次探测。分派发生在每条请求的关键路径上，而且 key 的取值空间只有几十个——**用一次数组下标换掉哈希，是这条路径上最划算的一笔**。

### 取舍二：调度组覆盖做成运行时函数，而不是 handler 的静态字段

代价是每次分派都要虚调用一次 `scheduling_group_override`，而且返回值是 `optional`，调用方必须处理空值。更麻烦的是**它把决策权交给了 handler，让"这个请求在哪个组里跑"变成了不可从连接层直接读出的信息**——排障时看到某个请求慢，得先知道它的 handler 有没有 override。

换成"每个 handler 在编译期声明一个组 id"会怎样：分派时少一次虚调用，但组的选择就被冻结在编译期了。而 `use_produce_scheduler_group` 这类配置是 tunable 的——运维要能在不改重启的情况下关掉 produce 专用组。**用一次虚调用换掉"改配置要重启"，和长度上限用 living binding 是同一个取舍**。

### 取舍三：内存估算委托给 handler，而不是统一按请求大小算

代价是估算质量取决于每个 handler 的实现。produce 用默认的 `size * 2 + 8000` 是合理的（批次大小就是内存占用的良好指标），但 fetch 和 metadata 的响应可能远大于请求，默认估算完全不合适——所以 metadata 自己写了一个 `metadata_memory_estimator`。**这意味着一次请求的内存预留量不是连接层能预测的**，同一大小的两个请求可能抢到相差几十倍的单元。

换成连接层统一估算会怎样：所有 handler 都被迫接受一个不适合自己的口径，fetch 的响应内存会被严重低估，OOM 风险从"某个 handler 估错"变成"所有 handler 一起估错"。**委托出去，等于承认"只有 handler 自己知道这次请求要吃多少内存"**。

### 取舍四：调度组切换在限流之前

代价是**限流睡眠、信号量等待、读 body 三段挂起都发生在切换后的组里**。如果切错了组（比如 provider 返回了一个不该用的组），这三段挂起会一起跑错地方，而且症状是"延迟抖动"这种很难归因的东西。

换成"限流和预留之后再切组"会怎样：那三段挂起跑在进入分派时的组里，produce 的突发就会和 fetch 的长轮询抢同一份 CPU。**切组的意义就是把挂起放对地方**，放到挂起之后等于取消这个意义。

## 边界与常见误解

**误解一：以为 `dispatch_method_once` 会调 handler。** 实际它一次都没调。它只做三件与 handler 相关的事：按 key 查表拿调度组覆盖、按 key 查表拿内存估算、把 `request_context` 交给 `client_protocol_state::process_request`。真正调 `handler_interface::handle` 的是 `process_generic`，而它要到 `kafka::process_request` 里才被调用——中间还隔着 SASL 状态检查、会话过期检查、版本区间检查。

**误解二：以为未知 api key 会落到某个默认 handler。** 实际 `handler_for_key` 对三种情况都返回 `std::nullopt`：key 为负、key 超过标准区段且不在保留区、key 在区段内但槽里没注册 handler（比如 34）。`dispatch_method_once` 拿到 `nullopt` 不会报错，它静默走兜底路径（默认调度组、默认内存估算），一直走到 `process_request` 才抛 `Unsupported API`。**"分派阶段"和"拒绝阶段"隔了整个读 body 的过程**，这是读这段代码最容易误判的地方。

**误解三：以为 `scheduling_group_override` 返回空是错误。** 实际 `std::nullopt` 是绝大多数 handler 的正常返回值。`default_scheduling_group_provider` 恒返回空，metadata、api_versions、offset_commit 等 handler 都显式传了它。空的意思是"我不要特殊组"，随后 `dispatch_method_once` 会走"检查默认请求处理组 active"那个兜底分支。

**误解四：以为只有 produce 和 fetch 有调度组覆盖。** 实际覆盖的**能力**是每个 handler 都有的（`handler_interface` 里是纯虚函数），只是目前只有这两个 handler 提供了非空的 provider。`kafka_handler_latency_all` 那个配置也和它无关——那个控的是延迟直方图，不是调度组。

**误解五：以为调度组覆盖是"加"到默认组上。** 实际是**替换**。`co_await ss::coroutine::switch_to(*sg_override)` 之后，这个协程就一直在覆盖组里跑，默认请求处理组对它不再生效。切回去的动作不存在——协程结束就结束了。

**误解六：以为 api key 一定在合法范围内。** 实际它是客户端给的 int16，`parse_v1_header` 只按定长大端读，不校验取值。越界的 key 会在 `_kafka_throughput_controlled_api_keys().at(key)` 那里抛 `std::out_of_range`——因为那个访问器是带检查的 `at` 而不是 `find`。这个异常不在 `process_one_request` 的 catch 白名单里，最终被 `net::is_disconnect_exception` 归成 short read。**"用 at 还是用 find"这个细节决定了越界 key 的失败位置和日志级别**。

**误解七：以为 `request_data.client_id` 和 header 里的 client_id 是同一份数据。** 实际是一次 sstring 拷贝。header 里的是指向 `client_id_buffer` 的 `string_view`，而那个缓冲被 move 进了 `request_context`；`request_data` 要活到响应写完，所以必须自己持有一份。虚拟连接那条路上，`override_client_id` 改的是 `request_context` 里的 header 副本，`request_data` 里那份拷贝已经改不到了——**所以指标和审计里的 client_id 是原始三段式编码，不是拆出来的真实 id**。

**误解八：以为 `throttle_time_ms` 就是这次真正睡了多久。** 实际 `request_context` 收的是 `backpressure_delay`，也就是 `delay.request`；真正睡的是 `delay.enforce`。前者是"告诉客户端你该慢一点"，后者是"上次你没听话，这次 broker 自己补"。两个值在 `throttle_request` 里分别算出，注释明确说第一次判定限流时请求是放行的。

**误解九：以为 `read_iobuf_exactly` 读不够会抛异常。** 实际它在流结束时只是停下来，返回一个不足长度的 `iobuf`。所以"声明了 24 字节但只发 3 字节"这种请求会顺利通过 `dispatch_method_once`，失败发生在 handler 的 `decode` 里（抛 `out_of_range`），最终被归成 short read。**失败位置和产生位置隔了好几层**。

**误解十：以为虚拟连接状态是连接级的。** 实际 `_virtual_states` 是 `connection_context` 上的一个 `chunked_hash_map<virtual_connection_id, lw_shared_ptr<virtual_connection_state>>`，每个虚拟连接一份 `client_protocol_state` 加一把锁。同一个物理连接上的不同虚拟连接可以并发处理，同一虚拟连接内必须串行——**锁的粒度是虚拟连接，不是物理连接**。

**误解十一：以为 `make_lut` 在运行时填表。** 实际 `handlers()` 内部的 `lut` 是 `static constexpr auto`，`make_lut` 用折叠表达式在常量求值阶段把每个 handler 单例的地址写进数组。运行时 `handler_for_key` 只做两件事：`find` 定位槽位、判空。**这张表是不可变的，所以分派路径上没有锁、没有初始化检查**。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/v/kafka/server/connection_context.cc` | `dispatch_method_once` | 抄 request_data、切调度组、限流预留、算 remaining 读 body、构造 request_context、虚拟连接分叉 |
| `src/v/kafka/server/connection_context.cc` | `get_scheduling_group_override` | 按 key 查 handler，有则问它要调度组覆盖 |
| `src/v/kafka/server/connection_context.cc` | `throttle_request` | 算延迟、睡 enforce、抢内存与队列单元、造 tracker 与延迟测量 |
| `src/v/kafka/server/connection_context.cc` | `reserve_request_units` | 二次查表取 memory_estimate，1GB 硬上限，等内存信号量 |
| `src/v/kafka/server/connection_context.cc` | `parse_virtual_connection_id` | 拆 20 字符 xid + 8 字符十六进制连接 id + 真实 client_id |
| `src/v/kafka/server/connection_context.h` | `request_data` | request_key 与 sstring 化的 client_id |
| `src/v/kafka/server/connection_context.h` | `request_resources` | 背压延迟、内存与队列单元、两个延迟测量、tracker、deleter |
| `src/v/kafka/server/handlers/handler_interface.h` | `handler_interface` | 八个纯虚函数的类型擦除接口 |
| `src/v/kafka/server/handlers/handler_interface.h` | `scheduling_group_override` | 返回 optional 调度组，空表示用默认请求处理组 |
| `src/v/kafka/server/handlers/handler_interface.cc` | `handler_base` | 单阶段与两阶段共用的实现，持 handler_info 与函数指针 |
| `src/v/kafka/server/handlers/handler_interface.cc` | `handler_holder` | 每个 handler 类型的 static inline 单例 |
| `src/v/kafka/server/handlers/handler_interface.cc` | `make_lut` | 折叠表达式编译期填 api_key_table |
| `src/v/kafka/server/handlers/handler_interface.cc` | `handler_for_key` | 两段区段内 find 加判空，越界或空槽返回 nullopt |
| `src/v/kafka/server/handlers/handler.h` | `handler_template` | 七个模板参数的 handler 骨架，含 MemEstimator 与 SgProvider |
| `src/v/kafka/server/handlers/handler.h` | `default_scheduling_group_provider` | 恒返回 nullopt 的默认 provider |
| `src/v/kafka/server/requests.cc` | `process_generic` | 用虚函数取版本上下界，越界抛版本不支持异常 |
| `src/v/kafka/server/requests.cc` | `do_process` | 模板版分派，编译期常量上下界，供认证路径使用 |
| `src/v/kafka/server/requests.cc` | `process_request` | 第二次按 key 查表，未知 key 抛 Unsupported API |
| `src/v/kafka/server/requests.cc` | `track_latency` | 只对 produce 与 fetch 开 method_latency |
| `src/v/kafka/protocol/api_key_table.h` | `standard_api_key_table_size` | 70，由 messages.h 的 static_assert 对齐 |
| `src/v/kafka/protocol/api_key_table.h` | `reserved_api_key_table_size` | 1，保留区只有 describe_redpanda_roles |
| `src/v/kafka/protocol/types.h` | `redpanda_api_key_base` | 15000，保留区基址 |
| `src/v/kafka/protocol/api_key_indexed_array.h` | `api_key_indexed_array` | operator[]、at、find 三种访问语义各不同 |
| `src/v/kafka/server/response.h` | `default_memory_estimate` | request_size 乘 2 加 8000 |
| `src/v/kafka/server/server.cc` | `produce_scheduling_group` | 读 use_produce_scheduler_group，关掉则回默认组 |
| `src/v/kafka/server/server.cc` | `fetch_scheduling_group` | 读 use_fetch_scheduler_group，关掉则回默认组 |
| `src/v/kafka/server/server.cc` | `get_request_handler_sg` | 读 use_kafka_handler_scheduler_group |
| `src/v/kafka/server/server.cc` | `convert_api_names_to_key_bitmap` | 把配置里的 api 名字翻成 api_key_table<bool> |

## 参考

- [Redpanda 官方仓库](https://github.com/redpanda-data/redpanda)：本文符号全部出自 `src/v/kafka/server/` 与 `src/v/kafka/protocol/` 两个目录。
- [Kafka 协议文档](https://kafka.apache.org/protocol.html)：api key 与版本的取值、请求信封的字段定义，分派表的尺寸以此为准。
- [Seastar 调度组文档](https://github.com/scylladb/seastar/blob/master/doc/scheduling-group.md)：`ss::scheduling_group` 与 `switch_to` 的语义，对应本文第三步与第十一步。
- [Redpanda 集群配置参考](https://docs.redpanda.com/current/reference/properties/cluster-properties/)：`use_produce_scheduler_group`、`use_fetch_scheduler_group`、`use_kafka_handler_scheduler_group`、`kafka_throughput_controlled_api_keys` 的默认值与可调性。
- [KIP-146：客户端配额与 throttle_time_ms](https://cwiki.apache.org/confluence/display/KAFKA/KIP-146%3A+Client+Quota+API)：`request` 与 `enforce` 两个延迟值的由来，对应本文第四步。

## 与主核 / AI 的关系

主核目前没有"按方法名分派到处理器"的集中入口，各种模模态的请求各自解析。对照这一页，五条工程启示：

1. **分派表要用编译期常量校验，不要用注释约束。** `api_key_table.h` 里那两个 70 和 1 看着像魔法数，但 `messages.h` 的 `static_assert` 会把它们和真实的类型列表对起来。让 agent 写这类表时，必须同时要求它写"表尺寸与类型列表对齐"的断言——否则新增一个条目时的静默越界会在生产上表现为随机错误。
2. **"查表拿不到"要有明确的失败位置。** 这段代码里 `handler_for_key` 返回空有两条完全不同的下游：分派阶段的空是"用默认值继续跑"，校验阶段的空是"抛异常拒绝"。同一个返回值、两种语义，靠调用位置区分——让 agent 改这类代码时，要它明确说出"这个空值在这里意味着继续还是停止"。
3. **资源的寿命要绑到最后一个使用者。** `request_resources` 用 `lw_shared_ptr` 穿过 `request_context` 一路活到响应写完，`request_tracker` 用 RAII 保证计数不泄漏。这类"寿命比函数调用长"的对象，必须有一个显式的持有者，不能靠栈上的临时变量。
4. **可调参数要走 living binding，不要在构造时快照。** 三个调度组开关和吞吐控制位图全是 tunable 的，改配置不需要重连。代价是每次分派多几次间接读——这个代价必须显式承认，而不是假装配置是常量。
5. **越界访问选 `at` 还是 `find` 是一个要写进设计的决定。** 这里吞吐位图用 `at`（越界即抛），分派表用 `find`（越界即空）。两种选择各有理由，但混用时会出现"同一个非法 key 在不同层级表现不同"的现象。让 agent 写容器访问代码时，要它给出选择理由，而不是随手挑一个。
