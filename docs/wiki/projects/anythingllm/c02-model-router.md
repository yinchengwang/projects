---
project: anythingllm
feature: model-router
title: 粘性模型路由
page_type: feature
schema_version: 1
refs:
  - path: server/utils/router/index.js
    symbols: [ModelRouterService, resolveRouterForWorkspace, getStickyRoute, setStickyRoute, getCachedLLMResult, setCachedLLMResult, shouldNotify, invalidateRouter, DEFAULT_STICKY_MS, LLM_NO_MATCH_COOLDOWN_MS, routeCacheKey]
---
## 一句话职责

按用户配置的规则把每条消息路由到不同模型，并用双层缓存让同一话题的后续消息保持在同一模型上。

## 机制是什么

`ModelRouterService`（696 行文件）是单例服务，解决「不同问题用不同模型」的需求。它的 docstring 用 20 行解释了两层缓存：

1. **LLM 分类缓存**：避免每条消息都调用 LLM 做分类，缓存在整个粘性窗口内有效；
2. **粘性路由**：规则命中后模型「粘住」，后续不匹配任何规则的消息继续用同一模型，而不是弹回 fallback。

TTL 策略有三档：`DEFAULT_STICKY_MS = 300_000`（5 分钟，命中与粘性路由共用）、`LLM_NO_MATCH_COOLDOWN_MS = 30_000`（「无匹配」结果只缓存 30 秒，话题变了能快速重评）、`REGEX_INPUT_CAP = 10_000`。docstring 明说这是「purely time based caching, not classified by some other model or service simply because it is straightforward and easy to implement without introducing additional complexity and overhead on lower-end devices」——**刻意选择简单方案**。

## 怎么实现的

`resolveRouterForWorkspace(workspace)` 用 `while (true)` 循环处理竞态：`cacheKey = 'router:${workspace.router_id}'`，`state = { config: ModelRouter.getWithRules(...), stickyRoutes: new Map(), llmCache: new Map() }`。若 `state.config` 查询失败，删除缓存项让下次重试；注释解释「A rule edit may have invalidated this lookup while it was in flight」——配置编辑可能让在途查询失效，所以要检查 `this.routerCache.get(cacheKey) !== state` 并 `continue` 重来。

`routeCacheKey(userId, workspaceSlug, threadSlug)` 生成 `0:workspace:default` 形式的 key（用户/工作区/线程三元组），决定「谁和谁共享粘性路由」。

`getStickyRoute(state, key, stickyMs)` 检查 `Date.now() - entry.stickyAt`，超时删除；**命中时刷新 `entry.stickyAt = Date.now()`**（原注释「Refresh TTL on access so follow-up messages keep the route 'hot'」）。`setStickyRoute` 只记录非 fallback 的命中。

`getCachedLLMResult` 对 `entry.result` 为 null（no match）用 30 秒 TTL，非 null 用完整 5 分钟 TTL。`evaluateLLMRules` 先查缓存，未命中才调 `classifyWithLLM`，然后 `setCachedLLMResult(state, cacheKey, matched || null)`。

`shouldNotify(key, route)` 去重通知：同一模型不通知；首次消息若走 fallback 只记录不通知（注释「this is just the default」）；模型变化才通知。这让前端只在「模型真的变了」时提示用户。

`invalidateRouter(routerId)` 在规则编辑后清空 routerCache 与两级决策缓存；`resetForWorkspace(workspace, user, thread)` 按上下文 key 重置。`gatherRoutingContext` 一次性取回历史、system prompt、固定文档、解析文件并用 `TokenManager` 计算 token 数，注释强调消息数用 DB 真实计数 `+1`（「so '>=3' fires on the user's 3rd message, not the 4th」）。

## 关键取舍

**源码事实：** `server/utils/router/index.js` 的 `ModelRouterService` docstring 原文「This is purely time based caching... straightforward and easy to implement without introducing additional complexity and overhead on lower-end devices」；`DEFAULT_STICKY_MS = 300_000`、`LLM_NO_MATCH_COOLDOWN_MS = 30_000`、`REGEX_INPUT_CAP = 10_000`；`resolveRouterForWorkspace` 注释「A rule edit may have invalidated this lookup while it was in flight」；`getStickyRoute` 命中时「Refresh TTL on access so follow-up messages keep the route 'hot'」；`gatherRoutingContext` 注释「+1 to include the current in-flight message so '>=3' fires on the user's 3rd message, not the 4th」；`shouldNotify` 注释「First message uses fallback (just the default behavior)... don't notify」。

