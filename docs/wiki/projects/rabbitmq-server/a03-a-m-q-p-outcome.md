---
project: rabbitmq_server
feature: a-m-q-p-outcome
title: AMQP 1.0 会话、链路信用与 outcome
page_type: feature
schema_version: 2
refs:
  - path: deps/rabbit/src/rabbit_amqp_session.erl
    symbols: [init, handle_frame, handle_attach, handle_outgoing_link_flow_control, handle_credit_reply0, pop_credit_req, sent_pending_delivery, incoming_link_transfer, process_routing_confirm, settle_op_from_outcome, maybe_grant_link_credit, grant_link_credit, handle_stashed_settled, handle_stashed_rejected, send_delivery_state_changes, session_flow_control_received_transfer, session_flow_control_received_flow, send_dispositions, cap_credit]
  - path: deps/rabbit/src/rabbit_queue_type.erl
    symbols: [init, deliver, settle, credit, consume, remove, handle_down, handle_event]
  - path: deps/amqp10_common/src/amqp10_util.erl
    symbols: [link_credit_snd]
  - path: deps/amqp10_common/src/serial_number.erl
    symbols: [add, compare, ranges, range_size, foldl, diff]
---

# AMQP 1.0 会话、链路信用与 outcome

## 先讲个场景

一个 AMQP 1.0 客户端用 proton（C 的）或 Qpid JMS 连上 5671，在一条会话上开了一条入站链路往 `orders` 交换机发消息（`settled=false`，即「你收到了要告诉我」），又开了一条出站链路从 `jobs` 队列收消息。它的行为有三处让新手困惑。

第一处：它一口气灌了 170 条 publish，然后发现自己「卡住了」——不是报错，就是再也发不出去，直到队列那边确认了前一小部分，它才被放行继续发。这不是网络慢，是服务端故意只给它 170 条「在飞额度」，还只在额度掉到一半时一次补满。

第二处：服务端确认消息的 `disposition` 不是一条一条回的。客户端发了 100 条，最后只收到三帧 `disposition`：一帧说「0 到 37 全部 accepted」，一帧说「38 到 88 全部 accepted」，还有一帧给单个序号回了 `released`。为什么能这样合并？为什么偏偏中间混着一条 `released`，而它前后的消息都是 `accepted`？

第三处：一条消息路由不到任何队列时，它收到的不是「成功」，也不是「拒绝」，而是 `released`——「你再找个地方投吧」。而改用 `settled=true` 发（即「我不关心你收没收到」）时，同一条路由不到的消息，它什么都收不到，静默消失。仅仅改一个 settle 标志，失败的语义就翻了面。

这三件事分别对应本页的三层东西：**信用**（link credit 与 session window 两级流量控制）、**未确认账本**（一条消息欠几个队列、几个队列都到齐了才出门）、**outcome 结算**（accepted / rejected / released / modified 四种终局各自把消息送回哪里）。上一页（a02）讲的是 AMQP 0-9-1 信道进程 `rabbit_channel` 怎么按方法推进状态；这一页换一个协议入场的进程——AMQP 1.0 的会话进程 `rabbit_amqp_session`——讲它怎么用完全不同的两套号（传输号与交付号）和一套信用账，把同样的事做掉。

## 一句话职责

`rabbit_amqp_session` 是每条 AMQP 1.0 会话的独立 `gen_server`：`init/1` 从客户端的 begin 帧抄下对方的窗口与下一个传输号，自己回一个 begin，初始化入站窗口（默认 400）与两张链路表；此后每条帧经 `handle_cast({frame_body, FrameBody})` 进 `handle_frame/2` 按 performative 类型分派，入站消息走 `incoming_link_transfer/4` 投进队列并记进该链路的未确认账本，出站消息先攒进 `outgoing_pending` 队列、窗口允许时才写出并记进会话级未结算表，客户端的 disposition 走 `settle_op_from_outcome/1` 翻成队列侧的 `complete` / `discard` / `requeue` / `modify` 四种操作；队列确认到达时先攒进 `stashed_*` 暂存列表，在 `send_delivery_state_changes/1` 里按「先 rejected、再 accepted、detach 必最后」一趟发完，顺带把入站信用按「用掉一半才补满」的方式归还。

## 机制是什么

### 它解决什么

**把「发送方能发多少」写成可协商的整数，而不是靠操作系统缓冲区。** 0-9-1 没有这个概念：信道发流控靠的是 writer 进程的队列长度和 credit_flow 的进程间信用，客户端发基本不受服务端计数约束。1.0 不一样，规范里链路信用（link credit）与会话窗口（session window）是协议本身的一部分：接收方在 attach 时给发送方一个额度，发送方每发一条交付就扣一，到期再补。服务端的实现把这个额度做成三档具体的数：链路额度上限默认 170（`DEFAULT_MAX_LINK_CREDIT`），队列侧额度上限默认 256（`DEFAULT_MAX_QUEUE_CREDIT`），会话入站窗口默认 400（`DEFAULT_MAX_INCOMING_WINDOW`）。

**把「一条交付是否终结」写成四种 outcome，并由服务端翻译成队列侧的 settle 操作。** 客户端对入站消息的确认不是「ack 了」这么简单，而是可以选择 `accepted`（收下）、`rejected`（丢弃）、`released`（退回重投）或 `modified`（改动后重投）。服务端在 `settle_op_from_outcome/1` 里把它们一一翻成队列侧的 `complete`、`discard`、`requeue` 与 `{modify, DeliveryFailed, UndeliverableHere, Annotations}`。客户端选错 outcome 直接改变消息命运——这是本页最贵的一个误解点，后面专门一节讲。

**让「发给客户端的消息」与「客户端发来的消息」在会话进程里各走一条独立的流水线。** 入站方向是：传输序号记账（窗口）→链路额度记账（信用）→拼整条消息→路由→投队列→进未确认账本。出站方向完全反过来：队列交付→攒进待发队列→（被会话窗口挡住时先不动）→写出传输帧→记进未结算表。两个方向共用一个会话进程，但各有各的流水线、各有各的账本、各有各的号码。

### 它不解决什么

- **不做 1.0 之外的路由与权限策略选择。** 投递目标由 attach 时定的终点（exchange + routing key，或匿名的 `to` 地址）决定，权限走 `check_resource_access/4` 与 topic 级校验，与 0-9-1 的信道权限缓存是两套独立实现；会话进程只管调用，不管策略内容。
- **不保证 `outgoing_window` 的约束。** 自己回的 begin 里 `outgoing_window` 恒为 UINT_MAX（即 2 的 32 次方减 1），代码注释明说「我们省略了对 outgoing-window 的维护」——服务端不计数自己向客户端发了多少帧，只受对端 `remote_incoming_window` 的约束。需要知道的是：这不是疏忽，是注释里写明的取舍，理由是「未结算表的一条记录远比消息本体便宜」。
- **不实现旧版 classic 镜像那套复制。** 会话进程只调 `rabbit_queue_type` 统一接口（`deliver/4`、`settle/5`、`credit/6`、`consume/3`），队列类型是 classic、quorum 还是 stream，会话进程不需要知道。
- **不直接写 socket。** 所有出帧走 `rabbit_amqp_writer:send_command/3` 或 `send_command/4`（带 payload 或同步等待）。会话进程只维护「该往哪个信道、发什么 performative」。

### 上下游是谁

- **上游**：`rabbit_amqp_reader` 把解码后的帧体 cast 给 `rabbit_amqp_session:process_frame/2`；本会话进程由 reader 在收到 begin 帧后通过 `start_link/10` 拉起，并 `pg:join` 进会话组（`pg_scope/0`）。
- **下游**：`rabbit_queue_type`（`deliver/4`、`settle/5`、`credit/6`、`consume/3`、`cancel/3`、`remove/2`、`assign_deferred/4`）；`rabbit_amqp_writer`（出帧）；`rabbit_exchange:route/3` 与 `rabbit_db_queue:get_targets/1`（入站路由的后半程，前半程在会话进程里）。
- **计算帮手**：`amqp10_util:link_credit_snd/3`（用序号算术算有效信用）、`serial_number` 模块的 `add/2`、`compare/2`、`ranges/1`、`range_size/2`、`foldl/4`、`diff/2`（32 位序号的环绕比较与区间折叠）。

<figure class="wiki-viz" data-viz="rabbitmq-amqp10-credit-budget" data-kind="space-scale" data-title="三档信用预算同框：链路额度 170、触发补发的半额 85、队列侧上限 256、会话入站窗口 400 与其半额 200"></figure>

