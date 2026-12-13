---
project: redpanda
feature: topic03
title: 请求限流的三段延迟累加
page_type: feature
schema_version: 2
refs:
  - path: src/v/kafka/server/connection_context.cc
    symbols: [record_tp_and_calculate_throttle, throttle_request, record_request_intake]
  - path: src/v/kafka/server/connection_context.h
    symbols: [delay_t, throttling_state, request_resources]
  - path: src/v/kafka/server/quota_manager.cc
    symbols: [record_produce_tp_and_throttle, throttle_fetch_tp, record_fetch_tp, cap_to_max_delay]
  - path: src/v/kafka/server/snc_quota_manager.cc
    symbols: [get_shard_delays, record_request_receive, record_request_intake, record_response]
  - path: src/v/kafka/server/request_context.h
    symbols: [throttle_delay_ms, has_throttle_time_ms]
  - path: src/v/kafka/server/atomic_token_bucket.h
    symbols: [update_and_calculate_delay, calculate_delay]
---

# 请求限流的三段延迟累加

## 先讲个场景

一个消费者组上线了新版本，十二个实例同时开始拉数据。每个实例的 fetch 请求都不大，证明不了它在捣乱；可十二个实例加起来，单个分片每秒吐出的数据已经超过了这台机器的出口预算，正常 produce 的延迟开始抖动。运维想限流，又怕误伤：限错了会让好端端的客户端被拒、触发重试风暴，限对了又要能说清"到底是谁超了、超了多少"。

Redpanda 的回答不写在 handler 里，写在连接入口。每个请求在被分派、读 body 之前，先在连接上下文里过一遍 `record_tp_and_calculate_throttle`：按 api key 问两个独立的配额源——按身份算的客户端配额，和按整分片算的 SNC 配额——各自得到一对延迟；再把两对延迟逐字段取最大值，合成最终的 `delay_t`。其中一半被原封不动写进响应头交给客户端自己放慢，另一半只在"客户端上次没听话"时由 broker 自己补睡。

这一页要回答三个具体问题：**两个配额源分别用什么字节数记账、合成时为什么是取最大值而不是求和、`throttle_time_ms` 和本连接真正睡掉的时间为什么是两个不同的数**。先把结论放在这里：标题里"三段累加"是旧说法，源码里没有一处加法——是两源各出一对、逐字段取 max，外加 produce 一路与数湖限流再取一次 max。

## 一句话职责

`connection_context::record_tp_and_calculate_throttle` 按 api key 分流：produce 把声明的请求总长喂进该身份的生产令牌桶并与数湖限流取 max，fetch 只读桶算窗口延迟；受吞吐控制的 api 再经 SNC 管理器先记账后读数取入出方向的最大延迟；每路返回值再经 `throttling_state` 换成"上次窗口的剩余（enforce）+ 本次新窗口（request）"，最后两源逐字段与零取 max 合成 `delay_t`，由 `throttle_request` 只把 enforce 睡掉、把 request 存进 `request_resources` 等响应回写——**限流从不拒绝请求，它只改变节奏**。

## 机制是什么

### 它解决什么

四个问题，每一个都对应连接上下文里一段真实代码：

1. **守规矩的客户端不应该被 broker 白天睡觉惩罚**。Kafka 2.0 起的配额语义就是"告诉客户端、让它自己慢下来"，broker 侧的强制睡眠只是补救。`delay_t` 用一对值同时装下这两种语义：`request` 是说给客户端听的，`enforce` 是本连接自己欠的账。
2. **单个客户端和整台机器的压力是两回事**。按身份的配额回答"这个 client_id 发太多了"，按分片和节点的配额回答"这台机器整体入/出太多了"。一个不超身份配额的客户端可能撞上整机上限，反之亦然——所以要两个源独立算、最后取最严的那个。
3. **produce 的输入和 fetch 的输入不对称**。produce 的成本是请求字节，进门就知道确切值，当场记账；fetch 的成本是响应字节，进门时还不知道服务端最终吐出多少，只能在响应发完之后按实际体积补记。入口算延迟、出口记账的非对称是源码里两个方向的真实形状。
4. **限流不能挡住调度组切换和内存准入的顺序**。限流算完、睡完之后才抢内存与队列单元，整个过程跑在分派时已经切好的调度组里；睡掉的 enforcement 会让出本核 CPU，正好是背压想达到的效果。

