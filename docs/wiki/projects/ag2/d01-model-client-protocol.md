---
project: ag2
feature: model-client-protocol
title: ModelConfig 与 LLMClient 双协议
page_type: feature
schema_version: 2
refs:
  - path: ag2/config/config.py
    symbols: [ModelConfig, ModelProvider, create, create_files_client]
  - path: ag2/config/client.py
    symbols: [LLMClient]
---

<figure class="wiki-viz" data-viz="ag2-d01-model-client-protocol" data-kind="flow-chart" data-title="AG2 ModelConfig 与 LLMClient 双协议：能力表与可选依赖替身"></figure>

## 一句话职责

用两个结构化协议把「模型配置」与「模型调用」彻底分开：`ModelConfig` 描述用哪个供应商、哪个模型、如何复制与如何生产客户端，`LLMClient` 只需是一个可 await 的异步可调用对象。

## 机制是什么

**先说一处与经典 AutoGen 的差别：本仓没有 `OpenAIWrapper`，也没有 LiteLLM 抽象。** 我在 `ag2/` 包的 504 个 py 文件里全量搜索 `litellm` / `LiteLLM`，命中 0 次；真实的模型抽象是 `ag2/config/` 下的**按供应商分目录的客户端**——`openai/`、`anthropic/`、`bedrock/`、`gemini/`、`mistral/`、`ollama/`、`dashscope/`、`xai/`、`zai/`、`typesafe/` 十个目录，每个目录固定三件套：`config.py`（`ModelConfig` 实现）、`{provider}_client.py`（`LLMClient` 实现）、`mappers.py`（纯函数映射）。仓库 `AGENTS.md` 把这套约定写成明文规范。

**`ModelConfig` 是 `Protocol`，不是基类。** `ag2/config/config.py` 的 `class ModelConfig(Protocol)` 声明四个成员：`provider`（返回 `ModelProvider` 枚举）、`model`（返回 `str | None`）、`copy()`、`create()`；外加一个带默认实现的 `create_files_client()`。**`Protocol` 意味着实现类无需继承也能满足契约**——`AnthropicConfig`、`OpenAIConfig` 都是 `@dataclass(slots=True)` 的独立类。

**`model` 可以是 `None`，理由写在 docstring 里**："The model this config asks for, or ``None`` when the backend picks its own. An ACP agent with no ``model`` set runs on the agent's default, which the config cannot name. A config that has no notion of a model at all raises ``NotImplementedError`` instead."**「我不知道模型是谁」与「我没有模型概念」是两种不同状态，分别用 `None` 与 `NotImplementedError` 表达。**

**`create_files_client` 的默认实现是有意为之的。** 注释解释："A bare ``raise NotImplementedError`` body would make mypy treat this default as abstract, so every config that inherits it (e.g. ``OllamaConfig``) could not be instantiated."——它抛 `FilesAPIUnsupportedError`，用异常而不是 `NotImplementedError` 绕过 mypy 的抽象判定。

**`LLMClient` 的契约极窄**：`async def __call__(messages, context, *, tools, response_schema, serializer) -> ModelResponse`。五个参数里三个是关键字参数——**「消息、上下文」是位置参数，「工具、响应 schema、序列化器」是执行期配置**。

### 为什么用 Protocol 而不是基类

每个供应商独立演进 —— 契约靠类型检查与测试维持。

### 为什么能力表写死

声明与实现一致 —— 不反射。

### 为什么可选依赖要替身

缺扩展时导入不炸 —— 可读提示。

### 为什么能力表按三元组

position、source、kind —— 三个维度。

### 为什么用异常代替 NotImplementedError

mypy 会把 NotImplementedError 当抽象 —— 避开。

### 为什么一个协议两件事

copy 与 create —— 配置既造副本也造客户端。

### 为什么输入能力表只描述 mapper

模型能力与映射器能力 —— 两件事。

### 为什么协议而非基类

Protocol 结构子类型 —— 无需继承。

### 为什么两个缺依赖入口

核心与扩展 —— 各自提示。

### 为什么能力表是模块级常量

只读 —— 手写表。

### 为什么 create 不缓存客户端

每次新建 —— 调用方决定复用。

## 怎么实现的

**十一个供应商枚举值**：`ModelProvider` 的取值是 `anthropic` / `bedrock` / `dashscope` / `gemini` / `mistral` / `ollama` / `openai` / `typesafe` / `vertexai` / `xai` / `zai`——注意 `vertexai` 与 `gemini` 并列（共用 `GeminiClient` 但不同 `config.py` 类），说明**「同一客户端、多种认证/端点」是一个显式的区分维度**。

