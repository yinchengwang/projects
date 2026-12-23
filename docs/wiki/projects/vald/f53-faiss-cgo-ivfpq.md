---
project: vald
feature: faiss-cgo-ivfpq
title: Faiss 的 Cgo 封装：用窄接口承接两种索引与两种度量
page_type: feature
schema_version: 2
refs:
  - path: internal/core/algorithm/faiss/faiss.go
    symbols: [Faiss, faiss, gen, toSearchResult, Train, SaveIndexWithPath, Search]
  - path: internal/core/algorithm/faiss/option.go
    symbols: [WithMethodType, WithMetricType, WithM, WithNbitsPerIdx, WithDimension]
  - path: internal/core/algorithm/faiss/Capi.cpp
    symbols: [faiss_create_index, faiss_create_index_ivfpq, faiss_create_index_binaryivf, faiss_search_binaryivf, faiss_free]
  - path: internal/core/algorithm/faiss/Capi.h
    symbols: [FaissStruct, faiss_create_index, faiss_search]
  - path: pkg/agent/core/faiss/service/faiss.go
    symbols: [New, initFaiss, CreateIndex, Search, Train, core]
  - path: internal/config/faiss.go
    symbols: [Faiss]
---
# Faiss 的 Cgo 封装：用窄接口承接两种索引与两种度量

## 先讲个场景

你准备在 Go 服务里接 Faiss：手上有维度、聚类数和度量名称，想先建一个空索引，训练一批样例，再加入带编号的向量，最后查询。直接找上游库会看到多种索引类、构造方式和持久化入口；vald 的接口没有照搬这些名字，只保留七个方法。一个需要先弄清的细节是：配置里允许写二值方法，也允许写内积或 L2，但这两个选项不是任意排列都能让底层得到你想象的组合。理解小封装，不只是知道该调用 `Add`，还要知道哪些参数由 Go 保存、哪些在构造时传下去，以及返回错误由谁判定。若第一次查询返回空，调用者常会怀疑连错方法或度量不匹配；其实也可能是索引没有训练、对象尚在别处等待提交，或返回是没有有效标签的空前缀。若查询报错，也可能是跨越 C 接口时的长度或异常处理。需要先分清层次：Go 是否已经建好句柄，C 分派是否还保留了你配置的度量，查询参数由上层还是底层决定。下面从一次构造和一次检索入手，区分这些责任，再看什么时候应当直接调核心接口，什么时候应当使用服务。

## 一句话职责

`internal/core/algorithm/faiss` 把固定形态的索引操作译成 `FaissStruct` 句柄上的 CAPI 调用，并以切片和 error 返回结果；它选择显式的 IVFPQ 或二值实现，不承担 agent 的队列提交、UUID 映射或自动训练策略。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-faiss-capi-layers" data-kind="arch-layers" data-title="从 agent 服务到 Faiss 对象：Go 持参数，CAPI 持语义"></figure>

**Go 侧。** `Faiss` 接口列为 `SaveIndex`、`SaveIndexWithPath`、`Train`、`Add`、`Search`、`Remove`、`Close`。七个方法围绕已建索引，没有暴露任意算法类别、构造器工厂或 C++ 对象。`faiss` 结构用 `st *C.FaissStruct` 指到 C 状态，自身配置保存维度、聚类数、子量化器数、每码位数、方法、度量和路径。`New` 走 `gen(false, opts...)`，`Load` 调用 `gen(true, ...)`，二者共用选项解析；能否加载与能够创建不是两种索引类型。

**C 侧。** `Capi.h` 定义 `FaissStruct`，含 `faiss_quantizer` 与 `faiss_index` 两个不透明指针。`faiss_create_index` 只认识两种内部方法；其分派入口带度量参数，IVFPQ 分支才把度量传给 `faiss_create_index_ivfpq`，二值分支用 `faiss_create_index_binaryivf(d*8, nlist)`。二值分支不接度量，也不把 `m` 与 `nbits_per_idx` 传下去。它们留在 Go 结构里不等于每个分支都使用它们。

<figure class="wiki-viz" data-viz="vald-faiss-method-metric" data-kind="matrix-grid" data-title="方法、选项与 CAPI 实际收到的参数"></figure>

