---
project: usearch
feature: world-private-and-world-mpi
title: "一个「世界」的两种实现：单进程那份的 barrier 直接返回、gather 是一次内存拷贝；MPI 那份构造里初始化、用共享内存拆出节点内小组拿 local_rank，barrier 用「逻辑或的全归约」"
page_type: feature
schema_version: 2
refs:
  - path: tools/world_mpi.cpp
    symbols: [world_t, arguments, rank, size, local_rank, barrier, gather, MPI_Init, MPI_Comm_rank, MPI_Comm_size, MPI_Comm_split_type, MPI_COMM_TYPE_SHARED, MPI_Comm_free, MPI_Allreduce, MPI_IN_PLACE, MPI_LOR, MPI_Finalize, MPI_COMM_WORLD, MPI_INFO_NULL]
  - path: tools/world_local.cpp
    symbols: [world_t, barrier, gather, arguments, memcpy]
  - path: tools/world.hpp
    symbols: [world_t, rank, size, local_rank, arguments, barrier, gather]
---

# 一个「世界」的两种实现：单进程那份的 barrier 直接返回、gather 是一次内存拷贝；MPI 那份构造里初始化、用共享内存拆出节点内小组拿 local_rank，barrier 用「逻辑或的全归约」

## 先讲个场景

一个 `tools` 里的动词（比如 insert、search）可能要**多个进程**一起跑。**而它不该知道那些进程之间怎么通信**——**于是有一个「世界」接口：问它「几个人、你是谁、等一等、收一收」。**

**这个接口背后有两份实现**：**一份给单进程、一份给 MPI。** **用哪份取决于你怎么链。**


第二层麻烦是**「多进程之间怎么对表、怎么收数」**：得有一个「等一等」与一个「收一收」。

**一句话：一个接口、两份实现。**

**两件各一段。**

**下面按文件来看。**

**一句结束：一个壳子两份实现，桥接的是「并行开不开」这一件事。**


一个 tools 里的动词，可能要被多个进程一起跑，也可能只在一个进程里跑。

所以得有一个东西，让动词不用关心底是单进程还是 MPI。


于是有一个名叫世界的接口，把「几个人、我是谁、等一等、收一收」都收进来；它后面可以接单进程，也可以接 MPI。

**下面先看结构、再看两个实现。**
## 一句话职责

`world_t` 是 `tools` 里的一个类型：四个数据成员（`rank`、`size`、`local_rank`、`arguments`）、两个动词（`barrier`、`gather`）。`world_local.cpp` 给出「单进程」的构造与实现；`world_mpi.cpp` 给出「MPI」那一份——**它是「唯一 include MPI 的那份代码」。**

## 机制是什么

### `world_local.cpp` 只有十几行实现

```
world_t::world_t(std::span<char*> given) noexcept : arguments(given) {}
world_t::~world_t() noexcept {}
bool world_t::barrier(bool failed) noexcept { return failed; }
void world_t::gather(std::span<std::uint64_t const> sent, std::span<std::uint64_t> received) noexcept {
    std::memcpy(received.data(), sent.data(), sent.size_bytes());
}
```

**构造函数只把参数存进 `arguments`**——**不动 `rank`、`size`、`local_rank`（它们走类里的默认成员初值：0、1、0）。**

**`barrier(failed)` 直接 `return failed`**——**于是「没人可等」：你传什么就还什么。** **它不阻塞。**

**`gather` 是一次 `memcpy`**——**把 `sent` 拷进 `received`、按 `sent` 的字节数。** **于是「单进程的收」就是「把自己的拷给自己」。**

**析构是空的**——**没有要收的尾。**

### `world_mpi.cpp` 的构造：四步

```
MPI_Init(&argc, &argv);
arguments = {argv, static_cast<std::size_t>(argc)};
MPI_Comm_rank(MPI_COMM_WORLD, &world_rank);
MPI_Comm_size(MPI_COMM_WORLD, &world_size);
MPI_Comm node; MPI_Comm_split_type(MPI_COMM_WORLD, MPI_COMM_TYPE_SHARED, world_rank, MPI_INFO_NULL, &node);
MPI_Comm_rank(node, &node_rank);
MPI_Comm_free(&node);
```

**一**：`MPI_Init` 启动 MPI **并把命令行改写成「后面的参数」**——**于是构造里存下的 `arguments` 是「启动器拿走了它自己那些之后」的。**
**二**：从 `MPI_COMM_WORLD` 拿 rank 与 size。
**三**：用 `MPI_Comm_split_type(..., MPI_COMM_TYPE_SHARED, ...)` **按共享内存把一个节点里的进程拆成一个小组**——**再从这个小组里取 `node_rank`**。
**四**：`MPI_Comm_free` 释放那个小组。

