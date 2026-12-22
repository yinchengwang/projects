---
project: lancedb
feature: create-index-pipeline-replacement
title: 建索引流水：字段解析、命名守卫与一次重建的边界
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/index.rs
    symbols: [IndexBuilder, replace, exist_ok, name, train, progress, execute, execute_async]
  - path: rust/lancedb/src/table/create_index.rs
    symbols: [prepare_index, build_index, resolve_index_field, guarded_index_name, get_index_type_for_field, make_index_params, test_concurrent_index_exist_ok_preserves_single_identity, test_custom_index_names_preserve_exist_ok, test_execute_async_validates_fts_input_before_starting_job]
  - path: rust/lancedb/src/table.rs
    symbols: [create_index, create_index_async]
  - path: rust/lancedb/src/table/dataset.rs
    symbols: [DatasetConsistencyWrapper, update, reload]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [submit_create_index, create_index, create_index_async, test_index_exist_ok_query_and_replacement_policy]
  - path: python/python/lancedb/remote/table.py
    symbols: [create_scalar_index, create_fts_index]
  - path: python/src/table.rs
    symbols: [create_index, create_index_async]
---

# 建索引流水：字段解析、命名守卫与一次重建的边界

## 先讲个场景

数据写进表以后，用户给状态列加一个标量索引，或把旧的向量索引换成另一种参数。表面只是调用 `create_index` 加 `.execute()`，可程序里的目标列、要保留的旧索引和已经存在的同名索引是三件事。字段名可能带引号或大小写，模型请求可能还是自动选择；名称未填写时，另有一份默认推导。检查不只发生一次：原生入口的准备阶段和真正构建前都会遇到存在性守卫，异步任务和远端服务又各有入口。如果认定“成功调用就一定产生新版本”，便会被幂等跳过与构建完成后的句柄行为误导。下面按本仓源码把每个判断对应的职责分清，Lance 内部的训练和存储构建保留在交接边界。理解这些边界，才有办法解释为何重复提交有时被安静地忽略，有时却需要回去看最新的成功状态。

<figure class="wiki-viz" data-viz="lancedb-create-index-pipeline-machine" data-kind="step-machine" data-title="一次创建：从列的请求到已发布索引"></figure>

## 一句话职责

`IndexBuilder` 携带列、类型、训练与名称等选项，`prepare_index` 把可写检查、字段定位和参数适配收拢成准备结果，`build_index` 把准备结果交给 Lance 并刷新本地句柄。`exist_ok` 不是 `replace(true)` 的另一种写法，而是优先保留已有同名索引。

## 机制是什么

### 创建的不是抽象算法而是具体目标

Rust 入口 `Table::create_index` 接受列列表与一个 `Index`。变体表示算法及相应参数，`Index::Auto` 是选择策略，实际交给内置层之前会按字段解析成目标族。FTS 是三段式路径和文档粒度等另有分支的特殊情况，不能只看最后一个路径段。本地 `NativeTable` 的适配器知道 Lance 类型，以及插件与内建参数的区别；`load_indices` 读到的是已有 `VectorIndex` 对象的运行前视图。准备成功后生成的 `PreparedIndex` 有规范化的列、具体参数与粗类型，不等同于已经写入描述表的索引。

<figure class="wiki-viz" data-viz="lancedb-create-index-naming-grid" data-kind="matrix-grid" data-title="索引名从哪里来：默认推导、显式覆盖与打开方式"></figure>

### 存在的名字是一种保护对象

`replace` 与 `exist_ok` 并非一对简单的取反。用户既可以要求替换，也可以要求当同名索引已经存在就保留它；两者同时为真时，保留优先。原生构建器把传给 Lance 的 `replace` 写成 `opts.replace && !opts.exist_ok`，同时让真实的 `guarded_name.clone().or(opts.name)` 继续作为 `.name(...)` 参数。注意 `Option` 逻辑与字符串是否空不是一码事；不要把本仓的提前比较当作对任意名字的语法或路径验证。原生与后端各自能检查什么，要在调用层看清。

<figure class="wiki-viz" data-viz="lancedb-create-index-guard-branches" data-kind="flow-chart" data-title="同一名字已有：替换、忽略与冲突"></figure>

## 数据结构长什么样

### `IndexBuilder` 是调用选项加上尚未发布的索引

