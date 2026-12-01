---
project: camel
page_type: overview
display_name: CAMEL
repo: https://github.com/camel-ai/camel
license: Apache-2.0
language: Python
stars: 18049
stars_as_of: 2026-11-22
refs:
  - path: camel/agents/chat_agent.py
    symbols: [ChatAgent, step]
  - path: camel/societies/role_playing.py
    symbols: [RolePlaying, step]
  - path: camel/societies/workforce/workforce.py
    symbols: [Workforce, process_task]
  - path: camel/memories/agent_memories.py
    symbols: [ChatHistoryMemory, VectorDBMemory, LongtermAgentMemory]
  - path: camel/models/model_factory.py
    symbols: [ModelFactory, create]
  - path: camel/toolkits/function_tool.py
    symbols: [FunctionTool, get_openai_tool_schema]
---
## 一句话职责

CAMEL 是「多智能体角色扮演框架」：用两个 `ChatAgent` 配成用户/助手做循环对话，用提示词模板体系生成角色设定，用分层记忆与上下文构建器管理对话预算，再往上叠工具调用、模型适配、任务分解与 workforce 协作。

## 机制是什么

`camel/` 包下 500 个 py 文件、156934 行，规模分布很不均衡：`toolkits/` 121 文件 59196 行（几十个第三方工具集成）、`models/` 64 文件 17895 行（47 个平台后端）、`societies/` 17 文件 13423 行（RolePlaying 与 Workforce）、`agents/` 14 文件 9465 行（单 agent 主循环）、`storages/` 28 文件 8138 行、`datagen/` 18 文件 4249 行、`prompts/` 17 文件 1314 行、`memories/` 10 文件 1585 行。

**第一个独有机制面是「双角色对话引擎」**。`RolePlaying` 不做自由协商，而是把一轮对话严格定义成「user agent 走一步 → assistant agent 走一步」的两跳序列，并把「任务具体化」与「任务规划」两个可选阶段前置到初始化。角色身份不是写死的：`SystemMessageGenerator` 从 `TextPrompt` 模板的 `key_words` 推出合法 meta 键集合，再用 meta dict 格式化成系统消息——**改模板等于改契约**。

**第二个独有机制面是「三层记忆 + 独立上下文构建器」**。`MemoryBlock` 只声明写与清（刻意不声明检索），`AgentMemory` 加 `retrieve` 与 `get_context_creator`，三种实现分别覆盖短期窗口、长期向量、两者组合；裁剪与 token 记账被单独放进 `ScoreBasedContextCreator`，并用模型返回的真实 usage 校准估算缓存。

**第三个独有机制面是「模型适配层的规模感」**。`ModelFactory` 用一张 47 项的平台→后端映射表把各家厂商压成一个 `run(messages, response_format, tools)`；`BaseModelBackend` 把「剥思考段」「并行工具调用消息重排」「`<think>` 标签搬进 `reasoning_content`」做成全平台强制的前后处理；`ModelManager` 则在多后端之上做策略调度与故障降级。

## 怎么实现的

本文按 **5 个机制域、共 10 篇机制页**组织：**A 对话引擎（2 篇）**、**B 消息与提示词（2 篇）**、**C 记忆与上下文（2 篇）**、**D 模型与工具（2 篇）**、**E 协作与任务（2 篇）**。

**A 组讲「一次对话怎么转起来」。** 对话智能体主循环那一篇讲 `ChatAgent` 的 `step` 与 `_step_impl`：stream 与非 stream 两种返回形态共用入口、`step_timeout` 用 `ThreadPoolExecutor.future.result(timeout=...)` 实现、`disable_tools` 由调用来源推断以防工具内递归、工具异常转字符串而不抛。双角色扮演那一篇讲 `RolePlaying.step` 的两跳与多响应补记——框架只在单条消息时自动写记忆，多候选时由调用方选完再 `record_message` 补记，避免记忆里出现没被采纳的幽灵消息。

