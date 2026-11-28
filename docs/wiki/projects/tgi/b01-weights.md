---
project: tgi
feature: weights
title: 权重装载
page_type: feature
schema_version: 1
refs:
  - path: server/text_generation_server/utils/weights.py
    symbols: [WeightsLoader, Weight, UnquantizedWeight, DefaultWeightsLoader, Weights]
  - path: server/text_generation_server/utils/hub.py
    symbols: [weight_hub_files, download_weights, try_to_load_from_cache]
---
## 一句话职责

把 Hugging Face 仓库里的权重文件取回本地，切分、映射到模型层，处理量化格式。

## 机制是什么

**这一层要解决四个问题**：

1. **「去哪儿取」**：**从 Hugging Face Hub 下载，或从本地目录读**；
2. **「怎么切」**：**一个权重文件可能横跨多个设备（张量并行）**，**也可能一个设备要多个文件**；
3. **「怎么映射」**：**HF 的参数名（如 `model.layers.0.self_attn.q_proj.weight`）要对应到模型的层**；
4. **「量化怎么表达」**：**量化后的权重不是一个普通张量**，**要特殊处理**。

**第 3 点是最麻烦的**。**不同模型的参数命名规范各不相同**——**Llama 是 `model.layers.N...`、Mistral 是 `model.layers.N...` 但层内结构不同、Falcon 又是另一套**。**TGI 的做法是「为每个模型家族写一个映射」**。

**第 4 点也有坑**：**量化权重在磁盘上是「打包的 int8 + 缩放因子 + 零点」**，**不能直接 `torch.load` 成一个普通张量**。

## 怎么实现的

**四个类**：

**`WeightsLoader` 是「加载器接口」**：

- **`get_weights`**：**取一组权重**；
- **`get_weights_col` / `get_weights_col_packed`**：**取「按列切分」的权重**（**张量并行的核心操作**）；
- **`get_multi_weights_col`**：**取多组按列切分的权重**（**QKV 融合、gate-up 融合**）；
- **`get_weights_row`**：**取「按行切分」的权重**。

**「按列切分」与「按行切分」是张量并行的两种基本操作**：

- **按列切（column parallel）**：**把权重矩阵按输出维度切开**，**每个 GPU 拿几列**，**输出要 all-gather**；
- **按行切（row parallel）**：**把权重矩阵按输入维度切开**，**每个 GPU 拿几行**，**输入要 all-reduce**。

**「`get_multi_weights_col`」的存在说明「融合权重要一起处理」**——**QKV 投影在 HF 里是三个独立张量（`q_proj` / `k_proj` / `v_proj`），但计算时通常要拼成一个矩阵**。**「按列切之后还要拼接」这个顺序很关键**——**先拼后切与先切后拼的结果布局不同**。

**`Weight` 与 `UnquantizedWeight` 是「权重句柄」**：

- **`_get_handle`**：**真正打开底层存储**；
- **`get_filename`**：**权重在哪个文件**；
- **`_get_slice`**：**权重在文件里的字节区间**；
- **`has_tensor` / `get_shape` / `get_tensor`**：**元信息与读取**；
- **`get_partial_sharded` / `get_sharded` / `get_packed_sharded`**：**切分相关的取法**。

**「`_get_slice` 返回「字节区间」」是 safetensors 的关键**——**safetensors 格式在文件头部记录了每个张量的名称、形状、**字节偏移与长度**，**所以可以零拷贝地 `mmap` 出子区间**。

**这是 safetensors 相对 pickle 的核心优势**：**pickle 要把整个对象反序列化，safetensors 只要 mmap 一段字节**。

**「`UnquantizedWeight` 与量化权重是两个类」**——**因为「非量化权重可以直接 mmap 出来，量化权重要按自己的格式解析」**。**用类型区分而不是一个类里加标志位**——**这是「不同行为用不同类型表达」**。

**`DefaultWeightsLoader` 是「默认实现」**——**真的去读文件**。

**`Weights` 是「权重集合」**——**它把加载器包装成「按名字取权重」的接口**：

- **`use_loader`**：**切换加载器**（**比如换成量化加载器**）。

**「`utils/hub.py` 是「取权重的入口」**：

- **`weight_hub_files`**：**列出需要的权重文件**；
- **`download_weights`**：**下载**；
- **`try_to_load_from_cache`**：**先试本地缓存**；
- **`_cached_weight_files`**：**已缓存的文件列表**；
- **`_weight_files_from_dir`**：**从目录读**。

**「`try_to_load_from_cache` 在下载之前调用」**——**「先看本地有没有」**。

