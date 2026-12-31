---
project: ag2
feature: function-tool
title: 函数工具注册与 schema 生成
page_type: feature
schema_version: 2
refs:
  - path: ag2/tools/final/function_tool.py
    symbols: [FunctionTool, FunctionToolSchema, tool, register, schemas]
  - path: ag2/tools/tool.py
    symbols: [Tool, register]
---

<figure class="wiki-viz" data-viz="ag2-b01-function-tool" data-kind="flow-chart" data-title="AG2 函数工具注册与 schema 生成：FunctionTool 与反射"></figure>

## 一句话职责

把普通 Python 函数包装成 `FunctionTool`：用 `fast_depends` 反射函数签名生成 JSON Schema，把依赖注入、超时与逐工具中间件挂在工具上，并向模型暴露稳定的 `FunctionToolSchema`。

## 机制是什么

**经典 AutoGen 的 `register_function` 在本仓不存在。** v1 的做法是「装饰器 + 显式传参」：`@tool` 把函数变成 `FunctionTool`，然后由 `Agent(tools=[...])` 或 `AgentRun` 的 `additional_tools` 带入回合。所有工具都继承抽象基类 `Tool`（`ag2/tools/tool.py` 的 `class Tool(ABC)`），提供 `schemas(context)` 与 `register(stack, context, middleware=...)` 两个方法——**「声明能力」与「挂载运行时处理器」分离**。

**`FunctionTool` 的核心是「元信息 + 可调用模型」二元组。**
- `FunctionToolSchema(ToolSchema)`：`type="function"`（`init=False`，不可覆盖）、`function: FunctionDefinition`、`defer_loading`；`FunctionDefinition.__post_init__` 弹出 `parameters["title"]`，因为 JSON Schema 顶层 title 对工具参数没有意义；
- `FunctionTool.__init__` 接收 `CallModel`（`fast_depends.core` 已编译的调用模型）、`name` / `description` / `schema` / `timeout` / `middleware`；
- `source` 属性拼出 `function:{module}:{qualname}:{name}`——这是工具实现的稳定标识，审批中间件用它做 always 授权的粒度。

**`tool()` 装饰器是工厂。** 它先查 `type(f).__ag2_tool_refusal__`：一个可调用但不想被当工具的对象通过类型属性显式拒绝，报错信息直接给出修复提示；否则 `build_model(f, sync_to_thread=..., serialize_result=False)` 编译调用模型，再用 `name or f.__name__`、`description or f.__doc__ or ""`、`_normalize_parameters(schema, call_model)` 组装 `FunctionTool`。

### 为什么表单化 schema

从函数签名派生 —— 避免手写漂移。

### 为什么用 fast_depends 反射

从签名生成 JSON schema —— 不手写。

### 为什么 source 是稳定标识

审批中间件按它授权 —— 粒度。

### 为什么把上下文参数排除

模型不该知道注入细节 —— 只给业务参数。

### 为什么工具可被 deepcopy

要独立配置 —— 不共享对象。

### 为什么分声明与挂载

模型协议与运行时订阅是两件事 —— 分开。

### 为什么中间件预插

先跑新挂的 —— 顺序。

### 为什么用反射生成 schema

函数签名就是真相 —— 不重复声明。

### 为什么 time out 在工具层

不同工具不同代价 —— 粒度。

### 为什么中间件是链

多个横切 —— 一层层包。

### 为什么用共享 context 而不是对象

deepcopy 会复制 —— 共享要显式。

## 怎么实现的

`_normalize_parameters`（`_normalize_parameters` 定义处）是 schema 生成的关键：
- 显式传了 `schema` 就原样使用；
- 否则 `get_schema(call_model, exclude=(CONTEXT_OPTION_NAME,))`——把注入用的 `context` 参数从对外 schema 中排除；
- 无参函数会生成 `{"type": "null"}`，这对部分供应商的 `parameters` 是非法 JSON Schema，于是退回 `{"type": "object", "properties": {}}`；
- `**kwargs` 被 fast-depends 当作普通字段，会生成多余属性，于是 `generated["properties"].pop(kwargs_name)` 并设置 `additionalProperties` 为 True，与运行时行为一致。

