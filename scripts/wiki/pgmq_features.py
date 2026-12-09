# -*- coding: utf-8 -*-
"""pgmq 的特性清单与图规划（wiki v2）。

**这份文件与 aerospike_features.py / pgvector_features.py 同构，但条目零复用**：
可迁移的只有三条颗粒度判据与 17 类骨架。pgmq 不是独立队列服务、不是 LSM
存储引擎、也不是通用消息代理，而是「把队列做成 Postgres 表 + SQL 函数」的
扩展：每个队列是一张队列表 q_<name> 加一张归档表 a_<name>，消息体是 JSONB，
可见性靠 vt 时间戳，读用 SELECT ... FOR UPDATE SKIP LOCKED 拿并发租约，
ack 就是 delete/archive，分区靠 pg_partman，新版本还加了 headers 上的 FIFO
分组、topic 路由与插入通知。卡点集中在队列表字段布局、vt 租约的状态跃迁、
分组读取的排序/加锁顺序、分区归档的表改造，以及 Rust 多后端客户端的抽象。

源码锚点（实测自 D:\\opensource-repos\\extension\\pgmq）：
  pgmq-extension/sql/pgmq.sql              2,354 行 —— 全部 SQL API 与表定义
  pgmq-extension/sql/pgmq--1.13.0--1.13.1.sql 2,231 行 —— 历史升级脚本（含 FIFO 演进）
  pgmq-extension/sql/pgmq--1.9.0--1.10.0.sql    568 行 —— 历史升级脚本
  pgmq-rs/src/queue/mod.rs                 1,235 行 —— Queue trait 完整方法签名
  pgmq-rs/src/pg_ext/mod.rs                1,399 行 —— PGMQueueExt 具体实现
  pgmq-rs/src/queue/diesel/query.rs        1,026 行 —— diesel 后端 SQL
  pgmq-rs/src/queue/macros.rs                733 行 —— impl_queue 宏展开
  pgmq-rs/src/queue/sqlx/mod.rs              672 行 —— sqlx 后端实现
  pgmq-rs/src/queue/sql.rs                   125 行 —— 共享 SQL 常量
  pgmq-rs/src/types/mod.rs                   152 行 —— Message/元数据/指标结构
  pgmq-rs/src/types/duration.rs              270 行 —— Duration<U> 单位换算
  pgmq-rs/src/types/queue_name.rs            187 行 —— QueueName 校验
  pgmq-rs/src/install/mod.rs                 114 行 —— 迁移安装状态机
  pgmq-rs/src/install/script.rs              187 行 —— 脚本名解析与 Ord
  pgmq-rs/src/install/version.rs             230 行 —— 版本号 Ord 实现
  pgmq-rs/src/install/applied.rs              72 行 —— __pgmq_migrations 表
  pgmq-rs/src/util.rs                        125 行 —— 连接池、advisory lock、序列化
  全仓实测 9,999 行 / 33 源文件（repo_scale.py --show pgmq），T0-微档。

**与同域前序项目的对照**：
  - pg / postgres 内核不是这里的模型：pgmq 是扩展，不实现 HeapTuple / VACUUM /
    MVCC / pd_lower；它只是调用 pg_advisory_xact_lock、to_regclass、reltuples。
    metrics 真的读 pg_class.reltuples 用于估算 default partition 大小，这是源码
    事实，不是把内核机制串进来。
  - rabbitmq / pulsar 的 exchange / quorum queue / managed ledger / broker /
    bookkeeper 一个都不用。pgmq 的 topic 是 topic_bindings 表的 pattern 到
    compiled_regex 的匹配，不是 broker 侧交换机；routing_key 是纯 SQL 字符串
    校验，不是 AMQP 的 routing key。清单里禁这些词是防串，不是否认相似概念。
  - aerospike 的分区 / 复制 / fabric / XDR 也不是这里的模型：pgmq 的分区是
    pg_partman 管的表分区，没有副本、没有心跳、没有跨节点一致性协议。
  - 可复用的只有图的形状：aerospike 的 as_partition 数组 ≈ 这里 q/a 两张表的
    分区布局（struct-layout）；postgres 的 WAL ≈ 这里 unlogged 表的取舍
    （matrix-grid）；leveldb 的写缓冲 ≈ 这里 send_batch 的 unnest 批量入队
    （array-segments）。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字，不看挂几张图。
"""
# 深页白名单：跨多文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "队列表与归档表的字段布局",
    "create 系列：建表、索引与元数据的幂等落点",
    "read 的 SKIP LOCKED 租约与并发读取",
    "read_grouped：分组内 FIFO 的排序与加锁",
    "read_grouped_rr：分层轮询的组优先级",
    "send_topic 与路由键到编译正则的匹配",
    "分区队列的 pg_partman 接入与 search_path 恢复",
    "归档表改造为分区表的 rename/LIKE 路径",
    "Rust Queue trait 与 impl_queue 宏的抽象",
    "Duration<U> 单位换算与参数类型收敛",
    "安装的 advisory lock 与 __pgmq_migrations 状态机",
    "插入通知的触发器与节流状态",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 队列表与元数据模型", [
        ("队列表与归档表的字段布局",
         "开发者用 SQL 建一个队列就得到一张 q_<name> 表和一张 a_<name> 表；消息体、可见性和读取次数都在同一行里",
         [("struct-layout", "队列表 msg_id 到 headers 的列顺序",
           "让读者看到 msg_id 是 GENERATED ALWAYS AS IDENTITY、vt 非空而 last_read_at 可空、message 与 headers 都是 JSONB，从而理解一行里既有负载又有租约状态"),
          ("state-diff", "归档表比队列表多出的 archived_at 列",
           "让读者看到 a_<name> 保留同样七列再加 archived_at 时间戳，从而理解归档不是复制负载而是给保留期加一个时间锚"),
          ("graph-relate", "meta 表、队列表、归档表与序列的拥有关系",
           "让读者看到 meta 只记名字与 is_partitioned/is_unlogged、序列挂在队列表 msg_id 上，从而理解列队清单和消息 id 分配为什么分开"),
          ("matrix-grid", "is_partitioned × is_unlogged 的四种队列形态",
           "让读者看到普通表、unlogged 表、分区表与两者叠加的组合，从而理解建队时这两个布尔位决定的是不同权衡")]),

        ("message_record 与 JSONB 消息信封",
         "应用可以把任意 JSONB 放进 message，同时用 headers 携带分组键或其他元数据；读出来的是一个带读取次数的信封",
         [("struct-layout", "message_record 七字段的返回顺序",
           "让读者看到 msg_id/read_ct/enqueued_at/last_read_at/vt/message/headers 按固定顺序声明，从而理解 Rust Diesel 客户端为什么把这个顺序当契约"),
          ("array-segments", "一条消息里 load 与 metadata 的分段",
           "让读者看到 vt/read_ct 是标量而 message/headers 是 JSONB 段，从而理解更新租约时不必重写消息负载"),
          ("graph-relate", "headers->>'x-pgmq-group' 到 FIFO 分组的指向",
           "让读者看到分组键从 headers 里取而不是独立列，从而理解老队列不需要改表结构就能启用分组读")]),

        ("队列名校验与 format_table_name 的注入防线",
         "运维给队列起名时既不能太长也不能带分号；所有动态 SQL 的表名都先经过统一格式化",
         [("flow-chart", "format_table_name 对 $, ;, --, ' 的拒绝分支",
           "让读者看到正则命中就直接 RAISE EXCEPTION、否则再 lower(prefix||'_'||name)，从而理解动态 SQL 不是靠调用方自觉"),
          ("space-scale", "NAMEDATALEN 63 与 archived_at_idx_ 前缀的长度预算",
           "让读者看到 16 字节索引前缀吃掉队列名额度、validate_queue_name 限制 47 字符，从而理解限制不是一个拍脑袋的数"),
          ("state-diff", "合法名与非法名进入 FORMAT 前后的差异",
           "让读者看到只有合法名才变成 pgmq.q_<name> 标识符，从而理解注入字符不会进入 EXECUTE 的字符串")]),
    ]),

    ("B 建队、销毁与索引维护", [
        ("create 系列：建表、索引与元数据的幂等落点",
         "create() 可以重复调用：表在就跳过，索引丢了会补上，meta 行冲突时静默保留",
         [("step-machine", "validate→lock→建表→建索引→写 meta 的推进",
           "让读者看到每步只改一处、锁是事务级 advisory lock，从而理解并发建队不会创建出两张同名表"),
          ("flow-chart", "to_regclass 判定索引是否存在的分叉",
           "让读者看到 CREATE INDEX 会先拿 SHARE 锁而 to_regclass 不拿锁，从而理解重复 create 不会卡在旧事务上"),
          ("collection-state", "一次 create 持有的 advisory lock 与 meta 插入",
           "让读者看到锁持续到事务提交、meta 用 ON CONFLICT DO NOTHING，从而理解半途失败不会留下半建好的队列")]),

        ("create_unlogged 的 WAL 取舍",
         "高吞吐但可丢的队列可以用 unlogged 表；归档表仍是普通表，保证已归档消息不被 crash 抹掉",
         [("matrix-grid", "logged 与 unlogged 在崩溃后行为的对照格",
           "让读者看到队列表不写 WAL 而归档表写，从而理解加速的是入队路径而不是归档持久性"),
          ("state-diff", "create 与 create_unlogged 写入 meta 的布尔位",
           "让读者看到只有 is_unlogged 从 false 翻到 true，从而理解监控能区分两种队列而不必猜表名"),
          ("flow-chart", "选择 unlogged 的判定分支",
           "让读者看到接受短暂丢消息才走这条路，从而理解这不是默认选项")]),

        ("drop_queue 与 purge_queue 的清理路径",
          "运维清空队列用 TRUNCATE 拿行数，删队则同时清队列表、归档表和 pg_partman 配置",
         [("trace-path", "drop_queue 从 meta 标记到 part_config 删除的路径",
           "让读者看到分区队列额外删 part_config、普通队列跳过，从而理解遗留配置不会阻止同名队列重建"),
          ("step-machine", "purge_queue 先 count 再 TRUNCATE 的推进",
           "让读者看到返回的是截断前行数，从而理解监控拿到的是历史积压而不是截断后的零"),
          ("state-diff", "detach_archive 弃用前后归档表的归属",
           "让读者看到函数只 RAISE WARNING 不再改表，从而理解升级到 v2 时归档表已不是 extension 成员")]),

        ("FIFO 索引的 GIN 加速与批量补建",
          "分组读会在 headers 上建 GIN 索引；create_fifo_indexes_all 一次性给所有现存队列补上",
         [("struct-layout", "headers 上 GIN 索引的键与 posting",
           "让读者看到索引键来自 JSONB 的 x-pgmq-group 路径，从而理解分组键查找为什么不用全表扫"),
          ("collection-state", "遍历 meta 逐队列补索引的循环",
           "让读者看到队列记录逐条取出、逐个建索引，从而理解补建期间其他队列仍可服务"),
          ("flow-chart", "索引已存在时的 IF NOT EXISTS 分支",
           "让读者看到重复执行不会报错也不会重建，从而理解运维脚本可以放心重跑")]),
    ]),

    ("C 入队与批量写入", [
        ("send 的多重载与延迟投递",
         "send(queue,msg) 立即可见；带 delay 的重载把 vt 推到未来，消息到点才出现",
         [("matrix-grid", "二/三/四参数 send 的重载分派格",
           "让读者看到 headers 与 delay 各自可省、整数延迟转成 make_interval，从而理解调用方不必自己拼时间戳"),
          ("step-machine", "delay 从整数到 vt 时间戳的推进",
           "让读者看到 clock_timestamp()+make_interval(secs=>delay) 落到 vt，从而理解延迟是写时决定而不是读时计算"),
          ("state-diff", "send 前后 vt 与 enqueued_at 的差异",
           "让读者看到 enqueued_at 默认 now() 而 vt 被改成未来，从而理解新消息在延迟期内不会进入 read")]),

        ("send_batch 的参数校验与 unnest 插入",
          "批量入队先校验数组非空且 headers 等长，再一次 INSERT 全部消息并返回 id 列表",
         [("flow-chart", "_validate_batch_params 的 NULL/空/长度不等分支",
           "让读者看到 headers 长度不等直接 RAISE、空数组被当成长度零，从而理解坏批次在写表前就被拦下"),
          ("array-segments", "unnest(msgs) 与 unnest(headers) 的对齐",
           "让读者看到两个 unnest 在同一 SELECT 里按位置配对，从而理解 id 与消息顺序一一对应"),
          ("step-machine", "私有的 _send_batch 与公开的 send_batch 分工",
           "让读者看到验证与写入分两层、公共层只做转发，从而理解 topic 批量发送能复用验证但不重复跑")]),

        ("消息 id 序列与递增顺序",
          "msg_id 由 IDENTITY 序列分配，read 默认按 msg_id 升序取，因此也承担 FIFO 次序",
         [("space-scale", "msg_id 序列与队列表主键的占用关系",
           "让读者看到序列独立增长、删除消息不回收 id，从而理解 msg_id 只表达先后不表达数量"),
          ("trace-path", "一次 send 从序列取值到 RETURNING 的路径",
           "让读者看到 INSERT ... RETURNING msg_id 直接回传，从而理解客户端不需要二次查询"),
          ("curve-plot", "id 间隙随删除增多的趋势",
           "让读者看到频繁 archive/delete 后 id 跳跃但顺序仍单调，从而理解用 msg_id 做水位线是安全的")]),
    ]),

    ("D 出队、租约与可见性", [
        ("read 的 SKIP LOCKED 租约与并发读取",
         "多个消费者同时 read，靠 vt<=now() 和 FOR UPDATE SKIP LOCKED 保证同一条只被一个人拿到；可见性超时就是租约到期时间",
         [("step-machine", "选 cte→锁行→更新 vt/read_ct 的推进",
           "让读者看到先挑 id 再 UPDATE 并 RETURNING，从而理解租约是一次原子状态跃迁而不是两步操作"),
          ("timeline-gantt", "两个消费者同时 read 的行锁重叠",
           "让读者看到 SKIP LOCKED 让第二个消费者跳过已锁行，从而理解并发读不需要应用层抢锁"),
          ("state-diff", "read 前后 vt、read_ct、last_read_at 的变化",
           "让读者看到只有这三个字段被改、message 不变，从而理解读操作不会碰消息体"),
          ("curve-plot", "vt 长度与重复投递延迟、故障恢复速度的取舍",
           "让读者看到 vt 调大减少重复投递但崩溃后恢复更慢，从而理解 vt 是消费者与系统之间的超时契约")]),

        ("条件读取与 message @> 过滤",
         "read 可以带 conditional JSONB，只取 message 包含指定键值的消息，让不同消费者按属性分流",
         [("flow-chart", "conditional 为空与非空的两条 CTE 路径",
           "让读者看到 %L != '{}'::jsonb 才启用 @> 判断，从而理解不传条件时没有额外 JSONB 比较开销"),
          ("matrix-grid", "消息属性与 conditional 的匹配格",
           "让读者看到只有包含关系成立的行入选，从而理解这是一种 containment 而不是正则匹配"),
          ("trace-path", "一次带条件 read 跳过不匹配行的轨迹",
           "让读者看到 ORDER BY msg_id 仍保持顺序，从而理解过滤不会打乱 FIFO")]),

        ("read_with_poll 的轮询循环",
         "队列空时不必反复发 SQL；read_with_poll 在 max_poll_seconds 内按 poll_interval_ms 睡眠重试",
         [("flow-chart", "stop_at、FOUND 与 pg_sleep 的循环出口",
           "让读者看到读到消息就 RETURN、读不到才睡一段，从而理解长轮询不会在空队列上忙等"),
          ("timeline-gantt", "轮询间隔与消息到达的时间重叠",
           "让读者看到消息在两次轮询之间到达时要等下一轮，从而理解 poll_interval_ms 是延迟下界"),
          ("space-scale", "max_poll_seconds 与单次 read 超时的预算切分",
           "让读者看到总时长被切成若干轮询周期，从而理解长连接不会被一次查询占满")]),

        ("pop：读即删的一次性消费",
         "pop 在一条 SQL 里完成选取、锁定与删除；适合确认处理后无需重试的场景",
         [("step-machine", "CTE 选行→DELETE→RETURNING 的推进",
           "让读者看到删除与返回是同一条语句，从而理解不存在「取到但没删」的中间态"),
          ("state-diff", "pop 前后队列表与归档表的行数",
           "让读者看到消息直接消失而不是进归档，从而理解它比 archive 更激进"),
          ("flow-chart", "崩溃后是否重投的判定",
           "让读者看到 pop 后没有 vt 兜底，从而理解应用崩溃时会永久丢这条消息")]),

        ("set_vt 与 ack 的语义",
          "set_vt 可以提前让消息可见或延后重试；delete/archive 才是真正的 ack，把消息移出队列",
         [("state-diff", "set_vt 前后 vt 与 read_ct 的变化",
           "让读者看到只改 vt 不动 read_ct，从而理解手动调整可见性不会伪造一次读取"),
          ("matrix-grid", "delete、archive、set_vt 三种终态对照",
           "让读者看到 delete 永久删、archive 移到 a 表、set_vt 留在队列表，从而理解 ack 不是单一动作"),
          ("sequence-diagram", "消费端 read→处理→delete 的往返",
           "让读者看到 delete 用 msg_id 精确命中、返回被删 id，从而理解乱序 ack 不会误删其他消息")]),
    ]),

    ("E FIFO 分组与并行读取", [
        ("read_grouped：分组内 FIFO 的排序与加锁",
          "SQS FIFO 风格的批量读取：优先从同一个分组取满 qty，且保证更早的消息未被处理时才取后面的",
         [("graph-relate", "fifo_groups、locked_groups 到 group_priorities 的依赖",
           "让读者看到每组先取最小 msg_id、再按它排优先级，从而理解优先级来自组头而不是组大小"),
          ("flow-chart", "filtered_groups 排除更早消息在处理的分支",
           "让读者看到 NOT EXISTS 命中就跳过整组，从而理解同组乱序不会被读出来"),
          ("step-machine", "从 CTE 到 UPDATE 的推进顺序",
           "让读者看到先 FOR UPDATE SKIP LOCKED 再统一更新 vt，从而理解并发消费者不会读到同组同一条")]),

        ("read_grouped_head：多组并行取头",
          "想横向扩展时可以从 N 个不同分组各取一条头消息，组间并行、组内仍然有序",
         [("collection-state", "fifo_groups 里各组 head_msg_id 的快照",
           "让读者看到只取每组最小可见 id，从而理解一次调用最多覆盖 N 个组"),
          ("tree-ops", "按 msg_id 排序取 LIMIT qty 的下切路径",
           "让读者看到排序键是 msg_id 而不是轮询序号，从而理解最早组优先的种子是稳定的"),
          ("timeline-gantt", "多组消费者并行处理的重叠",
           "让读者看到各组在独立线程上推进，从而理解横向扩展的粒度是组而不是消息")]),

        ("read_grouped_rr：分层轮询的组优先级",
          "既要组内 FIFO 又要组间公平：按组头排序后分层，先取各组 rank 1，再取 rank 2，依此填满一批",
         [("matrix-grid", "组 × 消息 rank 的选择矩阵",
           "让读者看到 selection_order 按 (msg_rank_in_group, group_priority) 排，从而理解大组不会饿死小组"),
          ("step-machine", "fifo_groups→eligible_groups→ordered_messages 的推进",
           "让读者看到 pg_try_advisory_xact_lock 按组加锁、消息锁在最后按 selection_order 顺序拿，从而理解死锁被避免"),
          ("flow-chart", "vt 已过期才进入 eligible_groups 的判定",
           "让读者看到只有组头可见的组才参与轮询，从而理解隐藏组不会拖住整批"),
          ("state-diff", "轮询前后各组 msg_rank 的推进",
           "让读者看到选中的消息 rank 前进一格，从而理解下一批会轮到各组下一条")]),

        ("create_fifo_index 与 headers GIN 索引",
          "分组读靠 headers 里的组键做过滤，GIN 索引让大规模队列上的分组选择不必逐行解析 JSONB",
         [("struct-layout", "GIN 索引键与 headers JSONB 的路径",
           "让读者看到索引建在整列 headers 上而不是生成列，从而理解任意 JSONB 路径都能被索引"),
          ("space-scale", "索引体积随分组数增长的比例",
           "让读者看到每个不同组键产生一份 posting，从而理解高基数分组会推高索引占用"),
          ("flow-chart", "分组读是否走索引的分叉",
           "让读者看到有索引时用 GIN 扫描、没有时退化为顺序扫，从而理解索引是可选加速而非正确性条件")]),
    ]),

    ("F 分区、归档与保留策略", [
        ("分区队列的 pg_partman 接入与 search_path 恢复",
         "create_partitioned 建父表后交给 pg_partman 预建分区；包装函数负责把被改过的 search_path 恢复给调用方",
         [("arch-layers", "pgmq 包装层、pg_partman 实现层与父表/子表的依赖",
           "让读者看到内部实现允许改 session search_path、外部包装负责恢复，从而理解扩展与第三方扩展共存时的边界"),
          ("step-machine", "校验→建父表→create_parent→改 part_config 的推进",
           "让读者看到 premake<1 直接拒绝、partition_interval 决定分区粒度、retention_interval 写入 part_config，从而理解分区策略是声明式交给 pg_partman"),
          ("state-diff", "调用前后 session search_path 的差异",
           "让读者看到包装函数把路径改回原值，从而理解调用方后续的 unqualified 名字不会解析错")]),

        ("partition_col 的选取与 archived_at 映射",
          "分区间隔是整数就按 msg_id 分，否则按 enqueued_at；归档表把时间列换成 archived_at",
         [("flow-chart", "_get_partition_col 的 INTEGER 转换尝试分支",
           "让读者看到能转成整数就返回 msg_id、异常时返回 enqueued_at，从而理解字符串间隔被当成时间分区"),
          ("matrix-grid", "队列表与归档表的分区列对应格",
           "让读者看到 enqueued_at 映射到 archived_at、msg_id 保持 msg_id，从而理解归档保留期按归档时间算"),
          ("struct-layout", "父表声明 PARTITION BY RANGE 的列位置",
           "让读者看到分区键写在列清单之后，从而理解建父表时不带分区边界也能成功")]),

        ("归档表改造为分区表的 rename/LIKE 路径",
          "已有普通归档表可以就地转成分区表：改名旧表、LIKE 建新父表、重建索引、交给 pg_partman",
         [("step-machine", "识别 relkind→rename→LIKE→create_parent 的推进",
           "让读者看到已分区就直接返回、普通表才走改造，从而理解重复转换不会产生嵌套分区"),
          ("state-diff", "LIKE including all 与 excluding constraints 的差异",
           "让读者看到按 archived_at 分区时要丢掉旧主键，从而理解分区键与主键冲突时的让位"),
          ("timeline-gantt", "旧表保留与 pg_partman 接管的重叠",
           "让读者看到旧表改名后仍存在、新父表接管写入，从而理解历史数据不会被自动搬走")]),

        ("archive 与 delete 的返回语义",
          "archive 把消息搬到 a_<name> 并返回成功 id；delete 永久删；两者的批量版本都返回实际命中的 id",
         [("sequence-diagram", "DELETE ... RETURNING 接 INSERT 的往返",
           "让读者看到同一事务里删队列表再写归档表，从而理解归档失败会让整批回滚"),
          ("state-diff", "archive 与 delete 后消息所在表的差异",
           "让读者看到前者多出 archived_at 列、后者没有痕迹，从而理解审计场景选 archive"),
          ("collection-state", "批量 id 数组中命中与未命中的集合",
           "让读者看到返回集可能小于输入集，从而理解重复 ack 不会报错而是静默跳过")]),

        ("metrics 与 default_partition_length 告警",
          "metrics 用 reltuples 估算分区表的默认分区积压，非零就说明 pg_partman 维护没跟上",
         [("flow-chart", "to_regclass 判断默认分区是否存在的分支",
           "让读者看到只有分区表才有 _default 后缀，从而理解非分区队列返回 NULL 是正常的"),
          ("space-scale", "总队列长度、可见长度与默认分区长度的比例",
           "让读者看到默认分区积压是队列总量的一部分，从而理解队列看似正常也可能藏一批没被分区的消息"),
          ("curve-plot", "默认分区积压随时间增长的趋势",
           "让读者看到维护停摆时直线上升，从而理解这个指标是运维告警而不是业务指标")]),
    ]),

    ("G 通知、主题路由与可观测", [
        ("插入通知的触发器与节流状态",
          "enable_notify_insert 后每次入队发 PG_NOTIFY；throttle_interval_ms 控制最密集的通知频率",
         [("sequence-diagram", "INSERT→约束触发器→throttle 判定→PG_NOTIFY 的往返",
           "让读者看到触发器是 DEFERRABLE 且逐行触发，从而理解通知在事务提交阶段才发出"),
          ("state-diff", "更新 last_notified_at 成功与失败的两条路径",
           "让读者看到 UPDATE 命中 0 行就不通知，从而理解节流不是丢弃消息而是抑制通知"),
          ("flow-chart", "TG_ARGV 缺失时回退到表名截断的分支",
           "让读者看到旧触发器没有参数时从 TG_TABLE_NAME 去前缀，从而理解升级兼容性不用改用户代码")]),

        ("send_topic 与路由键到编译正则的匹配",
          "应用按 routing_key 发一条消息，系统遍历 topic_bindings 把消息投给所有匹配的队列",
         [("array-segments", "pattern 经 replace 编译成 compiled_regex 的片段",
           "让读者看到 * 变成 [^.]+、# 变成 .*，从而理解通配符是按点分段匹配而不是全局正则"),
          ("matrix-grid", "routing_key × pattern 的命中格",
           "让读者看到 logs.error 命中 logs.* 与 logs.#，从而理解多队列扇出是匹配结果而不是配置链"),
          ("step-machine", "校验→查绑定→逐队列 send 的推进",
           "让读者看到任何一步异常都回滚整个事务，从而理解扇出是原子的而不是部分成功"),
          ("flow-chart", "validate_routing_key 对空、点、连续点的拒绝",
           "让读者看到非法键在查绑定前就被拒，从而理解坏键不会悄悄匹配零队列")]),

        ("bind_topic 与 list_topic_bindings 的管理面",
          "运维可以绑定、解绑、列出 pattern 到队列的映射；test_routing 还能预演某个键会命中谁",
         [("collection-state", "topic_bindings 表里的 pattern→queue_name 映射",
           "让读者看到唯一约束是 (pattern, queue_name)，从而理解同一 pattern 可以扇出到多个队列"),
          ("trace-path", "test_routing 从键到 compiled_regex 的匹配轨迹",
           "让读者看到返回的是绑定行而不是发消息，从而理解它能安全地用于调试"),
          ("state-diff", "bind 与 unbind 后绑定集合的变化",
           "让读者看到 unbind 返回实际删除行数，从而理解重复解绑是幂等的")]),

        ("list_queues 与 pg_monitor 的列级授权",
          "监控角色可以列出队列和算指标，但拿不到消息负载；授权精确到 vt/enqueued_at 两列",
         [("graph-relate", "pg_monitor、meta、队列表列与序列的授权指向",
           "让读者看到 GRANT 只覆盖两列和序列，从而理解最小权限不是靠视图模拟"),
          ("matrix-grid", "pg_monitor 对 meta/队列表/归档表的权限格",
           "让读者看到 meta 全读、队列表仅两列、归档表无权限，从而理解消息内容不会被监控口泄漏"),
          ("flow-chart", "has_column_privilege 跳过重复授权的分叉",
           "让读者看到已有权限就不再 GRANT，从而理解重复 create 不会反复改 catalog")]),
    ]),

    ("H Rust 客户端与安装迁移", [
        ("Rust Queue trait 与 impl_queue 宏的抽象",
          "同一套 Queue 方法可落在 sqlx、diesel、rust-postgres 等不同后端上；宏替各后端生成重复实现",
         [("arch-layers", "Queue trait、impl_queue 宏与三个后端模块的依赖",
           "让读者看到 trait 是 sealed 且由宏生成 impl，从而理解新增后端不必复制几十个方法签名"),
          ("step-machine", "宏展开里 From<TryInto>→序列化→调用同名函数的推进",
           "让读者看到每个方法先做队列名与参数类型转换，从而理解类型安全在编译期而不是运行时"),
          ("matrix-grid", "sqlx/diesel/rust-postgres 后端的能力对照",
           "让读者看到共享 sql.rs 常量而连接类型各异，从而理解变换入口只换连接不换 API")]),

        ("Duration<U> 单位换算与参数类型收敛",
          "Rust 侧既传整数秒也传 std::time::Duration；Duration<Seconds/Milliseconds> 把它们统一成 i32",
         [("struct-layout", "Duration 的 value i32 与 PhantomData<U> 布局",
           "让读者看到单位只在类型标记里、值总是 i32，从而理解 SQL 侧只看到一个整数"),
          ("state-diff", "秒与毫秒单位换算前后的值",
           "让读者看到同一 Duration 在 Milliseconds 下放大一千倍，从而理解节流参数不会被当成秒"),
          ("curve-plot", "i64 溢出被 clamp 到 i32::MAX 的边界",
           "让读者看到超大输入被封顶而不是回绕，从而理解 68 年的秒上限是刻意的")]),

        ("安装的 advisory lock 与 __pgmq_migrations 状态机",
          "安装器先拿全局 advisory lock，再读已应用脚本、过滤、排序、逐条执行并记录版本；__pgmq_migrations 让升级可以跨版本迁移",
         [("step-machine", "init_lock→建表→锁表→fetch→filter→sort→run→commit 的推进",
           "让读者看到 ACCESS EXCLUSIVE 锁与 advisory lock 双重保护，从而理解并发安装不会重复建 schema"),
          ("collection-state", "applied_migrations 与待运行脚本的集合差",
           "让读者看到按 name 过滤已应用项、再按 from 版本排序，从而理解乱序脚本不会先于依赖运行"),
          ("state-diff", "安装前后 __pgmq_migrations 的行集合",
           "让读者看到每跑一个脚本插一行 name+version，从而理解版本探测只需取 max(version)")]),

        ("QueueName 与版本号的静态校验",
          "Rust 侧先校验队列名和版本号再发 SQL；非法名字在本地就失败，不必等数据库报错",
         [("flow-chart", "check_queue_name 对长度与字符的两道门",
           "让读者看到只接受 ASCII 字母数字和下划线，从而理解 SQL 注入面在客户端就收窄"),
          ("tree-ops", "Version 按 major→minor→patch 的 Ord 比较路径",
           "让读者看到先比 major、相等再比 minor，从而理解排序后的脚本顺序与语义版本一致"),
          ("state-diff", "v1.11.0 与 1.11.0 解析后的同一个 Version",
           "让读者看到可选 v 前缀被正则吃掉，从而理解 tag 名与版本号能互相比较")]),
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