`IndexBuilder` 持有 `Arc<dyn BaseTable>` 作为实际执行者，`index` 保留请求类型与局部参数，`columns` 是字符串列表，`name` 是可选的调用者指定标识，`train` 决定训练请求，`progress` 是可选的构建回调。`replace`、`exist_ok` 分开存储，默认分别为真和假；`wait_timeout` 是可选时长。它不是一份持久化索引文件，也没有各行的位图、向量码本或已索引行数。`new` 为这些字段填入通用缺省值，`.name(...)` 等方法消费并返回构建器，最后 `execute` 才转交表。

`train` 的控制区分两个目标。默认会用既有数据训练；设为假时文档描述为建立空标量索引，向量索引尚不支持这条路径。真实 `train(false)` 不意味着所有索引都会继续自动追赶未索引行。它牵涉后面的覆盖统计，不能把检查“创建返回了”和“样本已被训练”合为同一条结论。构建器只是把标志传递过去，哪些算法接受以及空索引之后如何填充由底层决定。

### `PreparedIndex` 和真实构建的落点

源码把 `PreparedIndex` 导入并用于返回 `(column, params, index_type)`：规范路径、传给 Lance 的参数对象、粗索引类型。具体参数可能是不同结构，如标量参数、向量组合、全文参数或包装后的插件参数。源码只在这里从头验证请求，而不是重新计算整份数据。它三次 `load_indices` 出现的位置不同：开头用于显式 `exist_ok` 和名字的提前查重，准备路径又检查一次守卫，构建时另查一次。命名检查可能把准备结果变成 `None`，也可能继续到真正的后端发布。

### 失败后读取句柄的另一层状态

成功以后有 `refresh_maintained_indexes(&dataset)`，再 `self.dataset.update(dataset)`。这里的 `dataset` 是依赖返回的新句柄，不是由包装器分配版本号。`DatasetConsistencyWrapper::update` 对版本号接受旧版本字面值以下的更新：若当前钉住版本，或分支身份与写入目标不同，直接丢弃更新，存储中的写入仍可能成功。版本相同或较新才保存；将来事件轮询的一致模式会清缓存，当前接口不负责把时间旅行视图跳过去。这也是为什么创建索引成功不自动给你的所有句柄带来同一可见态。

## 怎么实现的

### 可写性、列数和查询目标先于参数

原生 `prepare_index` 先执行 `ensure_mutable()`；不可写时不能把它当作可以任意更新元数据的表。显式 `name` 加 `exist_ok` 若在 `load_indices()` 读取的列表中已经找到这个名字，立即返回 `None`，这种跳过发生在解析本次请求字段和组装本次参数之前。它检查的是名字，不在此之前确认旧索引是否同列同定义；源码测试用同一名字的 BTree 和 Bitmap 展示旧定义仍留存。

随后才把 `opts.columns.len()` 与 1 比较；零列或多列均不走“组合索引以后支持”的隐式容错。普通路径调用 `resolve_index_field`；FTS 则单独调用 `resolve_lance_fts_field_path`，并检查 ListElement 是否找到了列表层。这个顺序也意味着，在显式名已经存在且 `exist_ok` 为真时，过时的新参数可能没机会被本次请求检查，因为这次会话已被视为无需创建。不能把幂等跳过说成每次都完整验证新请求。

### 解析字段是确认列的形状，不只是拿最后一段字符串

`resolve_index_field` 先尝试 `parse_field_path`。失败保留原始列名与解析错误包装为 `Error::InvalidInput`。接着通过 schema 不区分大小写地定位路径，找不到时给出 `Error::Schema` 和可用路径；把规范路径段按点格式化，同时取最后字段的 `Field` 交给类型支持检查。测试 `test_create_index_nested_field_paths` 中，点同时可作为结构体路径或字面字段的一部分，靠反引号区分；还有识别减号与混合大小写的段。源码列出的读回结果保留字段原来的大小写和引用写法，这不仅改变报错提示，还决定以后能否根据准确的索引描述访问它。

FTS 的解析器另走一条。其文档注明要把 Arrow 列表的 item 名字隐藏，`resolve_lance_fts_field_path` 遍历 schema 中的列表与结构字段，计数列表深度，找到非列表的终末字段返回 `ResolvedFtsField`。它在符号名匹配时优先精确名，再匹配忽略大小写的子字段。若用户给的是列表里嵌套的文本路径，解析器也要看真实层数，以便随后核对 ListElement 粒度。普通的 `resolve_index_field` 不是这套处理的同义别名；如果把两种解析混着看，默认名、路径反馈和粒度错误都会失去对应关系。

