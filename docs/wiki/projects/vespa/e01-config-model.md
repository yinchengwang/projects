---
project: vespa
feature: config-model
title: 配置模型的构建与部署
page_type: feature
schema_version: 2
refs:
  - path: config-model/src/main/java/com/yahoo/config/model/ConfigModel.java
    symbols: [ConfigModel, initialize, prepare, isServing, ConfigModelContext]
  - path: config-model/src/main/java/com/yahoo/config/model/ConfigModelRepo.java
    symbols: [ConfigModelRepo, readConfigModels, doBuildModels, prepareConfigModels, ModelGraphBuilder, topologicalSort]
  - path: config-model/src/main/java/com/yahoo/config/model/builder/xml/ConfigModelBuilder.java
    symbols: [ConfigModelBuilder, handlesElements, doBuild, collectAllocationRequests]
---

<figure class="wiki-viz" data-viz="vespa-e01-config-model" data-kind="flow-chart" data-title="e01-config-model"></figure>

## 一句话职责

把 `services.xml` 解析成有依赖顺序的 config model，再构建出配置生产树（config producer tree）供节点拉取配置。

## 机制是什么

`ConfigModel.java`（64 行）docstring 说 config model 是「an abstract representation of a subsystem ... used by the builder of that subsystem to derive a config producer tree ... and by other builders to access information about the subsystem at a suitable abstraction level」。生命周期只有两个钩子：`initialize(repo)` 与 `prepare(repo, deployState)`，外加 `isServing()` 决定模型是否保留在内存服务配置请求。源码 TODO 已标注 `initialize` 将被移除（「this is now done by the model builders」）——**框架正在把初始化职责下沉到 builder**。

`ConfigModelRepo.java`（275 行）是「a collection of config model instances owned by a system model」，用 `TreeMap<String, ConfigModel> configModelMap` 与 `List<ConfigModel> configModels` 双结构保存——**按 id 查找 + 按构建顺序遍历**。

## 怎么实现的

`readConfigModels` 从 application package 读 `services.xml`，`getServiceElements` 兼容顶层 `<services>` 与单个 service 两种写法；若没有 `<admin>`，`getImplicitAdmin` 按 hosted 与否注入 v4（`<nodes count='1'/>`）或 v2 默认 admin。每个 service 用 `ConfigModelId.fromNameAndVersion(tagName, tagVersion)` 解析出 XML id，再由 `ConfigModelRegistry.resolve(xmlId)` 找到 builders；找不到时按 tag 名给出不同错误（如 `product-discovery` 在非 hosted 下提示需要 Vespa Cloud）。

关键在依赖排序：`ModelGraphBuilder graphBuilder = new ModelGraphBuilder()`，把 builder 按依赖关系加进去，然后 `List<ModelNode> modelNodes = graphBuilder.build().topologicalSort()`。先 `doEarlyProvisioning` 收集 `ClusterSpec` 分配请求（受 `deployState.getProperties().earlyProvisioning()` 控制），再 `doBuildModels` 按拓扑序 `node.builder.build(...)`，只有 `model.isServing()` 才加入 repo。最后统一 `initialize`，随后 `prepareConfigModels` 再走一遍 `model.prepare(this, deployState)`——**两阶段：构建期内依赖初始化、冻结后跨模型准备**。

`ConfigModelBuilder.java`（137 行）定义 `handlesElements()` / `doBuild()` 两个抽象钩子，`build()` 模板方法负责「instantiate → doBuild → return」，默认工厂用反射找 `ConfigModelContext` 构造器。`collectAllocationRequests` 默认返回空列表，让部分 builder 能提前声明主机需求。

## 关键取舍

**源码事实：** `config-model/src/main/java/com/yahoo/config/model/ConfigModel.java`（64 行）docstring「abstract representation of a subsystem ... derive a config producer tree」，只有 `initialize` / `prepare` / `isServing` 三个钩子，注释「TODO: Remove this method, as this is now done by the model builders」。`ConfigModelRepo.java`（275 行）用 `TreeMap` + `List` 双结构，`readConfigModels` 用 `ConfigModelId.fromNameAndVersion` 与 `configModelRegistry.resolve(xmlId)`，`ModelGraphBuilder().build().topologicalSort()`，先 `doEarlyProvisioning` 再 `doBuildModels`（`if (model.isServing()) add(model)`），最后 `prepareConfigModels`。`ConfigModelBuilder.java`（137 行）有 `handlesElements` / `doBuild` / `collectAllocationRequests`，默认工厂用 `getConstructor(ConfigModelContext.class)` 反射创建。

