---
project: verba
feature: generator
title: 生成器
page_type: feature
schema_version: 1
refs:
  - path: goldenverba/components/generation/OpenAIGenerator.py
    symbols: [OpenAIGenerator]
  - path: goldenverba/components/generation/OllamaGenerator.py
    symbols: [OllamaGenerator]
---
## 一句话职责

把检索到的上下文与问题喂给 LLM 生成回答，九种实现覆盖云端 API 与本地 Ollama，并声明各自的上下文窗口。

## 机制是什么

**Verba 有九个 Generator**：Anthropic / AtlasCloud / Cohere / Gemini / Groq / Novita / Ollama / OpenAI / Upstage。**「多供应商」在生成环节更重要**——**用户可能要求「用本地模型保证隐私」或「用云端模型保证质量」**。

**`OpenAIGenerator` 的关键字段是 `context_window = 10000`**——**「生成器自己知道上下文窗口多大」**。**这让上游能据此裁剪证据**——**「能力参数下发到组件，供编排层使用」**。

**第二个要点是「构造时同样做模型发现与条件配置注入」**——**与 Embedder 一致**。**「组件目录的统一模式」贯穿所有组件**。

## 怎么实现的

**`OpenAIGenerator` 的构造**：

```python
class OpenAIGenerator(Generator):
    """
    OpenAI Generator.
    """
    def __init__(self):
        super().__init__()
        self.name = "OpenAI"
        self.description = "Using OpenAI LLM models to generate answers to queries"
        self.context_window = 10000
```

**`context_window` 是硬编码的常量**——**「生成器声明自己的输入容量」**。**编排层读这个值决定「塞多少证据」**。

**`OllamaGenerator`（107 行）**——**本地模型路径**，**不需要 API key**。**「隐私场景用本地」是 Verba 作为自托管 RAG 的核心卖点**。

**九种实现的统一接口**：**继承 `Generator`，实现 `async generate()`**。**「统一接口 + 多实现」**。

## 关键取舍

**源码事实：** `goldenverba/components/generation/OpenAIGenerator.py`（146 行）定义 `class OpenAIGenerator(Generator)`（docstring「OpenAI Generator」，构造中 `self.name = "OpenAI"` / `self.description = "Using OpenAI LLM models to generate answers to queries"` / `self.context_window = 10000`）；`goldenverba/components/generation/OllamaGenerator.py`（107 行）定义 `OllamaGenerator`；`components/generation/` 下共九种 Generator。

**架构推论：** 「生成器声明 context_window」是**「能力参数化供编排层使用」**。**与 PG 的 `pg_am` 声明能力标志、TE 的能力探测是同一纪律**——**组件把约束暴露出来，让使用方决策**。

**架构推论：** 「context_window 硬编码」是**「简单但会过时」**。**模型升级后窗口变大，常量不跟着变**——**这是明确的局限**。

**架构推论：** 「九种实现统一接口」是**「多后端可插拔」**。**与 Embedder / Reader 一致**——**组件目录模式贯穿全项目**。

**架构推论：** 「本地 Ollama 作为一等实现」是**「隐私是产品需求」**。**自托管 RAG 必须支持本地生成**。

**而有一处主核明显更强：「上下文窗口要能动态查询与校验」。** **Verba 的 `context_window` 是硬编码整数**，**不随模型变化、也不校验实际输入是否超窗**；**PG 的 `pg_settings` 能查当前值并拒绝越界设置**。

对 agent 工程最直接的价值有五条。其一，**「组件声明自己的约束」**：agent 的工具要暴露 token 上限等约束。其二，**「编排层读约束做决策」**：agent 的上下文裁剪要按模型窗口。其三，**「硬编码常量会过时」**：agent 的能力参数要可配置。其四，**「多后端统一接口」**：agent 的模型供应商要可插拔。其五，**「约束要能动态查询与校验」**：agent 的参数要能实时获取并校验。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `goldenverba/components/generation/OpenAIGenerator.py` | `OpenAIGenerator` | OpenAI 生成器（146 行） |
| `goldenverba/components/generation/OpenAIGenerator.py` | `context_window=10000` | 声明上下文窗口 |
| `goldenverba/components/generation/OllamaGenerator.py` | `OllamaGenerator` | 本地生成器（107 行） |
| `goldenverba/components/generation/` | 九种 Generator | Anthropic/Cohere/Gemini/Groq 等 |

## 参考

- [Verba 源码仓库](https://github.com/weaviate/verba)
- [Verba 源码：goldenverba/components/generation/OpenAIGenerator.py](https://github.com/weaviate/verba/blob/main/goldenverba/components/generation/OpenAIGenerator.py)
- [Ollama 文档](https://docs.ollama.com/)
- [PostgreSQL `pg_am` 能力标志](https://www.postgresql.org/docs/current/catalog-pg-am.html)

## 与主核 / AI 的关系

Verba 的生成器与主核（多模态数据库内核）在「**组件要不要把自己的约束暴露给编排层**」这个问题上同构。

**「生成器声明 context_window」在主核里有极其精确的对应：PostgreSQL 的 `pg_am` 能力标志与 `pg_class.reltuples`。** **访问方法声明「支持什么」，表声明「大概多少行」**，**planner 据此决策**——**「组件暴露约束/估算，上层据此规划」**。

**「context_window 硬编码」在主核里有对照**：**PG 的 `random_page_cost` 是默认常量但可配置**——**「常量要有可覆盖路径」**。

**「九种实现统一接口」在主核里有精确对应：PG 的 FDW 与 `TableAmRoutine`**——**多后端可插拔**。

**「本地 Ollama 一等实现」在主核里有精确对应：主核的嵌入式 SDK（`engine/src/sdk/`，只依赖 SQLite）**——**「本地/嵌入式是产品需求，不是二等公民」**。

**「约束要能动态查询与校验」在主核里有教科书级对应：PG 的 `pg_settings`（`current_setting`/`set_config` 与范围校验）**——**Verba 的硬编码常量不随模型变化**。

对 agent 工程最直接的价值有五条。其一，**「组件声明自己的约束」**：agent 的工具要暴露 token 上限等约束。其二，**「编排层读约束做决策」**：agent 的上下文裁剪要按模型窗口。其三，**「常量要有可覆盖路径」**：agent 的能力参数要可配置。其四，**「多后端统一接口」**：agent 的模型供应商要可插拔。其五，**「约束要能动态查询与校验」**：agent 的参数要能实时获取并校验。**
