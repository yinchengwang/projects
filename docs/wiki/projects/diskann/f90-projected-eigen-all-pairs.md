---
project: diskann
feature: projected-eigen-all-pairs
title: "ProjectedEigen：每个子向量配对都贡献一项负平方内积"
page_type: feature
schema_version: 2
refs:
  - path: diskann-quantization/src/multi_vector/distance/projected_eigen.rs
    symbols: [ProjectedEigen]
  - path: diskann-quantization/src/multi_vector/distance/fallback.rs
    symbols: [QueryMatRef, FallbackKernel, projected_eigen_kernel, evaluate, naive_projected_eigen_single, matches_naive_implementation, projected_eigen_with_zero_docs_returns_zero]
  - path: diskann-quantization/src/multi_vector/distance/mod.rs
    symbols: [ProjectedEigen, QueryMatRef, MaxSim, Chamfer]
  - path: diskann-vector/src/distance/implementations.rs
    symbols: [InnerProduct, PostOp]
---
## 先讲个场景

比较多向量查询和文档时，查询的两行子向量与文档的三行子向量可以形成六对。最大值匹配只留下各查询行最强的伙伴；`ProjectedEigen`则对六对各求一次内积，将其平方取负后相加。配对不变时，内积平方和越大，返回的距离越小，上层按较小值优先。两行查询经外层求和，每行又汇总它与三行文档的交互。返回的是一个数，不是六个平铺的点积。不同查询行的交互分别归入各自的总和；不能将它们的部分内积混为同一项。每个查询行的局部和由它和每个文档子向量的贡献组成；外层再把这些局部和相加。源码的距离调用一次返回这个总标量，内积项不保留为返回数组。

<figure class="wiki-viz" data-viz="diskann-f90-eigen-all-pairs" data-kind="matrix-grid" data-title="两路查询、三路文档：六个点积全部贡献，再按两层求和成一个负距离"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f90-eigen-all-pairs.html" title="两路查询、三路文档：六个点积全部贡献，再按两层求和成一个负距离" loading="lazy" width="100%" style="min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

[`ProjectedEigen`](<D:/opensource-repos/vector/diskann/diskann-quantization/src/multi_vector/distance/projected_eigen.rs>)是零字段的距离类型。`ProjectedEigen::evaluate`接收查询与文档的矩阵视图，返回`ΣᵢΣⱼ −IP(qᵢ,dⱼ)²`的f32。`FallbackKernel::projected_eigen_kernel`遍历查询和文档的行，求和每对的贡献；具体的`InnerProduct`负责取一对子向量的内积。

## 机制是什么

`QueryMatRef`是查询侧的矩阵视图，`MatRef`是文档侧，调用类型可把两边区分开。此区分不改变两个子向量内积的数学性质。矩阵每行放一个子向量，行内是各个分量。两侧可以有不同数量的行，参与同一对的向量必须具有相同的分量数。一次计算中的查询行和文档行分别计数，每一对只算一次，不因交换内积的操作数又加一份贡献，也不把分别属于两篇文档的行混作同一对。

公式中的`IP`是内积结果；平方使它不受该值正负号影响，而前面的负号使总分只包含非正项。这里的实现值得逐项核对：内积取负、平方、再取负和求和都实际发生，不能把开启距离计算的操作理解成另一个训练或变换步骤。

任选一个查询子向量，比较两个文档子向量与它算出的内积平方：值较大的配对，对距离的负贡献也更大。旁边其他查询行的配对不在这个比较的局部循环里。把查询子向量放大两倍，它与各文档子向量配对的内积也放大两倍，相应的平方贡献是原来的四倍，其他查询或文档配对的交互不变。此函数返回整个视图之间的一个分数；它不决定其他查询之间的关系，更不把有投影名字的这一标量变成对模型的完整评价。

<figure class="wiki-viz" data-viz="diskann-f90-eigen-sum-order" data-kind="flow-chart" data-title="ProjectedEigen的双环与负号：每对直接计算贡献，外层总和保留所有查询行"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f90-eigen-sum-order.html" title="ProjectedEigen的双环与负号：每对直接计算贡献，外层总和保留所有查询行" loading="lazy" width="100%" style="min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

输入是已有矩阵视图；行访问按形状读取每片子向量，无需先合成另一份矩阵。如果数据已经按行编为子向量，直接按这个布局构造视图；原数组的行号、列值不由距离再改。

`pub struct ProjectedEigen;`是一个零字段的距离类型。它不保存分数、可写缓冲或查询状态，复制这个类型也不复制任何输入矩阵。类型名指示一种距离，不使它成为索引对象。对`PureDistanceFunction::evaluate`传入矩阵视图，调用计算后得到f32。这里的输出与`MaxSim`持有`&mut [f32]`的用法不同：调用者不必先准备一块要被这项计算填充的分数数组。返回时没有可读取的分数缓冲；回调中的局部和是另一条观察路径。若需写入其它结构，由回调消费。