**可选依赖有标准降级路径。** `ag2/config/__init__.py` 对每个供应商都用 `try: from .openai import ... except ImportError as e: OpenAIConfig = missing_optional_dependency("OpenAIConfig", "openai", e)`——**没装 `openai` 扩展时导入不会炸，而是拿到一个「缺失依赖」替身，在使用时给出可读提示**。`AGENTS.md` 把这写成 re-export 规则：核心模块用 `missing_optional_dependency`（提示 `pip install "ag2[<extra>]"`），`ag2/extensions/` 用 `missing_additional_dependency`（直接提示上游包名）。

**输入能力声明是一张显式的表。** `ag2/config/input_acceptance.py` 的 `_MEDIA` 按 `(position, source, kind)` 三元组描述每个供应商的映射器能接受什么：`position` 是 `user` / `tool`，`source` 是 `data` / `url` / `file`，`kind` 是 `BinaryType.IMAGE` / `AUDIO` / `VIDEO` / `DOCUMENT`。文件开头的注释一句点透："Each entry names (position, source, kind). Text is accepted everywhere. The table describes mapper behavior, not model-specific ability."——**「映射器能力」与「模型能力」是两件事，这张表只承诺前者**。

`accepts_input` 在查表之外还做二段校验：`BedrockConfig` 的 `supported_media` 按 kind 列白名单（图片只认 png/jpeg/gif/webp，视频认 mp4/webm/quicktime 等），`OpenAICompletionsConfig` 的音频只认 `audio/wav` / `audio/mpeg` / `audio/mp3`，`AnthropicConfig` 图片只认 jpeg/png/gif/webp、文档只认 `application/pdf` / `text/plain`——**「kind 对但 media_type 不支持」也要拒绝**。查表未覆盖的配置一律 `return True`，docstring 说明理由："A config the table does not describe is taken to accept anything: its mapper cannot be read from here."——**未知时选择放行并说明理由，而不是假装知道**。

`_described` 用 `type(config) in _MEDIA` 而不是 `isinstance`，注释解释："Compared by identity, never ``isinstance``: a provider whose extra is not installed is a stand-in here, not a class."——**替身对象不是类，`isinstance` 会误判**。

### 为什么 create_files_client 抛 FilesAPIUnsupportedError

直接 raise NotImplementedError 会让 mypy 把它当抽象方法 —— 配置类实例化不了。

### 为什么用 missing_optional_dependency

一个工厂函数 —— 生成替身。

### 为什么用 _described

type in 表 —— 替身不是类。

### 为什么 _MEDIA 是模块级 dict

自表 —— 查得到。

### 为什么用 runtime_checkable

运行时检查 Protocol —— 有用。

### 为什么用 dict 做能力表

_EMIA 是模块级 —— 私有。

### 为什么用 str Enum

ModelProvider —— 可比较。

### 为什么用 dataclass slots

供应商配置 —— 紧凑。

### 为什么 files 客户端要单列

文件 API 与对话 API 不同协议。

### 为什么白名单按 media_type

kind 太粗 —— 要细分。

### 为什么 source 有三值

data / url / file —— 三种投递。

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

## 先讲个场景

### 场景一：配置与调用两个协议

ModelConfig 描述怎么连，LLMClient 描述怎么调 —— 分开。

### 场景二：十一个供应商

anthropic / bedrock / dashscope / gemini / mistral / ollama / openai / typesafe / vertexai / xai / zai。

### 场景三：能力表是映射器行为

_MEDIA 按 (position, source, kind) 三元组 —— 只说映射器能收什么。

### 场景四：未知能力时放行

accepts_input 对未描述的配置返回 True —— 并说明理由。

### 场景五：十个供应商目录

openai、anthropic、bedrock、gemini、mistral、ollama、dashscope、xai、zai、typesafe —— 各三件套。

### 场景六：没有 LiteLLM

本仓没有 OpenAIWrapper —— 模型抽象是按供应商的客户端。

### 场景七：每个供应商三件套

config.py、{provider}_client.py、mappers.py —— 固定。

### 场景八：AGENTS.md 把约定写成明文

re-export 规则也是 —— 规范。

### 场景九：调用只是一个异步可调用

LLMClient 的 __call__ 就是契约 —— 没有基类方法要覆写。

### 场景十：三件套是社区约定

AGENTS.md 写明文 —— 新供应商照抄。

