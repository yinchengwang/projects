---
project: rabbitmq_server
feature: topic01
title: 连接帧读取与握手分派
page_type: feature
schema_version: 2
refs:
  - path: deps/rabbit/src/rabbit_reader.erl
    symbols: [mainloop, recvloop, handle_input, handle_frame, process_frame, create_channel]
  - path: deps/rabbit_common/src/rabbit_command_assembler.erl
    symbols: [analyze_frame, process, init]
  - path: deps/rabbit_common/include/rabbit_framing.hrl
    symbols: [FRAME_METHOD, FRAME_HEADER, FRAME_BODY, FRAME_HEARTBEAT, FRAME_END]
  - path: deps/rabbit/src/rabbit_amqp_reader.erl
    symbols: [handle_input, handle_frame, handle_session_frame, send_to_new_session]
  - path: deps/rabbit/src/rabbit_amqp_session.erl
    symbols: [start_link, process_frame, handle_frame]
---

# 连接帧读取与握手分派

## 先讲个场景

你在笔记本上抓了一次 `rabbitmq-server` 的 5672 端口，用 Python 的 `pika` 连上去、开一个信道、发一条消息、关掉。Wireshark 里第一段流量长这样：客户端先发 8 个字节 `41 4d 51 50 00 00 09 01`（ASCII 就是 `AMQP` 加四个版本号），服务端回一段 `AMQP` 开头的 `connection.start`，来回几轮之后才出现真正的业务帧。

盯着这段字节流，几个问题很自然会冒出来。

第一个：**服务端凭什么知道开头这 8 个字节不是一帧**？如果它按普通帧去解析，第一个字节 `0x41` 会被当成帧类型 65，后面 `4d 51` 会被当成信道号 19793，`50 00 00 09` 会被当成 payload 长度 1.34 GB——任何一个正常实现都该在这里立刻报错断开。可它没有，它准确地认出这是协议头，还按照版本号做了分岔。这说明读 loop 里有一个「我现在在等什么」的状态变量，而且在读到第一字节之前就已经设好了。

第二个：**帧头到底是 7 个字节还是 8 个**。`rabbit.hrl` 里 `EMPTY_FRAME_SIZE` 是 8，`rabbit_framing.hrl` 里 `FRAME_MIN_SIZE` 是 8192；`rabbit_reader` 里握手阶段要的字节数是 8，切到帧头之后要的却是 7。三个 8 里有两个是不同的东西，混在一起算就会得出「帧头是 8 字节」或者「一帧最少 7 字节」这类结论——而正确答案是帧头 7 字节、一帧最少 8 字节（7 字节头加 1 字节结束符），两个结论各自把这两件事搞反了一半。

第三个，也是最能卡住人的一个：**同一台机器、同一个端口，怎么同时服务 AMQP 0-9-1 和 AMQP 1.0**。端口只有一个，accept 也只有一个，可两套协议的握手方式和帧布局完全不一样——1.0 的帧头是 `Size:32, DOff:8, Type:8, Channel:16`，8 个字节，还有扩展头；0-9-1 是 `Type:8, Channel:16, PayloadSize:32`，7 个字节，尾巴上还挂一个 `0xCE` 结束符。既然 accept 之后代码不能重来一次，那切换点只能落在「读完协议头、决定版本」那一瞬间，而且切换方式必须是**把整个进程连同已经读进缓冲的字节一起交给另一个模块**。

第四个：**信道 0 和信道 1 的帧，处理路径差多远**。打开一个信道要发 `channel.open`，它在信道 1 上；认证、协商、心跳都在信道 0 上。这两类帧进了同一个 socket，由一个进程串行读出来，可它们的处理完全不是一回事：信道 0 的方法就地被 `handle_method0` 处理，信道 1 的方法要先**惰性建一个 Erlang 进程**，再把解码后的事务发过去。

这一页就讲这四件事：读 loop 的双字段游标、帧头的真实布局、握手的七个方法怎么一步步把 `connection_state` 推上去、以及 `handle_frame/4` 凭什么按「信道号 + 连接状态」两个维度分出四条完全不同的路径。

## 一句话职责

`rabbit_reader` 是每条 AMQP 连接的读侧主进程：`recvloop`/`mainloop` 从 socket 取字节，靠 `callback` 与 `recv_len` 两个字段充当「下一条该读多少字节」的游标，先读完 8 字节协议头做版本协商，此后按 7 字节帧头切帧；切出来的每一帧交给 `handle_frame/4`，由它按「信道号是不是 0」和「`connection_state` 是不是 running/blocked」两条判据分流——信道 0 的方法直接进 `handle_method0` 更新连接状态，非 0 信道的方法进 `process_frame`，后者按需用 `create_channel` 起一个 `rabbit_channel` 进程，再借 `rabbit_command_assembler` 把帧拼成方法后投递过去。

## 机制是什么

### 它解决什么

三个问题，每一个都能在代码里找到对应的那几行。

**把字节流切成帧，而且要能中途改主意。** TCP 只保证字节顺序，不保证每次 `recv` 正好返回一帧。`rabbit_reader` 的做法是把「切帧」这件事做成一个**可切换的输入回调**：状态里有两个字段，`callback` 说明「我在等什么」，`recv_len` 说明「还差几个字节」。`recvloop` 只在缓冲区攒够 `recv_len` 字节时才调 `handle_input`，`handle_input` 处理完再 `switch_callback` 换下一个目标。握手阶段目标是 `handshake`、要 8 字节；帧头阶段目标是 `frame_header`、要 7 字节；payload 太长一次读不完时目标是 `{frame_payload, Type, Channel, Size}`、要 `Size + 1` 字节（多出来的 1 是结束符）。切帧逻辑因此不需要任何「我读到哪儿了」的复杂记账，只需要维护两个字段。

**让连接级方法和信道级方法各走各路。** AMQP 0-9-1 规定信道 0 只跑 `connection` 与 `channel` 两个类的方法，业务方法必须在非 0 信道上。这个规定被 `handle_frame/4` 的第一个参数直接兑现：`Channel = 0` 的子句和其余子句是两组完全独立的代码，前者只认 method 帧、心跳帧直接返回、其余一律 `unexpected_frame`；后者要求连接处于 `running` 或 `blocked`，然后把帧交给 `process_frame`。

**在同一端口上容纳两套协议。** AMQP 1.0 的接入不是另开一个端口，而是在协议头的版本号上分岔：读到 `{3,1,0,0}`（SASL 层）或 `{X,1,0,0}` 就走 1.0 分支，`become_10` 把状态改成一个「带着函数的状态」（`connection_state = {become, Fun}`），`recvloop` 匹配到这个值就 `throw({become, ...})`，`run/1` 捕获后 `apply` 到 `rabbit_amqp_reader:init`，连已经读进缓冲的字节一起打包交出去。0-9-1 的代码路径完全不知道 1.0 的存在。

### 它不解决什么

- **不解析方法字段的意义**。`handle_frame` 只做到「这一帧是 method，方法名是 X，字段二进制在这里」，字段怎么解码是 `rabbit_framing_amqp_0_9_1:decode_method_fields` 的事。`rabbit_reader` 里唯一一处直接调它的是 `handle_method0/3` 的入口包装，非 0 信道连这一步都省了——它把 `FieldsBin` 原样塞给 assembler。
- **不在 reader 里缓冲消息体**。`content_header` 之后的多段 `content_body` 由 `rabbit_command_assembler:process/3` 累积，而累积出来的 `#content{}` 存在**reader 的进程字典**里，跟着 `{channel, N}` 那条记录走。reader 只把拼好的方法连同 content 一次性 `do_flow` 给 channel 进程。
- **不做协议级重传**。帧错了就是错了：`fatal_frame_error` 打完 `connection.close`，`timer:sleep` 3 秒，然后 `throw(fatal_frame_error)` 让进程死掉。没有「跳过这一帧继续读」的分支，因为字节流一旦错位，后面的每个长度字段都不可信。
- **不管写**。所有发出去的方法都经 `send_on_channel0` → `rabbit_writer:internal_send_command`，或者由 channel 进程自己写。reader 只读。唯一的例外是 `refuse_connection` 里那一次 `rabbit_net:send`——被拒绝的连接还没资格走 writer。
- **不保证跨信道的公平**。一个连接上所有信道的帧由同一个进程串行读出、串行分派。某个信道的 `channel` 进程慢不会堵住读包（因为投递是异步消息），但某个帧本身解析慢会堵住后面所有信道。

