---
project: deepep
feature: scaleout-scaleup
title: 物理域与逻辑域：scaleout 与 scaleup 拆解
page_type: feature
schema_version: 2
refs:
  - path: csrc/kernels/comm/context.cpp
    symbols: [get_physical_domain_size, get_logical_domain_size, ncclTeamWorld, ncclTeamLsa, num_scaleout_ranks, is_scaleup_nvlink]
  - path: csrc/kernels/comm/api.hpp
    symbols: [Context, num_rdma_ranks, num_nvl_ranks, rdma_rank_idx, nvl_rank_idx, num_scaleout_ranks, num_scaleup_ranks, scaleout_rank_idx, scaleup_rank_idx, is_scaleup_nvlink]
  - path: deep_ep/comm/handle.py
    symbols: [get_physical_domain_size, get_logical_domain_size, allow_hybrid_mode]
  - path: deep_ep/buffers/ep.py
    symbols: [EPBuffer, allow_hybrid_mode, num_scaleout_ranks, num_scaleup_ranks, num_rdma_ranks, num_nvlink_ranks, scaleout_rank_idx, scaleup_rank_idx]
  - path: csrc/buffers/ep.hpp
    symbols: [EPBuffer, get_logical_domain_size, get_physical_domain_size, is_scaleup_nvlink, allow_hybrid_mode]
  - path: deep_ep/include/deep_ep/common/compiled.cuh
    symbols: [kNumMaxRanks, kNumMaxRDMARanks, kNumMaxNVLRanks, kNumMaxScaleoutRanks, kNumMaxScaleupRanks]
---

# 物理域与逻辑域：scaleout 与 scaleup 拆解

## 先讲个场景

你有 32 张卡：4 台机器，每台 8 张卡，机内走 NVLink，机间走 RDMA 网络。你建一个 `EPBuffer`，组大小是 32。接下来 dispatch 内核要回答一个问题：一个 token 要去别的机器上的专家时，先在哪一级搬运？如果它要去的所有目标专家恰好都在本机 8 张卡里，走 NVLink 的 scaleup 路径就够了；如果目标在另一台机器上，就得先走一层 scaleout——把 token 送到目标机器，再在那台机器内部用 scaleup 分发到具体卡。

问题是：内核凭什么知道"32 张卡"该拆成"4 × 8"，而不是"1 × 32"或"32 × 1"？凭物理拓扑它只能得到前者：`ncclTeamLsa` 告诉它机内有 8 张卡。每台机器一个 RDMA rank，于是物理上是 4 个 RDMA rank × 8 个 NVLink rank。

但这是物理事实，不是通信策略。策略上还有第二个开关 `allow_hybrid_mode`：开了它，逻辑域就照物理域走，两级一一对应，机间用 RDMA、机内用 NVLink，这是 hybrid 模式；关了它，逻辑上 scaleout 恒为 1、scaleup 等于全部 32 个 rank，机间那一跳不再被当成独立一级，而是被摊进 scaleup 这一级里直接走 RDMA。这时同一个进程组、同一块对称内存、同一个 communicator，内核却要按另一种布局算缓冲区、用另一条搬运路径。

所以这一页要讲清三件事：物理域怎么从 NCCL 团队里现查（`ncclTeamWorld` 与 `ncclTeamLsa`）、逻辑域怎么在物理域上做一次塌缩（`allow_hybrid_mode` 的真与假）、以及一个全局 rank 如何被拆成两级坐标（除法与取余）供内核定位。这一页不讲 communicator 从哪来（那是 a02 的主题），也不讲三段内存怎么算（那是 a01 的主题），只讲"32 这个数字怎么被拆成两个数字"。

## 一句话职责

`Context` 构造时先用 `ncclTeamWorld` 与 `ncclTeamLsa` 查出物理域 `(num_rdma_ranks, num_nvl_ranks)`，再由 `allow_hybrid_mode` 把它映射成逻辑域 `(num_scaleout_ranks, num_scaleup_ranks)`；hybrid 开启时逻辑域等于物理域，关闭时逻辑域塌缩为 `(1, num_ranks)`，两个域的乘积恒等于组大小。

## 机制是什么

### 它解决什么

三个具体问题：

1. **内核需要"哪几张卡是一跳"**。dispatch 与 combine 的缓冲区布局、计数数组的长度、转发通道的数目，全部按 scaleout 与 scaleup 两级来算（`csrc/buffers/ep.hpp` 里 `calculate_ep_buffer_size` 开头就先取这两个数）。没有这个拆分，内核只能假设全组一跳可达。

