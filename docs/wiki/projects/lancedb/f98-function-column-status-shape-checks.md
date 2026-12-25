---
project: lancedb
feature: function-column-status-shape-checks
title: "列状态先验形状：四类行计数、调度原因和同版快照"
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table/function_column_status.rs
    symbols: [FunctionColumnStatus, validate, validate_statuses, FunctionColumnAutoRefreshState, FunctionColumnAutoRefreshStatus, FunctionColumnLastRefreshJob, validate_statuses, validates_a_single_version_and_four_way_partition, blocked_auto_refresh_wire_keeps_its_reason]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [RemoteTable, function_column_statuses]
  - path: rust/lancedb/src/table.rs
    symbols: [Table, function_column_statuses, function_column_status, wait_for_function_column]
---

# 列状态先验形状：四类行计数、调度原因和同版快照

## 先讲个场景

一个 Function 输出列刚刷新过报表，应用想知道四类计数的形状是否可读。仍有机会存在 `stale` 或 `never_computed`，所以报告里的数不是进度百分比。`validate` 检查的是总数与必要解释，而不是替刷新程序确认现在已经完成。

调用方读取一张表的多个输出列时，若数组同时含不同表版本号，客户端先拒绝混用，再检查各个对象的计数形状。某个调度理由或函数版本的撤销被另行处理；本函数不查询权限系统，也不向调度器索取新证据。先看数字、调度原因和表版本各自说明什么，再判断通过校验的返回结果可信到什么程度。也有合法的合计，但调度器状态仍报告阻塞或没有计划时刻；客户端必须读它的条件，不能只检验整数相等。若把几个方面的检查当成一种认证，应用就只看到表面齐全。

## 一句话职责

`FunctionColumnStatus::validate` 用检查过的整数加法确认 `fresh + stale + never_computed + failed == rows`，并要求无原因的阻塞状态、无可计时的不可观察状态带上证据字段。`validate_statuses` 先确认非空列表只涉一个表版本，再逐项检查。Rust 状态读取把这一步用于服务返回，不负责计算这些计数。


## 数据结构长什么样

### 四类行计数、版本与可选的调度证据

`FunctionColumnStatus` 描述一个输出列的报告计数、调度信息及上次运行的引用。`last_refresh_job` 是最新匹配尝试，`last_failure_job` 保留失败记录；取消最新一次尝试后，旧失败仍可能在后者。两个 `Option` 允许字段缺席，和 `state` 某种状态下的理由要求分别判断。只有解析已经得到这些字段，才进入下面的校验，不先向服务重新取数。`FunctionColumnAutoRefreshStatus` 下方的两个 Job 只提供历史，并不改变 `validate` 判断四类计数的方式。

| 对象 | 这里有意义的字段 | 校验读取的范围 |
|---|---|---|
| `FunctionColumnStatus` | `column`、`binding_id`、`function`、`table_version`、`rows`，加四类 `u64`、两个可选 Job 和 `auto_refresh` | 行数规则不核对列绑定、不可变 Function 版本或具体 Job；`table_version` 用于跨条目比较 |
| 四类行计数 | `fresh`、`stale`、`never_computed`、`failed` | 它要的是四个非负整数的精确合计，不是正在处理的进度可能多于或少于已知分类的宽松报告 |
| `FunctionColumnAutoRefreshState` | `Disabled`、`Running`、`Queued`、`UpToDate`、`Ready`、`WaitingInterval`、`WaitingBackoff`、`Blocked`、`Unobservable` | `validate` 特别检查 `Blocked` 与 `Unobservable` 两个变体；不替其余变体判断计划是否合理 |
| `FunctionColumnAutoRefreshStatus` | `enabled: bool`、`state`、可选 `active_job_id`、失败计数与冷却时长、`blocked_reason`、可选 `next_run_at_millis` 和 `next_run_at_reason` | `enabled` 不会在 `validate` 中因此被翻转；`Blocked` 要原因，`Unobservable` 要下一运行时间或非空文字理由 |

`last_failure_job` 保留失败记录，`last_refresh_job` 则是最新匹配尝试；取消最新一次尝试后，旧失败仍可能在后者。两种 Job 字段可以解释调度，却不是这份校验用来判行值新鲜的依据。四类计数是报表字段，没有逐行明细，合法合计不能证明每行实际归属已经核对。

单列结果即使通过检查和数目比较，也只确认返回形状，不证明实际行值已计算正确。它不解析文本理由的语义、核实终态时间或查询任务排队位置。