**B 组讲「消息与提示词这两个契约面」。** 消息篇讲 `BaseMessage` 的 `role_name` 与 `role_type` 分离、运算符重载一律造新实例、`extract_text_and_code_prompts` 对未闭合代码围栏抛 `ValueError`，以及 `FunctionCallingMessage` 只接受 ASSISTANT/FUNCTION 两种后端角色。提示词篇讲 `TextPrompt` 用 `key_words` 自检占位符、`format` 保留未填占位符以支持分阶段填充、`SystemMessageGenerator.validate_meta_dict_keys` 用 `issubset` 拒绝未知键。

**C 组讲「历史怎么进上下文」。** 记忆架构篇讲三种 `AgentMemory` 的分工与 `ChatHistoryBlock` 的窗口语义（第 0 条若是 SYSTEM/DEVELOPER 则永不截断），以及 `VectorDBMemory` 显式不支持回滚。上下文构建篇讲 `ScoreBasedContextCreator` 只保留第一条 SYSTEM、按时间排序、用「真实 usage 缓存 + 2 字符/token 保守估算」的混合计数，还讲 `MemoryRecord.from_dict` 把未知字段并入 `meta_dict` 的前向兼容。

**D 组讲「模型与工具怎么被收口」。** 模型篇讲 47 项映射表、`preprocess_messages` 的并行工具调用成对重排、`ModelManager.run` 在 `always_first` 失败后自动切 `round_robin` 但照抛异常（且同步路径不加锁、异步路径加锁）。工具篇讲 `FunctionTool` 的三级 schema 能力（自动推导/手写覆盖/LLM 合成）、`validate_openai_tool_schema` 的「结构硬失败 + 描述软警告」分级、`BaseToolkit.__init_subclass__` 给子类方法自动注入超时。

**E 组讲「多 agent 怎么协同」。** Workforce 篇讲 `WorkforceState` 四态与 `WorkforceMode` 两模式、`WorkforceSnapshot` 全字段深拷贝、`_decompose_task` 在 PIPELINE 模式直接返回空、`TaskChannel` 用「一个字典 + 三个索引」做多视图查询、`AgentPool` 的借用归还与空闲回收。任务与数据生成篇讲 `Task` 的任务树字段与五态、`topological_sort` 的 DFS 后序、`set_tasks_dependence` 的串行/并行两种关系与防自环，以及 `CoTDataGenerator.solve` 的「直接解→搜索自举→二分定位→用正确前缀重生成」四步。

## 关键取舍

**CAMEL 最重要的取舍是「角色扮演而非自由协商」。** 两跳严格序列让多 agent 对话可复现、可调试，代价是灵活性让位于确定性。

**第二个取舍是「契约分层而非单一大类」。** 消息、模板、记忆、上下文构建、模型后端、工具各自有独立契约，任意一层可换；代价是跨层配置项多得惊人（`ChatAgent` 一个构造器就有二十多个参数）。

**第三个取舍是「宽容运行期、严格开发期」。** 工具执行异常在 agent 层转成字符串结果，但 schema 结构与参数转换失败在注册/开发期硬抛——**故障隔离的边界划在“一次对话”上**。

