---
project: vald
feature: grpc-status-errors-and-details
title: "状态包装与错误详情：从 code 与消息，到可分类、合并、恢复的 details"
page_type: feature
schema_version: 2
refs:
  - path: internal/net/grpc/status/status.go
    symbols: [Status, Code, New, Is, newStatus, WrapWithInvalidArgument, WrapWithInternal, WrapWithUnavailable, CreateWithNotFound, ParseError, FromError, ToCode, toProtoMessage, detailTypeName, withDetails, Log]
  - path: internal/net/grpc/errdetails/errdetails.go
    symbols: [ErrorInfo, BadRequest, BadRequestFieldViolation, RequestInfo, ResourceInfo, RetryInfo, Details, Detail, DebugInfoFromInfoDetail, AnyToErrorDetail]
  - path: internal/net/grpc/status/status_test.go
    symbols: [TestParseError, TestToCode, TestWithDetails_MergeResourceInfoType, TestWithDetails_MergeKeepsDetailsFromStatusAndAny]
---

# 状态包装与错误详情

## 先讲个场景

一次索引更新可能因为维度不合要求而被拒绝，调用方除了要知道“参数不正确”，还希望知道哪个字段、哪个请求、哪份资源。相反的一次报错也可能只是连接不可达或已经被取消。因此读它的方法不能用一次普通符号替换来判断：可能先看见普通错误文本，再用详情说明缺少的字段；也可能已有明确的业务状态，只在之后继续补请求上下文。

vald 的 `internal/net/grpc/status` 把 gRPC 的码、消息与附加详情统一组织，另一个包提供详情消息的类型别名。一个包装函数接收既有 err、错误说明和若干 detail 对象，然后返回 gRPC 的 error。这样的 error 会携带可读取的 status；附加项放在其列表里，而不是自动成为每个错误的全部字段。本文先看信封，再看包装、合并和从错误中找状态的规则。

## 一句话职责

`status.New` 或 `newStatus` 建立带 code 与 message 的状态；`WrapWith*` 固定某一码并添加由调用者传入的详情，`ParseError` 与 `FromError` 从错误中找状态，`withDetails` 则组织多类详情。实际携带哪些定位信息由调用点传入，不由 RPC 名或 code 自动推导。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f79-envelope" data-kind="arch-layers" data-title="错误外层放 code 和 message，details 列表依类型承载请求、资源和原因"></figure>

`New(code,msg)` 返回 gRPC 的 `*status.Status`，`Status` 是本包导出的类型别名。真正的 `error` 值由 `.Err()` 得到。`Is(err,code)` 简化为使用驱动 `status.Code` 判断，而 Errorf、Error 等保留标准 gRPC SDK 的构造能力。源码为 Canceled、Unknown、InvalidArgument、DeadlineExceeded、NotFound、AlreadyExists、PermissionDenied、ResourceExhausted、FailedPrecondition、Aborted、OutOfRange、Unimplemented、Internal、Unavailable、DataLoss、Unauthenticated 等单独命名包装函数；它们给固定码，调用者仍传入具体说明、底层错误与详情。

`errdetails` 导出的是 Google gRPC 错误详情的别名，如 `RequestInfo`、`ResourceInfo`、`BadRequest`、`BadRequestFieldViolation`、`ErrorInfo`、`DebugInfo`、`RetryInfo`，还包含预处理失败、额度、帮助与本地化消息等。例如 `RequestInfo` 的 `RequestId`、`ServingData` 是陈述这次失败的上下文；`ResourceInfo` 的 `ResourceType`、`ResourceName`、`Description` 是资源描述；`BadRequest` 的 `FieldViolations` 是逐字段说明。不是看到 InvalidArgument 就必含三者，也不是 NotFound 便只能有资源详情。码与详情缺一不可时才适合改由具体调用方选择，通用包装函数不盲猜。

`ErrorInfo` 是另一类原因声明：其中可表达原因、域、元数据。这个包可从原始错误字符串填 Reason、用主机名填域；还有一个可选的求值后缓存的主机名变量。DebugInfo 则承载调试文本与栈，`info.Detail` 可以通过 `DebugInfoFromInfoDetail` 转化后放入。辅助别名与详情使用者的限制不等于没有附加消息；空列表是合法的。

## 数据结构长什么样