**`local_rank` 的来源就是第三、四步**——**「节点内第几个」。** **而 `rank` 是全局第几个。**

**析构**：`MPI_Finalize()`——**与 `MPI_Init` 配对。**

<figure class="wiki-viz" data-viz="usearch-f92-world-two-impls" data-kind="flow-chart" data-title="同一个 world，两种实现"></figure>

<figure class="wiki-viz" data-viz="usearch-f92-world-ranks-and-args" data-kind="matrix-grid" data-title="三个编号，各管一段"></figure>

### `barrier` 的「全归约」

```
bool world_t::barrier(bool failed) noexcept {
    int any_failed = failed;
    MPI_Allreduce(MPI_IN_PLACE, &any_failed, 1, MPI_INT, MPI_LOR, MPI_COMM_WORLD);
    return any_failed;
}
```

**`failed`（布尔）先变成一个整数**——**然后 `MPI_Allreduce` 用它做一次「逻辑或」归约**、**并且 `MPI_IN_PLACE` 说明「结果写回同一个变量」。**

**「`MPI_LOR`」**——**逻辑或：只要有一个参与者为真、结果就为真。** **而 `MPI_Allreduce` 把结果给**所有**参与者**——**于是每个进程都拿到「有没有人失败」这个同一个答案。**

**「`MPI_IN_PLACE`」**——**输入输出同一个缓冲区（`&any_failed`）**——**于是不用另给一个接收数组。**

**这个「barrier 兼问『有没有失败』」的设计**：**它在等的同时把「有人失败了吗」广播出去。** **于是「等」与「汇总」是一件事。**

### `world_t` 的四个字段

**按 `world.hpp` 的声明**：

| 字段 | 默认 | 含义 |
|---|---|---|
| `rank` | `0` | 全局第几个（从零数） |
| `size` | `1` | 一共几个 |
| `local_rank` | `0` | 节点内第几个 |
| `arguments` | `{}` | 程序参数 |

**三个 `std::size_t` 加一个 `std::span<char*>`**——**于是零点就是「单进程」。** **那条「默认值」正是 `world_local` 能不动它们的原因。**


把这两层放在一起看，这一页的主题是**「一份接口、两份实现」**：单进程与 MPI。

**那个 `world_t` 里 `arguments` 的注释说「启动器拿走它自己那些之后」。**

**那个 `rank` 与 `local_rank` 是两套编号**——**于是多节点时要分清用哪个。**

**那句「只通过 barrier 与 gather 说话」的注释把接口收窄到两个动词**——**于是「能不能 map」不在这个世界里。**

**两份实现都在同一个命名空间 `unum::usearch::tools` 里**——**于是同一个 `world_t` 名字。**

**那个 `gather` 只写进 rank 0 的接收区**——**注释说别的 rank 不做。**

**那个 `MPI_Info` 传的是 `MPI_INFO_NULL`**——**于是拆小组不带头信息。**

**那个 `world_t` 用 `noexcept` 标了这些函数**——**于是它们承诺不抛异常。**
## 数据结构长什么样

一个结构、两份实现，四个成员里三个编号一个视图。

这个结构复刻了 MPI 里几个常用的概念，只是包成 C++ 的名字。

先说形状：四个成员里三个是编号、一个是参数视图。

它的形状很小，三样编号与两个动词就够了。

那个世界结构体有三个编号与一个参数视图；两个动词在每份实现里各写一遍。

### 那个 `world.hpp` 的一个注释说明了它的纪律

**头文件里有一句：「每个动词都只通过 `world_t::barrier` 与 `world_t::gather` 说话」。** **于是别的代码不直接碰 MPI。**

**而 `world_mpi.cpp` 的注释说它是「唯一 include MPI 的那份」。** **这两句互相印证——**于是「要换一种并行后端、只改这一个文件」。** **本页只按注释确认这一点。

### 那个 `gather` 的参数是 `uint64_t`

**`gather(std::span<std::uint64_t const> sent, std::span<std::uint64_t> received)`**——**于是「收来的」是一份 64 位整数。** **那条注释说「把每个 rank 的 `sent` 按排在 `received` 里、rank 一个接一个」。**

**只对 rank 0 有意义**（注释说别的 rank 不做）——**于是「收」这件事只在一个地方。**

### 那个 `local_rank` 与 `rank` 的关系

