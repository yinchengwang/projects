---
project: deepep
feature: n-c-c-l-communicator
title: NCCL communicator 的复用与自建
page_type: feature
schema_version: 2
refs:
  - path: deep_ep/comm/handle.py
    symbols: [NCCLCommHandle, get_nccl_comm_handle, _storage, destroy_all_managed_nccl_comm]
  - path: csrc/kernels/comm/context.cpp
    symbols: [get_local_unique_id, create_nccl_comm, destroy_nccl_comm, ncclCommInitRank, ncclCommAbort]
  - path: csrc/kernels/comm/api.hpp
    symbols: [Context, get_physical_domain_size, get_logical_domain_size, finalize]
  - path: csrc/buffers/ep.hpp
    symbols: [EPBuffer, num_context_qps]
  - path: deep_ep/buffers/engram.py
    symbols: [EngramBuffer, force_new_comm, EnvOverride]
  - path: deep_ep/buffers/bucket.py
    symbols: [BucketBuffer]
---

# NCCL communicator 的复用与自建

## 先讲个场景

你把 DeepEP 装进一个已经有几十个进程组在跑的 MoE 训练任务里。模型侧早就用 `torch.distributed` 建好了 EP 组、DP 组、PP 组，每个组后面都挂着一个 NCCL communicator：socket 已连、拓扑已探、跨卡连接已经建立。现在你要给 EP 组再开一个 `EPBuffer`，让它在这块显存上做 all-to-all。

问题来了：那块对称内存必须注册在**某个** NCCL communicator 上。`ncclCommWindowRegister` 要一个 `ncclComm_t`，`ncclDevCommCreate` 也要同一个 `ncclComm_t`，连"这个组里几个 rank 在一条 NVLink 上"这种拓扑问题都得问它。你有两个选择：

一是自己再 `ncclCommInitRank` 建一个。代价是重复一整套 bootstrap：每张卡再开一遍 socket、再交换一遍拓扑、再建立一遍跨卡连接。训练任务里进程组动辄十几个，每条再叠一份就是可观的启动时间与内存；而且两个 communicator 各自维护一套连接状态，NCCL 自己也未必能复用底层传输。

二是把 PyTorch 那个已有的号借来用。可这个号的所有权在 PyTorch 手里：它什么时候建、什么时候销毁，你说了不算。你敢不敢在别人的 `ncclComm_t` 上注册自己的窗口？敢，那你得保证自己比它活得短，或者至少在它被销毁前把手松开。

DeepEP 选的是"能借就借，借不到才自建"，并且把这个决定收进一个一百行的模块里：`deep_ep/comm/handle.py`。这一页讲的就是这个决定的三条出口、一个缓存表、一个 `managed` 布尔量，以及它们在进程生命周期里各自负责哪一段。这一页不讲缓冲区的内存划分，也不讲内核怎么搬 token——只讲"那个 `ncclComm_t` 是谁的、什么时候被创建、什么时候被销毁"。

## 一句话职责

`get_nccl_comm_handle(group)` 用一个模块级字典 `_storage` 记住"每个进程组对应的 communicator"，命中就返回、未命中就依次尝试"借用 PyTorch 的 `_comm_ptr`"和"用 unique id 自建"，并用 `NCCLCommHandle` 上的 `managed` 布尔量标明这个号该由谁销毁。

## 机制是什么

### 它解决什么

三个具体问题：

1. **同一个组不该建两次 communicator**。`EPBuffer` 要一次，`PPBuffer` 要一次，`BucketBuffer` 对每个组各要一次，`EngramBuffer` 也要一次。如果每次构造都 `ncclCommInitRank`，一个四组任务的启动期就会平白多出好几轮集合初始化。缓存表把"这个组我已经有号了"变成一次字典查找。

2. **已有 communicator 要能零成本接管**。新版 PyTorch 的进程组后端暴露 `_comm_ptr()`（`ProcessGroupNCCL` 上的这个方法），返回的就是内部 `ncclComm_t` 的地址。既然号和拓扑都是现成的，就没必要重建——这正是 README 里那句 "Able to reuse existing NCCL communicators" 的实现。

3. **旧版 PyTorch 上要能自己活下来**。`_comm_ptr` 不是稳定 API，老版本根本没有。这时唯一的办法是自己 bootstrap：拿一个 unique id，广播给组里所有 rank，各自 `ncclCommInitRank`。这条路径慢，但它是保底——库不能因为宿主框架版本旧就完全不能用。

### 它不解决什么

- **不解决 communicator 与对称内存的绑定**。这里只回答"用哪个号"，窗口注册、device communicator 创建、对称内存分配全在 `comm::Context` 里。同一张表里的号可以被多个 `Context` 各注册一次窗口。
- **不解决 PyTorch 进程组的生命周期**。复用路径拿到的是一个裸 `int64_t`，没有对 `ProcessGroup` 的任何强引用。组先被销毁、buffer 还在用，这里没有任何护栏。
- **不做引用计数**。`_storage` 是普通 `dict`，不是弱引用表，也不是 `weakref.WeakValueDictionary`。写进去的 handle 在表被清空之前不会消失。
- **不保证每张卡拿到同一个 unique id**。它只保证"每张卡都用 0 号 rank 生成的那个"——因为 `all_gather_object` 之后代码只取下标 0。

### 上下游是谁

