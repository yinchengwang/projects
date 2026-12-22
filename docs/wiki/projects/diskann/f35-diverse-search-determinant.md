---
project: diskann
feature: diverse-search-determinant
title: 多样性搜索：行列式去冗余
page_type: feature
schema_version: 2
refs:
  - path: diskann-providers/src/model/graph/provider/determinant_diversity.rs
    symbols: [determinant_diversity, DeterminantDiversityParams, DeterminantDiversityError, greedy_orthogonal_select, distance_to_similarity, dot_product, inv_sqrt_eta, norms_sq, projections]
  - path: diskann-providers/src/model/graph/provider/async_/inmem/full_precision.rs
    symbols: [DeterminantDiversity, post_process, FullPrecisionStore]
  - path: diskann-disk/src/search/search_mode.rs
    symbols: [SearchMode, DiverseGraph, diverse_graph, diverse_graph_filtered, DeterminantDiversityParams]
  - path: diskann-disk/src/search/provider/disk_provider.rs
    symbols: [DiskSearchPostProcessor, DeterminantDiversityAndFilter, post_process, extend_output, candidate_ids]
  - path: diskann/src/graph/search/diverse_search.rs
    symbols: [Diverse, DiverseSearchParams, DiverseNeighborQueue, create_scratch, post_process, AttributeValueProvider]
  - path: diskann/src/neighbor/diverse_priority_queue.rs
    symbols: [DiverseNeighborQueue, Attribute, VectorIdWithAttribute, post_process, local_queue_map, diverse_results_l]
---

# 多样性搜索：行列式去冗余

## 先讲个场景

用户问“附近适合团队聚餐的餐厅”，图搜索按距离交回二十条，十五条其实是同一条美食街上的同类分店。每条单独看都近，合起来却只回答了一个话题。开发者希望结果既近又有差异，于是加上 `SearchMode::diverse_graph(params)`。读源码时容易把它当成“在图上边搜边去重”：其实 `DiverseGraph` 让索引照常做贪心束搜索收满 L 个候选，再由 `DeterminantDiversityAndFilter` 后处理按几何分散程度重排并挑选。同一仓库里另有实验性的 `Diverse`，按属性分组限量，是两条不同的路径。下文用 A、B、C 等符号表示候选向量，数值均为教学示例。

这里有两个对象需要先分清。束搜索阶段只管离查询多近、图怎么走，它不知道多样性参数，也不会因为候选太相似就提前停止或改走别的分支；后处理阶段拿到的是已经算好的候选池，只能在池内挑顺序，不能把池外够好却因束宽不足没被访问的点找回来。所以同一个查询把 L 从 16 提到 64，往往比只调 `power` 更能改变最终结果，只是代价落在图访问上而不是矩阵计算上。下面先看后处理在磁盘路径上的位置，再回到算法核心。

<figure class="wiki-viz" data-viz="diskann-div-pipeline" data-kind="flow-chart" data-title="行列式多样性在磁盘检索中的位置：先按普通束搜索收满 L 池，再重取全精度向量、加权做贪婪正交挑选"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-div-pipeline.html" title="行列式多样性在磁盘检索中的位置：先按普通束搜索收满 L 池，再重取全精度向量、加权做贪婪正交挑选" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

`determinant_diversity` 接收候选矩阵、每条候选到查询的距离、查询向量、上限 k 与 `DeterminantDiversityParams`，返回最多 k 个行下标，顺序是挑选顺序；它在原候选池内做“多样性重排”，并不扩大搜索范围，也不生成新点。

## 机制是什么

算法想把“既相关又分散”写成一个目标：对强度加权后的候选行 x_i，选子集 S 使含岭项的 Gram 矩阵行列式 det(X_S X_Sᵀ + ηI) 尽量大，然后返回行列式最大的那个子集。行列式的体积解释是：正交、长短相近的方向把体积撑大，方向重复的行只增加一个很小的量，因为新增体积取决于新行在上次已选方向正交补上的分量长度。源码注释干脆称它是对行做列主元修正 Gram-Schmidt 的贪婪求解：每一步选剩余残差范数平方最大的行，把其他行沿它做投影并减去，残差平方按勾股式更新，直到选够 k 个。

因此它是重排而不是筛选：输出长度等于进入函数的候选数（磁盘路径传 `usize::MAX` 为 k，再被夹到候选行数），全部候选都会以新顺序出现在输出里，只是近的同质候选被排到后面。调用方想要“前 k 条就是多样性 top-k”，就把输出缓冲容量开成 k。距离没有被丢掉：它先经 `distance_to_similarity` 变成 (0,1] 内的相关度，再以 `power` 次方乘到向量长度上，相关性弱的方向自带更短的长度，在行列式中贡献更小。

