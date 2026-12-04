---
project: flashrag
feature: dataset
page_type: feature
schema_version: 1
title: 数据集与样本
refs:
  - path: ./flashrag/dataset/dataset.py
    symbols: [Item, Dataset]
---
## 一句话职责

`dataset.py`（184 行）定义两个类：`Item` 是**单条样本的容器**，`Dataset` 是**整个数据集的容器**；职责是把研究数据集（`.jsonl` / `.json` / `.parquet`）读成统一结构，并提供一个"新增字段自动落到 `output`、读取属性自动穿透到 item"的魔术访问层。它**不负责检索索引、不负责评测指标**。`Item` 的 docstring 把契约说得非常清楚：「A container class used to store and manipulate a sample within a dataset. Information related to this sample during training/inference will be stored in `self.output`. Each attribute of this class can be used like a dict key (also for key in `self.output`).」六个预设字段在 `__init__` 里逐个从 `item_dict` 取值并给默认值：`id`（默认 `None`）、`question`（默认 `None`）、`golden_answers`（默认 `[]`）、`choices`（默认 `[]`）、`metadata`（默认 `{}`）、`output`（默认 `{}`），最后**把整个原始字典挂到 `self.data`**——这一份"原始数据不丢"的设计让 `to_dict()` 能在导出时把输入字段与推理产物合并回去。`Dataset` 的 docstring 是「A container class used to store the whole dataset. Inside the class, each data sample will be stored in `Item` class. The properties of the dataset represent the list of attributes corresponding to each item in the dataset.」——"数据集属性 = 各 item 同名属性的列表"这句话解释了后面 `__getattr__` 的全部行为。

这一层的职责边界也可以从"不做什么"划清：它不建立索引、不算指标、不调用模型，只负责"把数据读进来、把中间产物挂上去、把结果写出去"。流水线对它的使用方式高度一致：`dataset.question` 取问题列表，`dataset.update_output(key, value_list)` 批量挂结果，`dataset.retrieval_result` / `dataset.pred` 再取回某一步的产物，最后 dataset.save(path) 落盘。整个 RAG 流程因此可以被理解为对 Dataset 这份可变容器的一连串字段扩充：对 `Dataset` 这份可变容器的一连串字段扩充"：检索阶段加 `retrieval_result` / `doc_scores`，精炼阶段加 `refine_result`，提示阶段加 `prompt`，裁判阶段加 `judge_result`，生成阶段加 `pred`，评测阶段再加 `output["metric_score"]`。这也解释了为什么 `Item.__setattr__` 要把任何未预设字段都写进 `output`——它不是为了"动态属性"这个语言特性，而是为了让流水线代码能以最自然的方式累加中间产物。代价是这份容器没有任何 schema：字段拼错不会报错，只会多出一个空字段；类型不校验，任何对象都能挂上去（因此导出时才需要 `remove_images` / `convert_numpy` 兜底）。对研究实验来说这是灵活性，对生产系统来说这是需要额外加约束的地方。

## 机制是什么

这层的机制是**"三层字段 + 双向魔术访问"**。

三层字段是：**预设字段**（`id` / `question` / `golden_answers` / `choices` / `metadata` / `output`）、**原始数据**（`self.data`，保留原始字典）、**推理产物**（`self.output` 里的任意键）。前两层的边界由 `update_output()` 的守卫写死：`if key in ["id", "question", "golden_answers", "output", "choices"]: raise AttributeError(f"{key} should not be changed")`——**注意 `metadata` 不在黑名单里**，所以 `item.metadata = ...` 会走 `__setattr__` 的非预设分支进而被写进 `output`，这是一个真实的不一致。

双向魔术访问由 `__getattr__` / `__setattr__` 实现。`Item.__getattr__(attr_name)` 先判 `predefined_attrs = ["id", "question", "golden_answers", "metadata", "output", "choices"]`，在内就 `super().__getattribute__(attr_name)`；否则先查 `self.output`（`if attr_name in output: return output[attr_name]`），再查 `self.data`（`try: return self.data[attr_name] except (AttributeError, KeyError): raise AttributeError(f"Attribute `{attr_name}` not found")`）。**这个查找顺序很重要**：`output` 优先于原始数据，所以推理后写进 `output` 的同名字段会"遮住"原始字段。`Item.__setattr__` 则相反方向：预设字段（含 `'data'`）走 `super().__setattr__`，其余一律 `self.update_output(attr_name, value)`——**因此 `item.some_new_field = x` 等价于 `item.output["some_new_field"] = x`**，这是整个流水线能"随手给样本挂字段"的基础。

