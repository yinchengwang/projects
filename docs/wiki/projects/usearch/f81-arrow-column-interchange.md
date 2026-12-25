---
project: usearch
feature: arrow-column-interchange
title: "Arrow 列桥：借用视图、设备导出与所有权"
page_type: feature
schema_version: 2
refs:
  - path: c/usearch/arrow.h
    symbols: [UNUM_USEARCH_ARROW_H, usearch_keys_view_from_arrow, usearch_rows_view_from_arrow, usearch_tape_view_from_arrow, usearch_keys_view_to_arrow, usearch_rows_view_to_arrow, usearch_tape_view_to_arrow, usearch_keys_tape_view_to_arrow, usearch_matches_tape_view_to_arrow]
  - path: src/arrow.cpp
    symbols: [scalar_layouts_k, exported_schema_t, exported_array_t, release_exported, export_column, exported_from, usearch_rows_view_from_arrow, usearch_rows_view_to_arrow, usearch_tape_view_to_arrow, usearch_matches_tape_view_to_arrow]
  - path: src/lib.hpp
    symbols: [arrow_device_t, arrow_device_of, copy_off_device, arena_contains]
  - path: c/usearch/arrow_abi.h
    symbols: [ArrowSchema, ArrowArray, ArrowDeviceArray, ArrowArrayStream]
  - path: c/usearch/types.h
    symbols: [usearch_rows_view_t, usearch_key_t, usearch_tape_view_t, usearch_matches_tape_view_t, usearch_tape_layout_t]
  - path: tools/arrow_checkpoints.hpp
    symbols: [arrow_dtype_key_k, arrow_shape_key_k, arrow_field_t, arrow_field_of]
---

# Arrow 列桥：借用视图、设备导出与所有权

## 先讲个场景

离线程序可以把已存好的 Arrow 向量、序列或形状一次交给计算，不必先转成另一套嵌套矩阵。向量视图保留起点和步长，三坐标列表则把父偏移、子偏移与每个点的三个标量对应起来。借用视图时，源数组和缓冲必须仍在；源对象的释放回调只管它自己的数据，不替索引回收借用。查询之后的导出也有类似分工：竞技场的释放回调可以保护导出的数据窗口，消费者却需要自己按标准关闭每个节点。输入通常是供 C 代码、C 库或带适配层的其他宿主共用的描述，接口能借用由生产者拥有的内存，不必让每种宿主复制一份矩阵。这样既保留原布局，也能把节点与阵列分开管理，由消费方读取已有视图或按声明复制结果。使用这份接口前，先分清谁拥有缓冲、谁持有读指针，以及最后哪个释放动作移除保护；若直接拿到设备缓冲，还要改为按设备路径访问。

## 一句话职责

`arrow.h` 的输入函数把键、行、变长记录转换为借用视图，输出函数把竞技场中的键、定长数据、三次坐标或查询结果转换为 Arrow 结构。输入数据仍归其生产者，导出数组引用本调用竞技场的内存。这些函数不提供文件迭代、批量调度或结果拷贝；构建节点、指定释放回调与同步设备访问，要按各层的约定分别处理。这样能复用已有布局，但不能仅凭转换成功判断数据可被某个索引使用。

## 机制是什么

### 不是把所有 Arrow 表都当作向量

输入按 USearch 列的角色分别选择。键视图仅接受 `w:16`，不要求带 UUID 扩展；向量行视图接受固定宽列表，或带 `numkong.u1x8` 的固定宽二进制列。tape 则区分二进制串、列表的 32/64 位偏移及三坐标子列。可见它不是一个通用 Arrow 转换器：并非任意表都会成为向量或图输入。这些入口用不同状态报告参数、格式和几何问题；它们不自动把输入整数改标成浮点，遇到另一种布局也不会擅自重排为所要求的格式。

### 输入是声明加指针，而非宣布数据可信

