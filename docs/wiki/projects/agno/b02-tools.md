---
project: agno
feature: tools
title: 工具注册与调用
page_type: feature
schema_version: 2
refs:
  - path: libs/agno/agno/tools/toolkit.py
    symbols: [Toolkit, _emits_toolkit_instructions]
  - path: libs/agno/agno/tools/function.py
    symbols: [Function, FunctionCall, ToolResult, execute]
---

<figure class="wiki-viz" data-viz="agno-b02-tools" data-kind="flow-chart" data-title="Agno 工具注册与调用：Function 协议、Toolkit 注册与 schema 缓存"></figure>

## 一句话职责

把任意 Python callable 提升为带 JSON Schema、副作用声明、缓存与 HITL 协议的 `Function`，并由 `Toolkit` 统一注册与说明注入。

## 机制是什么

**工具系统是 Agno 生态最大的子系统（`tools/` 下 199 个 py 文件）。** 核心两个类：`Toolkit`（`tools/toolkit.py`，523 行）负责工具的收集、过滤、注册；`Function`（`tools/function.py`，3132 行）负责把单个 callable 变成模型可调用协议并执行它。

**`Function` 字段本身就是一份「工具协议」。** 除 `name` / `description` / `parameters`（JSON Schema）/ `strict` 外，还有：`has_side_effects`（注释写明「None = undeclared，which is what every toolkit shipped here reports: the trait is opt-in」）、`requires_confirmation`、`requires_user_input`、`external_execution`、`approval_type`（`required` / `audit`）、`stop_after_tool_call`、`show_result`、`cache_results` / `cache_ttl` / `cache_dir`、`tool_hooks`。**模型看到的是 schema，框架执行的是这一整套控制面**。

**`Toolkit` 的注册逻辑区分同步/异步。** `register` 用 `iscoroutinefunction` 自动检测，异步函数进 `async_functions` dict，同步进 `functions`；`include_tools` / `exclude_tools` 做白黑名单过滤；`requires_confirmation_tools` / `external_execution_required_tools` / `stop_after_tool_call_tools` 按名字批量打标。

**`FunctionCall` 与 `ToolResult` 是执行期的两个载体。** `FunctionCall`（第 2236 行）持有待调用的函数与参数；`ToolResult`（第 3123 行）承载执行结果，并可携带 images/videos/audios/files——**媒体不进缓存文件**（`_carries_media` 深度最多 32 层递归检测）。

### 为什么缓存要隔离副本

schema 模板共享、状态隔离 —— 启动性能与运行安全兼得。

### 为什么模型只看 schema

控制面不该暴露给模型 —— 只丢参数声明。

### 为什么用 iscoroutinefunction

自动区分同步异步 —— 不用手写两套。

### 为什么把副作用做声明

框架不管副作用 —— 只做标注。

### 为什么用缓存模板

schema 生成 expensive —— 缓存它。

### 为什么 Toolkit 不执行

收集与执行分离 —— 执行在 Function。

### 为什么用 iscoroutinefunction 而不是注解

运行时判断 —— 不用手写。

### 为什么用五要素做 key

deep_copy 后身份分裂 —— 需要把集合也算进去。

### 为什么说明要按最后成员发

序列化去重 —— 避免重复或悬空说明。

### 为什么审计与确认分开

有的只管记录，有的要人拍板 —— 语义不同。

### 为什么用生命周期缓存

带状态的对象 —— 缓存不能跨对象。

## 怎么实现的

**schema 派生是「按身份缓存 + 每次返回隔离副本」。** `Function.from_callable` 的 docstring 原文：derivation 按 `(class, callable identity, name, strict)` 缓存，每次调用返回缓存模板的 isolated copy；携带捕获状态的可调用对象用与其生命周期绑定的缓存（`_get_lifetime_cache`），introspection 失败会重放（可能是瞬时的）。`_build_from_callable` 用 `signature(c)` + `get_type_hints(c)`，把 `agent` / `team` / `run_context` / 媒体参数从 type hints 中剔除——**框架注入的参数不进模型 schema**。

