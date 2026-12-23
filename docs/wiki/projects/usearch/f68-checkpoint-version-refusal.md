---
project: usearch
feature: checkpoint-version-refusal
title: 文件格式的版本与拒绝策略
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/utilities/safegraphs_format.hpp
    symbols: [safegraphs_prefix_t, safegraphs_read_header, safegraphs_key_dtype, safegraphs_key_widens, safegraphs_widened_key, safegraphs_persisted_part, safegraphs_describe_part]
  - path: include/usearch/dense/shard_checkpoints.hpp
    symbols: [shard_load_plan, vetted_part_]
  - path: include/usearch/dense/nvme_reshard.hpp
    symbols: [plan]
---

# 文件格式的版本与拒绝策略

## 先讲个场景

服务原先保存按键查邻居的快照，键宽从四字节升到八字节，现在有一个老系统和一新系统都要读这份文件。运维习惯说“新版本总应该读旧文件”；正确问题却是：**哪一方需要把每一行转换为自己的键宽，这个转换有没有在图的每一列被验证过？** 另一方面，压缩格式的升级把文件头改成另一种编码，运行时把四字节卷标当 JSON 解，也可能返回一个含义模糊的解析错误，不过这不意味着库支持任何尚未定义的版本。此页把三种拒绝分开看：前缀魔数和结构开展的损坏检查、读写所用的键宽与列类型，以及本编译有哪一种量化能力。源码中未见单独的格式数字版本字段；应以列名、类型、形状和显式换行规则作兼容性判断，而不是根据 README 的版本口号猜一个兼容矩阵。

## 一句话职责

读取器只在确认匹配的数据类型、结构和对齐后可装载；较窄的 u32、u64 可以在特定路径零扩展为较宽的键，反之不补造被截断的高位。可读的 JSON 结构不意味着本构建有相应量化能力；二者有各自的状态和失败边界。

## 机制是什么

### 前缀认真实魔数，不猜“版本数字”

`safegraphs_prefix_t` 是十六个原始字节：八个字节的 `magic_k` 是 `SAFEGRPH`，后八个字节按小端读成 JSON 头长度。`safegraphs_read_header` 先拒绝短于十六字节的输入，然后比对魔数、检查 `header_length` 不超过已读字节除前缀之外的余量。它随后要一个 JSON 对象；坏列、非法对齐或不可寻址的形状返回 `malformed_k`。像 `version`、`format_version` 这样的字段不是这个前缀的一部分，源码也未在正常读取流程中按某一个数值开关选择另一个解析器。否定新版本支持需要凭具体格式差异，不是一个不含某键的试错。

### 键宽是一条有方向的转换规则

`safegraphs_key_dtype` 将键宽映射成 `u32_k`、`u64_k` 或 `uuid_k`，其余宽度没有制度化的交换标签。`safegraphs_key_widens(stored, wanted)` 认同样字，额外允许 `u32 → u64`、`u32 → uuid` 和 `u64 → uuid`。反向的 `u64 → u32` 与 uuid 退回整数必然丢信息，拒绝。`safegraphs_widened_key` 对同宽字节直接拷贝，对较窄整数先按源宽度读再扩展，并可将整数经 `uuid_of` 放进 uuid 的整数字段。它把结论放在规范存储、读取者声明需求上；反过来在保存处也没有一个“把索引本身声明为更宽”的魔数。

### 不同入口不一定读同一组列

盘上没有单核运行时处处通用的一份许可证。列头可合法解析但作为一般列式索引的键为多元素行、邻居为不规则且未给正确结构，`safegraphs_persisted_part` 返回 `config_mismatch_k`；行数在键／值／邻接之间不一致则返回 `malformed_k`。一些磁盘只读路径还核对值行字节、邻居宽度、具名 metric 或显存中额外的排布需要；例如 `dense/nvme_reshard.hpp` 的 writer 要求 `opened.key_dtype` 与目标相等，而普通按需加载可接受官方列的拓宽。**一个具体消费端拒绝**不是“格式版本非法”，而是一个更窄的接口条件。表格应记录 loader，不把三种能力压成“升级读”。

### 解析之后还要验证文件可用