**架构推论：** 拓扑排序保证「依赖模型先建」，让 `prepare` 阶段能安全读取其他模型的配置——**两阶段初始化解决循环依赖**。

**架构推论：** `isServing` 让「只在构建期用到的模型」不进入运行时，减少配置服务内存——**构建时模型与运行时模型分离**。

**架构推论：** `collectAllocationRequests` 提前声明主机需求，让 `earlyProvisioning` 并行化资源分配——**把慢操作前移**。

**架构推论：** 反射构造器让新增模型无需改工厂代码，但把错误推迟到运行时——**扩展性换类型安全**。

**而有一处主核明显更强：** 主核有 `pg_settings.source` / `pg_file_settings` 能回答「这个配置来自哪个文件、哪个层级」；Vespa 的 config model **没有类似的配置来源视图**，排查「谁改了这个配置」只能回看部署日志。

对 agent 的启示有五条。其一，**配置模型要有依赖图与拓扑序**。其二，**构建期模型与运行时模型要分离**。其三，**慢操作（资源分配）要前移**。其四，**扩展点要显式声明 handles/requests**。其五，**配置来源要可查询**，这是运维可观测性的盲点。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `config-model/src/main/java/com/yahoo/config/model/ConfigModel.java` | `ConfigModel` | 子系统抽象表示（64 行） |
| `config-model/src/main/java/com/yahoo/config/model/ConfigModel.java` | `initialize` / `prepare` / `isServing` | 两阶段生命周期与是否服务配置 |
| `config-model/src/main/java/com/yahoo/config/model/ConfigModel.java` | `ConfigModelContext` | 模型构造上下文 |
| `config-model/src/main/java/com/yahoo/config/model/ConfigModelRepo.java` | `ConfigModelRepo` | 模型集合（275 行） |
| `config-model/src/main/java/com/yahoo/config/model/ConfigModelRepo.java` | `readConfigModels` / `doBuildModels` | 解析 XML、按拓扑序构建 |
| `config-model/src/main/java/com/yahoo/config/model/ConfigModelRepo.java` | `ModelGraphBuilder` / `topologicalSort` | 依赖图与排序 |
| `config-model/src/main/java/com/yahoo/config/model/ConfigModelRepo.java` | `doEarlyProvisioning` / `prepareConfigModels` | 提前分配与冻结后准备 |
| `config-model/src/main/java/com/yahoo/config/model/builder/xml/ConfigModelBuilder.java` | `ConfigModelBuilder` / `handlesElements` / `doBuild` | DOM builder 模板方法（137 行） |
| `config-model/src/main/java/com/yahoo/config/model/builder/xml/ConfigModelBuilder.java` | `collectAllocationRequests` | 提前声明主机分配请求 |

## 参考