### 它不解决什么

四条边界，比解决问题更重要：

- **不限准入**。没有任何拒绝路径：超限的结果是延迟被封顶后继续执行。真正的资源拒绝在内存预留那一关（信号量排队等内存），不在限流这一步。
- **没有"第三段"可加**。配额源只有两类：客户端配额与 SNC 配额。produce 路里与数湖 producer 限流取 max 是客户端配额源内部的一次合并，不是独立第三段。本页标题沿用任务命名，正文以源码为准。
- **不按 handler 计费**。身份取自 principal（mTLS 证书、SASL 完成后的登录名，匿名连接取空名字符串）加 client_id 查配额规则；同一个客户端换个 api key 只是换桶，不换身份判定。
- **不保证 enforce 精确等于上次欠账**。enforce 只是旧的 `throttled_until` 距现在的剩余时长，时钟是 lowres 时钟（毫秒级粗粒度），且合成时与 SNC 的 enforce 再取一次 max——它和`request` 之间没有等式关系。

### 上下游是谁

- **上游**：`dispatch_method_once` 造出 `request_data` 后调用 `throttle_request`；后者第一步就是 `record_tp_and_calculate_throttle`。
- **中游**：客户端配额源是 `quota_manager`（produce 与 fetch 各一个入口，令牌桶在 `atomic_token_bucket`）；SNC 源是 `snc_quota_manager`，桶是全节点视角的 `node_quota` 入/出两桶；连接私有的记账本是 `throttling_state`，挂在 `connection_context` 上。
- **下游**：`throttle_request` 睡掉 enforce、预留内存与队列单元后，把 request 存进 `request_resources.backpressure_delay`；`request_context::respond` 在写响应时把它与 handler 自填的 `throttle_time_ms` 取 max 后落盘。响应真正发出后，同一条连接的后续代码用响应体积给 fetch 桶和 SNC 出向桶补记账。

<figure class="wiki-viz" data-viz="t03-delay-synthesis-flow" data-kind="flow-chart" data-title="配额延迟与 SNC 延迟的合成分支"></figure>

## 数据结构长什么样

### delay_t 是一对，不是一个

`connection_context::delay_t` 只有四个成员值得记：类型别名 `clock` 是 `ss::lowres_clock`，静态断言保证它与 `quota_manager::clock` 是同一个时钟；`request` 是"请客户端本次遵守的延迟"，`enforce` 是"本连接必须自己睡掉的剩余延迟"。头文件注释写得很直白：request 按 Kafka 2.0 语义只上报到响应的 throttle_time_ms 字段让客户端侧自己节流，enforce 是"客户端在上次响应里被告知但还没兑现、只好由 broker 补上"的部分。

注意两个字段的单位同为 `clock::duration`，合成时逐字段独立处理，任何一处把两个字段加起来都会立刻错位：返回的 `delay_t` 永远是"最严的 request 配上最严的 enforce"，这个组合里两个值可能来自不同配额源。

### throttling_state 是连接的私账本

`throttling_state` 嵌在 `connection_context` 里，私有三个时间点：`fetch_throttled_until`、`produce_throttled_until`、`snc_throttled_until`。它不挂在配额管理器上——配额管理器按身份和分片共享状态，节流窗口却是每条连接私有的：同一身份的两条连接可以各欠各的账，互不干扰。三个 `update_*_delay` 方法形状完全一致：先返回旧截止时间减现在的剩余时长，再把截止时间设为现在加本次新延迟。换句话说，它把"给客户端的承诺"和"向客户端收的账"拆成了先后两步，源码顺序就是语义本身。

这个结构还有一个容易被忽略的性质：三个截止时间的初值是默认时间点（纪元零点），所以连接上第一条超限请求的 enforce 算出来是很大的负数 duration，合成后被 `std::max` 与零钳住——第一次超限天经地义地 enforce 为零、请求放行。这不是代码疏忽，是注释里明确承认的策略，一会儿第六步会正面讲。

### snc_quota_context 只存豁免与身份

SNC 侧的每连接上下文 `snc_quota_context` 只有两个字段：`_client_id`（可选字符串副本）和 `_exempt` 布尔。含义与命名方向相反，第一次读最容易读反：**`_exempt` 为真表示这条连接命中了某个吞吐控制排除组、被豁免于节点级限流**；没有命中任何组时 `_exempt` 为假，表示照样受节点入/出桶约束。排除组来自配置 `kafka_throughput_control`，未命名的默认组也算一个组。

