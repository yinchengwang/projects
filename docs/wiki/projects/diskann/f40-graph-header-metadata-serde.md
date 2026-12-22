---
project: diskann
feature: graph-header-metadata-serde
title: GraphHeader 与 GraphMetadata：固定定长字节序，版本检查留给后续操作
page_type: feature
schema_version: 2
refs:
  - path: diskann-disk/src/data_model/graph_header.rs
    symbols: [GraphHeader, GraphHeaderError, CURRENT_LAYOUT_VERSION, to_bytes, get_size, layout_version, max_degree, try_from]
  - path: diskann-disk/src/data_model/graph_metadata.rs
    symbols: [GraphMetadata, to_bytes, get_size, num_nodes_per_block, associated_data_length]
  - path: diskann-disk/src/data_model/graph_layout_version.rs
    symbols: [GraphLayoutVersion, to_bytes, major_version, minor_version]
  - path: diskann-disk/src/storage/disk_index_writer.rs
    symbols: [write_header, save_bytes, create_disk_layout, TRUTH_DISK_LAYOUT_METADATA_LENGTH]
  - path: diskann-disk/src/search/provider/disk_vertex_provider_factory.rs
    symbols: [get_header, DEFAULT_DISK_SECTOR_LEN]
  - path: diskann-disk/src/search/provider/disk_sector_graph.rs
    symbols: [DiskSectorGraph, new]
  - path: diskann-disk/src/build/builder/core.rs
    symbols: [assert_index_max_degree]
---

# GraphHeader 与 GraphMetadata：固定定长字节序，版本检查留给后续操作

## 先讲个场景

磁盘索引里有一段负责向读取器描述数据规模、每点长度和分块参数的信息，这个来源就是图头。写入时要把 `u64`、`u32` 和小端字节序定下来，否则同一个结构在另一端可能读出古怪的值；读取时又要分辨字节不够、头能解析、某个功能是否认版本。在真实代码中，这几个问题不在同一个控制点解决：图头构造可以先成功，到计算最大度数时版本才被白名单筛掉，扇区读取对象还会单独遵守自己的回退条件。下面用一组具体值展示这三段的先后，而不是凭“带版本号”推断已经实现通畅的升版兼容。

在测试或排障时，经常手握一截文件头缓冲，期待只凭其中几个数值来判断它属于哪个布局版本；实际却需要先区分外层预留字段和有效图头，再把固定字段长度与实际切片对齐。最后，解析成功和所有操作认可版本也是两回事：即使一个读取函数拿到了可解析的头，另一条计算度数的路径仍可能拒绝这个版本。下图的绿色通道只是对应函数的接受范围，不是整个系统对所有版本都开放，也不是自动转换文件的承诺。

<figure class="wiki-viz" data-viz="diskann-header-bytes" data-kind="struct-layout" data-title="96 字节 GraphHeader 的字段顺序：版本在最后两段"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-header-bytes.html" title="96 字节 GraphHeader 的字段顺序：版本在最后两段" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

`GraphHeader` 把图的 `GraphMetadata`、块大小 `block_size` 和 `GraphLayoutVersion` 聚为文件头，并负责固定字节布局的编解码；类型名称中的版本信息只为若干解析参数和读取分支提供证据，不在此处建立通用的前向、后向兼容承诺。`GraphMetadata` 是索引自身规模与布局属性的合集，不保存整个邻接表。

## 机制是什么

串行化采用固定偏移：`GraphMetadata` 占 80 字节，然后是小端 `u64` 块大小，最后是占 8 字节的布局版本。`GraphHeader::to_bytes` 依次追加三段，`get_size` 用对应类型宽度与各段求和得到 96。`GraphHeader::try_from` 一开始只检查入参长度够不够 96，然后按已知的 80、8、8 字节长度切片。版本处没有 magic 前缀、寻找边界、分支表或试探解析，因此“加载时先认版本再决定字段如何解”并不描述这里的图头构造路径。

`GraphLayoutVersion` 是 `major` 和 `minor` 两个公开 `u32`，不是单一整数或可任意增加的字符串。两个分量各自小端编码；`to_bytes` 写主本版在前、次版在后，手写 `TryFrom` 对短于本结构宽度的切片报错，否则读两个分量。注释区分不兼容的大版本修改和兼容的小版本修改，这是版本命名的规则。怎样接收某个版本在功能代码里另行决定；例如 `max_degree` 明确列出 0.0 与 1.0，而 `CURRENT_LAYOUT_VERSION` 只是写入器选用的 1.0。

