---
project: usearch
feature: safegraphs-file-layout
title: SafeGraphs 文件：头、列与对齐
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/utilities/safegraphs_format.hpp
    symbols: [safegraphs_prefix_t, safegraphs_header_t, safegraphs_column_t, safegraphs_named_column_t, safegraphs_name_t, safegraphs_read_header, safegraphs_read_document_, safegraphs_parse_column_, safegraphs_parse_span_, safegraphs_addressable_, regular_width, save_config_t, safegraphs_index_layout, safegraphs_data_offset, safegraphs_write_header, safegraphs_header_columns, safegraphs_persisted_part, safegraphs_read_index, safegraphs_persisted_part_t]
  - path: include/usearch/utilities/types.hpp
    symbols: [dtype_bits, dtype_bytes, dtype_named, dtype_name, prefix_sums_t]
  - path: include/usearch/dense/shard_checkpoints.hpp
    symbols: [monolith_layout_t, monolith_header, norms_column_of, norms_column_shape_k, shard_norms_dtype, norms_column_name_k]
---

# SafeGraphs 文件：头、列与对齐

## 先讲个场景

培训课程产生的矩阵通常是刚在内存里建好的对象，不能直接把结构体的地址保存下来；打开一份检查点时，最初可能只需要列出维数、键类型、节点数，而不把整个矩阵读进内存。另一个进程在不同机器或运行环境上打开文件，也必须知道每一列在哪里、有多少字节、如何理解其元素。若把大小写在全局配置里，拿错配置就只好把整份文件打开查看。SafeGraphs 把列的位置、形状和类型放在文件自身头部，图谱用标签键指出哪一列是节点身份、哪一列是向量值、哪一列是邻居。调用者只拿一段字节和合适的缓冲区，就能按身份和行解析，不必预先建立同一套进程内对象。下面以稠密索引常规写入布局讲清头和列；不规则载荷与多分片清单留在边界说明，不将它们都视作一个头加若干定长列。

## 一句话职责

SafeGraphs 单体存一个分片的图：`safegraphs_prefix_t` 用八字节魔数和八字节小端 JSON 头长估界，其后 JSON 描述元数据、数据类型、形状与各缓冲区的末端边界。解析器把字节范围相对 `data_offset` 解释，将列元信息映成内存里的 `safegraphs_header_t`。数据缓冲区的起点按声明对齐，读取时再由调用者比较 dtype、形状、行数和容器要求；元数据自描述不表示任意数据可以原样转成任意索引。

## 机制是什么

### 魔数不是列名，是进入方式的区别

单体开头固定为 `SAFEGRPH`，不是十六进制字符串；`safegraphs_prefix_t` 是对应八字节字符数组加 `u64_t header_length`。小端解码的是头长度，而不是整个文件大小或节点数。JSON 头可以当成文本解析，数据不能经过 JSON 往返。读取器先比对魔数，再判长度；相同后缀的文件不是分片单体，装进缓冲区的清单也不靠扩展名决定。

### 二进制镜像并非直接映射成结构体数组

成功解析得到 `safegraphs_header_t`、三个 `safegraphs_column_t`，以及按文件名字顺序保存的生产者列。头对象的展开对象用的都是宿主字节序与地址宽度，但落盘 JSON 是文本，元素在缓冲区的精密布局由类型、形状和步幅解释。JSON 可以把列描述放在另外的对象里，也可以有额外可忽略字段；不必把 Python 或 C 中的结构体内存布局推为交换格式。尤其打包标量，一元素未必是一整字节，不能仅用 `dtype_bytes()` 替代行字节计算。

### 列引用可以在不同读路径被赋予不同用途

`rows_of` 给常规列产生单体中的一行切片，方便按行搬向量或键。若将解析后的列边界换为 `safegraphs_header_columns`，它把端点加上 `data_offset`，成为相对整个单体的偏移，供另一层知道如何读非易失存储的对象使用；偏移不是按数组元素个数计。这一转换保留固定列的 `row_width` 和 `row_bytes` 两个概念，物理容量相同并不表示读取代码的寻址方式相同。