**两者都从零数。** **若都在一个节点上（单节点多进程）、那两者相等；多节点时 `rank` 是全局、`local_rank` 是节点里。** **本页只按共享内存拆分这一步说它们的关系，不推断数值关系。**

### 那个 `world_t` 的构造签名

**它收 `std::span<char*> given`**——**一个「程序名加参数」的视图。** **于是在 `world_mpi` 那份里，`MPI_Init` 之后参数被改写、再存进 `arguments`。**


### 那个 `arguments` 是「程序名加参数」

**它是一个 `std::span<char*>`**——**于是指向那组 `argv`。** **于是这个「世界」只存一个「视图」、不拥有那几个字符串。**

### 三个 `std::size_t`

**`rank`、`size`、`local_rank` 都是 `std::size_t`**——**于是无符号。** **那三个初值 `0`、`1`、`0` 都是这一类型。**

### 为什么叫「世界」

**MPI 里那个默认通信子叫 `COMM_WORLD`**——**于是「world」这个词是借它的。** **本页只按命名说。**

**四个成员、两个动词。**

**一个类型、四个字段、两个动词。**

**`world.hpp` 里没有方法体。**

**一个结构体、没有私有成员。**

**两个动词没有缺省实现。**

**一个类型、两种构造。**

**一份头文件、两份实现。**

**那份 `world.hpp` 声明了四个成员与两个动词。**

四个成员里没有一个容器，也没有指针之外的所有权。


四个成员都是公开的，外面能直接读也能直接改，没有私有字段。


三个编号都是从零开始的无符号数，参数视图只是指向外部数组。

**两份 cpp 各实现这三个函数。**
## 怎么实现的

### 为什么 `world_local` 的 `barrier` 是「直接返回」

**单进程没有别人可等**——**于是「等」是空操作。** **而「返回 `failed`」让它保留「调用方传进的真假」——**于是「调用方的失败标记」能传下去。** **这条与 MPI 那份的「归约」不同：** 那边是「所有人的或」、这边是「就我自己」。**

### 那个 `MPI_IN_PLACE` 的一个效果

**结果写回 `&any_failed`**——**于是调用方读那个变量就是「汇总后的答案」。** **而没有 `MPI_IN_PLACE` 的话要再给一个输出数组。**

### 那个 `node` 通信子的「拆完就释放」

**`MPI_Comm_free(&node)` 在构造里就调了**——**于是那个小组不活着。** **而只把 `node_rank` 这个数留下来。**

### 那个 `world.hpp` 里 `rank`/`size`/`local_rank` 的初值

**三者分别是 0、1、0**——**于是「默认」就是一个「只有一个人」的世界。** **这条让 `world_local` 几乎不用写构造。**


**`world_t` 的构造在 `world_local.cpp` 与 `world_mpi.cpp` 各有一份**——**于是同一个类型、两份构造。**

**`world_local.cpp` 里那个 `gather` 的 `sent` 与 `received` 都是 span**——**于是它能直接取 `.data()`。**

**`world_mpi.cpp` 里 `gather` 没在这个文件里**——**于是它可能在别处实现。**

**两个实现文件的版权年份一个 10 月 12、一个 10 月 18**——**本页只按头注释的日期说。**

**`world_local.cpp` 里没有 include `<mpi.h>`**——**于是它不依赖 MPI。**

**两个实现的文件名一个带 `local`、一个带 `mpi`**——**于是「选哪个」是在链接时定。**

**那个 `world_local` 的文件头说「一个进程的世界」**——**于是它的名字与用途对应。**

**`MPI_Allreduce` 的那个返回码没有被检查**——**本页只按这一行代码说。**
## 一次操作里数据怎么变

**单进程**：构造 → `arguments` = 给的那些；`rank = 0`、`size = 1`、`local_rank = 0`。**`barrier(true)` → 返回真。** **`gather(sent, received)` → 把 `sent` 拷进 `received`。** **析构 → 无操作。**

**MPI**：构造 → `MPI_Init` → 拿 `rank`、`size` → 拆共享内存小组 → 拿 `node_rank` → 释放小组 → 存 `arguments`（被 MPI 改写过）。**`barrier(false)` → 所有人做逻辑或 → 若没人传真则都拿到 `0`、否则都拿到 `1`。** **析构 → `MPI_Finalize`。**


**再看「单进程的 `gather` 拷贝的字节数」**：**是 `sent.size_bytes()`**——**于是「拷 `sent` 那么长」、不是 `received` 那么长。**

