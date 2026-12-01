---
project: ag2
feature: model-client-protocol
title: ModelConfig 与 LLMClient 双协议
page_type: feature
schema_version: 1
refs:
  - path: ag2/config/config.py
    symbols: [ModelConfig, ModelProvider, create, create_files_client]
  - path: ag2/config/client.py
    symbols: [LLMClient]
---
## 一句话职责

用两个结构化协议把「模型配置」与「模型调用」彻底分开：`ModelConfig` 描述用哪个供应商、哪个模型、如何复制与如何生产客户端，`LLMClient` 只需是一个可 await 的异步可调用对象。

## 机制是什么

**先说一处与经典 AutoGen 的差别：本仓没有 `OpenAIWrapper`，也没有 LiteLLM 抽象。** 我在 `ag2/` 包的 504 个 py 文件里全量搜索 `litellm` / `LiteLLM`，命中 0 次；真实的模型抽象是 `ag2/config/` 下的**按供应商分目录的客户端**——`openai/`、`anthropic/`、`bedrock/`、`gemini/`、`mistral/`、`ollama/`、`dashscope/`、`xai/`、`zai/`、`typesafe/` 十个目录，每个目录固定三件套：`config.py`（`ModelConfig` 实现）、`{provider}_client.py`（`LLMClient` 实现）、`mappers.py`（纯函数映射）。仓库 `AGENTS.md` 把这套约定写成明文规范。

**`ModelConfig` 是 `Protocol`，不是基类。** `ag2/config/config.py` 的 `class ModelConfig(Protocol)` 声明四个成员：`provider`（返回 `ModelProvider` 枚举）、`model`（返回 `str | None`）、`copy()`、`create()`；外加一个带默认实现的 `create_files_client()`。**`Protocol` 意味着实现类无需继承也能满足契约**——`AnthropicConfig`、`OpenAIConfig` 都是 `@dataclass(slots=True)` 的独立类。

**`model` 可以是 `None`，理由写在 docstring 里**："The model this config asks for, or ``None`` when the backend picks its own. An ACP agent with no ``model`` set runs on the agent's default, which the config cannot name. A config that has no notion of a model at all raises ``NotImplementedError`` instead."**「我不知道模型是谁」与「我没有模型概念」是两种不同状态，分别用 `None` 与 `NotImplementedError` 表达。**

**`create_files_client` 的默认实现是有意为之的。** 注释解释："A bare ``raise NotImplementedError`` body would make mypy treat this default as abstract, so every config that inherits it (e.g. ``OllamaConfig``) could not be instantiated."——它抛 `FilesAPIUnsupportedError`，用异常而不是 `NotImplementedError` 绕过 mypy 的抽象判定。

**`LLMClient` 的契约极窄**：`async def __call__(messages, context, *, tools, response_schema, serializer) -> ModelResponse`。五个参数里三个是关键字参数——**「消息、上下文」是位置参数，「工具、响应 schema、序列化器」是执行期配置**。

## 怎么实现的

**十一个供应商枚举值**：`ModelProvider` 的取值是 `anthropic` / `bedrock` / `dashscope` / `gemini` / `mistral` / `ollama` / `openai` / `typesafe` / `vertexai` / `xai` / `zai`——注意 `vertexai` 与 `gemini` 并列（共用 `GeminiClient` 但不同 `config.py` 类），说明**「同一客户端、多种认证/端点」是一个显式的区分维度**。

**可选依赖有标准降级路径。** `ag2/config/__init__.py` 对每个供应商都用 `try: from .openai import ... except ImportError as e: OpenAIConfig = missing_optional_dependency("OpenAIConfig", "openai", e)`——**没装 `openai` 扩展时导入不会炸，而是拿到一个「缺失依赖」替身，在使用时给出可读提示**。`AGENTS.md` 把这写成 re-export 规则：核心模块用 `missing_optional_dependency`（提示 `pip install "ag2[<extra>]"`），`ag2/extensions/` 用 `missing_additional_dependency`（直接提示上游包名）。

**输入能力声明是一张显式的表。** `ag2/config/input_acceptance.py` 的 `_MEDIA` 按 `(position, source, kind)` 三元组描述每个供应商的映射器能接受什么：`position` 是 `user` / `tool`，`source` 是 `data` / `url` / `file`，`kind` 是 `BinaryType.IMAGE` / `AUDIO` / `VIDEO` / `DOCUMENT`。文件开头的注释一句点透："Each entry names (position, source, kind). Text is accepted everywhere. The table describes mapper behavior, not model-specific ability."——**「映射器能力」与「模型能力」是两件事，这张表只承诺前者**。

`accepts_input` 在查表之外还做二段校验：`BedrockConfig` 的 `supported_media` 按 kind 列白名单（图片只认 png/jpeg/gif/webp，视频认 mp4/webm/quicktime 等），`OpenAICompletionsConfig` 的音频只认 `audio/wav` / `audio/mpeg` / `audio/mp3`，`AnthropicConfig` 图片只认 jpeg/png/gif/webp、文档只认 `application/pdf` / `text/plain`——**「kind 对但 media_type 不支持」也要拒绝**。查表未覆盖的配置一律 `return True`，docstring 说明理由："A config the table does not describe is taken to accept anything: its mapper cannot be read from here."——**未知时选择放行并说明理由，而不是假装知道**。