<figure class="wiki-viz" data-viz="diskann-div-select" data-kind="step-machine" data-title="贪婪正交挑选的推进：每步选残差范数最大的候选，再把其余候选沿它消元并更新平方范数"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-div-select.html" title="贪婪正交挑选的推进：每步选残差范数最大的候选，再把其余候选沿它消元并更新平方范数" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

`DeterminantDiversityParams` 只有两个私有 `f32` 字段 `power` 与 `eta`，构造时校验 `power` 为有限且大于零、`eta` 为有限且不小于零，否则返回 `InvalidPower` / `InvalidEta`。入口参数 `candidates` 是 row-major 可变矩阵视图，每行是一条候选的全精度向量，列数必须等于查询长度，否则 `QueryDimensionMismatch`；`distances` 与行数不等则 `DistanceCountMismatch`。结构校验在判断空集之前进行，所以空候选配上维度不对照样报错；k 为 0、候选为空或向量维度为 0 时返回空向量。`greedy_orthogonal_select` 内部用 `norms_sq` 保存各行的残差平方范数，`available` 标记尚未被选的候选（被选的置假），`projections` 是每一步复用的投影系数缓冲。候选矩阵本身被原地改写为残差：先整体乘 `alpha_i`，之后每步减掉投影分量，调用方传入的矩阵视图在函数返回时已经被消元过的数值覆盖。空间上只需候选矩阵加 O(n) 向量，没有显式构造 Gram 矩阵。

在这里停下来看一个容易混淆的事实：虽然目标写成候选两两之间的行列式，实现过程中从未把候选之间的点积排成一张表格。每一步只需要当前主元行与其余每一行的点积和逐分量减法，候选之间的相关性通过消元间接地体现在残差范数上。这也解释了为什么源码注释说它等价于列主元的修正 Gram-Schmidt 或对行做 QR，而不是先算特征分解。调用方要读输出时只需理解一件事：返回的是下标，下标背后的向量已被改写，不要拿它再当作原始矩阵使用。正常使用中这个参数是后处理内部新建的矩阵，改写不会被外部看到。

从表结构上看，后处理是薄薄一层：磁盘侧 `DeterminantDiversityAndFilter` 只带过滤策略与 `DeterminantDiversityParams` 两个值类型字段，内存侧 `DeterminantDiversity` 只带参数一份。它们都被放进 `SearchPostProcess` 的调用对象里，由 `index.search_with` 交给搜索器处理，搜索器本身和优先队列都不认识多样性。真正持有数据的是 `post_process` 方法里临时分配的候选 ID 列表、按查询维度构造的行主序矩阵、距离列表与关联数据列表；这些都随一次查询结束而释放，没有跨查询的缓存结构。参数是复制语义的小对象，每次查询可以按需要换一组 `power` 与 `eta`。

<figure class="wiki-viz" data-viz="diskann-div-gram" data-kind="matrix-grid" data-title="加权 Gram 矩阵的直觉：两个候选越相关，det(I + ηG) 越小，满秩时行列式最大"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-div-gram.html" title="加权 Gram 矩阵的直觉：两个候选越相关，det(I + ηG) 越小，满秩时行列式最大" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 怎么实现的

### 一、先校验结构不变量，再处理空输入

`determinant_diversity` 开头先比对 `candidates.ncols()` 与 `query.len()`，再比对 `distances.len()` 与 `candidates.nrows()`，两者不符都直接报错，不进入任何计算；随后 `k = k.min(candidates.nrows())`，k 为零或列数为零时直接返回空向量。把校验放在最前面是为了让错误在任何输入形状下都一致，包括空候选。注释提到零维向量的情形会返回空结果，但实现顺序上零列候选要先满足 `query.len()==0` 才走到空判断。

### 二、把距离范围归一化，并处理退化区间

函数遍历 `distances` 求出最小值与最大值组成 `DistanceRange`，交给 `greedy_orthogonal_select`。`distance_to_similarity` 用 `(max - d) / span + EPSILON` 把距离反序映射到 (0,1]，其中 `span` 至少是 `f32::EPSILON`。距离越小相似度越接近 1，对应 DiskANN “越小越好”的约定；所有距离相等时标准答案仍是有限且相等的分数，不会除零；末尾加的 `EPSILON` 保证再小的相关度也不为零，否则 `power` 次方后权重归零，该行等价于被排除出主元竞争，源码注释明确说这是为了避免偏置。归一化只用这一批候选的距离范围，所以同一候选混在不同候选集里权重会变，这不是一个与候选池无关的绝对评分。