2. **同一进程组要能换策略而不换组**。`allow_hybrid_mode` 是构造参数不是重建条件：关掉它不改变进程组、不改变 `num_ranks`，只改变逻辑域的读法与 GIN 连接方式。这样调用方可以按网络条件（单机、多轨、多平面）在同一个组上切换通信层次。

3. **查询要能脱离具体 buffer 回答**。`get_physical_domain_size` 与 `get_logical_domain_size` 在 Python 侧既能接进程组也能接已建好的 buffer（`deep_ep/comm/handle.py` 的两个模块级函数），既能接裸 `nccl_comm` 在 C++ 侧现算，也能读 `Context` 的缓存字段。运维侧先问"这个组是什么拓扑"，再决定开不开 hybrid。

### 它不解决什么

- **不解决 communicator 的创建**。两个查询函数如果收到的是裸进程组，会先调 `get_nccl_comm_handle` 取号——取不到就真的去 bootstrap，那是 a02 的路径。本页只消费号，不生产号。
- **不改变进程组大小**。`allow_hybrid_mode` 改的是逻辑读法：`num_ranks` 在两种模式下都是 32。把"关掉 hybrid"理解成"组变小了"是错的，它只是把两级坐标压成一级。
- **不决定走哪条内核**。本页算出的只是数字与坐标，真正的分叉在 dispatch/combine 内核里：`num_scaleout_ranks == 1` 走直连布局，大于 1 走三级缓冲。这一页把数字备齐，内核自己选路。
- **不验证物理拓扑的合法性分布**。它只断言整除关系（`num_ranks % num_nvl_ranks == 0`）与上限，不检查"各台机器的卡数是否一致"这种更高层的拓扑一致性——那是 NCCL 的 `ncclTeamLsa` 本身保证的。

### 上下游是谁

- **上游**：`ncclTeamWorld(comm)` 给出组总规模，`ncclTeamLsa(comm)` 给出机内（LSA 域）规模。两者都是对已建好 communicator 的现场查询，见 `csrc/kernels/comm/context.cpp` 的 `get_physical_domain_size`。
- **本层**：`Context` 构造函数把物理域落成字段，把逻辑域落成另一组字段，中间只隔一个 `if (allow_hybrid_mode)`。
- **下游**：`csrc/buffers/ep.hpp` 的 `calculate_ep_buffer_size` 用逻辑域算 dispatch/combine 缓冲布局，用物理域里的 `num_nvl_ranks` 派生 `is_scaleup_nvlink`；Python 侧 `EPBuffer` 把四个数与两个下标镜像成实例属性供上层读取。

<figure class="wiki-viz" data-viz="domain-matrix-grid" data-kind="matrix-grid" data-title="物理域与逻辑域的对照：hybrid 开、关与单机三种情况下 (scaleout, scaleup) 的取值"></figure>

## 数据结构长什么样

### Context 里的十个域字段

`Context` 公开成员里与域有关的一共十个，物理四、逻辑四、坐标二，外加一个派生布尔量：

| 字段 | 含义 | 取值来源 |
|---|---|---|
| `num_ranks` | 组大小 | 构造参数，本页不从它推导物理域 |
| `num_rdma_ranks` | 物理 RDMA rank 数（机器数） | `num_ranks / num_nvl_ranks` |
| `num_nvl_ranks` | 物理 NVLink rank 数（机内卡数） | `ncclTeamLsa(comm).nRanks` |
| `rdma_rank_idx` | 本卡的物理 RDMA 下标 | `rank_idx / num_nvl_ranks` |
| `nvl_rank_idx` | 本卡的物理 NVLink 下标 | `ncclTeamLsa(comm).rank` |
| `num_scaleout_ranks` | 逻辑 scaleout 级大小 | hybrid 开则等于 `num_rdma_ranks`，关则为 1 |
| `num_scaleup_ranks` | 逻辑 scaleup 级大小 | hybrid 开则等于 `num_nvl_ranks`，关则为 `num_ranks` |
| `scaleout_rank_idx` | 本卡的逻辑 scaleout 下标 | hybrid 开则等于 `rdma_rank_idx`，关则为 0 |
| `scaleup_rank_idx` | 本卡的逻辑 scaleup 下标 | hybrid 开则等于 `nvl_rank_idx`，关则为 `rank_idx` |
| `is_scaleup_nvlink` | scaleup 这一跳是否就是 NVLink 那一跳 | `num_scaleup_ranks == num_nvl_ranks` |

