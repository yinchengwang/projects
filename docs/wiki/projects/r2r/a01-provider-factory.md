---
project: r2r
feature: provider-factory
title: 提供者工厂与应用装配
page_type: feature
schema_version: 1
refs:
  - path: py/core/main/assembly/factory.py
    symbols: [R2RProviderFactory, create_providers, create_ingestion_provider]
  - path: py/core/main/assembly/builder.py
    symbols: [R2RBuilder, _create_services]
---
## 一句话职责

把 TOML/YAML 配置翻译成十类 provider 实例，再装配成六类 Service 与十个 Router，形成完整 R2R 应用。

## 机制是什么

**R2R 的架构核心是「一切皆 Provider」**：数据库、认证、加密、邮件、嵌入、LLM、OCR、摄取、编排、调度——每一种都有抽象基类与多个实现。

**`R2RProviderFactory` 是配置到实例的唯一翻译层**：`create_providers()` 接收 `R2RConfig`，用 `xxx_provider_override` 参数逐个检查「调用方有没有注入替代实现」，没有就按配置里的 `provider` 字符串走对应分支。

**`R2RBuilder` 是第二层装配**：先建 provider，再把 provider 注入 Service，最后把 Service + provider 注入十个 Router，返回 `R2RApp`。

**这两个类是「装配根」**：应用启动只走这里，业务代码不直接 `new` provider——**换后端不改上层**。

## 怎么实现的

`R2RProviderFactory.create_providers()` 的关键分支：

```python
embedding_provider = (
    embedding_provider_override
    or self.create_embedding_provider(self.config.embedding, *args, **kwargs)
)
completion_embedding_provider = (
    embedding_provider_override
    or self.create_embedding_provider(self.config.completion_embedding, *args, **kwargs)
)
```

**两种嵌入配置共用同一个 override**：`embedding` 用于文档向量化，`completion_embedding` 用于查询向量化。

**入口先做维度一致性检查**：`math.isnan(base_dimension)` 比较两套嵌入配置——一个 NaN 一个非 NaN 直接抛错；两者都非 NaN 且维度不同也抛错。

**`create_ingestion_provider` 展示「配置字典 → pydantic 子类」的模式**：

```python
config_dict = ingestion_config.model_dump()
extra_fields = config_dict.pop("extra_fields", {})
if config_dict["provider"] == "r2r":
    r2r_ingestion_config = R2RIngestionConfig(**config_dict, **extra_fields)
    return R2RIngestionProvider(config=r2r_ingestion_config, ...)
```

**`extra_fields` 被 pop 后再展开进具体配置类**——**通用配置承载未知字段，具体配置类解释它们**。`create_crypto_provider` 更直接：`BcryptCryptoConfig(**crypto_config.model_dump())` 把基类字段灌进子类 Config。

`create_orchestration_provider` 里 `hatchet` 分支会额外调 `get_worker("r2r-worker")`——**创建 provider 时就绑定 worker 名**。

`R2RBuilder._create_services()` 用**字符串驱动反射**：

```python
for service_type in R2RBuilder._SERVICES:
    service_class = globals()[f"{service_type.capitalize()}Service"]
    service_instances[service_type] = service_class(**service_params)
```

`_SERVICES = ["auth", "ingestion", "maintenance", "management", "retrieval", "graph"]`。**新增服务要在列表里加名字、并保证同名类在 globals 里**——**约定优于注册**。

`build()` 先 `install_user_tool_dependencies`，再 `await services.maintenance.initialize()`，**最后才构造 Router 与 R2RApp**——**初始化顺序是「工具依赖 → provider → service → 维护初始化 → router → app」**。

## 关键取舍

**源码事实：** `py/core/main/assembly/factory.py`（493 行）`create_providers` 有 10 个 `xxx_provider_override` 参数，逐个用 `override or self.create_xxx(...)` 决定实例；嵌入维度一致性用两组 `math.isnan` 比较。`create_ingestion_provider` 用 `config_dict.pop("extra_fields", {})` 再展开。`py/core/main/assembly/builder.py`（156 行）`_SERVICES` 六项由 `globals()[f"{service_type.capitalize()}Service"]` 反射构造，`build()` 依次调 `install_user_tool_dependencies`、`_create_providers`、`_create_services`、`maintenance.initialize()`，最后返回持十个 router 的 `R2RApp`。