`ArrowSchema` 描述类型，`ArrowArray` 描述缓冲，转换器只借用其中的数据并按类型建立视图。读取行时，只有父列与子列各自通过缓冲检查，且子列能覆盖父列偏移后的所有元素，才计算起点。`first_value` 把 list 的行偏移与子列的起点相加，避免把子数组当作零偏移。这些检查看声明与必要指针，不替调用者证明数据来源或外层同步。

<figure class="wiki-viz" data-viz="usearch-arrow-schema-matrix" data-kind="matrix-grid" data-title="视图、导出与调用层之间的布局关系"></figure>

## 数据结构长什么样

| 对象 | 表达单元与约束 | 谁负责什么 |
|---|---|---|
| `ArrowSchema`元数据 | `format`，子节点与 `ARROW:extension:name` 标记 | 发端建立类型，接收端按实际支持的标识识别；元数据不是任意字符串提示。 |
| `ArrowArray` 缓冲 | 父列 `length`、`offset`、`buffers`，子列另给有效范围和偏移 | 转换器不拥有源缓冲；槽位为空、逻辑长度未覆盖、越界的编码都在入口可拒绝。 |
| `usearch_rows_view_t` | `data`、`stride`、`columns`、`scalar` | 借出某行的已编码元素；`columns` 不总是字节数，位打包需另看标量。 |
| `usearch_tape_view_t` | `data`、`scalar`、以 `u32` 或 `u64` 计数的 offsets 联合 | offsets 个数的前提是条目数递增一，不是每行都固定宽。 |
| `usearch_matches_tape_view_t` | 每个查询的 `offsets`、共享的 keys 与 scores 平面 | 外层条数来自分段参数，内部槽指向本调用 arena 的命中，不可自行按普通数组读遍。 |
| `ArrowDeviceArray` | `array`、`device_type`、`device_id`、`sync_event` | 导出按竞技场实际所在设备标注；同处一个地址号空间不意味着主机 CPU 可立即解引用。 |
| `list_node` 与 `column_node_t` | 格式串、子节点位置、缓冲描述、计数 | 真正生成 schema 与 array 时由临时描述展开；节点中的 C 指针被成品持有，不能仅留下临时对象本身。 |
| `exported_schema_t` / `exported_array_t` | 每个树共享的活节点数与子引用 | schema 和 array 各自有序释放；只有最后一个数组释放才关闭竞技场导出。 |

一个例子是 `+w:3` 的 `f` 子列：`child_of` 确认父子各只有一个节点，`check_column` 要求格式、非负长度和偏移以及所需缓冲满足条件，`holds_rows` 再核对子列覆盖。行偏移按 3 个分量计算并加上子偏移，交给视图的 `data` 是首个请求行的指针。转标成 `bf16` 时仍是一个三坐标子列，但宽度按每个分量 2 字节计算，类型标签也从 `f` 换到 `S` 加 `numkong.bf16`。两种安排都为了读同样的三元素几何；本层没有替调用者探测受支持的索引标量，几何通过与能否在索引上计算分开说。

输出的缓冲继续由竞技场持有，有两个根指的却是 C 堆上各自独立的节点数组。`export_column` 把局部 `nodes` 中的格式、缓冲与子节点位置写入这两个共享块。调用栈返回、临时格式和缓冲描述销毁后，已建立的根仍靠其回调关闭自己的子节点；不能把根说成仍附在这些局部描述上。`exported_schema_t` 与 `exported_array_t` 各自计活节点数，数组树最后关闭时才结束竞技场导出。消费者按标准移走子节点以后，关闭动作应作用于仍然有效的指针，不把临时描述或竞技场的下一次写入当作可利用之处。

## 怎么实现的

### 逐种数值类型与边界，而非按内存宽度靠猜

`usearch_keys_view_from_arrow` 的前置检查不少：输出槽与计数指针必须可用，输入 schema 与 array 若任一已释放，`format_of` 就给出空。对合法 `w:16` 键列，`check_column` 核对必需的缓冲数量，并拒绝字典编码、明确的空值或可能为空的未知空计数值。成功只返回 `data + offset` 与 stride，没有复制键字节。导出键时方向相反，格式改为生成的 `w:16` 并附 UUID 扩展标签；读取别的生产者提供的键列时，未带此标签也能得到键视图。

