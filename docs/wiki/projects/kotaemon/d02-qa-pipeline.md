---
project: kotaemon
feature: qa-pipeline
title: 带上下文问答
page_type: feature
schema_version: 1
refs:
  - path: libs/kotaemon/kotaemon/indices/qa/citation_qa.py
    symbols: [AnswerWithContextPipeline]
---
## 一句话职责

把证据、问题、引用管线、多模态能力与提示词模板组装起来，生成带引用的最终回答。

## 机制是什么

**这是「RAG 的最后一步」**——**把前面所有环节的产出（证据、引用、模板）合成一个回答**。

**kotaemon 的做法是「组合式管线」**——**`AnswerWithContextPipeline` 不自己实现生成**，**而是持有多个子组件**：

- **`llm`**：**生成模型**（**默认用 `llms.get_default()`**）；
- **`citation_pipeline`**：**引用抽取**（**默认用默认 LLM 构造**）；
- **`create_mindmap_pipeline`**：**思维导图生成**（**可选能力**）；
- **`qa_template` / `qa_table_template` / `qa_chatbot_template`**：**三套提示词模板**（**普通 / 表格 / 预设场景**）；
- **`vlm_endpoint` / `use_multimodal`**：**多模态配置**。

**「用 `Node` + `default_callback` 声明依赖」**——**这是 kotaemon 的依赖注入机制**：**字段是 `Node` 类型，未显式提供时用 callback 构造默认值**。

**第二个要点是「三套模板对应三种证据形态」**——**普通文本、表格、预设对话场景**。**「不同证据形态用不同提示词」**。

## 怎么实现的

**`AnswerWithContextPipeline` 的字段声明**：

```python
class AnswerWithContextPipeline(BaseComponent):
    """Answer the question based on the evidence..."""

    llm: ChatLLM = Node(default_callback=lambda _: llms.get_default())
    vlm_endpoint: str = getattr(flowsettings, "KH_VLM_ENDPOINT", "")
    use_multimodal: bool = getattr(flowsettings, "KH_REASONINGS_USE_MULTIMODAL", True)
    citation_pipeline: CitationPipeline = Node(
        default_callback=lambda _: CitationPipeline(llm=llms.get_default())
    )
    create_mindmap_pipeline: CreateMindmapPipeline = Node(
        default_callback=lambda _: CreateMindmapPipeline(llm=llms.get_default())
    )
    qa_template: ...
```

**四个关键点**：

1. **`Node(default_callback=...)`**：**懒依赖注入**——**不传就用默认 LLM 构造**，**避免每个调用点都要传一遍**；
2. **`CitationPipeline(llm=llms.get_default())`**：**引用管线复用同一个默认 LLM**；
3. **`getattr(flowsettings, "KH_*", default)`**：**从配置读开关**，**缺失时用默认值**——**「配置要能缺省」**；
4. **三套模板字段**：**按证据形态选择**。

**「`default_callback` 是「按需构造」而非「立即构造」」**——**只有真正用到那个组件时才创建**。**这与 Megatron 的 `ShardedTensorFactory`、TE 的量化器是同一族「延迟物化」**。

**「`create_mindmap_pipeline` 作为可选能力」**——**思维导图不是核心 RAG 功能**，**但作为 Node 挂进来**——**「可选能力用依赖注入而非硬编码」**。

## 关键取舍

**源码事实：** `libs/kotaemon/kotaemon/indices/qa/citation_qa.py`（403 行）定义 `class AnswerWithContextPipeline(BaseComponent)`（docstring「Answer the question based on the evidence」；字段 `llm: ChatLLM = Node(default_callback=lambda _: llms.get_default())` / `vlm_endpoint` / `use_multimodal`（`getattr(flowsettings, "KH_REASONINGS_USE_MULTIMODAL", True)`）/ `citation_pipeline: CitationPipeline = Node(default_callback=...)` / `create_mindmap_pipeline` / `qa_template` / `qa_table_template` / `qa_chatbot_template` / `lang`）。

**架构推论：** 「Node + default_callback 依赖注入」是**「懒依赖 + 默认实现」**。**调用方不传就用默认，传了就覆盖**——**兼顾易用与可定制**。

**架构推论：** 「三套模板按证据形态分」是**「不同输入用不同提示词」**。**表格证据需要特殊的格式化**。