上下文挂在连接上通过 `std::unique_ptr` 持有，`get_or_create_quota_context` 在连接一生里只建一次，除非 client_id 在中途变化——那时打一条 warn 日志并重建，注释承认"配额行为可能因此不准，但设计假定这种情况不会发生"。新建上下文时用 `config::find_throughput_control_group` 按 client_id 线性查找命中的组，定下 `_exempt`。

### delays_t 只有一个字段

SNC 管理器返回的 `delays_t` 结构体只有一个成员 `request`，默认值零。这不是漏写：SNC 只负责报"本次该节流多少"，至于"上次的账本连接还欠多少"，由连接私有的 `update_snc_delay` 在外层自己推导。也就是说两个配额源的返回值形状不同：客户端配额源没有直接返回结构，连接上下文把裸 duration 包成 `delay_t` 后再套 `throttling_state`；SNC 源返回 `delays_t.request`，连接上下文同样套一层 `update_snc_delay` 才得到完整的 enforce。这层不对称是理解全链的钥匙：**request 在配额源里产生，enforce 在每条连接里产生**。

还有一个配置开关值得单独点名：`kafka_throughput_controlled_api_keys` 默认是 `{"produce", "fetch"}` 两个名字，可运行时改（`needs_restart::no`）。只有表里为真的 api 才进 SNC 分支；这个位图同时在入账、出账、响应后记出向账三处被查，改它等于改三处行为。

<figure class="wiki-viz" data-viz="t03-rate-delay-curve" data-kind="curve-plot" data-title="请求速率与追加延迟的关系"></figure>

## 怎么实现的

### 第一步：按 key 分流，fetch 与 produce 走不同入口

`record_tp_and_calculate_throttle` 函数头先取一个当前时间点 `now`（lowres 时钟），再查 principal。principal 来自 `get_principal()`：有 mTLS 状态取证书主体，SASL 已完成取登录主体，都没有则为空名用户——这个 principal 随后原样传给配额管理器作为身份的一半，另一半是 `request_data.client_id`。

分流只有两条真分支加一个默认零分支：key 是 fetch 时调 `throttle_fetch_tp`，key 是 produce 时调 `record_produce_tp_and_throttle`，其余一切 api 的客户端延迟直接保持零。注意 fetch 入口**不带任何字节数参数**：它只用当前桶状态算窗口延迟，字节数记账发生在响应之后（第七步）。produce 入口则把声明的请求总长 `request_size` 当场喂进桶。两个入口形状不同——一个是"读数"，一个是"写入并读数"——是后面一切不对称的源头。

读数前还有一道总闸：两条客户端入口在配额管理器内部都先判断 translator 是否为空，空则直接返回零延迟。没有配置任何客户端配额时全系统零延迟，这条快路径保证限流默认关闭时成本几乎为零。

<figure class="wiki-viz" data-viz="t03-throttle-sequence" data-kind="sequence-diagram" data-title="记录 tp、算延迟、回写 throttle_time_ms 的往返"></figure>

### 第二步：produce 当场入桶并与数湖限流取 max

produce 分支的 `record_produce_tp_and_throttle` 内部做四件事，顺序不能乱：先按 principal 与 client_id 查 translator 找到命中规则并记一条吞吐探针；規則无限额（`value.limit` 为空）时探针记零延迟后返回；无限额则经 `maybe_add_and_retrieve_quota` 拿到该身份的令牌桶，调 `update_and_calculate_delay(now, bytes)`——先按当前时刻 replenish 补桶，再 grab 本次字节，最后用 `duration_for(deficiency(grab_result))` 把亏空换算成等待时长；最后 `cap_to_max_delay` 把结果钳到配置上限并记探针返回。

回到连接上下文，produce 分支还要把数湖链路的限流取进来：`get_datalake_producer_throttle(client_id)` 在未启用 iceberg 或数湖限流管理器未初始化时直接返回零毫秒，启用后向管理器查询该 client_id 的 producer 延迟。连接层把两者取 max 后才交给 `update_produce_delay`。这就是"三段"说法里唯一像第三段的东西——但它是在客户端配额源内部就地合并的，合并方式仍是 max 不是相加。

