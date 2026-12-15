---
project: faiss
feature: auto-tune
title: AutoTune 参数空间自动调优：组合枚举、Recall 准则与 Pareto 工作点
page_type: feature
schema_version: 2
refs:
  - path: faiss/AutoTune.h
    symbols: [AutoTuneCriterion, OneRecallAtRCriterion, IntersectionCriterion, OperatingPoint, OperatingPoints, ParameterRange, ParameterSpace]
  - path: faiss/AutoTune.cpp
    symbols: [explore, n_combinations, combination_name, combination_ge, update_bounds, initialize, set_index_parameters, set_index_parameter]
  - path: faiss/IndexIVF.h
    symbols: [IndexIVF, nprobe, max_codes]
  - path: faiss/impl/HNSW.h
    symbols: [HNSW, efSearch, efConstruction]
  - path: faiss/IndexPQ.h
    symbols: [IndexPQ, search_type, polysemous_ht, ST_polysemous]
  - path: faiss/utils/random.h
    symbols: [rand_perm]
---

# AutoTune 参数空间自动调优：组合枚举、Recall 准则与 Pareto 工作点

## 先讲个场景

你花了一下午调一个 `IVF4096,PQ16` 索引：把 `nprobe` 从 1 调到 256，每调一次就跑一遍评估集算 Recall@10，再记下耗时；然后又开始调 `ht` 的多义阈值。你把结果记在一张表上，挑「Recall 够高、又最快」的那一组。第二天换个索引、换套参数，这件事得从头再来。

`ParameterSpace` 就是把这张表和这套重复劳动写成了代码。你先 `ParameterSpace pspace; pspace.initialize(index)`，它按索引类型自动把候选参数列出来——IVF 索引给出 1、2、4……直到 `nlist` 的 `nprobe` 序列，HNSW 给出 4、8……512 的 `efSearch`，PQ 给出多义阈值；然后准备一批查询 `xq` 和一份 ground truth，用一个 `AutoTuneCriterion`（比如 `OneRecallAtRCriterion(nq, 10)`）作评价函数，最后 `pspace.explore(index, nq, xq, crit, &ops)`。跑完的 `ops` 里既有全部试过的点，也有筛出的 Pareto 前沿点，你可以用 `t_for_perf(0.9)` 直接问「Recall 到 0.9 最快要多少毫秒」。

但有几个坑值得提前知道：它**没有**「Recall 不达标就自动放大参数再试」的循环——那需要你自己在外面写；它默认只试 500 个组合（`n_experiments = 500`），用固定种子 1234 的伪随机排列采样，而不是把所有组合跑一遍；它挑的是「召回与耗时的 Pareto 前沿」，不是「过了某条召回线的最快点」。这一页按源码把「组合怎么编号、准则怎么打分、工作点怎么筛选、采样怎么剪枝」四件事讲清楚。

## 一句话职责

`ParameterSpace` 用一组 `ParameterRange`（每维参数的候选值）张成参数组合空间，用 `explore` 对每组组合调 `set_index_parameters` 设到索引上、跑一次 `search` 计时、用 `AutoTuneCriterion::evaluate` 算质量分，再把 `(perf, t, key, cno)` 送进 `OperatingPoints`：后者只保留「同样耗时下召回更高、或同样召回下耗时更低」的 Pareto 最优点，并提供 `t_for_perf` 查询给定召回下的最快耗时。

## 机制是什么

### 四个角色各管一段

| 角色 | 定义位置 | 职责 |
|---|---|---|
| `AutoTuneCriterion` | `faiss/AutoTune.h` | 评价函数：拿搜索结果 `D`/`I` 和 ground truth 打分，返回 [0,1]，越大越好 |
| `ParameterRange` | 同上 | 一维参数的候选值：`name` 加升序 `values` |
| `ParameterSpace` | 同上 | 组合空间：一组 `ParameterRange` 加探索超参，负责组合编号、设参、探索 |
| `OperatingPoints` | 同上 | 结果账本：`all_pts` 存全部点，`optimal_pts` 存 Pareto 前沿点 |

一条干净的分界线：`AutoTuneCriterion` 只认结果数组，不知道参数；`ParameterSpace` 只管设参与计时，不知道什么叫「好」；`OperatingPoints` 只比较 `(perf, t)` 二元组，不知道索引类型。三者通过 `explore` 串起来。