### 名字推导与存在性守卫有相同的对象，不代表有同一套策略

本身带 `exist_ok` 时，`guarded_index_name` 先选显式名字；否则解析路径并计算默认名。对于 FTS，或解析得到的段中有文本含 `.`，它取原传入 `column`；其它取得解析段的点连接。后缀由是否 FTS 且采用 ListElement 粒度决定，后一路叫 `_list_element_idx`，余下为 `_idx`。这里重点是区分“原始请求列怎样出现在报告或被读回”和“为查找旧索引生成哪个名字”；某些字面带点或转义路径会让这两者看起来不完全相同。

普通名字与显式名字都可用来查已有索引。存在检查拿的是索引名相等，不是把目录当作一组按列 ID 的算法容器。若同一列先后建了两个名字不同的索引，它们并非因为列相同就互相默认覆盖；如果冒用另一列已有名字，本仓这一层没有把‘同列’加进比较条件，最后怎样决定交给后端。因此“只会在同列同索引名时影响已有索引”是 `IndexBuilder` 文档的适用描述，不能用来断言引擎永远不会报跨列名称冲突或提供多列组合索引。

`test_concurrent_index_exist_ok_preserves_single_identity` 更直接：同一个表的两个打开的句柄并发建立同名 BTree 且启用 `exist_ok`，两个创建都返回成功，最后索引只有一条，UUID 不变。接下来即使加 `replace(true)`，`exist_ok` 仍然优先，版本没有前进。这不是“两处裸查重之间绝无竞争”的证明，而是后端也存在性保护和错误后的重载路径共同支撑的结果，后文会看到。

### 类型、字段支持与具体参数是两层不同的映射

解析完字段才调用 `get_index_type_for_field` 和 `make_index_params`。后者把构建器转换为 Lance 的具体参数包；例如自动请求经 `AutoIndex::resolve` 区分自动向量与自动 BTree，向量再决定 PQ 默认量与距离，标量则按具体模块的支持条件检查。这里不会执行 IVF 聚类或构造倒排。FTS 的参数检查也发生在准备期间，而插件可能将校验留给运行时的插件。对准备结果的信心必须按每种类型边界衡量。

这一步的意义在异步入口更明显。原生 `create_index_async` 先 `prepare_index`，准备失败由调用该入口直接返回错误，只有非空结果才 `Job::spawned(tokio::spawn(async move { table.build_index(...) }))`。测试 `test_execute_async_validates_fts_input_before_starting_job` 断言缺失列、错误字段类型及没有列表层的文档粒度问题是在拿到任务之前就失败。`None` 则直接返回 `Job::new_done()`。任务已经预约不代表已经派发，更不代表发布成功。不能把同步写的 `execute().await` 与拿到 job、job.wait 混成同一时序。

### build 阶段再次守卫，并且核对失败可能是晚落地

`build_index` 克隆 `self.dataset.get()` 的句柄，用 `load_indices` 再做一次守卫检查。通过后构造 `dataset.create_index_builder(...).train(opts.train).replace(...)`，有名字传 `.name(...)`；它确实可能把之前检查过的名字继续传给依赖。再添 `.progress` 并等待。此时仍然有任务执行和外部写入介入，不能将早先“没有”视作独占许可证。

`builder.await` 返回错误后，若配置使用守卫名，代码会 `reload()` 并重查最新的索引列表；存在此名时成功返回。这个路径来自显式 `exist_ok` 的守卫名，也可以解释外显冲突何时被已有其他写入解决，但不把后端每一种错误都转换为成功。没有查到，就返回原先错误。该行为表明有些失败未必意味着这次没达成存在性请求。不过重载返回当前分支或钉住视图，不应把这一重查结果无区别地当成所有句柄已经跟上。

### 原生成功返回前的“两步”：先让已有维护关系见证，再切句柄

原生等待完成后先 `refresh_maintained_indexes(&dataset)`，注释说明已经打开的 writer 建于索引出现之前，也要在这一步获知它，否则依赖该索引的读写可能被拒绝直到重新打开。这个动作之后才调用 `dataset.update(dataset)`。因此可供核验的事实不是单纯的“有位数据层答应会做”，还是依赖返回的索引和本仓句柄是否在当前表上达到一致。若当前包装成时间旅行、或指向另一分支，`update` 可能故意不选这个新句柄；下一次查询不是无条件打开新索引，应依那个句柄的状态解释。

