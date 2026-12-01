---
project: llama-factory
feature: trainers
title: 训练器家族
page_type: feature
schema_version: 1
refs:
  - path: src/llamafactory/train/sft/trainer.py
    symbols: [CustomSeq2SeqTrainer]
  - path: src/llamafactory/train/dpo/trainer.py
    symbols: [CustomDPOTrainer]
  - path: src/llamafactory/train/rm/trainer.py
    symbols: [PairwiseTrainer]
---
## 一句话职责

为每种训练方法（SFT / RM / DPO）提供一个专用 trainer，各自实现自己的损失计算与 batch 组装。

## 机制是什么

**LlamaFactory 把「训练方法」建模成「trainer 家族」**——**每种方法有独立的 trainer 类**：

- **`CustomSeq2SeqTrainer`**：**SFT（监督微调）**——**标准的「预测下一个 token」**；
- **`PairwiseTrainer`**：**RM（奖励模型）**——**对 chosen / rejected 两个回答打分，学偏好**；
- **`CustomDPOTrainer`**：**DPO（直接偏好优化）**——**不用显式奖励模型，直接从偏好数据优化策略**。

**「一个方法一 trainer」让每个 trainer 只关心自己方法的损失与数据形态**——**SFT 处理 (prompt, response)，RM/DPO 处理 (prompt, chosen, rejected)**。

**这与「一个通用 trainer + 一堆 if 方法类型」相反**——**后者会让所有方法耦合在一个大类里**。

**第二个要点是「这些 trainer 都继承 HuggingFace 的 `Trainer`」**——**复用训练循环、梯度累积、checkpoint、分布式**，**只覆盖损失计算与数据组装**。

**第三个要点是「train/ 目录下的子目录就是方法清单」**：`pt` / `sft` / `rm` / `dpo` / `ppo` / `kto` / `mca` 等。**「方法用目录隔离」让代码组织清晰**。

## 怎么实现的

**`train/` 目录结构**：

```
train/
├── tuner.py              # 总编排
├── trainer_utils.py      # 公共工具（优化器、损失）
├── callbacks.py          # 回调
├── pt/                   # 预训练
├── sft/                  # 监督微调
├── rm/                   # 奖励模型
├── dpo/                  # 直接偏好优化
├── ppo/                  # 近端策略优化
├── kto/                  # KTO
├── mca/                  # 多模态对比对齐
└── megatron_bridge/      # Megatron 桥接
```

**三种 trainer 各自的类**：

- **`CustomSeq2SeqTrainer`**（`sft/trainer.py`，230 行）：**覆盖 `compute_loss`**，**用标准的交叉熵**；
- **`PairwiseTrainer`**（`rm/trainer.py`，150 行）：**把 chosen/rejected 拼成一个 batch**，**输出两个分数**；
- **`CustomDPOTrainer`**（`dpo/trainer.py`，349 行）：**计算 chosen 与 rejected 的 logp 差**，**套 DPO 损失**。

**「每个 trainer 行数不多（150–350）」说明「公共逻辑都被抽到基类与 trainer_utils」**——**trainer 只写自己方法的特有部分**。

**`callbacks.py`（642 行）提供一组回调**：

- **`FixValueHeadModelCallback`**：**修复 value head 模型的 checkpoint 保存**；
- **`SaveProcessorCallback`**：**保存 processor（多模态）**；
- **`PissaConvertCallback`**：**PiSSA 低秩分解转换**；
- **`LogCallback`** / **`ReporterCallback`**：**日志与上报**；
- **`TorchProfilerCallback` / `ModuleProfilerCallback`**：**性能剖析**。

**「回调是横切关注点的正确归宿」**——**保存、日志、剖析不塞进 trainer 主体**，**用回调插拔**。

## 关键取舍

**源码事实：** `src/llamafactory/train/sft/trainer.py`（230 行）定义 `CustomSeq2SeqTrainer`；`train/dpo/trainer.py`（349 行）定义 `CustomDPOTrainer`；`train/rm/trainer.py`（150 行）定义 `PairwiseTrainer`；`train/callbacks.py`（642 行）定义 `FixValueHeadModelCallback` / `SaveProcessorCallback` / `PissaConvertCallback` / `LogCallback` / `TorchProfilerCallback` / `ReporterCallback` / `ModuleProfilerCallback` 与 `fix_valuehead_checkpoint`；`train/` 下有 pt / sft / rm / dpo / ppo / kto / mca / megatron_bridge 等方法子目录。

**架构推论：** 「一个方法一 trainer」是**「用类型分派代替条件分支」**。**与 TE 的「一个参数统一多变体」相反**——**这里变体差异太大（损失、数据形态都不同），用类型更清晰**。

