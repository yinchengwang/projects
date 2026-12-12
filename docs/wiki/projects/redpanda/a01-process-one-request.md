---
project: redpanda
feature: process-one-request
title: process_one_request 的包长校验与头部解析
page_type: feature
schema_version: 2
refs:
  - path: src/v/kafka/protocol/flex_versions.cc
    symbols: [parse_size, parse_size_buffer, parse_tags, is_flexible_request]
  - path: src/v/kafka/protocol/wire.h
    symbols: [decoder, read_int16, read_int32]
  - path: src/v/kafka/server/protocol_utils.cc
    symbols: [parse_header, parse_v1_header]
  - path: src/v/kafka/server/protocol_utils.h
    symbols: [malformed_header_exception]
  - path: src/v/kafka/server/request_context.h
    symbols: [request_header, request_header_size]
  - path: src/v/kafka/server/connection_context.cc
    symbols: [process_one_request, dispatch_method_once, handle_auth_v0]
---

# process_one_request 的包长校验与头部解析

## 先讲个场景

你接手一个 Kafka 集群，某天监控上出现一条曲线：某个 broker 的 RSS 在几十秒里涨到宿主内存上限，然后被内核 OOM 杀掉。重启之后同样的事再来一遍，来请求的客户端本身看起来"正常"，因为它确实在按 Kafka 协议发请求——只是每个请求都声明了一个荒谬的长度。

这条事故的形状很经典：**在读任何内容之前，服务端必须先决定"我准备为这个请求分配多少内存"**。而客户端是唯一的信息源，它说了算。如果你相信它，一个 4 字节的整数就能让你的进程申请到 2GB；如果你完全不信它，你就没法知道该读多少字节才能把这条请求从字节流里切出来。Kafka 协议把这 4 个字节放在每条请求的最前面，就是这个尴尬处境的产物。

所以任何一个 Kafka 兼容的 broker，它的读循环第一步都不是"解析请求"，而是"读长度、判上限、再解析"。Redpanda 把这一步写成了 `connection_context::process_one_request`。这个函数不长，但它同时管着四件互不相同的事：把 4 字节长度读出来并和配置上限比一次；在认证的特殊阶段把报文从"普通请求"的轨道上劫走；把固定 10 字节的 v1 请求头拆成 api key、版本、correlation id 和 client_id；以及决定一次解析失败是"安静地结束这条连接"还是"抛异常把连接掀掉"。

这一页要讲的就是这四件事。看完之后你会明白：为什么 `parse_size` 必须排在 `parse_header` 前面，为什么超长请求在解析之前就被拒绝（而不是解析完再判），为什么老版本 SASL 客户端发来的字节流不能当成普通请求来读，以及为什么一个坏的 `client_id` 会让连接直接被 `shutdown_input` 而不是回一个 Kafka 错误码。

## 一句话职责

`process_one_request` 从连接输入流里先读 4 字节长度前缀并与 `kafka_request_max_bytes` 比较（超限直接抛 `invalid_request_error`），在 SASL v0 握手阶段把报文劫去 `handle_auth_v0`，否则调 `parse_header` 解析 10 字节定长头加可选的 `client_id` 与 tagged fields，落探针与连接属性后把请求交给 `dispatch_method_once`——**长度校验、头部解析、分派三步顺序固定，且都发生在读取请求体之前**。

## 机制是什么

### 它解决什么

四个具体问题，每一个都对应一类真实故障：

1. **不可信的长度字段**。Kafka 的每条请求以 4 字节大端整数开头，表示"后面还有多少字节"。这个数字完全由客户端给出，服务端在读到它的时候对它一无所知。`process_one_request` 读完立刻和配置项 `kafka_request_max_bytes`（默认 100 MiB，可运行时调整）比一次，超了就抛异常。**关键在"立刻"**：此时请求体一个字节都还没读进内存，所以拒绝的代价是零分配的。
2. **认证阶段不是普通请求**。Kafka 有个历史包袱：SASL 握手的 v0 版本之后，客户端发的不再是带 request 信封的请求，而是一段裸的、只有长度前缀的认证字节。如果服务端按普通请求去解析它，会把认证数据的头几个字节当成 api key 和版本，解析出一堆垃圾。`process_one_request` 用一个三条件判断把这段字节流劫走，手工包成一个合成的 `sasl_authenticate` 请求再走正常流程。
3. **头的形状随版本变**。Kafka 请求头有两个世代：v1 是固定 10 字节加一个 int16 长度前缀的 client_id；v2（KIP-482 的 flexible 版本）在 client_id 之后还跟着一段 tagged fields。同一个 api key 的低版本用 v1、高版本用 v2，所以解析头必须先拿到 key 和 version，才能决定要不要继续读 tags——这是一个"解析到一半才知道要解析什么"的自依赖结构。
4. **解析失败要分级处置**。有的失败意味着"这条连接没救了"（头都拼不出来），有的意味着"这次请求不合法但连接还能用"，还有的意味着"客户端只是断开了"。把这三种混成一种，要么会误杀正常连接，要么会让坏连接长期占着资源。

### 它不解决什么

四条边界，说清楚才不会误读这段代码：

- **不校验请求体的内容**。`process_one_request` 只处理"信封"：长度、头、tagged fields。真正的请求体（produce 的批次、fetch 的 partition 列表）要到 `kafka::process_request` 里由各 api 的 handler 调 `decode` 才被解释。所以"包长校验通过"只意味着大小合理，不意味着内容合法。
- **不做内存配额**。长度上限是一道粗筛，真正的内存预留发生在 `dispatch_method_once` 调 `throttle_request` 之后的 `reserve_request_units` 里：按 handler 的 `memory_estimate` 或默认的 `size * 2 + 8000` 去抢一个信号量。两道关卡口径不同——前者防"单请求过大"，后者防"并发请求合起来过大"。
- **不保证请求体一定读满**。`read_iobuf_exactly` 在流提前结束时只是停下来，返回一个短的 `iobuf`，不抛异常。短读的后果被推给下游 decoder，由它在解字段时抛 `out_of_range`。
- **不负责选 handler**。它只把 key 和 version 记进探针与属性，真正的"按 key 找 handler、按版本选处理逻辑"在 `dispatch_method_once` 与 `kafka::process_request` 里完成。

