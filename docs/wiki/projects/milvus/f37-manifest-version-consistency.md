---
project: milvus
feature: manifest-version-consistency
title: 段版本与清单 ManifestSupplier 的一致性：按清单版本加载段文件
page_type: feature
schema_version: 2
refs:
  - path: internal/datacoord/manifest_supplier.go
    symbols: [GetPublishedManifestPaths]
  - path: internal/storagev2/packed/ffi_common.go
    symbols: [ManifestJSON, MarshalManifestPath, UnmarshalManifestPath, CommittedManifestPath, CompareManifestPath, SameManifestPath, ManifestPathKey]
  - path: internal/views/qviews/builder.go
    symbols: [QueryViewAtCoordBuilder, segmentManifestVersions, Build]
  - path: internal/querynodev2/qnview/segment_resource_manager.go
    symbols: [Acquire, segmentBinding, readMatchesBinding, validateSnapshot, prepare, SameManifestPath]
  - path: internal/datacoord/query_view_segment_load_info.go
    symbols: [getQueryViewSegmentLoadInfo, packQueryViewManifestIndexes]
  - path: internal/datacoord/services_sn_query.go
    symbols: [GetStreamingNodeQueryViewResources, dataViewShardSegmentIDs]
---

# 段版本与清单 ManifestSupplier 的一致性：按清单版本加载段文件

## 先讲个场景

StorageV3 段不再把"这个段由哪些文件组成"写进一堆分散的 binlog 路径字段里，而是交给一个清单（manifest）：一个版本号加上一个基路径，版本号每次提交加一，对应一组完整的列组、增量日志、索引与统计文件。问题随之而来：DataCoord 刚提交完版本 7，QueryCoord 发布的 QueryView 还带着版本 6，QueryNode 本地缓存的是版本 5——三方各持一个版本号，谁来保证节点不会把版本 5 的旧列组配上版本 7 的新索引？

Milvus 的做法是让清单版本成为一等公民，沿三层传递：DataCoord 用 `GetPublishedManifestPaths` 对外快照当前所有活跃段的清单路径；QueryCoord 把每个段的清单版本塞进 QueryView 的 `SegmentManifestVersions` 数组随视图发布；QueryNode 的 `SegmentResourceManager` 把版本绑到段资源上，加载前先校验清单已提交，读的时候再比对版本。版本不够新就等，版本相同就复用缓存，版本变了才换文件。这一页讲的就是这条"清单供应 → 版本发布 → 节点按版本加载"的一致性链。

清单里"每个段的版本由清单供应者统一发布"这句话在源码里要落准：DataCoord 侧并没有一个叫 `ManifestSupplier` 的类型，真正对外发布清单路径的是 `Server.GetPublishedManifestPaths`；节点侧的版本绑定发生在 `SegmentResourceManager.Acquire`；版本值的语义则编码在 `packed.ManifestJSON` 里。页面按这些真实落点写。

## 一句话职责

把每个 StorageV3 段的文件集合收束到一个带版本号的清单路径上，由 DataCoord 快照发布、随 QueryView 把版本传到 QueryNode，节点按绑定版本校验、打开与复用清单，从而保证一次加载拿到的永远是一组版本一致、不会半新半旧的段文件。

## 机制是什么

### 它解决什么

**第一，用版本号把"一组文件"变成不可分割的单元。** `ManifestJSON` 只有三个字段：`ManifestVersion`（版本，`ver`）、`BasePath`（基路径，`base_path`）、`Size`（清单对象字节数，`size`，可选）。`MarshalManifestPath` 把这个结构编码成一个 JSON 字符串当作清单路径，`UnmarshalManifestPath` 解回来。版本随每次提交加一，所以"版本 7 的清单"唯一确定一组文件——要么整组都在，要么整组不在，不存在"半套文件"。

**第二，把版本随视图发布，而不是让节点各自去查。** QueryView 的每个 partition 带一个与 `SegmentIds` 对齐的 `SegmentManifestVersions` 数组。`qviews.Builder` 在读 DataView 时把版本收进 `segmentManifestVersions` map，构建 QueryView 时再按段顺序写回数组。节点拿到的是"这一版视图里，段 101 用版本 5、段 102 用版本 6"的明确指令，不需要自己猜。

**第三，让节点的加载与读取都对齐到绑定版本。** `SegmentResourceManager.Acquire` 为每个段建 `segmentBinding`，把视图里的版本记进 `b.manifest`。`prepare` 前先 `validateSnapshot` 校验清单是已提交的 StorageV3 清单（版本必须大于 0），再打开清单放进 context，最终加载。读的时候 `readMatchesBinding` 要求 `read.manifest >= b.manifest`——节点的清单版本不能比绑定要求的更旧。