### 远端不是把 prepare 和 build 两个函数照搬过去

`RemoteTable::create_index` 调 `submit_create_index`；异步则用响应是否含有 job ID 绑定任务，没有 ID 返回 `Job::new_done()`。提交前检查可写，也为某些只支持嵌入式的进度回调和不支持的组合返回 `NotSupported`。服务器支持 FTS 文档粒度有版本门槛；FTS 列解析也使用 Arrow 路径解析器，不能直接套用外层 native 的规范返回。对于显式给定的 `name`，请求只把它写入 JSON；空名字的含义和后端默认命名要按服务行为确认。

`exist_ok` 为真时，远端 HTTP query 加 `exist_ok=true`，同时在 builder 中把 replace 设为假并发送 `replace:false`。`test_index_exist_ok_query_and_replacement_policy` 用 mock server 检查：无论同步或异步，只要 `exist_ok=true` 就如此发送；即使原始 `.replace(true)` 也会走这条路线；请求体不另写 `exist_ok` 字段。这给出跨客户端语义，并没有证明服务端遇到每一个同名请求都一定没有执行工作。原生段尝试按名字读取旧索引来跳过，远端只在这一层确认写请求的样子。

## 一次操作里数据怎么变

想象一张含状态与向量的表，已有名为 `status_idx` 的 BTree 索引和旧版本记录。第一次程序给请求加 `.name("status_idx").exist_ok(true)`，即使把类型换成 Bitmap 或替换设为真，原生准备查找结果会返回旧索引，后续 `create_index` 看到 `None` 直接结束；异步创建则给一个完成作业，不派发新构建。描述仍显示旧 BTree 和已有 UUID，表数据行不必重新搬动，版本也不因幂等调用前进。源码将这一组事实作为断言，不能把“允许替换”当作强制替换。

<figure class="wiki-viz" data-viz="lancedb-create-index-state-diff" data-kind="state-diff" data-title="替换不是原地改写：核对描述、句柄与版本"></figure>

允许真正重建时，`.exist_ok(false)` 或默认不设置，`.replace(true)` 的构建会走到参数组装和等待。请求仍不是旧文件上的原地算法替换：本层的 Lancedb 构建器拿到新类型与构造参数，由 Lance 提交索引，成功的发布由当前维护的句柄观察到，随后才更新持有该句柄的包装。若本项目句柄已经是钉住版本或进入另一分支，存储可能已有新版本，句柄仍保留原视图，这不能误报为提交没有发生。要确认实际已经接入新索引，得按这个句柄的当前分支、版本策略与描述查看，不能只看变更请求返回。

当 `.replace(false)` 且同名存在时，测试预期方法返回错误。旧索引和行不该被视为已被新建的空定义替代。失败本身并不告诉你旧索引已经不可用；若下一次错误来自异步构建之后的竞争，原生还具备重载查名的路径。核验成功，要先看是不是本次构建真正返回，抑或走到保护分支；再看版本和 UUID 是否改变，而非事先给每次调用强行规定一个版本号结果。

一次 `create_index` 返回成功，可能刚完成一次重建，也可能是提前查到了同名旧索引而省略创建。它还可能与最新的写入版本相隔一段时间。旧索引保留与新索引进入查询是两组不同的观察，交付给调用者的信息应允许它们分别核对。

## 关键取舍

**默认覆盖与数据安全。** `replace` 默认允许同目标重建，同时首选的路是让构建器自然得到目标算法；但 `exist_ok` 的优先级让幂等创建者可以只表达“这个名称存在即可”。采用这个开关时，旧算法定义不一定与当前请求相符。它保护别名映射，不等同于保护期望的数据语义，若业务要求必须使用 Bitmap，应先查类型并给唯一名称。若想在同一列并存两套索引，应当显式规划名字，不能指望 `exist_ok` 自动识别或自动加编号后缀。