### 上下游是谁

- **上游**：`rabbit_networking:handshake` 在 ranch 的 accept 之后把 socket（可能是 TLS 包装过的）交进来，`start_connection` 拿到它、`process_flag(trap_exit, true)`，然后用 `socket_ends` 拼出连接名。
- **下游**：`rabbit_channel_sup_sup:start_channel` 起信道进程；`rabbit_command_assembler` 拼帧；`rabbit_amqp_reader`（1.0 分支）接管整个循环。
- **邻居**：`rabbit_writer` 是写侧，`rabbit_heartbeat` 在 `tune_ok` 之后启动，`rabbit_queue_collector` 负责连接专属队列的清理，`rabbit_alarm` 在 `connection.open` 成功时注册回调。

<figure class="wiki-viz" data-viz="rabbitmq-reader-dispatch" data-kind="flow-chart" data-title="recvloop 到 handle_frame 再到 process_frame 的分叉：信道号与连接状态两道判据"></figure>

## 数据结构长什么样

### #v1 的 19 个字段

连接进程的全部状态都在 `#v1{}` 里。字段可以按「谁在写」分成三组：

| 组 | 字段 | 初值 | 谁改它 |
|---|---|---|---|
| 身份与端点 | `parent` `ranch_ref` `sock` `proxy_socket` | 由 `start_connection` 传入 | 从不改 |
| 协议状态 | `connection` `connection_state` `callback` `recv_len` `pending_recv` `helper_sup` | `connection_state = pre_init`，`callback = uninitialized_callback`，`recv_len = 0` | 读 loop 与 `handle_method0` |
| 资源与计数 | `queue_collector` `heartbeater` `stats_timer` `channel_sup_sup_pid` `channel_count` `throttle` | 前四个 `undefined`/`none`，`channel_count = 0`，`throttle` 四字段全空 | `tune_ok`、`open`、`create_channel`、`control_throttle` |
| 动态缓冲 | `dynamic_buffer_size` `dynamic_buffer_moving_average` `credential_expiry_timer` | 128、0.0、`undefined` | `maybe_resize_buffer`、`maybe_start_credential_expiry_timer` |

`connection_state` 是这台状态机的主轴，取值集合在记录定义旁边被一句注释列全：`pre_init | securing | running | blocking | blocked | closing | closed | {become, F}`。其中 `blocking` 不是存进 `#v1{}` 的状态值——`maybe_block` 只写 `blocked`；`blocking` 是 `i(state, ...)` 在给管理面报状态时**算出来**的一个过渡值（有阻塞原因、但客户端还没发过 publish，所以还没真正阻塞）。`{become, F}` 也不是协议状态，是「把进程交给别的模块」的信号。

两个宏把这张状态表压成了两条判据：

```erlang
-define(IS_RUNNING(State),
        (State#v1.connection_state =:= running orelse
         State#v1.connection_state =:= blocked)).
-define(IS_STOPPING(State),
        (State#v1.connection_state =:= closing orelse
         State#v1.connection_state =:= closed)).
```

关键在于 `blocked` 算 running。一个因为内存告警被阻塞的连接仍然可以收方法（客户端还得发 `basic.publish`、还得回 `basic.ack`），只是不再从 socket 主动读新数据；`recvloop` 里有一条专门针对 `blocked` 的短路，直接跳 `mainloop` 等消息，不碰缓冲区。

### #throttle 的四个字段

阻塞状态被单独抽成一个记录，因为「为什么阻塞」可能有多个来源，而且它们的生命周期不一样：

| 字段 | 类型 | 含义 |
|---|---|---|
| `last_blocked_at` | `never` 或时间戳 | 第一次进入阻塞的时刻，只用于统计 |
| `blocked_by` | set | 阻塞原因集合：`{resource, memory}`、`{resource, disk}`、`flow` |
| `should_block` | boolean | 收到过 publish 之后才置真——没发过消息的连接不需要被通知阻塞 |
| `connection_blocked_message_sent` | boolean | 是否已经给客户端发过 `connection.blocked` |

`flow` 这个原因要单独说：它来自 `credit_flow:blocked()`，是 Erlang 进程间信用流控的内部状态，完全瞬态。所以 `blocked_by_message` 在拼给客户端看的字符串时先把 `flow` 删掉——「low on 」后面不该出现一个客户端无法理解的原因。`should_send_blocked` 同理，要求删掉 `flow` 之后集合仍然非空。

### 进程字典里的两级索引

reader 用进程字典维护信道号与信道进程的双向映射，这是全模块最容易被漏看的一处：

| 键 | 值 | 写入点 | 删除点 |
|---|---|---|---|
| `{channel, Channel}` | `{ChPid, AssemblerState}` | `create_channel`、`process_frame` 每帧更新 | `channel_cleanup` |
| `{ch_pid, ChPid}` | `{Channel, MonitorRef}` | `create_channel` | `channel_cleanup` |

值里带 `AssemblerState` 这一点很重要：`rabbit_command_assembler` 是一个**有状态的小状态机**，它在等「method → content_header → content_body...」这条序列走完。这个中间状态存在 reader 的字典里，不在 channel 进程里。于是同一个信道连续两帧 `basic.publish` 的半成品，是 reader 自己的数据；channel 进程看到的永远是拼好的完整方法。`all_channels/0` 就靠遍历字典里所有 `{ch_pid, Pid}` 键拿到全部信道进程。

### 三种「8」与真正的帧头

代码里出现的三个 8 不是同一个东西，这是读这一页最容易混的地方：

| 名字 | 值 | 是什么 | 出现在哪 |
|---|---|---|---|
| 协议头长度 | 8 | `AMQP` 四字节 + 版本四字节 | `switch_callback(State, handshake, 8)` |
| `EMPTY_FRAME_SIZE` | 8 | 空帧总长 = 7 字节帧头 + 1 字节结束符 | `rabbit.hrl` |
| `FRAME_SIZE_FUDGE` | 8（等于 `EMPTY_FRAME_SIZE`） | 允许客户端超出的容差 | `rabbit_reader` 内部宏 |

真正的帧头是 **7 字节**：`Type:8, Channel:16, PayloadSize:32`。切完帧头之后 `recv_len` 被设成 7，就是这件事的直接证据。1.0 的帧头才是 8 字节，而且是完全不同的布局：`Size:32, DOff:8, Type:8, Channel:16`。

`FRAME_SIZE_FUDGE` 与 `EMPTY_FRAME_SIZE` 取同一个值（都是 8），导致超长检查的两个 8 互相抵消：

```erlang
PayloadSize > FrameMax - ?EMPTY_FRAME_SIZE + ?FRAME_SIZE_FUDGE
```

化简之后就是 `PayloadSize > FrameMax`。注释说得很坦白：不少客户端把 frame_max 理解成「payload 上限」而不是「整帧上限」，差 1 或差 8 是常见错误，所以这里选择宽容——**允许 payload 达到 frame_max，而不是 frame_max 减 8**。代价是真正的一帧最坏可以是 `frame_max + 8` 字节。

注意 `rabbit_reader` 自己并**没有**定义这两个宏中的一个：`FRAME_SIZE_FUDGE` 是本文件内定义的，`EMPTY_FRAME_SIZE` 来自 `rabbit.hrl`（`rabbit_framing.hrl` 里没有它）。`rabbit_framing.hrl` 提供的是 `FRAME_METHOD`…`FRAME_END` 与 `FRAME_MIN_SIZE`。

