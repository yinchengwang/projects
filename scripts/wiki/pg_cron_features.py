# -*- coding: utf-8 -*-
"""pg-cron 的特性清单与图规划（wiki v2）。

**这份文件与 aerospike_features.py / pg_features.py 同构，但条目零复用**：
可迁移的只有三条颗粒度判据与 17 类骨架。pg-cron 不是 Postgres 存储内核，
也不是 pgvector 那种索引访问方法扩展；它是一个跑在数据库里的定时任务调度器：
一个常驻 launcher 后台工作进程按分钟推进虚拟时钟、把 cron.job 表里的调度定义
解析成位图、再经 libpq 会话或动态后台工作进程两条路径执行 SQL，并把每次运行
写进 cron.job_run_details。卡点集中在预加载约束、GUC 生效级别、Vixie cron
位图与 @special 展开、时钟跳变分类、pendingRunCount 排队、poll 事件循环、
CronTaskState 状态机、DSM/shm_mq 参数传递与结果回传、元数据缓存失效链上。

源码锚点（实测自 D:\\opensource-repos\\extension\\pg-cron，12 个 .c/.h 共 5,665 行）：
  src/pg_cron.c           2,418 行 —— launcher 主循环、时钟推进、poll、两条执行路径、反馈
  src/job_metadata.c      1,587 行 —— cron.job 元数据、SQL API、SPI 插入/更新、缓存失效、审计写入
  src/entry.c               545 行 —— Vixie cron 五字段解析、@special、范围与步长
  src/task_states.c         195 行 —— CronTaskHash 与任务状态哈希的生命周期
  src/misc.c                164 行 —— file_buffer 模拟 FILE* 的 get_char/unget_char
  include/cron.h            280 行 —— entry 结构、flags、五字段计数宏
  include/bitstring.h       122 行 —— bitstr_t 与 bit_test/bit_set/bit_nset 宏
  include/cron_job.h         86 行 —— FormData_cron_job / FormData_job_run_details 列映射
  include/task_states.h      71 行 —— CronTaskState 十态与 CronTask 结构
  include/job_metadata.h     67 行 —— CronStatus 与元数据函数族
  include/pathnames.h       111 行 —— spool 路径常量（从 Vixie cron 继承，当前解析走内存缓冲）
  include/pg_cron.h          19 行 —— 版本与条件编译宏
  pg_cron.sql                55 行 —— cron schema、job 表、RLS、基础 SQL 函数与触发器
  pg_cron--1.2--1.3.sql      42 行 —— run_details 表、runid_seq、jobname 唯一约束
  pg_cron--1.3--1.4.sql      44 行 —— alter_job / schedule_in_database 与权限收回
  pg_cron--1.4--1.4-1.sql    10 行 —— 升级兼容修正
  pg_cron--1.4-1--1.5.sql     9 行 —— jobname 列类型从 name 改 text
  pg_cron--1.5--1.6.sql       1 行 —— 版本登记
  README 的「一个后台工作进程跟踪 cron.job 表」在 LoadCronJobList 与
  PgCronLauncherMain 里找到对应实现；README 的「同一 job 同时只跑一个实例、
  多余的排队」对应 pendingRunCount + CanStartTask + RunningTaskCount 三处，
  不是靠数据库锁实现。README 的星期几 0/7 都是周日对应 parse_cron_entry
  末尾把两个 bit 一起置位；没有把 README 的功能声明当源码事实。

**与同域前序项目的对照**：
  - postgres 内核特性页讲的是页面布局与元组可见性机制；pg-cron 只调用 SPI、
    Portal、后台工作进程与共享内存 API，自己不实现任何存储结构。设计文档点名的
    内核词（pd_lower / HeapTuple / XID / VACUUM / MVCC 等）在本清单里一律不出现。
  - pgvector 扩展实现的是索引访问方法与向量类型；pg-cron 既没有索引方法也没有
    自定义类型，它的对外面只有 cron schema 下的 SQL 函数与两张表。
  - 可复用的只有图的形状：后台工作进程启动链 ≈ 分层图；CronTaskState 推进 ≈ 状态
    变化图；虚拟分钟按时钟跳变分流 ≈ 流程图；run_details 阶段字段 ≈ 前后对比图。
  - pg-cron 自己的 job / RLS / bgworker / cron 表达式 / shm_mq 不是串词。本机源码
    是社区版，清单只对实际编译进 src/ 与 include/ 的机制单独成页。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字（跨多文件、
多次状态跃迁、失败模式多），不看挂几张图。
"""
# 深页白名单：跨三四文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "主循环四阶段与 CronLoopContext 每轮重置",
    "Vixie cron 五字段与 bitstr_t 位图布局",
    "秒级 interval：TryParseInterval 与补跑策略",
    "cron_schedule 家族与 SPI 插入、安全上下文切换",
    "元数据缓存失效链：trigger→relcache→RefreshTaskHash",
    "ClockProgress 五态与时钟跳变分类",
    "StartPendingRuns 的虚拟分钟推进与 wildcard/fixed-time 分流",
    "libpq 路径的 CronTaskState 十态机",
    "bgworker 路径：DSM / shm_toc / shm_mq 传参与回传",
    "ExecuteSqlString 的 parse/plan/portal 执行",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 扩展加载与调度主循环", [
        ("_PG_init 与 shared_preload_libraries 强制加载",
         "运维只要在 postgresql.conf 里配上预加载库，数据库启动时就会自动拉起调度器；忘记配会收到明确的报错而不是静默不干活",
         [("arch-layers", "postmaster、扩展库与 launcher 的加载层次",
           "让读者看到 RegisterBackgroundWorker 发生在 _PG_init 里、实例运行在独立后台工作进程中，从而理解为什么仅在会话里 CREATE EXTENSION 不会启动调度"),
          ("flow-chart", "IsBinaryUpgrade 与预加载检查的两条出口",
           "让读者看到 process_shared_preload_libraries_in_progress 为假时直接 ereport(ERROR)，从而理解二进制升级场景为什么被单独放行"),
          ("struct-layout", "BackgroundWorker 里启动时机与入口函数字段",
           "让读者看到 bgw_start_time 取 BgWorkerStart_RecoveryFinished、bgw_function_name 指向 PgCronLauncherMain，从而理解调度器为什么等到恢复完成才开始读任务"),
          ("trace-path", "从配置项到 _PG_init 再到 launcher 的轨迹",
           "让读者看到整条链上没有用户会话参与，从而理解 cron 任务与客户端连接寿命无关")]),

        ("cron.* GUC 参数族与生效级别",
         "运维可以用一组 cron.* 参数决定元数据放在哪个库、是否走后台工作进程、日志打到哪里；改完知道哪些要重启哪些只要重载",
         [("matrix-grid", "各 cron.* 参数的 POSTMASTER 与 SIGHUP 分级格",
           "让读者看到 cron.launch_active_jobs、cron.log_min_messages、cron.match_dom_and_dow 走 PGC_SIGHUP，其余走 PGC_POSTMASTER，从而理解为什么改时区必须重启而改日志级别只要重载"),
          ("collection-state", "启动时注册的全局配置槽",
           "让读者看到 CronTableDatabaseName、CronHost、UseBackgroundWorkers、MaxRunningTasks 都绑定到具体全局变量，从而理解 GUC 与代码状态是一一对应而不是每次现查"),
          ("state-diff", "SIGHUP 前后可热改参数与需重启参数的变化",
           "让读者看到只有 SIGHUP 级参数会在 ProcessConfigFile 后生效，从而理解为什么 cron.timezone 写进 postgresql.conf 后改了不生效"),
          ("curve-plot", "最大并发任务数与连接占用、worker 槽消耗的取舍",
           "让读者看到 cron.max_running_jobs 默认随 MaxConnections 或 max_worker_processes 变化，从而理解调大并发会先撞上连接数或后台进程数上限")]),

        ("launcher 初始化与 MaxRunningTasks 的多重夹逼",
         "运维能看到 launcher 这个后台工作进程完成信号注册、连上元数据库并自动收敛并发上限，不会因为文件描述符不足而启动大量必失败的任务",
         [("flow-chart", "四道并发上限的夹逼分支",
           "让读者看到 MaxConnections、max_files_per_process、RLIMIT_NOFILE 与 max_worker_processes 各自压一次上限，从而理解并发数不是单一 GUC 说了算"),
          ("step-machine", "信号处理器、解除阻塞与连接元数据库的推进",
           "让读者看到 pqsignal 先于 BackgroundWorkerUnblockSignals 设置、随后才连库，从而理解启动窗口内的信号不会丢"),
          ("struct-layout", "rlimit 与 maxIoFiles 两个平台的容量字段",
           "让读者看到 POSIX 用 struct rlimit、Windows 用 _getmaxstdio 结果，从而理解同一条夹逼逻辑为什么分成条件编译两段"),
          ("sequence-diagram", "launcher 与 postmaster、元数据库的启动往返",
           "让读者看到 BackgroundWorkerInitializeConnection 用 CronTableDatabaseName 而不是当前库，从而理解任务定义必须放在配置指定的库里")]),

        ("主循环四阶段与 CronLoopContext 每轮重置",
         "调度器每轮先吸收失效消息、再刷新任务、算待跑、等 I/O、推进状态机，运维改一条 job 下一轮就能看到效果",
         [("arch-layers", "失效吸收、任务刷新、待跑计算、等待与推进的层次",
           "让读者看到 StartAllPendingRuns、WaitForCronTasks、ManageCronTasks 按固定顺序调用，从而理解为什么新任务不会在同一轮就跑到执行阶段"),
          ("step-machine", "一轮循环里四个阶段各自改了什么",
           "让读者看到 RefreshTaskHash 只置 isActive 与 secondsInterval、StartAllPendingRuns 才加 pendingRunCount，从而理解配置刷新与实际启动是两步"),
          ("space-scale", "CronLoopContext 一轮一重置的内存边界",
           "让读者看到 taskList 与临时字符串都在专用上下文里、循环末尾 MemoryContextReset，从而理解长跑调度器不会因为每分钟分配而泄漏"),
          ("sequence-diagram", "配置重载、缓存失效与任务推进的往返",
           "让读者看到 ConfigReloadPending 同时触发 ProcessConfigFile 与强制 CronJobCacheValid 置假，从而理解 SIGHUP 后配置与任务列表一起重读"),
          ("collection-state", "循环上下文里本轮持有的临时列表",
           "让读者看到 taskList 每轮从 CurrentTaskList 重新取，从而理解任务哈希增删不需要在同一轮保持一致快照")]),

        ("信号与 postmaster 死亡的处理",
         "运维发 TERM 能干净停掉调度器；发 HUP 能重载可热改参数；postmaster 退出时 launcher 不等宽限期直接退出",
         [("flow-chart", "SIGHUP、SIGINT、SIGTERM 三条信号分支",
           "让读者看到 SIGINT 被设成忽略、SIGTERM 走 die、SIGHUP 走配置重载，从而理解 Ctrl-C 不会影响已调度任务"),
          ("sequence-diagram", "ConfigReloadPending 到 ProcessConfigFile 的往返",
           "让读者看到主循环自己检查标志而不是信号处理器里改配置，从而理解信号处理保持最小、复杂逻辑留在循环里"),
          ("state-diff", "postmaster 死亡前后 launcher 的状态",
           "让读者看到 rc 命中 WL_POSTMASTER_DEATH 就 proc_exit(1)，从而理解父进程退出后不会留下孤立的调度进程")]),
    ]),

    ("B cron 表达式与秒级间隔", [
        ("Vixie cron 五字段与 bitstr_t 位图布局",
         "用户写一行「分 时 日 月 周」，系统把它压成五段位图加一组 flags；调度时只做位测试，不逐分钟比对字符串",
         [("struct-layout", "entry 结构里位图与 flags 的排布",
           "让读者看到 minutes、hours、dom、month、dow 五个 bitstr_t 数组紧挨 secondsInterval，从而理解一个调度定义是定长结构而不是字符串解析结果"),
          ("array-segments", "五个 bitstr_t 位图在 entry 内的连续段",
           "让读者看到 bit_decl 按 bitstr_size 展开成字节数组、bit_nclear 只清一段，从而理解通配与列举共用同一段存储"),
          ("matrix-grid", "五字段计数宏与位图宽度的对照格",
           "让读者看到 MINUTE_COUNT 为 60、DOW_COUNT 为 8（0 与 7 都表示周日），从而理解字段边界不是随手写的常量"),
          ("graph-relate", "CronJob.schedule 指向 entry、entry 指向位图的拥有链",
           "让读者看到 parsedSchedule 解析后被拷进 job->schedule 再立刻 free，从而理解元数据缓存里只保留一份位图")]),

        ("@special 展开与 WHEN_REBOOT / DOM_LAST 标记",
         "用户可以写 @reboot、@hourly、@daily 这类简写，也可以写 $ 表示月末；这些写法最终都变成同一套位图与 flags",
         [("flow-chart", "parse_cron_entry 遇到 @ 后的分支",
           "让读者看到 reboot/restart、yearly/annually、monthly、weekly、daily/midnight、hourly 各走一套 set_element/set_range，从而理解简写不是另立一条执行路径"),
          ("state-diff", "@weekly 展开前后各字段位图的差异",
           "让读者看到 minute 只置 0 分、dom 与 month 铺满全范围、dow 只置 0 号（周日）那一位并带上 DOW_STAR，从而理解一条简写仍然能被同一套 ShouldRunTask 判定"),
          ("collection-state", "flags 位图此刻的标记组合",
           "让读者看到 WHEN_REBOOT、DOM_LAST、DOM_STAR、DOW_STAR、MIN_STAR、HR_STAR 各占一位，从而理解是否通配可以在一次位与里判完")]),

        ("get_range / get_number 的范围、步长与命名枚举",
         "用户能写 1-20/5、Jan、Mon 这类范围、步长和名字；非法写法在入表前就被拒掉",
         [("step-machine", "get_list→get_range→get_number→set_range 的推进",
           "让读者看到逗号分隔的多段共用一份位图、get_list 先 bit_nclear，从而理解重复段是覆盖而不是叠加"),
          ("trace-path", "「1-20/5」这串字符的解析轨迹",
           "让读者看到先定 num1 与 num2 再读 num3，最后按 step 逐位 set，从而理解步长落在位图上而不是运行时计数"),
          ("flow-chart", "单数字、范围、带步长三条解析出口",
           "让读者看到数字后直接跟斜杠会返回 EOF、num3 小于等于 0 也返回 EOF，从而理解 1/20 这种写法为什么被拒"),
          ("matrix-grid", "月名与星期名在 get_number 中的匹配格",
           "让读者看到 MonthNames 与 DowNames 用不区分大小写比对后加上 low 偏移，从而理解 Jan 与数字 1 落到同一位")]),

        ("$ 月末、DOM/DOW 双字段与 cron.match_dom_and_dow",
         "用户能要求「每月最后一天」执行，也能决定日期与星期是取交集还是并集；跨夏令时切换时区也不会错跑",
         [("state-diff", "is_lastdom 成立与不成立时 dom 位命中的差别",
           "让读者看到 tomorrow_tm->tm_mday 等于 1 时 DOM_LAST 才补上这一位，从而理解月末判断依赖明天的日期而不是查表"),
          ("matrix-grid", "DOM_STAR/DOW_STAR 与 CronDomDowAndLogic 四格的决定式",
           "让读者看到通配字段存在时取与、否则取或，而开关打开后一律取与，从而理解同一条表达式在两种模式下语义不同"),
          ("flow-chart", "ShouldRunTask 里五字段逐道与门的分支",
           "让读者看到 minute、hour、month 三个位测试与 dom/dow 合成结果必须全真，doWild 与 doNonWild 再二选一，从而理解通配任务与固定时间任务在跳变时走不同通道"),
          ("sequence-diagram", "pg_localtime 取今天与明天两次时间的往返",
           "让读者看到 cron.timezone 经 pg_tzset 传入、两次结果分别来自不同时间戳，从而理解时区配置直接决定月末判定")]),

        ("秒级 interval：TryParseInterval 与补跑策略",
         "用户可以写「10 seconds」做秒级任务；任务跑得比间隔慢时也只补一次，不会堆积成一串连续执行",
         [("flow-chart", "ParseSchedule 先试 cron 再试 interval 的分叉",
           "让读者看到 parse_cron_entry 返回 NULL 才走 TryParseInterval，从而理解一段无法按五字段解释的文本还有第二次机会"),
          ("struct-layout", "interval 创建的 entry 里只有 secondsInterval 非零",
           "让读者看到 calloc 出来的五段位图全零、secondsInterval 单独写值，从而理解这类任务不会被 ShouldRunTask 按分钟命中"),
          ("timeline-gantt", "任务执行超过间隔时只补跑一次的时间线",
           "让读者看到 pendingRunCount 为 0 且 lastStartTime 超期才加一，从而理解五分钟的长任务结束后立刻重跑而不是补十次"),
          ("step-machine", "StartAllPendingRuns 检查到期并加计数的推进",
           "让读者看到 TimestampDifferenceExceeds 用 secondsInterval 乘 1000 作阈值，从而理解秒级精度不需要改主循环节拍"),
          ("trace-path", "PollForTasks 把 nextRunTime 压进 nextEventTime 的轨迹",
           "让读者看到等待空闲任务时把下次 interval 到期时间并入唤醒点，从而理解秒级任务不会被整分钟唤醒延迟")]),
    ]),

    ("C 元数据表、缓存与 SQL 接口", [
        ("cron.job 表结构与 RLS 行级可见性",
         "用户用 SQL 建任务，只能看到自己的任务；管理员可以跨用户管理，普通表查询也受同一套策略约束",
         [("struct-layout", "FormData_cron_job 九个字段与列序",
           "让读者看到 Anum_cron_job_jobid 到 Anum_cron_job_jobname 与 Natts_cron_job 对应，从而理解 heap_getattr 的列号为什么是编译期常量"),
          ("matrix-grid", "行所有者、超级用户与 bypassrls 的可见性格",
           "让读者看到 cron_job_policy 用 username 等于 current_user 过滤，从而理解为什么普通用户查不到别人建的 job"),
          ("graph-relate", "cron.job、jobid_seq 与 job_run_details 的拥有关系",
           "让读者看到 jobid 来自 cron.jobid_seq、runid 来自 cron.runid_seq，从而理解两套序列不会互相争号"),
          ("sequence-diagram", "SQL 查询经行策略过滤到 CronJobHash 的往返",
           "让读者看到 LoadCronJobList 在后台进程里以表定义账号读表、结果再按用户过滤，从而理解调度器看到的列表与会话用户相关")]),

        ("cron_schedule 家族与 SPI 插入、安全上下文切换",
         "用户调用三种签名的 schedule 函数就能建任务，包含跨库跨用户执行；校验失败会给出具体错误而不是写进坏数据",
         [("sequence-diagram", "用户会话到 ScheduleCronJob 再到 SPI 的往返",
           "让读者看到 SPI_execute_with_args 之前先 SetUserIdAndSecContext 到 CronExtensionOwner，从而理解普通用户为什么能写受保护的表"),
          ("step-machine", "校验表达式、检查权限、拼 INSERT、切用户、执行、恢复的推进",
           "让读者看到 ParseSchedule 失败直接 ereport(ERROR)、成功后再 free_entry，从而理解非法表达式不会进 SPI"),
          ("graph-relate", "三个 schedule 函数汇聚到 ScheduleCronJob 的关系",
           "让读者看到 cron_schedule、cron_schedule_named 与 schedule_in_database 只在参数个数上不同，从而理解跨库能力不是另一套执行器"),
          ("state-diff", "切换前后 savedUserId 与 CronExtensionOwner 的差异",
           "让读者看到执行完立即 SetUserIdAndSecContext 恢复，从而理解权限提升只覆盖一次 SPI 调用"),
          ("flow-chart", "username 与 database 参数给与不给的分支",
           "让读者看到给别的角色建任务要求 superuser、还要过 GetRoleOidIfCanLogin 与 CONNECT 权限检查，从而理解 cron.enable_superuser_jobs 关闭时为何被拒")]),

        ("jobname 唯一约束与 on conflict upsert",
         "用户给任务起名字后重复调度同名任务会更新原任务而不是建第二条；匿名任务仍按 ID 各自独立",
         [("flow-chart", "jobnameText 是否为空决定 insert 分支",
           "让读者看到只有命名任务才拼 on conflict on constraint jobname_username_uniq，从而理解匿名任务不会互相覆盖"),
          ("state-diff", "冲突前后 schedule、command、database 三列的更新范围",
           "让读者看到 do update 只覆盖这三列、active 不在其中，从而理解同名重调度不会意外激活被停掉的任务"),
          ("struct-layout", "jobname_username_uniq 约束涉及的列顺序",
           "让读者看到唯一索引建在 (jobname, username) 上，从而理解不同用户可以用同一个任务名")]),

        ("job_run_details 审计表与 runid 序列",
         "运维能查到每次运行的起止时间、进程号、状态与返回消息；重启后残留的 starting/running 会被标成失败",
         [("struct-layout", "FormData_job_run_details 十列与列序",
           "让读者看到 Anum_job_run_details_runid 是主键、status 与 return_message 各占一列，从而理解一次运行为什么能追加式更新"),
          ("step-machine", "NextRunId 开事务、查表存在、取序列值、提交的推进",
           "让读者看到表不存在时直接返回 0 而不是报错，从而理解老版本库上审计功能可以优雅退化"),
          ("collection-state", "一行 run_details 在各阶段的字段值",
           "让读者看到 starting、connecting、sending、running、succeeded、failed 由 GetCronStatus 转成字符串，从而理解状态列不是枚举类型而是文本"),
          ("sequence-diagram", "InsertJobRunDetail 与 UpdateJobRunDetail 的往返",
           "让读者看到两个函数都各自开事务再 SPI 执行，从而理解审计写入与任务主流程不在同一事务里")]),

        ("元数据缓存失效链：trigger→relcache→RefreshTaskHash",
         "用户一改 cron.job，调度器下一轮就重载；不需要重启数据库，也不需要手工通知后台进程",
         [("sequence-diagram", "SQL 改表到 trigger 再到 launcher 重载的往返",
           "让读者看到 cron_job_cache_invalidate 触发器只发失效事件、真正读表发生在 RefreshTaskHash，从而理解改表会话不会被后台读阻塞"),
          ("graph-relate", "失效回调、缓存有效标志与缓存重建的指向",
           "让读者看到 CacheRegisterRelcacheCallback 注册 InvalidateJobCacheCallback、后者把 CronJobCacheValid 置假，从而理解失效沿一条链传递"),
          ("state-diff", "失效前后 CronJobHash 与 CronJobCacheValid 的差异",
           "让读者看到 ResetJobMetadataCache 直接重置整个内存上下文，从而理解旧 CronJob 指针不能在下一轮继续用"),
          ("step-machine", "RefreshTaskHash 先全标 inactive 再恢复 active 的推进",
           "让读者看到先把所有任务置 inactive、再按 LoadCronJobList 结果恢复 isActive，从而理解被删掉的任务如何自然退出"),
          ("flow-chart", "扩展未加载或处于恢复态时把表当空的分支",
           "让读者看到 PgCronHasBeenLoaded 与 RecoveryInProgress 任一成立就返回 NIL，从而理解备机上不会误跑任务")]),

        ("cron_alter_job / unschedule 权限校验与升级兼容",
         "用户能按 ID 或名字删任务、用 cron_alter_job 改任务的表达式与开关；老版本升级上来的 name 列类型差异被 C 代码吸收",
         [("flow-chart", "按 ID 删除与按名字删除的两条路径",
           "让读者看到 cron_unschedule 走 job_pkey 索引、cron_unschedule_named 用名字加用户名双键扫描，从而理解命名任务为什么不会删到别人同名任务"),
          ("matrix-grid", "行所有者、超级用户与 DELETE 权限三格的删除许可",
           "让读者看到 EnsureDeletePermission 先比 ownerName 再退到 ACL_DELETE，从而理解普通用户删别人任务为何默认被拒"),
          ("state-diff", "1.3 的 name 列与 1.5 的 text 列在 C 侧读取的差异",
           "让读者看到 TupleToCronJob 按 atttypid 判断 NAMEOID 后用不同转换，从而理解跨版本升级后不需要重写元数据"),
          ("trace-path", "get_fn_expr_argtype 判断实参类型再取值的轨迹",
           "让读者看到函数入口先看实参是 NAMEOID 还是 TEXTOID，从而理解旧签名调用新 C 函数不会读到乱码")]),
    ]),

    ("D 时钟、待跑队列与唤醒", [
        ("ClockProgress 五态与时钟跳变分类",
         "系统区分正常推进、小幅前跳、跨夏令时前跳、小幅回跳与大幅回拨；回拨时刻意不重复跑固定时间任务",
         [("state-diff", "五种 ClockProgress 枚举及其触发条件",
           "让读者看到 CLOCK_CHANGE 同时覆盖前跳与后跳的极端情况，从而理解大幅跳变为什么直接回到当前分钟语义"),
          ("matrix-grid", "分钟差正负与 5 分钟、3 小时阈值的分类格",
           "让读者看到 minutesPassed 大于 3*MINUTE_COUNT 才算大跳、大于 5 才算夏令时前跳，从而理解毫秒级抖动不会误触发跳变逻辑"),
          ("step-machine", "MinutesPassed→分类→lastMinute 是否保留的推进",
           "让读者看到只有 CLOCK_JUMP_BACKWARD 时不推进 lastMinute，从而理解时钟追上之前不会把同一批固定时间任务再跑一遍"),
          ("timeline-gantt", "向前跳、向后跳与大幅跳变三条时间线",
           "让读者看到前跳会按虚拟分钟补齐、后跳只跑通配任务，从而理解两种跳变的补跑策略不对称"),
          ("flow-chart", "CLOCK_JUMP_BACKWARD 时保留 lastMinute 的分支",
           "让读者看到条件写在分类之后、循环末尾，从而理解虚拟时钟与物理时钟在回拨期间故意不同步")]),

        ("StartPendingRuns 的虚拟分钟推进与 wildcard/fixed-time 分流",
         "普通前进逐分钟补跑，夏令时前跳先补固定时间任务再补通配任务，大幅变化只看当前分钟",
         [("step-machine", "virtualTime 从 lastMinute 每次加 60 秒的推进",
           "让读者看到每次循环先加一分钟再调 ShouldRunTask、直到 currentMinute 为止，从而理解错过的分钟不会被无条件跳过"),
          ("matrix-grid", "doWild 与 doNonWild 两位决定的四种归属格",
           "让读者看到 MIN_STAR/HR_STAR 是否置位决定任务归通配还是固定时间，从而理解同一个 flags 在跳变分支里被读两次"),
          ("timeline-gantt", "前跳时先补固定时间任务再跑通配任务的时间线",
           "让读者看到两段 do-while 分开跑、通配任务只在 currentMinute 补一次，从而理解为什么前跳不会把通配任务跑满整段"),
          ("trace-path", "CLOCK_CHANGE 只判当前分钟的路径",
           "让读者看到 default 分支不推进 virtualTime、直接 ShouldRunTask 当前分钟，从而理解大跳变时旧时间窗被有意丢弃"),
          ("state-diff", "跳变处理前后 lastMinute 是否被更新的差异",
           "让读者看到只有回跳分支保留旧值，从而理解下一次循环仍以旧虚拟时间为基准")]),

        ("@reboot 与 pendingRunCount 排队语义",
         "任务标成 @reboot 会在调度器首次启动时各跑一次；同一任务已在跑时后来的触发只排队一份",
         [("collection-state", "RebootJobsScheduled 首次启动时给 @reboot 加计数",
           "让读者看到标志在整个进程生命周期只翻一次、只给 isActive 的任务加 pendingRunCount，从而理解重启数据库不会每天重复触发 @reboot"),
          ("step-machine", "pendingRunCount 从零到一再到启动扣减的推进",
           "让读者看到 ManageCronTask 真正启动时才减一，从而理解排队计数表达的是待启动次数而不是已运行次数"),
          ("flow-chart", "RunningTaskCount 已达 MaxRunningTasks 时不启动的分支",
           "让读者看到 CanStartTask 同时看状态、待跑计数与全局并发数，从而理解超限任务会留在 WAITING 而不是失败"),
          ("sequence-diagram", "任务到 DONE 后保留 pendingRunCount 再触发的往返",
           "让读者看到 DONE 分支先存 currentPendingRunCount 再 InitializeCronTask 最后写回，从而理解执行期间的重复触发不会丢")]),

        ("poll 超时、下一分钟对齐与 interval 到期唤醒",
         "空闲时调度器睡到下一分钟或最近一次秒级任务到期；有活动任务时用 poll 等 socket，信号最多被延后一秒",
         [("struct-layout", "pollfd 数组按任务状态填 fd、events、revents",
           "让读者看到 CONNECTING/SENDING 按 pollingStatus 选 POLLIN 或 POLLOUT、WAITING 填 fd 为 -1，从而理解空闲任务不会被 poll 空转唤醒"),
          ("timeline-gantt", "nextEventTime、startDeadline 与 MaxWait 三者的重叠",
           "让读者看到超时取三个时间的最小值再被 MaxWait 截断，从而理解启动超时与整分钟边界谁先到谁唤醒"),
          ("flow-chart", "activeTaskCount 为零时退化到 WaitForLatch 的分支",
           "让读者看到没有可 poll 的任务时不直接调用 poll，从而理解空转循环不会占满 CPU"),
          ("curve-plot", "MaxWait 调小对信号响应与空转开销的取舍",
           "让读者看到固定 1000 毫秒上限意味着终止信号最多等一轮，从而理解这个常量是可观测延迟的上界")]),
    ]),

    ("E 任务状态机与执行路径", [
        ("CronTask 与任务哈希的生命周期",
         "每个任务在调度器内存里有一个固定槽位，保存连接、截止时间、待跑次数与共享内存句柄；删表项后槽位会被回收",
         [("struct-layout", "CronTask 字段按标识、状态、连接、DSM 排布",
           "让读者看到 jobId 与 runId 分开、handle 与 seg 并列在尾部，从而理解同一个结构要同时服务两条执行路径"),
          ("graph-relate", "CronTaskHash 以 jobId 为键指向 CronTask",
           "让读者看到 keysize 是 int64、entrysize 是 CronTask，从而理解按 ID 找任务不需要遍历列表"),
          ("step-machine", "GetCronTask 首次 HASH_ENTER 到初始化的推进",
           "让读者看到只在 isPresent 为假时置 lastStartTime，从而理解秒级任务的计时从调度器第一次认识它开始"),
          ("collection-state", "CronTaskContext 中驻留的任务集合",
           "让读者看到哈希与内存上下文绑定、RemoveTask 用 HASH_REMOVE，从而理解被删任务的内存何时释放")]),

        ("libpq 路径的 CronTaskState 十态机",
         "默认路径用非阻塞 libpq 连接发查询；连接、发送、收结果各占一态，失败与取消都能走到统一的错误出口",
         [("state-diff", "CRON_TASK_START 与 CRON_TASK_BGW_START 两条起始分支",
           "让读者看到 WAITING 里按 UseBackgroundWorkers 二选一，从而理解两种执行路径共用同一个状态枚举但起始态不同"),
          ("step-machine", "WAITING→START→CONNECTING→SENDING→RUNNING→DONE 的推进",
           "让读者看到每态只在 socket 就绪时推进、否则 break 等下一轮，从而理解状态机不阻塞主循环"),
          ("sequence-diagram", "PQconnectStartParams、PQconnectPoll、PQsendQuery、PQgetResult 的往返",
           "让读者看到连接成功后才把 pollingStatus 改成 WRITING、发出查询后改成 READING，从而理解 poll 事件掩码为何随状态翻转"),
          ("flow-chart", "取消、启动超时与连接断开三条失败出口",
           "让读者看到 jobCanceled 与 jobStartupTimeout 都把状态置成 CRON_TASK_ERROR，从而理解失败原因统一写进 errorMessage"),
          ("matrix-grid", "pollingStatus 与 poll 事件掩码的对应格",
           "让读者看到 PGRES_POLLING_READING 映射 POLLIN、WRITING 映射 POLLOUT，从而理解为什么轮询模型不需要开线程")]),

        ("bgworker 路径：DSM / shm_toc / shm_mq 传参与回传",
         "打开后台工作进程模式后，任务参数走动态共享内存、执行结果走消息队列；worker 槽不够时会重试到超时",
         [("arch-layers", "launcher、DSM 段与 CronBackgroundWorker 的三层依赖",
           "让读者看到 launcher 只负责写 TOC 与收消息、worker 负责建连接跑查询，从而理解两条路径的执行体完全分离"),
          ("struct-layout", "shm_toc 里四个 key 与 QUEUE_SIZE 的分段",
           "让读者看到 database、username、command、queue 按 PG_CRON_KEY_* 依次插入，从而理解 worker 不需要额外 IPC 就能取到参数"),
          ("sequence-diagram", "建段、写 TOC、注册 worker、等启动、读队列的往返",
           "让读者看到 RegisterDynamicBackgroundWorker 失败会一直重试到 startDeadline，从而理解短暂槽位紧张不会立刻判任务失败"),
          ("step-machine", "BGW_START→BGW_RUNNING→DONE 的推进",
           "让读者看到 WaitForBackgroundWorkerStartup 成功后才把 pid 写进 run_details，从而理解运行状态与实际进程绑定"),
          ("flow-chart", "dsm_create 返回 NULL 与槽位耗尽的失败分支",
           "让读者看到 DSM_CREATE_NULL_IF_MAXSEGMENTS 让创建失败变成任务失败而不是 launcher 报错退出，从而理解单个任务不会拖垮整个调度器")]),

        ("ExecuteSqlString 的 parse/plan/portal 执行",
         "worker 不用 SPI 就能跑任意 SQL 脚本；事务控制语句被明确禁止，多语句按序执行且解析树活得比事务更久",
         [("step-machine", "解析、分析重写、规划、PortalRun、EndCommand 的推进",
           "让读者看到每条 RawStmt 都先完整执行再解析下一条，从而理解语句间依赖不会被打乱"),
          ("flow-chart", "IsA(parsetree, TransactionStmt) 直接拒绝的分支",
           "让读者看到事务控制语句被显式挡在 PortalRun 之前，从而理解整段脚本只用一个外层事务"),
          ("graph-relate", "parsecontext、Portal 与 DestReceiver 的生命周期指向",
           "让读者看到解析树与计划树都挂在 parsecontext 而不是事务上下文，从而理解内部事务提交后它们仍然有效"),
          ("timeline-gantt", "解析树存活期跨越 PortalRun 内部事务的时间线",
           "让读者看到 parsecontext 的生命周期覆盖全部语句，从而理解为什么不能在 Parse 完就切回事务上下文"),
          ("state-diff", "有 StatementTimeout 与无超时时的执行差异",
           "让读者看到 enable_timeout_after 与 disable_timeout 成对出现，从而理解超时设置只影响这一条任务")]),

        ("取消、启动超时与 RunningTaskCount 回收",
         "任务被删或启动卡住都能收敛到错误态；不管哪条路径结束，运行计数都会被减回去",
         [("flow-chart", "jobCanceled 与 jobStartupTimeout 两条置 ERROR 的分支",
           "让读者看到前者看 isActive、后者比 startDeadline，从而理解用户取消与系统超时是两种独立原因"),
          ("state-diff", "取消前后 isActive、errorMessage 与 state 的变化",
           "让读者看到 isActive 变假后任务写 job canceled，从而理解取消原因能区分于连接失败"),
          ("collection-state", "RunningTaskCount 在各路径的增减集合",
           "让读者看到启动加一、DONE/ERROR 各减一次且 ERROR 会贯穿到 DONE，从而理解不会出现计数泄漏")]),
    ]),

    ("F 反馈、失败恢复与观测", [
        ("GetTaskFeedback 的结果分类与回写",
         "查询结果被翻译成一句话写进审计表；命令、行集、失败与 COPY 各有不同处理，失败会同时翻状态",
         [("matrix-grid", "四类 PGresult 状态与回写内容的对照格",
           "让读者看到 COMMAND_OK 写命令标签、TUPLES_OK 写行数、FATAL_ERROR 写错误文本，从而理解 status 列为什么是自由文本"),
          ("step-machine", "PQresultStatus→更新 run_details→PQclear 的推进",
           "让读者看到结果逐个处理完才回到 RUNNING 态收尾，从而理解多行结果不会漏记"),
          ("state-diff", "成功与失败两条路径写进 return_message 的差异",
           "让读者看到失败路径额外把 state 改成 CRON_TASK_ERROR，从而理解审计状态与任务状态同步翻转"),
          ("sequence-diagram", "libpq 结果流到 UpdateJobRunDetail 的往返",
           "让读者看到每条结果都触发一次事务性 UPDATE，从而理解审计写入不依赖任务主事务")]),

        ("双路径反馈：notice、warning 与消息类型分派",
         "两条执行路径的提示与错误都汇进审计表；后台工作进程把 libpq 协议消息经共享队列回传，空闲时不会阻塞",
         [("flow-chart", "ProcessBgwTaskFeedback 按 msgtype 分派的分支",
           "让读者看到 N/E 走错误解析、C 走命令完成、T/A/D/G/H/W/Z 忽略，从而理解未知消息只告警不误判失败"),
          ("struct-layout", "shm_mq 消息里 msgtype 与载荷的布局",
           "让读者看到先取一字节类型再交给 pq_parse_errornotice 解析，从而理解队列里传的是协议消息而不是自定义结构"),
          ("graph-relate", "CronNoticeReceiver 与 bgw_generate_returned_message 的对应",
           "让读者看到 libpq 路径忽略 notice、后台路径把同等字段拼成字符串，从而理解两条路径的消息处理不对称但有意为之"),
          ("state-diff", "running 为真与为假时 shm_mq_receive 的 nowait 差异",
           "让读者看到任务还在跑时不等待、结束后读到队列尾，从而理解收尾阶段不会丢最后一条消息")]),

        ("重启恢复与日志分级",
         "数据库重启后上次未结束的运行被标成 failed；日志级别与是否记审计都可以按运维需要开关",
         [("flow-chart", "MarkPendingRunsAsFailed 把 starting/running 改成 failed",
           "让读者看到只有两种中间状态被改写、return_message 写 server restarted，从而理解历史成功记录不会被误伤"),
          ("matrix-grid", "三个日志与审计开关的效果格",
           "让读者看到 cron.log_run 管审计表、cron.log_statement 管语句日志、cron.log_min_messages 管严重级别，从而理解关掉语句日志不影响审计"),
          ("sequence-diagram", "CronLogMinMessages 经 SetConfigOption 生效的往返",
           "让读者看到启动时与 SIGHUP 后各设一次，从而理解日志级别可以在不重启时调整")]),
    ]),
]


def totals():
    """按页型逐节累加字数，不取平均（设计文档 §3.1）。"""
    pages = sum(len(items) for _, items in GROUPS)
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
