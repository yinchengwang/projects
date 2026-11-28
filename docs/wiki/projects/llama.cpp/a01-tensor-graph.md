---
project: llama.cpp
feature: tensor-graph
title: 张量与计算图
page_type: feature
schema_version: 1
refs:
  - path: ggml/src/ggml.c
    symbols: [ggml_context, ggml_tensor]
  - path: ggml/src/ggml-impl.h
    symbols: [ggml_cgraph]
---

# 张量与计算图

## 一句话职责

定义 ggml 的基本单元：一张张量是什么、一个计算图怎么组织、节点之间的依赖怎么记录。

## 机制是什么

**ggml 的张量与 PyTorch 的张量是两个物种。**

**PyTorch 的张量是「一个多维数组 + 一份梯度历史」**——**你不需要关心它住在哪、算子怎么执行**，**因为 autograd 与 dispatcher 替你管了**。

**ggml 的张量是「一块内存 + 一串维度 + 一串字节步长 + 一个 op」**。**它更像一块「带元数据的裸内存」**：

```c
struct ggml_tensor {
        enum ggml_type type;
        struct ggml_backend_buffer * buffer;
        int64_t ne[GGML_MAX_DIMS];   // number of elements
        size_t  nb[GGML_MAX_DIMS];   // stride in bytes
        enum ggml_op op;
        int32_t op_params[GGML_MAX_OP_PARAMS / sizeof(int32_t)];
        int32_t flags;
        struct ggml_tensor * src[GGML_MAX_SRC];
        struct ggml_tensor * view_src;
        size_t               view_offs;
        void * data;
        char name[GGML_MAX_NAME];
        void * extra;
        char padding[8];
};
```

**注意 `nb[]`（字节步长）与 `ne[]`（元素数）分开存**——**这意味着 ggml 支持「非连续张量」**：**同一块内存的不同切片可以有不同的步长**。**PyTorch 也有 stride，但 ggml 把它放在结构体最显眼处，因为「内存布局」是 ggml 的第一等公民**。

**注释里的步长公式是理解 ggml 布局的关键**：

> nb[0] = ggml_type_size(type)
> nb[1] = nb[0] * (ne[0] / ggml_blck_size(type)) + padding
> nb[i] = nb[i-1] * ne[i-1]

**三个要点**：

- **`nb[0]` 是「一个元素（或一个块）占多少字节」**；
- **「+ padding」**——**ggml 的行首会对齐**（为了向量化访存）**。**这就是 `ggml_row_size` 与 `ggml_nbytes` 的区别**；
- **`ggml_blck_size(type)`**——**量化类型是「按块」的**：**一个块里可能有多个元素**（如 Q4_0 是 32 个元素共享一个 scale）**。**所以「行大小」要除以块大小**。

**「量化按块」这一条决定了整个 ggml 的内存布局观**——**主核的多模态存储里，一个大字段也可能按块量化压缩**。

**「view 机制」让张量可以是别张量的切片**：`view_src` + `view_offs` 记录「我来自哪张量的哪个偏移」。**这避免了拷贝**——**「reshape / transpose / slice 全是零拷贝」**。

**`extra` 指针是「后端私有数据」**——注释写「extra things e.g. for ggml-cuda.cu」。**CUDA 后端会在张量上挂自己的东西**（比如 kernel 侧的描述符、scale 的指针）。**这是 C 语言的常见做法：用 void* 挂扩展数据**。

**计算图 `ggml_cgraph` 在 `ggml-impl.h` 里**——**注意它在 `impl.h` 而不在公共头 `ggml.h`**——**这说明「计算图」是内部实现，不是稳定 API**。

## 怎么实现的

**`ggml_context` 是「张量的分配器 + 生命周期管理者」**。**它不是 PyTorch 那种「device + stream + allocator」的组合，而是一个「arena」**：

**ggml 的工作方式是「先把整张图的所有张量都在 context 里建出来，再一次性执行」。** 这与 PyTorch 的「每个 op 立即执行」是完全相反的模型。

**这个选择带来的后果很实在**：

- **好处**：**可以在执行前完整分析整张图**——做算子融合、决定内存布局、把图切给不同后端；
- **代价**：**所有中间张量的内存必须同时存在**——**峰值内存远高于「逐 op 释放」的方案**。

**llama.cpp 的应对是「用 `ggml_gallocr`（图分配器）在执行时复用中间张量的内存」**——**这是 [b02](b02-alloc-pool.md) 的主题**。

**`ggml_cgraph` 的内部结构**（在 `ggml-impl.h`）包含三类信息：

- **节点数组**（`nodes`）——**哪些张量是计算节点**；
- **叶子数组**（`leafs`）——**哪些张量是输入**；
- **哈希表**（`hash`）——**按指针 + 哈希值去重**。

**「按指针去重」是 ggml 图构建的一个关键技巧**。**同一个张量被多个 op 用作输入时，图里只放一份节点**。**这靠的是 `ggml_hash_set`（一个开放寻址哈希表）**——**这是性能敏感路径上的手写数据结构**。

