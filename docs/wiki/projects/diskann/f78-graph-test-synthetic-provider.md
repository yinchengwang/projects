---
project: diskann
feature: graph-test-synthetic-provider
title: "测试用合成图提供者：小格子几何可枚举，内存提供者用来守住图算法的调用契约"
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/test/synthetic.rs
    symbols: [Grid, data_as, neighbors, start_point, from_dim, num_points, increment]
  - path: diskann/src/graph/test/provider.rs
    symbols: [Provider, Config, StartPoint, ConfigError, Vector, is_consistent, dump_neighbors, new_from, release]
  - path: diskann/src/graph/test/provider.rs
    symbols: [SetElement, Delete, DataProvider, NeighborAccessorMut, Context, Metrics, InvalidId]
---
## 先讲个场景

想查清建图算法为何漏加某条边，用真实百万向量索引往往只看到一个随机失败，很难人工推断正确后邻。`diskann::graph::test` 的 `Grid` 提供低维小规则格子的坐标与相邻关系，可以直接摆出所有点；`Provider` 内存提供者则持有这些结构，供测试逐条检查访问和修改是否遵守接口。它便于断言调用是否合规，却不是为在线吞吐优化。读者可逐点求得理论邻边，并用访问计数看代码是否多看、误改数据。用户还需要分得清“合成点阵”与“合成标签”的产物，以及什么时候手造一个邻接图来测搜索，什么时候让算法自己从空图插入；两种入口不能替代。小规则点阵便于逐步判断，内存接口可核对每次调用带过的状态、留下的改动，以及当前还能否继续操作。


## 一句话职责

`Grid` 生成可预测坐标矩阵、格点轴邻接表及起点；`Provider` 实现 DiskANN 图内层的存储访问 trait，维护 `DashMap`、检查形与索引合法性、记录 shadowing 访问计数。两者通过 `Provider::grid` 及 `new_from` 组合成现成图，但也能分别用于其它测试。

## 机制是什么

`Grid` 是 One、Two、Three、Four 四个枚举项，维度可一至四。边长记为 `size`，点数 `size.pow(dim)`，数值按字典序升序生成，最后坐标最快速变动。例如三维 `size=2` 的第一行是全零，下一行仅末坐标改变，越过末坐标最后值才进高位。配对的 `neighbors` 对每点在允许的维度方向找前后邻点；内部点一般有二倍维度个邻边，边界较少。`from_dim` 的匹配里只有 1、3、4 返回 Some，它没有把二维列为可选；**这并不意味着枚举没有 `Two` 或二维数据不能造**。

**起点与图是两个入口。** `start_point(size)` 返回各分量皆为 size 的 f32 向量，并非取点阵中已有坐标。`Provider::grid` 调用 `grid.setup(size, u32::MAX)`，把这份向量配一个专门保留的起点 ID 并初始化邻接。访问数据时，您读取到的点集与起点需要按同一个 setupID 体系；不能用最大 u32 就不可能是实际用户点来推断。默认设置用 L2 距离与最大度两倍维度。`Provider::new(config)` 仅从 `Config` 的起点集合造空邻接状态的表；`new_from` 才额外加入已给点和边，并检查它们能形成合法图。两个构造不是一种行为。

**增删分别记录不同状态。** `Provider` 节点项含邻接表和 `Vector::Valid(Vec<f32>)`／`Vector::Deleted(Vec<f32>)` 两个形态。`delete` 保留向量数据，仅把 Valid 变成 Deleted；若对已经 Deleted 的再次 delete，当前 `mark_deleted` 仍保留原数据并返回成功。这不是兼容外层的任意状态检查。`release` 才把该项从表里移除，且不可删除起点。从 `all_ids` 或 `non_start_points_ids` 拿到的集合包括软删除点（另有起点范围区别）；`status_by_internal_id` 才能区别 Valid/Deleted。缺 ID 与不可删起点是 InvalidId 变体，不应把它们混成合法空邻接表。


## 数据结构长什么样

`Provider` 的主表为 `DashMap<u32, Term>`，外加 `Config` 以及读向量、写向量、读邻接、写邻接、追加邻接五个计数 `Counter`。`Term` 只有邻接 `AdjacencyList<u32>` 和带状态的 `Vector`，内部和外部 ID 在实现里都为 `u32`，`to_internal_id` 查验表内存在性后原值返回，并不是带映射表的复杂 ID 系统。软删除节点表示逻辑角色已改变；释放后的编号不应被当成仍在册的结构。`Config` 有起点 `HashMap<u32, Vec<f32>>`、非零 `max_degree`、非零 `dim`、`metric`；列出的错误包括零度、起点不唯一、无起点、起点维数不同或零维。给定已有图时还需检验 ID 与边的相容性。

