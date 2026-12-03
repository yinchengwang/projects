---
project: nebula
feature: planner-registry
title: 语句到计划节点的注册式翻译
page_type: feature
schema_version: 1
refs:
  - path: src/graph/planner/PlannersRegister.cpp
    symbols: [PlannersRegister, registerPlanners, plannersMap, registerSequential, registerMatch]
  - path: src/graph/planner/SequentialPlanner.cpp
    symbols: [SequentialPlanner, match, transform, appendPlan]
  - path: src/graph/planner/match/MatchClausePlanner.cpp
    symbols: [MatchClausePlanner, transform, connectPathPlan, cartesianProduct, innerJoin]
---

## 一句话职责

按 nGQL 语句种类从注册表中选择 planner，把 `Sentence` 与表达式翻译成由 `PlanNode` 构成的初始执行计划 DAG。

## 机制是什么

**planner 是语句与执行计划之间的翻译层**。`src/graph/planner/` 目录按语句族划分：`ngql/` 下有 `GoPlanner`、`FetchVerticesPlanner`、`FetchEdgesPlanner`、`LookupPlanner`、`PathPlanner`、`SubgraphPlanner`、`MaintainPlanner`；`match/` 下有 `MatchPlanner`、`MatchClausePlanner`、`MatchPathPlanner`、`LabelIndexSeek`、`PropIndexSeek`、`ScanSeek`；顶层有 `SequentialPlanner` 与 `Planner`。**每种语句族有自己的 planner，避免一个巨型 switch 把语法与计划逻辑搅在一起**。

**注册中心是 `PlannersRegister`**。`src/graph/planner/PlannersRegister.cpp` 的 `registerPlanners()` 在 `QueryEngine::init()` 阶段被调用一次，把各种句子种类对应的 planner 工厂填进 `plannersMap`；`registerSequential()` 与 `registerMatch()` 分别注册顺序语句与 Cypher 风格 MATCH 的 finder。源码中的 `finders` 容器保存「句子种类 → planner 构造回调」的映射，运行时按 `Sentence::Kind` 查找。**注册表把「有哪些语句」与「怎么翻译」解耦**：新增语句只需在注册函数里加一条映射。

**`SequentialPlanner` 处理多条语句串联**。`src/graph/planner/SequentialPlanner.cpp` 的 `match(AstContext*)` 判断是否匹配顺序句子，`transform(AstContext*)` 逐条调用子 validator 的 plan 构造，再用 `appendPlan` 把各条语句的子计划首尾相接；`rmLeftTailStartNode` 去掉前一条计划尾部的 StartNode，避免拼接后出现多余的起点。**顺序语句的计划是一条链，而不是树**——变量绑定靠 `Symbols` 在上下文里传递。

**MATCH 计划是模式匹配的子计划拼接**。`src/graph/planner/match/MatchClausePlanner.cpp` 的 `transform` 把一个 MATCH 子句拆成起点查找、路径展开、过滤、投影几段；`connectPathPlan` 把路径规划器产生的子计划接到当前计划上。当有多个模式时，`cartesianProduct` 生成笛卡尔积连接，`innerJoin` 生成内连接——**两种连接方式对应 Cypher 里多段 MATCH 的语义差异**。`MatchPathPlanner` 负责路径展开的双向扩展（`leftExpandFromNode` / `rightExpandFromNode` / `expandFromEdge`），`LabelIndexSeek` / `PropIndexSeek` / `ScanSeek` 决定起点是走标签索引、属性索引还是全扫。

**计划产物是 `PlanNode` 树**。每个 planner 返回 `StatusOr<SubPlan>`，`SubPlan` 含 `root` 与 `tail` 两个端点，便于后续 planner 接续；`Validator` 在校验阶段调用 planner 生成计划并把它挂到 `QueryContext` 上。**`SubPlan` 的 root/tail 双端抽象是计划拼接的关键**：它让「这条语句的计划」可以像段落一样被串起来。

## 怎么实现的

**注册流程**：`PlannersRegister::registerPlanners()` 调用 `registerDDL`、`registerSequential`、`registerMatch` 等分组函数，每组把若干 `Sentence::Kind` 映射到 planner 工厂。`QueryEngine::init()` 在启动时执行一次，之后 planner 注册表是只读的——**运行时没有动态注册，避免并发写映射表**。

**翻译流程**：`Validator::validate` 在语义校验通过后，依据句子类型从 `plannersMap` 取 planner，调用 `match` 确认匹配，再调用 `transform` 得到 `SubPlan`。`SequentialPlanner::transform` 内部遍历 `SequentialSentences` 的句子列表，逐条生成子计划并用 `appendPlan` 串联；每条语句的执行结果通过 `Symbols` 注册变量名，供后续语句引用。

