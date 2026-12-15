---
project: milvus
feature: packed-index-load-compat
title: PackedIndexLoad 与旧格式兼容加载
page_type: feature
schema_version: 2
refs:
  - path: internal/core/src/index/PackedIndexLoad.h
    symbols: [PackedPlanFn, PackedFinish, RunPackedIndexLoad, InspectPackedIndexFile]
  - path: internal/core/src/index/PackedIndexLoad.cpp
    symbols: [InspectPackedScalarIndex, InspectPackedIndexFile, AcquireMetadataLoadSlotAsync]
  - path: internal/core/src/index/IndexLoadInput.h
    symbols: [IndexFiles, LegacyIndexSource, PackedIndexSource, OpenedIndexSource, Directory, Metadata]
  - path: internal/core/src/index/LegacyIndexLoad.h
    symbols: [RunLegacyLoad, LegacyLoad]
  - path: internal/core/src/index/scalar/sort/SortedIndexLoader.cpp
    symbols: [PreparePackedState, Create, CheckNestedCompatible, LoadStorage, PlanPacked, ReadStringMeta, ReadNumericMeta, LoadStringState, LoadNumericState]
  - path: internal/core/src/index/scalar/sort/SortedIndexFormat.h
    symbols: [kStringVersion, kStringMagic, kNumRows, kLegacyNested, kNested, kVersion]
---

# PackedIndexLoad 与旧格式兼容加载

## 先讲个场景

一个升级过的集群里，老段和新段会长期共存：半年前的段是用老格式写的索引文件（一个字段拆成多个逻辑 entry 文件），新写的段用的是 V3 packed 格式（一个文件里打包目录、元数据与所有 entry）。查询节点加载索引时如果只认一种格式，老段要么查不了、要么得先重写一遍才能查——两者都不可接受。Milvus 的做法是让加载链从源头就认两种格式：同一个 family 的 loader，既能从 packed 源读，也能从 legacy 源读，最后产出同样可查询的索引对象。这就是本页的主题——新旧两种索引文件格式并存，加载器按格式选解码路径兼容历史段。

需要先把清单里"按文件头版本选加载路径"这句话校准到源码：真正的**格式分叉**不在 payload 文件头，而在 `IndexLoadRequest.source` 的形状——`IndexFiles` 携带的 `storage_config` 是 `PackedIndexStorageConfig` 还是 `LegacyIndexStorageConfig`，决定打开成 `PackedIndexSource` 还是 `LegacyIndexSource`。文件头里的版本（`kVersion` / `kStringVersion`）是在选定格式之后、family 的 `Create` 阶段校验的，不是用来"猜"走哪条路。本页按这个真实结构讲：入口按存储配置分叉，版本在分支内部校验，两条路解码出同样的数据。

<figure class="wiki-viz" data-viz="milvus-packed-format-fork" data-kind="flow-chart" data-title="按格式配置选加载路径的分支"></figure>

## 一句话职责

`PackedIndexSource` 与 `LegacyIndexSource` 把新旧的已打开源表达成同一个 `variant`，`RunPackedIndexLoad` 与 `RunLegacyLoad` 各自解码自己那一种源，`SortedIndexLoader` 在 `Create` 与 `LoadStorage` 两处按源类型分派，最终都产出同一个 `IndexPtr`。

## 机制是什么

### 格式分叉在源，不在 loader 内部

`OpenedIndexSource` 是 `LegacyIndexSource` 与 `PackedIndexSource` 的 `variant`。前者持一个 `shared_ptr<FileSource>` 与 `use_async` 布尔，描述老格式的逻辑 entry 文件；后者持一个 reader（`IndexEntryReader` 或 `AsyncIndexEntryReader`）与解析好的目录/元数据。选择哪一种由 `IndexFiles.storage_config` 的形状决定：packed 配置只有一个路径，legacy 配置可以有多文件布局。这个分叉发生在打开阶段、family 解码之前——loader 拿到的是"已经选好格式的源"，它不需要也不应该从内容猜格式。这样做的好处是路径清晰：老段的加载不会因为某个字段值碰巧像新格式头而误判。

### packed 源把目录与元数据前置

