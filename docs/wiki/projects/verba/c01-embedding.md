---
project: verba
feature: embedding
title: 嵌入器
page_type: feature
schema_version: 1
refs:
  - path: goldenverba/components/embedding/OpenAIEmbedder.py
    symbols: [OpenAIEmbedder]
  - path: goldenverba/components/embedding/WeaviateEmbedder.py
    symbols: [WeaviateEmbedder]
---
## 一句话职责

把文档与查询转成向量，八种实现覆盖各家 API 与本地/Weaviate 内置模型，配置在构造时动态发现。

## 机制是什么

**Verba 有八个 Embedder**：OpenAI / Cohere / Google / Ollama / SentenceTransformers / Upstage / VoyageAI / Weaviate。**「多供应商」是 RAG 应用的现实**——**用户按环境（有没有 API key）选**。

**`OpenAIEmbedder.__init__` 的两个细节值得注意**：

1. **API key 有优先级**：**`OPENAI_EMBED_API_KEY` 优先于 `OPENAI_API_KEY`**——**「嵌入可以用单独的 key」**；
2. **构造时拉取可用模型列表**：**`models = self.get_models(api_key, base_url)`**，**填进 `Model` dropdown 的 `values`**——**「配置选项是动态发现的，不是硬编码」**。

**第二个要点是「配置的条件注入」**——**只有当环境变量没设 key / URL 时，才把 `API Key` / `URL` 加进 config 让用户填**。**「环境里有的就不要用户再填」**。

## 怎么实现的

**`OpenAIEmbedder` 的构造逻辑**：

```python
api_key = get_token("OPENAI_EMBED_API_KEY")
api_key = api_key if api_key else get_token("OPENAI_API_KEY")
base_url = os.getenv("OPENAI_EMBED_BASE_URL")
base_url = base_url if base_url else os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
models = self.get_models(api_key, base_url)
default_model = os.getenv("OPENAI_EMBED_MODEL", "text-embedding-3-small")
self.config = {"Model": InputConfig(type="dropdown", value=default_model, values=models)}
if api_key is None:
    self.config["API Key"] = InputConfig(type="password", ...)
if os.getenv("OPENAI_EMBED_BASE_URL") is None and os.getenv("OPENAI_BASE_URL") is None:
    self.config["URL"] = InputConfig(...)
```

**四个关键点**：**key 优先级链、URL 优先级链、动态模型列表、条件配置注入**。**「配置系统感知运行环境」**。

**`WeaviateEmbedder`（74 行）**——**用 Weaviate 内置的向量化模块**，**不需要外部 API**。**「存储层自带嵌入能力」**。

## 关键取舍

**源码事实：** `goldenverba/components/embedding/OpenAIEmbedder.py`（153 行）定义 `class OpenAIEmbedder(Embedding)`（docstring「OpenAIEmbedder for Verba」；构造中 `api_key = get_token("OPENAI_EMBED_API_KEY")` 回退 `OPENAI_API_KEY`，`base_url` 回退链到 `https://api.openai.com/v1`，`models = self.get_models(api_key, base_url)`，默认模型 `text-embedding-3-small`，仅当 key/url 未在环境设置时才把 `API Key` / `URL` 加进 config）；`goldenverba/components/embedding/WeaviateEmbedder.py`（74 行）定义 `WeaviateEmbedder`。

**架构推论：** 「配置选项动态发现」是**「配置表单要反映真实可用项」**。**比硬编码模型列表更不易过时**。

**架构推论：** 「key/url 优先级链」是**「专项配置覆盖通用配置」**。**嵌入专用 key 覆盖通用 key**。

**架构推论：** 「环境有的就不让用户填」是**「减少重复输入」**。**配置系统感知环境**。

**架构推论：** 「存储层自带嵌入（WeaviateEmbedder）」是**「能力可以下沉到存储层」**。**与主核的「向量索引在主核内而非外部服务」是同一思路**。

**而有一处主核明显更强：「模型配置要有来源标注」。** **PG 的 `pg_settings.source` 能查「这个值来自环境还是配置」**；**Verba 把值合并进 config 后丢失了来源**。

对 agent 工程最直接的价值有五条。其一，**「配置选项动态发现」**：agent 的模型列表要实时拉取。其二，**「专项覆盖通用」**：agent 的配置优先级要明确。其三，**「环境有的不重复填」**：agent 的配置要感知环境。其四，**「能力可下沉到存储层」**：agent 的向量化可内置。其五，**「配置来源要标注」**：agent 的值要能追溯来源。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `goldenverba/components/embedding/OpenAIEmbedder.py` | `OpenAIEmbedder` | OpenAI 嵌入器（153 行） |
| `goldenverba/components/embedding/OpenAIEmbedder.py` | key/url 优先级链 | 专项 key 覆盖通用 key |
| `goldenverba/components/embedding/OpenAIEmbedder.py` | `get_models` | 构造时动态发现模型 |
| `goldenverba/components/embedding/OpenAIEmbedder.py` | 条件配置注入 | 环境有的不重复填 |
| `goldenverba/components/embedding/WeaviateEmbedder.py` | `WeaviateEmbedder` | 存储层内置嵌入（74 行） |
| `goldenverba/components/embedding/` | 八种 Embedder | OpenAI/Cohere/Google/Ollama 等 |

## 参考

- [Verba 源码仓库](https://github.com/weaviate/verba)
- [Verba 源码：goldenverba/components/embedding/OpenAIEmbedder.py](https://github.com/weaviate/verba/blob/main/goldenverba/components/embedding/OpenAIEmbedder.py)
- [OpenAI Embeddings API 文档](https://platform.openai.com/docs/guides/embeddings)
- [PostgreSQL `pg_settings.source` 文档](https://www.postgresql.org/docs/current/view-pg-settings.html)

## 与主核 / AI 的关系

Verba 的嵌入器与主核（多模态数据库内核）在「**多供应商能力怎么统一抽象、配置怎么感知环境**」这个问题上同构。

**「八种 Embedder 统一接口」在主核里有极其精确的对应：PostgreSQL 的 FDW（外部数据包装器）。** **postgres_fdw / file_fdw / mysql_fdw 各自实现同一套回调**，**核心不关心数据来自哪里**——**「多后端统一接口」**。

**「配置选项动态发现（get_models）」在主核里有精确对应：PG 的 `pg_available_extensions` 与 `pg_settings` 的枚举值**——**「可选项从真实环境获取，不硬编码」**。

**「专项 key 覆盖通用 key」在主核里有精确对应：PG 的参数优先级（命令行 > `postgresql.auto.conf` > `postgresql.conf` > 默认）**——**「更具体的来源覆盖更通用的」**。

**「环境有的不重复填」在主核里有精确对应：PG 的 `PGOPTIONS` 环境变量与 `ALTER ROLE SET`**——**「配置来源多样，取最合适的」**。

**「配置来源要标注」在主核里有教科书级对应：PG 的 `pg_settings.source` / `sourcefile` / `sourceline`**——**Verba 合并进 config 后丢失来源**。

对 agent 工程最直接的价值有五条。其一，**「配置选项动态发现」**：agent 的模型列表要实时拉取。其二，**「专项覆盖通用」**：agent 的配置优先级要明确。其三，**「环境有的不重复填」**：agent 的配置要感知环境。其四，**「多后端统一接口」**：agent 的供应商适配用统一协议。其五，**「配置来源要标注」**：agent 的值要能追溯来源。**