`with_middleware` 用 `deepcopy(self)` 返回新工具并把中间件前插——docstring 明说："Does not modify the original tool." 但 `middleware` 属性的 docstring 警告："Registering a tool deep-copies it, which duplicates a class-based hook while leaving a plain function shared. State that several tools must share belongs in `context.dependencies`, not on the hook."——**中间件状态共享要用 context，不能靠对象**。

`register`（`register` 定义处）把工具挂到 `ToolExecutor` 建立的事件订阅上：工具自己的 `ToolCallEvent`（按 name 匹配）由 `call()` 处理，最终发 `ToolResultEvent` / `ToolErrorEvent`；`timeout` 由 `_validate_timeout` 校验，覆盖函数与依赖解析，到期返回 `ToolErrorEvent`，取消同步工具的 await 不会停掉 worker 线程。

### 为什么无参退回空 object

正确性与可调用性冲突时优先可调用 —— 兼容性妥协。

### 为什么有 __ag2_tool_refusal__

显式拒绝 —— 可读错误。

### 为什么 register 走事件订阅

与事件总线一致 —— 统一。

### 为什么用 pop 处理 kwargs

fast-depends 当普通字段 —— 要删。

### 为什么用 get_schema

fast-depends 的接口 —— 生成 JSON schema。

### 为什么用 fast_depends.build_model

编译调用模型 —— 一次。

### 为什么用 deepcopy 复制工具

独立配置 —— 不变原对象。

### 为什么用 ToolExecutor 订阅

事件总线统一 —— 与流一致。

### 为什么用 __post_init__ 删 title

构造时清理 —— 不留噪音。

### 为什么 _normalize_parameters 在装饰器里

生成 schema 是装饰时的工作 —— 一次。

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

## 先讲个场景

### 场景一：装饰器把函数变工具

@tool 把函数变成 FunctionTool —— 再由 Agent(tools=[...]) 或 additional_tools 带入回合。

### 场景二：声明与挂载分开

Tool 基类给 schemas(context) 与 register(stack, context, middleware=...) —— 两个方法各管一件事。

### 场景三：schema 从签名反射

get_schema(call_model, exclude=(CONTEXT_OPTION_NAME,)) —— 注入参数被排除。

### 场景四：无参函数的兼容性

生成 {"type": "null"} 对部分供应商非法 —— 退回空 object schema。

### 场景五：超时可以设在工具上

timeout 覆盖函数与依赖解析 —— 到期返回 ToolErrorEvent。

### 场景六：**kwargs 要特殊处理

fast-depends 当它普通字段 —— pop 掉并设 additionalProperties。

### 场景七：显式 schema 可以覆盖

schema 参数给了就以它为准 —— 不反射。

### 场景八：工具可以同步或异步

sync_to_thread 参数决定 —— 同步可走线程。

### 场景九：function_tool.py 273 行

文件不长 —— 一个类一个 schema 加装饰器。

### 场景十：中间件在注册时挂

register(stack, context, middleware=...) —— 挂到订阅。

### 场景十一：approval 用 source 粒度

审批中间件用 source 做 always 授权 —— 稳定标识。

### 场景十二：context.dependencies 做共享

跨工具共享状态放这里 —— 不放 hook 上。

### 场景十三：schema 处理有三条支路

显式 schema、反射 schema、无参退回 —— 三条。

## 数据结构长什么样

### FunctionToolSchema

type="function"（init=False，不可覆盖）、function: FunctionDefinition、defer_loading。

### FunctionTool 的构造参数

CallModel（fast_depends.core 已编译的调用模型）、name、description、schema、timeout、middleware。

### source 属性

function:{module}:{qualname}:{name} —— 稳定标识，审批中间件按它做粒度。

### Tool 基类的两个方法

schemas(context) 与 register(stack, context, middleware=...) —— 抽象接口。

### FunctionDefinition

__post_init__ 弹出 parameters["title"] —— 顶层 title 无意义。

### ToolCallEvent

按 name 匹配 —— 由 call() 处理。

### 为什么 FunctionTool 是 Tool 的子类

统一接口 —— 所有工具都继承 Tool。