字段的声明顺序在 `csrc/kernels/comm/api.hpp` 里是物理在前、逻辑在后：先 `num_rdma_ranks`、`num_nvl_ranks` 与两个物理下标，再 `num_scaleout_ranks`、`num_scaleup_ranks` 与两个逻辑下标，最后是 `is_scaleup_nvlink`。这个顺序就是计算顺序：不先有物理域，就派生不出逻辑域。

<figure class="wiki-viz" data-viz="domain-rank-struct" data-kind="struct-layout" data-title="Context 中物理域字段与逻辑域字段的声明顺序与派生关系"></figure>

### Python EPBuffer 的镜像字段

Python 侧 `EPBuffer` 在构造末尾把同一组数镜像成实例属性，命名有一处不同：物理的第二个数在 Python 里叫 `num_nvlink_ranks`，在 C++ 里叫 `num_nvl_ranks`，指的是同一个量。四个数是 `num_scaleout_ranks`、`num_scaleup_ranks`、`num_rdma_ranks`、`num_nvlink_ranks`，两个逻辑下标是 `scaleout_rank_idx` 与 `scaleup_rank_idx`；物理下标 Python 侧不存，只留 C++ 的 `Context` 用。

镜像的赋值顺序值得注意：`EPBuffer` 先建 C++ runtime、拿到 `context`，再调 `self.get_logical_domain_size()` 与 `self.get_physical_domain_size()`，而这两个类属性就是 `deep_ep/comm/handle.py` 的模块级函数——它们的第一行是取 `context` 属性，有 context 就读 `Context` 的缓存返回值，没有才去现查 NCCL。所以 `EPBuffer` 实例上那几个数与 `Context` 字段是同源的，不是两次独立查询碰巧相等。

还有一处细节：Python 的逻辑下标是自己用除法与取余算的（`rank_idx // num_scaleup_ranks` 与 `rank_idx % num_scaleup_ranks`），而 C++ 的逻辑下标是直接抄物理下标（hybrid 时）或写死（非 hybrid 时）。两种算法在本页的恒等式下必然相等，下一节展开。

上限常量在 `deep_ep/include/deep_ep/common/compiled.cuh`：`kNumMaxRanks` 为 1024，`kNumMaxRDMARanks`、`kNumMaxNVLRanks`、`kNumMaxScaleoutRanks`、`kNumMaxScaleupRanks` 当前全部等于它。也就是说这几个上限现在是同一个数，构造时的上界断言写了四个名字、防的是将来分开收紧的可能。

读字段表时不要把四个规模数当成同一维度的量罗列。`num_ranks` 是构造参数、由调用方传入，在物理域计算里只作为被除数出现；`num_nvl_ranks` 是本卡现场问 `ncclTeamLsa` 得到的团队规模自变量；其余三个规模——`num_rdma_ranks`、`num_scaleout_ranks`、`num_scaleup_ranks`——全是派生量，前者在构造时除一次，后两者由一个三元表达式选值。派生量的好处是改一处定义全组跟着改，代价是读代码时必须顺着赋值方向倒推每个数出自哪一行，不能只看字段名猜语义。特别是 `num_scaleup_ranks` 在 hybrid 关闭时等于 `num_ranks`，读到这个值的代码若直接拿它当"机内卡数"用就会错位一位——这正是 `is_scaleup_nvlink` 做等式判定而不是让每处调用方各自比较的原因。

## 怎么实现的

### 第一步：物理域只有两个团队查询

自由函数版本的物理域查询只有三步：

```cpp
std::tuple<int, int> get_physical_domain_size(const int64_t& nccl_comm) {
    const auto comm = reinterpret_cast<ncclComm_t>(nccl_comm);
    const int num_ranks = ncclTeamWorld(comm).nRanks, num_nvl_ranks = ncclTeamLsa(comm).nRanks;
    EP_HOST_ASSERT(num_ranks % num_nvl_ranks == 0);
    return {num_ranks / num_nvl_ranks, num_nvl_ranks};
}
```

`ncclTeamWorld` 的 `nRanks` 是整个 communicator 的 rank 数，`ncclTeamLsa` 的 `nRanks` 是与本卡共享 LSA 域的 rank 数——在单机多卡机型上这就是机内 NVLink 卡数。物理 RDMA 数不是查出来的，是除出来的：总数除以机内数得机器数。整除断言在这里先立一次，`Context` 构造里又立第二次（连同下标恒等式一起），同一条件在两处出现不是冗余，是"自由函数答错一次"与"对象建错一次"对应两种失败面。

### 第二步：逻辑域是一个三元表达式