`PackedIndexSource` 的 `Directory()` 返回 reader 持有的 entry 位置目录，`Metadata()` 返回解析好的索引属性 JSON。`InspectPackedIndexFile` / `InspectPackedScalarIndex` 专门做"只打开目录与元数据、不读 payload"这一步：它断言只有一个文件且上下文有效，异步时先 `AcquireMetadataLoadSlotAsync` 拿元数据槽，打开输入流后交给 `AsyncIndexEntryReader::Open` 或 `IndexEntryReader::OpenAsync` 解析。这一步是阻塞边界，调用方自己决定同步还是异步执行。解析完成后，目录与元数据成为源的属性——family 的 `Create` 直接用它们准备状态，不必再读文件头。

### legacy 源保留逻辑 entry 视图

`LegacyIndexSource` 持的 `FileSource` 是老格式的逻辑 entry 源，各 family 从它按 entry 名读元数据与 payload。`RunLegacyLoad` 是对应的执行引擎：它用每次调用的 `LoadOptions` 与 `use_async` 调 family 提供的 `LegacyLoad` 解码器，成功与失败都复位源上下文。注释要求共享同一源的多个操作必须顺序执行——不像 packed 源那样把目录固化进 reader，legacy 源把解析职责留给 family。两条路径的抽象层次不同，但对上层 `IndexLoader::Load` 完全一致。

### 同一份数据，两种解码路径

`SortedIndexLoader::LoadStorage` 是新旧并存的集中体现：若源是 packed，调 `RunPackedIndexLoad`，传入 `PlanPacked` 与 `FinishPackedStorage<T>`；否则调 `RunLegacyLoad`，在回调里用 `LoadStringState` / `LoadNumericState` 读老格式内容，再 `LoadJsonExists` 补 JSON 存在性位图。两条路产出的都是 `SortedIndexStorage<T>`，对外行为一致。这意味着兼容不是"把老格式转成新格式再加载"，而是"同一语义的两种解码实现"——老段的加载速度可能与新段不同，但查询结果相同。

<figure class="wiki-viz" data-viz="milvus-packed-format-diff" data-kind="state-diff" data-title="同段新旧格式解码结果对比"></figure>

## 数据结构长什么样

### OpenedIndexSource 是格式的中立表达

`OpenedIndexSource` 把两种已打开源装进一个 `variant`，上层只传它、不关心内部是哪种。`IndexFiles` 则描述未打开的输入：上下文、路径列表、`storage_config`。packed 配置断言路径恰好一个，legacy 配置允许多个文件与不同布局。这个结构的重点是"格式一旦选定就固化在类型里"——后续所有分派都是 `std::get_if<PackedIndexSource>` / `std::get<LegacyIndexSource>` 这样的类型判断，而不是读几个字节再猜。

### PreparedState 收敛新旧元数据

`SortedIndexLoader::PreparedState` 统一保存 `params`（运行时参数）、`meta`（count、has_nested、nested、index_length）。packed 路径由 `PreparePackedState` 从元数据 JSON 读：`kNumRows` 必填、`kNested` 可选、`kIndexLength` 数值型必填；字符串型还要读 `kVersion` 并校验等于 `kStringVersion`，否则 `ThrowInfo(Unsupported, "unsupported sorted string version ...")`。legacy 路径则从 `FileSource` 用 `ReadStringMeta` / `ReadNumericMeta` 读出同样的元数据。两条路最后填进同一个 `PreparedState`——这是"解码结果一致"的结构保证。

### 格式常量集中在 SortedIndexFormat

`sort_format` 命名空间把新旧字段名与版本常量放在一起：`kIndexData`、`kIndexLength`、`kNumRows`（新）、`kLegacyNumRows`（老）、`kNested`（新）、`kLegacyNested`（老）、`kValidBitset`、`kIdxToOffsets`、`kVersion`、`kStringVersion = 1`、`kStringMagic`。新老字段名并列声明，让"旧字段叫什么、新字段叫什么"一眼可见；版本常量集中在一处，避免各 family 各写一份魔数。加载器读新字段用 `ReadRequiredIndexMeta`，读老字段用 `ReadOptionalPod` 并对缺省给默认值。

