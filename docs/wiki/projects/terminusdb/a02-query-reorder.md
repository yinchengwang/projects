---
project: terminusdb
feature: query-reorder
title: 合取重排与代数代价排序
page_type: feature
schema_version: 1
refs:
  - path: src/core/query/reorder.pl
    symbols: [optimize_read_order, po_comp, commutative_partitions, deep_order, undummy_bind]
  - path: src/core/query/algebra.pl
    symbols: [termlist_conjunction, termlist_disjunction, conjunct, precedence]
  - path: src/core/query/definition.pl
    symbols: [definition, cost, metasub]
---
## 一句话职责

`optimize_read_order/2` 在不改变查询语义的前提下重排 WOQL 合取项：先按可交换性分区，再按模式与代价排序，最后把重排后的项重新绑定到原变量，使读操作尽早收窄绑定。

## 机制是什么

WOQL 的 AST 经过 `partition/3` 分成读、写两部分后，读部分并不按用户书写顺序执行。`src/core/query/reorder.pl` 的 `optimize_read_order/2` 先把合取项压平、分区、排序，再 `undummy_bind/2` 还原变量绑定——这是一个**语法层的查询优化器**，位于编译之前、存储之上。

排序分两步。`sort_definedness/2` 用 `predsort(po_comp, Terms, Sorted)` 按 `cost/2` 排序，`po_comp/3` 比较两项代价：`cost(Term1, Cost1) =< cost(Term2, Cost2)` 则 Op 为 `<`，否则若反向成立为 `>`，再退到 `compare(Op, X, Y)` 保证全序。`cost/2` 来自 `src/core/query/definition.pl`，每个算子的 `definition(...)` 字典声明 `mode` 与 `cost`，代价是静态声明而非运行时统计。第二步 `sort_bound/4` 对已排序的项做 `deep_order/2`，把嵌套的析取、`group_by`、`order_by` 等结构内部也递归重排，再用 `term_vars/3` 取当前绑定变量集，`dummy_bind/4` 用 `metasub/3` 把已绑定变量替换成 `mv(X)` 打入后续项——**用「已绑定变量」模拟执行时的绑定状态**，让后续项在排序时就能按更优模式处理。

**可交换性边界是硬约束。** `non_commutative/1` 把 `select`、`group_by`、`count`、`not`、`order_by`、`distinct`、`pin`、`using`、`from`、`into` 等算子里嵌的查询递归标记为不可交换；`start`、`limit`、`once` 自身就是不可交换边界（`non_commutative(start(_,_)) :- true.`）。`commutative_partitions/2` 据此把读项切成段，段内可重排、段间必须保序——这保证 `limit` 不会跑到 `order_by` 前面。

《src/core/query/algebra.pl》则处理逻辑代数规范化：`conj_flatten/2` 把嵌套 `and(X,Y)` 摊平，遇到 `or(X,Y)` 时对两侧分别递归做合取再保留为析取，避免把 `or` 错误合并；`conjunction_sort/2` 用 `predsort(term_priority, ...)` 按 `precedence/2` 排序，`precedence` 表从 `false=-2`、`true=-1`、`t=0`、`isa=1`、`and=2`、`impl=3`、`or=4`、`op=5`、`not=6` 到 `nt=7`。这让三元组模式 `t/3` 总排在类型断言 `isa` 之前、比较算子 `op` 之后由 `not` 收尾，测试 `test(order_and_or_op)` 与 `test(order_inside_or)` 正是验证这个顺序。

## 怎么实现的

**压平与分区。** `flatten_conjuncts/2` 把 `(A,B)` 递归摊平成列表；`commutative_partitions/2` 从左到右扫描，遇到 `non_commutative(ReadHead)` 为真的项就在分区表里插入一个空段与该项本身，形成 `[[],[ReadHead]|New_Partitions]`，否则把它并入当前首段。这样 `limit`、`order_by`、`not` 等边界天然成为分段点，`optimize_conjuncts/2` 再对每段独立 `order_conjuncts/2` 并 `append`。

**代价排序与绑定模拟。** `order_conjuncts/2` 先 `sort_definedness/2`（按 `cost/2` 的全序），再 `sort_bound/4`。`sort_bound/4` 对每项做 `deep_order/2`，用 `term_vars/3` 收集已出现变量，`dummy_bind/4` 调 `metasub/3` 把它们替换为 `mv(X)` 后打入剩余项。于是排在前面的项就算「先执行」，后面的项看到的是模拟绑定后的形态。`po_comp/3` 用 `po/2` 判断代价序，代价相等时退到 `compare/3` 保证结果稳定可复现。