## 数据结构长什么样

### 两类链路，两个方向

会话进程的 `#state{}` 里有两张链路表，方向相反，字段对称，但装的东西完全不同：

- `incoming_links`（`handle => #incoming_link{}`）：客户端是发送方、服务端是接收方。每条记录固定了这条链路的 exchange 与 routing key（attach 时定死、终身不变；匿名的 `to` 模式例外，每条消息自己带 `to`）。记录里有 `credit`（还剩多少在飞额度）、`delivery_count`（对方在 attach 里给的起始序号，服务端只做加减）、`snd_settle_mode`（对方声明的发送结算模式）、`incoming_unconfirmed_map`（本页主角，未确认账本）。
- `outgoing_links`（`handle => #outgoing_link{}`）：服务端是发送方、客户端是接收方。每条记录里同时躺着两套流控状态——`client_flow_ctl`（与客户端之间的信用，信用初值 0，靠客户端 FLOW 帧喂进来）与 `queue_flow_ctl`（与队列之间的信用，被封顶在 `max_queue_credit`）。还有一个布尔 `at_least_one_credit_req_in_flight` 和一个 `stashed_credit_req`，用来保证「给队列的信用请求一次在飞、多的先存起来」。
- 管理链路单独成表（`incoming_management_links`、`outgoing_management_links` 与 `management_link_pairs`），走的是 `/management` 地址的成对终点，与普通消息链路不共用字段。

还有一处细节容易忽略：入站链路的 `credit` 初值是 `MaxLinkCredit`（默认 170），而且 attach 的回帧里还会立刻带一帧 FLOW 把这个数告诉客户端。出站链路则一步就停在 attach 回帧——不立刻给信用，要等客户端 FLOW。

### #incoming_link 的未确认账本

账本藏在链路记录里，不在会话级：

```erlang
incoming_unconfirmed_map = #{} :: #{delivery_number() =>
                                    {#{queue_name() => ok},
                                     IsTransferSettled :: boolean(),
                                     AtLeastOneQueueConfirmed :: boolean()}}
```

外层键是客户端在传输帧里自带的 `delivery-id`（交付号，会话范围内由发送方分配），value 是三元组：内层 map「还欠哪些队列的确认」、一个布尔「这一帧是不是 sender-settled」、一个布尔「至少是否已有一个队列确认过」（队列被删时要用它决定回 accepted 还是 released）。和 a02 里 0-9-1 的 confirm 账本长得像，但主语换了：0-9-1 那本账在信道进程里、按发布序号记、序号是服务端发的；这里账在**链路**里、按交付号记、交付号是**客户端**选的。服务端在 `process_routing_confirm/4` 里有一句硬断言 `false = maps:is_key(DeliveryId, U0)`——同一条链路上交付号重复会直接崩，因为这说明客户端违约了号码唯一性。

路由不到消息时的处理也要先说明，因为它和 outcome 语义直接挂钩：`process_routing_confirm([], Settled=true, _, U)` 只计数 `messages_unroutable_dropped`，回帧列表为空（入账本不存在）；`settled=false` 时回一帧 `released` disposition（`messages_unroutable_returned`）。也就是说，**「没地方可投」在 unsettled 模式下被当成 released 退回去让发送方自己处理，在 settled 模式下则被当成「你说了不关心，我就丢了」**。

### #state 的两套窗口与四个号码

会话级状态里与流控有关的字段有四组，混在一起读必错，逐个拆开：

| 字段 | 方向 | 含义 | 拒绝方式 |
|---|---|---|---|
| `next_incoming_id` | 入站 | 对方下一个传输帧的隐含序号（不出现在帧里，靠逐帧 +1 推算） | 收到 FLOW 时用 `serial_number:range_size/2` 比对，倒退则报 `window-violation` |
| `incoming_window` | 入站 | 服务端还允许对方在此会话再发几帧传输，`init/1` 里设为 `max_incoming_window`（默认 400），有资源告警时直接为 0 | 每收一帧传输先扣 1，扣穿到 `-margin` 以下报 `window-violation`（默认 margin = 0，一帧都不许超） |
| `next_outgoing_id` | 出站 | 服务端下一个传输帧的隐含序号，从 0 起、每帧 +1（大消息多帧时每帧也加） | 无——只随 `session_flow_control_sent_transfers/2` 累加 |
| `remote_incoming_window` | 出站 | 对方还允许服务端再发几帧传输，由对方 FLOW 帧里的 `incoming_window` 减去在飞数算出 | `send_pending/1` 见到 0 就停手 deliveries 先攒在 `outgoing_pending`，FLOW 帧仍可发 |

容易混的是 `incoming_window` 与 `remote_incoming_window` 只差一个前缀：前者管「别人能给我发多少」（我定的，后缀规则在我代码里），后者管「我能给别人发多少」（对方定的，靠对方 FLOW 维护）。回 begin 帧时服务端把自己的 `incoming_window` 写进帧里、把 `outgoing_window` 写成 UINT_MAX 给对方，所以对方收到时就知道它能向服务端发多少帧、而服务端不限制向对方的发送。服务端每发一帧传输就把 `remote_incoming_window` 减一、把 `next_outgoing_id` 加一，窗口见底就只攒不发；对方 FLOW 到来时（`session_flow_control_received_flow/2`）服务端按 `max(0, 对方窗口 - 在飞数)` 重算这扇窗。

还有两个与传输号无关的号码：`outgoing_delivery_id`（服务端每发一条**消息**自增一次，大消息切多个传输帧只算一条）和 `outgoing_unsettled_map`（按这个交付号索引的会话级出站账本，值是 `#outgoing_unsettled{msg_id, consumer_tag, queue_name}`）。一句话：**传输号管帧，交付号管消息；发送方向只认交付号做账，套帧只认传输号做窗。**

### #outgoing_link 的三方信用

出站方向的信用不是一个数，是三个参与方在转圈：客户端（给多少 link credit）、会话进程（封顶后转给队列多少）、队列（真正投递了多少）。三方各记一份：

- `#client_flow_ctl{delivery_count, credit, echo, properties}`：对客户端的那份。`credit` 是客户端 FLOW 里声明的可用信用经序号算术修正后的有效值，初值 0。
- `#queue_flow_ctl{delivery_count, credit, drain}`：对队列的那份。`credit` 是会话进程实际发给队列的批大小，永远 `min(客户端有效信用, max_queue_credit)`，即 `cap_credit/2`。
- `at_least_one_credit_req_in_flight`：发给队列的信用请求是否在飞。true 时来的新 FLOW 先存进 `stashed_credit_req`（带上 deferral token），等队列回 credit_reply 再 `pop_credit_req/4`。

和入站方向的「用一半补满」不同，对队列的信用是「队列回多少批、客户端还剩多少」的滚动补给：ACK 链（下面第七步）里每消费掉一份额度就可能触发下一批。关键在于**客户端信用可以远大于队列上限**（客户端给 10000、队列封顶 256），会话进程只把封顶后的数喂给队列，队列回的 `delivery_count` 也是按它实际收到的批算的；客户端 FLOW 里的 `delivery_count` 与队列回的 `delivery_count` 是两条独立的序号链，靠 `amqp10_util:link_credit_snd/3` 的序号减法对齐。

<figure class="wiki-viz" data-viz="rabbitmq-amqp10-credit-dual" data-kind="struct-layout" data-title="双链路双信用：出站链路里客户端信用与队列信用各一份，之间隔着封顶、暂存与在飞标记三道手续"></figure>

## 怎么实现的

### 第一步：init/1 从 begin 帧抄窗、回 begin、装告警

会话进程的 `init/1` 吃 10 元组参数（reader、writer、信道号、帧大小上限、user、vhost、container_id、连接名、是否 JMS、begin 帧）。它在参数匹配上就拒绝了一种情况：begin 帧的 `remote_channel` 必须是 `undefined`（注释引规范条文：本地发起的会话不许设远端信道）。随后做的事有四件：