### 两种内置的 Recall 准则

`OneRecallAtRCriterion` 检查「每个查询的前 R 个结果里是否出现了 ground truth 的第 1 个近邻」，命中数除以 `nq`，得到 [0,1]。它的 `evaluate` 忽略距离数组 `D`，只看标签 `I`；检查条件里 `nnn >= R`——请求的结果数必须不小于 R，否则越界。

`IntersectionCriterion` 更严：对每个查询算「返回的 R 个标签与 ground truth 的前 R 个标签的交集大小」，除以 `nq * R`。它在 `q` 维度上用 OpenMP 并行，内部调 `ranklist_intersection_size`。注意两者对 ground truth 的要求不同：`OneRecallAtR` 只要求 `gt_nnn >= 1`，`IntersectionCriterion` 要求 `gt_nnn >= R`。给错 ground truth 会在 `evaluate` 里抛 `ground truth not initialized`。

`AutoTuneCriterion::set_groundtruth` 允许 `gt_D_in` 为 `nullptr`（距离常被忽略），但 `gt_I_in` 必须非空。这两个准则都是「越大越好」，这正是 `OperatingPoints` 里所有比较都假设的方向。

### 组合编号是一个混合进制数

`n_combinations()` 把所有 `ParameterRange::values.size()` 连乘。`combination_name(cno)` 用一系列取模和整除，把 `cno` 拆成每一维的索引：`j = cno % pr.values.size(); cno /= pr.values.size()`。第一维变化最慢、最后一维变化最快——所以组合编号不是字典序的「参数从大到小」或「从小到大」，而是「先按第一维分块、块内按第二维……」。

`combination_ge(c1, c2)` 按同样分解逐维比较索引，只有每一维都 `j1 >= j2` 才返回 true。因为 `values` 被约定为升序（Least to Most expensive/accurate），这个「逐维不小于」意味着 c1 的每一维预算都不低于 c2。这个偏序是后面剪枝的基础。

### Pareto 前沿：不是「过线最快」，而是「无点支配」

`OperatingPoints::add(perf, t, key, cno)` 的判定：

- `perf == 0`：直接拒绝——「什么都不做」已经是 0 分 0 耗时，没有比它更快又同分的点。
- `perf > optimal_pts.back().perf`：无条件追加。
- `perf` 等于末尾且 `t` 更小：替换末尾。
- 否则线性扫描 `optimal_pts` 找第一个 `a[i].perf >= perf` 的位置；只有 `t < a[i].t` 才插入（同 perf 就替换）。
- 插入后倒着清一遍：凡是 `a[i].t <= a[i-1].t` 的（高分反而更慢，被低分更快点支配）就删掉前一个。

结果 `optimal_pts` 始终按 perf 升序、t 也严格升序——它是一条随召回增加耗时也增加的单调前沿。`t_for_perf(perf)` 在这条前沿上二分，返回达到该 perf 所需的最快时间；要求超过前沿最高点返回 `1e50`。

**这里必须澄清一个常见误读**：调参库没有「Recall 不达标就继续放大参数」的循环。它把低召回点直接挡在 Pareto 前沿外（`perf == 0` 被拒、被支配的点被淘汰），让用户自己用 `t_for_perf` 选定目标召回。要「先满足底线再比速度」，是调用方拿 `t_for_perf` 查询时的策略，不是 `explore` 内部的控制流。

<figure class="wiki-viz" data-viz="faiss-autotune-step-machine" data-kind="step-machine" data-title="explore 的一次试跑推进：设参、计时、打分、加入工作点账本" ></figure>

## 数据结构长什么样

### `ParameterSpace` 的字段与默认值

```cpp
struct ParameterSpace {
    std::vector<ParameterRange> parameter_ranges;
    int verbose;                 // 默认 1
    int n_experiments;           // 默认 500，0 = 全枚举
    size_t batchsize;            // 默认 1 << 30
    bool thread_over_batches;    // 默认 false
    double min_test_duration;    // 默认 0
};
```