## 数据结构长什么样

`safegraphs_prefix_t` 的八字节字符数组和 `header_length` 合计十六字节；头偏移的算术起点因此是十六，而非八。`safegraphs_header_t` 的 `data_offset` 是该值向上对齐的结果；`safegraphs_prefix_t` 的八字节字符数组和 `header_length` 合计十六字节。独立前缀与头段中的两个数分开解释：要读 JSON，就必须先知道它的长度；要知道一行值，又必须先读懂头里声明的类型和形状。

`prefix` 的 `header_length` 是解析必须先行的小端字段；头的 `data_offset` 是用于定位第一个数据段的补偿位置。`key`、`value`、`neighbors` 都是 `safegraphs_column_t`，各有 `dtype`、`shape`、`data` 与可选 `offsets`。`data` 是描述半开区间的 `iota_view<std::size_t>`，解析器留下的 `first` 与 `bound` 是同一单位。`offsets` 不只是数组，它会附带 `prefix_sums_t::dtype` 和缓冲区；常规列不存在它。`extra_columns` 指向按名称存的 `safegraphs_named_column_t`，每项含定容 `safegraphs_name_t` 与列。名字最多能保留三十一个字符并在末尾置零；稠密生成器的 `norms_column_name_k` 是其中一个固定名字。

令 `dtype_t` 与 `dtype_named`、`dtype_name` 与规范拼写互转，未识别的名字或类型得到或输出 `unknown_k`。`regular_width` 对缺省 `shape` 返回一，对裸宽返回列数，对二维 `[rows,columns]` 返回乘积，首轴为零则返回空；`row_bytes()` 用宽度、`dtype_bits()` 和向上除以八求字节。`dtype_bytes()` 对 `u1x8`、`i4x2`、`u4x2` 返回零，不是把每个打包元素当成一个字节再随意除。这里可能有两个不同轴，模块内能用 `[rows,columns]` 表示固定矩阵，而标量、向量、矩阵总称的载荷可以是每节点变长。只在常规宽度的定义明确时，才可拿乘积估算一行字节。

生产者列 `norms` 是稠密写出的额外列：在带范数的分片保存时，`dtype` 由点积结果类型选定，`shape` 为宽度二，每节点两个元素分别是和与平方和，都是同一点积标量类型；它会被设为常规定行，而非把两个数拆成两个不同名称的列。读时 `norms_column_of` 只接受无 offsets、宽二、节点数和预期标量类型一致的列；找不到可用的就返回空，后续可重新算范数。

这种格式区分两件事：字段说的是什么，和本次读取能够怎样处理它。键列的一个节点有一条身份；值列可以由变长编码为每条记录指定不同的字节数量；邻接字段可以装得下很多条邻居号，而这些号是图内位置或越界哨兵，不是外部业务键。当邻接为定宽时，文件可以给每条记录保留多个同样大小的槽；当邻接带前缀和时，下一节点的起点则由相邻前缀和界定。两者都不应和值列的记录解释混在一起。

<figure class="wiki-viz" data-viz="usearch-safegraphs-prefix-layout" data-kind="struct-layout" data-title="单体前缀、头部补偿区与对齐数据段的实际字节关系"></figure>

## 怎么实现的

### 前缀解码把长度先放进边界

`safegraphs_read_header` 接收 `monolith` 字节段。少于前缀大小就返回畸形；接着复制前缀并用 `std::bit_cast` 解释成 `safegraphs_prefix_t`。字节拷贝避开从宽松对齐地址解引用可靠结构体的风险，而不是要求 JSON 跟随一个原生结构体排列。魔数比较后执行 `little_endian(prefix.header_length)`，再要求这个长度不超过扣掉前缀后的剩余大小；解码不依赖文件的扩展名或整个数据段已加载。

### 拷贝 JSON 后交给 yyjson