1. **建进程组并登记资源告警**：`pg:join(pg_scope(), self(), self())`；向 `rabbit_alarm:register` 登记回调（`{?MODULE, conserve_resources, []}`）；返回的告警源集合存进 `#cfg.resource_alarms`，决定初始入站窗口是开满还是 0。
2. **算三档上限**：`max_link_credit`、`max_queue_credit`、`max_incoming_window` 分别从 config 读、带默认值（170 / 256 / 400），用 `is_valid_max/1` 断言合法（能被当 uint 用）。`EffectiveHandleMax` 取本机 `link_max_per_session - 1` 与客户端 begin 里给的 `handle_max` 的较小者——链路句柄的上限是双方较小的。
3. **回 begin 并发出去**：`remote_channel` 填本会话的信道号（ushort），`next_outgoing_id` 为 0，`incoming_window` 为告警空则满窗（`MaxIncomingWindow`）否则 0，`outgoing_window` 为 UINT_MAX（大数：无穷大常数），`handle_max` 为上面算出的有效值。`rabbit_amqp_writer:send_command/3` 直接发。
4. **装 state**：`next_incoming_id` 直接采纳 begin 帧里对方宣告的 `next_outgoing_id`（即对方的下一个传输号）；`remote_incoming_window` 采纳对方 begin 里的 `incoming_window`；`outgoing_delivery_id` 从 0 起；链路表、账本、待发队列全空。业务上值得盯住的还有 `incoming_window_margin`（默认 0）：这是它容忍客户端超发几帧传输的余量，默认一帧不许超。

`init/1` 的最后一句注释很实在：它统计会话级变量（窗口、账本）都装在 `#state{}` 里，告警回调 `conserve_resources/3` 收到告警时 cast 回来把窗口清零或恢复（见第十步末尾）。状态的初值全部来自这一帧 begin——会话进程从出生第一秒起就带了对端的窗宽。

### 第二步：一帧进来先过会话窗，再按 performative 分派

所有帧经 `handle_cast({frame_body, FrameBody}, ...)` 进 `handle_frame/2`。它的头一个动作不是分 performative，而是调 `session_flow_control_received_transfer/1`——注意，这个函数只在 `handle_frame` 的传输帧子句（带 handle 的 `#'v1_0.transfer'{}`）里被调用，也就是说**只有传输帧扣会话入站窗，attach / flow / disposition / detach / end 不扣**。它做三件事：`incoming_window - 1`；若扣穿到 `-margin` 以下，抛 `window-violation` 会话错误；若扣完 `<= max_incoming_window div 2`（默认 200）且当前无资源告警，生成一帧只有会话流控信息的 FLOW 回给对方、并把 `incoming_window` 直接重置满窗——这是「用掉一半就续杯」，和链路信用同一套节奏，但数值与触发条件完全独立。

分派本身是按 performative 的模式匹配顺序排的：transfer（带 handle）、transfer（无 handle，补 `<<>>` payload 后走同一路）、flow、disposition、attach、detach、end、兜底。兜底子句对任何没排上号的帧报 `internal-error` 并关会话——没有防御性地默认放行。transfer 子句按 handle 在 `incoming_links` 里找链路，找不到就转管理链路路径（`incoming_mgmt_link_transfer/3`），管理链路也没有就报 `unattached-handle` 会话错误。

attach 子句值得单独说它的两层校验：先查 handle 是否已占用（`validate_handle_not_in_use/2`，句柄重复直接错误，因为一个会话里一个 handle 只能绑一条链路），再 `validate_attach/1`（coordinator 终点、预置的 unsettled map、`incomplete_unsettled=true` 等组合逐个拒绝；`snd_settle_mode` 与帧的 settled 标志不一致也在这一层拦）。校验都过了才进 `handle_attach/2` 按 role 分子句建链路；任一层失败，处理不是直接关会话，而是回一对「attach 回帧（把失败镜像回去）+ detach（closed=true，带错误条件）」并把这条链路从表里删掉——规范里的「链路端点出错必须 detach 并销毁」就是这一组动作。

### 第三步：attach 建链路时把信用初值写死

`handle_attach/2` 按 role 分四个子句（管理链路成对、入站链路、出站链路），其中普通链路的初值最能说明这套信用模型的设计。

入站链路（客户端发送）：先 `ensure_target/4` 把 target 解成 exchange 与 routing key（并做写权限检查，带权限缓存）；客户端 `snd_settle_mode` 若是 settled 则记 settled、否则一律记 unsettled（注释说 mixed 模式留待将来，目前当 unsettled 处理）。链路记录里 `credit = MaxLinkCredit`（默认 170），`delivery_count` 取客户端 attach 里的 `initial_delivery_count`。回帧两帧：attach 回帧（role 换成 receiver、`rcv_settle_mode` 用 FIRST、`max_message_size` 按持久配置）与一帧 FLOW（`link_credit = MaxLinkCredit`，`delivery_count` 为客户端给的序号）把额度下发。

出站链路（客户端接收）：先 `ensure_source/6` 把 source 解分类队列并做读权限与 topic 权限检查；记录里 `client_flow_ctl.credit = 0`、`queue_flow_ctl.credit = 0`——**初期一分信用都没有**。回帧只有 attach 一帧（role=sender，`initial_delivery_count` 从 0 起），随后客户端要用 FLOW 帧来喂信用。消费参数通过 `rabbit_queue_type:consume/3` 交给队列（Spec 里 `mode = {credited, 0}`，即信用模式、序号从 0 起；`limiter_pid = none`，不经 0-9-1 的 limiter）。这里有个容易看漏的点：出站链路的 `send_settled` 由客户端 attach 的 `snd_settle_mode` 决定——客户端选 settled 时服务端把每条传输帧都标 settled（消息发出去就算终结，队列侧直接 ack），选 unsettled 时服务端必须等 disposition 才 settle（账记在 `outgoing_unsettled_map` 里）。

### 第四步：入站消息拼完、路由、投队列、进账本

`handle_frame` 命中已附链路后调 `incoming_link_transfer/4`。这个函数有五个子句，按到场顺序排：多传输消息的首片（`more=true` 且此前没有暂存）、多传输消息的续片（`more=true` 且已有暂存）、信用耗尽（`credit =< 0` 时立刻 detach 并报 `transfer-limit-exceeded`）、正式单帧或收尾帧、以及——实际正式子句是第四个，前三个是它的前缀条件。

正式子句的流水线是这样的。先收拢 payload：若前面攒过 `multi_transfer_msg`（按逆序存的片段列表加总大小、首片交付号、首片 settled 标志），把新到的一片拼上 `lists:reverse` 回正，并逐条校验续片的 `delivery-id` 与 `settled` 与首片一致（`validate_multi_transfer_delivery_id/2`、`validate_multi_transfer_settled/2`）、累计大小不超链路的 `max_message_size`（`validate_message_size/2`）。`rcv_settle_mode` 在这一层最后验一次（FIRST 模式与 settled 标志矛盾则拒绝）。

接着把消息送进队列：`mc:init(mc_amqp, PayloadBin, #{})` 解成协议无关的消息记录；`lookup_target/7` 定 exchange 与全部 routing keys（链路挂的是单个 key 时用链路 key；匿名终点 `to` 时从消息头 `to` 解析，支持 address v2 的 `/exchanges/...` 与 `/queues/...` 写法），期间顺带验 `x-cc` 注解里的额外路由键个数上限；`check_user_id/2` 验消息头里的发布者与登录用户一致；`check_write_permitted_on_topics/4` 做 topic 写权限；`rabbit_exchange:route/3` 路由拿到目标队列名（带 `return_binding_keys`），`rabbit_db_queue:get_targets/1` 换成队列句柄，再补 `rabbit_amqqueue:prepend_extra_bcc/1` 的密送副本。最后 `rabbit_queue_type:deliver/4` 投递，options 里带 `correlation => {HandleInt, DeliveryId}`——这就是日后 `handle_queue_actions/2` 里 `{settled, QName, Correlations}` 的每一项的来源。deliver 返回 `{ok, QStates, Actions}` 后，代码**先登记账本再处理 actions**（注释写得很明白：actions 里可能包含本次投递的拒绝，账本必须先有这条）：`process_routing_confirm(Qs, Settled, DeliveryId, U0)` 把内层 map 装满全部目标队列，在三个子句里按「无队列且 settled / 无队列且 unsettled（回 released）/ 有队列（登记）」分别结算；随后 `handle_queue_actions(Actions, State1)` 把本轮动作攒进暂存列表（等等，动作在这一程是直接攒入 `stashed_*`、不立刻发）。

最后扣信用并可能补发 FLOW：`DeliveryCount + 1`、`Credit - 1`，然后过 `maybe_grant_link_credit/5`——若信用 `<= MaxLinkCredit div 2`（默认 85）**且**账本大小 `< MaxLinkCredit`（默认 170），回一帧 FLOW 把信用补到满格（`MaxLinkCredit`）并把链路信用写回满值；否则 FLOW 列表为空。注意第二个条件：账本里还欠 170 条以上的确认时，即使信用见底也不补——这正是开篇第一问的答案的一半：生产者卡住不是网络问题，是 `grant_link_credit/3` 的第二条件把额度按住了。补发的 FLOW 帧与本轮的 disposition 拼在一起经 `reply_frames/2` 写出（`reply_frames` 会按 `session_flow_fields/2` 把会话级四个流控字段塞进每一帧 FLOW）。