- **上游**：`torch.distributed.ProcessGroup`，以及 `_C.get_local_nccl_unique_id` 提供的一段字节。
- **下游**：`comm::Context` 的构造函数第一个参数；再往下是 `ncclCommWindowRegister`、`ncclDevCommCreate`、`ncclTeamLsa` 这些真会用号的 NCCL 接口。
- **邻居**：`get_physical_domain_size` / `get_logical_domain_size` 这两个模块级函数也走同一张表——它们既能接一个进程组，也能接一个已经建好的 buffer。这是"查询拓扑"与"申请号"共用一条路径的地方。

## 数据结构长什么样

### NCCLCommHandle 只有三个字段

```python
class NCCLCommHandle:
    def __init__(self, nccl_comm: int, managed: bool):
        self.nccl_comm = nccl_comm
        self.managed = managed
        self.destroy = _C.destroy_nccl_comm

    def __del__(self):
        if self.managed:
            self.destroy(self.nccl_comm)
```

| 字段 | 类型 | 含义 |
|---|---|---|
| `nccl_comm` | `int` | `ncclComm_t` 指针地址，Python 侧只当不透明整数传递 |
| `managed` | `bool` | 真表示"这个号是 DeepEP 建的，销毁责任在我" |
| `destroy` | 函数对象 | 构造时绑定 `_C.destroy_nccl_comm` |

`destroy` 这个字段容易被当成方法。它不是——`self.destroy = _C.destroy_nccl_comm` 把一个 pybind11 函数对象存成实例属性，调用时才写成 `self.destroy(self.nccl_comm)`。这样写的好处是 `__del__` 期间不用担心模块已经被回收；代价是每个 handle 都多一份对该函数的引用。

`managed` 是整页唯一的状态位，它只有两个取值，却决定了完全不同的销毁路径：

- `managed=False`：号来自 `backend._comm_ptr()`，`__del__` 什么都不做，销毁权留在 PyTorch 那一侧（`NCCLCommHandle` 的类文档写的是 "or simply wraps an existing one if obtained from PyTorch"）。
- `managed=True`：号来自 `_C.create_nccl_comm`，`__del__` 调 `_C.destroy_nccl_comm`，也就是 `ncclCommAbort`。

### `_storage` 是一个有强引用的普通字典

```python
_storage = dict()
```

它放在模块顶层，进程内唯一。键有两种：

- **进程组对象本身**（`_storage[group]`）——复用路径与"不强制新建"的自建路径用它；
- **`time.time_ns()` 返回的整数**（`_storage[key]`）——只有 `force_new_comm=True` 时用它。

两种键混在同一张表里，后果是**表里每一条都是强引用**。字典活着，handle 就活着；handle 活着，`__del__` 就不会触发；`__del__` 不触发，自建的 communicator 就不会被 abort。所以这张表在语义上是缓存，在效果上是"进程期内所有 DeepEP 自建 communicator 的保管箱"。唯一能主动清空它的是 `destroy_all_managed_nccl_comm()`，而那个函数只有一行 `_storage.clear()`。

### Context 里的 comm 与 dev_comm

`comm::Context` 把号存进公开成员 `ncclComm_t comm`，另外还有一个 `deep_jit::NoRefPtr dev_comm`。两者不是一回事：

| 成员 | 生命周期 | 谁建 | 谁销毁 |
|---|---|---|---|
| `comm` | 跨越 buffer 生死，跟着 handle 走 | `get_nccl_comm_handle` | `NCCLCommHandle.__del__` 或 PyTorch |
| `dev_comm` | 与 `Context` 同生共死 | `ncclDevCommCreate(comm, ...)` | `Context::finalize` 里的 `ncclDevCommDestroy` |
| `window` | 与 `Context` 同生共死 | `ncclCommWindowRegister` | `Context::finalize` 里的 `ncclCommWindowDeregister` |

**这是本页最值得记的一张表**：host 侧的 communicator 是共享的，device 侧的 device communicator 是每个 `Context` 各一份。所以"复用了 communicator"只省下了 bootstrap，没有省下 device communicator 与窗口注册——那两件事仍然是每个 buffer 各做一遍的集体操作。

### 四个调用方各自怎么要号

| 调用方 | 取号方式 | 缓存效果 |
|---|---|---|
| `EPBuffer` | `comm.get_nccl_comm_handle(group)` | 同组第二个 buffer 直接命中 |
| `PPBuffer` | `comm.get_nccl_comm_handle(group)` | 同上，与 EP 共享同一个号 |
| `BucketBuffer` | `[comm.get_nccl_comm_handle(item) for item in self.groups]` | 每个组各一条，跨 buffer 命中 |
| `EngramBuffer` | `comm.get_nccl_comm_handle(group, force_new_comm=True)` | 每次都进新键，永不复用 |

前三个走同一条逻辑，只有 `EngramBuffer` 强制新建。这不是随手写的：它外面还包了一层 `EnvOverride`，把 `NCCL_GIN_TYPE` 与 `NCCL_GIN_GDAKI_MAX_QP_RD_ATOMIC` 两个环境变量临时设上，注释写的是 "register only GDAKI backend to accelerate init"。GIN 后端的选择是在 device communicator 创建期读环境变量的，而 device communicator 只能建在它自己掌控的号上，所以它宁愿多付一次 bootstrap。

`BucketBuffer` 那一行又不一样：它接的是 `Union[dist.ProcessGroup, Sequence[dist.ProcessGroup]]`，先把单个组规整成列表 `self.groups = [group] if isinstance(group, dist.ProcessGroup) else list(group)`，再逐组取号。所以一个 `BucketBuffer` 身上可以挂着多个 communicator，`self.nccl_comm_handles` 是一个与 `self.groups` 等长的列表。它后面还要把三个等长列表一起交给 C++（`rank_indices`、`num_ranks`、`nccl_comms`），C++ 侧按 `num_groups` 逐个建 `Context`，并断言三者长度一致。**这是全仓唯一一处"一次构造涉及多个通信域"的地方**，也是缓存表真正被用出层次感的地方：同一个组同时被 EP 与 Bucket 需要，两边命中的是同一条记录。

