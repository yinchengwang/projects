# -*- coding: utf-8 -*-
"""Redpanda 的特性清单与图规划（wiki v2）。

**与同域前序项目的对照**：pgmq / rabbitmq-server 讲队列与 AMQP，pulsar 讲
「无状态 broker + BookKeeper ledger」的分层，artemis 讲地址/队列与协议桥接。
Redpanda 是「每核一 shard、日志即 raft 日志」的一体化 Kafka 兼容实现：
topic 的 partition 映射到一个 raft group，leader 把 produce 批次经
replicate_batcher 合并后由 replicate_entries_stm 追加到本地 segment 并并行
复制给 follower，commit_index 由多数派回执推进；本地日志段用
offset_tracker 维护 committed/stable/dirty 三个水位，index_state 存相对偏移、
相对时间与文件位置三列索引，offset_translator 把 raft 偏移翻译成 Kafka
偏移。消费者组状态持久化在内部 group_stm（group 日志），由 group_manager
做恢复与心跳过期，而不是 Kafka 时代的 __consumer_offsets 实现。这里的
ntp / partition / produce / fetch / consumer group / segment / high_watermark
都是 redpanda 自己的实体，不是串词。

**源码锚点（实测自 D:\\opensource-repos\\stream\\redpanda，
repo_index.path_for('redpanda')，repo_scale.py --show 为 730,205 行 / 3,390 文件，
T4-巨档，条目区间按 T3 放宽取 70–110）**：

Kafka 协议入口（src/v/kafka/server）：
  connection_context.cc             1,295 行 —— process_one_request / parse_header /
                                       dispatch_method_once / 限流与调度组覆盖
  handlers/produce.cc               1,037 行 —— acks_to_replicate_options /
                                       do_produce_topic_partition / maybe_recompress_batch
  handlers/fetch.cc                 1,997 行 —— fetch_planner、错误结果、leader epoch
  handlers/fetch/fetch_planner.h       43 行 —— create_plan 按 shard 分组计划
  handlers/fetch/fetch_plan_executor.h 43 行 —— execute_plan 填充响应占位
  fetch_read_coalescer.h              140 行 —— coalesce_key / coalesce_entry / shared_read
  fetch_session_cache.h                79 行 —— maybe_get_session / gc_sessions
  group.cc                         3,396 行 —— group_state 五态、join/rebalance/heartbeat
  group_manager.cc                 2,250 行 —— recover_partition / reload_groups / 过期
  group_stm.h                         92 行 —— logged_metadata / ongoing_tx / 事务 fence
  group_recovery_consumer.cc           — 组日志回放

日志段与索引（src/v/storage）：
  segment.h                           614 行 —— offset_tracker 三水位、generation_id
  segment.cc                          943 行 —— 段构造、appender 回调推进 stable offset
  segment_appender.h                  361 行 —— write-behind 语义、fallocation、chunk
  segment_appender.cc                 827 行 —— 合并写、跨 chunk 拆分、flush/fsync
  index_state.h                       309 行 —— index_columns 三列、offset_time_index
  offset_to_filepos.cc                268 行 —— convert_begin_offset_to_file_pos
  disk_log_impl.cc                  4,234 行 —— roll/gc/truncate/compaction/housekeeping
  batch_cache.h                       706 行 —— LRU reclaim、contiguous coverage
  offset_translator.h                 160 行 —— filtered_types、checkpoint、prefix_truncate
  log_manager.cc                    1,160 行 —— make_log_segment / trigger_gc

raft 复制（src/v/raft）：
  consensus.cc                     4,055 行 —— replicate / disk_append / commit_index /
                                       vote / snapshot / transfer leadership
  replicate_batcher.h                 133 行 —— item 缓存、_flush_pending 合并
  replicate_entries_stm.h             135 行 —— append_to_self + 并行 RPC + wait_for_majority
  replication_monitor.h                 — wait_until_majority_replicated / notify_committed
  append_entries_buffer.h               — enqueue / flush / propagate_results
  vote_stm.h / recovery_stm.h           — 选举与 follower 恢复、install_snapshot
  group_configuration.h                 — voter/learner、配置变更
  persisted_stm.h                       — 本地快照读写
  voter_priority_tracker.h              — 选主优先级

seastar/ssx 调度（src/v/ssx）：
  thread_worker.h                     381 行 —— 专用线程 + spsc_queue + alien::run_on
  work_queue.h / checkpoint_mutex.h / semaphore.h / sharded_ptr.h /
  single_fiber_executor.h / abort_source.h —— 跨核移交与协作式取消

压缩（src/v/compression + src/v/compaction）：
  compression.cc                       93 行 —— gzip/java_snappy/lz4/zstd 分派、stream_compressor
  key_offset_map.h                    204 行 —— key→最新 offset、sha256 哈希桶
  compaction_reducers.h                   — key_reducer / copy_data_segment_reducer
  storage/compaction_reducers.cc          — 按位图过滤保留的记录

控制器/事务/云存储（src/v/cluster、src/v/cloud_storage）：
  partition.cc / rm_stm.cc / topics_frontend.cc / controller_backend.cc /
  partition_balancer_planner.cc / members_backend.cc / ntp_archiver_service.cc /
  cloud_storage/remote.h —— 分区生命周期、幂等事务、副本均衡、分段上传

**深页判据**（设计文档 §3.2）：只看「怎么实现的」是否真需要 ≥2,500 字，不看挂几
张图。只有跨多文件、多次状态跃迁、失败模式多的机制链才进 DEEP：一条 produce
从 connection_context 到 partition::replicate、replicate_batcher、consensus、
segment_appender、replicate_entries_stm、replication_monitor 再回到客户端，
横跨多个文件与多次状态跃迁；fetch 的 plan/coalescer/session、消费者组的
join/rebalance/恢复、raft 选举/恢复/快照、段滚动/索引/偏移翻译、压缩两阶段、
云归档、控制器重配同理。单个字段声明或单个 handler 留作标准页。
"""
# 深页白名单：跨多文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "process_one_request 的包长校验与头部解析",
    "dispatch_method_once 的按 key 分派与调度组覆盖",
    "请求限流的三段延迟累加",
    "acks 到一致性级别映射",
    "do_produce_topic_partition 的批次校验门禁",
    "maybe_recompress_batch 函数内的 codec 判定与重压",
    "partition_append 的跨核移交与 dispatched 阶段",
    "acks=-1 的 quorum_ack 复制等待",
    "validate_batch 的时间戳与 schema 校验",
    "fetch_planner 的按 shard 分组计划",
    "fetch_plan_executor 的占位响应填充",
    "fetch_read_coalescer 的同 key 读合并",
    "fetch_session_cache 的增量会话复用",
    "fetch 的 leader epoch 与错误重映射",
    "fetch_memory_units 的读取额度准入",
    "join_group 的成员加入与去抖计时器",
    "group_state 五态的合法迁移",
    "rebalance 的协议选择与 assignment 同步",
    "group_manager 的分区恢复与版本栅栏",
    "group_recovery_consumer 的组日志回放",
    "heartbeat_expire 的成员摘除",
    "group_stm 的 offset 提交与事务 fence",
    "offset_tracker 的 committed/stable/dirty 三水位推进",
    "segment_appender 的 write-behind 与 chunk 合并写",
    "segment 的滚动与新段创建",
    "index_columns 的三列稀疏索引",
    "offset_to_filepos 的二分定位与小范围扫描",
    "disk_log_impl 的 gc 与保留策略",
    "disk_log_impl 的 truncate 与前缀截断",
    "batch_cache 的 LRU 回收与连续覆盖判定",
    "offset_translator 的 raft 偏移到 Kafka 偏移翻译",
    "replicate_batcher 的 item 缓存与合并 flush",
    "replicate_entries_stm 的本机追加与并行 RPC",
    "replication_monitor 的多数派与提交等待",
    "consensus::replicate 的一致性级别分派",
    "vote_stm 的选举与自投票",
    "recovery_stm 的 follower 追平与快照安装",
    "group_configuration 的 voter/learner 变更",
    "commit_index 与 last_visible_index 的推进",
    "persisted_stm 的本地快照持久化",
    "transfer_leadership 的主动切换与 stepdown",
    "append_entries_buffer 的批量入队与结果传播",
    "seastar 调度组覆盖与跨核 invoke_on",
    "ssx::thread_worker 的专用线程任务移交",
    "stream_compressor 的 zstd 异步流式压缩",
    "produce 侧 broker 重压缩的 codec 选择",
    "key_offset_map 的 key→最新 offset 维护",
    "两阶段日志压缩的 key reducer 与段重写",
    "archiver 的分段上传与 manifest 同步",
    "cloud_storage::remote 的对象存储读写",
    "retention 与云 GC 的协调",
    "rm_stm 的幂等 producer 状态机",
    "topic_table 的分区元数据与跨核同步",
    "controller_backend 的分区创建与回收",
    "partition_balancer_planner 的副本重排",
    "members_backend 的节点加入与下线",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A Kafka 协议入口与连接", [
        ("process_one_request 的包长校验与头部解析",
         "每条 kafka 请求先读四字节长度、交给 parse_header 解析 api key 与版本，超大包直接拒绝而不是让解析读爆内存",
         [("sequence-diagram", "读长度→解析头→分派的往返",
           "让读者看到 parse_size 先于 parse_header，从而理解超长请求在解析前就被拒绝"),
          ("flow-chart", "长度超限与 SASL v0 拦截的分叉",
           "让读者看到认证期 handshake_v0 走单独分支，从而理解老客户端的 SASL 报文不会被当成普通请求"),
          ("struct-layout", "request_header 的 key、version、client_id 字段",
           "让读者看到 key 与 version 一起解析，从而理解分派时能按版本选择 handler")]),

        ("dispatch_method_once 的按 key 分派与调度组覆盖",
         "请求按 api key 找到 handler，可按 client_id 覆盖调度组，然后把请求交给对应版本的处理逻辑",
         [("step-machine", "定位 handler→取调度组→构造 request_context→执行的推进",
           "让读者看到调度组覆盖发生在 request_context 构造前，从而理解特殊客户端能被隔离到自己的调度组"),
          ("matrix-grid", "api key × handler 与调度组覆盖的对照格",
           "让读者看到每个 key 只映射一个 handler，从而理解未知 key 会在分派前就报错"),
          ("graph-relate", "connection_context、request_context 与 handler 的指向",
           "让读者看到 request_context 持有连接属性，从而理解 handler 能回写限流与指标")]),

        ("请求限流的三段延迟累加",
         "连接层按 api key 与吞吐阈值计算客户端配额延迟、SNC 延迟，再与请求处理串成最终响应延迟",
         [("flow-chart", "配额延迟与 SNC 延迟的合成分支",
           "让读者看到两类延迟独立计算再累加，从而理解一个请求能同时受两种配额约束"),
          ("curve-plot", "请求速率与追加延迟的关系",
           "让读者看到速率越高追加延迟越大，从而理解限流通过排队而非拒绝来削峰"),
          ("sequence-diagram", "记录 tp、算延迟、 Throttle 的往返",
           "让读者看到延迟在响应前计算，从而理解客户端下一次请求会自觉放慢")]),

        ("响应写回与 in-flight 统计",
         "handler 产生的响应经 client_protocol_state 按顺序写回，未完成请求计数在异常路径也要归零",
         [("collection-state", "未完成请求集合在成功与失败时的快照",
           "让读者看到 dispatched 失败也计入完成，从而理解异常不会让 in-flight 计数泄漏"),
          ("state-diff", "正常响应与异常关闭时连接状态的差异",
           "让读者看到异常路径直接 shutdown_input，从而理解坏请求不会长期占用连接"),
          ("timeline-gantt", "pipe 中多个请求响应顺序的时间轴",
           "让读者看到响应按请求序写回，从而理解流水线里的客户端能按顺序匹配结果")]),
    ]),

    ("B Produce 写入路径", [
        ("acks 到一致性级别映射",
         "produce 请求的 acks 值被翻译成 raft 的 quorum_ack、leader_ack 或 no_ack，决定回执前要等多少副本",
         [("matrix-grid", "acks -1/0/1 × consistency_level 的对照格",
           "让读者看到 -1 映射 quorum_ack 而 1 只映射 leader_ack，从而理解 durability 差异来自复制等待而非写入本身"),
          ("flow-chart", "非法 acks 值抛异常的分叉",
           "让读者看到 default 分支抛 invalid_argument，从而理解不支持的 acks 不会静默降级"),
          ("sequence-diagram", "acks 设置随 replicate_options 传到 raft 的时序",
           "让读者看到一致性级别随请求一路下传，从而理解客户端的 acks 真正约束了 raft 复制")]),

        ("do_produce_topic_partition 的批次校验门禁",
         "消息体依次过最大字节、时间戳、schema 校验与分片归属检查，任一失败都先完成 dispatched promise",
         [("flow-chart", "四道门禁的依次分叉",
           "让读者看到每道失败都 finalize 请求，从而理解dispatch 阶段不会被坏批次挂住"),
          ("step-machine", "大小→时间戳→schema→shard 定位的推进",
           "让读者看到 shard 定位在校验之后，从而理解失败批次不会触发跨核移交"),
          ("struct-layout", "ntp_produce_request 的 batch 与 compression_type 字段",
           "让读者看到压缩类型随批次一起传，从而理解重压缩能按 topic 策略进行")]),

        ("maybe_recompress_batch 函数内的 codec 判定与重压",
         "函数先判目标 codec 是否等于 producer 策略或与批次现有 codec 相同，再复用校验阶段已解压的 payload 调 model::recompress_batch 重压，解压/重压失败分别转成 corrupt_message 与 unknown_server_error",
         [("state-diff", "重压缩前后 batch header 与 payload 的差异",
           "让读者看到 checksum 由 recompress_batch 重算，从而理解消费者不会读到校验不一致的批次"),
          ("flow-chart", "codec 相同、producer 策略与解压失败的分叉",
           "让读者看到相同 codec 直接跳过，从而理解默认路径没有额外解压开销"),
          ("trace-path", "校验路径已解压的 payload 被复用的轨迹",
           "让读者看到 decompressed_payload 由 validate_batch 交回，从而理解重压缩不会把同一批解压两次")]),

        ("partition_append 的跨核移交与 dispatched 阶段",
         "produce 在 shard 上经 partition_proxy 执行，dispatched future 一完成就回源 shard 通知请求已被派发",
         [("sequence-diagram", "源 shard 到目标 shard 的 invoke_on 往返",
           "让读者看到 dispatched 通过 smp::submit_to 回源，从而理解分片不同也不丢派发通知"),
          ("state-diff", "dispatched 成功与失败时 promise 的差异",
           "让读者看到失败路径 set_exception，从而理解客户端能区分派发失败与写入失败"),
          ("timeline-gantt", "派发通知与复制等待的时间重叠",
           "让读者看到派发先于 produced 完成，从而理解 acks 等待掩盖了跨核往返")]),

        ("acks=-1 的 quorum_ack 复制等待",
         "produced future 要等 replication_monitor 确认多数派复制才完成，不是写完本地就算成功",
         [("sequence-diagram", "leader 追加→follower 回复→commit_index 推进的时序",
           "让读者看到 commit_index 在多数派回执后推进，从而理解 acks=-1 的持久性语义"),
          ("state-diff", "leader_ack 与 quorum_ack 完成时刻的差异",
           "让读者看到 leader_ack 不必等多数派，从而理解吞吐与 durability 的权衡"),
          ("flow-chart", "follower 落后时等待或超时的分支",
           "让读者看到超时映射为 request_timed_out，从而理解慢副本不会无限阻塞客户端")]),

        ("validate_batch 的时间戳与 schema 校验",
         "批次校验检查时间戳窗口与 schema id，失败时在写入前就转成 Kafka 错误码",
         [("step-machine", "时间戳检查→schema 校验→计数上报的推进",
           "让读者看到两条校验共用一个 validate_batch 调用，从而理解错误路径集中处理"),
          ("struct-layout", "validate_batch 参数中的 before/after_max_ms 字段",
           "让读者看到两个时间窗分开携带，从而理解乱序时钟边界如何处理"),
          ("graph-relate", "schema_registry、validator 与 partition_probe 的关系",
           "让读者看到校验失败上报 probe，从而理解运维能观测到 schema 拒绝量")]),
    ]),

    ("C Fetch 读取与会话", [
        ("fetch_planner 的按 shard 分组计划",
         "一个 fetch 请求里的多个分区按所属 shard 分组，形成一次跨核执行计划，避免逐分区反复跨核",
         [("graph-relate", "ktp 到 shard 再到 fetch_plan 的指向",
           "让读者看到计划按 shard 聚合分区，从而理解跨核次数由 shard 数而不是分区数决定"),
          ("step-machine", "遍历分区→查 shard→加入 plan 的推进",
           "让读者看到 shard 定位在计划阶段完成，从而理解执行阶段只做本地读"),
          ("matrix-grid", "分区 × shard 的分组矩阵",
           "让读者看到同 shard 分区落到同一组，从而理解批量读能共享一次跨核移交")]),

        ("fetch_plan_executor 的占位响应填充",
         "执行器把每个分区的读取结果写回预分配的响应槽位，失败分区单独填错误而不破坏其他分区",
         [("step-machine", "执行计划→回填占位→写错误码的推进",
           "让读者看到每个分区独立回填，从而理解一个坏分区不会让整批 fetch 失败"),
          ("collection-state", "响应占位集合在部分失败时的快照",
           "让读者看到成功与错误槽位并存，从而理解客户端能按分区处理错误"),
          ("flow-chart", "单分区读失败时的错误填充分支",
           "让读者看到错误被转成 partition_response，从而理解错误传播不会中断整批")]),

        ("fetch_read_coalescer 的同 key 读合并",
         "相同 ktp、offset、isolation_level 与 max_bytes 的读共享一次物理读取，弱引用保留已完成结果",
         [("collection-state", "coalesce_entry 的 inflight 与 ready 快照",
           "让读者看到 in-flight promise 与 weak ready 分开，从而理解并发与后续读分别被服务"),
          ("struct-layout", "coalesce_key 的 ktp、offset、level、max_bytes 字段",
           "让读者看到 max_bytes 参与 key，从而理解不同预算的读不会互相串结果"),
          ("state-diff", "命中 inflight 与新建读的差异",
           "让读者看到命中时只等待 promise，从而理解热点分区不会放大后端读压力")]),

        ("fetch_session_cache 的增量会话复用",
         "核心本地会话缓存用分段 session id 避免跨核冲突，空闲超时回收，内存上限后停止接纳新会话",
         [("space-scale", "session id 分段与每核可用范围",
           "让读者看到每核 id 段不重叠，从而理解无需跨核同步也能保证 id 唯一"),
          ("step-machine", "maybe_get_session→命中复用→gc_sessions 的推进",
           "让读者看到命中会话只传增量分区，从而理解长连接 fetch 的请求体很小"),
          ("flow-chart", "内存超限时拒绝新会话的分支",
           "让读者看到上限后停止添加，从而理解缓存不会无界增长")]),

          ("fetch 的 leader epoch 与错误重映射",
         "读取前用 metadata_cache 查 leader 与 term，unknown_topic 在有 leader 信息时改写为 not_leader，响应带回 high_watermark、last_stable_offset 与 log_start_offset 三个水位",
         [("sequence-diagram", "查 leader term→构图→读分区的时序",
           "让读者看到 get_leader_id_and_epoch 在读前执行，从而理解响应能带权威 leader epoch"),
          ("state-diff", "有 leader 与无 leader 时的错误码差异",
           "让读者看到有 leader 时 unknown 改写为 not_leader，从而理解客户端能拿到可用的重定向信息"),
          ("flow-chart", "leader epoch 不匹配时的拒绝分支",
           "让读者看到 epoch 转换来自 term，从而理解 raft term 与 Kafka epoch 语义对齐")]),

        ("fetch_memory_units 的读取额度准入",
         "fetch 在读前预占内存额度，读回的数据大小受 max_bytes 与额度双重约束，读完归还",
         [("space-scale", "max_bytes 与内存额度的分布关系",
           "让读者看到额度按字节计，从而理解大消息读取会更快耗尽额度"),
          ("step-machine", "预占→读取→按实际大小调整→归还的推进",
           "让读者看到额度在读前获取，从而理解并发 fetch 不会把内存打爆"),
          ("flow-chart", "额度不足时快速失败的分支",
           "让读者看到失败立即返回，从而理解背压能传回客户端")]),
    ]),

    ("D 消费者组与偏移提交", [
        ("join_group 的成员加入与去抖计时器",
         "新成员加入时启动 join_timer，在时间窗内等待更多成员再统一进入 rebalance，避免逐个成员反复平衡",
         [("step-machine", "加入→置 new_member_added→启动 timer→重新分组的推进",
           "让读者看到 timer 在成员加入时重置，从而理解批量上线只触发一次 rebalance"),
          ("collection-state", "成员集合与 pending member 的当前内容",
           "让读者看到 pending 与 full member 分开，从而理解未同步成员不会参与 assignment"),
          ("flow-chart", "leader 已重入时跳过等待的分支",
           "让读者看到 leader_rejoined 短路去抖，从而理解稳态成员不会被无故拖慢")]),

        ("group_state 五态的合法迁移",
         "组在 empty、preparing_rebalance、completing_rebalance、stable、dead 间迁移，非法迁移被拒绝",
         [("state-diff", "五态之间合法与非法迁移的对照",
           "让读者看到 valid_previous_state 约束来源态，从而理解并发 join 不会把组拖进非法状态"),
          ("step-machine", "set_state 前的校验与写入推进",
           "让读者看到校验先于写入，从而理解状态机不是简单赋值"),
          ("matrix-grid", "当前状态 × 允许动作的矩阵",
           "让读者看到 dead 态拒绝多数动作，从而理解删除中的组不再接受新成员")]),

        ("rebalance 的协议选择与 assignment 同步",
         "leader 用 select_protocol 选出共同协议，收集成员 assignment，补齐缺失项后推进 generation 并同步",
         [("step-machine", "选协议→收 assignment→补缺→推进 generation 的推进",
           "让读者看到 generation 在补齐后推进，从而理解掉线成员不会拿到旧分配"),
          ("matrix-grid", "成员 × 订阅 topic 与 assignment 的对照格",
           "让读者看到 add_missing_assignments 填空字节，从而理解新成员也能收到完整分配表"),
          ("flow-chart", "协议不兼容时拒绝 join 的分支",
           "让读者看到 supports_protocols 先判定，从而理解组内不会出现无法解码的 assignment")]),

        ("group_manager 的分区恢复与版本栅栏",
         "组协调器分区成为 leader 后回放组日志，写入版本栅栏记录，再对外服务心跳与提交",
         [("sequence-diagram", "leader 变更→恢复→栅栏→服务的时序",
           "让读者看到 write_version_fence 在恢复之后，从而理解旧 leader 的延迟写入会被识别"),
          ("step-machine", "attach→recover_partition→do_recover_group→reload 的推进",
           "让读者看到恢复完成才 reload，从而理解消费者不会读到半恢复的组状态"),
          ("state-diff", "恢复前后 group_stm 的 offsets 与 producers",
           "让读者看到恢复重建内存索引，从而理解重启后 offset 提交不丢")]),

        ("group_recovery_consumer 的组日志回放",
         "从内部组日志逐条读出成员、offset 与事务记录，重建 group_stm 内存状态并跳过损坏尾部",
         [("trace-path", "一条组记录从日志到 group_stm 的轨迹",
           "让读者看到每条记录只更新对应字段，从而理解回放是幂等的状态重建"),
          ("collection-state", "回放中的 offsets 与 producers 集合快照",
           "让读者看到两个集合分别累积，从而理解事务 fence 能覆盖到提交偏移"),
          ("flow-chart", "读到损坏记录时停止回放的分支",
           "让读者看到失败尾部被跳过，从而理解一条坏记录不会卡死整组恢复")]),

        ("heartbeat_expire 的成员摘除",
         "心跳超时后成员被标记过期并触发 rebalance，删除中的组同时清理订阅与偏移元数据",
         [("timeline-gantt", "心跳间隔与过期计时器的时间轴",
           "让读者看到过期计时器随心跳重置，从而理解活跃成员不会被误踢"),
          ("step-machine", "超时→移除成员→触发 rebalance→清理的推进",
           "让读者看到 rebalance 在移除后触发，从而理解剩余成员会收到新 assignment"),
          ("flow-chart", "组已 dead 时跳过过期的分支",
           "让读者看到 dead 态直接返回，从而理解删除中的组不再产生事件")]),

        ("group_stm 的 offset 提交与事务 fence",
         "offset 与事务状态写在内部组日志，producer epoch 用 fence 防止旧生产者覆盖新提交",
         [("struct-layout", "logged_metadata 与 ongoing_tx 的字段布局",
           "让读者看到 offset 记录带 log_offset，从而理解恢复时能按日志位置排序"),
          ("state-diff", "fence 成功与失败时的 producer epoch",
           "让读者看到低 epoch 被拒绝，从而理解僵尸生产者不能改写已提交偏移"),
          ("flow-chart", "commit 与 abort 对 ongoing_tx 的分叉",
           "让读者看到 abort 清空事务偏移，从而理解回滚不会污染普通提交")]),
    ]),

    ("E 日志段与索引", [
        ("offset_tracker 的 committed/stable/dirty 三水位推进",
         "段内维护已 fsync、已落盘未 fsync、已写入未稳定三个水位，set_offsets 强制保持递增不变式",
         [("struct-layout", "offset_tracker 的 term、base 与三个水位字段",
           "让读者看到三个水位按 committed≤stable≤dirty 排列，从而理解回执能区分持久化层级"),
          ("state-diff", "append 与 flush 后三个水位的变化",
           "让读者看到 stable 回调推进 committed，从而理解 flush 才代表真正落盘"),
          ("flow-chart", "水位违反不变式时断言失败的分支",
           "让读者看到 set_offsets 里 vassert，从而理解错误顺序在测试期就暴露")]),

        ("segment_appender 的 write-behind 与 chunk 合并写",
         "append 只保证数据进内存，多次小写可以合并进同一 chunk，flush 才等 fsync 完成",
         [("step-machine", "append→合并→dma_write→flush/fsync 的推进",
           "让读者看到 flush 等待所有先前 append，从而理解持久性边界由 flush 决定"),
          ("collection-state", "chunk 中待写字节与 merged_writes 统计",
           "让读者看到统计区分请求字节与实际写字节，从而理解合并写降低了 IO 次数"),
          ("space-scale", "fallocation 预分配与实际数据的比例",
           "让读者看到文件大小按 fallocation 增长，从而理解稀疏预分配不会立即占满磁盘")]),

        ("segment 的滚动与新段创建",
         "段达到大小或时间阈值后滚动，新段以当前 term 与 base offset 创建，旧段转入待压缩/删除队列",
         [("step-machine", "检查阈值→新段→切换 appender→旧段关闭的推进",
           "让读者看到新段 base offset 取当前末端，从而理解区间不会重叠"),
          ("trace-path", "一条 batch 在滚动前后落入不同段的轨迹",
           "让读者看到滚动点之后写进新段，从而理解读取要跨段合并"),
          ("curve-plot", "段大小与段数量的权衡曲线",
           "让读者看到段越大数量越少，从而理解恢复成本与索引粒度互相让步")]),

        ("index_columns 的三列稀疏索引",
         "索引按相对偏移、相对时间和文件位置三列并行存储，用低位二分定位 batch 的起始 filepos",
         [("struct-layout", "relative_offset/time/position 三列的字段布局",
           "让读者看到三列等长并行，从而理解第 i 项同时描述偏移、时间与位置"),
          ("tree-ops", "offset_lower_bound 的下切路径",
           "让读者看到二分返回索引而非精确命中，从而理解找到的是候选 batch"),
          ("state-diff", "offset_time_index 偏移 2^31 前后",
           "让读者看到负时间差被平移，从而理解乱序时间戳也能编码")]),

        ("offset_to_filepos 的二分定位与小范围扫描",
         "先从 index_state 找最近采样点，再从该 filepos 扫到目标 offset，落在大 batch 内部则拒绝",
         [("trace-path", "目标 offset 从索引点到文件位置的轨迹",
           "让读者看到先查索引再顺序扫描，从而理解随机读不必从头解析整段"),
          ("flow-chart", "目标落在 batch 内部时抛异常的分支",
           "让读者看到 is_offset_in_batch 判定严格内部，从而理解只有 batch 边界可被定位"),
          ("array-segments", "batch 边界与 filepos 偏移的对齐",
           "让读者看到每个 batch 追加 size_bytes，从而理解扫描能累计出文件偏移")]),

        ("disk_log_impl 的 gc 与保留策略",
         " housekeeping 根据保留时间/大小选择可删段，先做本地 retention 判断再删除，云归档未完成时保留",
         [("flow-chart", "本地保留与云 GC 两条路径的分叉",
           "让读者看到 is_archival_active 参与判断，从而理解冷数据未上传不会被删"),
          ("step-machine", "gc→do_gc→remove_full_segments→元数据更新的推进",
           "让读者看到删除后更新首偏移，从而理解新消费者从更新后的位置开始"),
          ("state-diff", "gc 前后 segment_set 与首偏移的差异",
           "让读者看到最老段被移除，从而理解磁盘占用随保留策略下降")]),

        ("disk_log_impl 的 truncate 与前缀截断",
         "truncate 截断尾部到指定 offset，prefix_truncate 删除开头段并调整偏移翻译状态",
         [("state-diff", "尾部截断与前缀截断的段集合差异",
           "让读者看到两者分别改尾与改头，从而理解恢复场景用不同入口"),
          ("graph-relate", "disk_log_impl、offset_translator 与 segment_set 的关系",
           "让读者看到截断同步翻译状态，从而理解 Kafka 偏移不会错乱"),
          ("flow-chart", "offset 不在日志范围内时的分支",
           "让读者看到越界请求被拒绝，从而理解截断不会制造空洞")]),

        ("batch_cache 的 LRU 回收与连续覆盖判定",
         "批量缓存按 LRU 回收，读取时先查索引是否连续覆盖目标区间，不连续才回磁盘",
         [("collection-state", "缓存 range 与 LRU 链的当前快照",
           "让读者看到 range 带 offset 区间，从而理解覆盖判定能按区间合并"),
          ("step-machine", "查覆盖→命中复用→miss 读盘→插入的推进",
           "让读者看到 miss 才触发读盘，从而理解热点尾部被缓存消化"),
          ("flow-chart", "回收中命中读的冲突分支",
           "让读者看到 reclaim 与读并发协调，从而理解缓存不会返回半淘汰数据")]),

        ("offset_translator 的 raft 偏移到 Kafka 偏移翻译",
         "raft 日志里混有配置与控制批次，translator 记录被过滤批次的增量，把物理偏移映射到 Kafka 偏移",
         [("struct-layout", "filtered_types 与 checkpoint 状态的字段",
           "让读者看到过滤类型以 batch type 列表保存，从而理解哪些批次会造成偏移差"),
          ("step-machine", "process→累积 delta→maybe_checkpoint→prefix_truncate 的推进",
           "让读者看到 checkpoint 写 kvstore，从而理解重启不必重扫整段日志"),
          ("space-scale", "checkpoint 间隔与启动重扫量的关系",
           "让读者看到间隔越大重扫越多，从而理解检查点频率与启动延迟的权衡")]),
    ]),

    ("F raft 复制与共识", [
        ("replicate_batcher 的 item 缓存与合并 flush",
         "replicate 请求先缓存成 item，后台 flush 一次取出所有待写项合并成一批 append_entries，降低 RPC 次数",
         [("collection-state", "_item_cache 与 _flush_pending 的当前快照",
           "让读者看到多个 item 共享一次 flush，从而理解高吞吐时 RPC 不会随请求线性增长"),
          ("step-machine", "cache_and_wait_for_result→后台 flush→do_flush→set_value 的推进",
           "让读者看到 promise 在 flush 完成后兑现，从而理解调用方等到的是磁盘与复制结果"),
          ("timeline-gantt", "多个 replicate 请求合并为一次 flush 的时间轴",
           "让读者看到密集请求只触发一次 flush，从而理解批量化摊薄了 IO 成本")]),

        ("replicate_entries_stm 的本机追加与并行 RPC",
         "先把批次追加到 leader 本地日志，同时向 follower 并行发 append_entries，再等多数派回执",
         [("sequence-diagram", "leader append 与 follower RPC 的并行时序",
           "让读者看到两条路径并行，从而理解复制延迟由最慢的必要副本决定"),
          ("step-machine", "append_to_self→share_batches→dispatch_one→wait_for_majority 的推进",
           "让读者看到多数派等待是独立阶段，从而理解本地写成功不等于已提交"),
          ("flow-chart", "follower 落后时改走 recovery 的分支",
           "让读者看到 should_skip_follower_request 过滤，从而理解恢复与正常复制分工")]),

        ("replication_monitor 的多数派与提交等待",
         "monitor 按 append_result 的偏移判断复制进度，wait_until_majority_replicated 与 committed 分别服务不同一致性",
         [("state-diff", "majority replicated 与 committed 的偏移差异",
           "让读者看到两者门槛不同，从而理解已复制与已提交不是同一件事"),
          ("collection-state", "等待队列里按 offset 索引的 waiter 集合",
           "让读者看到 waiter 挂在偏移上，从而理解通知能精确唤醒对应请求"),
          ("flow-chart", "follower 回执触发 notify 的分支",
           "让读者看到 replicated 与 committed 分别广播，从而理解监听者只收到自己关心的事件")]),

        ("consensus::replicate 的一致性级别分派",
         "replicate 先校验任期与配置，再按 quorum_ack/leader_ack/no_ack 决定走复制等待还是直接返回",
         [("flow-chart", "三种 consistency_level 的分叉",
           "让读者看到 no_ack 跳过等待，从而理解吞吐提升伴随持久性下降"),
          ("step-machine", "校验任期→更新 max_offset→dispatch_replicate 的推进",
           "让读者看到任期校验在复制之前，从而理解旧 leader 不会继续写入"),
          ("struct-layout", "replicate_options 的 consistency 与 expected_term 字段",
           "让读者看到选项同时携带一致性与任期，从而理解一次请求能表达完整约束")]),

        ("vote_stm 的选举与自投票",
         "选举开始时先给自己投票，再并行向 voter 请求投票，收到多数派后切换任期并成为 leader",
         [("step-machine", "self_vote→dispatch_one→process_replies→成为 leader 的推进",
           "让读者看到自投先行，从而理解候选者自己也是多数派的一票"),
          ("matrix-grid", "voter 与 learner × 是否请求投票的矩阵",
           "让读者看到只有 voter 收到请求，从而理解 learner 不参与选主"),
          ("flow-chart", "任期落后时 fail_election 的分支",
           "让读者看到更高任期触发放弃，从而理解网络分区不会选出双主")]),

        ("recovery_stm 的 follower 追平与快照安装",
         "落后 follower 先尝试 append_entries 追平，差距过大时改走 install_snapshot，期间 leadership 变化会中止恢复",
         [("flow-chart", "追平与安装快照的选择分支",
           "让读者看到快照按需触发，从而理解小差距不会付出快照成本"),
          ("step-machine", "do_recover→dispatch→is_recovery_finished→退出的推进",
           "让读者看到完成时显式判定，从而理解恢复循环不会空转"),
          ("state-diff", "恢复前后 follower 的 match index 与日志末端",
           "让读者看到 match index 前移，从而理解 leader 能据此推进 commit")]),

        ("group_configuration 的 voter/learner 变更",
         "配置变更以配置批次复制，voter 有选举权而 learner 只接收日志，变更期间保证新旧配置交集不丢多数派",
         [("graph-relate", "group_configuration、configuration_manager 与 consensus 的指向",
           "让读者看到配置由 manager 持久化，从而理解重启后成员角色可恢复"),
          ("state-diff", "voter 与 learner 的投票权差异",
           "让读者看到 learner 不请求投票，从而理解扩容期间不会制造选举扰动"),
          ("step-machine", "add→复制配置→update_confirmed_term→生效的推进",
           "让读者看到配置确认后才生效，从而理解成员变更不会撕裂多数派")]),

        ("commit_index 与 last_visible_index 的推进",
         "多数派回执先更新 majority_replicated_index，再提升 commit_index 与消费者可见的 last_visible_index",
         [("step-machine", "回执→majority index→commit index→last visible 的推进",
           "让读者看到可见位置在 commit 之后，从而理解消费者看不到未提交事务"),
          ("state-diff", "commit 与 last visible 的差异场景",
           "让读者看到两者可短暂不同，从而理解事务挂起时的可见性边界"),
          ("sequence-diagram", "follower 回执到 fetch 可见的时序",
           "让读者看到可见性随 commit 推进，从而理解 acks=-1 与读取一致性一致")]),

        ("persisted_stm 的本地快照持久化",
         "状态机把已应用偏移与快照写入本地文件或 kvstore，恢复时先读快照再重放日志增量",
         [("struct-layout", "stm_snapshot_header 的 offset 与元数据字段",
           "让读者看到快照头带偏移，从而理解恢复能定位重放起点"),
          ("step-machine", "load_snapshot→重放→write_local_snapshot 的推进",
           "让读者看到快照写入在重放之后，从而理解快照不会领先日志状态"),
          ("flow-chart", "快照损坏时丢弃重建的分支",
           "让读者看到损坏快照被忽略，从而理解节点能从日志自愈")]),

        ("transfer_leadership 的主动切换与 stepdown",
         "主动转移先准备目标节点、广播 timeout_now，完成后当前 leader 以指定原因 stepdown",
         [("sequence-diagram", "准备→timeout_now→新 leader→stepdown 的时序",
           "让读者看到 stepdown 在切换之后，从而理解客户端能跟随新 leader"),
          ("state-diff", "切换前后 leader 与 term 的差异",
           "让读者看到 term 抬高，从而理解旧 leader 的请求会被拒绝"),
          ("flow-chart", "目标节点不可用时放弃转移的分支",
           "让读者看到准备失败直接返回，从而理解集群不会进入无主窗口")]),

        ("append_entries_buffer 的批量入队与结果传播",
         "follower 的 append_entries 请求先入队再批量 flush，结果按请求槽位传播回各自调用者",
         [("collection-state", "buffer 中待处理请求的当前快照",
           "让读者看到多个请求共享一次 flush，从而理解批量化降低磁盘写次数"),
          ("step-machine", "enqueue→flush→propagate_results 的推进",
           "让读者看到结果按槽位回传，从而理解并发请求不会拿到别人的回执"),
          ("flow-chart", "flush 失败时的错误传播分支",
           "让读者看到所有等待者都收到异常，从而理解失败不会悬挂请求")]),
    ]),

    ("G Seastar 调度与跨核", [
        ("seastar 调度组覆盖与跨核 invoke_on",
         "请求可按 api key 与 client id 覆盖调度组，分区操作通过 shard_table 定位后 invoke_on 到目标核",
         [("graph-relate", "connection_context、shard_table 与 partition_manager 的指向",
           "让读者看到定位与执行分两步，从而理解跨核移交由 shard 表而非连接决定"),
          ("sequence-diagram", "源核到目标核的 invoke_on 往返",
           "让读者看到结果回传源核，从而理解响应组装仍在连接所在核完成"),
          ("space-scale", "调度组与核数的分布",
           "让读者看到不同组共享同一组核，从而理解优先级靠调度而非物理隔离")]),

        ("ssx::thread_worker 的专用线程任务移交",
         "阻塞型工作通过 spsc 队列交给专用线程，完成后用 alien::run_on 把 promise 结果送回 reactor 核",
         [("sequence-diagram", "reactor 核到 worker 线程再回核的时序",
           "让读者看到结果经 alien::run_on 回填，从而理解 reactor 不会被阻塞 IO 卡住"),
          ("struct-layout", "task_base 与 stop_task 的虚接口布局",
           "让读者看到任务用虚函数统一处理，从而理解停止与工作共享一条队列"),
          ("flow-chart", "异常时 set_exception 的分支",
           "让读者看到异常同样回核，从而理解等待者不会永远挂起")]),

        ("work_queue 与 checkpoint_mutex 的协作",
         "工作队列按 sharded 方式在不同核上推进，检查点互斥锁保证状态落盘时不与并发修改交叉",
         [("collection-state", "工作队列中待处理条目的快照",
           "让读者看到队列按核分片，从而理解并发任务不需要全局锁"),
          ("step-machine", "入队→取锁→检查点→释放的推进",
           "让读者看到落盘在锁内完成，从而理解快照不会与状态修改交错"),
          ("timeline-gantt", "多个核检查点的时间轴",
           "让读者看到各核独立推进，从而理解全局检查点不是单点瓶颈")]),

        ("sharded_ptr 与 single_fiber_executor 的封装",
         "sharded_ptr 把每核一份的指针封装成统一句柄，single_fiber_executor 把任务收敛到单一纤程执行",
         [("layer-graph", "sharded 服务在每核的副本层次",
           "让读者看到每核持有独立实例，从而理解服务调用要 this_shard_id 定位"),
          ("state-diff", "普通执行器与单纤程执行器的并发差异",
           "让读者看到单纤程序列化执行，从而理解状态机无需细粒度锁"),
          ("flow-chart", "跨核调用时的句柄转换分支",
           "让读者看到句柄按核解引用，从而理解错误核访问会被发现")]),
    ]),

    ("H 压缩与日志压缩", [
        ("stream_compressor 的 zstd 异步流式压缩",
         "小数据走同步 compressor 分派，zstd 数据走异步流式压缩器，避免大块压缩阻塞 reactor",
         [("flow-chart", "zstd 与其他 codec 的分派",
           "让读者看到只有 zstd 走异步，从而理解其他 codec 保持同步路径简单"),
          ("sequence-diagram", "stream 压缩提交到归还的时序",
           "让读者看到异步压缩不占 reactor，从而理解大批量 produce 不会造成 latency 尖刺"),
          ("matrix-grid", "gzip/java_snappy/lz4/zstd × 同步/异步矩阵",
           "让读者看到 codec 与路径一一对应，从而理解升级 codec 只需改分派")]),

        ("produce 侧 broker 重压缩的 codec 选择",
         "topic 未设置 compression 时用集群默认，producer 策略保留客户端 codec，其余策略触发重压缩",
         [("flow-chart", "开关关闭、producer 与具体 codec 的分叉",
           "让读者看到开关关闭直接回 producer，从而理解升级期可以灰度关闭重压缩"),
          ("state-diff", "重压发生在校验之后、追加之前的位点",
           "让读者看到 recompress 夹在 validate_batch 与 partition_append 之间，从而理解写进 raft 的已是目标 codec 的批次"),
          ("trace-path", "客户端 codec 到 topic 策略的轨迹",
           "让读者看到策略来自 topic 配置，从而理解同一 topic 的落盘 codec 一致")]),

        ("key_offset_map 的 key→最新 offset 维护",
         "压缩器为每个 key 只保留最大 offset，简单实现存全 key，哈希实现把 key 映射成 sha256 以控制内存",
         [("struct-layout", "simple 与 hash 两种 map 的字段布局",
           "让读者看到 hash 版本固定容量，从而理解大 key 空间下内存可控"),
          ("step-machine", "put→比对 offset→覆盖→max_offset 的推进",
           "让读者看到只有更大 offset 才覆盖，从而理解旧值不会误胜出"),
          ("curve-plot", "key 数量与内存占用的曲线",
           "让读者看到 hash 版本占用先平台化，从而理解容量规划方式")]),

        ("两阶段日志压缩的 key reducer 与段重写",
         "第一段扫出每个 key 的最新 offset，第二段按 key offset map 与位图过滤重写段，保留仍为最新值的记录",
         [("step-machine", "扫描建 map→重写段→替换 segment_set 的推进",
           "让读者看到重写完成后才替换，从而理解压缩失败不会破坏原日志"),
          ("state-diff", "压缩前后同 key 记录的数量",
           "让读者看到只剩最新一条，从而理解压缩回收的是旧值空间"),
          ("graph-relate", "key_offset_map、compaction_key_reducer 与 copy_data_segment_reducer",
           "让读者看到两个 reducer 分工扫描与拷贝，从而理解压缩是两遍而非一遍")]),

        ("archiver 的分段上传与 manifest 同步",
         "ntp_archiver 先同步 manifest 得到已上传位点，再按段上传数据块与索引，最后提交新 manifest",
         [("sequence-diagram", "读 manifest→上传段→上传索引→提交新 manifest 的时序",
           "让读者看到 manifest 在最后提交，从而理解半上传不会变成可读状态"),
          ("flow-chart", "manifest 冲突时重新同步的分支",
           "让读者看到冲突触发 re-sync，从而理解并发归档不会覆盖彼此位点"),
          ("array-segments", "段、数据块与索引块的对应关系",
           "让读者看到每段有独立索引项，从而理解云端能按 offset 定位数据块")]),

        ("cloud_storage::remote 的对象存储读写",
         "remote 统一封装 manifest、segment、index 的上传下载，把对象存储错误映射成 download/upload result",
         [("arch-layers", "archiver、remote 与对象存储的层次",
           "让读者看到 archiver 不直接访问 SDK，从而理解介质替换不影响归档策略"),
          ("state-diff", "上传成功与失败时 result 的差异",
           "让读者看到失败结果带错误码，从而理解上层能区分限流与不可用"),
          ("flow-chart", "download_manifest 命中缓存与否的分支",
           "让读者看到未命中才走远端，从而理解热 manifest 不会反复拉取")]),

        ("retention 与云 GC 的协调",
         "本地保留与云归档保留分别计算，只有归档确认完成后才能回收本地段和云端过期对象",
         [("flow-chart", "本地 retention 与 apply_archive_retention 的分叉",
           "让读者看到两条路径分别计算，从而理解本地与云端策略可以不同"),
          ("timeline-gantt", "段上传、本地删除与云 GC 的时间轴",
           "让读者看到删除在上传之后，从而理解冷数据不会过早消失"),
          ("state-diff", "协调前后本地段与云端对象的集合",
           "让读者看到两边最终一致，从而理解恢复时能从云端补齐")]),
    ]),

    ("I 集群控制与事务", [
        ("rm_stm 的幂等 producer 状态机",
         "每个 producer id 的 epoch 与序号被记录，重复序号被去重，新 epoch 会 fence 旧生产者",
         [("state-diff", "合法序号与重复序号的处理差异",
           "让读者看到重复序号直接返回原结果，从而理解客户端重试不会重复追加"),
          ("step-machine", "检查 epoch→查序号→追加→更新状态的推进",
           "让读者看到状态更新在追加之后，从而理解失败追加不会推进序号"),
          ("flow-chart", "低 epoch 请求被拒绝的分支",
           "让读者看到 fence 判定先执行，从而理解新生产者不受旧重试干扰")]),

        ("topic_table 的分区元数据与跨核同步",
         "topic_table 维护 topic 到 partition 的元数据与版本，变更通过通知传播到各核的 shard_table",
         [("graph-relate", "topic_table、shard_table 与 partition_manager 的指向",
           "让读者看到三者共同描述分区位置，从而理解创建后各核能找到同一分区"),
          ("collection-state", "分区元数据版本在更新前后的快照",
           "让读者看到版本随变更递增，从而理解过期通知可被忽略"),
          ("flow-chart", "分区删除时的元数据清理分支",
           "让读者看到清理覆盖各核，从而理解删 topic 不会留下幽灵分区")]),

        ("controller_backend 的分区创建与回收",
         "控制器后端按 delta 在水晶日志上创建、移动或删除分区，失败时重试并保持幂等",
         [("step-machine", "接收 delta→校验→创建/删除→确认的推进",
           "让读者看到确认在最后，从而理解失败 delta 会被重放"),
          ("state-diff", "创建前后 partition_manager 的分区集合",
           "让读者看到分区只在成功后出现，从而理解客户端不会看到半成品"),
          ("timeline-gantt", "多个 delta 在同一分区上的顺序",
           "让读者看到 delta 串行化，从而理解创建与删除不会交错")]),

        ("partition_balancer_planner 的副本重排",
         "规划器根据磁盘容量与副本分布选出要移动的分区，生成重分配计划交给 controller 执行",
         [("matrix-grid", "节点 × 分区副本数的分布矩阵",
           "让读者看到热点节点副本数偏高，从而理解移动目标是降低最大负载"),
          ("curve-plot", "磁盘使用率与候选分区数的关系",
           "让读者看到越高使用率候选越多，从而理解阈值触发再平衡"),
          ("flow-chart", "没有可行移动时放弃的分支",
           "让读者看到无解就返回，从而理解规划器不会制造更差布局")]),

        ("members_backend 的节点加入与下线",
         "成员变更走 controller 日志，加入时分配节点 id 并同步元数据，下线时迁移其上的副本",
         [("sequence-diagram", "加入请求到元数据同步的时序",
           "让读者看到节点 id 在 controller 中分配，从而理解集群重启后身份稳定"),
          ("step-machine", "标记下线→迁移副本→移除成员的推进",
           "让读者看到移除在迁移之后，从而理解下线节点的数据不丢"),
          ("flow-chart", "仍有副本未迁移时的等待分支",
           "让读者看到等待完成才继续，从而理解下线操作是安全的")]),

        ("id_allocator_stm 与事务 id 分配",
         "事务 id 通过持久化状态机分配，避免节点重启后 id 回退造成事务冲突",
         [("step-machine", "申请→持久化范围→发放→耗尽的推进",
           "让读者看到先持久化再发放，从而理解重启后不会重复发号"),
          ("struct-layout", "id 范围在状态机快照中的字段",
           "让读者看到上下界一起存，从而理解恢复时能继续分配"),
          ("flow-chart", "范围耗尽时重新申请的分支",
           "让读者看到耗尽触发新范围，从而理解长跑集群不会耗尽 id")]),
    ]),
]