### 版本与缺省字段的对应

新格式把字段都写进元数据 JSON，缺失就是数据损坏（抛 `DataFormatBroken`）；老格式没有这些键，靠缺省补齐。典型例子是 nested 标志：`CheckNestedCompatible` 在 packed 路径读 `ReadPackedNested(packed->Metadata())`，在 legacy 路径读 `ReadOptionalPod<bool>(legacy.use_async, *legacy.source, kLegacyNested)`，老文件没有这个键时 `.value_or(false)`——即旧段默认非嵌套。`kStringVersion` 只在字符串型 packed 索引上校验；数值型 packed 索引没有版本号，靠 `kIndexLength` 与数据字节数的一致性校验格式。

### 老格式元数据从 entry 读，新格式从 JSON 读

两条路的元数据来源本质不同。legacy 路径的 `ReadNumericMeta` / `ReadStringMeta` 是从 `FileSource` 按 entry 名读二进制头——老格式当年把 count、index_length 写进各自的逻辑文件，加载时得逐个打开、解析。packed 路径的 `PreparePackedState` 则从 reader 已解析好的 JSON 直接取值，`ReadRequiredIndexMeta<size_t>` 要求键存在且类型匹配，否则抛错。这意味着同样的"count"字段，老段是二进制 Pod、新段是 JSON 数值；`PreparedState` 把它们收敛成同一个 `size_t`，上层的 `CheckCount` 只认统一后的字段。

### 字符串 payload 自带魔数校验

`SortedIndexReader.cpp` 的 `ParsePacked` 展示了 packed 字符串 payload 的自描述校验：它从数据尾部 8 字节读 `kStringMagic`（`0x5354524E47534F52`，即 ASCII "STRNG SORT"），与常量不符抛 `DataFormatBroken`；再从头部读 `unique_count`，并检查它不超过 int32 上限、偏移表字节数不越界。这与元数据 JSON 的版本校验是两道不同的门：JSON 的 `kVersion` 在 `Create` 阶段挡住不支持的格式版本，payload 的 `kStringMagic` 在 reader 解析阶段挡住损坏的字节内容。老格式字符串索引走 `LoadStringState` 的另一套解析，不经过这道魔数检查。

### 兼容是"语义一致"而非"布局一致"

把两条路并列看会发现它们连 entry 组织都不一样：packed 有 `kIndexData` / `kValidBitset` / `kIdxToOffsets` 三个独立 entry，legacy 则把对应信息放在老格式的逻辑文件里。但 `PreparedState` 之后的目标分配、reader 构造、能力声明完全相同。这就是兼容的真正含义——统一在语义层（`SortedIndexStorage<T>` 与 `DeriveCaps`），不统一在物理布局。若强行让老段布局向新段对齐，就得重写历史文件，那正是这套机制要避免的。

<figure class="wiki-viz" data-viz="milvus-packed-version-matrix" data-kind="matrix-grid" data-title="版本与字段缺省的对应格"></figure>

## 怎么实现的

### 第 1 步：从存储配置选格式

`LoaderEntry::Load` 经 `OpenIndexSource` 打开源。packed 路径断言一个路径，用 `MemFileManagerImpl` 开流并解析出 `IndexEntryDirectory` 与元数据 JSON，构造 `PackedIndexSource`；legacy 路径用 `V1RemoteSource::OpenAsync` 打开 `FileSource`，构造 `LegacyIndexSource`。这一步只读元数据，不读 payload，也没有任何 family 参数参与——格式选择在 family 之前完成。

### 第 2 步：family 的 Create 按源类型准备状态

`SortedIndexLoader::Create` 拿到已打开的源后分派：`std::get_if<PackedIndexSource>` 命中就调 `PreparePackedState(directory, metadata, options)`，从 JSON 读 count、nested、index_length 与 version；否则从 `LegacyIndexSource` 用 `ReadStringMeta` / `ReadNumericMeta` 读老格式元数据。两条路都填进 `PreparedState` 并做 `CheckCount`、`ResolveNested`。字符串型 packed 索引在这里校验 `kVersion == kStringVersion`，版本不符直接抛 `Unsupported`——此时还没读任何 payload，失败成本低。