<figure class="wiki-viz" data-viz="comm-managed-life" data-kind="graph-relate" data-title="NCCLCommHandle 的 managed 位、_storage 的两类键与 __del__ 的实际触发条件"></figure>

## 怎么实现的

### 第一步：先查缓存，键是进程组对象本身

入口第一件事不是判断版本，而是查表：

```python
if not force_new_comm and group in _storage:
    return _storage[group]
```

`group in _storage` 用的是 `ProcessGroup` 的默认哈希——按对象身份算。这一点决定了缓存的作用域是**对象**，不是"逻辑上的组"：如果你拿两个不同的 `ProcessGroup` 包装指向同一批 rank，就会各建一个 communicator，谁也命不中谁。反过来，同一个对象无论被 `EPBuffer`、`PPBuffer` 还是 `BucketBuffer` 传进来多少次，都只有一个号。

注意 `force_new_comm` 同时出现在这里和下一步。它不是一个"开关"，而是两个短路条件的公共前缀：置真时缓存不查、`_comm_ptr` 也不用，直接掉到自建分支。

<figure class="wiki-viz" data-viz="comm-branch-flow" data-kind="flow-chart" data-title="get_nccl_comm_handle 的三条出口：缓存命中、_comm_ptr 复用、unique id 自建"></figure>

### 第二步：PyTorch 有 `_comm_ptr` 就走复用

```python
backend = group._get_backend(torch.device('cuda'))
if not force_new_comm and hasattr(backend, '_comm_ptr') and int(os.getenv('EP_REUSE_NCCL_COMM', '1')):
    _storage[group] = NCCLCommHandle(backend._comm_ptr(), False)
    return _storage[group]
```

三个条件按顺序判：

1. **`not force_new_comm`**——调用方主动要求新建就跳过。
2. **`hasattr(backend, '_comm_ptr')`**——老版本 PyTorch 没有这个方法，`hasattr` 是唯一的探测手段（没有版本号比较，也不做 `try/except`）。
3. **`int(os.getenv('EP_REUSE_NCCL_COMM', '1'))`**——默认值是字符串 `'1'`，所以不设环境变量时复用是开着的；设成 `'0'` 才关掉。

第三个条件有个隐患：`os.getenv` 的默认值只在变量**不存在**时生效。如果你在启动脚本里写了 `EP_REUSE_NCCL_COMM=`（等号右边空着），`int('')` 会抛 `ValueError`，而不是回落到默认值。README 把默认值登记为 `1`，但代码没有对空串做兜底。

`_get_backend(torch.device('cuda'))` 这一行在关掉复用时**照样会执行**——它不在任何 `if` 的保护里。所以"完全不碰 PyTorch 后端"这件事做不到，最多是"碰了但不用它的号"。

拿到 `backend._comm_ptr()` 之后，`managed` 传的是 `False`。这一位就是复用路径的全部契约：号我借来了，我不销毁。

### 第三步：没有就自建，unique id 只认 0 号

```python
nccl_unique_ids = [None, ] * group.size()
dist.all_gather_object(nccl_unique_ids, _C.get_local_nccl_unique_id(), group)
root_unique_id = nccl_unique_ids[0]
```

每一行都值得说：

- **`[None, ] * group.size()`** 先摆出一个定长列表当收集容器。`all_gather_object` 要的是"每个 rank 一个槽"的输出缓冲，长度必须等于组大小。
- **`_C.get_local_nccl_unique_id()`** 在**每个** rank 上都执行，也就是每张卡都调了一次 `ncclGetUniqueId`。这一步不建立任何连接，只是让 NCCL 生成一段会话标识，代价很低。
- **`all_gather_object`** 把这个列表按**组内 rank 顺序**填满。所以 `nccl_unique_ids[0]` 是组内 0 号 rank 的那个 id，不是全局 0 号 rank 的。
- **`root_unique_id = nccl_unique_ids[0]`** 把其余 `size - 1` 个 id 直接扔掉。这在逻辑上是必须的：`ncclCommInitRank` 要求所有 rank 用**同一个** unique id，广播后取一个固定下标是最简单的一致性来源——不需要额外协商"用谁的"，因为答案写死是 0 号。

顺带一个边界：如果组里只有一个 rank，`all_gather_object` 仍然会跑一遍，收集结果就是自己那一个。这条路径不做特判。

### 第四步：C++ 侧只是把一段字节原样搬运

Python 侧看到的 `unique_id` 是一个 `bytearray`，里面装的到底是什么，Python 不需要知道，也不该知道。C++ 侧两头各一次 `memcpy`：

```cpp
pybind11::bytearray get_local_unique_id() {
    ncclUniqueId unique_id;
    NCCL_CHECK(ncclGetUniqueId(&unique_id));
    std::vector<char> result(sizeof(ncclUniqueId));
    std::memcpy(result.data(), &unique_id, sizeof(ncclUniqueId));
    return {result.data(), result.size()};
}
```

反向的 `create_nccl_comm` 先 `cast<std::string>()` 拿回字节内容，再 `memcpy` 回一个 `ncclUniqueId` 变量，然后才用它。长度完全由 `sizeof(ncclUniqueId)` 决定——这是个 NCCL 编译期常量，DeepEP 从不去猜它是多少。所以 unique id 在 Python 世界里就是一个不透明 blob，跨进程传输走的是 `all_gather_object` 的 pickle 通道，与 NCCL 的初始化协议无关。