#### 布尔开关不是同一枚举，浮点或实际行值也未搬进检查

`FunctionColumnAutoRefreshState` 串行化成小写名，阻塞原因也单独串行化；状态比较和原因是否带值分别发生，文字里的具体原因不会自动产生一个任务。`FunctionColumnVersionStatus` 是 `FunctionVersionRef` 的别名；该引用里的名称、版本和摘要不进入本页的相等判断。`FunctionColumnLastRefreshJob` 的 `state` 是字符串，而自动刷新状态是枚举，即使语义相关，也不是同一个字段类型。它们是接收端对象，由上层构造；检查器没有依据它们重新调用 Function，也不会为了通过而调整 `failure_streak` 或冷却时间。`FunctionColumnVersionStatus` 的别名仅说明字段类型，不是另一份收据。


## 机制是什么

同一组内各报告的版本数是来自对象的字段，布尔开关与调度详情属于另外的对象；这一层不从某一布尔值推导整份表状态。`Running` 的并发量、`WaitingInterval` 的间隔是否合理、`Ready` 的实际可执行性都由对应的上层执行路径处理。检查器只检查整数相等与解释字段的在场，不直接判断这些状态是否正确发生。

这一层验证既不判断失败次数是否继续增长，也不重设冷却时长；所需信息已经在收到的结构里。检查挂起的单列等待时，属于该列就绪条件的数项另有一套规则，不能把它们当作这里的完整数据类型约束。

## 怎么实现的

### 1. 先查四类计数，不把它们变成布尔判断

`FunctionColumnStatus::validate` 对四个字段做 `checked_add` 链，再以 `Option<u64>` 与 `Some(self.rows)` 比较。整数溢出、合计不足或超出都使分类失败，返回 `Error::Runtime`，文本是 `Function column '<name>' status counts do not partition <rows> rows`。这是 `u64` 计算，不先把和累进浮点数或假定它一定装得下；不试图剪掉某类的负值，因为类型本就是无符号。四类输入字段未区分时，就不能把 `fresh == rows` 当成对任意未完成数据的等式。

在行数检查通过之后，`Blocked` 的 `blocked_reason` 必须为 `Some`，空字段不会由校验补一个原因。`Unobservable` 时，如果下一运行时间为 `None`，`next_run_at_reason` 就必须为非空字符串；`Some("")` 也不通过。`next_run_at_millis` 是 `Some` 时，这个理由分支不触发；它考察的是没有具体时间时的说明，而不是要求任何时候都带一段文字。

若状态不是 `Blocked`，验证不走它的原因分支，即使 `blocked_reason` 为空也不会因此被本页条款拒绝。对一般状态不需要某个运行时刻或说明，就只核对它们已有的四类计数。挂起的等待方法则按自己的条件决定是否继续，和这层检查不是同一个返回值。

### 2. 调度状态有可核对的前提，不是完整的调度器

检查器会对已合法序列化的状态使用相同的读法，不解析理由中的自然语言或推断执行者。`Blocked` 原因存在于模型中，只证明报告为这一状态填入了一项解释，并未证明这张表适合马上启动工作。状态枚举的字符串名称用于传输，大小写和文本写法不由种类较多的报告决定。调度器是否真的采用该枚举、为什么给出时间，也不是这里可读到的证据。

### 3. 整个列表先同版，逐列再核对计数与说明

`validate_statuses` 取首个 `table_version`，只要有另一项版本不同，就报 `Function column statuses came from different table versions`；逐项验证是在这一步之后才进行。若没有第一项，函数直接返回正常；它不校验这一列表是不是合法查询应有的非空结果。测试 `validates_a_single_version_and_four_way_partition` 同时展示同版本两条可以通过，以及混版本与多出一行都被拒；`blocked_auto_refresh_wire_keeps_its_reason` 用阻塞状态与冷却等字段检查原因序列化后仍存在，并验证去掉原因是错误。两者只作源码测试证据。

用同一 `rows = 10` 的例子，`fresh = 6、stale = 2、never_computed = 1、failed = 1` 分成四类后正好为十；若把 `fresh` 提升到七，合计十一就失败。不要求四条路径至少各有一行，也不只比较其数量：`checked_add` 确保每个中间和也能在 `u64` 表示，而相等还必须在最后检查。一个偏大的总数不能通过溢出回绕伪装成 `rows`。若函数还没有计算 `never_computed = 10`，恰当地描述了未计算行数但不满足 `wait_for_function_column` 的就绪条件。