`n_experiments = 500` 意味着即使组合有几千个，也只跑 500 个采样点（除非超过组合总数则截断）。`batchsize` 控制一次 `search` 塞多少查询，默认大到一个批次吞下全部查询。`thread_over_batches` 打开后用 OpenMP 并行跑批次——注意它并行的是**查询批次**，不是参数组合；组合仍是串行试的。`min_test_duration` 让同一组合重复跑直到总耗时达标，用来压掉多线程下的抖动，跑完除以 `nrun` 得平均耗时。

### `initialize` 按索引类型展开参数

`initialize(const Index* index)` 用一串 `dynamic_cast`（宏 `DC`）剥开包装、再按类型加候选值：

| 索引形态 | 加进来的参数 | 候选值 |
|---|---|---|
| `IndexRefine` | `k_factor_rf` | `1, 2, 4, …, 64` |
| `IndexIVFInterface` | `nprobe` | `1, 2, 4, …` 直到 `>= nlist` 停止 |
| IVF 的粗量化器 | `quantizer_<name>` | 递归调 `initialize(quantizer)`，加前缀 |
| `IndexPQ` / `IndexIVFPQ` | `ht` | 多义阈值序列（若 `code_size` 非 4 的倍数则只有 `code_size*8`） |
| `IndexIVF`（量化器是 `MultiIndexQuantizer`） | `max_codes` | `256 … 2^19` 加 `infinity` |
| `IndexIVFPQR` | `k_factor` | `1, 2, 4, …, 64` |
| `IndexHNSW` | `efSearch` | `4, 8, …, 512` |

它还会先剥掉 `IndexPreTransform` 和 `IndexRefine` 外壳再检查内层类型。这套逻辑用 `dynamic_cast` 而非虚函数，意味着新索引类型要在这里补一个分支——这也是它只覆盖「faiss 已知的索引」的原因。

### `set_index_parameter` 的设置分派

`set_index_parameters(index, cno)` 先用混合进制拆出每维 `(name, val)`，再逐个调 `set_index_parameter`。后者又是一串 `dynamic_cast` 分派：

- `verbose`：直接写 `index->verbose`，并继续向下传播；最后遇到不能传播的索引时被 `return` 吞掉。
- `IndexIDMap`、`IndexPreTransform`、包装类：递归设到内层 `index`。
- `IndexRefine`：`k_factor_rf` 写自己的 `k_factor`，其他名字转发给 `base_index`。
- `ThreadedIndex<Index>`：用 `runOnIndex` 把设置广播给所有子索引。
- `nprobe` → `IndexIVF::nprobe`；`ht` → `IndexPQ::search_type` 与 `polysemous_ht`（`val >= code_size*8` 切成 `ST_PQ`，否则 `ST_polysemous`）；`k_factor` → `IndexIVFPQR::k_factor`；`max_codes` → `IndexIVF::max_codes`（`inf` 映射成 0）；`efSearch` → `HNSW::efSearch`。
- `quantizer_` 前缀：截掉前缀后设到粗量化器上；`IndexShardsIVF` 有专门的分支处理。
- 都不匹配：`FAISS_THROW_FMT("could not set parameter %s")`。

这条分派链解释了为什么「一个参数名写错」会在这次试跑的开始就抛错，而不是静默无效。

### `OperatingPoints` 的两份列表

| 字段 | 内容 | 用途 |
|---|---|---|
| `all_pts` | 全部试过的点，含被支配的点 | 调试、gnuplot 输出、剪枝时算 bounds |
| `optimal_pts` | Pareto 前沿点，首尾各有一个哨兵：初始是 `{perf=0, t=0, key="", cno=-1}` | `t_for_perf` 查询、`display` 默认展示 |

注意 `optimal_pts` 的第一个点是哨兵，`display` 默认只打印前沿；`display(false)` 会给 `all_pts` 中属于前沿的点打星号（用 `cno` 匹配）。

### `AutoTuneCriterion` 的字段契约