### 第五步：`ncclCommInitRank` 是阻塞的集合调用

```cpp
ncclComm_t comm;
NCCL_CHECK(ncclCommInitRank(&comm, num_ranks, root_unique_id, rank_idx));
```

真正建号的是这一行。三个参数全部来自 Python 的进程组：`num_ranks = group.size()`、`rank_idx = group.rank()`。也就是说新号的 rank 编号是**组内编号**，不是全局编号——对一个非默认组来说这正是想要的。

这一行是**集合且阻塞**的：在组里每个 rank 都进来之前它不返回。所以它同时是整条路径上最脆的一处——任何一张卡没走到这里（崩了、卡在上一个 barrier、或者 `num_ranks` 与实际的组大小对不上），其余卡就全部停在这一行等 NCCL 超时。`NCCL_CHECK` 包住它，失败时抛 `EPException` 并把 `ncclGetLastError` 的内容拼进消息；但"等不到"这种失败通常表现为超时而不是错误码。

返回值是 `reinterpret_cast<int64_t>(comm)`——指针直接被当成一个整数交出。从这一刻起，Python 侧持有一个没有类型、没有所有权信息的地址，它的全部语义都由那个 `managed` 位承载。

### 第六步：`force_new_comm` 换的是键，不是流程

```python
key = time.time_ns() if force_new_comm else group
_storage[key] = NCCLCommHandle(_C.create_nccl_comm(root_unique_id, group.size(), group.rank()), True)
return _storage[key]
```

这一行的作用是**避免污染已有缓存**。如果强制新建时还用 `group` 当键，就会把原来那个借来的号覆盖掉——之后所有 `get_nccl_comm_handle(group)` 都会拿到新建的那个，而复用路径的语义就被悄悄改写了。用时间戳当键则完全绕开这个问题：整数键永远不可能等于一个 `ProcessGroup`，查询侧也从来不会构造整数去查表，所以这条记录只会被写入、被遍历清空，不会被命中。

但"避免污染"的代价是"永远留存"。时间戳键写进的是同一张 `_storage`，而这张表持有强引用。于是每次 `force_new_comm=True` 都在进程内存里留下一条无法命中的记录，以及一个直到 `_storage.clear()` 才会被 abort 的 communicator。`EngramBuffer` 构造两次就是两个 NCCL communicator，它们之间没有任何复用。

### 第七步：Context 只借用，绝不销毁

`comm::Context` 构造函数里第一件与号有关的事是：

```cpp
comm = reinterpret_cast<ncclComm_t>(nccl_comm);
```

紧接着是 `ncclCommQueryProperties(comm, &props)`、`ncclDevCommCreate(comm, &reqs, ...)`、`ncclTeamLsa(comm)`、`ncclCommWindowRegister(comm, ...)`——四五个会**读**这个号的操作，一个写操作都没有。而 `finalize()` 的结尾是：

```cpp
NCCL_CHECK(ncclDevCommDestroy(comm, static_cast<ncclDevComm_t*>(dev_comm.ptr)));
free(dev_comm.ptr);
finalized = true;
```

它销毁的是 `dev_comm`，不是 `comm`。这个不对称是整页的核心设计：**号的生死在 Python 侧的 handle 上，`Context` 只是使用方**。所以 `EPBuffer.destroy()` 走完 `context->finalize()` 之后，`ncclComm_t` 依旧有效，同一个号可以被下一个 `Context` 再注册一次窗口。

### 第八步：host 号一份，device communicator 每个 Context 一份

这条结论值得单独一节，因为它是最容易算错成本的地方。

`ncclDevCommCreate` 的产物 `dev_comm` 是设备侧可以直接读的结构，里面装着 GIN 的 QP 上下文、信号槽、team 信息。这些东西的规模由 `ncclDevCommRequirements_t` 决定，而 `Context` 是按自己的 QP 数、GIN 类型、信号数去填这个结构的：

```cpp
reqs.ginContextCount = num_allocated_qps;
reqs.ginExclusiveContexts = true;
reqs.ginQueueDepth = qp_depth > 0 ? qp_depth : kDefaultQPDepth;
reqs.ginSignalCount = num_ranks + 2 * 2;
```

换句话说，device communicator 的规格是**每个 buffer 各不相同的**：`EPBuffer` 和 `PPBuffer` 用同一个号，但它们的 QP 数不同、信号数不同，所以必然是两个 `dev_comm`。共享一个 `ncclComm_t` 不会让这两份合并。

`EPBuffer` 里还有一处加一：`num_context_qps = num_allocated_qps + (num_rdma_ranks > 1 ? 1 : 0)`，注释是给 scale-out 的 LB prepare 预留一个专用 QP，免得它和 dispatch/combine 抢 comm stream。这个加一发生在 `get_physical_domain_size(nccl_comm)` 之后——**取号、问拓扑、再定 QP 数**，顺序不能反。

### 第九步：`managed` 位决定谁按销毁键

两条路径的销毁责任完全相反：

| 路径 | `managed` | `__del__` 行为 | 实际销毁者 |
|---|---|---|---|
| `_comm_ptr` 复用 | `False` | 什么都不做 | PyTorch `ProcessGroupNCCL` 析构 |
| unique id 自建 | `True` | `self.destroy(self.nccl_comm)` | `NCCLCommHandle` 自己（前提是引用计数到零） |

