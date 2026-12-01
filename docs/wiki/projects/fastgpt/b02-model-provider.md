---
project: fastgpt
feature: model-provider
title: 模型目录与 Provider 路由
page_type: feature
schema_version: 1
refs:
  - path: packages/service/core/ai/model/runtime.ts
    symbols: [formatDbModelToRuntimeModel]
  - path: packages/service/core/ai/model/provider/controller.ts
    symbols: [preloadModelProviders, getModelProvider]
---
## 一句话职责

把 Mongo 中的模型文档转成运行时模型，并在系统启动期预加载 provider 元数据、在读取期按 provider 名称路由到图标与能力定义。

## 机制是什么

FastGPT 的模型管理是「目录 + 元数据」双层结构：Mongo 里的 `AIModel` 文档保存模型 ID、供应商 key、价格、上下文长度等持久化字段；provider（如 OpenAI、Azure、通义等）的图标、协议、渠道列表来自插件包，通过 `loadModelProviders()` 在启动期加载并放入 global 缓存。

**关键设计是「持久化状态与元数据状态分离」。** `preloadModelProviders` 的注释只有一行 `// Preload model providers`，实际做三件事：`loadModelProviders()` 返回 `{ modelProviders, aiproxyChannels }`；`formatModelProviders(modelProviders)` 拆成 `ModelProviderListCache` 与 `ModelProviderMapCache`；然后把原始列表、两个缓存、渠道缓存分别写到 `global.ModelProviderRawCache`、`global.ModelProviderListCache`、`global.ModelProviderMapCache`、`global.aiproxyChannelsCache`。读取时 `getModelProvider(provider, language)` 从 `global.ModelProviderMapCache` 查，不做磁盘 IO。

`formatDbModelToRuntimeModel` 是数据库模型到运行时模型的唯一转换点。它的 docstring 揭示了三个边界：「Provider 元数据可能尚未加载或已经失效；团队模型读取必须保留 fallback，系统目录则可以关闭 fallback，让安装目录问题继续暴露给启动流程」「数据库旧价格由共享文档读取函数规范化」「LLM 思考等级统一通过 `getSupportedReasoningEfforts` 在运行期加载边界补齐，不污染导出与持久化文档」。换言之：**fallback 是策略而非默认**——团队模型用 `fallbackProvider: true` 容错，系统目录用关闭 fallback 让错误显性化。

第三个机制是「思考等级的运行期补齐」。对 `ModelTypeEnum.llm`，若 `getSupportedReasoningEfforts(dbDocument)` 返回非空列表，则 `runtimeConfig` 在 `dbDocument.config` 上追加 `reasoningEffort: true` 与 `reasoningEffortList: supportedLevels`；非 LLM 直接保留原 config。这保证导出的模型文档不被运行时能力污染。

## 怎么实现的

`formatDbModelToRuntimeModel(dbModel, options)` 第一步 `formatDbModelToDocumentData(dbModel)` 规范化旧价格等字段；第二步用 IIFE 取 provider：`getModelProvider(dbDocument.provider, options.language ?? 'en')`，catch 到错误时若 `!options.fallbackProvider` 重抛，否则返回 `defaultProvider`。第三步组装 `runtimeConfig`（LLM 且支持思考等级时追加两个字段）。最后用 `AIModelDataSchema.parse({ ...dbDocument, config: runtimeConfig, modelId: String(dbModel._id), provider: provider.id, avatar: provider.avatar })` 生成运行时模型——**Zod Schema 是最终契约**，任何字段不匹配在这里暴露。

`provider/controller.ts` 里 `getModelProviders(language = 'en')` 用 `getModelProviderListFromCache(global.ModelProviderListCache, language)` 按语言取列表；`getModelProviderMetadata()` 直接返回 `{ providers: global.ModelProviderRawCache, aiproxyChannels: global.aiproxyChannelsCache }`——注释强调「Provider 与协议是独立元数据；读取不触发模型目录加载，模板和修复入口不依赖坏目录」。这是「元数据读取不触发重计算」的纪律：即使模型目录损坏，模板与修复入口仍可用。

`loadModelProviders()` 来自 `thirdProvider/fastgptPlugin/model`，说明 provider 定义由插件生态提供，而不是散落在应用代码里。系统启动时 `preloadModelProviders()` 把插件数据物化成 global 缓存；运行期 `getModelProvider` 只是内存查表。若插件未安装或缓存未初始化，`getModelProvider` 抛错，由调用方决定是否 fallback。

## 关键取舍