### 第 3 步：兼容性检查也分两路

`CheckNestedCompatible` 判断持久化索引是否支持运行时要求的 nested 语义：packed 从元数据 JSON 读 `kNested`；legacy 用 `ReadOptionalPod<bool>` 读 `kLegacyNested`，缺失时默认假。这个函数是可选的 family 入口——`LoaderRegistry::Register` 用 `if constexpr (requires ...)` 探测 provider 是否实现它，实现才注册。老段没有新字段时靠缺省值参与判断，不会因为字段缺失就拒绝加载。

### 第 4 步：装载按源类型选引擎

`LoadTyped` 把源、选项、准备状态打包成一个 lambda，交给 `SingleCellIndexStorageTranslator` 与缓存槽。`LoadStorage` 在其中按源类型分派：packed 调 `RunPackedIndexLoad`，legacy 调 `RunLegacyLoad`。前者用 `PlanPacked` 生成 `IndexLoadPlan`，后者用 `LegacyLoad` 回调按 entry 读。两者都在各自的 `Finish` 函数里产出 `SortedIndexStorage<T>`。分派只发生一次，在装载入口；装载过程中不会再有格式判断。

### 第 5 步：PlanPacked 校验格式自洽

`PlanPacked` 是 packed 路径的格式守门人。它先检查辅助 entry 的完整性：字符串型缺 `kValidBitset`、数值型的 `kValidBitset` 与 `kIdxToOffsets` 不齐，都抛 `DataFormatBroken("sorted V3 auxiliary entries are incomplete")`。再核对数据字节数：数值型用 `CheckedMultiply(index_length, sizeof(IndexStructure<T>))` 算期望字节，与实际 `plaintext_size` 不符就抛 `DataFormatBroken`。随后分配目标：`enable_mmap` 时 `PlanSortedFile` 规划文件目标，否则按字符串/数值分别建 `std::vector<uint8_t>` 或 `std::vector<IndexStructure<T>>` 作为内存目标。

### 第 6 步：缺省字段在解码时补齐

老格式缺 `kLegacyNested` 时 `CheckNestedCompatible` 以假补齐；缺 JSON 存在性数据时 `LoadJsonExists` 用空投影处理。新格式缺必填字段则一律视为损坏。这种"老缺补默认、新缺报错"的非对称，是兼容策略的核心：老格式在当年写入时根本没有这些字段，不能因为升级就判它无效；新格式是自己声明要有这些字段，缺了就是写坏了。

### 第 7 步：两条路产出同一个索引

无论走哪条路，`LoadTyped` 最后都构造 `SortedIndex<T>`（必要时再用 `JsonPathIndex::FromStorage` 包装），返回 `IndexPtr`。上层查询看到的是同一个类型、同样的 `DeriveCaps` 能力声明——`predicate = true`、`pattern_match` 仅字符串为真、`exact = !nested`。兼容的终点是"调用方完全感知不到段来自哪个年代"：差异只在加载时的路径与速度，不在查询结果。

## 一次操作里数据怎么变

第一帧，段加载器要为两个 sealed 段加载 age 字段的 Sorted 索引。老段 A 的 `IndexFiles.storage_config` 是 `LegacyIndexStorageConfig`（多文件布局），新段 B 是 `PackedIndexStorageConfig`（单文件）。

第二帧，`OpenIndexSource` 对 A 用 `V1RemoteSource::OpenAsync` 打开 FileSource，返回 `LegacyIndexSource{FileSource, use_async}`；对 B 断言路径数为 1，用 `MemFileManagerImpl` 开流、`IndexEntryReader::OpenAsync` 解析出目录与元数据 JSON，返回 `PackedIndexSource`。

第三帧，`SortedIndexLoader::Create` 对 A 从 FileSource 调 `ReadNumericMeta` 读出 count 与 index_length；对 B 用 `PreparePackedState` 从 JSON 读 `kNumRows` 与 `kIndexLength`，若为字符串型再校验 `kVersion == kStringVersion`。两者填进各自的 `PreparedState`，字段值相同——这一刻两条路的数据表示已经合流。

