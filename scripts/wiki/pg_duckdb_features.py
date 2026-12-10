# -*- coding: utf-8 -*-
"""pg_duckdb 的特性清单与图规划（wiki v2）。

**这份文件与 aerospike_features.py / hnswlib_features.py 同构，条目零复用。**
pg_duckdb 不是独立的列式数据库，也不是一个自己存盘的分析引擎：它是装进
Postgres 后端的 DuckDB 嵌入层。Postgres 负责解析、权限、DDL、事务与表目录，
DuckDB 负责执行分析查询，两侧通过 planner_hook / ExecutorStart_hook /
ProcessUtility_hook / CustomScan 缝在一起。卡点集中在「哪条查询该下推」、
「下推后怎么把 Postgres 的 Query 反译成 DuckDB SQL」、「DuckDB 线程怎么回调
主线程执行 Postgres 代码」、「两侧事务与写命令 ID 怎么对齐」这四条主线上。

源码锚点（实测自 D:\\opensource-repos\\extension\\pg_duckdb，100 个源码文件 20,219 行）：
  src/pgduckdb.cpp                     42 行 —— _PG_init 加载入口与六处钩子注册
  src/pgduckdb_duckdb.cpp             475 行 —— DuckDBManager 初始化/回滚/连接刷新
  src/pgduckdb_hooks.cpp              596 行 —— planner/executor/explain/log/parse 钩子
  src/pgduckdb_planner.cpp            705 行 —— DuckdbPrepare、CreatePlan、CustomScan 构造
  src/pgduckdb_node.cpp               645 行 —— DuckdbScanState 执行与资源释放
  src/utility/main_thread_dispatcher.cpp 461 行 —— 跨线程任务队列与 Scope
  src/scan/postgres_scan.cpp          677 行 —— 表函数注册、谓词反译、并行消费
  src/scan/postgres_table_reader.cpp  569 行 —— Postgres 侧扫描与失败清理
  src/pgduckdb_types.cpp            2,346 行 —— 双向类型映射、numeric 拆解、TOAST 解码
  src/pgduckdb_ddl.cpp              1,924 行 —— ProcessUtility 前置/后置、CTAS 包装
  src/pgduckdb_xact.cpp               406 行 —— 事务回调、命令 ID、混合写禁令
  src/pgduckdb_metadata_cache.cpp     522 行 —— 扩展注册判定与 duckdb_only_functions
  src/pgduckdb_table_am.cpp           613 行 —— duckdb 表访问方法的空实现边界
  src/pgduckdb_guc.cpp                344 行 —— 双轨 GUC 与时区 assign hook
  src/pgduckdb_background_worker.cpp 1,437 行 —— MotherDuck 目录同步 bgworker
  src/pgduckdb_extensions.cpp         137 行 —— 扩展表安装与自动加载
  src/pgduckdb_secret_redact.cpp      281 行 —— 日志中的 secret 脱敏
  src/utility/copy.cpp                477 行 —— COPY 语句转发
  src/pgduckdb_fdw.cpp                331 行 —— MotherDuck server/user mapping
  src/vendor/pg_ruleutils_*.c       6 份共 79,263 行 —— 按 PG 版本 vendored 的 deparse 源码，
                                       不在本清单单列（它们是移植代码，不是 pg_duckdb 机制）
  repo_scale.py --show pg_duckdb：T0-微档（目标 20–30 页），本清单 31 条。

**与同域前序项目的对照**：
  - postgres（内核）的 pd_lower/pd_upper/HeapTuple/XID/VACUUM/MVCC 是存储与可见性
    内核词，pg_duckdb 只通过 Postgres API 间接使用这些结构，不自己实现，清单里不写。
  - hyrise 的列存 chunk/segment/字典压缩是它自己的存储层；pg_duckdb 里的
    DataChunk、UnsupportedTypeOptimizer、TOAST 压缩与之不是一套东西，因此只把
    hyrise 专属类名（ValueSegment 等）列为禁用词，不误禁通用术语。
  - aerospike 的分区/fabric/XDR 与这里无关；leveldb 的 LSM、lmdb 的 COW、
    sqlite-vec 的 vec0 等前序专属词同样不出现。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字，不看挂几张图。
本清单深页只给跨多文件、多次状态跃迁、失败模式多的十处机制链。
"""
# 深页白名单：跨三四文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "DuckDBManager 实例初始化与中途失败回滚",
    "duckdb schema 元数据缓存与 duckdb_only_functions",
    "planner_hook 的下推决策树",
    "CreatePlan 与 CustomScan 节点构造",
    "DuckdbScanState 生命周期与资源释放",
    "PendingWork 队列与 ProcessPending",
    "谓词反译成 Postgres SQL 表达式",
    "DuckDB 值到 PG 值的转换与数值拆解",
    "ProcessUtility hook 与 DDLType 状态机",
    "事务回调与混合写禁令",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 嵌入初始化与扩展注册", [
        ("shared_preload_libraries 加载与 _PG_init 钩子六处注册",
         "运维只要把库放进 shared_preload_libraries，加载时就会一次性装好 GUC、执行器钩子、扫描方法、后台共享内存和事务回调",
         [("arch-layers", "_PG_init 注册的六类钩子与后续调用点",
           "让读者看到 _PG_init 依次调 InitGUC、InitGUCHooks、DuckdbInitHooks、DuckdbInitNode、InitBackgroundWorkersShmem 与 RegisterDuckdbXactCallback，从而理解扩展是靠装钩子接管查询而不是另起一个数据库进程"),
          ("flow-chart", "非预加载方式加载时的拒绝分支",
           "让读者看到 process_shared_preload_libraries_in_progress 为假就直接报错，从而理解普通 LOAD 无法启用 DuckDB 执行"),
          ("graph-relate", "钩子链上 prev 指针与新回调的指向",
           "让读者看到每个 Init 函数先保存 prev 再覆盖，从而理解与其他扩展共存时调用链仍能接回去")]),

        ("DuckDBManager 实例初始化与中途失败回滚",
         "开发者用一套 GUC 配好内存、线程、目录和扩展后拿到的就是backend 私有的 DuckDB 连接；配置半途失败不会留下残缺实例",
         [("step-machine", "Initialize、InitializeDatabase 与 Reset 的推进",
           "让读者看到 try 块失败时先 Reset 再重新抛出，从而理解设置文件访问限制失败不会把半配置实例留给后续会话"),
          ("flow-chart", "连接串拼装时是否启用远端数据库的分支",
           "让读者看到 IsMotherDuckEnabled 为真才拼 md: 连接串，从而理解 token 与会话提示只在这一条路径上生效"),
          ("sequence-diagram", "建库、注册存储扩展、挂载两个库与强制初始化 SecretManager 的往返",
           "让读者看到 ATTACH DATABASE 'pgduckdb' (TYPE pgduckdb) 在 PostgresStorageExtension 注册之后，从而理解 Postgres 表的目录项是借挂载进来的"),
          ("state-diff", "初始化前后 DBConfig 关键选项的差异",
           "让读者看到 custom_user_agent、default_null_order、maximum_memory、threads 都从 GUC 落定，从而理解哪些参数在实例创建后不能再改")]),

        ("duckdb schema 元数据缓存与 duckdb_only_functions",
         "用户装完扩展后，系统能认出哪些函数是 DuckDB 专属、哪些表是 DuckDB 表，并且卸载后这些判断立刻失效",
         [("collection-state", "cache 里 valid、installed、initializing 与一族 OID 字段",
           "让读者看到 initializing 标志挡住递归、version 单调递增，从而理解 CREATE EXTENSION 脚本执行中不会缓存半成品 OID"),
          ("graph-relate", "cache 字段到 duckdb 类型与表访问方法的指向",
           "让读者看到 row_oid、struct_oid、map_oid、union_oid、variant_oid 与 table_am_oid 一次性从 syscache 取齐，从而理解判断表归属只需比较 relam"),
          ("step-machine", "IsExtensionRegistered 首次调用到 BuildDuckdbOnlyFunctions 的推进",
           "让读者看到先注册 syscache 回调再把 read_parquet、read_csv 等函数 OID 存进 TopMemoryContext，从而理解这份名单能跨事务存活"),
          ("state-diff", "卸载扩展前后 installed 与 DuckDB 实例的差异",
           "让读者看到 installed 变成 false 时顺手把引擎实例重置，从而理解 DROP EXTENSION 会连带释放后端持有的 DuckDB 资源")]),

        ("duckdb.postgres_role 权限闸门",
         "管理员可以通过一个角色设定谁能触发 DuckDB 执行、使用凭据和创建远端表，不授权的普通用户会在入口被挡住",
         [("flow-chart", "RequireDuckdbExecution 里的角色判定分支",
           "让读者看到 has_privs_of_role 对目标角色不成立就直接报错，从而理解默认只有超级用户能用 DuckDB 执行"),
          ("state-diff", "角色配置为空与显式指定后的行为差异",
           "让读者看到空字符串回退到引导超级用户，从而理解不配置时权限范围是什么"),
          ("graph-relate", "角色 OID、元数据缓存与凭据列表的拥有关系",
           "让读者看到 postgres_role_oid 与凭据状态都挂在 backend 上，从而理解授权判断不需要重复查系统目录")]),
    ]),

    ("B 查询决策与计划桥接", [
        ("planner_hook 的下推决策树",
         "用户读 DuckDB 专属函数或打开强制开关时查询会走 DuckDB，读普通 Postgres 表且没有开关时仍走原生规划器",
         [("flow-chart", "强制入口与尝试入口的两条路径",
           "让读者看到 ContainsDuckdbItems 命中才走强制入口、force_execution 只走尝试入口，从而理解 SELECT 常量不会被白白转发"),
          ("matrix-grid", "刷新、后台同步、强制开关与 FROM 子句的四格判定",
           "让读者看到刷新与后台同步两条无论如何都不强制下推，从而理解物化视图刷新不会因类型漂移写坏数据"),
          ("graph-relate", "目录表检查、专属项遍历与合法性检查的调用关系",
           "让读者看到 query_tree_walker 递归子查询后才下结论，从而理解嵌套查询引用系统目录也会挡住下推"),
          ("trace-path", "一次远端文件读从 planner hook 到 DuckdbPlanNode 的轨迹",
           "让读者看到 TriggerActivity 先唤醒后台同步再检查合法性，从而理解久未同步的目录会被顺带刷新"),
          ("state-diff", "走 DuckDB 与回退原生规划前的标志差异",
           "让读者看到回退前先调用 MarkStatementNotTopLevel，从而理解过程语言函数内部语句不会被误当成顶层自动提交")]),

        ("DuckdbPrepare 与 INSERT 源 SELECT 的公用表表达式下移",
         "用户写带公用表表达式的查询或 INSERT 源查询时，系统把整棵查询树交给 DuckDB 重新准备，而不是猜着拼 SQL",
         [("step-machine", "复制查询树、合并公用表表达式与层号修正的推进",
           "让读者看到先 IncrementVarSublevelsUp 传负一、再 list_concat，从而理解下移一层后表达式引用不会错位"),
          ("array-segments", "INSERT 目标列与源子查询输出列的分段映射",
           "让读者看到 FindInsertSelectRTI 先定位子查询再反编译，从而理解只有 INSERT 的源 SELECT 被送去 DuckDB"),
          ("flow-chart", "解释前缀拼接与准备失败的分支",
           "让读者看到 EXPLAIN、ANALYZE 与 JSON 格式前缀在准备阶段之前拼上，从而理解解释输出为何带 DuckDB 自己的计划格式")]),

        ("CreatePlan 与 CustomScan 节点构造",
         "规划阶段产出的 CustomScan 节点既要让 Postgres 正确投影和物化，又要带着原始查询供执行阶段重新准备",
         [("struct-layout", "custom_scan_tlist、scan.plan.targetlist 与 custom_private 三段",
           "让读者看到一份用 INDEX_VAR 引用扫描输出、一份用真 Var 供物化、私有字段挂原始查询，从而理解执行器如何同时满足投影与重规划"),
          ("step-machine", "从结果类型到 Var(varno 为零) 再到 SetCustomScanVarno 的推进",
           "让读者看到建节点时故意留无效范围号、最终范围表定了才回填，从而理解规划顺序与范围表位置的先后约束"),
          ("graph-relate", "DuckdbRangeTableEntry 选具名元组表kind 的原因链",
           "让读者看到不用 RTE_RELATION 以避开未填字段的断言，从而理解这个伪造的范围表项只是给投影让路"),
          ("flow-chart", "准备报错且缺少目录表函数时降噪的分支",
           "让读者看到 IsMissingCatalogTableFunctionError 命中时把日志级别降到调试，从而理解强制模式的预期回退不会刷警告")]),

        ("INSERT 写入 Postgres 表时的 ModifyTable 缝合",
         "用户可以借 DuckDB 的分析能力算好行再插入普通 Postgres 表，修改节点、列顺序和默认值仍由 Postgres 负责",
         [("tree-ops", "在原生修改节点下挂 DuckDB 扫描的路径",
           "让读者看到 outerPlan 被替换成 DuckDB 节点并补一个范围表项，从而理解写动作仍走 Postgres 的修改节点"),
          ("state-diff", "ReconstructTargetListForInsert 前后的列顺序与类型",
           "让读者看到按属性号找 Var、类型不同就用赋值转换，从而理解乱序 INSERT 不会把值放进错的列"),
          ("flow-chart", "遇到非简单修改节点时拒绝的分支",
           "让读者看到其他扩展套了自己的节点就返回空计划，从而理解不强行改写别人规划好的 INSERT")]),
    ]),

    ("C 执行器桥接", [
        ("DuckdbScanState 生命周期与资源释放",
         "执行器每扫一次就建一个状态对象，正常结束、报错、事务中止三条路都要释放 DuckDB 对象，否则后续查询会被打开的结果堵住",
         [("struct-layout", "状态对象里连接、预备语句、结果流与作用域字段的排布",
           "让读者看到完整结果与流式结果二选一、作用域与当前数据块并存，从而理解同一份结果为何有两种消费形态"),
          ("step-machine", "创建状态、开始扫描、执行扫描与结束扫描的推进",
           "让读者看到开始时注册内存上下文重置回调，从而理解事务中止不走结束回调也能释放 DuckDB 对象"),
          ("flow-chart", "释放资源时中断与失败两条出口",
           "让读者看到作用域先停止接收工作再标记失败，从而理解销毁未完成结果不会卡在等待 DuckDB 任务上"),
          ("state-diff", "正常结束与中途报错后状态字段的差异",
           "让读者看到错误路径立刻清理、成功路径留到结束回调，从而理解流式游标下对象为何不能提前释放")]),

        ("流式执行与分块拉取",
         "用户查大结果时不必等全部行都算完，执行器一边跑 DuckDB 任务一边按块把行填进 Postgres 元组槽",
         [("sequence-diagram", "提交、执行任务、尝试取块与处理待办工作的往返",
           "让读者看到每取一块前主线程都处理待办工作，从而理解 DuckDB 线程回调 Postgres 代码不会死锁"),
          ("flow-chart", "是否允许流式结果的两条分支",
           "让读者看到涉及 Postgres 表就先物化、否则建结果流，从而理解建表插入场景不会撞上资源竞态"),
          ("collection-state", "当前数据块、行号与是否取下一块的三个游标状态",
           "让读者看到一块用完才重置并把取下一块标志置回，从而理解一次扫描调用只产出一行")]),

        ("取消与中断的静默窗口",
         "用户按取消或会话被终止时，系统能在 DuckDB 任务之间检查信号，又不会让 Postgres 的父节点误以为中断被关掉",
         [("timeline-gantt", "静默守卫覆盖扫描回调与父节点执行之间的时间窗",
           "让读者看到守卫只在自定义扫描回调内保持取消挂起，从而理解父节点仍能在需要时处理中断"),
          ("flow-chart", "检测到取消后停止接收、发中断与取消任务的顺序",
           "让读者看到先让调度器停止接收工作再发中断，从而理解等待主线程的 DuckDB 任务不会挂死"),
          ("state-diff", "抛错前后中断标志的差异",
           "让读者看到只清除本次自己抛出的中断，从而理解另一个结果的取消信号不会被误抹掉")]),
    ]),

    ("D 主线程调度器", [
        ("PendingWork 队列与 ProcessPending",
         "DuckDB 的工作线程可以把必须跑在主线程的 Postgres 代码排进队列，然后等主线程按顺序执行并把异常带回来",
         [("collection-state", "调度器状态里队列、待办标志、作用域与延迟日志的当前占用",
           "让读者看到待办标志是原子量、完成通知用条件变量，从而理解主线程检查队列不必每次抢锁"),
          ("sequence-diagram", "工作线程入队、主线程执行、唤醒等待者的往返",
           "让读者看到短暂自旋之后才睡眠、完成标志最后写，从而理解短任务不必付出唤醒开销"),
          ("flow-chart", "查询中止时把尚未开始的工作踢出队列",
           "让读者看到进程退出或上下文被中断就抛中断异常，从而理解取消不会留下永远等不到的工作"),
          ("state-diff", "工作开始前与完成后各状态位的差异",
           "让读者看到错误用异常指针跨线程带回去，从而理解 Postgres 错误在等待线程里重新变成 C++ 异常")]),

        ("Scope 作用域、事务代与清理回调",
         "一次 DuckDB 查询对应一个作用域，作用域关闭时按事务代丢弃过期项并跑清理；一个扫描清理失败不连累其他扫描",
         [("step-machine", "作用域构造、停止接收与关闭的推进",
           "让读者看到构造时按事务代剔除过期项，从而理解长跳转越过析构后的残留不会污染新事务"),
          ("collection-state", "作用域栈里嵌套条目与清理回调的集合",
           "让读者看到最外层的作用域仍然保留，从而理解内层查询结束不会打断外层工作"),
          ("flow-chart", "关闭时逐个执行清理并吞掉异常的分支",
           "让读者看到查询失败标志传给每个清理回调，从而理解一处扫描清理失败不会中断其余清理")]),

        ("PostgresFunctionGuard 与全局进程锁的主线程闸门",
         "所有触碰 Postgres 状态的 C++ 调用都经过统一的包装层，DuckDB 线程不会直接调用后端 API",
         [("arch-layers", "DuckDB 线程、调度器包装层与 Postgres 接口的分层",
           "让读者看到包装函数统一经由递归锁进入后端，从而理解工作线程不直接碰后端状态"),
          ("graph-relate", "函数守卫、成员函数守卫与主线程运行的职责分工",
           "让读者看到成员函数守卫保护对象方法、函数守卫保护自由函数，从而理解两类入口共用同一把锁"),
          ("trace-path", "一次配置读取从工作线程转到主线程的轨迹",
           "让读者看到读取配置也走函数守卫，从而理解看到的快照始终是主线程眼中的状态")]),
    ]),

    ("E Postgres 表扫描", [
        ("表函数注册与投影、谓词下推开关",
         "用户从 DuckDB 读 Postgres 表时，优化器会把列裁剪和过滤条件交给扫描函数，让 Postgres 侧少读数据",
         [("struct-layout", "表函数对象上三个下推开关与统计回调的排布",
           "让读者看到投影下推、谓词下推、谓词裁剪与基数回调一起注册，从而理解优化器愿意把条件交给它"),
          ("graph-relate", "绑定数据、全局状态与局部状态三者的拥有关系",
           "让读者看到快照与关系在绑定数据、读取器在全局状态、元组槽在局部状态，从而理解并发消费时共享什么"),
          ("flow-chart", "下推谓词判定接受或拒绝一个表达式",
           "让读者看到反编译返回空值就拒绝下推，从而理解不支持的表达式留在 DuckDB 端过滤")]),

        ("谓词反译成 Postgres SQL 表达式",
         "DuckDB 优化器交给扫描函数的比较、范围、模糊匹配条件，会被逐类翻译回 Postgres 能执行的结构化查询文本",
         [("tree-ops", "按表达式类型分派的下切路径",
           "让读者看到取反、空值判断、集合成员、比较、区间、合取析取各有分支，从而理解下推不是简单拼字符串"),
          ("array-segments", "构造扫描文本时列号、投影号与过滤器的对齐",
           "让读者看到列号先按后端属性号排序、能否裁剪过滤列再决定输出列，从而理解过滤列不必出现在结果里"),
          ("flow-chart", "包含、前缀、后缀函数转成匹配模式的分支",
           "让读者看到被匹配串必须是字面文本且通配符被转义，从而理解函数下推有严格前提"),
          ("state-diff", "遇到可选过滤器前后容错行为的差异",
           "让读者看到身处可选过滤器时翻译失败不抛异常，从而理解优化器试探的候选条件不会让查询整体失败")]),

        ("PostgresTableReader 与并行工作进程初始化",
         "大表扫描会自动起若干后端工作进程并行读，小表和临时表留在当前进程，用户可用两个 GUC 控制并行度",
         [("flow-chart", "并行判定接受的计划节点类型",
           "让读者看到顺序扫描、索引扫描、位图扫描、追加与聚合被接受、其他被拒，从而理解并行只覆盖安全的计划形状"),
          ("step-machine", "进入并行模式、初始化并行计划与启动工作进程的推进",
           "让读者看到只数行时先把下层计划标成并行感知，从而理解计数查询能把聚合下推"),
          ("matrix-grid", "基数与工作进程上限共同决定的并行度",
           "让读者看到小基数只用单个进程、最终取配置上限与系统上限的较小值，从而理解小表不会过度并行")]),

        ("扫描终止与失败清理状态机",
         "查询提前取够行数、被取消或事务中止时，Postgres 侧扫描要按不同状态走不同清理路径，既不重复释放也不挂住",
         [("state-diff", "正常清理、失败清理与放弃三条出口的差异",
           "让读者看到失败路径先终止工作进程而不等它们结束，从而理解被取消的游标不会卡在锁等待上"),
          ("graph-relate", "作用域清理回调与读取器按需清理的持有链",
           "让读者看到全局状态构造时就把读取器登记为清理回调，从而理解 DuckDB 提前终止扫描也能回收后端状态"),
          ("flow-chart", "事务状态无效时走放弃分支",
           "让读者看到该分支只忘掉指针不重复释放，从而理解资源所有者已经回收的东西不会被二次释放")]),
    ]),

    ("F 类型映射与转换", [
        ("PG 列类型到 DuckDB 逻辑类型的映射",
         "建表或读表时，系统逐列把后端类型映射到分析引擎类型；不支持的类型会明确拒绝，不会被静默丢弃",
         [("matrix-grid", "后端类型到分析引擎类型的映射格",
           "让读者看到转换函数对未知类型返回无效值，从而理解查询会明确报错而不是少读一列"),
          ("graph-relate", "数值降精度与定长字符这类逻辑类型标记的作用",
           "让读者看到标记挂在逻辑类型上随值传递，从而理解反向转换时还能认出源端类型"),
          ("flow-chart", "不支持的高精度数值是否降为双精度的开关",
           "让读者看到开关打开才降级，从而理解精度损失不会默认发生")]),

        ("DuckDB 值到 PG 值的转换与数值拆解",
         "查询结果回填元组槽时，每个目标类型有独立转换函数，大精度十进制数按万进制逐段拆成后端数值结构",
         [("step-machine", "按万进制把数值拆成整数段与小数段的推进",
           "让读者看到先取十的幂再逐段取模取余，从而理解超出 64 位的十进制数走宽整数分支"),
          ("array-segments", "数值结构里小数位、符号、数字数组与权重的分段",
           "让读者看到小数位由源端精度决定、符号由正负决定，从而理解显示精度从哪里来"),
          ("matrix-grid", "整数、宽整数与双精度三种十进制策略",
           "让读者看到双精度策略最后还要除以十的小数位幂，从而理解浮点路径为什么可能有舍入误差"),
          ("flow-chart", "按目标类型号分派的转换分支",
           "让读者看到每个类型号对应独立的转换函数，从而理解列表与结构这类嵌套值需要单独处理")]),

        ("时间戳、日期边界与符号翻转",
         "两侧的日期时间值域并不完全相同，系统取交集后换算，并对无穷值、不同单位与时区偏移符号做专门处理",
         [("space-scale", "两侧时间戳与日期值域的重叠区",
           "让读者看到合法性检查取交集后再减固定偏移，从而理解越界值会抛范围异常"),
          ("state-diff", "带时区时间在两侧偏移符号上的差异",
           "让读者看到结果直接取负号，从而理解同一个正偏移不会指到相反时区"),
          ("flow-chart", "无穷值与毫秒、纳秒、秒单位的提前返回分支",
           "让读者看到无穷值直接映射成后端特殊值，从而理解单位换算不会作用于无穷值")]),

        ("TOAST 与线程安全解压",
         "Postgres 里被压缩或外置的大字段在分析引擎线程中也能读到，解压内存和目录访问都被换成线程安全的路径",
         [("arch-layers", "工作线程、全局进程锁与后端外部存储的分层",
           "让读者看到解压用分析引擎的分配器而不是后端内存上下文，从而理解工作线程不碰后端内存管理"),
          ("flow-chart", "两种压缩方法的分派",
           "让读者看到压缩方法编号选择对应解压函数，从而理解未编译某算法时该路径直接返回空"),
          ("sequence-diagram", "读取外置字段时经主线程打开关系的往返",
           "让读者看到读取分片由函数守卫包住，从而理解跨线程访问外部存储有锁保护")]),
    ]),

    ("G DDL 与事务边界", [
        ("ProcessUtility hook 与 DDLType 状态机",
         "用户执行建表、建视图、改名、刷新等操作时，前置钩子记录本次 DDL 类型，后置钩子决定要不要为 DuckDB 写认领命令号",
         [("state-diff", "各类 DDL 前置处理后记录的状态值",
           "让读者看到前置钩子设定状态、后置钩子据此认领命令号，从而理解一条 DDL 只记一次写入"),
          ("flow-chart", "按语句类型分派的前置处理分支",
           "让读者看到建表、建表插入、刷新、视图、改名各有路径，从而理解专用命名空间的限制落在哪里"),
          ("matrix-grid", "对象类型与混写是否允许的判定格",
           "让读者看到同时删两类对象只在非事务块内放行，从而理解预检查不是多余步骤"),
          ("graph-relate", "表访问方法回调与事件触发器的职责边界",
           "让读者看到访问方法回调在系统目录查不到时直接跳过，从而理解真正建表发生在事件触发器里")]),

        ("建表插入与物化视图的类型固化",
         "用户从文件或远端读数据时，即使源文件内容变了，表列和类型仍与创建时一致，刷新也不会换成另一套类型",
         [("step-machine", "跳过数据、包装查询、显式列出列的推进",
           "让读者看到先包装成专属查询调用再逐列写出类型，从而理解源文件变化不会改变表结构"),
          ("flow-chart", "刷新时忽略强制下推开关的分支",
           "让读者看到刷新期间强制开关被直接忽略，从而理解刷新与创建得到同样类型"),
          ("state-diff", "包装前后目标列类型的差异",
           "让读者看到按列名加类型转换替代整行展开，从而理解某类文档字段的类型漂移被挡住")]),

        ("事务回调与混合写禁令",
         "开发者可以在一个事务里只写一侧，或者显式放开混写；提交前会提交分析侧事务，中止时两侧一起回滚",
         [("timeline-gantt", "提交前提交分析事务与提交时仅释放资源的两条时间线",
           "让读者看到事务回调在提交前阶段提交分析侧事务，从而理解提交失败时后端事务仍能回滚"),
          ("step-machine", "认领命令号时比较期望值的推进",
           "让读者看到取命令号时若与期望不符就报错，从而理解同一事务里的另一类写入会被发现"),
          ("flow-chart", "混合写允许的四个放行条件",
           "让读者看到非事务块、不安全开关、强制标志与后台同步任一成立即放行，从而理解后台同步不会被自己挡住"),
          ("state-diff", "中止时临时表集合回滚前后的差异",
           "让读者看到当前集合从快照恢复，从而理解子事务语义在这里被有意拒绝")]),

        ("DuckDB 临时表与提交时清行语义",
         "会话临时表不会在系统目录里留下记录，后端退出自动清理；提交时清行由分析侧事务自己完成",
         [("collection-state", "当前临时表集合与事务起始快照两份映射",
           "让读者看到第一次修改前先拷贝一份快照，从而理解回滚能精确恢复"),
          ("flow-chart", "提交前阶段截断需清行临时表的分支",
           "让读者看到完成标志让后续表访问方法跳过重复截断，从而理解不会在分析事务提交后再开新事务"),
          ("graph-relate", "后端内存集合与系统目录的分工",
           "让读者看到临时表标识不写进目录，从而理解后端退出不会留下幽灵记录")]),
    ]),

    ("H 外部数据、扩展与配置", [
        ("COPY 语句转发到分析引擎",
         "用户可以对远端对象存储上的文件执行复制，系统先按后端权限检查，再把选项原样拼成分析引擎的复制命令",
         [("flow-chart", "识别远端 URI 协议的分支",
           "让读者看到协议匹配函数认出对象存储前缀，从而理解远端文件不会走本地路径"),
          ("sequence-diagram", "权限检查、拼装命令与执行复制的往返",
           "让读者看到先让后端规划一遍查询，从而理解行级安全开启的表会被明确拒绝"),
          ("array-segments", "复制选项按节点类型拼成一段段文本",
           "让读者看到数值与布尔不加引号、字符串加引号、列表再套括号，从而理解选项语义不丢失")]),

        ("扩展安装、自动加载与版本跟踪",
         "管理员装一个扩展后，当前连接不必重连就能加载；加载清单和仓库来源都持久化在后端表里",
         [("flow-chart", "自动安装与自动加载两个开关控制的两步",
           "让读者看到安装只在初始化阶段、加载还在连接刷新阶段，从而理解扩展表更新能即时生效"),
          ("graph-relate", "扩展表、序列值与连接刷新的指向",
           "让读者看到序列值变大就重新加载，从而理解新装扩展不必重连"),
          ("struct-layout", "扩展记录里名称、自动加载与来源三字段",
           "让读者看到内置仓库名不加引号、其他来源加引号，从而理解内置名字不会被当成路径")]),

        ("远端数据库连接串与会话提示",
         "开启远端数据库后，连接串由默认库、会话提示与令牌拼成；后台同步与普通会话按不同身份查找令牌",
         [("array-segments", "连接串里默认库、会话提示与令牌的拼接顺序",
           "让读者看到每段都经转义追加，从而理解特殊字符不会破坏连接串"),
          ("graph-relate", "外部服务器、用户映射与令牌的查找链",
           "让读者看到后台同步用服务器所有者、普通会话用当前用户，从而理解两种身份不会串用"),
          ("state-diff", "复用后台会话提示前后连接串的差异",
           "让读者看到后端可以沿用同一提示，从而理解多后端不会各自开一份远端会话")]),

        ("凭据脱敏与日志、查询标识清零",
         "用户写错含密钥的语句时，日志与统计表里都不会留下明文，除非管理员显式关掉脱敏",
         [("flow-chart", "令牌命中关键字后的截断分支",
           "让读者看到先按词法上下文判断字符串是否代码再查找，从而理解代码块里的字符串不会被误判"),
          ("state-diff", "脱敏前后日志与查询标识的差异",
           "让读者看到解析后钩子把含凭据的工具语句标识置零，从而理解统计模块不会存明文"),
          ("graph-relate", "日志钩子、解析钩子与开关的指向",
           "让读者看到同一个开关同时管两处，从而理解一处配置覆盖所有日志面")]),

        ("双轨参数与初始化后不可变约束",
         "管理员改参数时，一部分只影响后端包装层，一部分直接落到分析引擎；实例已经创建后后者会拒绝修改",
         [("matrix-grid", "后端参数与分析引擎选项的对应格",
           "让读者看到部分变量额外挂了初始化检查钩子，从而理解哪些参数改不了"),
          ("flow-chart", "引擎已初始化时修改被拒的分支",
           "让读者看到报错信息提示重连或回收实例，从而理解半配置状态不会被悄悄改坏"),
          ("sequence-diagram", "时区赋值钩子同步到分析引擎的往返",
           "让读者看到同步时不走事务检查的接口，从而理解会话回滚或信号重载也能同步")]),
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
