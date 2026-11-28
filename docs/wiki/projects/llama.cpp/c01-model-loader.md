---
project: llama.cpp
feature: model-loader
title: 模型装载
page_type: feature
schema_version: 1
refs:
  - path: src/llama-model-loader.cpp
    symbols: [llama_model_loader]
  - path: src/llama.cpp
    symbols: [llama_model_load_from_file_impl, llama_numa_init]
---

# 模型装载

## 一句话职责

从 GGUF 文件读出权重、量化类型与元信息，映射成计算图里的张量，并处理「某些权重在磁盘上、要用时才读」这类特殊需求。

## 机制是什么

**GGUF 是 llama.cpp 自己的模型格式**——**一个自描述的二进制容器**。**它要解决三件事**：

1. **张量数据**（权重本体）；
2. **元信息**（层数、维度、词表大小、量化类型）；
3. **张量名与数据的对应关系**。

**装载的核心问题不是「读文件」——那太简单了。真实的问题是：**

**「同一个模型在不同的机器上要用不同的量化布局」**。**GGUF 里存的是「原始量化数据 + 量化类型标记」，**但**实际计算需要的张量布局可能不同**（比如 CPU 上要用某种特定的排布以便 SIMD 访存）。

**所以装载要处理「文件里的布局」与「计算要用的布局」之间的转换**。

**第二个问题是「模型可能非常大，而内存有限」。** **一个 70B 的模型是 40GB**，**装不进任何消费级显卡**。**所以 llama.cpp 支持「权重留在磁盘上、用到哪块再读哪块」**（`TENSOR_READ_LAZY`）。

**第三个问题是「量化与反量化的分工」。** **权重量化后不是「直接能用」的**——**要用的时候乘上 scale**。**有些算子融合了这个反量化（直接在 kernel 里做），有些没有**（要先生成 fp16 副本）——**这决定了「哪些权重需要额外的临时空间」**。

## 怎么实现的

**`llama_model_loader` 定义在 `src/llama-model-loader.h`（276 行）**，**实现在 `src/llama-model-loader.cpp`（2077 行）**。

**「权重」这个内部结构很讲究**：

```c
struct llama_tensor_weight {
    uint16_t  idx; // source file index
    size_t   offs; // tensor data offset in the original file
    ggml_tensor * tensor;
    ...
    offs = gguf_get_data_offset(gguf_ctx) + gguf_get_tensor_offset(gguf_ctx, tensor_idx);
    if (offs + ggml_nbytes(tensor) < offs || offs + ggml_nbytes(tensor) > file->size()) {
        throw std::runtime_error(format("tensor '%s' data is not within the file bounds, model is corrupted or incomplete", ...));
    }
};
```

**三个要点**：

- **`idx` 与 `offs` 分开**：**「来自哪个文件」与「在文件里的偏移」**。**这支持「一个模型由多个文件拼成」**（sharded 模型）；
- **`offs` 的计算是「数据段起点 + 张量在数据段的偏移」**——**GGUF 的布局是「元信息段 + 数据段」**；
- **边界校验**：`offs + nbytes < offs` 检查溢出，`<= file->size()` 检查越界。**「文件可能损坏或不完整」是常态**（下载中断、传输不完整）——**必须在装载时拦下**。

**「权重的加载标志」是一组位标志**：

```c
static const int TENSOR_NOT_REQUIRED    = 1 << 0;
static const int TENSOR_DUPLICATED      = 1 << 1;
static const int TENSOR_SKIP            = 1 << 2;
static const int TENSOR_SKIP_IF_VIRTUAL = 1 << 3;
static const int TENSOR_ALLOW_RESHAPE   = 1 << 4;
static const int TENSOR_READ_LAZY       = 1 << 5; // read rows on demand instead of loading whole tensor; requires mmap for now
static const int TENSOR_NO_SCALE        = 1 << 6; // this weight takes no dequantization scale
```

**七个标志，每个都对应一个真实的场景**：