### 按行的入口区别常规向量与打包位串

`usearch_rows_view_from_arrow` 先在 `w:N` 的 `numkong.u1x8` 条件成立时走二进制分支；否则进入 `+w:N` 固定宽列表，用 `layout_of` 遍历 `scalar_layouts_k` 找匹配的条目，不调用运行时能力枚举。找到后，核对父子节点、长度和偏移，返回基址、步长、逻辑列数与对应标量。窄浮点或打包条目的类型由 `numkong.*` 标签确定，带未知同前缀标签的列不能默认当成同宽标量；其他项目的元数据按普通标量解释。索引是否编入对应计算核仍须单独检查。

### 变长记录同时使用列偏移与子列起点

序列的字节和形状的三坐标点集都由 offsets 分段。`usearch_tape_view_from_arrow` 将 `binary/utf8/list` 列接到 32 位 offsets，将对应 `large_*` 列接到 64 位 offsets，`data` 分别为字节串缓冲或子列的坐标缓冲。两种偏移都从父列的 `array->offset` 起算；三坐标的 `first_value` 另加固定宽列表子列与数值子列的偏移。转换器只返回这些起点与计数，结果不是重新打包的 Arrow array。检查 nullable 缓冲和空槽的是 `check_column`，而非外层的画图脚本或消费方。

### 导出前核对输出指针、布局与竞技场范围

有输出指针并不证明它来自这块竞技场。`exported_from` 先检查必需的指针，视图导出再核对布局、步长和缓冲区段；`arena_holds` 对空长度直接通过，非空区段查首尾是否在该竞技场内。它不负责逐字节核对数据真实性。键、行与命中需满足各自打包和连续存储的条件；tape 则可用末尾偏移确定元素数后核对数据区段。

### 输出类型描述是布局契约，不是列统计

向量导出可借出 `f32` 的 `+w:N` 列表，tagged `bf16` 仍标成 `S`，不因索引用另一种核就丢标签。`u1x8` 写为 `w:N` 定宽二进制并附 `numkong.u1x8`，没有子列。`tape.scalar` 为 `u8` 时写 `binary`，偏移计字节；对坐标则从尾偏移求出核可读的点数，按每点三个标量计算跨度。一个底层三坐标子列的 `length` 也随之确定，均在 `export_column` 建立节点之前。若请求的是形状而以 `u8` 取回，声明中的字节标量不携带完整的点几何。行读取先识别标量布局，再计算每个元素对应的字节数和逻辑列数。原生 `f64`、`f32`、`f16` 分别写为 `g`、`f`、`e`；`i8` 与 `u8` 分别为 `c` 与 `C`。`bf16` 用 `S` 和 `numkong.bf16`，更窄的浮点或打包整数用 `C` 及各自的标签。`i4x2`、`u4x2` 一个字节装两个分量，所以 Arrow 子列计字节而视图计逻辑列数。位打包的 `u1x8` 走独立二进制分支，导出宽度为视图列数除以八；未知标量或不完整元素不能当作该分发表项。

### 查询结果使用带距离的分段结构

取回的结果分段先经过 list 和 struct 两个节点，struct 下是键与分数两个子列。键标为 UUID，分数为 `f64`；这些字段和偏移由 `matches_nodes` 填充，再用调用传入的缓冲替换描述。导出不重新排序，因为节点直接指向查询已经写好的段。键 tape 只包含段与键，不包含分数；它和查询命中列不是可互换的输入格式。

### 设备类型由结果实际所在地决定

`arrow_device_of` 依竞技场里保存的执行器给出设备类型和序号。源码的 CPU 分支返回 `ARROW_DEVICE_CPU`；GPU 分支按厂商执行器类型映射到 CUDA、ROCm 或 Metal。`arrow.h` 将填入竞技场的 GPU 上传已清空与该调用的约定相连，并让导出不填 `sync_event`。这个字段不表示主机可以直接解引用 GPU 数据。`read_offset` 对 CUDA、ROCm 的尾偏移经驱动复制到主机；Metal 的共享内存可按主机路径读取。