### callback 与 recv_len 的取值谱

这一对字段的合法组合只有五种，每一种对应读 loop 的一个阶段：

| `callback` | `recv_len` | 含义 | 谁来处理 |
|---|---|---|---|
| `handshake` | 8 | 等协议头 | `handle_input(handshake, ...)` |
| `frame_header` | 7 | 等 0-9-1 帧头 | `handle_input(frame_header, ...)` |
| `{frame_payload, T, C, S}` | `S + 1` | 等 payload 加结束符 | `handle_input({frame_payload, ...}, ...)` |
| `{frame_header, amqp}` | 8 | 等 1.0 帧头 | `rabbit_amqp_reader` 的同名函数 |
| `{frame_header, sasl}` | 8 | 等 1.0 SASL 帧头 | 同上 |
| `uninitialized_callback` | 0 | 刚建好、还没开始读 | 不存在——它活不过 `start_connection` 的最后一行 |

最后一行值得停一下：`start_connection` 里先把 `callback` 写成 `uninitialized_callback`，然后在同一个函数的 `try` 里立刻用 `switch_callback(..., handshake, 8)` 覆盖掉。这个值实际上永远不会被读到，它存在的意义是让 `#v1{}` 有个明确的初值，而不是靠记录字段的默认 `undefined`。

<figure class="wiki-viz" data-viz="rabbitmq-frame-header" data-kind="struct-layout" data-title="帧头类型、channel 号与 payload 的位置：7 字节头、结束符 0xCE、以及 1.0 的 8 字节头对照"></figure>

## 怎么实现的

### 第一步：start_connection 把 socket 变成一个 #v1

进 `start_connection` 的第一件事是 `process_flag(trap_exit, true)`——连接进程要能收到 `{'EXIT', ...}` 而不是直接死掉，否则 `handle_other` 里那一堆清理逻辑没有机会跑。紧接着 `socket_ends` 取四元组拼连接名，`application:get_env(rabbit, handshake_timeout)` 排一个超时消息，然后构造 `#v1{}`。

握手超时的用法很特别：它同时被写进两个地方。一个是 `erlang:send_after(HandshakeTimeout, self(), handshake_timeout)` 的定时消息；另一个是 `connection.timeout_sec = HandshakeTimeout / 1000`，单位是秒。第二处会在握手成功后被 `tune_ok` 覆盖成客户端协商出来的心跳间隔，但在那之前它一直是「握手还剩多少秒」——`handle_other` 收到 `terminate_connection` 时就靠这个值算等待时间。

`InitialFrameMax` 来自 `application:get_env(rabbit, initial_frame_max, ?FRAME_MIN_SIZE)`，也就是 8192。这个值在 `tune_ok` 之前一直生效，意味着**握手期间的帧也不许超过 8192**。客户端还没协商出更大的值，服务端不能凭空放宽。

函数体的最后是 `run({?MODULE, recvloop, [...]})`，四个参数是 debug options、空缓冲、长度 0、以及把 `callback` 换成 `handshake` 的状态。`run/1` 只有一个 `try ... catch {become, MFA} -> run(MFA)`——这个 catch 就是为 1.0 切换准备的。

### 第二步：recvloop 的三条短路

`recvloop/4` 有五个子句，前三个都在**不读 socket**的情况下结束：

```erlang
recvloop(Deb, Buf, BufLen, State = #v1{pending_recv = true}) ->
    mainloop(Deb, Buf, BufLen, State);
recvloop(Deb, Buf, BufLen, State = #v1{connection_state = blocked}) ->
    mainloop(Deb, Buf, BufLen, State);
recvloop(Deb, Buf, BufLen, State = #v1{connection_state = {become, F}}) ->
    throw({become, F(Deb, Buf, BufLen, State)});
```

第一条：`pending_recv = true` 说明已经 `setopts({active, once})` 过、正等内核送数据，此刻不能再 `recv`，直接回 `mainloop`。第二条：连接被阻塞时也不主动读，把节奏交给消息驱动。第三条是 1.0 的出口，把缓冲区原封不动传给构造函数。

剩下两条才是真正的「攒够就切」：

```erlang
recvloop(Deb, [B], _BufLen, State) ->
    {Rest, State1} = handle_input(State#v1.callback, B, State),
    recvloop(Deb, [Rest], size(Rest), State1);
recvloop(Deb, Buf, BufLen, State = #v1{recv_len = RecvLen}) ->
    {DataLRev, RestLRev} = binlist_split(BufLen - RecvLen, Buf, []),
    Data = list_to_binary(lists:reverse(DataLRev)),
    {<<>>, State1} = handle_input(State#v1.callback, Data, State),
    recvloop(Deb, lists:reverse(RestLRev), BufLen - RecvLen, State1).
```

第四条是「缓冲区只有一个二进制块」的快路径：整块交给 `handle_input`，它返回的 `Rest` 是没消费完的尾巴。第五条是多个块的常规路径：`binlist_split` 按字节数从块列表头部切出正好 `RecvLen` 字节，拼成一个二进制交给 `handle_input`，剩下的块列表继续递归。

这里有个硬约束：`handle_input` 的返回值必须形如 `{<<>>, State}`——**它必须把传进去的字节全部消费掉**。第二条子句的模式匹配 `{<<>>, State1}` 就是在断言这一点。所以 `handle_input` 里那些「一帧读完了、后面还有一半」的情况不能靠 `Rest` 返回，只能先把 `Rest` 交回去再递归（第一条子句的 `recvloop(Deb, [Rest], size(Rest), State1)`）。

### 第三步：handle_input 先看 callback，不看内容

`handle_input/3` 是纯模式匹配的派发器。它第一眼看的不是数据长什么样，而是 `State#v1.callback`——因为「这串字节该按什么格式解释」在读到它之前就已经定了。

这带来一个不太直觉的后果：**同一个字节串在不同 callback 下含义完全不同**。如果 `callback = handshake`，`41 4d 51 50 ...` 是协议头，走版本协商；如果 `callback = frame_header`，同样开头的一段会被当成 `Type = 0x41` 的未知帧类型。测试时若手工往 socket 里灌字节，必须先确认当前 callback，否则错误现象会完全对不上。

`handle_input` 还有一个兜底子句 `throw({bad_input, Callback, Data})`。走到这里说明某个 callback 值没有对应的处理分支——这是代码 bug，不是协议错误，所以直接抛，不做协议级回 `connection.close`。

### 第四步：握手阶段按前几个字节分出四种走向

`callback = handshake` 时，`handle_input` 有四个子句，靠前几个字节区分客户端类型：

| 开头 | 判定 | 处理 |
|---|---|---|
| `41 4d 51 50`（`AMQP`） | 正常 AMQP 客户端 | `version_negotiation` |
| `47 45 54 20`（`GET `） | 把 AMQP 端口当 HTTP 用 | 回 `AMQP` 头后抛 `{bad_header, detected_http_get}` |
| `16 03` | TLS ClientHello 打到了非 TLS 端口 | 回 `AMQP` 头后抛 `{bad_header, detected_tls}` |
| 其他 | 完全不认识的协议 | 回 `AMQP` 头后抛 `{bad_header, Other}` |

后三种都走 `refuse_connection`，它做两件事：`rabbit_net:send` 一个 `AMQP` 加四个版本号的字节串，然后 `throw`。发这 8 个字节的目的不是继续协商，而是**让客户端的错误信息可读**——客户端库读到 `AMQP` 开头的响应，就能报「服务器要求另一个协议版本」，而不是「连接被重置」。

两个诊断分支的日志文案是专门写过的：HTTP 那条提示「确保客户端连的是正确的端口」，TLS 那条提示同样的事。这两类误连在生产环境里的发生率远高于想象，值得单独一条日志。

### 第五步：version_negotiation 决定 0-9-1 还是 1.0