**架构推论：** 「继承 HF Trainer 只覆盖差异」是**「复用成熟训练循环」**。**分布式、梯度累积、checkpoint 都不重复造轮子**。

**架构推论：** 「回调承载横切关注点」是**「主体只做核心事」**。**与主核的 SPI 与 hook 机制是同一纪律**。

**架构推论：** 「行数不多说明公共逻辑已抽出」是**「健康的代码分布信号」**——**每个 trainer 只写自己的特有部分**。

**而有一处主核明显更强：「训练方法要有统一的注册与选择入口」。** **LlamaFactory 的 `run_exp` 内部用 if 链选 trainer**，**没有像 converter/template 那样的注册表**——**加方法要改 `tuner.py`**。

对 agent 工程最直接的价值有五条。其一，**「差异大时用类型分派而非参数」**：agent 的多种执行策略用独立类。其二，**「继承成熟基类只覆盖差异」**：agent 的组件复用通用框架。其三，**「回调承载横切关注点」**：agent 的日志/监控用回调插拔。其四，**「行数分布是健康信号」**：agent 的类不要臃肿。其五，**「方法要有统一注册入口」**：agent 的策略要能注册而非改 if 链。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/llamafactory/train/sft/trainer.py` | `CustomSeq2SeqTrainer` | SFT 训练器（230 行） |
| `src/llamafactory/train/dpo/trainer.py` | `CustomDPOTrainer` | DPO 训练器（349 行） |
| `src/llamafactory/train/rm/trainer.py` | `PairwiseTrainer` | 奖励模型训练器（150 行） |
| `src/llamafactory/train/callbacks.py` | `FixValueHeadModelCallback` 等 | 七种横切回调 |
| `src/llamafactory/train/callbacks.py` | `fix_valuehead_checkpoint` | value head checkpoint 修复 |
| `src/llamafactory/train/` | pt/sft/rm/dpo/ppo/kto/mca | 方法子目录 |

## 参考

- [LlamaFactory 源码仓库](https://github.com/hiyouga/LlamaFactory)
- [LlamaFactory 源码：src/llamafactory/train/sft/trainer.py](https://github.com/hiyouga/LlamaFactory/blob/main/src/llamafactory/train/sft/trainer.py)
- [HuggingFace Trainer 文档](https://huggingface.co/docs/transformers/main_classes/trainer)
- [DPO 论文（arXiv:2305.18290）](https://arxiv.org/abs/2305.18290)

## 与主核 / AI 的关系

LlamaFactory 的训练器家族与主核（多模态数据库内核）在「**同一套框架下多种差异很大的执行策略怎么组织**」这个问题上同构——**而 PG 的执行器节点是这个问题的经典答案**。

**「一个方法一 trainer」在主核里有极其精确的对应：PostgreSQL 的 `ExecProcNode` 节点类型。** **SeqScan / IndexScan / HashJoin / NestLoop 各是一个执行节点**，**各自实现自己的取元组逻辑**——**「差异大的策略用独立类型」**。

**「继承 HF Trainer 只覆盖差异」在主核里有精确对应：PG 的 `ExecNode` 公共骨架。** **所有节点共享 `ExecInitNode` / `ExecProcNode` / `ExecEndNode` 的生命周期**，**各自只实现特有部分**。

**「回调承载横切关注点」在主核里有极其精确的对应：PostgreSQL 的触发器和 hook。** **PG 的 trigger 在数据变更时插拔自定义逻辑**，**`pg_stat_statements` 等扩展用 hook 挂载到执行路径**——**「横切关注点用回调插拔」**。

**「方法要有统一注册入口」在主核里有精确对应：PG 的 `pg_am` 与 planner。** **每种访问方法注册在 `pg_am`，planner 自动选**，**加方法不需改 planner 主体**；**LlamaFactory 的 `run_exp` 用 if 链选 trainer**——**这是明确的差距**。

**「行数分布是健康信号」在主核里有对照**：**PG 的核心算子文件大多在几百行以内**，**超大文件会被拆分**——**「每个模块只写自己的特有部分」是成熟代码库的共同特征**。

**对 agent 的启示**：**agent 若有多种执行策略（ReAct / Plan-and-Execute / 直接回答），**差异大时用独立类、共享骨架、横切用回调、选择用注册**——**这套组合是经过验证的**。

对 agent 工程最直接的价值有五条。其一，**「差异大时用类型分派而非参数」**：agent 的多种执行策略用独立类。其二，**「继承成熟基类只覆盖差异」**：agent 的组件复用通用框架。其三，**「回调承载横切关注点」**：agent 的日志/监控用回调插拔。其四，**「行数分布是健康信号」**：agent 的类不要臃肿。其五，**「方法要有统一注册入口」**：agent 的策略要能注册而非改 if 链。**