### 它不解决什么

- **不做文件级锁。** 一致性靠版本单调与 fail-fast 校验，不靠给每个文件加锁；旧版本文件可能仍存在，靠 GC 回收（见 f36）。
- **不由节点决定何时升级。** 升级时机由 QueryCoord 发布新视图驱动，节点只是被动跟随绑定版本。
- **不保证所有段同版本。** 每个段有自己的版本，视图里各段可以不同；一致性只要求"单个段的文件集合与它的版本一致"。
- **不替代索引权限判定。** 清单里的索引是否可用于查询还要经过 `packQueryViewManifestIndexes` 的定义/任务匹配，版本一致只是前提。

### 上下游是谁

- **上游**：各压缩/写入任务通过 `CommitManifestUpdates` 提交新版本；`Server.GetPublishedManifestPaths` 把活跃段清单路径快照给预温等组件。
- **中游**：DataCoord 把段版本写进 DataView，`qviews.Builder` 转成 QueryView 的 `SegmentManifestVersions`。
- **下游**：`SegmentResourceManager` 按版本绑定、校验、加载与复用；`packed` 的 manifest 读取 API 按版本打开文件集合。

<figure class="wiki-viz" data-viz="milvus-manifest-version-graph" data-kind="graph-relate" data-title="清单版本到段文件集合的指向关系"></figure>

## 数据结构长什么样

### ManifestJSON：一个版本指向一组完整文件

`ManifestJSON` 的 `ManifestVersion` 是清单的修订号，`BasePath` 是所有文件共享的目录前缀，`Size` 记录清单对象自身的字节大小（读的时候可跳过向存储询问大小，不参与版本身份）。`MarshalManifestPath(basePath, version)` 把三者编成字符串；`CommittedManifestPath` 在提交时用 `commitTransaction` 返回的 version 与 size 生成最终路径，本地存储不记 size。`UnmarshalManifestPath` 返回 `(basePath, version, error)`。这组函数让清单路径本身携带版本，节点拿到路径就已经知道它指向第几版——不需要额外字段。

### 版本的比较与同一性

`CompareManifestPath(a, b)` 先解出两者的 basePath 与 version：basePath 不同直接报内部错误，版本相同返回 0，否则按大小返回 -1/1。`ManifestPathKey(path)` 把同一修订的不同拼写（JSON 键顺序不同、带了可选 size 字段）归一成同一个 key，`SameManifestPath(a, b)` 用 key 判断两个路径是否指向同一修订。这个设计很关键：路径的文本可能因为可选字段而变化，但"是不是同一版文件"必须按规范化后的身份判断。节点缓存复用用的正是 `SameManifestPath`，不是字符串相等。

### QueryView 的 SegmentManifestVersions：与段 ID 对齐的版本数组

QueryView 的每个 partition 里有 `SegmentIds` 与 `SegmentManifestVersions` 两个数组，下标一一对应。`qviews.Builder` 用 `segmentManifestVersions map[int64]int64` 暂存"段 ID → 版本"，`Build` 时按 partition 的段顺序 append 出来。`segment_selection.go` 在裁剪段时同步裁剪版本数组，保证筛选后仍对齐。节点侧 `Acquire` 用 `i < len(partition.GetSegmentManifestVersions())` 取第 i 个段的版本——数组短于段列表时版本留 0，表示没有明确版本要求（例如 legacy V2 段）。

### segmentBinding 与 preparedSegmentRead

`segmentBinding` 把段资源绑到某个视图：`view`、`resource`、`partitionID` 与 `manifest`（版本 int64）。`preparedSegmentRead` 是已经准备好的读取状态，含 `snapshot`、`schema`、`load`、`manifest` 等字段。`readMatchesBinding(read, b)` 决定一次准备好的读取能否服务某个绑定：当 `b.manifest == 0` 时要求 snapshot 与索引完全 proto 相等；否则要求 schema 版本与 load 版本匹配，并且 `read.manifest >= b.manifest`——读的清单版本至少和绑定要求一样新，才能安全复用。

### validateSnapshot：加载前的清单准入校验

`validateSnapshot` 检查 `SegmentLoadInfoSnapshot`：集合/段 ID 必须一致；`UnmarshalManifestPath` 必须成功且 `version > 0`、存储版本是 `StorageV3`（legacy V2 段允许空 manifest 路径例外）；若带 `ManifestIndexes` 则不允许 legacy V2 或 L0 段；还要求 `TransformStartAfterTimetick != 0`，否则报"没有可认证的 transform 回放位点"。这几道检查把"清单还没提交好"的段挡在加载门外，防止读到半成品。

