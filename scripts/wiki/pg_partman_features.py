# -*- coding: utf-8 -*-
"""pg-partman 的特性清单与图规划（wiki v2）。

**这份文件与 pg_cron_features.py / aerospike_features.py 同构，但条目零复用**：
可迁移的只有三条颗粒度判据与 17 类骨架。pg-partman 不是 PostgreSQL 存储内核，
也不是 pgvector 那种索引访问方法扩展；它是挂在声明式分区之上的自动化运维层：
用两张配置表记录每个分区集的间隔、预建数、保留期与附加约束列，再由维护函数
按最大已有值补建子表、按保留期回收旧表，并可把默认表或外部源表的数据分批
搬进子表。卡点集中在时间/ID 两套后缀边界、epoch 与文本编码器、
run_maintenance 的逐集循环、后台工作进程的两级注册、detach/keep/move 三条
保留分支、约束排除的 min/max 快照与 optimize_constraint 回退、以及异步回填
的临时表恢复协议上。

源码锚点（实测自 D:\\opensource-repos\\extension\\pg-partman）：
  src/pg_partman_bgw.c             556 行 —— GUC、常驻 BGW、动态 BGW、SPI 调用
  sql/tables/tables.sql            189 行 —— part_config / part_config_sub 与校验函数
  sql/functions/create_partition.sql      673 行 —— 分区集创建主入口与全部准入检查
  sql/functions/create_partition_time.sql 425 行 —— 时间边界、epoch、文本编码、子分区
  sql/functions/create_partition_id.sql   321 行 —— ID 边界、list/range 挂接
  sql/functions/calculate_time_partition_info.sql 52 行 —— base_timestamp 与 datetime_string
  sql/functions/drop_partition_time.sql   347 行 —— 保留期判定、detach、索引、发布
  sql/functions/drop_partition_id.sql     343 行 —— ID 版保留回收
  sql/functions/run_maintenance.sql       529 行 —— 逐集扫描、premake 补建、保留与异常隔离
  sql/functions/apply_constraints.sql     266 行 —— 附加 min/max 约束与 optimize_constraint
  sql/functions/partition_data_time.sql   402 行 —— 时间数据从默认表分批回填
  sql/functions/partition_data_id.sql     240 行 —— ID 数据分批回填
  sql/functions/undo_partition.sql        499 行 —— 撤销分区并把数据搬回目标表
  sql/functions/partition_gap_fill.sql    204 行 —— 时间/ID 缺口补齐
  sql/functions/create_sub_partition.sql  238 行 —— 子分区的破坏性重建
  sql/functions/show_partitions.sql       153 行 —— 按区间边界文本排序
  sql/functions/show_partition_info.sql   201 行 —— 从 relpartbound 反解边界
  sql/functions/show_partition_name.sql   153 行 —— 由值反推目标子表
  sql/functions/inherit_template_properties.sql 247 行 —— 唯一索引/主键/UNLOGGED 继承
  sql/functions/inherit_replica_identity.sql    82 行 —— 副本标识继承
  sql/functions/util_uuid7_time.sql       47 行 —— uuid7 编解码，IMMUTABLE 供规划期裁剪
  sql/procedures/partition_data_async.sql 310 行 —— 临时存储表与 in_progress 标记
  sql/procedures/run_maintenance_proc.sql  58 行 —— 逐集 COMMIT 与 pg_sleep
  bin/common/vacuum_maintenance.py       226 行 —— 按事务年龄筛选冻结子表
  bin/common/check_unique_constraint.py   96 行 —— 跨分区唯一性外部巡检
  bin/common/dump_partition.py           129 行 —— 归档后按哈希校验并删除
  repo_scale.py --show pg-partman 登记 1,007 行 / 4 个结构性源码文件（1 个 .c + 3 个
  辅助 .py）/ T0-微档。sql/ 另有 242 个 .sql 文件，按该脚本口径不计入档位，
  但本清单的机制锚点全部落在这些真实 SQL 源码里，不是从 README 抄来的。
  README 说「分区维护可在数据库内调度」——源码里对应 _PG_init 注册常驻 BGW、
  再由 pg_partman_bgw_run_maint 经 SPI 调用 run_maintenance_proc；README 说
  「约束排除可跳过旧子表」——源码里对应 apply_constraints 对 constraint_cols
  取 min/max 后添加 partmanconstr_ 前缀检查，并用 optimize_constraint 回退若干子表；
  README 说「支持 UUIDv7 时间分区」——源码里是 uuid7_time_encoder/decoder 两个
  IMMUTABLE 函数，CHANGELOG 明确旧 VOLATILE 版本会挡住规划期裁剪。

**与同域前序项目的对照**：
  - postgres 内核特性页讲的是页布局、元组可见性与 WAL 机制；pg-partman 只调用
    声明式分区的 DDL（CREATE/ATTACH/DETACH）、系统目录与咨询锁，自己不实现任何
    存储结构。设计文档点名的内核词在本清单里一律不出现。
  - pg_cron 也是 PG 扩展，但它是按 cron 表达式发起 SQL 的调度器；pg-partman 的
    后台工作进程只是 run_maintenance_proc 的触发器，真正的状态机在分区配置表与
    子表边界上。
  - pgvector / vectorchord 的索引访问方法、距离算子与此无关；pg-partman 优化的是
    分区裁剪，靠的是区间约束与统计信息，不是向量索引。
  - 可复用的只有图的形状：配置字段表 ≈ 存储结构图；premake 补建 ≈ 状态变化图；
    保留分支 ≈ 流程图；回填往返 ≈ 时序图。
  - pg-partman 自己的 part_config / constraint / attach / detach / default 不是串词。
    本机源码是社区版，清单只对实际存在于 sql/ 与 src/ 的机制单独成页。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字（跨多文件、
多次状态跃迁、失败模式多），不看挂几张图。
"""
# 深页白名单：跨三四文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "分区集创建：从 create_partition 到首轮子分区与默认分区",
    "时间分区后缀与边界：datetime_string/base_timestamp/epoch 编码器链",
    "模板表与父表属性继承到新子表",
    "run_maintenance 的分区集扫描与 premake 补建",
    "后台工作进程：GUC、常驻 master、动态 BGW 与 SPI 调用 run_maintenance_proc",
    "保留策略：drop_partition_time/id 的 detach、keep 与 move 分支",
    "约束排除：apply_constraints 的 min/max 与 optimize_constraint 回退",
    "partition_data_async 的临时表与 in_progress 标记恢复",
    "undo_partition 的数据回搬与配置清理",
    "子分区：create_sub_partition 的破坏性重建与 part_config_sub",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 配置表与类型准入", [
        ("part_config 与 part_config_sub 的配置字段布局",
         "运维在一张表里集中登记每个分区集的间隔、预建数、保留期与附加约束列，把分区管理的策略都写成数据，子分区集用另一张外键关联的表单独配置",
         [("struct-layout", "两张配置表的关键字段按声明顺序排布",
           "让读者看到 parent_table 是主键、sub_parent 外键延迟到事务末校验、布尔默认值成组出现，从而理解为什么配置写入顺序会影响子分区创建"),
          ("space-scale", "一个分区集的必填字段与可空字段的比例",
           "让读者看到 control/interval/premake 必填而 retention/模板可空，从而理解哪些配置缺了就根本无法建分区"),
          ("graph-relate", "part_config、part_config_sub 与分区集的拥有关系",
           "让读者看到子配置通过 sub_parent 指回主配置并级联删除，从而理解清理父集配置时子配置不会残留"),
          ("collection-state", "一次维护循环读到的分区集配置快照",
           "让读者看到每行就是一个待维护的分区集而不是一张大宽表，从而理解维护任务为什么能逐集跳过而不互相干扰")]),

        ("check_control_type 的四类控制列判定",
         "建集时函数把控制列归为时间、整数、文本或 UUID 四类，类型不匹配就直接拒绝，避免建出无法裁剪的分区集",
         [("matrix-grid", "列类型与 general_type 的四类映射格",
           "让读者看到 timestamptz/date 归 time、int2/int4/int8/numeric 归 id、text/varchar 与 uuid 各自成类，从而理解为什么 numeric 列也能按 ID 分区"),
          ("flow-chart", "未知类型返回 NULL 后的拒绝分支",
           "让读者看到判定查的是系统目录里的 typname 而不是输入字符串，从而理解改名同义词也不能绕过类型检查"),
          ("trace-path", "控制列名从参数到系统目录再到返回值的轨迹",
           "让读者看到路径先按模式名与表名定位再匹配列名，从而理解同名列分属不同表时不会串型")]),

        ("check_name_length 的 63 字节截断与后缀保护",
         "后缀时间戳或 ID 拼到表名后可能超过 PostgreSQL 的对象名上限，函数按字节截断但把后缀完整保留",
         [("array-segments", "父表名、_p 标记与后缀的拼接分段",
           "让读者看到 p_table_partition 为真时先插入 _p 再追加后缀，从而理解截断后仍能按后缀唯一识别子表"),
          ("flow-chart", "名字未超限与超限两条路径",
           "让读者看到先用 name 类型转换做乐观判定、超限时才反向取字符，从而理解常见短名不会付出额外计算"),
          ("state-diff", "长表名截断前后的字节构成变化",
           "让读者看到后缀从尾部移到保留位而父名被裁剪，从而理解多字节字符下为什么按字符而不是字节 substr")]),

        ("epoch 四档与时间、文本、UUID 编码器",
         "整数列也能按时间分区：epoch 指定秒/毫秒/微秒/纳秒换算，文本与 UUID 列则改用编码器把时间写成可比较字符串",
         [("matrix-grid", "epoch 档位与内建区间边界写法的对照格",
           "让读者看到 none 用 timestamptz 字面量、其余档位用整数乘除数，从而理解同一张配置表如何承载四类控制列"),
          ("flow-chart", "控制列类型与编码器是否设置的准入分叉",
           "让读者看到 text/uuid 必须同时给编码与解码函数而整数列禁止给，从而理解配置错误为何在建集期就暴露"),
          ("trace-path", "一条文本时间值从编码器到挂接边界的轨迹",
           "让读者看到 v_time_encoder_safe 先被规范化再拼进 SQL，从而理解用户提供的函数名不会变成注入点")]),

        ("maintenance_order 与自动维护开关",
         "运维可以给分区集排维护顺序，也能单独关掉某个集的自动维护，让后台进程按可控节奏推进",
         [("collection-state", "自动维护开启的分区集按序号排队",
           "让读者看到 automatic_maintenance 为 on 的行才进入循环、NULL 序号排最后，从而理解关掉一个集不影响其他集"),
          ("flow-chart", "指定父表与全量扫描两种入口的筛选分支",
           "让读者看到传 parent_table 时忽略 automatic_maintenance 开关，从而理解手工维护为什么能强制跑被关掉的集"),
          ("curve-plot", "维护间隔与单轮耗时、落后程度的取舍",
           "让读者看到间隔调长单轮更稳但预建落后更久，从而理解间隔参数不是越小越好")]),
    ]),

    ("B 分区创建与时间/ID 边界", [
        ("分区集创建：从 create_partition 到首轮子分区与默认分区",
         "开发者把一张已声明分区的父表交给扩展，函数校验通过后调用 create_partition_time 或 create_partition_id 预建首轮子表、必要时递归建子分区并挂上默认分区",
         [("sequence-diagram", "父表校验、锁定、建子表、建默认表的往返",
           "让读者看到 ACCESS EXCLUSIVE 锁包住整段 DDL、校验都发生在锁前，从而理解并发写入为何不会看到半配置的分区集"),
          ("step-machine", "准入校验、模板表、预建数组与挂接的推进",
           "让读者看到每步只改一个局部变量或一张配置表，从而理解异常发生时能从证据链定位到具体步骤"),
          ("flow-chart", "时间集与 ID 集两条建表路径的分叉",
           "让读者看到控制列类型先分流再各自算边界，从而理解同一入口为什么能服务两种分区语义"),
          ("graph-relate", "父表、模板表、子表与默认分区的指向",
           "让读者看到默认分区最后 attach 且 attrs 与父表一致，从而理解未匹配数据为什么有落点")]),

        ("时间分区后缀与边界：datetime_string/base_timestamp/epoch 编码器链",
         "时间间隔决定后缀精度，base_timestamp 决定对齐粒度，epoch 或文本编码器决定边界以什么类型写进分区约束",
         [("struct-layout", "base_timestamp 计算时用到的间隔档位",
           "让读者看到千年/世纪/十年/年/月/日/时/分按区间逐级 date_trunc，从而理解超长间隔为什么不会生成错误后缀"),
          ("step-machine", "时间数组逐项追加并跳过溢出项的推进",
           "让读者看到 datetime_field_overflow 只跳过当前项而继续后续循环，从而理解远端时间溢出不会毁掉整批预建"),
          ("state-diff", "epoch 为 none 与非 none 时挂接边界的变化",
           "让读者看到内建约束换成整数后额外补一条时间检查，从而理解 create_partition_time 如何同时满足规划期裁剪与业务可读边界"),
          ("trace-path", "一个时间戳从间隔到子表名的轨迹",
           "让读者看到 to_char 的 datetime_string 与 show_partition_info 反解共用同一套格式，从而理解命名与边界不会错位")]),

        ("ID 分区起点与 offset_id 的对齐计算",
         "整数列按区间取模对齐起点，offset_id 可以把整组边界平移，预建数同时向前和向后展开",
         [("step-machine", "最大值取整、加偏移、向前向后展开的推进",
           "让读者看到起始 ID 先减去余数再加 offset_id，从而理解自定义起点与已有数据如何共存"),
          ("space-scale", "区间宽度与预建子表覆盖的 ID 跨度",
           "让读者看到 premake 直接乘区间宽度得到预建数量，从而理解 create_partition_id 调大预建会线性增加空表数量"),
          ("flow-chart", "range 与 list 两种挂接写法的分叉",
           "让读者看到 list 允许区间为 1 而 range 拒绝，从而理解单值分区为什么必须显式声明类型")]),

        ("默认分区的创建与忽略默认数据开关",
         "未落入任何区间的数据进默认分区；维护时可以选择忽略其中的最大值，避免旧数据干扰新边界",
         [("tree-ops", "父节点下默认子表与区间子表的挂载结构",
           "让读者看到 show_partitions 把 default 单独排在首位，从而理解维护循环为什么能先识别它再排除"),
          ("state-diff", "忽略与不忽略默认数据时当前最大值的差异",
           "让读者看到 ignore_default_data 为真时最大值被清空，从而理解故意留脏数据会阻止新边界扩张"),
          ("matrix-grid", "默认表存在与否和源表参数设置的组合格",
           "让读者看到把 source_table 设成默认表会被直接拒绝，从而理解回填为什么不会把数据搬回原处")]),

        ("模板表与父表属性继承到新子表",
         "核心声明式分区不复制唯一索引、主键和副本标识，扩展用 template_table 指定的模板表与继承函数把它们补到每个新子表",
         [("layer-graph", "父表、模板表与新子表三层各自的属性副本",
           "让读者看到模板只提供唯一索引与主键、父表提供统计目标，从而理解两层来源不能互相替代"),
          ("graph-relate", "模板索引与父表索引去重比对的指向",
           "让读者看到重复索引按定义文本识别后跳过，从而理解 inherit_template_properties 不会重复创建同名索引"),
          ("state-diff", "继承前后子表 UNLOGGED 与关系选项的变化",
           "让读者看到未分区子表才继承这些属性、已是子分区父表的会被跳过，从而理解多层分区不会误写属性")]),

        ("建集准入校验与版本兼容检查",
         "建集前检查 schema 限定名、父表已分区、控制列非空、PG 版本与旧间隔格式，把配置错误挡在 DDL 之外",
         [("flow-chart", "多项准入检查依次失败的分叉",
           "让读者看到旧版 yearly/monthly 间隔被显式拒绝而不是静默转换，从而理解升级后的语义变化"),
          ("matrix-grid", "父表分区策略与控制列类型的合法组合格",
           "让读者看到只有 range/list 且单列通过、其他组合直接报错，从而理解多列分区为何暂不支持"),
          ("trace-path", "输入表名到系统目录对象的解析轨迹",
           "让读者看到 split_part 只接受两段式名字，从而理解带点号的库名会在进入 DDL 前被拒")]),
    ]),

    ("C 维护循环与后台调度", [
        ("run_maintenance 的分区集扫描与 premake 补建",
         "维护函数按序扫描配置表，找到每个集的最大已有值，补足 premake 张子表后执行保留回收并记录运行时间",
         [("flow-chart", "时间集与 ID 集两套补建循环的分支",
           "让读者看到两条循环都在创建成功时才置 analyze 标志，从而理解空集不会触发无谓统计"),
          ("collection-state", "逐集游标指向的当前配置行与计数变量",
           "让读者看到每个集开始时把当前时间戳或 ID 重置为空，从而理解上一个集的值不会泄漏到下一个集"),
          ("timeline-gantt", "扫描、补建、回收与统计在时间轴上的重叠",
           "让读者看到同一轮内先补建再回收，从而理解刚建的分区不会被同一轮保留策略立刻删掉"),
          ("state-diff", "补建前后 maintenance_last_run 与子表数量的变化",
           "让读者看到成功才写时钟、异常则清空该字段，从而理解下一轮如何识别上一次失败")]),

        ("后台工作进程：GUC、常驻 master、动态 BGW 与 SPI 调用 run_maintenance_proc",
         "共享预加载时注册常驻进程，它按间隔分裂出每个数据库的动态进程，动态进程用 SPI 调用维护过程后自行退出",
         [("sequence-diagram", "从 SIGHUP 到动态进程结束的完整往返",
           "让读者看到主进程用 dbcounter 整数传参而动态进程自己重解析 GUC，从而理解字符串参数为何不直接跨进程传递"),
          ("arch-layers", "配置层、常驻进程、动态进程与 SPI 层的依赖",
           "让读者看到动态进程各自建 Portal 并执行非原子过程，从而理解每个数据库的提交相互独立"),
          ("state-diff", "动态进程连接前后扩展存在性与 schema 的解析变化",
           "让读者看到未安装扩展的库会优雅退出而不是报错，从而理解多库集群不会因为一个空库卡住维护"),
          ("curve-plot", "维护间隔与进程数量、数据库数量的关系",
           "让读者看到间隔缩短会让动态进程启动更频繁，从而理解 interval 与 max_worker_processes 的呼应")]),

        ("咨询锁与副本只读保护",
         "并发的维护调用靠 pg_advisory 咨询锁互相排斥，备机上直接返回，避免在主备同时改配置表",
         [("collection-state", "事务级咨询锁与会话级咨询锁的占用状态",
           "让读者看到函数版用事务锁而过程版用会话锁，从而理解过程版为何必须显式释放"),
          ("matrix-grid", "锁获取成功、失败与处于恢复模式的三格结果",
           "让读者看到任一条件不满足都直接返回而不是排队，从而理解维护错过一轮不会堆积成风暴"),
          ("flow-chart", "加锁失败后 NOTICE 与静默返回的分支",
           "让读者看到失败只发 NOTICE 不改配置，从而理解监控脚本如何区分正常跳过与异常")]),

        ("维护异常隔离与 maintenance_last_run 重置",
         "单个分区集维护出错只记警告并继续下一个集，同时把该集的上次运行时间清空供下一轮重试",
         [("state-diff", "异常集与正常集的维护时间戳对比",
           "让读者看到异常集被清空而其他集照常写入，从而理解一个坏集不会拖住整轮维护"),
          ("timeline-gantt", "异常捕获与外层循环继续推进的时间线",
           "让读者看到 CONTINUE 在内层 BEGIN 块里生效，从而理解失败集之后的配置行仍会被处理"),
          ("flow-chart", "异常诊断字段拼接与告警出口",
           "让读者看到 GET STACKED DIAGNOSTICS 把上下文与提示一起输出，从而理解日志如何保留定位线索")]),

        ("run_maintenance_proc 的逐集提交与 pg_sleep 间隔",
         "过程版为每个分区集单独提交并插入可配置休眠，让大型分区集之间有机会让出资源",
         [("timeline-gantt", "每个配置行后 COMMIT 与休眠的时间切分",
           "让读者看到 COMMIT 发生在 pg_sleep 之前，从而理解其他会话何时能看到本轮结果"),
          ("sequence-diagram", "过程调用单个函数再释放会话锁的往返",
           "让读者看到过程不直接写子表而是拼 SQL 调 run_maintenance，从而理解两套入口共享同一实现"),
          ("collection-state", "循环游标与已处理集合的推进状态",
           "让读者看到循环按 maintenance_order 排序后逐行推进，从而理解人工设定的优先级真正生效")]),
    ]),

    ("D 保留回收与约束排除", [
        ("保留策略：drop_partition_time/id 的 detach、keep 与 move 分支",
         "超过保留期的子表可以只摘除索引、留在原库、搬到归档 schema 或直接删除，drop_partition_time 与 drop_partition_id 为时间集与 ID 集共用同一套分支",
         [("flow-chart", "保留分支的四路判定",
           "让读者看到先按上界与参考时间比较再决定动作，从而理解刚好到期的子表不会被误删"),
          ("state-diff", "detach、move 与 drop 三种动作后的子表归属",
           "让读者看到 move 要求目标 schema 与子表同属一个所有者，从而理解多租户环境不会被越权接管"),
          ("graph-relate", "子表与索引、发布、配置行的引用关系",
           "让读者看到删表前先解除发布并从配置表删除，从而理解残留元数据不会指向已消失的对象"),
          ("matrix-grid", "retention_keep_table 与 schema 设置的组合效果",
           "让读者看到 keep_table 为真且 schema 非空时只搬不删，从而理解归档与保留是两个独立开关")]),

        ("约束排除：apply_constraints 的 min/max 与 optimize_constraint 回退",
         "对不再修改的旧子表按附加列取最小最大值加上检查约束，让规划期能跳过与查询条件不相交的子表",
         [("step-machine", "从最新非空子表回退 optimize_constraint 张的推进",
           "让读者看到计数器只在找到非空值后才增加，从而理解空分区不会让约束落错位置"),
          ("struct-layout", "partmanconstr_ 前缀检查约束的构成",
           "让读者看到列名被追加到约束名末尾，从而理解多列约束为何不易命名冲突"),
          ("trace-path", "从 constraint_cols 到 min/max 再到检查表达式的轨迹",
           "让读者看到全 NULL 列直接跳过而不是写空约束，从而理解统计缺失时不会堵住维护"),
          ("matrix-grid", "constraint_valid 与约束可用性的对照格",
           "让读者看到 NOT VALID 的约束不能用于裁剪，从而理解默认 VALID 是性能与写入开销的折中")]),

        ("check_default 监控默认分区数据堆积",
         "巡检函数逐个分区集统计默认分区的行数，可选排除无穷大值，让运维知道哪些分区没跟上",
         [("flow-chart", "有默认表与无默认表两种情况下的返回分支",
           "让读者看到只有计数大于零才返回结果行，从而理解正常分区集不会污染巡检输出"),
          ("collection-state", "一次巡检收集到的 trouble 行集合",
           "让读者看到每行带默认表名与计数而非原始行，从而理解大表巡检不会把数据读进内存"),
          ("state-diff", "精确计数与 LIMIT 1 两种模式的差异",
           "让读者看到 p_exact_count 为假时只探测是否存在，从而理解大规模巡检可以换成快速模式")]),

        ("分区差距补齐 partition_gap_fill",
         "当历史子表出现缺号或缺时间段时，按区间从最小子表一路补到最大子表，返回补建数量",
         [("trace-path", "从当前边界到预期下一边界的扫描轨迹",
           "让读者看到预期值由上一个子表起点加区间得出，从而理解缺几张就能补几张"),
          ("step-machine", "外层扫描与内层连续补建的推进",
           "让读者看到内层循环一直跑到预期值追上现有子表，从而理解多个连续空洞也能一次补齐"),
          ("collection-state", "已补建计数与当前边界的推进状态",
           "让读者看到计数只在 create 返回真时递增，从而理解已存在的同名表不会被重复计账")]),

        ("取消约束与重建约束过程",
         "数据被回填修改后可以批量删除旧的子表检查约束，再由过程重新按当前数据分布加上",
         [("state-diff", "删除前后子表检查约束集合的变化",
           "让读者看到只删 partmanconstr_ 前缀的约束，从而理解用户自建检查不会被误伤"),
          ("flow-chart", "逐列删除与可选重新添加的分叉",
           "让读者看到 drop_constraints 与 apply_constraints 成对调用，从而理解重建能拿到最新 min/max"),
          ("sequence-diagram", "过程按分区集调用两个函数的往返",
           "让读者看到过程在每集之间提交，从而理解长事务不会横跨整个分区集")]),
    ]),

    ("E 数据回填与撤销", [
        ("partition_data_async 的临时表与 in_progress 标记恢复",
         "小批量异步回填把默认表数据先放进临时存储表，并在配置表留下进行中标记，异常中断后靠标记识别残留",
         [("step-machine", "建临时表、分批取样、写边界、清理标记的推进",
           "让读者看到每批只处理比默认区间更窄的时间片，从而理解大默认表不会一次锁死"),
          ("state-diff", "中断前后临时表存在性与标记的组合变化",
           "让读者看到有临时表却无标记会被判为异常并拒绝继续，从而理解残留数据不会被静默覆盖"),
          ("sequence-diagram", "过程、临时表与子表之间的往返",
           "让读者看到数据先从默认表到临时表再到子表，从而理解中途失败时仍可从临时表追溯"),
          ("timeline-gantt", "多批循环与 pg_sleep 的时间重叠",
           "让读者看到批与批之间留出间隔，从而理解回填能与在线写入共存")]),

        ("partition_data_time/id 的批量回填与锁等待",
         "同步回填按批把默认表或外部源表的数据搬进子表，可配置批次数、批间隔和锁等待重试",
         [("sequence-diagram", "抽样、建子表、插入与删除源行的往返",
           "让读者看到插入与删除在同一批内完成，从而理解中途失败不会留下重复数据"),
          ("collection-state", "一批取出的行与临时存储表的当前内容",
           "让读者看到列为过滤掉生成列后的清单，从而理解生成列不会被显式写入；锁等待循环最多重试五次后放弃"),
          ("curve-plot", "批大小与锁等待、单批耗时的取舍",
           "让读者看到批越大锁持有越久但往返更少，从而理解 p_lock_wait 需要按业务窗口调整")]),

        ("undo_partition 的数据回搬与配置清理",
         "撤销分区集时把所有子表数据搬回普通目标表，逐表删除子表并最终清掉配置与模板",
         [("trace-path", "从最老子表到目标表的数据轨迹",
           "让读者看到每个子表按批次搬空后才继续下一个，从而理解长事务被切成可控片段"),
          ("state-diff", "撤销前后父表、子表与配置行的变化",
           "让读者看到父表保留而子表被删、配置行最终清理，从而理解撤销不等于删父表"),
          ("flow-chart", "子表仍有下级分区时的拒绝分支",
           "让读者看到先检查继承层级再动手，从而理解多层子分区必须先自下而上撤销"),
          ("collection-state", "已撤销计数与已搬行数的累计状态",
           "让读者看到两个 OUT 参数分别汇报分区数与行数，从而理解调用方能判断进度")]),

        ("partition_data_proc 的非原子循环",
         "过程版把每批回填放在独立事务里，避免一次长事务把默认表锁到业务无法写入",
         [("step-machine", "每批提交后继续下一批的推进",
           "让读者看到批间有显式 COMMIT，从而理解失败只回滚当前批而不是整轮回填"),
          ("timeline-gantt", "批次执行与提交点的时间轴",
           "让读者看到提交点把长任务切成短事务，从而理解锁等待窗口被压缩"),
          ("state-diff", "提交前后默认表与子表的行数变化",
           "让读者看到源表减少量与子表增加量一致，从而理解没有行被凭空丢弃")]),
    ]),

    ("F 子分区、编码与外围工具", [
        ("子分区：create_sub_partition 的破坏性重建与 part_config_sub",
         "把已有子表变成各自的子分区父表，先写子配置再把未分区的子表删掉重建，区间必须严格小于父集",
         [("graph-relate", "顶层父表、子分区父表与孙表的层级指向",
           "让读者看到子配置由 sub_parent 串起整条链，从而理解维护时哪一层用哪份配置"),
          ("tree-ops", "未分区子表被删除并按原边界重建的路径",
           "让读者看到重建前先从边界反解起止值，从而理解数据可以从原表恢复"),
          ("state-diff", "子分区化前后子表 relkind 的变化",
           "让读者看到普通表被换成分区父表且 p_declarative_check 必须显式确认，从而理解这一步为何危险"),
          ("flow-chart", "周区间与更大父区间的冲突拒绝分支",
           "让读者看到周边界与月边界无法对齐时直接拒绝，从而理解为什么不是所有组合都合法")]),

        ("uuid7 时间编解码与不可变性",
         "UUIDv7 列的前 48 位编码毫秒时间，编解码函数标为 IMMUTABLE 才能在规划期做分区裁剪",
         [("struct-layout", "UUIDv7 前 12 个十六进制字符的位切分",
           "让读者看到编码器补零成 12 位再拆成两段，从而理解解码器为何只需取前 8 与第 10 位起 4 位"),
          ("trace-path", "时间戳到 UUID 再到时间戳的往返轨迹",
           "让读者看到解码统一走 BIT(48) 转整数，从而理解毫秒精度不会在往返中丢失"),
          ("matrix-grid", "IMMUTABLE 与 VOLATILE 对规划期裁剪的对照格",
           "让读者看到旧版 VOLATILE 会逼查询扫描全部子表，从而理解这次标记变更修复的是性能问题")]),

        ("外围辅助脚本：唯一性检查、归档与冻结清理",
         "三个独立脚本分别做跨分区唯一性巡检、按 schema 归档后校验哈希、按事务年龄挑选冻结子表；另有 autovacuum_off/reset 可以临时关掉并恢复子表的自动清理",
         [("arch-layers", "扩展 SQL 层、辅助脚本层与数据库连接的依赖",
           "让读者看到脚本只读 part_config 而不改扩展函数，从而理解它们可以在未安装扩展的库上单独跑"),
          ("flow-chart", "归档脚本在 pg_dump 失败时不删表的分支",
           "让读者看到哈希文件与删表都在导出成功之后，从而理解归档失败不会丢数据"),
          ("collection-state", "按事务年龄筛选出的待冻结子表集合",
           "让读者看到先比年龄再比区间以缩小候选集，从而理解重复运行不会反复冻结同一批表")]),
    ]),
]


def totals():
    """按页型逐节累加字数，不取平均。"""
    pages = len(_features())
    deep = len(DEEP)
    std = pages - deep
    return {
        "pages": pages,
        "deep": deep,
        "std": std,
        "figs": sum(len(figs) for _, _, _, figs in _features()),
        "words": deep * 6800 + std * 4500,
    }


def _features():
    return [(g, f, c, figs) for g, items in GROUPS for f, c, figs in items]