矩阵视图知道每行多宽以及有多少行，行迭代据此取得各片元素。一次算完的输出是标量，没有逐行写回的槽位供后续配对更新。它能借用原始元素，读取并不替它学习或确认这组数值的语义。返回一个f32，与输入矩阵是两个不同对象；矩阵也不保存这次计算得到的距离。

`QueryMatRef`是一个单字段元组，内部是`MatRef`，`Deref`使读查询形状和行的调用方式与读矩阵一致。视图具有形状及对原始元素切片的借用，标准布局中每一行都能取出一片连续的分量。它不搬运或改写这批数，不是另一份向量表。包装只负责区别两组参数，配对仍要有共同维数，输入类型也要满足内积约束；它不检查每个分量是否已被归一化。实际数值由调用者的数据决定，零字段类型不另存参数。

`projected_eigen_kernel`在通用实现中也会遍历行；类型`T`需可复制，且`InnerProduct`能够接受该类型的两个标准向量切片。内核签名接收一个`F: FnMut(usize, f32)`；循环中变量的`sum`是当前查询行对全部文档的累加值，调用是`f(i, sum)`，`i`是查询行下标。每次调用已经完成这一行，不是给单篇文档回调得分。内层的`sum`以及`evaluate`外层闭包的`sum`均为f32；前者是每个查询行的内层和，后者成为最终距离。

## 怎么实现的

### 1. 查询和文档按各自的行数遍历

`query.rows()`枚举查询的子向量，`doc.rows()`枚举文档的子向量，两层循环之间没有要求两行数相等。每次完整取出一行再进入内层，和下一组配对共享同一块原始存储。查询与文档的视图分开，并且`projected_eigen_kernel`中每次调用`InnerProduct::evaluate`用的是当前查询与当前文档两片切片。`ProjectedEigen`的距离入口直接调用这一通用实现，返回结果而不依赖`MaxSim`的分数缓冲做法。

### 2. 负点积在本层内积求值后取平方

`diskann-vector`的`InnerProduct`得到低层的数学点积，经`SimilarityScore<f32>`后处理取相反数，也可提供原始数学值。本页核对的投影通用内核选用普通的f32输出，故`ip`是负点积。源码在`let ip = InnerProduct::evaluate(q_vec, d_vec);`之后明确累加`-(ip * ip)`。`ip`若误当成普通点积，公式中`IP`和`ip`的符号就会对不上。这里实际使用的返回语义是负点积；即使额外乘过负号，平方仍给出非负项，外层的负号再把它变回负贡献。

### 3. 内层是这一查询对文档逐行累加，外层再加查询

只有当前查询行的一个局部累计量在更新。每与一个文档子向量配对，就将那一对的负平方内积加到该值；该值以零开始，所以即使一组查询只与一行文档交互为零，也会得到零贡献。当前查询遍及所有文档后，才调用回调。`evaluate`的外层闭包再将各查询行的局部和相加，函数返回这个总标量，没有一个和返回值并排的逐行分数数组。这里不先做行内最小、文档内最大或阈值剪枝；完整求和不会被某个好匹配替代。

### 4. 逼近相同数学式，也要看清舍入

每对的内积、平方与取负都在f32中求值；内层和及外层总和继续以f32相加。`naive_projected_eigen_single`用逐文档数学点积、`−(ip*ip)`、求和写出独立的手算式；测试把它的各行之和与`ProjectedEigen::evaluate`对比。这能检查配对范围、负号和归约结构。数学值逐对手算可以用来对照行内和及外层合计；单个f32贡献小到与已有总和相加不再改变数值时，运算仍执行过。通用内核度量的定义不能靠手算样例扩写成所有数值精度或硬件的逐位一致承诺。

### 5. 函数返回一个距离，回调能读到局部和

固定查询行后，所得局部和只属于这一行；外层加完后才成为最终标量。先用一行与三个文档子向量的交互看局部和：假设一行与文档三个子向量的数学点积为二、负三、零，对应负点积为负二、三、零，贡献为负四、负九、零，这个局部和为负十三。另一个查询行的点积为一、一，则贡献负一、负一，局部和负二；最终外层的总分还须计入这两个值。总分返还后无法反推出每个内积，但`projected_eigen_kernel`可把局部和交给回调。调用者若取用回调，得到的是已经聚合完该查询所有文档的数，不是逐文档得分；若直接用距离的`evaluate`，只得到最终f32。

### 6. 提前返回的是空文档，而不是零内积

非空的矩阵检查共同维数，再以两个行迭代执行共同的配对过程；空矩阵另按该分支处理。

内核先检查`doc.num_vectors()==0`，文档没有行时直接返回，外层闭包未收到任何局部和。`sum`初值为`0.0f32`，所以距离函数的返回值为零。源码测试`projected_eigen_with_zero_docs_returns_zero`覆盖的是文档空的情形，并不代表空查询被同样的分支覆盖：查询无行时，遍历本身就没有需要回调的项，和也为零。空文档的零来自没有贡献，不是给出了一个最近邻候选。是否允许零候选、是否从别处补结果由上层确定；`MaxSim`或`Chamfer`的其他空输入约定不能直接套用。

