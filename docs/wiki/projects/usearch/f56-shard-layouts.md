---
project: usearch
feature: shard-layouts
title: 保存布局：按活跃分片数写 monolith 或 parts 加清单
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/shard_checkpoints.hpp
    symbols: [shard_save_plan, shard_load_plan, shard_storage_requirements, shard_monolith_header]
  - path: include/usearch/utilities/safegraphs_format.hpp
    symbols: [safegraphs_part_t, safegraphs_catalog_part_t, safegraphs_is_monolith, safegraphs_stem, safegraphs_basename, safegraphs_part_path, safegraphs_sibling_path, safegraphs_manifest_document_, safegraphs_write_manifest, safegraphs_buffer_layout, safegraphs_commit_buffer, safegraphs_read_manifest, safegraphs_manifest_entries_, safegraphs_catalog]
  - path: include/usearch/dense/ram_indexes.hpp
    symbols: [plan_save, plan_load, storage_requirements, drain_tasks_]
---

# 保存布局：按活跃分片数写 monolith 或 parts 加清单

## 先讲个场景

一个进程手上既有几十个很小的分片，也有一个普通索引。两者都希望保存下来再用，可是检查点的读取程序不应到处特判“这份数据是几块”。USearch 的稠密分片组先数当前真正参与保存的分片，而不是数曾经创建过的对象。若只剩一个活跃分片，就把这组数据当作一份完整图；若还有多个，就为每片各写一份图，再写一份 JSON 清单来列目录。把同样几片存进调用者的缓冲区时，又采用适合随机字节寻址的另一个排列：JSON 清单放在前面，各片图按偏移排在后面。文件名、扩展名、内存对象是否多态，都不是主要分岔；真正决定的是活跃分片数量与输出落点。下面沿保存者与读取者的视角，把路径布局、缓冲布局和异常边界分开。

## 一句话职责

`shard_save_plan` 负责把一组稠密分片的活跃部分适应当前落点布局：按分片数决定“一份 monolith”还是“多个 part 加一份 manifest”，在路径上使用相对文件名，在缓冲区使用字节偏移。加载器用相同布局规则把部件重新映射到 shard，但不会靠扩展名判断。

## 机制是什么

### 活跃分片而非对象总数

`shard_save_plan` 的 `open` 一开始调用 `saveable_`。它要求索引确实放置、有向量维度和可写标量类型；`frame_parts_` 再调用 `live_shards_` 得到 `shards.size() − shards.retired_shards()`。被退役的分片还可能在组对象里，但不会再占用新检查点的 part 槽。这里数的是活跃分片，而不是系统有多少 GPU、有多少内存区域，或者存在过多少历史版本。每个活跃分片都有一份图：键、值、邻居和可选范数不要求共享同一份 JSON 头，也不因为同在这一组中就产生彼此指向的边。

### 选择路径输出还是缓冲输出

`ram_indexes.hpp` 的 `plan_save` 对路径传入 `shard_save_plan::open(..., path, config)`，对缓冲区传入 `open(..., bytes_span_t, config)`。路径分支调用 `open_files_`：每个 part 问 `mapped_file_t::write` 要一份写入映射；一个 part 使用调用者的路径本身，多于一个用 `safegraphs_part_path` 生成兄弟文件名。缓冲分支调用 `open_buffer_`：它用 `safegraphs_buffer_layout` 给每份图安排偏移，不构造任何以 part 为名字的文件。两个分支之后都调用 `open_shards_`，生成各分片自己的保存计划。于是写入方式有差异，图数据的组织方式仍是每片一份自己的图；是否需要清单取决于份数。

### 清单是目录不是图本身

文件名只作示意；指定的保存路径用 `safegraphs_stem` 去掉 `.json` 与 `.safegraphs`。多 part 的图以五位数字生成 `-00001-of-00003.safegraphs` 这样的名字；单 part 则不需要这个衍生名。`safegraphs_manifest_document_` 的 `files` 数组中每项有 `path`、`bytes` 与 `nodes`。`safegraphs_read_manifest` 对路径版只把能读出的相对路径、字节数和节点数交给 `per_part`，开头指出节点数与部件数是清单汇总，schema 和 metric 则再从第一个部件头读取。写着 `{"files":[]}` 的文件并非一份空图，它没有可遍历的列，catalog 会把无 part 的清单判为畸形。加载一个 part，仍须由该 part 自己的头来界定它，清单的 `bytes` 和 `nodes` 不能替代头部校验。

<figure class="wiki-viz" data-viz="usearch-f56-buffer-commit" data-kind="state-diff" data-title="盘面清单尾置提交与缓冲前缀提交的差异"></figure>
<figure class="wiki-viz" data-viz="usearch-f56-layout-branch" data-kind="flow-chart" data-title="活跃分片数量与落点决定布局"></figure>