匿名称终点失败时有一条专路值得单说：`lookup_target` 返回 `{error, {anonymous_terminus, true}, Err}` 时，传输已 settled 就直接 detach（消息已终结，没法挽回）；未 settled 就回一帧 `rejected` disposition（带 Err，`info` 里附 delivery-tag），链路保留，信用照常扣并可能补——同一个终点错误，settled 与否决定了「直接断链」还是「逐条拒绝、链路留着等下一条」。这条分支是 `incoming_link_transfer/4` 返回 `{ok, ...}` 而非 `{error, ...}` 的少数情况之一。

### 第五步：队列动作先攒后发，顺序钉死

队列侧回来的 actions 不在投递现场发回客户端。`handle_queue_actions/2` 是一个 fold，按子句把队列动作翻译成会话状态：`{settled, ...}` 与 `{rejected, ...}` 进 `stashed_settled` / `stashed_rejected` 列表，转正为 `{DelId}` 集合；`{released, ..., timeout}`（消费者超时）进 `stashed_consumer_timeout`（按 `{CTag, MsgId}` 键的 map）；`{deliver, ...}` 当场交给 `handle_deliver/4` 进待发队列；`#credit_reply{}` 进 `outgoing_pending` 等回；`{queue_down, ...}`、`{queue_deleted, ...}` 分别进 `stashed_down`、`stashed_eol`；兜底子句把 `block` / `unblock` 这类动作直接忽略（注释：入站防洪靠「未确认数涨了就不给信用」的机制，不走 0-9-1 credit_flow 那套）。

真正的发送在 `send_delivery_state_changes/1`，两处入口都调它：`noreply/1`（每次 `handle_cast` / `handle_info` 正常收尾前）与 `send_buffered/1`（`handle_cast({frame_body, ...})` 返回 `{ok, ReplyFrames, State}` 后先发本轮回帧、再 `noreply(State)` 时）。`send_delivery_state_changes/1` 的头一个子句在五张暂存结构全空且 timeout map 空时直接原样返回，省掉后面所有活；否则严格五步走（下面各写一步）。

**第一步，先处理 rejected。** `handle_stashed_rejected/1` 逐条把队列拒收的交付逐个从各自链路的账本里 `maps:take` 出来：若该交付原本是 sender-settled（`Settled=true`），账本删掉这条、**不生成 disposition**（客户端已说不关心），但仍按下面的规则尝试给这条链路补信用；若 unsettled，按 `{QNameBin, Reason}` 分组攒成 disposition 列表。分组很重要：同队列同原因的多条拒收合为一组、最后各发一帧 rejected（每帧内序号按 `serial_number:ranges/1` 合并成区间）。原因映射在 `rejected/2` 三个子句里：`maxlen`→`resource-limit-exceeded`、`msg_property_limit`→`resource-limit-exceeded`（带 property-limit 信息）、`down`→`precondition-failed`（带 unavailable 信息）。注意 rejected 的 disposition 用 `settled=true` 发（角色 receiver），即服务端单方面宣判这条的终局。

**第二步，再处理 settled。** `handle_stashed_settled/2` 与上一步同构，但内层 map 的处理多一层：一条交付若还欠「多个队列」，先把本队列从欠账里删掉、并把第三元的 `AtLeastOneQueueConfirmed` 置真，**不生成 disposition**（其它队列还没到齐）；若欠的恰好只剩这一个（`UnconfirmedQs =:= 1` 前提下），删整条账本项，未 settled 的攒进 accepted 列表、settled 的直接丢弃不发。每一项处理完顺手调一次链路版的 `maybe_grant_link_credit/4`（注意 arity 不同：它是 (MaxCredit, Handle, Link, AccMap)，入站投递时用的是五元版）——信用 `<= 半额` 且账本 `< MaxLinkCredit` 时把该链路的补额登记进 `GrantCredits` map（累积着一份 HandleInt → DeliveryCount 的「待发 FLOW」表），最终写成帧。于是队列确认这一动作会触发两种出站流量：accepted disposition 与回补的 FLOW，两者各走各的分工。

**第三步，accepted 与 released 落地。** 队列删了（`stashed_eol` 非空）走 `handle_stashed_eol/3`，五步里这一步处理最久，第十步单说；这一步只收尾前两步的结果：先把 accepted 列表经 `send_dispositions/6` 发出（`#'v1_0.accepted'{}'`，role=receiver，settled=true），`send_dispositions` 内部把序号列表按 `serial_number:ranges/1` 合并后每区间一帧（单点区间 `last` 置 undefined 省字节）。若有 eol 产生的 released（见第十步），也在这里一并发出——顺序是 released 先发或 accepted 先发？代码顺序是：先 `send_dispositions(ReleasedIds, #'v1_0.released'{}, ...)` 再 accepted（第十步产生时）。最后 `messages_confirmed` 计数。

**第四步，detach 在所有 disposition 之后发。** `lists:foreach` 把攒下的 detach 帧（down 与 eol 链路被销毁时生成）逐帧发出。注释写得很直白：「Detach 发在 Disposition 之后，这样客户端能先处理 disposition 再处理链路关闭」——如果先发 detach，客户端的第一反应是链路没了，后面的 disposition 就成无主之物了。

**第五步，FLOW 补额发在最后。** `GrantCredits` map 里每一项（handle → delivery_count）发一帧 FLOW（`link_credit = MaxLinkCredit`）。放在最后的好处是：客户端先看到「这批消息被终结了」再看到「额度回来了」，这与入站投递时「账本登记后 FLOW 附带」的顺序一致。最后进入 `send_pending/1` 把待发队列里的 deliveries、credit_reply、FLOW 按序发（第十一步）。

还有一个门要注意：这五步只在「暂存结构非空」时才全程跑，空时头一个子句直接返回。`noreply/1` 在每个 `handle_cast` 与 `handle_info` 正常返回前都会走 `send_buffered/1`，所以实际场景里每条队列动作攒进来后、最近的一次正常返回就会把它们发掉——攒批的窗口只有一个 gen_server 回合。`noreply_coalesce/2` 是例外：它在暂存有内容且待发队列非空时用 timeout=0 延一回合再 `noreply`（让同一批回合里的动作合并），但待发队列空时照常立即 `noreply`——注释解释：volatile 队列那条路必须先把 credit_reply 发给它，避免下一批 deliveries 到得太早把队列溢出。

<figure class="wiki-viz" data-viz="rabbitmq-amqp10-disposition-roundtrip" data-kind="sequence-diagram" data-title="一趟发布的结算往返：客户端、会话、队列、writer 四方参与，信用何时回补、disposition 何时合并都标在弧线上"></figure>

### 第六步：客户端 disposition 进来，按信用挑证据、先删账后 settle

客户端对出站消息的确认是 disposition 帧，role=receiver 分支在 `handle_frame/2` 里（`settled` 字段记下客户端是否把这帧当终结回执）。它先按 `first / last` 算范围大小（`serial_number:range_size/2`，不合法区间直接报 `invalid-field` 并关会话），账本为空（`map_size = 0`）时直接原样返回（含 disposition 本身若 settled=false 也不回执——因为会话账本已经空了，没什么好对称回的）。

挑证据有两条路，代码按成本在 `DispositionRangeSize =< UnsettledMapSize` 时二选一：范围小就用 `serial_number:foldl/4` 从 first 沿序号走、逐个 `maps:take` 把命中的 `#outgoing_unsettled{}` 收进按 `{QName, Ctag}` 分组的 `Settled` 堆；范围大（range 含大量不在账本里的序号）则用 `maps:iterator` 从 map 头部只走 `compare(D1, D2) =/= greater` 的条目、用 `range_size(First, DeliveryId)` 判定是否在区间内。两条路结果相同：（DeliveryId → #outgoing_unsettled 不再在账本里，msg_id 按队列与消费者分组恢复发送顺序（reverse 回正））。`serial_number` 的序号是 32 位环绕的，`add/2`、`compare/2`、`range_size/2` 都按环绕语义算，账本里较老的 id 排在较新 id 之前——「小于」不总是整数意义上的。