### 上下游是谁

- **上游**：`connection_context::process` 是一个 `while (true)` 循环，每轮先问 `is_finished_parsing()`（输入流 EOF 或中止源已触发），没结束就调一次 `process_one_request`。所以这个函数是"一条连接上的一次读事务"的边界。
- **下游**：正常路径交给 `dispatch_method_once`；认证路径交给 `handle_auth_v0`；两者最终都汇到 `client_protocol_state::process_request`。
- **邻居**：`net::connection` 提供带缓冲的 `ss::input_stream` 和 `shutdown_input`；`net::server_probe` 与各 api 的 `handler_probe` 收集字节数与损坏计数；`config::binding` 让上限是活的而不是快照。

<figure class="wiki-viz" data-viz="por-read-parse-dispatch" data-kind="sequence-diagram" data-title="一次读事务的往返：parse_size 先于 parse_header，body 在分派里才被读"></figure>

## 数据结构长什么样

### 四字节长度前缀不属于任何结构体

Kafka 的长度前缀没有对应的 C++ 类型，它就是 `protocol::parse_size` 的返回值：`std::optional<size_t>`。三个语义都压在这个返回值上：

- `std::nullopt` 表示"流到这里结束了"，读到 0 个字节。
- 一个非负的 `size_t` 表示"这条请求后面还有这么多字节"，**包含请求头和请求体，不包含这 4 字节自己**。
- 负数不是错误码，而是异常：`parse_size_buffer` 解出 `int32_t` 后判 `size < 0` 就抛 `invalid_buffer_size_exception`。

为什么用 `optional` 而不是用 `ssize_t` 加负值约定：因为"EOF"和"长度为负"是两件完全不同的事，一个应该安静收场，一个应该算协议违规。用同一个返回类型承载两种语义，调用方迟早会把 `-1` 当成 EOF 顺手 `return` 掉。

### v1 头的固定区正好 10 字节

`request_header_size` 是一个 `inline constexpr auto`，由四项 `sizeof` 相加得出：两个 `int16_t`（api key、api version）、一个 `correlation_id::type`（`int32_t`）、再加一个 `int16_t`（client_id 长度）。加起来 10 字节。这个常量在三个地方被用到，且必须一致：`parse_v1_header` 用它决定读多少；`dispatch_method_once` 用它算剩余长度；页面上的示例也算它。

字段顺序就是 Kafka 协议定义的顺序，全部大端，按 0 起算的偏移排：key 占偏移 0 到 1、version 占 2 到 3、correlation 占 4 到 7、client_id 长度占 8 到 9。

### request_header 是三态而不是四个字段

`request_header` 结构体里值得注意的是 `client_id` 与 `client_id_buffer` 这一对，以及 `tags` 与 `tags_size_bytes` 这一对。

`client_id_buffer` 是 `ss::temporary_buffer<char>`，持有真实字节；`client_id` 是 `std::optional<std::string_view>`，指向那块缓冲。**两者分开是为了让"没有 client_id"和"client_id 是空串"能被区分**：

| client_id 长度字段 | `client_id` | 含义 |
|---|---|---|
| `-1` | `std::nullopt` | 客户端显式表示不带 client_id |
| `0` | 指向空串的 `string_view` | 客户端带了一个空 client_id |
| 正数 | 指向该长度的缓冲 | 正常情况 |
| 其他负数 | — | 抛 `malformed_header_exception` |

这张表是这段代码里最容易被读错的地方：`-1` 和 `0` 在字节层面只差一位，在语义上是"缺席"和"空值"的区别。很多下游逻辑（比如 MPX 虚拟连接的判定、按 client_id 做配额归属）依赖这个区别。

`tags` 那边用的是另一种"三态"技巧：`std::optional<tagged_fields>` 为空表示"没有 tag"，而 `tags_size_bytes` 为 0 时 `is_flexible()` 返回假。注意这两者不等价——一个 flexible 请求完全可以带 0 个 tag，此时 `tags` 是 `nullopt` 但 `tags_size_bytes` 是 1（那一个字节是"tag 数量为 0"的 varint）。**所以判断"是不是 flexible 头"要看 `tags_size_bytes`，不能看 `tags` 有没有值**。

<figure class="wiki-viz" data-viz="por-header-layout" data-kind="struct-layout" data-title="request_header 的字节布局：10 字节固定区、client_id 的长度前缀、可选的 tagged fields"></figure>

### 连接属性里的三个账本

`process_one_request` 会往 `_attributes`（`connection_attributes`）里记三样东西，它们都是"最近一次"或"累计"意义上的状态，而不是请求级临时变量：

- `last_client_id`：`last_value` 类型，只保留最近一次非空更新。运维接口上的 `client_id` 字段就是它。
- `api_versions`：`chunked_hash_map<api_key, api_version>`，记录这条连接用过哪些 api、以及见过的**最高**版本。`record_api_version` 的实现是 `try_emplace` 加一句 `it->second = std::max(it->second, version)`——**不是后写覆盖，是取最大值**。所以一个客户端先用高版本再用低版本，账本上留下的是高的那个。
- `in_flight_requests`：`in_flight_request_tracker`，内部是一个最多 5 条的 `std::deque` 采样队列加一个总数计数。`record_begin_request(key)` 在这里调，与响应侧的 `record_end_request()` 配对。

## 怎么实现的

### 第一步：循环入口先问"还该不该继续读"

`connection_context::process` 的结构极简：先把当前协程切到 `_server.get_request_handler_sg()` 这个调度组，然后进 `while (true)`，每轮第一件事是 `is_finished_parsing()`。这个判断是 `conn->input().eof() || abort_requested()` 的短路或——输入流到底了，或者中止源被触发（连接关闭、进程退出、SASL 会话被吊销都走这条路），循环就 `break`。

**为什么先切调度组再进循环**：整个读路径（读长度、解析头、读 body）都在请求处理调度组里跑，这样连接层的 I/O 就不会和内部 raft 复制之类的关键工作抢同一个调度组的 CPU 配额。后面 `dispatch_method_once` 里还可能再切一次——如果某个 handler 提供了 `scheduling_group_override`，那一次只覆盖该 handler 的执行。