## 数据结构长什么样

`shard_save_plan` 的主要字段按职责可分成三组。`plans_` 一活跃分片一个保存计划，负责把行列写入它自己的图；`headers_` 和 `norms_columns_` 一起在打开时准备每份图的列位置与范数列。`mappings_` 与 `offsets_` 一个是路径版映射数组，一个是缓冲版开始位置数组，它们通常不会同时非空。`fields_` 是一条 metric 与配置给出的 provenance 字段，`path_` 持有路径的副本，`residency_` 保留执行平台的协作对象。另有 `buffer_` 指向调用者的缓冲，`shards_` 指向被保存组；成功完成和析构时必须考虑生命周期：`finish` 只交换指针一次，以免重复释放附带的 residency 或持有已经销毁的调用者缓冲。若计划在中间失败，局部期在计划之后才结束，映射释放与 `end_save` 都由对象自己的作用域驱动。目录项承载的是字节定位和节点统计，不复制图的节点结构；定位值的含义必须结合条目所属的布局，区分文件相对位置与缓冲绝对字节起点。

清单条目用 `safegraphs_part_t` 表示：`path` 是相对于清单的路径，`bytes` 是该图的完整字节数，`nodes` 是节点数，`offset` 是缓冲版内部偏移。路径版里的 `offset` 为普通默认值零，缓冲的 `path` 为空；`safegraphs_manifest_document_` 在 `entry.path.empty()` 时打印 `offset`，否则打印 `path`，两者不是同一条 entry 必须同时带上的字段。文件名为路径生成出来的叫法；清单本身不是指向外部数据库的表，而是一条提交记录。一个 JSON 对象的 `files` 数组按 part 顺序记录这些目录项，只有给 `safegraphs_manifest_document_` 传入自定义摘要时，才可能另有 `__metadata__` 对象。当前分片组的 `write_manifest_` 调用没有传摘要，应当把 schema 和 metric 的权威位置放在各 part 自己的头。对象类型和名字要分清：`safegraphs_part_t` 是保存时的条目，`safegraphs_catalog_part_t` 是加载侧参数，它把 `part` 的 `bytes` 展开成 `monolith` 字节视图，再附加 `header`、`nodes` 和 `metric`。

`shard_storage_requirements` 在保存之前以 `safegraphs_buffer_layout` 计算一段连续缓冲应有多大。该计算只检验缓冲布局；指定对齐必须是二的幂。路径保存的实际映射容量另由各 part 的头决定，而且字段和 JSON 之后的对齐空洞都算在 buffer 空间里。对每份图有 `monolith_bytes()` 数量的字节，JSON 描述本身和 JSON 之后的对齐空洞也属于这组存储要求。这个计算读取当前的节点数；你把已定大小的缓冲交给 `plan_save` 之前又添行，就可能让 `open_buffer_` 重新算得更多并返回 `overflow_k`，不能拿最初的尺寸保证保存一直有效。

<figure class="wiki-viz" data-viz="usearch-f56-parts-manifest-plan" data-kind="struct-layout" data-title="多个 part 各有一份图，清单按相对路径和节点数组织加载目录"></figure>

## 怎么实现的

### 先生成每片的头位置

`frame_parts_` 调用 `shard_monolith_header`。这个函数取读入的节点数、来自组的 key 类型、`shard_value_dtype`、向量维数、`u32` 邻居、分片 connectivity，以及是否需要范数列。`monolith_header` 依次为 key、固定宽度 value、固定宽度 neighbors 留出位置，最后有条件地加 `norms`，每段开始位置向上对齐。有持久化范数时，用的是 `shard_norms_dtype` 和两个点积结果的形状；它不是用向量维数猜两个数。随后 `safegraphs_data_offset` 根据 JSON 文字长度算出数据起点。这里只生成布局描述，具体的行字节由任务写入；`headers_` 与对应 `norms_columns_` 绑定，不能把临时名字列对象留在头中。

### 文件命名来自路径与计数

实际 `open_files_` 对每个 part 先取 `file_path = path`；只有 `parts > 1` 时才把它替换成 `safegraphs_part_path` 的结果。因此对于一个活跃分片的路径写操作，那份单文件路径是 `mapped_file_t::write` 实际使用的文件名。多 part 时 `safegraphs_stem` 去掉 `.json`，若去掉后尾部又有 `.safegraphs`，也再去一次；`safegraphs_part_path` 在 stem 上追加 `-NNNNN-of-NNNNN.safegraphs`，计数从 1 开始。清单条目中的 `path` 不是任意重定向；它来自 `safegraphs_basename(safegraphs_stem(path))` 再经相同函数生成的名称。这样可以避免把驱动器的绝对目录写进兄弟文件条目，读取时由 `safegraphs_sibling_path` 把目录重新拼回相对路径。

### 同一个数决定是否打印清单