def totals():
    pages = len([1 for _, items in GROUPS for _ in items])
    deep = len(DEEP)
    std = pages - deep
    figs = sum(len(figs) for _, items in GROUPS for _, _, figs in items)
    return {
        "pages": pages,
        "deep": deep,
        "std": std,
        "figs": figs,
        "words": deep * 6800 + std * 4500,
    }


if __name__ == "__main__":
    print(totals())


# —— 追加的特性组：元数据请求、认证、读取细节与恢复（均实读源码确认）——
GROUPS += [
    ("J 元数据请求与认证", [
        ("api_versions 的协商门禁",
         "客户端先问 broker 支持哪些 api key 与版本，服务端按 handler 表给出可用区间，老客户端据此降级请求格式",
         [("sequence-diagram", "api_versions_request 到响应的往返",
           "让读者看到协商发生在其他请求之前，从而理解客户端能据版本裁剪字段"),
          ("matrix-grid", "api key × 支持版本区间的对照格",
           "让读者看到每个 key 对应一段版本范围，从而理解未知 key 不会被误报为可用"),
          ("flow-chart", "版本越界时拒绝请求的分支",
           "让读者看到越界直接回 unsupported，从而理解旧客户端不会静默发送畸形报文")]),

        ("SASL 握手与认证的状态推进",
         "sasl_handshake 选定机制后 sasl_authenticate 逐轮推进服务端状态，认证完成才允许其他 kafka api",
         [("step-machine", "handshake→authenticate→completed 的推进",
           "让读者看到状态逐轮推进，从而理解多轮机制不会把中间报文当成普通请求"),
          ("state-diff", "认证前后连接可用 api 的差异",
           "让读者看到未认证只允许 SASL，从而理解 ACL 判定在认证之后才有意义"),
          ("flow-chart", "认证失败时关闭连接的分支",
           "让读者看到失败直接拒绝，从而理解坏凭据不会留下半认证会话")]),

        ("create_topics 的分区配置校验",
         "创建 topic 时先校验分区数、副本因子与 topic 属性，合法请求才写入 controller 日志并等待分区上线",
         [("step-machine", "校验→写 controller→等待分区创建的推进",
           "让读者看到校验在写日志之前，从而理解坏配置不会进入元数据"),
          ("flow-chart", "topic 已存在或副本不足的分叉",
           "让读者看到两类错误分别返回，从而理解调用方能区分冲突与资源不足"),
          ("matrix-grid", "副本因子 × 可用节点的对照格",
           "让读者看到副本数超过节点数会被拒绝，从而理解布局不会制造不可达副本")]),

        ("metadata 请求的分区与 leader 填充",
         "metadata_handler 按 topic 名查 topic_table，把分区 leader、epoch 与高水位等三个水印填进响应，缺失分区单独报错",
         [("step-machine", "查表→找 leader→填充响应→标记错误的推进",
           "让读者看到 leader 信息来自 metadata_cache，从而理解客户端拿到的是当前可见拓扑"),
          ("collection-state", "响应中分区条目的当前快照",
           "让读者看到成功与失败条目并存，从而理解一个坏分区不影响其他分区发现"),
          ("graph-relate", "metadata_cache、topic_table 与 partition_leaders_table 的指向",
           "让读者看到三张表合成响应，从而理解 leader 变更只需更新其中一张")]),

        ("consumer_group_heartbeat 的存活上报",
         "消费者用 heartbeat 声明自己还活着，服务端按 group_manager 路由到对应协调器分区，过期则触发 rebalance",
         [("sequence-diagram", "心跳请求到协调器分区的往返",
           "让读者看到请求先按 group id 定位分区，从而理解不同组互不干扰"),
          ("timeline-gantt", "心跳间隔与 session timeout 的时间轴",
           "让读者看到心跳重置过期计时器，从而理解短暂 GC 停顿不会误踢成员"),
          ("flow-chart", "组正在 rebalance 时拒绝心跳的分支",
           "让读者看到 rebalance 期间返回 rebalance_in_progress，从而理解客户端会重新 join")]),
    ]),

    ("K 读取细节与恢复", [
        ("offset_for_leader_epoch 的纪元定位",
         "客户端指定 leader epoch 查询起始偏移，服务端从 raft 日志里找到该 term 的首个可用偏移",
         [("tree-ops", "按 term 在日志段中下切的定位路径",
           "让读者看到 epoch 映射到 term，从而理解旧 leader 的偏移不会被错用"),
          ("state-diff", "当前 epoch 与历史 epoch 的返回差异",
           "让读者看到历史 epoch 落到更早偏移，从而理解消费者能回放旧数据"),
          ("flow-chart", "epoch 不存在时的错误分支",
           "让读者看到越界 epoch 被拒绝，从而理解调用方需要重新查 metadata")]),

        ("delete_records 的前缀删除",
         "管理请求按 offset 删除日志前缀，执行前检查是否允许删除并同步更新起始偏移与偏移翻译状态",
         [("step-machine", "校验→prefix_truncate→更新 start offset 的推进",
           "让读者看到翻译状态同步更新，从而理解 Kafka 偏移不会因物理删除而错乱"),
          ("state-diff", "删除前后 segment_set 与首偏移",
           "让读者看到最老段被移除，从而理解新消费者从新首偏移开始"),
          ("flow-chart", "offset 越界时拒绝删除的分支",
           "让读者看到越界直接失败，从而理解删除不会制造日志空洞")]),

        ("batch_reader 的批次解码与压缩适配",
         "网络上的 record batch 经 kafka_batch_adapter 转成模型批次，按 attrs 里的 codec 解压后交给校验或读取逻辑",
         [("struct-layout", "record_batch_header 的 attrs 与 checksum 字段",
           "让读者看到 codec 存在 attrs 中，从而理解解压前无需读完整 payload"),
          ("flow-chart", "校验和不匹配时拒绝批次的分支",
           "让读者看到坏批次在解码阶段被拒绝，从而理解错误数据不会进入 raft"),
          ("trace-path", "一条网络 batch 到模型 batch 的轨迹",
           "让读者看到 adapter 同时保留原始字节，从而理解重压缩能复用已解压内容")]),

        ("readers_cache 的段读取器复用",
         "段读取器按 generation 缓存在核心本地，重复打开同一段时复用句柄，段被替换时按代际失效",
         [("collection-state", "readers_cache 中 generation 到 reader 的快照",
           "让读者看到缓存按代际索引，从而理解旧段关闭后不会误用其 reader"),
          ("step-machine", "查缓存→命中复用→miss 新建→关闭时失效的推进",
           "让读者看到失效与段生命周期绑定，从而理解文件删除不会留下打开句柄"),
          ("flow-chart", "generation 冲突时的重建分支",
           "让读者看到冲突触发新 reader，从而理解段重写后读取看到的是新内容")]),

        ("compaction_controller 的调度触发",
         "压缩控制器按脏数据量与最小压缩间隔决定何时触发日志压缩，避免频繁重写同一批段",
         [("curve-plot", "脏数据比例与压缩触发频率的关系",
           "让读者看到比例越高触发越频繁，从而理解回收收益与 IO 成本互相让步"),
          ("step-machine", "统计脏字节→检查间隔→提交压缩任务的推进",
           "让读者看到间隔检查在提交前，从而理解抖动不会引发压缩风暴"),
          ("flow-chart", "已有压缩在运行时跳过的分支",
           "让读者看到并发压缩被抑制，从而理解两段压缩不会互相覆盖")]),
    ]),
]