封顶在配额管理器内部的 `cap_to_max_delay` 里完成：超过 `max_delay` 配置（毫秒）的延迟被钳到上限、打一条 info 级日志说明被限的 client 与被钳的数值。封顶之后无论限额源怎么继续算，返回值都不超过上限——这是延迟曲线的平台段，也是曲线图里第三、四步的落点。

### 第三步：SNC 先记账后读数，且只有受控 api 才走

SNC 分支的判据是位图查表：`_kafka_throughput_controlled_api_keys().at(request_key)` 为真才进入。这个 `at` 是带边界检查的访问，越界的 api key 会在这里先于 handler 判定抛 `std::out_of_range`——此事 a02 已从分派角度讲过，本页只点明它在限流链上同样存在。默认位图只有 produce 与 fetch，所以其余 api 连 SNC 分支都进不去。

进入后三步是写死的顺序：`get_or_create_quota_context(_snc_quota_context, client_id)` 按当前 client_id 复用或重建上下文（命中排除组则标豁免）；`record_request_receive(ctx, request_size, now)` 把本次声明总长 replenish 并记进节点入向桶（豁免时直接跳过）；`get_shard_delays(ctx)` 读数——豁免返回全零，否则取入向桶与出向桶各自 `calculate_delay()` 的最大值，再用 `max_kafka_throttle_delay` 配置封顶。所以 SNC 的 request 反映的是"整台机器此刻入或出的哪个方向更堵"，与这条连接自身的流量占比无关。

必须区分两个名字极像的记账方法：`record_request_receive` 在限流计算之前调用、真往入向桶里记字节；`record_request_intake` 在 `throttle_request` 返回后才被 `dispatch_method_once` 调用，只往指标探针累流量、**不动桶**。读代码时把两者混为一谈是这段路径最常见的错误来源。

### 第四步：update_* 的旧账新账顺序

三个 `update_*_delay` 是整条链最精妙的 6 行。拿 fetch 为例逐行读：

- 先算 `fetch_throttled_until - now` 作为返回值 `result_enforced`，这是上一次判定留下的截止时间距今的剩余；
- 再把 `fetch_throttled_until` 改写为 `now + new_delay`，new_delay 是本次刚从桶里算出的 request；
- 返回 `result_enforced`。

注意返回值与写入值用的是同一个 `new_delay` 却出现在两个世界：写入的成为下一次的旧账，返回的是上一次的旧账。新旧之间隔着整整一个请求周期。所以对一条连接而言，enforce 永远滞后 request 一拍：本次请求睡的是上次欠的，本次算的留给下次。这个滞后是 Kafka 2.0 语义的核心——第一次超限时剩余时长是纪元初值减现在、为负，合成后被钳零，请求照常放行；下一次请求若在窗口内到达，enforce 恰是上次窗口的剩余，broker 这才自己补睡。

produce 与 SNC 用同一形状，只是各用自己那一列截止时间。连接上下文把三路返回值分别包成 `delay_t` 存进本地变量 `client_quota_delay` 与 `snc_delay`，等待最后合成。

### 第五步：逐字段取 max 合成一对延迟

合成段是四行静态逻辑：`delay_enforce` 取 snc 的 enforce、client 的 enforce、零三者的最大值；`delay_request` 取两路 request 与零的最大值；任一非零时打一条 trace 日志把两路 request 与 enforce、key、request_size 一同记下（这条日志是排障时唯一能一眼看出"哪一路在限"的现成证据）；最后组装 `delay_t{.request, .enforce}` 返回。

逐字段取 max 而非求和，是这条链的定义性决策。语义上两种配额是"同一条连接的两个独立约束，谁更严谁说了算"，不是"两个惩罚叠加"。求和的后果是双重受限的客户端被罚两次，而同一台机器替它承担的其实是一次排队。源码把这点写在了合成代码的形状里，没有注释替读者总结——读到 `std::max` 的初始化列表时，应当直接读出"取严"两个字。

### 第六步：throttle_request 睡 enforce、存 request、再预留资源

`throttle_request` 拿到 `delay_t` 后只做三件与限流相关、其余留给资源预留的事：enforce 大于零时打 trace 日志并 `co_await ss::sleep_abortable(delay.enforce, abort_source().local())`——真睡，且可被连接中止源打断，关连接时不会把这条协程钉在睡眠里；随后抢内存单元（经 `reserve_request_units` 委托 handler 估算）与队列单元；最后组装 `request_resources`，其中 `backpressure_delay` 字段原样存入 `delay.request`。