### 两个释放树分开，一个导出保持到数组末节点

`export_column` 在 C 堆上创建 schema 节点和 array 节点，`live` 分别记录两棵树的引用。`release_exported` 在释放本节点前递归关闭仍有效的子节点，再减少共享计数；归零时先释放共享对象。对数组树，最后一份还调用 `usearch_arena_export_close`；schema 树归零不关闭竞技场导出。消费者可以先把子节点移走，随后分别关闭它们。

### 一层列桥不等于所有上层文件功能

头文件展开的接口与内部主机实现各有职责，不能只看某个 C 结构在头文件中出现，就保证所有外部数据或设备都可用在这套零复制通道上。键列读取只取相应长度、偏移与指针，因此也能形成指向设备缓冲的对应视图；它却不会替主机解释如何直接读取远端指针。阵列树需要实现创建节点、格式和释放回调，调用者再按标准取走和关闭。C Stream 则需生产者另行提供 `get_schema` 与 `get_next`，数组取得后仍要逐项释放。它跟本页输出树有相似的接口外形，但不是 USearch 免费附送的自动设备同步器。

<figure class="wiki-viz" data-viz="usearch-arrow-export-lifetime" data-kind="state-diff" data-title="一次导出从打开计数到最后数组释放"></figure>

### 各入口识别各行所列的格式

键、行和 tape 的读取函数各有格式分支，不能直接用同一份普通 Arrow 表预测所有索引输入。视图取得成功后，索引还要检查格式的几何和标量，不符合名字约定的列不会只靠成功取得指针而变得可用。查询结果可以导出成结构化的键与距离，也可以通过 key tape 导出搜索返回的键；两者所需的输入视图不同。

## 一次操作里数据怎么变

先看一个带行偏移的向量列：`usearch_rows_view_from_arrow` 读取它和子列的类型、宽度与偏移，返回包含 `data + offset`、`stride`、列数及标量的借用视图。它不改写原列，也不取得原数组的释放回调。索引随后在独立 arena 中写自己的结果；调用者不能把两者视作一块连续内存，或认为给指针套上 USearch 类型就延长了输入列的生命期。若本层数值视图中的标量不同于索引存储类型，引擎可能在边界转换；视图转换与引擎转换是不同步骤。

再做一次图查询导出：索引先将结果写入 arena。schema 起点和 device array 尚未全面填充，但导出内部先建立打开的保护，在成功返回前都保持。结果结构只需指向已经写入的 arena；其 typed view 必须与生成它的动词一致，原始匹配和键列对应的动词不同。导出之后，查询的调用已结束，但转换并不会再检查调用者后来做了什么，所以消费方依然不能把任意数组指针都当作本竞技场的合法输出。返回时 schema 和 device array 分别具有其树的生命周期；读取只能按类型规则，一旦宿主需要相邻数组就沿用标准消费 ABI。关闭 schema 可释放其树，最后一次关闭 array 才取消竞技场的保护。若是同等竞技场的另一调用，导出接口会在认领执行器前返回 `contended`，而 freeing 导出也保留内存；`usearch_arena_describe` 的声明不在这个拒绝范围内。`export_open` 先增加导出数，再检查是否已有持有的调用，发现持有时撤回自己增加的数。这个保护适用于本 arena 的调用，不能替代调用者管理已经借出的源列。输入侧借用没有这条导出保护，调用者仍须确保原列在所借视图使用期间有效。Schema 与 device array 的树各自关闭；不能因为父项已释放而忽略取走的子指针。对设备输出，应等消费方读完再关闭数组。若导出步骤失败，`exported_from` 关闭已经打开的导出且不把该次结果当作成功；调用者仍应按返回状态处理输出节点，不把未完整填充的结构当合法空列。

## 关键取舍

使用 Arrow 的优点是能直接描述已有列和图中输出的缓冲。输入视图依赖原列有效；输出结构依赖竞技场保留。节点关闭与源数据生命周期是不同责任：释放一次导出不会让它所借的源继续存在，释放 schema 也不结束 array 的保护。调用者应按各自入口的读写和同步规则使用这些指针。

