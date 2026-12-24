---
project: diskann
feature: vector-data-iterator-batches
title: "向量数据迭代器：按块读定长记录，用 seek 控制随位置，不用整库读进内存"
page_type: feature
schema_version: 2
refs:
  - path: diskann-providers/src/utils/vector_data_iterator.rs
    symbols: [VectorDataIterator, next, next_n, skip_elements, nth, SkipElementsError]
  - path: diskann-providers/src/storage/storage_provider.rs
    symbols: [StorageReadProvider]
  - path: diskann-utils/src/io.rs
    symbols: [Metadata, read_bin, write_bin, ReadBinError]
  - path: diskann-tools/src/utils/ground_truth.rs
    symbols: [compute_ground_truth_from_data]
---
## 先讲个场景

离线生成真实近邻时，要把大文件逐批放进一个距离扫描循环；有时只要跳过最前的若干点，或者取中途一段用于诊断。把这整份数据转成一个二维数组会占很多内存，而让调用者自己每次从头打开、计算偏移，容易忘记向量与关联数据要同步推进。`VectorDataIterator` 把数据流包装成 Rust 迭代器：每次给一个向量和一个附件值，`next_n` 给一小批，`nth` 先通过定位跳掉前面的记录。它省的是调用方反复做偏移的手工成本，不等于把随机读藏进了每个 `next`。也要分清两层：迭代器能提供当前记录和后续记录，固定行字节算出跳过距离，不意味着从磁盘上任意挑一个业务编号而无需保持两个读取器同步。若上游已经选了某些样本，需要自己保留索引或让另一层处理，而不应把顺序步进误认成语义查找。


## 一句话职责

`VectorDataIterator` 打开一个文件及可选附件流，消费一个固定宽度的向量记录，返回去除了头部的 `.fbin` 元素和可选关联值；每次取少量、批量收集及跳过位置由迭代器控制。

## 机制是什么

`Metadata` 是头部的 `npoints: u32` 和 `ndims: u32`。固定宽度文件把这两个小端字段接着铺满 `npoints × ndims` 个目标 `T`。因此给定字数和元素类型，第 i 点与后的偏移已经确定；向量文件的头不是每行另带一个变长长度清单。`VectorDataIterator::new` 使用 `StorageReadProvider::open_reader` 打开向量流，再由 `Metadata::read` 读取前八字节，保存点数、维数与当前位置。

**附件可以没有，但有就要核对数量。** 构造器另读附件流的头部，若附件头点数与向量头点数不相等，返回 `std::io::ErrorKind::InvalidData`。附件读头的第二字段在本迭代器中作为数据长度使用；读取时用这个长度和目标附件类型的元素大小分配记录字节，再用 `bincode` 解释为 `A`。没有附件时，`next` 用 `A::default()` 填值。这个默认值是按类型决定的，并不一定会等于零值，也不能把不传附件与附件格式测试上的数据当作同一读取路径。

**顺序读的主体是由上到下消费。** `next` 先 `current_index += 1`，超过文件头点数就返回空；在范围内，以 `dimension` 个元素做 `read_exact_into`，得到框定切片。附件存在时再读对应长度的记录并反序列化。结果是一对 `(Box<[T]>, A)`；每条返回的向量自己有存储，前一条不因下一次迭代而被覆盖。`next_n(n)` 重复调用这个逐项路径，直到 n 条或者已经到末尾，返回空结果时为 `None`。


## 数据结构长什么样

迭代器所有权是两个独立读取器：`vector_reader` 与 `associated_data_reader: Option<...>`，无数值时仍可与 `A` 类型约定。`dimension` 与 `associated_data_length` 对应每项需要读多少个向量元素、附件字节单元；`num_points` 来自向量头，`current_index` 是下一个待返回位置之前先加一的游标。`T` 与 `A` 交给 phantom 类型标记，不是另一个运行时保存的数组。

**固定向量和变长真值不是同一种文件。** `diskann-utils` 的 `read_bin` 先读头，再检查最终分配字节数与可用数据长度；行主序元素字节连续外包为 `rowmajor::Owned<T>`，可在分配失败前先发现尺寸过大或不足。`read_staggered_bin` 的格式则另有每行长度表，并与 `VectorDataIterator` 的这份固定宽度头读取协议分开。不能把真值邻接项的列表编码套到向量流上，也不能从同一个 class 的泛型 `T` 之外推断维数。