**表的两种观察线要分开看。** `all_ids()` 包括软删除和起点；`non_start_points_ids()` 把起点滤掉但不滤软删除；`start_point_ids()` 仅遍历配置里的起点集合。作为测试辅助，`dump_neighbors(sort)` 从并发表抓取每项邻接表；`sort=true` 时稳定按源 ID 排序且每表按目标 ID 排序，不指定时保留表的迭代顺序。断言用排序后的快照更稳；如果真正测的是边追加次序，却先排序，会把原始次序信息掩盖掉。`is_consistent` 检查每条邻接目标在当时的全体 `all_internal_ids` 之中，不等价于每个目标均可搜索、未删除或反向边也存在。

**同一调用视图可能同时有几种含义。** `Grid` 的数据矩阵是按行列排列的全部格点；邻接表却是按顶点 ID 排列的出邻接，不是矩阵中间两格无邻居就说明它不存在。普通格邻关系是坐标轴的一步，而 `L2` 等度量的“最近邻”会允许包括对角线等别的候选。测试预填图能简单判定可达性，但不应把格图直接说成某个邻居数较小图的精确 KNN 图。使用查询时还须保持同维度；格子的索引和起点向量共用一种编号，但不以此来推断所有可能的距离分布。

**计数不是存储数据的代替品。** `Metrics` 用五个字段区别上述五类操作，由 `Provider::metrics` 读出；`Context` 单独计 `spawns` 和 `clones`，并有 `ContextMetrics`。计数可在断言中看到执行方是否额外取向量或邻居，但只有定义在各访问方法中的调用才记。一个返回哈希表迭代的方法不算作一次 `get_vector`，一次外层动作内部可能调用多次读取。`Provider::grid` 用 `Grid` 组装图，因此不能只看是否手调过 `Config::new` 来判断数据是否预填。


## 怎么实现的

### 1. 规则的空间与索引计算

`data_as` 以边长逐坐标递增给一个规则照排的格点矩阵，`Grid::data` 的实现先造 f32 坐标。坐标顺序规定的是唯一索引顺序，不是按距离排序。`neighbors` 则嵌套各维循环，用 `map` 把变动后的坐标映射回下标；只枚举仍在范围内的相邻轴，因此边界自然稀疏，不需要先造完整超立方图再删边。该函数注释提醒在 `size` 超出 u32 范围时，长度/下标可能不再匹配；还要注意实际代码中长度计算和转换的边界，而非只看大数理论公式。

### 2. 起点不总在格中

`Grid::start_point` 把每个坐标设成边长，而点坐标最大只有 `size-1`；对 0 的较小例子需按该函数实际行为检验。`start_point_as` 用闭包变换坐标，测试可把某些数值或表示类型换成自定义。`Provider::grid` 会给起点配置专用邻边，集成时它不是默认帮自己在格点里找出地面的角。若某测试用作查询点，须另看那个测试是否特意将查询选在外部点。不能把起点 ID 当普通点删除，也不能通过新点构造把同一 ID 当作输入。

### 3. 预填的图不是全互连图

`Provider::grid` 把四个方向格边和对应起点邻接填到配置，默认每点至多 2N 个格邻，而不是到任何任意点的有向边都没有收缩的近邻图。从 `new_from` 用户可以给别的邻接结构以测搜索路径，但需先分别填起点和普通点，不能重叠。起点可出现在其它节点的边中，普通邻接项也必须围绕合法的全部 ID。`is_consistent` 是具体的图连边范围和存在性检查；不同调用时点的图可能变化，不能把一次校验通过当作之后并发写入都无需约束。

### 4. 构造开始的拒绝消息有可比性

`Config::new` 对建配置的空集合/冲突/维数等分别报 `ConfigError`，供普通单元测试断错误种类。`Provider::new_from` 检查邻接超出最大度、起点或普通点重叠、非法目标等，在加入的途中也可能按原处理顺序提前报错，不能强求一个坏输入总产生它临时想先检查的那个错误。它帮助抓对不同算法制造的缺边、越界或维度错，却不会变余弦为欧式或自动配好距离。

### 5. “写之前先有节点”是明确的测试契约