第四帧，`CheckNestedCompatible` 检查 A 时读 `kLegacyNested`，老文件没有这个键，`value_or(false)` 得到"非嵌套"；检查 B 时读元数据的 `kNested`，得到同值。运行时若要求非嵌套，两个段都判定兼容。

第五帧，装载开始。A 走 `RunLegacyLoad`，在回调里 `LoadNumericState` 按老 entry 名读数据、`LoadJsonExists` 补存在性；B 走 `RunPackedIndexLoad`，`PlanPacked` 先核对辅助 entry 与数据字节数，再按 `enable_mmap` 选文件目标或内存目标，`ReadEntriesAsync` 读入字节。两条路的读写量不同，但目标内容一致。

第六帧，两个 `LoadStorage` 都返回内容相同的 `SortedIndexStorage<int64_t>`；`LoadTyped` 各自包成 `SortedIndex<int64_t>` 并返回 `IndexPtr`。段加载器把索引装进 age 字段，此后对 A 与 B 的查询走同一套 reader 与同一套能力声明——段的新旧对查询完全透明。

第七帧，假设 B 的元数据里 `kVersion` 被写成 2。`PreparePackedState` 在 Create 阶段就抛 `Unsupported`，payload 还没读、目标还没分配；段加载器把 B 标记加载失败，而 A 的加载不受影响。兼容机制把坏数据在最早、最便宜的位置拦住。

第八帧，换一个字符串型字段 `city` 看差异。老段 A 的字符串索引从 `FileSource` 用 `ReadStringMeta` 读元数据，走 `LoadStringState` 解析老格式内容；新段 B 的 packed 字符串 payload 在 `ParsePacked` 里先从尾部读 8 字节 `kStringMagic`，与常量不符即抛 `DataFormatBroken`，再校验 `unique_count` 与偏移表边界。两道校验位置不同，但都指向同一个目的：在 reader 使用字节之前确认格式没坏。

第九帧，两个段的 `city` 索引最终都返回 `SortedIndex<std::string_view>`，`DeriveCaps` 声明 `pattern_match = true`、`exact = !nested`。表达式层按能力声明选中它们做前缀或等值过滤，完全不知道 A 来自旧格式、B 来自新格式——这就是兼容对查询透明的终点。

第十帧，考虑 mmap 开关。新段 B 的 `PlanPacked` 在 `enable_mmap` 为真时用 `PlanSortedFile` 把 `kIndexData` 规划成文件目标；关掉则用 `std::vector<uint8_t>` 作为内存目标。老段 A 的 `RunLegacyLoad` 回调同样按选项选 mmap 或堆内存。两条路在"目标形态"上也保持一致——兼容贯穿到内存布局的选择层。

## 关键取舍

**按配置分叉 vs 按内容猜格式。** 用 `storage_config` 形状选路径，判断确定、成本低；代价是调用方必须提供正确的存储配置。若改成读文件头猜，老段的某个值可能碰巧与新格式魔数相同而误判——源码不冒这个险。

**老缺补默认 vs 新缺报错。** 老格式缺字段用 `value_or(false)` 补齐，新格式缺必填字段抛 `DataFormatBroken`。代价是两条路径的校验逻辑不同、要分别维护；收益是升级不需要重写历史段，同时新写入的格式仍受严格校验。

**元数据前置 vs 随用随读。** packed 源把目录与元数据解析进 reader，`Create` 直接读；legacy 源每次从 FileSource 读元数据。前者快且确定，后者省去一次前置解析。两条路并存正是兼容的代价——抽象统一在 `PreparedState`，而非统一在源。

**失败早暴露 vs 宽容继续。** 版本不符在 Create 阶段抛错，数据尺寸不符在 PlanPacked 阶段抛错，都不等到查询时才发现。代价是老段若元数据损坏就直接加载失败；收益是错误定位在加载处，不会污染查询结果。

## 边界与常见误解

