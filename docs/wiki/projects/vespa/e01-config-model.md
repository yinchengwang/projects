---
project: vespa
feature: config-model
title: 配置模型的构建与部署
page_type: feature
schema_version: 1
refs:
  - path: config-model/src/main/java/com/yahoo/config/model/ConfigModel.java
    symbols: [ConfigModel, initialize, prepare, isServing, ConfigModelContext]
  - path: config-model/src/main/java/com/yahoo/config/model/ConfigModelRepo.java
    symbols: [ConfigModelRepo, readConfigModels, doBuildModels, prepareConfigModels, ModelGraphBuilder, topologicalSort]
  - path: config-model/src/main/java/com/yahoo/config/model/builder/xml/ConfigModelBuilder.java
    symbols: [ConfigModelBuilder, handlesElements, doBuild, collectAllocationRequests]
---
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