复用路径的"什么都不做"是有意的：号是别人的，你去 abort 它等于替别人关灯，PyTorch 那边还在用它做集合通信，下一次 all-reduce 就会打进一个已中止的 communicator。

但有意的另一半是无意的：DeepEP 对这个号**没有所有权凭证**。如果调用方先 `destroy_process_group()` 再继续用 buffer，`self.nccl_comm` 里那个整数就指向已被释放的 NCCL 对象，`Context` 后续任何一次 `ncclCommWindowRegister` 都是往野指针上写。这条路径上既没有弱引用，也没有"组还活着吗"的检查——`handle.py` 里没有一处对 `ProcessGroup` 的存活探测。

### 第十步：`destroy_nccl_comm` 用的是 abort，不是 destroy

```cpp
void destroy_nccl_comm(const int64_t& nccl_comm) {
    NCCL_CHECK(ncclCommAbort(reinterpret_cast<ncclComm_t>(nccl_comm)));
    if (get_env<int>("EP_BUFFER_DEBUG"))
        printf("NCCL host communicator aborted\n");
}
```

函数名叫 destroy，调的是 `ncclCommAbort`。这两个语义不一样：`ncclCommDestroy` 会走一遍有序的关闭握手，要求所有 rank 都参与；`ncclCommAbort` 立刻拆掉本地资源，不与其他 rank 协商。

选 abort 的理由与自建路径的处境有关：这个号是 DeepEP 在 PyTorch 的进程组体系之外悄悄建的，它的销毁时机由 Python 的引用计数决定——而引用计数到零的那一刻，你无法保证组里其他 rank 也正好在同一时刻到零。用 destroy 就可能把最后一个 rank 挂在"等人齐"上。abort 保证返回。

代价是：**先退出的 rank 会让还在跑的 rank 看到连接级错误**，而不是一个干净的 collective 中止。把它当"有序关闭"用是错的。

<figure class="wiki-viz" data-viz="comm-unique-id-seq" data-kind="sequence-diagram" data-title="自建 communicator 的 unique id 分发：每 rank 各生成一个、all_gather 收齐、只取 0 号"></figure>

### 第十一步：`destroy_all_managed_nccl_comm` 只清表

```python
def destroy_all_managed_nccl_comm() -> None:
    _storage.clear()
```

函数名说 destroy，实现只 clear。真正的销毁发生在 `clear()` 之后：字典是那些 handle 的最后持有者时，清空会触发引用计数归零，`__del__` 才被调用，`managed=True` 的那些才各自 `ncclCommAbort`。

所以这个函数的效果**依赖于当时谁还持有 handle**。如果某个 `EPBuffer` 还活着，它的 `self.nccl_comm_handle` 就是另一份引用，`clear()` 之后 handle 仍在，communicator 仍在；要等那个 buffer 自己把成员置空（`destroy()` 里就是 `self.nccl_comm_handle = None`）才会真正 abort。仓库里的用法也是这样——测试在销毁 buffer 之后才调它。

### 第十二步：拓扑查询有两条口径

`get_physical_domain_size(group_or_buffer)` 的第一行是：

```python
context = getattr(group_or_buffer, 'context', None)
if context is not None:
    return context.get_physical_domain_size()
return _C.get_physical_domain_size(get_nccl_comm_handle(group_or_buffer).get())
```

传一个已经建好的 buffer，它读 `Context` 里的缓存字段（`num_rdma_ranks` / `num_nvl_ranks`），`Context::get_physical_domain_size` 只做一次断言加一次返回。传一个裸进程组，它走 `_C.get_physical_domain_size`，后者现场问 NCCL：`ncclTeamWorld(comm).nRanks / ncclTeamLsa(comm).nRanks`。

这里藏着一个副作用：**问一次拓扑会顺手建一个 communicator**。`get_nccl_comm_handle(group_or_buffer)` 在未命中时是会真的 bootstrap 的。所以"我只是想知道有几张卡在 NVLink 上"这种调用，在旧版 PyTorch 上会引发一次集合初始化——而且这次初始化必须组内所有 rank 同时参与，否则它就停在那里等。

`get_logical_domain_size` 还有一个更细的差异：不传 `allow_hybrid_mode` 时它默认成 `True`（`allow_hybrid_mode = True if allow_hybrid_mode is None else allow_hybrid_mode`），而 `EPBuffer` 自己的那个参数是构造时显式传下来的。所以 `deep_ep.get_logical_domain_size(group)` 回答的是"如果开 hybrid 会是多大"，不一定等于这个 buffer 实际用的域。

### 第十三步：Engram 为什么必须自建

```python
with EnvOverride([
    ('NCCL_GIN_TYPE', '3', True),
    ('NCCL_GIN_GDAKI_MAX_QP_RD_ATOMIC', '8', restrict_rd_atomic),
]):
    self.nccl_comm_handle = comm.get_nccl_comm_handle(group, force_new_comm=True)
```

`EnvOverride` 在 `__enter__` 里记下原值、写入新值，在 `__exit__` 里逐个恢复（原本不存在的变量就 `pop` 掉）。所以这两个变量只在构造这一段里生效，出了 `with` 就还原。

它必须自建的原因写在同一段注释里："register only GDAKI backend to accelerate init"。GIN 的后端类型与 QP 深度是在 device communicator 创建期读环境变量的；如果复用一个 PyTorch 建的号，那个号的 device communicator（如果 PyTorch 建过）用的未必是 GDAKI-only 配置，而 DeepEP 又无法改写它。只有自己新建一个号，才能保证从 host communicator 到 device communicator 整条链都是按这两个环境变量建出来的。

