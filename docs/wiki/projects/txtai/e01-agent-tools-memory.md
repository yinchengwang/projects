---
project: txtai
feature: agent-tools-memory
title: Agent 工具、记忆与后端适配
page_type: feature
schema_version: 1
refs:
  - path: src/python/txtai/agent/base.py
    symbols: [Agent, prompt, instructions]
  - path: src/python/txtai/agent/factory.py
    symbols: [ProcessFactory, resolve]
  - path: src/python/txtai/agent/tool/base.py
    symbols: [Tool, forward]
---
## 一句话职责

`Agent` 把「LLM 循环 + 工具集 + 会话记忆 + 提示模板」装配成一个可反复调用的智能体，`ProcessFactory` 在 smolagents / pydantic 等后端间选择并把工具转换成后端格式，而 `Tool` 是一个不依赖任何 Agent 框架的四字段契约（name/description/inputs/output + `forward()`）。

## 机制是什么

**`Agent` 类 docstring 先声明适用边界**：`An agent automatically creates workflows to answer multi-faceted user requests. Agents iteratively prompt and/or interface with tools to step through a process and ultimately come to an answer for a request.` 紧接着一段非常务实的劝退：`Agents excel at complex tasks where multiple tools and/or methods are required. They incorporate a level of randomness similar to different people working on the same task. When the request is simple and/or there is a rule-based process, other methods such as RAG and Workflows should be explored.`——官方明确告诉用户「简单请求用 RAG，规则流程用 Workflow，别上来就用 Agent」。

**构造函数的兼容与扩展处理有三步**。第一步 `if "max_iterations" in kwargs: kwargs["max_steps"] = kwargs.pop("max_iterations")`，把旧参数名迁移到新名。第二步 `if "instructions" in kwargs: kwargs["instructions"] = self.instructions(kwargs)`，`instructions()` 的 docstring 是 `Reads and formats custom instructions. Supports agents.md files.`——若 `instructions` 的值是文件路径且 `os.path.isfile(path)` 为真，则读全文并返回 `f"\nBelow is a set of general instructions to follow:\n\n{f.read()}"`，否则原样返回（可理解为直接传字符串指令）。第三步 `self.process = ProcessFactory.create(kwargs)`，并把 `self.tools = self.process.tools` 暴露出来。

**记忆是「按 session 分桶的定长 deque」**：`self.memory = {}`、`self.window = memory`（构造参数 `memory` 表示保留多少轮）。`__call__(text, maxlength=8192, stream=False, session=None, reset=False, **kwargs)` 里 `if self.window and (session not in self.memory or reset): self.memory[session] = deque(maxlen=self.window)`——**只有 `window` 非空才建记忆**，`reset=True` 会重建。运行完 `output = self.process.run(self.prompt(text, session), stream=stream, **kwargs)` 后 `if session in self.memory: self.memory[session].append((text, output))`。`session=None` 时所有调用共享同一个桶，docstring 明确 `session: session id for stored memory, defaults to None which shares all memory`。

**提示模板用 Jinja2 沙箱环境**：`self.template = SandboxedEnvironment().from_string(template if template else ...)`，默认模板原文包含 `{{ text }}`、`{% if memory %}`、`Use the following conversation history to help answer the question above.`、`If the history is irrelevant, forget it and use other tools to answer the question.`。构造函数 docstring 要求「must include `{{ text }}` and `{{ memory }}` placeholders」。`prompt()` 把记忆格式化为 `User: {request}\nAssistant: {output}` 并用 `"\n\n".join(memory)` 拼接，再 `self.template.render(text=text, memory=memory)`——**是否使用历史由提示词里的 `{% if memory %}` 与那句「无关就忘掉」共同决定，程序不做相关性判断**。

## 怎么实现的

**`ProcessFactory.create(config)` 是后端分派器**：`backend = config.pop("backend", "smolagents")`，默认走 smolagents。若 `backend == "smolagents"` 则 `return SmolagentsProcess.create(config)`，注释 `# smolagents converts tools to its own format`——这条路径特殊，因为 smolagents 自己管理模型与工具转换。其他后端先 `model = config.pop("model", config.pop("llm", None))` 兼容 `llm` 旧名，`tools = ToolFactory.create(config)` 生成统一工具列表；`backend == "pydantic"` 则 `return PydanticProcess(model, tools, **config)`；否则 `return ProcessFactory.resolve(backend, model, tools, config)`。`resolve()` 用 `Resolver()(backend)(model, tools, **config)` 解析自定义后端类，失败时 `raise ImportError(f"Unable to resolve agent backend: '{backend}'") from e`。