证据拿到手后，`settle_op_from_outcome/1` 把 outcome 翻成队列操作：accepted→`complete`、rejected→`discard`、released→`requeue`、modified→`{modify, DeliveryFailed, UndeliverableHere, Annotations}`（Annotations 只保留以 `x-` 开头的键与 `x-opt-deferral-token`（须为 utf8、≤256 字节），非 x- 的保留键没有匹配子句——客户端送错了这类键会让会话进程以 function_clause 崩掉断线）。未知 outcome 值直接 `protocol_error invalid-field` 关会话，不猜。四种 op 每一种都会真正去调 `rabbit_queue_type:settle/5`：`complete` 是 ack（删）、`discard` 是丢弃（nack 无重投）、`requeue` 是 nack 带重投、`{modify, ...}` 是改了标注再重投——`modified` 中的 `delivery-failed` 与 `undeliverable-here` 两个布尔原样透传给队列类型模块，不同队列类型对这两个标志的支持程度不同（注释点了名：不是所有 queue type 都支持 modified 的字段，但仍接受它，因为 Qpid JMS 客户端在用它，不希望会话为此断开）。

结算只删账本里在册的条目：客户端发一个从未在服务端出站过的 delivery-id（或者范围里混了不存在的序号），`settle_delivery_id/2` 的 `error` 分支直接跳过它，不报错、不回执。这是与 0-9-1 的「未知 delivery_tag 直接 precondition_failed 关信道」完全不同的取向——1.0 的 disposition 是幂等静默的。

最后客户端未把这帧 disposition 标 settled 时，服务端回一帧（role 换成 sender、`settled=true`）做对称终结确认；已 settled 则不再回。两者之后都走 `handle_queue_actions(Actions, State1)` 把 settle 产生的连带动作（比如重投后的 deliver）攒进暂存并等待本回合 `noreply` 发出。

### 第七步：出站信用三步：客户端 FLOW、会话封顶、队列回批

客户端给信用（FLOW 帧）到来时先经过 `session_flow_control_received_flow/2` 更新会话窗（第二步已说），再按 handle 分派：handle 为 undefined 只更新会话窗；handle 命中出站链路走 `handle_outgoing_link_flow_control/3`；命中管理链路走另一套；命中入站链路（即客户端在告诉服务端「我这边有多少可用消息」）直接忽略；handle 完全未知则报 `unattached-handle` 会话错误关会话。

`handle_outgoing_link_flow_control/3` 的逻辑按「有没有请求在飞」分两路：

- **无在飞**：用 `amqp10_util:link_credit_snd/3` 从客户端的 `delivery_count` 与 `link_credit` 算有效信用（`serial_number:add` 加起来再减掉服务端自记的 `delivery_count`，floor 到 0——客户端在消息在飞时收紧信用会出现负数，被这行 `max(0, ...)` 压住）。有效信用封顶 `cap_credit(LinkCreditSnd, max_queue_credit)` 后调 `claim_deferred_then_credit/7`：先处理 FLOW 里带的 deferral token（`parse_deferred_tokens/1`，字符串 ≤256 字节、总数 ≤256 个，超出直接 `invalid-field` 关会话），再以 `credit/6` 向队列发信用请求。链路的 `at_least_one_credit_req_in_flight` 置真。
- **有在飞**：新 FLOW 不立刻下发，先存进 `stashed_credit_req`。已有存档时以新值覆盖流控字段，但 deferral token 要累加而不是覆盖（注释写明：token 是一次性申领请求，FLOW 若被 stash 不能丢）。攒够累加检查 `NumTokens =< ?MAX_DEFERRAL_TOKENS`，超了关会话。等当前 credit_reply 回来（第九步）再 `pop_credit_req/4` 兑现。

deferral token 还有一个后备闸门：FLOW 属性里 token 的单个大小在 `validate_deferral_token_size/1` 处拦（`?MAX_DEFERRAL_TOKEN_SIZE` = 256 字节），注释给了理由——token 会在 Ra 命令与队列 state map 里当键存，无界字符串会同时膨胀这两处。

客户端信用与队列信用之间的对齐还有两处小手术。`handle_credit_reply0/4` 有两个子句：`drain=false` 子句在队列回批信用耗尽（`Credit =:= 0`）且客户端信用仍有剩时立即再发下一批（同样封顶）；`drain=true` 子句在队列说「发完了、请我再发」时按 `DeliveryCount` 是否停滞判断是「还没发完，再补一批」还是「真的发完了，把 drain 状态回给客户端」。两个子句在 `StashedCreditReq` 非空时处理顺序相反：非 drain 时新收到的 client 请求优先（最新状态优先）；drain 模式里先把 drain 收尾轮次走完（注释：更容易推理，因为队列会很快回）。真正发消息时（第九步），`sent_pending_delivery/3` 每成功发一条就给两边各扣一、且用 `max(0, ...)` 兜底（哪怕客户端在发途收紧了信用，服务端仍把已从队列取出的这条强制推出去——注释说这属于协议允许的行为或 detach 都是选项，这边选了「推出去」）。

### 第八步：队列交付先进待发队列，窗口允许时才出门

`handle_deliver/4` 是队列到会话方向的入口，可它并**不直接写 socket**。它把队列交付做成 `#pending_delivery{frames, queue_ack_required, delivery_id, outgoing_unsettled}`，追加进 `outgoing_pending` 队列末尾，并把 `outgoing_delivery_id + 1`。`outgoing_delivery_id` 是会话级递增序（每条消息一帧），此时消息还没上 wire，只是拿了个号。delivery_tag 在这里构造：普通整数 msg_id 直接编码为 4 或 8 字节二进制（取决于是否超过 32 位上限），优先级队列的 `{Priority, Seq}` 元组 `term_to_binary`，settled 模式下且无 msg_id 时用空二进制（注释：双方都认定 settled，tag 唯一性不重要）。大消息会由 `transfer_frames/3` 按 `outgoing_max_frame_size` 切成多传输帧（每帧带 transfer 头），切分直接走 `split_msg/4`。

`send_pending/1` 是待发队列的出门点，每个 `noreply` 回合最后都会跑一趟。它按队列头顺序处理：遇 `#credit_reply{}` 转 `handle_credit_reply/2`（链路已 detach 则静默丢弃）；遇 FLOW 帧直接发（但要先 `session_flow_fields` 塞会话四字段）；遇 delivery 时先看两扇门：`remote_incoming_window =:= 0`（对端窗关）或 `credit_flow:blocked()`（进程间被背压）任一成立，整队停在此处不前进——delivery 还留在缓冲里等窗口重开。两门皆开时调 `send_pending_delivery/3`：按 consumer_tag 反查链路，已 detach 就丢弃 pending（评论：客户端已关链路时队列已 requeue 过了、或队列不存在了，这条没必要再 requeue）；链路在时切帧发送，发送中途 blocked 或 writer 返回 blocked 时把剩下的帧原序留在缓冲前部（`queue:in_r`），全部发完才进 `sent_pending_delivery/3` 记账：两边信用各扣一（floor 到 0）、`delivery_count` 两边各 +1、信用扣到 0 且客户端还有剩、且没有请求在飞时再给队列补一批（封顶并置 `at_least_one_credit_req_in_flight=true`），最后 `record_outgoing_unsettled/2`：`queue_ack_required=true` 才把 delivery_id → `#outgoing_unsettled{}` 记进会话账本（日后客户端 disposition 用），false 时（sender settled）不记——已结算的 delivery 永远不会等 disposition。

会话窗扣量走独立账：`send_pending_delivery` 返回发了几帧，`send_pending/1` 累加差值后调 `session_flow_control_sent_transfers/2` 一次性把 `remote_incoming_window` 与 `next_outgoing_id` 推后。`outgoing_window` 从头到尾没被扣过——begin 里宣称的 UINT_MAX 让服务端永远不会自己设限，这就是 #state 注释里那段长评的结论：省掉一份账本，靠对端窗约束。

<figure class="wiki-viz" data-viz="rabbitmq-amqp10-outcome-matrix" data-kind="matrix-grid" data-title="四种 outcome 的二维对照：队列侧动作、消息归属、信用是否归还、是否回 disposition，四行四列任意点一格看细节"></figure>

### 第九步：stashed 暂存为什么要有 priority 队列那一层

第五步说的暂存结构看似只是「回合内攒一攒」，但它与第九步的出站缓冲共同构成了这个进程的两个输出阀门：`stashed_*` 面向入站结算（被动，队列先动），`outgoing_pending` 面向出站发送（主动，会话先动）。两个阀门的开关时机不同，但都在同一个 `send_buffered/1`（`send_delivery_state_changes` 后接 `send_pending`）里顺序打通。