`safegraphs_read_document_` 把恰好 `header_length` 的切片复制到交给解析器的可写缓冲，因为 yyjson 会改动输入。分配经由 `safegraphs_yyjson_allocator_` 桥接到 `yyjson_alc`，分配块内有前缀记录容量以便释放，取消额外依赖并不代表忽略宿主分配器的返回。空文本、语法错误、根不是 JSON 对象时返回畸形；不是所有头部数据都要由本类完整验证，未知字段可不认识，泛型头对象本身也不因存在相邻字段而变成固定刚性布局。

### 元数据只接受明确的数值和对齐规则

解析 `__metadata__` 对象里的 `alignment`；可取数值且是二的幂才进入后续，不合法则畸变。其中 `validates` 在这个结构的入口由 `save_config_t::validate` 单独执行；不合法对齐或自定义字段占用保留名字报错误，合法时元数据把下列特征写进 JSON。JSON 头的其他字段供 `per_custom_field` 回调，比如写入器自己的 `metric`、`created_by` 和用户的来源字段。回调给出的字符串视图依靠文档存活，文档释放后不可继续外借。

### 列是怎么从 JSON 解释成范围

`safegraphs_parse_span_` 读取两元数组，把两数经 `safegraphs_addressable_` 检查在宿主 `size_t` 可表示范围。它不从开始大于结束立即报错，也不在范围检查前把宽数缩窄：目标地址空间太窄就无法承诺结构正确，必须拒绝。`safegraphs_parse_column_` 区分数组轴、裸数字与缺省形状；遇到未知或非法 dtype 时得到未知类型，而本层不因为这一项而拒绝所有格式列。另若遇到不规整形状却没有可用 offsets，才直接判畸形。它的 `dtype` 读音不机械等于运行时索引约定的宽度；后面的加载入口对 width、codec 与邻接布局单独判断。

### 命名列按头选择，不按固定内存位置捕获

核心三列 `key`、`value`、`neighbors` 分别解析并存入头对象。若调用者给了 `extra_columns`，扫描其余对象，跳过非对象、`__metadata__` 和这三项；名字长度至少达到名字容量则判畸形，正常项追加到调用者缓冲。齐接头创建之后，读侧解析末尾再给 span 绑定范围，否则缓冲长大会使指针悬空。消费者按名称查 `norms`，而不是认“总是第四列”。未知命名列能被解析但未必被业务消费；读取器不给未知字段发明用途，也就保留将来追加不破坏旧消费者的余地。

### JSON 之后的间隙、位置零与末端

`header.data_offset` 是 `round_up_to_multiple(sizeof(prefix)+header_length, alignment)`，所以前缀和 JSON 并不一定正好贴到第一个数据缓冲。接着 `safegraphs_data_offset` 为新生成的头重新打印 JSON，不能假定现有头对象的小端内存排布大小等于文本编码长度。写头部时 `safegraphs_write_header` 用 `data_offset` 留出 JSON 空间，多余尾部填充为空格，再写前缀及整个头区。指针返回前校验溢出、容量与 JSON 是否放得下这个固定偏移。对齐为二的幂，例如六十四字节时：十六字节前缀加二百五十字节 JSON 向上对齐到三百二十；若 JSON 为一百八十字节，则头区只到一百九十六，数据段从二百五十六开始。画图算的是演示值，不是固定头长度。

### 按列写范围时对齐的是起点

`safegraphs_index_layout` 依据节点数、邻居条数、值字节数与 `save_config_t` 决定稠密索引如何落列。各自选择如何存放键的类型、值与邻接；如果换成 `u16` 的键，仍是一节点一个键，不能因此把读端要求的 `u32` 宽度也改成 `u16`。两者字节长度差影响偏移和复制数量，固定宽形状之外还要区分键与值的身份。`safegraphs_segment_bytes` 记录最后一个写入范围末端，不把每一列前面的空洞计成列数据；`monolith_bytes` 是数据段绝对起点加该末端。邻接列也可有定宽无偏移和变长带前缀和的两种。若干 `monolith_header` 路径要求三组列都为常规形状，`safegraphs_index_layout` 另处理带 codec 的不定宽列。JSON 范围里的空格与这些空洞仍然存在，不能把文件逻辑长度误认成各 `data.size()` 之和。