# —— 第二批：消费者组元数据/事务、存储抗损坏与集群运维（实读源码）——
GROUPS += [
    ("L 消费者组元数据与事务", [
        ("offset_commit 的元数据落盘",
         "消费者提交偏移时按 topic-partition 写入 offset_metadata_value，带 leader epoch 与提交时间戳，组日志回放时按此重建",
         [("struct-layout", "offset_metadata_value 的 epoch 与 timestamp 字段",
           "让读者看到偏移记录带 leader epoch，从而理解过期 epoch 的提交能被识别"),
          ("step-machine", "校验→写组日志→更新 group_stm→响应 commit 的推进",
           "让读者看到状态更新在日志写入后，从而理解提交失败不会推进可见偏移"),
          ("flow-chart", "epoch 不匹配时拒绝提交的分支",
           "让读者看到旧 epoch 被拒绝，从而理解僵尸消费者不会覆盖新提交")]),

        ("offset_writer 的批量偏移写入",
         "offset_writer 把多个 topic-partition 的提交合并成一条组日志记录，减少组协调器日志的写入次数",
         [("collection-state", "待提交偏移集合的当前快照",
           "让读者看到多个分区合成一条记录，从而理解高频提交不会打爆组日志"),
          ("step-machine", "收集→合并→追加组日志→回调的推进",
           "让读者看到回调在追加后，从而理解客户端 ack 代表偏移已落盘"),
          ("flow-chart", "合并失败时逐条重试的分支",
           "让读者看到失败回退到单条写，从而理解部分分区提交仍能成功")]),

        ("group_tx_tracker_stm 的事务组状态",
         "事务性消费者组把每个 producer 的 fence 批类型、起始偏移与超时记入 producer_tx_state，按组聚合 begin_offsets，供 fetch 侧判定哪些区间被中止",
         [("state-diff", "事务提交前后可见偏移的差异",
           "让读者看到提交前偏移只在事务区，从而理解回滚不会泄漏未确认消费"),
          ("graph-relate", "group_tx_tracker_stm、group_stm 与 rm_stm 的指向",
           "让读者看到 tracker 作为 persisted_stm 独立持久化，从而理解事务区间查询不依赖组状态重建"),
          ("step-machine", "maybe_add_tx_begin→gc_expired_tx_fence_transactions→aborted_tx_ranges 的推进",
           "让读者看到过期 fence 先被回收，从而理解查询不会返回已经无效的中止区间")]),

        ("describe_groups 的状态与成员汇总",
         "管理命令读取组状态、成员列表与提交偏移，按需从各核聚合 lag 指标而不阻塞组协调器",
         [("matrix-grid", "group id × state、members、lag 的汇总格",
           "让读者看到多个维度来自不同来源，从而理解管理视图是聚合而非单点状态"),
          ("sequence-diagram", "describe 请求到各核聚合的时序",
           "让读者看到聚合跨核完成，从而理解管理命令不会卡住某一个 shard"),
          ("flow-chart", "组不存在时返回 group_id_not_found 的分支",
           "让读者看到缺失组单独返回，从而理解批量查询不会整体失败")]),
    ]),

    ("M 存储抗损坏与后台任务", [
        ("file_sanitizer 的文件完整性检查",
         "file_io_sanitizer 包装底层文件句柄，按 failable_op_type 对 write/falloc/truncate/flush/close 注入故障或延迟，用于验证坏文件场景下的恢复路径",
         [("flow-chart", "failable_op_type × failure_probability/delay 的矩阵",
           "让读者看到每个操作可独立配置失败与延迟概率，从而理解能精确复现某一步的 IO 故障"),
          ("step-machine", "包装句柄→按路径哈希取种子→注入失败→记录 backtrace 的推进",
           "让读者看到种子结合路径哈希，从而理解不同段文件的故障序列互不相关"),
          ("struct-layout", "sanitize_only 与 finjection_cfg 的分叉",
           "让读者看到只清理模式下不注入，从而理解线上演练与调试模式可分开")]),

        ("segment_deduplication_utils 的重复批过滤",
         "deduplicate_segment 按 key_offset_map 重写段，只保留每个 key 的最新值，压缩索引缺失或损坏时先 build_offset_map 重建",
         [("collection-state", "已见 batch identity 的集合快照",
           "让读者看到 map 从最新段往最老段构建，从而理解后写的值胜出"),
          ("step-machine", "build_offset_map_for_segment→deduplicate_segment→生成 index_state 的推进",
           "让读者看到重写返回新的 index_state，从而理解读取索引与段内容一致更新"),
          ("state-diff", "去重前后段内 batch 序列的差异",
           "让读者看到缺失索引触发重建，从而理解段被部分截断后仍能压缩")]),

        ("backlog_controller 的积压背压",
         "后台控制器用 PID 公式把积压量转换成 seastar CPU/IO shares，min_shares 与 max_shares 限制调节范围，避免压缩与回收任务抢占在线流量",
         [("curve-plot", "积压字节与写入许可的关系",
           "让读者看到 P/I/D 三项共同决定输出，从而理解控制不会因瞬时抖动剧烈震荡"),
          ("step-machine", "统计积压→计算许可→应用节流的推进",
           "让读者看到输出被 min/max 限幅，从而理解后台任务不会被完全饿死或无限放大"),
          ("flow-chart", "积压回落时恢复准入的分支",
           "让读者看到未到间隔只等待，从而理解控制回路不会过度采样")]),

        ("compacted_index_writer 的压缩索引落盘",
         "压缩过程中把每个 key 的哈希与偏移增量写成独立索引文件，重放时按稀疏条目定位原记录",
         [("struct-layout", "compacted index entry 的 key prefix、offset delta 与 bitflags",
           "让读者看到 key 只存前缀与哈希，从而理解索引体积与 key 长度无关"),
          ("step-machine", "追加 entry→刷盘→生成 footer→提交文件的推进",
           "让读者看到 footer 最后写，从而理解半写索引不会被误认为完整"),
          ("trace-path", "一条记录从压缩索引到段位置的轨迹",
           "让读者看到索引只给候选位置，从而理解读取仍需校验 key")]),
    ]),

    ("N 集群运维与恢复", [
        ("cluster_recovery_manager 的分区恢复编排",
         "当节点丢失多个副本时，恢复管理器按分区重要性排序并并行调度副本重建，避免一次性打满网络",
         [("timeline-gantt", "多个分区恢复任务的时间轴",
           "让读者看到任务分批推进，从而理解恢复带宽被限制在可控范围"),
          ("step-machine", "检测丢失→排序→创建副本→确认的推进",
           "让读者看到排序先于创建，从而理解关键分区优先恢复"),
          ("flow-chart", "恢复失败时重试的分支",
           "让读者看到失败任务重新入队，从而理解临时故障不会永久丢失副本")]),

        ("data_migration_backend 的数据迁移",
         "跨节点迁移分区时后端按批次复制数据并持续追平增量，最后切换 raft 配置完成归属转移",
         [("sequence-diagram", "源节点到目标节点的复制时序",
           "让读者看到增量在切换前追平，从而理解切换窗口内不丢写入"),
          ("state-diff", "切换前后 raft 配置与 shard 归属",
           "让读者看到配置随迁移更新，从而理解客户端查找会指向新节点"),
          ("flow-chart", "追不上增量时放弃切换的分支",
           "让读者看到落后时继续复制，从而理解强切不会造成数据缺口")]),

        ("feature_manager 的版本特性门控",
         "集群用 feature_barrier 等待所有节点就绪后一次性启用新特性，避免混合版本节点行为不一致",
         [("step-machine", "声明支持→等待 barrier→激活→持久化的推进",
           "让读者看到激活在 barrier 之后，从而理解半升级集群不会提前用新格式"),
          ("matrix-grid", "节点版本 × 特性可用性的矩阵",
           "让读者看到任一节点落后就阻塞，从而理解升级顺序被显式约束"),
          ("flow-chart", "节点掉线时 barrier 超时的分支",
           "让读者看到超时保持未激活，从而理解特性不会在不确定状态下启用")]),

        ("drain_manager 的节点排空",
         "下线前排空管理器把分区逐步迁走，只有所有副本离开后才允许节点停止服务",
         [("step-machine", "标记 drain→迁移副本→检查完成→允许停止的推进",
           "让读者看到检查在最后，从而理解排空未完成不会误判可下线"),
          ("collection-state", "待迁移分区集合的当前快照",
           "让读者看到集合随迁移缩小，从而理解进度可观测"),
          ("flow-chart", "仍有副本时继续等待的分支",
           "让读者看到等待而非跳过，从而理解下线不丢副本")]),

        ("self_test_backend 的磁盘自检",
         "运维可触发磁盘读写自检，后端按配置生成负载并汇总延迟与错误，用于上线前验证硬件",
         [("curve-plot", "负载强度与延迟分布的关系",
           "让读者看到强度升高延迟上升，从而理解自检结果要按负载解读"),
          ("step-machine", "启动→采集→汇总→报告结果的推进",
           "让读者看到结果在采集后汇总，从而理解中途失败也有部分报告"),
          ("flow-chart", "检测到错误时中止自检的分支",
           "让读者看到错误立即上报，从而理解坏盘不会被标为通过")]),
    ]),
]