这个「先暂存、后统一发」的间隙的收益在合并 disposition 上：队列可能在同一回合内多次回 settled（例如批量投递的 fanout 到多个队列、每个队列各自确认），攒批后 `serial_number:ranges/1` 把碎片序号合并成少数区间，一趟 `send_dispositions/6` 发完——开篇第二问那三帧就是这么来的：100 条的确认由三个队列的动作合起来，第五步第一三步筛完 rejected 与 released，accepted 列表里的序号已经只剩服务端需要发的部分，ranges 把连续段并成一帧，没连续的逐个发。切分点不是任何一方的节奏，而是 `ranges/1` 对序号集合的自然合并结果。

出口的副作用顺序也是设计出来的（第五步的 detach 最后、FLOW 最后），这里只点最关键的：accepted 的计数（`messages_confirmed`）只对真正生成 accepted disposition 的序号计数（sender-settled 的账本删项不计数——它从未对客户端承诺过终结）；released 与 rejected 的序号列表互不重叠（每条结算动作在 hook 入点时只进一张表）。

### 第十步：队列没了的时候，outcome 由「是否至少有一个确认过」决定

队列被删（`queue_deleted` action）与队列宕掉（`queue_down`）走两条不同的清理路。

队列宕掉（classic queue 进程死）走 `handle_stashed_down/2`：已经在前面处理过的 settled / rejected 不动；然后遍历所有出站链路，把消费自这条下线队列的链路一一 `detach`（条件 `illegal-state`，closed=true）。这对应 0-9-1 的 `basic.cancel` 通知。链路记录顺带从 `outgoing_links` 里删除，账本里那条链路未结算的 delivery 就此作废（队列进程都死了，消息在哪儿谁也说不清，客户端只能从 detach 的错误里得知并自理）。

队列被删（eol）走 `handle_stashed_eol/3`：每个被删队列逐一过 `settle_eol0/2`——它遍历**所有**入站链路的账本，找欠着这个队列确认的那条交付：若欠的只有一个队列（就是被删的这个）且未 settled，则立刻由「至少有一个队列确认过」决定终局：至少有一个确认过（`AtLeastOneQueueConfirmed` 为真）→ accepted（典型 fanout 场景：某个临时订阅者掉线删除了，但至少一个真队列收下了，不应该因此让发布者重发整条）；一个都没确认过 → released（让发布者自己重投）。若欠的不止一个，只扣掉这个队列、保留其它欠账。若这条交付原本就是 settled，删账本且不发任何 disposition。这是 0-9-1 confirm 账本没有的一条语义：0-9-1 的信道关掉时只记一条 warning，而 1.0 会话把「部分队列已确认」这个事实明写进结算决定里。清理完账号，`destroy_links/4` 把挂在这个队列上的链路（入站与出站）一一 detach（条件 `resource-deleted`；`destroy_incoming_link/3` 与 `destroy_outgoing_link/3` 两子句同构，都从表里删链路、不给销毁的链路补信用）。

### 第十一步：告警窗口清零与重开

资源告警（内存 / 磁盘）通过 `conserve_resources/3` 回调 cast 进会话进程。`handle_cast({conserve_resources, Alarm, Conserve})` 按告警是否仍在维护 `#cfg.resource_alarms` 集合，并把 `incoming_window` 直接改成 0 或恢复为 `MaxIncomingWindow`（`#cfg.max_incoming_window`）；后续每帧传输到来仍先经 `session_flow_control_received_transfer/1` 扣减，但其「用掉一半续杯」分支额外要求 `sets:is_empty(Alarms)`——告警在时窗口不续，已经发掉的额度也不主动追回，靠自然收敛。`incoming_window_margin`（默认 0）决定最多容忍超发几帧，超了就是 `window-violation` 关会话（第十一步的边界节里还有一帧：告警窗口为 0 时来一帧传输，`InWindow1 = -1`，margin 默认 0 立刻违规——告警期间客户端的第一帧既可能是最后一帧，前提是它没等 begin 里那个窗口已经为 0 的信号。这一路的竞态靠客户端收到窗口帧后停手来避免，服务端不做 grace）。

## 一次操作里数据怎么变

拿一条已 attach 的入站链路（handle=1，`credit = 170`，`delivery_count = 0`，账本空）与一条出站链路（handle=2，客户端credit 0、队列credit 0），走一轮「发两条、收一条、回四种 outcome」看状态怎么变。

### 一条 publish 的 in-flight 之旅

客户端 attach 入站链路后服务端已发 FLOW(`credit=170, delivery_count=0`)。客户端用 delivery-id=42、`settled=false` 发一条消息到 fanout 交换机，路由到队列 A、B 两个。

| 步 | 事件 | 链路1.credit | delivery_count | 账本[42] | 回帧 |
|---|---|---|---|---|---|
| 0 | attach 后 | 170 | 0 | (无) | FLOW(170) |
| 1 | 传输帧到达 | 169 | 1 | `{#{A=>ok, B=>ok}, false, false}` | (本回合) |
| 2 | 信用判定 | 169 | 1 | 同上 | 无（169 > 85） |
| 3 | 队列 A 确认 | 169 | 1 | `{#{B=>ok}, false, true}` | 无（还欠 B） |
| 4 | 队列 B 确认 | 169* | 1 | (删除) | disposition: accepted 42 |
| 5 | 客户端再发 84 条 | 85 | 85 | 84 条新账 | 无 |
| 6 | 下一条到达（第 85 条） | 补满 170 | 86 | 85 条 | FLOW(170, dc=86) |

带星号的第 4 步：队列 B 确认时 `handle_stashed_settled/2` 删账、生成 accepted，同时链路版 `maybe_grant_link_credit/4` 判定：credit 169 > 85 半额，不补。信用还停在 169——**确认一项只减账本，不直接加信用**；信用直到第 6 步（用完 85 条）才被 FLOW 补满。这是新手最大的误读点：ack 与补额是两条独立的账，靠「credit 掉到半额才补满」这条规则耦合，而非每次 ack 触发一帧 FLOW。

若第 1 步这条路由不到任何队列：`settled=false` 时立刻多一帧 released(42)；`settled=true` 时无回帧、账本无项、计数器走 unroutable dropped。同一条传输、两种命运，只差 settled 标志。

### 一条 delivery 的 out-flight 之旅

出站链路（handle=2）初始两边信用都是 0。客户端发 FLOW(`delivery_count=0, link_credit=10`)，服务端经 `handle_outgoing_link_flow_control/3` 算有效信用 `link_credit_snd(0, 10, 0) = 10`，封顶 10（≤256），以 `credit(QName, Ctag, 0, 10, false)` 向队列发信用请求（`queue_flow_ctl.credit=10`，`at_least_one_credit_req_in_flight=true`）。队列回 `#credit_reply{ctag, delivery_count=0, credit=10, available, drain=false}`，进 `outgoing_pending` 出门时 `handle_credit_reply0/4` 非 drain 子句在 `Credit=:=0` 且客户端信用 >0 时（队列这批要发完）再发一批 credit 请求（下一批仍封顶），或在无在飞时更新 `queue_flow_ctl.delivery_count` 并可能回 FLOW 给客户端（available / echo / active 变化时）。

队列投递来到 `handle_deliver/4`：产出 `#pending_delivery{frames=[传输帧], queue_ack_required=!send_settled, delivery_id=N, outgoing_unsettled}` 进待发队首。`send_pending/1` 在窗口开时发出，`sent_pending_delivery/3` 两边各扣一（client 10→9，queue 10→9，两个 `delivery_count` 各 +1），`record_outgoing_unsettled/2` 在 `queue_ack_required=true` 时登记 `outgoing_unsettled_map[N]`。客户端处理完用 delivery-id=N 回 disposition：

| outcome | `settle_op_from_outcome` | 队列侧 | 账本 | 回执 |
|---|---|---|---|---|
| accepted | `complete` | 删除消息 | 删 N | 若 disposition 未 settled，回一帧 sender-settled 的 accepted |
| rejected | `discard` | 丢弃 | 删 N | 同上 rejected 对称回执 |
| released | `requeue` | 回 ready 队列 | 删 N | released 对称回执；消息可被其它消费者再取 |
| modified | `{modify, Failed, UndelHere, Anns}` | 带标注重投 | 删 N | modified 对称回执 |