### 4. 行数有约束，但如何分行并不受它证明

同版但分类坏了，能定位到某一份输出列；分类完整但没有任何返回项，列表校验返回正常。某个版本的数组只比一次版本，计数随后才进入逐项校验，所以混版的报错可以早于错误分类；修正其中一个并不能自动解释另一个的失败。代码没有把行数、版本与列名合成一套更强的约束。

一行失败可以从其他行成功的报告中出现。`last_failure_job` 独立于取消后的最新任务，两个可选对象也并未在这一层相互核验，所以存在失败数字和存在失败记录是输入中的不同证据。

### 5. 两个公共读接口没有同样的重复查找规则

Rust 调用 `function_column_statuses(Some(column))` 后，`Table::function_column_status` 还会要求结果恰好一项且 `statuses[0].column` 与自己的请求名相等。无匹配或结果多出一个同名列时，得到的是 `ColumnNotFound`，不是把第一行蒙混带过。两条同名状态的验证本身没有去重步骤。例如同一表版本下的两份 `a` 都具有合理计数且原因合法，`validate_statuses` 会分别放行，不做“每列只能出现一次”的检查；它仍不等于证明某个服务查询只能返回这一项。公共列表查询可以有合理的去重规则以外的返回数量，必须按实际入口核对。因此，「必含此字段名」和「列表不重复」是两个问题，分别影响客户端找到的单列报告还是整组视图是否可信。

检查只代表数值可以按这份报告的分区来读。某个业务的十行是否确实由这四类逐一占掉，必须凭计算与原始输出；某一行如果事后被写进了两个分类，这里没有逐行 ID 能发现。此函数不验证分类互斥这一外部事实，只验四类字段和总数。给合法数学值标一个诊断用的标签，也不会反过来改变报告或调度。

### 6. 请求版本与等待条件不在同一个函数

还要与固定版本检查分开。它发 GET 后解析数组，先调用 `validate_statuses`；若句柄携带显式固定版本，再核对返回项的 `table_version` 与此请求值是否一致。`validate_statuses` 不拿到这份 pin，只比较一批响应内部是否相同。服务器怎样生成同版的报告属于另一个问题；客户端这项比对确认的是服务送回了此句柄要求的版本。多个互不相同的条目版本因不满足同一组条件而报错，不能把错误视作后来服务会统一改正。

同一份返回可以有自洽数字反映尚待计算或已失败的条目，却没有提供计算内容。本页所列的非零或缺失情形，不应被改写成服务一定没有数据；实际是否已写入某表版本，要另查对应快照和查询所采用的读路径。

与四类计数有未完成项仍能通过检验不同，`wait_for_function_column` 另行检查 `stale` 与 `never_computed` 是否为零；`failed` 有正数时不阻止该就绪条件的返回，调用层仍须结合期望处理这些失败。这个等待返回值也不同于证明每项结果内容正确或已写出。最新句柄每轮重新签出当前版本，固定句柄保留显式版本，所以不能把一次足够旧的版本检查看成之后永不变化的保证。

## 一次操作里数据怎么变

服务给出一份返回数组后，客户端按顺序从解析对象开始。首先验证这份数组是否能当成同版本下的若干列状态，再由公共单列入口确认恰好有一个请求列。发生版本混杂或分类合计不吻合时，先看到错误，不能在这个入口把一份不完整表拆成连续几段行数继续用。空列表在形状校验中正常，随后单列查找还会把它变成未找到；存在要求返回数组的字段，不意味它一定返回非空。

客户端不会因为报告组通过检查，就替服务端固定时间或证明每个值都由旧到新地重新计算。它只在这份结构上比较版本、总行数和解释字段；`fresh` 或其他类别是客户端读取的数值，任何等待策略由外层执行。

单列读取是在数组检查之后再查找。服务正常返回 `statuses = [A, B]`，调用者只问 `A`，即使阵列有正确的同版本与分类，单列入口也会因结果不是恰好一个而返回 `ColumnNotFound`。反过来，请求 `B` 但服务只交一个 `A` 的记录，也会在这个入口被拒。源码不把同名阅读入口都写成同一种过滤协议。

如果预计检查可正常返回，可以再看返回的计数决定是否还需要等待；这里返回包装对象，并不自动改变其内容。若单列状态满足本页只验形状的规则，函数仍会返回这个对象；虽然失败类别有数，调用并不先把状态当作作业成功或计算正确。准备依据这类报告检查刷新进度时，读法也要跟着使用的接口改变，不能只因字段齐全就说模型生成那样的产物已就绪。