代价前面已经算过：这条路径的键是时间戳，永不复用。构造几个 `EngramBuffer` 就有几个 communicator。

### 第十四步：import 期的 NCCL 同一性检查

`deep_ep/__init__.py` 在导入时先跑 `check_nccl_so()`：

```python
with open('/proc/self/maps', 'r') as f:
    loaded_nccl_so = None
    for so in [line.strip().split(' ')[-1] for line in f if 'libnccl' in line]:
        loaded_nccl_so = so if loaded_nccl_so is None else loaded_nccl_so
        assert so == loaded_nccl_so, f'Duplicate NCCL runtime found in the current system: {so} and {loaded_nccl_so}'
```

它做两件事：确认进程里只加载了一份 `libnccl`，再把这份动态库与 DeepEP 链接时用的那份做一次逐字节比较（`filecmp.cmp(..., shallow=False)`）。

这段检查看起来与 communicator 无关，其实是"能不能复用"的前提。复用路径做的事是"把 PyTorch 内部那个 `ncclComm_t` 指针直接交给 DeepEP 的 C++ 代码"。如果两边的 `libnccl` 不是同一份二进制，`ncclComm_t` 背后的结构体布局就可能不同——同一个整数在两边会被解释成两种内存布局，后面每一次 `ncclCommQueryProperties` 都是读越界。所以版本同一性检查不是洁癖，是这条路走通的前提。

## 一次操作里数据怎么变

拿一个现代 PyTorch（有 `_comm_ptr`）、单机八卡、未设任何 `EP_*` 环境变量的场景走一遍，只观察与 communicator 有关的状态：

| 步 | 动作 | `_storage` | 本 rank 的 handle | NCCL 侧 | `Context` |
|---|---|---|---|---|---|
| 0 | 起点 | 空 | 无 | 只有 PyTorch 的 EP 组号 | 无 |
| 1 | 查缓存 | 空 | 无 | 未变 | 无 |
| 2 | `_get_backend` + `hasattr(_comm_ptr)` 为真 | 新增 `group → handle` | `managed=False` | 未新建，指向 PyTorch 的号 | 无 |
| 3 | `.get()` 取出整数，传给 `calculate_ep_buffer_size` | 未变 | 未变 | 被读了一次拓扑 | 无 |
| 4 | `Context` 构造：`comm = reinterpret(...)`，查属性 | 未变 | 未变 | 被读属性 | 记下 `comm` |
| 5 | `ncclDevCommCreate` | 未变 | 未变 | 新增一个 device communicator | `dev_comm` 有值 |
| 6 | `ncclCommWindowRegister` | 未变 | 未变 | 新增一个窗口 | `window` 有值 |
| 7 | `synchronize` + `group.barrier` | 未变 | 未变 | 未变 | 对外可见 |
| 8 | `EPBuffer.destroy()` → `finalize()` | 未变 | 仍在 | 窗口注销、device communicator 销毁，**host 号仍活着** | 已 finalize |
| 9 | `self.nccl_comm_handle = None` | 仍持有该 handle | 引用少一份，未归零 | 未变 | 已置空 |
| 10 | `destroy_all_managed_nccl_comm()` | 清空 | `__del__` 触发，但 `managed=False` 故不动号 | 未变 | 已置空 |
| 11 | `destroy_process_group()` | 空 | 已无 | PyTorch 关掉那个号 | 已置空 |

这张表要说清三件事。

**第 2 步之后号就已经定了。** 整个 `EPBuffer` 生命周期里再没有任何一处会换号；`resize` 换的是对称内存和窗口，`comm` 成员一动不动。

**第 8 步是本页最反直觉的一格。** `EPBuffer.destroy()` 看起来像"把一切都关掉"，但 host 侧的 communicator 毫发无损——它根本不在 `Context` 的销毁范围里。这一点在复用路径上尤其重要：那个号是 PyTorch 的，DeepEP 连想关都关不了。

**第 9 步不等于第 10 步。** 把成员置空只是让 handle 少一份引用；只要 `_storage` 里还留着那条记录，handle 就不会析构。这也是为什么测试要用 `destroy_all_managed_nccl_comm()` 显式清表——不然自建的号会一直留到进程退出。

如果走的是自建路径（老版 PyTorch，或 `EngramBuffer`），差异只在三处：第 2 步变成 `all_gather_object` 加 `ncclCommInitRank`，`managed` 变成 `True`，第 10 步的 `__del__` 会真的调 `ncclCommAbort`。其余各步一模一样——**这也是这套设计的价值：上层 `Context` 完全不知道号是从哪来的**。

### 为什么缓存键是对象而不是名字

进程组没有稳定的字符串名字。`ProcessGroup` 有 `rank()`、`size()`，但两个不同的组完全可能同 rank 同 size（比如两个不同的 DP 副本组），用 `(rank, size)` 当键会直接撞车。对象身份是唯一不会误合并的键，代价是"同一批 rank 的两个包装会各建一个号"。

### 为什么自建路径一定要广播 unique id

`ncclCommInitRank` 要求所有 rank 传同一个 `ncclUniqueId`。这个 id 只能由某一方生成，所以必然有一次分发。用 `all_gather_object` 而不是 `broadcast`（只让 0 号生成）是一个实现上的选择：前者代码更短（每个 rank 都调一次生成，然后收齐取 0 号），后者要写 `if rank == 0` 的分支。代价是每张卡都白生成一个 id——但生成本身不建连接，成本可以忽略。

## 关键取舍

