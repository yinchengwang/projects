# -*- coding: utf-8 -*-
"""pgaudit 的特性清单与图规划（wiki v2）。

**这份文件与 aerospike_features.py / hnswlib_features.py 同构，条目零复用**：
可迁移的只有三条颗粒度判据与 17 类骨架。pgaudit 不是数据库内核、不是存储
引擎、不是查询优化器，而是挂在 PostgreSQL 上的**审计日志扩展**：靠
ProcessUtility / ExecutorStart / ExecutorCheckPerms / ExecutorEnd /
object_access 五个 hook 拦住语句，把每条语句拆成 AuditEvent 压进审计栈，
按 class 位图与对象 ACL 决定要不要写日志，最后拼成一行 CSV 交给 PostgreSQL
标准日志设施。DDL 的对象名与类型靠事件触发器反查 pg_event_trigger_ddl_commands
/ pg_event_trigger_dropped_objects 补齐。卡点集中在 hook 链的接力、审计事件的
状态机、CSV 字段拼接、class 分类与 GUC 位图、ACL 权限匹配、日志抑制与脱敏。

源码锚点（实测自 D:\\opensource-repos\\extension\\pgaudit）：
  pgaudit.c          2,507 行 —— 全部 C 逻辑（hook / 栈 / 分类 / 日志 / GUC）
  sql/pgaudit.sql    1,943 行 —— 回归测试脚本，覆盖各 GUC 组合与日志期望
  pgaudit--19.0.sql     24 行 —— 两个事件触发器与 C 函数注册
  pgaudit.control        5 行 —— default_version=19.0 / relocatable
  README.md            380 行 —— 二手描述，只用来对照，不拿它当源码
  repo_scale.py --show pgaudit：2,507 行 / 1 个源码文件 / T0-微档 / 20–30 页

  pgaudit.c 关键行段（均为实测行号）：
    52–103    class 位图与类名字符串常量
    105–193   十个 GUC 全局状态变量
    196–234   AUDIT_TYPE / OBJECT_TYPE / 密码脱敏常量
    236–314   AuditEvent / AuditEventStackItem 结构定义与栈总控
    323–467   stack_push/pop/free/valid/find_context
    469–522   command_text_set：语句文本裁切
    524–557   append_valid_csv：CSV 引号转义
    559–908   log_audit_event：分类、决策与日志拼装
    910–1109  audit_on_acl / audit_on_relation / audit_on_attribute
    1111–1386 log_select_dml：read/DML 按 RTE 逐个对象审计
    1388–1445 log_function_execute：函数调用审计
    1447–1472 五个 next_* hook 与 audit_executor_enabled
    1474–1703 ExecutorStart / CheckPerms / End 三个执行器 hook
    1705–1879 ProcessUtility hook
    1881–1898 object_access hook
    1900–2113 两个事件触发器函数
    2115–2507 GUC check/assign 与 _PG_init

**与同域前序项目的对照（pg / pgvector / postgres 内核）**：
  - pg_features 盘的是 PostgreSQL 内核：pd_lower / HeapTuple / VACUUM / MVCC /
    XID / WAL 这些存储与事务词属于内核。pgaudit 只是通过 hook 挂上去的扩展，
    一行存储页布局都不碰，这些内核词一个都不用。
  - pgvector / vectorchord / pg-cron 等扩展也是「扩展」，但机制不同：
    pgvector 加类型与索引，pg-cron 加后台 worker，pgaudit 只加 hook 与日志。
    HNSW / IVF / vec0 / vchordg / amrescan 这些向量词不是这里的机制。
  - README 说「日志是 CSV」，源码实际是：日志正文用 append_valid_csv 拼字段，
    但整行前面还有 ereport 的 AUDIT: 前缀和 statementId/substatementId，严格
    CSV 只在去掉日志行前缀后成立；README 自己也注明了这一点。
  - README 说「不支持对象审计 TRUNCATE」，源码实际是：log_select_dml 只按
    requiredPerms 处理 SELECT/INSERT/UPDATE/DELETE，TRUNCATE 不在其中，
    但 TRUNCATE 仍会作为 WRITE class 被会话审计记录。
  - 深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字，不看
    挂几张图。本清单的深页是跨多 hook 接力、多次状态跃迁且失败模式多的链：
    审计栈的错误清理、日志分类与决策、read/DML 对象审计、ProcessUtility 的
    前后两段、DDL 事件触发器、GUC 位图编译。
"""
# 深页白名单：跨多 hook、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "审计事件栈的压栈、弹栈与错误清理",
    "审计事件分类与 class 位图决策",
    "审计日志的 CSV 字段拼装与输出",
    "system catalog 噪音过滤与会话审计",
    "read/DML 按 RTE 的对象级审计",
    "audit role 与 ACL 权限匹配",
    "ExecutorStart/CheckPerms/End 三钩子接力",
    "ProcessUtility：前后两段与特殊语句",
    "pgaudit.log 的 token 解析与位图编译",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 模块装载与配置", [
        ("shared_preload_libraries 装载门禁",
         "运维必须把 pgaudit 写进 shared_preload_libraries 才能生效；写错位置会在启动时直接报错而不是静默不记录",
         [("flow-chart", "_PG_init 的装载时机与拒绝分支",
           "让读者看到 process_shared_preload_libraries_in_progress 为假就 ereport(ERROR)，从而理解普通 LOAD 为什么拿不到审计"),
          ("sequence-diagram", "postmaster 预加载与后端进程继承 hook 的时序",
           "让读者看到 hook 指针在 _PG_init 里装一次、每个 backend 继承，从而理解为什么改 GUC 不需要重启"),
          ("state-diff", "预加载成功与失败两种启动状态",
           "让读者看到失败时五个 hook 指针都没被替换，从而理解失败启动不会留下半装的审计链")]),

        ("pgaudit.log 的 token 解析与位图编译",
         "运维写 'all, -misc' 这样的字符串，扩展把它编译成 auditLogBitmap；logging 时只做一次位与判断",
         [("step-machine", "逗号切词、识别负号、累加位图四步推进",
           "让读者看到 '-' 前缀走 &= ~class、普通 token 走 |= class，从而理解排除语法不是重新拼字符串"),
          ("matrix-grid", "DDL/READ/WRITE/ROLE/FUNCTION/MISC/MISC_SET 的位分配",
           "让读者看到 MISC 同时置 LOG_MISC 与 LOG_MISC_SET、ALL 是 0xFFFFFFFF，从而理解 'all, -misc' 为什么只去掉 MISC 相关位"),
          ("trace-path", "'all, -misc' 从 GUC 字符串到 auditLogBitmap 的路径",
           "让读者看到 check 函数把位图放进 extra、assign 函数从 extra 取出赋值，从而理解校验与赋值为什么拆成两个函数"),
          ("state-diff", "SET pgaudit.log 前后 auditLogBitmap 的差异",
           "让读者看到新位图整体替换旧位图而不是逐位累加，从而理解重复 SET 不会留下旧 class")]),

        ("pgaudit.log_level 的校验与 assign",
         "运维可以设 notice 让审计消息在回归测试里回显给客户端；生产默认 log 只进服务端日志",
         [("flow-chart", "debug/info/notice/warning/log 到枚举值的分支",
           "让读者看到非法字符串直接返回 false 让 GUC 拒绝赋值，从而理解拼错的 level 不会变成静默默认值"),
          ("state-diff", "check 与 assign 两次调用中 extra 指针的交接",
           "让读者看到 check 把枚举塞进 extra、assign 只读 extra 忽略 newVal，从而理解重复解析不会发生"),
          ("matrix-grid", "log_client 开与关时 auditLogLevel 是否生效的格",
           "让读者看到只有 log_client 为真才用 auditLogLevel、否则用 LOG_SERVER_ONLY，从而理解 level 设置不影响服务端日志目标")]),

        ("pgaudit.role 与对象审计开关",
         "运维设一个审计角色，把表权限授给它，就能只审计这些表；不设时只走会话审计",
         [("graph-relate", "auditRole 字符串、role OID 与 ACL 授权的关系",
           "让读者看到 pgaudit.role 只是名字、get_role_oid 才转成 OID，从而理解角色不存在时对象审计自动关闭"),
          ("flow-chart", "audit_executor_enabled 的两条开启条件",
           "让读者看到位图命中 LOG_EXECUTOR 或 auditRole 非空才启用执行器钩子，从而理解 'ddl, role' 配置下 DML 钩子几乎没有开销"),
          ("state-diff", "设置 pgaudit.role 前后执行器钩子工作量",
           "让读者看到原本短路的路径开始做 role 查找与对象构造，从而理解对象审计的成本落点")]),

        ("GUC 变量的超用户权限约束",
         "普通用户改不了审计设置；只有超级用户能开关日志，避免被审计者自行关掉审计",
         [("matrix-grid", "PGC_SUSET 下不同角色 SET 的允许/拒绝格",
           "让读者看到超级用户与权限继承都不改变 PGC_SUSET 判定，从而理解审计开关不会被普通角色绕过"),
          ("struct-layout", "DefineCustom*Variable 的参数位与 check/assign 槽",
           "让读者看到每个 GUC 都带 check 与 assign 两个可选回调，从而理解为什么有的 GUC 能在赋值前把字符串编译成位图"),
          ("flow-chart", "ALTER SYSTEM / ALTER ROLE / ALTER DATABASE 三条设置路径",
           "让读者看到三种作用域最终都落到同一个 GUC 变量，从而理解设置继承限制是 PostgreSQL 而非 pgaudit 的机制")]),
    ]),

    ("B 审计事件与栈", [
        ("审计事件栈的压栈、弹栈与错误清理",
         "一条语句里可能嵌套 DO 块、函数调用、DDL，扩展用栈保存每层的 AuditEvent；事务出错时靠内存上下文回调自动清栈",
         [("collection-state", "auditEventStack 链表与 stackId 的当前形态",
           "让读者看到栈顶是最近一次 stack_push 的项、每项带独立 stackId，从而理解嵌套调用不会互相覆盖 AuditEvent"),
          ("sequence-diagram", "stack_push 到 stack_pop 的内存上下文往返",
           "让读者看到每项单独 AllocSetContextCreate 并注册 reset 回调，从而理解错误路径也能把栈截回"),
          ("flow-chart", "stack_free 处理上下文回收回调的分叉",
           "让读者看到回调命中栈顶才摘链、栈空时顺手复位三个全局计数器，从而理解事务失败后下一条语句从干净状态开始"),
          ("state-diff", "正常 pop 与错误回调后的栈与计数器",
           "让读者看到两者都回到 NULL 栈但 error 路径额外复位 internalStatement，从而理解卡在错误状态不会吞掉后续审计")]),

        ("AuditEvent 的字段与生命周期",
         "每条审计事件同时带语句 ID、子语句 ID、命令标签、对象类型、对象名、参数表与行数，写日志时按需取用",
         [("struct-layout", "AuditEvent 从 statementId 到 permsPending 的字段排布",
           "让读者看到 granted / logged / statementLogged 三个布尔位各自负责不同阶段，从而理解一条事件为何要写多次日志"),
          ("array-segments", "AuditEventStackItem 中 next / auditEvent / contextAudit 的分段",
           "让读者看到链表指针在最前、审计事件居中、内存上下文回调在尾，从而理解内核回调能只靠 arg 找回栈项"),
          ("state-diff", "push 与 log 之后 AuditEvent 各字段的赋值差异",
           "让读者看到 statementId 首次写日志时才分配、rows 在 ExecutorEnd 才补，从而理解审计记录分两次才知道最终结果")]),

        ("审计日志的 CSV 字段拼装与输出",
         "一行 AUDIT 日志按固定顺序拼出审计类型、语句 ID、对象信息、语句文本与参数；去掉日志前缀后是合法 CSV",
         [("array-segments", "AUDIT: 行的字段顺序与分隔位置",
           "让读者看到 AUDIT_TYPE 与两个 ID 由 ereport 格式串拼入、其余字段来自 auditStr，从而理解 CSV 只在剥掉日志前缀后成立"),
          ("step-machine", "command → objectType → objectName → statement → param → rows 的拼装推进",
           "让读者看到每次 append 都只写一段并留一个逗号，从而理解缺字段时用空串占位而不是省略列"),
          ("flow-chart", "append_valid_csv 对含逗号/引号/换行文本的转义分支",
           "让读者看到只有命中 strpbrk 特殊字符才加引号并双写内部引号，从而理解普通短文本不会被无谓加引号"),
          ("state-diff", "log_statement 开与关时语句与参数字段的差异",
           "让读者看到关闭时写两个 <not logged>、statement_once 重复时写 <previously logged>，从而理解日志体积与可检索性的交换")]),

        ("statementId 与 substatementId 编号",
         "运维靠 statement/substatement 这对编号把同一语句的多行日志串起来；没被记录的语句也占号",
         [("step-machine", "statementTotal 与 substatementTotal 的推进时机",
           "让读者看到只有第一条日志才申请新 statementId、后续子事件共享它，从而理解一条 DDL 展开出多行仍属于一次后端调用"),
          ("timeline-gantt", "statementLogged 控制换号的时间线",
           "让读者看到全局 statementLogged 让一条语句只分配一次编号、栈空时才复位，从而理解多行日志共享编号而下一语句才换号"),
          ("matrix-grid", "一条语句多行日志时 ID 字段的格子",
           "让读者看到 statementId 相同而 substatementId 可不同，从而理解按语句聚合日志不会漏行")]),

        ("internalStatement 自查询抑制",
         "事件触发器会反查 pg_event_trigger_*，这些内部 SQL 不能被当成用户语句再记一遍",
         [("state-diff", "事件触发器进入前后 internalStatement 的值",
           "让读者看到进入时置 true、SPI_finish 后复位 false，从而理解内部查询被 log_select_dml 与 log_audit_event 双重过滤"),
          ("flow-chart", "internalStatement 为真时各日志入口的退出点",
           "让读者看到 DML 与 DDL 两条路都提前 return，从而理解自查询不会污染审计日志"),
          ("trace-path", "DO 块内部 DDL 经事件触发器再回到审计栈的路径",
           "让读者看到内部查询跳过记录、外部 DDL 仍由触发器记录，从而理解嵌套审计只多一层而不重复")]),

        ("creating_extension 期间的语句抑制",
         "安装扩展脚本里每条语句的 statementText 都是整段脚本，扩展选择只记 CREATE EXTENSION 本身",
         [("flow-chart", "log_audit_event 遇到 creating_extension 的退出点",
           "让读者看到函数第一行就 return，从而理解脚本内语句不会把日志撑成整段脚本的重复拷贝"),
          ("sequence-diagram", "CREATE EXTENSION 与脚本内语句的记录时序",
           "让读者看到外层语句先记一条、内层全部跳过，从而理解审计日志体积与安装过程可追溯性并存"),
          ("state-diff", "有/无创建扩展抑制时日志条目数的差异",
           "让读者看到抑制后只剩一条外层记录，从而理解这是为了防止日志被脚本文本放大")]),
    ]),

    ("C 分类决策与会话审计", [
        ("审计事件分类与 class 位图决策",
         "同一条语句按 logStmtLevel 与 commandTag 落到 DDL / ROLE / READ / WRITE / FUNCTION / MISC 之一，再查位图决定记不记",
         [("tree-ops", "先按 logStmtLevel 分大枝、再按 commandTag 分小枝的判定树",
           "让读者看到 LOGSTMT_DDL 下还要按 T_GrantStmt 等标签改判 ROLE，从而理解一条 GRANT 不会既算 DDL 又算 ROLE"),
          ("matrix-grid", "logStmtLevel × commandTag 到 class 的映射格",
           "让读者看到 EXECUTE 虽是 LOGSTMT_MOD 却被改判 MISC，从而理解 class 判定不能只看语句级别"),
          ("flow-chart", "granted 与 auditLogBitmap 双条件的最终决策",
           "让读者看到 granted 为真或 class 位命中才往下走，从而理解对象审计与会话审计是或关系而不是与关系"),
          ("state-diff", "分类前后 AuditEvent.className 与 class 的变化",
           "让读者看到默认是 MISC、命中分支才改成具体 class，从而理解未识别语句仍有一条兜底记录")]),

        ("ROLE 类与 password 脱敏",
         "CREATE/ALTER ROLE 的语句文本里若带 password，日志只保留 password 之前的部分，后面替换成 <REDACTED>",
         [("step-machine", "拷贝转小写、定位 password、截断、拼接 REDACTED 五步",
           "让读者看到定位用的是小写副本但截断用的是原文偏移，从而理解原文大小写混合也不会切错位置"),
          ("state-diff", "脱敏前后 commandText 与 commandLen 的差异",
           "让读者看到只改写 AuditEvent 里的文本、原文 queryString 不变，从而理解脱敏不会破坏实际执行的语句"),
          ("matrix-grid", "四类 ROLE 语句脱敏与不脱敏的格",
           "让读者看到只有 T_CreateRoleStmt/T_AlterRoleStmt/用户映射两类走脱敏，从而理解普通 GRANT 不需要脱敏")]),

        ("system catalog 噪音过滤与会话审计",
         "运维关掉 pgaudit.log_catalog 后，psql 查询系统表的语句不再刷屏；没有任何表命中时仍留一条会话记录",
         [("flow-chart", "IsCatalogNamespace 判定与 continue 的分支",
           "让读者看到 relNamespaceOid 属于 pg_catalog 就跳过该 RTE，从而理解过滤是按命名空间而不是按表名前缀"),
          ("collection-state", "一次语句里 rangeTabls 被过滤后的剩余集合",
           "让读者看到系统表被剔除、业务表留下，从而理解多表语句的审计粒度是逐 RTE 的"),
          ("state-diff", "有关表与全系统表两种语句的日志结果",
           "让读者看到全系统表时仍由 found=false 兜底记一条，从而理解关掉 catalog 日志不等于静默丢记录")]),

        ("SET 语句的 MISC_SET 细分",
         "SET/RESET 命令默认归 MISC，但可用 MISC_SET 单独开关；'all, -misc' 仍会关掉 SET 记录",
         [("matrix-grid", "MISC 与 MISC_SET 两位在各 SET 语句上的命中格",
           "让读者看到 CLASS_MISC 在 check 时同时置两位，从而理解只写 '-misc' 会连带关掉 SET 记录"),
          ("trace-path", "T_VariableSetStmt 从 commandTag 到 CLASS_MISC 的路径",
           "让读者看到 logStmtLevel 是 LOGSTMT_ALL 却落到 MISC_SET 而非 READ，从而理解 SET 不会被误记为读操作"),
          ("flow-chart", "T_VariableShowStmt 在 ProcessUtility 栈检查中的例外",
           "让读者看到 show 语句被列为栈顶允许条目，从而理解它不会触发 'stack is not empty' 错误")]),

        ("函数与 DO 块审计",
         "DO 块整体记一条 FUNCTION，块内动态执行的 DDL 展开成子语句；非系统 schema 的函数调用单独记 FUNCTION",
         [("sequence-diagram", "DO 块与块内 CREATE TABLE 的父子日志往返",
           "让读者看到 FUNCTION 先记、子 DDL 后记且共享 statementId，从而理解动态表名仍可按对象名检索"),
          ("flow-chart", "OAT_FUNCTION_EXECUTE 触发 log_function_execute 的分支",
           "让读者看到 pg_catalog 里的函数被跳过、其他函数压栈记录，从而理解系统函数不会淹没日志"),
          ("state-diff", "函数调用前后栈深与 objectName 的变化",
           "让读者看到函数名用 quote_qualified_identifier 生成后随栈弹出释放，从而理解逐行调用不会累积内存")]),
    ]),

    ("D read/DML 与对象审计", [
        ("read/DML 按 RTE 的对象级审计",
         "SELECT/INSERT/UPDATE/DELETE 涉及多张表时，每张表各记一条；命令标签按权限位反推而不是解析 SQL",
         [("collection-state", "rangeTabls 列表中每个 RTE 的处理状态",
           "让读者看到 perminfoindex 为 0 的 RTE 被跳过，从而理解分区子表不会重复记一条"),
          ("step-machine", "requiredPerms 到 commandTag 到 objectType 的逐 RTE 推进",
           "让读者看到 ACL_INSERT/UPDATE/DELETE/SELECT 依次判定并改写 AuditEvent，从而理解同一语句里不同表可有不同命令标签"),
          ("trace-path", "UPDATE 语句中 rellockmode 过滤 SELECT FOR UPDATE 的路径",
           "让读者看到只有 RowExclusiveLock 以上才记 UPDATE，从而理解行锁读不会被误记为写"),
          ("state-diff", "审计前后同一 RTE 的 commandTag 与 objectName",
           "让读者看到系统先记首个 RTE 的会话日志、再逐表补对象名，从而理解 log_relation 开启时行数会成倍增加")]),

        ("audit role 与 ACL 权限匹配",
         "把 SELECT/UPDATE 授给审计角色后，只有匹配权限的对象会被标成 OBJECT 日志；列级授权也能命中",
         [("tree-ops", "直接授权与继承授权两遍 ACL 遍历",
           "让读者看到第一遍只查 ai_grantee、第二遍才做 has_privs_of_role，从而理解昂贵继承判断被推迟到必要时"),
          ("matrix-grid", "表级 ACL × 列级 ACL × selectedCols/insertedCols/updatedCols 的命中格",
           "让读者看到表级没命中才逐列查，从而理解列级授权能精确控制哪些列触发日志"),
          ("sequence-diagram", "SearchSysCache1 → relacl → audit_on_acl 的查找往返",
           "让读者看到 relacl 为 NULL 时直接返回 false，从而理解没有显式授权的表不会被对象审计"),
          ("flow-chart", "ACL_ID_PUBLIC 与 auditOid 已在第一遍查过的跳过分支",
           "让读者看到 PUBLIC 授权不参与继承判断，从而理解给 PUBLIC 的权限不会被当成审计角色权限")]),

        ("COPY 的 READ/WRITE 双路径",
         "COPY TO 按读记、COPY FROM 按写记，但日志里的 COMMAND 仍是 COPY；表形式 COPY 的权限检查走执行器钩子",
         [("step-machine", "isCopy 标记、权限判定、命令标签恢复的推进",
           "让读者看到权限位先定 class、随后 commandTag 被改回 T_CopyStmt，从而理解分类正确与命令名正确可以兼得"),
          ("sequence-diagram", "表形式 COPY 的权限检查到 ProcessUtility 后段补记的往返",
           "让读者看到 DoCopy 不触发 ExecutorEnd、日志在 ProcessUtility 后段补上，从而理解延迟记录不会丢"),
          ("matrix-grid", "COPY TO / COPY FROM × 表形式/查询形式的记录路径格",
           "让读者看到查询形式靠内层查询的栈项记录，从而理解两种形式的日志入口不同")]),

        ("CREATE TABLE AS 的双事件记录",
         "CTAS 同时产生 INSERT 与 SELECT 两条审计事件，INSERT 先记、SELECT 等行数出来再记",
         [("timeline-gantt", "CTAS 中 INSERT 与 SELECT 两条日志的时间重叠",
           "让读者看到 INSERT 在 CheckPerms 阶段先记、SELECT 在 ExecutorEnd 拿到行数后记，从而理解 rows 字段只在后者出现"),
          ("state-diff", "CTAS 两条日志的 command 与 rows 字段差异",
           "让读者看到 INSERT 行可能无 rows、SELECT 行带 es_total_processed，从而理解延迟记录是为了补行数"),
          ("flow-chart", "CheckPerms 识别 CTAS 栈顶的分支",
           "让读者看到只有 commandTag 是 SELECT 且栈下一层是 CMDTAG_CREATE_TABLE_AS 才走此分支，从而理解普通 SELECT 不受影响")]),

        ("log_relation 逐关系展开",
         "打开 log_relation 后，一条多表语句为每个关系单独记一条 SESSION 日志，不必先配对象审计角色",
         [("collection-state", "first 标记与剩余 RTE 的展开顺序",
           "让读者看到首个 RTE 已记过会话日志、后续每个 RTE 再记一条，从而理解日志行数等于关系数"),
          ("state-diff", "log_relation 开与关时同一三表查询的日志条数",
           "让读者看到开启后从一条变三条，从而理解这是用日志体积换检索便利"),
          ("curve-plot", "关系数量增长时日志体积与检索成本的曲线",
           "让读者看到体积线性上升而 grep 成本下降，从而理解大表 join 场景为什么默认关闭")]),
    ]),

    ("E 钩子链与特殊语句", [
        ("ExecutorStart/CheckPerms/End 三钩子接力",
         "执行器三个钩子分别负责建栈、判权限、补行数；只有 audit_executor_enabled 为真时才做审计工作",
         [("sequence-diagram", "三个钩子在一次 SELECT 里的调用顺序",
           "让读者看到 Start 压栈、CheckPerms 判权限、End 按 queryContext 找回栈项，从而理解行数只能在最后一步补"),
          ("collection-state", "permsPending 标记在 Start 与 CheckPerms 之间的状态",
           "让读者看到 Start 置 true、首个 CheckPerms 消费掉，从而理解 FK 触发的后续检查不会被误算成本语句的权限检查"),
          ("flow-chart", "audit_executor_enabled 为假的短路路径",
           "让读者看到 ddl/role 配置下三个钩子都跳过压栈与 role 查找，从而理解高频 DML 的额外开销接近零"),
          ("state-diff", "有无 IsParallelWorker 时的钩子行为",
           "让读者看到并行 worker 里三个钩子都不做审计，从而理解主进程已记的日志不会被 worker 重复")]),

        ("ProcessUtility：前后两段与特殊语句",
         "DDL/utility 命令在真正执行前后各有一段审计逻辑；DO、CREATE EXTENSION、CLOSE 在执行前就记好",
         [("timeline-gantt", "前段记录、standard_ProcessUtility、后段记录的时间轴",
           "让读者看到部分语句在前段先记、其余在后段补记，从而理解错误与告警的先后顺序由记录时机决定"),
          ("flow-chart", "子语句、顶层语句与栈顶已有条目的分叉",
           "让读者看到 context<=PROCESS_UTILITY_QUERY 直接跳过，从而理解子语句交给事件触发器而不是重复记"),
          ("state-diff", "CLOSE 前后 stackItem 指针与日志结果",
           "让读者看到 CLOSE 记完立即置 NULL、后段不再处理，从而理解被关闭的 cursor 不会造成二次记录"),
          ("tree-ops", "栈顶已有条目时允许的五种 commandTag 白名单",
           "让读者看到只有 SELECT/SHOW/EXPLAIN/CALL/FETCH 允许共存，从而理解其他组合会触发 stack is not empty 错误")]),

        ("object_access 钩子与函数调用",
         "非系统 schema 的函数每次执行都通过对象访问钩子单独记一条 FUNCTION 日志，函数名带 schema 限定",
         [("flow-chart", "OAT_FUNCTION_EXECUTE 与 LOG_FUNCTION 位的双条件",
           "让读者看到两个条件同时满足才 log_function_execute，从而理解关掉 FUNCTION class 时钩子仍有但几乎无开销"),
          ("sequence-diagram", "钩子到 log_function_execute 再到栈弹出的往返",
           "让读者看到压栈、查 PROCOID、拼 fully-qualified 名、记录、弹栈一气呵成，从而理解逐行函数调用不泄漏内存"),
          ("trace-path", "系统函数在查名字前就返回的路径",
           "让读者看到系统函数在 IsCatalogNamespace 处就返回，从而理解常见内置函数不会淹没日志")]),

        ("事件触发器与扩展安装顺序",
         "CREATE EXTENSION 装上两个事件触发器后 DDL 才有对象名；扩展没装时 DDL 仍能记但对象字段为空",
         [("step-machine", "CREATE EXTENSION 注册函数与触发器的推进",
           "让读者看到 pgaudit--19.0.sql 先建 C 函数再建 ddl_command_end/sql_drop 触发器，从而理解触发器依赖函数先存在"),
          ("state-diff", "装扩展前后同一 CREATE TABLE 的日志字段",
           "让读者看到装前 objectType/objectName 为空、装后补全，从而理解 README 强调的先装扩展再设 log"),
          ("graph-relate", "事件触发器、C 函数与 pgaudit.c 中 Datum 入口的指向",
           "让读者看到 SQL 里的 MODULE_PATHNAME 对上 PG_FUNCTION_INFO_V1 声明，从而理解触发器回调确实进到本扩展代码")]),

        ("错误处理与 aborted 事务",
         "事务进入 aborted 状态后语句不再记录；栈项被意外回收时用 stack_valid/STACK_NOT_EMPTY 报错而不是静默丢日志",
         [("flow-chart", "IsAbortedTransactionBlockState 在各入口的跳过分支",
           "让读者看到钩子与事件触发器都带这个条件，从而理解错误后的语句不会被当成正常操作记入审计"),
          ("trace-path", "stack_valid 找不到 stackId 时报错的路径",
           "让读者看到 ProcessUtility 执行完先校验栈项再写日志，从而理解钩子序列被打破时能立刻发现"),
          ("state-diff", "正常执行与异常回收后审计栈的状态",
           "让读者看到异常路径由内存回调截链而不是忘记 pop，从而理解长会话里栈不会越积越深")]),
    ]),

    ("F 字段、边界与运维", [
        ("完全限定对象名的生成",
         "对象名按 schema.name 形式写入日志；表取自 RTE 的 namespace 与 relname，DDL 取自事件触发器返回的 object_identity",
         [("sequence-diagram", "get_namespace_name → quote_qualified_identifier 的拼名往来",
           "让读者看到表与函数两条路都汇到同一个引号函数，从而理解带特殊字符的对象名不会破坏 CSV 列数"),
          ("state-diff", "普通表名与含逗号表名在 objectName 字段的差异",
           "让读者看到后者被 append_valid_csv 加引号，从而理解 qualifier 与 CSV 转义是两层独立机制"),
          ("graph-relate", "objectName、objectType 与 AuditEvent 的归属",
           "让读者看到两者都挂在同一个 AuditEvent 上，从而理解一条日志的 COMMAND/OBJECT_TYPE/OBJECT_NAME 总是同一对象")]),

        ("rows 字段的延迟采集",
         "打开 log_rows 后行数在语句执行结束时才知道；扩展把权限检查所需的列表拷进栈里等 End 阶段再用",
         [("step-machine", "CheckPerms 拷贝列表、ExecutorEnd 取 es_total_processed、补记日志的推进",
           "让读者看到 copyObject 把调用方的列表复制进栈上下文，从而理解调用方提前释放列表也不会让审计用到悬空指针"),
          ("collection-state", "栈项中暂存的 auditOid/rangeTabls/permInfos",
           "让读者看到三者都随栈项生命周期释放，从而理解延迟记录不需要额外的长生命周期缓存"),
          ("state-diff", "log_rows 开与关时日志尾部字段",
           "让读者看到开启后多一个整数、关闭时整列省略，从而理解下游解析要按配置判断列数")]),

        ("parameter 日志与长度上限",
         "预处理语句的参数可写进日志；超过 log_parameter_max_size 的变长参数被替换成 <long param suppressed>",
         [("flow-chart", "isnull / 无效 OID / 超长 / 正常四类参数的分支",
           "让读者看到超长只在 typeIsVarLena 且字节数超阈值时触发，从而理解定长类型不会被误伤"),
          ("array-segments", "参数串在 CSV 字段中的位置与分隔",
           "让读者看到先拼 paramStrResult 再整体 append_valid_csv，从而理解含逗号的参数值不会拆列"),
          ("matrix-grid", "log_parameter 与 log_parameter_max_size 组合的效果格",
           "让读者看到关闭参数记录时 max_size 无意义，从而理解两个 GUC 的先后关系")]),

        ("log_statement 与 log_statement_once 的取舍",
         "默认每行重复语句文本便于搜索；打开 once 后同一语句只在第一行保留文本，其余写 <previously logged>",
         [("state-diff", "once 开与关时多行日志的 STATEMENT 字段",
           "让读者看到后续行从原文变成占位符，从而理解日志体积下降但单行可读性下降"),
          ("timeline-gantt", "同一 statementId 多行日志中语句文本出现的位置",
           "让读者看到只有首行带文本、后续行靠 ID 关联，从而理解检索时要先按 ID 找首行"),
          ("curve-plot", "关系数量增长时 once 开/关的日志体积曲线",
           "让读者看到 once 曲线趋于平缓、默认曲线线性上升，从而理解大报表场景下 why 该开 once")]),

        ("审计日志的边界与常见误解",
         "审计是尽力而为：提交后日志可能因崩溃丢失、回滚语句也可能留下日志；超用户无法被可靠审计",
         [("matrix-grid", "提交/回滚 × 日志落盘/丢失的四象限",
           "让读者看到提交不保证有日志、回滚也可能有日志，从而理解审计日志不能当事务提交凭证"),
          ("flow-chart", "aborted 事务与 superuser 的限制分支",
           "让读者看到 aborted 后语句跳过、superuser 依旧可被权限绕过，从而理解 set_user 之类扩展的必要性"),
          ("space-scale", "审计日志体积相对数据量的放大比例",
           "让读者看到文本日志常比数据流大得多，从而理解 OLAP 大事实表为什么不宜全量 WRITE 审计")]),

        ("审计日志与标准日志的协作",
         "pgaudit 通过 ereport 走 PostgreSQL 标准日志设施；log_line_prefix 决定时间、用户、库名与 PID 是否出现在行首",
         [("layer-graph", "扩展、ereport、日志设施与 log_line_prefix 的分层",
           "让读者看到扩展只决定 AUDIT: 之后的字段，从而理解时间戳等字段要在外部前缀里配"),
          ("struct-layout", "一行日志中前缀字段与 AUDIT 字段的边界",
           "让读者看到前缀由 GUC 模板生成、AUDIT 部分由扩展生成，从而理解严格 CSV 解析必须先剥前缀"),
          ("graph-relate", "log_client / log_level / LOG_SERVER_ONLY 三者的关系",
           "让读者看到 log_client 决定目标、level 决定可见级别，从而理解调试时打开客户端回显会泄露被审计语句")]),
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
        print(f"  {name}: {len(items)} 页 / {n} 图")