**源码事实：** `packages/service/core/ai/model/provider/controller.ts`（35 行）`preloadModelProviders`（第 9 行）把 `formatModelProviders` 的结果写入四个 global 缓存；`getModelProviderMetadata` 注释「读取不触发模型目录加载，模板和修复入口不依赖坏目录」。`packages/service/core/ai/model/runtime.ts`（49 行）docstring 明确「团队模型读取必须保留 fallback，系统目录则可以关闭 fallback」；第 24 行 `if (!options.fallbackProvider) throw error; return defaultProvider;`；第 31 行 `getSupportedReasoningEfforts(dbDocument)` 在运行时补齐 `reasoningEffortList`；第 40 行 `AIModelDataSchema.parse(...)` 是最终契约。

**架构推论：** 「global 缓存 + 启动期预加载」让热路径零 IO，代价是多 bundle 场景下需确保 preload 先于读取执行。

**架构推论：** 「fallback 由调用方显式选择」把容错粒度交给业务语义：团队模型可用性优先，系统目录正确性优先。

**架构推论：** 「运行时补齐不落库」让能力列表跟随代码版本变化，不需要数据迁移。

**架构推论：** 「元数据读取不触发目录加载」避免坏目录级联影响修复入口——容错边界划在开始加载之前。

而有一处主核明显更强：**配置来源要可追溯**。`global.ModelProviderMapCache` 的内容来自插件包，运行时无法回答「这个 provider 图标是哪个版本、什么时候加载的」；PG 的 `pg_settings.source` 能区分 `default`/`postgresql.conf`/`ALTER SYSTEM`/`session`，`pg_settings.context` 还能说明生效层级。**「值 + 来源 + 生效层级」三元组是主核更强的配置模型。**

对 agent 工程最直接的价值有五条。其一，**「持久化状态与元数据分离」**：agent 的模型配置与 provider 能力各自演进。其二，**「启动期预加载热缓存」**：运行期零 IO。其三，**「fallback 显式化」**：容错策略由调用场景决定。其四，**「能力运行时补齐」**：新增能力不改持久化结构。其五，**「修复入口不依赖坏数据」**：关键工具路径要在数据损坏时仍可用。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `packages/service/core/ai/model/runtime.ts` | `formatDbModelToRuntimeModel` | 数据库模型→运行时模型（49 行） |
| `packages/service/core/ai/model/provider/controller.ts` | `preloadModelProviders` | 启动期预加载四个 global 缓存 |
| `packages/service/core/ai/model/provider/controller.ts` | `getModelProvider` | 运行期按名称查 provider 元数据 |

## 参考

- [FastGPT 模型运行时转换源码](https://github.com/labring/FastGPT/blob/main/packages/service/core/ai/model/runtime.ts)
- [FastGPT Provider 控制器源码](https://github.com/labring/FastGPT/blob/main/packages/service/core/ai/model/provider/controller.ts)
- [PostgreSQL pg_settings 视图](https://www.postgresql.org/docs/current/view-pg-settings.html)
- [Zod Schema 校验文档](https://zod.dev/)

## 与主核 / AI 的关系

FastGPT 的模型目录与主核（多模态数据库内核）在「**持久化定义与运行时能力如何分层**」这个问题上同构——PG 的 `pg_attribute` 与 `pg_type` 也是「列定义 + 类型能力」两层。

**「模型文档 + provider 元数据」在主核里有精确对应：PG 的 `pg_attribute` + `pg_type`。** 前者存表列的持久化属性，后者存类型的能力（如是否可比较、默认 btree 操作符）；FastGPT 的 `AIModel` 存模型参数，provider 缓存存图标、协议与渠道。

**「global 缓存热路径零 IO」在主核里有对应：PG 的 `relcache` 与 `syscache`。** 两者都把系统目录缓存进进程内存，但 PG 有缓存失效协议（catalog invalidation），FastGPT 的 global 缓存需要显式重载。

**「fallback 由调用方显式选择」在主核里有对照：PG 的 `search_path` 与 `pg_temp`。** 名称解析失败时是否回退到默认 schema 取决于会话配置，与 `fallbackProvider` 的显式策略同构。

**「能力运行时补齐」在主核里有对应：PG 的系统视图在查询期计算。** `pg_index.indisvalid` 不是持久化列，而是从索引状态推导。

**「修复入口不依赖坏数据」在主核里有对照：PG 的单用户模式与 `pg_resetwal`。** 恢复工具不依赖正常的 catalog 加载路径。

而有一处成熟度差距值得警惕：**FastGPT 的 global 缓存没有版本/来源标记，运行时无法回答「provider 元数据是哪次 preload 的」；PG 的 `pg_settings.source` + `pg_settings.context` 能回答「值从哪来、在哪一层生效」**。**「配置三元组（值、来源、层级）」是主核值得坚持的方向。**

对 agent 工程最直接的价值有五条。其一，**「状态与元数据分离」**：模型配置与 provider 能力各自演进。其二，**「启动期预加载」**：热路径零 IO。其三，**「fallback 显式化」**：容错由场景决定。其四，**「能力补齐不落库」**：新增能力不改持久化结构。其五，**「恢复路径独立于损坏数据」**：修复入口要在目录损坏时仍可用。
