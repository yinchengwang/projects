---
project: llama-factory
feature: converter
title: 数据格式转换
page_type: feature
schema_version: 1
refs:
  - path: src/llamafactory/data/converter.py
    symbols: [DatasetConverter, align_dataset, register_dataset_converter]
---
## 一句话职责

把 Alpaca / ShareGPT / OpenAI 等多种数据集格式，统一对齐成一个标准结构：prompt、response、system、tools、images。

## 机制是什么

**微调的一个现实问题是「数据格式五花八门」**——**同一个训练框架要吃下几十种来源的数据集**。

**LlamaFactory 的做法是「先对齐，再处理」**：

1. **识别格式**：**`dataset_attr.formatting` 告诉 converter 这是 alpaca 还是 sharegpt 还是 openai**；
2. **映射列**：**每种格式有自己的「列名映射表」**（**比如 alpaca 的 `instruction/input/output` 对应 sharegpt 的 `conversations`**）；
3. **输出统一结构**：**`_prompt` / `_response` / `_system` / `_tools` / `_images` / `_videos` / `_audios`**。

**第二个要点是「对齐后的格式是「对话式」的」**——**`_prompt` 是一串 `{"role": "user", "content": ...}`**，**`_response` 是一串 assistant 消息**。**这让后续的模板渲染与多轮对话处理有了统一输入**。

**第三个要点是「ranking 数据的 response 有多个」**——**docstring 说 `_response: [...] * N (N > 1 for ranking dataset)`**。**DPO / RM 需要「同一个 prompt 的多个回答 + 偏好排序」**，**所以 response 是列表**。

## 怎么实现的

**`align_dataset` 的完整实现揭示了「对齐」的本质**：

```python
def align_dataset(dataset, dataset_attr, data_args, training_args):
    r"""Align the dataset to a specific format.

    Aligned dataset:
    _prompt: [{"role": "user", "content": "..."}] * (2T - 1)
    _response: [{"role": "assistant", "content": "..."}] * N (N > 1 for ranking dataset)
    _system: "..."
    _tools: "..."
    _images: []
    _videos: []
    _audios: []
    """
    column_names = list(next(iter(dataset)).keys())
    kwargs = {}
    if not data_args.streaming:
        kwargs = dict(
            num_proc=data_args.preprocessing_num_workers,
            load_from_cache_file=(not data_args.overwrite_cache) or (training_args.local_process_index != 0),
            desc="Converting format of dataset",
        )

    dataset_converter = get_dataset_converter(dataset_attr.formatting, dataset_attr, data_args)
    return dataset.map(
        dataset_converter,
        batched=False,
        remove_columns=column_names,
        **kwargs,
    )
```

**五个关键点**：

1. **`_prompt` 的长度是 `2T-1`**——**T 轮对话有 `2T-1` 条 user 消息**（**user/assistant 交替，最后一个是 assistant**）——**这是一个精确的不变量**；
2. **`get_dataset_converter(formatting, ...)` 按格式名取 converter**——**注册表模式**；
3. **`dataset.map(..., batched=False)`**——**逐样本转换**；
4. **`remove_columns=column_names`**——**丢掉原始列，只留对齐后的字段**；
5. **`load_from_cache_file` 的条件**——**「不覆盖缓存 或 不是主进程」才读缓存**——**多进程预处理时只有主进程重写缓存**。

**第三个点揭示了一个分布式细节**：**`training_args.local_process_index != 0`**——**只有 rank 0 负责写缓存**，**其他进程读**。**「避免多进程同时写同一份缓存」**。

**`DatasetConverter` 家族**：

- **`DatasetConverter`**：**基类**；
- **`AlpacaDatasetConverter`**：**Alpaca 格式**（`instruction` / `input` / `output`）；
- **`SharegptDatasetConverter`**：**ShareGPT 格式**（`conversations` 列表）；
- **`OpenAIDatasetConverter`**：**OpenAI 格式**。

**`register_dataset_converter` 是注册表入口**——**加一种新格式只需注册一个 converter**，**不改 `align_dataset`**。

## 关键取舍

**源码事实：** `src/llamafactory/data/converter.py`（425 行）定义 `class DatasetConverter` / `AlpacaDatasetConverter` / `SharegptDatasetConverter` / `OpenAIDatasetConverter`、`def align_dataset(dataset, dataset_attr, data_args, training_args)`（docstring 的对齐格式「_prompt: [{role:user, content}] * (2T-1)；_response: [{role:assistant, content}] * N (N>1 for ranking dataset)；_system / _tools / _images / _videos / _audios」）、`def register_dataset_converter` / `def get_dataset_converter`；`dataset.map(dataset_converter, batched=False, remove_columns=column_names, **kwargs)`，`load_from_cache_file=(not overwrite_cache) or (local_process_index != 0)`。

**架构推论：** 「先对齐再处理」是**「数据流水线分层」**。**格式转换只做「结构归一」，不做「内容加工」**——**与模板渲染、 packing 各自独立**。