**缓存有格式版本号。** 文件顶部 `CACHE_FORMAT = 2`，注释写明「Bump this whenever the meaning of a stored value changes：entries written under any other version are discarded unread，which costs one re-execution and keeps a stale reading from reaching a model」。v1 存的是 hook 链的结果，v2 存入口函数自己的返回。

**工具说明（instructions）只由「最后一个成员」发。** `_emits_toolkit_instructions` 的 docstring 解释：guidance 属于所有成员之后，所以只有 `last_index.get(key) == index` 才发；且要检查 `exposed <= present`（本轮实际交付的函数集合覆盖 toolkit 全部函数），否则跳过并记录日志——**避免把用户没拿到的工具的说明塞给模型**。分组 key `_toolkit_key` 由 `(name, instructions, add_instructions, 同步函数集, 异步函数集)` 构成，注释解释了 deep_copy 后身份分裂的问题。

**执行链支持嵌套 hook。** `_build_entrypoint_args` 按名字/注解注入 `run_context` / `agent` 等；`_handle_pre_hook` / `_handle_post_hook` 与异步版构成 `execution chain`；`execute` / `aexecute` 是入口，`_execute` / `_aexecute` 是核心。

### 为什么缓存带版本号

CACHE_FORMAT = 2，旧格式直接丢弃 —— 升级安全，不用迁移。

### 为什么用 isolated copy

缓存模板共享 —— 每次调用拿自己的。

### 为什么 introspection 失败会重放

可能是瞬时的 —— 重试一次。

### 为什么用 _carries_media 深度 32 层

媒体可能嵌套很深 —— 递归上限。

### 为什么用 deep_copy 后要重新识别身份

身份分裂 —— key 要把函数集也算进去。

### 为什么用 get_type_hints

拿到类型注解 —— 生成 schema。

### 为什么剔除 return 与 self

它们不是模型参数 —— 剔掉。

### 为什么 _reserved_names 含 return 与 self

它们不是参数 —— 必须排除。

### 为什么用 signature 而不是 inspect.getfullargspec

signature 信息更全 —— 新版接口。

### 为什么用 dict 缓存派生结果

按 key 查找 —— 快。

### 为什么失败要重放一次

可能是瞬时的问题 —— 多试一次。

## 关键取舍

**源码事实：** `tools/function.py`（3132 行）`CACHE_FORMAT = 2` 注释原文「entries written under any other version are discarded unread」；`from_callable`（第 1541 行）docstring 原文「every call returns an isolated copy of the cached template」；`_build_from_callable`（第 1568 行）第 1600 行 `_reserved_names = {"return", "self", *FRAMEWORK_INJECTED_PARAMS, *AGNO_INJECTED_PARAMS}`。`tools/toolkit.py`（523 行）`_emits_toolkit_instructions` 第 94 行 `if last_index.get(key) != index: return False`，第 101 行 `if not exposed <= present` 才跳过。

**架构推论：** 「schema 派生缓存 + 隔离副本」兼顾启动性能与运行隔离——**模板共享、状态隔离**。

**架构推论：** 「缓存版本号」让升级安全：旧格式直接丢弃，不用迁移。

**架构推论：** 「instructions 只在最后一个成员发」解决序列化去重，避免模型看到重复或悬空说明。

**架构推论：** 「副作用声明是 opt-in」尊重工具作者，不擅自给自家工具贴标签。