**架构推论：** 「配置用 getattr 缺省」是**「配置要能缺省且降级」**。**新配置项不影响老部署**。

**架构推论：** 「可选能力用 Node 挂入」是**「扩展点前置声明」**。**思维导图不是核心，但有明确位置**。

**而有一处主核明显更强：「管线的实际执行路径要能被观测」。** **PG 的 `auto_explain` 记录实际执行的计划节点与耗时**；**kotaemon 的 `AnswerWithContextPipeline` 用了哪些组件、每步耗时多少没有对外记录**。

对 agent 工程最直接的价值有五条。其一，**「懒依赖 + 默认实现」**：agent 的组件不传就自动构造。其二，**「不同输入用不同模板」**：agent 的提示词要按场景切换。其三，**「配置要能缺省降级」**：agent 的新配置不影响老部署。其四，**「可选能力前置声明」**：agent 的扩展点要明确位置。其五，**「执行路径要能被观测」**：agent 要记录用了哪些组件。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/kotaemon/kotaemon/indices/qa/citation_qa.py` | `AnswerWithContextPipeline` | 带上下文问答管线（403 行） |
| `libs/kotaemon/kotaemon/indices/qa/citation_qa.py` | `Node(default_callback=...)` | 懒依赖注入 |
| `libs/kotaemon/kotaemon/indices/qa/citation_qa.py` | `citation_pipeline` | 引用管线组件 |
| `libs/kotaemon/kotaemon/indices/qa/citation_qa.py` | `qa_template` / `qa_table_template` / `qa_chatbot_template` | 三套提示词模板 |
| `libs/kotaemon/kotaemon/indices/qa/citation_qa.py` | `vlm_endpoint` / `use_multimodal` | 多模态配置 |
| `libs/kotaemon/kotaemon/indices/qa/citation_qa.py` | `create_mindmap_pipeline` | 可选能力 |

## 参考

- [kotaemon 源码仓库](https://github.com/Cinnamon/kotaemon)
- [kotaemon 源码：libs/kotaemon/kotaemon/indices/qa/citation_qa.py](https://github.com/Cinnamon/kotaemon/blob/main/libs/kotaemon/kotaemon/indices/qa/citation_qa.py)
- [RAG 问答系统设计](https://docs.llamaindex.ai/en/stable/getting_started/starter_example/)
- [PostgreSQL `auto_explain` 文档](https://www.postgresql.org/docs/current/auto-explain.html)

## 与主核 / AI 的关系

kotaemon 的问答管线与主核（多模态数据库内核）在「**多个组件按依赖关系组合成一个执行流程**」这个问题上同构——**而 PG 的执行计划树与依赖注入是这个问题的成熟答案**。

**「Node + default_callback 懒依赖注入」在主核里有极其精确的对应：PostgreSQL 的 `PlanState` 树。** **PG 的执行器在 `ExecInitNode` 时按计划树递归构造每个节点的执行状态**，**子节点按需初始化**——**「依赖关系显式、按需构造」**。

**「三套模板按证据形态分」在主核里有精确对应：PG 的 `RelOptKind` 与不同路径。** **基表、连接、子查询各有自己的代价计算与执行方式**——**「不同输入形态用不同处理」**。

**「配置用 getattr 缺省降级」在主核里有精确对应：PG 的 GUC 默认值与新参数兼容**——**「加参数不破坏老部署」**。

**「可选能力用 Node 挂入」在主核里有精确对应：PG 的自定义计划节点与扩展 hook**——**「扩展点前置声明」**。

**「执行路径要能被观测」在主核里有教科书级对应：PG 的 `EXPLAIN (ANALYZE)` 展开整个计划树并显示每个节点的实际耗时与行数**——**kotaemon 没有对外的组件耗时视图**。

对 agent 工程最直接的价值有五条。其一，**「懒依赖 + 默认实现」**：agent 的组件不传就自动构造。其二，**「不同输入用不同模板」**：agent 的提示词要按场景切换。其三，**「配置要能缺省降级」**：agent 的新配置不影响老部署。其四，**「可选能力前置声明」**：agent 的扩展点要明确位置。其五，**「执行路径要能被观测」**：agent 要记录用了哪些组件、每步耗时。**
