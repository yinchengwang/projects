# -*- coding: utf-8 -*-
"""pg_ivm 的特性清单与图规划（wiki v2）。

**这份文件与 aerospike_features.py / pg_cron_features.py 同构，但条目零复用**：
可迁移的只有三条颗粒度判据与 17 类骨架。pg_ivm 不是分布式 KV、不是向量索引、
也不是定时器，它是一个 PostgreSQL 扩展：把普通 SELECT 变成可增量维护的
物化视图（IMMV），在每张基表上装 BEFORE/AFTER 成对触发器，用语句前快照把
基表 RTE 改写成「前态」子查询，用转换表拼出「后态」delta，再把 delta
应用到 IMMV；聚合/DISTINCT/EXISTS/外连接各自有一套隐藏列与改写分支。
卡点集中在「前态怎么还原」「delta 怎么算」「隐藏列怎么记账」「并发怎么排序」。

源码锚点（实测自 D:\\opensource-repos\\extension\\pg_ivm）：
  pg_ivm.c                559 行 —— 用户函数、目录查询、drop 钩子与清理回调
  pg_ivm.h                 73 行 —— 四个目录列号与跨文件函数声明
  createas.c            2,138 行 —— 建 IMMV、限制检查、触发器安装、自动索引
  matview.c             5,094 行 —— 刷新、前后触发器、delta 计算与应用、事务回调
  subselect.c             112 行 —— CTE 内联（RTE_CTE 改 RTE_SUBQUERY）
  ruleutils.c              95 行 —— 按 PG 版本分派视图定义反解
  ruleutils_13.c         7,002 行 —— PG13 的反解副本
  ruleutils_14.c         7,330 行 —— PG14 的反解副本
  pg_ivm--1.0.sql          64 行 —— 初始目录与事件触发器
  pg_ivm--1.10.sql         60 行 —— pgivm schema、四列目录、GRANT
  pg_ivm--1.14--1.15.sql   73 行 —— get_create/get_restore 命令生成
  pg_ivm--1.16--1.17.sql   36 行 —— restore_immv 的 replace 选项
  以上为核心文件；repo_scale.py --show pg_ivm 实测 24,129 行 / 8 个文件，
  T0-微档，目标 20–30 页。本清单 30 条。

**README 与源码的出入（以源码为准）**：
  - README 说 create_immv 在高隔离级别「raises a warning」；源码 createas.c:416
    只在 do_refresh 路径 ereport(WARNING)，而 refresh_immv 路径在
    matview.c:569 与 849 是 ereport(ERROR)，两者不能混为一谈。
  - README 说 pg_ivm_immv 不进 pg_dump；源码 pg_ivm--1.14--1.15.sql 用
    ALTER EXTENSION DROP/ADD TABLE 实现，并配 get_restore_immv_commands()
    重建，不是简单的「跳过导出」。
  - README 说支持 count/sum/avg/min/max；源码 check_aggregate_supports_ivm()
    按 aggfnoid 逐个枚举内置 OID，用户自定义聚合在定义期就被拒。

**与同域前序项目的对照**：
  - pg / postgres 内核：本扩展不实现页布局、可见性规则或 WAL，只是调用
    LockRelationOid / GetTransactionSnapshot / SPI / finish_heap_swap 等内核
    API；pd_lower、HeapTuple、pg_class、XID、MVCC 这些内核词不属于它的机制。
  - pg-cron：同样是 PG 扩展，但 pg-cron 是后台定时器 + bgworker；pg_ivm 是
    DML 触发器驱动的视图维护，没有 cron.job、没有调度循环。
  - pgvector：pgvector 自己实现向量类型与索引访问方法；pg_ivm 不碰索引
    AM，只在 maintenance 前用 CreateIndexOnIMMV 挑唯一键。
  - leveldb：LSM / SSTable / compaction 是单机存储引擎词，pg_ivm 的「delta」
    是查询改写产生的行差集，不是 memtable 到文件的归并；brief 指定禁。
  - 可复用的只有图形状：前态/后态对比 ≈ state-diff，触发器配对计数 ≈
    collection-state，delta 应用 ≈ step-machine，并发排序 ≈ timeline-gantt。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字，不看挂几张图。
"""
# 深页白名单：跨多文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "create_immv 从 SQL 文本到 IMMV 的两阶段创建",
    "视图定义的限制检查在解析期拦下不支持的形态",
    "rewriteQueryForIMMV 给隐藏列腾出目标列位置",
    "StoreImmvQuery 与 restore 路径的注册时机",
    "在每张基表上成对安装前后维护触发器",
    "转换表经 tuplestore_copy 落到 TopTransactionContext",
    "IVM_immediate_before：快照与锁在改表前就位",
    "after 触发器配对计数与最后一次才推进维护",
    "get_prestate_rte 把基表 RTE 重写成前态子查询",
    "calc_delta 用后态减前态算出视图增量",
    "ivm_visible_in_prestate 用语句前快照裁决可见性",
    "apply_delta 把 old/new 增量落到 IMMV",
    "count/sum/avg 的增量公式与隐藏列",
    "min/max 删除极值后回表重算",
    "dangling 元组在删除与插入时双向维护",
    "refresh_immv 走堆交换而不是逐行更新",
    "lastivmupdate 与快照判定并发维护冲突",
    "事务回调与子事务清理维持 hash entry 一致",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 创建、定义与目录", [
        ("create_immv 从 SQL 文本到 IMMV 的两阶段创建",
         "开发者传一个视图定义字符串就能得到一张会自动更新的物化视图；函数返回的建表行数与普通 REFRESH 一致",
         [("arch-layers", "从用户函数到 ExecCreateImmv 的调用分层",
           "让读者看到 parseNameAndColumns 先拆限定名、transformStmt 再把 SelectStmt 包成 CreateTableAsStmt，从而理解这个函数只是 CTAS 的一层外壳"),
          ("sequence-diagram", "create_immv、RefreshImmvByOid 与 make_new_heap 的往返",
           "让读者看到先建空表再灌数据、索引在灌完之后才建，从而理解 NOTICE 为什么提示索引而不是建表失败"),
          ("step-machine", "skipData 与 ispopulated 在目录里的推进",
           "让读者看到 do_refresh 同时决定 RefreshImmvByOid 调用与 StoreImmvQuery 的标志位，从而理解 WITH NO DATA 路径为什么不进执行器"),
          ("state-diff", "创建前后 pg_ivm_immv 四列的差异",
           "让读者看到 immvrelid 与 viewdef 落定而 lastivmupdate 还空着，从而理解后续维护靠目录里的 viewdef 而不是原始 SQL")]),

        ("视图定义的限制检查在解析期拦下不支持的形态",
         "开发者写错视图定义时在建表阶段就收到明确报错，不会等到某次基表更新才炸",
         [("flow-chart", "check_ivm_restriction_walker 按节点类型分叉",
           "让读者看到 HAVING、ORDER BY、LIMIT、窗口函数与 setOperations 各自命中一条 ereport，从而理解拒绝发生在建表之前"),
          ("matrix-grid", "支持的查询形态与拒绝形态的对照格",
           "让读者看到内连接、外连接、DISTINCT、EXISTS、CTE 与 GROUPING SETS、VALUES、递归各行归位，从而理解清单的语义边界"),
          ("trace-path", "从 pull_vars_of_level 到 GetDefaultOpClass 的检查轨迹",
           "让读者看到系统列先被负 varattno 拦下、目标列类型再按 btree 访问方法校验，从而理解 json 列为何在建表时就失败"),
          ("tree-ops", "限制检查上下文在嵌套 Query 上的递归下切",
           "让读者看到 sublevels_up 随 RTE_SUBQUERY 递增，从而理解嵌套子查询里的聚合与 DISTINCT 为什么被单独拒绝")]),

        ("rewriteQueryForIMMV 给隐藏列腾出目标列位置",
         "开发者写的目标列在 IMMV 里保持着原来的顺序，维护所需的隐藏列被追加在后面不会串位",
         [("array-segments", "改写后目标列里用户列与 __ivm_ 隐藏列的排布",
           "让读者看到 EXISTS 计数列与聚合辅助列都追加在用户列之后，从而理解用户列名不能以 __ivm_ 开头"),
          ("state-diff", "改写前后 targetList 的差异",
           "让读者看到只追加非 resjunk 列而原列顺序不动，从而理解后续按 attnum 回读不会错位"),
          ("step-machine", "rewriteQueryForIMMV 追加隐藏列的推进",
           "让读者看到先校验列名字数、再把 EXISTS 改 LATERAL、最后补 count(*)，从而理解列名过多为什么直接报错"),
          ("graph-relate", "隐藏列名前缀与生成函数的对应关系",
           "让读者看到 __ivm_exists 由 rewrite_exists_subquery_walker 生成、__ivm_count 由 makeIvmAggColumn 生成，从而理解 getColumnNameStartWith 为什么按前缀扫描")]),

        ("pg_ivm_immv 目录：IMMV 的注册、查询与摘除",
         "运维可以用一张目录表列出所有 IMMV，删表后条目自动消失不用手工清理",
         [("struct-layout", "四列目录行的字段与类型排布",
           "让读者看到 immvrelid 是主键、viewdef 存节点文本、lastivmupdate 是 xid8，从而理解目录同时承担定义存储与并发水位"),
          ("graph-relate", "目录条目与 IMMV 表、主键索引的指涉",
           "让读者看到 immvrelid 指向真实 relid、pkey 建在 immvrelid 上，从而理解 isImmv 一次 systable 扫描就能判定"),
          ("flow-chart", "DROP 事件触发的目录清理路径",
           "让读者看到 PgIvmObjectAccessHook 与 sql_drop 事件触发器两条入口都调到 RemoveImmvEntry，从而理解改名的边界情况之外的清理都能自动完成"),
          ("collection-state", "一次扫描里命中的 IMMV 注册表项",
           "让读者看到 ScanKey 只按 immvrelid 等值命中一行，从而理解重复注册为什么会被 DUPLICATE_OBJECT 拦下")]),

        ("StoreImmvQuery 与 restore 路径的注册时机",
         "运维可以在已有表上补建 IMMV 元数据而不动表数据，用于 pg_upgrade 后的恢复",
         [("step-machine", "create 与 restore 两条路径写目录的先后",
           "让读者看到 create 先建表再 StoreImmvQuery、restore 直接写已有表，从而理解 restore 不需要重建表体"),
          ("matrix-grid", "populate × replace × ispopulated 的组合格",
           "让读者看到 populate 为假时保留原 populated 标志、replace 为真时先 RemoveImmvEntry，从而理解升级恢复的参数怎么选"),
          ("state-diff", "restore 前后目录里的 viewdef 与 ispopulated",
           "让读者看到 viewdef 被新定义覆盖而表数据保持不动，从而理解表定义不匹配报错来自 check_immv_compatibility"),
          ("trace-path", "restore_immv 从取 relid 到写目录的轨迹",
           "让读者看到 AccessExclusiveLock 先拿到才写目录，从而理解并发刷新插不进注册过程")]),
    ]),

    ("B 触发器与变更捕获", [
        ("在每张基表上成对安装前后维护触发器",
         "开发者只要改基表，IMMV 就会在同一事务里自动跟上；	self-join 也只装一套不会重复扣减",
         [("graph-relate", "一条基表上的八类触发器与两个入口函数",
           "让读者看到 INSERT、DELETE、UPDATE、TRUNCATE 各有前后两个触发器、分别指向 before 与 maintenance 函数，从而理解配对计数为什么必须成对出现"),
          ("tree-ops", "触发器安装递归遍历 Query 的轨迹",
           "让读者看到 RTE_SUBQUERY、CTE 与 JoinExpr 都继续下探并用 relids 去重，从而理解自连接不会装出两套触发器"),
          ("matrix-grid", "触发时机 × 事件类型的安装矩阵",
           "让读者看到 TRUNCATE 不论前后都强制使用独占锁，从而理解截断为什么要单独走路径"),
          ("sequence-diagram", "安装触发器与 CommandCounterIncrement 的往返",
           "让读者看到每次 CreateTrigger 后推进命令计数器，从而理解同一事务内新建的触发器立刻生效")]),

        ("转换表经 tuplestore_copy 落到 TopTransactionContext",
         "一次语句里改了很多行也能完整收集下来，不会被语句结束后的内存回收抹掉",
         [("collection-state", "一条基表的 old 与 new tuplestore 列表",
           "让读者看到每条语句各追加一份拷贝、多表多语句形成多个槽，从而理解维护必须等计数配平才启动"),
          ("flow-chart", "tg_oldtable 与 tg_newtable 的采集分叉",
           "让读者看到 INSERT 只有 new、DELETE 只有 old、UPDATE 两者都有，从而理解 has_old 与 has_new 如何决定 delta 方向"),
          ("array-segments", "tuplestore_copy 逐槽拷贝的内部布局",
           "让读者看到先 rescan 再把每个 slot 重新 put 到 work_mem 支持的新 tuplestore，从而理解引用旧事务内存是安全的"),
          ("timeline-gantt", "语句内多次触发的 tuplestore 累积时间线",
           "让读者看到 before 与 after 各自累加自己的计数，从而理解最后一次 after 才真正触发维护")]),

        ("IVM_immediate_before：快照与锁在改表前就位",
         "并发两个事务改不同基表时系统能排出先后，不会出现视图只反映一半改动的状态",
         [("sequence-diagram", "取快照、加锁、登记 hash entry 的往返",
           "让读者看到 RegisterSnapshot 与 LockRelationOid 都在写目录项之前完成，从而理解前态可见性有明确的时间点"),
          ("struct-layout", "MV_TriggerHashEntry 的计数、快照与 subxids 字段",
           "让读者看到前后计数、snapshot 与子事务列表同处一条 entry，从而理解一次语句的多重修改归并到一个状态机"),
          ("matrix-grid", "单基表 INSERT 与多表/聚合场景的锁级别格",
           "让读者看到 ex_lock 为真取 ExclusiveLock、否则取 RowExclusiveLock，从而理解锁升级只在必要路径发生"),
          ("flow-chart", "READ COMMITTED 与高隔离级别的快照入口分叉",
           "让读者看到 IsolationUsesXactSnapshot 决定用当前活动快照还是事务快照，从而理解并发可见性口径为什么不同")]),

        ("after 触发器配对计数与最后一次才推进维护",
         "一条 UPDATE 影响多行时只算一次 delta，不会因为逐行触发而把视图改坏",
         [("step-machine", "before_trig_count 与 after_trig_count 的推进",
           "让读者看到每次 AFTER 先自增、计数不等就立即返回，从而理解多表修改被合并到最后一次处理"),
          ("state-diff", "配平前后 entry 的计数与 tables 列表",
           "让读者看到 tables 已经收齐所有被改表、计数才相等，从而理解一次 delta 能覆盖多张基表"),
          ("timeline-gantt", "多张基表先后修改的 after 触发时间线",
           "让读者看到最后一次 AFTER 才调用 calc_delta 与 apply_delta，从而理解前态为什么必须用语句开始前的快照"),
          ("curve-plot", "改动表数量与单次维护开销的关系",
           "让读者看到表数增加时一次维护的重写次数线性上升，从而理解跨表更新为什么比单表更贵")]),

        ("IVM_prevent_immv_change 挡住对 IMMV 的直接写入",
         "用户直接 UPDATE 物化视图会被拒，而系统自己的增量维护仍能写入，两条路径不会混淆",
         [("flow-chart", "四种写入事件共用一道 BEFORE 闸门",
           "让读者看到 INSERT、DELETE、UPDATE、TRUNCATE 都走同一函数、只在维护深度为零时报错，从而理解内部写入为什么能穿过闸门"),
          ("step-machine", "immv_maintenance_depth 的开关推进",
           "让读者看到 Open 与 Close 成对包住内部写入，从而理解外部用户写与内部维护写靠深度区分"),
          ("matrix-grid", "外部写 × 内部维护 × 深度的放行格",
           "让读者看到只有深度大于零的写被允许，从而理解临时关闭维护后写 IMMV 的后果")]),
    ]),

    ("C delta 计算", [
        ("get_prestate_rte 把基表 RTE 重写成前态子查询",
         "系统能在基表已经被改过之后仍拿到「改之前」的那张表，用来算差集",
         [("step-machine", "从列清单到 UNION ALL 与 EXCEPT ALL 的拼接",
           "让读者看到先写 WHERE ivm_visible_in_prestate、再 UNION ALL 旧槽、EXCEPT ALL 新槽，从而理解前态并不是简单回滚快照"),
          ("struct-layout", "前态子查询的 SELECT 列表与 ctid 伪列",
           "让读者看到 row_number() 被转成文本当作 ctid，从而理解外连接悬空元组的计数有稳定标识"),
          ("state-diff", "改写前后 RTE 的 rtekind 与 relid",
           "让读者看到普通表 RTE 变成子查询 RTE、relid 被清成无效值，从而理解权限检查不会重复施加到派生表"),
          ("graph-relate", "original_rte、rte_paths 与重写 RTE 的指向",
           "让读者看到原 RTE 被复制保存、路径索引记进 rte_paths，从而理解后态改写能找回同一个位置")]),

        ("register_delta_ENRs 把转换表挂进查询环境",
         "维护查询可以像引用普通表一样引用「本次新增行集合」和「本次删除行集合」",
         [("graph-relate", "queryEnv、ENR 名与 query 的 RTE 列表对应",
           "让读者看到每个 tuplestore 注册成 ENR 并把 RTE 追加到 rtable，从而理解 delta 查询不需要新建物理表"),
          ("struct-layout", "__ivm_old_<oid>_<n> 名字的四段结构",
           "让读者看到名字由前缀、表 oid 与序号拼成，从而理解同一张表多次语句的槽不会撞名"),
          ("collection-state", "一次维护里注册的 ENR 集合",
           "让读者看到 old 与 new 各自独立编号，从而理解删除与插入方向能分别取用"),
          ("trace-path", "从注册 ENR 到追加 RTE 的轨迹",
           "让读者看到元数据带着行数与元组描述，从而理解规划期能拿到准确的行数估计")]),

        ("calc_delta 用后态减前态算出视图增量",
         "系统只对真正受影响的行产生增量，而不是把整张视图重算一遍",
         [("flow-chart", "delta 计算中前态与后态切换的分叉",
           "让读者看到 calc_delta 之后才调用后态改写，从而理解同一条查询跑两遍得到的是差集"),
          ("sequence-diagram", "DestReceiver、tuplestore 与 calc_delta 的往返",
           "让读者看到 old 与 new 两个接收器分别收集结果，从而理解增量先落在内存再交给应用阶段"),
          ("state-diff", "同一基表行在前后态视图中的取舍",
           "让读者看到前态有而后态没有的行进 old delta、反进出 new delta，从而理解多表改动要逐表循环"),
          ("matrix-grid", "自连接多条路径与 delta 结果的对应格",
           "让读者看到每条 rte_path 单独算一次 delta，从而理解自连接不会把同一改动套用两次")]),

        ("ivm_visible_in_prestate 用语句前快照裁决可见性",
         "已经被删掉的行仍能在前态里被看到，这是算删除增量的前提",
         [("flow-chart", "维护期外调用的拒绝分支",
           "让读者看到 in_delta_calculation 为假就直接报错，从而理解用户直接调用拿不到内部快照"),
          ("trace-path", "表 oid 加行指针到取行版本的路径",
           "让读者看到按行指针取版本并用保存的快照判定，从而理解删除行依然出现在前态里"),
          ("struct-layout", "可见性函数三个入参的含义",
           "让读者看到表 oid、行指针与视图 oid 分别定位表、行与状态项，从而理解为什么必须按视图 oid 查哈希表"),
          ("collection-state", "状态项里快照与改动表的当前内容",
           "让读者看到快照在 BEFORE 触发器注册、维护结束才注销，从而理解快照生命周期覆盖整条语句")]),

        ("无默认等号类型在集合运算前转文本",
         "自定义类型即使没有默认等号操作符，也能在集合运算里回退到文本比较而不是直接崩掉",
         [("flow-chart", "has_type_without_default_eqop 的分叉",
           "让读者看到类型缓存里找不到等号操作符时改走文本转换，从而理解集合运算的相等判定为什么能回退而不是直接报错"),
          ("state-diff", "转换前后 EXCEPT ALL 两侧的表达式差异",
           "让读者看到两侧都变成取文本的投影、外层再转回原类型，从而理解比较语义仍保持原类型"),
          ("array-segments", "UNION ALL 与 EXCEPT ALL 两段文本的拼接",
           "让读者看到旧表段在前、新表段以 EXCEPT ALL 跟后，从而理解多重度抵消发生在集合层")]),
    ]),

    ("D delta 应用与记账", [
        ("apply_delta 把 old/new 增量落到 IMMV",
         "系统把算出来的行差集真正写进视图，且只动受影响的行",
         [("flow-chart", "old_delta 与 new_delta 两条应用路径",
           "让读者看到旧增量走删除或减计数、新增量走插入或加计数，从而理解一对内存表如何合成净变化"),
          ("step-machine", "SPI_connect 到 SPI_finish 的推进",
           "让读者看到维护深度在连 SPI 之前打开、在结束之前关闭，从而理解内部写视图不会触发防改闸门"),
          ("graph-relate", "keys、聚合 SET 片段与目标列的引用",
           "让读者看到无聚合用全部列做键、有聚合用 GROUP BY 列做键，从而理解更新定位的依据"),
          ("state-diff", "应用 delta 前后 IMMV 行的差异",
           "让读者看到只有被增量命中的行被改动，从而理解增量维护与全量刷新的分界")]),

        ("count/sum/avg 的增量公式与隐藏列",
         "聚合视图不用保存明细也能增量更新，开发者看到的是熟悉的 count/sum/avg 列",
         [("struct-layout", "__ivm_count_<列> 与 __ivm_sum_<列> 的派生列布局",
           "让读者看到 makeIvmAggColumn 为每个聚合追加计数与求和列，从而理解平均值不必存原始明细"),
          ("state-diff", "插入前后求和与计数辅助列的更新",
           "让读者看到求和加增量求和、计数加增量计数，从而理解删除路径用减法对称"),
          ("flow-chart", "SET 子句生成器按聚合名分派",
           "让读者看到 count、sum、avg 与最小最大值各走自己的生成器，从而理解新聚合需要显式登记"),
          ("trace-path", "平均值由求和除以计数重算的轨迹",
           "让读者看到结果按聚合类型转换后写回，从而理解浮点误差的来源")]),

        ("min/max 删除极值后回表重算",
         "删掉当前最小或最大的那行后视图仍能给出正确极值，代价是局部回表",
         [("flow-chart", "重算条件判定的分叉",
           "让读者看到更新语句的 RETURNING 返回受影响行的键，从而理解不是每次删除都要扫基表"),
          ("sequence-diagram", "回表求新极值再写回的往返",
           "让读者看到重算计划取新值、写值计划再更新视图，从而理解重算仍走缓存的执行计划"),
          ("curve-plot", "命中极值的删除比例与维护代价曲线",
           "让读者看到比例越高回表次数越多，从而理解极值热点场景为什么慢"),
          ("collection-state", "待重算行的集合内容",
           "让读者看到只有被 RETURNING 标记的行进入集合，从而理解重算范围被限制")]),

        ("DISTINCT 视图用 __ivm_count__ 记录多重度",
         "基表里重复的行在视图里只出现一次，删掉最后一份才真正消失",
         [("state-diff", "删除重复行前后多重度的变化",
           "让读者看到计数减一而视图行仍在，从而理解多重度归零才真正删行"),
          ("graph-relate", "多重度列、键列与 use_count 的指涉",
           "让读者看到 DISTINCT 与聚合共用同一套计数骨架，从而理解两者可以复用应用路径"),
          ("matrix-grid", "插入新值、值已存在与删除最后一份的格",
           "让读者看到只有三种组合改变可见行，从而理解计数为什么比全表去重便宜"),
          ("step-machine", "count(*) 从查询改写到应用的推进",
           "让读者看到分组子句由 DISTINCT 变换构造，从而理解没有 GROUP BY 的 DISTINCT 也走分组")]),

        ("CreateIndexOnIMMV 为增量维护挑唯一键",
         "建视图时系统尽量自动建唯一索引，让后续按行定位走索引而不是全表扫",
         [("flow-chart", "GROUP BY、DISTINCT 与基表主键三条取键路径",
           "让读者看到三种来源分别生成索引列，从而理解 NOTICE 只在三者都没有时出现"),
          ("matrix-grid", "视图形态 × 自动索引列的对照格",
           "让读者看到无 GROUP BY 的聚合不建索引、DISTINCT 用全部目标列，从而理解索引不是随意挑的"),
          ("state-diff", "建索引前后行定位代价的差异",
           "让读者看到有唯一键时按键走索引、没有则顺序扫描，从而理解删掉索引后更新为什么变慢"),
          ("trace-path", "取基表主键属性到比对已有索引的轨迹",
           "让读者看到先收集属性再调用兼容性检查，从而理解已有索引不会被重复创建")]),
    ]),

    ("E 复杂查询形态", [
        ("聚合函数白名单只放行五种内置函数",
         "开发者写 count/sum/avg/min/max 能自动维护，写自定义聚合会在建视图时明确失败",
         [("matrix-grid", "五种放行聚合与拒绝项的对照格",
           "让读者看到 check_aggregate_supports_ivm 按内置函数 oid 分支，从而理解自定义聚合为什么在定义期被拒"),
          ("flow-chart", "按聚合函数 oid 的分派路径",
           "让读者看到只有白名单内的 oid 才放行，从而理解增加聚合支持必须改源码"),
          ("trace-path", "从 Aggref 的聚合 oid 到白名单的轨迹",
           "让读者看到检查发生在建表期而不是维护期，从而理解运行期不再判定聚合合法性"),
          ("struct-layout", "聚合节点与派生列的字段关系",
           "让读者看到聚合结果类型决定平均值的转换类型，从而理解数值类型选择影响精度")]),

        ("EXISTS 子查询改写成 LATERAL 加 HAVING",
         "带 EXISTS 条件的视图也能增量维护，重复匹配不会让布尔结果失真",
         [("step-machine", "SubLink 到 LATERAL 项的改写推进",
           "让读者看到先加计数列再把条件换成 HAVING 大于零，从而理解重复行不再改变布尔结果"),
          ("tree-ops", "改写遍历在 BoolExpr 上的递归",
           "让读者看到 AND 分支里的 SubLink 被换成真值常量，从而理解多条件只保留一个计数来源"),
          ("state-diff", "改写前后 WHERE 与 FROM 的差异",
           "让读者看到 SubLink 从条件里消失、FROM 末尾多出横向子查询，从而理解后续为什么按列名前缀查找"),
          ("flow-chart", "聚合与 EXISTS 同时出现的拒绝分支",
           "让读者看到已有聚合时直接报不支持，从而理解两套计数骨架不能叠加")]),

        ("外连接归一化成 Term 的 bag union",
         "LEFT/RIGHT/FULL JOIN 视图也能维护，系统把连接树拆成若干可独立计算的行集合",
         [("tree-ops", "归一化处理对 JoinExpr 的下切",
           "让读者看到三种外连接都把条件收进单独列表，从而理解反连接项从哪里产生"),
          ("matrix-grid", "四种连接类型生成的项对照格",
           "让读者看到外连接额外保留一侧的项，从而理解悬空元组为什么被当成一等公民"),
          ("graph-relate", "项的内连接表集与反连接表集的指向",
           "让读者看到每项由两部分位集组成，从而理解合并时如何消去超集"),
          ("array-segments", "归一化后项列表的分段形态",
           "让读者看到结果是一串项而不是一棵连接树，从而理解增量可以逐项计算")]),

        ("dangling 元组在删除与插入时双向维护",
         "被连接的一侧删掉行后，保留侧的行仍以空值扩展的形式留在视图里",
         [("flow-chart", "补悬空与删悬空两条路径的分叉",
           "让读者看到旧增量触发补悬空、新增量触发删悬空，从而理解外连接视图不会漏掉保留行"),
          ("sequence-diagram", "遍历项到拼接存在性条件的往返",
           "让读者看到每个项生成反条件再执行，从而理解悬空判定发生在视图侧"),
          ("state-diff", "删除被连接行前后视图的悬空行差异",
           "让读者看到被连接行消失但保留侧行仍在并补一行空值扩展，从而理解外连接语义被维持"),
          ("space-scale", "主增量与补充增量的规模比例",
           "让读者看到悬空增量通常远小于主增量，从而理解外连接维护的主要成本在哪里")]),

        ("CTE 在维护前被内联成子查询",
         "开发者可以用 WITH 写清晰的视图定义，维护阶段不需要再处理 WITH 的作用域",
         [("graph-relate", "CTE 引用项被替换成子查询项",
           "让读者看到 RTE_CTE 变成 RTE_SUBQUERY 并清掉 CTE 专用字段，从而理解维护期不再依赖 WITH 名字"),
          ("tree-ops", "按先内容后替换顺序的遍历",
           "让读者看到层级计数随遍历增减，从而理解嵌套 CTE 的外层引用不会错位"),
          ("step-machine", "外层变量层级调整的推进",
           "让读者看到跨层级引用时上提变量层级，从而理解外层列仍指向正确查询"),
          ("flow-chart", "未引用 CTE 被跳过的分支",
           "让读者看到引用计数为零就跳过、随后清空列表，从而理解未引用 WITH 为什么被限制检查禁止")]),
    ]),

    ("F 刷新、并发与运维", [
        ("refresh_immv 走堆交换而不是逐行更新",
         "开发者可以主动全量重建视图，也可以临时关掉增量维护再批量导入数据",
         [("sequence-diagram", "刷新入口、建临时堆与交换文件的往返",
           "让读者看到新数据先落临时表再交换物理文件，从而理解全量刷新不是原地删除"),
          ("cache-hierarchy", "临时堆、视图堆与索引的层级关系",
           "让读者看到高版本把 search_path 收紧到 pg_catalog, pg_temp、新数据先写临时堆，从而理解刷新期用户函数不会改写解析且读到的仍是旧版本"),
          ("state-diff", "交换前后视图文件与索引的差异",
           "让读者看到交换时重建索引、旧文件被丢弃，从而理解刷新期间访问被锁挡住"),
          ("flow-chart", "skipData 与截断形态的路径分叉",
           "让读者看到无数据刷新先删触发器、截断再按视图形态选择直接截断或重算，从而理解维护何时被暂停")]),

        ("lastivmupdate 与快照判定并发维护冲突",
         "两个事务同时改同一视图时系统能识别谁先谁后，必要时让后提交者重试而不是产出错误结果",
         [("sequence-diagram", "拿到锁后读取最后更新时间判冲突的往返",
           "让读者看到取到完整事务号后再按事务快照判定，从而理解拿到锁不等于一定安全"),
          ("timeline-gantt", "两个事务先后维护同一视图的时间线",
           "让读者看到后提交者必须等前提交者、高隔离级别下直接抛错，从而理解并发异常如何被挡住"),
          ("struct-layout", "最后更新时间列的类型与写入点",
           "让读者看到提交回调用顶层事务号写入，从而理解目录里存的是提交时刻而不是语句时刻"),
          ("matrix-grid", "隔离级别 × 加锁结果的处置格",
           "让读者看到读提交下等待、高隔离下抛错两格，从而理解建视图时为什么只给警告")]),

        ("事务回调与子事务清理维持 hash entry 一致",
         "事务回滚或保存点回滚后内存状态不会残留，下次维护从干净状态开始",
         [("step-machine", "子事务号登记与删除的推进",
           "让读者看到 BEFORE 触发器登记当前子事务、回滚只删自己那一项，从而理解嵌套回滚不会误清状态"),
          ("flow-chart", "回滚与预提交两条回调路径",
           "让读者看到回滚清内存表、预提交写最后更新时间再移除条目，从而理解两条路径都不留悬空状态"),
          ("state-diff", "提交前后内存表与目录的差异",
           "让读者看到哈希项消失而目录多出更新时间，从而理解内存态与持久态的分工"),
          ("collection-state", "一次事务里多个视图的状态项集合",
           "让读者看到哈希按视图 oid 索引、每个条目独立清理，从而理解多视图更新互不串扰")]),

        ("restore_immv 与 pg_dump/pg_upgrade 的元数据恢复",
         "运维在升级或逻辑恢复后能用一条脚本重建所有 IMMV 定义，而不用重导表数据",
         [("flow-chart", "replace 开关与权限校验的分叉",
           "让读者看到带替换选项要求超级用户、否则要求属主，从而理解升级恢复为什么需要提权"),
          ("sequence-diagram", "导出脚本到命令生成函数的往返",
           "让读者看到脚本用 psql 取回恢复命令文本，从而理解目录内容不进导出也能重建"),
          ("step-machine", "校验、写目录、建触发器与索引的三步",
           "让读者看到先做表定义兼容检查再写元数据，从而理解不匹配时不会留下半注册状态"),
          ("state-diff", "升级前后视图定义文本的差异",
           "让读者看到定义由新版本反解生成、旧节点文本被替换，从而理解内部表示为什么不能跨版本直接搬运")]),

        ("get_immv_def 与规则反解重建视图定义",
         "运维能看到视图的 SELECT 文本，并据此生成重建命令，误以为它保留原文是常见误解",
         [("graph-relate", "反解入口、取定义与生成视图文本的调用",
           "让读者看到先取 Query 再按版本选反解实现，从而理解得到的是重构件而不是原始输入"),
          ("layer-graph", "规则反解在三个 PG 版本区间的分层",
           "让读者看到版本宏决定包含哪份副本或调用公开函数，从而理解仓库为什么带两份巨型反解文件"),
          ("state-diff", "原始 SQL 与反解 SQL 的差异",
           "让读者看到列名被元组描述覆盖、格式受缩进标志影响，从而理解重建命令用的是反解文本"),
          ("trace-path", "从目录节点文本到 SELECT 文本的轨迹",
           "让读者看到先把字符串还原成查询树再反解，从而理解节点表示才是唯一真源")]),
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