### 读前校验分三层，不是只字认头

最低层的解析只确认头和列的大概语法、宽度、形状、不规则是否有 offsets；它给 `header.nodes()` 以键列的节点数作为身份基准。稠密加载另一层 `safegraphs_persisted_part` 检查键是定宽标量，邻接只接受两种布局：带前缀和的不规则 ID，或没有偏移的定宽行；再核对声明形状与各自范围。`safegraphs_read_index` 更靠近实际索引和 codec，核对键类型是否可加宽、值类型的标量名称、值形状以及邻接类型是否与请求匹配，从相对数据段起点到按类型解释的各字段需要满足的边界；JSON 中的值偏移也不能只靠它写的数字范围而不判断桶或段是否够大。畸形数据与调用者配置不匹配是不同问题，空指针或未知标识不应与这些错误混为一谈。

<figure class="wiki-viz" data-viz="usearch-safegraphs-column-segments" data-kind="array-segments" data-title="三类必需列与生产者追加列的段布局，实际有对齐间隔"></figure>

## 一次操作里数据怎么变

先设想只有两个节点的常规稠密分片，配置按六十四字节对齐：键为 `u32`，每节点四字节共八字节，从相对数据段的零开始。值为每节点两个 `f32`，是固定宽度十六字节，首个值数据的相对位置对齐到六十四。若这列固定为其他宽度，必须相应改起点，不能抓错列再比较。两端都合法时，调度只需要知道每个区间的开始与末端，不用读取其他列。这些具体偏移适用于这个示例和本实现的常规写入器，不代表任意 JSON 偏移都必须全覆盖且连续。

若改用不规则值，前述偏移会为前缀和留出空间，标量或矩阵的换行也要决定；此时数据内容要先按本来单位解释，再乘值元素宽度得到字节偏移。读取器拿从文件切出的值字节交给 codec，让后者按对元素类型解释，不因头部写了 `f32` 就用错宿主布局。固定 `shape` 的每行有固定字节，`value.offsets` 不写；缺省族、首轴零的矩形或 `value_shape_k` 缺乏的情况可由 `safegraphs_value_is_fixed` 及布局逻辑辨出。这里的“常规”与“不规则”是布局选择，不是把固定行的邻居错认作变长边的保证。

若要追加 `norms`，仍以稠密 `monolith_header` 所指布局为准：此前邻接末端若未上新对齐，生产者列起点按同样规则补到对齐边界，写两个点积标量而不是改变前面的键、值或邻居的表示。读取器可用 `extra_column("norms")` 按名寻找并检查，缺少则求范数；这是按名追加的节奏，不是让原格式全部变成任意大小行。由这些不同区段的相对位置可知，追加一列不会迫使前面既有键、向量或邻居的布局重新定义。数据段起点不在文件零处，偏移有时相对段、有时相对整个单体。JSON 里还可以看到 offsets：它属于变长列寻址信息，若当前列有固定宽度，就不能同时把 offsets 当成必需的寻址替代。

<figure class="wiki-viz" data-viz="usearch-safegraphs-validation-matrix" data-kind="matrix-grid" data-title="列类型、形状、节点数与配置读入的三层校验"></figure>

## 关键取舍

- 自描述能让解析器和执行分片的工厂分离，不必为了读头先实例化一套索引对象。代价是代码既要解析得更细，又必须把类型与可寻址性分出层次，不能从 JSON 直接生成可信对象。
- 对齐允许数据行的开始位置更方便内核与宿主访问，也对空间有清晰代价。小头里有大间隙，大对齐配置会放大短索引开销；缓冲区起点也需要满足实体的实现约定。它不等于每个邻居、每个向量在行内各自再按几千字节对齐。
- 元数据不只描述图，还保留来源字段与宽标量和打包标量的规范名字。旧消费者可以按名称选列；loader 对真正要使用的范数和向量仍严格核实。共享格式与某种索引允许的布局不是同一件事。
- 规则统一置于边界。头部一旦被最后写入，就能作为提交标志；但磁盘字节完整、头有效和对象可载入是三件不同的事。把检查推迟到靠查询过程中才发现，面对很快会将处理结果写入索引的回复会失掉前置拒绝的机会。