### 为什么 CallModel 是编译过的

build_model 编译一次 —— 调用时不必重新反射。

### 为什么 schema 可以显式传

不总是反射 —— 可以覆盖。

### 为什么有 defer_loading

延迟加载 —— 一个开关。

### 为什么有 AdditionalProperties

**kwargs 的处理结果。

### 为什么 ToolErrorEvent 存在

失败也走事件 —— 与工具结果对称。

### 为什么 _normalize_parameters 是独立函数

schema 处理要测试 —— 单独。

### 为什么有 exclude 参数

把注入参数剔掉 —— 给 get_schema。

### 为什么有 CONTEXT_OPTION_NAME

注入的 context 参数名 —— 常量。

### 为什么有 middleware 参数

register 时可传 —— 逐工具中间件。

### 为什么有 serialize_result 开关

结果要不要序列化 —— 配置。

### 为什么 deploy 要 defer_loading

延迟加载 —— 先声明后加载。

### 为什么 FunctionDefinition 单独一个类

函数定义 —— 一个对象。

### 为什么 __post_init__ 要弹 title

顶层的 title 对参数没意义 —— 删。

### 为什么需要 __ag2_tool_refusal__

显式拒绝 —— 一个类型属性。

### 为什么 schema 要可传

支持手工 schema —— 不必须反射。

### 结构小结

Tool 抽象基类、FunctionTool 元信息与调用模型、FunctionToolSchema 对外声明、ToolCallEvent 与 ToolResultEvent —— 一对工具出入口。

### 为什么 schema 是 FunctionDefinition

函数定义对象 —— 不是裸 dict。

### 为什么有 name 与 description

模型按它们选工具 —— 元信息。

### 为什么 timeout 在工具上

按工具设超时 —— 粒度。

### 为什么 middleware 是列表

多个中间件 —— 链。

### 为什么 fields 有 default

description 有默认 —— docstring。

### 为什么有 name 默认值

name or f.__name__ —— 回退。

### 为什么 schema 可以是 None

不传就反射 —— 可选。

### 为什么 timeout 是 Optional

可以不设 —— 无限等。

### 为什么 middleware 默认空

没有就是空列表 —— 可选。

### 为什么 schemas 返回列表

一个工具可能多个 schema —— 列表。

### 为什么 register 收 stack

作用域退出要解绑 —— 栈参数。

### 为什么有些工具没有 schema

不是每个工具都暴露参数 —— 可空。

### 为什么 FunctionTool 带 timeout

调用要设超时 —— 一个字段。

### 为什么 class 是 Tool 的子类

统一注册接口 —— 同一类层次。


### 为什么 ToolExecutor 要订阅

工具的执行挂在事件流上 —— 工具调用也是事件。

### 为什么参数 schema 是「派生」而非「声明」

重复声明会漂移 —— 从签名派生同一。

### 为什么要把 title 弹掉

JSON Schema 顶层的 title 对工具参数没有意义 —— 噪音。

### 为什么 schema 要从 model_json_schema 而来

pydantic 与 fast-depends 共用一套 —— 一致。

## 一次操作里数据怎么变

### 一次 tool(f)

查 __ag2_tool_refusal__ → build_model 编译调用模型 → 组装 name/description/schema → FunctionTool。

### 一次 显式拒绝

type(f).__ag2_tool_refusal__ 存在则拒绝 —— 报错给修复提示。

### 一次 _normalize_parameters

显式 schema 原样用；否则 get_schema 排除 context；无参退回空 object；**kwargs 的 pop 掉并设 additionalProperties。

### 一次 中间件前插

with_middleware 用 deepcopy(self) 返回新工具 —— 原工具不变。

### 一次 register

挂到 ToolExecutor 的事件订阅：ToolCallEvent → call() → ToolResultEvent / ToolErrorEvent。

### 一次 超时

timeout 到期返回 ToolErrorEvent —— 取消 await 不会停 worker 线程。

### 一次 调用 call()

按 name 匹配 ToolCallEvent —— 函数被调用。

### 一次 返回结果

发 ToolResultEvent —— 一次调用结束。

### 一次 出错

发 ToolErrorEvent —— 包括超时。

