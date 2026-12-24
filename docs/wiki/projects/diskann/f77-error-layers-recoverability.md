---
project: diskann
feature: error-layers-recoverability
title: "错误分层与可重试分类：读旧版失败与内部结构失效不是同一种失败，重试不等于改换格式"
page_type: feature
schema_version: 2
refs:
  - path: diskann-record/src/load/error.rs
    symbols: [Error, Kind, is_recoverable, new_recoverable, context, UnknownVersion]
  - path: diskann-record/src/save/error.rs
    symbols: [Error, message, context]
  - path: diskann-record/src/load/mod.rs
    symbols: [Loadable, load_legacy, UnknownVersion, TypeMismatch]
  - path: diskann/src/error/ann_error.rs
    symbols: [ANNError, ErrorContext, Located, downcast_ref, context]
  - path: diskann-disk/src/error.rs
    symbols: [ErrorKind, Error, IndexConfigError, DiskIOAlignmentError]
  - path: diskann-label-filter/src/kv_index/error.rs
    symbols: [QueryError, IndexError, InvalidQuery, UnsupportedOperation, KvStore, CorruptData]
---
## 先讲个场景

磁盘上有一份旧版本索引，应用先尝试当前格式，认不出再交给兼容读取器。失败后原样重试，结构不兼容仍会一直消耗 IO；一律判成数据损坏，也可能放弃本可经旧布局读出的镜像。这里的 `recoverable` 不是“稍后磁盘恢复就能再读”，而是标记当前加载器是否该考虑换读取策略。错误值还承载调用语境与原始类型，供诊断和分支判断使用。返回 `ANNError` 的组件也不会自动获得另一个组件的退避协议。只有把错误所在层、可尝试的策略和文件当前状态对应起来，才知道该换读取方法、报告约束失败，还是停止处理这份数据。比如没认出版本就是一份镜像是当前版本加载不了，还是旧版本解析已经确认不存在升级路径。两种结果都可能用相近文字显示，但前者表明值得尝试另一个读取器，后者需要支持那个版本或修数据。这不说明同一份坏缓冲区会因此变成有效输入，也不能把日志中的可恢复提示当作重来的保证。


## 一句话职责

`ANNError` 为失败提供位置、语境和向下转换；`diskann-record` 的加载错误另有 `recoverable` 位，供读取层选择是否尝试另一种加载策略。磁盘索引与标签过滤组件另有标签或查询错误，不能共用一个笼统的重试位。

## 机制是什么

`diskann::{ANNError, ANNResult}` 的文档说它表达不可恢复失败：正常路径轻量，失败时尽量收集信息和语境。许多底层错误经 `convert_error!` 转入其中，可用于报告或定位来源；这里“不可恢复”是异常控制流在库内的基本约定，不自动生成业务层的重试权。一个组件包装 `ANNError` 后仍可辨识其具体错误，是否再试应由更外的可见状态判断。

`diskann-record` 的 `Load Error` 分开保存 `inner: anyhow::Error` 和布尔 `recoverable`。`Error::new`、`message` 默认是假；要设置真，调用 `new_recoverable`、`message_recoverable`，或从实现 `Kind::is_recoverable` 的类构造。`context` 在 `self.inner` 外接用户语境，**明确复制原标志**，所以附加“读哪个字段、打开哪个文件”不会把可探测失败变成别的类型。内层来源链用于诊断，外层的标记用于选择；只格式化日志一般无法把两者混成可靠决策。

`Kind` 有七个名称。`VersionMismatch`、`MissingField`、`TypeMismatch` 为可试用别的读取器；`UnknownVersion`、`UnknownVariant`、`NumberOutOfRange`、`MissingFile` 为否。`VersionMismatch` 是对当前期望版本不匹配，`UnknownVersion` 是旧分支确认没有升级路径。`NumberOutOfRange` 也包含转成目标类型会失去数值精度的情况，不是所有数值错误都是少了一个字节。`MissingFile` 的本处含义是句柄引用的名字不在清单登记里，不能靠“文件系统里存在”改写。


## 数据结构长什么样

字段或操作错误说明失败；包装对象保留调用位置、语境和来源；上层再决定是否尝试其它读取方法。例如加载器不认识的字段类型与查询中不支持的运算都可能显示为字符串，但用途不同。保留原始类型及结构比从日志里反推错误类别更明确。

`Kind` 的标签用于分类，外层读取器才选择后续动作；修改日志格式不能替代保留这两类数据。普通错误容器与特定空值分支各自有表示方式，因此须核对实际返回结果。