**`SmolagentsProcess.create(config)` 展示了「后端适配」的真实形态**：顶部条件导入 `from smolagents import CodeAgent, ToolCallingAgent` 与本地 `PipelineModel`、`SmolagentsTool`，失败置 `SMOLAGENTS = False`；构造时先检查依赖，再 `constructor = ToolCallingAgent`，若 `config.pop("method", None) == "code"` 则换成 `CodeAgent`；模型 `model = config.pop("model", config.pop("llm", None))`，dict 时 `PipelineModel(**model)` 否则 `PipelineModel(model)`；工具 `tools = [SmolagentsTool.create(tool) for tool in ToolFactory.create(config, SmolagentsTool.DEFAULTS, SmolagentsTool.mcp)]`；最后 `return constructor(tools=tools, model=model, **config)`。

**`Tool` 基类是一个 59 行的纯契约**。类字段注解 `name: str`、`description: str`、`inputs: dict`、`output: str`；docstring 原文 `A tool has a name, description, inputs and an output type. Calling a tool runs its forward method.` 与关键的一句 `This class doesn't depend on an agent framework. Each agent backend converts tools to its own format.`——这是 txtai Agent 设计的核心：**工具契约与后端解耦**。`__init__` 遍历 `[("name", str), ("description", str), ("inputs", dict), ("output", str)]`，用 `getattr(self, name, None)` 与 `isinstance(value, types)` 校验，类型错则 `raise TypeError(f"Attribute {name} should have type {types.__name__}, got {type(value).__name__} instead.")`。docstring 说明 `Subclasses set the name, description, inputs and output attributes before calling this method.`

**`Tool.__call__` 支持两种传参形态**：普通位置/关键字参数，或「单个 dict 且所有键都在 `self.inputs` 中」。代码是 `if len(args) == 1 and not kwargs and isinstance(args[0], dict) and all(key in self.inputs for key in args[0]): args, kwargs = (), args[0]`，然后 `return self.forward(*args, **kwargs)`。`forward()` 本身只 `raise NotImplementedError`，docstring `Runs the tool logic. Subclasses must implement this method.`

**工具生态由 `ToolFactory` 提供**：`DEFAULTS` 字典列出 `bash`、`edit`、`glob`、`grep`、`question`、`read`、`todowrite`、`websearch`、`write` 九个内置工具（按名称排序），并有兼容映射 `DEFAULTS["webview"] = DEFAULTS["read"]`。`create()` 支持三种输入：Tool 实例、含 `name`/`description`/`inputs`/`output`/`target` 的 dict、以及工具别名字符串；还可接收 `defaults`（后端提供的额外工具）和 `mcp`（加载 MCP server 工具的函数）。

## 关键取舍

**源码事实：** `src/python/txtai/agent/base.py`（142 行）的 docstring 明确 `When the request is simple and/or there is a rule-based process, other methods such as RAG and Workflows should be explored.`；`if "max_iterations" in kwargs: kwargs["max_steps"] = kwargs.pop("max_iterations")`；记忆创建条件 `if self.window and (session not in self.memory or reset): self.memory[session] = deque(maxlen=self.window)`；默认模板含原文 `If the history is irrelevant, forget it and use other tools to answer the question.`。`src/python/txtai/agent/factory.py`（68 行）的默认后端 `config.pop("backend", "smolagents")`，自定义走 `Resolver()(backend)(model, tools, **config)`。`src/python/txtai/agent/tool/base.py`（59 行）的 docstring 原文 `This class doesn't depend on an agent framework. Each agent backend converts tools to its own format.`，字段校验遍历 `[("name", str), ("description", str), ("inputs", dict), ("output", str)]`，`forward()` 只抛 `NotImplementedError`。