<figure class="wiki-viz" data-viz="diskann-header-version-flow" data-kind="flow-chart" data-title="图头解析不先判断版本，拒绝分支看长度与后续功能"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-header-version-flow.html" title="图头解析不先判断版本，拒绝分支看长度与后续功能" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

`GraphMetadata` 的前七个 `u64` 通道依次是点数 `num_pts`、维度 `dims`、入口 `medoid`、节点字节长度 `node_len`、每扇区可装点数 `num_nodes_per_block`、冻结点数 `vamana_frozen_num` 和冻结位置 `vamana_frozen_loc`。Rust 字段维度、关联数据长度是 `usize`，写时转作 `u64`；读取时再转回 `usize`。磁盘格式不等于该类型的内存布局，不按结构体对齐直接复制。字段的总数要恢复，但 `append_reorder_data` 是存储通道中的一个特殊字段，并没有作为同样用途的 Rust 成员参与当前图算法。

八个磁盘单位写到 `vamana_frozen_loc` 之后，接着在偏移 56 写 `append_reorder_data`，值总是 `false as u64`；偏移 64 是 `disk_index_file_size`，偏移 72 是 `associated_data_length`。构造 `GraphMetadata::new` 接收九个参数，调用方的 `data_size` 写入 `associated_data_length`；本页的数值仅作示意。解码到偏移 56 后调用读取并丢弃该值，然后才继续读文件大小和关联字节数，不能把它省略为第三个字段或挪到结构尾。磁盘上流的顺序通过 `get_size` 固定为 80 字节。

`GraphHeader` 包含三项：`metadata: GraphMetadata`、`block_size: u64`、`layout_version: GraphLayoutVersion`，提供 `metadata()`、`block_size()`、`layout_version()` 访问方法。`get_size` 算出 80 + 8 + 8；可是 `GraphMetadata::get_size` 独立给出 `size_of::<u64>() × 10`，两处都约定同一固定尺寸，不是嵌入一个指向可变长度缓冲的序列化前缀。这些是用于查找数据、校验输入的上限描述，并非对象里自带一份邻接表或一份可回写索引；运行中持有的头也不随每次查询增减计数。

`GraphHeaderError` 只定义最大度数计算可遇到的 `MaxDegreeOverflow` 和 `MaxDegreeUnsupportedLayoutVersion`，再转换到 `ANNError` 的 `ErrorKind::IndexError`。它不包含图头 `try_from` 的短切片错误；那种错误在 `try_from` 返回 `ANNError` 时就已产生，使用 `ErrorKind::SerdeError`。理解这种错误分布有助于排查：开头解析失败可能是少了几字节，能构造后调用某些函数失败才可能是数值关系或那个版本的运算还不支持。不能只看同一张磁盘文件便能判断究竟哪一步报错；读代码时还要看调用者。尤其常见的是将外层长度和内部字段宽度混为一谈：外层占多少字节、该向盘上哪个位置开始读，与解析器接受的缓冲区本身起始位置，是两种边界。

头里还有用于冻结节点、记录入口和文件大小的字段，这些字段的用途属于图或文件管理，不能在只有解码步骤时把它们当作已完成计算。它们读取的是同一段不变长度字节，不改变邻居和节点结构的定义。也正因字段多而语义各自绑定不同模块，图头只负责可靠的字段载体，不会对整张图是否有效、所有参数是否同时在合理区间作出总体的保证。

<figure class="wiki-viz" data-viz="diskann-header-schema-diff" data-kind="state-diff" data-title="旧适配段与当前 1.0 头部：前 80 字节稳定，版本在后段识别"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-header-schema-diff.html" title="旧适配段与当前 1.0 头部：前 80 字节稳定，版本在后段识别" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 怎么实现的

### 第一段：元数据每个字段用固定宽度写入

`GraphMetadata::to_bytes` 创建空 `Vec<u8>`、把它放进 `Cursor`，依次用 `write_u64::<LittleEndian>` 写九项可从 Rust 读取的值和历史占位项。整数差一位都会使后面所有字段整体移偏，所以尺寸计算在此类型内部与实际编码一起维护。写维度和关联长度时显式 `as u64`；二者进入对象都是 `usize`，磁盘描述无损的量化与平台限制并未由这段强制保证，使用时应按平台可表示的范围核对。