文档把如下情况明列为要维护：无重复边加入；`append_vector` 不得重复且不能与现有邻接相交；对不存在 ID 的读取被拒；修改邻接前须先 `SetElement`。在实现中，`SetElement` 的普通测试错误可区分已经分配和维度不合；`NoopGuard` 携带的 ID 为访问操作提供入口。它更像在检查算法有没有正确登记或访问存储，不是为生产最优化到最弱同步的内存模型。你把测试变快但删掉检查后，出现的成功图未必符合原来的接口约定。

### 6. 软删除不是释放，更不是写回隐私保证

`delete` 只对存在的非起点转发标记，向量仍可经相应访问读出；这与测试想验证实际索引删除后是否还应对低层数据做处理有关。`release` 从表移除可释放存储空间，但会影响可选邻边的存在性；因此两者分别改变状态和表项。`Vector` 对两个变体的 Deref 都可得到内部切片；状态方法本身不删除已有字节。测试提供者恰好允许测试进入这个状态，这不是生产上应该把标记已删当作数据被安全抹除的证据。

### 7. 小计数抓访问、避开性能结论

`get_vector` 等按访问方法累计，而 `Context` 记录克隆与派生任务数。某些测试用它们确认并发路径是否存在、是否复用上下文；并发下最后快照可能按调度不同，它不是逻辑图状态本身。计数未记录时间，也不能证明每次底层的复制等于一次成本；这里提供者用了内部锁和多份映射操作，测试可用它承担这份方便。与生产提供者比较时，不应从该工具的内存速度和锁吞吐推断大规模服务的性能。

### 8. “能工作”与合理一致性范围

读取 API 在不存在 ID 时使用 `InvalidId` 或 `AccessedInvalidId` 的不同层返回，而修改路径还排起点这类非法目标。上下文 `clones` 增加可由同一个不可变请求复制，不是额外分配一个有效节点；`release` 后表明该点不再可供映射。测试提供者在文档中坦诚允许一定并发但未优化性能；不能把你打算放进线上的所有访问模式都夸成已有形式化保证，也不要以它校验了一次稳定快照就忽略内部实际检查的局限。

## 一次操作里数据怎么变

拿二维边长二的点阵举例，可按下标零、一、二、三看到四个角点，没有额外填满中间；每个角点只有两个格邻，两个方向可以走。起点 ID 是 `u32::MAX`，别把四角中的最大普通下标指认为它。这是一段假设已知四角图，用来读点、边与编号；真实算法插入后的边即使数量相等也可能重排。查询或构造时把内部 ID 对应到索引，再从对应切片查看坐标；维度或距离不同时，距离并非直接按点阵下标差。

从顶点表看，软删除后的普通点不再处于可直接当新节点插入的空位；想要安全重建邻接，应先根据状态设计要提交的修改，再通过已有访问和一致性判断复核。测试并不替调用者把所有索引修补合成一步。如果只是在释放后读取，表已无此节点；若通过从其他节点得到的邻居表，仍能看到原先写下的编号。

在空 `Provider` 上先 `set_element(id, vector)` 得到携带 ID 的访问权，接着才可装入邻接或在已有表上追加。删除某普通有效点转为 Deleted，之后 `all_ids` 仍见它、该节点还保有向量数据；经允许的 `release` 后才从表里消失。随着每一步，图的其他邻接不会全部自动更新：`dump_neighbors` 能显示仍指向旧编号的边。若某测试需要清理邻接，必须明确在相应节点上操作并复核；不要用 `is_consistent` 在一次快照检查通过就假定之后的删除永不使边悬空。这样这个内存提供者时而严格挡住非法读取，时而只提供可被检查的状态，正适合验证算法各别的职责边界。对于只有一维等处等特殊情况，应当直接看索引公式与边界邻表；工具不会给每个规模预设一段最低障碍。

## 关键取舍

小规则格可预测邻居，也可手动加边。代价是不能覆盖高维难例、簇空洞或真实大图的扇出分布。内存提供者严于查数据一致性、又便于测试计数，成本是有锁的表和独立数据段，不应视为性能基准服务。`new_from` 预填图可不跑建图直接测查询，但就少走了建图规则；空提供者加插入则贴近算法，未预先包络路径却必须自己组织全部步骤。需要特定正确结果或观测时挑匹配的实现，不把一种合成几何当成对所有真实输入的保证。

## 边界与常见误解