`header.monolith_bytes()` 是数据起始偏移加上最远的列尾；`safegraphs_describe_part` 将其与所读 part 的真实长度比，避免按声明把视图越出文件。`safegraphs_catalog` 逐 part 映射与验证，非空路径清单中的不可读文件即使尚未到第一遍查询也会拒绝。`safegraphs_persisted_part` 查三列的行数、键行宽和前缀和长度，随后由具体的遍历器再查维度、对齐和 dtype。头可序列化不代表图中每个邻居、范数范围或提交顺序都有效；本页讲格式到位与入口的拒绝，不保证零错的运行时语义或完备的端到端验图。

## 数据结构长什么样

写侧的 `safegraphs_header_t` 有 `alignment`、`data_offset`，核心三个声明 `key`、`value`、`neighbors`，以及 `extra_columns`。每声明是一个 `safegraphs_column_t`：`dtype`、`shape`、数据区间 `data`、可选前缀表 `offsets`。`shape` 的变体是标量（JSON 省略 shape）、向量（纯数），或带两轴的矩阵；如果矩阵的首个数为零，每行元素数由前缀表给，不由一个任意常数填上。

`persisted_column_t` 是磁盘读取器看到的入口字段：`dtype` 和 `data` 已经是加上头数据的绝对偏移，可选的 `offsets` 一样平移；若是规则列，还有 `row_width` 与 `row_bytes`；`safegraphs_persisted_part_t` 再带 `value_shape` 与 metric 字符串。它把动态之文件范围中的“偏移生效条件”显式化：`header.data_offset + column.data.first` 等，也是区分 header 长度与数据读取长度的必要一层。

列式对象是这些字段的公共壳，真正区别读写要求的还要看具体表格：`safegraphs_persisted_part_t` 适合显存／外存按块访问，直接把三列和 `value_shape` 提出，碰到不规则 key 或多元素键行先拒绝；`safegraphs_saved_columns` 面向带值编解码器的普通列式恢复，另外包含可读的邻接 ID 与偏移、值宽度和元素字节；`safegraphs_metadata_t` 仅提供值元素／形状、邻接与键标签、总数和片数。这三个结构观察同一份文件却并不提供同样的写入或查询权。调试构型时先分清拿到的是一份文件内容、可访问列视图、特定读取目标，还是只会给摘要的元数据，再选择可以核对的报错类别与处理手段。

`checkpoint_source_t` 只包含 `bytes` 和 `device` 两个字段，其 `device == host_device_k` 时主机可直接解析；检查点在设备上时，由外部提供的拷贝接口将需要验证的头或键送到主机。它表明源地址和格式职责不是同一件事，不意味着可以用一个普通 `memcpy` 猜所有设备地址。“未知”在结构里并非缺省放行：dtype 的初始值是 `unknown_k`，未经匹配就不能当作任何专业编解码器；`safegraphs_key_widens` 对不识别标签只需为真表所列的三种关系放行。

多片情况下，`safegraphs_catalog_part_t` 在 `safegraphs_header_t` 之外还保留 `monolith` 的实际字节视图、`nodes` 和从自定义元数据读到的 `metric`。单片的头可以自己描述自身，但一个 part 是否属于当前组合，不能只凭清单中 `bytes` 的数值；读取器还要看自己的映射长度、文件头列范围、几何及目标实例。每个 part 的 schema 以它自己的头为准；接受一个目录的元信息不等于对后续每个 loader 开许可证。

## 怎么实现的

### 在读任何载荷之前先做前缀、长度、JSON 的门票

`safegraphs_read_header` 读固定前缀后先从 `prefix.magic` 分歧：它不按文件扩展名判定，也不要求字符串后面的所有字节都是文本。通过后该函数检查 `prefix.header_length`，然后借 `safegraphs_read_document_` 复制 JSON 到 yyjson 可变的工作空间。返回对象必须是 JSON 对象；一个数组、空头、带截断的异常结构不进入下一个载入阶段。错误通过 `expected` 的 `status_t` 回到调用方，不是 `throw` 一个已分配内存后没有处理。

### 头内形状、对齐和前缀表分开验