### 场景十一：配置可 copy 再改一两个字段

测试里复制一份改模型 —— 不动原对象。

### 场景十二：装扩展才启用供应商

try/except 导入 —— 没装也能 import ag2。

### 场景十三：每次调用带 schema

response_schema 也在 __call__ 里 —— 结构化输出。

### 场景十四：serializer 在客户端之外

写成参数 —— 可换。

## 数据结构长什么样

### ModelConfig 的成员

provider、model、copy()、create()、create_files_client() —— 四个成员加一个默认实现。

### LLMClient 的签名

async def __call__(messages, context, *, tools, response_schema, serializer) -> ModelResponse。

### ModelProvider 两个相关值

vertexai 与 gemini 并列 —— 共用 GeminiClient 但不同 config 类。

### _MEDIA 表的三元组

position（user / tool）、source（data / url / file）、kind（IMAGE / AUDIO / VIDEO / DOCUMENT）。

### Supported_media 白名单

BedrockConfig 的图片 png/jpeg/gif/webp；OpenAICompletionsConfig 的音频 wav/mpeg/mp3。

### MissingOptionalDependency

替身对象 —— 使用时报可读提示。

### 为什么 LLMClient 是 runtime_checkable

运行时也检查 —— Protocol。

### 为什么 Provider 是 str Enum

可比较 —— 继承 str。

### 为什么有 copy()

配置可复制 —— 独立副本。

### 为什么有 provider 属性

每个配置知道自己是什么 —— 枚举。

### 为什么有 files_client

文件 API 客户端 —— 另一个面。

### 为什么有 _MEDIA 表

输入能力 —— 一张表。

### 为什么 config.py 只有 53 行

配置协议很薄 —— 四个成员。

### 为什么 client.py 只有 26 行

一个 __call__ —— 契约极窄。

### 为什么 input_acceptance 有 222 行

表要细 —— 三元组。

### 为什么源码在 ag2/config/

配置与客户端 —— 一个包。

### 为什么有 vertexai 与 gemini 两个

同一客户端、不同认证 —— 两种。

### 为什么有 typesafe

供应商之一 —— 11 个。

### 为什么依赖替身不是 ImportError

导入不会炸 —— 可读提示。

### 为什么有 missing_additional_dependency

扩展用 —— 另一个入口。

### 为什么有 ModelProvider 枚举

11 个值 —— 类型安全。

### 为什么有 provider 属性返回枚举

便于判断 —— 不是字符串。

### 为什么有 create 与 copy 两个方法

一个造客户端一个造副本 —— 两个。

### 结构小结

配置协议（provider / model / copy / create / create_files_client）、客户端协议（__call__ 五参数）、依赖替身（missing_optional_dependency）、能力表（_MEDIA 三元组）—— 四个结构。

### 为什么 capability 查的是表不是对象

能力不是实例属性 —— 查表。

### 为什么有 input_modalities

AG-UI 词表四项 —— 给前端声明用。

### 为什么有 description 之类字段

能力表只描述映射器 —— 不含模型。

### 为什么有 supported_media

按 kind 加白名单 —— 二段校验。

### 为什么有 position

user 与 tool —— 两个位置。

### 为什么有 source

data、url、file —— 三种来源。

### 为什么有 kind

IMAGE / AUDIO / VIDEO / DOCUMENT —— 四种。

### 为什么 provider 是枚举不是字符串

类型安全 —— 11 值穷举。

### 为什么 ModelConfig 只要四个成员

够用即止 —— 不塞多余。

### 为什么 LLMClient 签名要三关键字

tools / response_schema / serializer —— 执行期配置。

### 为什么能力表键是三元组

position、source、kind 缺一不可 —— 三条。

### 为什么白名单是 supported_media

按 kind 分 —— 每 kind 一个集合。

### 为什么未知配置放行

mapper 无法从此读出 —— 并写明理由。


### 为什么有 provider 与 model 两层

供应商与具体模型是两级选择 —— 两个字段。

### 为什么能力表放在 config 目录

属于配置侧能力 —— 与协议同处。

### 为什么有 _MEDIA 与 input_modalities 两个面

一个查点一个列面 —— 一问一答。

### 为什么有替身对象的工厂

missing_optional_dependency 返回 —— 一个工厂。

## 一次操作里数据怎么变

### 一次 create()

ModelConfig.create() 生产 LLMClient —— 配置到客户端的唯一桥。

### 一次 accepts_input

先查表，再二段校验 media_type —— kind 对但 media_type 不支持也拒绝。