函数头注释把这套顺序的意图写明了：当限流第一次被判定出来时，请求放行，只有后续请求被延迟，与 Kafka 2.0 的策略相同——响应里的 throttle_time_ms 让客户端能区分"被节流的延迟"和"真实处理延迟"，而延迟被推迟到后续消息上，背压才真正生效。这里再强调一次：睡的是 enforce，留给响应的 request，两者从这里分道扬镳，直到响应回写那一刻才在同一字段上汇合（取 max）。

### 第七步：响应回写与事后记账

request 的后半程挂在请求上下文上：`request_context` 构造时收到独立的 `throttle_delay` duration 值并存为成员，`throttle_delay_ms()` 把它向下取整成毫秒。handler 收尾调用 `respond` 时，模板逻辑用 `has_throttle_time_ms` 概念检测响应类型：凡响应数据带该字段的，框架自动把成员值与 `throttle_delay_ms()` 取 max 后写入响应。所以响应头里最终落盘的数是"连接层 request 与 handler 自填 throttle 之较大者"——handler 侧其他延迟来源（如分区变更配额在 create/delete topics 路径算出的 resp_delay）不会被连接层的值覆盖，而是与它竞争取严。

fetch 的字节数在响应发出后才补记（这是与 produce 的最大结构差异）：`do_process_responses` 在响应按序写出前，若 key 为 fetch，用 `response_size`（响应全部散列字节数，含响应头而非业务负载）调 `record_fetch_tp` 把字节记进该身份的 fetch 桶——这个桶随即影响下一次 fetch 的 `throttle_fetch_tp` 读数。SNC 出向桶在同一位置用相同的 `response_size` 记账（受控 api 才记）。源码注释诚实地承认了这套事后记账的代价：出向令牌桶的效果永远晚一个请求、压力下会多透支一轮。读 a03 时记住这句注释，它是曲线图封顶段之外唯一需要背下来的源码原话。

## 一次操作里数据怎么变

### 一个 produce 请求走完全程（第二条请求）

设定：同一连接上的第二条 produce 请求，声明总长 4096 字节（value 记 4KB 口径便于读表）。客户端配额规则给该身份配了 produce 上限，数湖限流未启用；SNC 未豁免、位图受控；上条请求已把窗口推到"距今还剩 25ms"。

| 步 | 动作 | 客户端源 | SNC 源 | throttling_state 变化 | 合成 delay_t |
|---|---|---|---|---|---|
| 0 | 入口：now=第 1 次判定后 10ms 处 | 无 | 无 | produce_throttled_until 距 now 剩 25ms | 无 |
| 1 | produce 入口喂 4096 字节，桶 grab 后返回 30ms 已封顶 | request 30ms | 未问 | 未动 | 无 |
| 2 | 数湖限流返回 0，与 30ms 取 max 得 30ms | 维持 30ms | 未问 | 未动 | 无 |
| 3 | SNC 先记 4096 进 in 桶，再读入/出 max 得 20ms | — | request 20ms | 未动 | 无 |
| 4 | update_produce_delay：返回旧剩余 25ms，新窗口置 now+30ms | enforce 25ms、request 30ms | — | produce 列更新 | 无 |
| 5 | update_snc_delay：返回旧剩余（假设 0ms），新窗口 now+20ms | — | enforce 0ms、request 20ms | snc 列更新 | 无 |
| 6 | 逐字段 max：request=max(30,20)=30，enforce=max(25,0)=25 | — | — | — | request 30 / enforce 25 |
| 7 | throttle_request 睡 enforce 25ms，再抢内存、造 tracker | — | — | — | request 30 存入 backpressure_delay |
| 8 | handler 执行，respond 时 throttle_time_ms=max(自填, 30ms) | — | — | — | 响应带 30ms |
| 9 | 响应发出后若为 fetch 才记账；produce 不再记 | — | — | — | — |