`__metadata__` 中的 `alignment` 若写了就必须是地址可表示的二次幂，然后对低于门槛的声明取低限，以免宣称一字节对齐使读取器直接读未对齐数据。`safegraphs_parse_column_` 对列对象的形状允许数组不超过两轴，轴数字要求能在本机 `size_t` 定位；宽的字节长度不强行截成 32 位，`safegraphs_addressable_` 的单独校验就是防止先溢出后“碰巧在界内”。正常读出来的列与读取器预期之间是否兼容，留给之后的代码，而不是在这个通用器里塞进一种实现规格。

### 保存的列用规则和变长两种行方式表达

`regular_width` 把标量或固定矩阵折成每行元素数；只有未提供可定的宽时才用前缀和。`safegraphs_column_t::nodes()` 因而在规则路径取 `data.size() / row_bytes()`，在变长路径取前缀表元素数减一。`row_bytes()` 无论多少元素，都用元素位宽算出含打包的向上取整字节数；例如整数和 sub-byte 标量不是靠硬编码某种行宽在这里分支。因此宁愿拒绝 `key` 的多元素行与异常邻接，也不把另一种列式数据随便当图。规整的 member 宽、前缀和大小和 key/值/邻接是否同节点数，决定“结构合理”还是 `config_mismatch`、`malformed`。

### 读有序版索引之前就会检查键的合法性

`read_index_metadata` 中通过正规解析取得 `key_dtype` 和值形状等；`safegraphs_load_columns_` 从规则前依次决定是否走原字节、是否分配临时 `staged_keys` 并调用 `safegraphs_widened_key`。一处以键宽之外的值量列节点，另一处对已拓宽的读取做显式解释，避免要求每个邻边都做大端反转。更严格的 `safegraphs_read_index` 在 mmap 后先验键列可拓展、值为单标量、键数据长度是键字长倍数，还得与 value/neighbors 节点数一致；对窄键多出的列就属 `config_mismatch_k`，若明示宽键但字节拆不开则属于 `malformed_k` 一类结构判断。错误码在语义上分“不适合本读者”与“连格式本身不自洽”。

### 偏移与清单上也有拒绝点

`checkpoint_source_t::read_header` 面对 GPU 源，通过有限窗口读前缀和所量 JSON，再确认这个头的字节范围不越过 part。多 part 的 `safegraphs_catalog` 解析相对文件，再将它映射和解析部件；清单的 `__metadata__` 可以重复描述一段辅助信息，但每个 part 的 schema 由其自己的头决定。`safegraphs_describe_part` 用 `monolith_bytes` 乘以每列声明查到最远末端的最大位置，校验的是声明边界，不是无要求地查询未读的列。调用工具做元数据只是得到描述，它不自动代表之后的任何目标索引、GPU 或硬盘 walker 一定愿意接受。

### 类型选择落到设备后的最后拒绝

`dense/shard_checkpoints.hpp` 的 `vetted_part_` 在已通过结构解析的目录基础上检查：键能拓宽、值 dtype 恰为实例值类型、邻接标识为 `u32_k`，还须规则列。值不一致能被拒绝，但有些“文件能解释，本后端无相应布局”的情形返回 `unsupported_k` 或 `unsupported_layout_k`，如 NVIDIA／AMD 的某片保留不支持状态。编译层也会裁剪类型：`USEARCH_DENSE_DTYPES` 把可用量化向量送进运行时查询；其余标量选择在同名入口被拒为 `unsupported_k`。这里不是装错版本就会自动 unquantize。

### 读到别国制造的文件时把已知与未知分开

格式层的 JSON 解析器读不认识头键时，不能据此假定未知二进制扩展可以省略。`safegraphs_header_t::extra_columns` 装下额外生产者列，`take_extra_columns` 对它们也按列对象解析，所以一个额外列的对象类型坏了仍可能进 `malformed_k`；可加密或看起来像无名字段的扩展数值没有在这里赋予可绕过格式验证的权利。`safegraphs_name_t` 只保有限长度名字，`safegraphs_describe_part` 保存 metric 字串供实例比较。这不是通用向前兼容：保存者引入新数组表示、新的检查尾或改变含义，本代码未验证这个约定，读取可能失败或被专门接口拒绝。