```cpp
std::tuple<int, int> get_logical_domain_size(const int64_t& nccl_comm, const bool& allow_hybrid_mode) {
    const auto [num_rdma_ranks, num_nvl_ranks] = get_physical_domain_size(nccl_comm);
    return {allow_hybrid_mode ? num_rdma_ranks : 1,
            allow_hybrid_mode ? num_nvl_ranks : num_rdma_ranks * num_nvl_ranks};
}
```

逻辑域完全由物理域与开关派生，不再问 NCCL 第二个问题。开启时原样返回 `(num_rdma_ranks, num_nvl_ranks)`，两级与物理一一对应；关闭时返回 `(1, num_rdma_ranks * num_nvl_ranks)`，后者展开就是 `num_ranks` 本身——因为第一步保证了整除，乘积不会丢数。**这是全页最短的一段代码，也是最重要的一段**：hybrid 模式的全部语义差异，在域这一层就只是这一对三元表达式。剩下的差异（GIN 连接方式、缓冲布局）都长在这两个数上。

注意返回的元组顺序：物理域是 `(rdma, nvl)`，逻辑域是 `(scaleout, scaleup)`。hybrid 开启时两者逐位相同，关闭时物理不变、逻辑塌缩。把两个函数搞混、用物理域冒充逻辑域，只在 hybrid 开启且不看下标时才没露馅。

### 第三步：全局 rank 拆成两级坐标

`Context` 构造里物理坐标的算法是：

```cpp
ncclTeam_t lsaTeam = ncclTeamLsa(comm);
num_nvl_ranks = lsaTeam.nRanks, nvl_rank_idx = lsaTeam.rank;
num_rdma_ranks = num_ranks / num_nvl_ranks, rdma_rank_idx = rank_idx / num_nvl_ranks;
```

`nvl_rank_idx` 直接取 LSA 团队给的 `rank`，不自己算取余；`rdma_rank_idx` 用整除得到。这两个下标配一条断言兜底：`rank_idx == rdma_rank_idx * num_nvl_ranks + nvl_rank_idx`，外加 `nvl_rank_idx == rank_idx % num_nvl_ranks`。物理坐标只在构造时算一次，之后全组不动——rank 编号是组内编号 `group.rank()`，建组那一刻就定了。

逻辑坐标随后按开关赋值：hybrid 开时 `scaleout_rank_idx = rdma_rank_idx`、`scaleup_rank_idx = nvl_rank_idx`，纯改名；hybrid 关时 `scaleout_rank_idx = 0`、`scaleup_rank_idx = rank_idx`。**塌缩的本质是坐标系压扁**：关掉 hybrid 后，"在哪台机器"这个信息不再以坐标形式存在，32 个 rank 在逻辑上排成一维，机间那一步被并进 scaleup 的搬运里。

<figure class="wiki-viz" data-viz="domain-flow-chart" data-kind="flow-chart" data-title="两个 domain size 查询的调用分叉：有 context 读缓存，无 context 现查 NCCL"></figure>

### 第四步：两条查询路径，一条读字段一条问 NCCL

Python 模块级 `get_physical_domain_size(group_or_buffer)` 的形态是：

```python
context = getattr(group_or_buffer, 'context', None)
if context is not None:
    return context.get_physical_domain_size()
return _C.get_physical_domain_size(get_nccl_comm_handle(group_or_buffer).get())
```

传一个已建好的 buffer（或者任何带 `context` 属性的对象），走第一条：读 `Context` 缓存的 `num_rdma_ranks` 与 `num_nvl_ranks`，`Context::get_physical_domain_size` 本身只有断言加返回，与 NCCL 再无往来。传一个裸进程组，走第二条：取号（可能触发自建，见 a02）、把裸指针交给 `_C`、在 C++ 里现做那两个团队查询。逻辑域函数多一个参数：不传 `allow_hybrid_mode` 时默认 `True`，但只要对象带 context，参数直接被忽略——`if context is not None` 在读参数之前就返回了。**所以 `get_logical_domain_size(ep_buffer, allow_hybrid_mode=False)` 与不传参的结果相同**，它回答的是这个 buffer 当初建出来时的域，不是"假如关掉 hybrid 会变成多少"。

### 第五步：Python 镜像下标与 C++ 抄字段为什么一致