普通的 `ANNError` 包装一个 `anyhow::Error`。底层 `new` 把错误放进私有 `Located { err, location }`；`message` 放用户给的显示对象，二者都是错误源结包。`Located` 保留调用点位置并显示。`is` 与 `downcast_ref` 检查原形以及 `Located<E>` 两层，因此错误被赋予位置并不妨碍按具体类型取回。`convert_error!` 的转换也会把位置带入构造点，但实际类型解析仍需看实现。错误可带 `ErrorContext` 链条，不能仅凭笼统顶层的 `ANNError` 判断所有底层细节都没保存。

`diskann-record` 的加载错误有 `anyhow::Error` 和一位布尔标记。保存错误也有内部错误但明确没有此标记，因为写入端没有同样的一套探测策略。保存失败的 `Error::context` 接续消息，只支持诊断；写入失败没有通用的替代策略标志，应返回错误并检查外部调用条件。不能拿它“本来可写”就断言失败后文件可继续用。`Format<T>` 所在的量化错误模块还展示打印错误链的工具，序列化如何表示链不等于哪类自动可处理。

`diskann-disk` 自己的 `Error` 保存 `kind: ErrorKind` 与 `message: Cow<'static, str>`。标签包括 `IndexError`、`PQError`、`KMeansError`、`IndexConfigError(&'static str)`、`DimensionMismatchError`、`SerdeError`、`DiskIOAlignmentError`；`kind()` 取标签，`diskann_error!` 构造外层的 `ANNError`。标签也有行动含义，但这里没有统一的 backoff 字段。`diskann-label-filter` 将 `QueryError` 分为 `UnsupportedOperation`、`InvalidQuery` 与 `Index(IndexError)`；后者的 `IndexError` 又包括 `KvStore`、`Serialization`、`CorruptData` 等。只有 `QueryError::Index` 通过 `source()` 返回底层来源，其它两者为 None，这是具体包装语义。`KvStore` 的键是可选项，可能报反序列化、坏内容等，必须沿实际嵌套层次匹配，而非假定 `QueryError` 本身等同存储读写错误。

错误形态本身也说明它给出哪些诊断。`QueryError` 的 `UnsupportedOperation` 和 `InvalidQuery` 携带上下文与原因，`Index` 保存原始索引错误值；`source()` 只对后者返回来源，不代表前两类句柄没有说明。`IndexError::KvStore` 字段内的源头目前是字符串说明，匹配可查看 `operation` 和可选 `key`，但不能对外宣称它是一个任何层都可获取的强类型底层 I/O 错误。


## 怎么实现的

### 包装与语境

`ANNError::new` 用 `#[track_caller]` 捕捉调用位置，`#[inline(never)]` 则将错误构造路径与热路径隔开。`ErrorContext` 为 `Result<T, ANNError>` 外加一层“此处正在做什么”的显示语境。新语境会进入错误链，不等于底层 `std::error::Error::source()` 也返回每个嵌套上下文；底层来源的读取在分配后由错误实现决定。程序用格式化来看发生了什么，用实际返回值和类型匹配来决定控制流。

### 记录加载先讲策略，再是关键性

`Loadable` 的 blanket 实现先通过 `context.as_object()` 检查外形，不符返回 `TypeMismatch`。它从对象取出版本：相等就在 `T::load` 重建，不等就在 `T::load_legacy` 中按类型自行升级或返回 `UnknownVersion`。因此 `Loadable` 并不用异常类别统一阻止旧版本，兼容线由具体类型实现。`recoverable` 描述的是“这次策略没有匹配；还有另一读者可能认出”，不声明以同样输入再调同一个函数必然最终通过，也不是说明数据当前已无可挽回地损坏。它也不是把句柄失效直接送打印日志的开关。

### 布尔值在构造时决定，外接语境不该改

`From<Kind>` 调用 `kind.is_recoverable()` 保存布尔；显式 recoverable 构造函数也可设真，但**普通 `new`/`message` 总是假**。这意味着同一个“读不懂”类别的文案若由 `message` 伪造，就不会进入带标记的探测分支；判断应看构造器及 `Kind`，而非字符串包含“版本”二字。上下文函数保留标记，是让更外一层能读到已有的分类，不是重新让每个调用者重新判一次。

### 数值错了也可能是结构错误

