---
project: diskann
feature: binary-row-discriminated-records
title: "两种 DiskANN 二进制记录：定宽矩阵先核对字节预算，错列文件先核对各行长度"
page_type: feature
schema_version: 2
refs:
  - path: diskann-utils/src/io.rs
    symbols: [read_bin, write_bin, read_staggered_bin, Metadata, MetadataError, ReadBinError, ReadStaggeredBinError, SaveBinError, available_bytes]
  - path: diskann-providers/src/utils/storage_utils.rs
    symbols: [read_bin_from, write_bin_from, save_bytes]
  - path: diskann-benchmark/src/utils/datafiles.rs
    symbols: [BinFile, load_dataset, load_groundtruth, load_range_groundtruth]
---
## 先讲个场景

离线工具读入一批已经保存为 f32 的向量和一份范围查询真值。它们还没有被使用它们的算法比较。前者的每行维数相同，后者的每行可能记录不同数量的候选编号。两种文件都以点数与另一个数量开头；第二个数量在向量文件里表示每行维数，在范围真值文件里表示所有行的编号总数。读取代码按格式解释这些数，并核对余量以及清单中的各行长度。对于矩阵，核对依据是行列元素总占多少字节；对于错列输入，还要核对清单各项合计与总数相等。本篇解释两种格式和对应的读取实现；实际索引或评测如何消费这些结果，由相应调用路径决定。

<figure class="wiki-viz" data-viz="diskann-f89-binary-two-formats" data-kind="array-segments" data-title="固定宽度有共同维数，错列却有长度表；同八字节头下两种数据组织不同"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f89-binary-two-formats.html" title="固定宽度有共同维数，错列却有长度表；同八字节头下两种数据组织不同" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

[`diskann-utils/src/io.rs`](<D:/opensource-repos/vector/diskann/diskann-utils/src/io.rs>) 用 `Metadata` 表示八字节头。`read_bin` 把定宽载荷读成 `rowmajor::Owned<T>`，`read_staggered_bin` 按长度表把错列载荷读成 `Vec<Vec<T>>`。`write_bin` 写定宽记录；需要从一个文件偏移开始读取时，另有提供者层的辅助函数。

## 机制是什么

`read_bin` 先读头，再把头中数量交给 `Layout::<T>::new`，算出 `npoints×ndims×size_of::<T>()`。实际读入的是矩阵对象：行数和列数记在对象和布局中，行中的 T 连续，下一行接在行尾。调用者用具体的元素类型请求读取；例如读取 f32 与读取 u32 是两种解释，即便二者都占四字节，成功读出也不证明原文件是想要的类型。

`read_staggered_bin` 也先读头，把第二项视为元素总数 `total`。头后不是值，而是 `npoints` 个 u32 LE 长度。读完所有长度，随后才是 `total` 个 T；第一行的值未按顺序与第一项长度放在一起。预算只证明读完长度表和数据所需的字节数总体可容纳，不能证明各项长度与总量相符。例如三行的长度和比总数少一，单看整体仍够读；逐行退出时就会剩下没有归入任何行的数量。

两套格式的读取器都受 `Read + Seek` 接口约束，使用当前的读取位置。`read_bin` 只需要在开头之后向前读载荷，但接口同样限定于这一组合，不能直接把只能顺序读入的流传进来。`available_bytes` 会定位到末尾、计算尾减当前起点，再把读取位置恢复到起点。若读取器被缩短到尾端早于起点，会返回 `UnexpectedEof`。预算检查之后，实际读取仍可能报错，这两处失败使用不同的返回路径。

## 数据结构长什么样

两种输出都需要阅读实际类型才能知道如何访问。固定宽度的行在内存中彼此相接，错列的各行分别存在，但外层数组仍保留行索引范围。因此不要只按二进制文件的字节排列猜测一个条目有多少项；已经有成功返回的对象时，行数和行长可从对应容器读出。对文件仍有很多未读字节，不能把那些字节自动算成额外的矩阵行。

实际文件可在矩阵后接另一块数据。此时矩阵拥有者只描述读出的行列，文件余量只提供本次读取的预算。字节可以连续存放，读出的拥有对象却各异：定宽是一块带形状的矩阵，错列则有多条内部数组。

预算依据 `Layout::new` 算出的字节数和读取器余量比较。矩阵按行主序存放原始 T：同一行的分量相邻，下一行紧接其后。这个存储布局不携带算法邻接关系，也没有邻接表。