- **`NOT_REQUIRED`**：**「这个张量不是必需的」**——**模型文件里有但用不到的（比如某种可选的辅助权重）**；
- **`DUPLICATED`**：**「这个张量是重复的」**——**共享权重（tied embedding）**；
- **`SKIP`**：**「跳过不加载」**；
- **`SKIP_IF_VIRTUAL`**：**「如果是虚拟张量就跳过」**——**「虚拟张量」是「不占实际存储、由别的张量计算出来的」**（比如融合后的权重）；
- **`ALLOW_RESHAPE`**：**「允许改变形状」**——**文件里的形状与计算需要的形状不同**（比如合并 QKV 权重）；
- **`READ_LAZY`**：**「按需读行，而不是加载整个张量」**——注释写「requires mmap for now」；
- **`NO_SCALE`**：**「这个权重不需要反量化 scale」**——**因为它本来就是 fp16/fp32**。

**`READ_LAZY` 的注释特别有价值**：

> use case: keep PLE / engrams embd tensors on disk, read them on demand

**「PLE / engrams embd」是什么？** **这是 llama.cpp 为「稀疏嵌入 / 记忆嵌入」这类新特性加的机制**——**把嵌入表留在磁盘上，只在需要时读**。**「大词嵌入表是内存大头」是真实问题**（一个 15 万词的嵌入表 fp16 就是 300MB）。

**「`lazy_read` 结构」**——**注释写「set by the caller before the create_tensor() calls」**——**调用方在建张量之前设置好「哪些要惰性读」**。

**「权重的排序比较器」很有意思**：

```c
struct weight_name_comparer {
    bool operator()(const std::string & a, const std::string & b) const {
        int a_layer = -1;
        int b_layer = -1;
        sscanf(a.c_str(), "blk.%d.", &a_layer);
        sscanf(b.c_str(), "blk.%d.", &b_layer);
        if (a_layer != b_layer) {
            return a_layer < b_layer;
        }
        return a < b;
    }
};
```

**注释说「custom comparator to sort weights more nicely by layer」**——**按层号排序，而不是按字典序**。

**为什么重要？** **因为「按层序加载」能让内存访问模式更友好**——**同一层的权重在文件里是连续的、按序加载能让 mmap 的页访问更局部**。**「加载顺序影响 IO 局部性」是一个容易被忽略但真实的优化**。

**「用 `sscanf` 解析层号」是一个很朴素的实现**——**但它揭示了 GGUF 的命名约定**：`blk.N.` 表示第 N 层。

**全局统计字段**：

```c
int n_kv      = 0;
int n_tensors = 0;
int n_created = 0;
uint64_t n_elements = 0;
size_t   n_bytes    = 0;
bool use_mmap = false;
bool use_direct_io = false;
bool check_tensors;
bool no_alloc;
bool load_mtp;
```

**「`n_kv` / `n_tensors` / `n_created` 三个计数」分别对应「文件里有多少元信息项」「多少张量」「建了多少个」**——**三者的差值能立刻暴露「文件与模型结构不匹配」**。

**`use_mmap` / `use_direct_io` / `check_tensors` / `no_alloc` / `load_mtp` 是五个开关**：

- **`use_mmap`**：**用内存映射而不是读进内存**——**这是大模型能跑的关键**；
- **`use_direct_io`**：**绕过页缓存直接读**——**适合「读完就不要了」的大文件**；
- **`check_tensors`**：**校验张量（做完整性检查）**；
- **`no_alloc`**：**只算大小不真分配**——**「模拟」模式**，**用来测「这个模型需要多少显存」而不真的占**（见 [e01](e01-memory-abstraction.md) 的 `init_full` 思路）；
- **`load_mtp`**：**加载多 token 预测（MTP）权重**——**投机解码用**。

**`llama_numa_init` 在 `src/llama.cpp`**——**它是「进程级的 NUMA 初始化」**。**为什么在装载时做？** **因为 NUMA 初始化要分配内存、影响后续所有分配的位置**——**必须在任何大分配之前做**。

**`llama_model_load_from_file_impl` 是「装载的实现」**——**`llama_model_load` 是对外的 API**。

## 关键取舍

**源码事实：** `llama_model_loader` 定义在 `src/llama-model-loader.h`（276 行），实现在 `src/llama-model-loader.cpp`（2077 行）。

**源码事实：** `llama_tensor_weight` 含 `idx`（源文件索引）、`offs`（文件内数据偏移）、`tensor`；构造函数计算 `offs = gguf_get_data_offset(...) + gguf_get_tensor_offset(...)` 并校验 `offs + ggml_nbytes(tensor) > file->size()`，否则抛「model is corrupted or incomplete」。

