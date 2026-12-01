---
project: ag2
feature: function-tool
title: 函数工具注册与 schema 生成
page_type: feature
schema_version: 1
refs:
  - path: ag2/tools/final/function_tool.py
    symbols: [FunctionTool, FunctionToolSchema, tool, register, schemas]
  - path: ag2/tools/tool.py
    symbols: [Tool, register]
---
## 一句话职责

把普通 Python 函数包装成 `FunctionTool`：用 `fast_depends` 反射函数签名生成 JSON Schema，把依赖注入、超时与逐工具中间件挂在工具上，并向模型暴露稳定的 `FunctionToolSchema`。

## 机制是什么

**经典 AutoGen 的 `register_function` 在本仓不存在。** v1 的做法是「装饰器 + 显式传参」：`@tool` 把函数变成 `FunctionTool`，然后由 `Agent(tools=[...])` 或 `AgentRun` 的 `additional_tools` 带入回合。所有工具都继承抽象基类 `Tool`（`ag2/tools/tool.py` 的 `class Tool(ABC)`），提供 `schemas(context)` 与 `register(stack, context, middleware=...)` 两个方法——**「声明能力」与「挂载运行时处理器」分离**。

**`FunctionTool` 的核心是「元信息 + 可调用模型」二元组。**
- `FunctionToolSchema(ToolSchema)`：`type="function"`（`init=False`，不可覆盖）、`function: FunctionDefinition`、`defer_loading`；`FunctionDefinition.__post_init__` 弹出 `parameters["title"]`，因为 JSON Schema 顶层 title 对工具参数没有意义；
- `FunctionTool.__init__` 接收 `CallModel`（`fast_depends.core` 已编译的调用模型）、`name` / `description` / `schema` / `timeout` / `middleware`；
- `source` 属性拼出 `function:{module}:{qualname}:{name}`——这是工具实现的稳定标识，审批中间件用它做 always 授权的粒度。

**`tool()` 装饰器是工厂。** 它先查 `type(f).__ag2_tool_refusal__`：一个可调用但不想被当工具的对象通过类型属性显式拒绝，报错信息直接给出修复提示；否则 `build_model(f, sync_to_thread=..., serialize_result=False)` 编译调用模型，再用 `name or f.__name__`、`description or f.__doc__ or ""`、`_normalize_parameters(schema, call_model)` 组装 `FunctionTool`。

## 怎么实现的

`_normalize_parameters`（`_normalize_parameters` 定义处）是 schema 生成的关键：
- 显式传了 `schema` 就原样使用；
- 否则 `get_schema(call_model, exclude=(CONTEXT_OPTION_NAME,))`——把注入用的 `context` 参数从对外 schema 中排除；
- 无参函数会生成 `{"type": "null"}`，这对部分供应商的 `parameters` 是非法 JSON Schema，于是退回 `{"type": "object", "properties": {}}`；
- `**kwargs` 被 fast-depends 当作普通字段，会生成多余属性，于是 `generated["properties"].pop(kwargs_name)` 并设置 `additionalProperties` 为 True，与运行时行为一致。

`with_middleware` 用 `deepcopy(self)` 返回新工具并把中间件前插——docstring 明说："Does not modify the original tool." 但 `middleware` 属性的 docstring 警告："Registering a tool deep-copies it, which duplicates a class-based hook while leaving a plain function shared. State that several tools must share belongs in `context.dependencies`, not on the hook."——**中间件状态共享要用 context，不能靠对象**。

`register`（`register` 定义处）把工具挂到 `ToolExecutor` 建立的事件订阅上：工具自己的 `ToolCallEvent`（按 name 匹配）由 `call()` 处理，最终发 `ToolResultEvent` / `ToolErrorEvent`；`timeout` 由 `_validate_timeout` 校验，覆盖函数与依赖解析，到期返回 `ToolErrorEvent`，取消同步工具的 await 不会停掉 worker 线程。

## 关键取舍