准则基类只有五个字段：`nq`（评估用查询数）、`nnn`（每次 `search` 请求的结果数）、`gt_nnn`（ground truth 的深度）、`gt_D` 与 `gt_I`。`set_groundtruth` 把 `gt_I` 复制成 `nq * gt_nnn` 的连续数组，`gt_D` 可空。`OneRecallAtRCriterion` 只要求 `gt_nnn >= 1`，因为它查的是「真值第一个近邻是否在前 R 个结果里」；`IntersectionCriterion` 要求 `gt_nnn >= R`，因为它要拿真值前 R 个与结果前 R 个求交。这两个要求差别很大：给一个 `gt_nnn=1` 的真值去跑交集准则，会在 `evaluate` 里抛「ground truth not initialized」，而不是默默算出错分。

准则与索引之间通过 `D`/`I` 两个数组解耦：`explore` 每次试跑前分配 `nq * nnn` 的缓冲，跑完把它们交给 `crit.evaluate`。这意味着你可以自己写一个 `AutoTuneCriterion` 子类替换评价函数——比如按距离误差而不是标签命中打分——而不用碰 `ParameterSpace`。代价是 `explore` 固定按 `nq * nnn` 分配缓冲，自定义准则如果还需要别的信息（比如查询向量本身），就得自己把状态塞进准则对象里。

<figure class="wiki-viz" data-viz="faiss-autotune-matrix-grid" data-kind="matrix-grid" data-title="参数组合的网格：nprobe × efSearch × ht 各维候选值相乘构成组合空间"></figure>

## 怎么实现的

### 全枚举分支：`n_experiments == 0`

`explore` 先检查 `nq == crit.nq`，不等就抛 `criterion does not have the same nb of queries`。算 `n_comb = n_combinations()`。若 `n_experiments == 0`，走 `for cno = 0 .. n_comb-1` 的全枚举：每组 `set_index_parameters`，开 `nq*crit.nnn` 的 `I`/`D` 缓冲，`getmillisecs()` 前后夹 `index->search`，计时用毫秒差除以 1e3 转秒，`crit.evaluate` 算 perf，`ops->add(perf, t, combination_name(cno), cno)` 入账。verbose 时打印进度与 `*` 表示是否进入前沿。

### 采样分支：固定种子的排列加剪枝

默认 `n_experiments = 500` 时，`n_exp = min(n_experiments, n_comb)`，并要求 `n_comb == 1 || n_exp > 2`。排列 `perm` 的构造很有讲究：`perm[0] = 0`（最便宜的组合），`perm[1] = n_comb - 1`（最贵的组合），中间用 `rand_perm(&perm[2], n_comb - 2, 1234)` 随机排列再加 1（避开前两个已经占的编号）。种子写死 1234，所以同样的空间每次采样顺序一致——可复现，但也不是真随机。

### 剪枝：用偏序给每组算上下界

每组试跑前，遍历 `ops->all_pts`，对每个已试点调 `update_bounds(cno, op, &upper_bound_perf, &lower_bound_t)`：

- 若 `combination_ge(cno, op.cno)`（当前组每维预算都不低于已试点），则当前组的耗时至少是 `op.t`，用 `max` 更新 `lower_bound_t`。
- 若 `combination_ge(op.cno, cno)`（已试点每维预算都不低于当前组），则当前组的召回至多是 `op.perf`，用 `min` 更新 `upper_bound_perf`。

然后 `best_t = ops->t_for_perf(upper_bound_perf)`：达到这个召回上界最快要多少时间。若 `best_t <= lower_bound_t`（当前组的耗时下界已经不优于已知的最快达标点），直接 `continue` 跳过这组搜索。这是整个调优里唯一的「提前放弃」逻辑，靠的是「预算单调」这个先验——所以 `ParameterRange::values` 必须按从便宜到贵排序，否则上下界全错。

### 计时细节：批次、重复与多线程

试跑时根据 `thread_over_batches` 分两条循环，都按 `batchsize` 把 `nq` 切成批次，逐批 `index->search`。外层用 `do { ... nrun++; t_search = ...; } while (t_search < min_test_duration)` 重复，直到累计耗时超过 `min_test_duration`（默认 0，只跑一次）。最后 `t_search /= nrun` 得平均耗时。这里的时间是**墙钟毫秒**，不是 GPU 时间或 CPU 周期。

### 加入账本后的淘汰

`ops->add(perf, t_search, combination_name(cno), cno)` 把点送进 Pareto 筛选。关键点：剪枝用的是 `all_pts`（含被淘汰点），这就形成了正反馈——试得越多，上下界越紧，后面的组跳得越多。verbose 下你会看到被跳过的组打印 `bounds [perf<=... t>=...] skip`。