**一个 `size_t` 的事**：**四个成员里三个是 `size_t`、一个是 span**——**于是「零点」与「单进程」走的是同一组默认值。**

**再看 `barrier` 在两边「同一个调用」的结果**：**单进程传 `false` → 得 `false`；MPI 里若没人传真 → 得 `0`（假）。** **若有一人传真 → MPI 里全都得 `1`（真）。**

**一个细节：`MPI_Allreduce` 的计数是 `1`**——**于是它归约的是一个整数、不是一份数组。**

**再看一个「两个进程、一个失败」**：各传自己的 `failed`，归约后两个都拿到 `1`——**于是「有没有人失败」在每个进程那里是同一条答案。**

**「`MPI_Comm_split_type` 的 `key` 参数传 `world_rank`」**——**于是那个小组里的次序按全局 rank 来排。** **本页只按这行参数确认。**

**「`world_local` 的构造把参数直接存」**：**`arguments(given)`** 是成员初始化列表——**于是构造时一次赋值。** **而它不改 `given` 那个 span 本身。**

**「`MPI_Init` 之后的 `argc`/`argv`」**：**它可能改写那两个变量**——**于是 `arguments = {argv, argc}` 用的是改写后的。** **本页只按代码顺序确认。**

**「一个单进程的 `gather` 传两份长度不同的 span」**：**拷的是 `sent.size_bytes()`**——**于是若 `received` 更短、会越界；本页只指出这一点、不推断会不会发生。**

**「`size` 在 MPI 里是进程总数」**——**于是这个字段与「单进程的 `1`」同义。**

**「`MPI_Finalize` 在析构」**：**一个 `world_t` 从生到死正好配一次 `MPI_Init` 与一次 `MPI_Finalize`**——**于是它的生命期就是整个 MPI 的生命期。**

**「单进程那份」没有 `MPI_Init`、也没有 `MPI_Finalize`**——**于是它从生到死都不涉及 MPI。**

**「`node_rank` 初值是零」**：**从小组里取之前是零、取了之后是它的位置。** **这个局部变量只用来填 `local_rank`。**

**「`world_rank` 与 `world_size` 初值是 0 与 1」**：**先给默认、再被 MPI 填上。**


一次「等一等」在两边都给回一个真假，一次「收一收」在两边都把发的那份收进接收区。

**「`world_local` 的 `barrier(false)`」**：**返回假。** **「`world_local` 的 `barrier(true)`」**：**返回真。**
## 关键取舍

- **「世界」是一个类型、两个实现。** 动词不必知道后端；代价是「世界里能做的不多（map 不了、只等与收）」。
- **单进程是默认值加上十几个字。** 零依赖；代价是「没有并行」。
- **MPI 那份是唯一 include MPI 的文件。** 可换后端；代价是「想换别的并行模型也要仿这份」。
- **`MPI_Comm_split_type` 按共享内存拆节点小组。** 得到 `local_rank`；代价是多一步通信子管理。
- **拆完就 `MPI_Comm_free`。** 不持有；代价是「以后再要节点小组得重建」。
- **`barrier` 同时做「有没有失败」的全归约。** 等与汇合在一起；代价是它不是一个纯粹的「等」。
- **用 `MPI_LOR` 与 `MPI_IN_PLACE`。** 省一个缓冲区；代价是「结果写回你的变量」。
- **`world_local` 的 `gather` 是 `memcpy`。** 简单；代价是只有「自己的」。
- **析构里 `MPI_Finalize`。** 配对；代价是「多次构造/析构」要看 MPI 的规则。


九条取舍的共同背景是**这是一个「把并行壳子藏起来」的小接口**。

**「allreduce 让所有进程拿到结果」比「只让 rank 0 知道」贵一些**——**代价换来的都是「同一个答案」。**
## 边界与常见误解

- **单进程的 `barrier` 直接返回 `failed`。** 不阻塞。
- **单进程的 `gather` 是 `memcpy`。** 拷 `sent` 的字节数。
- **MPI 的 `barrier` 做的是「逻辑或全归约」。** 不是单纯的屏障。
- **`local_rank` 是节点内、`rank` 是全局。** 由共享内存拆分得到。
- **MPI 构造里 `MPI_Init` 会改写参数。** 存下的 `arguments` 是改写后的。
- **那份 MPI 文件是唯一 include MPI 的地方。** 按注释。
- **`world.hpp` 的默认是一个人的世界。** `rank=0`、`size=1`、`local_rank=0`。

