---
project: llama-factory
feature: collator
title: 数据整理器
page_type: feature
schema_version: 1
refs:
  - path: src/llamafactory/data/collator.py
    symbols: [MultiModalDataCollatorForSeq2Seq, SFTDataCollatorWith4DAttentionMask, prepare_4d_attention_mask]
---
## 一句话职责

把一个 batch 的变长样本补齐到相同长度，并为打包样本构造 4D 注意力掩码防止跨样本偷看。

## 机制是什么

**Collator 是「数据集与模型之间的最后一环」**——**它把一个 batch 的样本列表变成模型能吃的张量**。

**两个关键机制**：

1. **补齐（padding）**：**变长样本要 pad 到最长**，**并且 labels 里 pad 位置设为 `IGNORE_INDEX` 不算 loss**；
2. **4D 注意力掩码**：**打包样本里多条序列被拼在一起，**必须防止「后面的序列看到前面的序列」**——**普通 2D mask 做不到，需要 4D**。

**`prepare_4d_attention_mask` 的 docstring 给了一个极清晰的例子**：**输入 `[1, 1, 2, 2, 2, 0]`**（**两条序列：id=1 和 id=2，最后 0 是 padding**），**输出一个 6×6 的矩阵**，**只有「同一序列内部、且不看未来」的位置为 0（允许），其余为 `min_dtype`（禁止）**。

**「序列 id + 下三角」两个条件取或**——**允许注意 = 同一序列 且 不违未来**。

**第二个要点是「多模态 collator」**——**`MultiModalDataCollatorForSeq2Seq` 支持 images / videos / audios**，**并且要处理各模型特殊的 RoPE 位置计算**（**MOSS-VL 自己算 XRoPE positions**）。

**第三个要点是「模板是必需的」**——**`__post_init__` 里 `if self.template is None: raise ValueError("Template is required...")`**。**多模态 collator 必须有模板**（**因为要知道图片 token 插在哪**）。

## 怎么实现的

**`prepare_4d_attention_mask` 的关键是「索引比较」**：

```python
non_padding_mask = (attention_mask_with_indices != 0).unsqueeze(1).unsqueeze(2)
indices = attention_mask_with_indices.unsqueeze(1).unsqueeze(2)   # [bsz, 1, 1, seq_len]
indices_t = attention_mask_with_indices.unsqueeze(1).unsqueeze(3)  # [bsz, 1, seq_len, 1]
```

**`indices` 与 `indices_t` 是两个广播维度**——**一个是「列的序列 id」，一个是「行的序列 id」**，**两者相等才允许注意**。**再加上位置比较（`col <= row`）实现下三角**。

**「unsqueeze 构造广播维度」是 numpy/torch 的标准手法**——**用形状对齐代替显式循环**。

**`MultiModalDataCollatorForSeq2Seq.__post_init__` 的特殊处理**：

```python
if isinstance(self.model, PeftModel):
    self.model = self.model.base_model.model
if getattr(getattr(self.model, "config", None), "model_type", None) == "moss_vl":
    self.get_rope_func = None  # MOSS-VL computes its own XRoPE positions in model.forward.
```

**「PEFT 模型要解包到 base model」**——**因为要访问原始配置**。**「某些模型自己算 RoPE」——把 `get_rope_func` 设为 None 表示「别用通用的」**。

**「用 model_type 字符串做分支」是一个务实但脆弱的做法**——**每加一个特殊模型就要加一个 elif**。

**`SFTDataCollatorWith4DAttentionMask`** 是「带 4D mask 的标准 SFT collator」——**把打包序列的 mask 逻辑内建进来**。

## 关键取舍

**源码事实：** `src/llamafactory/data/collator.py`（644 行）定义 `class MultiModalDataCollatorForSeq2Seq(DataCollatorForSeq2Seq)`（docstring「Data collator that supports VLMs. Features should contain input_ids, attention_mask, labels, and optionally contain images, videos and audios.」，字段 `template` / `processor`，`__post_init__` 里 `if self.template is None: raise ValueError(...)`，PEFT 解包，`model_type == "moss_vl"` 时 `self.get_rope_func = None`）、`class SFTDataCollatorWith4DAttentionMask`、`def prepare_4d_attention_mask(attention_mask_with_indices, dtype)`（docstring 的输入输出示例 `[1,1,2,2,2,0]` → 6×6 矩阵，`o=0.0` 允许、`x=min_dtype` 禁止；用 `non_padding_mask` / `indices` / `indices_t` 三个广播张量）。

**架构推论：** 「4D mask 用索引比较 + 下三角」是**「用广播代替循环」**。**这与主核的「set-based 操作批量处理」是同一思想**。

