# -*- coding: utf-8 -*-
"""memcached 的特性清单与图规划（wiki v2）。

**这份文件与 leveldb_features.py / lmdb_features.py / sqlite_vec_features.py /
hnswlib_features.py / faiss_hnsw_features.py 同构但条目零复用**：可迁移的只有
三条颗粒度判据与 17 类骨架，特性条目一条都没有搬。memcached 是**纯内存缓存**，
不是持久化存储引擎——没有 WAL、没有 SSTable、没有 B+ 树、没有 compaction。
它的主线是「slab 分配器把内存切成 slab class → 每 class 的 1MB 页切成固定
大小 chunk → item 挂在 LRU 双链与 hash 链上 → 多线程 libevent 收发 → 过期
与逐出由惰性删除 + LRU 分段 + crawler 后台协同完成」。卡点集中在 slab 分级
与切块、item header 的字段挤压、hash 桶的在线迁移、LRU 四段的搬运、协议
24 字节头、CQ 与 conn 状态机。

源码锚点（实测自 D:\\opensource-repos\\key-value\\memcached，行数两种口径都记，
格式为「总行数 / 非空行数」）：
  memcached.c              6,273 / 5,763 —— main、settings 解析、信号、stats 汇总、
                              do_store_item、do_add_delta、conn 状态机 drive_machine
  memcached.h              1,114 / 1,004 —— settings/_stritem/conn/LIBEVENT_THREAD/
                              mc_resp 全部核心结构定义与 ITEM_* 宏
  proto_parser.c           1,881 / 1,701 —— mcp_parser_t 统一解析器、get/set/math/touch
  items.c                  1,774 / 1,610 —— item 分配/link/unlink/LRU 四段/maintainer
  proto_text.c             1,673 / 1,535 —— 文本协议解析与 process_command_ascii 分派
  storage.c                1,617 / 1,477 —— 可插拔存储后端与异步 IO 回调
  proto_bin.c              1,346 / 1,191 —— 二进制协议 try_read_command_binary/
                              dispatch_bin_command、24 字节头校验
  thread.c                 1,158 / 1,013 —— CQ 命令队列、worker libevent、通知管道、
                              item_alloc/store_item/add_delta 包装
  logger.c                 1,151 / 1,019 —— 每 worker bipbuf、logger 线程、watcher 推送
  crawler.c                1,004 /   896 —— LRU crawler 四类模块与后台扫描线程
  slabs.c                    836 /   723 —— slabs_init/预分配/新页/freelist/页移交
  slabs_mover.c              818 /   743 —— slab 页在 class 间搬运的后台线程
  crc32c.c                   513 /   456 —— CRC-32C 硬件/软件两条计算路径
  protocol_binary.h          470 /   427 —— magic/opcode/状态字与 24 字节头联合体
  assoc.c                    369 /   321 —— hash 桶数组、链地址、expand_table 后台迁移
  util.c                     324 /   285 —— safe_strtol/safe_strtoull 安全数值解析
  hash.c                      33 /    29 —— jenkins/murmur3/xxh3 三种 hash 可切换
  以上为核心文件；clone-ready-projects.md / SCALE.yml 登记全仓
  54,180 行 / 123 源码文件 / T1-小档 / 目标 30–45 页。本清单 41 条。

**与 leveldb / lmdb 的对照**：
  - 同构可复用的只有图的形状：leveldb 的 skiplist Arena entry ≈ 这里的 item
    header 字段挤压（struct-layout）；leveldb 的 32KB log 分块 ≈ 这里的 1MB slab
    页切 chunk（space-scale + array-segments）；leveldb 的 writers_ 队列 ≈ 这里的
    CQ 队列（collection-state）；lmdb 的 mdb_page 页级布局 ≈ 这里的 slabclass_t
    字段账（struct-layout）——但两者都没有 LSM 层、B+ 树与 COW。
  - memcached 独有、两个存储引擎都没有的：slab class 按 chunk 大小分级与
    slabs_preallocate；item 的 LRU 双链 + hash 链双重身份；HOT/WARM/COLD/TEMP
    四段 LRU 与 maintainer juggle；LRU crawler 后台清理；assoc 的扩容桶迁移；
    文本/二进制双协议与 24 字节二进制头；主线程 accept + worker libevent + CQ
    通知的线程模型；CAS token 与 incr/decr/touch/append/prepend/flush_all。
  - 特别提醒：memcached 自己有 LRU / hash / CAS / slab / freelist（slabs.c 的
    split_slab_page_into_freelist）/ CRC，这些不是串词；但 leveldb 的
    LSM/WAL/SSTable/compaction/MANIFEST/bloom 与 lmdb 的 B+ 树/COW/mmap
    在 memcached 里根本不存在，写了就是抄错项目。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字
（跨多文件、多次状态跃迁的机制链），不看挂了几张图。
"""

