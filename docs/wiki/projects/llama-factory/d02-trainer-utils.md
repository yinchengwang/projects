---
project: llama-factory
feature: trainer-utils
title: 训练工具与损失
page_type: feature
schema_version: 1
refs:
  - path: src/llamafactory/train/trainer_utils.py
    symbols: [create_custom_optimizer, get_batch_logps, dft_loss_func, create_ref_model]
---
## 一句话职责

集中放优化器工厂、参考模型构建与偏好学习所需的损失计算，供各 trainer 复用。

## 机制是什么

**这是「横切工具箱」**——**所有 trainer 都要用的东西放这里**，**避免每个 trainer 重复实现**。

**三类工具**：

1. **优化器工厂（`create_custom_optimizer`）**：**按配置选 GaLore / Apollo / LoRA+ / BAdam / Adam-mini / Muon**；
2. **参考模型（`create_ref_model`）**：**DPO/PPO 需要一个「冻结的参考模型」算 KL 散度约束**；
3. **损失计算（`get_batch_logps` / `dft_loss_func`）**：**偏好学习要算 chosen/rejected 的 log 概率**。

**「优化器用工厂按配置选」是「变体用参数表达」的又一次实践**——**一串 `if finetuning_args.use_*` 返回不同优化器**。

**第二个要点是「get_batch_logps 的对齐技巧」**——**logits 与 labels 要错位一位**（**用第 t 个 token 预测第 t+1 个**），**并且 pad 位置不计入**。

## 怎么实现的

**`create_custom_optimizer` 的 if 链**：

```python
def create_custom_optimizer(model, training_args, finetuning_args):
    if finetuning_args.use_galore:
        return _create_galore_optimizer(model, training_args, finetuning_args)
    if finetuning_args.use_apollo:
        return _create_apollo_optimizer(...)
    if finetuning_args.loraplus_lr_ratio is not None:
        return _create_loraplus_optimizer(...)
    if finetuning_args.use_badam:
        return _create_badam_optimizer(...)
    if finetuning_args.use_adam_mini:
        return _create_adam_mini_optimizer(...)
    if finetuning_args.use_muon:
        return _create_muon_optimizer(...)
```

**六条分支**——**「没有匹配的分支就返回 None，交给 HF 默认优化器」**。**「默认路径是隐式的」**。

**`get_batch_logps` 的错位与掩码**：

```python
labels = labels[:, 1:].clone()
logits = logits[:, :-1, :]
loss_mask = labels != label_pad_token_id
labels[labels == label_pad_token_id] = 0  # dummy token
per_token_logps = torch.gather(
    logits.log_softmax(-1), dim=2, index=labels.unsqueeze(2)
).squeeze(2)
valid_length = loss_mask.sum(-1)
```

**四步**：**labels 左移一位 → logits 去掉最后一位 → 记录 pad 掩码 → pad 位置换成 dummy token 后 gather**。

**「pad 位置设成 dummy token 而不是直接 mask」**——**gather 不能跳过任何位置**，**所以先填一个无害值，再用 `loss_mask` 在外部排除**。**这是一个很实用的工程技巧**。

**`ld_alpha` 分支处理长度偏好**：

```python
if ld_alpha is not None:
    num_examples = labels.shape[0] // 2
    chosen_lengths = valid_length[:num_examples]
    rejected_lengths = valid_length[num_examples:]
    min_lengths = torch.min(chosen_lengths, rejected_lengths)
    ...
```

**「batch 的前一半是 chosen，后一半是 rejected」**——**一个布局不变量**（**与 collator 的 `2T-1`、packing 的装填是同类**）。

**`dft_loss_func` 用 `_dft_cross_entropy`**——**DFT（动态焦点训练）是对交叉熵的改造**，**通过给不同 token 加权来改善训练**。

**「损失函数的开关（`dft_loss_func` 与普通 CE）」——「损失也是可替换策略」**。

## 关键取舍

**源码事实：** `src/llamafactory/train/trainer_utils.py`（978 行）定义 `create_custom_optimizer`（六条 `if finetuning_args.use_*` 分支返回 GaLore / Apollo / LoRA+ / BAdam / Adam-mini / Muon 优化器，无匹配返回 None）、`get_batch_logps(logits, labels, label_pad_token_id=IGNORE_INDEX, ld_alpha=None)`（`labels = labels[:, 1:].clone()` / `logits = logits[:, :-1, :]` / `loss_mask = labels != label_pad_token_id` / `labels[labels == label_pad_token_id] = 0  # dummy token` / `torch.gather(logits.log_softmax(-1), ...)`，`ld_alpha` 分支用 `num_examples = labels.shape[0] // 2` 拆 chosen/rejected）、`dft_loss_func` / `_dft_cross_entropy` / `create_ref_model` / `asft_loss_func` / `_kl_divergence`。

**架构推论：** 「优化器工厂的 if 链」是**「变体用参数表达」的务实形态**——**但可注册性不如 converter/template 的注册表**。