### 第二段：一个只在磁盘缓冲里出现的零占位

`append_reorder_data` 的写入是常量零，代码明确说明该值在 Rust 版本不使用，保留只是为了让基于文件的磁盘索引布局与 C++ 版本一致。解码仍分配一个位置：读取该 u64 后丢弃，才能与后一个 8 字节的 `disk_index_file_size` 重新对齐。不能因为 `GraphMetadata` 没有对应公开字段，就在自己的长度表或离线解析器里跳过这八字节。同理，它并不是一个能开启 Rust 重排行为配额的隐藏开关。

### 第三段：剩余两个元数据值和尾部版本一起决定大小

读取的偏移 64 与 72 是不够短就报错的整段元数据末端，而不是未考虑目标数据区的文件长度。`associated_data_length` 的写入是通过 `as u64` 的字节数，构造 `GraphMetadata::new` 时写者传入乘过元素宽度的值；从 `GraphMetadata` 回用的字段在节点计算中按字节处理。尺寸 `get_size` 与写入两条路径相互印证，不能把关联数据按总元素数再乘一次。

### GraphHeader::to_bytes 逐段追加

整个图头序列化代码只有三个追加：先 `self.metadata.to_bytes()?.as_ref()` 追加元数据，再把 `self.block_size.to_le_bytes()` 的 8 字节追加，最后把 `self.layout_version.to_bytes()` 的 8 字节追加。结果 96 字节以小端和固定字段顺序为准。未知平台 C 的位域、结构体对齐都不参与。`GraphHeader::get_size` 使用 `std::mem::size_of::<u64>()` 与 `size_of::<GraphLayoutVersion>()`，而版本编码由两个 `u32::to_le_bytes` 明写，读 `GraphLayoutVersion` 时则不能把内存 padding 或推导的对齐假设当作盘上布局。

### 布局版本的形与比较

`GraphLayoutVersion` 的 `Display` 打印“主版本点次版本”，`Ord` 先比较主版本，相等再比较次版本。这个比较给排序检查提供词汇，不意味着读一个高版本对象时算法会降一个次版本来服务。`to_bytes` 内部自己以 `Vec::with_capacity(8)` 留下空间，使用 `major.to_le_bytes()` 和 `minor.to_le_bytes()` 两段追加；`TryFrom` 先验证至少 8 字节，再一个接一个读 `u32`。本地图解析收到的切片若仅够 8 字节，即使之前可能有额外字节也不会拿来猜字段。相应测试分别检验排序、字段输出与截短错误。

### GraphHeader 解码前只检查整段长度

`GraphHeader::try_from(&[u8])` 先比较 `value.len() < Self::get_size()`，不足则返回带 `ErrorKind::SerdeError` 的 `ANNError`，消息说明图中头字节过短。长度足够后，`GraphMetadata::try_from(&value[0..metadata_len])` 读取第一段，`Cursor::new(&value[metadata_len..]).read_u64::<LittleEndian>()` 读块大小，再对偏移 `metadata_len + 8` 的尾部调用版本解码。最后通过 `new` 封装。没有先调用版本比较或先走一个只读尾部魔数的步骤，因此遇到陌生版本和元数据到短切片时的错误并不统一来自同一位置。

### 外层前置 u64 与磁盘扇区填充

`write_header` 调用 `save_bytes` 把 96 字节写到首块偏移 0，目的块为 1、前后保留用于兼容的值零。文件块里的布局还包含头之外：函数先写了一个扇区块的零字节，所以历史八字节前缀与随后 96 字节同在第一扇区，剩余容量由建立的块大小决定。`DiskVertexProviderFactory::get_header` 先构造 `GraphHeader::get_size().next_multiple_of(DEFAULT_DISK_SECTOR_LEN)` 长的对齐缓冲，读物理偏移 0，再把 `&read_buf[8..]` 传给图头。测试中直接拿字节时，这种八字节差也常被显式写出；如果把整个文件从 0 字节传进入口，会与前缀语义错位。

### 多列扇区兼容时的独立处理