`shard_save_plan::finish` 对 `plans_.size() > 1` 的活跃组在每片写完行后先 `frame_part_`，最后调用 `write_manifest_`；单 part 则不先写头，待完成最后一行且进度回调没有取消，才 `frame_part_(0, fields)`。`frame_part_` 写头并只用 `mapped_file_t::sync` 刷持久映射；清单的 `write_manifest_` 在路径模式用 `safegraphs_write_manifest`。设计上，有多片时先让每份图内部的头到位，再让目录清单发布。清单若在写的过程中失败或未写，即使盘上已有完整图，加载报告也不是成功；这属于无提交检查点的情形，不是任一份单文件永远不能被打开。

### 缓冲里必须封住旧字节

`open_buffer_` 先按真正布局算出 `offsets_`，再看缓冲够不够；足够后执行清理：多于一个 part 就把从 `buffer.data()` 到 `offsets_[0]` 的全部前缀清零，单 part 则把 monolith 前缀所需的零字节区域清掉。这个清零是为了防止调用者交来的未知旧内容以清单或图头的形式被误读。此时图数据还没写完，前缀也不能当成“提交成功”的证据；`finish` 才通过 `safegraphs_commit_buffer` 调用 `safegraphs_write_manifest`，用 JSON 和 NUL 写前缀，并补零到第一个 part。清单打出来自身不满 `first`；如果大于等于 `first`，函数不会在中间截出非法 JSON，而会给出溢出。

### 读端检测内容、不查后缀

`ram_indexes` 的 `plan_load(path)` 最终经 `safegraphs_catalog` 读清单或单图。`safegraphs_catalog` 先映射指定路径的字节，用 `safegraphs_is_monolith` 比较开头八字节的魔数。通过就把它作为一个 part 的 catalog 项；否则把这个文件当作路径清单，用 `safegraphs_read_manifest` 取条目，再逐个由 `safegraphs_sibling_path` 加相对文件名读取部件。因而单 part 的 `.safegraphs` 与清单叫任意名字都能在内容正确时被识别。`metadata()` 走 `safegraphs_read_metadata`：路径版本也按内容分单图或清单，不新增解码器分支；只读元信息的结果不能保证所有字节都适合某个具体索引类型，真正检查在后续校验完成。

### 清单和单图的生命周期相邻

`catalog` 保存的是映射视图，并非复制了节点的完整文件。它从首轮清单解析取得路径，复制到本地 arena，清单解析后可释放 JSON 文档，但 bytes-view 路径借用的字符串不能越过这个生命期。随后读取每个 part 的文件、构造头部并绑定额外列，最后才把 part 的额外列引用绑定到稳定的 `extra_columns_` 向前存储；否则容器的扩张会让先前的引用失效。`shard_load_plan` 也在其后打开各 shard 的 `plan_load`，有更严格的类型和形状检查。清单中出现路径不表示它可以自由移动；相对路径是相对于清单位置的约定，移动整个目录保留关系，只移动其中一份就不能指望自动找到其他 part。

## 一次操作里数据怎么变

先取一个只有两份活跃图的例子，把配置里的对齐记为 64，图业务字节数记为 a、b。路径模式打开时，`frame_parts_` 得到两个文件头，两个 maps 都被映射。`drain_tasks_` 将任务派给执行器，每片任务保存到自己的列，`shard_save_plan::save` 还逐段复制键；原键可能比目标宽或者储存标量是打包类型，不能直接将所有字节按一个规则一起 memcpy。`finish` 按 part 顺序先检查各片的向量、范数和邻居是否覆盖，然后各写头；两个 part 的头都写完后才调用清单函数。JSON 的公布机制见下一张专页。

同一批数据存到调用方提供的 `bytes_span_t` 时，生成同样两份图，但先按 JSON 文字长度循环定出各偏移，必要时补空位使下一 part 对齐。JSON 的体积取决于数字的位数，形成过长的清单可能会把首个 part 推后，`safegraphs_buffer_layout` 便重新量一次，避免算漏因偏移变大而变长的条目。随后在每个 part 自己那一小段写数据。对列表的寻址由 `offset` 加 `header.data_of(monolith, 列)` 给出；没有像路径模式那样，每片单开一个文件对应项。调用方若要切出单 part 作为独立图，它依然有魔数和完整列，但原始容器多 part 的前缀不包含所有图的内联内容。

当只存一个活跃分片时，取以上走到的路径或缓冲分支的“小份”情形：清单数组不需要产生，路径直接使用指定名字，缓冲从零偏移开始。清掉前缀是为防止空缓冲或调用者的旧字节显得像已经写好的图头；单图仍直接按这个前缀的数据格式读取。读者揭开文件，从魔数看到里面已经是键、值、邻接图，直接按单个 part 的 schema 读。缓冲区或文件若带有写入残留，可由读端报畸形；程序并没有一份小分片缓冲的专门兜底格式。