### 一次 _validate_timeout

校验 timeout 的合法性 —— 先验。

### 一次 取消 await

同步工具的 worker 线程不会被停 —— 只是不等了。

### 一次 注册时 deepcopy

工具被深拷贝 —— 中间件副本。

### 一次 build_model

编译调用模型 —— 一次编译。

### 一次 无参函数

退回空 object schema —— 兼容。

### 一次 **kwargs 被 pop

从 properties 里删 —— 消失。

### 一次 additionalProperties

设为 True —— 与运行时一致。

### 一次 title 被弹掉

FunctionDefinition.__post_init__ —— 顶层 title 删。

### 一次 middleware 前插

with_middleware 把新中间件插到最前面 —— 先执行。

### 一次 调用结果

ToolResultEvent —— 发给流。

### 一次 工具抛错

ToolErrorEvent —— 带错误。

### 一次 一个工具被注册

register 把处理器挂到流 —— 一个事件源。

### 一次 匹配 ToolCallEvent

name 对上就调 call() —— 匹配机制。

### 一次 timeout 校验

_validate_timeout —— 不合法就报错。

### 一次 属性 source 被拼出

function:module:qualname:name —— 四个片段。

### 一次 一次成功调用

call() 拿到结果 → ToolResultEvent —— 发出去。

### 一次 一次拒绝

__ag2_tool_refusal__ 阻断 —— 报错。

### 一次 subscribe 注册

工具订阅自己的 ToolCallEvent —— 按 name。

### 一次 事件流里的 ToolErrorEvent

错误也要通知流 —— 统一通道。

### 一次 函数被装饰

@tool 应用 —— 返回 FunctionTool。

### 一次 agent tools 列表

Agent(tools=[...]) —— 带入回合。

### 一次 中间件链

with_middleware 前插 —— 新中间件先跑。

### 一次 注册一次

register 挂到 ToolExecutor 的事件订阅。

### 一次 一次依赖解析

与函数一起计入超时 —— 覆盖范围。

### 一次 一次 kwargs 的情形

properties 里被 pop —— 不看它。

### 一次 一次 schema 的手工指定

显式 schema 原样用 —— 不覆盖。

### 一次 ToolResultEvent 发出

成功结果 —— 事件。

### 一次 ToolErrorEvent 发出

失败结果 —— 事件。

### 一次 一次工具被调用

ToolCallEvent 按 name —— call()。

### 一次 工具被注册到流

register 挂 —— 一次。

## 边界与常见误解

- 不是 register_function 存在：经典 AutoGen 的 API 在本仓不存在。
- 不是 schema 共享给模型 include context：注入参数被排除。
- 不是 with_middleware 会改原工具：deepcopy 后返回新工具。
- 不是类 hook 共享：deepcopy 会让类中间件变成副本，共享状态应放 context.dependencies。

- 不是模型能看到 context：schema 里已排除。
- 不是中间件能改原工具：with_middleware 返回新工具。
- 不是函数能有任意签名：__post_init__ 会删 title。
- 不是 timeout 能停线程：只是不再等。

- 不是所有可调用都能当工具：有 __ag2_tool_refusal__ 的会拒绝。
- 不是 title 保留：post_init 会弹掉。
- 不是把对象传给多个工具共享状态：deepcopy 会复制。

- 不是 timeout 会终止执行：只是返回错误事件。

- 不是 Tool 是具体类：它是抽象基类。
- 不是函数名一定用原名：name 参数可以覆盖。
- 不是 description 必填：缺省用 docstring。

- 不是 schema 一定来自反射：显式给了就用它。

- 不是所有工具都能 defer_loading：缺省为假。
- 不是 tool 装饰器只能装饰函数：也可装饰实现了 __call__ 的对象。
- 不是返回值一定序列化：serialize_result 控制。

- 不是工具名必须是 Python 标识符：由 name 字段决定。

- 不是无参函数 schema 一定合法：要退回空 object。
- 不是 kwargs 会生成属性：会 pop 掉。
- 不是 tool 装饰器必须用于普通函数：callable 对象也行。

- 不是中间件自动共享：deepcopy 后是副本。