**读流的接口有限且位置敏感。** `StorageReadProvider` 提供可定位的读取器；硬盘流和内存 `Cursor` 可以作为相同契约的实现。读取器在向量头后暂停，关联数据读取器也读完了自己的头。每次 `next` 都按当前游标消费；实际记录数量由头部和位置运算支持，它不通过读整个文件到 EOF 来数条数。计数为零时第一次 `next` 就可能直接到头部结尾，不会拿残余文件字节伪装记录。

**当数据变化时还得换游标。** `nth(n)` 调用 `skip_elements(n)`，先按文件头限定的剩余量检查是否要跳过多于存在的点数；适量时对向量读取器按 `n × dimension × size_of::<T>()` 推进，若附件存在则按 `n × associated_data_length × size_of::<A>()` 推进，随后以 `next()` 取当前项。这里使用标准位置移动，不是调度其他线程或创建索引；如果跳过之后立刻再迭代，尚未取出的号码继续往后走。只看到“我可以随机定位”不能代替对状态变化的理解。

**一份显式的附件布局例。** 源码的内存储测试把点数写为 `2_i32`、附件长度写为 `1_i32`，随后是 `10_u32` 与 `20_u32` 两个四字节值。读头只关心这些值占四字节，格式不判断它们的原类型名。实际选取的 `A` 和长度决定后读的字节片，与第一个头项的宽度无关。真正生产文件不可凭空抄测试中“长度 1 就是只有一个 u32”的猜测；固定宽度附件与真实逻辑关联值的长度说明由文件约定确定。当 `A` 自身是包含变体的结构时，固定切片反序列化与长度移动尤其要按实际类型检查。


## 怎么实现的

### 1. 为什么先读小头，而不是先全载入

构造器只读向量头和可选附件头并立即检查点数一致。`dimension` 的合法性、后续文件到底有多少字节，在逐点读取时由底层 `read_exact_into` 面对。逐批使用以后，内存里主要是一批向量，另加底层读取器可能持有的缓冲；这些不自动增长为整个文件大小。反之，头部宽度不变不意味着每个业务类型都要把原文件一次性解成 `rowmat::Owned`，这个迭代器的用途正是配合流读和流处理。

### 2. `next_n` 的“不足一批”有明确返回方式

每次循环先尝试 `next()`，拿到后放进预先按 n 定容的结果，迭代返回空就 `break`。如果已经累积任何项，无论是满 n 还是不足，都会返回部分批；已经空时才返回 None。因此循环用 `while let Some(batch)` 消费到 None 时，最后不足 n 的批也可以先被处理。顺带说，这是它作为 Rust 迭代器的约定；这与前页批量扫描中依靠读取器 `Chunks` 返回的新批次范围不同，二者都在分块但控制字句不在同一层。

### 3. 跳过的不是申请一块保留内存的游标

`skip_elements` 先检查 `n` 与剩余点数。超出剩余时把 `current_index` 置到 `num_points` 并返回 `TooManyElements`，`nth` 将其转为 None；这是为了符合迭代器的末端约定。若内部位置移动报错，`nth` 同样返回 None。调用者若只是通过 `nth` 取记录，想要区分跳过太多或读失败就需要另外检查真实文件与位置，不能仅以不存在项断定数据为空。对于 n 为零，移动函数直接成功，`nth(0)` 就是读取当前位置的 `next`，并非额外跳过一项。

### 4. `next_n` 逐项分配，批集合不保证复用

源码的逐点结果把向量装进独立的 `Box<[T]>`，批结果又装入 `Vec`。因此批量取得 n 条会留下 n 个向量分配和值附件，之后才被调用方消费；`next_n` 不是把批中所有数据以同一个连续大缓冲封装。调用方用完批则释放，跨批不会自动引用先前项。这是“不一次读完整库”，并非此 API 本身保证整次循环零分配；更细的批缓冲复用是另外的接口。

### 5. 附件不匹配与读取失败可能提前结束迭代