## 关键取舍

采用多个 part，换来的是按分片分配 IO 与写入任务而不是强制合并成一个大图。代价是清单成为新的共享提交点，读者需要目录解析与打开每个文件；如果清单存在但一部分文件缺了，也不会合成一个可用的部分索引。单分片预计零共享目录开销，适合直接传输一份文件。

路径位置与缓冲位置的基本布局不同。持久文件让每个 part 通过目录项彼此分开，清单写在其最后；一个缓冲可以通过字节偏移一次交给许多读者，因此先在头部找到清单，再跳到对应片段。这里的“提交顺序最后”不能偷换成“缓冲内的地址最大”：写入缓冲时，调用是最后写前缀。这条差异是读写器理解的起点，不能用同样的读偏移套用在清单目录和缓冲中。

节点独立和共享寻址是两个不同的选择。每个 part 独立，是加载时不需要把几条邻接互连改写成另一张跨文件图，而是逐 part 映射到独立 shard。代价是目录条目多，初始读取需要打开多份头；收益是加载器能知道“这是能够独立定位的图”，而不必在读完所有数据后重建全局图。这样均衡的是数据的归属关系，而不是承诺任意故障后都可打开某个部分。

## 边界与常见误解

- **文件名决定文件格式。** `safegraphs_is_monolith` 只比较魔数；路径写一个单图可叫 `.safegraphs`，也可以叫清单常取的 `.json`。读端按内容决定单图或清单。`safegraphs_stem` 的后缀剥离变化的是生成兄弟文件的名字，不是打开时布局的判别器。不要依赖扩展名代替内容来设定读取器分支。
- **保存时无论用路径还是内存缓冲最后都是同一排列。** 磁盘上的持久化清单最终由 `safegraphs_write_manifest` 提交；缓冲写入由 `safegraphs_commit_buffer` 把 JSON 写在前缀，图在它后面。路径里“先在组件文件写图，最后写 manifest”与字节线性顺序不是一码事。缓冲前缀“现在放好了”也不等于前一步已经成功提交并发出了完成确认。
- **单份图带 offsets 就一定属于多 part。** offsets 是列内变长寻址，和 part 文件间目录的 offset 完全不同的概念；对于 `shard_load_plan`，会把不规则的必需列拒掉，不应把单图改成分片或把变长列读成固定行来绕过校验。
- **零长度、错扩展名、空 files 能当作同一个空索引。** 空清单被上层当作畸形，而不是合法的 0 个 part 或 0 行索引；某一份 part 为空、清单不能定位，或首份头部不可解析，也不会在本次 plan 中发布。仅删除清单里的目录项并非更新向量图的合法操作。
- **任何失败都能自动把旧检查点补回。** 清单的 `replace_file_durably` 可以把一次发布的可见切换做成旧文件或新文件，但它并不回滚外层目录中所有已覆盖的 part 文件。本页的 parts 与 manifest 是读写的组织方式；外层是怎样回收前代文件、避免与同名文件竞争，需要单独检查重命名与并发边界，不从这一个清单推断出任意时点的事务保证。

## 源码落点

| 源码路径 | 符号 | 对应职责 |
|---|---|---|
| `include/usearch/dense/shard_checkpoints.hpp` | `shard_save_plan` / `open_files_` / `open_buffer_` / `write_manifest_` | 选择落点布局并构造清单或单图提交 |
| `include/usearch/utilities/safegraphs_format.hpp` | `safegraphs_part_t` / `safegraphs_part_path` / `safegraphs_sibling_path` | 清单条目和相对文件名 |
| `include/usearch/utilities/safegraphs_format.hpp` | `safegraphs_buffer_layout` / `safegraphs_commit_buffer` / `safegraphs_read_manifest` / `safegraphs_catalog` | 缓冲偏移与路径读取 |
| `include/usearch/utilities/safegraphs_format.hpp` | `safegraphs_is_monolith` / `safegraphs_stem` | 魔数判定和后缀规则 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：上述符号与实现的原始入口。
- [SafeGraphs 格式文档](https://github.com/safegraphs/SafeGraphs)：分片交换的格式背景，具体本地实现以本页所核对的源码为准。

## 与主核 / AI 的关系

主核分片和多模态物化数据也经常把持久图拆成多个对象。可以借用的分离是：目录负责寻址，不复制内部的节点语义；每段数据有一份完整的可验证声明；读者由内容和接口进行匹配，不能靠部署者记住扩展名。数据在持久存储和内存缓冲各有不同排序，但对外可解释结构保持同一套 part 含义。对于 embedding 产物，独立分片可以并行重建或重做某一分区，却不应把跨片的图关系交给这个清单暗中等价于已重建邻接；要合并图和移动邻接的责任仍应落在重新生成与提交的计划中。