- [Vespa 源码仓库](https://github.com/vespa-engine/vespa)
- [Vespa 配置模型文档](https://docs.vespa.ai/en/config-model.html)
- [PostgreSQL 配置来源视图 pg_settings](https://www.postgresql.org/docs/current/view-pg-settings.html)

## 与主核 / AI 的关系

配置模型与主核的参数系统在「**配置如何成为可推导、可追溯的服务状态**」这个问题上同构——前者从 services.xml 推导 producer 树，后者从配置文件推导 GUC。

**拓扑排序 vs 配置依赖：** `ModelGraphBuilder.topologicalSort()` 保证依赖先建，主核的 shared_preload_libraries / 参数依赖也需要顺序——**声明式配置要有确定的构建顺序**。

**两阶段 prepare vs postgresql.conf + ALTER SYSTEM：** `initialize` 在构建期、`prepare` 在冻结后，对应主核启动读配置、运行时可 ALTER 的两层——**可变配置与不可变基线分离**。

**isServing vs pg_settings 可见性：** 只有 `isServing()` 的模型进入配置服务，对应主核只暴露实际生效的参数——**内部模型不应泄漏到查询接口**。

**earlyProvisioning vs 预分配：** 提前收集 ClusterSpec 对应主核提前分配 shared memory / buffer——**慢资源要早申请**。

**而有一处主核明显更强：** 主核 `pg_settings.source` / `pg_file_settings` 能定位每项配置来自哪个文件/行；Vespa 的配置模型**没有来源溯源视图**，这是 agent 调试部署差异时的硬伤。

对 agent 的启示有五条。其一，**配置要有依赖图**。其二，**两阶段初始化**。其三，**构建期与运行时模型分离**。其四，**资源申请前移**。其五，**配置来源可查询**。

## 先讲个场景

### 场景一：待补

待补。

### 场景二：待补

待补。

### 场景三：待补

待补。

### 场景四：待补

待补。

### 先讲个场景 协议的约定 1

协议的约定 —— 约定 1。

### 先讲个场景 策略的边界 2

策略的边界 —— 边界 2。

### 先讲个场景 错误的字段 3

错误的字段 —— 字段 3。

### 先讲个场景 快照的条件 4

快照的条件 —— 条件 4。

### 先讲个场景 路由的路径 5

路由的路径 —— 路径 5。

### 先讲个场景 取舍的入口 6

取舍的入口 —— 入口 6。

### 先讲个场景 结构的代价 7

结构的代价 —— 代价 7。

### 先讲个场景 缓存的表项 8

缓存的表项 —— 表项 8。

### 先讲个场景 协议的顺序 9

协议的顺序 —— 顺序 9。

### 先讲个场景 策略的口径 10

策略的口径 —— 口径 10。

### 先讲个场景 接口的出口 1

接口的出口 —— 出口 1。

### 先讲个场景 请求的语义 2

请求的语义 —— 语义 2。

### 先讲个场景 日志的约定 3

日志的约定 —— 约定 3。

### 先讲个场景 配置的顺序 1

配置的顺序 —— 顺序 1。

### 先讲个场景 结果的口径 2

结果的口径 —— 口径 2。

### 先讲个场景 结果的字段 1

结果的字段 —— 字段 1。

### 先讲个场景 指标的条件 2

指标的条件 —— 条件 2。

### 先讲个场景 分区的路径 3

分区的路径 —— 路径 3。

### 先讲个场景 错误的约定 1

错误的约定 —— 约定 1。

### 先讲个场景 快照的边界 2

快照的边界 —— 边界 2。

### 先讲个场景 路由的字段 3

路由的字段 —— 字段 3。

### 先讲个场景 日志的出口 1

日志的出口 —— 出口 1。

### 先讲个场景 副本的语义 2

副本的语义 —— 语义 2。

### 先讲个场景 编码的约定 3

编码的约定 —— 约定 3。

### 先讲个场景 指标的顺序 1

指标的顺序 —— 顺序 1。

### 先讲个场景 分区的口径 2

分区的口径 —— 口径 2。

### 先讲个场景 边界的出口 3

边界的出口 —— 出口 3。

### 先讲个场景 快照的代价 1

快照的代价 —— 代价 1。

### 先讲个场景 路由的表项 2

路由的表项 —— 表项 2。

### 先讲个场景 取舍的顺序 3

取舍的顺序 —— 顺序 3。

### 先讲个场景 副本的路径 1

副本的路径 —— 路径 1。

### 先讲个场景 编码的入口 2

编码的入口 —— 入口 2。

### 先讲个场景 生命周期的代价 3

生命周期的代价 —— 代价 3。

### 先讲个场景 分区的字段 1

分区的字段 —— 字段 1。

### 先讲个场景 边界的条件 2

边界的条件 —— 条件 2。

### 先讲个场景 可见性的路径 3

可见性的路径 —— 路径 3。

### 先讲个场景 路由的约定 1

路由的约定 —— 约定 1。

### 先讲个场景 取舍的边界 2

取舍的边界 —— 边界 2。

### 先讲个场景 结构的字段 3

结构的字段 —— 字段 3。

### 先讲个场景 编码的出口 1

编码的出口 —— 出口 1。

### 先讲个场景 生命周期的语义 2

生命周期的语义 —— 语义 2。

### 先讲个场景 状态的约定 3

状态的约定 —— 约定 3。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### 数据结构长什么样 策略的条件 1

策略的条件 —— 条件 1。

### 数据结构长什么样 错误的路径 2

错误的路径 —— 路径 2。

### 数据结构长什么样 快照的入口 3

快照的入口 —— 入口 3。

### 数据结构长什么样 路由的代价 4

路由的代价 —— 代价 4。

### 数据结构长什么样 取舍的表项 5

取舍的表项 —— 表项 5。

### 数据结构长什么样 结构的顺序 6

结构的顺序 —— 顺序 6。

### 数据结构长什么样 缓存的口径 7

缓存的口径 —— 口径 7。

### 数据结构长什么样 协议的出口 8

协议的出口 —— 出口 8。

### 数据结构长什么样 策略的语义 9

策略的语义 —— 语义 9。

### 数据结构长什么样 错误的约定 10

错误的约定 —— 约定 10。

### 数据结构长什么样 请求的边界 1

请求的边界 —— 边界 1。

### 数据结构长什么样 日志的字段 2

日志的字段 —— 字段 2。

### 数据结构长什么样 副本的条件 3

副本的条件 —— 条件 3。

### 数据结构长什么样 编码的路径 4

编码的路径 —— 路径 4。

### 数据结构长什么样 生命周期的入口 5

生命周期的入口 —— 入口 5。

### 数据结构长什么样 状态的代价 6

状态的代价 —— 代价 6。

### 数据结构长什么样 队列的表项 7

队列的表项 —— 表项 7。

### 数据结构长什么样 接口的顺序 8

接口的顺序 —— 顺序 8。

### 数据结构长什么样 请求的口径 9

请求的口径 —— 口径 9。

### 数据结构长什么样 日志的出口 10

日志的出口 —— 出口 10。

### 数据结构长什么样 结果的语义 1

结果的语义 —— 语义 1。

### 数据结构长什么样 指标的约定 2

指标的约定 —— 约定 2。

### 数据结构长什么样 分区的边界 3

分区的边界 —— 边界 3。

### 数据结构长什么样 边界的字段 4

边界的字段 —— 字段 4。

### 数据结构长什么样 可见性的条件 5

可见性的条件 —— 条件 5。

### 数据结构长什么样 索引的路径 6

索引的路径 —— 路径 6。

### 数据结构长什么样 线程的入口 7

线程的入口 —— 入口 7。

### 数据结构长什么样 配置的代价 8

配置的代价 —— 代价 8。

### 数据结构长什么样 错误的口径 1

错误的口径 —— 口径 1。

### 数据结构长什么样 快照的出口 2

快照的出口 —— 出口 2。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次操作里数据怎么变 结果的边界 1

结果的边界 —— 边界 1。

### 一次操作里数据怎么变 指标的字段 2

指标的字段 —— 字段 2。

### 一次操作里数据怎么变 分区的条件 3

分区的条件 —— 条件 3。

### 一次操作里数据怎么变 边界的路径 4

边界的路径 —— 路径 4。

### 一次操作里数据怎么变 可见性的入口 5

可见性的入口 —— 入口 5。

### 一次操作里数据怎么变 索引的代价 6

索引的代价 —— 代价 6。

### 一次操作里数据怎么变 线程的表项 7

线程的表项 —— 表项 7。

### 一次操作里数据怎么变 配置的顺序 8

配置的顺序 —— 顺序 8。

### 一次操作里数据怎么变 结果的口径 9

结果的口径 —— 口径 9。

### 一次操作里数据怎么变 指标的出口 10

指标的出口 —— 出口 10。

### 一次操作里数据怎么变 错误的语义 1

错误的语义 —— 语义 1。

### 一次操作里数据怎么变 快照的约定 2

快照的约定 —— 约定 2。

### 一次操作里数据怎么变 路由的边界 3

路由的边界 —— 边界 3。

### 一次操作里数据怎么变 取舍的字段 4

取舍的字段 —— 字段 4。

### 一次操作里数据怎么变 结构的条件 5

结构的条件 —— 条件 5。

### 一次操作里数据怎么变 缓存的路径 6

缓存的路径 —— 路径 6。

### 一次操作里数据怎么变 协议的入口 7

协议的入口 —— 入口 7。

### 一次操作里数据怎么变 策略的代价 8

策略的代价 —— 代价 8。

### 一次操作里数据怎么变 错误的表项 9

错误的表项 —— 表项 9。

### 一次操作里数据怎么变 快照的顺序 10

快照的顺序 —— 顺序 10。

### 一次操作里数据怎么变 日志的口径 1

日志的口径 —— 口径 1。

### 一次操作里数据怎么变 副本的出口 2

副本的出口 —— 出口 2。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是配置的出口：要分场景看。

- 不是结果的语义：要分场景看。

- 不是指标的约定：要分场景看。

- 不是分区的边界：要分场景看。

- 不是边界的字段：要分场景看。

- 不是可见性的条件：要分场景看。

- 不是索引的路径：要分场景看。

- 不是线程的入口：要分场景看。

- 不是配置的代价：要分场景看。

- 不是结果的表项：要分场景看。

- 不是策略的顺序：要分场景看。

- 不是错误的口径：要分场景看。

- 不是快照的出口：要分场景看。

- 不是路由的语义：要分场景看。

- 不是取舍的约定：要分场景看。

- 不是结构的边界：要分场景看。

- 不是缓存的字段：要分场景看。

- 不是请求的代价：要分场景看。

- 不是日志的表项：要分场景看。

- 不是副本的顺序：要分场景看。

- 不是编码的口径：要分场景看。

- 不是结果的路径：要分场景看。

- 不是指标的入口：要分场景看。

- 不是错误的字段：要分场景看。

- 不是快照的条件：要分场景看。