版本号的四个字节进来之后，五个子句按顺序试：

```erlang
version_negotiation({?PROTOCOL_ID_SASL, 1, 0, 0}, State) -> become_10(State);
version_negotiation({ProtocolId, 1, 0, 0}, #v1{sock = Sock}) ->
    refuse_connection(Sock, {sasl_required, ProtocolId});
version_negotiation({0, 0, 9, 1}, State) -> start_091_connection({0, 9, 1}, State);
version_negotiation({1, 1, 0, 9}, State) -> start_091_connection({0, 9, 0}, State);
version_negotiation(Vsn = {0, 0, Minor, _}, #v1{sock = Sock}) when Minor >= 9 ->
    refuse_connection(Sock, {bad_version, Vsn}, {0, 0, 9, 1});
version_negotiation(Vsn, #v1{sock = Sock}) -> refuse_connection(Sock, {bad_version, Vsn}).
```

四条判据各有各的道理。

第一条只认 `{3,1,0,0}` 进 1.0。`?PROTOCOL_ID_SASL` 是 3，这是 AMQP 1.0 规范 §5.3 规定的 SASL 层协议号。1.0 的连接必须先走 SASL 层，所以第二个子句把「协议号不是 3 但主次版本是 1.0」的连接**拒绝**，而不是宽容地当成 1.0 处理。

第三条是标准的 0-9-1。第四条是历史包袱：AMQP 0-9 的协议头是 `{1,1,0,9}`，而 0-9 与 0-9-1 的差别小到客户端都能接受，所以代码把 0-9 的客户端直接当成 0-9-1 服务——`start_091_connection({0, 9, 0}, ...)` 会把这个版本号原样写进 `connection.start` 的 `version_major`/`version_minor`。

第五条是「小版本号大于等于 9 的 0-0-x」。`refuse_connection` 这时带第三个参数 `{0,0,9,1}`，意思是**回给客户端的是「我支持 0-9-1」**，让客户端自己降级重试。这是唯一一个会回不同版本号的拒绝分支。

`start_091_connection` 干四件事：移除 1.0 的 helper supervisor、`rabbit_networking:register_connection` 登记、发 `connection.start`、把状态推到 `starting` 并把 `timeout_sec` 设成 3 秒。3 秒是 `?NORMAL_TIMEOUT`，比握手超时短得多——一旦版本定了，剩下的做实时间不该再拖。

### 第六步：7 字节帧头，以及两个 8 的抵消

`callback = frame_header` 时，三个子句覆盖三种情况：

```erlang
handle_input(frame_header, <<Type:8,Channel:16,PayloadSize:32, _/binary>>, State)
  when FrameMax /= 0 andalso
       PayloadSize > FrameMax - ?EMPTY_FRAME_SIZE + ?FRAME_SIZE_FUDGE ->
    fatal_frame_error({frame_too_large, PayloadSize, FrameMax - ?EMPTY_FRAME_SIZE}, ...);
handle_input(frame_header, <<Type:8,Channel:16,PayloadSize:32,
                             Payload:PayloadSize/binary, ?FRAME_END, Rest/binary>>, State) ->
    {Rest, ensure_stats_timer(handle_frame(Type, Channel, Payload, State))};
handle_input(frame_header, <<Type:8,Channel:16,PayloadSize:32, Rest/binary>>, State) ->
    {Rest, ensure_stats_timer(
             switch_callback(State, {frame_payload, Type, Channel, PayloadSize},
                             PayloadSize + 1))};
```

第一条查超长，条件化简后是 `PayloadSize > FrameMax`，`FrameMax` 为 0 时（还没协商）跳过检查。第二条是**快路径**：只有当缓冲区里正好躺着「帧头 + payload + 结束符」时才会命中，二进制模式一次匹配掉，`?FRAME_END` 是 206。第三条是常态路径：只拿到 7 字节帧头，把 `recv_len` 设成 `PayloadSize + 1`（payload 加 1 字节结束符）等下一次读。

所以第二条里的 `?FRAME_END` 不是校验，只是模式的一部分——它保证这条快路径只在整帧齐了才成立。真正的结束符校验在 `{frame_payload, ...}` 分支里：

```erlang
handle_input({frame_payload, Type, Channel, PayloadSize}, Data, State) ->
    <<Payload:PayloadSize/binary, EndMarker, Rest/binary>> = Data,
    case EndMarker of
        ?FRAME_END -> State1 = handle_frame(Type, Channel, Payload, State),
                      {Rest, switch_callback(State1, frame_header, 7)};
        _          -> fatal_frame_error({invalid_frame_end_marker, EndMarker}, ...)
    end;
```

这一条是**唯一**会判结束符的地方，而它的 `recv_len` 恰好是 `PayloadSize + 1`，所以 `Data` 一定够长、模式匹配不会失败。切回 `frame_header` 时 `recv_len` 是 **7**，这就是 0-9-1 帧头的真实长度。

### 第七步：handle_frame/4 靠两道判据分四条路

这是整页的核心。`handle_frame/4` 有五个子句，按出现顺序分别是：

1. `(Type, 0, Payload, State)` 且 `IS_STOPPING`：只处理 method 帧，其余一律 `State`。连接正在关闭时，客户端还可能补发 `connection.close_ok`，别的一概不理。
2. `(Type, 0, Payload, State)`（其余情况）：`analyze_frame` 之后——`error` 报 `unknown_frame`，`heartbeat` 直接返回，`{method, ...}` 进 `handle_method0`，其他类型（header/body）报 `unexpected_frame`。
3. `(Type, Channel, Payload, State)` 且 `IS_RUNNING`：`analyze_frame` 之后——`error` 报错，`heartbeat` 报 `unexpected_frame`，其余进 `process_frame`。
4. `(_Type, _Channel, _Payload, State)` 且 `IS_STOPPING`：丢弃。
5. 兜底：`unexpected_frame`。

四条主路的差别可以用两个问题概括：**信道号是不是 0**、**连接是不是 running**。

| 信道 | 连接状态 | heartbeat | method | header/body |
|---|---|---|---|---|
| 0 | running / blocked | 直接返回 | `handle_method0` | `unexpected_frame` |
| 0 | pre_init / starting / securing / tuning / opening | 直接返回 | `handle_method0`（由它自己按 `when` 判状态） | `unexpected_frame` |
| 0 | closing / closed | 忽略 | `handle_method0`（该方法自己处理关闭态） | 忽略 |
| >0 | running / blocked | `unexpected_frame` | `process_frame` | `process_frame` |
| >0 | closing / closed | 丢弃 | 丢弃 | 丢弃 |
| >0 | 其余（握手未完成） | `unexpected_frame` | `unexpected_frame` | `unexpected_frame` |

第二行值得单独解释：信道 0 上的帧在非 `running` 状态（比如 `starting`、`securing`、`tuning`）**不查状态**，照样进 `handle_method0`，由 `handle_method0` 的每个子句自己 `when` 住状态。状态检查被下推到了方法级——因为握手阶段每个方法合法的状态都不一样（`start_ok` 只在 `starting` 合法、`tune_ok` 只在 `tuning` 合法），在 `handle_frame` 这一层集中判断反而写不出来。

第三行是 `IS_STOPPING` 时心跳与 header/body 被忽略，第五行是 `IS_STOPPING` 时非 0 信道全丢。这两条合起来的效果是：连接进入关闭流程之后，reader 从「协议执行者」退化成「只等 `close_ok` 的接收器」。

最后一行是最容易记错的一格：非 0 信道 + 连接还没到 `running`（客户端抢跑，握手没完就发业务帧），命中的是**第五个兜底子句**而不是「丢弃」——第五句 `handle_frame(Type, Channel, Payload, State) -> unexpected_frame(...)` 只对 `IS_STOPPING` 之外的所有状态生效，所以这里会真的报 `unexpected_frame` 关连接，而不是静默吞掉。