实际有两层结构。`status.Status` 由码、消息和可选的 details 列表组成，而 `details` 中每项序列化时是 Any 的形式：既有类型网址，也有以 protobuf 编码的原消息字节。读取者不能用普通的字段访问，把它们全视为字符串。`errdetails.Details` 是辅助容器，里面的 `Detail` 有 `Message proto.Message` 与 `TypeURL string`，分别保留解码后的消息和它的网址。`status.WithDetails` 的公共流程使用 protobuf 消息注册来装填这些内容，本包另外用 `types.Any` 的消息别名包装。

状态构造中，`newStatus(code,msg,err,details...)` 不是只调 New：它还经过 `withDetails`。底层错误 err 自身会用于生成 ErrorInfo；消息中可被识别的详情对象以及已经带详情的 status 会进一步进入类别集合。`toProtoMessage` 返回的映射以简短的 `DebugInfo`、`ErrorInfo`、`BadRequest`、`RequestInfo` 等类别名为键，另一些直接消息使用其类型名字。未知任意的解码还会由 `detailTypeName` 选择名字，保留原网址。知晓其中之一的键是短名，可以解释为何不是把所有对象按网址另算成互不相关的两组。

RequestInfo、ResourceInfo 等类型的实际字段由外部错误详情的原型定义。源码中许多合并处理按这些 getter 读写，没有将全部字段复制成一个统一的本地结构。因此读出一条 status 后，应按其消息类型取出原文，不能只靠 `Status.Details()` 的名字当强类型。资源的类型名也可能是某个具体的 RPC 或索引类型，不是参数的数据库列类型；分析和对外解释应使用实际发来的 ResourceType 与 ResourceName。

### 资源、字段和请求各在哪里

例如 ResourceInfo 的 ResourceType 可说明资源属于哪一类，ResourceName 给出具体项，Description 补充说明；BadRequestFieldViolation 的 Field 与 Description 则是某次参数的问题。请求对应的 RequestInfo 并没有规定它就是这些资源中的某一个，即使它在业务上可能携带相同标识。若后续文案要关联“请求失败时哪个输入不合法”，应在读取后按实际字段组合，不要依靠字符串拆分来恢复本来就应分别存在的消息。RetryInfo 中的 RetryDelay 只记录服务端给出的延迟信息；包装这个对象本身不是客户端自动重试的日程。

### 约定与方法名之间

从值的角度，`Status` 的 Code 和 Message 是业务调用者最容易读到的属性；详情则要靠 Proto 或解码后的消息类型。这里的 brevity 是结构而非内容减少：某些常用来定位的字段在详情而不在核心信封内。`newStatus` 接受任意参数是为了组合包装，但它并不会检查给你传入的 RequestInfo 是否真的描述本次请求；名字正确、ID 错误依然是调用方提供的数据。捕获与映射错误时，应保留真正的失败原因，不通过给每个错误补假的请求号、资源名来降低排障难度。

## 怎么实现的

### 封装入口与错误的保留

<figure class="wiki-viz" data-viz="vald-f79-wrap-flow" data-kind="flow-chart" data-title="不同 code 各有包装函数，details 是否出现由调用点传入的对象决定"></figure>

每个 `WrapWith*` 都是 `newStatus(对应码,msg,err,details...).Err()`。所以选 InvalidArgument 包装不代表调用者传的原始错误会消失：err 可变成 ErrorInfo，针对它操作 `Details()` 仍能看到结构化内容；调用者所传的 request 或 resource 对象也会被加入输入。非要看 ErrorInfo 的 Reason 才能找到一个支撑这一点的实际字符串，就比笼统说所有信息都填充更准确。

`CreateWithNotFound` 则返回 `*Status`，没有先转成 error；`Error(code,msg)` 和 `Errorf` 主要调用 status 驱动的基础构造。`ParseError(nil,defaultCode,defaultMsg,details...)` 另有显式的 OK 分支：建一个消息为空的状态仍应用详情，然后报 nil error，不能按入参 defaultCode 判断 nil 的最终码。有固定码的 Wrap 函数与此不同，它并不会在看到 err 为 nil 时自动降成 OK。诊断路径须看调用方传入的到底是 nil，还是为了说明某错误仿造了对象；包装名与码不能替你证明这个条件。

### withDetails：详情并不只是 append

<figure class="wiki-viz" data-viz="vald-f79-merge-details" data-kind="step-machine" data-title="从已有 status 与新增详情到归一化结果：按类别保留，有些字段合并"></figure>

`toProtoMessage` 会扫描传入的 `err`，非 nil 时转一个 ErrorInfo，并把 details 的每一类值放入 `dmap`。它接受多种输入：`*spb.Status` 或值、gRPC `*status.Status` 或值，内含的 details Any 解出后再分类；`*info.Detail` 转为 DebugInfo；`types.Any` 经 `AnyToErrorDetail` 解类别；已有 proto.Message 和新旧版本的 proto 消息也有对应分支。nil 项跳过，没走到的分支不可能贡献详情。收到一个只是满足 Go `any` 的任意结构，不意味着它会自动变成可理解的 protobuf。