### 第二步：parse_size 只读 4 个字节

`protocol::parse_size` 的实现只有几行，但它把"读完就返回"和"读不满怎么办"分得很清楚：

```
auto buf = co_await src.read_exactly(sizeof(int32_t));
if (!buf) {
    co_return std::nullopt;
}
co_return parse_size_buffer(std::move(buf));
```

`read_exactly` 在流已经结束、一个字节都读不到时返回一个空的 `temporary_buffer`，所以 `!buf` 就是 EOF 判据。拿到 4 个字节之后才是 `parse_size_buffer`：包成 `iobuf`、造一个 `protocol::decoder`、`read_int32()`、判负。

`decoder::read_int32()` 底下是 `iobuf_parser::consume_be_type<int32_t>()`，最终落到 `io_iterator_consumer::consume_to`——它会检查"实际消费的字节数是否等于要求的字节数"，不等就 `throw_with_backtrace<std::out_of_range>`。这条路径的存在意味着**半条长度前缀会以 `out_of_range` 的形式冒出来**，而不是被 `!buf` 吃掉。这个区别在最后一步的分类里会用到：连接层把 `out_of_range` 归成 "short read"，把 `parsing_exception` 归成 "parse error"，两者日志级别不同。

### 第三步：超限在解析之前就抛

读完长度，`process_one_request` 立刻做三件事：给连接的 `request_count` 记一次数；`if (sz.value() > _max_request_size())` 判断；超了就抛 `net::invalid_request_error`，消息里带上实际大小和配置值。

**这个顺序是不可交换的**。如果把比较挪到解析头之后、或挪到读 body 之后，攻击面就变了：解析头要读 `client_id`（长度也由客户端给），读 body 要按 `sz` 分配内存。先比上限，等于在碰任何变长字段之前就把上界钉死。这也是为什么这一段代码被放在 `parse_header` **之前**、而不是和其他校验凑在一起。

上限本身是 `config::binding<uint32_t>`，绑在 `kafka_request_max_bytes` 上，默认 `100_MiB`，标注 `needs_restart = no`、`visibility = tunable`。用 binding 而不是构造时拷贝一个 `uint32_t`，效果是**改配置不需要重连**：下一次 `_max_request_size()` 调用就拿到新值。代价是这个判断不能被优化成一次性的常量折叠，每请求都要读一次。

顺带说一句：这里超限的处置方式是**抛异常而不是回错误响应**。原因是此时连 api key 都还不知道，没法构造一个带 correlation id 的响应——你没法告诉一个还没解析出信封的客户端"你的信封太大了"。

### 第四步：SASL v0 在这里掉头

紧跟在上限判断之后，有一个用 `unlikely(...)` 包起来的三条件判断：

```
sasl()
&& sasl()->state() == security::sasl_server::sasl_state::authenticate
&& sasl()->handshake_v0()
```

三个条件缺一不可：这条连接启用了 SASL；当前状态是"正在认证"；并且握手用的是 v0 版本。全真就把控制权交给 `handle_auth_v0(*sz)`，并把这个调用包在 try/catch 里——出错时记一条 info 日志然后 `conn->shutdown_input()`。

`handle_auth_v0` 做的是"把裸字节包成正规请求"的翻译工作，值得单独看：

1. 先判 `size > 256_KiB`，超了抛 `runtime_error`。注意这个 256 KiB 是**认证报文自己的上限**，和 `kafka_request_max_bytes` 是两个独立阈值——认证报文再大也不该占满 100 MiB 的配额。注释解释了为什么敢定这么小：正常认证交换的是哈希与 nonce，本来就很小，这个值只是"非常宽松的安全上界"。
2. `read_iobuf_exactly(conn->input(), size)` 把整段认证字节读进来，塞进 `sasl_authenticate_request.data.auth_bytes`。
3. 用 `protocol::encoder` 按 version 0 把它 encode 成一个合法的请求体 `iobuf`。
4. 手工构造 `request_header{.key = sasl_authenticate_api::key, .version = version}`，**correlation 和 client_id 都是默认值**（0 和 `nullopt`）——因为裸认证报文里本来就没有这些字段。
5. 调 `kafka::process_request`，等响应，decode 出 `sasl_authenticate_response`，检查 `error_code`，再检查 SASL 状态是否已经变成 `failed`。
6. 最后把 `response.data.auth_bytes` 写回连接——注意**只写认证字节，不写 response 信封**，因为对端期待的就是裸字节。

这一整套的存在理由写在注释里，指向一个上游 issue：SASL v0 的报文没有信封，为了让"认证"和"普通请求"复用同一条处理链，只能在入口处伪造一个信封。**`process_one_request` 是唯一知道这个例外的地方**，再往里走，`sasl_authenticate` 就是一个普通的 api key。

### 第五步：parse_header 读定长 10 字节

回到正常路径：`auto h = co_await parse_header(conn->input(), sz.value())`，返回 `std::optional<request_header>`。

`parse_header` 先调 `parse_v1_header`，后者第一件事是 `read_exactly(request_header_size)`——固定 10 字节，不看 `sz`。读完之后判 `src.eof()`：如果流刚好在这里结束，返回 `std::nullopt`。**注意这不是错误**：调用方看到空 `optional` 只记一条 debug 日志、给 `header_corrupted` 探针加一、然后 `co_return`，连接并不会被关掉。语义是"客户端发完长度就断了"，属于可以安静收场的断连。

拿到 10 字节之后，造 `protocol::decoder`，按顺序 `read_int16()`（key）、`read_int16()`（version）、`read_int32()`（correlation）、`read_int16()`（client_id 长度）。四个字段都是定长大端读，任何一步字节不够都会走前面说的 `out_of_range` 路径。

这里有个容易忽略的点：**key 和 version 是一起解出来的**，而不是"先解 key 再回头解 version"。这个绑定关系直接决定了后面能不能按版本选解析策略——`is_flexible_request(key, version)` 需要两个参数同时在场。

### 第六步：client_id 的 -1、0 与正数三条路

长度字段解出来之后是三分支：