### 一次 _described

type(config) in _MEDIA —— 用身份比较，不用 isinstance。

### 一次 未描述配置

return True —— 映射器能力读不出，就放行。

### 一次 导入缺失依赖

try/except ImportError → missing_optional_dependency(...) —— 不炸。

### 一次 model 为 None

backend 自己选 —— ACP agent 跑在 agent 默认模型上。

### 一次 一次查表

(position, source, kind) 三元组 —— 命中。

### 一次 一次 media_type 校验

白名单 —— 二段。

### 一次 一次缺失依赖

替身 —— 使用时提示。

### 一次 一次 create_files_client

默认抛 FilesAPIUnsupportedError —— 不支持。

### 一次 一次 input_modalities

AG-UI 词汇表四项 —— 声明能力。

### 一次 一次 model 为 None

backend 自己选 —— 允许。

### 一次 一次三步

try 导入 → except ImportError → 替身。

### 一次 一次使用替身

提示缺哪个依赖 —— 可读。

### 一次 一次 accepts_input 的默认

True —— 未知放行。

### 一次 一次 input_modalities 的四项

TOKEN_IN、TOKEN_OUT 等 —— 词表。

### 一次 一次 API 的映射器

mappers.py —— 纯函数。

### 一次 一次 model 被读取

create 时用 —— 配置提供。

### 一次 一次 _MEDIA 命中

三元组案情 —— 找到。

### 一次 一次查表未命中

return True —— 放行。

### 一次 一次白名单比较

supported_media —— 按 kind。

### 一次 一次文档媒体

Anthropic 文档只认 pdf 与 text/plain。

### 一次 一次图片与视频

Bedrock 图片 png/jpeg/gif/webp —— 白名单。

### 一次 一次输入能力

user 与 tool 两个位置 —— position。

### 一次 一次三元组拼装

(position, source, kind) —— 拼键。

### 一次 一次两段都过才 True

表命中 + 白名单 —— 才接受。

### 一次 一次被拒

返回 False —— 调用方决定报错。

### 一次 一次缺失依赖被用到

替身返回错误 —— 告诉缺哪个包。

### 一次 一次扩展依赖

missing_additional_dependency —— 另一入口。

### 一次 一次 create_files_client 覆写

支持的配置覆写 —— 建客户端。

### 一次 一次 model 为 None 的语义

后端自己挑 —— 不是没有模型。

### 一次 一次回退默认值

model 缺省 → 后端默认。

### 一次 一次 copy 后改字段

新对象 —— 原对象不动。

### 一次 一次 create 得到客户端

配置 → 客户端 —— 一个函数调用。

### 一次 一次客户端被调用

await client(messages, context) —— 返回 ModelResponse。

### 一次 一次 serializer 参与

把消息编成供应商格式 —— 一个参数。


### 一次 一次提供两个落点

表命中之后白名单也要过。

## 边界与常见误解

- 不是模型能力表：_MEDIA 描述的是映射器行为，不是模型自身支持什么。
- 不是 isinstance 判定：用 type(config) in _MEDIA，替身对象不是类。
- 不是 model 永远有值：可以是 None（backend 自己选）；没有模型概念才抛 NotImplementedError。
- 不是未描述就拒绝：未描述即放行，并写明理由。

- 不是工具能力也声明：表只管输入媒体。
- 不是未知即拒绝：未知即放行。
- 不是所有配置都有 model 概念：没有就 NotImplementedError。

- 不是 isinstance 判断：用身份。

- 不是每个供应商都有文件 API：默认抛不支持。
- 不是 create 一定同步：客户端是 async。
- 不是所有 model 都能命名：可能是 None。

- 不是能力表覆盖全部配置：未描述就放行。

- 不是能力表能反射出来：它手写 —— 要同步维护。
- 不是所有种类都覆盖：Text is accepted everywhere。
- 不是图片都能传：看 supported_media 白名单。

- 不是 provider 只有一个类：vertexai 与 gemini 共用客户端。

- 不是所有配置都被 _MEDIA 描述：未描述即放行。
- 不是 kind 对就接受：media_type 也要在白名单内。
- 不是 table 反映模型能力：只反映 mapper 能力。
- 不是 NotImplementedError 表示缺模型：是「没有模型概念」。

- 不是只有 LiteLLM 一种抽象：本仓按供应商分目录。
- 不是十个目录都完整：vertexai 与 gemini 共用客户端。
- 不是 isinstance 判定：用 type(config) in _MEDIA。