### `set_groundtruth` 的前置条件

`explore` 自己不检查 ground truth 是否设好；`crit.evaluate` 里才查 `gt_I.size() == gt_nnn * nq`、`gt_nnn >= 1`、`nnn >= R`。所以「忘了 `set_groundtruth` 就 `explore`」会在第一组试跑打分时才抛 `ground truth not initialized`，而不是在入口。

<figure class="wiki-viz" data-viz="faiss-autotune-pareto-flow" data-kind="flow-chart" data-title="工作点入账的分叉：perf=0 拒绝、被支配淘汰、进入 Pareto 前沿与 bounds 剪枝"></figure>

## 一次操作里数据怎么变

拿 `ParameterSpace` 里两维参数举例：`nprobe` 候选 `[1, 2, 4]`，`efSearch` 候选 `[4, 8]`，`n_combinations() = 3 × 2 = 6`。组合按 `(nprobe_idx, ef_idx)` 的混合进制编号：

| cno | `combination_name` | `nprobe` | `efSearch` | 说明 |
|---|---|---|---|---|
| 0 | `nprobe=1,efSearch=4` | 1 | 4 | 最便宜，采样排列固定把它放第 0 位 |
| 1 | `nprobe=1,efSearch=8` | 1 | 8 | `efSearch` 变化最快 |
| 2 | `nprobe=2,efSearch=4` | 2 | 4 | 第一维进一格 |
| 3 | `nprobe=2,efSearch=8` | 2 | 8 | — |
| 4 | `nprobe=4,efSearch=4` | 4 | 4 | — |
| 5 | `nprobe=4,efSearch=8` | 4 | 8 | 最贵，采样排列固定把它放第 1 位 |

`combination_ge(5, 0)` 为真（5 的每维索引都不小于 0），`combination_ge(0, 5)` 为假，`combination_ge(3, 4)` 为假（3 的 `nprobe=2 < 4`）——尽管编号 3 < 4，两者在偏序上不可比。这正是「编号顺序不等于预算顺序」的关键。

组合编号顺序不等于预算顺序：编号按混合进制递增，第一维最慢、最后一维最快，但「每维预算之和」既不是编号的函数也不是单调量。`combination_ge` 在偏序上比较，而不是在编号上比较，这正是剪枝能成立的关键。

走一遍 `explore`（假设 `n_experiments=0` 全枚举）：

| 步 | 动作 | `all_pts` 数 | `optimal_pts` 内容（perf,t） |
|---|---|---|---|
| 0 | 初始 | 0 | `(0,0)` 哨兵 |
| 1 | 试 cno=0：perf=0.72, t=0.004 | 1 | `(0,0) → (0.72,0.004)` |
| 2 | 试 cno=1：perf=0.75, t=0.006 | 2 | 追加 `(0.75,0.006)` |
| 3 | 试 cno=2：perf=0.72, t=0.005 | 3 | 不加入（被 cno=0 支配：同分更慢） |
| 4 | 试 cno=3：perf=0.81, t=0.013 | 4 | 追加 `(0.81,0.013)` |
| 5 | 试 cno=4：perf=0.75, t=0.004 | 5 | 插入 `(0.75,0.004)`，替换原 `(0.75,0.006)`；清掉被支配点 |
| 6 | `t_for_perf(0.75)` | — | 返回 `0.004` |

`t_for_perf(0.9)` 本身是一个在 `optimal_pts` 上的二分：先用 `i0 = -1`、`i1 = optimal_pts.size() - 1` 夹住区间，每轮取中点 `imed`，若 `a[imed].perf < perf` 就把下界抬到 `imed`，否则把上界压到 `imed`；`while (i0 + 1 < i1)` 收敛后返回 `a[i1].t`。因为前沿按 perf 与 t 都单调，这个返回的一定是「达到该召回的最快时间」。若目标 perf 大于末点，`if (perf > a.back().perf) return 1e50` 提前返回哨兵值。