### 取舍一：用对象身份当缓存键，不做逻辑组归一

代价是"同一批 rank 的两个 `ProcessGroup` 对象"会各自建一个 communicator。这在正常用法里不出现，但在"先建一个临时组试一下、销毁、再建一个正式的"这种流程里会出现：临时组那个号留在 `_storage` 里，新组拿不到它，于是多了一次完整的 bootstrap。

换成按 `(rank, size, 组的创建序号)` 之类的逻辑标识做键会怎样：能复用，但要保证所有 rank 对"逻辑标识"的理解一致，而进程组本身并没有这样一个跨 rank 稳定的 id。**用对象身份换掉一次跨 rank 协商，这是把"可能多建一个号"换成"绝不可能认错组"。**

### 取舍二：自建的号一律进表，永不主动销毁

代价是自建的 communicator 实际寿命等于进程寿命。`_storage` 持强引用，`__del__` 不触发，`ncclCommAbort` 就不会被调到。想提前释放只有一条路：`destroy_all_managed_nccl_comm()` 清表，并且确认没有活着的 buffer 还攥着 handle。

换成弱引用表（`weakref.WeakValueDictionary`）会怎样：handle 在没人用时自动消失、`__del__` 正常触发、号被及时 abort。但那样"缓存"就变成了"随时可能被回收"，而 `_C` 侧拿到的只是一个整数——它不会替 Python 保住 handle。**用"永不释放"换掉"号在我用的时候一定还活着"，这是拿内存换确定性。**

### 取舍三：复用别人的号，换来零成本，押上生命周期

代价是没有任何存活保障。`handle.py` 里不存在对 `ProcessGroup` 的引用，也不存在"组已销毁"的检查；谁先销毁谁说了算。

换成"复用但记一份弱引用、销毁前检查"会怎样：能挡住一部分误用，但弱引用只能告诉你对象还在不在，告诉不了你 NCCL 内部那个号有没有被别的路径 abort。**用"什么都不检查"换掉"看起来检查了其实挡不住"，这一条是有争议的取舍——它把正确性完全推给了调用方的销毁顺序。**

### 取舍四：`ncclCommAbort` 而不是 `ncclCommDestroy`

代价是关闭不是有序的：先走到 `__del__` 的 rank 会立刻拆本地资源，还在跑的 rank 之后会看到连接错误而不是干净的中止信号。

换成 `ncclCommDestroy` 会怎样：需要组内所有 rank 都在同一时刻进入销毁，而引用计数归零的时机由 Python 的 GC 与对象图决定，跨 rank 根本无法对齐。最后一个 rank 会挂在 destroy 里等一个永远不来的同伴。**用"可能留下错误日志"换掉"可能永久挂起"，在库代码里后者不可接受。**

## 边界与常见误解

**误解一：以为设了 `EP_REUSE_NCCL_COMM=0` 就一定会自建 communicator。** 缓存命中的分支在它之前：只要这个 `group` 曾经被成功取过号，`if not force_new_comm and group in _storage` 就直接返回旧 handle，环境变量读都没读。想真的换一条路，得先 `destroy_all_managed_nccl_comm()` 清表，或者传 `force_new_comm=True`。反过来，`force_new_comm=True` 也会跳过 `_comm_ptr`，两条捷径一起绕过。

**误解二：以为复用了 communicator 就复用了 device communicator。** 不是。`ncclDevCommCreate` 是 `Context` 构造里的一次独立集体调用，每个 buffer 各建一份，规格由各自的 `num_allocated_qps`、`qp_depth`、`ginSignalCount` 决定。复用的收益只有 host 侧那一套 bootstrap（socket、拓扑交换、传输连接建立），device 侧与窗口注册一分钱都省不下来。

**误解三：以为 `NCCLCommHandle.__del__` 会及时销毁自建的 communicator。** 几乎不会。handle 被写进模块级 `_storage` 之后，字典持有一份强引用，`EPBuffer` 把成员置空也降不到零。`__del__` 的实际触发点只有两个：`destroy_all_managed_nccl_comm()` 清表且没有别的持有者，或者进程退出时模块被回收。**把"销毁"寄托在 `__del__` 上，等于把资源释放交给解释器的收尾顺序。**

**误解四：以为 `destroy_all_managed_nccl_comm()` 会立即销毁所有 communicator。** 它只有一行 `_storage.clear()`。真正的 abort 发生在清表导致的引用计数归零里，而任何一个还活着的 buffer 都持有自己的 `self.nccl_comm_handle`，能把这一刻推迟到它自己被销毁。函数名承诺的"全部销毁"取决于"此时没有别的持有者"这个前提。

**误解五：以为 `force_new_comm=True` 只影响这一次调用。** 它影响的是两件事，一件是这次（跳过缓存与 `_comm_ptr`），另一件是永久（时间戳键永远留在表里、永远不被命中）。所以同一个组上反复 `force_new_comm=True` 会线性累积 communicator，而且它们都不会被复用。`EngramBuffer` 的构造路径正是这样。

**误解六：以为 `ncclCommInitRank` 是本地动作。** 它是集合且阻塞的：组内每个 rank 都必须带着同一个 unique id 进来，否则先到的那些就停在这一行等 NCCL 超时。这也是为什么这条路径必须放在"所有 rank 都还能正常通信"的时刻——一旦有 rank 已经崩了，自建分支就不可能成功，而错误表现是超时而不是一个明确的失败码。