`Dataset.__getattr__(attr_name)` 更特殊：它有两条早退守卫，`if attr_name == "data" or (attr_name.startswith("__") and attr_name.endswith("__")): raise AttributeError(attr_name)`，源码注释解释了原因：「Only reached for attributes that are not set on the dataset. Do not map `data` itself or special methods to the items: while copy or pickle rebuild a dataset, `data` does not exist yet, and looking it up here would recurse forever.」——**这是一处真实的递归防御**：`copy.deepcopy` 或 pickle 重建对象时 `data` 尚不存在，若 `__getattr__` 去 `self.data` 就会无限递归。通过守卫后返回 `[item.__getattr__(attr_name) for item in self.data]`——**注意它调用的是 `item.__getattr__` 而不是 `getattr(item, ...)`**，绕过了 Python 的常规属性查找，只走魔术方法。

另有四个 `@property` 提供"常用字段的列表视图"：`question`、`golden_answers`、`id`、`output`，各返回对应 item 字段的列表。`get_attr_data(attr_name)` 是"后构造字段"的显式版本，docstring 是「For the attributes constructed later (not implemented using property), obtain a list of this attribute in the entire dataset.」，实现为 `[getattr(item, attr_name) for item in self.data]`——**注意这里用的是 `getattr`**，与 `__getattr__` 的裸调用形成对照。

`update_output(key, value_list)` 是批量写入口：先 `assert len(self.data) == len(value_list)`，再 `for item, value in zip(...): item.update_output(key, value)`。流水线里 `dataset.update_output("retrieval_result", retrieval_results)`、`dataset.update_output("pred", pred_answer_list)`、`dataset.update_output("prompt", input_prompts)` 都走这里，**长度断言是唯一的正确性保障**。

`get_batch_data(attr_name, batch_size)` 是一个生成器：`for i in range(0, len(self.data), batch_size): yield [getattr(item, attr_name) for item in batch_items]`。这是"按批取某个字段"的官方接口，比切片再取属性更省心。

`Item.update_evaluation_score(metric_name, metric_score)` 是评测回写点：`if "metric_score" not in self.output: self.output["metric_score"] = {}`，然后 `self.output["metric_score"][metric_name] = metric_score`——**评测分数统一挂在 `output["metric_score"]` 这个嵌套字典下**，`Evaluator.evaluate()` 正是这样回填的。

`to_dict()` 与 `save()` 构成导出链路：`to_dict()` 先 `output = remove_images(self.data)`（从 `flashrag.dataset.utils` 导入），再 `output['output'] = remove_images(convert_numpy(self.output))`，并**只在导出的副本里**清理提示中的图片：`if 'prompt' in output['output']: output['output']['prompt'] = clean_prompt_image(output['output']['prompt'])`——注释写明「Clean prompt images only in the exported copy.」，即**内存里的对象仍保留图片**，只有落盘时剥掉，避免 JSON 序列化失败。`metadata` 非空时再 `output["metadata"] = remove_images(convert_numpy(self.metadata))`。`save(save_path)` 则 `json.dump([item.to_dict() for item in self.data], f, indent=4, ensure_ascii=False)`——**`ensure_ascii=False` 保证中文不转义**。

## 怎么实现的

`Dataset._load_data()` 是唯一的数据入口，docstring 是「Load data from the provided dataset_path or directly download the file(TODO).」——**`TODO` 就在原文里**，说明自动下载至今未实现。它先 `if not os.path.exists(dataset_path): raise FileNotFoundError(f"Dataset file {dataset_path} not found.")`，注释里写着 `# TODO: auto download: self._download(self.dataset_name, dataset_path)`。