**MATCH 的起点选择**：`LabelIndexSeek::pickTagIndex` / `pickEdgeIndex` 根据标签与属性选择最便宜的索引；`PropIndexSeek` 处理属性谓词；`ScanSeek` 退化为全表扫描。`MatchPathPlanner::findStarts` 找出路径的起始点，`expandFromNode` / `expandFromEdge` 按方向扩展，`buildProjectColumns` 决定最终投影列。**索引选择与路径展开分离，让「从哪开始」与「怎么走」可以独立优化**。

**连接与去重**：`cartesianProduct` 与 `innerJoin` 处理多模式连接；`MatchClausePlanner::transform` 还负责把 `WHERE` 谓词下推到最近的可过滤节点。`DataCollect`、`Dedup`、`Aggregate` 等由 planner 按 `YIELD` / `DISTINCT` / 聚合子句插入。**谓词下推在计划生成阶段完成，而不是等优化器规则**——优化器规则负责更细粒度改写。

## 关键取舍

**源码事实：** `src/graph/planner/PlannersRegister.cpp` 有 `registerPlanners`、`registerDDL`、`registerSequential`、`registerMatch`、`plannersMap` 与 `finders`；`src/graph/planner/SequentialPlanner.cpp` 有 `match`、`transform`、`rmLeftTailStartNode` 与 `appendPlan`；`src/graph/planner/match/MatchClausePlanner.cpp` 有 `transform`、`connectPathPlan`、`cartesianProduct`、`innerJoin`。`MatchPathPlanner.cpp` 有 `findStarts`、`expandFromNode`、`leftExpandFromNode`、`rightExpandFromNode`、`expandFromEdge`、`buildProjectColumns`。

**架构推论：** 「注册式工厂 + 启动时注册」让 planner 集合固定且线程安全，适合 graphd 长驻进程；代价是运行时不能按查询特征动态选择 planner 实现。

**架构推论：** 「`SubPlan` root/tail 双端」把计划拼接变成线性操作，顺序语句与 MATCH 子句都受益；但双端抽象要求每个 planner 都维护一致的 tail，容易在复杂嵌套里出错。

**架构推论：** 「索引选择放在 planner 里」让起点决策靠近语法语义，但索引统计信息需要 planner 访问 metad 缓存，增加了层级耦合。

**架构推论：** 「谓词下推在计划生成期完成」减少了优化器规则数量，却让 planner 变厚——**下推放在哪一层，是优化器设计的分水岭**。

**而有一处主核明显更强：** 主核 `engine/db/` 的 planner 直接基于 catalog 中的 B-tree 与统计信息做访问路径选择，规划与执行共用同一事务视图；NebulaGraph 的 planner 要在 graphd 侧依赖 metad 缓存的 schema 与索引元数据，规划时的元数据可能已落后于 storaged 的实际状态。对 agent 工程而言，**「规划时看到的世界」与「执行时看到的世界」是否一致，是可靠性的核心问题**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/graph/planner/PlannersRegister.cpp` | `PlannersRegister` / `plannersMap` | 语句种类到 planner 的注册表 |
| `src/graph/planner/PlannersRegister.cpp` | `registerSequential` / `registerMatch` | 分组注册入口 |
| `src/graph/planner/SequentialPlanner.cpp` | `SequentialPlanner` / `transform` / `appendPlan` | 多语句计划串联 |
| `src/graph/planner/match/MatchClausePlanner.cpp` | `MatchClausePlanner` / `cartesianProduct` / `innerJoin` | MATCH 子句计划与连接方式 |

## 参考

- [NebulaGraph 官方仓库](https://github.com/vesoft-inc/nebula)
- [NebulaGraph Cypher 查询文档](https://docs.nebula-graph.io/master/3.ngql-guide/7.general-query-statements/6.match/)
- [OpenCypher 项目主页](https://opencypher.org/)

## 与主核 / AI 的关系

主核 `engine/db/` 用统一的 planner 把 SQL 变成算子树；NebulaGraph 用注册表把不同语句族分派给不同 planner，再靠 `SubPlan` 拼成一棵树。

**第一，注册表是 agent 工具路由的模板。** `plannersMap` 让「识别语句种类」与「生成计划」分离；agent 的工具调用也可以用注册表把意图映射到执行策略，避免一个巨大的 if-else。

**第二，双端子计划对应可组合的工作流片段。** `SubPlan` 的 root/tail 让片段可以首尾相接；agent 把多个工具调用串成工作流时，也需要显式定义每个片段的输入端口与输出端口。

**第三，下推位置决定系统复杂度。** NebulaGraph 在 planner 里做谓词下推，优化器做规则改写；agent 在规划阶段就应决定哪些步骤交给哪个工具，而不是全靠运行时重试。

**第四，元数据缓存要有失效策略。** planner 依赖 metad 的索引与 schema 缓存；agent 依赖的工具描述缓存也应记录版本，防止按过期 schema 生成错误调用。

**第五，主核的规划与执行共享事务视图。** 主核 catalog 与 buffer pool 在同一进程内一致；NebulaGraph 跨组件规划带来的元数据滞后，提醒 agent 架构：规划与执行若在不同服务，必须显式传递版本或做执行期校验。