**「图是手写构建的，不是追踪出来的」——这是 llama.cpp 与 PyTorch 最根本的差别。** 在 llama.cpp 里，**模型前向是一个显式的 C++ 函数**，**每一层都显式调用 `ggml_mul_mat` / `ggml_add` / `ggml_soft_max`**，**每个返回的节点被挂进图**。

**这意味着「autograd 的能力」在 llama.cpp 里不存在**——**没有反向传播、没有自动求导**。**llama.cpp 只做推理**。

**但这个「手写」带来了一个 PyTorch 用户难以想象的好处：完全可预测。** **图的形状在编译期（构造期）就确定了**，**每个节点的 op 参数在构造时就固定**——**这正是「编译」与「解释」的区别**。

**`ggml_context` 还有一个用途：命名与调试。** `ggml_print_objects(ctx)` 能打印出 context 里所有张量，`name[GGML_MAX_NAME]` 是名字。**这在调试「显存占了多少、哪个张量最大」时非常有用**。

**「`GGML_MAX_DIMS` 与 `GGML_MAX_SRC` 是编译期常量」**——**张量结构体的大小是固定的**。**这意味着 `ggml_tensor` 可以静态分配、可以放进数组、可以直接 memcpy**。**代价是「维度数与输入数有上限」**。

**「`padding[8]` 手动补齐」**——**为了让结构体大小是 8 的倍数**（对齐要求）。**这与主核的 `DB_E_*` 错误码风格一致：手写 C 时，每个字节都要算清楚**。

## 关键取舍

**源码事实：** `ggml_tensor` 含 `type` / `buffer` / `ne[]` / `nb[]` / `op` / `op_params` / `flags` / `src[]` / `view_src` / `view_offs` / `data` / `name` / `extra` / `padding[8]`；`nb[]` 注释写「nb[1] = nb[0] * (ne[0] / ggml_blck_size(type)) + padding」。

**源码事实：** `ggml_cgraph` 定义在 `ggml/src/ggml-impl.h`（不在公共头 `ggml/include/ggml.h`），内含节点数组、叶子数组与 `ggml_hash_set` 哈希表。

**源码事实：** `ggml_context` 定义在 `ggml/src/ggml.c`；公共头提供 `ggml_nelements` / `ggml_nrows` / `ggml_nbytes` / `ggml_nbytes_pad` / `ggml_blck_size` / `ggml_type_size` / `ggml_row_size` / `ggml_print_objects`。

**架构推论：** 「`ne[]` 与 `nb[]` 分离」是**「布局是一等公民」的体现**。**PyTorch 的 stride 也是这样，但用户通常看不见**；**ggml 把 stride 直接放在结构体里，因为它的用户（后端实现）必须精确知道布局**。**「把实现者需要的细节放在最显眼处」是 C 库的设计取舍**。

**架构推论：** 「量化按块 + 行首 padding」是**「为向量化访存优化布局」**的直接体现。**一行数据不按元素连续存放，而是按「块」存放、并在行首对齐**——**这让 CPU 的 SIMD 加载能一次取满、不越界**。**主核的多模态存储若要做向量化扫描，同样要面对「块大小与对齐」的设计**。

**架构推论：** 「先建图后执行」vs「逐 op 执行」是**「编译」与「解释」的分水岭**。**前者能融合、能重排、能切分到多设备；后者简单但每次都有调度开销**。**llama.cpp 选了编译路线，因为推理时图结构是固定的**——**「模型结构固定 → 值得花编译成本」**。

**架构推论：** 「手写前向 vs autograd」是**「推理专用 vs 训练通用」的分野**。**PyTorch 的 autograd 是为训练设计的，推理时它的大部分能力是纯开销**；**llama.cpp 直接不要它**。**「不实现用不到的能力」是系统设计的基本原则**。

**架构推论：** 「view 零拷贝」与 PyTorch 一致，**但 ggml 的 view 语义更受限**——**它只支持「同一 buffer 内的偏移视图」，不支持跨设备视图、不支持任意 stride 组合**。**「视图能力按最常见的场景裁剪」是底层库的标准做法**。

对 agent 工程最直接的价值有五条。其一，**「布局是一等公民」**：agent 若要做自定义 kernel，必须精确控制内存布局。其二，**「量化按块 + 对齐」**：agent 的模型压缩与向量化访存要照此设计。其三，**「先建图后执行」**：agent 若有多后端需求，图的可切分性是前提。其四，**「view 零拷贝」**：agent 的长上下文切片、KV 块切分都该走视图而非拷贝。其五，**「不实现用不到的能力」**：agent 的自研路径上，**能砍掉的能力就是省下的复杂度**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `ggml/include/ggml.h` | `struct ggml_tensor` | 张量结构：类型 / 维度 / 字节步长 / op / 源 |
| `ggml/include/ggml.h` | `ggml_nbytes` / `ggml_nbytes_pad` | 张量字节数与对齐后字节数 |
| `ggml/include/ggml.h` | `ggml_blck_size` / `ggml_type_size` / `ggml_row_size` | 量化块大小与行大小 |
| `ggml/src/ggml.c` | `ggml_context` | 张量分配与生命周期管理 |
| `ggml/src/ggml-impl.h` | `ggml_cgraph` | 计算图：节点 / 叶子 / 哈希去重表 |

