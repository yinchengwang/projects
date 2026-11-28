---
project: sglang
feature: serving-chat
title: OpenAI 兼容 chat 服务
page_type: feature
schema_version: 1
refs:
  - path: python/sglang/srt/entrypoints/openai/serving_chat.py
    symbols: [OpenAIServingChat, ThinkingMode]
---

# OpenAI 兼容 chat 服务

## 一句话职责

把 OpenAI 的 `/v1/chat/completions` 协议翻译成 sglang 内部请求：拼提示词模板、算 token、发起推理、再把结果翻译回 OpenAI 的响应格式（包括流式）。

## 机制是什么

「OpenAI 兼容」这件事的价值在于**生态复用**——所有按 OpenAI 协议写的客户端与工具库都能直接用。**但兼容的成本全在这一层。**

**第一个成本是「提示词模板」。** OpenAI 的 chat 协议传的是**消息列表**，而模型要的是**一串 token**。中间的转换叫「chat template」——**每个模型家族有自己的模板格式**（ChatML、Llama 3 格式、Gemma 格式……），**由模型仓库里的 Jinja 模板定义**。**模板变了，token 就变了，KV cache 的前缀就变了**——**所以模板处理不只是「格式转换」，它直接决定缓存命中**。

**第二个成本是「推理模式」（reasoning / thinking）。** 现在的模型常常在输出正式答案前先输出一段「思考过程」。**这段内容算不算输出、算不算 token、要不要传给用户、能不能在流式里区分**——**每个模型家族的处理方式都不一样**。

**第三个成本是「协议细节的累积」。** `stream_options`、`logprobs`、`n`（多个候选）、`seed`、工具调用、`response_format`（结构化输出）、`user` 字段……**每一个都是 OpenAI 协议的一部分，都要在这一层正确实现**。

**第四个成本是「计费的准确性」。** 流式响应下，**usage 字段（prompt_tokens / completion_tokens）必须在最后给出**，而这要求服务端**精确统计**——**不能靠数返回的字符**（多字节字符、token 边界问题）。

## 怎么实现的

**`ThinkingMode` 是一个 `str` 枚举**：

```python
class ThinkingMode(str, Enum):
```

**继承 `str` 而不是纯 `Enum`**——**这样它的值可以直接当字符串用**（序列化、比较、拼进提示词）。**「枚举继承 str 是为了能与 JSON 无缝互通」是标准做法**。

**`OpenAIServingChat(OpenAIServingBase)` 继承基类**——**生成、嵌入、重排等服务共享基类里的东西**（引擎客户端、错误处理、请求校验）。

**方法清单里最有信息量的是这些「探测」类方法**：

```python
def _probe_prompt_text_round_trip(self) -> bool:
def _chat_template_reads_reasoning_content(self) -> bool:
def _resolve_inline_system_support(self) -> bool:
def _resolve_chat_encoding_spec(self) -> str | None:
```

**「探测提示词文本能否往返」是很有意思的设计**：**把提示词 tokenize 再 detokenize，看是否还原成原文**。**如果不能，说明模型的分词器与模板有不可逆的信息损失**（比如某些字符被规范化掉了）——**这时候要在响应里告知用户实际送进去的是什么**。

**「模板是否读取 reasoning content」也是探测**——**不同模板对「上一轮的推理内容」的处理不同**（有的模板有专门字段、有的塞进普通消息、有的直接丢弃）。**服务端必须知道模板的这条性质，才能正确地构造多轮对话**。

**「是否支持内联 system」——「内联」指的是把 system 消息合并进第一条用户消息**（有些模型不接受独立的 system 角色）。**这是模板与协议之间的一个真实阻抗失配**。

**「chat 编码规范」是一个 `str | None`——`None` 表示「没有特殊规范」**。**「编码规范」指的是某些模型要求用特殊标记包裹多模态内容**（比如 `<image>` 标签）。

**`_encoding_adapter` 与 `chat_wire` 属性提供「编码适配器」**——**把「协议层的东西」与「模型要求的东西」隔开**。**「适配器」模式在这里的用处是：不同模型的编码要求差异很大，用一个适配器接口把差异关起来**。

