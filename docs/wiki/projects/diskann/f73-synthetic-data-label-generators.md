---
project: diskann
feature: synthetic-data-label-generators
title: "合成数据与标签工具：球面样本只是分布之一，固定种子标签也不等于均匀抽样"
page_type: feature
schema_version: 2
refs:
  - path: diskann-tools/src/bin/generate_synthetic_labels.rs
    symbols: [GenerateSyntheticLabelsArgs, generate_labels]
  - path: diskann-tools/src/utils/generate_synthetic_labels_utils.rs
    symbols: [ZipfDistribution, create_distribution_map, write_distribution, generate_labels]
  - path: diskann-tools/src/utils/random_data_generator.rs
    symbols: [write_random_data, write_random_data_writer, write_random_vector_block]
  - path: diskann-tools/src/bin/random_data_generator.rs
    symbols: [RandomDataGeneratorArgs]
  - path: diskann-utils/src/sampling/random.rs
    symbols: [WithApproximateNorm, generate_random_vector_with_norm_signed, StandardNormal]
  - path: diskann-tools/src/utils/gen_associated_data_from_range.rs
    symbols: [gen_associated_data_from_range, Metadata]
---
## 先讲个场景

大库不方便反复取数时，向 DiskANN 基准输入少量可预期的样本很实用。想测极端稀少的标签，让标签随机且均匀并不能产生预期快照；想测低维球形噪声上的剪枝，又不能用标签生成器直接完成。当前代码提供三种不同工具：为文件写球面随机向量、按三种规则为每个点写标签行、给现有向量生成关联区间数据。它们串联的是离线数据准备，不是在线索引服务。同一次实验可能包含多个文件：每行有多少标签、零是否表示没有选中、整数如何编号和标签怎样与向量对齐，都会进入随后的筛选或关联扫描。因此先读生成器实际写出的内容，别仅由参数名称猜出数据形状。本页核对它们的具体分布、编号和覆盖限制，也特别确认“合成”不只意味着簇状几何。


## 一句话职责

`diskann-tools` 的随机向量写器产生用固定种子采样的近似固定范数向量；`generate_labels` 写每点一行、行内逗号分隔的标签；`gen_associated_data_from_range` 把连续整数装进有元数据的二进制。它们没有共用一个通用可控分布引擎。

## 机制是什么

`WithApproximateNorm for f32` 从标准正态分布取每个维度，按向量的当前范数缩放到给定的半径，并输出 `f32`。标准正态方向在高维空间天然近似均匀分布于球面，这个性质是几何样本来源，不是从随机球壳上独立均匀抽坐标。随机写器为不同的块调用 `write_random_vector_block`；该函数每次用固定种子 `create_rnd_from_seed(0)` 新建随机源，因此不只固定住整个文件的首段，下一块的初始生成器也重置。复现不仅看文件名，还看数据类型、维数、点数和半径。给定完全相同的版本、随机样本和后端，种子可重复出相同采样序列；本页不将跨库版本或 CPU 的每一位等价当作承诺。

**向量输出先做数值转换。** 浮点逐项写小端 f32，十六位把 f32 折成 `half::Half` 后再写两字节。有符号八位直接对生成值 `round() as i8`，无符号八位则显式 `item + 128.0` 后取整转 `u8`，用于把生成值映射到以 128 为中心的范围。最后这些转换是数据类型适配；缩小后才检验所有结果是否全零，并可能在已写完文件时返回错误。入口对无符号和有符号字节还检查半径不可超过 127 且不能非正，但高半径、低维度的浮点亦可出现全零检测的其他边界。

**标签有独立的三分支。** `generate_labels` 按 `distribution_type` 的字符串匹配 `zipf`、`random`、`one_per_point`，随机源为固定种子 42。`zipf` 与 `random` 都会在无标签的行写单独的零作占位；`one_per_point` 的标记是 `rng.random_range(0..num_labels)`，该区间包含零且不含 num_labels，因此它不是给每个点保证一个非零标签或使用全部编号。源码中 `ZipfDistribution` 的实际写法是逐个标签按概率选，并从可写预算里扣减，而不是先按总权重抽样一个离散类别。标签工具先按路径打开写入器，不认识的分布串走完三个分支后仍记录日志，未返回 unsupported 错误，这一行为需要谨慎核对。


## 数据结构长什么样