`EPBuffer` 的逻辑下标是构造末尾现算的：`scaleout_rank_idx = rank_idx // num_scaleup_ranks`，`scaleup_rank_idx = rank_idx % num_scaleup_ranks`。拿 32 卡、hybrid 开的情形验算：logical 是 `(4, 8)`，rank 13 的 scaleout 下标是 `13 // 8 = 1`、scaleup 下标是 `13 % 8 = 5`。C++ 侧同一 rank 的物理坐标是 `rdma_rank_idx = 13 / 8 = 1`、`nvl_rank_idx = 13 % 8 = 5`（LSA 团队给的 rank 也是 5），hybrid 开时逻辑坐标原样抄物理坐标，两边一致。hybrid 关时 logical 是 `(1, 32)`，Python 算出 `(13 // 32, 13 % 32) = (0, 13)`，C++ 写死 `(0, rank_idx)`，也一致。**一致性不是约定，是被那条重组断言保证的恒等式**：`rank = rdma * nvl + nvl_idx` 在两边都成立，除法与取余就是它的逆运算。

<figure class="wiki-viz" data-viz="domain-space-scale" data-kind="space-scale" data-title="两种模式下 32 个 rank 在 scaleout 与 scaleup 两级上的切分比例"></figure>

### 第六步：逻辑域怎么影响 GIN 连接与缓冲布局

域不只决定数组长度，还决定设备侧的连接方式。`Context` 构造时有一处断言：GIN 类型取 `allow_hybrid_mode ? props.railedGinType : props.ginType`，两者任一为 `NCCL_GIN_TYPE_NONE` 就在构造期失败——错误信息点名了多平面网络下关掉 hybrid 跑直连 RDMA 内核这种典型触发条件。随后连接类型三选一：hybrid 开且有 RDMA 存储字节数时用 `NCCL_GIN_CONNECTION_CUSTOM_STRIDE` 并写入 `ginCustomStride`；否则 hybrid 开走 `NCCL_GIN_CONNECTION_RAIL`，关走 `NCCL_GIN_CONNECTION_FULL`。同一 communicator 上，逻辑域的选择直接决定 QP 往哪几张卡连。

缓冲布局这一侧在 `csrc/buffers/ep.hpp` 的 `calculate_ep_buffer_size`：它先用自由函数取物理域，再用同一入口取逻辑域，派生 `is_scaleup_nvlink = num_scaleup_ranks == num_nvl_ranks`，最后把三个数一起传给 dispatch 与 combine 的规模计算。`num_scaleout_ranks == 1` 时走直连的一维布局（token 按 scaleup rank 一段排），大于 1 时走三段布局（scaleup 接收、scaleout 发送、scaleout 接收首尾相接，细节在 a10）。Python 侧同样能看到策略差异：自动 QP 数在 hybrid 开时是 65（RDMA 原子操作快时）或 129，关时只有 17——两级通信的通道开销不同，表现在 QP 预算上就是这个数。

### 第七步：查询函数的返回顺序别读反

四个数两两成对，顺序全部写死不可交换：物理域 `(num_rdma_ranks, num_nvl_ranks)`、逻辑域 `(num_scaleout_ranks, num_scaleup_ranks)`。`EPBuffer` 解包时写的是 `self.num_scaleout_ranks, self.num_scaleup_ranks = self.get_logical_domain_size()`，C++ 侧写的是结构化绑定 `const auto [num_scaleout_ranks, num_scaleup_ranks] = comm::get_logical_domain_size(...)`。单机场景下物理域是 `(1, num_ranks)`、hybrid 逻辑域也是 `(1, num_ranks)`，读反了恰好自洽所以不报错；多机 hybrid 读反会把 4 拿去当机内卡数，缓冲布局与计数数组长度全错位，而且错误会在内核侧以形状断言爆出来，不会在查询处爆。**查拓扑时把返回值的两个位置都打印出来看一眼，是最便宜的自检。**

## 一次操作里数据怎么变

### 两种模式走一遍

拿 4 机 × 8 卡、组大小 32、本卡 `rank_idx = 13` 为例，只看与域有关的状态变化。hybrid 开启时：

| 步 | 动作 | 物理域 | 逻辑域 | 本卡坐标 `(scaleout, scaleup)` |
|---|---|---|---|---|
| 0 | 建组 | 未知 | 未知 | `(未知, 未知)` |
| 1 | 取号后 `_C.get_physical_domain_size` 现算 | `(4, 8)` | 未知 | 未知 |
| 2 | `Context` 构造：LSA 团队给 `nvl_rank_idx = 5`，整除得 `rdma_rank_idx = 1` | `(4, 8)` 已落字段 | 未知 | 物理坐标 `(1, 5)` |
| 3 | 开关为真，逻辑域抄物理域 | 不变 | `(4, 8)` | `(1, 5)` |
| 4 | 派生 `is_scaleup_nvlink`：`8 == 8` 为真 | 不变 | 不变 | 不变 |
| 5 | `calculate_ep_buffer_size` 按两级算三段布局；GIN 连接走 `RAIL` 或 `CUSTOM_STRIDE` | 不变 | 不变 | 不变 |