- **等于 0**：`header.client_id = std::string_view()`，一个指向空串的视图，然后直接返回。注意此时 `client_id_buffer` 仍然是空的——空串的表示不占缓冲。
- **等于 -1**：什么都不做，直接返回。`client_id` 保持 `std::nullopt`，也就是"客户端明说没有 client_id"。
- **其他负数**：抛 `malformed_header_exception`，消息里带上那个非法长度。这是**协议违规**，不是断连。

正数走第四路：`read_exactly(client_id_size)` 把字节读进来。如果这时 `src.eof()` 为真，说明客户端声明了长度但没发够，抛 `malformed_header_exception`，消息里带上 `client_id_size` 和已经解出的 `header`——这条日志是排障时最有用的东西，因为它把"客户端想要的 client_id 长度"和"实际拿到的头"印在了一起。

读全之后三步收尾：把 `client_id_buffer` 存进 header；用它的首地址和长度造 `string_view` 赋给 `client_id`；然后**两道校验**——`validate_utf8(*header.client_id, header_parsing_error_utf8{})` 和 `validate_no_control(*header.client_id, header_parsing_error_control{})`。

这两道校验用的是同一个模板套路：`validate_utf8` 接受一个 `ExceptionThrower` 概念约束的 thrower 对象，校验失败时调它的 `conversion_error()`。两个具体的 thrower 分别抛 `invalid_utf8_exception("Invalid UTF8 in header")` 和 `control_character_present_exception("Control character in header")`。**为什么 client_id 要单独校验而 api key 不用**：key 和 version 是整数，怎么解都是合法整数；client_id 是会进日志、进指标标签、进配额归属键的字符串，一个带控制字符的 client_id 能把日志行撕成两半。

### 第七步：flexible 请求再补一段 tagged fields

`parse_header` 在 `parse_v1_header` 返回之后还有后半段：如果 `header` 有值，先判 `flex_versions::is_api_in_schema(header->key)`，再判 `flex_versions::is_flexible_request(header->key, header->version)`。两个都真，才调 `parse_tags(src, request_size)` 把 tag 段读出来，赋值给 `header->tags` 和 `header->tags_size_bytes`。

第一个判断是防越界：`is_api_in_schema` 内部走 `api_key_table::find`，对超出范围的 key 返回空指针。第二个判断是版本比较：`is_flexible_request` 拿出该 api 的"首个 flexible 版本"，要求请求版本不小于它，并且它不是 `never_flexible`。

`parse_tags` 的结构是"先读个数，再逐个读"：

1. `unsigned_vint::stream_deserialize` 读 tag 数量。
2. 数量为 0 就提前返回 `{nullopt, total_bytes_read}`——**这是最常见的路径**（绝大多数请求没有 tag），提前返回省掉一个 `tagged_fields` 容器的分配。这就是前面说"`tags` 为空但 `tags_size_bytes` 不为 0"的来源：那一个字节是数量 0 的 varint。
3. 循环里每个 tag 读两个 varint：tag id 和长度。然后两道长度检查——`next_len > sub_sat(max_bytes, total_bytes_read)` 判"超出剩余预算"，`next_len > 128_KiB` 判"单个 tag 太大"。前者的 `sub_sat` 是饱和减法，避免 `max_bytes - total` 在无符号下溢成一个天文数字。
4. `read_exactly(next_len)`，长度不符就抛 "short read for tagged field"。
5. `tags.emplace(tag_id(id), std::move(data))`，插入失败说明 tag id 重复，抛 "duplicate tag id detected"。

四个检查里最值得留意的是**预算口径**：`max_bytes` 传的是整条请求的 `request_size`，而 `total_bytes_read` 只累计 tag 段自己读掉的字节。所以这个预算不是"body 还剩多少"的精确反映，而是一道"tag 段不许比整条请求还长"的粗筛。真正的精确控制靠后面的剩余长度减法。

### 第八步：探针与连接属性在这里落账

`parse_header` 返回后，`process_one_request` 连着做五件事，顺序固定：

- `_server.probe().add_bytes_received(sz.value())`：全局字节计数。注意加的是 `sz`，不含那 4 字节前缀——所以这个指标的口径是"payload 字节"，不是"线上字节"。
- 空 `optional` 就 `header_corrupted()` 加一然后返回（前面讲过）。
- `_server.handler_probe(h->key).add_bytes_received(sz.value())`：按 api key 分桶的字节计数。
- `_attributes.last_client_id.update(h->client_id)`：更新"最近一次 client_id"。
- `_attributes.record_api_version(h->key, h->version)` 和 `_attributes.in_flight_requests.record_begin_request(h->key)`：记录 api 版本账本，并给在途请求计数加一。**加一在这里，减一在响应侧**——这两个动作跨了两个函数、跨了前台与后台两个阶段，是这段代码里最容易漏配的一对。

注意这一段的顺序也有讲究：`handler_probe` 在 `header_corrupted` 判断**之后**才调，所以坏头不会污染某个 api 的字节桶；`in_flight_requests` 的记录在分派**之前**，所以后面 `dispatch_method_once` 抛任何异常，这笔账都已经记上了。

### 第九步：MPX 用首个 client_id 打开虚拟连接

紧接着是一段 MPX（multi-proxy）扩展的入口逻辑：`if (_server.enable_mpx_extensions())` 里，如果 `is_first_request()` 为真并且 `h->client_id == multi_proxy_initial_client_id`（这个常量是字符串 `"__redpanda_mpx"`），就把 `_is_virtualized_connection` 置真。

`is_first_request()` 的实现是 `_protocol_state.is_first_request() && _virtual_states.empty()`——协议序列号还是 0，并且还没建立过任何虚拟连接状态。**"第一条请求"这个约束是安全边界**：一旦连接进入虚拟化模式，后面每条请求的 client_id 都会被解析成"虚拟集群 id + 虚拟连接 id + 真实 client_id"三段，所以必须在第一条请求上就把模式定死，不能中途切换。

这也解释了一个边界：如果第一条请求的 client_id 是 `"__redpanda_mpx"`，那这条连接此后的行为就和普通连接分叉了；如果第一条不是，后面再发这个 client_id 也没用。判定用的 `h->client_id == ...` 是 `std::optional<string_view>` 和 `string_view` 的比较，`nullopt` 会安全地比出不相等。