**进入库内部。** IVFPQ 用 `faiss::IndexFlat` 作量化器，度量决定该量化器的类型，再构造 `faiss::IndexIVFPQ`。二值用 `faiss::IndexBinaryFlat` 和 `faiss::IndexBinaryIVF`。两条路都设置 `own_fields = true`，索引负责量化器；`faiss_free` 通过方法类型还原并释放索引基类指针，再删外层结构。若你从“两个度量与两个方法都能组合”推断对象行为，就会忽略分支丢弃或忽略参数这一点。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="vald-faiss-struct-fields" data-kind="struct-layout" data-title="faiss 的配置字段与运行时所有权分开观察"></figure>

Go 的 `faiss` 先保存 C 标量：`dimension`、`nlist`、`m`、`nbitsPerIdx`，再保存枚举化的 `methodType` 与 `metricType`。`st` 是构造或加载的结果，`idxPath` 是保存目标，`mu` 是可读写锁。这些字段不是共享一份可直接改写的 Faiss 配置；`gen` 之后没有自动根据 Go 字段重建对象的路径。创建时参数成为上游对象的组织选择，仅修改 Go 内存的值不会迁移已有编码或倒排桶。

| Go 字段 | 类型与默认入口 | 实际含义 |
| --- | --- | --- |
| `dimension` | `C.int`，默认 64 | 校验按多少 float 组成一条向量；二值分支在 C 构造时乘 8 |
| `nlist` | `C.int`，默认 100 | 两条创建分支都会用到的聚类数 |
| `m` | `C.int`，默认 8 | IVFPQ 子量化器数；选项要求维数可整除 |
| `nbitsPerIdx` | `C.int`，默认 8 | IVFPQ 的码位数，默认 8 不意味着所有模式都压缩到一字节 |
| `methodType` | `methodType`，默认 IVFPQ | 选择 C 分派项，创建、写盘、训练、加删、查询均要带上它 |
| `metricType` | `metricType`，默认 L2 | Go 创建分支认可两个枚举，但只有 IVFPQ 构造把它用于量化器 |
| `st` | 不透明 C 结构指针 | 真正 Faiss 对象和量化器指针所在的结构；关闭后 Go 侧置空 |

`methodType` 是整数别名，常量 `IVFPQ`、`BinaryIndex` 由 `iota` 得到 0、1。`metricType` 的 `DistanceNone` 从 `iota - 1` 开始，随后为 `InnerProduct` 与 `L2`。`WithM` 还读取当时已经设置的 `dimension`，因此选项顺序会影响是否把某一组值当成合法。`WithMethodType` 和 `WithMetricType` 的比较不区分大小写；这是解析文本选项，不是对 C 字符串做一次动态查询。

核心输出是一条 `algorithm.SearchResult`：`ID` 为 `uint32(I[i])`，距离 `D[i]` 为 float32，`Error` 填 nil。`toSearchResult` 从尾部之前遇到首个负标签就截断，只取负标签之前的有效前缀，不会跳过中间空洞再拼接。这避免把缺失邻居的 `-1` 输出为无符号兜底标识。在这里 `D` 已是浮点距离数组，不能仅凭二值方法就把外露类型当成位模式整数，或把返回距离解释为处理后的相似度分数。

按编号加入时，`xb` 是连续的 float32 段，`xids` 是平行编号列表。两者通过指针进入 C，FAISS 拥有添加后的索引数据，而不是保存对 Go 切片自身的引用。Go 可以换下已经返回的函数局部缓冲，下次调用仍应准备配对完整的新批次。查询的 `I`、`D` 同理是调用期输出区，返回的 `SearchResult` 切片才交由上层持有一段 Go 数据。`Close` 释放 C 的对象与结构，并不改变调用者已经拿到的结果切片。所有权的分界把“配置仍可读”与“上游索引仍存在”拆开：Go 对象指针可以在关闭后继续被人持有，操作却必须在锁下发现 `st == nil` 并拒绝。

## 怎么实现的

### 从选项归一到底层构造