三种输出入口也值得走一遍：`all_to_gnuplot` 给 `all_pts` 的每行写 `perf t key` 三字段；`optimal_to_gnuplot` 为每对相邻前沿点写两段——先从上一个 perf 水平延伸到本点，再写本点的 `perf t key`，画出来是阶梯曲线；`display` 默认只打印前沿，`display(false)` 会给 `all_pts` 中属于前沿的点打星号（靠 `cno` 匹配）。调试时先用 `display(false)` 看哪些采样点被淘汰，再用 `optimal_to_gnuplot` 看筛选后的单调前沿，是最省事的路径。

第 5 步里插入同分但更快的点后，`(0.75,0.006)` 被替换；如果前一步还留着 `(0.72,0.005)` 这类「高分反而更慢」的点，倒序清理循环会把它删掉——因为 `(0.75,0.004)` 同时在 perf 上更高、在 t 上更快。

### 采样分支里的一次跳过

若第 1 步只试了 cno=5（最贵：perf=0.90, t=0.030），第 2 步轮到 cno=0：`combination_ge(5, 0)` 真 → `lower_bound_t = 0.030`；`combination_ge(0, 5)` 假 → `upper_bound_perf` 保持 1.0；`t_for_perf(1.0) = 1e50`（超过前沿最高点）；`1e50 <= 0.030` 假，不跳过——所以最便宜的点仍会被试。反过来说，如果已知某个中等点 perf=0.90、t=0.010，那么对任何预算不低于它的组，`lower_bound_t = 0.010`；若该组的 `upper_bound_perf` 对应的 `t_for_perf` 不超过 0.010，就直接跳过。

## 关键取舍

### 取舍一：500 次采样而非全枚举

组合数随维数相乘爆炸（6 个 `nprobe` × 9 个 `efSearch` × 几十个 `ht` 轻易上万），全枚举不现实。`n_experiments=500` 把成本钉死；代价是可能错过最优组合。用固定种子保证可复现，但也意味着「换数据集不换采样点」。

### 取舍二：Pareto 前沿而非单一最优

不定义「召回权重多少、延迟权重多少」的标量目标，而是保留整条前沿，把取舍留给调用方。好处是不用预先猜权重；坏处是前沿可能很长，`display` 输出一堆点，需要调用方自己用 `t_for_perf` 收敛到目标。

### 取舍三：靠「预算单调」剪枝

`update_bounds` 的上下界完全依赖「参数值升序 = 预算升序」这个先验。这让剪枝在多数情况下有效，但一旦某个参数不是单调的（比如 `max_codes=0` 表示无限制，却排在 `inf` 之后），上下界就会给出错误结论，可能跳过真正的好点。这种先验是隐式契约，不在类型系统里。

### 取舍四：用 `dynamic_cast` 而非虚函数

`initialize` 和 `set_index_parameter` 都靠一串 `dynamic_cast` 识别索引类型。好处是把调优逻辑集中在一个文件、不用改每个索引类；坏处是新索引必须回来加分支，且包装层数多时分派链很长（IDMap → PreTransform → Refine → 内层）。

## 边界与常见误解

**误解一：以为 AutoTune 会自动「Recall 不达标就放大参数」。** 没有这个循环。`explore` 只是在采样点上试跑、打分、筛 Pareto；「先满足召回底线再比速度」是调用方拿 `t_for_perf(target)` 查询时的策略。

**误解二：以为默认会试遍所有组合。** 默认 `n_experiments = 500`，只有设成 0 才全枚举；超过组合数时截断到组合数。

**误解三：以为采样是随机的、每次不同。** `rand_perm(..., 1234)` 用固定种子，且第 0 个固定是最便宜组合、第 1 个固定是最贵组合。相同配置每次顺序完全一致。

**误解四：以为 `thread_over_batches` 是并行试多组参数。** 不是。它开 OpenMP 并行的是同一组参数下的多个查询批次，参数组合仍是串行试的。

**误解五：以为 `t_for_perf` 会返回任何召回下的时间。** 超过前沿最高召回时返回 `1e50`（哨兵值），不是插值、不是外推。低于前沿最低点时在二分中落到相应区间。

**误解六：以为 `perf == 0` 的点会被保留作基线。** `add` 明确拒绝 `perf == 0`——「什么都不做」已经是 0 分 0 耗时。只有 `optimal_pts` 里那个初始哨兵 `(0,0)` 一直在。