附件的点数在构造期检查，这能早拒绝数不一致的文件；但读取过程中的 I/O 错或 bincode 反序列化错误，在 `next` 内被转换成 None。和真正读到头部声明的最后项也会返回 None 一样，调用方不能以提前终止代替成功计数。若需要把故障与正常 EOF 区分开，就要用能返回错误的 API 或读取后额外校验数量。此处不能把返回 None 一律称作已经成功读完，也不假定末次读取的失败信息仍在迭代器里。

### 6. 不能把随机尺寸附件塞进定宽偏移算式

附件计数器使用 `associated_data_length * size_of::<A>()`，每次后续附件也以同样数量的字节去读，然后 `bincode` 解码。这是定宽 `A` 的假定路径；如果附件结构变长或首位是枚举变体，长度大小不固定，按这一路写出的原始变长数据未必能正确解码。文件头的两项的确如此解释：附件用第二项记录长度，最终以固定字节切片反序列化。对于可变附件，先换读取 API，而不是只改迭代器泛型参数。生成关联区间数据另走写四字节整数的程序，不宜直接当作任意 `A` 的现成输入。

### 7. 跳读和真实计算要从上层区分

真值的 `compute_ground_truth_from_data` 可以用 `dataset_iter.skip(skip_base).chunks(batch_size)` 将同一迭代器适配成多个临时块。`skip_base` 是逐项消费还是更直接的定位由适配过程决定，后面的成块读取也是消费流并临时聚集；这不要求先把全库对象分配出来。跳转能力不意味着该调用会从任意点做并行扫描：在跳过前缀之后，剩余点仍会以各个坐标参与本批距离计算，索引的存储排布也不等同于这份线性输入文件。

### 8. 不要拿文件头或字节起点估计替代类型检查

文件本身只给数量与维数，不存储读方想要的元素类型校验标记。按 `f32` 去读一份写的是别种元素的文件，字节长度也许恰好可读，却没有自动保证数值意义。固定宽度要求每点完整读取维数个目标类型，类型与文件约定由调用者负责；大文件如果计算行偏移溢出，位置计算也应考虑容量，而不能把大偏移塞回过窄的有符号值。通过现成读取器流式处理可降低峰值输入矩阵，但错误数据仍要从可识别、可复现的边界挡住。

## 一次操作里数据怎么变

先打开两个读取器并吃掉各自的八字节头，确认可选附件点数与向量一致，当前位置从首条开始。当前记录的实际值只在成功取回后交给调用者；头部声明、尚未读出的数据和已经返回的向量并不属于同一个生命周期。每调用一次 `next`，游标前进一格，从向量位置读一整行元素，再从附件位置读一固定宽附件；已返回的前条不会在下一批被重读。`next_n(3)` 在文件只剩两条时让调用方收到两条，下一次取得空批；不要用“少了三条”误判文件被截断。

如果调用 `nth(1)`，先按已定宽度将两个读取器同步跳过已到未取的第一项，再读第二项作为返回；最后若能继续取，要从其后的位置出发。这一跳动的单位是完整记录，别把元素下标和点的下标混用。若附件存在但读到表尾部失败，迭代器返回 None；与计划最后一条读到 EOF 后正常退出的 None 在迭代器接口上很相似，调用者要用读错误处理或行数验算识别。 逐点 `next_n` 已在每次内部调用之后丢失了独立的错误状态，外层再检查批是否达到 n 只能发现不足，不能把那个空批明确分类成EOF或IO失败。

已经读到向量但附件少了一段时，整个配对未返回。此时向量游标向前推进了，附件游标也到了失败位置；再次向上层请求通常不会回滚到同一编号。`current_index` 已递增而结果没有，消费者看到的是静默缩短，不能把它当可恢复地重试同一项。实验要把读失败暴露在构建之前或引入明确能回报读取错误的消费者，不要把缺失当成数据本来少了一行。 后续若继续流读取应当从头核验数据，或明确恢复点；当前接口没有宣称能靠再次调用修复半条记录。

## 关键取舍