**架构推论：** 「双层缓存 + 粘性」把 LLM 分类成本摊薄到整个话题，代价是话题切换后 30 秒内可能仍用旧模型。

**架构推论：** 「时间式缓存」是刻意简单化，避免引入语义分类的复杂度与低端设备开销——可维护性与精度折中。

**架构推论：** 「配置编辑失效在途查询」用 `while (true)` + 状态对象身份比较处理并发，是对缓存竞态的朴素但有效的防御。

**架构推论：** 「消息数用真实 DB 计数 +1」让规则条件符合用户直觉，体现边界条件的仔细处理。

**而有一处主核明显更强：「缓存状态要能查询」。** 这里的 stickyRoutes/llmCache 只存在于进程内存，重启即失，没有 `pg_stat_activity` / `pg_settings.source` 那样的状态视图——**「当前路由是什么、为什么、缓存何时过期」不可外部观测**。

对 agent 工程最直接的价值有五条。其一，**「双层缓存摊薄分类成本」**：agent 的意图识别要缓存。其二，**「粘性路由保会话一致」**：agent 同一任务不来回切模型。其三，**「失败/no-match 用短 TTL」**：agent 要快速响应变化。其四，**「配置变更失效缓存」**：agent 的规则更新要生效。其五，**「缓存状态可查询」**：agent 的路由决策要可审计。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/utils/router/index.js` | `ModelRouterService` | 单例路由服务（696 行文件） |
| `server/utils/router/index.js` | `resolveRouterForWorkspace` | 加载配置与缓存状态 |
| `server/utils/router/index.js` | `getStickyRoute` / `setStickyRoute` | 粘性路由 TTL |
| `server/utils/router/index.js` | `getCachedLLMResult` / `setCachedLLMResult` | LLM 分类缓存 |
| `server/utils/router/index.js` | `shouldNotify` / `invalidateRouter` / `routeCacheKey` | 通知去重、失效、上下文 key |

## 参考

- [AnythingLLM 源码仓库](https://github.com/Mintplex-Labs/anything-llm)
- [模型路由服务源码](https://github.com/Mintplex-Labs/anything-llm/blob/master/server/utils/router/index.js)
- [PostgreSQL pg_settings 文档](https://www.postgresql.org/docs/current/view-pg-settings.html)
- [缓存粘性路由模式](https://learn.microsoft.com/azure/architecture/patterns/routing)

## 与主核 / AI 的关系

`ModelRouterService` 与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）在「**决策状态如何缓存、失效、并对外可解释**」这个问题上同构。

**「双层缓存」对应 PG 的 plan cache 与 relcache。** PG 缓存执行计划与关系元数据以避免重复解析；这里缓存 LLM 分类与粘性路由以避免重复调用模型，都是**「昂贵决策的复用」**。

**「粘性路由 TTL 刷新」对应 `RELATION` 缓存的引用计数。** 访问即刷新 TTL，让热点保持；PG 用引用计数保持对象常驻——思路一致，粒度不同。

**「no-match 短 TTL」对应 `EXPLAIN` 的 generic plan 与 custom plan 切换。** PG 会在计划缓存失效后重新评估；这里 30 秒后重评 LLM 分类，避免误判固化。

**「配置编辑失效在途查询」对应 PG 的 cache invalidation 消息（SI/relcache inval）。** PG 有共享失效消息队列保证所有后端同步；这里用 `while (true)` + 状态身份比较处理单进程竞态——**同构但缺跨进程能力**。

**「缓存状态不可查询」是差距。** PG 的 `pg_prepared_statements`、`pg_settings.source` 能看到缓存与配置来源；这里的 Map 只在内存里，重启丢失且无法外部查询。

对 agent 工程的价值：其一，**「分类结果缓存」**：agent 意图识别要缓存。其二，**「粘性保一致」**：同任务不切模型。其三，**「no-match 短 TTL」**：快速响应变化。其四，**「配置变更失效」**：规则更新要生效。其五，**「决策可审计」**：缓存状态要能查询。
