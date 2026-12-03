---
project: terminusdb
feature: woql-compiler
title: WOQL 查询到 Prolog 目标的编译
page_type: feature
schema_version: 1
refs:
  - path: src/core/query/woql_compile.pl
    symbols: [compile_query, empty_context, query_context, merge_output_bindings, trampoline, defined_predicate, mode_for]
  - path: src/core/query/json_woql.pl
    symbols: [json_woql, woql_context, json_value_cast_type]
---
## 一句话职责

`compile_query/4` 把 WOQL 的 JSON-LD 抽象语法树编译成可执行的 Prolog 目标，并用 `query_context` 字典贯穿变量绑定、前缀、事务对象与写保护，让同一份 AST 能在不同数据库上下文里复用。

## 机制是什么

TerminusDB 的查询入口不是直接执行 JSON，而是先经过一层**真正的编译器**。`src/core/query/woql_compile.pl`（12158 行）的模块注释自称「Core compiler for the WOQL query language」，其导出面只有 `compile_query/4`、`empty_context/1`、`lookup/3` 等少数谓词——AST 到 Prolog 目标的转换全部封装在内部。

编译产物的形态是关键。源码注释里给出的 `query_context` 结构包含 `default_collection : root`、`filter : type_filter{types:[instance]}`、`prefixes`、`transaction_objects`、`bindings`、`selected`、`write_graph : empty`、`update_guard` 等字段。也就是说，上下文不只是「变量表」，它同时携带默认图、写图、访问控制与延迟写保护。`compile_query/4` 的第一步是 `empty_context(Ctx_In)`，随后 `assert_pre_flight_access(Ctx_In, Term)` 做权限预检，再由 `compile_wf/4` 编译，最后把 `Ctx_Out.update_guard` 作为独立的守卫目标拼进结果：`Prog = (Pre_Prog, Guard = true)`。注释写明「Unsuspend all updates so they run at the end of the query」——**所有写操作被推迟到查询末尾统一触发**，这是 WOQL 与底层 Prolog 事务之间的接缝。

编译期还做类型归一化。数值比较 `woql_less/2` 先用 `literal_expand/2` 把短写 `xsd:decimal` 与完整 URI 统一，再进入 `woql_less_normalized/2`。`is_rational_family_type/1` 与 `is_ieee754_family_type/1` 把数值分成精确有理数与 IEEE 754 两族，跨族比较直接抛 `incompatible_numeric_comparison`——源码注释标为 Issue #2225，理由是「exact rational vs approximate binary float」语义不可比。这类检查发生在编译期而非存储层，因此错误能在写事务开始前暴露。

## 怎么实现的

**状态用 DCG 管理。** 源码在「Monadic DCG management」一节定义了 `get/3`、`update/5`、`view/4`、`swap/5`、`put/4`、`peek/3`、`return/3`，注释直言「We use DCG's to simplify tracking the state of the WOQL query compiler」。`merge_output_bindings/3` 先 `unify_output_bindings(B0,B1)` 把同名变量 unification，再 `append` + `predsort(var_compare, ...)` 排序去重。`lookup/3` 按变量名在 `var_binding` 列表里线性查找，`lookup_backwards/3` 则用 `==` 做恒等比较从 Prolog 变量反查名字——前者处理「同名的 WOQL 变量必须指向同一 Prolog 变量」，后者用于错误信息里还原变量名。

**错误被翻译成 HTTP 语义。** `report_instantiation_error/3` 在变量未实例化时不给裸 Prolog 异常，而是抛 `http_reply(method_not_allowed(...))`，消息形如「The variable: ~q is unbound while being proceed in the AST operator ~q」。当多个变量同时未绑定时，`guess_varnames/2` 收集全部候选名一并报告——这把调试成本从「逐个补变量」降到「一次看全」。

**命名参数查询用 trampoline 延迟编译。** `defined_predicate/1` 与 `trampoline_/2` 都是 `thread_local`，`trampoline/2` 还被 `:- table ... as private` 声明。`late_bind_trampoline/2` 若发现名字未定义，就从 Context 的 `library` 事务里取 `NamedParametricQuery`，把它的 `query` 交给 `json_woql/2` 转回 AST，再 `compile_query/4` 编译，最后 `assertz(trampoline_(Name, Params) :- (!, Prog, do_or_die(ground(Params), ...)))`。这是**按需编译 + 线程局部缓存**：只在第一次调用某个命名查询时付编译代价，并要求参数必须 ground，否则报 `not_well_moded_named_parametric_query`。