## 边界与常见误解

- **JSON 头之后紧跟第一列。** 头部总长是十六加头长，再上取整到对齐边界，而不是前缀加 JSON 的稠密排列。磁盘表示的长度不是几个缓冲区的有效数据量之和。例：十六字节前缀加一百八十字节 JSON，在六十四字节下头数据之间仍留出填充，因为十六加一百八十不是六十四的倍数。
- **所有字符串都序列成可以移植的结构内存。** 文中示例只说明头里用 JSON，行数据要按类型、打包和行宽解释。跨宿主字宽读取有范围检查；整数宽键的加宽由 key 函数处理，不是任何类型自动转换。文件内的键 ID、图的节点数和数据缓冲区的字节数不能都叫同一个偏移。
- **看到 `u1x8` 就按一个字节一元素算偏移。** 实际位数为每个逻辑元素一位；行宽向上取整到字节。定宽公式和真实标量、打包家族不能混用。`dtype_bytes` 为零是提醒打包元素不是独立字节对象，不能把它作为任意位图字段合法的加载许可。
- **所有检查在 `read_header` 中完成。** 头部解析主要读元信息；`safegraphs_read_index` 等入口才按 codec 与索引接口验证并拒绝不匹配，基本索引与稠密索引的邻接规则不同。不能以一个返回成功头推出代码能在任何索引上运行；同类型却尺寸不对时，也应从行数、字节量或配置不匹配分清出错误来源。

## 源码落点

| 源码路径 | 符号 | 该页对应职责 |
|---|---|---|
| `include/usearch/utilities/safegraphs_format.hpp` | `safegraphs_prefix_t` / `safegraphs_read_header` / `safegraphs_write_header` | 魔数、头长、JSON 和前瞻偏移 |
| `include/usearch/utilities/safegraphs_format.hpp` | `safegraphs_column_t` / `regular_width` / `safegraphs_index_layout` | 形状、行宽、不规则偏移与对齐 |
| `include/usearch/utilities/safegraphs_format.hpp` | `safegraphs_header_columns` / `safegraphs_persisted_part` | 相对与绝对偏移以及持久布局校验 |
| `include/usearch/dense/shard_checkpoints.hpp` | `monolith_header` / `norms_column_of` | 稠密列生成与范数列可选约定 |
| `docs/format.md` | 单体、生产者列与读入表 | USearch 如何映射进格式，元件安排的总览 |

## 参考

- [SafeGraphs 格式仓库](https://github.com/safegraphs/SafeGraphs)：规范与布局的权威入口，本页按仓库 `docs/format.md` 所指向的格式核对。
- [USearch 的格式说明](https://github.com/unum-cloud/usearch/blob/main/docs/format.md)：索引如何映射到文档头、列、分片和驻留，本页对具体字段以源码进一步核对。
- [yyjson 项目](https://github.com/ibireme/yyjson)：本库用来解析和写入 JSON 头的 C 解析器；其接口通过分配器适配器接入。

## 与主核 / AI 的关系

主核的检查点若想把描述和行内容分开，也能借鉴把格式放入可读头、对入口未知列采取宽容、对必须字段采取严格检查的顺序。对齐不只是一种装饰：它决定了读写端如何从声明位置取得有效的向量或键行。AI 工程若积累向量和文档元数据，建议先保存键、值、结构与此处的来源字段，不理解的外部记录可跳过而不假装已解码。本页只描述单体及本实现常规落盘路径；有多少分片、如何拼清单或组合滚动检查点，需要另看它的提交关系，而不是从第一段 JSON 推断全部。