**本地预检能少做工作，也有边界。** 原生已经打开 writer 时需刷新维护关系，以免新索引在内存里但旧 writer 仍不接受。远端路径把冲突处理与部分参数解释交给服务端，换来共用协议、可扩的后端能力，但也意味着不能越过协议从客户端侧的等待有效断定没有副作用。升级前后应分别看支持的服务版本、返回任务和最终描述。测试只能证明某接口路径在模拟服务请求中看见了某个标志，不能说明所有服务器均按同样上下文实现。

**命名和路径是接口契约而非显示文字。** 规范化的路径帮助定位同一个字段，原始字符串又可能决定后续索引的可寻址名。一次成功的 list 可能呈现转义后的大小写或点号；这些不是美化显示。偏好自动名的人要接受从路径推导并加后缀，显式命名便由调用者承担 uniqueness 与准确查询。有同名索引却无法找到时，可能是实际和期望的名字不同，而非“索引根本没建”。

## 边界与常见误解

- **“只有一个判断：存在就报错。”** 源码实际有守卫名才会在原生准备提前跳过、普通替换交给后端、冲突由后端拒绝，以及失败重载同名成功这些分支。`exist_ok=false` 并不无条件意味着必报错，`replace=true` 也不由外层保证每个后端版本结果一致。
- **“exist_ok 和 replace 都是替换的别名。”** 两者独立存储；`exist_ok` 优先。测试把同名旧 BTree 与新 Bitmap 请求组合，结果仍是旧 BTree 且版本不变；普通未启用 exist_ok 时才传替换意图。
- **“默认名称只是列名加后缀，调用本身永远是新版本。”** 原生守卫对含点 / FTS 与列表粒度还有不同命名规则；后者不是自动编数字或时间戳。即使构建成功，本地 update 也可被时间旅行或分支条件挡住；而幂等路径的版本不变已经被测试验证。
- **“提交参数已经足够证明服务端没有做替换。”** mock 测试看见 query 与 body；服务端内部冲突判定或如何存储不可从客户端测试读出。本页只把源码明确发送的请求和外层发布可见性归给 lancedb，不声称 Lance 的版本分配公式。
- **“兼容性只关乎索引建成后查询。”** FTS 的列表层和版本门槛在准备或远端提交前就会检查；`train(false)` 也不是所有算法能力等价的通用开关。源码中的拒绝或跳过情形应比单一 API 文档更优先。

## 源码落点

- [IndexBuilder 的开关与入口](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/index.rs)：`IndexBuilder`、`replace`、`exist_ok`、`name`、`train`、`progress`、`execute`、`execute_async`。
- [原生准备、字段解析与发布](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/create_index.rs)：`prepare_index`、`build_index`、`resolve_index_field`、`guarded_index_name`、`get_index_type_for_field`、`make_index_params`、`test_concurrent_index_exist_ok_preserves_single_identity`、`test_custom_index_names_preserve_exist_ok`、`test_execute_async_validates_fts_input_before_starting_job`。
- [原生同步与异步入口及句柄更新](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table.rs)、[一致性包装](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/dataset.rs)：`create_index`、`create_index_async`、`DatasetConsistencyWrapper`、`update`、`reload`。
- [远端创建提交和策略测试](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/remote/table.rs)：`submit_create_index`、`create_index`、`create_index_async`、`test_index_exist_ok_query_and_replacement_policy`。

## 参考

- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)：读取的 Rust 实现、集成例与相应入口；Python 兼容包装记录参数如何向前适配。
- [Python 绑定中的 create_index](https://github.com/lancedb/lancedb/blob/main/python/src/table.rs)：`replace=None` 时不覆盖 Rust builder 的默认值，显式传入的 `replace`、`name`、`exist_ok` 通过链式方法送达。旧标量、FTS Python 方法的默认值不应倒推核心统一 builder 的默认值。
- [Index 请求枚举与 IndexType](f41-index-enum-family.md) 与 [标量索引家族](f45-scalar-index-family.md)：类型枚举与参数适配的进一步说明。

## 与主核 / AI 的关系

AI 检索流水常把建索引导出为幂等初始化步骤。`exist_ok` 能阻止并发初始化产生重复身份，但使用前要想清楚它保留的是旧实现，不一定符合新配置。内存中的构建调用成功、后台任务、维护 writer 和请求方句柄是不同状态，重构时把它们视为同一布尔量容易产生“查询已建立却偶发没有索引”的错误推断。开发者习惯可把“先验证可接请求，再检查名称与版本，最后读实际描述”作为调试顺序，而不以调用结束代替验证。