### 提交侧的版本推进：路径即版本

提交侧与加载侧共用同一套路径编码。一次提交先以基准清单路径为起点，把列组、增量日志、索引等改动写成一个新修订，再由 `CommittedManifestPath(basePath, version, size, storageType)` 编码出新路径——版本严格加一，size 只有远程存储才记录。若本次更新没有实质变化，返回的仍是基准路径本身，版本不推进。这个"没变化就不推进版本"的约定是加载侧缓存复用能成立的前提：版本号只在文件集合真的变了时才变，`SameManifestPath` 才能用它判断两段是否指向同一组文件。反过来，`CompareManifestPath` 在 basePath 不同时直接报错，保证版本比较只在同一个段的修订序列上做——跨段比版本没有意义。

<figure class="wiki-viz" data-viz="milvus-manifest-version-diff" data-kind="state-diff" data-title="清单升级前后节点加载集合的差异"></figure>

## 怎么实现的

### 第一步：DataCoord 快照已发布的清单路径

`Server.GetPublishedManifestPaths` 先查 ctx 与服务健康状态，`s.meta` 为空则报未就绪。然后遍历 `s.meta.Segments.GetSegments()`，跳过不健康的段、导入中段、不可见段与 manifest 路径为空的段，把其余段的 `GetManifestPath()` 收进切片。注释强调它枚举的是活跃段引用而不是快照引用——受快照保护的已删除段会被过滤掉。返回结果交给调用方（如 Talon 预温）自己去做 stat 与解析。这个函数是"清单供应者"这一角色在源码里的真实落点。

### 第二步：把清单版本编码进路径

各任务提交清单后，用 `commitTransaction` 拿到新版本号与 size，经 `CommittedManifestPath(basePath, version, size, storageType)` 生成路径。远程存储记录 size、本地不记；路径本身是 JSON 字符串，`MarshalManifestPath` 与 `UnmarshalManifestPath` 负责收发。节点拿到 `SegmentLoadInfo.ManifestPath` 后 `UnmarshalManifestPath` 就能得到版本号，无需再查元数据。

### 第三步：版本随 DataView 与 QueryView 发布

段版本写进 DataView 的 partition，再经 `qviews.Builder` 转成 QueryView 的 `SegmentManifestVersions`。`Build` 把 map 里的版本按段顺序写进数组；`segment_selection.go` 在裁剪段时同步裁剪版本。这样每个 QueryView 都自带"每段用哪个清单版本"的完整指令，发到 QueryNode 后无需二次查询。

### 第四步：Acquire 把版本绑到段资源

`SegmentResourceManager.Acquire` 先 `cloneAcquireSegments` 并建 `viewResources`，调 `buffer.Bind` 只注册内存里的范围归属、不做 I/O。然后遍历视图 partition 的每个段：取或建 `segmentResource`，建 `segmentBinding` 并把该段的清单版本写进 `b.manifest`，登记到 `v.bindings` 与 `r.bindings`，`r.wakeLocked()` 唤醒资源就绪检查。绑定先全部完成，再由 goroutine 异步 `prepareView`——注释明确绑定阶段不能做 I/O，必须赶在 Close 的 drain 之前完成归属记账。

### 第五步：validateSnapshot 挡住未提交的清单

`prepare` 之前先校验快照：ID 对齐、`UnmarshalManifestPath` 成功、版本大于 0、存储版本是 V3（legacy V2 例外）、`ManifestIndexes` 与段级别兼容、有 transform 回放位点。任何一条不满足就返回错误，段不会被加载。这道闸保证节点不会去打开一个版本为 0 的占位清单，也不会把索引清单解析用在不支持的段上。

### 第六步：prepare 打开清单并放进 context

`prepare` 克隆 `snapshot.LoadInfo`，对 V3 且非 L0、非外部表的段调 `m.openManifest(ctx, path, config)` 打开清单，用 `defer manifest.Close()` 保证释放，再 `ctx = packed.WithLoadManifest(ctx, manifest)` 把清单放进 context 供后续读列组使用。若视图带 `ManifestIndexes`，`resolveQueryViewManifestIndexes` 用打开的清单解析索引路径写回 `info.IndexInfos`；否则按集合当前索引定义过滤掉不再选中的索引。

### 第七步：sameManifest 与缓存复用