四点值得盯住。**第 1 步返回的 30ms 还没有变成任何 enforce**，它要到第 4 步才被写进窗口。**第 6 步的 max 决定这条请求只受更严一侧管辖**，另一侧的 20 与 0 被直接丢弃，不是被累加。**第 7 步真睡的 25ms 与第 8 步回写的 30ms 毫无关系**，前者是上条欠的、后者是这条新算的。**第一条同类请求会少走第 7 步**（enforce 为负被钳零、不睡），但第 8 步的 30ms 回写一模一样。

### 同一个请求换几个括弧会怎样

- **key 换成 fetch（同总长 4096）**：第 1 步改走 `throttle_fetch_tp`，它不接字节参数、只 `update_and_calculate_delay(now)` 用默认的 grab(0) 读上次响应攒下的桶亏空，得到的是"上次响应发太多攒下的窗口延迟"。记账移到第 9 步：本次响应按实际体积 `response_size` 入桶。所以 fetch 的限流反应比 produce 慢一拍，却更贴近真实出口流量。
- **key 换成 metadata**：两路都不进：客户端源只有 fetch/produce 两个分支命中，SNC 位图默认不含 metadata。两路 request 与 enforce 皆为零，synthesis 直接返回全零，资源预留照常进行——metadata 请求永远不被限流睡掉，这是配置默认值的直接后果而非代码中的 api 特判，改位图即可让它进 SNC 分支（但客户端源仍不认它）。
- **client_id 命中 SNC 排除组**：SNC 上下文 `_exempt` 置真，记账与读数全部短路为零；客户端源不受影响，照常按身份限流。排除的只是节点级那一档，注释里"excluded from node-wide limits are still subject to client-specific limits"把这层关系写死了。
- **客户端没有配任何配额规则**：translator 命中但规则无限额，两条客户端入口都直接返回零；SNC 若受控仍独立生效。所以"无客户端配额"不等于"无限流"，它只关了一源。
- **数湖限流启用且返回 50ms**：第 2 步取 max 后客户端源 request 从 30 变 50，第 4 步新窗口相应推远；enforce 本条仍是旧剩余 25ms 不变，50ms 的影响要到下一条请求才以 enforce 形式出现。
- **本连接是该身份的第一条连接、且上次窗口在另一条连接上**：throttling_state 是连接私有的，另一条连接的窗口对这条毫无影响——同一身份两条连接并发时 enforce 各算各的，总 enforcment 反而比单连接多一次首请求放行。这是设计接受的松弛，不是 bug。

## 关键取舍

### 取舍一：两源取 max 而不是求和

代价是**双重受限的连接只执行最严的一侧**。客户端配额说等 30ms、节点配额说等 20ms，连接最终被告知 30ms，节点压力里那 20ms 的约束事实上被身份配额吸收了。运维想单独观察某一侧的效应时，响应头只能看到 max 看不到分量，必须靠合成段那条 trace 日志回溯。

换成求和会怎样：延迟可预测性消失（两个上限毫秒值加起来没有任何配置项能单独解释），且节点级压力大时客户端配额的正常延迟会被放大成双倍惩罚。**max 的语义是"瓶颈只有一个"**，这与令牌桶串联在网络路径上的实际瓶颈模型一致，求和对应的是两段串联排队，与本系统拓扑不符。

### 取舍二：第一次超限放行、惩罚推迟一条请求

代价是**每个新窗口都有一条请求免费通过**。一个从未被限过的客户端全速打进来，第一超限请求不睡只回写；窗口期内后续请求才补睡。突发流量的第一个请求总是漏网，这是这套语义主动接受的结果，注释与 Kafka 2.0 的做法相互印证。

换成第一次就睡会怎样：broker 必须在同一请求里既算出延迟又执行它，客户端永远分不清"这次慢是限流还是处理慢"，Kafka 2.0 以来依赖 throttle_time_ms 做自适应退避的客户端逻辑全部失效。**用一条请求的延迟换客户端可观测性**，是这条取舍的核心，a02 里 `backpressure_delay` 命名（是回给客户端的背压值、不是已执行的睡眠）正源于此。

### 取舍三：fetch 事后按响应体积记账

代价是**限流永远晚一个响应**。响应体积决定了下一次窗口，本轮的节流决定于上一轮实际发出了多少；源码注释进一步承认出向桶在压力下会多透支一轮负值。想让 fetch 在入口精确预扣，就必须先知道 handler 会吐多少——而那取决于日志里有什么，入口根本算不出来。