### 第十步：分派在 try 里，异常按类型分流

最后是 `co_return co_await dispatch_method_once(std::move(h.value()), sz.value())`，包在一个 try 里，catch 五个类型：

- `kafka_api_version_not_supported_exception`：记 warn 日志，`shutdown_input()`。
- `sasl_session_expired_exception`：`sasl_probe().session_expired()` 加一，`shutdown_input()`。
- `std::bad_alloc`：只记 error 日志，**不关连接**。注释解释得很直白：`dispatch_method_once` 一般不会抛，但内存耗尽是个例外，在这里接住是为了避免它冒泡成一个无人接管的异常 future。
- `invalid_virtual_connection_id`：虚拟连接的 client_id 格式不对，记 warn，`shutdown_input()`。
- `ss::sleep_aborted`：强制限流期间被关服务，什么都不做——注释就一句 "shutdown started while force-throttling"。

**这个 catch 列表是"白名单"而不是"兜底"**。前面几步抛出的 `invalid_request_error`、`malformed_header_exception`、`invalid_utf8_exception`、`control_character_present_exception` 都不在这里，它们会冒泡出 `process_one_request`、出 `process()`、到 `server::apply` 的 `catch (...)`，在那里 `request_abort_ex(eptr)` 把整条连接的中止源点着，然后 `stop()`。

也就是说：**超长请求和坏头的处置不是"关掉输入"而是"掀掉整条连接"**。区别在于 `shutdown_input` 只关读方向（还能把在途响应写完），而 abort 源一触发，`process()` 的下一轮 `is_finished_parsing()` 立刻为真，循环退出，连接进入关闭流程。这个设计意图很清楚：头都解析不出来的客户端，不值得再给它写任何东西。

`server::apply` 里还有一层分类，调的是 `net::is_disconnect_exception`：`net::parsing_exception` 归成 "parse error"、`invalid_request_error` 归成 "invalid request"、`std::out_of_range` 归成 "short read"、`std::system_error` 里属于重连类的原样返回。归出来有值就按 debug 记（"客户端断开"），没有值才按 warn 记（"真出事了"）。**同一个异常，日志级别取决于它被归到哪一类**——这就是为什么前面那几类异常要各自继承不同的基类。

### 第十一步：dispatch_method_once 算出剩余长度，才读 body

`dispatch_method_once` 接手时，头已经解析完、`sz` 还没消费完。它做四段工作：

**第一段是调度组**。先把 `hdr.key` 和 `hdr.client_id` 抄进一个 `request_data`（client_id 在这里从 `string_view` 转成 `optional<ss::sstring>`，因为后面要跨协程持有）。然后调 `get_scheduling_group_override(hdr.key)`：找到 handler 且它有 override 就切过去；没有 override 但默认的请求处理调度组不 active，就切回默认组。

**第二段是限流与内存预留**。`throttle_request(std::move(r_data), size)` 返回 `request_resources`，里面装着回压延迟、内存信号量单元（`memlocks`）、请求队列单元（`queue_units`）、计数器和两个计时器。`throttle_request` 内部先 `record_tp_and_calculate_throttle` 算客户端配额延迟与分片级 SNC 延迟，取两者最大值，`enforce` 部分 `sleep_abortable` 真的睡下去；再 `reserve_request_units`。

`reserve_request_units` 是第二道大小关卡：拿 handler 的 `memory_estimate(size)`，没有 handler 就用默认的 `size * 2 + 8000`；如果估算值超过 `int32_t` 上限，直接抛 `runtime_error("request too large > 1GB ...")`。然后去 `_server.memory()` 这个信号量上等单元。**注意这里是等待而不是拒绝**——背压的表现形式是"请求排队变慢"，不是"请求失败"。

**第三段才是读 body**：

```
auto remaining = size - request_header_size - hdr.client_id_buffer.size()
                 - hdr.tags_size_bytes;
auto buf = co_await read_iobuf_exactly(conn->input(), remaining);
```

这个减法把 `sz` 拆成"头固定区 + client_id + tags + body"四块，剩下的就是要读的请求体。三个被减项各自对应解析阶段实际消费的字节数——这也是为什么 `tags_size_bytes` 必须精确记录：它记错一个字节，body 就会整体错位。

这句减法还有个值得点明的性质：`size`、`request_header_size`、两个 `.size()` 全是无符号的，所以**代码里没有 `size >= request_header_size` 的显式下限断言**。真要出现一个小于 10 的长度前缀，减法是下溢而不是报错。实践上这条路径靠"协议客户端不会这么发"来避免，不是靠代码兜底。

**第四段是分叉**。非虚拟化连接直接 `_protocol_state.process_request(...)`；虚拟化连接先 `parse_virtual_connection_id(rctx.header())` 把 client_id 拆成三段、`override_client_id` 换成真实 client_id，再在 `_virtual_states` 里找或建一个 `virtual_connection_state`，把请求交给它。

### 第十二步：两个阶段让响应可以重叠

`client_protocol_state::process_request` 把一次请求处理切成两个阶段，这个切分是理解"为什么读循环能一直往前跑"的关键：

- **第一阶段在前台**：`kafka::process_request` 返回一个 `process_result_stages`，其中 `dispatched` 这个 future 被 `co_await` 掉。这一步保证顺序，因为后续请求依赖认证已经完成；失败就 `shutdown_input` 加 `mark_errored`，然后返回。
- **第二阶段在后台**：`res.response` 这个 future 被 `ssx::spawn_with_gate` 扔到后台，等它完成时进 `handle_response`。`handle_response` 把响应按 `seq` 插进 `_responses` 这个 `chunked_hash_map`，再调 `maybe_process_responses` 按序号顺序往外写。

序号本身来自 `_seq_idx`，每进一次 `process_request` 就加一。响应侧用 `_next_response` 追踪"下一个该写谁"——**只有当 `_seq_idx` 对应的响应已经在 map 里，才允许写出**，这就是流水线里"响应必须按请求顺序返回"的实现方式。写出去的时候调 `response_as_scattered`，它拼的是响应头：4 字节长度、4 字节 correlation、可选的 tagged fields，然后接上响应体。