格式分支有三条。`.jsonl` / `.json` 共用一段逻辑：先用 `open(dataset_path, "r", encoding="utf-8")` 打开，若后缀是 `.json` 则 `f.read(1)` 读首字符并跳过前导空白（`while first_char and first_char.isspace(): first_char = f.read(1)`），然后 `f.seek(0)` 回退；接着判断 `if first_char == "[":` 走 `data = [Item(item_dict) for item_dict in json.load(f)]`（整体 JSON 数组），否则走 `data = [Item(json.loads(line)) for line in f]`（逐行 JSON 对象）。源码注释解释了这个宽容设计：「Dataset.save writes JSON arrays; older .json files can still contain one JSON object per line, just like .jsonl.」——**因此 `Dataset.save()` 写出的 `.json` 数组能被自己读回来，而历史遗留的逐行 `.json` 也仍可读**，这是"读写自洽 + 向后兼容"的双重考虑。注意 `.jsonl` 分支里 `first_char` 恒为空字符串 `""`，因此恒走逐行解析，这个变量在 `.jsonl` 路径上是冗余的。

`.parquet` 走 HuggingFace `datasets`：`hf_data = datasets.load_dataset('parquet', data_files=dataset_path, split="train")`，然后关键一行 `hf_data = hf_data.cast_column('image', datasets.Image())`——**这是多模态数据集必须的**，把 image 列从原始字节转成 `PIL.Image` 对象，后续 `CLIP` 编码与 `remove_images` 才能正常工作。然后 `for item in hf_data: item = Item(item); data.append(item)`。其他后缀直接 `raise NotImplementedError`。

采样逻辑在加载末尾：`if self.sample_num is not None:` 先 `self.sample_num = int(self.sample_num)`（容忍字符串配置），`if self.random_sample:` 打印 `f"Random sample {self.sample_num} items in test set."` 再 `data = random.sample(data, self.sample_num)`，否则 `data = data[: self.sample_num]`。**`random.sample` 用的是全局随机状态**，而 `Config._set_seed()` 已经在构造时固定了种子，所以采样可复现；但注意顺序：`Config` 在 `Dataset` 之前构造，种子固定在前，这个依赖是隐式的。

`Dataset.__init__` 还有一条"从内存数据构造"的路径：`data is None` 时走 `_load_data`；否则 `print("Load data from provided data")`，再 `if not data or isinstance(data[0], dict): self.data = [Item(item_dict) for item_dict in data]`，`else: assert isinstance(data[0], Item); self.data = data`。**`not data` 这个条件覆盖了空列表的情况**（空列表也包成空 `Item` 列表），而 `assert isinstance(data[0], Item)` 假定"要么全是 dict、要么全是 Item"，混合列表会被断言拦下。这条路径是 `split_dataset` / `merge_dataset` / `get_batch_dataset` 这些工具函数复用的基础——它们都通过 `Dataset(config=..., data=[...])` 构造子集，避免重新读盘。

`flashrag/dataset/utils.py`（83 行）里有配套的六个函数，构成流水线的"数据集手术刀"：`convert_numpy(data)` 递归处理 `np.ndarray` / `np.integer` / `np.floating` / `np.bool_` / `np.str_` 五类；`filter_dataset(dataset, filter_func=None)` 在 `filter_func` 为 `None` 时**直接返回原对象**（不做无谓拷贝），否则 `Dataset(config=dataset.config, data=[item for item in dataset.data if filter_func(item)])`；`split_dataset(dataset, split_symbol)` 先 `assert len(split_symbol) == len(dataset)`，再对 `set(split_symbol)` 里每个符号构造子集；`merge_dataset(dataset_split, split_symbol)` 先 `assert len(split_symbol) == sum([len(data) for data in dataset_split.values()])`，然后**用迭代器按原顺序回填**——`dataset_split_iter = {symbol: iter(dataset.data) for symbol, dataset in dataset_split.items()}`，再 `for item_symbol in split_symbol: final_data.append(next(dataset_split_iter[item_symbol]))`，这是**保序还原**的关键（`ConditionalPipeline` / `AdaptivePipeline` 分发后必须按原顺序合回）。`get_batch_dataset` / `merge_batch_dataset` 是分片与合并的对称对。

