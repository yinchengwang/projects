---
project: open-webui
feature: model-registry
title: 模型注册表聚合
page_type: feature
schema_version: 1
refs:
  - path: backend/open_webui/utils/models.py
    symbols: [get_all_models, get_all_base_models, check_model_access, get_filtered_models, publish_model_availability_events]
---
## 一句话职责

把 Ollama、OpenAI 兼容端点、函数模型与数据库里的自定义模型聚合成一份统一目录，再按用户权限过滤后喂给前端与补全路由。

## 机制是什么

**open-webui 面对的现实是：模型来源不止一个。** 有本地 Ollama 拉起的模型、有远程 OpenAI 兼容 API 列出的模型、有以 Python 函数形式注册的 pipeline 模型，还有用户在 UI 里保存的自定义模型（preset）。**`get_all_models()` 就是把这些来源归并成一个视图的中枢**。

整个过程分四段：

- **取基础模型**：`get_all_base_models()` 并发跑三件事——`fetch_openai_models`、`fetch_ollama_models`、`get_function_models`，用 `asyncio.gather` 聚合。两个供应商的开关取自 `Config.get_many('openai.enable', 'ollama.enable')`，关闭的那个用 `asyncio.sleep(0, result=[])` 占位，**保持 gather 的返回结构稳定**。
- **缓存层**：`get_all_models` 先看 `models.base_models_cache` 配置与 `refresh` 参数；命中 Redis 的 `BASE_MODELS_CACHE_KEY` 就用缓存，否则回源并把结果写回。缓存写的是「基础模型」，自定义模型与 router 模型不进这个缓存——**因为后者依赖用户与配置，属于易变层**。
- **叠加层**：在基础模型的深拷贝上依次叠加 router 模型（`heal_router_models` 先修复旧配置）、数据库自定义模型（覆盖同名基础模型，或追加 preset）、全局默认元数据与参数。
- **权限层**：`get_filtered_models` 按用户角色与 `AccessGrants` 过滤，`check_model_access` 在真正调用某个模型时做单点校验。

**独有机制是「模型可用性事件」**：`publish_model_availability_events` 拿本次基础模型 ID 集合和 `request.app.state.BASE_MODELS_SNAPSHOT` 做差集，新增的发 `MODEL_AVAILABLE`，消失的发 `MODEL_UNAVAILABLE`。**首次加载（previous 为 None）不发事件**——避免启动风暴。

## 怎么实现的

**缓存与回源 bounces 的机制很细**：`get_all_models` 若带 `refresh=True`，会清掉 `openai.get_all_models.cache` 与 `ollama.get_all_models.cache`、删 Redis 键、把 `app.state.BASE_MODELS` 置空；若命中 Redis 缓存则会清掉两个供应商的函数级缓存（因为缓存已包含最新结果）；若只命中进程内 `app.state.BASE_MODELS` 则直接用。**三种缓存层级（供应商函数缓存 → 进程内 → Redis）各有失效路径**。

**归并自定义模型时有一个 O(1) 查找优化**：代码注释写着 "Single O(1) lookup: Ollama base names first, then exact IDs (exact wins.)"——先按 `owned_by == 'ollama'` 把 `id.split(':')[0]` 作为别名写入 `base_model_lookup`，再用完整 ID 覆盖，**这样 `llama3:latest` 的自定义模型既能按短名 `llama3` 找到基础模型，精确 ID 又优先**。

**覆盖分支有一个 router 特判**：若被覆盖的是 router 模型，`router_meta = model['info']['meta'] if model.get('router') else None`，随后 `model['info']['meta'].update(router_meta)`——注释解释 "Router settings own name, details and routes; the row adds access, visibility and the rest"。**即路由配置与模型记录各管一部分字段，合并时路由设置优先**。

**函数模型批量预取是显式优化**：先把所有模型需要的 `action_ids` / `filter_ids` 收集进 `all_function_ids` 一次查完，注释写着 "Batch-prefetch all needed function records to avoid N+1 queries"；再逐个 `get_function_module_from_cache` 预热，"Warm each installed function once, avoiding per-model freshness checks and errors for missing functions"。最后 `get_action_priority` 也用 `action_priorities` 字典记忆化。**三处 anti-N+1 优化连在一起，说明这份目录会被高频调用**。

**`filter_ids.sort()` 有一段关键注释**："Set order varies per process, and an unstable order defeats the RedisDict content signature."——排序不只是美观，而是**为了让 `RedisDict` 的内容签名稳定**，否则每个进程看到不同顺序会误判缓存变更。同理，写回 `RedisDict` 前会把 Ollama 的 `expires_at` 弹出，注释："Keep the moving expiry in the API response, outside the registry signature"。**这是「把易变字段排除在内容签名之外」的工程技巧**。

**权限过滤 `get_filtered_models` 先收集有 `id` 的 `info`，再一次性调 `AccessGrants.get_accessible_resource_ids`**，注释 "Batch-fetch accessible resource IDs in a single query instead of N has_access calls"；admin 且开启 `BYPASS_ADMIN_ACCESS_CONTROL` 时直接返回全部，普通 admin 也能看到「未配置访问控制的模型」（注释："No DB entry means no access control configured yet; only admins can see unconfigured models."）。

## 关键取舍

