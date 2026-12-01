---
project: r2r
feature: agent-tool-registry
title: Agent 工具注册与上下文注入
page_type: feature
schema_version: 1
refs:
  - path: py/core/base/agent/tools/registry.py
    symbols: [ToolRegistry, create_tool_instance]
  - path: py/core/agent/rag.py
    symbols: [RAGAgentMixin, R2RRAGAgent, format_search_results_for_llm]
---
## 一句话职责

自动发现内置与用户自定义工具，并在创建实例时注入上下文与格式化函数；RAG agent 按 token 预算裁剪工具结果。

## 机制是什么

**R2R 的 agent 能力靠「工具注册表」扩展**：`ToolRegistry` 在构造时扫描两个目录——内置 `tools/built_in/` 和用户目录（环境变量 `R2R_USER_TOOLS_PATH`，默认 `../docker/user_tools`），把 `Tool` 子类按 `tool_instance.name` 登记到字典。

**「用户工具优先」是查找顺序的关键**：`get_tool_class()` 先查 `_user_tools`，再查 `_built_in_tools`——**用户可以用同名工具覆盖内置实现**。

**`create_tool_instance()` 是「工具实例化 + 上下文注入」的统一入口**：创建实例后，若有 `llm_format_function` 属性就注入格式化函数，再 `set_context(context)`。

**RAG agent 侧负责「结果预算」**：`RAGAgentMixin.format_search_results_for_llm()` 按 `max_tool_context_length` 计算比例，把过长的上下文字符串按比例截断。

## 怎么实现的

`_discover_built_in_tools()` 用 `pkgutil.iter_modules([built_in_path])` 枚举模块，`importlib.import_module(f"built_in.{module_name}")`，再 `inspect.getmembers(module, inspect.isclass)` 找 `issubclass(obj, Tool) and obj.__module__ == module.__name__ and obj != Tool` 的类——**`obj.__module__` 检查排除 import 进来的外部类**。

```python
tool_instance = obj()
self._built_in_tools[tool_instance.name] = obj
```

**用实例化后的 `name` 作 key，但存的是类对象**——**延迟到真正使用时再实例化**。

`_discover_user_tools()` 扫描目录下 `.py` 文件（跳过下划线/点开头），`module_name = filename[:-3]`，用 `f"{user_tools_pkg_name}.{module_name}"` 导入。

`create_tool_instance()`：

```python
tool_instance = tool_class()
if hasattr(tool_instance, "llm_format_function"):
    tool_instance.llm_format_function = format_function
tool_instance.set_context(context)
return tool_instance
```

**`Tool.execute()` 要求 context 非空**，否则抛 `ValueError("Tool '...' requires context but none was provided")`——**强制工具在 agent 上下文中运行**。

`RAGAgentMixin._register_tools()` 遍历 `set(self.config.rag_tools)`，**用 set 去重工具名**；`tool_registry.create_tool_instance(tool_name, format_function, context=self)` 返回实例就 `_tools.append`，否则警告「Unknown tool requested」。

`format_search_results_for_llm()` 的预算裁剪：

```python
context = format_search_results_for_llm(results)
context_tokens = num_tokens(context) + 1
frac_to_return = self.max_tool_context_length / (context_tokens)
if frac_to_return > 1:
    return context
else:
    return context[: int(frac_to_return * len(context))]
```

**按 token 比例换算成字符比例截断**——**粗糙但有效**；`R2RRAGAgent` 的 `max_tool_context_length=20_000`，其他变体有 10_000 的。

## 关键取舍

**源码事实：** `py/core/base/agent/tools/registry.py`（196 行）`ToolRegistry` 用 `pkgutil.iter_modules` + `inspect.getmembers` 发现 `Tool` 子类，以实例化后的 `name` 为 key 存类对象；`get_tool_class` 先查 `_user_tools` 再查 `_built_in_tools`（用户覆盖内置）；`create_tool_instance` 注入 `llm_format_function` 并 `set_context`；用户工具目录来自 `R2R_USER_TOOLS_PATH` 或默认 `../docker/user_tools`。`py/core/agent/rag.py`（327 行）`RAGAgentMixin._register_tools` 用 `set(config.rag_tools)` 去重；`format_search_results_for_llm` 按 `max_tool_context_length / (num_tokens+1)` 比例截断字符串；`R2RRAGAgent` 默认预算 20_000。