所以一次请求从字节到响应，跨了这些边界：`process_one_request` 读 4 字节判上限、`parse_header` 读 10 字节加 client_id 加 tags、`dispatch_method_once` 读剩余 body、`kafka::process_request` 解 body 并调 handler、`handle_response` 排到正确的序号上写出。

<figure class="wiki-viz" data-viz="por-size-and-sasl-branch" data-kind="flow-chart" data-title="长度超限、SASL v0 拦截与坏头三条分叉各走哪条出口"></figure>

## 一次操作里数据怎么变

拿一个具体的请求走完全程：客户端发一个低版本的 Metadata 请求（Kafka 里 Metadata 要到较高版本才进 flexible 集合，本例取一个非 flexible 的版本，避免 tag 段干扰），api key 3、version 1、correlation 42、client_id 是 7 字节的 `rdkafka`、请求体 24 字节。于是 4 字节长度前缀的值是 10 + 7 + 24 = 41。连接上没有启用 SASL，`_max_request_size()` 是默认的 100 MiB。

| 步 | 动作 | 累计读入 | `sz` | header 状态 | 连接 |
|---|---|---|---|---|---|
| 0 | 起点：内核缓冲里有 45 字节 | 0 | — | 无 | 正常 |
| 1 | `parse_size` 读 4 字节 | 4 | 41 | 无 | 正常 |
| 2 | `request_count` 加一，41 不大于 100 MiB | 4 | 41 | 无 | 正常 |
| 3 | SASL 三条件判断：`sasl()` 为空 | 4 | 41 | 无 | 正常 |
| 4 | `parse_v1_header` 读 10 字节 | 14 | 41 | key 3、version 1、correlation 42、client_id 长度 7 | 正常 |
| 5 | 读 7 字节 client_id，两道字符校验通过 | 21 | 41 | client_id 指向 `rdkafka` | 正常 |
| 6 | `is_flexible_request` 为假，tags 不读 | 21 | 41 | `tags` 空、`tags_size_bytes` 0 | 正常 |
| 7 | 探针与属性落账，在途请求加一 | 21 | 41 | 同上 | 正常 |
| 8 | 剩余量 41 减 10 减 7 减 0 等于 24，读 body | 45 | 41 | 同上 | 正常 |
| 9 | 构造 `request_context`，交给 `process_request` | 45 | 41 | 同上 | 正常 |
| 10 | dispatched 在前台完成，响应在后台排队 | 45 | 41 | 同上 | 正常 |

三点值得留意。**第一步到第三步，读入量停在 4 字节**——上限判断用的是这个 4 字节里的值，而不是任何来自请求体的东西，所以拒绝一个 2GB 声明只需要读 4 个字节。**第四步到第六步是"解析到一半才知道还要读什么"**：不读到 key 和 version，就不知道该不该读 tags；这也是为什么 `parse_header` 的签名里要同时收 `src` 和 `request_size`——前者供它继续读，后者供它给 tag 预算。**第八步的减法是唯一的"总量对账点"**：`sz` 是客户端声明的总数，被减的三个数都是服务端实际消费的头部字节，差值就是 body 的应有长度；这个差值如果算错，body 就会读到下一条请求的地盘上。

### 同一条请求在坏路径上的变化

把上面那个请求的几个字节改掉，结果完全不同：

- **长度前缀改成 200 MiB**：第二步就抛 `invalid_request_error`。此时读入量停在 4 字节，header 一个字段都没解，body 一个字节没碰，连接被 abort 源掀掉。**没有任何分配**。
- **client_id 长度字段改成 -2**：第六步抛 `malformed_header_exception`。注意此时已经读入 14 字节，header 的 key、version、correlation 是有效的——日志里能把它们打出来，这对定位"哪个客户端在发畸形头"极其有用。
- **client_id 长度字段改成 7 但只发了 3 字节就断**：`read_exactly` 之后 `src.eof()` 为真，抛 `malformed_header_exception`，消息里同时带上声明的长度和已解出的 header。
- **client_id 里塞一个 0x01 控制字符**：`validate_no_control` 抛 `control_character_present_exception`，它是 `invalid_character_exception` 的子类（`invalid_utf8_exception` 也挂在同一个基类下）。这个基类的用途是让上层把"客户端行为不端"和"服务端有问题"分开：`net::server::print_exceptional_future` 里有专门的 `is_invalid_character_error` 分支，把这类异常记成 warn 而不是 error。注意这个分类函数用在 RPC 服务端的异常打印路径上，Kafka 连接这边走的是 `net::is_disconnect_exception` 那套。
- **长度前缀是 41 但实际只发了 20 字节就断**：`read_exactly(10)` 在 20 字节里够用，`read_exactly(7)` 也够用，到读 body 时 `read_iobuf_exactly(24)` 只拿到 3 个字节就遇到 EOF。**`read_iobuf_exactly` 不报错**，返回一个 3 字节的 iobuf；短读的后果由 handler 的 `decode` 抛 `out_of_range` 来体现。
- **长度前缀是 5（小于 10）**：这是这段代码里唯一没有显式兜底的形状。`parse_v1_header` 照样读 10 字节（它不看 `sz`），后面的减法在无符号算术下溢，`read_iobuf_exactly` 会拿到一个巨大的长度并一直读到流结束。

### 为什么长度校验必须在头部解析之前

因为两者用的是同一份不可信输入，但**暴露的分配量不同**。长度校验只碰 4 个字节，成本恒定；头部解析要按 client_id 长度读变长数据，而那个长度也是客户端给的。顺序反过来，攻击者只要把长度前缀写小、把 client_id 长度写大，就能绕过上限检查拿到一次大分配。

同理，读 body 必须在头部解析之后：body 的长度不是自己带字段的，它是 `sz` 减去三个已知头部长度的差。**要算这个差，就得先把三个头部长度都量出来**。这就是这三步顺序的唯一成因——不是为了代码好看，是因为后一步的入参依赖前一步的输出。

## 关键取舍

### 取舍一：先读 4 字节判上限，而不是先把整条请求缓冲进来

代价是**判断和执行分成两次触碰输入流**：一次读长度，一次读头，一次读 body。每次触碰都可能遇到 EOF 或短读，三处都要各自处理，代码因此比"读满一整条再解析"复杂。