服务 `New` 先保存配置，设置默认选项，再把 `Dimension`、`Nlist`、`M`、`NbitsPerIdx`、`MethodType`、`MetricType` 包成核心选项交给 `initFaiss`。新建分支 `core.New` 最终走 `gen(false, ...)`。选项先按默认值叠加；`WithDimension` 检查范围，`WithNlist` 要求正数，`WithM` 要求正值与整除，`WithNbitsPerIdx` 要求正值。方法文本先归一，未知返回带关键选项上下文的错误；度量文本也同样处理。它们是 Go 选项检查，不证明底层对每个正数都能完成培训或构造。

`gen` 的创建部分并不是只选择一个方法就结束：Go 先检查 `metricType` 是否命中 `InnerProduct` 或 `L2`，再调用 `faiss_create_index`。所以 `DistanceNone` 在 Go 就被拒，未知度量也在选项阶段失败。到了 C，先按 `methodType` 切换。若绕过选项直接传整数 1，就进入二值分支；此时非法度量已来不及报错。若直接传 IVFPQ 与非法度量整数，才会在 IVFPQ 工厂看到 “Error: no metric type.”。即使 C 捕获构造异常、返回空结构，Go 也用 `nil pointer` 包装失败。不要把这句错误当成尝试过每种组合的优先级规则。

### 查询每次探多少由调用给

Go 的 `Search` 校验 `k`、`nprobe`、`nq` 与查询长度，拒绝非有限值，然后一次分配 `k*nq` 个标签和距离。它持读锁调用 `faiss_search`，调用完成后才打开锁并转换。C 的 IVFPQ 与二值分支都创建 `faiss::SearchParametersIVF params`，把调用参数 `nprobe` 赋给 `params.nprobe`，再调用索引的 `search`。源码注释明确提出：查询可并发，搜索不应把共享索引的 `nprobe` 写成全局变更。因此同一次 RPC 的探测范围经参数随调用进入，而不是 Go 层做一次共享字段写入。

二值搜索接收同样宽的 float 查询缓冲，在 C 中 `reinterpret_cast<const uint8_t*>(xq)` 传给二值索引。它另用 `int32_t` 的 `tmpD` 承接原生距离，成功时逐项转成 float32 `D`；发生异常则释放临时数组，再走失败返回。这个转换帮助 Go 调用者沿用统一结果布局，却并不改变原查询缓冲的类型或建议你随意传普通文本表示。翻译二值查询究竟接受位数还是浮点输入，需要先核对调用者；本页的边界陈述只对这份 C 入口负责。

### 统一入口下，删除和加回是不同操作

`Add` 检查输入非空、向量长度同时适配维数与编号数、数值有限，最后传一个 float 指针和一个 `int64` 指针给 `faiss_add`。C 的 IVFPQ 与二值分支最终调用 `add_with_ids`，将整数编号与向量一起交给索引，返回 `ntotal`。`nb`、`xids` 与 `xb` 的对应关系不是在 C 内重新推断的，参数一致性主要由 Go 在调用之前检查。`Remove` 则在 C 用 `IDSelectorArray` 包住 `ids` 和 `size`，交给相应的 `remove_ids`。Go 只校验 `size` 为正且 `len(ids) >= size`，不会替调度层决定删除谁或什么时候提交。

保存、训练与查询共用一个 C 结构，但访问方式不同：保存、训练、加删与关闭持写锁，搜索持读锁。未训练或加错向量时，底层异常并不被 C 自动变成 Go error 字符串；分层包装把 bool 失败或负的 ntotal 转成 `NewFaissError`。这样，代码只看到失败信号与一个概括性的操作名称，不是原 C++ 异常对象。

### 已关闭与并发边界

`Close` 在写锁下调用 `faiss_free`，释放后把 `st` 置空，第二次不复释放。操作入口在调用 C 前核对 `st`，空则返回 `errIndexClosed`。读锁保护查询期间不被关闭，写锁保护变更期间不同步穿插另一个写调用；这不代表所有请求共享一个超时或取消机制。`SaveIndexWithPath` 选择目标路径，`SaveIndex` 用结构中的 `idxPath`，二者都持锁并核验返回值。`Load` 只要求读到索引，不靠创建时的维度等参数重新画一张索引。

### 错误码为什么会变成空结果