`prepare` 在 `r.bases` 里找可复用的 base：条件是 `candidate.segment.TransformStartAfterTimeTick() <= info.GetTransformStartAfterTimetick()`，并且 `packed.SameManifestPath(candidate.snapshot.LoadInfo.GetManifestPath(), info.GetManifestPath())`（外部表必须同修订才共享，普通段则行数相同即可）。找到 base 后再找对应的 read 作为 `reuse`。这就是"未变段复用缓存、只换变化段"的实现：版本相同的段不重新加载，版本变了才走 `m.loader.Load`。

### 第八步：readMatchesBinding 保证读不回退

读路径上 `readMatchesBinding` 比对 prepared read 与 binding：绑定版本为 0 时要求 snapshot 与索引 proto 完全相等；否则要求 schema 版本、load 版本匹配，且 `read.manifest >= b.manifest`。最后这个不等式是防止"读到旧版本"的核心——节点的缓存版本可以比绑定更新（例如预加载了更新的清单），但不能更旧。若条件不满足，资源会被重新准备，而非拿旧文件应付查询。

### 第九步：清单索引的打包与可用性判定

`getQueryViewSegmentLoadInfo` 在构造 SegmentLoadInfo 时，把 `QueryViewManifestIndexes` 一并带上；`packQueryViewManifestIndexes` 用同一份 pinned inventory 与任务集合，把清单里的索引按定义挑出来。版本一致性是索引可用的前提——只有打开了正确版本的清单，`resolveQueryViewManifestIndexes` 才能解析出与这一版文件集合匹配的索引路径；否则就会拿旧索引配新数据。

<figure class="wiki-viz" data-viz="milvus-manifest-version-catchup" data-kind="flow-chart" data-title="节点清单版本落后于绑定时的补齐分支"></figure>

## 一次操作里数据怎么变

看一个最小实例：集合有段 101、102；视图 v1 要求 101 用清单版本 5、102 用版本 3；节点本地已有 101 的版本 5 缓存，102 只有版本 2 的旧缓存。随后 DataCoord 提交 102 的版本 4 并发布视图 v2。

| 步 | 动作 | 数据形态 | 说明 |
|---|---|---|---|
| 0 | DataCoord 提交 | 101 清单 v5、102 清单 v4 | `CommittedManifestPath` 生成带版本的路径 |
| 1 | 发布视图 | `SegmentManifestVersions=[5,4]` | 版本随 QueryView 下发 |
| 2 | `Acquire` | 101 binding.manifest=5、102=4 | 只登记，不做 I/O |
| 3 | `validateSnapshot(101)` | v5 已提交、V3 | 通过准入 |
| 4 | `prepare(101)` | `SameManifestPath(缓存 v5, v5)` 为真 | 复用缓存，不重新加载 |
| 5 | `validateSnapshot(102)` | 缓存是 v2，绑定要 v4 | 进入补齐分支 |
| 6 | `openManifest(v4)` | 清单放入 context | 打开正确版本的文件集合 |
| 7 | `m.loader.Load(102)` | 加载 v4 的列组与索引 | 旧 v2 缓存被替换 |
| 8 | `readMatchesBinding` | `read.manifest=4 >= binding=4` | 读路径放行 |

视图里的版本数组是与段 ID 按下标对齐的，第 1 步发布的就是 `[5,4]` 这样的序列。`Acquire` 取第 i 个段的版本时只按位置读数组，不按段 ID 建映射——因此 `segment_selection.go` 在裁剪段时必须同步裁剪版本数组，否则裁剪后下标错位，段 102 就会拿到段 101 的版本。这个对齐约束很容易被忽略，却是版本随视图下发能正确工作的前提：数组短于段列表时对应位置留 0，表示该段没有明确版本要求。

第 4 步与第 7 步的对比是全页的关键：同样一次视图发布，101 因为版本没变直接命中缓存，102 因为版本落后被重新加载。"增量升级省在不重读"不是一句口号，而是 `SameManifestPath` 与 `readMatchesBinding` 两个判定共同保证的——前者决定加载阶段能否复用，后者决定读阶段能否放行。

第 5 步的补齐分支值得细看：即便节点本地有 102 的旧缓存，`validateSnapshot` 与 `SameManifestPath` 也不会让它蒙混过关。旧版本 v2 的 base 与 v4 的 base 相同但版本不同，`SameManifestPath` 返回 false，找不到可复用的 base，于是走完整加载。这保证短暂的版本不一致不会读到旧半成品——节点要么等到 v4 清单就绪并完成加载，要么保持 102 不可读，绝不会拿 v2 的文件回答针对 v4 的查询。

第 8 步的不等式还留了一个巧妙的余地：如果节点因为预加载而持有比绑定更新的版本（例如 read.manifest=6、binding=4），`readMatchesBinding` 同样放行。这是安全的——更新的清单是旧清单的超集或演进，读它不会读到被绑定版本排除的半成品；反向的"读更旧"才危险。版本单调性在这里成了可用性的来源。