## 一次操作里数据怎么变

手算时分别写出同一组查询与文档的所有对数值：先列四对交互，归入各自查询行，最后合计两行。以上四对点积都参与各自的查询行，再由外层把两行的局部和合计。

为便于核对，以下用两行查询与两行文档，逐对算出它们如何归入同一总分。

取查询两行：第一行是一、零，第二行是零、一。文档第一行是三、一，第二行为负二、四。两片矩阵的每一行各有贡献，不能只取其中一行代作总分。四对数学点积分别为三、负二、二、四，平方取负后贡献为负九、负四、负四、负十六。第一查询的局部和是负九加负四，得负十三；第二查询是负四加负十六，得负二十，返回总分负三十三。若只看每查询行的最佳匹配，留下的是三、负二、二、四中的三和四，对应负三和负四，和为负七。这是两种归约的定义不同，不是计算下一条更优文档的选择题。

四对结果按数学定义计算，用来核对手算的行内和与两层合计；实际通用实现每次内积值在f32里给出，再按式聚成总分。

为看贡献在哪里改变，若把文档第一行的两个分量都乘二，使它成为六、二，那么与两个查询行的内积从三、二变成六、四，相关贡献从负九、负四变为负三十六、负十六；第二文档行的两个贡献随后仍被计入。当文档根本没有行，内核直接返回，外层返回零；如果文档有一行与某个查询子向量正交，该对贡献零；其余子向量配对并不因此取消。

<figure class="wiki-viz" data-viz="diskann-f90-eigen-empty-and-sign" data-kind="state-diff" data-title="用同一组查询与文档手算：逐行选择和逐对平方是两组不同总分，零文档另算空和"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f90-eigen-empty-and-sign.html" title="用同一组查询与文档手算：逐行选择和逐对平方是两组不同总分，零文档另算空和" loading="lazy" width="100%" style="min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 关键取舍

它不做行内最优删减，全部查询–文档配对都展开，更多平方项进入总分；代价是各对都算内积。矩阵的公共维数也决定每对要做的工作，所以这不是与查询行数或文档行数无关的常数计算。通用返回值的接口只交付f32，适合把完整距离交给相应调用端；需要逐行读数时就看内核回调。逐个全算能在直接执行时保留计算范围，不能据此推导在产品中比另一种距离或索引快。

## 边界与常见误解

- **逐对累计与行内最优。** 这里不按每行内积最大值筛去其他文档；未获选的配对仍会贡献负平方内积。点积的符号被平方消除，以较小总分优先并不代表较大的正向相似度。增大一组配对的内积平方，会令总分下降；这与余弦范围或坐标差含义不同。
- **空文档的返回值为零。** `projected_eigen_with_zero_docs_returns_zero`令外层得到零，但内核在空文档处提前返回，没有遍历任何一篇文档。空查询也没有刚性的行循环，两个情形都不提供可供排序的文档，上层需按候选集合为空处理。非空文档中某个配对的内积为零，仍会与其余配对一起计算。
- **手算与核读范围。** 已核对公式与手算，未运行测试或实测性能。六个样例的点积和归约路径不能代替所有数值精度或硬件。复杂度与具体元素类型及维数有关。允许哪些元素类型及精度需要由实际内积实现决定。已复算的是示例，不是对该距离在所有模型上的质量评价。

## 源码落点

| 位置 | 符号 | 观察点 |
|---|---|---|
| `diskann-quantization/src/multi_vector/distance/projected_eigen.rs` | `ProjectedEigen` | 类型及成对平方公式 |
| `diskann-quantization/src/multi_vector/distance/fallback.rs` | `QueryMatRef`、`projected_eigen_kernel` | 视图与回调、双循环、空文档返回 |
| `diskann-quantization/src/multi_vector/distance/fallback.rs` | `ProjectedEigen::evaluate` | 外层闭包汇总每查询的局部和 |
| `diskann-vector/src/distance/implementations.rs` | `InnerProduct`、`PostOp` | 点积的负号在返回层给出 |
| `diskann-quantization/src/multi_vector/distance/fallback.rs` | `naive_projected_eigen_single`、`matches_naive_implementation`、`projected_eigen_with_zero_docs_returns_zero` | 手算式、源码样本和空文档分支 |

## 参考

- [DiskANN 源码](https://github.com/microsoft/DiskANN)：`diskann-quantization/src/multi_vector/distance`里的`ProjectedEigen`、通用内积核和源码测试。本页人工核对了本地实现及手算用例，非对线上版本的实测。
- [DiskANN 内积实现](https://github.com/microsoft/DiskANN/blob/main/diskann-vector/src/distance/implementations.rs)：从题目范围定位数学点积及取反的差别；本页数值按实际核对的代码行推导。

## 与主核 / AI 的关系

多向量模型常把一个文本或图像分成多个嵌入。逐行最好的伙伴只保留少量关系；此处把所有查询–文档块的配对都算入，给出供上层比较的不同总分。接入模型服务前需要确认原任务确实采用负平方内积的求和，不能把这个距离的计算当成索引召回或性能的验证。
