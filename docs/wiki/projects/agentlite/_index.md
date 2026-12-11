---
project: agentlite
page_type: overview
display_name: agentlite
repo: https://github.com/SalesforceAIResearch/AgentLite
license: Apache-2.0
language: Jupyter Notebook
stars: 651
stars_as_of: 2026-11-29
refs:
  - path: agentlite/agents/ABCAgent.py
    symbols: [ABCAgent]
  - path: agentlite/agents/BaseAgent.py
    symbols: [BaseAgent]
  - path: agentlite/agents/ManagerAgent.py
    symbols: [ManagerAgent]
  - path: agentlite/agents/agent_utils.py
    symbols: [name_checking]
---

# agentlite

## 一句话职责

agentlite 的机制参考页：覆盖它在 6 个机制分组里的 30 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（30 篇 / 6 组）

### A Agent 身份与主循环

- [ABCAgent 的身份、名字校验与 id 生成](a01-a-b-c-agent.md)
- [TaskPackage 的字段契约与默认值陷阱](a02-task-package.md)
- [BaseAgent 的装配顺序与依赖注入](a03-base-agent.md)
- [assign→execute→respond 三步主循环](a04-assign-execute.md)
- [完成任务判定与未完成任务回话](a05-topic05.md)

### B 动作空间与执行

- [BaseAction 的三要素与可调用契约](a06-base-action.md)
- [Think/Plan/Finish 三种内置动作与 OK 观察](a07-think-plan.md)
- [reasoning_type 四种组合的动作集合](a08-reasoning-type.md)
- [parse_action 的正则、JSON 与 PARSE_FLAG](a09-parse-action-j-s-o-n.md)
- [act_match 精确匹配与未命中兜底](a10-act-match.md)
- [forward 派发与 Finish 的状态跃迁](a11-forward-finish.md)

### C 短期记忆与动作链

- [DictAgentSTMemory 的两级字典结构](a12-dict-agent-s-t-memory.md)
- [add_new_task 与 add_act_obs 的写入路径](a13-add-new-task-add-act-obs.md)
- [get_action_chain 回放与 prompt 注入](a14-get-action-chain-prompt.md)
- [add_example 的少样本沉淀与索引读取](a15-add-example.md)

### D 提示词生成与协议

- [action_prompt 的分段组装顺序](a16-action-prompt.md)
- [PROMPT_TOKENS 分隔符与 [Execution] 尾部](a17-p-r-o-m-p-t--t-o-k-e-n-s-execution.md)
- [action_format 的 Action:Name[{json}] 协议](a18-action-format-action.md)
- [params_doc 与 format_act_params_example 的 KeyError](a19-params-doc-format-act-params-example.md)
- [task_chain_format 与 action_chain_format 的历史渲染](a20-task-chain-format-action-chain-format.md)

### E 多智能体编排

- [ManagerAgent 的继承与 team 装配](a21-manager-agent-team.md)
- [agent_match 精确名称匹配与 add_member](a22-agent-match-add-member.md)
- [ManagerPromptGen 的 [Team_Doc] 与调用示例](a23-manager-prompt-gen-team--doc.md)
- [成员调用的 create_TP、Task 参数与递归](a24-create--t-p-task.md)
- [经理的双通道解析与未命中风险](a25-topic25.md)

### F LLM、日志与可运行性

- [LLMConfig 与 get_llm_backend 的分派](a26-l-l-m-config-get-llm-backend.md)
- [BaseLLM 与三种 run 后端](b01-base-l-l-m-run.md)
- [日志钩子、DefaultLogger 与终端/UI 两种落点](b02-default-logger.md)
- [AgentLogger 的着色、TLDR 截断与调试开关](b03-agent-logger-t-l-d-r.md)
- [基准与示例：四套评测与动作模板复用](b04-topic30.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/SalesforceAIResearch/AgentLite`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [agentlite 源码仓库](https://github.com/SalesforceAIResearch/AgentLite)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。agentlite 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