### 三、η 被吸收进每个缩放因子

`eta > 0` 时 `inv_sqrt_eta = 1.0 / eta.sqrt()`，否则为 1.0。它和相似度幂一起构成 `scale = distance_to_similarity(...).powf(power) * inv_sqrt_eta`，原地乘到该行每个分量，再求平方范数存进 `norms_sq`。把 1/√η 乘进行向量后，平方范数与内积都会带 1/η 因子，这和给 Gram 矩阵加 ηI 再比较尺度是同一效果的改写；源码注释也这样表述。eta 同时承担岭正则和数值稳定：精确行列式在候选近似线性相关时容易病态，加岭项后小特征值被托起，排序更稳，但对几乎共线的方向不再严格惩罚到零。

### 四、每一步主元就是当前残差平方范数最大的可用行

主循环每次在 `available[i]` 为真的下标中取 `norms_sq` 最大者，`partial_cmp` 遇到 NaN 按相等处理，于是并列时留下先遇到的下标。选中后把下标压入 `selected` 并置 `available[selected_index] = false`；如果已选满 k 个就立即结束，不再做无用的消元。线性代数上，在已有主元下继续加一行所能带来的行列式增量正比于该行残差范数平方，所以最大残差就是最大体积增量，这就是贪心的依据。

### 五、快照主元、求投影系数、原地减去分量

选中的行如果平方范数不大于零，说明剩余候选都已落在已选主元张成的空间里或只剩零，此时跳过消元避免除以零，下一轮主元可能仍是正规度的零残差行。否则先算 `inv_norm_sq = 1.0 / best_norm_sq`，把主元行整行复制成 `r_star_copy`，因为接下来要对共享底层存储的候选矩阵做可变迭代。第一步遍历所有行，可用的行求 `projections[i] = <r_i, r*> * inv_norm_sq`，已选行清零；第二步对可用行逐分量减去 `projection * star`。两步分离是因为系数要在所有行上算完才能改写矩阵。`dot_product` 直接借用 `diskann_vector` 的 `InnerProduct` 内核，不自己写点积循环。

### 六、平方范数靠勾股式增量更新

消元后每行与主元正交，新平方范数等于旧值减 `projection² * best_norm_sq`，代码用 `.max(0.0)` 夹住浮点漂移产生的负数，不重新做点积。于是每步只多一次点积算投影与一次逐分量减法，更新范数是常数时间。主元的残差范数被选为最大，投影系数的绝对值不超过 1，因此剩余范数单调不增，早期选的越“独”后面越难再超过它。

### 七、复杂度与并行化边界

源码给出总代价 O(n·k·dim)，n 为候选数、k 为请求输出数，内存 O(n·dim)。k 通常远小于 n，所以比显式构造 n×n 相关矩阵做特征分解便宜。代价是它只做贪婪近似而非全局最优子集：行列式的收益还取决于输入向量的范数本身，长向量即便与其他候选有夹角也更容易在主元竞争里胜出，除非相关性权重把它压低。循环是逐个主元的顺序过程，扩容原因是每步范数更新都依赖上一步选取，没有在函数内分片并行。

### 八、磁盘路径：先收满 L 池，再把相关度不过滤的候选留在末尾

`DiskIndexSearcher::search_internal` 遇到 `SearchMode::DiverseGraph { filter, params }` 时，从 `Knn::new(l, beam_width)` 建参数，构造 `DiskSearchPostProcessor::DeterminantDiversity(DeterminantDiversityAndFilter::new(postprocess_config, *params))`，再调 `index.search_with`。后处理的 `post_process` 先按 `PostprocessStrategy` 把候选 ID 收成 `candidate_ids`，为它们加载顶点，逐条取出全精度向量、评估到查询的距离并保存关联数据；候选为空直接返回 0。调用 `determinant_diversity` 时 k 传 `usize::MAX`，即对全部候选排序。`extend_output` 把重排后的下标映射回候选 ID、原距离和关联数据写进输出缓冲，缓冲容量与调用方请求的返回条数一起决定最终实际拿到多少条；这些元数据随候选一起被移动，所以重排不改变每条记录自身的距离值，只改变它在结果里的位置。

### 九、内存路径：复用同一函数，但 k 取候选数