hybrid 关闭时只有第 3、4、5 步不同：第 3 步逻辑域写成 `(1, 32)`、坐标写成 `(0, 13)`；第 4 步 `is_scaleup_nvlink` 为 `32 == 8` 不成立，是假；第 5 步布局按一维直连算、GIN 连接走 `FULL`。**物理域那一组数在两种模式下逐字不变**，变的只有逻辑这组读法。单机 8 卡时物理域是 `(1, 8)`，hybrid 开关在第 3 步写出的逻辑域同为 `(1, 8)`，区别只剩第 5 步的连接类型选择（`RAIL` 对 `FULL`）与 QP 预算——这也是"单机上 hybrid 开关几乎无感、但接口不统一"的原因。

还有一处不变性值得单独说：`Context` 的两个域查询方法都带 `EP_HOST_ASSERT(not finalized)`。`finalize()` 之后再调 `get_physical_domain_size()` 或 `get_logical_domain_size()` 不是返回旧值，而是断言失败。Python 侧传 buffer 查询时，buffer 已销毁则 `context` 被置空，查询改走裸进程组那条路——彼时 `nccl_comm_handle` 也已置空，结果与构造期并不等价。**域字段的生命期与 `Context` 同生共死，查拓扑要在 buffer 活着的时候查。**

把两次走法并排看，差别只集中在逻辑域落值那一步。hybrid 开启时，物理域与逻辑域逐位相同，`Context` 字段与 Python 镜像之间没有信息增减：`num_scaleout_ranks` 就是机器数、`num_scaleup_ranks` 就是机内卡数、逻辑坐标就是物理坐标换个名字。这一档是"分层透明"的档位，下游看到两级就等于看到了物理事实。hybrid 关闭时逻辑域被压成一维，等于在字段层面声明"本程序不区分机间机内"：坐标高位恒为 0、低位就是全局 rank，机间那一跳从坐标里消失、只在连接类型与缓冲布局里留痕。单机场景两种模式在域字段上完全重合，差别转移到连接选择与 QP 预算上，所以单机调试很难从域数字上看出开关效果，必须比对 `is_scaleup_nvlink` 或连接类型才能确认走了哪一档。三档的共性是乘积恒等：任何一档下，`num_scaleout_ranks` 与 `num_scaleup_ranks` 相乘都还原为 `num_ranks`，这条不变量贯穿全程，也是校验查询结果最便宜的探针。

## 关键取舍

### 取舍一：逻辑域塌缩而不是拒绝

取舍是：hybrid 关时返回 `(1, num_ranks)` 而不是报错。代价是"关 hybrid"这个动作在域这一层看起来像什么都没发生——调用方容易以为只是省了一层转发，实际是把机间那一跳的搬运路径、连接类型、缓冲布局全换了。

换成"非 hybrid 只许单机、跨机直接断言失败"会怎样：语义更干净，但 `allow_hybrid_mode=False` 在多机上是一个真实存在的需求（直连 RDMA 一跳到底，避开两级转发的延迟）。**用"塌缩成一维"换掉"跨机不可用"，是拿语义模糊换可用性**，代价是读者必须到内核布局那一层才能看到两种模式真正的差别。

### 取舍二：逻辑域只派生、不重查

逻辑域函数内部调一次物理域查询就够了，不再问 NCCL 第二个问题。代价是逻辑域永远与物理域同源：不存在"物理上 4×8、逻辑上按 2×16 切"这种自定义切分。想做非对称的逻辑切分（比如按机架而不是按机器分组）这层接口做不到。

换成"允许传入自定义 `(scaleout, scaleup)`"会怎样：灵活，但两个乘积必须等于 `num_ranks`、坐标拆分的前提（`rank` 可逆）在任意切分下都成立，表面上只是多两个参数。**用"逻辑域没有自由度"换掉"每个数都必须能从物理事实推出"，是把可配置性让给了正确性来源的唯一性**——出了问题只需查物理域一处。

### 取舍三：查询函数默认 hybrid 开

模块级 `get_logical_domain_size` 在裸进程组路径上用 `allow_hybrid_mode=True` 当默认。代价是默认答案与某个具体 `EPBuffer` 的实际域无关：一个关了 hybrid 的 buffer，用模块级默认查询裸组会得到开启时的域，两者不同。

