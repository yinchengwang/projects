---
project: agno
feature: tools
title: 工具注册与调用
page_type: feature
schema_version: 1
refs:
  - path: libs/agno/agno/tools/toolkit.py
    symbols: [Toolkit, _emits_toolkit_instructions]
  - path: libs/agno/agno/tools/function.py
    symbols: [Function, FunctionCall, ToolResult, execute]
---
## 一句话职责

把任意 Python callable 提升为带 JSON Schema、副作用声明、缓存与 HITL 协议的 `Function`，并由 `Toolkit` 统一注册与说明注入。

## 机制是什么

**工具系统是 Agno 生态最大的子系统（`tools/` 下 199 个 py 文件）。** 核心两个类：`Toolkit`（`tools/toolkit.py`，523 行）负责工具的收集、过滤、注册；`Function`（`tools/function.py`，3132 行）负责把单个 callable 变成模型可调用协议并执行它。

**`Function` 字段本身就是一份「工具协议」。** 除 `name` / `description` / `parameters`（JSON Schema）/ `strict` 外，还有：`has_side_effects`（注释写明「None = undeclared，which is what every toolkit shipped here reports: the trait is opt-in」）、`requires_confirmation`、`requires_user_input`、`external_execution`、`approval_type`（`required` / `audit`）、`stop_after_tool_call`、`show_result`、`cache_results` / `cache_ttl` / `cache_dir`、`tool_hooks`。**模型看到的是 schema，框架执行的是这一整套控制面**。

**`Toolkit` 的注册逻辑区分同步/异步。** `register` 用 `iscoroutinefunction` 自动检测，异步函数进 `async_functions` dict，同步进 `functions`；`include_tools` / `exclude_tools` 做白黑名单过滤；`requires_confirmation_tools` / `external_execution_required_tools` / `stop_after_tool_call_tools` 按名字批量打标。

**`FunctionCall` 与 `ToolResult` 是执行期的两个载体。** `FunctionCall`（第 2236 行）持有待调用的函数与参数；`ToolResult`（第 3123 行）承载执行结果，并可携带 images/videos/audios/files——**媒体不进缓存文件**（`_carries_media` 深度最多 32 层递归检测）。

## 怎么实现的

**schema 派生是「按身份缓存 + 每次返回隔离副本」。** `Function.from_callable` 的 docstring 原文：derivation 按 `(class, callable identity, name, strict)` 缓存，每次调用返回缓存模板的 isolated copy；携带捕获状态的可调用对象用与其生命周期绑定的缓存（`_get_lifetime_cache`），introspection 失败会重放（可能是瞬时的）。`_build_from_callable` 用 `signature(c)` + `get_type_hints(c)`，把 `agent` / `team` / `run_context` / 媒体参数从 type hints 中剔除——**框架注入的参数不进模型 schema**。

**缓存有格式版本号。** 文件顶部 `CACHE_FORMAT = 2`，注释写明「Bump this whenever the meaning of a stored value changes：entries written under any other version are discarded unread，which costs one re-execution and keeps a stale reading from reaching a model」。v1 存的是 hook 链的结果，v2 存入口函数自己的返回。

**工具说明（instructions）只由「最后一个成员」发。** `_emits_toolkit_instructions` 的 docstring 解释：guidance 属于所有成员之后，所以只有 `last_index.get(key) == index` 才发；且要检查 `exposed <= present`（本轮实际交付的函数集合覆盖 toolkit 全部函数），否则跳过并记录日志——**避免把用户没拿到的工具的说明塞给模型**。分组 key `_toolkit_key` 由 `(name, instructions, add_instructions, 同步函数集, 异步函数集)` 构成，注释解释了 deep_copy 后身份分裂的问题。

**执行链支持嵌套 hook。** `_build_entrypoint_args` 按名字/注解注入 `run_context` / `agent` 等；`_handle_pre_hook` / `_handle_post_hook` 与异步版构成 `execution chain`；`execute` / `aexecute` 是入口，`_execute` / `_aexecute` 是核心。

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
