---
project: kotaemon
feature: reasoning
title: 推理管线
page_type: feature
schema_version: 1
refs:
  - path: libs/ktem/ktem/reasoning/base.py
    symbols: [BaseReasoning]
---
## 一句话职责

编排单条用户消息的完整处理流程，把检索器、用户设置、消息历史与工具能力组合成一次回答。

## 机制是什么

**这是应用层的「总控」**——**库层的组件（retriever / embedding / LLM / QA）在这里被装配成一次完整的对话**。

**`BaseReasoning` 的 docstring 明确列出了它能访问的东西**：

- **retrievers**（检索器）；
- **user settings**（用户设置）；
- **the message**（当前消息）；
- **the conversation id**（会话 id）；
- **the message history**（历史消息）。

**「推理管线是有状态的」**——**它要看到会话历史**，**这与库层的「无状态组件」形成对比**。

**第二个要点是「`get_info()` 返回管线元信息」**——**docstring 说返回 `"id"` / `"name"` 等键**。**「管线本身是可枚举、可展示的」**，**让应用能列出「有哪些推理模式」**。

**第三个要点是「推理模式可替换」**——**继承 `BaseReasoning` 实现不同策略**，**应用按用户选择切换**。

## 怎么实现的

**`BaseReasoning` 的 docstring 与接口**：

```python
class BaseReasoning(BaseComponent):
    """The reasoning pipeline that handles each of the user chat messages

    This reasoning pipeline has access to:
        - the retrievers
        - the user settings
        - the message
        - the conversation id
        - the message history
    """

    @classmethod
    def get_info(cls) -> dict:
        """Get the pipeline information for the app to organize and display

        Returns:
            a dictionary that contains the following keys:
                - "id": the unique id of the pipeline
                - "name": the human-friendly name of the pipeline
        """
```

**两个要点**：

1. **类级 `get_info()`**：**元信息是类属性**，**不需要实例化就能取**——**「枚举可用管线」**；
2. **五种上下文**：**检索器 + 设置 + 当前消息 + 会话 id + 历史**——**「推理是有状态、有上下文的」**。

**「`BaseReasoning` 继承 `BaseComponent`」**——**与库层组件共享 `run()` / `invoke()` 约定**。**「应用层与库层用同一组件协议」**。

## 关键取舍

**源码事实：** `libs/ktem/ktem/reasoning/base.py`（53 行）定义 `class BaseReasoning(BaseComponent)`（docstring「The reasoning pipeline that handles each of the user chat messages…has access to: the retrievers, the user settings, the message, the conversation id, the message history」）、类方法 `get_info()`（返回含 `"id"` / `"name"` 的字典，「Get the pipeline information for the app to organize and display」）。

**架构推论：** 「推理管线有状态」是**「应用层与库层的本质区别」**。**库层组件无状态可复用，应用层管线持有会话上下文**。

**架构推论：** 「`get_info()` 枚举管线」是**「策略要可被发现」**。**与 PG 的 `pg_am` 注册表、kotaemon 自己的 mm_plugin 注册表是同一纪律**。

**架构推论：** 「类级元信息」是**「枚举不需实例化」**。**轻量且安全**。

**架构推论：** 「应用层复用 `BaseComponent` 协议」是**「统一组件模型贯通各层」**。**降低认知负担**。

**而有一处主核明显更强：「推理管线的状态要能被持久化与恢复」。** **PG 的会话、游标、 prepared statement 都有明确生命周期与状态视图（`pg_stat_activity`）**；**kotaemon 的 `BaseReasoning` 只声明「能访问历史」，**没有定义历史怎么存储、怎么恢复**。

对 agent 工程最直接的价值有五条。其一，**「应用层管线有状态、库层组件无状态」**：agent 的编排层持有会话上下文。其二，**「策略要可被发现」**：agent 的推理模式要能枚举。其三，**「元信息放类级」**：agent 的能力描述不需实例化。其四，**「统一组件协议贯通各层」**：agent 的所有组件用同一接口。其五，**「会话状态要能持久化与恢复」**：agent 的历史管理要明确生命周期。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/ktem/ktem/reasoning/base.py` | `BaseReasoning` | 推理管线基类（53 行） |
| `libs/ktem/ktem/reasoning/base.py` | 五种上下文 | retrievers / settings / message / conversation id / history |
| `libs/ktem/ktem/reasoning/base.py` | `get_info()` | 管线元信息（id / name） |
| `libs/ktem/ktem/reasoning/base.py` | 继承 `BaseComponent` | 统一组件协议 |

## 参考

- [kotaemon 源码仓库](https://github.com/Cinnamon/kotaemon)
- [kotaemon 源码：libs/ktem/ktem/reasoning/base.py](https://github.com/Cinnamon/kotaemon/blob/main/libs/ktem/ktem/reasoning/base.py)
- [ReAct 论文（arXiv:2210.03629）](https://arxiv.org/abs/2210.03629)
- [PostgreSQL `pg_stat_activity` 文档](https://www.postgresql.org/docs/current/monitoring-stats.html)

## 与主核 / AI 的关系

kotaemon 的推理管线与主核（多模态数据库内核）在「**有状态的会话层与无状态的组件层怎么分工**」这个问题上同构。

**「应用层管线有状态、库层组件无状态」在主核里有极其精确的对应：PostgreSQL 的 backend 与执行器算子。** **backend 持有会话状态（`pg_stat_activity` 能看**、**事务状态、GUC 设置**），**而执行器算子（`ExecProcNode`）是无状态的、按 plan 构造**——**「会话状态在上层，算子逻辑无状态」**。

**「策略要可被发现（`get_info`）」在主核里有精确对应：PG 的 handler 注册表与 `pg_am`**——**「能列出有哪些实现」**。

**「类级元信息」在主核里有精确对应：PG 的 `fmgr` 的函数查找**——**按 OID 查函数元数据，不需先构造执行状态**。

**「统一组件协议贯通各层」在主核里有精确对应：PG 的 `Node` 结构与 `ExecProcNode`**——**所有执行节点共享一套生命周期接口**。

**「会话状态要能持久化与恢复」在主核里有教科书级对应：PG 的连接、游标、prepared statement、COPY 状态**——**每种都有明确的生命周期与状态视图**。**kotaemon 的 `BaseReasoning` 只声明「能访问历史」**，**没有定义存储与恢复机制**——**这是差距**。

对 agent 工程最直接的价值有五条。其一，**「应用层管线有状态、库层组件无状态」**：agent 的编排层持有会话上下文。其二，**「策略要可被发现」**：agent 的推理模式要能枚举。其三，**「元信息放类级」**：agent 的能力描述不需实例化。其四，**「统一组件协议贯通各层」**：agent 的所有组件用同一接口。其五，**「会话状态要能持久化与恢复」**：agent 的历史管理要明确生命周期。**