### 终局之后的请求不是在重试中等待一个兼容读者

`shard_load_plan::open` 首次检查为空，然后列目录。`malformed_k` 代表一个明确的表示层拒绝，`config_mismatch_k` 代表不解当前目标参数或几何，`unsupported_k` 代表本实现不提供服务，`overflow_k` 则常是从“是否塞得进去”得出。模型设备 load 失败后清理不会把这个失败文件变成成功快照。想把旧文件升级成另一种着色不应在 `read_header` 内去猜；如果业务确须转换，可将读取出的十进制整数键或已知编码作为独立的数据迁移决定，再写入新文件。那个决定与文件读取的拒绝检查是分阶段、可由应用控制的。

## 一次操作里数据怎么变

举一个静态验收样本：第一份 part 的 key 值是 u32 字节 `11 00 00 00`，节点一的值和邻接跟另一列对齐；文件头的键和值的 dtype 不同。解析器先提交一个有正确 `key`、`value`、`neighbors` 对象的头；`safegraphs_persisted_part` 只决定值范围与行的归属：在行数字数都一致时，会返回成功。这个成功是“内存中的列已命名，能做后端尚须做的事”，不是“你能对任何 RAM/VRAM 后端 load”。如果 key 的行宽错误或前缀和为错数，会被改为 `malformed_k`。

随后，一个目标索引的 `key_t` 为 u64，`safegraphs_key_widens(u32, u64)` 为真，它把每行放进拓宽后的记录。二进制文件没有在这里改写；偏移和原源字节还在文件对象，只是临时键列里得到八字节载体。先前从 u32 投入的 `result` 仍为十进制 17，和八字节常量对应；如果源是 u64 且目标被设成 u32，此方向不会进入准备成功路径，应用不拿到一个默默遗失高位的值。

另一个目标把同一个文件做成 NVMe 只读视图。`read_part_` 和 `part_of_columns_` 通过 `safegraphs_persisted_part` 得到表后，再核对它可拓展的键宽与自身值／邻接；若参数都允许就把偏移保留。若目标拥有只做重分片的 writer 且它点名需要原宽，同份文件可在这里因 `key_dtype` 不同导致 `config_mismatch_k`。此时文件没有损坏，只是目标的硬条件比别的读法窄；不要把它包装成 `io_k`。

再尝试把前缀的八个字节改成另一产品名，保留长度与 JSON。`safegraphs_read_header` 在比较魔数时就退出，`malformed_k` 的 note 是 `SafeGraphs prefix magic mismatch`；它不会再尝试按另一格式解码向量。此前改变版本的路径已经不同：如果生产者只写了不支持的量化类型，同一个 header 仍能被一般解析器展开，只有要求该量化器和编解码器的位置返回 `unknown_kind_k`/`unsupported_k` 等与配置相符的拒绝。区别在哪里检查，就由哪里负责生成结论。



保存点之后追加的补注也不会让不支持的列自动合法。格式允许的扩展列仍须逐个通过列格式，为什么会拒绝由入口和目标决定。

每个入口对 dtype 的要求还可能比文本名称更细。以放宽键为例，头里的字符串先被 `dtype_named` 认到 `dtype_t`，再由 `safegraphs_key_widens` 判断存储类型和目标类型之间的方向；一个正确拼写但不通向目标的键类型不会因为没有可转换的值而放行。另一方面，值列一方面要按该实现编译的码表核 `value_dtype_k`，另一方面不能将打包后的字节规模误当逻辑元素数；例如矩阵首数或向量长度是每行的元素布局，而 `element_bytes`、`row_width` 与 `row_bytes` 各自描述存储。值格式能描述许多数据，不等于具体驻留会把任意值结构和位宽解释成自己的内核。

这些对象之间的限制不是典型数据库那种“旧表 schema 由兼容适配器填默认字段”。这里的列由设备地址或映射偏移描述，任何试探读错宽都会引发实际的数据解释错误。因而代码先用 bool／枚举计算接收权，再直接由 `expected` 回传状态；只有能产生正确节点和键值的路径才会顺带分配临时键区。从而在每个具体组合上执行，而不是依赖某个文件名或外部注册版本的全局决定。