换成"默认关"会怎样：单机上两者相同、多机上默认给出 `(1, num_ranks)`，与"不开启分层"这个保守直觉更合。**用"默认开"换掉"默认关"，考虑的是主流部署形态（多机大组）而不是最小惊讶**——这也是为什么这一条列在常见误解里：默认值是为规模写的，不是为单机调试写的。

## 边界与常见误解

**误解一：以为关掉 `allow_hybrid_mode` 是把组变小了。** `num_ranks` 在两种模式下相同，进程组也不变。变的是逻辑读法：`(4, 8)` 塌成 `(1, 32)`，坐标从两维压成一维。把它理解成"退化到单机模式"只对了一半——单机 8 卡时两种模式的逻辑域本来就是同一个数。

**误解二：以为逻辑域查询带 `allow_hybrid_mode` 参数就能测"假如关掉会是多少"。** 对象带 context 时参数被直接忽略，返回的是构造时的域。真想测另一种模式，要么对裸进程组查并显式传参，要么等第 3 步那个三元表达式自己算——对 buffer 传参测不出来。

**误解三：以为 `num_scaleup_ranks` 就是 NVLink 卡数。** 只在 hybrid 开时成立。关时它是全部 rank 数，`is_scaleup_nvlink` 用等式把这件事检出来：`num_scaleup_ranks == num_nvl_ranks`。内核分叉看的正是这个布尔量，不是直接拿逻辑数与物理数比大小。

**误解四：以为两个查询函数的返回值顺序可以凭名字猜。** 物理域是 `(rdma, nvl)`、逻辑域是 `(scaleout, scaleup)`，两个元组都没有自描述。单机 `(1, N)` 读反不报错，多机读反会在布局期爆形状断言。解包时写清变量名、别用 `_` 丢弃任何一个位置。

**误解五：以为 `Context` 构造里查询了两次物理域。** 自由函数 `get_physical_domain_size` 查一次，构造里 `ncclTeamLsa` 又查一次团队信息（为了取本卡的 `rank`），但规模只采用后者，整除断言在两处各立一次。不是重复劳动：自由函数供构造外调用，构造内那次顺带拿下标。