**架构推论：** 「pad 填 dummy token 再外部 mask」是**「接口约束下的技巧」**——**gather 不能跳过位置，所以先填无害值**。**这与主核的「先填默认值再覆盖」是同一手法**。

**架构推论：** 「chosen/rejected 各占 batch 一半」是**「batch 布局不变量」**——**要求 collator 与损失计算严格遵守同一约定**。

**架构推论：** 「损失也是可替换策略（`dft_loss_func` / 普通 CE）」是**「策略可插拔」在损失层的体现**。

**而有一处主核明显更强：「损失/代价的构成要能被分解查看」。** **PG 的 `EXPLAIN (ANALYZE, BUFFERS)` 把代价拆成规划、I/O、CPU 各项**；**LlamaFactory 的训练 loss 只有一个标量**——**偏好学习里「主损失 vs KL 约束 vs 长度惩罚」各占多少没有分解视图**。

对 agent 工程最直接的价值有五条。其一，**「优化器/策略用工厂按配置选」**：agent 的组件创建要集中。其二，**「接口约束下先填无害值再 mask」**：agent 的批量处理要处理无效项。其三，**「batch 布局不变量要跨组件一致」**：agent 的上下游要共享数据契约。其四，**「损失/目标也是可替换策略」**：agent 的目标函数要可切换。其五，**「复合目标要能分解查看」**：agent 的多目标奖励要分项统计。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/llamafactory/train/trainer_utils.py` | `create_custom_optimizer` | 六种优化器的工厂（if 链） |
| `src/llamafactory/train/trainer_utils.py` | `create_ref_model` | DPO/PPO 的冻结参考模型 |
| `src/llamafactory/train/trainer_utils.py` | `get_batch_logps` | 偏好学习的 log 概率（错位 + 掩码） |
| `src/llamafactory/train/trainer_utils.py` | `dft_loss_func` / `_dft_cross_entropy` | DFT 动态焦点损失 |
| `src/llamafactory/train/trainer_utils.py` | `asft_loss_func` / `_kl_divergence` | 其他损失与 KL 约束 |
| `src/llamafactory/train/trainer_utils.py` | `create_custom_scheduler` | 学习率调度器工厂 |

## 参考

- [LlamaFactory 源码仓库](https://github.com/hiyouga/LlamaFactory)
- [LlamaFactory 源码：src/llamafactory/train/trainer_utils.py](https://github.com/hiyouga/LlamaFactory/blob/main/src/llamafactory/train/trainer_utils.py)
- [DPO 论文（arXiv:2305.18290）](https://arxiv.org/abs/2305.18290)
- [PostgreSQL `EXPLAIN` 文档](https://www.postgresql.org/docs/current/using-explain.html)

## 与主核 / AI 的关系

LlamaFactory 的训练工具与损失与主核（多模态数据库内核）在「**横切 utilities 怎么组织、复合目标怎么分解**」这个问题上同构。

**「优化器工厂的 if 链」在主核里有极其精确的对应：PostgreSQL 的 `CreateFunction` 与 `fmgr` 分派。** **PG 按函数 OID 查 `pg_proc` 找到实现函数**，**按 `prokind` 区分普通函数/聚合/窗口函数**——**「按配置/类型分派到不同实现」**。

**「pad 填 dummy token 再外部 mask」在主核里有极其精确的对应：PostgreSQL 的元组 NULL 位图。** **PG 的元组里 NULL 列的位置仍占空间，`t_isnull[i]` 标记它无效**——**「先占位再标记无效」是定长结构的通用手法**。

**「chosen/rejected 各占 batch 一半」在主核里有精确对应：PG 的 `Append` 节点的子计划顺序不变量。** **执行器依赖「子计划按固定顺序产出」**——**「跨组件的布局不变量」是两边共同的风险点**。

**「损失也是可替换策略」在主核里有精确对应：PG 的代价函数可替换（`pg_proc.procost` 与自定义代价函数）**——**「目标/代价也是可配置策略」**。

**「复合目标要能分解查看」在主核里有教科书级对应：PostgreSQL 的 `EXPLAIN (ANALYZE, BUFFERS)`。** **PG 把总代价拆成 `shared read/write` / `temp read/write` / CPU 各项**——**「复合指标要能分解」是排障的前提**。

**对 agent 的启示**：**agent 的多目标奖励（相关性 + 安全性 + 成本 + 延迟）也该分项统计**——**否则「总奖励低了」无法定位是哪个目标拖累**。

对 agent 工程最直接的价值有五条。其一，**「组件创建要集中在工厂」**：agent 的模型/工具创建要集中。其二，**「接口约束下先填无害值再 mask」**：agent 的批量处理要处理无效项。其三，**「跨组件的数据布局不变量要显式」**：agent 的上下游要共享契约。其四，**「目标函数要可切换」**：agent 的优化目标要可配置。其五，**「复合目标要能分解查看」**：agent 的多目标奖励要分项统计。**