- **误解一：加载器读文件头猜新旧格式。** 不。格式由 `IndexFiles.storage_config` 的形状决定，在 `OpenIndexSource` 阶段就分叉成两种 `OpenedIndexSource`；文件头版本是在分支内部校验的。
- **误解二：兼容是把老格式转成新格式再加载。** 不是。`RunLegacyLoad` 与 `RunPackedIndexLoad` 是两条独立的解码路径，产出同一个 `SortedIndexStorage<T>`；没有中间转换步骤。
- **误解三：老段缺 nested 字段就拒绝加载。** 不。`CheckNestedCompatible` 用 `ReadOptionalPod` 读 `kLegacyNested`，缺失时 `value_or(false)` 当作非嵌套。
- **误解四：所有 packed 索引都校验 `kStringVersion`。** 不。只有字符串型 packed 索引校验；数值型靠 `kIndexLength` 与数据字节数的一致性校验。
- **误解五：新旧格式的查询结果不同。** 不。两条路产出同类型、同 `DeriveCaps` 的索引；差异在加载路径与速度，不在命中语义。
- **误解六：packed 源可以并发使用。** 不。`PackedIndexSource` 前置条件要求选中的 reader 非空且不被并发使用；legacy 源也要求共享它的操作顺序执行。
- **误解七：新格式缺辅助 entry 还能降级加载。** 不能。`PlanPacked` 检查 `kValidBitset` / `kIdxToOffsets` 完整性，不齐直接抛 `DataFormatBroken`。
- **误解八：字符串 payload 的魔数与元数据版本是同一道校验。** 不是。`kVersion` 在 Create 阶段校验格式版本，`kStringMagic` 在 `ParsePacked` 解析 payload 时校验字节内容；前者挡不支持的版本，后者挡损坏的数据，位置与作用都不同。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/core/src/index/PackedIndexLoad.h` | `RunPackedIndexLoad` / `InspectPackedIndexFile` | packed 源的规划、读 entry 与元数据前置检查 |
| `internal/core/src/index/IndexLoadInput.h` | `OpenedIndexSource` / `LegacyIndexSource` / `PackedIndexSource` | 新旧已打开源的中立表达 |
| `internal/core/src/index/LegacyIndexLoad.h` | `RunLegacyLoad` | 老格式源的解码执行引擎 |
| `internal/core/src/index/scalar/sort/SortedIndexLoader.cpp` | `Create` / `LoadStorage` / `PlanPacked` | 三处分派：准备、装载、格式自洽校验 |
| `internal/core/src/index/scalar/sort/SortedIndexFormat.h` | `kStringVersion` / `kLegacyNested` / `kNested` | 版本与新老字段名常量 |

## 参考

- [Milvus 源码：PackedIndexLoad.h](https://github.com/milvus-io/milvus/blob/master/internal/core/src/index/PackedIndexLoad.h)：packed 加载入口与元数据检查。
- [Milvus 源码：SortedIndexLoader.cpp](https://github.com/milvus-io/milvus/blob/master/internal/core/src/index/scalar/sort/SortedIndexLoader.cpp)：新旧两条解码路径与分派点。
- [Milvus 源码：SortedIndexFormat.h](https://github.com/milvus-io/milvus/blob/master/internal/core/src/index/scalar/sort/SortedIndexFormat.h)：新/旧字段名与版本常量。

## 与主核 / AI 的关系

主核（`engine/db/`）升级文件格式时同样面对"老页与新页共存"的问题，这里的做法提供了三条可对照的经验。

1. **格式选择在入口、不在中途。** `OpenIndexSource` 按存储配置一次选好源类型，后续分派都是类型判断；主核读页时也应在打开处定版本，避免读到一半才发现格式不对。
2. **兼容的非对称性要显式。** 老字段缺失补默认、新字段缺失报错，这条规则写在 `value_or(false)` 与 `ThrowInfo(DataFormatBroken)` 里；AI 生成时容易把两边写成同一种校验，反而破坏兼容。
3. **元数据统一在中间表示。** 新旧源把元数据填进同一个 `PreparedState`，上层只读它——这是"调用方感知不到格式差异"的结构前提。
4. **失败定位在加载处。** 版本与尺寸不符都在 Create / PlanPacked 阶段抛错，不拖到查询时；主核的页面校验也应遵循同样的早失败原则。
5. **不照抄清单措辞。** 清单写"按文件头版本选加载路径"，实仓是"按存储配置选格式、版本在分支内校验"；回源码确认再用词，是把文档写准的唯一办法。