`NumberOutOfRange` 包含不能转或者会损失精度的决定；`MissingField` 却是可能由另一种布局提供的字段缺席。例如当前布局少了个必需成员，可能是其他版本合理形状；而过小或过大的数值已超出目标类型范围。这些分类不是“所有错误都允许尝试”，源码明确将 `UnknownVariant`、`NumberOutOfRange` 和缺失登记的文件归为不可用这些探测理由继续。若真实错误来自磁盘未就绪，想使用重复 IO 策略要由拥有设备状态的外层另行定义，不能借用了这个枚举的位就自动具有恢复能力。

### 文件登记与真实文件不可互换

`MissingFile` 在 `Kind` 的说明重点是清单里缺少该 `$handle` 的登记；此层还做路径分量检查，失败也都编入该缺失类。它没有证明“真实文件一定不存在”。反过来，目录里有同名文件而登记没有，也不能让当前加载器自动信任它。将它标成非可探测，不影响诊断时把它区分为格式失败，但不应靠程序重新扫描创建新的合法清单。

### 保存无须伪装成加载错误

`diskann-record/src/save/error.rs` 的保存错误只有消息与来源语境，没有可恢复标志。用户给 writer、写盘和提交都有事实上的副作用；提交失败时并不声称整个保存可以换个想法无缝重复。若有重复尝试，要先知道本次路径发生了哪些写入、旧输出如何保持、调用方是否允许替换，这些是比“再来一次”更重要的外部协议。不能因为 `Error` 类里保存了原 I/O 错，就认为它自动包含 POLL 重试或事务回滚。

### 标签阶梯能保留原组件，不要靠打印分类

`diskann-disk` 的 `ErrorKind` 是磁盘索引程序自己的一组码，`ANNError::downcast_ref::<Error>` 可读它的 `kind`，说明原先逃到公共错误类型中的信息没有全变成文本。代码提供的 `IndexConfigError` 带参数键，`DiskIOAlignmentError` 是特定对齐错误，不是全部 InvalidInput 一类。检查这些标签之后还要核对实际阶段：比如相同的 `DimensionMismatchError` 文本可能来自输入数据验证，也可能发生在查询路径；不能因为标签相同就把外部动作写成完全相同。

### 查询错误应当支持精确处理

KV 索引的 `QueryError` 把不支持的运算与无效查询分开，支持方可以决定告诉用户改掉查询、返回契约错误或把底层索引故障上报。`InvalidQuery` 可携带涉及位置和原因，`UnsupportedOperation` 有运算及提示。`QueryError::Index` 的 `source()` 确实可查到 `IndexError`，而前两类没有那份底层源。若底层为 `CorruptData` 或被转成字符串的存储报错，就不能从上层同一种 Display 推断二者的动作相同，尤其不要因没报 `CorruptData` 就否定它是解析错误。

## 一次操作里数据怎么变

常见探测是一次尝试得到当前格式的 `VersionMismatch`，它留下带调用语境、可探测标记的真正值，另一个加载器可以被尝试。若旧分支自己返回 `UnknownVersion`，只能由更具体且合法的处理方案处理，不能把“多试几次”当新支持已经存在。若只给对象而不是完整上下文，则在进入组件字段解码前就可以识别外形错误。应用若只有一个顶层错误卡片，可以显示最终组合内容；若它还要选择下一条恢复动作，则必须保留或查询相应分类，而不是重跑文本判断。若失败经过 `context`，原错误和分类仍保留；调用者既能打印组合信息，也可能通过相应类型接口读原错误。这并不说明任何 `ANNError` 都可以从字符串反序列化成原错，只能在保持原对象的语言级错误返回值里使用这些接口。

还要分清原因归类与返回来源。旧版格式的字段缺失是这一次布局探测失败，磁盘对齐不符合却是明确约束失败；两者一个可能值得换读者，一个可能应先修接口或环境。若最终遇到常见的 `ANNError`，类型和调用位置能够帮助辨认正处在哪一层；若错误经 `anyhow` 语境包装，也不能把打印出来的一大串当成已经恢复原底层错误对象，除非有可下转接口。

如果磁盘索引的对齐或维度验证失败，由带标签的错误报告故障，此时是否重试取决于是请求参数、资源还是状态的问题。例如无效配置应让用户修正；I/O 瞬态等待只对允许重试的设备操作有意义。一个上下文标出的原因适合阅读，不应让它替代这些实际判断。读写失败也不能在组件内部假称已经回滚或重新排队，失败值会沿程序真实返回值传播。