- **不是规则格只按普通最近邻规则连边。** 它按坐标轴的相邻位置构造；两点距离短或被几何选上，并不自动在图中有一条边。最高邻居数受限，边界更稀疏。
- **不是每个 `Grid` 变体都过 `from_dim`。** 这个函数只匹配 1、3、4，而 `Two` 有自身的 `data_as`、`neighbors` 实现。判断是否存在某种维度应看入口限制和枚举实际分支，不能只看名字里的二。
- **不是 `delete` 后向量已从内存消失。** 它把变体转成 Deleted 而保留 Vec；访问和诊断性质仍不同，release 才移除节点。是否搜到或还写其它图节点是算法层行为，不由这个存储实现自行全改。
- **不是 `Provider::grid` 或 `new_from` 跑完建图算法才有数据。** 前者直接把格点与邻接配置装好，后者也可预配搜索用图；空 provider 加 set/insert 是另一条测试路径。计数为零不证明这个对象空，因为不更新所有计数器。
- **不是 `is_consistent` 能代表所有图性质或接口并发保证。** 它检查存在的边目标，可无反向边、非最优邻接或已删点；提供者允许一些并发但明确不优化，不能把一次快照或单个计数当全程序一致状态。

源码在 `Provider::is_consistent` 查图邻接和存在性，但并不意味着从所有修改入口自动重写其它顶点的边或恢复旧状态。把删除、释放、追加和读取拆成独立调用，便于一个测试提出单条契约。想同时验证图整体是否真实一致时，应在相应修改之后显式检查；若只是拿工具模拟搜索准备，则应当选手造的合法完整图，而非随便给普通点加边。

源码在 `Provider::is_consistent` 查图邻接和存在性，但并不意味着从所有修改入口自动重写其它顶点的边或恢复旧状态。把删除、释放、追加和读取拆成独立调用，便于一个测试提出单条契约。想同时验证图整体是否真实一致时，应在相应修改之后显式检查；若只是拿工具模拟搜索准备，则应当选手造的合法完整图，而非随便给普通点加边。

## 源码落点

| 位置 | 符号 | 要点 |
|---|---|---|
| `diskann/src/graph/test/synthetic.rs` | `Grid`、`data_as`、`neighbors` | 固定维数的点阵、索引和边界邻接 |
| `diskann/src/graph/test/provider.rs` | `Config`、`Provider::grid`、`new_from` | 起点、度约束与预配图 |
| `diskann/src/graph/test/provider.rs` | `Vector`、`Delete`、`SetElement`、`is_consistent` | 标记删除、释放及可写前要求 |
| `diskann/src/graph/test/provider.rs` | `Metrics`、`ContextMetrics`、`dump_neighbors` | 读取、边追加及快照观测 |

## 参考

- [DiskANN 源码](https://github.com/microsoft/DiskANN)：`diskann/src/graph/test` 的合成几何和测试提供者。
- [Rust `DashMap` 使用文档](https://docs.rs/dashmap/latest/dashmap/)：内部并发映射库的背景；本页描述仍以 DiskANN 的包装和检查为准。

## 与主核 / AI 的关系

可以先用小格点与可枚举邻接，监督一个图建库改动出的结果是否符合小数据下的预期，再回到真实难例和近似基准。某次搜索结果良好不等于增删后的图处处有合法邻边。主核做可验证的索引适配时，也可借这种“清规戒律式内存后端”来抓漏改或不匹配的读取调用；但真实缓存、持久化与线程策略要另接。AI 应用的外层嵌入或召回质量不等同于这些内存规则，它们只保证操作自身在给定输入与状态下的行为可被明确断言。









<figure class="wiki-viz" data-viz="diskann-f78-lattice" data-kind="space-scale" data-title="格子的邻边只沿坐标轴：二维角点两边，内部四边；不能把对角线算作同阶邻居"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f78-lattice.html" title="格子的邻边只沿坐标轴：二维角点两边，内部四边；不能把对角线算作同阶邻居" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

<figure class="wiki-viz" data-viz="diskann-f78-node-states" data-kind="state-diff" data-title="内存节点的有效、已删、已释放：删除标记保留向量，release 才从表中移除"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f78-node-states.html" title="内存节点的有效、已删、已释放：删除标记保留向量，release 才从表中移除" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

<figure class="wiki-viz" data-viz="diskann-f78-store-outline" data-kind="struct-layout" data-title="配置、可变节点表、图邻边和测试计数器在同一提供者里，访问方法决定谁可改"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f78-store-outline.html" title="配置、可变节点表、图邻边和测试计数器在同一提供者里，访问方法决定谁可改" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>