**源码事实：** `ag2/tools/final/function_tool.py`（273 行）定义 `class FunctionToolSchema(ToolSchema)`（`type: str = field(default="function", init=False)`）、`class FunctionTool(Tool)`（`source` 属性拼 `function:{module}:{qualname}:{name}`；`middleware` docstring 警告 deepcopy 导致类中间件副本）、`tool()`（docstring "Expose a function as a tool, with an optional per-invocation timeout"，`__ag2_tool_refusal__` 显式拒绝、`build_model(f, sync_to_thread=..., serialize_result=False)`）、`_normalize_parameters`（无参退回 object、`**kwargs` pop）；`ag2/tools/tool.py` 定义 `class Tool(ABC)`（`schemas` / `register`）。

**架构推论：** 「schema 排除 context 参数」把依赖注入细节挡在模型协议之外，模型看到的只有业务参数。

**架构推论：** 「深拷贝工具、共享用 context」是明确的取舍：工具可独立配置，跨工具状态走显式通道。

**架构推论：** 「无参函数退回空 object schema」是对供应商兼容性的务实妥协——正确性与可调用性冲突时优先可调用。

**而有一处主核明显更强：**「工具/函数的签名与版本要能被查询」。PG 的 `pg_proc` 记录函数签名与属性，`FunctionToolSchema` 只在运行时对象里——**注册了哪些工具、参数 schema 是什么、版本几何，运行时不可枚举**。

对 agent 工程的四条启示：其一，函数到工具用反射生成 schema，避免手写漂移。其二，依赖注入参数不暴露给模型。其三，跨工具共享状态放显式 context。其四，显式拒绝机制能给出可读错误。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `ag2/tools/final/function_tool.py` | `FunctionTool` | 函数工具实现 |
| `ag2/tools/final/function_tool.py` | `FunctionToolSchema` | 对外能力声明 |
| `ag2/tools/final/function_tool.py` | `tool` | 装饰器工厂 |
| `ag2/tools/final/function_tool.py` | `schemas` | 返回工具 schema |
| `ag2/tools/final/function_tool.py` | `register` | 挂载运行时处理器 |
| `ag2/tools/tool.py` | `Tool` | 工具抽象基类 |

## 参考

- [AG2 源码：function_tool.py](https://github.com/ag2ai/ag2/blob/main/ag2/tools/final/function_tool.py)
- [fast-depends 文档](https://github.com/lancercld/fast-depends)
- [Understanding JSON Schema](https://json-schema.org/understanding-json-schema/)
- [PostgreSQL pg_proc 文档](https://www.postgresql.org/docs/current/catalog-pg-proc.html)

## 与主核 / AI 的关系

`FunctionTool` 的注册与 schema 生成与主核（多模态数据库内核）在「**可调用单元怎么声明自己**」这个问题上同构。

**其一，schema 生成对应函数签名目录。** `get_schema(call_model, exclude=(CONTEXT_OPTION_NAME,))` 从 Python 函数反射出参数 schema，与主核从函数签名生成函数目录同构——**声明从代码派生，避免手写漂移**。PG 的 `pg_proc` 可查询每个函数的参数类型，`FunctionToolSchema` 没有运行时可查询的等价物。

**其二，注入参数排除对应系统列。** `context` 参数从对外 schema 中排除，与主核对外隐藏内部系统列同构——**内部设施不暴露给调用方**。

**其三，深拷贝注册对应连接会话隔离。** 工具注册时 deepcopy、跨工具状态走 `context.dependencies`，与主核连接会话各自持有状态同构——**共享必须显式，不能靠隐式对象身份**。

**其四，显式拒绝对应权限检查。** `__ag2_tool_refusal__` 让不想被当工具的对象明确拒绝，与主核调用前权限检查同构——**非法调用要在入口给出可读错误**。

**而有一处主核明显更强：「注册项要能被枚举和审计」。** PG 有 `pg_proc`、`pg_settings.source`、函数属性系统表，ag2 的工具只在运行时对象里——**有哪些工具、参数如何、版本几何，必须能回答**。

对 agent 工程的四条启示：其一，函数到工具用反射生成 schema。其二，依赖注入参数不暴露给模型。其三，跨工具共享状态放显式 context。其四，显式拒绝机制能给出可读错误。