换成入口按请求 size 记账会怎样：fetch 请求体通常很小、响应可能巨大，用请求字节预扣等于用错误的数限流，桶永远追不上真实出口。所以这条取舍不是偷懒而是**唯一诚实的记账点**：produce 入口字节即成本，fetch 出口字节才是成本，两个方向各在自己能测到真实值的地方记账。

### 取舍四：enforce 睡在连接协程里而不占用专用线程

代价是**这条连接在此期间不读下一条请求**。睡眠占用的是连接所在核的协程槽位，读循环被推迟；节流强度越大、这条连接的处理节奏越慢——这正是背压想要的，但它同时意味着一条被限连接在长睡期间对同核其他连接无影响（每核独立调度）、却对本连接上排队的所有请求一并延迟。

换成专用睡眠线程池会怎样：多一层投递与唤醒开销，且睡眠中的请求与后续请求读入顺序之间还要做同步。**`sleep_abortable` 加中止源打断**已经覆盖了关连接时的清理需求，专用线程池的收益仅剩"本连接读循环不等睡"——但那恰恰与背压目的相悖。

## 边界与常见误解

**误解一：以为三段延迟相加。** 实际没有加法。客户端源与 SNC 源各自产出一对 request/enforce，合成段对两个字段分别与两源的值及零取 max；produce 路与数湖限流的合并同样是 max。"三段累加"是命名沿袭，源码里没有任何一处把两段秒数相加。

**误解二：以为 `throttle_time_ms` 就是这次真睡了多久。** 实际响应头里写的是 `delay.request`（经 handler 自填值取 max），真睡的是 `delay.enforce`。两个值的来源、时刻、归属完全不同：request 是本次刚算的、enforce 是上次欠的。排障时拿响应头数值去对连接日志里的 sleep 时长，必然对不上。

**误解三：以为第一次超限就会被睡。** 实际第一次超限时 enforce 来自纪元初值的负剩余、被钳为零，请求放行，只有响应头带上新的 request 供下次收账。迟到的惩罚是设计本体——本连接第一条被限请求的真实症状是"没感觉到延迟、但下次请求变慢了"。

**误解四：以为 fetch 与 produce 在入口都按请求字节记账。** 实际 produce 入口当场喂字节，fetch 入口一个字节都不接（`throttle_fetch_tp` 的签名里没有 bytes），它的桶靠响应发出后的 `record_fetch_tp(response_size)` 在出口侧填充。两条入口的代码形状完全不同，合并读会以为是疏漏，其实是成本可测时刻不同。

**误解五：以为 _exempt 为假表示被豁免。** 实际方向相反：命中排除组才 `_exempt` 为真、SNC 全零；未命中任何组为假，照常受节点桶约束。变量名里的 exempt 指"被排除在节点限额之外"，初读极易反。

**误解六：以为 `record_request_intake` 也往桶里记字节。** 实际它只累加探针计数（`rec_traffic_in`），真进桶的是它同名近亲 `record_request_receive`。两者在限流前后各出现一次，名字只差两个词、职责天壤之别。

**误解七：以为限流会拒绝请求、返回错误码。** 实际全链无拒绝分支：超限得到封顶后的延迟、继续执行；无配额规则得到零延迟、继续执行；enforce 睡眠可被连接中止打断、但那退化为断连而非业务错误。唯一"拒绝"意味的关卡是内存信号量排队，它表现为变慢不表现为失败。