**「提示词处理」的方法链很完整**：

```python
def _effective_tools(self, request: ChatCompletionRequest) -> list[Tool]:
def _encode_messages(self, ...):
def _handle_last_assistant_message(self, ...):
def _append_assistant_prefix_to_prompt_ids(self, ...):
```

**`_handle_last_assistant_message` 与 `_append_assistant_prefix_to_prompt_ids` 揭示了一个具体问题**：**对话的最后一条是 assistant 消息时该怎么办？**

**场景是这样的**：用户发来一条消息，但历史里最后一条是 assistant 的半截输出——**这在「用户中断了模型」的场景很常见**。**此时要么丢弃那条 assistant 消息（用户没看到它）、要么把它作为前缀保留（模型要接着它继续）**。**`_append_assistant_prefix_to_prompt_ids` 做的是后者——把 assistant 的内容作为前缀接到 prompt 后面**，**这正是「中断后续写」的实现**。

**「工具列表」由 `_effective_tools` 计算**——**注意是「effective」，说明请求里的工具列表可能需要被加工**（比如注入内置工具、或者按模型能力过滤）。

**「输出处理」的方法链同样完整**：

```python
def _decode_response(self, ret_item: dict[str, Any]) -> str | ErrorResponse:
def _get_parsed_response_fields(self, ...):
def _should_return_input_ids(self, request: ChatCompletionRequest) -> bool:
def _should_return_output_ids(self, request: ChatCompletionRequest) -> bool:
```

**「是否返回输入/输出的 token id」是 OpenAI 协议里的一个扩展特性**（调试用）。**它由请求参数决定**。

**「usage 统计」的方法最讲究**：

```python
def _continuous_usage_cached_details(self, ...):
def _uncounted_prompt_tokens(self) -> int:
def _reported_prompt_tokens(self, meta_info: dict[str, Any]) -> int:
```

**三个方法名透露出一个关键事实：「计数的 token 数」与「报告的 token 数」不是一回事**。**`_uncounted_prompt_tokens` 是「没算进去的 prompt token」**——**在连续批（continuous batching）下，一个请求的 prompt 可能分几次完成 prefill**，**而 usage 统计可能只算了一部分**。**`_reported_prompt_tokens` 从 `meta_info` 里取最终报告的数**。

**这暴露了一个本质问题：在连续批下，「用户看到的 usage」与「实际消耗的算力」不完全等价**——**因为缓存命中的 token 也要报告，但它们不消耗 prefill 算力**。**计费口径与资源消耗口径的分离，是所有「按 token 计费 + 按缓存优化」的系统都会遇到的问题**。

**`_ClosingStreamingResponse(StreamingResponse)` 是一个定制的流式响应类**——**名字暗示它处理「客户端提前断开」的情况**。**流式响应里客户端断开是常态**（用户关页面、网络断），**服务端必须能感知并及时释放资源**，否则 KV cache 泄漏。

## 关键取舍

**源码事实：** `ThinkingMode(str, Enum)` 继承 `str`；`OpenAIServingChat(OpenAIServingBase)`。

**源码事实：** 探测类方法含 `_probe_prompt_text_round_trip` / `_chat_template_reads_reasoning_content` / `_resolve_inline_system_support` / `_resolve_chat_encoding_spec`（返回 `str | None`）。

**源码事实：** 提示词侧方法含 `_effective_tools` / `_encode_messages` / `_handle_last_assistant_message` / `_append_assistant_prefix_to_prompt_ids`；输出侧含 `_decode_response`（返回 `str | ErrorResponse`）/ `_get_parsed_response_fields` / `_should_return_input_ids` / `_should_return_output_ids`。

**源码事实：** usage 相关方法含 `_continuous_usage_cached_details` / `_uncounted_prompt_tokens` / `_reported_prompt_tokens(meta_info)`。

**源码事实：** `_ClosingStreamingResponse(StreamingResponse)` 是定制的流式响应类。

**架构推论：** 「探测」是**「用实际行为回答能力问题」**的典范。**与其在配置里声明「这个模板支持内联 system」，不如实际测一下**。**「能力探测优于能力声明」**——**因为模板是外部提供的（模型仓库里的 Jinja 文件），声明必然会过期，探测不会**。

