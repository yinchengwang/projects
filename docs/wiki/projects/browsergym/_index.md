---
project: browsergym
page_type: overview
display_name: browsergym
repo: https://github.com/ServiceNow/BrowserGym
license: NOASSERTION
language: Python
stars: 1449
stars_as_of: 2026-11-29
refs:
  - path: browsergym/core/src/browsergym/core/env.py
    symbols: [BrowserEnv]
  - path: browsergym/core/src/browsergym/core/observation.py
    symbols: [MarkingError]
  - path: browsergym/core/src/browsergym/core/action/highlevel.py
    symbols: [HighLevelAction]
  - path: browsergym/core/src/browsergym/core/action/functions.py
    symbols: [send_msg_to_user]
---

# browsergym

## 一句话职责

browsergym 的机制参考页：覆盖它在 6 个机制分组里的 26 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（26 篇 / 6 组）

### A 环境与 Gym 接入

- [BrowserEnv 的 reset 与 close 生命周期](a01-browser-env-reset.md)
- [任务参数覆盖与 Playwright 启动](a02-playwright.md)
- [活动页追踪与 page_history](a03-page-history.md)
- [Chat 窗口与 infeasible 终止](a04-chat-infeasible.md)

### B 动作空间

- [HighLevelActionSet 的子集组装](a05-high-level-action-set.md)
- [高层动作的 pyparsing 解析](a06-pyparsing.md)
- [inspect.getsource 拼接可执行代码](a07-inspect-getsource.md)
- [execute_python_code 的 globals 注入](a08-execute-python-code-globals.md)

### C 观察与标注

- [bid 标注与 iframe 递归](a09-bid-iframe.md)
- [ARIA 属性的暂存与清理](a10-a-r-i-a.md)
- [set-of-marks 与可见性判定](a11-set-marks.md)
- [DOMSnapshot 与 AXTree 多帧合并](a12-d-o-m-snapshot-a-x-tree.md)
- [extra_element_properties 的绝对坐标与缩放](a13-extra-element-properties.md)

### D 任务、目标与奖励

- [AbstractBrowserTask 的 seed 与 setup/validate 契约](a14-abstract-browser-task-seed.md)
- [goal_object 多模态目标与 legacy 兼容](a15-goal-object-legacy.md)
- [validate 的页面保护与恢复](a16-validate.md)
- [MiniWoB 的显示隐藏与随机重放](a17-mini-wo-b.md)
- [WebArena 任务配置与 evaluator_router](a18-web-arena-evaluator-router.md)

### E 评测循环

- [ExpArgs.run 的 episode 主循环](a19-exp-args-run.md)
- [StepInfo 的三段数据流与时间戳](a20-step-info.md)
- [obs_preprocessor 的文本化观察](a21-obs-preprocessor.md)
- [callbacks 生命周期与异常隔离](a22-callbacks.md)

### F 结果与基准

- [summary_info 与 stats 聚合](a23-summary-info-stats.md)
- [ExpResult 惰性加载与 tape 导出](a24-exp-result-tape.md)
- [Benchmark 元数据与依赖图](a25-benchmark.md)
- [EnvArgs.make_env 的 gym.make 注入](a26-env-args-make-env.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/ServiceNow/BrowserGym`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [browsergym 源码仓库](https://github.com/ServiceNow/BrowserGym)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。browsergym 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