## 参考

- [llama.cpp 源码仓库](https://github.com/ggml-org/llama.cpp)
- [llama.cpp 源码：ggml/include/ggml.h](https://github.com/ggml-org/llama.cpp/blob/master/ggml/include/ggml.h)
- [llama.cpp 源码：ggml/src/ggml.c](https://github.com/ggml-org/llama.cpp/blob/master/ggml/src/ggml.c)
- [GGML 项目说明](https://github.com/ggml-org/ggml)

## 与主核 / AI 的关系

llama.cpp 的张量与计算图和主核（多模态数据库内核）在「**数据在内存里怎么摆**」这个问题上同构，而 llama.cpp ���露出的三条规则——**量化按块、行首对齐、视图零拷贝**——**恰好是主核多模态存储必须面对的同一批约束**。

**「量化按块 + 行首对齐」对应主核的「多模态行存储的块大小与对齐」。** 主核要把一段图像 embedding、一段音频特征写进定长页里，**必然要决定「按多大粒度切」**。llama.cpp 的答案很清楚：**按量化块切（一个块共享一个 scale），行首对齐到向量化边界**。**主核的多模态大字段若要做向量化扫描，布局规则应当与此同构**——**「一个量化单元对应一个 scale，单元边界与向量化边界对齐」**。

**「`ne[]` 与 `nb[]` 分离」对应主核的「页内偏移与变长记录布局」。** **PostgreSQL 的 `ItemPointerData` 把「行内偏移」与「行长度」分开存**，因为行是变长的；llama.cpp 的 `ne[]`（元素数）与 `nb[]`（字节步长）分开，**因为量化块的字节数与元素数不成比例**。**「逻辑形状与物理布局分开」是所有变长 / 量化存储的共同要求**。

**「视图零拷贝」对应主核的「TOAST 外部存储的切片视图」。** **PostgreSQL 把大字段外置到 TOAST 表后，读的时候仍然可以把它当成一个连续的值**——**主核的 TOAST 指针指向外部 chunk，读取时按需拼装**。**llama.cpp 的 `view_src` + `view_offs` 是同一机制的最简形式**——**「引用一段已有内存，而不是拷贝它」**。

**「先建图后执行」对应主核的「查询计划先于执行」。** **PostgreSQL 的执行是一个「计划驱动的解释器」**，但计划本身在执行前就完全确定了（哪些扫描、什么顺序、什么 join 方法）。**llama.cpp 的图构建也是「执行前的完整计划」**——**两边都是「先把要做什么定下来，再做」**。

**但两边的执行模型有一个本质差别值得点明。** **PostgreSQL 的计划是「解释」的**——**每个算子节点在执行时按行推进**，**数据是流过算子的**；**llama.cpp 的图是「编译」的**——**每个节点是「一个完整的张量运算」，整张图的所有中间张量同时存在**。

**这个差别直接决定了内存特性**：**PostgreSQL 的中间结果是「一个元组」，可以逐个流过；llama.cpp 的中间结果是「一整个张量」，必须全部驻留**。**所以 llama.cpp 必须有图分配器来复用中间张量的内存**（见 [b02](b02-alloc-pool.md)），**而 PostgreSQL 不需要**。

**「手写前向 vs autograd」在主核里有一个耐人寻味的对照。** **主核的查询层是「手写的」**——**解析、计划、执行全是显式代码**；**但主核的模态层用了「声明式」的接口**（SQL 式的算子表达式）。**llama.cpp 是彻底的手写**——**连「用哪个算子」都是 C++ 代码里写死的**。**「声明式接口在数据库里是产品需求（用户写 SQL），在推理引擎里是历史包袱（PyTorch 的产物）」**。

**「不实现用不到的能力」这条纪律，llama.cpp 贯彻得比任何项目都彻底。** **它没有 autograd、没有分布式、没有服务框架、没有多租户**——**这些在 PyTorch 生态里都是「标配」**。**代价是「要用这些能力就得换框架」，收益是「二进制只有几十 MB，能在树莓派上跑」**。

对 agent 工程最直接的价值有五条。其一，**「布局是一等公民」**：agent 若要做自定义 kernel，必须精确控制内存布局。其二，**「量化按块 + 对齐」**：agent 的模型压缩与向量化访存要照此设计。其三，**「先建图后执行」**：agent 若有多后端需求，图的可切分性是前提。其四，**「view 零拷贝」**：agent 的长上下文切片、KV 块切分都该走视图而非拷贝。其五，**「不实现用不到的能力」**：agent 的自研路径上，能砍掉的能力就是省下的复杂度。