若 status 的 `Details()` 为空，代码把收集到的每条消息转成旧版接口供 `WithDetails`，失败时返回原状态。若已含 Details，先保留这些内容并追加新的输入，经 `dmap` 的集合组织；在构造新状态后仍调用 `WithDetails`。如果追加失败，最后保留原 `st`，不能承诺无论何种输入都所有细节都成功附加。它就是本次新建的状态对象，其次才调用未转回的底层状态，而不是把所有详情请求当作初始构造选项。

合并不是原样叠加列表那么单纯。`ResourceInfo` 同 `resourceType`、`resourceName` 或 `description` 不同的信息可能通过拼接分隔形成新值，但相同或已包含的内容可能被跳过；字段元数据的变化也可能被合并进来。`BadRequest` 统一后按字段名排序，用首项压掉同名词条；`PreconditionFailure` 级别按类型这类相似规则处理。`RetryInfo` 在多个值时偏好较小的 RetryDelay；普通 RequestInfo 中不同的 ID 或 ServingData 可串联，重复值不会多次粘贴。不能把它想象成原详情列表后直接多塞几项。

`ErrorInfo` 的分组和拼接更特别：有些顶层类别会先生成新的消息对象某些相同顶层类别是否保留取原列表首个、后续形成新成员，也不是只按某个“最大列表长度”一概处理。源码测试 `TestWithDetails_MergeResourceInfoType` 与 `TestWithDetails_MergeKeepsDetailsFromStatusAndAny` 等的设计例子明确关注合并和已有 status/Any 的保留。这里只按实现解释，不将并不存在的通用去重键泛化为全消息规范化。用错误文本表达多值后，下层可能按制表符转义，调用者标识含制表符等边界不在本页额外承诺。

### ParseError：保留已有码，补详情或填默认值

<figure class="wiki-viz" data-viz="vald-f79-parse-flow" data-kind="flow-chart" data-title="ParseError 优先查原错误中的状态；无状态才使用默认码，nil 另成 OK"></figure>

`ParseError(err,defaultCode,defaultMsg,details...)` 返回三个结果：`*Status`、消息文本、以及用于上层返回的 error。err 为 nil 时，建 OK 的 state 并返回 `nil` error；msg 从该状态取。这是错误处理中的一个特殊状况，不等于所有解析函数都能把无错转成错误。

对非 nil err，先 `FromError` 找已有状态。如果找回的码属于 Aborted、Canceled、DeadlineExceeded、AlreadyExists、NotFound、OK 或 Unimplemented，它直接返回原状态、原消息和 `st.Err()`；不会在那个路径给它们额外合并这次传入的 details。其他码，比如 Internal、Unavailable、InvalidArgument 等，会经 `withDetails(st,err,details...)`，用可能已补齐内容的新状态返回消息和 error。如果想拿状态对象与消息，就应读取返回的前两项并结合错误文本；只取 rerr 并格式化字符串会丢失这些分类。

若原错误不能取得 status（如普通 errors.New），就采用 defaultCode/defaultMsg，把原 err 和新 details 装进 newStatus。defaultCode 为零时改 Unknown；defaultMsg 为空则填“failed to parse gRPC status from error”。它不是在所有原错误上都无条件覆盖：不能把一个 AlreadyExists 改成默认 Internal，也不能由于系统默认值而忽略某些无需再包装的通用状态。不同码的附加方式略有差异，调用方定位问题时应先看已有码再找详情的传入位置。

### FromError：穿过包装链找具体状态

<figure class="wiki-viz" data-viz="vald-f79-status-recovery" data-kind="flow-chart" data-title="恢复状态时递归处理 unknown 状态、几次 Unwrap、联合错误和上下文错误"></figure>

`FromError(nil)` 返回 nil,false。非 nil 的输入先调用 gRPC 驱动体的 `status.FromError(err)`；拿到明确不是 Unknown 的状态时终止返回。若状态为 Unknown，会检查错误是否提供单一 Unwrap 或联合的 Unwrap()[]error。有子错误时递归寻找更具体的 state；遇到可返回的非 Unknown 码再用它。仅剩 Unknown 上层才可能在链尾采用那个 Unknown 状态。这一级对封装的 Unknown 不是把所有内部信息直接扔进同一文本，也不再只做单层拆包。