换成"先按最大值预分配一个缓冲、读满再解析"会怎样：超长请求会真的把 100 MiB 的内存吃掉再被拒绝，攻击者用一个声明就能造成一次大分配，拒绝本身变成放大攻击的一部分。**用三次触碰换掉"拒绝也要付分配代价"，这笔交易在公网入口上是必须的**。

### 取舍二：头部按定长 read_exactly 读，而不是攒够再解

代价是 `parse_header` 得知道 `request_header_size` 这个常量，而它同时又得知道 client_id 长度字段的位置才能读第二段，还得知道 `is_flexible_request` 才能读第三段——三段读的长度分别来自常量、来自已读字段、来自一张编译期表。三种来源混在一个函数里，读代码时必须跟着走完三段才敢说"头读完了"。

换成"先把整个头读进一个大缓冲再解"会怎样：需要先知道头有多大，而头的大小恰恰是要解出来的东西。**用"分段读、每段长度来源不同"换掉这个循环依赖**，代价是这段代码的阅读顺序必须严格按字节流顺序走，跳读一定会读错。

### 取舍三：坏头直接掀连接，而不是回一个 Kafka 错误码

代价很实：客户端拿不到任何结构化错误，只能看到连接被关；服务端运维也只有一条日志，没有 metrics 上的 api 维度归因（因为 api key 可能根本没解出来）。

为什么不做成"回 `INVALID_REQUEST`"：构造一个合法响应需要 correlation id，而 correlation id 在头里——头坏了就没有它。协议上不存在"不带 correlation 的响应"，所以这条退路在物理上就不通。**宁可让连接直接死，也不发一个客户端无法匹配的响应**。

### 取舍四：上限用 living binding，而不是构造时快照

代价是每个请求都要多一次间接调用，且"这条连接的上限是多少"变成了一个随时间变化的值——排障时看到的日志上限可能已经是改过之后的了。

换成构造时拷一个 `uint32_t` 会怎样：改配置要重启或者重建所有连接，而 `kafka_request_max_bytes` 的定位恰恰是"线上调参"（`needs_restart = no`）。**用一次间接调用换掉"改配置要断连接"，这是运维可用性优先于微优化的选择**。

### 取舍五：tag 段预算按整条请求量，而不是按剩余量

代价是 `parse_tags` 的预算比实际可用空间宽松：它允许 tag 段一直长到 `request_size`，而真实可用空间只有 `request_size` 减去头固定区和 client_id。所以它挡得住"tag 段比整条请求还长"，挡不住"tag 段吃掉本该属于 body 的空间"。

为什么不传精确的剩余量：`parse_tags` 在 `parse_header` 内部被调用，那时还没有"头一共多长"的结论（tag 段本身就是头的一部分，算剩余量需要先知道它多长）。**用一道粗筛换掉这个自指**，精确控制交给后面的 `remaining` 减法——那里如果算出负数或下溢，body 读不对，handler 的 `decode` 会立刻报错。

## 边界与常见误解

**误解一：以为长度前缀包含它自己那 4 个字节。** 实际不包含。Kafka 协议里这个 `int32` 表示的是"这条请求剩下的全部字节数"，也就是头加体。证据在减法里：`remaining = size - request_header_size - client_id_buffer.size() - tags_size_bytes`，如果 `size` 含了前缀，这个减法会多减 4 个字节，body 就会少读 4 个字节。**所以"线上一条请求的总字节数"是 `size + 4`**，任何按 `size` 算带宽的地方都要记住这一点。

**误解二：以为超长请求是"读完再拒绝"。** 实际在读到 4 个字节之后就拒绝了，body 一个字节都没读，也没有为它分配缓冲。这一点直接决定了这段代码能不能挡 DDoS 式的声明攻击——如果先读后判，攻击者用一个 4 字节的声明就能让你吃掉 100 MiB。

**误解三：以为 `client_id` 为 `nullopt` 和为空串是一回事。** 实际是两种不同的线上编码：长度字段 `-1` 表示客户端明确不带 client_id，`0` 表示带了一个空串。`request_header` 用 `optional<string_view>` 承载前者、用指向空串的视图承载后者。把两者混为一谈的地方（比如按 client_id 做配额键）会出现"什么都没写"和"写了个空"落进同一个桶的问题。

**误解四：以为 `parse_header` 只读固定 10 字节。** 实际它最多读三段：10 字节固定区、变长的 client_id、以及 flexible 请求的 tagged fields。三段的长度来源完全不同，而且第二段和第三段读不读、读多少，都要先解出前面的字段才知道。**"头部长度"在 Kafka 里不是一个常量**，只有那个 10 字节的固定区是。

**误解五：以为 SASL v0 的特殊处理是"另一条处理链"。** 实际它只是**在入口伪造一个信封**，然后调同一个 `kafka::process_request`。`handle_auth_v0` 里那几步——包 `sasl_authenticate_request`、按 version 0 encode、手工构造带 `sasl_authenticate_api::key` 的 header——做的全是"把裸字节翻译成正常请求"的活。翻译完之后，认证请求和普通请求走的是同一条分派路径。

**误解六：以为认证报文和普通请求共用同一个大小上限。** 实际 `handle_auth_v0` 自己判 `256_KiB`，和 `kafka_request_max_bytes` 的 100 MiB 是两个独立阈值。理由写在注释里：认证交换的是哈希和 nonce，本来就小，给一个"非常宽松的上界"就够了，没必要让它占满请求配额。

**误解七：以为解析失败都会关连接。** 实际分三档：头完全读不出来（`parse_header` 返回空 `optional`）只记 debug 加一个探针，连接继续；头能读但内容非法（`malformed_header_exception`、`invalid_utf8_exception`）抛异常冒泡到 `server::apply`，用 abort 源掀整条连接；`dispatch_method_once` 里的几个特定异常（版本不支持、SASL 会话过期、虚拟连接 id 非法）则只 `shutdown_input` 关读方向，还能把在途响应写完。**"失败"在这段代码里有三种处置强度**，混起来就会误判。