`remove_images(data)` 递归去掉 `PIL.Image.Image` 对象——对 dict 用字典推导过滤键，对 list/tuple/set 各写一遍，**tuple 与 set 的推导保留了原类型**。`clean_prompt_image(input)` 用 `try/except` 包住整个循环：`if isinstance(message.get("content"), list): message["content"] = [item for item in message["content"] if item.get("type") != "image"]`，异常直接 `return input`——**这是"尽力而为"的宽容实现**，因为 prompt 可能是字符串而不是消息列表。

`Item.__str__()` 返回 `json.dumps(self.to_dict(), indent=4, ensure_ascii=False)`，`Dataset.__str__()` 返回 `f"Dataset '{self.dataset_name}' with {len(self)} items"`——两者粒度完全不同：前者是**全量可读 JSON**，后者是一行摘要。

## 关键取舍

**源码事实：** `flashrag/dataset/dataset.py`（184 行）`Item` docstring「A container class used to store and manipulate a sample within a dataset. Information related to this sample during training/inference will be stored in `self.output`.」；`__init__`（15–22 行）六字段默认值与 `self.data = item_dict`；`update_output`（24–29 行）黑名单 `["id", "question", "golden_answers", "output", "choices"]`（**不含 metadata**）并 `raise AttributeError(f"{key} should not be changed")`；`__getattr__`（37–49 行）先 `output` 再 `self.data`，失败抛 ``AttributeError(f"Attribute `{attr_name}` not found")``；`to_dict`（58–75 行）注释「Clean prompt images only in the exported copy.」；`Dataset` docstring「The properties of the dataset represent the list of attributes corresponding to each item in the dataset.」；`_load_data`（118–157 行）docstring 含 `(TODO)`，读首字符判 `[` 的注释「Dataset.save writes JSON arrays; older .json files can still contain one JSON object per line, just like .jsonl.」，parquet 分支 `cast_column('image', datasets.Image())`，采样打印「Random sample {n} items in test set.」；`__getattr__`（187–194 行）守卫注释「while copy or pickle rebuild a dataset, `data` does not exist yet, and looking it up here would recurse forever」；`save` 用 `ensure_ascii=False`。`flashrag/dataset/utils.py` `merge_dataset` 用迭代器 `next(...)` 保序回填，`remove_images` 对 dict/list/tuple/set 四类递归，`clean_prompt_image` 用 `try/except` 兜底。

**架构推论：** "新增字段自动落 `output`"让研究代码可以随手给样本挂中间产物（`retrieval_result`、`prompt`、`pred`、`judge_result`、`refine_result`），流水线因此不需要中心化 schema；代价是任何拼写错误都会静默创建一个新字段而非报错。

**架构推论：** "`output` 优先于原始数据"的查找顺序意味着后写入的同名字段会遮住原值，调试时看到的值可能不是数据集里的原值。

**架构推论：** "`metadata` 不在写入黑名单"是一个真实的不对称：`item.metadata = x` 会被写进 `output` 而不是替换 `metadata`，与"metadata 是预设字段"的直觉相反。

**架构推论：** "`__getattr__` 的 data/dunder 守卫"是必须的防御性代码——这类"魔术方法 + 容器"组合最容易在 pickle 与 deepcopy 上炸，注释把原因写清楚是很好的实践。

**架构推论：** "读写自洽的 JSON 格式"让 `save` 的输出能被 `_load_data` 读回，且向后兼容逐行旧文件；但 `.jsonl` 路径上 `first_char` 恒空、永不走数组分支，是一个冗余判断。

**而有一处主核明显更强：**「字段演进要有 schema 与约束」。 PostgreSQL 用 catalog（`pg_attribute` / `pg_type` / `pg_constraint`）定义每张表的列名、类型、可空性与约束，任何写入都按 schema 校验，`ALTER TABLE` 也能留下清楚的演进历史；FlashRAG 的 `Item` / `Dataset` 是**无 schema 的字典容器**，字段名拼错不报错、类型不校验、`metadata` 的写入语义还自相矛盾。主核在"结构即契约"这一点上明显更强。