**架构推论：** 「用户工具优先」让扩展点无需改内置代码——**覆盖是默认语义**。

**架构推论：** 「以实例 name 为 key 存类」让注册表不持有实例状态——**但同名工具无法共存，只能覆盖**。

**架构推论：** 「强制 context 非空」保证工具能访问 agent 状态——**但也让工具不能独立单测，必须造 context**。

**架构推论：** 「按比例字符截断」是 token 预算的近似实现——**可能切断 Markdown 结构或引用短 ID**，破坏格式。

**而有一处主核明显更强：「工具能力要能被探测与约束」。** R2R 的工具注册表只有 `name` / `description` / `parameters`，**没有 PG 的 `pg_am.amcanorder` 那种「这个访问方法支持什么操作」的能力标志**——**「工具能做什么、不能做什么」在主核是可查询的，R2R 只靠描述文本**。

对 agent 工程最直接的价值有五条。其一，**「注册表自动发现」**：agent 工具从目录自动加载。其二，**「用户覆盖内置」**：扩展点用命名空间优先级。其三，**「上下文注入」**：工具执行带 agent 状态。其四，**「结果预算裁剪」**：agent 工具输出要限量。其五，**「工具能力要可探测」**：agent 工具要有结构化能力标志。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `py/core/base/agent/tools/registry.py` | `ToolRegistry` | 内置/用户工具自动发现 |
| `py/core/base/agent/tools/registry.py` | `create_tool_instance` | 实例化 + 格式化函数/上下文注入 |
| `py/core/agent/rag.py` | `RAGAgentMixin` | RAG 工具注册与结果预算 |
| `py/core/agent/rag.py` | `R2RRAGAgent` | 非流式 RAG agent |
| `py/core/agent/rag.py` | `format_search_results_for_llm` | 按 token 比例截断上下文 |

## 参考

- [R2R 源码仓库](https://github.com/SciPhi-AI/R2R)
- [R2R 源码：py/core/base/agent/tools/registry.py](https://github.com/SciPhi-AI/R2R/blob/main/py/core/base/agent/tools/registry.py)
- [R2R 源码：py/core/agent/rag.py](https://github.com/SciPhi-AI/R2R/blob/main/py/core/agent/rag.py)
- [Model Context Protocol 工具规范](https://modelcontextprotocol.io/docs/concepts/tools)

## 与主核 / AI 的关系

R2R 的工具注册表与主核在「**能力如何被发现与约束**」这个问题上同构。

**「工具注册表自动发现」对应 PG 的 `pg_proc` 系统表**——**可调用对象集中登记、按名字查找**。

**「用户覆盖内置」对应 PG 的 `search_path` 优先级**——**同名对象按路径顺序解析**。

**「上下文注入」对应 PG 函数的 `SECURITY DEFINER` 与当前会话状态**——**执行时携带调用者上下文**。

**「结果预算裁剪」对应 PG 的 `work_mem` / `statement_timeout`**——**限制单次操作的资源上限**。

**「工具能力要可探测」在主核里有教科书级对应：`pg_am.amcanorder` / `amcanorderbyop`**——**planner 据此判断索引能力**。R2R 工具只有自然语言描述，**没有结构化能力标志**。

对 agent 工程最直接的价值有五条。其一，**「注册表自动发现」**：工具从目录加载。其二，**「用户覆盖内置」**：命名空间优先级。其三，**「上下文注入」**：工具带 agent 状态。其四，**「结果预算裁剪」**：工具输出限量。其五，**「工具能力要可探测」**：用结构化能力标志。