**误解七：以为 `get_physical_domain_size(group)` 是纯查询。** 传裸进程组时它会调 `get_nccl_comm_handle(group)`，未命中就真的去 bootstrap。在旧版 PyTorch 上，一次"我只想知道有几张卡在 NVLink 上"的调用会触发一次集体初始化，并让组内所有 rank 必须同时参与。要避免这个副作用，就传一个已经建好的 buffer 进去——那条分支读的是 `Context` 里的缓存字段。

**误解八：以为 `get_logical_domain_size(group)` 与 `EPBuffer` 里那个是同一个默认。** 不传参时模块级函数默认 `allow_hybrid_mode=True`，而 `EPBuffer` 用的是构造时显式传入的布尔量。所以对一个 `allow_hybrid_mode=False` 的 buffer，这两个调用会给出不同的 `(scaleout, scaleup)`。查拓扑时把参数显式写出来，别依赖默认值。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `deep_ep/comm/handle.py` | `NCCLCommHandle` | 包装裸号，`managed` 位承载销毁责任 |
| `deep_ep/comm/handle.py` | `get_nccl_comm_handle` | 三条出口：缓存、`_comm_ptr` 复用、unique id 自建 |
| `deep_ep/comm/handle.py` | `_storage` | 模块级缓存表，两类键，全部强引用 |
| `deep_ep/comm/handle.py` | `destroy_all_managed_nccl_comm` | 清表；真实销毁靠 `__del__` 接力 |
| `csrc/kernels/comm/context.cpp` | `get_local_unique_id` | 生成本地 unique id 并转成不透明字节 |
| `csrc/kernels/comm/context.cpp` | `create_nccl_comm` | 字节还原后调 `ncclCommInitRank` |
| `csrc/kernels/comm/context.cpp` | `ncclCommInitRank` | 唯一建号点，集合且阻塞 |
| `csrc/kernels/comm/context.cpp` | `destroy_nccl_comm` | 实际是 `ncclCommAbort`，非有序销毁 |
| `csrc/kernels/comm/context.cpp` | `ncclCommAbort` | 立刻拆本地资源，不与其他 rank 协商 |
| `csrc/kernels/comm/api.hpp` | `Context` | 借用号：`comm` 成员只读不销毁 |
| `csrc/kernels/comm/api.hpp` | `finalize` | 注销窗口、销毁 device communicator，不碰 `comm` |
| `csrc/kernels/comm/api.hpp` | `get_physical_domain_size` | 有 context 走缓存，无 context 现问 NCCL |
| `csrc/kernels/comm/api.hpp` | `get_logical_domain_size` | 逻辑域口径，默认 hybrid 开启 |
| `csrc/buffers/ep.hpp` | `EPBuffer` | 走缓存取号，随后按拓扑补 QP 数 |
| `csrc/buffers/ep.hpp` | `num_context_qps` | scale-out 时给 LB prepare 预留一个 QP |
| `deep_ep/buffers/engram.py` | `EngramBuffer` | 唯一强制 `force_new_comm=True` 的调用方 |
| `deep_ep/buffers/engram.py` | `EnvOverride` | 构造期临时设 GIN 环境变量，退出即还原 |
| `deep_ep/buffers/bucket.py` | `BucketBuffer` | 每个组各取一个号，一个 buffer 挂多个 communicator |

## 参考

- [DeepEP 官方仓库](https://github.com/deepseek-ai/DeepEP)：`deep_ep/comm/handle.py` 与 `csrc/kernels/comm/` 是本文全部符号的出处。
- [DeepEP README：环境变量](https://github.com/deepseek-ai/DeepEP#environment-variables)：`EP_REUSE_NCCL_COMM` 的官方说明是"Reuse the PyTorch process group's NCCL communicator when its backend exposes `_comm_ptr`"。
- [NVIDIA NCCL 用户指南](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/)：`ncclGetUniqueId`、`ncclCommInitRank`、`ncclCommAbort` 三者语义差异的权威来源。
- [PyTorch `torch.distributed` 文档](https://pytorch.org/docs/stable/distributed.html)：进程组生命周期与 `destroy_process_group` 的约定，决定了复用路径上那条隐式约束。
- [PyTorch `all_gather_object` 文档](https://pytorch.org/docs/stable/distributed.html#torch.distributed.all_gather_object)：自建路径分发 unique id 所用的集合原语。

## 与主核 / AI 的关系

主核里没有 NCCL，但"外部已经有资源，我能不能借来用"这个问题是通用的：

1. **借用别人的句柄，必须把所有权差异编码成一个显式状态位。** `managed` 只有真与假两个取值，却把"我负责销毁"与"我不负责"分得干干净净。任何对接外部资源的封装层都该有这样一个位，而不是靠注释约定。
2. **缓存表的"命中率"与"释放时机"是两件事，别用同一个结构承担。** 这里用一张强引用字典同时做缓存与保管箱，结果是缓存很准、释放很晚。想要自动释放就用弱引用，想要确定性释放就配一个显式的 close。
3. **问一次元数据可能触发一次昂贵初始化。** `get_physical_domain_size(group)` 顺手建号这件事，在接口签名上完全看不出来。任何"查询"函数只要内部走 `get_or_create`，就值得在文档里写一句"此调用可能有副作用"。
4. **集合且阻塞的初始化，失败表现是超时而不是错误码。** 排查这类问题时，"谁还没进来"比"报了什么错"更有用；日志里至少要能打出本 rank 的组大小与自己的组内下标。
5. **版本同一性检查是复用路径的前置条件，不是可选项。** 共享一个跨库的裸指针，前提是两边对那个指针的类型有完全一致的理解。少了这一步，症状会是随机的读越界，而不是一条可读的错误。