没有可从驱动拿到状态，或仍是需要穿过包装的路径时，会沿 Unwrap 向下，或扫描 Unwrap []error 的子项。存在 `errors.Is(context.DeadlineExceeded)` 或 `errors.Is(context.Canceled)` 时，生成相应码的状态。两者都不是则建 Unknown 状态，保留错误文本与 unwrap 信息。并非遇到 context 包过的 errors 就立即优先于其内已有的可识别 state；判断的顺序由结果链接和已取得的码共同决定。联合错误没有统一的业务因果解释，代码按遇到的非 Unknown 状态择选。

`ToCode(code,err)` 是另一入口：当 code==OK 且 err 非 nil 时，通过 FromError 得码，找不到就 Unknown；无效的大于 Unauthenticated 的输入码归 Unknown；否则返回传入的 code。这个函数不会把本非 OK 的外码按 err 隐式替换成某个更细的范围，因而不能将 ParseError 的补选或 ToCode 的回退当成同一机制。`Is(err,code)` 的实现也用驱动码读取；要判断某个底层原因是否能构造出对应状态，仍需看具体包装与递归行为。

### 错误分类与记录

Log 的输入是 code 和 error。Internal、DataLoss 走 Error 级；Unavailable、ResourceExhausted 会警告；FailedPrecondition、InvalidArgument、OutOfRange、Unauthenticated、PermissionDenied、Unknown 走 Debug；Aborted、Canceled、DeadlineExceeded、AlreadyExists、NotFound、OK 和 Unimplemented 在 switch 内默默跳过；未知码才以 UnexpectedStatusError 警告。并不需总算所有码都打印相同日志。状态仍可能是带原因和详情的 JSON 型或 wire 型，调 Log 是决定当前本进程记录级别，不改变外部调用收到哪一个 error。真实序列化与拦截器的发送关系到另一个部署层，不能因日志级别而推断协议消息也被省略。

## 一次操作里数据怎么变

假设一次的通知是 BadRequest，带某个字段名和说明，同时带有某个请求 ID。调用点调用 WrapWithInvalidArgument，会创建状态码 InvalidArgument、原始消息以及由 err 和给定 details 生成的状态。数据经过 `newStatus`，原始 err 可转成一个 ErrorInfo；调用者实际传入的 ResourceInfo 或 BadRequest 才成为相应条目。若只有这些字段描述，没传请求对象，解析后也不能制造出一个 RequestId。在外面的 error 文本中看不到每项 JSON 不说明 status 中不存在详情。

若外层已经是由先前包装得出的 status，再次调用 withDetails，旧的 details 不先被移除。再次传入的 ResourceInfo 在类别下与旧项进行合并，若同一描述和资源类型就没有理由多造重复项；若字段说法不同，会按该类型处理成拼接。假设原始错误是由另一个有码状态套了一层 Unknown 状态，FromError 不会把 Unknown 当最终更具体答案，还得检查 Unwrap 得到的已识别状态。普通的 Unwrap 和联合 errors 在代码里分开处理，不保证总是按数组的第一个元素处理。

ParseError 可以补入新 RequestInfo。若原始错误已经是 NotFound，直接保留该状态与消息，当前调用中传入的 details 并未进入这个快速返回的类别；因此“我又调用一次 ParseError 就一定多出这个 RequestInfo”不成立。若原来是普通 Go error，则默认码生效并附加详情。`Log` 可能根据码记录某条诊断，调用方拿到的真实 error 依赖该函数返回的 sst 或原 st；本地日志处理不能代替网络返回。最后，客户看到的仍可能只是 code、message 与编码后的 detail 序列；列表结构由协议传递，并不会在这一层分发展开的多个独立 gRPC 回复。

原有错误可能转向一个保存的详情结果，写日志和发送错误是两件事。因此正常返回后，调用者要用这个状态的错误与详情，而不是把本地日志级别当作 RPC 是否成功的标准。

## 关键取舍

- **保持 RPC 外码，另带结构化诊断。** 码让客户端先判断错误类别，消息提供直接说明，details 用于机器处理或定位资源。打印错误容易，但调用者要读字段仍得解析列表；包装层只决定组织方式，不替消费者生成渲染界面。
- **固定码的构造入口比让调用方拼码值更显式。** 错误分类仍在调用点决定，API 使用各标准包装减小拼写错误。代价是参数组合复杂，同一个 InvalidArgument 可能对应不同描述，只有通过细节方知是哪一个字段或约束。
- **详情有合并、排序与保留策略。** 同一状态可以多次追加，增量包装能保留原资源；代价是它不是原样多列表，相同的处理可能压缩，元数据或字符串可能被拼接。调用者应采用与字段类型匹配的读取方式，并在需要逐条原样历史时看返回物是否真提供了该记录。
- **状态恢复区分已有码、默认码、错误链。** 用已有状态尽量保留原因，不盲目归 Internal；Unknown 和包装链也能被继续翻译。最终默认仍可能未知，不意味着函数已判断出真实原因。