**源码事实：** `backend/open_webui/utils/models.py`（601 行）中，`get_all_models`（第 119 行）有三级缓存与 `refresh` 清理路径；`base_model_lookup` 注释写明 "Ollama base names first, then exact IDs (exact wins.)"；第 350 行注释 "Batch-prefetch all needed function records to avoid N+1 queries"；第 435 行注释 "Set order varies per process, and an unstable order defeats the RedisDict content signature."；第 486 行注释 "Keep the moving expiry in the API response, outside the registry signature."；`publish_model_availability_events`（第 92 行）用集合差集发 `MODEL_AVAILABLE` / `MODEL_UNAVAILABLE`，首次快照为 None 时直接返回。

**架构推论：** 「基础模型缓存、叠加层不缓存」把稳定数据与易变数据分开——**缓存边界画在数据生命周期上**，而不是简单缓存最终响应。

**架构推论：** 「内容签名要稳定且排除易变字段」说明缓存一致性依赖确定性序列化——**不稳定排序会制造假变更**。

**架构推论：** 「三处 anti-N+1」把目录构建当成热路径优化——**模型数量 × 用户数的乘积不能变成数据库往返次数**。

**架构推论：** 「可用性事件用差集 + 首帧静默」把「模型上线/下线」变成可订阅的系统事件——**启动时不刷屏**。

**而有一处主核明显更强：「目录状态的可查询性」。** 主核有 `pg_class`、`pg_index`、`pg_settings.source` 等系统目录，能回答「现在有哪些对象、状态如何、配置从哪来」；open-webui 的模型目录只在 `app.state.MODELS`（进程内或 RedisDict）里，**没有 SQL 可查的「模型当前状态」视图**，可用性事件也是一次性通知而非持久状态。

对 agent 工程最直接的价值有五条。其一，**「缓存边界画在数据生命周期上」**：agent 的注册表要区分稳定层与易变层。其二，**「内容签名要确定」**：agent 的缓存键不能被集合顺序扰动。其三，**「把易变字段排除在签名外」**：agent 的缓存要剔除时间戳类字段。其四，**「批量预取 anti-N+1」**：agent 的目录查询不能随实体数线性放数据库往返。其五，**「可用性变化要可订阅且首帧静默」**：agent 的工具/模型上下线要能被感知。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `backend/open_webui/utils/models.py` | `get_all_models` | 模型目录聚合中枢（缓存 + 叠加 + 权限） |
| `backend/open_webui/utils/models.py` | `get_all_base_models` | 并发取 Ollama/OpenAI/函数模型 |
| `backend/open_webui/utils/models.py` | `BASE_MODELS_CACHE_KEY` | Redis 基础模型缓存键 |
| `backend/open_webui/utils/models.py` | `publish_model_availability_events` | 上下线差集事件 |
| `backend/open_webui/utils/models.py` | `check_model_access` | 单模型访问校验（含基模型链） |
| `backend/open_webui/utils/models.py` | `get_filtered_models` | 批量权限过滤 |

## 参考

- [open-webui 源码仓库](https://github.com/open-webui/open-webui)
- [open-webui 模型工具源码：backend/open_webui/utils/models.py](https://github.com/open-webui/open-webui/blob/main/backend/open_webui/utils/models.py)
- [FastAPI 依赖注入文档](https://fastapi.tiangolo.com/tutorial/dependencies/)
- [Redis 缓存模式](https://redis.io/docs/latest/develop/use-cases/cache/)

## 与主核 / AI 的关系

open-webui 的模型注册表与多模态数据库内核在「**如何把多个异构来源的数据合成一个稳定、可缓存、可过滤的目录**」这个问题上同构——而 PG 的系统目录与 `pg_settings` 是经典答案。

**「基础模型缓存 + 叠加层不缓存」在主核里对应 `pg_catalog` 与 `pg_settings.source`。** PG 的系统目录是稳定结构，运行时参数按来源分层（默认值、配置文件、ALTER SYSTEM、会话 SET）；open-webui 把供应商模型缓存进 Redis，把用户/配置相关的叠加层每次重算——**「稳定层缓存、易变层实时计算」是共同纪律**。

**「Ollama 短名优先、精确 ID 覆盖」在主核里对应 `search_path` 的解析顺序。** PG 按 search_path 依次找对象，先命中先用；open-webui 先写短名别名再写精确 ID——**「解析顺序即优先级」**。

**「内容签名排除 expires_at」在主核里对应 `EXPLAIN ANALYZE` 的真实执行统计 vs 计划模板。** 主核把「会变的执行数据」与「稳定的计划结构」分开；open-webui 把「会变的过期时间」排除在缓存签名外——**「签名只包含决定身份的字段」**。

**「批量 accessible_resource_ids」在主核里对应一次 `WHERE id = ANY($1)` 而非循环单查。** 两者都把 N 次往返压成一次。

**「目录状态可查询性」在主核里有教科书级对应：`SELECT * FROM pg_class` / `pg_index.indisvalid`。** 主核能查对象是否存在、索引是否有效，open-webui 的模型目录只活在进程状态里——**「目录要能被查询而不只是被遍历」是 agent 工程要补的一课**。

对 agent 工程最直接的价值有五条。其一，**「缓存边界画在数据生命周期上」**：agent 的注册表要区分稳定层与易变层。其二，**「内容签名要确定」**：agent 的缓存键不能被集合顺序扰动。其三，**「把易变字段排除在签名外」**：agent 的缓存要剔除时间戳类字段。其四，**「批量预取 anti-N+1」**：agent 的目录查询不能随实体数线性放数据库往返。其五，**「可用性变化要可订阅且首帧静默」**：agent 的工具/模型上下线要能被感知。