**误解八：以为 `std::bad_alloc` 也关连接。** 实际只记一条 error 日志，不关。这是 catch 列表里唯一一个"接住但什么都不做"的分支，注释给的理由是避免它冒泡成无人接管的异常 future——也就是说这条 catch 的目的是**防止异常逃逸**，不是处理内存耗尽。

**误解九：以为 `tags_size_bytes` 为 0 就等于"没有 tag"。** 实际"flexible 头但没有 tag"时 `tags` 是 `nullopt` 而 `tags_size_bytes` 是 1（那一个字节是数量 0 的 varint）。代码用 `is_flexible()` 判的是 `tags_size_bytes > 0`，不是 `tags.has_value()`。把两者等同，会让 `remaining` 少减 1 个字节，body 整体错位一个字节。

**误解十：以为读取 body 时短读会报错。** 实际 `read_iobuf_exactly` 在流结束时只是 `break` 出循环，返回一个不足长度的 `iobuf`，不抛异常。短读的后果被推迟到 handler 的 `decode`——它在解字段时抛 `out_of_range`，最终在连接层被归成 "short read"。所以"body 不完整"这个错误的可见位置和产生位置隔了好几层。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/v/kafka/server/connection_context.cc` | `process_one_request` | 读长度、判上限、SASL v0 拦截、调 `parse_header`、落探针、分派 |
| `src/v/kafka/server/connection_context.cc` | `dispatch_method_once` | 调度组切换、限流与内存预留、算剩余长度读 body、虚拟连接分叉 |
| `src/v/kafka/server/connection_context.cc` | `handle_auth_v0` | 把裸认证字节包成合成的 `sasl_authenticate` 请求，独立 256 KiB 上限 |
| `src/v/kafka/server/protocol_utils.cc` | `parse_header` | 先调 `parse_v1_header`，再按 flexible 判定补读 tagged fields |
| `src/v/kafka/server/protocol_utils.cc` | `parse_v1_header` | 读 10 字节定长头，client_id 三分支，UTF-8 与控制字符校验 |
| `src/v/kafka/server/protocol_utils.h` | `malformed_header_exception` | client_id 长度非法或短读时抛出，继承 `net::parsing_exception` |
| `src/v/kafka/server/request_context.h` | `request_header_size` | 四个字段的 `sizeof` 之和，固定 10 字节 |
| `src/v/kafka/server/request_context.h` | `request_header` | key、version、correlation、client_id 缓冲与视图、tags 与 tags 字节数 |
| `src/v/kafka/protocol/flex_versions.cc` | `parse_size` | 读 4 字节长度前缀，EOF 返回 `nullopt` |
| `src/v/kafka/protocol/flex_versions.cc` | `parse_size_buffer` | 解 `int32`，负数抛 `invalid_buffer_size_exception` |
| `src/v/kafka/protocol/flex_versions.cc` | `parse_tags` | 读 tag 数量与逐个 tag，预算、128 KiB 上限、重复 id 三道检查 |
| `src/v/kafka/protocol/flex_versions.cc` | `is_flexible_request` | 版本与"首个 flexible 版本"比较，决定要不要读 tag 段 |
| `src/v/kafka/protocol/wire.h` | `decoder` | 大端定长读取，底层走 `consume_be_type` |
| `src/v/kafka/protocol/wire.h` | `read_int16` | 解 api key、api version、client_id 长度 |
| `src/v/kafka/protocol/wire.h` | `read_int32` | 解 correlation id 与 4 字节长度前缀 |

## 参考

- [Redpanda 官方仓库](https://github.com/redpanda-data/redpanda)：本文所有符号的出处，`src/v/kafka/server/` 与 `src/v/kafka/protocol/` 两个目录覆盖整条入口路径。
- [Kafka 协议文档](https://kafka.apache.org/protocol.html)：请求与响应信封的字段定义，4 字节长度前缀与 v1 头的字节序以此为准。
- [KIP-482：可选 tagged fields](https://cwiki.apache.org/confluence/display/KAFKA/KIP-482%3A+The+Kafka+Protocol+should+Support+Optional+Tagged+Fields)：flexible 版本与 tagged fields 的设计动机，对应本文第七步的解析分支。
- [Redpanda 集群配置参考](https://docs.redpanda.com/current/reference/properties/cluster-properties/)：`kafka_request_max_bytes` 的默认值与可调性，对应本文第三步的上限判断。

## 与主核 / AI 的关系

主核的请求入口目前是"读整条消息再解"，没有独立的信封校验阶段。对照这一页，五条工程启示：

1. **不可信的长度字段必须在分配之前校验。** 这里的关键不是"校验了长度"，而是"校验发生在一个字节都还没分配的时刻"。给 agent 写任何解析入口时，要把"先读长度、先判上限、再分配"写成硬顺序，否则它很容易写出"先 `resize` 再检查"这种看起来等价、实际把拒绝变成放大的实现。
2. **例外路径要有自己的类型。** SASL v0 的裸字节之所以能被安全处理，是因为入口处有一个显式的、条件极窄的例外分支，而不是靠解析器的容错去蒙。这类例外一旦散落在多个函数里，就会变成"某些输入在某些路径上语义不同"的隐性 bug——agent 改这类代码时最容易漏掉的是例外分支里的常量（比如那个 256 KiB）。
3. **"解析到一半才知道要解析什么"要用分段读表达。** `parse_header` 的三段读不是随意的拆分，它精确对应了协议的自依赖结构。把这层结构压平成一个"读一大块再解"的函数，会让自依赖变成隐式的长度假设，出错时表现为整体错位一个字节，极难定位。
4. **失败要分级，而且分级点要集中。** 这段代码把"安静收场""关读方向""掀整条连接"三档分别落在三个地方：空 `optional`、`shutdown_input`、abort 源。集中在一处才能保证同类失败处置一致；分散之后，agent 新增一个 `throw` 时几乎必然会选错档位。
5. **字符串字段的校验不能省。** client_id 要过 UTF-8 和控制字符两道校验，是因为它会被写进日志、指标标签和配额键。这类"看起来只是数据"的字段一旦进日志，一个控制字符就能伪造日志行——让 agent 生成入口代码时，要明确要求它对所有会进日志的用户输入做同类校验。