`Metadata` 只有两个私有的 u32。读取用 `LoHi::split` 分出两组四字节，各自调用 `u32::from_le_bytes`；写入分别取小端字节，再一起写出。这两个字段都没有元素类型；`Metadata::new` 要求两个数量能转成 u32，失败时返回 `MetadataError` 中对应的 `NumPoints` 或 `Dim`。`ReadBinError::Overflow`、`ReadStaggeredBinError::Overflow` 都在预算阶段拒绝不可表示的布局；短头或实际读取出错走 `Io`。

读取成功的所有权形状不同。行主序矩阵的 `as_slice()` 给出它的数据。错列的外层 `Vec` 有 `npoints` 个条目，每个内层 `Vec` 有长度表中对应的元素数。三条长度为零的记录仍有三条内层记录。它们不读入元素，但在外层保留三条；三条各一个元素的记录则从值区分别取一个 T。内层数组长度来自清单，定宽矩阵共享固定的列数。两者都要求 `bytemuck::Pod`，但结果形状取决于读取格式，不能只传一个 T 就得到两个入口的共同返回类型。

数组所需字节随文件声明而定，因此读取前也要为所有行的长度列表留出位置。定宽结果则只有一块 T 矩阵；列数相同的元素连在一起，是下一次按行取值的位置依据。源实现不将两者误认为同一类型的返回对象。

## 怎么实现的

### 1. 读入前检查字节量，读入时填满目标缓冲

`read_bin` 面对有效布局后，用 `available_bytes` 比较当前起点到末尾的 u64 量。余量小于预期就返回 `SizeMismatch`，在局部排布和字节数校验之后才取矩阵存储。余量够时，才通过 `rowmajor::Owned::from_element_with_layout` 取得目标存储，并以目标类型的零值初始化。随后 `read_exact` 从当前读取位置读入同样数量的字节，解释成 T。这里证明的是目标缓冲被装满；零值是分配后的初态，读取失败也不等于把缓冲中的零交付为成功结果。它不把读取器后面所有字节都纳入数组。

### 2. 错列先算两块空间，再用余数验证长度表

`read_staggered_bin` 分别检查 `total` 个 T、`npoints` 个 u32，以及外层 `Vec<T>` 行槽的布局。它把元素区和长度区的字节数相加，检查溢出并用余量核对总预算，然后才分配并读入长度表。把长度表放在值区前，使所有记录数可以先集中读取。错误的条目即使靠后，也不会先用较早的错误长度去切后面的数据区。长度表也是由文件给出的，因此它既提供分配依据，也必须在实际操作之前受到核对。