`DiskSectorGraph::new` 取头中 `block_size` 后面调用方实际会用 `block_size()`，版本取 `layout_version()`。只有主次版本同时为 0 或 `block_size == 0` 才把本地块大小换成 4096；1.0 的正常非零块大小不走 0.0 回退。当前头编码把块大小放在偏移 80 并带两个 u32 版本；历史格式外的字段不相同，不应凭一个数就叫它“可自动解析任意版本”。设计者保留两个版本的识别点，不代表磁盘读取器为每一个整数 widened major/minor 保留了开放策略。

### 最大度数计算有自己的接受范围

`GraphHeader::max_degree<DataType>` 自己持有 `supported_versions` 数组：0.0 与 1.0。若不在白名单，直接返回 `MaxDegreeUnsupportedLayoutVersion(layout_version)`。若在，则计算向量类型的总字节、减去关联数据字节和头字段的 u32 占量，用 `checked_sub`、`checked_div` 等处理整个度数公式，并对不足或溢出报 `MaxDegreeOverflow`；并非所有出现错的页都能通过这个版本检查。图中不应把仅根据 major 比较、猜新版本最大度数或自动重解释新格式当作实际路径。

### 读取接口并不是通用版本路由器

`get_header` 返回的是已经构造的 `GraphHeader`，没有在读取过程中制定各版本的独立解码器。遇到有必要支持新格式的代码，需通过版本识别并选择能正确解语义的逻辑；这页可以定论的是，固定字节序和偏移在当前文件头内统一执行，版本在尾，构造函数不按值好坏决定是否读其余字段。源码还未提供一个任何版本都可“降级翻译”或无损互转的工具，所以不能将 `CURRENT_LAYOUT_VERSION` 的白名单提升解释为通用写入升级。

### 在写入、测试和读取处分别看一致性

`create_disk_layout` 在最后通过 `write_header` 写入当前版本，生成 `GraphMetadata::new` 的量来自 `state`；该序列化路径不是先加载旧头再迁移。测试数据读取布局时直接比对历史格式中指定部分后，说明元数据字节承载了兼容要求；另外有针对 `CURRENT_LAYOUT_VERSION` 的数值计算断言与错误版本断言，侧重点不同。看到一条字节举例或一个版本测试通过，仍要分清它验证的是布局编码、某计算器的版本白名单，还是对象可以先构造出来这个更宽松的事实。

## 一次操作里数据怎么变

构造时空 `Vec<u8>` 是无头缓冲。依次追加十项八字节值、块大小和版本后它变成 96 个有序字节，将边和向量等未放这里的图内容仍留在各自存储。写头时首扇区主体是原始预分配的空块，这类字节进入后头只占前段，其余是零填充；另有兼容所需的外层 u64 前置。图头长度 96 和外层带有八个字节并不矛盾，后端有各自的读取切面，文件路径解码时需从一个正确的边界开始。

从文件读时是另一个方向：读缓冲拿一整扇区，从偏移 8 后的有效区域开始，解码器先做长度关口，再读取 80 字节元数据；这包括未被内部建模的兼容项，读版本的两个分量、返回图头。图头随后作为数据模型提供给知道如何使用版本的不同操作：计算最大度数有白名单，建扇区图有自己的 0.0/0 回退，其它使用字段的代码另取。读头是这次查询中的一个准备步骤，并不代表所有顶点都被加载到了内存。写入时从状态取数、拼成固定头，读者看到的是可记录的磁盘快照。若有人修改或重新整理索引，后来读到的规模和偏移就应当来自对应的新头，不应拿本次搜索暂存区的计数替换文件中的长期属性。这些字段用于解释和定位，真正查到的邻居结果仍来自读取相应节点与执行图步骤。读头并不证明所有图信息都已就绪；一个片段能被完整解码，也不代表每个整数都满足后续运算的范围要求。写入完成后记录的块大小和文件长度应一起说明被打包的那次布局；改图或换格式时要重新核对它们是否仍相称，不能从一次查询的邻接向量数推断文件大小。

## 关键取舍

保持前段字段固定，对旧写入和本地读取器意味着可以按固定长度提取字段。新增无改变含义的尾字段能在尾部保持旧字段地址；反过来改旧字段宽度或重排前段，不会因为最后仍写着版本号就被现有解析器自动看出来。图中尾追加区别只在结构 schema 上表达；是否真有旧代码可接受新增字节、当前实现有没有业务支持，还需查验相应版本分支，而不是声称所有情况已经兼容。