**架构推论：** 「pad 位置用 IGNORE_INDEX」是**「无效数据要有显式标记」**。**这与主核的 NULL 标记、GPU 上的溢出标记张量是同一纪律**。

**架构推论：** 「模板是 collator 的必需依赖」是**「依赖要在构造时强制」**。**这与主核的「启动期校验」一致**。

**架构推论：** 「用 model_type 字符串做分支」是**「用数据驱动差异」的弱形态**——**比硬编码 if 好，但比注册表差**。**这与 TE 的「实验 API 明确警告」类似——务实但不优雅**。

**而有一处主核明显更强：「掩码的构造要能被验证」。** **PG 的 `EXPLAIN` 能展示「哪些行满足谓词」，LlamaFactory 的 4D mask 只在 docstring 里给了示例**——**没有运行时校验工具**。

对 agent 工程最直接的价值有五条。其一，**「用广播代替循环」**：agent 的批量判断要用向量化。其二，**「无效数据要有显式标记」**：agent 的填充项要标记而非混入有效数据。其三，**「依赖要在构造时强制」**：agent 的组件依赖要前置校验。其四，**「特殊差异用注册表而非字符串分支」**：agent 的模型适配要走注册表。其五，**「掩码/过滤逻辑要能被验证」**：agent 的过滤规则要能检查。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/llamafactory/data/collator.py` | `MultiModalDataCollatorForSeq2Seq` | 支持视觉/音频模型的数据整理器 |
| `src/llamafactory/data/collator.py` | `SFTDataCollatorWith4DAttentionMask` | 带 4D mask 的 SFT 整理器 |
| `src/llamafactory/data/collator.py` | `prepare_4d_attention_mask` | 2D 索引 mask → 4D 因果 mask |
| `src/llamafactory/data/collator.py` | `template` 必需校验 | collator 构造前置依赖 |
| `src/llamafactory/data/collator.py` | PEFT 解包 / `get_rope_func=None` | 特殊模型适配 |

## 参考

- [LlamaFactory 源码仓库](https://github.com/hiyouga/LlamaFactory)
- [LlamaFactory 源码：src/llamafactory/data/collator.py](https://github.com/hiyouga/LlamaFactory/blob/main/src/llamafactory/data/collator.py)
- [HuggingFace DataCollator 文档](https://huggingface.co/docs/transformers/main_classes/data_collator)
- [PostgreSQL `EXPLAIN` 文档](https://www.postgresql.org/docs/current/using-explain.html)

## 与主核 / AI 的关系

LlamaFactory 的数据整理器与主核（多模态数据库内核）在「**把一批异构输入变成统一的、带有效性标记的执行单元**」这个问题上同构。

**「padding + IGNORE_INDEX」在主核里有极其精确的对应：PostgreSQL 的 `TupleTableSlot` 与 `Natts`。** **一个 slot 有固定的列数**，**空列用 NULL 标记（`tts_isnull[]`）**——**「定长容器 + 有效性位图」是两边共同的结构**。

**「4D 因果掩码」在主核里有极其精确的对应：PostgreSQL 的 `Snapshot` 与 MVCC 可见性判断。** **一个事务只能看到「已提交且对可见」的元组**——**「可见性 = 同一系统内 + 满足时序条件」，与 4D mask 的「同一序列 + 不看未来」完全同构**。

**「用广播代替循环」在主核里有精确对应：PG 的 set-based query execution。** **PG 的 `Hash Join` 一次处理一批行**，**不做逐行循环**——**「批量集合操作」是数据库胜过应用层循环的根本原因**。

**「依赖在构造时强制」在主核里有精确对应：PG 的 `InitPlan` 时的资源检查。** **执行器在 `ExecutorStart` 时就检查所有必需的资源（锁、buffer pin、内存上下文）**——**「启动前校验」**。

**「特殊差异用 model_type 字符串分支」在主核里有对照但 PG 做得更好**：**PG 也用 `case relkind` 区分表/视图/序列**，**但更强调的是「访问方法注册表」**——**字符串分支是弱形态，注册表才是可扩展形态**。

**「掩码要能被验证」在主核里有教科书级对应：PG 的 `pg_stat_statements` 与 `auto_explain`。** **PG 能看「这个查询实际返回了多少行」，LlamaFactory 的 4D mask 只有 docstring 示例**。

对 agent 工程最直接的价值有五条。其一，**「用广播代替循环」**：agent 的批量判断要用向量化。其二，**「无效数据要有显式标记」**：agent 的填充项要标记而非混入有效数据。其三，**「依赖要在构造时强制」**：agent 的组件依赖要前置校验。其四，**「特殊差异用注册表而非字符串分支」**：agent 的模型适配要走注册表。其五，**「掩码/过滤逻辑要能被验证」**：agent 的过滤规则要能检查。**