例如两个条目同版、所有分类都加起来正确、阻塞的原因也写得齐全，便可以让这层检查通过。若是函数版本引用已经撤销、运行者没有调用它的权限、后台把同一业务行的新值写给了别的版本，这些事实不包含在这组检查里。即使授权失败会产生另一些运行错误，本函数不会以一次完整列表来替它做授权判断。合法 JSON 也不表示每个嵌套对象都受强制结构约束；本页只把已编码字段上的明确条件称作验证。

## 关键取舍

- **严格分类合数，但不自动修数。** 对接收到的四类计数不作归一或截断，合计不符即报错，调用方不会得到看上去自洽的新数字。它的代价是不会替你补齐未区分行或解释错误来自计算器还是上游，必须保留源返回并查具体生成路径。
- **检查缺失解释，不取代真实调度。** 一个合法原因文本不是调度的证明。只有状态恰好是 `Blocked` 或 `Unobservable`，才会进入对应的理由分支；给一般状态多填一个文本不会通过这个分支改变它的含义。
- **分类与逐行证据分开。** 四类数目来自被测状态本身，校验器不反查服务分配归属、不读取列值，也不为每条记录构造校验结果。调用方能排除形状明显坏掉的报告，不能由它推翻或重做缺失的行级证据。
- **以可核报告为边界，交回上层决定怎么查询。** 不合数的报告直接返回错误，调用方应保留它而不是将坏数据折算成更少的行。有固定版本时还要经过自己的版本比较。

## 边界与常见误解

该函数拒绝的是报告形式上的不一致；以下情况仍可能使一个有功能错误的调度或计算看起来正常。行计数需要与真实输入、函数输出和权限另行核对，不能从通过检查的 JSON 直接得出这些保证。

**“四类计数相加等于总行数，所以各列全表都已刷新。”** 分区校验只证明这份报告的整数自洽；例如一列十行中六项 `fresh` 加其余四类，它不会因存在尚未刷新的行就必然失败。输入没有带逐条记录，验证也未计算函数值或核对某个 ID 只落入一类。

**“`Blocked` 有原因，所以定时唤醒必然失败。”** 该字段与 `Option` 的 `is_none()` 相对照，检查是否缺少一个值，不访问权限、调度时钟或调度器。`Unobservable` 另允许有 `next_run_at_reason` 的说明通过；文字在场并不等于已知执行时间。反过来说，状态不是这两类时，验证不把其他状态中更详细的调度条件补成通用规则。

**“`next_run_at_millis` 有值，就说明后台会在那一刻执行。”** 它是 `Option<i64>`；有值时本函数不深入核验时间戳、开关或调度记录。若为 `None` 且 `Unobservable` 理由也未构造，才会因不可解释的情形返回错误。如果文件中同时给了时间和说明，判定仍先看该时间是否缺席。

**“多条报告版本一致，就是一次经过服务端快照封存的结果。”** 这里只核对返回数组内部的 `u64` 数值。远端入口在解析和列表校验后还会单独比较句柄固定版本；它不把这一校验说成服务端已证明同版执行或已授权。


## 源码落点

- [状态类型、四类计数和原因守卫、整批检查](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/function_column_status.rs#L112-L190)、[正常分区、错版本与错原因测试](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/function_column_status.rs#L250-L261)、[原因通过 JSON 保留及缺原因拒绝](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/function_column_status.rs#L310-L338)。
- [远端取状态与随后固定版本比对](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table.rs#L4936-L4982)、[公共读取的单列检查与等待循环](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table.rs#L2613-L2626)。

## 参考

- [LanceDB 仓库](https://github.com/lancedb/lancedb)：上述函数在普通原生读取校验中的可核查范围。服务端怎样生成四类数字不在本页核对范围内。
- [Lance 仓库](https://github.com/lance-format/lance)：依赖提供表、索引与行存储的实现。本页不将客户端的数字相加检查写成一个运行调度器或权限校验器。

## 与主核 / AI 的关系

在处理生成列或检索向量的状态时，可以用它筛掉破坏总和或不给解释的报告。分类可通过并不等于模型产出正确或调用权限成立。本页的输入是客户端已解析的结构，并非给 RAG 在线检索、算法评估或服务权限配置作验收。