## 关键取舍

统一的公共错误类型便于底层错误传径与定位，同时把可重试等行动规则留给知道策略的层；记录加载用一小位标记只给明确的加载尝试，它比起复杂分类更易携带，但也不能覆盖设备瞬态、限流、资源竞争等业务语义。组件自己的标签保留历史测试与细处理，代价是不同错误家族要各自转换和展示。保存端只传递语境是该接口的有意选择，并非承诺保存崩溃后每次返回都对应无副作用的尝试。

## 边界与常见误解

- **不是“recoverable”就是等一会再试同一操作。** 它针对多读取策略的选择，不是网络超时或限流退避。重复同样请求可能始终无效，读取其它旧布局可能有意义。
- **不是原始 `ANNError` 的注释“不可恢复”代替库内所有分类。** 公共错误容器主要传播失败，记录加载的回退位、组件自己的标签和更外层业务的重试协议，作用的层不同。
- **不是 MissingField 永远表示文件损坏或 TypeMismatch 永远要换文件。** 它们可能正反映某类旧结构不匹配；真正的最终决定还要看当前探测、匹配到的实现及是否已经知道别的安全替代版本。
- **不是所有错误都保留同一个源码位置或类型。** `ANNError` 的 `Located` 支持取回包装之前类型；查询错误只有 `Index` 分支显式提供源。格式化文本中的名称不是可靠的反思符，数值范围、外部枚举或对齐问题要各自看来源。
- **不是某模块定义了一类错误便能导出一个完整恢复动作。** 保存端没有探测位，查询端 InvalidQuery 也不是暂时的存储故障。恢复、报告或要求调用者重修参数要分别说明。

## 源码落点

| 位置 | 符号 | 要点 |
|---|---|---|
| `diskann/src/error/ann_error.rs` | `ANNError`、`Located` 包装、`ErrorContext` | 位置、语境与下转保留来源 |
| `diskann-record/src/load/error.rs` | `Error`、`Kind`、`is_recoverable` | 谁可触发替代读取器与语境保持 |
| `diskann-record/src/load/mod.rs` | `Loadable`、`load_legacy` | 当前版本与兼容路径的接口 |
| `diskann-record/src/save/error.rs` | `save::Error` | 只有语境，无加载回退位 |
| `diskann-disk/src/error.rs` | `ErrorKind`、`diskann_error!` | 给组件故障打上稳定类别 |
| `diskann-label-filter/src/kv_index/error.rs` | `QueryError`、`IndexError` | 不支持的请求与底层故障分行 |

## 参考

- [DiskANN 源码](https://github.com/microsoft/DiskANN)：公共错误和记录、磁盘、查询组件的本地错误定义。
- [Rust 错误处理与 `Error`](https://doc.rust-lang.org/std/error/trait.Error.html)：来源链及向下转换相关的语言背景，实际回退规则仍以项目代码为准。

## 与主核 / AI 的关系

主核收到无效查询、缺失索引或临时资源不足时，不同错误的外部动作不同：有的要修请求，有的要换兼容版本，有的可由有状态的操作策略决定稍后再试。直接打印字符串通常不够，封装也应避免把类型信息全丢掉。对 AI 检索链路，重排服务或模型 API 的限流可重试，数据维数不和却不会因次数增加而过关。本页只能说明 DiskANN 这些层的实际分类，不把其错误码直接当作所有服务通用的重试合同。

<figure class="wiki-viz" data-viz="diskann-f77-errors-layers" data-kind="arch-layers" data-title="错误被封装和捕获并不改变分类：错误链里保留来源、调用语境和加载策略标记"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f77-errors-layers.html" title="错误被封装和捕获并不改变分类：错误链里保留来源、调用语境和加载策略标记" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

<figure class="wiki-viz" data-viz="diskann-f77-load-decision" data-kind="flow-chart" data-title="命中版本才走当前格式；当前不匹配可以试旧策略，不代表所有错误都能机械重试"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f77-load-decision.html" title="命中版本才走当前格式；当前不匹配可以试旧策略，不代表所有错误都能机械重试" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

<figure class="wiki-viz" data-viz="diskann-f77-class-matrix" data-kind="matrix-grid" data-title="同样叫错误，层次不同：ANN 标签、KV 查询错误、记录加载标志各自回答不同问题"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f77-class-matrix.html" title="同样叫错误，层次不同：ANN 标签、KV 查询错误、记录加载标志各自回答不同问题" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>