# 深页白名单：机制链长、失败模式多、必须跨三四个文件才能讲清。
DEEP = {
    "后台 daemon 化与信号：优雅退出、重载与热升级",
    "一条 stats 命令如何汇总各线程各 slab 的计数",
    "slab class 分级：按 chunk 大小把内存切成若干级",
    "一个 1MB slab 页如何切成固定大小的 chunk",
    "slabs_clsid：一次请求选哪一级 chunk",
    "slabs_init 与 slabs_preallocate：启动时一次性圈住内存",
    "从 freelist 取还与归还 chunk：do_slabs_alloc / do_slabs_free",
    "item 结构：header + key + flags + CAS + value 的挤压排布",
    "item 的两种链表身份：LRU 双链与 hash 链",
    "do_item_link / do_item_unlink / do_item_replace：一次挂载与替换",
    "四段 LRU（HOT/WARM/COLD/TEMP）：一个新 item 落到哪",
    "LRU 逐出：lru_pull_tail 从尾部找可逐出的 item",
    "LRU maintainer 的 juggle：在四段之间搬运",
    "LRU crawler：后台扫描并回收过期 item",
    "过期时间 exptime 与惰性删除：一次 get 里的判定",
    "动态扩容：assoc_start_expand 与后台迁移线程",
    "文本协议：一行命令的解析与分派",
    "CAS：check-and-set 唯一 token 与并发更新",
    "主线程 accept + worker libevent 循环：连接如何被分摊",
    "CQ 命令队列：一个新连接如何交给 worker",
    "conn 状态机：一次请求在各状态间流转",
    "一次 get 的完整查找路径",
    "一次 set 的完整写入路径",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 启动、配置与观测", [
        ("用命令行参数启动一个缓存服务：settings 全局配置的来源",
         "运维可以用 -m/-t/-f/-U 等参数圈定内存、线程、增长因子与 UDP 端口，所有参数汇入同一个 settings 结构",
         [("struct-layout", "settings 结构里容量、网络、调优三组字段的分段",
           "让读者看到 maxbytes/num_threads/factor 与 hashpower_init/lru_crawler 分列在同一结构里，从而理解哪些参数改错会直接开不了服务、哪些只影响运行期行为"),
           ("arch-layers", "main、settings 解析、各子系统初始化的依赖方向",
           "让读者看到 main 先解析 settings 再依次拉起 slabs/assoc/thread，从而理解为什么配置必须先于任何子系统就位"),
           ("flow-chart", "safe_strtol / safe_strtoull 解析失败时的退出分支",
           "让读者看到非法数值会让 usage 打印并返回错误而不是静默取零，从而理解拼写错的参数不会被当成合理默认值"),
           ("curve-plot", "maxbytes 从 64MB 增大到 4GB 时的可存 item 数与逐出压力",
           "让读者看到内存越大单级 slab 页数越多但逐出触发越晚，从而理解内存上限实际在调命中率与回收成本")]),

        ("后台 daemon 化与信号：优雅退出、重载与热升级",
         "运维可以后台启动服务，用 SIGTERM 平滑退出、SIGHUP 重载证书、SIGUSR1 触发热升级而不丢连接",
         [("flow-chart", "SIGINT/SIGTERM/SIGHUP/SIGUSR1 四条信号处理分支",
           "让读者看到不同信号分别进入 sig_handler、sighup_handler 与 sig_usrhandler，从而理解为什么有的信号停机有的只做热动作"),
           ("state-diff", "收到 SIGTERM 前后 accepting_conns 与监听状态的变化",
           "让读者看到优雅退出先关监听再排空连接，从而理解为什么不会把在途请求硬切断"),
           ("sequence-diagram", "SIGHUP 从信号处理器到 TLS 证书重载的往返",
           "让读者看到 sig_hup 只置标志、真正重载在主循环里完成，从而理解信号处理器里不做重活的原因"),
           ("timeline-gantt", "热升级期间旧进程与新进程接管监听的时间重叠",
           "让读者看到热升级依赖内存文件而非磁盘落盘，从而理解重启恢复的是缓存状态而不是数据库日志")]),

        ("一条 stats 命令如何汇总各线程各 slab 的计数",
         "运维可以用一条 stats 命令看到全局命中率、连接数与各线程累计的 get/set 次数",
         [("graph-relate", "thread_stats、slab_stats 与全局 stats_state 的聚合关系",
           "让读者看到每线程各持一份 thread_stats 再由 threadlocal_stats_aggregate 汇总，从而理解为什么读计数无需全局锁"),
           ("collection-state", "一次汇总时各线程 stats 缓冲此刻的内容",
           "让读者看到 per-thread 计数器只在快照时被读取，从而理解多核下统计为什么不会互相覆盖"),
           ("flow-chart", "stats / stats items / stats slabs 三类子命令的分支",
           "让读者看到不同子命令分别落到 server_stats、item_stats 与 slabs_stats，从而理解一条命令为何能拼出多张表"),
           ("state-diff", "汇总前后各线程计数器与输出缓冲的变化",
           "让读者看到汇总只读不改、重置另行处理，从而理解 stats 命令本身不会污染累计值")]),

        ("用 stats slabs 看每个 slab class 的分配账",
         "运维可以用 stats slabs 观察每一级 chunk 大小、已分配页数与命中次数，判断内存是否被某一级吃掉",
         [("space-scale", "各级 slab class 的 chunk_size 与 perslab 反向关系",
           "让读者看到 chunk 每翻一级每页能切的块数就下降，从而理解大对象级为什么会先耗尽内存"),
           ("struct-layout", "slabclass_t 里 size/perslab/sl_curr/slabs 的字段含义",
           "让读者看到配置字段与运行时计数字段混排在同一结构里，从而理解这个结构为何既是参数也是状态"),
           ("matrix-grid", "各 slab class 与 total_pages/chunks_per_page/get_hits 的对照格",
           "让读者看到同一级同时有容量与命中两个维度，从而理解只看页数会误判冷热分布"),
           ("state-diff", "两次采样之间某一级 total_pages 与 free_chunks 的变化",
           "让读者看到页数只增不减而空闲块随请求波动，从而理解 why 内存碎片要靠页移交而不是释放单块")]),

        ("logger 与 watcher：把事件流推给订阅者",
         "运维可以用 watch 命令订阅取/存/逐出/连接事件，实时看到逐条 key 的操作而不改代码",
         [("arch-layers", "每 worker 的 bipbuf、logger 线程与 watcher 三层缓冲",
           "让读者看到 worker 只写本地 bipbuf、logger 线程统一抽取再分发，从而理解打日志为什么不会阻塞请求线程"),
           ("collection-state", "watchers 数组与每个 watcher 的 bipbuf 此刻装了什么",
           "让读者看到按 flags 过滤后同一事件只进匹配的 watcher，从而理解订阅不同事件类型的连接互不干扰"),
           ("sequence-diagram", "worker、logger 线程与 watcher 之间的数据搬运",
           "让读者看到 logger 线程用 poll 决定何时 flush，从而理解慢消费者只会丢自己的日志而不拖慢服务端"),
           ("timeline-gantt", "多个 worker 写缓冲与 logger 线程抽取的时间重叠",
           "让读者看到抽取是轮询而非逐条推送，从而理解日志延迟与吞吐的取舍点")]),

        ("热重启：用内存文件恢复运行期状态",
         "运维可以用 SIGUSR1 触发热升级，让新进程接管缓存而不经过磁盘持久化",
         [("step-machine", "从信号到 dump 内存再到新进程 load 的推进",
           "让读者看到 restart_register 的回调在退出前写出状态，从而理解热升级保存的是运行期快照而不是写日志"),
           ("state-diff", "重启前后 hashpower、cas_id 与 item 集合的变化",
           "让读者看到 hash 幂次与 CAS 计数被显式保存，从而理解重启后 token 不会与旧值冲突"),
           ("graph-relate", "meta、restart 回调与 slabs/assoc 状态的对应关系",
           "让读者看到每类状态各自注册保存与加载回调，从而理解新增可重启状态必须成对注册")]),
    ]),

    ("B Slab 内存分配", [
        ("slab class 分级：按 chunk 大小把内存切成若干级",
         "开发者写入任意大小的 value 都能落进最接近的 slab class，而不必自己管理内存池",
         [("space-scale", "从 96 字节起按 factor 递增的 chunk_size 阶梯",
           "让读者看到相邻两级按 factor 放大且都按 CHUNK_ALIGN_BYTES 对齐，从而理解小对象不会浪费整块大 chunk"),
           ("struct-layout", "slabclass 数组中每一级占用的字段宽度",
           "让读者看到 64 级上限由 slabs_clsid 的 6 位编码决定，从而理解 class 数量为什么不能无限增加"),
           ("step-machine", "slabs_init 里从 chunk_size 起步逐轮乘 factor 的推进",
           "让读者看到每轮先算 perslab 再决定要不要进下一级，从而理解分级是启动时一次算好的而不是按需生长"),
           ("curve-plot", "factor 从 1.1 增到 2.0 时内部碎片与级数的反向变化",
           "让读者看到因子越大级数越少但每级浪费越多，从而理解默认 1.25 是碎片与表面积的折中")]),

        ("一个 1MB slab 页如何切成固定大小的 chunk",
         "运维可以理解为什么每个 slab class 只能存固定上限的 value，超过就换到更大的一级",
         [("space-scale", "一个 slab 页内 chunk 与末尾剩余空间的切分",
           "让读者看到页大小固定而 perslab 由 chunk_size 整除得出，从而理解余下不足一块的空间就是本级的结构性浪费"),
           ("array-segments", "页内第 0 到第 perslab-1 个 chunk 的等长分段",
           "让读者看到每块起点是页基址加序号乘 chunk_size，从而理解 freelist 为什么可以直接用下标回收"),
           ("step-machine", "split_slab_page_into_freelist 把新页挂进 slots 的过程",
           "让读者看到整页先切成等长块再逐块 do_slabs_free，从而理解新页加入后立即可被任意请求复用"),
           ("state-diff", "切分前后页内字节与 sl_curr 计数的变化",
           "让读者看到切分只改空闲链不改已分配块，从而理解分配中的 item 不会被页切分挪动")]),

        ("slabclass_t 的字段：配置、指针与计数挤在一个结构里",
         "开发者可以读懂 stats slabs 的每个数字来自哪个字段，而不靠猜",
         [("struct-layout", "slabclass_t 的 size/perslab/slots/sl_curr/slabs/slab_list 排布",
           "让读者看到配置字段、空闲链指针与页数计数相邻声明，从而理解这个结构为何同时承担参数与运行时账本"),
           ("graph-relate", "slabclass 数组、slots 空闲链与 slab_list 页数组的指向",
           "让读者看到每级各持一条空闲链与一张页指针表，从而理解不同级之间不会共用空闲块"),
           ("collection-state", "某一级 slots 链此刻挂了哪些空闲 chunk",
           "让读者看到 sl_curr 随分配与释放增减，从而理解空闲链为空并不等于内存耗尽"),
           ("state-diff", "一次分配前后 sl_curr 与 slots 头指针的变化",
           "让读者看到只弹出一个块、其余链保持不动，从而理解 slab 分配的常数时间从何而来")]),

        ("slabs_clsid：一次请求选哪一级 chunk",
         "应用写入一条键值时，系统自动把它放进能容纳它的最小 chunk 级",
         [("flow-chart", "slabs_clsid 从 1 级向上逐轮比较的分支",
           "让读者看到循环在 size 大于当前级 chunk_size 时继续，从而理解大于最大级的请求会被判为过大"),
           ("trace-path", "一个 300 字节 value 逐级比较直到命中的轨迹",
           "让读者看到比较只走 class 链不走 hash 或 LRU，从而理解定级发生在分配之前"),
           ("matrix-grid", "value 长度区间与 slab class 编号的映射格",
           "让读者看到每个区间只对应唯一一级且区间按 factor 拉开，从而理解边界值会跳到下一级而非共享"),
           ("curve-plot", "value 长度逼近某级上限时内部碎片比例的变化",
           "让读者看到越接近上限利用率越高、刚过上限就整级跳变，从而理解按 8 字节对齐带来的锯齿")]),

        ("slabs_init 与 slabs_preallocate：启动时一次性圈住内存",
         "运维可以用 -m 限定进程总内存，并选择启动时预分配以避免运行期 malloc 抖动",
         [("step-machine", "slabs_init 计算各级参数再按 prealloc 决定是否预分配的推进",
           "让读者看到预分配发生在任何请求之前，从而理解打开预分配后内存占用一开始就是满的"),
           ("flow-chart", "外部内存、reuse_mem 与 prealloc 三条初始化路径",
           "让读者看到有外部内存基址时跳过自身分配，从而理解热重启可以复用同一段内存"),
           ("space-scale", "maxbytes 在各级 slab 与全局页池之间的分配比例",
           "让读者看到预分配把所有页先塞进全局池再按需改级，从而理解页池是跨级复用的缓冲"),
           ("timeline-gantt", "预分配阶段与首个请求到达的时间关系",
           "让读者看到预分配成本集中在启动时，从而理解它换来的是稳态延迟更平稳")]),

        ("从 freelist 取还与归还 chunk：do_slabs_alloc / do_slabs_free",
         "应用每次 set 与 delete 背后都是一次 chunk 的借还，系统保证已借出的块不会被别人复用",
         [("collection-state", "do_slabs_alloc 从 slots 弹出与 do_slabs_free 压回的瞬间",
           "让读者看到借还都只动链头与 sl_curr，从而理解高频 set/delete 不会退化成扫描"),
           ("step-machine", "空闲链为空时 do_slabs_newslab 申请新页的推进",
           "让读者看到先尝试全局页池再 malloc 新页，从而理解内存上限在哪一步被真正卡住"),
           ("state-diff", "分配前后槽位状态与 mem_malloced 的变化",
           "让读者看到复用空闲块不增加已分配字节数，从而理解 slabs 层面的「分配」不等于向系统要内存"),
           ("flow-chart", "SLABS_ALLOC_NO_NEWPAGE 标志下拒绝新建页的分支",
           "让读者看到某些调用明确要求不许扩页，从而理解逐出路径不会在回收途中又去申请内存")]),

        ("slab 页在 class 之间移交：slabs_reassign 与 slab_automove",
         "运维可以打开 slab_reassign 让空闲页从冷门级搬到热门级，缓解某一级撑爆而其他级空转",
         [("graph-relate", "源级、目标级、全局页池与搬页线程的指向关系",
           "让读者看到页从源级摘下再挂到目标级，从而理解搬页只改元数据和页内切分而不搬动单个 item"),
           ("step-machine", "选源级、锁页、逐 chunk 迁移、最终提交的推进",
           "让读者看到只有整页完成后才更新两级计数，从而理解中途失败不会留下半归属的页"),
           ("state-diff", "移交前后两级 total_pages 与可用 chunk 的变化",
           "让读者看到源级减一页目标级加一页且总内存不变，从而理解这是再平衡不是扩容"),
           ("timeline-gantt", "搬页线程与前台 get/set 并发执行的时间重叠",
           "让读者看到搬页需要对 item 逐个加锁并可能跳过被引用块，从而理解它为什么是后台任务")]),
    ]),

    ("C Item、LRU 与逐出", [
        ("item 结构：header + key + flags + CAS + value 的挤压排布",
         "开发者可以读懂一条缓存记录为什么只占一个固定头加变长尾，而不是一条数据库行",
         [("struct-layout", "_stritem 的 next/prev/h_next/time/exptime/nbytes/refcount/flags 排布",
           "让读者看到双链指针与 hash 指针同时出现在头部，从而理解一个 item 为何能同时属于两条组织"),
           ("array-segments", "data 柔性数组之后依次排列的可选 CAS、key、flags 与 value",
           "让读者看到 CAS 与 flags 按 it_flags 位决定是否出现，从而理解同一结构能表达有无 token 两种记录"),
           ("space-scale", "固定 32 字节头与变长尾在 chunk 中的占比",
           "让读者看到小 value 时头部开销占比很高，从而理解 KEY_MAX_LENGTH 与 chunk 对齐的意义"),
           ("state-diff", "开 CAS 与不开 CAS 两条记录在同一 chunk 内的布局差",
           "让读者看到仅多 8 字节 CAS 就改变后续字段起点，从而理解 ITEM_key/ITEM_data 宏为何按位计算偏移")]),

        ("item 的两种链表身份：LRU 双链与 hash 链",
         "开发者可以理解为什么按 key 查找与按新旧逐出能在同一次请求里各自完成",
         [("graph-relate", "LRU 双链、hash 桶链与 item 三重身份的指向",
           "让读者看到 next/prev 串起新旧、h_next 串起同桶冲突，从而理解改一条链不会影响另一条"),
           ("collection-state", "一个 hash 桶此刻挂了哪些 item、LRU 头尾各是谁",
           "让读者看到桶内是链地址法而 LRU 是双向链，从而理解冲突多时只影响查找不影响逐出"),
           ("struct-layout", "slabs_clsid 低位编码 class、高位编码 LRU 段",
           "让读者看到 ITEM_clsid 与 ITEM_lruid 从同一字节按位掩码取出，从而理解一个字节为何能表达两级信息"),
           ("state-diff", "一次 get 之后 item 在 LRU 链与 hash 链上的位置差",
           "让读者看到 hash 链不变而 LRU 位置可能被 bump，从而理解命中只改变新旧不改变归属")]),

        ("do_item_link / do_item_unlink / do_item_replace：一次挂载与替换",
         "应用一次 set 背后是把新 item 同时挂进 hash 与 LRU，并保证旧版本被安全摘除",
         [("step-machine", "link 时先做 item_link_q 再挂 hash 链的推进",
           "让读者看到 LRU 与 hash 两步都成功才算挂载完成，从而理解中途失败的 item 不会被查到"),
           ("state-diff", "replace 前后 hash 桶指针与 LRU 链上的新旧 item",
           "让读者看到桶头指针从旧 item 换到新 item，从而理解覆盖写为什么对读者是原子的"),
           ("flow-chart", "link 遇到超过 maxbytes 时的逐出分支",
           "让读者看到 link 失败会触发 lru_pull_tail 再重试，从而理解内存上限在挂载点而不是分配点生效"),
           ("trace-path", "一次 add 命中已有 key 后走 NOT_STORED 的轨迹",
           "让读者看到 add 在 hash 查找阶段就返回而不是替换，从而理解 set/add/replace 语义分叉在哪一步")]),

        ("四段 LRU（HOT/WARM/COLD/TEMP）：一个新 item 落到哪",
         "开发者可以理解刚写入的 key 与反复命中的 key 为什么被分开管理，短暂 TTL 又单独成段",
         [("space-scale", "HOT/WARM/COLD/TEMP 四段在每级 slab 中的容量比例",
           "让读者看到 hot_lru_pct 与 warm_lru_pct 切走固定份额，从而理解剩余空间才留给 COLD"),
           ("collection-state", "某级 slab 下四条 LRU 链此刻各挂了哪些 item",
           "让读者看到每段各有头尾与独立锁，从而理解 bump 时只需锁一条链"),
           ("flow-chart", "按 exptime 与 ITEM_ACTIVE 决定落 TEMP/HOT/COLD 的分支",
           "让读者看到短 TTL 直接进 TEMP 且新 item 默认进 HOT，从而理解一次性 key 不会污染主 LRU"),
           ("state-diff", "item 从 HOT 被命中后移到 WARM 的字段变化",
           "让读者看到只改 slabs_clsid 高位与 ITEM_ACTIVE 位，从而理解段间搬运不复制 value")]),

        ("LRU 逐出：lru_pull_tail 从尾部找可逐出的 item",
         "系统在内存不足时自动淘汰最久未用的 item，让新写入可以继续而不报错",
         [("trace-path", "从 COLD 尾部逐个检查 refcount 与 exptime 的轨迹",
           "让读者看到被引用中的 item 被跳过，从而理解并发读取中的 key 不会被中途淘汰"),
           ("flow-chart", "LRU_PULL_EVICT / CRAWL_BLOCKS / RETURN_ITEM 三类标志分支",
           "让读者看到逐出与 crawler 走同一段代码但标志不同，从而理解一次性扫描与回收共用机制"),
           ("collection-state", "尾部候选链此刻的可逐出与不可逐出 item",
           "让读者看到 ITEM_FETCHED 与 ITEM_ACTIVE 决定去留，从而理解只在内存压力下才激进逐出"),
           ("state-diff", "逐出前后该 item 的 hash 链、LRU 链与 refcount",
           "让读者看到逐出同时摘两条链并归还 chunk，从而理解淘汰不会留下悬空 hash 指针")]),

        ("LRU maintainer 的 juggle：在四段之间搬运",
         "运维可以打开 lru_maintainer 让后台线程持续把 HOT/WARM 溢出的 item 推到 COLD",
         [("timeline-gantt", "maintainer 线程、crawler 与前台请求的时间重叠",
           "让读者看到 maintainer 周期唤醒各 slab class，从而理解搬运是渐进的不是一次全扫"),
           ("state-diff", "一轮 juggle 前后四段各自 sizes_bytes 与尾部年龄",
           "让读者看到超限段尾部被推向下一段，从而理解 juggle 实际在调段间水位"),
           ("step-machine", "逐 class 计算 total_bytes 再调用 lru_pull_tail 的推进",
           "让读者看到先算总字节再决定搬多少，从而理解百分比阈值为什么按字节而非按条数"),
           ("flow-chart", "lru_maintainer_crawler_check 决定是否拉起 crawler 的分支",
           "让读者看到过期比例超阈值才触发 crawler，从而理解后台清理不会每轮都全扫")]),

        ("LRU crawler：后台扫描并回收过期 item",
         "运维可以用 lru_crawler 命令主动清理过期项，或让自动 crawler 周期性回收",
         [("sequence-diagram", "crawler 模块、LRU 链与 hash 迭代器之间的往返",
           "让读者看到 crawler 借 crawler 结构伪装成 item 挂进尾链，从而理解它能复用 LRU 遍历代码"),
           ("collection-state", "crawlers 数组此刻为哪几个 class 启动了子扫描",
           "让读者看到每个 class 一个剩余计数，从而理解扫描可以分批不阻塞请求"),
           ("trace-path", "crawler_expired_eval 检查一条 item 是否过期的轨迹",
           "让读者看到先取 refcount 再判 exptime 与 flushed，从而理解并发下的误删被避免"),
           ("state-diff", "一次 crawl 前后 reclaimed/unfetched/checked 三个计数",
           "让读者看到未取用过的 item 被单独计数，从而理解 crawler 还提供淘汰质量反馈")]),

        ("过期时间 exptime 与惰性删除：一次 get 里的判定",
         "开发者设置的 TTL 到期后，system 在下次访问时才真正回收那条记录",
         [("trace-path", "do_item_get 从 assoc_find 到判 exptime 的完整轨迹",
           "让读者看到命中后先判 flushed 再判 exptime，从而理解过期与 flush 是两条独立的失效原因"),
           ("state-diff", "判定过期前后 item 是否还在 hash 与 LRU 上",
           "让读者看到惰性删除当场摘链并减引用，从而理解过期项不会等后台扫描才消失"),
           ("flow-chart", "realtime 处理绝对时间与相对时间的分支",
           "让读者看到超过阈值按绝对时间、否则按当前时间加偏移，从而理解长 TTL 与短 TTL 的解释差异"),
           ("timeline-gantt", "TTL 到期时刻与下一次 get 之间的时间空窗",
           "让读者看到过期后到访问前记录仍占内存，从而理解纯惰性删除为什么还要 crawler 兜底")]),
    ]),

    ("D 哈希表与查找", [
        ("assoc 哈希表：桶数组 + 链地址法组织所有 item",
         "开发者按 key 取值时，系统用一次 hash 定位桶再沿短链比较，而不是扫描全部 item",
         [("struct-layout", "primary_hashtable 桶数组元素与 item.h_next 的关系",
           "让读者看到桶里只存 item 指针、冲突项挂在 h_next 上，从而理解表本身不复制 key"),
           ("graph-relate", "hash 值、桶下标与冲突链的指向",
           "让读者看到下标由 hv 与 hashmask 按位与得出，从而理解桶数是 2 的幂而非质数"),
           ("collection-state", "某个桶此刻挂了哪几条冲突 item",
           "让读者看到同桶项按插入顺序成链，从而理解冲突增多会拉长比较链"),
           ("trace-path", "assoc_find 比较 nkey 与 key 字节的轨迹",
           "让读者看到先比长度再比内容，从而理解前缀相同的 key 不会误命中")]),

        ("hash 算法可切换：jenkins / murmur3 / xxh3",
         "运维可以用 -o hash_algorithm= 选择哈希函数，而不改一行缓存逻辑",
         [("flow-chart", "hash_init 按枚举选择三种实现的分支",
           "让读者看到函数指针 hash 在启动时被赋值一次，从而理解运行期不会切换算法"),
           ("matrix-grid", "三种算法在短 key 与长 key 上的分布对照格",
           "让读者看到不同算法对短 key 的桶分布差异，从而理解默认 xxh3 是速度与均匀的折中"),
           ("struct-layout", "hash_func 函数指针与 hash_algorithm 名称字段",
           "让读者看到实现与展示名一并记录，从而理解 stats 里报的算法名就是实际生效的那个"),
           ("curve-plot", "key 长度增加时三种 hash 的计算耗时曲线",
           "让读者看到长 key 下差异被放大，从而理解高键长业务为什么要显式选算法")]),

        ("动态扩容：assoc_start_expand 与后台迁移线程",
         "系统在 item 数超过桶数 1.5 倍时自动翻倍哈希表，开发者无需预估容量",
         [("timeline-gantt", "扩容触发、新表分配与逐桶迁移的时间重叠",
           "让读者看到迁移在后台线程分批做、前台照常读写，从而理解扩容不会造成一次长停顿"),
           ("step-machine", "assoc_expand 换表、置 expanding 与重置 expand_bucket 的推进",
           "让读者看到先分配两倍新表再切换指针，从而理解任何时刻都有一张可用的表"),
           ("state-diff", "扩容前后 hashpower、hash_bytes 与 hash_is_expanding 的变化",
           "让读者看到牌面幂次加一且字节数翻倍，从而理解 stats 里能直接看到扩容进度"),
           ("flow-chart", "calloc 失败时回滚到旧表的分支",
           "让读者看到分配失败保留原表并继续服务，从而理解内存紧张时扩容失败不是致命错误")]),

        ("扩容期间的读写：新旧两张表的分界 expand_bucket",
         "应用在哈希表迁移过程中读写任意 key 都能拿到正确结果，不会因新旧表切换而丢数据",
         [("matrix-grid", "桶号与 expand_bucket 大小关系下的读写落点格",
           "让读者看到小于游标走新表、大于等于走旧表，从而理解两表并存时不会漏查"),
           ("trace-path", "一次 get 落在已迁移桶时的查找轨迹",
           "让读者看到先判游标再决定读哪张表，从而理解查找路径只多一次比较"),
           ("state-diff", "迁移一个桶前后该桶在新旧表中的内容",
           "让读者看到桶被搬走后旧表该位置被清空，从而理解重复迁移不会造成双份 item"),
           ("flow-chart", "插入时按游标决定挂新表还是旧表的分支",
           "让读者看到写入也遵守同一条分界线，从而理解迁移期间的新 key 不会被遗漏")]),
    ]),

    ("E 协议、命令与响应", [
        ("文本协议：一行命令的解析与分派",
         "客户端可以用 set key 0 0 5\\r\\nvalue 这种纯文本命令完成读写，服务端按命令名分派",
         [("flow-chart", "process_command_ascii 按命令名跳到各处理函数的分叉",
           "让读者看到分派表把 flush_all 等命令映射到固定处理器，从而理解新增命令要同时改解析与分派"),
           ("struct-layout", "命令行的 token 起始与长度数组与原始 rbuf 的关系",
           "让读者看到解析只在原缓冲上记偏移而不复制，从而理解文本协议解析为何零拷贝"),
           ("trace-path", "一条 get 命令经 try_read_command_ascii 到 process_get_command 的轨迹",
           "让读者看到先找换行再解析 token，从而理解半包命令会留在 rbuf 等下次读取"),
           ("state-diff", "解析前后 rcurr 与 rbytes 的变化",
           "让读者看到已消费字节被前移，从而理解连续命令如何在同一缓冲里流水处理")]),

        ("二进制协议 24 字节头：magic / opcode / keylen / opaque / cas",
         "客户端可以用定长二进制包减少解析开销，并用 opaque 把请求与乱序响应一一对应",
         [("struct-layout", "protocol_binary_request_header 的 24 字节字段排布",
           "让读者看到 magic/opcode 在头部两字节、cas 占末尾八字节，从而理解解析为何能先读定长头"),
           ("array-segments", "24 字节头之后 extras、key、value 的三段布局",
           "让读者看到 extlen/keylen/bodylen 共同决定三段边界，从而理解变长体如何不靠分隔符定位"),
           ("state-diff", "请求头与响应头同一偏移处字段的差异",
           "让读者看到 reserved 位置在响应里变成 status，从而理解同一布局为何能双向使用"),
           ("graph-relate", "opaque 字段把请求与响应配对的指向",
           "让读者看到响应原样回传 opaque，从而理解流水线请求乱序返回时客户端仍能对上号")]),

        ("二进制协议的分派：dispatch_bin_command 的 opcode switch",
         "客户端发出的二进制命令按 opcode 落到不同处理器，未知操作会被明确拒绝",
         [("flow-chart", "opcode switch 到 set/get/delete/incr/stat 的分支",
           "让读者看到每个 opcode 有独立 case，从而理解协议扩展必须同步补分支"),
           ("trace-path", "一个 SETQ 包先归一到 SET 再处理的轨迹",
           "让读者看到静默变体在分派前被改写成普通命令，从而理解 noreply 只影响回包不影响存储"),
           ("state-diff", "设置 cas 字段前后请求与响应包的差别",
           "让读者看到成功响应带回新 CAS 而失败带 status，从而理解二进制侧如何表达并发冲突"),
           ("sequence-diagram", "写法命令里 header、value 与存储层的往返",
           "让读者看到先读定长头再进 bin_read_set_value 子状态，从而理解 big value 如何分两次读完")]),

        ("CAS：check-and-set 唯一 token 与并发更新",
         "客户端拿到 cas token 后再提交更新，能在别人先改过同一 key 时收到 EXISTS 而不是覆盖",
         [("state-diff", "CAS 成功与失败两条路径上 token 与 value 的变化",
           "让读者看到失败路径不改 item 只回冲突，从而理解乐观并发为什么不需要锁住整个请求"),
           ("sequence-diagram", "两个客户端并发 get 再 cas 的交互时序",
           "让读者看到第二个客户端的旧 token 被拒绝，从而理解 token 单调递增是冲突检测的前提"),
           ("step-machine", "get_cas_id 取号、ITEM_set_cas 写入与比对推进",
           "让读者看到取号在写入之前、比对在替换之前，从而理解崩溃或失败不会消耗重复 token"),
           ("matrix-grid", "传入 token 与当前 token 相等/不等时的结果格",
           "让读者看到只有相等才替换、不等返回 EXISTS，从而理解 CAS 与 set 的语义边界")]),

        ("incr / decr：增量操作与溢出、非数字处理",
         "应用可以用 incr/decr 做计数器而不用先 get 再 set，避免两个客户端互相覆盖",
         [("step-machine", "do_add_delta 从取 item 到算新值再 item_replace 的推进",
           "让读者看到整段在 item 锁内完成，从而理解并发自增不会丢加数"),
           ("flow-chart", "非数字值、负数与溢出三种失败分支",
           "让读者看到解析失败返回 NON_NUMERIC 而非零，从而理解坏值不会被悄悄当作 0 处理"),
           ("state-diff", "一次 incr 前后 value 字节与 CAS token 的变化",
           "让读者看到新值按十进制重写且 token 更新，从而理解增量也是一次写操作"),
           ("matrix-grid", "incr/decr 与正数/负数/边界值的处理格",
           "让读者看到到 0 后 decr 停在 0、溢出回绕被限制，从而理解计数器的边界语义")]),

        ("touch / append / prepend：改过期时间与拼接值",
         "客户端可以只延长一个 key 的 TTL，或在原值前后拼接字节而不重写整条记录",
         [("state-diff", "touch 前后 exptime 与 value 字节的变化",
           "让读者看到 touch 不改 value 只改 exptime，从而理解它比重新 set 更省带宽"),
           ("step-machine", "append 先查到旧 item 再分配更大 item 并拼接的推进",
           "让读者看到新 item 分配成功后才替换旧 item，从而理解拼接失败不会破坏原值"),
           ("flow-chart", "目标 key 不存在时 append/prepend 的返回分支",
           "让读者看到默认返回 NOT_STORED 而不自动建项，从而理解拼接不会意外创造数据"),
           ("trace-path", "一条 append 从解析到 item_replace 的轨迹",
           "让读者看到 flags 与 exptime 沿用旧 item，从而理解拼接只改变值不改变元数据")]),

        ("flush_all：一刀切失效与延迟生效",
         "运维可以用 flush_all 让全部 key 立即或延迟失效，而不重启进程",
         [("state-diff", "flush_all 前后 oldest_live 与 item 可见性的变化",
           "让读者看到 flush 只推进时间线而不逐条删除，从而理解它是 O(1) 的批量失效"),
           ("timeline-gantt", "带延迟的 flush_all 与实际访问之间的时间关系",
           "让读者看到到点前旧 item 仍可读、到点后惰性删除生效，从而理解延迟 flush 不会瞬间清空内存"),
           ("step-machine", "process_flush_all_command 解析参数到设置 oldest_live 的推进",
           "让读者看到参数被换成相对当前时间的时间戳，从而理解未来时点与历史时点解释不同"),
           ("graph-relate", "oldest_live、item.time 与 item_is_flushed 的判定关系",
           "让读者看到判定基于 item 更新时间而非插入顺序，从而理解 flush 后新写入的 key 不受影响")]),

        ("UDP 协议：一个数据报里的请求 ID 与分片响应",
         "客户端可以用 UDP 批量取数并用请求 ID 把多个响应拼回一次请求",
         [("struct-layout", "UDP 8 字节响应头的 request_id/sequence/total 排布",
           "让读者看到序号与总数各占两字节，从而理解客户端何时能确认收齐一个回答"),
           ("flow-chart", "try_read_udp 读取请求 ID 与命令体的分支",
           "让读者看到 UDP 连接按静态缓冲一次收整包，从而理解它不复用 TCP 的流式解析"),
           ("collection-state", "多个 UDP 请求在此刻各自持有的 request_id",
           "让读者看到同一 worker 可并发处理多个数据报，从而理解无连接语义为什么需要 ID 区分"),
           ("sequence-diagram", "单个 UDP 请求与多片响应之间的往返",
           "让读者看到响应按 UDP_DATA_SIZE 切片并带同一 ID，从而理解大 value 如何跨数据报返回")]),
    ]),

    ("F 多线程与事件循环", [
        ("主线程 accept + worker libevent 循环：连接如何被分摊",
         "客户端的大量并发连接被多线程 worker 均匀分摊，主线程只负责接受不处理命令",
         [("arch-layers", "主线程监听、worker 事件循环与后台线程的层次",
           "让读者看到主线程只 accept 再投递、worker 才跑 conn 状态机，从而理解瓶颈不在接受连接处"),
           ("timeline-gantt", "主线程 accept 与多个 worker 事件循环的时间重叠",
           "让读者看到各 worker 在独立 event_base 上并行，从而理解 CPU 核数如何转化为吞吐"),
           ("graph-relate", "settings.num_threads 与 threads 数组、ev_queue 的关系",
           "让读者看到每个 worker 有自己的队列与统计，从而理解连接一旦分配就不再换线程"),
           ("sequence-diagram", "新连接从 accept 到进入 worker 的往返",
           "让读者看到 dispatch_conn_new 按轮转选线程，从而理解连接分配策略是静态轮转")]),

        ("CQ 命令队列：一个新连接如何交给 worker",
         "系统用有界队列把新连接与暂停/停止事件传给 worker，避免线程间直接抢锁",
         [("collection-state", "CQ_ITEM 单链队列此刻排了哪些新连接与控制事件",
           "让读者看到队列同时承载 new_conn/pause/stop，从而理解停止信号也要走同一通道"),
           ("step-machine", "cqi_new 从 cache 取对象、cq_push 入队、notify_worker 通知的推进",
           "让读者看到入队先拿锁再写管道，从而理解通知丢失不会让连接永久卡住"),
           ("graph-relate", "conn_queue、cache_t 与 LIBEVENT_THREAD 的拥有关系",
           "让读者看到队列对象来自每线程缓存池，从而理解高频建连不会反复 malloc"),
           ("sequence-diagram", "主线程、CQ、通知管道与 worker 的往返",
           "让读者看到 worker 被 eventfd/管道唤醒后再 cq_pop，从而理解跨线程唤醒不靠忙等")]),

        ("conn 状态机：一次请求在各状态间流转",
         "客户端的一条命令从读缓冲、解析、读值、写回依次推进，每个状态只做一件事",
         [("step-machine", "conn_new_cmd→conn_read→conn_parse_cmd→conn_nread→conn_mwrite 的推进",
           "让读者看到 drive_machine 用 switch 逐状态转移，从而理解半包与慢客户端不会阻塞别的连接"),
           ("flow-chart", "读满、解析失败、写阻塞三类分支的走向",
           "让读者看到写阻塞只把事件改成可写并退出，从而理解一个慢消费者不会占死线程"),
           ("state-diff", "一次 set 过程中 c->state、rcurr 与 item 指针的变化",
           "让读者看到状态与缓冲指针同步前移，从而理解同一连接上流水命令不会串包"),
           ("trace-path", "一次完整 get 经过的状态序列",
           "让读者看到大多数读命令根本不进 conn_nread，从而理解定长体命令的快路径")]),

        ("mc_resp 响应对象与 iovec 批量发送",
         "服务端把多条响应攒进一个 bundle 用一次 writev 发出，减少系统调用次数",
         [("struct-layout", "mc_resp 的 iov 数组、wbuf 与 item 引用字段排布",
           "让读者看到内置 4 个 iovec 与写缓冲相邻，从而理解简单响应无需额外分配内存"),
           ("collection-state", "mc_resp_bundle 里此刻挂了哪些待发送响应",
           "让读者看到 bundle 按 16KB 读缓冲切分容量，从而理解攒批有上限不会无限增长"),
           ("state-diff", "发送前后 resp 引用计数与 item 引用的变化",
           "让读者看到发送完成才释放 item 引用，从而理解正在发送的 value 不会被逐出"),
           ("graph-relate", "conn、resp 链与 item 三者之间的引用关系",
           "让读者看到响应持有 item 引用而连接只持响应链头，从而理解批量发送的生命周期边界")]),

        ("异步 IO 队列与 worker 间通知：把慢操作挪出关键路径",
         "开发者可以把外部存储或代理请求交给异步队列，worker 在等待期间继续处理别的连接",
         [("sequence-diagram", "worker 提交 io_pending 到后台线程再回收的往返",
           "让读者看到提交后连接被挂起、回调再唤醒，从而理解慢 IO 不占住事件循环"),
           ("timeline-gantt", "多个请求等待异步 IO 的时间重叠",
           "让读者看到后台线程成批处理一栈 IO，从而理解提交与回调之间可以流水线"),
           ("collection-state", "io_queues 数组与 ion_head 返回队列此刻的内容",
           "让读者看到按类型分三条队列，从而理解 extstore 与 proxy 的完成路径互不干扰"),
           ("flow-chart", "conn_io_queue 到 conn_io_resume 的分支",
           "让读者看到只有拿到完整响应才恢复 mwrite，从而理解半完成的响应不会提前发给客户端")]),
    ]),

    ("G 一次读写的完整路径", [
        ("一次 get 的完整查找路径",
         "客户端发一条 get 后，服务端算 hash、定位桶、判过期、 bump LRU 并把值写回响应",
         [("trace-path", "从 conn 状态机到 assoc_find 再到 item 双链的实际访问点",
           "让读者看到路径只在桶内比较不扫全表，从而理解命中代价与 item 总数无关"),
           ("flow-chart", "命中、过期、flush、未命中四条返回分支",
           "让读者看到过期与 flush 就地摘链并记不同计数，从而理解 get 同时承担清理职责"),
           ("sequence-diagram", "worker、item 锁、stats 与响应对象的调用往返",
           "让读者看到命中后才加锁 bump LRU，从而理解读路径的锁粒度落在单条链"),
           ("graph-relate", "hash 桶、LRU 链、slab chunk 与 mc_resp 的归属",
           "让读者看到一次 get 穿过四套组织而不复制 value，从而理解纯内存缓存的低开销从何而来")]),

        ("一次 set 的完整写入路径",
         "客户端发一条 set 后，服务端定级、借 chunk、填 item、挂 hash 与 LRU，必要时先逐出",
         [("trace-path", "从解析到 slabs_clsid 再到 item_alloc 的实际路径",
           "让读者看到定级发生在分配之前且按 value 长度决定，从而理解大 value 会跳到更高一级"),
           ("step-machine", "alloc→填字段→link→必要时逐出重试的推进",
           "让读者看到 link 失败会回到逐出步骤再试，从而理解内存上限如何反压到写路径"),
           ("state-diff", "写入前后 hash 桶、LRU 链与 slab freelist 的变化",
           "让读者看到三处各动一处且都只改指针，从而理解一次 set 的原子性来源"),
           ("timeline-gantt", "逐出、搬页与本次写入的时间关系",
           "让读者看到后台维护与前台写入并行，从而理解稳态写入不需要等待后台任务完成")]),

        ("cachedump 与 metadump：按 slab 级导出 key 清单",
         "运维可以用 cachedump 列出某一级 slab 的 key 与过期时间，定位内存被哪些键占用",
         [("collection-state", "cachedump 遍历时某一级 LRU 链此刻的 item 快照",
           "让读者看到导出按 LRU 链走而非 hash 桶，从而理解输出顺序反映的是新旧而非 key 序"),
           ("struct-layout", "dump 输出里 key、exptime、cas 字段与 item 头部的对应",
           "让读者看到每个输出字段直接从 item 读取，从而理解导出不复制 value 只列元数据"),
           ("flow-chart", "dump_enabled 关闭时拒绝命令的分支",
           "让读者看到配置开关直接挡在命令入口，从而理解敏感环境可以关掉键枚举"),
           ("state-diff", "导出前后 item 计数与 refcount 的变化",
           "让读者看到 dump 只读不改 item，从而理解巡检命令不会改变缓存内容")]),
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