`analyze_frame` 只做三件事：按 `Type` 分派、按固定布局切字段、查方法名。它对 `?FRAME_METHOD` 的期望布局是 `<<ClassId:16, MethodId:16, MethodFields/binary>>`，对 `?FRAME_HEADER` 是 `<<ClassId:16, Weight:16, BodySize:64, Properties/binary>>`，`?FRAME_BODY` 直接整块当 payload，`?FRAME_HEARTBEAT` 要求**payload 为空**（模式里写死 `<<>>`）。最后一条解释了为什么一个「带内容的心跳帧」会被判成 `error` 进而报 `unknown_frame`——不是类型不认识，是长度不对。

### 第八步：process_frame 与惰性建信道

非 0 信道的帧进 `process_frame/3`，第一件事是查字典：

```erlang
ChKey = {channel, Channel},
case (case get(ChKey) of
          undefined -> create_channel(Channel, State);
          Other     -> {ok, Other, State}
      end) of
```

所以**信道进程是在该信道的第一帧到达时创建的**，不是客户端发 `channel.open` 时才创建的。这两件事在正常客户端上是同一时刻（第一帧就是 `channel.open`），但协议上并不要求——一个客户端可以在信道 3 上直接发 `basic.publish`，服务端会先建信道、再拒这个方法，错误信息是 `channel_error` 而不是「信道不存在」。这个设计省掉了一个「信道号 → 是否已开」的显式表：字典里有没有这个键，就是信道的存在性。

`create_channel` 有三道闸：`channel_count >= channel_max` 报 `not_allowed`；`is_over_limits` 查用户名下与全节点的信道数上限；`start_channel` 失败报 `internal_error`。成功之后 `erlang:monitor` 住信道进程，把两条字典记录写进去，`channel_count` 加一。

拿到 `{ChPid, AState}` 之后，真正的分派只有一处调用：

```erlang
case rabbit_command_assembler:process(Frame, AState, MaxMessageSize) of
    {ok, NewAState} -> put(ChKey, {ChPid, NewAState});
    {ok, Method, NewAState} -> rabbit_channel_common:do(ChPid, Method), ...;
    {ok, Method, Content, NewAState} -> rabbit_channel_common:do_flow(ChPid, Method, Content), ...;
    {too_large, Method, BodySize, NewAState} -> rabbit_channel:message_too_large(...);
    {error, Reason} -> handle_exception(State1, Channel, Reason)
end
```

五种返回值的区别很关键：

- `{ok, NewAState}`：帧被吃掉了但还没拼成完整方法（比如刚收到 `content_header`，在等 body）。**不投递任何东西**，只更新字典里的状态。
- `{ok, Method, NewAState}`：拼出一个无内容方法（`channel.open`、`basic.ack`、`queue.declare` 这类）。投给信道进程。
- `{ok, Method, Content, NewAState}`：拼出一个带内容的方法（`basic.publish` 加完整 body）。走 `do_flow`，并在投递后调 `control_throttle`——因为这条路径意味着客户端刚发过消息，可能需要被阻塞。
- `{too_large, ...}`：body 超过 `max_message_size` 但没超过协议硬上限。**不投递方法**，改为通知信道进程「这条太大了」，让信道回 `basic.nack` 或关信道。
- `{error, ...}`：帧序列不合规（比如 body 比声明的长）。走连接级异常处理。

`MaxMessageSize` 来自 `persistent_term:get(max_message_size)`，每帧查一次。`persistent_term` 的读是常数时间且无锁，所以这个看似昂贵的调用其实是这里最便宜的字段读取方式——它比读 `application:get_env` 快得多，而 `max_message_size` 是可以运行时改的配置。

`post_process_frame` 是投递之后的收尾，只有三种情况：`channel.close_ok` 触发 `channel_cleanup` 并 `control_throttle`；`content_header` 与 `content_body` 各自调 `publish_received`，把 `throttle.should_block` 置真并在有阻塞原因时真正进入阻塞。

### 第九步：信道 0 的状态机

`handle_method0/2` 是握手的主体，七个方法把状态推成一条链：`starting` → `securing` → `tuning` → `opening` → `running`。

`connection.start_ok`（只在 `starting`）：从客户端属性里取 `capabilities`，按 `mechanism` 查认证模块并 `init`，状态推到 `securing`，然后进 `auth_phase`。`auth_phase` 三种返回——`{challenge, ...}` 发 `connection.secure` 停在 `securing`；`{ok, User}` 发 `connection.tune` 推到 `tuning`；`{refused, ...}` 走 `auth_fail`。

`connection.tune_ok`（只在 `tuning`）做三件事：校验协商出来的 `frame_max` 与 `channel_max`、启 `queue_collector` 与 `heartbeater`、把状态推到 `opening`。校验函数 `validate_negotiated_integer_value` 的规则值得记住：**客户端报 0 表示「不设上限」，接受服务端的值**；非 0 但小于下限（`frame_max` 是 8192、`channel_max` 是 1）算协商失败；大于服务端配置的上限也算失败。失败时 `fail_negotiation` 会回一条可读的错误再关连接——规范允许在这种情况直接关 socket，但回一条错误能让客户端报出原因。

`connection.open`（只在 `opening`）是最后一个门槛：节点连接数、vhost 连接数、用户连接数三道限制，`check_vhost_access` 鉴权，`is_vhost_alive` 确认 vhost 进程活着，然后发 `connection.open_ok`、注册告警回调、启 `channel_sup_sup`、状态推到 `running`、`control_throttle` 落一次阻塞判定。到这一步客户端才可以发 `channel.open`。

`connection.close` 有两个子句：`IS_RUNNING` 时先关掉所有信道、把状态推到 `closing`、再 `maybe_close`；已经在 `closing`/`closed` 时只补一个 `close_ok`。`connection.close_ok` 只在 `closed` 时匹配，作用是给自己发一条 `terminate_connection` 消息，让 `handle_other` 走正常退出。`connection.update_secret` 是较新的方法，用于轮换凭证：更新用户状态、重查 vhost 权限、通知所有信道更新用户态，任何一步失败都报 `not_allowed`。

最后一个子句是兜底：`handle_method0(_Method, #v1{connection_state = S})` 报 `channel_error`，消息是「unexpected method in connection state」。这就是「在信道 0 上发 `basic.publish`」得到的错误——注意错误类型是 **channel_error** 而不是 connection_error，因为信道 0 也是个信道。

### 第十步：出错时的三层收敛

错误处理不是一条路，是三条，按「能不能继续这个连接」分：

**第一层，帧级致命错误。** `fatal_frame_error` 用于「字节流已经失去同步」的情况：帧太大、结束符不对。它先调 `frame_error` 发 `connection.close`，然后 `timer:sleep(3 * 1000)`，再 `throw(fatal_frame_error)`。那 3 秒是 `?SILENT_CLOSE_DELAY`，作用是给错误帧留出传输时间——如果立刻关 socket，客户端可能连 `connection.close` 都收不到，只能看到「连接被重置」。

**第二层，连接级异常。** `handle_exception/3` 六个子句按状态分：

| 状态 | 条件 | 行为 |
|---|---|---|
| `closed` | 任意 | 只记日志，返回状态 |
| running/blocked/closing | 任意 | 记日志，发 `connection.close`，关连接 |
| `starting` | `access_refused` | 看 `authentication_failure_close` 能力：有则发错误帧，无则静默关 |
| `opening` | `not_allowed` | 记日志，发错误帧后关 |
| `opening` | 其他 `#amqp_error{}` | 发错误帧，错误记成 `handshake_error` |
| `tuning` | `not_allowed` | 记日志，发错误帧后关 |
| 其他 | 任意 | `sleep(3s)` 后 `throw({handshake_error, ...})` |

那个 `authentication_failure_close` 的分支是安全设计：客户端不支持这个能力时，服务端**不能**告诉它「用户名错了」还是「密码错了」，只能静默关——否则就是一个账号枚举接口。兜底那一行同样如此，注释写的是「此时我们不信任客户端，让它等一会儿，免得反复登录失败变成 DoS」。