这套接口让数据流的消费和记录解码组成一个值得信赖的迭代器，并可在实现外层套分批窗口、跳转与测试。代价是 Vec 外包的逐项拥有型和失败 None 的分辨率。要求大吞吐且需要持久错误状态的消费者可以继续往更底层，读自己管理的缓冲并做显式校验；要求小批内存的消费者则可从下一层传进来的批结构获得便利。不同粒度和所有权机制应各自确定，不应让名字相似就误认性能或统计保证相同。

## 边界与常见误解

- **不是整库精密索引。** 文件按声明宽度排列，`nth` 只定位，不能用它按语义相似度、标签或最近邻找记录。
- **不是跳过必然报错或永不报错。** `nth` 越界按迭代器规则返回空，内部 seek 失败也是空；外层若要诊断请检查真实的错误源与剩余长度。
- **不是所有 None 都表示成功读完。** 反序列化、IO、中间文件不足也会让本轮返回空；调用者用长度、日志或能精确辨识读失败的接口查回。不是所有附件的布局都一样，非定长结构尤其需另看。
- **不是同一种读取器就能自动理解全部外部文件。** 文件头的宽度计算和实际枚举元素依赖调用方明确使用的元素类型；按别的类型读取即便若干字节能装进缓冲区，也不保证维数、数值或附件语义正确。
- **不是批量即全内存连续数组。** `next_n` 逐条收集拥有型元素，批大小控制这次聚集总量，物理连续性和零分配并不由名字保证。
- **不是与前页基准核心的同一种构建工作。** 输入迭代只读定宽行，工作切分或单纯性由上层决定；`VectorDataIterator::nth` 不能替代整个索引的查询或对任意格式的加载器。

## 源码落点

| 位置 | 符号 | 观察点 |
|---|---|---|
| `diskann-providers/src/utils/vector_data_iterator.rs` | `VectorDataIterator`、`next_n`、`next` | 固定宽向量流、附件成对读取 |
| `diskann-providers/src/utils/vector_data_iterator.rs` | `skip_elements`、`nth`、`SkipElementsError` | 跳过与读取器定位及错误收口 |
| `diskann-providers/src/storage/storage_provider.rs` | `StorageReadProvider` | 打开真实定位流 |
| `diskann-utils/src/io.rs` | `Metadata`、`read_bin`、`read_staggered_bin` | 定宽和错列格式的区别 |
| `diskann-tools/src/utils/ground_truth.rs` | `compute_ground_truth_from_data` | 对迭代器的实际分批消费者 |

## 参考

- [DiskANN 仓](https://github.com/microsoft/DiskANN)：`diskann-providers` 的数据迭代器和 `diskann-utils` 的读写接口。
- [Rust 标准库 `Iterator`](https://doc.rust-lang.org/std/iter/trait.Iterator.html)：`nth` 等迭代器语义的语言层规范，不代替此项目的文件格式规则。

## 与主核 / AI 的关系

索引的建库与重建常需要遍历远大于内存的嵌入文件，分批迭代器可把 IO 调度与已解码记录的消费解耦；主核可借鉴的是数据头、游标与业务读法分层，以及何时能直接信任行宽。对大模型检索任务，该层只读数值和附件，不负责词嵌入、语义质量或评测。存有多个并行读取者时，是否共享一个迭代器、能否安全同步跨越当前游标，应由上层明确；每次新开流与按偏移取更多样本不是等价行为。

<figure class="wiki-viz" data-viz="diskann-f74-vector-layout" data-kind="array-segments" data-title="一个向量文件里，头声明宽与点数，后续每行按元素宽度紧密排布"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f74-vector-layout.html" title="一个向量文件里，头声明宽与点数，后续每行按元素宽度紧密排布" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>


<figure class="wiki-viz" data-viz="diskann-f74-batch-sequence" data-kind="sequence-diagram" data-title="批读的时序：取一个完整记录并对消费方输出，再取下一项"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f74-batch-sequence.html" title="批读的时序：取一个完整记录并对消费方输出，再取下一项" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>


<figure class="wiki-viz" data-viz="diskann-f74-batch-termination" data-kind="flow-chart" data-title="批量返回时的终止：点数上限、文件尾、数量不足和解析失败并不等同"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f74-batch-termination.html" title="批量返回时的终止：点数上限、文件尾、数量不足和解析失败并不等同" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>