`_described` 用 `type(config) in _MEDIA` 而不是 `isinstance`，注释解释："Compared by identity, never ``isinstance``: a provider whose extra is not installed is a stand-in here, not a class."——**替身对象不是类，`isinstance` 会误判**。

## 关键取舍

**源码事实：** `ag2/config/config.py`（53 行）定义 `class ModelProvider(str, Enum)`（11 个取值）、`class ModelConfig(Protocol)`（`provider` / `model` / `copy` / `create` / `create_files_client`，后者的注释 "A bare ``raise NotImplementedError`` body would make mypy treat this default as abstract"）；`ag2/config/client.py`（26 行）定义 `@runtime_checkable class LLMClient(Protocol)`（`async def __call__(messages, context, *, tools, response_schema, serializer)`）；`ag2/config/input_acceptance.py`（222 行）定义 `_MEDIA` 表（注释 "The table describes mapper behavior, not model-specific ability"）、`accepts_input`（"A config the table does not describe is taken to accept anything"）、`input_modalities`（"a modality left undeclared says nothing, where ``True`` would promise what cannot be checked"）、`_described`（"Compared by identity, never ``isinstance``"）。

**架构推论：** 「`Protocol` 而非继承」让每个供应商独立演进，代价是契约只能靠类型检查与测试维持，没有基类强制。

**架构推论：** 「能力表写死而不是从映射器反射」保证声明与实现一致，代价是新增供应商要同步维护表（`AGENTS.md` 也把「每个供应商都要加映射器测试」列为规范）。

**架构推论：** 「未描述即放行」把风险留给运行时而不是配置期，是「不能假装知道」的诚实表达。

**而有一处主核明显更强：**「模型能力与端点配置要能被查询」。PG 有 `pg_settings`、`pg_am`、`pg_type` 这类可查询的能力目录；ag2 的能力表是模块级私有 `dict`，运行时代码只能通过 `accepts_input` 逐项问，没有「列出全部能力」的枚举面。

对 agent 工程的四条启示：其一，配置与客户端分成两个协议，配置可复制、客户端可替换。其二，可选依赖要有替身对象而不是导入即崩。其三，能力声明要显式成表，别从实现反射。其四，未知能力时放行但要写明理由。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `ag2/config/config.py` | `ModelConfig` | 模型配置协议 |
| `ag2/config/config.py` | `ModelProvider` | 供应商枚举 |
| `ag2/config/config.py` | `create` | 生产客户端 |
| `ag2/config/config.py` | `create_files_client` | 文件 API 客户端 |
| `ag2/config/client.py` | `LLMClient` | 模型调用协议 |
| `ag2/config/input_acceptance.py` | `_MEDIA` | 输入能力表 |
| `ag2/config/input_acceptance.py` | `accepts_input` | 按位置与来源判定 |
| `ag2/config/__init__.py` | `missing_optional_dependency` | 可选依赖替身 |

## 参考

- [AG2 源码：ag2/config/config.py](https://github.com/ag2ai/ag2/blob/main/ag2/config/config.py)
- [AG2 源码：ag2/config/client.py](https://github.com/ag2ai/ag2/blob/main/ag2/config/client.py)
- [Python Protocol 与结构化子类型（PEP 544）](https://peps.python.org/pep-0544/)
- [PostgreSQL pg_settings 文档](https://www.postgresql.org/docs/current/view-pg-settings.html)

## 与主核 / AI 的关系

`ModelConfig` / `LLMClient` 双协议与主核（多模态数据库内核）在「**能力怎么声明、配置怎么生效、未知怎么办**」这个问题上同构。

**其一，双协议对应访问方式与执行器分离。** `ModelConfig.create()` 生产 `LLMClient`，与主核的访问方式（`pg_am`）与执行器分离同构——**「怎么连」与「怎么跑」是两个契约**。

**其二，能力表对应 `pg_type` / `pg_am` 目录。** `_MEDIA` 按 `(position, source, kind)` 声明映射器能力，与主核把类型与访问方式登记在 catalog 同构——**能做什么要显式登记**。差别在于 PG 的目录可 `SELECT` 查询，ag2 的表是模块私有 dict。

**其三，可选依赖替身对应 `pg_settings.source` 的可解释性。** `missing_optional_dependency` 让缺失依赖变成可读提示而非 ImportError，与 `pg_settings.source` 交代「这个值从哪来」同构——**不可用要有可读原因**。

**其四，未知即放行对应 `pg_settings` 的默认值语义。** `accepts_input` 对未描述的配置返回 `True` 并注明「映射器无法从此处读出」，与主核 GUC 未设置时用默认值同构——**默认行为必须写明，不能悄悄生效**。

**而有一处主核明显更强：「能力与配置要能整表查询」。** PG 可以 `SELECT * FROM pg_settings`、`pg_type`、`pg_am` 一次看全；ag2 只能通过 `accepts_input(config, position, part)` 逐个问，`input_modalities` 也只覆盖 AG-UI 词汇表的四项——**系统支持什么，必须能一次枚举出来**。

对 agent 工程的四条启示：其一，配置与客户端分成两个协议。其二，可选依赖要有替身对象。其三，能力声明显式成表。其四，未知时放行但要写明理由。
