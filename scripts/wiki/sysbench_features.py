# -*- coding: utf-8 -*-
"""sysbench 的特性清单与图规划（wiki v2）。

**这份文件与 aerospike_features.py / hnswlib_features.py 同构，条目零复用**：
可迁移的只有三条颗粒度判据与 17 类骨架。sysbench 不是数据库、不是向量索引，
也不是被压测的服务端本身；它是一台「可复现的负载发生器」：C 主程序提供
线程、屏障、定时器、计数器、直方图与限流队列，Lua 脚本提供 oltp/文件 I/O
等被测 workload，SQL 驱动层把两者的调用翻译成预处理语句与批量插入。卡点
集中在两阶段参数解析、线程起跑屏障、事件循环终止条件、指数间隔限流、
队列等待时间如何算进延迟、对数分桶百分位、以及连接错误如何重放整个事件。

源码锚点（实测自 D:\\opensource-repos\\benchmark\\sysbench）：
  src/sysbench.c               1,296 行 —— 命令分派、事件循环、限流队列、三类后台线程、报表
  src/sysbench.h                 199 行 —— sb_test_t / sb_operations_t / sb_globals_t / sb_stat_t
  src/db_driver.c                948 行 —— 驱动注册、连接状态机、预处理、批量插入
  src/db_driver.h                267 行 —— drv_ops_t / db_conn_t / db_bind_t / drv_caps_t
  src/sb_lua.c                   910 行 —— Lua 状态创建、函数探测、自定义命令、报告线程
  src/sb_lua.h                    28 行 —— Lua 子系统对外接口
  src/sb_rand.c                  417 行 —— 四种分布、唯一序列、Zipf 拒绝反演
  src/sb_rand.h                  58 行 —— sb_rng_state_t 与分布枚举
  src/xoroshiro128plus.h          55 行 —— xoroshiro_next / rotl / jump
  src/sb_thread.c                161 行 —— pthread 包装、无 cancel 平台的信号取消
  src/sb_barrier.c                76 行 —— 带 callback 的屏障
  src/sb_counter.c                76 行 —— 每线程计数器汇总与差分
  src/sb_counter.h                94 行 —— SB_CNT_* 枚举与缓存行对齐数组
  src/sb_histogram.c             278 行 —— 128 槽对数直方图、三种百分位口径
  src/sb_histogram.h             101 行 —— sb_histogram_t 字段
  src/sb_timer.c                 125 行 —— 定时器 reset/copy/checkpoint/merge
  src/sb_timer.h                 145 行 —— sb_timer_t、NS2SEC、队列时间并入 elapsed
  src/sb_options.c               625 行 —— 选项注册、配置文件、类型转换
  src/sb_options.h               108 行 —— SB_OPT / sb_arg_t / option_t
  src/sb_logger.c                380 行 —— 日志级别与时间戳输出
  src/tests/fileio/sb_fileio.c 1,553 行 —— 文件 I/O 六种模式与三种 I/O 通道
  src/tests/cpu/sb_cpu.c         111 行 —— 内置 CPU 测试的 next_event/execute_event
  src/lua/oltp_common.lua        432 行 —— sbtest 表、语句模板、事务组件
  src/lua/internal/sysbench.lua  144 行 —— Lua 版事件循环与 RESTART_EVENT 重放
  src/lua/internal/sysbench.sql.lua 419 行 —— SQL 句柄的 FFI 绑定与 check_error
  以上为自持源码；third_party/ 下的 LuaJIT 与 concurrency_kit 不计入。
  repo_scale.py --show sysbench 实测 13,381 行 / 49 源码文件 / T0-微档，
  本清单 30 条。

**与同域前序项目的对照**：
  - pgmq / rabbitmq-server 的队列是「持久化消息 + ack + 可见性超时」；这里的
    queue_ring 是进程内 SPMC 环形缓冲，装的是时间戳而不是消息，满了直接报错退出。
  - aerospike / leveldb 的统计是服务端内部指标；这里的 sb_counters_t 与
    sb_histogram_t 在压测客户端进程里，按线程分槽、由报表线程单线程汇总。
  - postgres 扩展的 hook 是服务端执行路径；这里的 hook 是 Lua 表的可选回调，
    只决定报表格式与错误是否可忽略，不进入被测数据库的执行计划。
  - sysbench 自己有 threads / barrier / rate / timer / histogram / driver 等词，
    这些不是串词；前序项目的存储与向量索引专属词才进禁用表。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字，不看挂几张图。

**README 与源码的出入**：README 的 Random Numbers Options 表仍写 `--rand-type`
默认 special、并列出 `--rand-spec-iter/pct/res`。实测 `src/sb_rand.c` 的
rand_args 只有 uniform/gaussian/pareto/zipfian 四种；历史版本删除 special
后留下残留声明（`rand_iter` 目前只用于高斯分布采样次数，`rand_pct`/`rand_res`
及预乘系数已不被任何生成路径使用），且三个 `--rand-spec-*` 选项已不再注册。
清单按源码实际写四种分布，不按 README 的旧表。
"""
# 深页白名单：跨多文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "带 callback 的 sb_barrier：所有线程踩同一条起跑线",
    "报表线程、检查点线程与事件生成线程的生命周期",
    "tx_rate 模式：指数间隔与环形队列的配对",
    "排队时间并入事件延迟：queue_time 的计算链",
    "sb_timer 的 checkpoint 原子交接与跨线程合并",
    "对数分桶的延迟直方图：为长尾留刻度",
    "百分位的三种口径：intermediate / cumulative / checkpoint",
    "批量插入缓冲的攒批、落盘阈值与提交节奏",
    "可忽略错误触发的 RESTART_EVENT 与事件重放",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 驱动骨架与命令调度", [
        ("测试注册表与 sb_test 操作槽",
         "使用者可以在命令行上写 oltp_read_write 或 cpu 这样的名字，主程序按名字找到对应基准驱动并调用它实现的操作",
         [("arch-layers", "主程序、测试注册表与 op 表的三层依赖",
           "让读者看到 register_tests 只把 sb_test_t 挂进全局链表、主程序只认 ops 函数指针，从而理解新增内置测试不需要改命令分派代码"),
          ("struct-layout", "sb_test_t 中名字、builtin_cmds 与 ops 的字段排布",
           "让读者看到 sname 与 lname 分开存、ops 与 builtin_cmds 是两个独立函数表，从而理解 help/prepare 与事件循环走的是两条调用通道"),
          ("sequence-diagram", "register_tests 逐个注册到 SB_LIST_FOR_EACH 查找的往返",
           "让读者看到 fileio/cpu/memory/db/rand 各自把 listitem 挂到同一条链表，从而理解 find_test 为什么只遍历一次就能定位测试"),
          ("matrix-grid", "内置测试与 Lua 脚本在 ops 槽上的填法对照",
           "让读者看到内置测试填 next_event/execute_event、Lua 脚本填 thread_run，从而理解两种实现可以共用同一个 run_test 外壳")]),

        ("两阶段命令行解析：先全局后测试专属",
         "使用者可以在测试名前后混写 --threads 与 --tables，程序先把全局项吃掉，等测试确定后再解析剩下的项",
         [("step-machine", "argv 从原始数组到全局项置空再到测试项置空的推进",
           "让读者看到 parse_general_arguments 把已认领的 argv[i] 写成 NULL，从而理解第二阶段不会把全局项误判成测试专属项"),
          ("flow-chart", "parse_option 遇到等号、未知选项与 ignore_unknown 的分叉",
           "让读者看到 sb_find_option 找不到时按 ignore_unknown 决定成功或失败，从而理解配置文件里的陌生键不会一律中止启动"),
          ("trace-path", "一个 --tables=8 从 argv 到 sb_get_value_int 的轨迹",
           "让读者看到值经 set_option 进 option_t、再由 sb_get_value_int 读出，从而理解 Lua 里的 sysbench.opt 与 C 侧读的是同一份选项表"),
          ("array-segments", "general_args 与 test->args 两张选项表的连续布局",
           "让读者看到 SB_OPT 组成的数组以 SB_OPT_END 收尾，从而理解注册循环不需要额外长度字段")]),

        ("prepare / run / cleanup / help 命令分派",
         "使用者对同一脚本分别执行 prepare、run、cleanup，程序按 cmdname 走不同生命周期，不会误把建表当成压测",
         [("flow-chart", "main 中 help / prepare / cleanup / run / 自定义命令的分支",
           "让读者看到只有 run 会进入 run_test、其余命令走 builtin_cmds 或 Lua 回调，从而理解 prepare 的耗时不会被算进吞吐"),
          ("state-diff", "prepare 与 run 两个命令下 current_test 与定时器的状态差异",
           "让读者看到定时器只在 run_test 里初始化，从而理解 prepare 阶段的数据库操作不进入事件计数"),
          ("sequence-diagram", "自定义命令从 sb_lua_custom_command_defined 到 call_command 的往返",
           "让读者看到先问脚本是否定义命令再决定是否并行，从而理解未知命令不会被静默当成 run 执行")]),

        ("Lua 脚本加载成 sb_test_t",
         "使用者可以直接传一个 .lua 文件，主程序把它包装成和内置测试同形的对象，脚本只需提供 event 函数",
         [("step-machine", "sb_load_lua 从建名字到探测函数再到分配线程状态数组的推进",
           "让读者看到 func_available 决定哪些 builtin_cmds 被挂上、EVENT_FUNC 缺失直接报错，从而理解脚本不必实现全部回调"),
          ("graph-relate", "gstate、states[thread_id] 与 sbtest 三者的指向",
           "让读者看到全局状态与每线程状态分开持有、函数表统一指向 lua_ops，从而理解脚本状态不会被并发事件互相踩坏"),
          ("collection-state", "func_available 探测到的函数集合与对应 ops 槽",
           "让读者看到 thread_run 只在脚本定义了同名函数时才被覆盖，从而理解默认 C 事件循环仍是兜底路径"),
          ("state-diff", "加载前后 sbtest 各字段从空到可用的变化",
           "让读者看到 sname 来自 basename、args 由脚本的 cmdline.options 生成，从而理解脚本路径怎么变成命令行上的测试名")]),

        ("内置测试与 Lua 测试的统一 ops 接口",
         "开发者写一个内置测试或一段 Lua 脚本，最终都由同一套 init/prepare/thread_init/thread_run/done 槽位驱动",
         [("arch-layers", "run_test、sb_operations_t 与两种实现层的依赖",
           "让读者看到 run_test 只调用 ops 函数指针、不知道底层是 C 还是 Lua，从而理解新增测试类型不侵入主循环"),
          ("matrix-grid", "cpu 测试与 oltp 脚本在 next_event 与 thread_run 两列上的落点",
           "让读者看到 cpu 填 next_event、oltp 脚本走 thread_run，从而理解同一套槽位允许两种事件生成策略"),
          ("trace-path", "一次事件从 run_test 到 cpu_next_event 再到 execute_event 的轨迹",
           "让读者看到 SB_REQ_TYPE_CPU 的请求体不携带参数、随机数由测试自己取，从而理解通用事件结构为什么保留 type 字段")]),
    ]),

    ("B 线程、屏障与事件循环", [
        ("工作线程创建、初始化超时与 TLS id",
         "使用者设置 --threads 后，每个工作线程拿到唯一 id；某个线程初始化卡住时程序按超时退出而不是永远等下去",
         [("trace-path", "sb_thread_create_workers 把 threads[i].id 送进 worker_thread 的轨迹",
           "让读者看到 ctxt 指向 threads+i、TLS 变量随即被赋成 ctxt->id，从而理解 per-thread 数组可以用 id 直接寻址"),
          ("sequence-diagram", "主线程建线程、线程初始化失败、屏障与 alarm 的往返",
           "让读者看到失败线程仍要 sb_barrier_wait 一次以免主线程卡死，从而理解初始化错误为什么不会挂住整个压测"),
          ("struct-layout", "sb_thread_ctxt_t 中 id 与 pthread_t 的字段排布",
           "让读者看到上下文只带 id 与句柄、业务状态放在外部数组，从而理解线程函数不需要传大对象"),
          ("curve-plot", "thread-init-timeout 与误杀概率、启动慢机器的取舍",
           "让读者看到超时调小对慢初始化更敏感、调大则故障发现更晚，从而理解默认值不是越大越好")]),

        ("带 callback 的 sb_barrier：所有线程踩同一条起跑线",
         "使用者看到 'Threads started!' 时才开始计时，所有工作线程都在同一刻起跑，避免快线程多跑几百个事件",
         [("step-machine", "sb_barrier_wait 从减计数到 serial 自增再到 callback 的推进",
           "让读者看到最后一个到达者在锁内先 broadcast、再执行 callback、最后解锁，从而理解所有等待者都要等回调结束才离开屏障，计时起点只被设置一次"),
          ("struct-layout", "sb_barrier_t 里 count、init_count、serial 与 error 的字段排布",
           "让读者看到 serial 与 error 独立于 count，从而理解回调失败能让所有等待者一起收到 -1 而不是部分线程继续跑"),
          ("state-diff", "回调返回非零前后 barrier->error 与各等待者返回值的差异",
           "让读者看到最后一个到达者先 broadcast 唤醒等待者、再调用 cb 设置错误状态，从而理解初始化失败时醒来的人仍能从 barrier->error 读到 -1、不会半边线程先开跑"),
          ("timeline-gantt", " worker 线程与 eventgen 线程在 worker_barrier 上的重叠",
           "让读者看到 barrier_threads 把主线程、工作线程与事件生成线程一并计入，从而理解限流模式下谁也算在起跑人数里")]),

        ("默认事件循环与 sb_more_events 终止判定",
         "使用者用 --events 或 --time 限定压测规模，循环在每个事件前检查停止条件，退出时不会漏掉已开始的事务",
         [("flow-chart", "sb_more_events 中全局错误、时间上限、事件上限与限流队列的分叉",
           "让读者看到 max_events 用 ck_pr_faa_64 原子领取序号、超限者直接退出，从而理解并发线程不会拿到重复的事件名额"),
          ("step-machine", "thread_run 从 next_event 到 start 到 execute 再到 stop 的推进",
           "让读者看到 SB_REQ_TYPE_NULL 会在计时前跳出，从而理解测试主动收尾不会产生一条假延迟样本"),
          ("state-diff", "sb_event_start 与 sb_event_stop 前后 sb_timer_t 字段的变化",
           "让读者看到 stop 才更新 min/max/sum 并给 SB_CNT_EVENT 加一，从而理解运行中的事件不会被报表当成已完成"),
          ("graph-relate", "sb_globals 中 error、max_events、max_time_ns 与 nevents 的引用",
           "让读者看到停止条件都从全局结构读、事件计数走原子操作，从而理解一个线程报错能让全部线程停下")]),

        ("报表线程、检查点线程与事件生成线程的生命周期",
         "使用者开启 --report-interval 或 --report-checkpoints 后，后台线程按固定节奏产出报表，压测结束时被逐个取消并回收",
         [("timeline-gantt", "三种后台线程与工作线程在 exec_timer 时间轴上的重叠",
           "让读者看到 report_barrier 先让报表线程待命、主循环结束后再 cancel/join，从而理解报表不会漏在收尾之后"),
          ("sequence-diagram", "report_thread_proc 从屏障到 nanosleep 再到 report_intermediate 的往返",
           "让读者看到下一轮 pause_ns 由 prev_ns 递推而不是简单加 interval，从而理解长报表不会让后续报表越积越密"),
          ("graph-relate", "report_thread_created 等标志与 cancel/join 清理路径的指向",
           "让读者看到只有标志为真的线程才被取消，从而理解未创建的线程不会被误 join"),
          ("space-scale", "三路后台线程与工作线程共享的 SB_BACKGROUND_THREAD_ID 槽位",
           "让读者看到后台线程都映射到同一个扩展槽，从而理解统计汇总只看 [0, threads-1] 就能排除后台干扰")]),

        ("无 pthread_cancel 的平台上的信号取消",
         "在缺少 pthread_cancel 的平台上，程序用信号让后台线程自行退出，行为与有 cancel 的平台保持一致",
         [("flow-chart", "sb_thread_cancel 在 HAVE_PTHREAD_CANCEL 两条编译分支上的分叉",
           "让读者看到有 cancel 走 pthread_cancel、无 cancel 走 pthread_kill，从而理解上层的取消语义不依赖平台能力"),
          ("sequence-diagram", "代理启动函数安装信号处理器再调用真实入口的往返",
           "让读者看到 proxy 先 free 自己的参数再 install handler，从而理解线程销毁时不会留下额外分配"),
          ("struct-layout", "sb_thread_proxy 里 start_routine 与 arg 的排布",
           "让读者看到代理结构只装两个指针，从而理解无 cancel 平台的额外开销局限在线程创建阶段")]),
    ]),

    ("C 限流、队列与等待时间", [
        ("tx_rate 模式：指数间隔与环形队列的配对",
         "使用者设置 --rate 后，程序按指数分布的间隔往队列里投放事件，工作线程取到一个事件才执行一个事务",
         [("step-machine", "eventgen_thread_proc 从 lambda 到 next_ns 再到 enqueue 的推进",
           "让读者看到 lambda=1e9/tx_rate、intr_ns 由 sb_rand_exp 抽出，从而理解目标速率是平均速率而非固定节拍"),
          ("flow-chart", "队列已满与达到时间上限时广播条件变量的两条出口",
           "让读者看到 enqueue 失败会把 sb_globals.error 置位并唤醒所有等待者，从而理解背压不会变成无声丢事件"),
          ("sequence-diagram", "事件生成线程 enqueue 与工作线程 cond_wait/dequeue 的往返",
           "让读者看到 pthread_cond_signal 只叫醒一个线程，从而理解一个时间戳只会被一个工作线程消费"),
          ("curve-plot", "rate 升高时队列长度与尾延迟的变化",
           "让读者看到超过工作线程处理能力后队列迅速堆满，从而理解 rate 不是越大越好")]),

        ("SPMC 环形队列与队列满保护",
         "限流模式的事件先落进固定长度环形缓冲；队列被打满时程序明确报错，不会悄悄丢弃负载",
         [("struct-layout", "queue_ring、queue_ring_buffer 与 queue_array 的分工",
           "让读者看到无锁环存指针、实际时间戳留在 queue_array，从而理解 dequeue 拿到的 void* 怎样还原成 uint64_t"),
          ("space-scale", "MAX_QUEUE_LEN 131072 与 CK_CC_CACHELINE 标注的容量账",
           "让读者看到队列长度必须是 2 的幂且各数组按缓存行对齐，从而理解环索引可以直接用位与而不做取模"),
          ("collection-state", "环中已写入未消费的时间戳槽位",
           "让读者看到 ck_ring_size 能给出当前占用，从而理解报表里的 queue length 不是估算值"),
          ("state-diff", "入队成功与入队失败时 error 标志与队列内容的变化",
           "让读者看到失败时队列内容不变但全局错误被置位，从而理解压测会带着明确失败原因退出")]),

        ("排队时间并入事件延迟：queue_time 的计算链",
         "限流模式下，一个事务在队列里等的秒数也被算进它的响应时间，报表不会把排队时间当成免费",
         [("trace-path", "时间戳从入队到出队再到 sb_timer_stop 的轨迹",
           "让读者看到 queue_time 用 exec_timer 当前值减 ptr[0] 得出，从而理解延迟测的是用户感知而不是纯执行耗时"),
          ("state-diff", "有无 tx_rate 时 sb_timer_stop 返回值构成的差异",
           "让读者看到 elapsed 总是 TIMESPEC_DIFF 加 queue_time，从而理解非限流模式下 queue_time 为零不会改变语义"),
          ("graph-relate", "queue_time 与 concurrency、timer 字段的引用",
           "让读者看到出队时并发计数自增、停止时自减，从而理解 concurrency 反映的是正在执行而非排队中的事务"),
          ("timeline-gantt", "一个事件从入队、排队、执行到停止的时间线",
           "让读者看到排队段与执行段都被计入同一条 elapsed，从而理解高队列长度会直接推高百分位延迟")]),

        ("warmup 期统计关闭与事件上限暂停",
         "使用者设置 --warmup-time 后，预热阶段的事件照跑但不进统计；正式开始时会先做一次 checkpoint 清零",
         [("step-machine", "run_test 从预热到恢复 max_events 再到 checkpoint 的推进",
           "让读者看到预热期先把 max_events 置 0、结束后用 ck_pr_store_64 恢复，从而理解预热不会被 events 上限提前截断"),
          ("state-diff", "checkpoint 前后 timers 与 timers_copy 的内容差异",
           "让读者看到 sb_timer_checkpoint 把原 timer 拷进 copy 再 reset，从而理解预热样本不会渗进正式报表"),
          ("flow-chart", "max_time_ns 是否加上 warmup_time 的分支",
           "让读者看到有时间上限时预热时长被加进去，从而理解 --time 限的是总墙钟时间而不是净压测时间")]),
    ]),

    ("D 定时器、计数器与直方图", [
        ("每线程定时器与缓存行对齐",
         "每个工作线程有自己的定时器槽，报表线程把前 N 个槽汇总，后台线程的额外槽被有意排除",
         [("space-scale", "sb_alloc_per_thread_array 按 threads+1 分配的空间比例",
           "让读者看到多出来的一个槽留给共享的后台线程 ID，从而理解汇总时只遍历 [0, threads-1] 的依据"),
          ("struct-layout", "sb_timer_t 中 timespec、统计字段、spinlock 与 pad 的排布",
           "让读者看到结构用 SB_CACHELINE_PAD 补齐并用编译期断言校验，从而理解并排的线程槽不会互相伪共享"),
          ("graph-relate", "timers、timers_copy 与 sb_globals.threads 的指向",
           "让读者看到 timers_copy 只在 checkpoint 时被写入，从而理解最终报表读的是快照而不是仍在变化的热数据"),
          ("collection-state", "运行中定时器槽与后台扩展槽的当前占用",
           "让读者看到后台线程复用同一个扩展槽，从而理解它们的查询不会污染工作线程的 eps")]),

        ("sb_timer 的 checkpoint 原子交接与跨线程合并",
         "报表需要在不停计时器的情况下取走统计值，checkpoint 在自旋锁内完成拷贝与清零，最后用 merge 汇总所有线程",
         [("step-machine", "sb_timer_checkpoint 从加锁到 memcpy 再到 reset 的推进",
           "让读者看到拷贝后重新初始化 old 的锁，从而理解报表线程拿到的快照不会与原 timer 共享锁状态"),
          ("state-diff", "checkpoint 前后 min_time、max_time、sum_time 与 events 的差异",
           "让读者看到 min_time 被重置成 UINT64_MAX、sum_time 归零，从而理解下一窗口的最小值不会继承上一窗口"),
          ("sequence-diagram", "report_cumulative 从 checkpoint 到 sb_timer_merge 再到打印的往返",
           "让读者看到所有 timers_copy 槽被逐个合并进临时 timer，从而理解 min/max 的全局值来自逐线程比较"),
          ("flow-chart", "forced_shutdown 时把仍在运行的事务按完成处理的分支",
           "让读者看到报告路径会停下仍在跑的 timers_copy 并统计 unfinished，从而理解强制退出时报表仍可用")]),

        ("计数器族与单线程汇总",
         "每次事件、读、写、错误与重连都记在对应线程的计数槽里，报表线程统一求和并做差分",
         [("struct-layout", "SB_CNT_* 枚举到 sb_counters_t 数组的映射",
           "让读者看到 sb_counters_t 按缓存行对齐、每个线程一整行，从而理解计数器自增不会与其他线程抢同一缓存行"),
          ("step-machine", "sb_counter_inc 经 sb_counter_add 到 ck_pr_store_64 的推进",
           "让读者看到每线程按 thread_id 定位自己的计数行、更新走原子 load 加 store，从而理解并发事件的计数不会产生跨线程写竞争"),
          ("state-diff", "sb_counters_agg_intermediate 与 agg_cumulative 的差分对象差异",
           "让读者看到两者分别对 last_intermediate_counters 与 last_cumulative_counters 做差，从而理解中间报表与累计报表口径不同"),
          ("graph-relate", "sb_stat_t 各字段与计数器槽的对应",
           "让读者看到 reads/writes/errors 直接来自 cnt 数组，从而理解 report_get_common_stat 只是搬运而不是重新计算")]),

        ("对数分桶的延迟直方图：为长尾留刻度",
         "延迟样本被投进对数刻度的固定桶里，随机挑一个中间槽做原子自增，长尾不会挤在同一个桶里",
         [("space-scale", "size×(128+2) 个 uint64_t 在 cumulative、temp 与 interm_slots 间的切分",
           "让读者看到连续分配的一块内存被切成三段、再按槽切给 128 个中间数组，从而理解直方图只有一次 calloc"),
          ("step-machine", "sb_histogram_update 从随机选槽到算桶下标的推进",
           "让读者看到桶号由 log(value) 经 range_deduct 与 range_mult 得出并钳到边界，从而理解极小极大值不会越界"),
          ("matrix-grid", "采样槽 × 对数桶的二维落点",
           "让读者看到每个线程随机命中一个槽、同一桶被多次累加，从而理解写竞争被分散到 128 份"),
          ("curve-plot", "线性刻度与对数刻度在长尾区域的桶宽对照",
           "让读者看到对数刻度在高延迟端桶更宽，从而理解内存固定时为什么优先保住长尾分辨率")]),

        ("百分位的三种口径：intermediate / cumulative / checkpoint",
         "中间报表读增量、累计报表读总量、checkpoint 报表读完后清零，三种口径共用同一份中间槽却语义不同",
         [("step-machine", "get_pct_intermediate 从 fetch-and-store 到归并 temp_array 的推进",
           "让读者看到每个槽用 ck_pr_fas_64 原子换出并清零，从而理解并发更新只会落进当前或下一次归并而不丢失"),
          ("state-diff", "三种取百分位函数对 cumulative_array 的处理差异",
           "让读者看到 checkpoint 版本最后 memset 累计数组、另两个版本保留，从而理解只有检查点会真正重置统计"),
          ("flow-chart", "nmax 累加到目标排名后提前 break 的分叉",
           "让读者看到扫描到 ncur>=nmax 即停并用桶心还原数值，从而理解百分位是桶近似而不是精确排序"),
          ("graph-relate", "pthread_rwlock、interm_slots 与 cumulative_array 的引用",
           "让读者看到更新路径不加锁、读路径持写锁做原子换出，从而理解高延迟采样不会因为报表而阻塞")]),
    ]),

    ("E SQL 驱动与 oltp 负载", [
        ("驱动注册表与能力描述",
         "使用者用 --db-driver 选 mysql 或 pgsql，抽象层先问驱动支持哪些能力，再决定批量插入与预处理怎么用",
         [("arch-layers", "抽象层、drv_ops_t 与两个具体驱动的依赖",
           "让读者看到 db_register 只把驱动挂进链表、抽象层只调 ops 指针，从而理解新增驱动不需要改 SQL 调用方"),
          ("matrix-grid", "drv_caps_t 六个能力位在两种驱动上的取值格",
           "让读者看到 multi_rows_insert 与 needs_commit 独立成位，从而理解批量插入和显式提交是两件事"),
          ("struct-layout", "db_driver_t 中 sname、args、ops 与 mutex 的排布",
           "让读者看到驱动自带选项表与初始化标志，从而理解同一抽象层能承载不同连接参数的驱动"),
          ("state-diff", "ps_mode 为 auto 与 disable 时 prepare 调用路径的差异",
           "让读者看到 auto 才走驱动的 prepare 入口，从而理解纯文本查询不会去申请 statement 句柄")]),

        ("连接状态机与重连",
         "一次查询失败后连接可能被标记成不可忽略错误；重连会带着原参数重建会话，并清掉之前的错误状态",
         [("step-machine", "db_conn_state_t 从 READY 到 RESULT_SET 再到 INVALID 的推进",
           "让读者看到新结果集到来前先释放旧结果，从而理解连续查询不会把上一次的句柄留在连接上"),
          ("state-diff", "重连前后 error、sql_errno 与 driver 指针的变化",
           "让读者看到重连成功后错误码被清、driver 不变，从而理解业务代码持有的是逻辑连接而非裸 socket"),
          ("flow-chart", "驱动没有实现 reconnect 时的拒绝分支",
           "让读者看到 ops.reconnect 为空直接告警返回，从而理解调用方必须检查返回值而不是假定重连成功"),
          ("sequence-diagram", "check_error 把错误分级后决定是否抛 RESTART_EVENT 的往返",
           "让读者看到 driver 级错误码先被映射再交给 hook，从而理解上层脚本看到的是统一语义")]),

        ("预处理语句与参数绑定",
         "oltp 脚本为每张表和每种查询建一条预处理语句，运行期只改绑定参数，不重复拼接 SQL 文本",
         [("layer-graph", "Lua sql_param、FFI sql_bind 与 C db_bind_t 的三层对应",
           "让读者看到 Lua 侧 param 只是带元表的表、真正内存由 ffi.new 分配，从而理解绑定值是按 C 布局写进去的"),
          ("struct-layout", "db_bind_t 中 type、buffer、data_len、max_len 与 is_null 的字段排布",
           "让读者看到字符串用 max_len 限长、NULL 用独立标志，从而理解超长值不会写穿缓冲区"),
          ("step-machine", "bind_create 根据类型分配 int64 或 char 数组的推进",
           "让读者看到整数统一映射成 BIGINT、字符映射成 VARCHAR，从而理解不同 SQL 类型在绑定层被收敛成少数几种"),
          ("trace-path", "一次 execute_point_selects 从 set 到 db_execute 的轨迹",
           "让读者看到参数先写 buffer 再随 db_bind_param 传给驱动，从而理解同一条语句能被不同 id 反复执行")]),

        ("批量插入缓冲的攒批、落盘阈值与提交节奏",
         "prepare 阶段用一次多值 INSERT 灌满表；缓冲区满或攒够一千行时自动发查询并按驱动能力提交",
         [("step-machine", "db_bulk_insert_next 追加一行到触发 db_bulk_do_insert 的推进",
           "让读者看到先判缓冲区剩余空间再决定是否先发一批，从而理解单行超长会在第一时间被拒绝"),
          ("space-scale", "BULK_PACKET_SIZE、bulk_ptr 与 bulk_values 的容量关系",
           "让读者看到 bulk_values 记录查询前缀末尾、每次 flush 只把指针退回那里，从而理解前缀只写一次"),
          ("state-diff", "needs_commit 为真与为假时 bulk_commit_cnt 的行为差异",
           "让读者看到只有需要显式提交的驱动才累计行数并发出 COMMIT，从而理解自动提交驱动不会多一条往返"),
          ("sequence-diagram", "oltp_common 的 bulk_insert_init/next/done 与驱动的往返",
           "让读者看到脚本循环调用 next、驱动内部按阈值多次 flush，从而理解脚本以为的一次插入实际拆成多批")]),

        ("oltp_common 的表结构与语句模板",
         "使用者不用写 SQL，脚本按 --tables 与 --table_size 造出 sbtest 表并准备一整套事务语句",
         [("struct-layout", "sbtest 表 id / k / c / pad 四列与 c_value_template 的长度排布",
           "让读者看到 c 用 119 字符模板、pad 用 59 字符模板，从而理解字符集大小由模板而非列宽决定"),
          ("graph-relate", "stmt_defs、stmt[t][key] 与 param[t][key] 的拥有关系",
           "让读者看到语句和参数都按表号与查询类型二维索引，从而理解多表场景不需要重新 prepare 同一条语句"),
          ("step-machine", "cmd_prepare 按 tid % threads 分表建表的推进",
           "让读者看到每个线程只处理自己取模分到的表，从而理解 prepare 也能靠 --threads 并行"),
          ("matrix-grid", "九种 stmt_defs 模板与是否带参数、是否走索引的对照",
           "让读者看到 point_selects 只有 id 参数、deletes 与 inserts 成对出现，从而理解 delete_inserts 为什么一次准备两条语句")]),

        ("一次 oltp 事务的事件组成",
         "运行一个 read_write 事件时，脚本按配置依次做点查、范围查、更新与删插，可选地包在显式事务里",
         [("step-machine", "event 从 begin 到各组 execute 再到 commit 的推进",
           "让读者看到 skip_trx 开启时 begin/commit 被跳过，从而理解 autocommit 模式下事件仍是原子粒度"),
          ("array-segments", "一个事件内点查、范围查、更新与删插的连续片段",
           "让读者看到每段数量来自 sysbench.opt 中对应计数字段，从而理解点查十次与更新一次怎样拼成一个事件"),
          ("flow-chart", "range_selects 开与关时是否执行四类范围查询的分叉",
           "让读者看到 range_selects 只影响四个范围段、不影响点查和更新，从而理解开关的粒度是按查询族而不是整件事"),
          ("trace-path", "execute_non_index_updates 里 set_rand_str 到 execute 的轨迹",
           "让读者看到 c 列值由模板随机生成、id 用 rand.default 取，从而理解热点分布由随机数配置决定")]),

        ("可忽略错误触发的 RESTART_EVENT 与事件重放",
         "数据库断连后脚本不直接退出：错误被降级成重放信号，重连并重新 prepare 语句后再把整个事件跑一遍",
         [("sequence-diagram", "check_error 到 hook 到 thread_run 的重放往返",
           "让读者看到 Lua 的 pcall 捕获带 RESTART_EVENT 的表并调用 before_restart_event，从而理解通用错误不会误触发重放"),
          ("flow-chart", "sql_error_ignorable hook 与直接 fatal 的分叉",
           "让读者看到只有 hook 返回真或驱动已标 IGNORABLE 才转成重放，从而理解业务错误不会被无限重试"),
          ("state-diff", "重放前后 stmt、param 与连接句柄的变化",
           "让读者看到 close_statements 后重新 prepare_statements，从而理解断连后的旧语句句柄不会被继续使用"),
          ("timeline-gantt", "原事件失败、重连、重放三条时间线的重叠",
           "让读者看到重放计入同一个事件而不是两个事件，从而理解断连期间的吞吐不会被虚增")]),
    ]),

    ("F 随机数与报告", [
        ("xoroshiro128+ 与每线程种子",
         "每个工作线程用自己的随机数状态，主线程用 libc 的 random 生成种子，压测结果可复现且线程间互不干扰",
         [("struct-layout", "sb_rng_state_t 两个 64 位字与 TLS 标注的排布",
           "让读者看到状态是两元素数组且放在线程局部存储，从而理解并发事件不会共享同一个 PRNG 游标"),
          ("step-machine", "xoroshiro_next 从 s0+s1 到两次 rotl 的推进",
           "让读者看到结果取加法、状态用异或和旋转更新，从而理解相邻输出不会呈简单线性关系"),
          ("trace-path", "random 到 sb_rng_state 再到 sb_rand_uniform_double 的轨迹",
           "让读者看到两次 random 拼成一个 64 位字、double 由高位构造，从而理解 --rand-seed 能固定整个序列"),
          ("matrix-grid", "主线程与工作线程各自 seed 来源的对照",
           "让读者看到主线程在 sb_rand_init 里设种子、工作线程在启动时各自设，从而理解多线程结果不依赖启动顺序")]),

        ("四种分布与 default 分发",
         "使用者用 --rand-type 选均匀、高斯、Pareto 或 Zipfian，oltp 脚本里的 rand.default 自动走对应分布",
         [("flow-chart", "sb_rand_init 按 rand-type 字符串选择 rand_func 的分支",
           "让读者看到非法取值直接返回失败，从而理解拼错的分布名不会悄悄退化成均匀"),
          ("graph-relate", "rand_func 指针与四个生成函数的指向",
           "让读者看到 sb_rand_default 只做一次间接调用，从而理解热点脚本不需要在事件里判分布类型"),
          ("curve-plot", "四种分布在同一区间上的取值密度对照",
           "让读者看到 Zipfian 与 Pareto 把大量取值压在低端，从而理解它们能模拟热点 key 访问"),
          ("state-diff", "四种分布对同一组随机源的不同变换",
           "让读者看到均匀只做缩放、高斯对 rand_iter 次采样求和、Pareto 做幂变换、Zipf 走拒绝反演，从而理解分布差异全在生成函数里")]),

        ("无重复序列生成器",
         "使用者需要给每行一个不重复的 id 时，rand.unique 用原子自增加置换给出全线程唯一的序列",
         [("step-machine", "rand_unique_seed 到 ck_pr_faa_32 再到 permute 的推进",
           "让读者看到 index 用原子加法领取、offset 固定，从而理解多个线程同时调用也不会拿到相同值"),
          ("matrix-grid", "素数 4294967291 上下两侧 x 与 residue 的映射格",
           "让读者看到超过素数的五个输入原样返回，从而理解定义域边界不会破坏单射"),
          ("state-diff", "permute 前后 index 与返回值的差异",
           "让读者看到异或常量后再做一次置换，从而理解返回序列看起来不连续却保持唯一")]),

        ("中间报表、checkpoint 与线程公平性",
         "使用者从周期性输出里看 eps 与 percentile 百分位，结束时的累计报表还给出每线程的事件均值和标准差",
         [("graph-relate", "sb_stat_t 字段与报表输出项的对应",
           "让读者看到 report_get_common_stat 从计数器与 execution timer 填同一结构，从而理解两种报表格式共享数据口径"),
          ("state-diff", "中间报表与累计报表在时间区间和延迟字段上的差异",
           "让读者看到中间报表只有 latency_pct、累计报表有 min/max/avg/sum，从而理解两种输出不是同一份统计换皮"),
          ("space-scale", "events_avg 与 events_stddev 的计算式分解",
           "让读者看到标准差由每个 timer_copy 与均值的差平方求和开根，从而理解线程间不均衡会直接体现在 fairness 行"),
          ("flow-chart", "sb_globals.histogram 是否打印直方图的分支",
           "让读者看到只有开启选项才调用 sb_histogram_print，从而理解默认报表不会被长尾桶占满屏幕")]),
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