读到 `sizes` 后，读取器当前指向数据区起点。每项先转为小端 u32，再从 `remaining` 减去该项；不可相减时报告 `InvalidRowSize`。全部扣完还为正数则报告 `EntryCountMismatch`，说明长度和少于总数。剩余恰为零才证明长度和与总数相等。[长度表核对在源码的 `read_staggered_bin`](<D:/opensource-repos/vector/diskann/diskann-utils/src/io.rs#L260-L284>)中先于读取元素。

因此 `total=0` 的错列头可以合法地为空，多个长度为零的条目也可以合法。源码用例包含零数量和零大小元素。核对也不判断被读成 u32 的编号是否真实存在、是否重复，或各查询真值的排序是否合理。

### 3. 逐行分配并读取，使用错误结果而非部分成功

长度经过检查后，代码依 `sizes` 逐项建行。它用 `vec![T::zeroed(); size]` 取内层存储，再 `read_exact` 填该项数量的 T。所有行通过 `std::io::Result` 汇总；其中一趟读取失败时，整个调用返回 `ReadStaggeredBinError::Io`，不返回已创建的局部行。零长度记录对应空 Vec；`T=()` 时元素数量可以非零，但实际字节为零。这个分支按清单逐行建对象，不负责推断每行本应有多少元素。

成功读取定宽矩阵后，调用在载荷末尾；错列在读完各行值后也停在数据末尾。确认预期数据已经读完，与确认文件已经读到末尾不是同一条件。尾随区域是否存在、长度多少并未由这次读取核对。读取的验证范围止于格式相关的长度、类型布局与 I/O；文件里的值和标签是否适合上层算法要由调用者检查。

### 4. 写定宽的字节数与读流何时前进

`write_bin` 对实际行数、列数构造头，放不进 u32 时返回 `SaveBinError::DimensionOverflow`。它依次写出八字节头和 `write_all` 的元素字节，返回 `8 + size_of_val(data.as_slice())`。在例子的 f32 三行四列中，四十八字节载荷加八字节头，总计五十六字节。接口只执行这次写入，不另作读回比较或提交。

元素字节取自 `bytemuck` 字节视图，统计的是字节，不是行列数或元素数。

读取器前进的是原底层流。文件不在两次调用之间自动记住先前读到哪一行；需要从别处读取时，由调用方调整位置。如果父流程先从文件别处读，再调用读取器，头就在它当前所在的位置。返回成功时值已经从流中取完并进入拥有对象；再把该读取器从头调用，会得到第二次读取遇到的内容，不会从上一次返回的头重新开始。`read_bin_from`、`write_bin_from` 在本条路径之外先转到指定位置，再交给 `read_bin`、`write_bin`。

### 5. 已见源码测试查了哪些点

[`io.rs`](<D:/opensource-repos/vector/diskann/diskann-utils/src/io.rs#L380-L624>) 的这些测试用 `Cursor` 和自定义的可缩小读取器，在较小的字节样本上检查行为。固定宽度的样本检查头与矩阵往返、使用的字节数、预期大于余量的失败、不能表示的尺寸。一个可缩小的自定义 `Seek` 实现用来检查拒绝尾端早于起点的情形，用例还检查位置仍为给定的数值。短载荷测试没有逐一覆盖返回类型中的每种底层 I/O 异常。

错列测试在头前放三个无关字节，读完再确认仍在数据结束位置；文件之后又有追加字节，读取并不消费它们。`staggered_data_with_lengths` 可以独立写长度与值，所以源码用例可造出各项长度超过剩余或合计不足的文件，也能覆盖空行和零大小类型。这些都是源码对测试行为的核对；本轮只读源码，没有重新编译或运行 Rust 测试，也没有验证硬件性能或全部真实文件。

### 6. 数量名称与元素宽度分别决定字节账

定宽头在预算前解释为矩阵行列；错列头解释为行数和总元素数，另有长度表。`load_range_groundtruth` 的消费路径用同一 `Metadata` 的八字节头，但它要还原的是 u32 列表；所读值被上层视为候选 ID，不能用每个值四字节就推断它是算法生成的最近邻。方法以 `Read + Seek` 接流，结果的分配和拥有的类型来自本次格式；库采用这种文件结构不使任何一组合法编号自动变成某个度量的结果。

<figure class="wiki-viz" data-viz="diskann-f89-binary-three-windows" data-kind="flow-chart" data-title="读取时先算字节预算再分配；错列还要长度总和配平，功能本身不等于检查语义"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f89-binary-three-windows.html" title="读取时先算字节预算再分配；错列还要长度总和配平，功能本身不等于检查语义" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一次操作里数据怎么变

先取一条长度表例子，不涉及文件写入。三条记录各有 u16 元素。若头记着行数三、总项三，紧跟的清单为二、零、一，读取就逐项确认这三项相加为三，再按对应数量从值区取出各行。若清单为二、零、零，扣完仍剩一，不能直接读值。长度正确，也仅说明可以按这些数读取，不证明内容就是合适的近邻结果。

单条字节记录读完后，文件里后面还有什么，往往由上层格式规定。范围真值的编号与距离是不同分区；这里的错列结果只表示按长度还原出的元素。没有用它读到的区域，不算本次解析已保留的数据，也不因此判断其内容对错。

为了把两个入口分别放在实际起点上，先假设读指针恰好位于一个记录的开头。读定宽头得到两个数后，直接算出载荷长度；错列得到总数和行数后，先读清单再走值区。这里讨论的是从开头到读完这一条记录的先后，不把它当作所有磁盘检索共享的全程。

按三条记录的长度表核对如下。错列长度 `2、0、1`、总计三，余数依次为三、一、零。若第一项改成 `4`，第一次扣减就超过剩余三。若项变为 `2、0、0`，每次扣减都可执行，但三减二减零减零仍为一，最后不能进入读取值区。这类失败与“余量够不够读这一段”的检查不同：文件可足够容纳三个值，而清单相加不足三，或某条超过剩数。

固定宽度对同样的字节长度只关心一共要读多少 T；它不再从数据中寻找一个标记来重新推算行宽。若矩阵定义两行三列，额外一个字节就在这次读取之外；若把读法改作三条各两值的错列文件，则头后需要先给出长度表；不能直接拿这六个值来解码。这是格式选择上的区别，不是同一个读取器把成功返回的矩阵自动转换成了行数组。

<figure class="wiki-viz" data-viz="diskann-f89-binary-budget-owners" data-kind="struct-layout" data-title="结果形状不同：定宽矩阵和按行拥有的错列数组，成功读取都无需消耗尾随区域"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f89-binary-budget-owners.html" title="结果形状不同：定宽矩阵和按行拥有的错列数组，成功读取都无需消耗尾随区域" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 关键取舍

文件的元素类型或值由谁写出，也属于调用约定。定宽读取一次给出矩阵，便于按行处理；错列读取提供各行，由专门处理列表的程序按记录消费。它们不执行图搜索或度量计算。

行主序结果适合按固定维数逐行处理，一个矩阵也少一层每行分配。错列内层数组的支持在源码中由类型明确给出，但它保留了多条记录的额外分配和空行。先量可用字节，再取对应的拥有存储，是这条路径处理异常长度和截断的方式；代价是要求可定位的读取器，并且整条记录会按声明布局一次读成。若需要跨很大的输入逐步消费，可以查看独立的流式遍历接口，而不是把本文件读取器当成逐点的懒加载器。源码没有在这些读取函数中附加完整性校验、语义验证或使用约定之外的异常恢复。

## 边界与常见误解

- **大小够并非解释正确。** 一个文件头可以把某些字节分成定宽矩阵，也可以被错列读取器当作另一种数量解释；只有对应的可读布局与长度清单成立后，才得到那次调用的结果。值域的合法性、度量、候选 ID 和标签仍由消费方决定。
- **读取完成不必到文件尾。** `available_bytes` 只拿剩余字节与本次预期比较，读取本身消费本次格式规定的数量。尾随 ID 或距离可能根本没有进入这次解析，也不能因此称作已校验、已保留。
- **实际 I/O 错误不等于尺寸不匹配。** 预检查、头读取、长度表读取和值读取的返回不同；读了部分行后出错，调用仍整体失败。预检查不是对之后外部文件修改的监测。
- **空行不是进错账。** 零数量的头和零长度记录满足加总；某项超过剩余、所有项之和少于总数才是后两条核对要抓的情形。行数可以为若干但总元素为零，因此分配条数不能只按总数推算。
- **长度表规定读入的元素数，不表示搜索的候选总数。矩阵可含若干向量，也可能是别的数值表；怎样用于图或评测由上层决定。** `read_bin` 仅完成当前二进制记录的读取，并不解释磁盘索引的全部布局。`diskann-benchmark` 在范围真值读取中只取编号，不取尾随距离，使用该格式的是这一用例的约定。

## 源码落点

| 位置 | 符号 | 观察点 |
|---|---|---|
| `diskann-utils/src/io.rs` | `Metadata`、`Metadata::new`、`Metadata::read`、`Metadata::write` | 八字节头、名称与转换 |
| `diskann-utils/src/io.rs` | `read_bin`、`write_bin`、`available_bytes` | 布局预算、定宽读写、量尾并恢复位置 |
| `diskann-utils/src/io.rs` | `read_staggered_bin`、`ReadStaggeredBinError` | 长度表核对、逐行读取、两类长度错误 |
| `diskann-providers/src/utils/storage_utils.rs` | `read_bin_from`、`write_bin_from` | 调用者给起点，再进入数据读写 |
| `diskann-benchmark/src/utils/datafiles.rs` | `load_groundtruth`、`load_range_groundtruth` | 固定宽度 ID 和按行列表的实际消费 |

## 参考

- [DiskANN 源码](https://github.com/microsoft/DiskANN)：`diskann-utils/src/io.rs` 的读写函数与源码测试；本页依赖源码和所列调用点，非对线上版本的实测。
- [Rust `ReadExact` 的文档](https://doc.rust-lang.org/std/io/trait.Read.html#method.read_exact)。这是语言接口文档链接；其类型和错误行为以对应 Rust 版本的 `read_exact` 为准。

## 与主核 / AI 的关系

离线向量可按定宽格式读成矩阵，真值列表可把每行长度不同的事实留给错列格式。这里只说明数据层的读写；若要把结果接入搜索或模型评测，仍要由调用者核对其中的数值含义和后续任务需求。