**第三层，静默丢弃。** `IS_STOPPING` 时的非 0 信道帧、`IS_STOPPING` 时的非 method 帧，都只 `State` 返回，连日志都没有。连接正在关闭，客户端还在发包是正常现象。

### 第十一步：1.0 的接管是一次 throw

`become_10` 只有两行，但它改变了整个进程的身份：

```erlang
become_10(State) ->
    Fun = fun(_Deb, Buf, BufLen, State0) ->
                  {rabbit_amqp_reader, init, [pack_for_1_0(Buf, BufLen, State0)]}
          end,
    State#v1{connection_state = {become, Fun}}.
```

`pack_for_1_0` 把 socket、`pending_recv`、1.0 的 helper supervisor、**缓冲区与长度**、proxy socket、连接名与四元组、stats timer、ranch ref 打包成一个元组。缓冲区要一起交出去，是因为协议头之后的字节可能已经读进来了——客户端常常把 `AMQP\x00\x01\x00\x00` 和第一帧一起发出，丢掉缓冲区就等于丢掉半帧。

`rabbit_amqp_reader:init` 接过来之后并不是直接进 1.0 帧循环，中间还隔着 SASL 层。它先把状态设成 `received_amqp3100`，调 `advertise_sasl_mechanism` 发**协议号 3 的字节串** `AMQP\x03\x01\x00\x00`——0-9-1 侧 `version_negotiation` 只把 `{3,1,0,0}` 判成 1.0，3 正是 SASL 层协议号，1.0 的连接必须先过 SASL。紧接着发 `sasl_mechanisms` 列出支持的机制，`callback` 设成 `{frame_header, sasl}`、状态推到 `waiting_sasl_init`。

`auth_phase` 的 `{ok, User}` 分支才真正完成切换：发 `sasl_outcome{code = OK}`、状态推到 `waiting_amqp0100`、`callback` 换回 `handshake` 并要 8 字节。客户端随后发 `AMQP\x00\x01\x00\x00`（协议号 0 才是 1.0 本体），`handle_input` 里那条专门的子句把它原样回发，同一时刻建 `session_sup`、状态设成 `waiting_open`、`callback` 换成 `{frame_header, amqp}` 并要 8 字节——这才是 1.0 帧循环的起点。

1.0 侧的读循环骨架和 0-9-1 一样，但帧头校验严格得多：`Size < 8`、`Size > MaxFrameSize`、`DOff < 2`、`DOff * 4 > Size`、`Type` 与当前模式不匹配，五条各自报 `framing_error`。`Size =:= 8` 是心跳（1.0 的心跳帧没有 body），直接返回状态，不切 callback。其余情况切到 `{frame_body, Mode, DOff, Channel}`，等 `Size - 8` 字节。

拿到 body 之后，扩展头的字节数按 `DOff * 32 - 64` 位算出来再剥掉，剩下的交给 `handle_frame/4`。这里的 `handle_frame` 是 `rabbit_amqp_reader` 自己的同名函数，语义完全不同：它先 `parse_frame_body`（`amqp10_binary_parser:parse` 切出 performative，剩下的字节按需当 payload），再按「是不是连接帧」和「是 amqp 还是 sasl 模式」分三路。`open`/`close` 是连接帧，就地处理；非连接帧进 `handle_session_frame`：

```erlang
handle_session_frame(Channel, Body, #v1{tracked_channels = Channels} = State) ->
    case Channels of
        #{Channel := SessionPid} -> rabbit_amqp_session:process_frame(SessionPid, Body), State;
        _ -> case ?IS_RUNNING(State) of
                 true -> case Body of
                             #'v1_0.begin'{} -> send_to_new_session(Channel, Body, State);
                             _ -> State
                         end;
                 false -> throw({channel_frame_while_connection_not_running, ...})
             end
    end.
```

这和 0-9-1 的 `process_frame` 是同一个模式：**查表，没有就惰性建，只在收到 `begin` 时建**。差别在于 1.0 里「没有这个信道又不是 begin」的帧被**静默丢弃**（返回 `State`），而 0-9-1 会造一个信道再去拒绝它。两种选择都有道理：1.0 的 session 有明确的 `begin`/`end` 语义，发往不存在的 session 的帧本来就该丢；0-9-1 没有独立的建信道方法之外的语义约束，早点建出来能给出更明确的错误。

`rabbit_amqp_session` 是 `gen_server`，`process_frame` 是 `gen_server:cast` 的一层皮——**信道/session 的帧处理是异步投递，不是同步调用**。这是 0-9-1 与 1.0 一致的地方：reader 只负责读和路由，业务在独立进程里跑。`handle_cast` 的 `try` 覆盖了 `handle_frame`，捕获 `exit:#'v1_0.error'{}` 关 session、捕获其他异常报 `internal_error`。

<figure class="wiki-viz" data-viz="rabbitmq-handshake-roundtrip" data-kind="sequence-diagram" data-title="连接握手到首条 channel.open 的往返：版本协商加七个方法把 connection_state 推到 running，第九步才落到信道进程"></figure>

## 一次操作里数据怎么变

拿一个干净客户端连上来、开一个信道、发一条 `queue.declare`，再发一条 `basic.publish` 走完。关键看状态字段与游标字段。

| 步 | 动作 | `connection_state` | `callback` / `recv_len` | 副作用 |
|---|---|---|---|---|
| 0 | TCP 三次握手完成，ranch accept | — | — | socket 建立 |
| 1 | `start_connection` 构造 `#v1{}` | `pre_init` | `uninitialized_callback` / 0 | 排 `handshake_timeout` |
| 2 | `run(recvloop(...))` 用 `switch_callback` | `pre_init` | `handshake` / **8** | 无 |
| 3 | `mainloop` 收 8 字节 `AMQP\x00\x00\x09\x01` | `pre_init` | `handshake` / 8 | 记 "accepting AMQP connection" |
| 4 | `version_negotiation` → `start_091_connection` | `starting` | `frame_header` / **7** | 发 `connection.start`，`timeout_sec = 3` |
| 5 | 收 `connection.start_ok`（信道 0、method） | `securing` | `frame_header` / 7 | 建 auth_state，`auth_phase` |
| 6 | 认证成功 | `tuning` | `frame_header` / 7 | 发 `connection.tune`（frame_max / channel_max / heartbeat） |
| 7 | 收 `connection.tune_ok` | `opening` | `frame_header` / 7 | 启 `queue_collector`、`heartbeater`，`frame_max` 生效 |
| 8 | 收 `connection.open` | `running` | `frame_header` / 7 | 三道限制、鉴权、`open_ok`、启 `channel_sup_sup`、注册告警 |
| 9 | 收 `channel.open`（信道 1） | `running` | `frame_header` / 7 | 字典无 `{channel,1}` → `create_channel`，启 `rabbit_channel`，`channel_count = 1` |
| 10 | `analyze_frame` → `{method, 'channel.open', FieldsBin}` | `running` | 同上 | `process` 返回 `{ok, Method, method}` |
| 11 | `rabbit_channel_common:do(ChPid, Method)` | `running` | 同上 | 信道进程收方法、回 `channel.open_ok` |
| 12 | 收 `basic.publish` 的 method 帧 | `running` | 同上 | `process` 返回 `{ok, {content_header, Method, 60}}`（60 是 basic 的 ClassId），只更字典 |
| 13 | 收 `content_header`（BodySize = 12） | `running` | 同上 | `process` 返回 `{ok, {content_body, Method, 12, Content}}` |
| 14 | 收 `content_body`（12 字节） | `running` | 同上 | `process` 返回 `{ok, Method, Content, method}`，`do_flow` 投递，`should_block = true` |

六点值得留意。