**可行性校验。** `optimize_read_order/2` 最后用 `die_if((xfy_list(',', Prog, Ordered_Bound), unmodable(Prog)), error(query_has_no_viable_mode, _))`：若重排后的合取整体没有任何可用 mode，直接抛 `query_has_no_viable_mode`，而不是带着一个注定失败的计划进入编译。`unmodable/1` 来自 `definition.pl`，与编译器共享同一份算子声明。

**代数规范化。** `algebra.pl` 的 `conj_flatten/2` 把嵌套 `and` 摊平；遇到 `or(X,Y)` 时递归对两侧各自做 `termlist_conjunction`，结果仍是 `or(F1,F2)`，把分配律显式应用一次。`termlist_conjunction/2` 对空表返回 `false`、单元素直接返回、多元素用 `foldl` 逐个 `conjunct/3`；`termlist_disjunction/2` 对偶地返回 `true`。`effective_operator/2` 把 `<`、`>`、`>=`、`=<`、`=`、`\=` 映射到 Prolog 的标准序谓词 @< / @> / @>= / @=< / = / \=，使比较算子在排序后有确定语义。

## 关键取舍

**源码事实：** `optimize_read_order/2` 末尾用 `die_if((xfy_list(',', Prog, Ordered_Bound), unmodable(Prog)), error(query_has_no_viable_mode, _))`；`commutative_partitions([ReadHead|Rest], Partitions)` 对不可交换项生成 `[[],[ReadHead]|New_Partitions]`；`precedence` 表把 `t` 定为 0、`isa` 定为 1、`and` 定为 2、`or` 定为 4、`nt` 定为 7；`conj_flatten([or(X,Y)|Rest],...)` 对两侧分别调用 `termlist_conjunction`。

**架构推论：** 「静态声明代价 + 全序排序」让优化可预测、无统计依赖，但无法感知数据分布。

**架构推论：** 「dummy binding 模拟绑定状态」让排序阶段无需执行就能判断哪个模式可用，代价是绑定传播只能近似。

**架构推论：** 「不可交换项切段」把语义正确性放在优化之前，宁可少优化也不越界。

**架构推论：** 「代数优先级表」把逻辑规范化变成确定性的排序问题，便于单测覆盖所有形态。

而有一处主核明显更强：**主核 `engine/db/` 的 SQL 优化器有真实统计信息与 `EXPLAIN ANALYZE` 反馈闭环**，行数估算、选择率与索引可用性都能从 catalog 读出；TerminusDB 的 `cost/2` 是静态声明、`po_comp/3` 是纯语法比较，没有直方图或运行时行数回流——优化器再精巧也只能按规则猜，不能按数据分布选路。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/core/query/reorder.pl` | `optimize_read_order` | 读项重排总入口 |
| `src/core/query/reorder.pl` | `po_comp` / `commutative_partitions` | 代价比较与不可交换切段 |
| `src/core/query/reorder.pl` | `deep_order` / `undummy_bind` | 递归重排与绑定还原 |
| `src/core/query/algebra.pl` | `termlist_conjunction` / `termlist_disjunction` | 逻辑代数规范化 |
| `src/core/query/algebra.pl` | `conjunct` / `precedence` | 合取构造与算子优先级 |
| `src/core/query/definition.pl` | `definition` / `cost` / `metasub` | 算子声明、静态代价与绑定替换 |

## 参考

- [TerminusDB 源码仓库](https://github.com/terminusdb/terminusdb)
- [SWI-Prolog predsort/3 文档](https://www.swi-prolog.org/pldoc/doc_for?object=predsort%2F3)
- [PostgreSQL EXPLAIN 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的代价优化器，合取重排给 agent 工程的启示有五条。

其一，**先切不可交换段再优化段内**。agent 的多步工作流同样要先识别有严格顺序依赖的阶段，只在阶段内部并行或重排。

其二，**用静态元数据驱动决策**。`definition` 把 mode 与 cost 声明在一处，agent 的工具描述也应显式声明输入输出约束与代价，而不是让调度器靠猜测。

其三，**模拟绑定而非执行**。dummy binding 让排序阶段无需真实执行就判断可用性，agent 的任务规划可用「假设已获得」的前置条件做快速排程。

其四，**规范化语法树再排序**。`termlist_conjunction` 先摊平再排序，agent 合并多个计划时应先把等价结构归一，避免重复节点干扰排序。

其五，**优化失败要显式报错**。`unmodable(Prog)` 触发 `query_has_no_viable_mode`，agent 调度若找不到可行路径也应明确失败，而不是静默降级执行。