<figure class="wiki-viz" data-viz="usearch-f68-accept-matrix" data-kind="matrix-grid" data-title="写入键宽与读取键宽的接受矩阵"></figure>

<figure class="wiki-viz" data-viz="usearch-f68-format-gates" data-kind="flow-chart" data-title="魔数、JSON 与列类型三道关卡的拒绝出口"></figure>

<figure class="wiki-viz" data-viz="usearch-f68-refusal-state" data-kind="state-diff" data-title="魔数不符与被拒键宽的报错差异"></figure>

## 关键取舍

键宽与普通标量的版本检查是分层的：读取端可以在装载阶段拓键，压缩一个高宽的 uuid 到 u32 默认为坏风险，因此让错误早出一个状态码比发布一个静默碰巧通过且图的键已经截断的对象更合算。代价是多个入口会有比图查询复杂得多的原生 dtype 要求，尤其 NVMe 的 writer、reshard 与压缩布局。宽松地接受未知 JSON 元数据可留生产者扩展备份，但不能把不明新格式当已知 dtype，也不让不支持的列式种类从窄接口过去。

## 边界与常见误解

- **“这是 SafeGraphs 版本 3，所以头里必然有版本号。”** `docs/format.md` 讲的是 USearch v3 的用法，`safegraphs_prefix_t` 本身是魔数与长度、后面是 JSON；没有字段名必须叫 `version`，也不存在本页所说的固定版本拒绝列表。
- **“同一版本文件，磁盘加载数字与内存加载数字的不同结果必是版本错误。”** 接口不同、纠正要求不同。沿用严格键宽的 writer 面对可被按需 loader 拓宽的源可以拒绝，返回 `config_mismatch_k`；结构化读错可能是 `malformed_k`；编译或驻留不支持有 `unsupported_k`。它们是特别的状态，不是统一伪装成坏 JSON。
- **“补零就可以让任何旧宽变新宽。”** 仅声明过的窄键到宽键被允许。按反方向扩展或截掉高位不是一种隐式容错；标量也不同，`u32_k` 非浮点可推成 u64，不能把 bf16 当作 f32 原样继续评距离。
- **“通用解析函数把每个 payload 都读成结果。”** 它查结构和已给列形状，后续的 `rows_of` 和具体 loader 检查访问范围；完整验图、所有持久化列的语义可无错使用是另一层任务。普通解析成功不是“任意越界读都安全”，也不是把错 dtype 施加到显存而不另核对。

## 源码落点

| 源文件 | 函数／对象 | 对应的检查 |
|---|---|---|
| `include/usearch/utilities/safegraphs_format.hpp` | `safegraphs_read_header`、`safegraphs_parse_column_`、`safegraphs_describe_part` | 魔数、长度、JSON、形状与数据边界 |
| `include/usearch/utilities/safegraphs_format.hpp` | `safegraphs_key_dtype`、`safegraphs_key_widens`、`safegraphs_widened_key`、`safegraphs_read_index` | 键转换与按索引实例拒绝 |
| `include/usearch/utilities/safegraphs_format.hpp` | `safegraphs_persisted_part`、`safegraphs_catalog` | 按外存访问核对固定行、reg/不规则与整 part |
| `include/usearch/dense/shard_checkpoints.hpp` | `vetted_part_` | 显存加载针对键宽、值与邻接的复验 |

## 参考

- [USearch 的格式说明](https://github.com/unum-cloud/usearch/blob/main/docs/format.md)，尤其是 `docs/format.md` 的 Monolith 与 Producer Columns 两节。
- [SafeGraphs](https://github.com/safegraphs/SafeGraphs)，前缀、JSON 列以及类型名等的交换格式来源。

## 与主核 / AI 的关系

模型索引的落盘格式不仅影响训练工具和检索工具能否互通，也影响部署门禁能否解释真实失败。把嵌入数据的特征维度、量化与生成模型版本作为产物元数据保存，同时在载入前核对目标硬件是否支持该标量；不要把 SDK 的版本号当作数据兼容性证明。对于跨版本迁移，保留旧文件作为只读资产、建立显式转换记录，比试图靠旧解析器猜测新编码更可控。