内存全精度提供者的 `DeterminantDiversity` 后处理把候选迭代器收集成列表，分配与查询同宽的 `rowmajor::Owned` 矩阵，逐条从 `FullPrecisionStore` 取出全精度向量拷入，同时记录 ID 与距离。它调用同一 `determinant_diversity`，k 取候选数，把返回的下标映射成 `Neighbor::new(ids[idx], distances[idx])` 交给输出缓冲的 `extend`。代码注释说明读取向量与已有的 `Rerank` 一样接受潜在的并发修改，因此重排基于的是后处理那一刻读到的向量，而不是图搜索时算距离用的那一份，两者若在期间被更新可能不一致。

### 十、实验性的 Diverse：另一个搜索器按属性上限分组

编译器特性 `experimental_diversity_search` 打开后，`diverse_search` 模块导出 `Diverse` 与 `DiverseSearchParams`。它在 `create_scratch` 中用 `DiverseNeighborQueue` 替换普通优先队列：全局队列存 `VectorIdWithAttribute`，同时按属性值维护 `HashMap` 映射的局部队列，每个局部队列容量为 `diverse_results_l = diverse_results_k * l_value / total_k_value`；插入时若局部队列满，只有更近的候选能挤掉该属性的最差者并同步删除全局队列里的对应项。搜索结束后 `post_process` 扫描每个局部队列，把排序位置在 `diverse_results_k` 之后的 ID 收进集合，再让全局队列按集合保留，实现“每组最多若干条”。它和行列式路径没有共享代码：前者减的是属性计数，后者减的才是向量方向上的冗余，也不存在 `power`、`eta` 参数。

## 一次操作里数据怎么变

取一个二维教学例子。查询方向为原点朝向，候选 A=(1,0)、B=(1.02,0.05)、C=(-0.5,0.85)，三条到查询的相似度都在 0 到 1 之间，设归一化后相关度分别为 0.95、0.9、0.7，`power=1`，`eta=0`。初始缩放行 A'≈(0.95,0)、B'≈(0.918,0.045)、C'≈(-0.35,0.595)，`norms_sq` 约为 0.9025、0.8446、0.4765。

第一步选平方范数最大的 A，`available[A]` 置假，`r_star_copy=A'`。对 B 求投影系数 (0.918*0.95+0.045*0)/0.9025≈0.966，B 残差变为约 (0.0002,0.045)，平方范数按勾股式更新约为 0.8446-0.933*0.9025≈0.0026；对 C 投影约 -0.368，C 残差约 (-0.0003,0.595)，平方范数约 0.3544。结果：与 A 几乎同向的 B 范数骤降，与 A 近正交的 C 几乎未损失。

第二步在剩余候选中选范数最大的 C，C 被消元，A 已选不更新，B 的投影近乎为零，范数基本不变不受影响。第三步只剩 B 可选，`selected` 为 [A,C,B]。磁盘路径按此顺序输出：最相关且最有新意的 A 在前，几乎重复的 B 排到末尾；若输出缓冲只要两条，用户就得到 A 与 C。

若再把 `power` 从 1 提到 2，B 的缩放相关度变成 0.81，C 变成 0.49，B 平方范数约 0.657，C 约 0.233；第一步仍选 B 还是 A 取决于范数大小，但 B 与 A 之间的夹角不变，所以第二步若 A 或 B 先入选，另一方仍被压到很小。权重只改变各候选初始长度，不改变候选之间的夹角；想让某些很相关但离主体较远的候选被选中，提高权重是有效手段，想压低高度相关但距离很远的候选则提高 `eta` 或调整权重，两者作用点不同。

还要注意这个例子里距离与相关度的对应是单调的：A 最近、B 次之、C 最远，归一化后差距很大，所以 C 唯有靠方向互补才能进入靠前位置。在鲁棒相关度不同的数据上，夹角小的候选只要相关度差得足够多，仍可能压过夹角大的候选先入选，这正是 `power` 调节的权衡，而不是一条“无论权重多大都强制铺开方向”的规则。

<figure class="wiki-viz" data-viz="diskann-div-tradeoff" data-kind="curve-plot" data-title="示意图：power 提高时，一个被加权拉近的候选更可能先入选，平均相关性随之下降"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-div-tradeoff.html" title="示意图：power 提高时，一个被加权拉近的候选更可能先入选，平均相关性随之下降" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 关键取舍

多样性换来了结果覆盖面，代价是重排本身要取全精度向量：磁盘路径对每条候选额外加载顶点、拷出浮点向量、重算距离，只为了拿到用于缩放的 `distances` 与权重。它不负责召回候选池外的相似点，L 决定多样性重排能看到哪些点，想要更丰富的候选要先增大束宽或 L。贪婪 QR 不保证全局最大行列式，但每步一次点积加一次向量减，n、k、dim 都可以在线上估算。相关度过弱的候选权重按相关度幂衰减，在结果尾部仍会保留，只是排序靠后；如果业务只要真正不同的结果，应当在选出前 k 条后按候选间距离阈值截断，而库没有内置这条阈值。