`faiss_search` 的 C 返回值是 bool。`faiss_search_binaryivf` 在成功转换临时距离后返回 true；`faiss_search_ivfpq` 成功返回 true；`faiss_train`、`faiss_add` 和删改入口另以 bool 或 int 表达成功与总数。`ErrorCode` 是 `C._Bool(false)`，所以判断的是这个布尔值而不是非零枚举。`faiss_search` 即使正常完成，也可能用 `-1` 填充不足位置；它和真正的返回 false 不是同一层。Go 的 `toSearchResult` 负责裁掉未命中的尾部，C 的 false 由包装层提前转 error，不进入结果构造。

### 服务封装的差异

`pkg/agent/core/faiss/service/faiss.go` 同样定义名为 `Faiss` 的接口，它属于服务层，方法比核心接口多，包含入队和索引管理。其 `Train` 直接转调核心，自动流程另在 `CreateIndex` 中比较门槛，再调用同一底层。服务的 `Search` 组装查询缓冲、限制 k 并换算响应；核心 `Search` 只负责给定 `k/nprobe/nq` 的原生调用。读源码时同名不代表同一个方法集合；这里窄接口只是服务层可替换的底座之一，不是整个 Faiss agent 的对外契约。

## 一次操作里数据怎么变

新建时，配置先变成 `faiss` 结构中的小标量，功能选项验证后成为 Go 枚举，调用 C 工厂得到 `FaissStruct`。IVFPQ 工厂分配量化器与编码索引，并把索引的 `own_fields` 设真；二值工厂分配二值量化器与二值倒排索引。返回 Go 后，调用者看得到不透明指针，但看不到可以随意访问的 C++ 对象布局。选项失败或空指针失败，延迟清理会走 `Close`；成功保留至显式关闭。

训练只会变化底层索引的训练状态，不会把排队中的其他写入自动搬进索引。加向量把批次经过 `add_with_ids` 进入 C 索引并更新上游 `ntotal`；返回后 Go 的对象仍只有指针与配置。查询先在 Go 准备输出区，C 写标签与距离，成功再把有效前缀复制成含 `Error` 字段的对象切片。查询本身不改变 ntotal；C 临时数组在返回前销毁。删除走 `remove_ids`，上游返回剩余总数。`faiss_free` 则释放对象而不是导出数据，索引如需保留须先写盘。

举一个只有两次向量的小例子：若向封装传 `nq=2`、`k=3`，查询输出有六个槽，但一个只含两条已添加对象的索引没有六个可返回邻居。底层可以在不足位置填负标签；`toSearchResult` 可能只留下两个有效对象，上层也不能把六格缓冲都当有效距离。若训练时更新了持久化状态，随后调用保存，返回的 bool 必须为真才算那次 C 写盘成功；Go 设置的字段不会因为这一次保存而重新赋值。若关闭时对象还在，删除指针和释放的对象是两个动作，后一次查询只能看到错误而不是一个悬空句柄的返回值。这一条示例不规定具体查询距离，只说明数量、状态和资源边界怎样随着同一调用改变。如果保存前训练或加入失败，错误传回 Go 并不会把已经落盘的上次状态变成新的内容；如果训练或加入成功，随后另一个批次进入，也要经过写锁才能改变同一个对象。

## 关键取舍

- **范围窄换集成清晰。** 只暴露七个常用方法，调用方采用统一结果和错误风格；不能据此期待直接调上游各种插件、动态更改参数或替换量化器。
- **显式形态胜于泛化工厂。** 常量方法使持久化与释放能按已知形态还原，却让二值分支的构造差异必须写在桥里，而不是由普通选项自然表达。
- **调用级 nprobe 避开共享写。** 搜索上下文由每次调用提供，便于并发读同一索引；Go 的读锁与 C 的不写共享参数各自挡一类问题。
- **桥保持短小，业务策略另置。** 训练时点、删除缓冲和提交状态在服务层，核心错误不能单独说明离线的对象是否可见。

## 边界与常见误解