## 关键取舍

**源码事实：** 清单版本编码在 `ManifestJSON.ver` 里随路径下发；`SegmentManifestVersions` 与段 ID 数组对齐；`validateSnapshot` 要求版本大于 0 且为 V3；`readMatchesBinding` 要求 `read.manifest >= b.manifest`；缓存复用用 `SameManifestPath` 按规范化身份判断，不是字符串相等。

**架构推论：**

- 把版本编进路径而不是单独字段，让"拿到路径就知道版本"，代价是路径是 JSON 字符串，必须靠 `ManifestPathKey` 规范化才能比较。
- 版本随视图批量下发，节点无需逐段查询元数据，代价是数组必须与段 ID 严格对齐，裁剪时要同步处理。
- 读侧允许"更新"拒绝"更旧"，用版本单调换可用性，代价是依赖所有提交都严格递增版本号。

## 边界与常见误解

- **误解一：源码里有 `ManifestSupplier` 类型。** 没有。对外发布清单路径的是 `Server.GetPublishedManifestPaths`；节点侧版本绑定在 `SegmentResourceManager.Acquire`。
- **误解二：所有段必须同一清单版本。** 不。每个段独立持有版本，QueryView 的版本数组各段可以不同。
- **误解三：版本相同的清单路径一定字符串相等。** 不。可选 `size` 字段与 JSON 键顺序会让文本不同，`SameManifestPath` 按规范化 key 判断。
- **误解四：清单版本为 0 的段也能加载。** 不（legacy V2 空路径例外）。`validateSnapshot` 要求已提交的 V3 清单且版本大于 0。
- **误解五：节点缓存版本比绑定新会被拒绝。** 不。`readMatchesBinding` 用 `>=`，更新版本放行；只有更旧才重新准备。
- **误解六：清单版本一致就等于索引可用。** 不。还要经 `packQueryViewManifestIndexes` 按索引定义与任务挑选，版本一致只是前提。
- **误解七：Acquire 阶段就打开清单做 I/O。** 不。Acquire 只做内存归属登记，打开清单发生在异步 `prepare`，注释明确要求绑定先于 drain 完成。
- **误解八：裁剪段时可以只动段 ID 数组。** 不。`SegmentManifestVersions` 与段 ID 按下标对齐，裁剪段必须同步裁剪版本数组，否则版本会错配到别的段。
- **误解九：`ManifestPathKey` 会把外部表路径也当清单规范化。** 不。它只对以 `{` 开头且能解出非空 basePath 的路径做规范化，其他路径原样返回。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/datacoord/manifest_supplier.go` | `GetPublishedManifestPaths` | 快照发布活跃段清单路径 |
| `internal/storagev2/packed/ffi_common.go` | `ManifestJSON` / `MarshalManifestPath` / `SameManifestPath` | 版本编码与同一性判定 |
| `internal/views/qviews/builder.go` | `segmentManifestVersions` | 把段版本写进 QueryView 数组 |
| `internal/querynodev2/qnview/segment_resource_manager.go` | `Acquire` / `readMatchesBinding` / `prepare` | 版本绑定、准入校验与缓存复用 |
| `internal/datacoord/query_view_segment_load_info.go` | `getQueryViewSegmentLoadInfo` | SegmentLoadInfo 携带清单索引 |

## 参考

- [Milvus ManifestSupplier 源码](https://github.com/milvus-io/milvus/blob/master/internal/datacoord/manifest_supplier.go)
- [Milvus 清单路径编解码源码](https://github.com/milvus-io/milvus/blob/master/internal/storagev2/packed/ffi_common.go)
- [Milvus SegmentResourceManager 源码](https://github.com/milvus-io/milvus/blob/master/internal/querynodev2/qnview/segment_resource_manager.go)

## 与主核 / AI 的关系

主核 `engine/db/` 用 fsync 后的 LSN 与 catalog 提交点保证"页面版本与日志一致"，Milvus 用单调清单版本与视图发布保证"文件集合与绑定一致"，两者都是把一致性收敛到一个可比较的单调量上。区别是主核靠事务把页面与 catalog 原子提交，Milvus 靠 fail-fast 校验与缓存复用在分布式节点间达成最终一致。

对 agent 工程有三条可搬用的经验：其一，把一组资源的身份编码成一个单调版本号，让消费者拿到版本号就知道整组状态，避免半新半旧；其二，版本随控制面指令批量下发，数据面只做校验与复用，不各自查询；其三，读侧用"允许更新、拒绝更旧"的不等式，把版本单调性直接转成可用性。