**架构推论：** 「注册表 + 基类」是**「格式扩展不改核心」**。**这与 PG 的 FDW、TE 的 Protocol 是同一族抽象**。

**架构推论：** 「只有 rank 0 写缓存」是**「共享资源要单点写」**。**这与主核的「checkpoint 只由 leader 写 metadata.json」是同一纪律**。

**架构推论：** 「`_prompt` 长度 `2T-1` 的不变量」是**「轮数的代数约束」**。**把这个不变量写进 docstring，**让后续处理能依赖它**。

**而有一处主核明显更强：「格式转换要能被验证」。** **LlamaFactory 的 `align_dataset` 没有输出校验**——**转换错了要到训练时才发现**；**PG 的 `COPY` 会在导入时逐行校验列数与类型**。

对 agent 工程最直接的价值有五条。其一，**「先对齐再处理」**：agent 的多源输入要先归一。其二，**「注册表 + 基类做扩展」**：agent 的格式适配要可注册。其三，**「共享缓存单点写」**：agent 的共享状态要单点更新。其四，**「不变量写进文档」**：agent 的数据契约要明确。其五，**「转换后要能被验证」**：agent 的数据清洗要有校验。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/llamafactory/data/converter.py` | `DatasetConverter` | 转换器基类 |
| `src/llamafactory/data/converter.py` | `AlpacaDatasetConverter` | Alpaca 格式 |
| `src/llamafactory/data/converter.py` | `SharegptDatasetConverter` | ShareGPT 格式 |
| `src/llamafactory/data/converter.py` | `OpenAIDatasetConverter` | OpenAI 格式 |
| `src/llamafactory/data/converter.py` | `align_dataset` | 格式对齐总入口 |
| `src/llamafactory/data/converter.py` | `register_dataset_converter` | 转换器注册表 |
| `src/llamafactory/data/converter.py` | `load_from_cache_file` 条件 | 只由 rank 0 写缓存 |

## 参考

- [LlamaFactory 源码仓库](https://github.com/hiyouga/LlamaFactory)
- [LlamaFactory 源码：src/llamafactory/data/converter.py](https://github.com/hiyouga/LlamaFactory/blob/main/src/llamafactory/data/converter.py)
- [HuggingFace `datasets.map` 文档](https://huggingface.co/docs/datasets/v3.0.0/package_reference/main_classes#datasets.Dataset.map)
- [Alpaca 数据集格式](https://github.com/tatsu-lab/stanford_alpaca)

## 与主核 / AI 的关系

LlamaFactory 的数据格式转换与主核（多模态数据库内核）在「**多种外部格式怎么归一成一种内部表示**」这个问题上同构——**而 PG 的 `COPY` 与类型输入函数是这个问题的经典答案**。

**「先对齐再处理」在主核里有极其精确的对应：PostgreSQL 的类型输入函数。** **不管用户用什么文本格式写 `timestamp`（`2026-01-01` / `01/01/2026` / epoch），**`timestamp_in` 都把它转成内部的 8 字节整数**——**「外部格式多样，内部表示唯一」**。

**「注册表 + 基类」在主核里有精确对应：PG 的 `pg_type.typinput`。** **每种类型注册自己的输入函数**，`COPY` 与 SQL 解析都通过 `OidInputFunctionCall` 统一调用——**「加新类型不改核心」**。

**「只有 rank 0 写缓存」在主核里有极其精确的对应：PostgreSQL 的 checkpoint 与 WAL 的 leader 选举。** **并行 vacuum 与并行 checkpointer 都有明确的 leader**，**只有它能写共享状态**——**「共享资源单点写」**。

**「`_prompt` 长度 `2T-1` 的不变量」在主核里有精确对应：PostgreSQL 的 `HeapTuple` 的结构不变量。** **PG 的元组头有 `t_hoff`（头长度）、`t_natts`（列数）**，**后续所有访问都依赖这些不变量**——**「不变量写进结构，后续代码依赖它」**。

**「转换后要能被验证」在主核里有教科书级对应：PG 的 `COPY` 逐行校验。** **PG 的 `CopyFrom` 会在导入时检查列数、类型、约束（NOT NULL / CHECK）**，**错了立刻报错并回滚**——**「导入即校验」**。

**对 agent 的启示**：**agent 若接入多种知识源（PDF / 网页 / 数据库 / API），**「先归一成统一文档结构，再处理」是唯一可维护的路**——**并且归一后要校验**。

对 agent 工程最直接的价值有五条。其一，**「先对齐再处理」**：agent 的多源输入要先归一。其二，**「注册表 + 基类做扩展」**：agent 的格式适配要可注册。其三，**「共享缓存单点写」**：agent 的共享状态要单点更新。其四，**「不变量写进文档」**：agent 的数据契约要明确。其五，**「归一后要校验」**：agent 的数据清洗要有校验。**