客户端中途发第二次 FLOW 把信用从 10 降到 3（`delivery_count` 不变）：`link_credit_snd` 算出 `max(0, (0+3) - (服务端已记 delivery_count))`，可能减到 0。已取出的待发消息不会因此被撤回——`sent_pending_delivery/3` 里两边扣信用都用 `max(0, ...)` 兜底，强制把那一条推出去（注释：spec 允许强制发出或 detach，这边选强制）。新 FLOW 存进 `stashed_credit_req`，当前批次 credit_reply 回来后 `pop_credit_req/4` 才按新信用发下一批，中间的 token 累加不丢。

### 消费者超时与队列删除的岔路

出站消息客户端迟迟不 settle，队列侧触发 consumer_timeout（`{released, ..., timeout}` action）→ `handle_queue_actions/2` 把每条写入 `stashed_consumer_timeout`（`{CTag, MsgId} -> true`）。`send_delivery_state_changes/1` 第五步后段的 `handle_stashed_consumer_timeout/2` 扫 `outgoing_unsettled_map`，命中的交付号收集成列表，发一帧 `disposition(released, role=sender, settled=false)`——服务端主动宣判、还没终结，等客户端回 disposition(released, settled=true) 才走正常 requeue 链清超时状态（注释引用了规范那句「sender 可以自发终结但需等 receiver 确认后才 settle」）。第一条耗时日志升 `warning`、后续同链路降 `debug`（`timeout_log_level` 字段只降不升）。

队列被删走的是另一条岔路（第十步）：账本里那条若至少一个队列确认过 → accepted；一个都没确认 → released。两个岔路的区别很直白：超时是「这条已投递、你没在时限内接住，我收回」；删除是「队列没了、最后欠账的那个不存在了，我按已确认数替你裁决终局」。0-9-1 那本账没有这一裁决层，关信道时只留一条 warning。

## 关键取舍

### 取舍一：信用分两级——链路满额补给、队列封顶补给

代价是实现复杂度明显高于「客户端给多少、队列拿多少」的直通模型：`link_credit_snd/3` 的序号算术、成功发放后按两边 delivery_count 更新、两个在飞标记与 stashed 请求的优先级规则（drain 与非 drain 相反）、token 的累加与双限检查，全是为这个分级服务的代码。还要维护「客户端信用回到 0 时队列已在飞的批」这种边界。

放弃分级、直通会怎样：会话进程变成纯透传，队列会被客户端的突发流量直接打爆（客户端一帧 FLOW 给 10000 信用，队列就会一次性投 10000 条进待发队列，session 内存爆炸；这正是 `DEFAULT_MAX_QUEUE_CREDIT` 与 `cap_credit/2` 存在的原因）。**用「两级信用 + 一次一个在飞请求」换掉「客户端信用直达队列」，代价是协调逻辑，收益是队列侧背压上限可独立于客户端配置**。链路侧的 170 与队列侧的 256 是独立的两个数：链路侧管「客户端在飞行」一条消息欠确认数，队列侧管「一次喂给队列批大小」，各自可调。

### 取舍二：outgoing window 不跟踪，回 begin 宣称无穷大

代价是服务端失去对自身发出传输帧数的硬约束：一个狂暴的队列可能在 `remote_incoming_window` 还够用时往这个会话塞极多 deliveries，缓冲区涨起来只能靠队列待发队列（`outgoing_pending`）的发送节奏慢慢消化，没有「窗口耗尽就停投」的硬刹车；`capture` 这类调试工具看 begin 里的 outgoing_window 也是 UINT_MAX，拿不到有意义的数。

若跟踪它会怎样：服务端每发一帧传输就扣一次 `outgoing_window`、等对方 FLOW 回来才恢复——多一张与入站窗口同构的账本和一套校验（违规时报 window-violation）。换得的是规范条文的字面合规与发方限流，但服务端本来就不需要限自己（它发多少由对端窗和队列credit决定）。**用「不记账、只看对端窗」换掉「双向窗都严格维护」，代价是发方无硬顶，收益是省掉一整套对端未必用的计数与校验**。`#state` 里那段长注释把这笔账算得很白：`#outgoing_unsettled{}` 一条记录远比消息 payload 便宜，缓存在待发队列里发不出去的才是贵的那部分，而那部分由 `remote_incoming_window` 卡着。

### 取舍三：结算先攒批、附加 detach 与 FLOW 一趟发完

代价是时序延迟：一次队列动作攒进暂存后，要等本回合的 `handle_cast`/`handle_info` 返回、走 `noreply → send_buffered` 才真正出门；队列事件路径（`handle_queue_event/2`）里若恰逢 `outgoing_pending` 非空还会延一回合（timeout=0 的 coalesce）。极低延迟场景下这会多出一个回合的时延。更麻烦的是所有 disposition 序号都以集合形式在暂存结构里来回传（`stashed_settled` 列表 → `handle_stashed_settled/2` 的 Ids 列表 → `serial_number:ranges/1` 的区间列表），调试时想追「哪条 delivery 在哪一趟被发走」要多绕两跳。

换成「每个队列动作处理完立刻发」会怎样：代码局部更直白，但 fanout 到 10 个队列就是 10 帧 disposition（甚至每条消息一帧），客户端要处理 10 倍的帧数与中断；accepted 与 released 若交错发出，客户端状态机的中间态也难看。**用「回合级攒批 + ranges 合并」换掉「逐条即时发」，代价是一回合时延，收益是帧数量级下降**——这与 a02 里 0-9-1 的 confirm coalesce 是同一个取舍在两套协议里的两次实现。

### 取舍四：队列删除时按「至少一个确认」裁决 accepted

代价是裁决依据是一个布尔（任一队列确认过），粒度粗：一条 fanout 到 5 个队列、其中 1 个确认、4 个随后被删（或先于确认被删）都会被判 accepted——那 4 个队列里订阅者其实没收到，但发布方拿到了「成功」。这个布尔是 `AtLeastOneQueueConfirmed`，在 `handle_stashed_settled/2` 里「多个队列欠账时删本列并置真」处维护。

换成「全部队列都确认」会怎样：更严格，但 fanout 场景下任一临时队列掉线（MQTT 订阅者断开删队列就是这种）都会把发布判成 released，发布者重投后再次 fanout 又碰上掉线——死循环。**用「至少一个到齐」换掉「全员到齐」，代价是假阳性，收益是 temp 队列的临时性不再污染发布的终局**。这是把「队列存在性」与「消息命运」解耦的一笔设计。

## 边界与常见误解

**误解一：以为链路信用是固定上限、发满就关链路。** 实际链路额度是滚动补给：`credit <= 85` 且账本 `< 170` 时下一次投递就补满 170 并回 FLOW。发满 170 条不会断链，只会等队列确认把账本腾出空位后恢复。完全不给确认的客户端最终也会卡住（账本顶到 170 时 `maybe_grant_link_credit/5` 不补），但那是停摆不是断链——补额信号是 FLOW 帧，客户端能看到额度何时回来。

**误解二：以为队列确认后立刻补信用。** 实际上确认只删账本项、生成 accepted disposition；补额在处理每个账本项时顺带判定 `credit <= 半额` 才登记，攒到 `send_delivery_state_changes/1` 的最后一步一起发。确认发生在会话进程收到 queue_event 消息时，补额 FLOW 可能与 accepted 在同一趟发出，也可能因为信用还没掉到半额而不发。把「确认」与「补额」当成一对一事件会在高并发下对账对不上。

**误解三：以为 released 像 rejected 一样是终局丢弃。** released 在两侧含义完全不同：服务端作为接收方时发 released 是「我没地方投，你自己找别处」（无队列且 unsettled）；客户端回 released 作为 outcome 时是 `requeue`（消息回队列 ready 队列头，可被重投）。rejected 才是丢弃（`discard`）。开篇会话里把这两者混淆会导致把「请再投一次」误作「消息已丢」。

**误解四：以为会话窗口就是链路信用。** 会话入站窗（400）与链路信用（170）是两个独立的计数器、两个独立的续杯点（200 与 85），管的也不是同一个对象：窗管传输帧数（含空帧、多帧拼一条），信用管交付条数。客户端在一个会话上开多条链路时，每条链路各有 170 的在飞额度（账本按链路分开），但共享同一个 400 的会话窗——第 401 帧传输会被会话窗拦下，哪怕它所属链路信用还剩 100。反过来，链路信用耗尽时 detach 的是链路（`transfer-limit-exceeded`），窗耗尽是关会话（`window-violation`），粒度不同。

**误解五：以为 `modified` 的 annotations 原样透传到队列。** `settle_op_from_outcome/1` 只接受 `x-` 前缀键与 `x-opt-deferral-token` 这两个键；token 必须是 utf8 且 ≤256 字节；非 x- 的保留键不在任何子句里，送进来会以 function_clause 让会话崩掉断开。注释里的原意是「不希望因为 Qpid JMS 的 idiosyncrasy 断开别人的会话」，但这层豁免只覆盖字段值层，不覆盖键名。客户端想用 modified 携带自定义语义必须走 `x-` 前缀。