**第四个取舍是「状态在内存、快照在内存」。** Workforce 的状态机、任务通道、依赖图全部活进程内，进程退出即丢——这是与主核差距最明显的一处。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `camel/agents/chat_agent.py` | `ChatAgent` / `step` | 单 agent 对话引擎主循环 |
| `camel/societies/role_playing.py` | `RolePlaying` / `step` | 双角色两跳会话 |
| `camel/messages/base.py` | `BaseMessage` | 统一消息模型 |
| `camel/prompts/base.py` | `TextPrompt` | 自检占位符的提示词模板 |
| `camel/generators.py` | `SystemMessageGenerator` | meta dict → 系统消息 |
| `camel/memories/agent_memories.py` | `ChatHistoryMemory` / `VectorDBMemory` / `LongtermAgentMemory` | 分层记忆三种实现 |
| `camel/memories/context_creators/score_based.py` | `ScoreBasedContextCreator` | 上下文裁剪与 token 记账 |
| `camel/models/model_factory.py` | `ModelFactory` | 平台→后端映射与创建 |
| `camel/models/model_manager.py` | `ModelManager` | 多后端调度与降级 |
| `camel/toolkits/function_tool.py` | `FunctionTool` | Python 函数→工具 schema |
| `camel/societies/workforce/workforce.py` | `Workforce` | 多 worker 调度与流水线 |
| `camel/tasks/task.py` | `Task` / `TaskManager` | 任务树与拓扑排序 |
| `camel/datagen/cot_datagen.py` | `CoTDataGenerator` | 双 agent + 二分定位的 CoT 数据生成 |

## 参考

- [CAMEL 源码仓库](https://github.com/camel-ai/camel)
- [CAMEL 文档](https://docs.camel-ai.org/)
- [CAMEL 论文（arXiv:2303.17760）](https://arxiv.org/abs/2303.17760)
- [OpenAI Function Calling 指南](https://platform.openai.com/docs/guides/function-calling)

## 与主核 / AI 的关系

CAMEL 与主核（多模态数据库内核 `engine/db/`）在五个核心问题上给出同构的答案，而成熟度差距恰好指明了 agent 工程的补课方向。

**其一，分层与单一定义源。** CAMEL 把消息、模板、记忆、上下文、模型、工具各做成独立契约；主核 `engine/db/` 用分层铁律（`common → storage/wal → index/txn/catalog → query/spi → modalities`，由 `tools/check_deps.sh` 强制）把依赖方向钉死。**两者都在防「一处改动波及全局」**，但主核的依赖方向是可程序化校验的，CAMEL 的分层靠约定。

**其二，契约的校验时机。** `SystemMessageGenerator.validate_meta_dict_keys` 与 `FunctionTool.validate_openai_tool_schema` 都在构造期校验；主核的 binder 在 `query/parser.c` + catalog 查 schema 时校验列名与类型。**主核的校验结果可通过 catalog 系统表查询，CAMEL 的校验只在异常里出现**。

**其三，代价与预算的度量。** `ScoreBasedContextCreator` 用真实 usage 校准 + 保守估算做 token 记账；主核用 `catalog_stats.c` 的 `nrows_est` 给优化器，并用 `exec_explain.c` 让「每个决定都能被追问」。**主核坚持 EXPLAIN 与执行共用同一份代价代码**，CAMEL 恰好有两套计数路径——这是明显差距。

**其四，并发与共享状态。** `ModelManager.arun` 加锁而 `run` 不加锁，`TaskChannel` 用 `asyncio.Condition` 保证取任务与认领原子；主核从 v0.10 起做「全局 latch，真并发」，纪律是「新入口必须成对 `latch_lock()` / `latch_unlock()`」。**主核把并发纪律做成可门禁的规则，CAMEL 靠逐处判断**。

**其五，状态的持久与可查询。** Workforce 的状态机、快照、任务通道全在内存；主核的 catalog、锁、事务状态与 WAL 都落页可查，且「崩溃后不丢不重」。**这是差距最大的一处**。

**对 AI 工程，CAMEL 的五个机制直接可用。** 其一，**两跳严格序列**让多 agent 对话可复现，比自由协商更适合需要审计的场景。其二，**「框架负责入账、调用方负责选择」**的分工，避免记忆里出现未被采纳的消息。其三，**校验分级**：结构错硬失败、质量差软警告，把“一定不能错”和“最好别太差”分开处理。其四，**基类统一注入超时**，凡「每个入口都必须做」的事就该由框架注入而非人工自觉。其五，**二分错误定位**用强单调假设换对数复杂度，是成本敏感场景的实用技巧——但必须把假设写成前置断言。