**「`_weight_hub_files_from_model_info`」**——**根据 HF 的 `model_info` 决定要哪些文件**（**有的仓库有多个分片，有的有 `*.safetensors` 与 `*.bin` 两套**）。

## 关键取舍

**源码事实：** `server/text_generation_server/utils/weights.py` 共 442 行；类 `WeightsLoader`（`get_weights` / `get_weights_col` / `get_weights_col_packed` / `get_multi_weights_col` / `get_weights_row`）/ `Weight`（`_get_handle` / `get_filename` / `_get_slice` / `has_tensor` / `get_shape` / `get_tensor` / `get_partial_sharded` / `get_sharded` / `get_packed_sharded`）/ `UnquantizedWeight` / `DefaultWeightsLoader` / `Weights`（`use_loader` / `loader`）。

**源码事实：** `server/text_generation_server/utils/hub.py` 含 `weight_hub_files` / `download_weights` / `try_to_load_from_cache` / `_cached_weight_files` / `_weight_hub_files_from_model_info` / `_weight_files_from_dir`。

**架构推论：** 「按列切与按行切是两种基本操作」是**「张量并行的代数基础」**。**这两种操作在主核的多模态场景里也有对应**——**「按模态切分与按记录切分」**——**一个是「把不同的东西分给不同的核」，一个是「把同样的东西分给不同的核」**。

**架构推论：** 「`_get_slice` 返回字节区间」体现**「safetensors 的零拷贝设计」**。**这与主核的「页的直接映射（direct mapping）」是同一思想**——**「不拷贝数据，只建立映射」**。

**架构推论：** 「量化权重与非量化权重用不同类型」是**「不同行为用不同类型表达，而不是加标志位」**。**这与主核的「内部错误码 `E_*` 与公开层 `DB_E_*` 分开」是同一纪律**——**「类型系统要能承载差异」**。

**架构推论：** 「先拼后切与先切后拼布局不同」是一个**极易出错且极难发现的细节**。**它不报错，只是结果不对**。**这与主核的「列存下的列顺序与声明顺序不一致」是同一类陷阱**。

**架构推论：** 「先试本地缓存再下载」是**「下载是昂贵操作，要先看能不能省掉」**。**这与主核的「先查 buffer pool 再读盘」是同一思路**——**「缓存命中是常态，不是例外」**。

**而有一处 TGI 明显更受限：「参数名映射要按模型家族写」。** **这意味着「每支持一个新模型家族，就要写一份映射」**——**这正是 vllm 后来用「模型注册表 + 配置驱动的映射」要解决的问题**。**TGI 的做法把「模型差异」显式地、逐个地表达出来**，**代价是扩展成本高，收益是每种模型的映射都能做到最优**。