- **`gather` 拷的是 `sent` 的字节数。** 不是 `received` 的。
- **单进程那份析构是空的。** 没有 MPI 要结束。
- **单进程的 `barrier` 传什么还什么。** 不改变真假。
- **`MPI_Allreduce` 归约一个整数。** 计数是 1。
- **每个进程拿到同一个归约结果。** 全归约。
- **节点小组按全局 rank 排。** 那是那个 `key` 参数。
- **本地构造存参数用的是成员初始化列表。** 一次赋值。
- **MPI 存的是 `MPI_Init` 之后的参数。** 顺序如此。
- **单进程 `gather` 拷 `sent` 那么长。** 长度要注意。
- **`size` 是进程总数。** 单进程时为一。
- **MPI 那份的生命期就是整个 MPI 的生命期。** 一对 init 与 finalize。
- **本地那份不涉及 MPI。** 没有 include mpi。
- **两个局部 rank 变量初值是零。** 被 MPI 填。
- **`node_rank` 只用来填 `local_rank`。** 不另存。
- **本地 `barrier` 原样返回。** 不改变。

- **`barrier` 在两边都给回一个真假。** 本地原样返回、MPI 是全归约。

- **`MPI_Info` 传空。** 拆小组不带头信息。
## 源码落点

- [`world_local` 的构造、析构与 `barrier`](/D:/opensource-repos/vector/usearch/tools/world_local.cpp#L11-L17)：`world_t::world_t(std::span<char*> given) noexcept : arguments(given) {}`、`bool world_t::barrier(bool failed) noexcept { return failed; }`。
- [`world_local` 的 `gather` 是 `memcpy`](/D:/opensource-repos/vector/usearch/tools/world_local.cpp#L19-L22)：`std::memcpy(received.data(), sent.data(), sent.size_bytes());`。
- [`world_mpi` 的文件头「唯一 include MPI」](/D:/opensource-repos/vector/usearch/tools/world_mpi.cpp#L2-L10)：`the only unit that includes MPI`、`Calls MPI through its C interface alone`。
- [`world_mpi` 的构造：`MPI_Init`、拿 `rank`/`size`、拆共享内存小组、取 `node_rank`、释放小组](/D:/opensource-repos/vector/usearch/tools/world_mpi.cpp#L15-L27)：`MPI_Init(&argc, &argv);`、`MPI_Comm_split_type(MPI_COMM_WORLD, MPI_COMM_TYPE_SHARED, world_rank, MPI_INFO_NULL, &node);`、`MPI_Comm_free(&node);`。
- [`world_mpi` 的析构 `MPI_Finalize`](/D:/opensource-repos/vector/usearch/tools/world_mpi.cpp#L29)：`world_t::~world_t() noexcept { MPI_Finalize(); }`。
- [`world_mpi` 的 `barrier` 全归约](/D:/opensource-repos/vector/usearch/tools/world_mpi.cpp#L31-L36)：`int any_failed = failed; MPI_Allreduce(MPI_IN_PLACE, &any_failed, 1, MPI_INT, MPI_LOR, MPI_COMM_WORLD); return any_failed;`。
- [`world.hpp` 的四个字段与两个动词的注释](/D:/opensource-repos/vector/usearch/tools/world.hpp#L49-L75)：`std::size_t rank = 0;`、`std::size_t size = 1;`、`std::size_t local_rank = 0;`、`std::span<char*> arguments {};`、`bool barrier(bool failed) noexcept;`、`void gather(std::span<std::uint64_t const> sent, std::span<std::uint64_t> received) noexcept;`、「Ranks talk only through barrier and gather」。

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`tools/world_mpi.cpp`、`tools/world_local.cpp` 与 `tools/world.hpp`，本页所有符号的出处。
- [`MPI_Allreduce` 参考](https://www.mpich.org/static/docs/latest/www3/MPI_Allreduce.html)：本页只用它确认「`MPI_LOR` 是做逻辑或的归约、`MPI_IN_PLACE` 是原地」这条语义。

## 与主核 / AI 的关系

这是一个「世界」类型的两种实现：单进程那份把 `barrier` 变成「直接返回」、`gather` 变成一次 `memcpy`；MPI 那份在构造里 `MPI_Init` 并按共享内存拆节点小组拿 `local_rank`、`barrier` 做的是「逻辑或的全归约」。需要记住的三条边界是——那个 `barrier` 不只是等、还顺带汇总「有没有人失败」、`MPI_Init` 会改写参数、以及只有那一份文件 include 了 MPI。把 `barrier` 当成「纯等待」，会在「有人失败」时忘记检查返回值。
