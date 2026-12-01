---
project: open-webui
feature: tool-search
title: 延迟工具发现
page_type: feature
schema_version: 1
refs:
  - path: backend/open_webui/utils/tool_search.py
    symbols: [apply_tool_search, rank_deferred_tools, select_deferred_tools, search_tools_with_decisions, search_tools_with_embeddings]
---
## 一句话职责

当工具定义太大塞不进模型的 `tools` 数组时，把大工具延迟加载，用 `search_tools` 发现、`call_tool` 批量调用，并提供 bm25 / decisions / embeddings 三种检索引擎。

## 机制是什么

**工具集一大，prompt 就会被 schema 撑爆。** open-webui 的解法是「延迟工具发现」（tool search）：模块 docstring 写明 "large tool schemas are left out of the provider `tools` array. Fixed discovery instructions direct the model to `search_tools`, which returns matching definitions for invocation through `call_tool`. Discovery does not change the provider `tools` array."——**发现机制本身不改变传给模型的工具数组结构**。

**核心流程分两步**：

- `select_deferred_tools(tools_dict, config)` 挑出「schema 序列化后超过 `defer_threshold`、且不匹配 `always_loaded` 通配符、且（默认）不是内置工具」的工具名，排序后返回。**阈值判断用 `len(JSONCodec.dumps(tool.get('spec') or {}))`**——按字节长度而非 token 数，简单但确定。
- `apply_tool_search(...)` 若有延迟工具，就往系统消息里注入一段 `<available_tools>` 指令，并往 `tools_dict` 里注册两个隐藏内置工具 `search_tools` 与 `call_tool`。**它返回要「从 provider tools 数组里省略」的工具名集合**——上游据此把大工具定义从请求里拿掉，模型只能通过搜索拿到定义再调用。

**`<available_tools>` 指令有几条精心设计的规则**："Do not call deferred tools directly."、"Never tell the user a capability is unavailable without searching first."、"Batch independent calls together; wait for results before calling tools that depend on them."——**既约束模型行为，又引导批量调用**。若 `config['list_tools']` 为真，`build_deferred_tools_listing` 会附上一行一个的清单，描述截断到 100 字符、**去掉尖括号**（注释 "Angle brackets are dropped so a description cannot close the manifest early."）——**防注入**。

## 怎么实现的

**`rank_deferred_tools(query, candidates, count, *, request, user)` 是检索引擎分派器**：先 trim query，若 query 恰好是某个工具名就直接返回（精确命中捷径）；`count` 被 clamp 到 `[1, 20]`；然后按 `chat.tool_search.engine` 配置分三路——`bm25`、`decisions`、`embeddings`，未知引擎抛 `ToolSearchError`。

**bm25 路径 `search_deferred_tools`** 用 tokenize + 文档文本做本地打分（第 252 行起），不依赖外部服务。

**decisions 路径 `search_tools_with_decisions`** 走外部 Decisions API：从 Config 读 `api_base_url` / `api_key` / `model` / `threshold` / `prompt`，校验 threshold 必须是 `[0,1]` 内的有限数；按 `DECISIONS_BATCH_SIZE = 400` 分批，每批 `build_decisions_payload` 后 `post_decisions`，整段包在 `asyncio.timeout(30)` 里；超时抛 "Decisions API search timed out."，网络/解析错误抛 "Decisions API returned an invalid response or could not be reached."；最后按分数降序、过滤低于 threshold 的，取前 count 个。**失败全部转成 `ToolSearchError`，不让底层异常泄漏**。

**embeddings 路径 `search_tools_with_embeddings`** 复用应用的 `EMBEDDING_FUNCTION`：从 `request.app.state` 取，缺失就抛 "Embedding search requires a configured embedding model and user context."。它有一个 **LRU 缓存 `tool_search_embedding_cache`**：key 是 `(user.id, content_prefix, sha256(text))`，命中则 `move_to_end`，未命中则批量嵌入后写入，`while len(cache) > EMBEDDING_CACHE_SIZE (2048): cache.popitem(last=False)` 淘汰最旧。**缓存绑定 `embedding_function` 对象引用**——换模型时 `cache_state['function'] is not embedding_function` 成立，整个缓存重建。用 `validate_embedding_vectors` 检查 shape 与 finite，再用 `cosine_similarity` 打分排序。

**`apply_tool_search` 有一个前置守卫**：`config = not names.intersection({SEARCH_TOOL_NAME, CALL_TOOL_NAME}) and await get_tool_search_config()`——若工具集里已经有 `search_tools` 或 `call_tool` 同名工具，就完全不启用延迟发现，避免覆盖。**`call_tool` 的 spec 明确写着 "Calls keep individual approvals and results; execution is not atomic."**——把「批量不等于原子」的语义写进工具定义。

## 关键取舍