**误解八：以为 SNC 延迟的 enforce 在 SNC 管理器里产生。** 实际 `delays_t` 只有一个 request 字段，enforce 由连接私有的 `update_snc_delay` 在外层用旧窗口推导。配额源只报本次值、连接负责跨请求记账，分工在源码结构里一目了然。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/v/kafka/server/connection_context.cc` | `record_tp_and_calculate_throttle` | 按 key 分流两源、逐字段 max 合成 delay_t |
| `src/v/kafka/server/connection_context.cc` | `throttle_request` | 睡 enforce、预留资源、把 request 存入 backpressure_delay |
| `src/v/kafka/server/connection_context.cc` | `record_request_intake` | 分派后只记探针、不动桶的 intake 记账 |
| `src/v/kafka/server/connection_context.h` | `delay_t` | request 与 enforce 一对延迟的定义与 Kafka 2.0 注释 |
| `src/v/kafka/server/connection_context.h` | `throttling_state` | 每连接三个 throttled_until 与旧账新账顺序 |
| `src/v/kafka/server/connection_context.h` | `request_resources` | backpressure_delay 的最终落点 |
| `src/v/kafka/server/quota_manager.cc` | `record_produce_tp_and_throttle` | produce 当场入桶并封顶返回延迟 |
| `src/v/kafka/server/quota_manager.cc` | `throttle_fetch_tp` | fetch 入口只读桶、不接字节地算窗口延迟 |
| `src/v/kafka/server/quota_manager.cc` | `record_fetch_tp` | 响应后按 response_size 补记 fetch 桶 |
| `src/v/kafka/server/quota_manager.cc` | `cap_to_max_delay` | 把客户端源延迟钳到 max_delay 平台 |
| `src/v/kafka/server/quota_manager.h` | `quota_manager` | 按身份配额的 peering 分片服务与三类桶 |
| `src/v/kafka/server/snc_quota_manager.cc` | `get_shard_delays` | 入/出桶取大后以节点上限封顶 |
| `src/v/kafka/server/snc_quota_manager.cc` | `record_request_receive` | 限流计算前真入 in 桶的 receive 记账 |
| `src/v/kafka/server/snc_quota_manager.cc` | `record_request_intake` | 只记探针的 intake，两名同族职责迥异 |
| `src/v/kafka/server/snc_quota_manager.cc` | `record_response` | 响应后记 eg 桶的出向补账 |
| `src/v/kafka/server/snc_quota_manager.h` | `snc_quota_context` | 每连接 client_id 与豁免标记 |
| `src/v/kafka/server/request_context.h` | `throttle_delay_ms` | request 转毫秒的响应回写入口 |
| `src/v/kafka/server/request_context.h` | `has_throttle_time_ms` | 响应类型带 throttle 字段时的自动回写概念 |
| `src/v/kafka/server/atomic_token_bucket.h` | `update_and_calculate_delay` | replenish 后 grab 并换算亏空等待 |
| `src/v/kafka/server/atomic_token_bucket.h` | `calculate_delay` | SNC 读数用的 grab(0) 只读计算 |

## 参考

- [Redpanda 官方仓库](https://github.com/redpanda-data/redpanda)：本文全部符号出自 `src/v/kafka/server/` 的连接上下文、quota_manager 与 snc_quota_manager 三个文件。
- [KIP-146：Client Quota 与 throttle_time_ms](https://cwiki.apache.org/confluence/display/KAFKA/KIP-146%3A+Client+Quota+API)：request/enforce 双值语义与"先告知、后补睡"的 Kafaka 2.0 配额模型出处。
- [Redpanda 集群配置参考](https://docs.redpanda.com/current/reference/properties/cluster-properties/)：`kafka_throughput_controlled_api_keys` 默认两个 api、`kafka_throughput_control` 排除组与 max_delay 上限的默认值。
- [Kafka 协议文档](https://kafka.apache.org/protocol.html)：各 api 响应中 `throttle_time_ms` 字段的协议定义（本页自动回写依赖该字段存在）。

## 与主核 / AI 的关系

对照这一页，五条工程启示写给将来改限流代码的人（含 agent）看：

1. **"累加"两个字必须能数出加法出现在哪一行。** 标题叫三段累加、源码全是 max——命名与实现不一致时，以实现为准并在文档里点破。让 agent 写配额代码时，先要求它写出合成公式再谈命名。
2. **记账点要跟着"真实成本何时可知"走，不要跟着代码顺手的位置走。** produce 在入口、fetch 在出口，是成本可测时刻决定的两处入账点，强行统一到入口等于系统性低估 fetch 出口。
3. **"本对象自己欠的账"与"全局桶的当前态"必须分开存储。** throttling_state 按连接私有、桶按身份或节点共享——混存会出现一条连接受其他连接历史影响的隐蔽耦合。
4. **回写字段与真实睡时长要分名。** backpressure_delay 存的是回给客户端的值而非已执行睡眠；命名时就把二者分开，排障日志才不会张冠李戴。
5. **封顶是限流的必需品而非优化。** 没有 cap_to_max_delay 与节点上限两道钳位，延迟曲线无平台、客户端 pacing 计算无上界。让 agent 实现任何"按速率算等待"的逻辑时，默认要求它同时给出封顶点。
