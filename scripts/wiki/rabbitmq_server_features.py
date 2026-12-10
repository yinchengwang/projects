# -*- coding: utf-8 -*-
"""rabbitmq-server 的特性清单与图规划（wiki v2）。

**与 pgmq / pulsar / artemis / redpanda 不是一套东西**：pgmq 是把队列塞进
Postgres 表，靠可见性超时与轮询 ack；pulsar 把 topic 分片交给 BookKeeper
分层存储；artemis 用 address 与 core bridge 做协议桥；redpanda 是 Kafka
兼容的日志段加 Raft。rabbitmq 是 Erlang 写的多协议 broker：协议帧在 reader
里解析后交给 channel 或 AMQP 1.0 session，exchange 按 binding 路由，队列
通过 rabbit_queue_type 行为分派到 classic / quorum / stream 三种实现，
确认由 rabbit_confirms 逐序列号记账，背压由 rabbit_limiter 跨队列仲裁，
元数据在 Khepri（Ra 复制的树）里，quorum queue 的消息状态机是 rabbit_fifo。

**重要纠偏（读源码后）**：brief 写「镜像队列」，但源码里 classic queue
mirroring 已被移除——deps/rabbit/src/rabbit_mirror_queue_misc.erl 只剩 54 行
deprecated feature 回调，are_cmqs_used/1 恒返回 false；真正的复制路径是
quorum queue + Ra（rabbit_fifo 是 ra_machine 回调实现）。规划里把「镜像」
作为历史迁移条目保留，正文必须写清「已移除、不是当前复制机制」。

源码锚点（实测自 D:\\opensource-repos\\stream\\rabbitmq-server）：
  deps/rabbit/src/rabbit_channel.erl              3,087 行 —— AMQP 0-9-1 信道状态与 #ch 记录
  deps/rabbit/src/rabbit_amqp_session.erl         4,422 行 —— AMQP 1.0 会话、链路信用与 outcome
  deps/rabbit/src/rabbit_reader.erl               1,797 行 —— 帧读取与 handle_frame/process_frame
  deps/rabbit/src/rabbit_exchange.erl               609 行 —— exchange 声明、serial 与回调
  deps/rabbit/src/rabbit_exchange_type_topic.erl    87 行 —— topic 通配符匹配与 # 数量校验
  deps/rabbit/src/rabbit_db_exchange.erl            696 行 —— Khepri 路径与 projection
  deps/rabbit/src/rabbit_binding.erl                530 行 —— binding 新增/删除与默认 exchange
  deps/rabbit/src/rabbit_db_binding.erl             923 行 —— khepri_route_path 与热路径 match
  deps/rabbit/src/rabbit_queue_type.erl           1,135 行 —— queue type 行为与 consume_spec
  deps/rabbit/src/rabbit_classic_queue.erl          779 行 —— classic 声明、deliver、settle
  deps/rabbit/src/rabbit_amqqueue.erl             2,291 行 —— 队列生命周期与 type 分派
  deps/rabbit/src/rabbit_amqqueue_process.erl    1,718 行 —— classic 队列进程与 backing queue
  deps/rabbit/src/rabbit_backing_queue.erl          221 行 —— BQ 回调契约与 drain_confirmed 语义
  deps/rabbit/src/rabbit_priority_queue.erl         669 行 —— 每优先级一个 BQ 与 expand/collapse
  deps/rabbit/src/rabbit_variable_queue.erl       1,906 行 —— RAM/磁盘消息在 BQ 间的状态迁移
  deps/rabbit/src/rabbit_msg_store.erl            2,828 行 —— .rdq/.sqs 文件、flying 位与 fsync
  deps/rabbit/src/rabbit_quorum_queue.erl        3,860 行 —— quorum 声明、成员与 leader 转移
  deps/rabbit/src/rabbit_fifo.erl                 4,833 行 —— ra_machine 状态机与 enqueue/checkout
  deps/rabbit/src/rabbit_fifo_pq.erl                362 行 —— 32 优先级位图队列
  deps/rabbit/src/rabbit_stream_queue.erl        1,774 行 —— stream 记录、offset 与 osiris_log
  deps/rabbit/src/rabbit_stream_sac_coordinator.erl 1,578 行 —— single active consumer 状态
  deps/rabbit/src/rabbit_confirms.erl               149 行 —— publisher confirm 的 smallest/unconfirmed
  deps/rabbit/src/rabbit_limiter.erl                413 行 —— prefetch volume、credit 与 notify 队列
  deps/rabbit/src/rabbit_alarm.erl                  333 行 —— 资源告警跨节点传播
  deps/rabbit/src/rabbit_db.erl                     310 行 —— Khepri 初始化与 virgin 判定
  deps/rabbit/src/rabbit_peer_discovery.erl       1,168 行 —— 节点发现与集群预期
  deps/rabbit/src/rabbit_feature_flags.erl       1,400 行 —— feature flag 注册与同步
  deps/rabbit/src/rabbit_khepri.erl               2,430 行 —— Khepri 事务与投影
  deps/rabbit/src/rabbit_policy.erl                 553 行 —— policy 定义与校验
  deps/rabbit/src/rabbit_definitions.erl         1,296 行 —— definitions 导入与启动编排
  deps/rabbit/src/rabbit_dead_letter.erl             80 行 —— DLX 发布与死信环检测
  deps/rabbit/src/rabbit_queue_location.erl         331 行 —— leader locator 与成员放置
  deps/rabbit/src/rabbit_mirror_queue_misc.erl       54 行 —— classic 镜像已移除的 deprecated 回调
  全仓 deps/rabbit/src 实测 476 个 .erl/.hrl；repo_scale 登记 38,552 行 / 302 文件 / T1-小。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字，不看挂几张图。
这里只把跨多文件、多次状态跃迁、失败模式多的机制链放进 DEEP：帧到信道、
AMQP 1.0 信用、binding 事务、queue type 分派、BQ 状态、quorum Ra、fifo
命令、stream offset、confirm、limiter、告警、Khepri、msg_store、镜像迁移、
feature flags。单文件简单回调（topic 通配、default exchange、死信等）是标准页。
"""
# 深页白名单：跨三四文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "AMQP 0-9-1 帧到信道的分派与状态机",
    "AMQP 1.0 会话、链路信用与 outcome",
    "binding 的 Khepri 路径与事务创建",
    "rabbit_queue_type：行为、上下文与 action",
    "backing queue 契约与消息状态迁移",
    "quorum queue 的 Ra 状态机与副本",
    "rabbit_fifo 命令与消息生命周期",
    "stream queue 的 offset、读取与预取缓冲",
    "publisher confirm 的序列号账与合并",
    "rabbit_limiter：prefetch、credit 与恢复队列",
    "资源告警的全簇传播与发布停止",
    "Khepri 元数据树、事务与投影",
    "经典队列镜像的移除与仲裁队列迁移",
    "rabbit_msg_store 的文件布局与 flying 状态",
    "feature flags 的同步与升级门槛",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 协议入口与信道", [
        ("连接帧读取与握手分派",
         "客户端连上 5672 后先做协议握手，连接进程按帧里的 channel 号把方法分给不同信道；坏帧会在解析期就断连接",
         [("flow-chart", "recvloop 到 handle_frame 再到 process_frame 的分叉",
           "让读者看到 handle_frame/4 先按 channel 号再按连接状态分流，从而理解 0 号帧与业务帧为什么走不同处理路径"),
          ("sequence-diagram", "连接握手到首条 channel.open 的往返",
           "让读者看到 reader 先完成协议协商再创建 channel 进程，从而理解为什么 channel 号在帧里必须非零"),
          ("struct-layout", "帧头类型、channel 号与 payload 的位置",
           "让读者看到 frame_type 与 channel 在固定头部、payload 在后，从而理解畸形长度能在读包时就被拒绝")]),

        ("AMQP 0-9-1 帧到信道的分派与状态机",
         "应用在一个连接上开多个信道并发发布；每个信道独立维护未确认投递、消费者映射与事务状态，互不影响",
         [("struct-layout", "#ch 记录中 unacked_message_q 与 consumer_mapping 的分段",
           "让读者看到 next_tag、publish_seqno 与 unconfirmed 同处 #ch 而各自计数，从而理解消费者 tag 与生产者序号不会互相串号"),
          ("state-diff", "basic.publish 前后 #ch 中 publish_seqno 与 confirmed 的变化",
           "让读者看到序号先入 unconfirmed 再由队列回执移出，从而理解 confirm 不是按返回顺序而是按 seqno 记账"),
          ("step-machine", "channel 在 starting、running、flow、closing 之间的推进",
           "让读者看到 conf.state 的四种取值由方法推进，从而理解流控中的信道为什么仍可收 ack"),
          ("timeline-gantt", "多信道在同一 reader 线程上的帧处理时间线",
           "让读者看到 reader 串行读帧但把方法投递给各 channel 进程，从而理解慢信道不会堵住其他信道的读包")]),

        ("AMQP 1.0 会话、链路信用与 outcome",
         "AMQP 1.0 客户端按 link credit 发送；session 用 serial_number 比对 transfer id，再按 accepted/released/modified 结算",
         [("space-scale", "DEFAULT_MAX_LINK_CREDIT、QUEUE_CREDIT 与 INCOMING_WINDOW 的预算",
           "让读者看到 170×1.5=255 仍低于 256 的队列软上限，从而理解为什么默认信用不是随手取整数"),
          ("sequence-diagram", "客户端 transfer、session 转发、队列确认再回 dispositions 的往返",
           "让读者看到 credit 在写满一半时才再次授予，从而理解生产者不会无限 InFlight 地把队列打爆"),
          ("state-diff", "accepted 与 modified 结算前后消息在队列中的归属",
           "让读者看到 released 由 session 终止触发重排、modified 带 annotations 与延迟令牌，从而理解 outcome 决定消息去向"),
          ("matrix-grid", "四种 outcome 对消息保留与重投递的对照格",
           "让读者看到只有 released/modified 会回到队列，从而理解误用 rejected 会直接丢消息")]),

        ("权限缓存与主题级鉴权",
         "用户按 vhost 与 resource 授权；AMQP 1.0 的 topic 过滤还要按 routing key 单独校验，结果缓存在 channel 里",
         [("collection-state", "MAX_PERMISSION_CACHE_SIZE 之内的 resource 权限缓存",
           "让读者看到缓存按 exchange/queue 名称与 permission 原子存，从而理解重复发布不必每次查元数据"),
          ("trace-path", "带 topic 过滤的订阅从 link 到 topic permission 的校验轨迹",
           "让读者看到先按 topic 资源查权限再按 key 比对，从而理解粗粒度 write 权限不能替代主题级校验"),
          ("flow-chart", "缓存命中、缓存未命中与权限拒绝的分支",
           "让读者看到拒绝直接抛 protocol_error，从而理解客户端能看到明确的权限错误而不是静默丢包")]),

        ("消费者注册与信道跟踪",
         "应用 basic.consume 后，channel 把 consumer tag 映射到队列；连接断开时跟踪进程统一清理该连接上的对象",
         [("graph-relate", "channel、consumer_mapping、queue_consumers 与 limiter 的指向",
           "让读者看到 tag 既挂在 channel 又挂在队列侧，从而理解 cancel 时两边都要更新"),
          ("collection-state", "一个 channel 上 tag 到队列与 ack 模式的当前映射",
           "让读者看到 tag 是 channel 内唯一而不是全局唯一，从而理解两个 channel 可以用同名 tag"),
          ("sequence-diagram", "consume、注册 limiter、收到 delivery、ack 的往返",
           "让读者看到 limiter pid 随 consume 请求一起交给队列，从而理解背压不需要队列反向查 channel")]),

        ("通道生命周期与 writer 背压",
         "每个 channel 配一个 writer 进程发帧；writer 跟不上时通过 credit_flow 反压 reader，避免内存里堆积未发送帧",
         [("arch-layers", "reader、channel、writer 与 socket 的依赖分层",
           "让读者看到 channel 只把帧交给 writer、不直接写 socket，从而理解慢客户端不会卡住 channel 的状态机"),
          ("timeline-gantt", "高发布速率下 reader、channel、writer 的队列积压时间线",
           "让读者看到 writer 队列先涨再触发 credit 暂停，从而理解背压是沿链路反向传播而不是瞬时拒绝"),
          ("curve-plot", "writer 队列深度与发布延迟、吞吐的取舍曲线",
           "让读者看到阈值越保守吞吐越低但尾延迟更稳，从而理解 credit_flow_default_credit 的调参方向")]),
    ]),

    ("B 交换机、路由与绑定", [
        ("exchange 声明与类型注册",
         "应用声明 exchange 时指定 direct/topic/fanout 等类型；声明先做参数与等价性校验，再进 Khepri 并触发类型模块回调",
         [("step-machine", "check_arguments_size、validate、create_or_get 到 callback 的推进",
           "让读者看到 serial 在 create_or_get 成功后才分配，从而理解事件序列化不参与幂等判定"),
          ("graph-relate", "exchange、decorator、policy 与 type_to_module 的调用关系",
           "让读者看到 policy 与 decorator 在写库前已套到 #exchange 上，从而理解路由时看到的是最终定义"),
          ("state-diff", "同名 exchange 重复声明前后的记录与 serial",
           "让读者看到 existing 分支不写库也不发事件，从而理解重放 definitions 不会产生重复拓扑")]),

        ("topic exchange 的通配符匹配",
         "应用用 a.b.* 或 a.# 绑定 key；topic 模块把 binding key 切成词，匹配时逐词比较并限制 # 的数量",
         [("tree-ops", "binding key 按点切词后与 routing key 的下切路径",
           "让读者看到 split_topic_key_binary 先切词、* 只吃一段而 # 吃多段，从而理解为什么 * 不能跨点"),
          ("matrix-grid", "* 与 # 在单段、多段、空段上的匹配格",
           "让读者看到 # 可匹配零段而 * 必须一段，从而理解 a.# 能命中 a"),
          ("flow-chart", "count_hash_wildcards 超过 MAX_HASH_WILDCARDS 的拒绝分支",
           "让读者看到两个以上 # 直接 binding_invalid，从而理解恶意复杂绑定不会拖慢匹配")]),

        ("direct、fanout 与 headers 类型族",
         "不同 exchange 类型用不同匹配规则；类型通过 rabbit_registry 注册，新增类型不必改 channel 主流程",
         [("arch-layers", "rabbit_channel、rabbit_exchange 与各 exchange type 模块的层次",
           "让读者看到 channel 只调 rabbit_exchange:route/3，从而理解新增类型不需要碰协议层"),
          ("matrix-grid", "direct、fanout、headers、topic 的匹配依据对照",
           "让读者看到 headers 用参数表而 topic 用切词，从而理解选错类型会让 binding 永远不命中"),
          ("graph-relate", "exchange 类型名到 type_to_module 的映射",
           "让读者看到注册表把原子类型名映射到实现模块，从而理解未知类型在声明期就失败")]),

        ("binding 的 Khepri 路径与事务创建",
         "应用把队列绑到 exchange；binding 在 Khepri 事务里写入路径，带 keep_while 条件时还会绑定目标存活状态",
         [("step-machine", "lookup_resource、ChecksFun、create_in_khepri_tx 到 callback 的推进",
           "让读者看到源和目标都存在才进事务、serial 在事务内分配，从而理解并发建绑定不会漏事件"),
          ("struct-layout", "khepri_route_path 中 vhost、source、key、destination 的字段顺序",
           "让读者看到同一 key 下用 sets 存 binding，从而理解重复声明为什么是幂等的"),
          ("state-diff", "开启 keep_while 条件前后 binding 的附加条件",
           "让读者看到目标队列消失时条件自动失效，从而理解删除队列不会留下幽灵绑定"),
          ("sequence-diagram", "声明方、Khepri 事务与 exchange callback 的往返",
           "让读者看到 callback 在事务提交后调用，从而理解回调里看到的是已生效拓扑")]),

        ("路由表投影与热路径匹配",
         "每条发布都要按 exchange 与 routing key 找目标队列；系统把 Khepri 路由树投影成 ETS，避免每次发布走复制事务",
         [("layer-graph", "Khepri 路由树、binding projection 与 route_by_source 投影的分层",
           "让读者看到热路径只读 ETS 投影、写路径才更新 Khepri，从而理解读不会被 Raft 提交延迟拖住"),
          ("trace-path", "一次 route/3 从投影中按 source 与 key 取目标的轨迹",
           "让读者看到 match_routing_key 只查投影，从而理解读路径的成本集中在匹配而不是元数据获取"),
          ("collection-state", "route_by_source_key 投影当前装载的键集合",
           "让读者看到投影按 source+key 聚合目标集合，从而理解多绑定同一 key 只需一次查表")]),

        ("默认 exchange 与 direct reply-to",
         "不指定 exchange 时消息走名字为空串的默认 exchange，按 queue 名精确路由；RPC 场景用伪队列把响应直接回给发布连接",
         [("struct-layout", "DEFAULT_EXCHANGE 资源记录与空串名字的位置",
           "让读者看到默认 exchange 用 #resource{kind=exchange,name=<<>>}，从而理解空串不是配置错误"),
          ("trace-path", "空 exchange 发布按 queue 名直达队列的轨迹",
           "让读者看到默认 exchange 的绑定由 exists/1 特判成队列存在性，从而理解它不需要显式 binding 记录"),
          ("graph-relate", "pseudo_queue、reply-to 路由键与连接队列收集器的关系",
           "让读者看到伪队列绑定连接而不是真实队列进程，从而理解 RPC 响应不会在 broker 里长期排队")]),
    ]),

    ("C 队列类型与经典队列", [
        ("rabbit_queue_type：行为、上下文与 action",
         "上层只面向统一的 queue type 接口；consume、deliver、settle、credit 都通过回调下发，返回 action 由宿主进程执行",
         [("arch-layers", "rabbit_channel、rabbit_queue_type 与三种队列实现的依赖方向",
           "让读者看到 channel 只持有模块+state 的 #ctx，从而理解切换队列类型不改变协议层代码"),
          ("struct-layout", "#ctx 与 consume_spec 中 mode、limiter_pid、filter 的布局",
           "让读者看到 consume_mode 分 simple_prefetch 与 credited，从而理解 AMQP 0-9-1 与 1.0 共用一套接口"),
          ("sequence-diagram", "channel 调 consume、队列返回 actions、channel 执行 deliver 的往返",
           "让读者看到 action 是返回值而不是直接副作用，从而理解宿主能统一处理 settle 与 block")]),

        ("classic queue 的声明与进程监督",
         "经典队列声明时先选 leader 节点，再由 amqqueue_sup_sup 启动队列进程；进程崩溃后元数据仍在，可恢复",
         [("sequence-diagram", "declare 到 select_leader_and_followers 再到 start_queue_process 的往返",
           "让读者看到 exclusive 队列直接用客户端所在节点，从而理解它为什么不跨节点放置"),
          ("graph-relate", "rabbit_amqqueue、amqqueue_sup_sup、queue process 与 vhost sup 的拥有链",
           "让读者看到队列进程挂在 vhost 监督树下，从而理解关停 vhost 会带走其队列"),
          ("flow-chart", "进程已死时 IfEmpty 真假的删除分支",
           "让读者看到非空且宕掉的队列拒绝强删，从而理解运维不能靠删元数据丢消息")]),

        ("队列 leader 定位与放置策略",
         "client-local 与 balanced 两种 locator 决定 leader 落在哪；放置时参考运行中节点与队列计数，避免全挤到一个节点",
         [("matrix-grid", "client-local 与 balanced 在不同 running_nodes 下的落点格",
           "让读者看到 client-local 只在本节点可用时用本地，从而理解客户端就近访问的条件"),
          ("flow-chart", "leader_locator 到 select_members 再到 select_leader 的判定路径",
           "让读者看到废弃 locator 被映射成 balanced，从而理解旧参数不会让声明失败"),
          ("space-scale", "节点数、副本数与队列总数下的分布预算",
           "让读者看到 balanced 会读 queue_count，从而理解它按全局数量而不是随机挑节点")]),

        ("backing queue 契约与消息状态迁移",
         "经典队列把内存与磁盘状态藏在 backing queue 后面；publish、fetch、ack 与 requeue 都按统一回调，确认只在 fsync 后可得",
         [("arch-layers", "queue process、backing_queue 行为、variable_queue 与 msg_store 的层次",
           "让读者看到队列进程只调回调、不直接碰文件，从而理解换存储实现不改协议逻辑"),
          ("step-machine", "publish 到 fetch 到 ack 再到 drain_confirmed 的推进",
           "让读者看到 needs_confirming 与 fsync 都影响确认时机，从而理解 publisher confirm 不是收到即确认"),
          ("state-diff", "ack 前后消息在 RAM 队列与磁盘索引中的位置",
           "让读者看到 ack 只改状态而不立刻删文件，从而理解空间回收要等 GC")]),

        ("classic queue 索引 v2 与 store v2",
         "classic queue 把消息 id、位置与确认状态放在索引；store v2 用段文件加偏移定位消息，索引段与 store 段一一对应，恢复由索引驱动",
         [("struct-layout", "classic queue index v2 记录的 seq_id、location 与状态字段",
           "让读者看到 ENTRY_SIZE 是 32 字节、MAGIC 为 RCQI，从而理解索引文件能被按固定长度扫描恢复"),
          ("trace-path", "从索引段里的 location 到 store 段文件偏移的读取轨迹",
           "让读者看到索引段与 store 段一一对应，从而理解读消息不需要跨文件查找表"),
          ("state-diff", "索引删除段文件前后 store 段与消息位置的差异",
           "让读者看到索引删段时通知 store 一起删对应段，从而理解消息不做引用计数也不会被多队列共享")]),

        ("优先级队列：每优先级一个 BQ",
         "开启优先级后，系统按优先级把逻辑队列展开成多个 backing queue，投递时先跑高优先级直到空",
         [("struct-layout", "mutate_name_bin 把优先级字节追加到队列名后的布局",
           "让读者看到 0 与优先级被附加在原名字后，从而理解展开后的内部队列名为什么不同"),
          ("array-segments", "多个优先级的 backing queue 状态在 #state 中的排布",
           "让读者看到 bqss 保存每个优先级的 BQS，从而理解折叠恢复时要按原队列名合并"),
          ("curve-plot", "高优先级持续 ingress 时低优先级等待时延曲线",
           "让读者看到严格优先级会让低优先级饥饿，从而理解这不是公平调度")]),
    ]),

    ("D 复制、仲裁与流", [
        ("quorum queue 的 Ra 状态机与副本",
         "仲裁队列用 Ra 复制日志，写入先到 leader 再复制到多数派；成员增减与 leader 转移都由 ra 系统推进",
         [("arch-layers", "rabbit_quorum_queue、ra_system、rabbit_fifo 与存储的层次",
           "让读者看到队列类型模块只编排成员、Ra 才是复制主体，从而理解 quorum 与 classic 不共用存储路径"),
          ("step-machine", "declare、start_server、add_member 到 transfer_leadership 的推进",
           "让读者看到成员变更要等多数派确认，从而理解缩容时为什么可能卡住"),
          ("timeline-gantt", "leader 写日志、follower 追平与客户端确认的时间重叠",
           "让读者看到确认要覆盖最慢的多数派成员，从而理解跨机房副本会拉高尾延迟"),
          ("matrix-grid", "成员数与可用副本数下的可写/只读格",
           "让读者看到少于多数派就不可写，从而理解 quorum 不是副本越多越好")]),

        ("rabbit_fifo 命令与消息生命周期",
         "仲裁队列的消息状态由 rabbit_fifo 这个 ra_machine 管理；enqueue、checkout、settle、return 都是可复制的命令",
         [("struct-layout", "#enqueue、#checkout、#settle 与 #credit 命令记录字段",
           "让读者看到每条命令带 consumer_key 或 seq，从而理解状态机能按序重放"),
          ("step-machine", "enqueue、checkout、settle 与 requeue 在状态机中的推进",
           "让读者看到 checked_out 与 ready 是两个集合，从而理解消费者断开后消息怎么回到 ready"),
          ("collection-state", "队列状态里 ready 队列与 checked_out 映射的当前内容",
           "让读者看到消费者按 consumer_id 索引 checkout，从而理解取消消费者能精确回收消息"),
          ("state-diff", "settle 前后 seq 集合与消息计数的变化",
           "让读者看到只有 settle 才从 checked_out 移除，从而理解 ack 与 deliver 是两次独立状态跃迁")]),

        ("quorum 优先级、延迟消息与 DLX",
         "仲裁队列用位图优先级队列取消息，延迟消息进入 delayed 集合，到期后再回到 ready；死信走 rabbit_fifo_dlx",
         [("struct-layout", "rabbit_fifo_pq 的 bitmap、buckets 与 len 三段",
           "让读者看到 32 个优先级用位图找首个非空桶，从而理解取消息不是遍历全部优先级"),
          ("timeline-gantt", "延迟消息入队、到期回灌与被消费的时间线",
           "让读者看到 tick 只处理到期项，从而理解延迟精度取决于 tick 间隔"),
          ("flow-chart", "到期、达到 maxlen 与 delivery_limit 的死信分叉",
           "让读者看到不同 reason 都汇入 DLX 发布，从而理解死信不是一种独立队列")]),

        ("stream queue 的 offset、读取与预取缓冲",
         "stream 用 osiris 日志追加消息；消费者按 offset 读取，读出的未压缩子批次先放 buffer_msgs_rev，等有信用再投递",
         [("struct-layout", "#stream 记录中 start_offset、chunk_iterator 与 buffer_msgs_rev",
           "让读者看到 offset 与信用同处消费者状态，从而理解重放时不会丢已读未投的消息"),
          ("trace-path", "从 committed_offset 到 chunk_iterator 再到 deliver 的读取轨迹",
           "让读者看到读取按 chunk 而不是按消息 seek，从而理解 stream 的顺序读代价低"),
          ("state-diff", "信用耗尽前后 buffer_msgs_rev 与 listening_offset 的差异",
           "让读者看到消息已从日志读出但缓存在本地，从而理解暂停消费不等于停止读盘")]),

        ("single active consumer 与消费者协调",
         "多个消费者订阅同一 stream 时，只有 active 的那个真正投递；active 失效后由协调器选出下一个并接上 offset",
         [("step-machine", "注册、成为 active、失效、切换的推进",
           "让读者看到切换要等新 active 确认 offset，从而理解故障切换不会从头重放"),
          ("sequence-diagram", "消费者、SAC coordinator 与 stream 进程的往返",
           "让读者看到 coordinator 不直接读消息、只管 active 令牌，从而理解数据面和控制面分离"),
          ("state-diff", "active 切换前后各消费者 offset 与 active 标记",
           "让读者看到旧 active 被降级而 offset 保留，从而理解顺序性由单消费者保证")]),

        ("队列成员变更与元数据修复",
         "节点上下线后系统按策略增删成员；修复函数把 amqqueue 记录里的 members 与 Ra 实际成员对齐",
         [("graph-relate", "amqqueue.members、Ra member 与节点状态的对应",
           "让读者看到两处成员列表可能短暂不一致，从而理解修复函数的必要性"),
          ("flow-chart", "成员过多、过少与不可选举时的修复分支",
           "让读者看到修复只改成员配置不搬数据，从而理解它不能替代副本追平"),
          ("collection-state", "quorum critical 队列集合与本地可提升副本集合",
           "让读者看到两者分别驱动告警与转移，从而理解不是所有不足成员的队列都能立即修复")]),
    ]),

    ("E 确认、投递与背压", [
        ("publisher confirm 的序列号账与合并",
         "开启 confirm 后，每条 publish 拿到递增 seqno，rabbit_confirms 记住它还欠哪些队列的确认；最后一个队列确认才回客户端",
         [("struct-layout", "#rabbit_confirms 的 smallest 与 unconfirmed 映射布局",
           "让读者看到 seqno 映射到 exchange 与 queue→ok 的映射，从而理解一条消息要等全部目标队列确认"),
          ("step-machine", "insert、逐队列 confirm、next_smallest 推进的账本更新",
           "让读者看到 smallest 只在被确认时重算，从而理解批量 ack 为什么能合并成一次 basic.ack"),
          ("state-diff", "一次 confirm 前后 unconfirmed 与 smallest 的差异",
           "让读者看到中间队列确认只删内层键、最后队列确认才删 seqno，从而理解回执粒度"),
          ("curve-plot", "批量确认窗口大小与确认延迟、内存占用的取舍",
           "让读者看到窗口越大合并越多但账本越大，从而理解 coalescing_confirms 是延迟换内存")]),

        ("消费 ack、nack 与 requeue",
         "消费者用 delivery tag 确认或拒绝消息；nack 可要求重回队列，channel 里的 unacked_message_q 逐 tag 追踪",
         [("collection-state", "unacked_message_q 中 tag 到队列与 msg_id 的映射",
           "让读者看到 tag 是 channel 内递增序号，从而理解跨 channel 的 tag 不唯一"),
          ("flow-chart", "ack、nack+requeue 与 nack+discard 的分支",
           "让读者看到 requeue 会把消息送回 backing queue，从而理解拒绝不等于删除"),
          ("timeline-gantt", "delivery、ack、confirm 到发布方的时间叠加",
           "让读者看到消费者 ack 与发布者 confirm 是两条独立链路，从而理解端到端时延由慢的一侧决定")]),

        ("rabbit_limiter：prefetch、credit 与恢复队列",
         "每个 channel 有独立 limiter 进程；多个队列竞争同一个 volume 上限，被挡住的队列登记后由 ack 触发统一恢复",
         [("struct-layout", "#lim 的 prefetch_count、volume 与 queues 字段",
           "让读者看到 queues 里每条是 {MonitorRef, Notify}，从而理解恢复只需遍历被标记的队列"),
          ("step-machine", "can_send 被拒、limit_queue、ack 到 notify_queues 的推进",
           "让读者看到只有从达到上限变为未达到才通知，从而理解重复 ack 不会造成风暴"),
          ("collection-state", "AMQP 1.0 credit 按 ctag 存在 gb_trees 中的当前值",
           "让读者看到 credit 由队列本地维护而不是 limiter，从而理解预取与链路信用共用一套接口"),
          ("sequence-diagram", "队列问 can_send、channel 报 ack、limiter 通知 resume 的往返",
           "让读者看到 resume 随机化通知顺序，从而理解多个队列不会被固定顺序饿死")]),

        ("资源告警的全簇传播与发布停止",
         "任一节点的磁盘或内存告警都会广播到全簇；所有节点的发布被暂停，告警清除后才恢复",
         [("graph-relate", "rabbit_alarm、vm_memory_monitor、rabbit_disk_monitor 与 alertees",
           "让读者看到两种监控都汇入 gen_event，从而理解新增资源类型不必改队列代码"),
          ("sequence-diagram", "本地告警设置、广播到远端、远端暂停发布的往返",
           "让读者看到远端通过 remote_conserve_resources 生效，从而理解单节点磁盘满会影响整个集群"),
          ("state-diff", "告警设置前后 alarmed_nodes 与发布许可的差异",
           "让读者看到所有节点都进入 alertee 回调，从而理解解除告警也需要全簇一致")]),

        ("磁盘与内存水位监控",
         "内存监控按比例与绝对阈值触发，磁盘监控按可用空间触发；两者都进入告警系统并驱动后台 GC",
         [("curve-plot", "内存占用与告警强度、GC 频率的关系",
           "让读者看到越接近 watermark 越频繁触发，从而理解调高水位会增加 OOM 风险"),
          ("space-scale", "总内存、高水位线与保留缓冲的比例",
           "让读者看到 watermark 是比例而 disk_free_limit 是字节，从而理解两种参数的单位不同"),
          ("flow-chart", " crossing watermark 与 clearing alarm 的分支",
           "让读者看到设置时跑 background_gc、解除时清 alarm，从而理解两条路径不对称")]),

        ("消费者超时与连接数限制",
         "长时间未 ack 的消费者会被断开；连接数超限的新连接也会被拒绝，避免单节点被连接打满",
         [("flow-chart", "consumer_timeout 触发与消费者取消的分支",
           "让读者看到计时从投递开始而不是从 consume 开始，从而理解慢消费者的判定点"),
          ("collection-state", "connection_tracking 表中按用户与节点的连接计数",
           "让读者看到计数按节点聚合，从而理解限制是单节点而不是全簇"),
          ("state-diff", "超时断开前后 channel、consumer 与 unacked 的清理",
           "让读者看到会话终止会让队列重排消息，从而理解超时不会静默丢消息")]),
    ]),

    ("F 元数据、策略与持久化", [
        ("Khepri 元数据树、事务与投影",
         "exchange、queue、binding、policy 都存进 Khepri 这棵由 Ra 复制的树；读路径用 ETS 投影，写路径走事务",
         [("layer-graph", "Khepri 树、Ra 日志、ETS 投影与 rabbit_db_* 分层",
           "让读者看到 rabbit_db_* 只发事务、投影供热路径读，从而理解元数据与消息数据走不同复制通道"),
          ("tree-ops", "按 vhost→kind→name 在 Khepri 树中定位节点的路径",
           "让读者看到路径的每一段都是树节点，从而理解前缀通配能一次列出某 vhost 的对象"),
          ("step-machine", "写事务、条件检查、提交与投影更新的推进",
           "让读者看到条件不满足时事务回滚，从而理解并发声明不会覆盖别人的对象")]),

        ("vhost 生命周期与默认对象",
         "vhost 是资源的作用域；新建 vhost 会带默认 exchange 与权限，删除后其 exchange、queue 与 binding 一起消失",
         [("arch-layers", "vhost、vhost_sup、队列与 exchange 的监督层次",
           "让读者看到 vhost 是监督树的根，从而理解停 vhost 会级联停子对象"),
          ("graph-relate", "vhost 到 exchange、queue、binding、policy 的拥有关系",
           "让读者看到所有对象都带 vhost 字段，从而理解同名队列可在不同 vhost 共存"),
          ("state-diff", "创建与删除 vhost 前后默认资源的集合",
           "让读者看到删除会清掉全部绑定，从而理解重建同名 vhost 不会恢复旧消息")]),

        ("policy 合并与参数校验",
         "运维用 policy 批量设队列与 exchange 参数；operator policy 与用户 policy 合并后得到 effective_policy_definition",
         [("struct-layout", "policy 定义中 pattern、definition 与 priority 的字段",
           "让读者看到 priority 决定冲突时谁胜出，从而理解同名参数不会随机生效"),
          ("flow-chart", "operator policy 与用户 policy 的合并分支",
           "让读者看到 operator policy 优先级更高，从而理解用户不能覆盖运维强制设置"),
          ("matrix-grid", "policy 适用性 × 队列类型的生效格",
           "让读者看到某些参数只对特定类型有效，从而理解 policy 存在但不起作用的原因")]),

        ("definitions 导入与启动编排",
         "运维可以把 vhost、用户、策略与拓扑导出成 JSON，启动时按节点数分批导入，队列等有足够节点才建",
         [("step-machine", "boot、maybe_load_definitions、import_parsed 到 apply_defs 的推进",
           "让读者看到每个节点独立导入但 queue/binding 等节点数足够，从而理解集群启动早期不会把副本放错"),
          ("graph-relate", "definition 类别与对应 rabbit_db_* 模块的映射",
           "让读者看到每类资源有独立导入分支，从而理解新增资源类型不必改导出格式"),
          ("state-diff", "跳过未变化 definitions 前后的元数据集合",
           "让读者看到 hashing 命中时整批跳过，从而理解重启不会重置用户改过的运行时状态")]),

        ("feature flags 的同步与升级门槛",
         "新旧节点混跑时，只有所有成员都支持的功能才启用；升级时先解锁 flag，再允许写新格式数据；每个 flag 带稳定级别与依赖",
         [("step-machine", "required、stable、experimental 三种稳定性上的启用推进",
           "让读者看到 experimental 在全新节点上也不默认启用、enable_all 会跳过它，从而理解灰度功能不会被滚动升级意外打开"),
          ("sequence-diagram", "本节点与各成员交换支持集合的往返",
           "让读者看到启用前要确认所有节点同意，从而理解滚动升级期间新格式不会被写入"),
          ("matrix-grid", "节点支持矩阵与 flag 可启用性的对照格",
           "让读者看到任一成员缺失就整体不可用，从而理解为什么混版本集群不能开新特性")]),
    ]),

    ("G 存储、死信与运维", [
        ("rabbit_msg_store 的文件布局与 flying 状态",
         "持久化消息写进 .rdq 或 .sqs 文件，消息位置由 file+offset 定位；写与删除并发时用 flying 位避免竞态",
         [("struct-layout", "V2_MAGIC、V2_HEADER_SIZE 与记录类型字段的布局",
           "让读者看到 record 0 永久保留、小洞与大洞分开编码，从而理解全零区域不会被误判成消息"),
          ("step-machine", "FLYING_WRITE、WRITE_DONE 与 REMOVE 组合的状态推进",
           "让读者看到 remove 先于 write 处理时直接跳过两者，从而理解并发删除不会留下半条消息"),
          ("timeline-gantt", "写缓冲、SYNC_INTERVAL 定时 fsync 与 confirm 的时间线",
           "让读者看到确认发生在 fsync 之后，从而理解掉电窗口由同步间隔决定")]),

        ("msg_store GC 与文件压缩",
         "删除消息只留空洞；后台 GC 统计每个文件的可回收空间，压缩时把存活消息搬到新文件",
         [("flow-chart", "gc_candidates 判定、compact_file 与 truncate_file 的分支",
           "让读者看到只有空洞比例够高才压缩，从而理解频繁小删除不会立刻引发磁盘抖动"),
          ("state-diff", "压缩前后文件内消息与空洞的分布",
           "让读者看到存活消息被重写到新文件，从而理解空间按文件而不是按消息回收"),
          ("curve-plot", "GC 阈值与写放大、磁盘利用率的取舍曲线",
           "让读者看到阈值越低回收越激进但写放大越高，从而理解默认值是折中")]),

        ("死信 exchange 与循环检测",
         "消息过期、被拒绝、超长或达投递上限时进入 DLX；发布前记录死亡链，检测到环就丢弃并告警",
         [("trace-path", "从死亡原因到 mc:record_death 再到 DLX 路由的轨迹",
           "让读者看到死亡原因与源队列写进消息头，从而理解下游能追踪消息经历过哪些队列"),
          ("tree-ops", "detect_cycles 在死亡队列名列表上判定环的路径",
           "让读者看到只有 rejected 短路不检测，从而理解其他原因才可能形成死信环"),
          ("collection-state", "按 phash2 去重的已告警死信环集合",
           "让读者看到同一环只记一次日志，从而理解循环风暴不会刷爆日志")]),

        ("经典队列镜像的移除与仲裁队列迁移",
         "旧版 classic mirrored queue 已移除；源码里只剩 deprecated 回调，复制改用 quorum queue，运维要把镜像策略迁过去",
         [("state-diff", "镜像策略与 quorum 策略下队列副本的落点差异",
           "让读者看到镜像依赖 master 而 quorum 依赖多数派，从而理解迁移不是换个策略名"),
          ("graph-relate", "rabbit_mirror_queue_misc、rabbit_quorum_queue 与 deprecated feature 的关系",
           "让读者看到 are_cmqs_used/1 恒为 false、deprecation_phase 为 removed，从而理解文档里的镜像只作为历史条目存在"),
          ("step-machine", "停镜像、声明 quorum、迁移队列、清理旧定义 的推进",
           "让读者看到迁移期间要保留消费者，从而理解直接删旧队列会丢未确认消息")]),

        ("指标、统计与诊断入口",
         "管理插件与 CLI 通过统一 info/stat 接口读取队列、连接与信道状态；统计定时器周期性采样而不是每次请求现算",
         [("arch-layers", "管理插件、rabbit_core_metrics_gc 与各 info_keys 回调的层次",
           "让读者看到指标由各模块注册、统一汇总，从而理解新增指标不改 HTTP 路由"),
          ("collection-state", "一次采样里的队列、连接与信道计数快照",
           "让读者看到快照按节点聚合，从而理解大集群查询可能很长"),
          ("flow-chart", "只读 info 与可写 management 操作的权限分叉",
           "让读者看到写操作走不同 handler，从而理解只读账号看不到修改入口")]),

        ("启动步骤与节点监控",
         "节点按 boot step 依赖顺序启动；节点监控发现成员上下线后通知各子系统，队列据此调整成员或重连",
         [("step-machine", "prelaunch、metadata store、recovery 到 pre_flight 的启动推进",
           "让读者看到每步声明 requires/enables，从而理解改启动顺序必须改依赖图"),
          ("sequence-diagram", "节点上线通知、其他节点确认与队列成员调整的往返",
           "让读者看到通知在成员列表一致后才生效，从而理解启动期间不会把队列放到未就绪节点"),
          ("state-diff", "节点离开前后 running_nodes 与队列 leader 的变化",
           "让读者看到 leader 会在存活成员中重选，从而理解短暂不可用不等于数据丢失")]),
    ]),
]


def totals():
    pages = figs = deep = 0
    for _, items in GROUPS:
        for feat, cap, figlist in items:
            pages += 1
            figs += len(figlist)
            if feat in DEEP:
                deep += 1
    words_lo = deep * 6800 + (pages - deep) * 4500
    return dict(pages=pages, figs=figs, deep=deep, std=pages - deep, words=words_lo)


if __name__ == "__main__":
    t = totals()
    print(f"特性 {t['pages']} 条 → 页 {t['pages']}")
    print(f"图 {t['figs']} 张，平均 {t['figs']/t['pages']:.1f}")
    print(f"深页 {t['deep']} / 标准 {t['std']}")
    print(f"正文约 {t['words']:,} 字")
    print()
    for name, items in GROUPS:
        n = sum(len(f) for _, _, f in items)
        print(f"  {name:<24}{len(items):>3} 页 {n:>3} 图  {n/len(items):.1f} 图/页")