**误解六：以为上限常量是各不相同的硬件限制。** 当前 `kNumMaxRDMARanks`、`kNumMaxNVLRanks`、`kNumMaxScaleoutRanks`、`kNumMaxScaleupRanks` 全部等于 `kNumMaxRanks`（1024），构造断言写四个名字只是把语义分开。拿这些常量做容量规划时按 1024 理解即可，不要指望它们现在就有差异。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `csrc/kernels/comm/context.cpp` | `get_physical_domain_size` | 两个团队查询现算物理域 `(rdma, nvl)` |
| `csrc/kernels/comm/context.cpp` | `get_logical_domain_size` | 三元表达式把物理域映射成逻辑域 |
| `csrc/kernels/comm/context.cpp` | `ncclTeamWorld` | 给出组总规模 `nRanks` |
| `csrc/kernels/comm/context.cpp` | `ncclTeamLsa` | 给出机内规模与本卡机内 `rank` |
| `csrc/kernels/comm/context.cpp` | `num_scaleout_ranks` | 逻辑域第一位，构造时按开关赋值 |
| `csrc/kernels/comm/context.cpp` | `is_scaleup_nvlink` | 逻辑数与物理数相等判定，决定布局分叉 |
| `csrc/kernels/comm/api.hpp` | `Context` | 十个域字段的持有者 |
| `csrc/kernels/comm/api.hpp` | `num_rdma_ranks` | 物理 RDMA 数，整除得出 |
| `csrc/kernels/comm/api.hpp` | `num_nvl_ranks` | 物理 NVLink 数，LSA 团队给出 |
| `csrc/kernels/comm/api.hpp` | `rdma_rank_idx` | 物理坐标高位，整除得出 |
| `csrc/kernels/comm/api.hpp` | `nvl_rank_idx` | 物理坐标低位，团队 `rank` 给出 |
| `csrc/kernels/comm/api.hpp` | `num_scaleup_ranks` | 逻辑域第二位 |
| `csrc/kernels/comm/api.hpp` | `scaleout_rank_idx` | 逻辑坐标高位 |
| `csrc/kernels/comm/api.hpp` | `scaleup_rank_idx` | 逻辑坐标低位 |
| `csrc/kernels/comm/api.hpp` | `get_physical_domain_size` | `Context` 方法版，只读缓存字段 |
| `csrc/kernels/comm/api.hpp` | `get_logical_domain_size` | `Context` 方法版，只读缓存字段 |
| `deep_ep/comm/handle.py` | `get_physical_domain_size` | 模块级分叉：有 context 读缓存，否则现查 |
| `deep_ep/comm/handle.py` | `get_logical_domain_size` | 同上，裸组路径默认 hybrid 开 |
| `deep_ep/comm/handle.py` | `allow_hybrid_mode` | 裸组路径的开关参数 |
| `deep_ep/buffers/ep.py` | `EPBuffer` | 构造参数与 Python 镜像字段的持有者 |
| `deep_ep/buffers/ep.py` | `allow_hybrid_mode` | 构造参数，默认真，透传 C++ 与容量估算 |
| `deep_ep/buffers/ep.py` | `num_scaleout_ranks` | Python 镜像逻辑域第一位 |
| `deep_ep/buffers/ep.py` | `num_scaleup_ranks` | Python 镜像逻辑域第二位 |
| `deep_ep/buffers/ep.py` | `num_rdma_ranks` | Python 镜像物理域第一位 |
| `deep_ep/buffers/ep.py` | `num_nvlink_ranks` | Python 镜像物理域第二位（C++ 名为 `num_nvl_ranks`） |
| `deep_ep/buffers/ep.py` | `scaleout_rank_idx` | Python 用除法现算的逻辑下标 |
| `deep_ep/buffers/ep.py` | `scaleup_rank_idx` | Python 用取余现算的逻辑下标 |
| `csrc/buffers/ep.hpp` | `EPBuffer` | 容量估算先取两域再派生布局 |
| `csrc/buffers/ep.hpp` | `get_physical_domain_size` | 估算入口取物理域 |
| `csrc/buffers/ep.hpp` | `get_logical_domain_size` | 估算入口取逻辑域 |
| `csrc/buffers/ep.hpp` | `is_scaleup_nvlink` | 布局分叉布尔量 |
| `csrc/buffers/ep.hpp` | `allow_hybrid_mode` | C++ 侧开关字段 |
| `deep_ep/include/deep_ep/common/compiled.cuh` | `kNumMaxRanks` | 1024，其余上限当前都等于它 |
| `deep_ep/include/deep_ep/common/compiled.cuh` | `kNumMaxRDMARanks` | 物理 RDMA 上限 |
| `deep_ep/include/deep_ep/common/compiled.cuh` | `kNumMaxNVLRanks` | 物理 NVLink 上限 |
| `deep_ep/include/deep_ep/common/compiled.cuh` | `kNumMaxScaleoutRanks` | 逻辑 scaleout 上限 |
| `deep_ep/include/deep_ep/common/compiled.cuh` | `kNumMaxScaleupRanks` | 逻辑 scaleup 上限 |

## 参考

- [DeepEP 官方仓库](https://github.com/deepseek-ai/DeepEP)：`csrc/kernels/comm/context.cpp` 与 `deep_ep/comm/handle.py` 是本文全部符号的出处。
- [NVIDIA NCCL 用户指南](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/)：`ncclTeamWorld` 与 `ncclTeamLsa` 团队语义的权威来源。
- [DeepEP README：环境变量与多机说明](https://github.com/deepseek-ai/DeepEP#environment-variables)：hybrid 模式与 GIN 后端的官方说明。

## 与主核 / AI 的关系

主核里没有 scaleout 与 scaleup，但"物理事实与逻辑读法分开记"这个结构是通用的：

1. **先记物理量，再记策略量，两组字段分开存。** 物理域只从硬件查询得出、构造后不变；逻辑域只在物理域上做一次映射。这比"只存逻辑数、需要时反推物理"更稳——反推一旦遇上塌缩模式就无解。
2. **塌缩用哨兵值而不是异常。** 关 hybrid 时逻辑域写 `(1, num_ranks)`，下游所有代码用同一个数集工作，不需要为模式分叉写两套路径。凡是"两种模式共用一套下游"的地方，这个手法都适用。
3. **维度恒等式要写成断言，不要只在心里成立。** `rank == rdma * nvl + nvl_idx` 与整除断言把"拆分可逆"这件事变成了构造期的可执行检查，而不是注释里的承诺。
4. **查询函数的默认参数要对着主流形态选，并把代价写进文档。** 默认 hybrid 开在多机大组上是对的，但它让单机调试时的直觉落空。用这种默认值时，文档里要有一条专门的误解提醒这一页误解二那样的坑。