**第一，第 2 步与第 4 步之间 `recv_len` 从 8 变成 7。** 这个变化不是笔误：8 是协议头，7 是帧头。实测里如果看到 `recv_len` 还是 8 而收的是帧，说明版本协商没走完。

**第二，第 3 步那个字符串只在 `pre_init` 且缓冲区为空时记一次。** 代码里专门判断了这一点，注释说明目的是「别把 TCP 健康检查（连上来不发数据）记成正常连接」。健康检查被记为 debug 级，`closed` 且缓冲空时还会走 `stop(tcp_healthcheck)` 这条特殊路径，连错误都不算。

**第三，第 7 步之前 `frame_max` 一直是 8192。** 客户端在 `tune_ok` 里报的值如果大于服务端配置，`validate_negotiated_integer_value` 直接拒绝；报 0 则用服务端的值。这一步之后超长检查才换成协商值。

**第四，第 9 步的 `create_channel` 是在 `channel.open` 这一帧的处理过程中发生的，不是之前。** `process_frame` 先 `create_channel` 拿到 `{ChPid, AState}`，再用 `AState` 去 `process` 这一帧。所以顺序是：先起进程（`rabbit_channel_sup:start_link` 会一并拉起 limiter 与 writer，再由 `rabbit_channel:start_link` 起信道本体，`init` 里把 `#ch.cfg.state` 设成 `starting`），再把 `channel.open` 投过去。`create_channel` 返回值里那个 `AState` 不是信道进程给的，是 `rabbit_channel_sup` 在 `start_child` 成功之后调 `rabbit_command_assembler:init()` 拿到 `{ok, method}`，跟着 `{ChannelPid, AState}` 一起返回的。

**第五，第 12 到 14 步之间没有任何投递。** 三步的 `process` 返回值分别是「不完整」「不完整」「完整」，前两步只 `put(ChKey, {ChPid, NewAState})`。所以一个 `basic.publish` 在 reader 里表现为「三帧进、一次投递出」，中间的累积状态活在 reader 的进程字典里。

**第六，第 14 步的 `do_flow` 之后有一次 `control_throttle`。** 因为这条路径意味着客户端刚完成一次发布，可能需要被阻塞。`publish_received` 会把 `should_block` 置真——只有置真之后，`control_throttle` 才会在 `blocked_by` 非空时真正发 `connection.blocked`。没发过消息的连接即使内存告警也不会收到这条通知，省了一轮无意义的往返。

### 为什么信道 0 的方法不发给信道进程

一个自然的设计是把所有方法统一投给某个进程处理，连接级方法也发给一个「连接进程」。rabbit 没有这么做，原因有两个。

一是**状态耦合**。`connection.tune_ok` 要改的是 reader 自己的 `connection_state`、`frame_max`、`queue_collector`、`heartbeater` 四个字段。如果它被投给另一个进程，那个进程得把新状态回传给 reader，reader 再改——多一次往返，多一个可能的状态不一致窗口。握手期间的每一步都在改 reader 自己的状态，就地处理是唯一没有中间态的选择。

二是**时序**。握手阶段必须严格串行：`start_ok` 没处理完不能处理 `tune_ok`，`tune_ok` 没处理完不能处理 `open`。就地处理天然串行；投递到另一个进程则要额外保证顺序。`handle_method0` 的每个子句都用 `when` 指定了合法状态，状态不对就报错——这本身就是顺序保证。

### 为什么非 0 信道要先建进程再投递

反过来的问题：为什么不干脆在 reader 里处理所有信道的方法？因为信道状态很重——未确认投递表、消费者映射、事务状态、权限缓存，全在 `#ch` 记录里。这些状态需要独立的 GC 域和独立的失败边界：一个信道的崩溃不该带走整个连接。而且信道处理里有大量阻塞操作（查元数据、写队列、等 confirm），串在一个 reader 进程里会堵住所有信道的读包。

`process_frame` 的投递点选择得比较精确：**只投「拼好的方法」**，不投「帧」。这让 channel 进程完全不知道帧长什么样，也让 reader 可以自由决定什么时候拼、要不要拼。

## 关键取舍

### 取舍一：整个连接一个进程串行读，不做每信道读线程

代价是**跨信道没有并行**。一个连接上开 100 个信道，所有帧还是由同一个进程顺序读出、顺序 `analyze_frame`、顺序 `process`。CPU 密集型的解析（比如大 body 的切分）会堵住后面所有信道的帧。

换成「每信道一个 reader」会怎样：socket 只有一个，多进程读同一 socket 需要一把锁，锁的竞争比串行还贵；而且 TCP 是字节流，帧边界天然是全局的，不是每信道独立的。**用「一个 reader 串行读 + 异步投递」换掉「多进程抢读」，代价是解析阶段没有并行，收益是不需要任何帧级同步**。

### 取舍二：assembler 的中间状态放在 reader 的进程字典里

代价是 reader 进程字典里有 N 条 `{channel, N}` 记录，每条带着一个可能很大的 `#content{}`（多段 body 累积）。一个大消息正在传输时，这份内存挂在 reader 身上，而不是挂在会处理它的 channel 进程身上。

换成「把未完成的帧直接投给 channel 进程、让它自己拼」会怎样：reader 就真的只做切帧，逻辑更干净。但代价是每帧都要投递一次（一个大消息可能是几百帧），进程间消息量大几倍；而且 channel 进程要自己实现「等 body 补齐」的状态机，重复了 `rabbit_command_assembler` 已经写好的逻辑。**用「reader 多存一点状态」换掉「每帧一次投递 + 重复实现拼帧」，在消息体较大的场景里差距很明显**。

### 取舍三：超长检查放宽容差，允许 payload 达到 frame_max

代价是真正的一帧最坏可以是 `frame_max + 8` 字节，内存上界比理论上限松一点。

换成严格执行「整帧不超过 frame_max」会怎样：一票客户端会连不上。注释里写得很直白——不少实现把 `frame_max` 理解成 payload 上限，差 1 或差 8 是常态。**用「最多多收 8 字节」换掉「和一批客户端不兼容」**，在协议实现里是很划算的交易；而且这个宽容有上界，不是无限制放宽。

### 取舍四：1.0 靠 throw 换进程，不做统一抽象

代价是**两套读循环**：`rabbit_reader` 与 `rabbit_amqp_reader` 各有一份 `handle_input`、`handle_frame`、`switch_callback`，帧头布局、校验规则、错误处理全不一样。想改「连接的错误日志格式」，得改两处。

换成「一个 reader 里用 case 分两个协议分支」会怎样：代码看着统一，但每个函数的每个子句都要考虑两种协议，`#v1{}` 记录要同时容纳 0-9-1 的 `#connection{}` 和 1.0 的 `#v1_connection{}` 两套字段。**用「两个模块 + 一次 throw 交接」换掉「一个大模块 + 到处 if」，代价是重复，收益是每套协议的代码可以独立演进**。1.0 的会话层复杂度（信用、链路、outcome）远超 0-9-1，硬塞进一个模块会失控。

## 边界与常见误解

**误解一：以为心跳帧可以出现在任意信道上。** 实际是信道 0 的专属。`handle_frame` 里 `Channel = 0` 的子句把 `heartbeat` 直接返回，非 0 信道的子句把它判成 `unexpected_frame`。所以一个「在信道 5 上发心跳」的客户端会收到 `connection.close`，错误名是 `unexpected_frame`。

**误解二：以为超长检查是 `PayloadSize + 8 > FrameMax`。** 实际是 `PayloadSize > FrameMax`。因为 `FRAME_SIZE_FUDGE` 被定义成 `EMPTY_FRAME_SIZE`（都是 8），表达式 `FrameMax - 8 + 8` 里的两个 8 互相抵消。这个写法看着像「小心翼翼地减掉帧头再加上容差」，实际效果是把容差正好设成帧头长度。