**架构推论：** 「工具契约与后端解耦」让同一批工具能在 smolagents、pydantic 与自定义后端间复用，代价是每个后端都要写一层转换（`SmolagentsTool.create`、`PydanticTool` 等）。

**架构推论：** 「记忆交给 Jinja2 模板决定是否使用」把相关性判断外包给 LLM，程序只负责容量与格式化；好处是灵活，坏处是 `{% if memory %}` 为真时整段历史都进提示词，没有检索式记忆筛选。

**架构推论：** 「session 默认 None 共享全部记忆」降低了单用户使用门槛，但多租户场景必须显式传 session，否则会话串味——这是默认值便利性与隔离性的典型冲突。

**架构推论：** 「旧参数名即时迁移」让 `max_iterations` → `max_steps` 的 API 演进不破坏用户代码；`ToolFactory` 的 `webview → read` 别名同理，说明这个项目对向后兼容有明确纪律。

**而有一处主核明显更强：** 主核 `engine/db/` 的会话与事务状态是可查询、有边界的：`engine/db/src/txn/mvcc.c` 的 `mvcc_snapshot(t, my_xid, snap)` 固定可见集合，`db.h` 明确 xid 必须显式传参、入口成对 `latch_lock()`/`latch_unlock()`，WAL 保证崩溃恢复。txtai 的 `self.memory` 是进程内 dict，`reset` 只是重建 deque，Agent 进程重启后会话记忆全部丢失，也没有「这次回答用了哪几轮历史、工具调用了什么」的审计视图。agent 系统要长期运行，必须补上主核级别的状态持久化与可观测性。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/python/txtai/agent/base.py` | `Agent` | Agent 门面与记忆管理（142 行） |
| `src/python/txtai/agent/base.py` | `prompt` / `instructions` | 提示渲染与 agents.md 读取 |
| `src/python/txtai/agent/factory.py` | `ProcessFactory` / `resolve` | 后端选择与自定义解析（68 行） |
| `src/python/txtai/agent/tool/base.py` | `Tool` / `forward` | 框架无关工具契约（59 行） |
| `src/python/txtai/agent/tool/factory.py` | `ToolFactory` | 九种默认工具与三种创建形态 |

## 参考

- [txtai 源码仓库](https://github.com/neuml/txtai)
- [txtai Agent 文档](https://docs.txtai.io/latest/agents)
- [Model Context Protocol 官方规范](https://modelcontextprotocol.io/introduction)

## 与主核 / AI 的关系

txtai 的 Agent 是应用层编排，主核 `engine/db/` 是它下面那层可靠存储。主核提供 WAL、MVCC、catalog、buffer pool 与分层门禁，所有状态变更有事务边界和可见性规则；Agent 把这些能力通过 `ToolFactory.DEFAULTS` 的 `read`/`write`/`glob`/`grep`/`bash` 等工具间接使用，但工具本身不感知事务。

**逐项对照：** `Agent.memory` 的 session 分桶对应主核的会话/事务上下文，但主核的 xid 显式传参、不藏进共享对象，txtai 用 `session=None` 默认值共享，隔离性弱；`Tool` 的四字段契约对应主核公开 API 前缀 `db_<模态>_<动作>` 的规范性——都是「让实现可替换」的契约层；`ProcessFactory.resolve` 对应主核 `Resolver` 与 SPI 注册；`ToolFactory.DEFAULTS` 的九个工具对应主核的模态函数族，但主核有 `tools/check_deps.sh` 保证依赖方向，txtai 的工具可任意互相调用。`Agent.reset` 清空记忆对应事务回滚，但粒度是「整个 session」而非单步。

对 agent 工程最直接的五条启示。其一，**工具契约必须与框架解耦**（`Tool` 不依赖 smolagents/pydantic），否则切换后端就要重写工具；其二，**官方要敢写「什么时候别用 Agent」**，简单请求走 RAG、规则流程走 Workflow；其三，**会话隔离要显式**（session id 不应默认共享），否则多租户串味；其四，**旧参数与别名要即时迁移**，API 演进不破坏既有调用；其五，**记忆与工具调用需要持久化和审计**——agent 应借鉴主核 WAL + MVCC 的思路，至少记录「用了哪几轮历史、调了哪些工具、结果是否提交」，而不是进程内 dict 一丢了之。