兼容历史格式带来无条件下写零和无条件占位读。它使 Rust 写出的磁盘文件能满足与现有保存布局对齐的期望，但会让读者误认一个未使用字段可以被去掉。保留位置和写明忽略是两回事：一个是盘上占用，一个是 Rust 运行对象没有公开成员。这有额外维护和读音差风险，但换取现有字节顺序和资源长度约定不变。

## 边界与常见误解

- **创建对象不等于验证了结构语义。** 理论上 16 个随机或其他值组成的 96 字节也会进入读取流程，只要长度够且各原语可解码。`try_from` 不重新计算某些字段间关系或验证所有版本白名单；这属于调用者、度数校验及具体读取后端的责任。
- **并不“先按版本分叉再解析”。** 元数据支持版本选择前已经按 80 字节读定；版本检查在 `max_degree` 或扇区图使用那里体现，各有自己一套条件。把它们合成统一校验器会误述拒绝发生的阶段。
- **未知版本不意味着读某段时立即报错。** `try_from` 会接受它所读到且长度合法的值；请求最大度数的函数才可能因白名单拒绝。反之，0.0 与 1.0 在多个计算路径允许，也不能证明所有细节都相同。
- **单个常量不是无限兼容仪。** `CURRENT_LAYOUT_VERSION` 是写的选择，0.0/1.0 是某函数的认知范围；没有自动重新排字段或修改旧图的机制。尾部保留可帮辨识变化，不会把已更改语义的旧偏移无声修正。
- **这页不是(1.0)和（0.0）精确前版本迁移图。** 图中旧布局只作历史结构对照，不能把旧的后段字段当成总是新版本位；Rust 标量写出小端，也不能随手用本机结构体拷贝替代定长字节编码。
- **兼容项不是 Rust 的算法开关。** 文件里读到占位、计算在 Rust 中不做 reorder 不应该被误认成可调用功能；沿用 `block_size == 0` 回退时检查调用点，不要只看版本主号，也不要在数据关联里再乘元素大小。

## 源码落点

| 源码位置 | 符号 | 作用 |
|---|---|---|
| `diskann-disk/src/data_model/graph_metadata.rs` | `GraphMetadata`、`to_bytes`、`get_size` | 描述图元信息，固定八个单位块与两个值的小端编码 |
| `diskann-disk/src/data_model/graph_layout_version.rs` | `GraphLayoutVersion`、`to_bytes`、`major_version`、`minor_version` | 主次版本形的顺序、比较及编码 |
| `diskann-disk/src/data_model/graph_header.rs` | `GraphHeader`、`try_from`、`max_degree`、`CURRENT_LAYOUT_VERSION` | 三段拼接、固定偏移解码、函数级版本范围与错误 |
| `diskann-disk/src/storage/disk_index_writer.rs` | `write_header`、`create_disk_layout` | 由写者状态构造当前头并写扇区 0 |
| `diskann-disk/src/search/provider/disk_vertex_provider_factory.rs` | `get_header` | 读取对齐扇区、跳过前置 u64、传给头解码 |
| `diskann-disk/src/search/provider/disk_sector_graph.rs` | `DiskSectorGraph::new` | 利用图头字段并选择适用的块大小回退 |

## 参考

- [DiskANN 上游仓库](https://github.com/microsoft/DiskANN)：本页实现均以 Rust 磁盘索引的图头、元数据与版本类型为准。
- [DiskANN 项目与机制总览](https://github.com/microsoft/DiskANN/wiki/DiskANN-Project-and-Research-Overview-%282018%E2%80%90present%29)：磁盘图索引及格式维护的背景阅读。
- [Rust 标准库整数文档](https://doc.rust-lang.org/std/primitive.u64.html#method.to_le_bytes)：`to_le_bytes` 与小端字节序的参考；任何具体字段顺序仍须读项目实现。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）做磁盘页头和类型编解码时，也应把物理格式与业务是否接受区分开。AI 检索服务把索引嵌进一个可长期升级的 agent 平台后，记录“用哪个格式写”、报“哪个检查认为不被支持”和重写索引，是三种不同操作。这里的固定偏移便于验证，也容易使旧模块依赖某几个讨厌的占位字段；最好给协议维护明确的阅读入口和约束，而不是在业务函数中零散猜测。若下游遇到升级文件，先验证实际的版本身份和拒绝位置，再规则明确地转换数据；将版本号只更新而不生成一致布局，恰恰会绕过这类设计的安全边界。
