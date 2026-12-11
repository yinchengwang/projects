# -*- coding: utf-8 -*-
"""aerospike 的特性清单与图规划（wiki v2）。

**这份文件与 leveldb_features.py / lmdb_features.py / memcached_features.py 同构，
但条目零复用**：可迁移的只有三条颗粒度判据与 17 类骨架。aerospike 不是单机
LSM 引擎、不是单机 B+ 树、也不是纯内存缓存，而是一套真分布式的 KV 数据库：
集群由 fabric 心跳握手形成，4096 个分区按 digest 映射到节点，记录先落在内存
主索引里再由存储引擎异步落到 SSD/PMem，写入经 proxy 路由到 master 并复制到
多个 replica，跨数据中心还有 XDR。卡点集中在 fabric 通道、分区归属、主索引
64 字节槽、事务排队、复制 ack 时序、SSD 写缓冲与分层回收上。

源码锚点（实测自 D:\\opensource-repos\\key-value\\aerospike）：
  as/src/base/cfg.c           5,480 行 —— service/network/namespace/xdr 段解析
  as/src/base/cdt.c           6,236 行 —— list/map 集合数据类型操作
  as/src/base/exp.c           5,400 行 —— 表达式谓词与 ops 过滤
  as/src/base/particle_map.c  5,970 行 —— map 粒子实现
  as/src/base/particle_list.c 4,198 行 —— list 粒子实现
  as/src/base/index.c           909 行 —— as_index sprig 红黑树与 arena 定位
  as/src/base/record.c          451 行 —— as_record 生命周期与 TTL
  as/src/base/nsup.c          1,138 行 —— 过期与驱逐扫描
  as/src/base/set_index.c     1,244 行 —— set 的二级树索引
  as/src/base/batch.c         1,376 行 —— 批量事务队列与缓冲
  as/src/base/transaction.c     441 行 —— as_transaction 头/体与消息解析
  as/src/fabric/hb.c          7,648 行 —— 心跳发送、mesh tip、插件数据
  as/src/fabric/clustering.c  7,052 行 —— Paxos 集群形成与 succession
  as/src/fabric/exchange.c    3,245 行 —— 集群 key 与节点列表交换
  as/src/fabric/fabric.c      2,084 行 —— 多通道消息收发与重试
  as/src/fabric/partition.c     615 行 —— 分区归属、预留与状态串
  as/src/fabric/partition_balance.c 1,325 行 —— 迁移任务平衡
  as/src/fabric/migrate.c      1,310 行 —— 记录跨节点搬迁
  as/src/fabric/skew_monitor.c   743 行 —— HLC 时钟偏斜检测
  as/src/fabric/hlc.c            494 行 —— 混合逻辑时钟
  as/src/transaction/write.c  1,466 行 —— 主从写入、dup-res 与复制状态机
  as/src/transaction/read.c     625 行 —— 读一致性级别与重复解析
  as/src/transaction/proxy.c    611 行 —— proxy 转发与响应回送
  as/src/transaction/duplicate_resolve.c 456 行 —— 重复解析
  as/src/transaction/replica_write.c     416 行 —— 复制到从节点与 ack
  as/src/transaction/rw_request_hash.c   472 行 —— 同 key 请求排队
  as/src/storage/drv_ssd.c    3,395 行 —— SWB、刷盘、defrag、冷启动
  as/src/storage/drv_mem.c    2,895 行 —— 内存引擎与回收
  as/src/query/query.c        2,988 行 —— query job 按分区执行
  as/src/sindex/sindex_tree.c 1,334 行 —— 二级索引树
  as/include/base/datamodel.h 1,623 行 —— namespace / as_bin / particle
  as/include/base/index.h       471 行 —— as_index 64 字节布局
  as/include/base/proto.h       873 行 —— as_proto / as_msg / 结果码
  as/include/fabric/partition.h 345 行 —— AS_PARTITIONS 4096 与 as_partition
  以上为核心文件；as/src + as/include 实测 193 文件 / 120,698 行，cf 目录
  68 文件 / 19,453 行。clone-ready-projects.md 与 SCALE.yml 登记全仓
  177,716 行 / 270 源码文件 / T2-中档 / 目标 45–70 页。本清单 65 条。

**与 leveldb / lmdb / memcached 的对照**：
  - leveldb 的 WAL 先行 / memtable / SSTable / compaction / MANIFEST /
    VersionEdit / bloom 全是单机 LSM 词，aerospike 一个都不用。aerospike 的
    持久化是「内存主索引常驻 + 记录由存储引擎写入 SSD/PMem，脏块由 defrag
    回收」，没有跨层归并，也没有版本元数据链。
  - lmdb 的 B+ 树 / COW / freelist / mmap 零拷贝不是这里的模型：aerospike
    主索引是每个分区一棵红黑 sprig 树，节点挂在 cf_arenax 里，存储引擎走
    自己的写缓冲与块管理。
  - memcached 的 slab class / LRU crawler / CAS token 也不是这里的模型：
    aerospike 有 TTL 与基于水位的 eviction、有 generation 冲突检测、有
    持久层，不是纯内存缓存。
  - 可复用的只有图的形状：leveldb 的 L0 文件重叠 ≈ 这里多个副本对同一分区
    的归属（matrix-grid）；lmdb 的页布局 ≈ 这里 64 字节 as_index 与 35 字节
    as_flat_record（struct-layout）；memcached 的连接池 ≈ 这里的服务线程与
    proxy 哈希（collection-state）。
  - aerospike 自己有 TTL / eviction / 复制 / 分区 / fabric / XDR，这些不是
    串词。本机源码是 AGPL/Apache 社区版，enterprise-only 字段在头文件里
    以注释标出，规划里只对社区可见的机制单独成页。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字，不看挂几张图。
"""
# 深页白名单：跨三四文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "心跳握手与 mesh/seed 节点发现",
    "Paxos 集群形成与 succession 列表",
    "4096 分区与 digest 到节点的映射",
    "as_partition：归属、锁与版本状态机",
    "分区平衡与迁移任务的生成",
    "aerospike.conf 的分层解析与校验",
    "as_index：64 字节记录槽的位域布局",
    "红黑 sprig 与摘要定位的读写锁",
    "TTL / void_time 与过期判定",
    "as_transaction：头体分离与协议解析",
    "proxy 转发：从错误节点到 master 的往返",
    "rw_request 哈希与同 key 请求排队",
    "重复解析 dup_res：多副本版本裁决",
    "复制写入与 ack 等待时序",
    "SWB 写缓冲与异步刷盘",
    "as_flat_record 与 rblock 磁盘布局",
    "defrag 与写放大控制",
    "query job 的分区切片与执行",
    "二级索引的构建与写入维护",
    "XDR 提交队列与跨 DC 发送",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 集群形成与节点发现", [
        ("心跳握手与 mesh/seed 节点发现",
         "运维可以给新节点配一个 seed 地址，节点靠心跳握手自动加入集群；心跳一断，其他节点会把它标记为离开",
         [("graph-relate", "mesh 地址与心跳邻居的拓扑关系",
           "让读者看到 mesh-seed-address-port 只是初始引路、心跳邻居才构成实际全连通图，从而理解为什么 seed 挂了不影响已成型集群"),
          ("struct-layout", "心跳消息 fields 的顺序与插件数据槽",
           "让读者看到 AS_HB_MSG_ID 到 AS_HB_MSG_PAXOS_DATA 按枚举顺序编码、压缩载荷放在中间，从而理解老节点为什么能跳过不认识的尾部字段"),
          ("sequence-diagram", "新节点与 seed、簇内节点的心跳往返",
           "让读者看到先发 info request 再收 mesh 列表、随后与每个成员互发心跳，从而理解节点加入为什么不是一次广播就完成"),
          ("curve-plot", "心跳间隔与最大丢失次数对故障发现时延的取舍",
           "让读者看到 interval 调小发现更快但流量更高、missed 调大更稳但切换更慢，从而理解心跳参数不是越小越好")]),

        ("节点到达/离开事件与心跳插件",
         "运维可以用 info 命令查看 node 列表和重复节点；内部模块靠订阅节点事件在拓扑变化时重新计算自己的状态",
         [("collection-state", "当前心跳对手表与 arrived/departed 事件队列",
           "让读者看到事件类型只有 ARRIVE/DEPART/ADJACENCY_CHANGED 三种，从而理解订阅者不需要轮询全部节点状态"),
          ("flow-chart", "收到心跳后判定新节点、重复节点与超时的分叉",
           "让读者看到 as_hb_self_is_duplicate 与 max-intervals-missed 各自命中一条出口，从而理解为什么重复 ID 不能直接当节点离开处理"),
          ("graph-relate", "hb、fabric、clustering、skew 四个插件的数据槽",
           "让读者看到插件按枚举顺序往同一条心跳消息里塞数据，从而理解一次心跳能同时携带四种子系统状态"),
          ("sequence-diagram", "事件从心跳线程传给集群与 fabric 监听者",
           "让读者看到回调在心跳线程里同步触发、监听器自己拷贝 succession，从而理解慢监听器会拖住心跳处理")]),

        ("Paxos 集群形成与 succession 列表",
         "运维可以看到 cluster key 与 principal；节点对「谁在簇里」达成一致后才开始分配分区，避免脑裂时两边都服务",
         [("step-machine", "提案、接受、提交到生成新 cluster key 的推进",
           "让读者看到每个决策轮先选 principal 再定 succession，从而理解 cluster key 变化意味着整份成员名单同时换掉"),
          ("graph-relate", "principal、succession 列表与 cluster key 的指向",
           "让读者看到 cluster key 是 succession 的摘要而不是独立配置，从而理解为什么成员名单变了所有节点必须一起变"),
          ("timeline-gantt", "网络分区期间两侧各自选举与恢复后的合并",
           "让读者看到少数派停在旧 key、多数派先形成新簇，从而理解 cluster_size_min 为什么能挡住单节点自组簇"),
          ("state-diff", "形成簇前后 principal 与成员列表的变化",
           "让读者看到只有 succession 与 key 换成新值、配置段没动，从而理解集群形成是一次一致状态切换而不是配置重写")]),

        ("fabric 多通道消息与收发重试",
         "客户端请求转发、复制写、集群交换走不同通道；运维可以通过通道统计看到哪一类消息在排队",
         [("arch-layers", "服务层、事务层、fabric 通道层与网络层的依赖",
           "让读者看到事务层只按 msg_type 注册回调、不碰 socket，从而理解换传输实现不需要改事务状态机"),
          ("space-scale", "各通道的接收线程池与队列预算切分",
           "让读者看到 RW 通道与 exchange 通道各有独立线程和缓冲，从而理解一类消息拥塞不会直接吃光另一类的队列"),
          ("flow-chart", "as_fabric_send 成功、过载与重试三条出口",
           "让读者看到发送失败时消息引用计数归零并等待下次重传，从而理解网络抖动不会让复制请求静默丢弃"),
          ("graph-relate", "msg_type 到注册回调的分派关系",
           "让读者看到 PROXY / 复制 / 交换各注册自己的 msg_template，从而理解收到消息后如何不靠猜就解析字段")]),

        ("端点发布与邻接变更传播",
         "运维可以用 info 命令查看本节点对外公布的 endpoint 列表；TLS 与多网卡场景靠它告诉别人该连哪个地址",
         [("struct-layout", "endpoint 列表里地址、端口与 TLS 名字的排布",
           "让读者看到 advertise 地址与绑定地址分开存，从而理解内网绑定外网公布为什么不需要 NAT 参与"),
          ("graph-relate", "公布端点、心跳邻居与实际连接三者的对应",
           "让读者看到邻接变了才触发重新连接，从而理解地址公布错误会表现为邻居在但连不上"),
          ("state-diff", "邻接变更前后的邻居集合与连接句柄",
           "让读者看到旧连接被替换、新连接按新端点建立，从而理解拓扑变化不会留下半开连接")]),

        ("HLC 混合逻辑时钟",
         "运维可以用 info 查看 HLC；系统用它给跨节点事件排序，避免物理时钟回拨导致「后发生的写看起来更早」",
         [("struct-layout", "HLC 时间戳的物理位与逻辑位切分",
           "让读者看到高 48 位是物理毫秒、低位是逻辑计数，从而理解同一毫秒内多事件也能严格排序"),
          ("step-machine", "收到消息时按 send/recv 时间戳推进本地时钟",
           "让读者看到本地时间被推到超过对方发送时间，从而理解因果序不会因收发两端时钟不同而倒置"),
          ("timeline-gantt", "物理时钟回拨期间 HLC 仍单调的时间线",
           "让读者看到逻辑位吸收回拨差值，从而理解为什么排序不能只依赖 ntp")]),

        ("时钟偏斜监控与离群节点剔除",
         "运维可以从 info 结果看到 cluster clock skew 与离群节点列表；偏斜超过阈值时节点会被隔离而不是污染全局顺序",
         [("curve-plot", "偏斜阈值与误剔除概率、检测延迟的交叉点",
           "让读者看到阈值调低检测快但容易把正常抖动当离群，从而理解默认阈值是折中值"),
          ("flow-chart", "收集中位数、算偏差、判离群的分叉",
           "让读者看到只有超过 outlier threshold 的节点才进列表，从而理解个别节点漂移不会拖慢整个集群"),
          ("collection-state", "一个采样窗口里各节点的 HLC 偏差样本",
           "让读者看到样本按节点聚合后再取中位数，从而理解单点突发不会改变基线")]),

        ("集群名与最小集群规模的准入控制",
         "运维可以给集群起名字并设最小节点数，两个误配的集群不会互相握手成一个大簇",
         [("matrix-grid", "cluster name 相同/不同与节点数够/不够的四种准入格",
           "让读者看到四项里只有两项能成簇，从而理解名字和规模是两道独立的门"),
          ("flow-chart", "cluster_name_matches 与 clique 判定顺序",
           "让读者看到先比名字再数成员，从而理解名字不一致时根本不进入成员计算"),
          ("state-diff", "准入失败前后的本地节点状态",
           "让读者看到失败只停在 orphan 状态、不修改已加载的 namespace，从而理解误配不会破坏数据")]),
    ]),

    ("B 分区与副本分布", [
        ("4096 分区与 digest 到节点的映射",
         "客户端把 key 哈希成 digest 后就能算出分区号，不管集群有几个节点，同一个 key 总落在同一分区",
         [("space-scale", "4096 个分区与 digest 低 12 位的取模关系",
           "让读者看到 AS_PARTITION_MASK 直接截低 12 位、不需要取模运算，从而理解扩容时分区号不变的稳定性"),
          ("struct-layout", "cf_digest 各字节的用途切分",
           "让读者看到低位给分区、中位给树 sprig 与锁、高位给 SSD device hash，从而理解一份摘要被多处复用"),
          ("graph-relate", "key、digest、partition、namespace 四者的拥有关系",
           "让读者看到 partition 属于 namespace 而不是全局，从而理解同名 key 在不同 namespace 里互不干扰"),
          ("trace-path", "一次写从 key 到 digest 再到分区的轨迹",
           "让读者看到路径上没有查表、只做位运算，从而理解客户端也能独立算出分区")]),

        ("as_partition：归属、锁与版本状态机",
         "运维可以看每个分区的 master/prole 与状态串；节点挂掉时分区用版本号决定谁能接手写",
         [("struct-layout", "as_partition 的前 64 字节与后段字段排布",
           "让读者看到 replicas 数组刻意卡在 64 字节缓存行内、id 与 version 放到后段，从而理解热字段和集群变化字段分开"),
          ("space-scale", "4096 个 as_partition 在 namespace 里的连续数组",
           "让读者看到固定长度结构按分区号直接索引，从而理解定位分区不需要哈希查找"),
          ("state-diff", "节点离开前后 working_master 与版本号的变化",
           "让读者看到 master 指针换人、version 的 ckey 前进，从而理解接手写必须有显式版本依据"),
          ("graph-relate", "partition、tree、replicas、proxy_dst 的引用",
           "让读者看到 tree 随分区一起被预留、proxy_dst 只在转发期有效，从而理解分区预留为什么要拷一份快照")]),

        ("副本归属与 replication-factor",
         "运维可以给 namespace 设副本数，客户端拿到的是一份按分区标出 master 位置的位图，可直接路由请求",
         [("matrix-grid", "节点×分区的 master/prole/非副本归属表",
           "让读者看到每列恰好一个 master、其余按 replication-factor 排 prole，从而理解任意节点挂掉都能找到存活副本"),
          ("struct-layout", "client_replica_map 的 bitmap 与 base64 映射",
           "让读者看到 4096 位压成 512 字节再转 base64，从而理解客户端一次 info 就能缓存全部分区归属"),
          ("graph-relate", "replicas 数组、n_replicas 与工作 master 的关系",
           "让读者看到工作 master 总是 replicas[0] 的一个别名，从而理解副本顺序本身就是优先级"),
          ("space-scale", "副本数增加时每节点承载的分区份数",
           "让读者看到副本数翻倍则总副本份数翻倍，从而理解 replication-factor 直接乘上存储与写放大")]),

        ("分区预留与读写锁",
         "事务只有先拿到分区预留才能改索引；运维看到的 tree_id 变更就是一次安全的旧树回收",
         [("sequence-diagram", "事务申请预留、拿树引用、释放的往返",
           "让读者看到预留同时固定 tree 与 regime，从而理解读到一半发生迁移也不会换到另一棵树"),
          ("step-machine", "reserve_write 中 lock、检查状态、复制 dupls 的推进",
           "让读者看到锁内拷贝副本列表后才释放锁，从而理解后续复制阶段不依赖集群正在变化的状态"),
          ("collection-state", "tree_id 位图里正在使用与待回收的 Tree",
           "让读者看到多个旧树靠 tree_ids_used 挂着等迭代退出，从而理解长期读会挡住树回收")]),

        ("分区版本与 family 编号",
         "集群合并两个分裂子集时，靠版本里的 family 位判断哪一边的分区数据更新，避免旧数据覆盖新数据",
         [("struct-layout", "as_partition_version 的 ckey/family/master/subset 位域",
           "让读者看到版本号压进一个 64 位字、master 与 subset 各占一位，从而理解比较两个版本只需要一次整数比较"),
          ("state-diff", "分裂与合并前后版本字的差异",
           "让读者看到 family 变了而 ckey 保持递增关系，从而理解合并时谁该胜出是可判定的"),
          ("timeline-gantt", "两个子集各自推进版本到合并的时间线",
           "让读者看到低版本一侧被高版本一侧覆盖，从而理解合并不是简单取并集")]),

        ("分区平衡与迁移任务的生成",
         "节点加入或离开后系统自动把欠的分区副本补到新节点；运维可以限制并发迁移数避免打满磁盘",
         [("flow-chart", "扫描所有 namespace 与分区、挑出待迁移目标的分支",
           "让读者看到先算每个节点应得份数再生成 pb_task，从而理解手工挪分区不需要"),
          ("timeline-gantt", "多个 pb_task 在迁移线程池上的排布",
           "让读者看到 incoming 与 outgoing 任务分槽调度，从而理解 migrate-max-num-incoming 的作用点"),
          ("graph-relate", "pb_task、源节点、目标节点与分区的指向",
           "让读者看到任务只描述「谁的哪个分区搬到谁」，从而理解执行阶段可以独立重试")]),

        ("记录跨节点搬迁",
         "扩容时系统会扫源分区的记录逐批发到目标节点，搬迁期间读写仍可继续；运维看到 immigrations 计数归零才算稳",
         [("sequence-diagram", "源节点扫记录、目标节点接收并回执的往返",
           "让读者看到每批记录都有确认、失败会重扫，从而理解中断扩容不会留下半份分区"),
          ("state-diff", "搬迁前后源与目标节点的分区副本标记",
           "让读者看到目标从 immigrator 变成正式副本，从而理解读写路由为何必须在完成后才切"),
          ("trace-path", "一条记录从源树取出到目标树落位的路径",
           "让读者看到走的是 fabric 消息而不是客户端协议，从而理解搬迁不需要应用配合")]),

        ("集群元数据 SMD 同步",
         "truncate、roster 这类需要全簇一致的小状态通过 SMD 传播；运维改一次就对所有节点生效",
         [("graph-relate", "SMD 模块、条目、集群变更回调的关系",
           "让读者看到每个模块有独立 id 与 accept 回调，从而理解不同小状态能独立演进"),
          ("step-machine", "写条目、生成操作、广播、接受的推进",
           "让读者看到只有接受后才落地本地，从而理解分区期间不会出现两边各改各的"),
          ("state-diff", "接受前后本地 SMD 表项的差异",
           "让读者看到条目带 gen 与时间戳，从而理解重复广播能被去重")]),
    ]),

    ("C namespace 与配置", [
        ("namespace 多租户隔离与生命周期",
         "运维可以配置多个 namespace，每个有自己的分区、副本策略与存储引擎，彼此数据不串",
         [("arch-layers", "全局配置、namespace 与分区树的层次",
           "让读者看到 namespace 紧挨着分区数组、上层只按 ix 索引，从而理解跨 namespace 的隔离是结构性的"),
          ("graph-relate", "as_config 到 namespaces 数组再到 partition 的拥有链",
           "让读者看到每个 namespace 独占自己的 partition 数组，从而理解改一个 namespace 的配置不会影响另一个"),
          ("space-scale", "多个 namespace 共享内存与设备预算的比例",
           "让读者看到总容量被切成若干 namespace 配额，从而理解一个 namespace 打满不会吃掉全部磁盘")]),

        ("aerospike.conf 的分层解析与校验",
         "运维写一个文本文件就能配置 service、network、namespace 与 xdr；解析失败时启动直接拒绝而不是带错配置运行",
         [("array-segments", "配置 token 流按大小写枚举切成字段段",
           "让读者看到 cfg_case_id 与关键字表一一对应、逐段消费，从而理解未知配置项为什么必须报错"),
          ("struct-layout", "as_config 里 service/network/namespace 三大段字段排布",
           "让读者看到配置结构按文件段落顺序排列，从而理解字段归类不是随意的"),
          ("flow-chart", "解析、后处理、best-practice 校验的分支",
           "让读者看到后处理会改写派生字段、校验失败只告警或拒绝可区分，从而理解配置顺序会影响最终值")]),

        ("storage-engine 三种后端的选择",
         "运维可以为 namespace 选 memory、pmem 或 device，改的是存储引擎而不是应用代码",
         [("matrix-grid", "三种 engine 与索引位置、数据位置、掉电行为的对照格",
           "让读者看到 memory 全内存、device 索引在内存数据在 SSD，从而理解这里的分层是按介质分工而不是逐层归并"),
          ("layer-graph", "同一个 key 在内存索引与 SSD 数据两层的表示",
           "让读者看到 as_index 常驻、as_flat_record 落在 rblock，从而理解点查先查内存再按需读设备"),
          ("state-diff", "从 memory 换成 device 后读写路径的变化",
           "让读者看到多出 SWB 与设备读一段，从而理解切换引擎会改变延迟而不是改变 API")]),

        ("memory-size 与水位驱逐",
         "运维给出内存预算和高水位百分比，系统逼近水位时优先淘汰即将过期的记录，避免写请求打到没内存",
         [("curve-plot", "内存占用逼近高水位时驱逐速率与命中率的变化",
           "让读者看到水位线一到驱逐开始加速，从而理解调低水位会牺牲命中率换稳定写入"),
          ("space-scale", "memory-size 中索引、数据缓存与写缓冲的分块",
           "让读者看到索引与数据缓存各占一块，从而理解只按数据量估内存会漏掉索引开销"),
          ("flow-chart", "高水位、低水位、磁盘水位三条判定路径",
           "让读者看到内存和磁盘分别有自己的水位，从而理解 SSD namespace 也会因为磁盘满而驱逐")]),

        ("set 与 set 级策略",
         "运维可以在 namespace 里定义 set，并单独关掉某个 set 的驱逐或设置写入停止阈值",
         [("struct-layout", "as_set 中名字、id、TTL 与 stop-writes 字段",
           "让读者看到 set 用 12 位 id 编进 as_index，从而理解每条记录都能不额外查表就知道属于哪个 set"),
          ("matrix-grid", "默认 TTL × disable-eviction × stop-writes 的组合效果",
           "让读者看到关掉驱逐后 TTL 到点也不会回收空间，从而理解这是给必须常驻的 set 用的"),
          ("flow-chart", "写前检查 set stop-writes 的分支",
           "让读者看到计数或体积超阈值就拒绝写，从而理解限额保护的是整簇而不是单机")]),

        ("info 命令与动态配置",
         "运维可以通过 info 查询 namespace 统计、改 cluster name、看版本，不用重启节点",
         [("sequence-diagram", "admin 连接发 info 命令到各模块收集结果的往返",
           "让读者看到命令分发到 stats/namespace/sindex 各自回调，从而理解 info 是统一的观测入口"),
          ("collection-state", "一次 info 聚合出的多个动态 buf",
           "让读者看到每个模块往同一输出缓冲追加文本，从而理解大集群下 info 结果可能很长"),
          ("flow-chart", "可读 info 与可写 info 的权限分叉",
           "让读者看到改配置的命令走不同分支，从而理解只读账号不会误改集群")]),
    ]),

    ("D 主索引与记录模型", [
        ("as_index：64 字节记录槽的位域布局",
         "开发者写入的每条记录都在内存里有一个 64 字节槽，字段里同时放摘要、TTL、版本、set 和 SSD 块号",
         [("struct-layout", "as_index 从 rc 到 union 的逐段字节布局",
           "让读者看到 void_time 占 30 位、rblock_id 占 37 位、整结构被 COMPILER_ASSERT 钉成 64 字节，从而理解索引大小是容量规划的硬参数"),
          ("array-segments", "64 字节槽里元数据段与存储指针段的分段",
           "让读者看到前 47 字节是记录元数据、后 17 字节给存储与 MRT，从而理解清记录信息只动其中几段"),
          ("state-diff", "一次写入前后 as_index 各字段的变化",
           "让读者看到 generation 与 void_time 被覆盖而 keyd 不变，从而理解索引槽可以被原地复用"),
          ("space-scale", "一亿条记录对应的主索引内存量",
           "让读者看到 64 字节乘记录数再乘副本数，从而理解为什么内存预算里索引是大头")]),

        ("红黑 sprig 与摘要定位的读写锁",
         "点查按 digest 找到对应的 sprig 再下探红黑树；写入用 vlock 锁住摘要区间，不同 key 可以并发",
         [("tree-ops", "一次查找在 sprig 红黑树上的下切路径",
           "让读者看到 left_h/right_h 是 arenax 句柄而不是指针，从而理解树节点可以被整体搬迁"),
          ("trace-path", "digest 的若干位选出 sprig 再二分定位的轨迹",
           "让读者看到 sprigs_shift 决定用哪几位，从而理解同一个 key 总落到同一棵小树"),
          ("collection-state", "一组 vlock 覆盖的摘要区间此刻的占用",
           "让读者看到锁按摘要区间划分而不是整棵树，从而理解不同分区的写不会互相堵")]),

        ("arenax 与树共享元数据",
         "运维做 warm restart 时内存索引能从持久内存恢复；树节点靠 arenax 句柄定位，不用逐条重写指针",
         [("layer-graph", "as_index_tree_shared、treex 与 sprigxs 的分层",
           "让读者看到共享配置与每棵树的可变数据分开，从而理解多棵树能复用同一套 arenax"),
          ("space-scale", "一个分区树按 sprig 切分的空间比例",
           "让读者看到 n_sprigs 决定 sprig 数组长度、puddles 另占一段，从而理解 sprig 数是内存与锁粒度的折中"),
          ("graph-relate", "namespace、tree_shared、tree 与 arenax 的拥有关系",
           "让读者看到 arenax 由 namespace 持有、树只存句柄，从而理解回收整棵树不会逐个 free 节点")]),

        ("as_record、as_bin 与 particle 类型",
         "开发者可以把不同整数、字符串、map、list 放进同一个记录的多个 bin；bin 名与类型随记录元数据一起保存",
         [("struct-layout", "as_bin 的 state、particle、name 与 lut 布局",
           "让读者看到整数和布尔直接内嵌在 particle 位、其他类型才是指针，从而理解小值不占额外分配"),
          ("matrix-grid", "particle 类型与是否内嵌、是否需要销毁的对照格",
           "让读者看到 INTEGER/FLOAT/BOOL 内嵌、MAP/LIST/BLOB 需要单独释放，从而理解遍历 bin 时要按类型分派"),
          ("array-segments", "flat 记录里 bin 元数据段与粒子数据段",
           "让读者看到先写 bin 头再写粒子负载，从而理解变长 bin 能在一段连续缓冲里排开")]),

        ("bin 原子操作与集合类型修改",
         "应用可以对整数 bin 做 incr、对字符串做 append，或者对 list/map 做嵌套修改而不读回整个对象",
         [("step-machine", "一次 bin op 从定位 bin 到写新粒子的推进",
           "让读者看到先解析 op 再走对应 particle 表函数，从而理解未知 op 会在解析期就被拒绝"),
          ("flow-chart", "READ/WRITE/CDT/BITS/HLL 操作的派发分支",
           "让读者看到每类 op 有独立入口，从而理解新类型不需要改事务主流程"),
          ("state-diff", "incr 前后 bin 值与 generation 的变化",
           "让读者看到值变了、generation 也跟着涨，从而理解条件写能基于 generation 做乐观并发")]),

        ("TTL / void_time 与过期判定",
         "运维给 namespace 或 set 设默认 TTL，应用也可以给单条记录设过期时间；到点后记录逻辑上不可见",
         [("struct-layout", "as_index.void_time 的位宽与特殊值",
           "让读者看到 30 位 void_time 与 TTL_NEVER_EXPIRE/TTL_USE_DEFAULT 各有编码，从而理解默认继承与永不过期可以区分"),
          ("timeline-gantt", "写入、到期、被驱逐三条时间线",
           "让读者看到到期与被回收不是同一时刻，从而理解过期读返回 NotFound 不代表空间已释放"),
          ("state-diff", "touch 前后 void_time 与 last_update_time 的变化",
           "让读者看到 touch 只推 void_time 不动 bin，从而理解热 key 续期不需要重写数据")]),

        ("NSUP 过期与驱逐扫描",
         "后台线程按水位和 TTL 定期扫描索引，把过期或超水位的记录回收；运维可以观察驱逐速率",
         [("flow-chart", "按过期、按水位、按 set 策略的扫描分叉",
           "让读者看到 disable-eviction 的 set 被跳过、过期记录仍可回收，从而理解两种回收不是同一条规则"),
          ("timeline-gantt", "扫描线程与前台写并行的时间重叠",
           "让读者看到扫描分批让出 CPU，从而理解批量驱逐不会把服务线程饿死"),
          ("collection-state", "一次扫描批次里命中的索引引用集合",
           "让读者看到引用先收集再统一释放，从而理解扫描期间记录不会被并发删掉")]),

        ("set index 与集合内遍历",
         "用户可以只在某个 set 里做查询或扫描，系统为每个 set 维护一棵附属索引树，不必扫整个 namespace",
         [("graph-relate", "分区主树与每个 set 子树的指向",
           "让读者看到 set 树只引用属于该 set 的记录槽，从而理解集合内扫描有没有索引的差别"),
          ("tree-ops", "插入记录时同步维护 set 树的路径",
           "让读者看到主树和 set 树在同一次写里一起改，从而理解中途失败需要回滚两边"),
          ("trace-path", "带 set 条件的查询跳过无关记录的轨迹",
           "让读者看到先用 set 树枚举再取完整记录，从而理解 set 过滤为什么不是逐条比对")]),

        ("truncate 按 LUT 截断与 SMD 同步",
         "运维可以按时间点截断某个 set，早于该时间的记录在语义上消失；系统通过 SMD 让所有节点一致生效",
         [("state-diff", "截断前后记录的 void_time 与可见性",
           "让读者看到记录体还在但被标记为截断，从而理解 undo 可以恢复而不必重写数据"),
          ("sequence-diagram", "info 命令到 SMD 广播再到各节点生效的往返",
           "让读者看到所有节点接受同一操作后才切换，从而理解截断不会一边生效一边不生效"),
          ("flow-chart", "truncate 与 undo 两条命令的处理分支",
           "让读者看到 undo 复用同一 LUT 键，从而理解撤销不需要保存旧记录副本")]),

        ("冷启动与热重启的索引重建",
         "节点重启后能从设备头与持久内存恢复索引；运维看到 loading_records 变成 false 才算可服务",
         [("step-machine", "读设备头、扫 wblock、重建索引、标记就绪的推进",
           "让读者看到脏标记会触发额外校验，从而理解非正常关机后启动更慢"),
          ("state-diff", "冷启动与热重启前后的索引来源差异",
           "让读者看到热重启直接挂 arenax、冷启动逐条扫设备，从而理解两种恢复的速度与风险不同"),
          ("layer-graph", "索引持久层、设备数据层与运行内存层的关系",
           "让读者看到索引与数据分属不同持久介质，从而理解只丢设备不会丢 key 列表")]),
    ]),

    ("E 事务路由与复制一致性", [
        ("as_transaction：头体分离与协议解析",
         "每条客户端请求先被解析成 as_transaction，头 64 字节进队列、体留在线程本地，减少拷贝",
         [("struct-layout", "as_transaction 头 64 字节与体字段的分界",
           "让读者看到 keyd、origin、from 联合在头里，rsv 与结果字段在体里，从而理解入队只需要拷头部"),
          ("array-segments", "as_msg 里 fields 段与 ops 段的连续布局",
           "让读者看到 n_fields/n_ops 决定切分点，从而理解解析时先走字段再走操作"),
          ("flow-chart", "as_transaction_prepare 遇到畸形消息的失败出口",
           "让读者看到字段越界与尾部多余字节都直接拒绝，从而理解坏包不会进入事务队列")]),

        ("服务线程入队与 inline 执行",
         "服务线程把请求分派给事务线程；某些 namespace 可以直接在收包线程里执行，省一次队列跳转",
         [("arch-layers", "socket、service 线程、tsvc 队列与事务层的分层",
           "让读者看到入队接口只有少数几个，从而理解换线程模型不需要改事务代码"),
          ("timeline-gantt", "inline 与入队两条路径在时间轴上的重叠",
           "让读者看到 inline 少了排队段但占住收包线程，从而理解它不是对所有 namespace 都开"),
          ("collection-state", "每个服务线程的待处理请求队列",
           "让读者看到队列按线程分组，从而理解热点 key 不会堵住其他线程")]),

        ("proxy 转发：从错误节点到 master 的往返",
         "客户端连到任意节点都能读写；不是该分区 master 的节点把请求转发过去，再把响应送回原节点",
         [("sequence-diagram", "客户端→代理→master→代理→客户端的完整往返",
           "让读者看到代理保存原 fd 与 tid、master 只回给代理，从而理解客户端无需感知拓扑"),
          ("trace-path", "一次读在错误节点被 diverts 的路径",
           "让读者看到先按 digest 查 writable_node 再决定转发，从而理解命中本地时不产生 fabric 消息"),
          ("graph-relate", "proxy_request、g_proxy_hash 与 as_file_handle 的关系",
           "让读者看到每个转发请求在哈希里占一条、原始连接句柄挂在请求上，从而理解超时后还能找到该回谁")]),

        ("proxy 响应回送与超时清理",
         "转发请求超时后代理会给客户端回超时，同时清掉本地哈希项；运维看得到 proxy timeout 统计",
         [("sequence-diagram", "正常响应与超时两条回送路径",
           "让读者看到两条路径都走 as_proxy_send_response，从而理解客户端错误码语义一致"),
          ("collection-state", "g_proxy_hash 中在途代理请求的状态",
           "让读者看到请求按 tid 索引、带 start/end 时间，从而理解超时扫描不需要遍历全部连接"),
          ("flow-chart", "收到响应但哈希项已过期的分支",
           "让读者看到晚到的响应被丢弃而不重复回客户端，从而理解重试不会造成双份结果")]),

        ("rw_request 哈希与同 key 请求排队",
         "同一个 key 的并发写被合并到一个 rw_request 上排队，后面的请求等前者走完复制再继续",
         [("collection-state", "按 namespace+digest 索引的 rw_request 哈希与等待队列",
           "让读者看到每个 key 只有一条主请求、后续事务挂在 wait_queue，从而理解同 key 写天然串行"),
          ("struct-layout", "rw_request 与 as_transaction 头部同构的字段段",
           "让读者看到前半段能直接还原事务头、后半段才放复制状态，从而理解回调里可以低代价重建事务"),
          ("state-diff", "插入哈希成功与失败两条路径上的请求归属",
           "让读者看到失败时新请求被释放、原请求继续，从而理解重复提交不会创建第二条状态机")]),

        ("重复解析 dup_res：多副本版本裁决",
         "同一分区有多个副本时，写前会问其他副本有没有更新的版本，防止旧写把新写盖掉",
         [("sequence-diagram", "master 向其他副本发 dup-res 请求并收 ack 的往返",
           "让读者看到请求带 digest、响应带 generation 与 LUT，从而理解裁决依据是版本而不是到达顺序"),
          ("timeline-gantt", "dup_res 与随后 replica write 的先后时间线",
           "让读者看到复制写必须等裁决完成，从而理解一致性级别越高延迟越大"),
          ("matrix-grid", "generation 与 LUT 大小的四种裁决格",
           "让读者看到同 generation 时再比 LUT，从而理解平局也有确定规则")]),

        ("复制写入与 ack 等待时序",
         "master 写完后把操作发给所有从副本，等够 ack 才回客户端；某个副本慢不会阻塞其他人继续提交别的 key",
         [("sequence-diagram", "master 写本地、广播复制、收齐 ack、回客户端的往返",
           "让读者看到 dest_complete 数组逐位置位、只有全部完成才回调，从而理解 ack 策略决定持久化强度"),
          ("timeline-gantt", "本地写、网络广播与从副本落盘的时间重叠",
           "让读者看到等待窗口覆盖最慢副本，从而理解跨机房副本会拉高尾延迟"),
          ("state-diff", "复制完成前后 rw_request 的 dest_complete 与响应缓冲",
           "让读者看到响应缓冲在等 ack 期间一直留着，从而理解提前释放会让客户端丢结果")]),

        ("commit level 与 fire-and-forget 写",
         "应用可以选只等 master 完成就返回，也可以等全部副本确认；前者快但故障时可能丢刚确认的写",
         [("matrix-grid", "commit level × 副本数的返回时机格",
           "让读者看到 master-only 一行立即返回、all 一行等 ack，从而理解这是延迟与持久性的直接交换"),
          ("flow-chart", "respond_on_master_complete 成立与不成立的分支",
           "让读者看到前者直接删哈希项、后者留着等回调，从而理解两种模式的状态机寿命不同"),
          ("curve-plot", "副本数增加时两种 commit level 的延迟曲线",
           "让读者看到 all 的曲线随最慢副本上扬、master-only 基本平坦，从而理解跨机房部署常见的选择")]),

        ("读一致性级别与副本 ping",
         "应用可以选线性一致的读，也可以放宽到只读副本；系统用 ping 与重复解析确认副本是否跟上",
         [("matrix-grid", "strict/linearize/allow prole/allow unavailable 的四种读策略格",
           "让读者看到 SC_READ 两位的四种组合，从而理解放宽读不是关掉一致性而是换判定条件"),
          ("sequence-diagram", "读前 ping 与可能触发重复解析的往返",
           "让读者看到 ping 不命中才升级为 dup-res，从而理解常见路径只有一次额外往返"),
          ("flow-chart", "本地读、转发读与等待复制的分叉",
           "让读者看到 master 不满足条件时会转向存活副本，从而理解读超时不是唯一失败出口")]),
    ]),

    ("F 存储引擎与分层", [
        ("内存与 SSD 分层总览",
         "运维为 namespace 开 data-in-memory 后热数据留在内存，索引始终在内存，记录由引擎写到 SSD",
         [("layer-graph", "客户端、主索引、内存数据缓存与 SSD 数据四层",
           "让读者看到同一条记录的索引句柄能指向内存或设备，从而理解命中内存时不需要设备 I/O"),
          ("cache-hierarchy", "从索引命中到设备读的访问代价阶梯",
           "让读者看到内存命中与设备读差一个数量级，从而理解 data-in-memory 是延迟开关而不是容量开关"),
          ("state-diff", "开启 data-in-memory 前后一次读的路径变化",
           "让读者看到少一次设备读但多占内存，从而理解分层是资源交换")]),

        ("SWB 写缓冲与异步刷盘",
         "写先进入内存写缓冲，积累到阈值后由后台线程写到设备；运维看到的 write-q 深度反映刷盘跟不上写入",
         [("step-machine", "选 SWB、追加 flat 记录、满块入刷盘队列的推进",
           "让读者看到只有 master/prole SWB 之分、切换由写线程完成，从而理解同 key 覆盖不会写进两个缓冲"),
          ("space-scale", "写缓冲大小、块大小与刷盘阈值的比例",
           "让读者看到 WBLOCK_SZ 是 8MB、flush size 默认 1MB，从而理解调大缓冲会拉长掉电丢失窗口"),
          ("timeline-gantt", "前台写、后台刷盘与 post-write 的时间重叠",
           "让读者看到刷盘与新的写并行，从而理解写入延迟不直接等于设备写入时延")]),

        ("as_flat_record 与 rblock 磁盘布局",
         "运维可以直接读懂设备上的记录头：magic、rblock 数、digest、版本、有没有 key 与 bin 都写在前面",
         [("struct-layout", "as_flat_record 35 字节固定头与后随数据",
           "让读者看到 n_rblocks 占 19 位、has_* 各占一位，从而理解读记录前不必解析 bin 就知道布局"),
          ("array-segments", "固定头、key、set 名、bin 元数据与粒子负载的分段",
           "让读者看到可选段按 has_* 标志出现，从而理解短记录不会为不存在的字段留空"),
          ("state-diff", "干净关闭与异常关闭后 magic 的差异",
           "让读者看到 AS_FLAT_MAGIC_DIRTY 提示尾部可能不完整，从而理解启动时为什么要额外校验")]),

        ("rblock 分配与设备选择",
         "系统用 digest 的高位选设备、用 rblock 号定位记录；运维看到设备使用率的方差就知道分布是否均匀",
         [("space-scale", "2TiB 设备按 16 字节 rblock 切成的地址空间",
           "让读者看到 37 位 rblock_id 覆盖到 2Tb，从而理解地址位宽决定了单设备容量上限"),
          ("graph-relate", "digest 高位、device hash、rblock 与记录的对应",
           "让读者看到设备选择只用 digest 的一段，从而理解加设备后新 key 才分散过去"),
          ("trace-path", "一次设备读从 rblock_id 到文件偏移的路径",
           "让读者看到偏移由块号乘块大小得出、不需要索引表，从而理解随机读只需要一次 seek")]),

        ("defrag 与写放大控制",
         "记录被覆盖后旧块留着空洞，后台 defrag 把还活着的记录搬到新块；运维用 defrag-lwm-pct 控制回收积极度",
         [("flow-chart", "扫描 wblock、统计存活比例、决定是否回收的分叉",
           "让读者看到低于低水位才回收，从而理解调太低会频繁搬数据、调太高会浪费空间"),
          ("state-diff", "回收前后 wblock 里活记录与空洞的比例",
           "让读者看到活记录被重写到新块、旧块整体释放，从而理解空间是按块而不是按记录回收"),
          ("curve-plot", "defrag 阈值与写放大、空间利用率的两条曲线",
           "让读者看到两条曲线交叉区间就是推荐配置，从而理解阈值不是拍脑袋定的")]),

        ("shadow device 与 post-write 缓存",
         "可以配一块影子设备承接 prole 的写，master 与 prole 的写缓冲分开；运维能分别看两条队列",
         [("layer-graph", "master SWB、prole SWB 与影子设备的分层",
           "让读者看到同一条记录按角色走不同缓冲，从而理解影子设备不会影响 master 的读路径"),
          ("state-diff", "有影子设备与无影子设备时的写落点",
           "让读者看到 prole 写从主设备挪到影子设备，从而理解磁盘带宽被分摊"),
          ("timeline-gantt", "两路 SWB 刷盘的时间重叠",
           "让读者看到两路各自排队，从而理解一路慢不会直接拖住另一路")]),

        ("PMem 与 index-type 选择",
         "运维可以用持久内存放索引或数据，index-type 决定索引落在 shmem、pmem 还是 flash",
         [("layer-graph", "索引持久层、数据持久层与运行层的对应关系",
           "让读者看到 index-type 与 storage-engine 是两套独立选择，从而理解可以只用 PMem 放索引"),
          ("arch-layers", "xmem 抽象与具体介质的依赖方向",
           "让读者看到存储引擎只认 xmem 类型、不认具体设备路径，从而理解换介质不改查询代码"),
          ("matrix-grid", "index-type × storage-engine 的合法组合格",
           "让读者看到哪些组合有意义、哪些被校验拒绝，从而理解配置组合不是完全自由")]),

        ("设备头与启动恢复",
         "每个设备开头保存 header，里面记录 regime、roster  generation 与分区元数据；启动时先读它再决定扫哪些块",
         [("state-diff", "干净关闭与脏关闭后设备头字段的差异",
           "让读者看到 dirty 标志改变恢复策略，从而理解非正常关机需要额外扫描"),
          ("step-machine", "读 header、校验版本、扫 wblock 的推进",
           "让读者看到版本不匹配直接拒绝启动，从而理解旧格式设备不会被误读"),
          ("struct-layout", "设备 header 中分区元数据槽的排布",
           "让读者看到每个分区有固定槽位，从而理解恢复时不需要全盘搜索")]),

        ("容量与过载保护",
         "设备快满或写队列积压时系统提前拒绝写入，运维可以看到 overload 统计与可用百分比",
         [("curve-plot", "设备占用率升高时可用空间与写拒绝概率的变化",
           "让读者看到接近上限时拒绝率陡升，从而理解留余量比填满更重要"),
          ("space-scale", "总设备容量、已用空间与 defrag 可回收空间的比例",
           "让读者看到可用空间不等于空闲字节，从而理解高水位按可回收量算"),
          ("flow-chart", "过载检查在写事务入口的分支",
           "让读者看到过载直接回 DEVICE_OVERLOAD 而不进队列，从而理解拒绝保护的是整个节点")]),
    ]),

    ("G 查询、扫描、二级索引与批处理", [
        ("query job 的分区切片与执行",
         "用户发起一次全表查询后，系统把 4096 个分区分配给若干工作线程，每个线程按分区独立扫",
         [("collection-state", "as_query_pid 数组里已请求与待处理的分区状态",
           "让读者看到每个 pid 有 requested 与 resume 标记，从而理解中断后可以从断点继续"),
          ("matrix-grid", "工作线程 × 分区的切片分配表",
           "让读者看到每个分区只归一个线程、覆盖全部 4096，从而理解查询不会漏分区也不会重复扫"),
          ("sequence-diagram", "请求线程、query manager 与工作线程的往返",
           "让读者看到 job 建好后由线程池推进、完成后汇总，从而理解长查询不占客户端连接")]),

        ("短查询与长查询的分区保留",
         "系统区分短查询和长查询：短查询一次性预留分区，长查询边走边放锁，避免长期占住分区",
         [("state-diff", "短查询与长查询在同一分区上的预留范围差异",
           "让读者看到长查询只保留当前 pid，从而理解它不会长期挡住写"),
          ("timeline-gantt", "长查询跨多个分区时段与写请求的时间重叠",
           "让读者看到写可以在查询已离开的分区上继续，从而理解 relax 开关的意义"),
          ("flow-chart", "根据 is_short 与 relax 选择预留策略的分支",
           "让读者看到 relax 只对长查询生效，从而理解误配不会改变短查询语义")]),

        ("二级索引的构建与写入维护",
         "运维可以为 bin 建二级索引，用户按等值或范围查时不用全表扫；写入时索引同步更新",
         [("layer-graph", "主记录、二级索引树与 arena 的三层关系",
           "让读者看到索引项是单独节点、回指主记录槽，从而理解索引更新不需要搬记录本体"),
          ("tree-ops", "插入 bin 值时更新对应 sindex 树的路径",
           "让读者看到先删旧键再插新键，从而理解覆盖写不会留下幽灵条目"),
          ("graph-relate", "sindex、set、bin 与主索引的引用",
           "让读者看到索引定义挂在 namespace 上、条目按 set 区分，从而理解同名 bin 在不同 set 可各自建索引")]),

        ("二级索引查询与范围条件",
         "应用可以用数字化或字符串范围条件走二级索引，系统先定位索引项再回主索引取完整记录",
         [("trace-path", "一次范围查询走索引树并回表取记录的轨迹",
           "让读者看到先枚举索引键再按引用取记录，从而理解范围过滤的代价集中在索引侧"),
          ("struct-layout", "as_query_range 的数值与 Geo 两种表示",
           "让读者看到 range 里 union 按类型选、blob stub 用于字符串前缀，从而理解不同类型的比较函数不同"),
          ("flow-chart", "索引命中后仍需谓词过滤的分支",
           "让读者看到索引只能缩候选集、最终还要比对，从而理解误选索引不一定更快")]),

        ("sindex GC 与 arena 回收",
         "删除或更新记录后二级索引里的旧条目由后台 GC 回收；运维能看到 GC 周期与索引占用",
         [("collection-state", "sindex arena 中在用块与待回收块",
           "让读者看到 arena 按元素大小切块、整块回收，从而理解 GC 粒度不是单条索引项"),
          ("timeline-gantt", "索引更新、GC 扫描与前台查询的时间重叠",
           "让读者看到 GC 分批处理、不长时间独占 arena，从而理解查询不会因为 GC 整体停住"),
          ("space-scale", "SI_ARENA_ELE_SZ 与单条索引项的容量账",
           "让读者看到固定 4096 字节节点能装多少项，从而理解索引内存估算方式")]),

        ("聚合与后台 UDF 查询",
         "应用可以在服务端跑聚合 UDF 或后台 ops 任务，把中间结果在节点内归并后再回传",
         [("arch-layers", "query job、UDF 执行与 Lua 模块的分层",
           "让读者看到查询层只产出记录流、UDF 层消费，从而理解聚合逻辑不侵入存储"),
          ("sequence-diagram", "后台任务从发起、分片执行到汇总的往返",
           "让读者看到后台任务不占客户端连接，从而理解长时间任务要用 info 监控"),
          ("graph-relate", "query type 与对应 job 启动函数的关系",
           "让读者看到 basic/aggr/UDF-bg/ops-bg 各有入口，从而理解新增任务类型不必改公共路径")]),

        ("batch 批处理请求",
         "应用可以把多个 key 的读写装进一个 batch 请求，服务端拆成子事务并发处理再按原序回结果",
         [("collection-state", "batch 缓冲区池与线程队列的当前占用",
           "让读者看到缓冲区满了会拒绝新 batch，从而理解 batch_max_buffers_per_queue 是保护点"),
          ("sequence-diagram", "batch 父请求拆子事务并发处理再汇总的往返",
           "让读者看到子事务仍走普通事务路径，从而理解 batch 不是另一套存储逻辑"),
          ("space-scale", "batch 请求大小与缓冲区分段的容量关系",
           "让读者看到大请求拆多块、小请求共享块，从而理解单块大小的取舍")]),

        ("表达式谓词与过滤",
         "应用可以给读写和查询附加表达式，服务端在返回前逐条过滤；条件写也能用表达式限制哪些 bin 可改",
         [("tree-ops", "表达式解析成操作树后求值的轨迹",
           "让读者看到 op table 把字符串映射到构建与求值函数，从而理解未知表达式在解析期失败"),
          ("flow-chart", "读路径与写路径上应用表达式的分支",
           "让读者看到读过滤只影响结果、写过滤会拒绝整个操作，从而理解同一个表达式语义不同"),
          ("state-diff", "表达式过滤前后返回记录集合的差异",
           "让读者看到记录体没变只是结果被筛掉，从而理解表达式不产生副作用")]),
    ]),

    ("H XDR、UDF 与运维", [
        ("XDR 数据中心与 seed 配置",
         "运维可以配多个远端数据中心和 seed 节点，本地写按配置传到远端，实现跨机房容灾",
         [("graph-relate", "本地 namespace、DC、seed 与远端 namespace 的对应",
           "让读者看到 DC 下可挂多个 namespace 配置、各有自己的 remote namespace，从而理解改名映射在哪里做"),
          ("struct-layout", "as_xdr_dc_cfg 与 as_xdr_dc_ns_cfg 的字段分层",
           "让读者看到 bin policy、压缩、节流都在 ns 级，从而理解不同 namespace 可以走不同策略"),
          ("space-scale", "DC 数量、seed 数量与恢复线程预算",
           "让读者看到 AS_XDR_MAX_DCS 与 recovery threads 上限，从而理解多 DC 部署的资源账")]),

        ("XDR 提交队列与跨 DC 发送",
         "写提交后进入 XDR 队列，由发送线程批量送到远端；队列满时写会被挡住而不是悄悄丢复制",
         [("flow-chart", "写提交、过滤、入队、发送的分支",
           "让读者看到 hot key 与 ship 策略在入队前生效，从而理解过滤失败不会进队列"),
          ("collection-state", "XDR 事务队列里待发送与重试中的条目",
           "让读者看到队列有上限、重试条目单独标记，从而理解远端故障会积累队列"),
          ("sequence-diagram", "本地节点到远端 seed 的批量发送往返",
           "让读者看到一次消息带多条记录、远端按条回状态，从而理解带宽与确认粒度可配")]),

        ("XDR bin policy 与压缩过滤",
         "运维可以只发变化的 bin、指定 set 或跳过某些 bin；大记录可以先压缩再跨 DC 发送",
         [("matrix-grid", "bin policy 五种取值与发送内容的对照格",
           "让读者看到 ONLY_CHANGED 与 ALL 的差别，从而理解选错策略会让远端缺字段"),
          ("state-diff", "过滤前后某条记录被发送的 bin 集合",
           "让读者看到没变化的 bin 不再占用带宽，从而理解增量复制的收益来源"),
          ("curve-plot", "压缩阈值与带宽、CPU 占用的取舍",
           "让读者看到阈值越低压缩比越高但 CPU 涨得越快，从而理解默认值是折中")]),

        ("XDR hot key 与版本发送策略",
         "同一个 key 短时间内被反复改时系统会合并版本，避免把中间态都发到远端；运维可调合并窗口",
         [("timeline-gantt", "hot key 窗口内多次写被合并的时间线",
           "让读者看到窗口内只发最后一版，从而理解远端最终一致但可能跳过中间值"),
          ("state-diff", "合并前后提交版本序列的差异",
           "让读者看到 prev_lut 参与判定、旧版本被折叠，从而理解乱序到达也能收敛"),
          ("curve-plot", "hot key 窗口长度与远端延迟、带宽的曲线",
           "让读者看到窗口调大省带宽但远端更新更晚，从而理解该参数按业务容忍度选")]),

        ("UDF Lua 注册与执行",
         "运维可以把 Lua 文件注册到集群，应用按名字调用；执行在存储节点本地进行，避免把大记录搬回客户端",
         [("arch-layers", "客户端调用、UDF 子系统与 Lua 模块的分层",
           "让读者看到注册文件由 udf_cask 管理、执行时按需加载，从而理解更新脚本不需要重启节点"),
          ("sequence-diagram", "注册文件、调用 KVS UDF 与返回结果的往返",
           "让读者看到 UDF 事务走与普通写相同的分区预留，从而理解它也能被代理转发"),
          ("graph-relate", "udf_record、as_record 与 bin 修改的关系",
           "让读者看到 UDF 拿到的是记录视图、最终仍落到普通 bin 修改，从而理解事务语义一致")]),

        ("集合数据类型与表达式的运维面",
         "map/list 等复杂类型以粒子形式存进 bin，运维查看到的统计里能看到它们的体积与操作次数",
         [("tree-ops", "list/map 嵌套元素定位的路径",
           "让读者看到 CDT 操作按上下文逐层下切，从而理解深层修改不需要整对象反序列化到客户端"),
          ("space-scale", "map 与 list 粒子在 bin 数据区的体积占比",
           "让读者看到集合类型比整数大得多，从而理解记录大小上限更容易被触发"),
          ("state-diff", "一次 list append 前后粒子字节的变化",
           "让读者看到只追加一段且 bin 头长度更新，从而理解原地修改的边界条件")]),

        ("health、stats 与 info 观测",
         "运维可以用 info 看节点延迟离群、namespace 统计与直方图；异常节点被标成 outlier 便于定位",
         [("graph-relate", "health、stats、ticker 与 info 回调的引用",
           "让读者看到各模块各自注册统计项、info 统一汇总，从而理解新增指标不必改前端"),
          ("curve-plot", "节点延迟分布与离群判定的阈值线",
           "让读者看到超过阈值的节点进 outlier 列表，从而理解告警阈值来自统计而不是固定猜值"),
          ("collection-state", "一个采样周期内累积的延迟与节点计数样本",
           "让读者看到样本按 namespace 与设备分别累加，从而理解热点定位能细到单个设备")]),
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