**架构推论：** 「override 优先」让测试与嵌入式使用可以替换任意 provider，无需改 factory 代码——**依赖注入的最小实现**。

**架构推论：** 「两套嵌入维度必须一致」是**启动期的跨配置不变量检查**——把运行期才会暴露的维度错配提前到装配期。

**架构推论：** 「extra_fields 展开进子类 Config」是**配置兼容层**——基类接受未知字段，子类解释它们，避免每加一个字段就改公共模型。

**架构推论：** 「`globals()[类名]` 反射」让服务列表成为单一来源，但**IDE 无法静态追踪**——**约定带来的可发现性代价**。

**而有一处主核明显更强：「装配出的对象关系要能被查询」。** R2R 的 provider 图只存在于内存对象里，**没有 PG 的 `pg_settings.source` 那种「当前配置来自文件/环境变量/ALTER SYSTEM」的溯源视图**——**「谁装配了什么、来自哪里」在主核是可查询的，R2R 不是**。

对 agent 工程最直接的价值有五条。其一，**「装配根集中化」**：agent 的所有外部依赖在一个 factory 里创建。其二，**「override 优先」**：测试与生产用同一装配路径，只换实例。其三，**「跨配置不变量前置」**：相关配置的一致性在启动时校验。其四，**「未知字段归入 extra_fields」**：配置层向前兼容。其五，**「装配关系要可查询」**：agent 的工具/模型来源要能追溯。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `py/core/main/assembly/factory.py` | `R2RProviderFactory` | 十类 provider 的统一工厂 |
| `py/core/main/assembly/factory.py` | `create_providers` | override 优先的装配主入口 |
| `py/core/main/assembly/factory.py` | `create_ingestion_provider` | extra_fields 展开进子类 Config |
| `py/core/main/assembly/builder.py` | `R2RBuilder` | provider → service → router 装配 |
| `py/core/main/assembly/builder.py` | `_create_services` | `globals()` 反射构造六个服务 |

## 参考

- [R2R 源码仓库](https://github.com/SciPhi-AI/R2R)
- [R2R 源码：py/core/main/assembly/factory.py](https://github.com/SciPhi-AI/R2R/blob/main/py/core/main/assembly/factory.py)
- [R2R 源码：py/core/main/assembly/builder.py](https://github.com/SciPhi-AI/R2R/blob/main/py/core/main/assembly/builder.py)
- [PostgreSQL pg_settings 视图](https://www.postgresql.org/docs/current/view-pg-settings.html)

## 与主核 / AI 的关系

R2R 的装配层与主核（多模态数据库内核）在「**配置如何变成运行期对象**」这个问题上同构，但主核的**可观测性**明显更强。

**「工厂翻译配置」在主核里有精确对应：PG 的 GUC（Grand Unified Configuration）系统。** `postgresql.conf` / `ALTER SYSTEM` / 启动参数三种来源汇入 `pg_settings.source`——**「配置来源可查询」**。R2R 的 `create_providers` 用 override 分支决定实例来源，但**没有一份运行时视图记录「这个 embedding provider 来自 override 还是配置」**。

**「两套嵌入维度一致性检查」在主核里对应 `shared_buffers` 等的启动期校验**——**不变量在启动期拒绝，而非运行期崩**。

**「反射构造 service」在主核里对应 PG 的 `fmgr` 函数管理器**——**按名字解析到实现**。PG 有 `pg_proc` 可查，R2R 的 `globals()` 反射没有注册表。

**「extra_fields 展开」在主核里对应 PG 的扩展选项机制（`CREATE EXTENSION ... WITH (...)`）**——**未知参数由具体扩展解释**。

**「装配关系要能查询」在主核里有教科书级对应：`pg_locks` / `pg_stat_activity`**——**「系统里现在有什么对象、谁持有它们」可查**。

对 agent 工程最直接的价值有五条。其一，**「装配根集中化」**：agent 依赖在一个 factory 创建。其二，**「override 优先」**：测试与生产共用路径。其三，**「跨配置不变量前置」**：启动时校验。其四，**「未知字段归入 extra_fields」**：配置向前兼容。其五，**「装配关系要可查询」**：agent 的工具/模型来源要能追溯。