对 agent 工程最直接的价值有五条。其一，**「按列切与按行切是两种基本操作」**：agent 的并行切分要分清这两类。其二，**「零拷贝要用字节区间而非拷贝」**：agent 的大文件读取要走 mmap 式映射。其三，**「不同行为用不同类型表达」**：agent 的量化与非量化路径该用类型区分。其四，**「先查缓存再下载」**：agent 的模型加载要先看本地。其五，**「模型差异要么逐个写、要么抽象成配置」**：agent 接多模型时要选一条路并承担代价。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/text_generation_server/utils/weights.py` | `WeightsLoader` | 加载器接口（按列/按行/融合取权重） |
| `server/text_generation_server/utils/weights.py` | `WeightsLoader.get_weights_col` | 按列切分取权重（张量并行核心） |
| `server/text_generation_server/utils/weights.py` | `WeightsLoader.get_multi_weights_col` | 取多组按列切分的权重（QKV / gate-up 融合） |
| `server/text_generation_server/utils/weights.py` | `Weight` | 权重句柄（文件名、字节区间、分片取法） |
| `server/text_generation_server/utils/weights.py` | `UnquantizedWeight` | 非量化权重（可直接 mmap） |
| `server/text_generation_server/utils/weights.py` | `DefaultWeightsLoader` | 默认加载实现 |
| `server/text_generation_server/utils/weights.py` | `Weights` | 权重集合（`use_loader` 可切换加载器） |
| `server/text_generation_server/utils/hub.py` | `weight_hub_files` | 列出需要的权重文件 |
| `server/text_generation_server/utils/hub.py` | `download_weights` | 下载权重 |
| `server/text_generation_server/utils/hub.py` | `try_to_load_from_cache` | 先试本地缓存 |

## 参考

- [TGI 源码仓库](https://github.com/huggingface/text-generation-inference)
- [TGI 源码：server/text_generation_server/utils/weights.py](https://github.com/huggingface/text-generation-inference/blob/main/server/text_generation_server/utils/weights.py)
- [safetensors 格式规范](https://github.com/huggingface/safetensors)
- [Megatron-LM 的张量并行](https://github.com/NVIDIA/Megatron-LM)

## 与主核 / AI 的关系

TGI 的权重装载与主核（多模态数据库内核）在「**外部格式的数据怎么变成内部的、可被算子直接使用的结构**」这个问题上同构——**而且 safetensors 与 PG 的 `smgr` 存储格式是两种不同但同源的答案**。

**「按列切与按行切」在主核里有精确对应：PostgreSQL 的并行查询的两种切分方式。** **PG 的并行 Hash Join 是「按行切」（每个 worker 处理一批行，算出局部 hash 表）**，**并行 Seq Scan 是「按块切」（每个 worker 扫一段物理块）」。**这与 TGI 的「按列（输出维）与按行（输入维）」是同一类「切分维度决定通信模式」的规律**。

**更贴近的对照是「逻辑复制槽与 WAL 段」**——**PG 的 WAL 是「按时间顺序的日志流」，复制槽记录「消费到哪里了」**——**这与「权重文件的字节区间」是「一个逻辑对象在物理文件里的位置」的同一种间接**。

**「`_get_slice` 返回字节区间、零拷贝」在主核里有非常精确的对应：PostgreSQL 的 TOAST 指针。** **PG 的大字段被外置后，主表里留的是「指向外部 chunk 的指针 + 长度」**——**访问时不拷贝，只在真正要用时才展开**。**safetensors 的「字节偏移 + 长度」是同一形态**。

**而这里有一个更深的对照：「存储格式自己描述布局」。** **safetensors 的文件头部是一张张量表（名字、形状、偏移、长度）**——**「元数据与数据放在一起，读取器不需要外部 schema」**。**PostgreSQL 的 heap 页有 `PageHeaderData` 记录本页的元组数量与空闲空间，**但**表结构在系统表里，不在页里**。

**这个差别很重要：safetensors 是「自描述」的，PG 的 heap 是「依赖系统表」的」。** **自描述的好处是「零拷贝读取不需要预先知道 schema」；代价是「文件头要占空间、且不灵活的字段无法表达」**。**主核若要支持多模态的自描述存储，这个取舍必须面对**。

**「量化权重与非量化权重用不同类型」在主核里有精确对应：PostgreSQL 的 TOAST 压缩与外部存储。** **PG 里一个字段可能是「短的、压缩的、外部的」三种形态之一**，**`pg_column_compression()` 能查出来**——**「同一逻辑值有多种物理表示」**。**TGI 用类型区分，PG 用「查询压缩方式」区分**——**PG 的做法更灵活（一个字段可以逐行不同），TGI 的做法更明确（类型即契约）**。

**「先试本地缓存再下载」在主核里有教科书级对应：PostgreSQL 的 `pg_stat_statements` 与 `shared_preload_libraries`。** **更贴近的是「操作系统页缓存」与「PG buffer pool 的两级」**——**读一个文件时，先看 OS 页缓存，再看 buffer pool，都没有才读盘**。**TGI 的「先看 HF 缓存目录」是同一思路的更外层**。

**「模型差异要么逐个写、要么抽象成配置」在主核里有非常有意思的对照：PostgreSQL 的类型系统。** **PG 支持十几个内置类型，每个都有自己的一套操作符、函数与访问方法**——**「每个类型都有一份专属实现」**。**而 JSON 类型走了另一条路**——**用一套通用的 JSONB 存储 + 大量操作符**——**「差异大但同构的用通用机制，差异大且异构的用专门实现」**。

**TGI 的权重映射走的是「每个家族一份」的路**——**与 PG 的「每个类型一套」同构**。

**而有一处主核明显更强：「加载的失败要能定位到具体原因」。** **PG 的 `COPY` 失败会报出「第几行、什么值、什么问题」**；**TGI 的权重加载失败通常只能报「文件打不开」或「形状不匹配」**——**缺少「哪一行的哪一列不对」这种定位信息**。

对 agent 工程最直接的价值有五条。其一，**「切分维度决定通信模式」**：agent 的并行切分要分清按列与按行。其二，**「零拷贝要用字节区间而非拷贝」**：agent 的大文件读取要走 mmap 式映射。其三，**「自描述格式 vs 依赖系统表」**：agent 的多模态存储格式要明确选一条路。其四，**「同一逻辑值多种物理表示」**：agent 的字段形态要能被查询出来。其五，**「加载失败要定位到具体原因」**：agent 的模型加载错误要指出是哪一维不对。