## 边界与常见误解

- **不是乘以打分减去相似度。** 行列式多样性是几何目标，行列式的含义是候选行张成的体积；它不计算查询与候选之间的 MMR 式逐对惩罚，也不存在可调的 MMR λ。源码中也不出现 MMR 或 pairwise penalty 之类的选项。
- **输出长度不缩水，只是顺序变化。** 磁盘与内存两个调用点都传出了全部候选，`determinant_diversity` 的返回值条数等于传入候选数。传入 `usize::MAX` 时得到的“前 k 个不同”来自于输出缓冲容量在 `extend_output` 中截断；它本身并不会丢弃候选。函数的返回值条数等于传入候选数，磁盘路径把 `usize::MAX` 当上限。
- **候选顺序就是挑选顺序，不是按距离重新排序。** 返回的下标按主元选择顺序排列；每条记录携带的距离仍是从原候选拷来的到查询距离。因此输出序列的距离不再单调，下游如果假定按距离递增会被破坏。
- **特征门控与两种多样性不是同一件事。** `Diverse`、`DiverseSearchParams`、`DiverseNeighborQueue` 都在 `experimental_diversity_search` 特性后；`SearchMode::DiverseGraph` 与 `determinant_diversity` 是稳定路径上的实现，缓存了 `DeterminantDiversityParams`。不要把属性分组的 `diverse_results_k` 当成支持条数或精度参数。
- **复杂度和精度都受实现细节影响。** 它返回的是近似最优子集，不是数学上行列式最大的集合；它要求全部候选在同一精度空间，内存路径在并发修改下读取到的向量可能与搜距时不同；零候选、零维返回空向量，维度或距离条数不符必定报错，这两类应分开对待。
- **参数含义的易混点。** `power` 必须大于 0，值越大越强调相关性；`eta` 大于 0 时起岭正则作用，会增加数值稳定但对近正交方向的选择更保守；`eta=0` 走精确行列式分支。`DiverseGraph` 的 `filter` 是硬过滤，在重排之前剔除不匹配的候选，重排只在剩下的候选里做。

## 源码落点

- [determinant_diversity 入口与结构校验](https://github.com/microsoft/DiskANN/blob/main/diskann-providers/src/model/graph/provider/determinant_diversity.rs#L189-L248)：`DistanceRange`、`inv_sqrt_eta` 与转调。
- [greedy_orthogonal_select 主循环](https://github.com/microsoft/DiskANN/blob/main/diskann-providers/src/model/graph/provider/determinant_diversity.rs#L328-L434)：缩放、选主元、投影、消元与 `norms_sq` 更新。
- [distance_to_similarity](https://github.com/microsoft/DiskANN/blob/main/diskann-providers/src/model/graph/provider/determinant_diversity.rs#L436-L460)：相关度归一化。
- [磁盘后处理调用行列式](https://github.com/microsoft/DiskANN/blob/main/diskann-disk/src/search/provider/disk_provider.rs#L520-L584)、[SearchMode::diverse_graph](https://github.com/microsoft/DiskANN/blob/main/diskann-disk/src/search/search_mode.rs#L121-L141)、[Diverse 属性队列](https://github.com/microsoft/DiskANN/blob/main/diskann/src/neighbor/diverse_priority_queue.rs#L83-L139)。

## 参考

- [DeterminantDiversity 内存后处理](https://github.com/microsoft/DiskANN/blob/main/diskann-providers/src/model/graph/provider/async_/inmem/full_precision.rs#L410-L471)：候选收集与写回。
- [Diverse 搜索器](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/search/diverse_search.rs#L1-L233)：实验特性与 `DiverseNeighborQueue` 的构建。
- [Determinant-Diversity 的背景说明](https://github.com/microsoft/DiskANN/blob/main/diskann-providers/src/model/graph/provider/determinant_diversity.rs#L1-L55)：动机与参数说明。

## 与主核 / AI 的关系

对 RAG 与推荐流而言，多样性搜索可以让检索到的证据或候选商品不再重复同一来源；开发者宁可读几条互相补充的材料。它适用于“已经找得够近，但需要再摊开”的阶段，因此常与较大的 L 一起使用。由于输出顺序不再按距离单调，组装上下文的代码应把相关度单独展示而非以前缀顺序当作相关度降序。重排需要从磁盘重新取全精度向量，这一额外读取应计入预算。