**架构推论：** 「tokenize-detokenize 往返」这个探测揭示了**分词器不是无损的**。**「把文本变成 token 再变回来不一定等于原文」**——**这在多字节字符、特殊符号、规范化上有真实影响**。**知道这一点，服务才能决定要不要告诉用户「实际送进去的不完全是你写的」**。

**架构推论：** 「计数与报告分离」是**「计费口径 ≠ 资源消耗口径」**的直接体现。**在有缓存的系统里，一个 token 可能被「计费」但零成本**（缓存命中），也可能「不计入用户账单」但真的消耗了算力（内部重试、padding）。**这在 agent 场景尤其重要——agent 的费用估算若按「用户 token」算，会系统性低估缓存带来的实际收益**。

**架构推论：** 「中断续写」的实现（把 assistant 消息作为前缀追加）是一个**「把 UI 语义映射到模型语义」**的精彩例子。**用户界面上「我打断了模型」是一个动作，但模型协议里没有这个概念**——**只能通过「把已生成的内容作为前缀」来近似表达**。

**架构推论：** 「定制 StreamingResponse 处理客户端断开」说明**「流式响应的资源释放是协议层的事」**。**流式响应可能持续几十秒，客户端随时可能断开**——**如果服务端不感知，就会泄漏 KV cache 与连接**。

对 agent 工程最直接的价值有五条。其一，**「能力探测优于能力声明」**：agent 的模型适配层应该**实际测一下模型的行为**，而不是靠配置表——**模型与模板会持续演进**。其二，**「提示词模板决定缓存命中」**：agent 的系统提示词拼接方式一变，**前缀缓存就全失效**——**这是成本的大头**。其三，**「计费口径 ≠ 资源消耗口径」**：agent 的成本估算若按用户 token 算，**会低估缓存带来的收益**。其四，**「中断续写」**：agent 的用户打断模型后继续，**需要同样的「把已生成内容作为前缀」技巧**。其五，**「流式断开必须释放资源」**：agent 的 SSE 链路断开时，**上下文与配额必须回收**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `python/sglang/srt/entrypoints/openai/serving_chat.py` | `OpenAIServingChat` | chat 协议处理主体 |
| `python/sglang/srt/entrypoints/openai/serving_chat.py` | `ThinkingMode` | 推理模式枚举（继承 str） |
| `python/sglang/srt/entrypoints/openai/serving_chat.py` | `_ClosingStreamingResponse` | 处理客户端提前断开的流式响应 |
| `python/sglang/srt/entrypoints/openai/serving_chat.py` | `_probe_prompt_text_round_trip` | 探测分词往返是否无损 |
| `python/sglang/srt/entrypoints/openai/serving_chat.py` | `_chat_template_reads_reasoning_content` | 探测模板是否读取推理内容 |
| `python/sglang/srt/entrypoints/openai/serving_chat.py` | `_resolve_inline_system_support` | 探测是否支持内联 system |
| `python/sglang/srt/entrypoints/openai/serving_chat.py` | `_resolve_chat_encoding_spec` | 解析 chat 编码规范 |
| `python/sglang/srt/entrypoints/openai/serving_chat.py` | `_effective_tools` | 计算实际生效的工具列表 |
| `python/sglang/srt/entrypoints/openai/serving_chat.py` | `_encode_messages` | 消息列表编码为 token |
| `python/sglang/srt/entrypoints/openai/serving_chat.py` | `_handle_last_assistant_message` | 处理末条为 assistant 消息的情形 |
| `python/sglang/srt/entrypoints/openai/serving_chat.py` | `_append_assistant_prefix_to_prompt_ids` | 中断续写：把 assistant 内容作为前缀追加 |
| `python/sglang/srt/entrypoints/openai/serving_chat.py` | `_decode_response` | 内部结果解码为文本或错误 |
| `python/sglang/srt/entrypoints/openai/serving_chat.py` | `_uncounted_prompt_tokens` | 未计入的 prompt token 数 |
| `python/sglang/srt/entrypoints/openai/serving_chat.py` | `_reported_prompt_tokens` | 最终报告的 prompt token 数 |