## 边界与常见误解

工具层逐批处理列，有文件遍历、批次循环与缓冲管理；C 的列桥只做结构转换和释放。工具所用 Arrow writer 的布局规则不能直接移入这里的导出。两边表示类似的对象，调用条件并不相同。
- **不同入口检查同一列的方式不完全相同。** `usearch_keys_view_from_arrow` 检查 `check_column` 并拒绝负的空计数；`rows_view_from_arrow` 还要检查形状宽度的数字、父子偏移及覆盖。`tape_view_from_arrow` 才额外检查三坐标请求的固定子列。不会因为可读成行视图，就补上原始键的检查；反过来，tape 的 64 位偏移选择也不证明它所需的驱动访问已完成。

- **校验区间不等于逐字节核验。** `check_column` 检查长度、指针、缓冲数和空值字段；`holds_rows` 核对子列覆盖，`arena_holds` 看区段首尾是否落在竞技场内。长度为零可跳过区段检查，但转换仍需要合法的指针及数据类型。布局通过也不保证某一索引支持这个几何、标量或其成员。

- **数组和 schema 分开释放，设备数据还要在消费者使用完后释放。** 先关闭 schema 不会关闭数组树对竞技场的计数；递归释放也只表示当前树里的有效节点。消费者可以把子节点移走后再按标准关闭，不要把一个根关闭两次。C Device Data 的 `device_type`、`device_id` 由 `arrow_device_of` 给出，`sync_event` 为空是按该调用已清空上传的约定；不把它套到不同输入的生命期上。

本轮未实际构建或运行设备。上述分支依据源码和接口约定；实机上的同步、调用结果和性能仍需另行验证。

## 源码落点

入口契约见 [列桥头:类型、读取及导出状态](D:/opensource-repos/vector/usearch/c/usearch/arrow.h#L41-L152)。检查格式、缓冲并形成偏移视图可对照 [键与行转换](D:/opensource-repos/vector/usearch/src/arrow.cpp#L403-L453) 以及 [变长视图转换](D:/opensource-repos/vector/usearch/src/arrow.cpp#L456-L502)；导出布局参照 [scalar 布局与宽度表](D:/opensource-repos/vector/usearch/src/arrow.cpp#L108-L144) 和 [列表、键与命中节点](D:/opensource-repos/vector/usearch/src/arrow.cpp#L360-L399)。执行时看 [导出的打开、关闭与最终释放](D:/opensource-repos/vector/usearch/src/arrow.cpp#L234-L325)，设备标记看 [竞技场的设备解析](D:/opensource-repos/vector/usearch/src/lib.hpp#L1676-L1693)，保护阈值以 [竞技场导出和写入约定](D:/opensource-repos/vector/usearch/c/usearch/types.h#L1745-L1762) 为准。

## 参考

- [Apache Arrow C Data 规范](https://arrow.apache.org/docs/format/CDataInterface.html) 用于核对 Schema、Array 的释放与内存接口，不代替本仓的可用类型清单。
- [Apache Arrow C Device Data 规范](https://arrow.apache.org/docs/format/CDeviceDataInterface.html) 用于了解设备类型与缓冲；USearch 导出自身只承诺本文所述标记与保护。
- [USearch C 接口](https://github.com/unum-cloud/usearch/tree/main/c/usearch) 提供检出的标题与类型，版本支持以实际源码为准。

## 与主核 / AI 的关系

向量模型训练与 fetcher 经常使用列存，推理服务常在 CPU 或显存作物化。Arrow 桥把它们接到同一索引而不必先变换成解释器矩阵。真正有意义的零复制，必须连同设备位置、生命周期和标量身份一起传：随意先读后搬会让“快”的引用变成已重用的数据，错误标量会让近距离比较失去实际意义。工具入口除此之外还必须推导设备结果何时可保留，且纪录是否产生输入范围检查；这不是新增加一种向量相似度的算法。