**误解七：以为 `set_groundtruth` 必须同时给距离数组。** `gt_D_in` 允许 `nullptr`（两个内置准则都忽略距离），只有 `gt_I` 必须非空。`IntersectionCriterion` 额外要求 `gt_nnn >= R`。

**误解八：以为 `combination_ge` 是按编号比大小。** 它按混合进制逐维比索引，编号 3 和 4 可能完全不可比。这个偏序的正确性依赖各维 `values` 升序排列。

**误解九：以为 `optimal_pts` 里全是你试过的点。** 它是被筛过的 Pareto 前沿，初始还带一个 `(0,0)` 哨兵。被支配的点只留在 `all_pts` 里，用 `display(false)` 才看得到全貌。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/AutoTune.h` | `AutoTuneCriterion` | 评价函数抽象，`evaluate` 返回 [0,1] |
| `faiss/AutoTune.h` | `OneRecallAtRCriterion` / `IntersectionCriterion` | 两种内置召回准则 |
| `faiss/AutoTune.h` | `OperatingPoint` / `OperatingPoints` | `(perf,t,key,cno)` 四元组与 Pareto 账本 |
| `faiss/AutoTune.h` | `ParameterRange` / `ParameterSpace` | 参数候选值与组合空间 |
| `faiss/AutoTune.cpp` | `explore` | 全枚举 / 采样 / 剪枝 / 计时主循环 |
| `faiss/AutoTune.cpp` | `n_combinations` / `combination_name` / `combination_ge` | 混合进制编号与偏序 |
| `faiss/AutoTune.cpp` | `update_bounds` / `t_for_perf` | 上下界剪枝与查询 |
| `faiss/AutoTune.cpp` | `initialize` / `set_index_parameters` / `set_index_parameter` | 按索引类型展开参数与设置分派 |
| `faiss/IndexIVF.h` | `nprobe` / `max_codes` | 被调优的 IVF 参数 |
| `faiss/impl/HNSW.h` | `efSearch` / `efConstruction` | 被调优的 HNSW 参数 |
| `faiss/IndexPQ.h` | `polysemous_ht` / `search_type` | 多义阈值对应的搜索模式 |
| `faiss/utils/random.h` | `rand_perm` | 采样排列（固定种子 1234） |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`AutoTune.h`、`AutoTune.cpp` 的原始实现，本页所有符号的出处。
- [faiss wiki: Guidelines to choose an index](https://github.com/facebookresearch/faiss/wiki/Guidelines-to-choose-an-index)：`nprobe`、`efSearch`、`ht` 等参数对召回与速度的影响背景。
- [faiss 论文: Billion-scale similarity search with GPUs](https://arxiv.org/abs/1702.08734)：参数与精度/速度权衡的实验背景。

## 与主核 / AI 的关系

主核的索引调参层也在做「自动搜参数、按质量-成本前沿取舍」，对照这一页有五条工程启示：

1. **别把策略写进机制里。** AutoTune 只产出 Pareto 前沿与 `t_for_perf`，把「召回底线定多少」留给调用方。给 agent 设计调参工具时，产出可查询的前沿比写死一个阈值更通用——阈值会随业务变，前沿不会。

2. **采样要可复现。** 固定种子加「最便宜/最贵必试」让同样配置的调优结果稳定。agent 跑出来的调参结果若每次不同，就很难做 A/B 对比和回归。

3. **剪枝依赖的单调性要写成显式契约。** `combination_ge` 的正确性全靠「候选值升序=预算升序」。这类隐式先验必须写进字段注释和测试用例，否则新加一个非单调参数就会悄悄破坏剪枝正确性。

4. **类型分派集中在一处比散在各类里好维护。** `initialize`/`set_index_parameter` 用一串 `dynamic_cast` 把调优知识集中起来，代价是新索引要回来补分支。让 agent 生成这类代码时，应把「新增类型必须同步更新此处」写成检查清单。

5. **用哨兵值表达「够不到」。** `t_for_perf` 返回 `1e50` 而不是 `-1` 或异常，让调用方可以直接比较大小。给 agent 写查询接口时，明确「无解」的返回值语义，比让它猜异常类型更省事。