## 参考

- [sglang 源码仓库](https://github.com/sgl-project/sglang)
- [sglang 源码：python/sglang/srt/entrypoints/openai/serving_chat.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/entrypoints/openai/serving_chat.py)
- [OpenAI Chat Completions API 文档](https://platform.openai.com/docs/api-reference/chat)
- [Hugging Face：chat template 文档](https://huggingface.co/docs/transformers/main_classes/chat_template)

## 与主核 / AI 的关系

sglang 的 OpenAI 兼容层与主核（多模态数据库内核）的 **SQL 协议层** 在结构上完全对应：**「把外部协议翻译成内部表示，再把内部结果翻译回外部格式」**——**这就是数据库的「协议层」与「执行层」的分工**。

**「协议兼容性是产品价值，不是技术负担」这个判断两边都成立。** PostgreSQL 支持多种客户端协议（简单查询、扩展查询、预处理语句、二进制格式），**每一种都是「生态复用」的必要条件**；sglang 支持 OpenAI 协议同理。**但代价是「协议层的代码量可能超过核心层」**——PostgreSQL 的 protocol.c 超过 2000 行，sglang 的 serving_chat.py 有 4024 行。

**「提示词模板决定缓存命中」在数据库里对应「查询文本决定计划缓存命中」。** PostgreSQL 的 plan cache 键包含查询文本，**改一个空格就可能让计划缓存失效**；sglang 的前缀缓存键是 token 前缀，**改一个字符的提示词模板就可能让整段缓存失效**。**两者的共同教训是：「文本层的小改动会穿透到缓存层」**。

**「能力探测优于能力声明」在数据库里对应「运行时探测而不是配置声明」。** PostgreSQL 有 `pg_config` 报告编译选项、有 `SHOW` 报告运行时设置，**而不是让用户猜**；sglang 的 `_probe_*` 系列是同一思路。**「让系统自己回答『我支持什么』比让用户配置『我支持什么』更可靠」**。

**「计费口径 ≠ 资源消耗口径」在数据库里也有精确对应：表的统计信息与实际大小。** PostgreSQL 的 `pg_class.reltuples` 是估算值、可能过时；**VACUUM 之后才准确**。**「报告的数字与真实资源消耗之间有偏差，且偏差会被主动维护」**——sglang 的 `_uncounted_prompt_tokens` 与 `_reported_prompt_tokens` 分离是同一件事。

**「中断续写」在数据库里对应「游标的续查」。** PostgreSQL 的 `DECLARE CURSOR` 允许客户端分批取数据、随时中断、之后继续；sglang 的 `_append_assistant_prefix_to_prompt_ids` 是同一类操作——**「把已经产生的部分作为继续计算的起点」**。**「可中断可续算」是长任务接口的通用需求**。

**「客户端断开必须释放资源」在数据库里是「客户端崩溃后的后端清理」。** PostgreSQL 检测到客户端断开时会终止后端进程并释放锁与 buffer；sglang 的 `_ClosingStreamingResponse` 做的是同一件事。**「流式连接的生命周期比请求长」是所有流式系统的共同风险**。

**「协议层与执行层的分离」是最值得借鉴的结构。** PostgreSQL 把「协议解析」与「查询执行」分得很清楚：**协议层只负责把字节变成查询树、结果变成字节**。sglang 的 serving_chat 同理：**它不碰调度、不碰缓存，只做翻译**。**这种分离让「换协议」与「换引擎」可以独立进行**。

对 agent 工程最直接的价值有五条。其一，**「能力探测优于能力声明」**：agent 的模型适配层应实际测模型行为，而不是靠配置表。其二，**「提示词模板决定缓存命中」**：agent 的系统提示词拼接方式一变，前缀缓存就全失效——**这是成本的大头**。其三，**「计费口径 ≠ 资源消耗口径」**：agent 的成本估算若按用户 token 算，会低估缓存收益。其四，**「中断续写」**：agent 的用户打断模型后继续，需要同样的「把已生成内容作为前缀」技巧。其五，**「流式断开必须释放资源」**：agent 的 SSE 链路断开时，上下文与配额必须回收。