**而有一处主核明显更强：** Agno 的 `has_side_effects` 只是声明、无强制；主核的事务有严格的读写分类与 `pg_locks` 可见性，副作用受事务边界约束。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/agno/agno/tools/toolkit.py` | `Toolkit` | 工具收集与注册 |
| `libs/agno/agno/tools/toolkit.py` | `_emits_toolkit_instructions` / `_toolkit_key` | instructions 去重 |
| `libs/agno/agno/tools/toolkit.py` | `register` / `_register_decorated_tool` | 同步/异步注册 |
| `libs/agno/agno/tools/function.py` | `Function` | 工具协议载体 |
| `libs/agno/agno/tools/function.py` | `from_callable` / `_build_from_callable` | schema 派生与缓存 |
| `libs/agno/agno/tools/function.py` | `FunctionCall` / `ToolResult` | 调用与结果载体 |
| `libs/agno/agno/tools/function.py` | `execute` / `aexecute` | 执行入口 |

## 参考

- [Agno 源码：tools/function.py](https://github.com/agno-agi/agno/blob/main/libs/agno/agno/tools/function.py)
- [Agno 工具文档](https://docs.agno.com/tools/overview)

## 与主核 / AI 的关系

工具协议化与主核 `engine/db/` 的 `catalog/` + `spi/` 在「**结构单一定义源**」上同构。

**Function schema ≈ `pg_proc` / `pg_attribute`。** `Function.parameters` 是模型看到的结构定义；主核 `catalog/` 存 schema 与 root_page，规划器据此绑定名字。**两者都是「一处定义、多处消费」**。

**缓存版本号 ≈ catalog 版本化。** `CACHE_FORMAT = 2` 让旧格式失效重算；主核 catalog 有版本字段供 DDL 变更时失效计划。

**HITL 三类标记 ≈ 锁与等待。** `requires_confirmation` / `requires_user_input` / `external_execution` 让调用暂停；主核 `pg_locks` + `wait_event_type` 记录等待原因。**都要把「为什么停住」显式化**。

**而有一处主核明显更强：** 主核的写操作在事务边界内、受 MVCC 与 WAL 保护；Agno 的 `has_side_effects` 只是声明，框架不会因为声明而回滚。

**对 agent 工程的五条启示。** 其一，**把 Python 函数提升为协议对象**（schema + 副作用 + 控制位），而非裸 callable。其二，**schema 派生要缓存且返回隔离副本**，兼顾性能与安全。其三，**缓存格式要有版本号**，升级才不会读到陈旧结构。其四，**注入参数按名字/类型双重识别**，不要混进模型 schema。其五，**高危工具必须有 confirmation / user-input 协议**，别靠提示词约束。

## 先讲个场景

### 场景一：一个 callable 变成协议对象

Function 携带 name、description、parameters（JSON Schema）、strict —— 模型按 schema 调用。

### 场景二：控制面与 schema 分离

模型看到的是 schema；框架执行的是 requires_confirmation、cache_results、tool_hooks 这套控制面。

### 场景三：注册分同步与异步

register 用 iscoroutinefunction 自动检测 —— 异步进 async_functions，同步进 functions。

### 场景四：schema 派生有缓存

from_callable 按 (class, callable identity, name, strict) 缓存 —— 每次返回隔离副本。

### 场景五：白黑名单过滤

include_tools / exclude_tools —— 注册时过滤。

### 场景六：指令只发一次

_emits_toolkit_instructions 只在最后一个成员发 —— 不重复。

### 场景七：Toolkit 523 行

负责收集、过滤与注册 —— 不负责执行。

### 场景八：function.py 3132 行

schema 派生、hook、缓存与执行都在里面 —— 最大的文件之一。

### 场景九：执行入口有两个

execute 与 aexecute —— 同步与异步各一个。

### 场景十：HITL 靠标记

requires_confirmation 让调用暂停 —— 等确认。

### 场景十一：缓存版本升级

CACHE_FORMAT 从 1 到 2 —— 旧条目直接丢弃。

### 场景十二：缓存模板在内存里

from_callable 缓存派生结果 —— 一次算、多次用。

### 场景十三：approval 分两级

required 要人批、audit 只记录 —— 一个字段两种语义。

## 数据结构长什么样

### Function 的协议字段

name、description、parameters（JSON Schema）、strict、has_side_effects、requires_confirmation、requires_user_input、external_execution、approval_type、stop_after_tool_call、show_result。

### 缓存字段

cache_results、cache_ttl、cache_dir —— 缓存开关与位置。

### tool_hooks

嵌套 hook 链 —— 执行前后各一段。

### Toolkit 的两张表

functions（同步）与 async_functions（异步）—— register 时按函数类型分。

### FunctionCall 与 ToolResult

FunctionCall（第 2236 行）持有待调用的函数与参数；ToolResult（第 3123 行）承载结果并可携带 images/videos/audios/files。

### approval_type 两种

required 与 audit —— 审批级别。

### 为什么有 199 个 py 文件

工具与 toolkit 的实现在 tools/ 下 —— 生态最大。

### 为什么有 requires_confirmation

高危操作要人确认 —— 标记。

### 为什么有 external_execution

工具在框架外执行 —— 标记。

### 为什么有 stop_after_tool_call

调用完就停 —— 标记。

### 为什么有 show_result

结果是否展示给用户 —— 布尔。

### 为什么有 cache_ttl

缓存多久过期 —— 秒数。

### 为什么 Toolkit 不执行工具

收集与执行分开 —— 职责单一。

### 为什么有 _register_decorated_tool

@tool 装饰器的注册路径 —— 另一入口。

### 为什么 schema 用 JSON Schema

模型能读的 —— 协议。

### 为什么有 strict 字段

严格模式下的 schema —— 布尔。

### 为什么有 approval_type

审批的级别 —— required 与 audit。

### 为什么有 tool_hooks 列表

可挂多个 hook —— 链式。

### 为什么 Function 不带自然语言

说明在 description 里 —— 模型读它。

### 为什么 parameters 是 Schema

模型按它构造参数 —— 结构。

### 为什么有 cache_dir

缓存文件放哪 —— 路径。

### 为什么 Toolkit 有两套注册方法

同步与异步各一套路径 —— 两个 dict。

### 为什么有 _toolkit_key

说明分组与去重 —— 五要素组成的 key。

### 为什么有 exposed 与 present

exposed 是交付的函数集、present 是 toolkit 全部 —— 比大小。

### 结构小结

Function 是协议对象（schema + 控制位 + 缓存），Toolkit 是收集器，FunctionCall / ToolResult 是执行两端的载体。

### 为什么 Function name 有讲究

name 进 tool call —— 模型按名字调。

### 为什么 description 必有

模型靠它判断何时调用 —— 说明。

### 为什么缓存键含 class

同函数名的不同类 —— 不同 schema。

### 为什么用 dict 存 functions

按名字取 —— 字典。

### 为什么 async_functions 单独

异步函数要 await —— 不能混。

### 为什么 Function 是 dataclass

字段多，协议载体 —— dataclass 省。

### 为什么 Toolkit 有 name

分组用名 —— 也是 _toolkit_key 的一部分。

### 为什么 instructions 可加可不加

add_instructions 开关 —— 是否注入说明。

### 为什么 _toolkit_key 有 add_instructions

加了说明的 key 与不加的 —— 不同。

### 为什么 exposed 要覆盖 present

保证说明只给拿得到工具的人 —— 检查。


### 为什么 schema 派生要缓存

schema 生成开销大 —— 缓存后同函数不重算。

### 为什么返回孤立副本

调用方可能改 schema —— 副本隔离。

### 为什么缓存键带 strict

严格模式下的 schema 不同 —— 键里要带。


### 为什么缓存键含 name

同名不同函数 —— 名字参与键。


### 为什么 callable identity 也进键

同一个类的不同实例 —— 身份要算。

## 一次操作里数据怎么变

### 一次 register

iscoroutinefunction 判断 → 进 functions 或 async_functions —— 同步异步各一套。

### 一次 from_callable

取缓存模板 → 返回 isolated copy —— 调用方拿到的不是共享模板。

### 一次 _build_from_callable

signature(c) + get_type_hints(c) → 剔除框架注入参数 → 生成 Schema。

### 一次 execute

入口 execute / aexecute → _execute / _aexecute 核心 → _handle_pre_hook / _handle_post_hook 包在两边。

### 一次 ToolResult 带媒体

_carries_media 深度最多 32 层递归检测 —— 媒体不进缓存文件。

### 一次 批量打标

requires_confirmation_tools 等按名字批量设置 —— 注册时。

### 一次 _toolkit_key 的构成

(name, instructions, add_instructions, 同步函数集, 异步函数集) —— 五要素。

### 一次 指令去重

last_index.get(key) == index 才发 —— 先到先得。

### 一次 exposed <= present 检查

不通过就跳过并记日志 —— 避免悬空说明。

### 一次 _build_entrypoint_args

按名字/注解注入 run_context / agent —— 入口参数。

### 一次 捕获状态的可调用对象

用 _get_lifetime_cache —— 缓存与生命周期绑定。

### 一次 注册后过滤

include/exclude 白黑名单 —— 生效对象。

### 一次 派生的身份缓存

按 (class, callable identity, name, strict) —— 四个键。

### 一次 类型注解的读取

get_type_hints(c) 拿注解 —— 生成 schema。

### 一次 参数剔除

_reserved_names 排除 return、self 与注入参数。

### 一次 hook 链

_handle_pre_hook → 核心 → _handle_post_hook —— 两边夹。

### 一次 媒体进结果

ToolResult 可带 images/videos/audios/files —— 但不进缓存文件。

### 一次 执行前注入

_build_entrypoint_args 给函数注入 agent、run_context —— 按类型。

### 一次 执行后 post hook

_handle_post_hook 处理结果 —— 可以改。

### 一次 schema 被用

Function.parameters 进模型请求 —— 就是 schema。

### 一次 函数调用被解析

模型输出 tool call → FunctionCall —— 带参数。

### 一次 媒体判定

_carries_media 最多 32 层 —— 找不到就是无媒体。

### 一次 缓存格式检查

版本不符就读不了 —— 丢弃。

### 一次 结果给模型

ToolResult 格式化后回 messages —— 下一轮读。

### 一次 执行失败

异常与结果都经 ToolResult 返回 —— 有错误字段。

### 一次 同步已有缓存

同 (class, callable identity, name, strict) 直接拿模板。

### 一次 有捕获状态的对象

走 _get_lifetime_cache —— 与生命周期绑定。

### 一次 注解里有媒体

媒体参数被剔除 —— 不进 schema。

### 一次 一次调用链

execute → _execute → hook → 函数。

### 一次 指令进 system message

最后一个成员把 instructions 塞进去 —— 模型看到。

### 一次 一次工具调用结束

stop_after_tool_call 为真就停 —— 不回模型。

### 一次 approval 判定

approval_type 决定要确认还是只审计 —— 控制流。

### 一次 缓存开关

cache_results 为真才走缓存 —— 否则不查。

### 一次 TTL 到期

cache_ttl 过期 —— 重新执行。

### 一次 生命周期缓存

捕获状态的对象走 _get_lifetime_cache —— 随对象死活。

## 边界与常见误解

- 不是副作用声明必填：has_side_effects 是 opt-in，None 表示 undeclared。
- 不是 schema 每次现算：按 (class, callable identity, name, strict) 缓存，返回副本。
- 不是 instructions 每个成员都发：只有最后一个成员发，且通过 exposed <= present 检查。
- 不是框架注入参数进 schema：agent / team / run_context / 媒体参数被剔除。

- 不是所有工具都有副作用声明：None 表示 undeclared。
- 不是 schema 共享：每次返回隔离副本。
- 不是 instructions 每成员重复：只在最后一个成员发。
- 不是注入参数进 schema：被 _reserved_names 剔除。

- 不是缓存是所有值的：媒体不进缓存文件。
- 不是旧缓存可读：版本不对直接丢弃。
- 不是每次 introspection 都成功：失败会重放。

- 不是所有 toolkit 都有 instructions：_emits_toolkit_instructions 决定。

- 不是所有工具都能被模型看见：白黑名单过滤。
- 不是所有函数都是 Toolkit 成员：也可以单独注册。
- 不是说明来自每个成员：只有最后一个发。

- 不是 introspection 必成功：失败会重放一次。

- 不是所有参数都能被模型看到：框架注入的会被剔。
- 不是 schema 缓存能改写：返回的是副本。
- 不是缓存文件里有媒体：媒体不进。

- 不是旧格式缓存可迁移：直接丢弃重算。

- 不是每个 toolkit 成员都被发说明：按 exposed 判定。

- 不是每个工具都要确认：requires_confirmation 为假就直接调。
- 不是审批只有一种：required 与 audit 两档。
- 不是 TTL 忽略：过期就重算。