对 agent 工程最直接的五条启示。其一，**样本容器要区分"输入字段"与"派生字段"**，并让派生写有归属。其二，**魔术属性访问要有明确的查找顺序**，并防止递归。其三，**导出与内存表示要分开**，像 `clean_prompt_image` 那样只清理副本。其四，**保序拆分与合并要用迭代器**，别靠重建列表。其五，**无 schema 的便利性要用约束补回来**，至少给关键字段加类型校验。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `./flashrag/dataset/dataset.py` | `Item` | 单条样本容器（预设字段 + output + 原始 data） |
| `./flashrag/dataset/dataset.py` | `Item.__getattr__` / `__setattr__` | 输出优先查找、新增字段自动落 `output` |
| `./flashrag/dataset/dataset.py` | `update_output` / `update_evaluation_score` | 字段写入与评测回写（`output["metric_score"]`） |
| `./flashrag/dataset/dataset.py` | `to_dict` | 合并输入与产物、只清理导出副本里的图片 |
| `./flashrag/dataset/dataset.py` | `Dataset` | 数据集容器（属性即各 item 同名属性列表） |
| `./flashrag/dataset/dataset.py` | `_load_data` | jsonl/json/parquet 三格式加载 + 采样 |
| `./flashrag/dataset/dataset.py` | `Dataset.__getattr__` | 防递归守卫后逐 item 取值 |
| `./flashrag/dataset/utils.py` | `split_dataset` / `merge_dataset` | 保序拆分与迭代器回填 |

## 参考

- [FlashRAG 源码仓库](https://github.com/RUC-NLPIR/FlashRAG)
- [FlashRAG 数据集源码](https://github.com/RUC-NLPIR/FlashRAG/blob/main/flashrag/dataset/dataset.py)
- [HuggingFace datasets 文档](https://huggingface.co/docs/datasets)
- [Python 数据模型：__getattr__ 文档](https://docs.python.org/3/reference/datamodel.html)

## 与主核 / AI 的关系

样本容器的核心问题是"如何容纳不断增长的中间产物而不失控"。主核（`engine/db/`）用 catalog 与元组描述符解决同一问题，并且把"结构"变成了可校验、可演进的契约。

**其一，`Item.output` 对应 PG 的元组与 TOAST 组合。** 预设字段像固定列，`output` 像一个可以随时追加键的 JSON 列。PG 的 `jsonb` 也能容纳半结构化数据，但它的键有索引（GIN）、有长度统计（`pg_column_size`）、有约束能力；FlashRAG 的 `output` 是无索引、无统计、无约束的裸字典。

**其二，`Dataset.__getattr__` 的逐 item 取值对应 PG 的投影。** 一次 `dataset.question` 相当于对整表 `SELECT question`，但 PG 的投影会带上类型与可空性、并在缺失列时**报错**；FlashRAG 在某个 item 缺该字段时抛 `AttributeError`，但错误信息里不带是第几条样本。

**其三，`update_output` 的长度断言对应 PG 的批量写入原子性。** `assert len(self.data) == len(value_list)` 是唯一的保护，而 PG 的 `COPY` / `INSERT ... SELECT` 要么整体成功、要么整体回滚，还会校验每行的列类型与约束。

**其四，`remove_images` / `clean_prompt_image` 的导出清理对应 PG 的 `pg_dump` 与 `TOAST` 外置。** 导出时剥掉不可序列化对象，与 `pg_dump` 把 TOAST 值内联回文本同构；PG 的导出保持完整可恢复，FlashRAG 的导出会**永久丢失图片**（这正是它想要的）。

**其五，`_load_data` 的三格式分支对应 PG 的 `COPY` 格式分派。** 首字符判 `[` 的宽容解析，与 PG 的 CSV/TEXT/BINARY 各有解析器同构；PG 会在解析失败时报行号与列号，FlashRAG 的 `json.loads(line)` 抛的是裸 `JSONDecodeError`，不带行号上下文。

对 agent 工程最直接的价值有五条。其一，**派生字段要有明确归属**，别让随手赋值污染主字段。其二，**容器类的魔术方法要防递归**，pickle 与 deepcopy 是必测路径。其三，**批量写入要有长度与类型校验**，断言之外还应给出可读错误。其四，**导出与内存表示分离**，不可序列化对象只在副本里清理。其五，**拆分后必须保序合并**，用迭代器而不是重建列表。