向量文件使用 `Metadata::new(number_of_vectors, number_of_dimensions)`，后有逐点定宽的样本记录。这个内部缓冲写器以 `block_size = 131072` 分块，按 `u64::div_ceil` 算块数，当前块长度是剩余点数和块大小较小者。`write_method` 是类型闭包，将内存中的 `Vec<f32>` 转成目标类型写出，在每次结果上累记是否见到非零有限值。随机源按函数拥有者创建，内部没有给外部调用者传种子或簇中心的参数。

`ZipfDistribution` 有三项：`num_labels: u32`、`num_points: usize`、`distribution_factor: f64`；构造函数将因子写为 0.7。它建一个 `HashMap<u32,u32>` 形式的可写预算，主标签频数等于点数乘 0.7 后截断为整数，每个标签 i 的初值为主频数除以 i。这是一个映射中的剩余预算，只有在成功写出标签时才减一项；各点并不只输出一行单个标签。实际标签输出是一串可逗号连接的整数或单独占位的零。行间靠换行划分，最后一行的迭代保护不等价于必需的终止换行。一个预算已经用完或未被选中的标签不会被生成器自动补齐。

**分块计数的类型不能混淆。** `number_of_vectors` 为 `u64`，块计算用它来保范围；内部最后一块的长度不大于固定大小。`write_random_vector_block` 接受的是 `u64` 点数，但循环和 `WithApproximateNorm` 生成的 `Vec<f32>` 由 `usize` 驱动，并把整数映射到指定维数的内存。正常情况下每点贡献一组完整目标类型字节，`f32` 与 `f16` 的宽度不同，整型各自一字节；头里写的是点数与维数，不记录一个额外的逐行偏移表。

**“一个标签”的字段可能是列表。** 标签文本的两个概率分支共享同一行拼接方式，所以读一个输出列时应按逗号拆开；生成器并未因为标签数为一而自动把两个零合并成一个。预算中值为数量的小整数与写出的占位零也非同一含义。若使用以字节和行列数预设的解析器，要确认它能否接受可有多个标签的一行。

`gen_associated_data_from_range` 使用 `Metadata::new(num_ints, int_length)`，且代码中的 `int_length` 为 1；随后每个区间值用 `i.to_le_bytes` 写四个字节。元数据里的值元素宽度和文件中写入整数的宽度是两个约定，要把该路径视为特定关联数据的二进制布局，而不是可任意传入长度字段的构造器。它严格先算个数和校验区间才打开输出，故末端区间全长溢出不会先创建空文件。预定展示用存储器由文件后端或内存测试存储器提供。


## 怎么实现的

### 1. 球面方向不是类别簇

`generate_random_vector_with_norm_signed` 先抽正态坐标，再算平方和平方根，给每个分量乘 `norm / current_norm`。对无符号分支取绝对值，这是把符号去掉，不能保持与原来一样的方向或范数。对于 f32 样本，归一后的理论半径就是传入的 norm；而低精度或量化会产生另外的误差，`f32` 类型测试给出较小容差值，`f16` 与整型测试用更宽容差区分。不能把近似范数的 trait 名当成完全没有范数偏差或事先读取若干点调中心。

### 2. 数据写器处理的是重复采样，不是可指定簇参数

源函数的注释和实现都指向标准半径球面。它没有接受每簇中心、各簇昂 spread、分配比例或标签相关性。高维的半径球壳会造成某种几何难度，但这个工具不能代替人为制造的两个紧簇、孤点、重复点、退化分布或具体相关性。若研究目标要求这些数据，需要使用外部或其它测试辅助程序并记录其具体生成规则，不能仅把半径调大就宣称已经覆盖所有困难。

### 3. 标签预算与概率是两层

`ZipfDistribution::write_distribution` 对 `distribution_map` 的每项构造 Bernoulli，成功概率为 `distribution_factor / label`。一个点可先后输出多个分布标签；若没有任何项成功，才写单个 `0`。如果某标签的剩余预算已到零，采样成功也不会输出它。因为先取 `freq` 再判断是否写入并扣减，潜在的零频标签仍可能采样命中，但不会被写为标签，随后再和其它项合成是否输出零占位。因此不能把这个过程说成严格归一化到总标签出现数量，也不能从名字推断每条非零标签刚好出现理论次数。

### 4. 随机多标签的零不等于每个标签都没选中