- **清单说“按 methodType 选择并透传度量类型”。** 源码更准确的表述是 Go 在两个创建分支都先认可度量枚举，只有 IVFPQ 将值用于量化器构造，二值分支不接收度量，`BinaryIndex + InnerProduct` 不会被顶层 bridge 的度量枚举检查拒绝。不要把二值索引宣传成具备内积语义；它的实际距离及输入位宽须按上游二值实现解释。本页矩阵区分入口选项与 C 函数签名，不据配置名推断二值搜索算法。

- **“七个方法就是整个 Faiss agent 的功能范围”也不准确。** 章节指的是核心接口。核心还会校验向量、持有锁与管理指针，但不会跑 ticker 或处理 UUID 生命周期。读取已存在的索引时，如果库承载了不同形态，加载阶段按方法派发，不能用构造参数隐式修复。

- **选项字段并不都是双方法共享的参数。** 常见的配置误区是把 `m` 当作图邻居数，把 `nbitsPerIdx` 当作固定总码长。就这份核心选项而言，二者是传给 IVFPQ 构造器的子量化器数与码位参数，二值分支不使用它们。修改配置文本也不会迁移已有索引；读取磁盘中的索引与从空对象创建走不同路径，重新构造才可能换组织形态。

- **保存目标与释放责任由桥和服务分别处理。** 另一个误区是把 `SaveIndexWithPath` 当作跨 agent 的复制协议：它只是用指定文件名调用底层写索引；目录内 UUID、元数据、并发切换属于服务层问题。释放时也无需逐项清除两个指针：C 的所有权约定让索引释放量化器，桥只释放该方法的相应索引类型。

- **查询缓冲按请求规模分配。** 使用 `Search` 的 Go 输入必须按 float 数组给足长度，拒绝非有限值；`k` 很小不代表没有内存开销，输出分配仍按 `k*nq`。这一点是此核心入口的行为，不能拿未在这层实现的限制去推断外层已经钳制。方法与度量的矩阵只描述本仓桥接，不承诺任一组合理维度、码位数与小样本数都能训练或建立可用索引。

## 源码落点

| 源码位置 | 作用 |
| --- | --- |
| `internal/core/algorithm/faiss/faiss.go`：`Faiss`、`faiss`、`gen` | 核心接口、配置和 C 指针，创建/加载的选项路径 |
| `internal/core/algorithm/faiss/option.go`：`WithMethodType`、`WithMetricType`、`WithM` | 方法/度量文本归一、结构与整除检查 |
| `internal/core/algorithm/faiss/Capi.cpp`：`faiss_create_index`、`faiss_create_index_binaryivf` | 实际工厂分派及量化器所有权 |
| `internal/core/algorithm/faiss/Capi.h`：`FaissStruct` | 量化器与索引的 ABI 结构与 C 函数接口 |
| `internal/core/algorithm/faiss/faiss.go`：`toSearchResult`、`Search` | 查询输出缓冲、有符号标签裁剪与锁定 |
| `pkg/agent/core/faiss/service/faiss.go`：`New`、`initFaiss`、`Train` | 服务配置接入、核心创建与训练转发 |

## 参考

- [Faiss 核心 Go 封装](https://github.com/vdaas/vald/blob/master/internal/core/algorithm/faiss/faiss.go)
- [Faiss 功能选项](https://github.com/vdaas/vald/blob/master/internal/core/algorithm/faiss/option.go)
- [CAPI 实现](https://github.com/vdaas/vald/blob/master/internal/core/algorithm/faiss/Capi.cpp) 与 [CAPI 声明](https://github.com/vdaas/vald/blob/master/internal/core/algorithm/faiss/Capi.h)
- [Faiss agent 服务实现](https://github.com/vdaas/vald/blob/master/pkg/agent/core/faiss/service/faiss.go)

## 与主核 / AI 的关系

向量召回是检索增强应用的一段取证据链路，Go 接口的窄边界意味着接入 Faiss 不会自动带来排序、过滤推理或生成能力。要把同一组输入得到的结果纳入基准，开发者需要记录方法、度量、维度、训练和参数，并确认请求是否已加入索引；否则拿不同距离口径的结果比较没有意义。每次配置方法和度量都要在新增服务、恢复索引、排障时回看同一层；明确哪些字段真的跨越了调用边界，才能正确比较结果和解释报错。