# —— 第三批：认证配额、主题校验、云主题与可观测性（实读源码）——
GROUPS += [
    ("O 认证、配额与主题校验", [
        ("ACL 与 SASL 认证后的授权判定",
         "请求在认证后按 resource 与 operation 查 ACL，superuser 直通，拒绝时在 handler 之前就返回错误",
         [("graph-relate", "sasl_server、authorizer 与 request_context 的指向",
           "让读者看到认证与授权分两步，从而理解未认证连接不会误用 ACL 结果"),
          ("flow-chart", "superuser 与普通用户的授权分叉",
           "让读者看到 superuser 跳过查表，从而理解运维账号不依赖 ACL 配置"),
          ("matrix-grid", "resource × operation × 允许与否的矩阵",
           "让读者看到权限按资源和操作二维判定，从而理解 topic 读权限不等于写权限")]),

        ("client_quota 的吞吐配额计算",
         "客户端按 client_id 与 producer/consumer 类型累计配额用量，超限请求被延迟而不是直接拒绝",
         [("curve-plot", "用量与追加延迟的关系",
           "让读者看到越接近上限延迟越大，从而理解配额以排队方式削峰"),
          ("step-machine", "归类→累计→算延迟→应用的推进",
           "让读者看到延迟在响应前计算，从而理解客户端能主动降速"),
          ("collection-state", "各 client id 的配额计数器快照",
           "让读者看到按 client id 分桶，从而理解一个租户不会影响另一个")]),

        ("topic_validators 的配置合法性检查",
         "topic 创建与修改前集中校验副本数、清理策略、压缩类型等属性，把错误挡在写 controller 日志之前",
         [("flow-chart", "非法属性组合被拒绝的分支",
           "让读者看到校验先于元数据写入，从而理解坏配置不会进入 topic_table"),
          ("matrix-grid", "cleanup.policy × compression.type 的兼容矩阵",
           "让读者看到某些组合非法，从而理解属性不是任意拼装"),
          ("step-machine", "解析属性→逐项校验→返回结果→写日志的推进",
           "让读者看到所有校验通过才写，从而理解配置变更要么全成要么全败")]),

        ("offset_metadata 的 epoch 与提交时间戳",
         "组偏移记录同时保存 leader epoch 与提交时间戳，恢复时据此过滤过期提交并按时间排序",
         [("struct-layout", "offset_metadata_value 的字段布局",
           "让读者看到 epoch 与时间戳同存，从而理解一条记录能表达新鲜度与来源"),
          ("state-diff", "新 epoch 覆盖旧 epoch 的记录差异",
           "让读者看到低 epoch 提交被忽略，从而理解脑裂期提交不会回退消费位置"),
          ("flow-chart", "时间戳非法时跳过记录的分支",
           "让读者看到坏记录被跳过，从而理解恢复不被单条脏数据卡死")]),

        ("producer_state_manager 的幂等状态回收",
         "producer 状态在空闲超时后回收，回收前先确认没有未完成事务，避免误删仍在使用的 epoch",
         [("step-machine", "查空闲→检查事务→回收→释放内存的推进",
           "让读者看到事务检查在回收前，从而理解活跃生产者不会被误清"),
          ("collection-state", "producer id 到状态的当前映射",
           "让读者看到状态带最后使用时间，从而理解回收能按时间排序"),
          ("flow-chart", "事务进行中跳过回收的分支",
           "让读者看到跳过而非强删，从而理解事务提交不会因回收失败")]),
    ]),

    ("P 云主题与分层数据", [
        ("cloud_topics 的读写分层",
         "热数据在本地日志段，冷数据按段上传到对象存储，读取时按 manifest 决定本地读还是远端读",
         [("arch-layers", "本地日志、manifest 与对象存储的分层",
           "让读者看到 manifest 是分层边界，从而理解远端读不必扫本地目录"),
          ("trace-path", "一条 offset 从本地未命中到远端命中的轨迹",
           "让读者看到未命中才走远端，从而理解热数据读不被网络拖慢"),
          ("state-diff", "上传前后本地段与云端段的关系",
           "让读者看到同一逻辑 offset 对应两份位置，从而理解回收本地不影响读取")]),

        ("shadow_link 的元数据转换",
         "跨集群影子链接把远端 topic 与分区元数据转换成内部表示，供本地消费者按只读方式订阅",
         [("graph-relate", "远端集群、shadow_link 与本地 topic_table 的指向",
           "让读者看到转换层隔离远端差异，从而理解本地存储不依赖远端版本"),
          ("step-machine", "拉取远端→转换→注册本地元数据→刷新的推进",
           "让读者看到注册在转换后，从而理解坏元数据不会污染本地表"),
          ("flow-chart", "远端不可达时保留旧元数据的分支",
           "让读者看到旧数据保留，从而理解网络抖动不会让订阅消失")]),

        ("datalake 用量统计的节流",
         "湖格式导出的用量按 producer 汇总，超出阈值时对导出请求追加延迟，避免统计任务挤占在线流量",
         [("curve-plot", "导出量与追加延迟的关系",
           "让读者看到高导出量延迟上升，从而理解在线写入优先"),
          ("collection-state", "按 producer 汇总的用量快照",
           "让读者看到统计按 id 分桶，从而理解单租户不会拖垮全集群"),
          ("flow-chart", "超限时延迟而非拒绝的分支",
           "让读者看到请求最终仍执行，从而理解导出任务不会永久失败")]),

        ("usage_manager 的指标聚合",
         "用量数据先按核心本地累加，再周期性汇总到全局视图，避免每个请求都跨核同步",
         [("layer-graph", "核心本地计数与全局汇总的层次",
           "让读者看到两层分别服务实时与统计，从而理解聚合不阻塞请求"),
          ("timeline-gantt", "多个核汇总周期的时间轴",
           "让读者看到汇总周期错开，从而理解全局聚合不是单点尖峰"),
          ("flow-chart", "汇总失败时保留本地计数的分支",
           "让读者看到本地计数不清零，从而理解失败不会丢统计")]),
    ]),

    ("Q 可观测性与请求细节", [
        ("kafka_probe 的请求指标采集",
         "每个 api key 的 handler 独立记录字节数、耗时与错误数，连接属性另记 client id 与 api 版本分布",
         [("matrix-grid", "api key × 字节、耗时、错误数的指标格",
           "让读者看到指标按 key 分列，从而理解定位热点请求不必全量采样"),
          ("step-machine", "记录开始→更新计数→结束测量的推进",
           "让读者看到测量成对出现，从而理解异常路径也计入耗时"),
          ("graph-relate", "handler_probe、kafka_probe 与 connection_context 的指向",
           "让读者看到两类指标来源不同，从而理解请求级与连接级视角互补")]),

        ("queue_depth_monitor 的并发深度限制",
         "qdc_monitor 用指数移动平均跟踪请求延迟，按时间窗把采样喂给 queue_depth_control 动态更新 depth，延迟升高时收窄并发窗口",
         [("curve-plot", "队列深度与拒绝率的关系",
           "让读者看到延迟上升时深度下降，从而理解背压在排队前就开始生效"),
          ("step-machine", "采样 ema→qdc.update→读取 depth 的推进",
           "让读者看到 depth 由 update 计算，从而理解监控不是静态阈值"),
          ("collection-state", "当前队列深度与上限的快照",
           "让读者看到深度是实时值，从而理解监控能反映瞬时压力")]),

        ("fetch_metadata_cache 的分区元数据缓存",
         "fetch 路径按 ktp 缓存 start_offset、高水位、last_stable_offset 与每批平均字节，定时 evict，减少重复 fetch 的元数据查询",
         [("collection-state", "partition_metadata 的 start_offset、hw、lso 字段",
           "让读者看到字段来自真实水位，从而理解缓存服务于 fetch 而不是选主"),
          ("state-diff", "缓存中 ktp 到 partition_metadata 的快照",
           "让读者看到按 ktp_with_hash 索引，从而理解同分区的并发 fetch 共享同一项"),
          ("flow-chart", "get 未命中时回源查表的分支",
           "让读者看到未命中返回 nullopt，从而理解调用方知道何时需要重新填充")]),

        ("log_eviction_stm 的日志驱逐状态",
         "按保留策略驱逐日志前缀时，状态机把已驱逐偏移持久化，重启后从该位置继续而不是重新扫描全日志",
         [("step-machine", "检查策略→推进偏移→持久化→回收段的推进",
           "让读者看到持久化先于物理回收，从而理解崩溃后不会重复回收"),
          ("struct-layout", "驱逐状态中的 last_applied 与 offset 字段",
           "让读者看到两个偏移分工，从而理解状态机与日志位置保持一致"),
          ("flow-chart", "偏移回退时拒绝更新的分支",
           "让读者看到回退被拒绝，从而理解乱序事件不会破坏单调性")]),
    ]),
]