**源码事实：** `backend/open_webui/utils/tool_search.py`（504 行）模块 docstring 写明 "Discovery does not change the provider `tools` array."；`select_deferred_tools`（第 60 行）用 `len(JSONCodec.dumps(...)) > config['defer_threshold']` 判断；`build_deferred_tools_listing`（第 72 行）注释 "Angle brackets are dropped so a description cannot close the manifest early."，`LISTING_DESCRIPTION_MAX_CHARS = 100`；`apply_tool_search`（第 85 行）注入 `<available_tools>` 指令并注册两个 `hidden: True` 内置工具，`call_tool` spec 写 "execution is not atomic"；`rank_deferred_tools`（第 483 行）clamp count 到 `[1, MAX_SEARCH_COUNT=20]`，按 engine 分三路；`search_tools_with_embeddings`（第 435 行）用 `OrderedDict` LRU 缓存，`EMBEDDING_CACHE_SIZE = 2048`，key 含 `sha256(text)`；`search_tools_with_decisions`（第 385 行）`DECISIONS_BATCH_SIZE = 400`、`asyncio.timeout(30)`。

**架构推论：** 「延迟加载不改动 provider tools 结构」让发现机制对模型透明——**模型只看到两个固定的入口工具**，而不是每次动态变化的大数组。

**架构推论：** 「清单去尖括号 + 描述截断」把工具描述当作不可信文本处理——**防止描述内容提前闭合 XML 式清单**。

**架构推论：** 「嵌入缓存绑定函数对象引用」让换模型自动失效缓存——**避免用旧模型的向量混进新模型的搜索**。

**架构推论：** 「批量调用非原子」在 spec 里明说——**不欺骗模型关于执行语义的预期**。

**而有一处主核明显更强：「索引选择的可观测性」。** 主核的 `EXPLAIN ANALYZE` 能显示用了哪个索引、扫描多少行、耗时多少；open-webui 的三种检索引擎切换与延迟工具的筛选阈值只在配置里，**没有「这次请求为什么延迟了这些工具、搜索用了哪个引擎、命中分数多少」的运行时视图**。

对 agent 工程最直接的价值有五条。其一，**「大工具集要延迟发现」**：agent 的工具 schema 不能无限塞进上下文。其二，**「把工具描述当不可信文本」**：agent 的动态清单要防注入。其三，**「缓存绑定模型身份」**：agent 的向量缓存换模型要失效。其四，**「批量语义要如实说明」**：agent 不能让模型误以为批量是原子的。其五，**「检索决策要可观测」**：agent 工具发现的为什么与分数要能查。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `backend/open_webui/utils/tool_search.py` | `apply_tool_search` | 注入发现指令并注册 `search_tools`/`call_tool` |
| `backend/open_webui/utils/tool_search.py` | `select_deferred_tools` | 按 schema 字节阈值挑延迟工具 |
| `backend/open_webui/utils/tool_search.py` | `build_deferred_tools_listing` | 工具清单（去尖括号 + 描述截断） |
| `backend/open_webui/utils/tool_search.py` | `rank_deferred_tools` | bm25/decisions/embeddings 引擎分派 |
| `backend/open_webui/utils/tool_search.py` | `search_tools_with_decisions` | Decisions API 批量打分（400/批） |
| `backend/open_webui/utils/tool_search.py` | `search_tools_with_embeddings` | 向量检索 + LRU 缓存（2048） |

## 参考

- [open-webui 源码仓库](https://github.com/open-webui/open-webui)
- [open-webui 工具搜索源码：backend/open_webui/utils/tool_search.py](https://github.com/open-webui/open-webui/blob/main/backend/open_webui/utils/tool_search.py)
- [BM25 算法介绍](https://en.wikipedia.org/wiki/Okapi_BM25)
- [PostgreSQL EXPLAIN 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

open-webui 的延迟工具发现与多模态数据库内核在「**如何在候选集合很大时只加载需要的部分**」这个问题上同构——而 PG 的 TOAST、索引选择性与 `EXPLAIN` 是经典答案。

**「大 schema 延迟加载」在主核里对应 TOAST。** PG 把大字段移到 TOAST 表只在需要时读取，避免主表膨胀；open-webui 把大工具定义从 `tools` 数组移除只在搜索到时返回——**「大对象按需加载」是共同纪律**。

**「清单去尖括号防注入」在主核里对应参数化查询。** PG 用参数绑定防止输入改变 SQL 结构，open-webui 去掉尖括号防止描述改变清单结构——**「不可信文本不能改变容器结构」**。

**「LRU 缓存绑定模型身份」在主核里对应 plan cache 失效。** PG 在 schema 变化后会使计划缓存失效，open-webui 在嵌入函数更换后重建缓存——**「缓存要绑定其依赖的身份」**。

**「批量非原子」在主核里对应 `COPY` 与多语句事务的区别。** 主核明确区分批量导入与事务原子性，open-webui 在工具 spec 里明说批量调用不原子——**「执行语义要如实告知调用方」**。

**「检索决策可观测」在主核里有教科书级对应：`EXPLAIN ANALYZE`。** 主核能展示索引选择与估算/实际行数，open-webui 的工具发现只留配置阈值——**「为什么延迟了这些工具、用了什么引擎、分数多少要能查」是 agent 工程要补的一课**。

对 agent 工程最直接的价值有五条。其一，**「大工具集要延迟发现」**：agent 的工具 schema 不能无限塞进上下文。其二，**「把工具描述当不可信文本」**：agent 的动态清单要防注入。其三，**「缓存绑定模型身份」**：agent 的向量缓存换模型要失效。其四，**「批量语义要如实说明」**：agent 不能让模型误以为批量是原子的。其五，**「检索决策要可观测」**：agent 工具发现的为什么与分数要能查。