**误解三：以为信道进程是 `channel.open` 到达时创建的。** 实际是**该信道第一帧到达时**创建的，不管那一帧是什么。`process_frame` 只看字典里有没有 `{channel, N}`，没有就 `create_channel`。所以一个客户端在信道 3 上直接发 `basic.publish`，服务端会先建信道、再拒这个方法。

**误解四：以为方法字段的解码在 reader 里。** 实际不在。reader 只把 `FieldsBin` 原样传给 `rabbit_command_assembler`，后者在拼出完整方法时才调 `decode_method_fields`。信道 0 是唯一例外——`handle_method0/3` 的入口包装会先解码，因为它要按方法名做模式匹配。

**误解五：以为 AMQP 1.0 用了另一个监听端口。** 实际是同一个 5672、同一个 accept，靠协议头的版本号切模块。`version_negotiation` 认 `{3,1,0,0}` 就走 `become_10`，把 socket、缓冲区、stats timer 打包交给 `rabbit_amqp_reader`。丢弃缓冲区是常见实现错误——客户端常常把协议头和第一帧一起发出来。

**误解六：以为信道号必须从 1 开始连续递增。** 实际只要求 `1 <= Channel <= channel_max`。`create_channel` 只查三件事：信道总数、用户名下上限、全节点上限，不查「这个号有没有被用过」。`channel.close_ok` 之后 `channel_cleanup` 会把字典记录删掉，于是同一个号可以被重新 `channel.open`。

**误解七：以为握手阶段出错会立刻断开。** 实际不一定。`handle_exception` 的兜底子句会先 `timer:sleep(3)` 秒再抛——注释写的是「此时不信任客户端，让它等一会儿，免得反复登录失败变成 DoS」。只有 `access_refused`（认证失败）和几类 `not_allowed` 有专门的快速路径，其余一律静默拖 3 秒。

**误解八：以为 `pending_recv` 是个普通的布尔标志。** 它其实表示「已经 `setopts({active, once})` 过一次、正在等内核送数据」。置真时 `recvloop` 必须回 `mainloop` 而不能 `recv`，否则同一时刻有两个读源在竞争。这个字段和 `callback`、`recv_len` 一起，构成读循环的全部控制状态。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `deps/rabbit/src/rabbit_reader.erl` | `mainloop` | 唯一一次 `rabbit_net:recv`，也是 `pre_init` 日志与 `tcp_healthcheck` 判定的地方 |
| `deps/rabbit/src/rabbit_reader.erl` | `recvloop` | 三条短路（pending/blocked/become）与 `binlist_split` 攒够就切 |
| `deps/rabbit/src/rabbit_reader.erl` | `handle_input` | 按 `callback` 分派：握手四分支、7 字节帧头、payload 加结束符 |
| `deps/rabbit/src/rabbit_reader.erl` | `handle_frame` | 五子句：信道 0 与非 0、running 与 stopping 的四种组合 |
| `deps/rabbit/src/rabbit_reader.erl` | `process_frame` | 查字典、惰性 `create_channel`、`process` 五返回值分派 |
| `deps/rabbit/src/rabbit_reader.erl` | `create_channel` | 三道限制闸、`start_channel`、两条进程字典记录 |
| `deps/rabbit_common/src/rabbit_command_assembler.erl` | `analyze_frame` | 按帧类型切固定布局，心跳要求 payload 为空 |
| `deps/rabbit_common/src/rabbit_command_assembler.erl` | `process` | method → content_header → content_body 的有状态拼帧 |
| `deps/rabbit_common/src/rabbit_command_assembler.erl` | `init` | 每个新信道的 assembler 初值是 `{ok, method}` |
| `deps/rabbit_common/include/rabbit_framing.hrl` | `FRAME_METHOD` | 1，method 帧 |
| `deps/rabbit_common/include/rabbit_framing.hrl` | `FRAME_HEADER` | 2，内容头帧 |
| `deps/rabbit_common/include/rabbit_framing.hrl` | `FRAME_BODY` | 3，内容体帧 |
| `deps/rabbit_common/include/rabbit_framing.hrl` | `FRAME_HEARTBEAT` | 8，心跳帧 |
| `deps/rabbit_common/include/rabbit_framing.hrl` | `FRAME_END` | 206，0-9-1 帧的结束符 |
| `deps/rabbit/src/rabbit_amqp_reader.erl` | `handle_input` | 1.0 的 8 字节帧头校验与扩展头剥离 |
| `deps/rabbit/src/rabbit_amqp_reader.erl` | `handle_frame` | 1.0 的连接帧 / session 帧 / SASL 帧三路分派 |
| `deps/rabbit/src/rabbit_amqp_reader.erl` | `handle_session_frame` | 查 `tracked_channels`，没有且是 `begin` 才建 session |
| `deps/rabbit/src/rabbit_amqp_reader.erl` | `send_to_new_session` | 起 `rabbit_amqp_session` 并 `track_channel` 建监控 |
| `deps/rabbit/src/rabbit_amqp_session.erl` | `start_link` | 会话进程以 `begin` 帧为构造参数启动 |
| `deps/rabbit/src/rabbit_amqp_session.erl` | `process_frame` | `gen_server:cast` 的一层皮，异步投递 |
| `deps/rabbit/src/rabbit_amqp_session.erl` | `handle_frame` | 会话内的 transfer/flow/attach/disposition 分派 |

## 参考

- [AMQP 0-9-1 规范（RabbitMQ 整理版）](https://www.rabbitmq.com/amqp-0-9-1-reference)：帧类型、信道 0 的规则、`connection.start` 到 `connection.open` 七步握手的方法定义与状态约束。
- [AMQP 1.0 核心规范（OASIS）](https://docs.oasis-open.org/amqp/core/v1.0/os/amqp-core-complete-v1.0-os.pdf)：帧头 `Size`/`DOff`/`Type`/`Channel` 四个字段的定义、`begin` 帧的 `remote-channel` 规则、SASL 层协议号。
- [RabbitMQ 连接与信道文档](https://www.rabbitmq.com/docs/connections)：`frame_max`、`channel_max`、`heartbeat` 三个协商参数的实际语义，以及握手超时的默认值。
- [Erlang/OTP gen_server 文档](https://www.erlang.org/doc/man/gen_server.html)：`rabbit_amqp_session` 用 `gen_server:cast` 收帧、用 `hibernate_after` 省内存的依据。
- [ranch 用户指南](https://ninenines.eu/docs/en/ranch/2.1/guide/)：`rabbit_reader` 作为 ranch 协议进程的启动方式，以及 accept 之后 socket 如何交进来。

## 与主核 / AI 的关系

主核（`engine/db/`）没有网络层，协议入口这一层根本不存在——它从 `db_*` 公开 API 直接被调用，没有帧、没有握手、没有信道。这一页讲的这套东西说明「一旦要接网络，入口层会长成什么样」。四条工程启示：

1. **字节流的切分需要一个显式的「我在等什么」字段。** `callback` 加 `recv_len` 只有两个字段，却完整描述了握手、帧头、payload 三个阶段。任何需要从流里切记录的代码，如果靠「读了多少字节」的裸计数器，很快会写成一堆偏移量；显式的目标状态能让每条分支自解释。
2. **状态检查要放在能用 `when` 写出来的那一层。** `handle_frame` 只在信道 0 与非 0 这一层做状态判断，具体到「`tune_ok` 只在 `tuning` 合法」下推给 `handle_method0` 的子句。集中检查在状态多、方法多的时候写不出来，分层检查才能既严格又可读。
3. **惰性创建比显式登记表更省。** 信道存不存在，就是进程字典里有没有那个键；不需要一张「已开信道号」的集合。省掉的不只是内存，还有「建表与用表不一致」这类 bug 的来源。
4. **宽容要有明确的上界。** `frame_max` 检查放宽容差就是这种宽容：它必须写成显式条件并注释原因（注释里写的是「不少客户端把 frame_max 理解成 payload 上限」）。否则下一个人会把它当 bug「修复」，然后一批客户端连不上。