## 边界与常见误解

- **“InvalidArgument 的 details 只要出现参数错误，就自动带 BadRequest、RequestInfo 和 ResourceInfo”不成立。** 包装函数记录传入的任何详情；是否包含字段违规、哪个请求 ID 或哪个资源都要看调用点的 arguments。它不会从消息文本中识别请求或类字段后自动生成这些 protobuf。
- **“ParseError 总是用 defaultCode 重写错误码”不成立。** 存在可恢复状态时，某些码直接保留；其余可用状态经 withDetails 返回。defaultCode 主要用于不能获得已有状态的路径，零值还变 Unknown。
- **“ParseError 再调用一次就能把所有 details 加到任何已有错误”不成立。** 直接返回的那些码没有执行这条添加分支；对原错误已含详情的其他码，也走该状态合并函数，而不是一律在列表末尾追加。要确认实际 result.Status 的 details。
- **“FromError 仅拆一层知道原错误文字”不成立。** 使用 Unwrap 或 Unwrap()[]error，沿链找具体状态；对 Unknown 有特殊递归，context 的 sentinel 则按 errors.Is 可识别。这与普通的错误字符串匹配不同。
- **“Local 的 code 参数能决定所有终态”不成立。** ToCode 仅在入码 OK 且 err 非 nil 时查找错误，其它范围另外检查合法性。判码规则不能从一个函数直接移植到另一个。
- **“同一详情多次合并只删除完全相同的原始对象”不成立。** 有结构层面的排序、按字段去重与拼接，RetryInfo 还会选择更小的延迟。不是仅对整条消息做说不算重复的等性比较。读出来的列表可能不同于逐个 append 的简单列表。
- **“Warning 数与 severity 决定 wire Error code”不成立。** Log 把某些 code 定为 Debug、Warn 或 Error，或省略日志；这些是记录策略。error 的真实 code 已在包装或解析选择时定下来，且同样具备对外传输的可能。
- **“Log 分支全部静默就所有调用都不会有错误日志”不成立。** 通过哪些包装、带的电平、是否调到 Log 和后续拦截器都相关；不能把无打印等同成功，也不能用 Log 一条 Error 的文本证明远端已执行了某项写入。

## 源码落点

| 路径与符号 | 阅读重点 |
| --- | --- |
| `internal/net/grpc/status/status.go` 的 `Status`、`New`、`newStatus`、`WrapWith*` | 码与消息、固定包装和详情调用入口 |
| 同文件 `toProtoMessage`、`detailTypeName`、`withDetails` | 收集、按类型归并、保留原详情与可能失败情况 |
| 同文件 `ParseError`、`FromError`、`ToCode` | 错误链、已有状态、默认值与 nil 的分支 |
| 同文件 `Log` | 码决定哪些日志级别被调用 |
| `internal/net/grpc/errdetails/errdetails.go` 的 `Details`、`Detail`、`AnyToErrorDetail` | 详情容器、类型网址和读取 |
| `internal/net/grpc/status/status_test.go` 的 `TestParseError`、`TestWithDetails_MergeResourceInfoType` | 相关来源、保留字段和默认码的测试例子 |

## 参考

- [状态包装、解析与详情归并](https://github.com/vdaas/vald/blob/master/internal/net/grpc/status/status.go)
- [错误详情辅助与类型](https://github.com/vdaas/vald/blob/master/internal/net/grpc/errdetails/errdetails.go)
- [状态与详情合并的测试](https://github.com/vdaas/vald/blob/master/internal/net/grpc/status/status_test.go)

## 与主核 / AI 的关系

AI 服务常把模型返回的失败、输入不合适与基础设施不可达归在同一个 RPC 出口。区分建议调用者修正请求、稍后重试或查看节点状态，不等于在错误里填满所有可用字段。vald 的做法是把分类与定位信息分开，并允许详情经过多层包装而保留可解析结构。上层若用提示词或日志帮助解读错误，应使用这些结构化类别和值，而不是仅按一段模型生成的自然语言猜 code。是否重试、是否上报以及何时需要用户介入，仍是调用方基于错误与业务条件作出的决定。