`random` 对每个内层标签抽布尔值，非零标签按时追加到同一行，也没有总数严格为 1 的归一约束。一行可能没有成功抽中任何正标签，而输出 `0`。这相当于工具自己的状态约定；放到 band/筛选语义里，调用方必须明确要不要把 `0` 当真实标签、丢失项或未标注。不能因为工具叫“合成标签”便断言它总能填满全部 `num_labels`，也不能从单行存在零推出总体百分之几缺失。

### 5. `one_per_point` 的上界与零值

范围是 `0..num_labels`，不是一个必然 1 到 `num_labels` 的枚举。若想分析正标签的选择率，可以了解该源对零的额外使用，也可以把标签输出作为数据上的一次变换而非最终业务选择集。该分支没有像前两者那样按概率遍历所有可能标签，它每个点仅产生一次抽样。

### 6. 重复记录与稀疏且未完成是两件事

随机向量不一定不重复。写器生成候选、把全零视为一次异常，但不会把每点的结果去重或比较 equals。同一范数也不意味着唯一 ID；外部若用行号等当身份，需要在数据转换时自行保持。对标签若多次运行写到同一路径，代码以 create_for_write 开始，而不是此工具承诺的事务替换；中断留下的文本不能冒充一个完整带标签快照。关联数据按 [start,end] 闭区间枚举，缺项、乱序区间与重复 ID 的关系是由调用的端决定的，不是由本工具生成真实库的事务状态。

### 7. 关联编号工具不是另一个通用标签工具

`gen_associated_data_from_range` 验证 `end < start` 然后错误返回；先算 count，安全使用 `(end - start).checked_add(1)` 阻止 u32::MAX 与 0 导致长度装不下；成立后创建结果文件，写 Metadata，再迭代从 start 到 end 的整数。全范围枚举会推进大量记录，区间容量超界必须报错而不能悄悄截尾。它没有按标签规则写逗号分隔行，也没有启发式选择簇；它给那些要验证乱序编号、某种范围筛选或关联扫描的场景提供确定数据。输出合法性仍需读取端与标头对得上，不能把元数据的宽度当成任意索引的元描述。它还先做枚举边界检查，兼顾了区间相当于整型范围上限时的溢出，以及起点大于终点，这比迭代时自行截断或静默空写更容易验证调用契约。

### 8. 固定种子、吞吐与可复现的边界

示意的三类生成都有随机过程、文件 I/O 或逐点更新，不能把一次的吞吐和点分布对比当作普遍结论。固定种子使输入内容相对简单可控，真实机器仍有调度、CPU 数值路径或库变化。图构建的结果和采样本身也不是同一件事，单独重复数据输入不自动让每次搜索都一致，因为并发顺序会变。实际操作要让实验版本、种子、指向文件的真实参数和过滤器设置一起保存，再分别看结果，不受此页所写的某个默认常量蒙蔽。

## 一次操作里数据怎么变

生成球面向量时，先选目标类型和点参数，写出点数与维数元数据，再按块生成每个样点。每块从固定的随机初态填当前批，计算归一、转化并写入新文件。若因过低或过高量化导致所有生成值皆零，错误已经可能在文件部分落盘之后返回；未经使用前不能只看到一个二进制文件存在就认为它训练正常。固定半径也不是固定唯一向量，方向由多个随机分量共同决定。若要看低容量的量化表现，则应把实际落盘后的低精度向量读回，而不是只对内存内归一结果观察。

生成标签时，先将点标签文件打开，再构造随机源和预算，逐行选标签或占位零，每行末尾通常是换行而非严格协议结尾。若传入不受支持的分布名，不要把只看“Labels written”当作它确实用了某个规则。关联数据则以已确认的闭区间逐条展开为目标字节。随后的使用端要把生成表达与实际查询证据核对，不能单凭工具名称推断数据能证明哪种算法更好。

例如一个作业把标签文件行读成集合，另一个作业保留重复的整数次数，二者对同一行不可重复的零占位可能有不同解释。即使读取器修复了文件格式，也不意味着业务上所有未标记录都适合作为统一过滤值。实验若需要按标签选择性解释结果，应记录的是实际生效的集合，而非只写一个工具分布名或把行数冒充唯一标注数。