**误解六：以为 disposition 的 delivery-id 不存在是错误。** `settle_delivery_id/2` 的 error 分支直接跳过不存在的序号，不回执、不报错。客户端发一个范围包含未发出的 id、或重放已结算过的 range，都静默。0-9-1 里「unknown delivery tag」会关信道，这里不会——序号对账的严格性在 1.0 被刻意降低到只影响账本条目本身。

**误解七：以为 sender-settled 就不记账。** sender-settled 的入站交付在路由到队列时仍登记进 `incoming_unconfirmed_map`（`Settled` 元为 true），只是全部队列确认到齐时不生成 disposition——账本项影响 `map_size(U)`，同样卡在 `grant_link_credit/3` 的「账本 < 170」条件里。sender-settled 跳过的是 disposition 回执，不是记账。账本里它的删除时机与 unsettled 完全同路（`handle_stashed_settled/2` 的 settled 分支与 unsettled 分支只差要不要攒进 Ids 列表）。

**误解八：以为 detach 后账本清零是「消息回队列」。** attach 失败或链路出错时 detach 链路只是把链路从表里删掉，账本里对应链路的未确认交付就此消失；挂在这条链路上已投进队列的消息不因此被回收（它们已在队列里，命运由队列类型与订阅者决定）。链路销毁与消息回收是两件事：前者在会话进程里删表，后者在队列类型模块的 cancel/requeue 路径上。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `deps/rabbit/src/rabbit_amqp_session.erl` | `init` | 从 begin 抄窗、回 begin（outgoing_window = UINT_MAX）、装三档上限与告警 |
| `deps/rabbit/src/rabbit_amqp_session.erl` | `handle_frame` | transfer 先过会话窗再按 performative 分派，flow/disposition/attach/detach/end 各子句 |
| `deps/rabbit/src/rabbit_amqp_session.erl` | `handle_attach` | 建入站链路（credit=170 初值）与出站链路（双信用初值 0） |
| `deps/rabbit/src/rabbit_amqp_session.erl` | `incoming_link_transfer` | 拼多传输消息、路由投队列、先登记后处理 actions、信用判定与补额 |
| `deps/rabbit/src/rabbit_amqp_session.erl` | `process_routing_confirm` | 无队列 settled/ unsettled 两路 + 有队列登记三子句 |
| `deps/rabbit/src/rabbit_amqp_session.erl` | `settle_op_from_outcome` | accepted/rejected/released/modified 四 outcome 翻成 complete/discard/requeue/modify |
| `deps/rabbit/src/rabbit_amqp_session.erl` | `maybe_grant_link_credit` | 五元版（投递时）与四元版（结算时）两重载，半额且账本未顶才补 |
| `deps/rabbit/src/rabbit_amqp_session.erl` | `handle_outgoing_link_flow_control` | 无在飞直发信用、有在飞 stash 存档、token 累加与双限 |
| `deps/rabbit/src/rabbit_amqp_session.erl` | `handle_credit_reply0` | drain/非 drain 两子句的队列回批处理与在飞标记更新 |
| `deps/rabbit/src/rabbit_amqp_session.erl` | `pop_credit_req` | 兑现 stash：算有效信用、封顶、claim token、先 claim 后 credit |
| `deps/rabbit/src/rabbit_amqp_session.erl` | `session_flow_control_received_transfer` | 入站窗扣减、半额续杯、告警在时不续 |
| `deps/rabbit/src/rabbit_amqp_session.erl` | `session_flow_control_received_flow` | 对方窗减在飞数得 remote_incoming_window 与 next_incoming_id 比对 |
| `deps/rabbit/src/rabbit_amqp_session.erl` | `sent_pending_delivery` | 双信用各扣一（floor 0）、queue credit 打空再补批 |
| `deps/rabbit/src/rabbit_amqp_session.erl` | `send_delivery_state_changes` | 五步顺序（rejected → settled → eol → disposition → detach → FLOW） |
| `deps/rabbit/src/rabbit_amqp_session.erl` | `handle_stashed_settled` | 删账、至少一确认标记、攒 accepted、触发补额登记 |
| `deps/rabbit/src/rabbit_amqp_session.erl` | `handle_stashed_rejected` | 按 (队列, 原因) 分组攒 rejected，settled 项不回帧 |
| `deps/rabbit/src/rabbit_amqp_session.erl` | `send_dispositions` | serial ranges 合并后每区间一帧 |
| `deps/rabbit/src/rabbit_amqp_session.erl` | `handle_deliver` | 队列交付转待发记录（交付号自增、delivery_tag 编码） |
| `deps/rabbit/src/rabbit_amqp_session.erl` | `cap_credit` | `min(Desired, Max)` 队列封顶 |
| `deps/rabbit/src/rabbit_queue_type.erl` | `deliver` | 统一投递接口，correlation 回到会话账本 |
| `deps/rabbit/src/rabbit_queue_type.erl` | `settle` | complete/discarding/requeue/modify 四种队列侧 settle 操作 |
| `deps/rabbit/src/rabbit_queue_type.erl` | `credit` | 给队列一批信用、drain 标志透传 |
| `deps/rabbit/src/rabbit_queue_type.erl` | `consume` | 出站链路建好后的消费注册（credited 模式） |
| `deps/rabbit/src/rabbit_queue_type.erl` | `remove` | 队列删后清类型上下文 |
| `deps/rabbit/src/rabbit_queue_type.erl` | `handle_down` | 队列进程 DOWN 转 stashed_eol 或下线 actions |
| `deps/rabbit/src/rabbit_queue_type.erl` | `handle_event` | 队列事件入口 |
| `deps/rabbit/src/rabbit_queue_type.erl` | `init` | 空 ctxs 的会话级队列状态 |
| `deps/amqp10_common/src/amqp10_util.erl` | `link_credit_snd` | 序号算术算客户端有效信用，floor 0 |
| `deps/amqp10_common/src/serial_number.erl` | `add` | 32 位环绕加法 |
| `deps/amqp10_common/src/serial_number.erl` | `compare` | 环绕序比较 |
| `deps/amqp10_common/src/serial_number.erl` | `ranges` | 交付号集合合并成区间 |
| `deps/amqp10_common/src/serial_number.erl` | `range_size` | 环绕距离（定 foldl 路线与窗口校验） |
| `deps/amqp10_common/src/serial_number.erl` | `foldl` | 按序号逐个走账本 |
| `deps/amqp10_common/src/serial_number.erl` | `diff` | 两序号之差（信用负值时压 0） |

## 参考

- [AMQP 1.0 规范（OASIS）](https://www.amqp.org/)：§2.5.6 会话流控、§2.6.7 链路流控与信用、§2.6.12 delivery 与 disposition 的终局语义、§3.4.1 outcome 四种终局状态。
- [RabbitMQ AMQP 1.0 文档](https://www.rabbitmq.com/docs/amqp10)：AMQP 1.0 客户端连接方式、与 0-9-1 的差异、链路信用与会话窗口的服务端默认值说明。
- [RabbitMQ quorum queues 文档](https://www.rabbitmq.com/docs/quorum-queues)：仲裁队列的信用模式（credited consume）与消费者超时如何影响 `released`。

## 与主核 / AI 的关系

主核（`engine/db/`）没有协议层，但这页的三件套对任何要在内核之上加一层「会话 + 信用 + 终局」入口的人都有直接借鉴：

1. **流量控制要分级，不要让客户端额度直达存储层。** `cap_credit/2` 那一行把客户端信用夹到队列上限，再用半额补满节奏平滑回补。主核若接多客户端，每会话配一个独立封顶比把全局限流塞给存储引擎干净得多。
2. **账本要能回答「还欠谁」而不只是「总数到了没」。** 两层 map（交付 → 还欠队列集合）的形状可以原样搬：`settled` 三元组里「是否至少一个确认过」这个一位布尔，就是 fanout 裁决的全部依据。任何「一写多副本、全部到齐或至少一个到齐才终结」的场景都套得上。
3. **终局语义要让客户端选，而不是服务端替它定。** outcome 四选一（收下 / 丢弃 / 退回 / 改后重投）把「确认」的二值升级成四值，服务端只是翻译器。主核的会话层若只有 ack / nack 两个按钮，fanout 删除与消费者超时这类边角都会变得难表达。