**源码事实：** 加载标志七项：`TENSOR_NOT_REQUIRED` / `TENSOR_DUPLICATED` / `TENSOR_SKIP` / `TENSOR_SKIP_IF_VIRTUAL` / `TENSOR_ALLOW_RESHAPE` / `TENSOR_READ_LAZY`（注释「read rows on demand instead of loading whole tensor; requires mmap for now」）/ `TENSOR_NO_SCALE`。

**源码事实：** `weight_name_comparer` 用 `sscanf(a.c_str(), "blk.%d.", &a_layer)` 解析层号并按层排序，注释「custom comparator to sort weights more nicely by layer」；`lazy_read` 结构注释「set by the caller before the create_tensor() calls」，用例是「keep PLE / engrams embd tensors on disk」。

**源码事实：** 统计与开关含 `n_kv` / `n_tensors` / `n_created` / `n_elements` / `n_bytes` / `use_mmap` / `use_direct_io` / `check_tensors` / `no_alloc` / `load_mtp`；`llama_model_load_from_file_impl` 与 `llama_numa_init` 在 `src/llama.cpp`。

**架构推论：** 「权重标志承担全部特殊逻辑」是**「把变化点收敛到一处」**的设计。**「这个张量特殊在哪里」由模型定义代码声明**，**装载器按标志执行**。**这让「装载器」保持通用，让「模型定义」承载特例**——**与 vllm 的 `ModelConfig` / `quantization` 分离是同一思路**。

**架构推论：** 「`no_alloc` 模拟模式」是**「先问『要多大』再决定『要不要』」**的实践。**这与 PostgreSQL 的 `EXPLAIN` 不执行就能给出行数估计是同一类能力**——**「不真正执行就能回答『资源够不够』」**。

**架构推论：** 「`READ_LAZY` 要求 mmap」揭示了一个硬约束：**「按需读取」依赖「文件在内存里被映射」**——**没有 mmap 就必须真的读，读了就要占内存，「按需」就无从谈起**。**「某些优化依赖特定基础设施」是常见的架构约束**。

**架构推论：** 「按层序加载改善 IO 局部性」是**「访问顺序影响底层介质的代价」**的体现。**主核的多模态存储同样受此影响**——**「大字段应该聚在一起而不是分散在各行的行首」**。

**架构推论：** 「`n_kv` / `n_tensors` / `n_created` 三个计数做交叉校验」是**「用多个不变量互相验证」**的经典手法。**单个数字对不上很难查，三个数字的差值对不上立刻能定位**。

**架构推论：** 「NUMA 初始化必须在任何大分配之前」是**「进程级状态的一次性准备」**。**这与主核的「共享内存段在 postmaster 启动时分配」是同一纪律**——**有些事情必须在一切开始前定下来**。