也要注意一个具体作业的“无标签”与生成器写出的“零”：标签文件写出的是带零占位的文本约定，读取者是否将它与空属性或者未选中标签等同，是上游输入类和过滤代码的判断。一个整数关联文件则只是可逐项获取的关联值，不自动与被剥离标签组成筛选。合成来源明确并不等于跨工具的语义已自动一致，需要把点的顺序、目标和过滤表达连起来看。

## 关键取舍

每次生成独立的简单随机率和规则使数据制作容易复述，但与真实嵌入数据的相关性、簇形状和标签偏差有明显距离。读取器对额外元数据的检查能避免多种误读，代价是生成器参数都是显式选择，并非统一推理。利用静态种子换较稳定的实验输入，并不把操作系统或索引建图的线程顺序都保证成唯一。

## 边界与常见误解

- **不是调用 `random_data_generator` 就选中了“簇状数据”。** 此处样本集中在近似半径的球面，不按明确簇中心生成。工具目录有其固定采样规则，用户不能把需求中的簇密度设成参数。
- **不是“zipf”就是严格幂律频次的经验分布。** 有预算截断、Bernoulli 选择、零占位与满预算分支；严格解读应按对应实现，并另核对输出。
- **不是零标签总表示完全未标注。** `random` 和 `zipf` 会在没有任何成功标签时写单独的零；`one_per_point` 也会以生成范围含零的方式输出零。应将零当本工具命名的约定按端解析。
- **不是固定种子就等于可无条件复现一切。** 随机生成的条件、库版本、数值类型与处理流程仍构成输入；本题核对的是生成实现，不是对任何缓存或并行图输出的全序承诺。
- **不是“无标签”或“零”都只有一种编码含义。** 标签文本的零占位、某些结果的空邻接表与可空属性由不同层解释；用生成器造文件后应按实际消费端验证，别把空行、数字零和缺少属性字段当作同一种数据。

## 源码落点

| 位置 | 符号 | 观察点 |
|---|---|---|
| `diskann-tools/src/bin/generate_synthetic_labels.rs` | `GenerateSyntheticLabelsArgs` | 点数为零与标签数上限的门 |
| `diskann-tools/src/utils/generate_synthetic_labels_utils.rs` | `ZipfDistribution`、`generate_labels` | 标签分布、预算与写文件 |
| `diskann-tools/src/utils/random_data_generator.rs` | `write_random_data`、`write_random_vector_block` | 球面向量、类型转化与分块 |
| `diskann-utils/src/sampling/random.rs` | `generate_random_vector_with_norm_signed` | 标准正态方向与近似范数 |
| `diskann-tools/src/utils/gen_associated_data_from_range.rs` | `gen_associated_data_from_range` | 闭区间长度和关联数据布局 |

## 参考

- [磁盘向量库工具源码](https://github.com/microsoft/DiskANN/tree/main/diskann-tools)：随机数据与标签生成器入口。
- [DiskANN 工程说明](https://github.com/microsoft/DiskANN)：数据文件、索引的实现背景；本例分布不等于真实业务向量。

## 与主核 / AI 的关系

嵌入向量的生成和标签噪声常常不是独立随机。工具提供的合成标签适合做低成本筛选语义、文件解析或特定边界测试，不能直接当作真实语料上检索质量或公平性的证明。主核需要簇内接近而簇间远的压力样本时，应显式设计几何和标签规则，并记住人工工具的生成路径。取它们作为测试输入的优点是方便对照，缺点是运行环境与数据来自同一已知假设，不能代表所有查询。



<figure class="wiki-viz" data-viz="diskann-f73-generators-layers" data-kind="arch-layers" data-title="两种生成任务落在一张离线数据准备图里，标签和关联编号分路写出"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f73-generators-layers.html" title="两种生成任务落在一张离线数据准备图里，标签和关联编号分路写出" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

<figure class="wiki-viz" data-viz="diskann-f73-sphere-scale" data-kind="space-scale" data-title="单条向量从正态方向归一到球面；随机采样不按预设簇中心生成"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f73-sphere-scale.html" title="单条向量从正态方向归一到球面；随机采样不按预设簇中心生成" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

<figure class="wiki-viz" data-viz="diskann-f73-label-matrix" data-kind="matrix-grid" data-title="标签分布三种写法：同一条命令行，标签数量、零值占位与许可结构不同"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f73-label-matrix.html" title="标签分布三种写法：同一条命令行，标签数量、零值占位与许可结构不同" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>