**模式声明约束参数形态。** `mode_for/1` 列出 `insert(ground,ground,ground)`、`join(ground,ground,any)`、`sum(ground,any)`、`length(ground,any)` 等，`mode_for_compound/2` 把复合项的元数映射成模式元组。重排阶段据此判断一个合取项是否「可用」（见 a02），编译器本身不重排，只提供模式元数据。

**JSON-LD 前端。** `src/core/query/json_woql.pl` 的 `initialise_woql_contexts/0` 读取 `woql-context.jsonld`，`json_read_dict` 后 `expand_context`，结果 `assertz(woql_context(Exp))`；`json_woql/2` 则是 `once(json_to_woql_ast(JSON,WOQL,[]))`。`json_value_cast_type/4` 处理数字细节：整数若目标是 float/double 先 `float(V)` 再 cast（注释写「33.0 not 33」），非 float 则按 `xsd:decimal` cast 以保住 `limit/offset` 的整数语义；rational 在 float 分支之前单独处理以保留精确精度；`null` 直接抛 `null_unsupported`。

## 关键取舍

**源码事实：** `compile_query/5` 的关键三行是 `assert_pre_flight_access(Ctx_In, Term)`、`do_or_die(compile_wf(Optimized, Pre_Prog, Ctx_In, Ctx_Out), ...)` 与 `Guard = Ctx_Out.update_guard, Prog = (Pre_Prog, Guard = true)`；`query_context` 字典含 `write_graph`、`update_guard`、`authorization`。`trampoline/2` 是 `:- table ... as private`，`late_bind_trampoline/2` 里有 `assertz(defined_predicate(Name) :- true)`。`json_value_cast_type/4` 对 `integer(V)` 且 `is_float_or_double_type(TE)` 的分支先做 `FloatV is float(V)`。

**架构推论：** 「写保护独立成守卫目标」让读查询不付写路径代价，且编译期即可判定是否需要事务。

**架构推论：** 「模式声明与执行分离」让重排器能只读元数据就判断可用性，不必理解每个算子的实现。

**架构推论：** 「命名查询用 trampoline 延迟编译」避免为库里所有查询预付编译成本，代价是首次调用有编译尖峰。

**架构推论：** 「数值类型分族」把精度语义变成编译期错误，而不是让底层比较静默给出错误结果。

而有一处主核明显更强：**主核 `engine/db/` 的查询是 SQL 文本到执行计划的一阶段路径**，`EXPLAIN` 可直接看计划、参数绑定由 prepared statement 统一处理；TerminusDB 的 AST→DCG 状态→Prolog 目标链路更长，中间状态只存在于 Prolog 字典里，没有 SQL 那样可查询的 `pg_stat_activity.query` / `EXPLAIN ANALYZE` 观测面——调一个慢查询要靠 `debug/1` 与源码阅读，而不是查系统视图。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/core/query/woql_compile.pl` | `compile_query` / `empty_context` | AST 到 Prolog 目标的编译入口与初始上下文 |
| `src/core/query/woql_compile.pl` | `query_context` / `merge_output_bindings` | 查询状态字典与变量绑定归并 |
| `src/core/query/woql_compile.pl` | `trampoline` / `defined_predicate` | 命名查询的延迟编译与线程局部缓存 |
| `src/core/query/woql_compile.pl` | `mode_for` | 算子模式元数据 |
| `src/core/query/json_woql.pl` | `json_woql` / `woql_context` | JSON-LD 到 AST 的转换与上下文 |
| `src/core/query/json_woql.pl` | `json_value_cast_type` | 数值类型归一化与精度保留 |

## 参考

- [TerminusDB 源码仓库](https://github.com/terminusdb/terminusdb)
- [WOQL 查询语言文档](https://terminusdb.com/docs/woql-introduction)
- [SWI-Prolog DCG 文档](https://www.swi-prolog.org/pldoc/man?section=DCG)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 SQL 执行路径，WOQL 编译器给 agent 工程的启示有五条。

其一，**中间状态要显式建模**。`query_context` 把变量、前缀、事务对象、写保护放在一个字典里流转，多步流水线不应把状态散落在全局变量。

其二，**副作用延后到末尾**。`update_guard` 把写操作挂起并在查询结束时统一触发，agent 的多工具调用也应先规划再提交，避免半途失败留下残局。

其三，**延迟编译用缓存但要校验前置条件**。trampoline 首次调用才编译并要求参数 ground，agent 的懒加载策略同样要显式校验输入完整性。

其四，**类型分族要提前报错**。精确有理数与浮点不可混比，agent 多路结果聚合时也必须显式定义可比性，而不是静默转换。

其五，**错误信息要还原用户符号名**。`lookup_backwards/3` 把内部变量映射回 WOQL 名字，agent 的失败原因必须用调用方看得懂的标识描述，而不是内部 id。