对 agent 工程最直接的价值有五条。其一，**「变化点收敛到标志位」**：agent 的模型适配层要把特例收敛到一处声明。其二，**「先问『要多大』再决定『要不要』」**：agent 的资源预估要有模拟模式。其三，**「按需读取依赖 mmap」**：agent 要处理大嵌入表时得有这个前提。其四，**「访问顺序影响介质代价」**：agent 的大对象存储布局要照顾局部性。其五，**「多个不变量交叉校验」**：agent 的加载校验要能立刻定位「文件与模型结构不匹配」。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/llama-model-loader.h` | `llama_model_loader` | 装载器主体 |
| `src/llama-model-loader.h` | `llama_model_loader::llama_tensor_weight` | 单个权重的位置与张量 |
| `src/llama-model-loader.h` | `llama_model_loader::weight_name_comparer` | 按层号排序权重 |
| `src/llama-model-loader.h` | `TENSOR_READ_LAZY` 等七个标志 | 权重的特殊处理声明 |
| `src/llama-model-loader.h` | `llama_model_loader::lazy_read` | 惰性读取配置 |
| `src/llama-model-loader.cpp` | `llama_model_loader` | 装载实现（2077 行） |
| `src/llama.cpp` | `llama_model_load_from_file_impl` | 从文件装载模型 |
| `src/llama.cpp` | `llama_numa_init` | 进程级 NUMA 初始化 |

## 参考

- [llama.cpp 源码仓库](https://github.com/ggml-org/llama.cpp)
- [llama.cpp 源码：src/llama-model-loader.h](https://github.com/ggml-org/llama.cpp/blob/master/src/llama-model-loader.h)
- [llama.cpp 文档：GGUF 格式](https://github.com/ggml-org/llama.cpp/blob/master/docs/gguf.md)
- [llama.cpp 文档：模型加载](https://github.com/ggml-org/llama.cpp/blob/master/examples/llama-load)

## 与主核 / AI 的关系

llama.cpp 的模型装载与主核（多模态数据库内核）在「**把磁盘上的数据变成内存里可用的结构**」这个问题上同构——**而且这正是主核最核心的那件事**，只不过主核的数据是变长多模态记录、llama.cpp 的是定长量化张量。

**「装载时做布局转换」在主核里对应「页内记录的布局规范化」。** **PostgreSQL 的 heap 页里，行是变长的、有头部、有行指针**——**读出来的时候要按行指针拼装**；**llama.cpp 的量化张量在文件里是「量化块 + scale」的布局，而计算要的是「反量化后的连续数据」或「特定排布以便 SIMD 访存」**。**「文件布局 ≠ 计算布局」是两边共同要处理的问题**。

**「标志位声明特殊处理」在主核里有精确对应：`ItemIdData` 的状态位与 flag。** **PostgreSQL 的行指针有 `LP_UNUSED` / `LP_NORMAL` / `LP_REDIRECT` / `LP_DEAD` 四种状态**，**每种状态决定「读这行时该做什么」**。**llama.cpp 的七个 `TENSOR_*` 标志是同一形态**——**「用状态位把特殊情况编码进数据结构，而不是用类型分支」**。

**「`READ_LAZY` 要求 mmap」对应主核的「表空间与 TOAST 的延迟读取」。** **PostgreSQL 的 TOAST 值存在外部表里，读的时候才拉进来**；**llama.cpp 的惰性读取是「按行读嵌入表」**。**两者的共同前提都是「底层文件可以被按需访问而不用整体读入」**。

**「`no_alloc` 模拟模式」对应主核的 `EXPLAIN` 与 `pg_table_size` 的「只算不占」。** **PostgreSQL 可以查「这张表要多少磁盘」而不真的建表**；**llama.cpp 可以查「这个模型要多少显存」而不真的加载**。**这在服务启动前的容量规划里极有价值**。

**「按层序加载改善 IO 局部性」对应主核的「聚簇索引（clustered index）」。** **PostgreSQL 的堆表在物理上按插入顺序存放**，**所以「按主键顺序扫描」比随机扫描快**（因为页是连续的）；**llama.cpp 按层序加载权重，是同一个「物理顺序匹配逻辑顺序」的思路**。**主核的多模态存储如果有大字段，应该考虑类似的布局策略**。

**「`n_kv` / `n_tensors` / `n_created` 交叉校验」对应主核的「系统表与实际对象的一致性检查」。** **PostgreSQL 启动时会检查 `pg_class` 里的表数与 `pg_filenode.map` 里的实际文件是否一致**——**「元数据与实际不符」是数据库最严重的故障类型**（需要立即修复）。**llama.cpp 用三个计数的差值做同类检查**。

**而有一处主核领先：GGUF 是「自描述」的。** **GGUF 文件里带着完整的元信息（层数、维度、量化类型、张量名）**，**所以「文件本身说明了自己是什么」**。**数据库的数据文件是「不带元数据」的**——**表结构存在系统表里，数据文件只是字节**。**「自描述容器」与「元数据外置」是两种文件组织哲学**——**前者可移植（拷走就能用）、后者可查询（系统表能被索引与统计）**。**这解释了为什么主核不能直接读 GGUF，而 llama.cpp 不能直接读数据库文件**。

对 agent 工程最直接的价值有五条。其一，**「变化点收敛到标志位」**：agent 的模型适配层要把特例收敛到一处声明。其二，**「先问『要多大』再决定『要不要』」**：agent 的资源预估要有模拟模式。其三，**「按需读取依赖 mmap」**：agent 要处理大嵌入表时得有这个前提。其四，**「访问顺序影响介质代价」**：agent 的大对象存储布局要照顾局部性。其五，**「自描述容器 vs 元数据外置」**：agent 若要「拷走就能用」，该选自描述格式；若要「能被索引与统计」，该选元数据外置。
