---
project: lancedb
feature: create-table-modes
title: create_table 与三种建表模式：不存在就建、已存在跳过或覆盖
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/database.rs
    symbols: [CreateTableMode, CreateTableRequest, Database, TableBuilderCallback]
  - path: rust/lancedb/src/database/listing.rs
    symbols: [ListingDatabase, create_table, handle_table_exists, prepare_write_params, OPT_NEW_TABLE_ENABLE_STABLE_ROW_IDS]
  - path: rust/lancedb/src/table.rs
    symbols: [NativeTable, create, WriteOptions]
  - path: python/python/lancedb/db.py
    symbols: [DBConnection, create_table, sanitize_create_table]
---

# create_table 与三种建表模式：不存在就建、已存在跳过或覆盖

## 先讲个场景

一段数据管道每个小时跑一次，把抓取到的事件写进 `events` 表。第一次跑的时候表不存在，管道用 `create_table` 建表并写入第一批行；第二次跑的时候表已经在那儿了，管道不能再建一次——它要么希望「已经存在就直接拿句柄」，要么希望「用这批新数据整体替换老表」。如果这两件事要用两个不同接口，调用方就得先 `list_tables` 判断存在性再分派，既多一次往返，也留下检查与使用之间的竞态窗口。

LanceDB 的做法是让同一个入口 `create_table` 承担三种语义，由 `CreateTableMode` 区分：`Create` 在表已存在时直接报 `TableAlreadyExists`；`ExistOk` 打开已存在的表、忽略本次提供的数据；`Overwrite` 覆盖已存在的表。Python 侧还提供 `exist_ok=True` 这个便捷参数，它会在调用层被翻译成 `mode="exist_ok"`。三种模式对旧数据的处置完全不同：一种拒绝、一种复用、一种替换，而选择权在调用方手里。

这一页要讲清楚两件事。第一件是分叉发生在哪里：`ListingDatabase::create_table` 先尝试一次普通建表，只有收到 `TableAlreadyExists` 才转入 `handle_table_exists`，由它按模式决定报错、打开还是覆盖。第二件是「建表与首次写入是同一次提交」：`CreateTableRequest` 把数据与创建请求一起带来，写参数由输入批次推断的 schema 定型，成功后直接拿到一个指向首个版本的句柄。覆盖之所以不算一次普通写入，也藏在这条路径里——它会把 `WriteMode::Overwrite` 塞进写参数，从而重置稳定行标识这类设置，而不是像追加那样沿用旧表的约定。

Lance 内核是 git 依赖不在本仓，这一页只写到构建器、`CreateTableRequest`、写参数与调用交接处，不编造底层数据集格式、分片布局或写入内核。

<figure class="wiki-viz" data-viz="lancedb-create-table-modes-flow" data-kind="flow-chart" data-title="三种建表模式在表已存在时的分叉：create 报错、exist_ok 复用、overwrite 换版本"></figure>

## 一句话职责

`CreateTableMode` 决定表已存在时的行为，`CreateTableRequest` 把名字、命名空间、初始数据、模式与写参数收在一次请求里；`ListingDatabase::create_table` 先试建，遇到已存在再按模式分派，`ExistOk` 复用旧表、`Overwrite` 换写模式覆盖、`Create` 报错。

## 机制是什么

先把三种模式的定义逐字看清。`CreateTableMode` 是带默认值的枚举，默认变体 `Create` 的注释是「表已存在则返回错误」；`ExistOk(TableBuilderCallback)` 的注释是「若已存在则打开它，任何提供的数据都被忽略，调用方会拿到一个 `OpenTableBuilder` 来自定义如何打开」；`Overwrite` 的注释是「若已存在则覆盖它」。`CreateTableMode::exist_ok(callback)` 是构造 `ExistOk` 的辅助函数，接收一个 `FnOnce(OpenTableRequest) -> OpenTableRequest`，让调用方在「复用」这条路上仍能定制打开选项。

`CreateTableRequest` 是真正被送进数据库的请求结构。它带表名、命名空间路径、初始数据（一个 `Box<dyn Scannable>`，可以为空）、模式、写选项 `WriteOptions`，以及可选的自定义location与命名空间客户端。数据字段是 `Scannable` 而不是某个具体表类型，这解释了为什么 schema 能从输入批次推断——`arrow_schema()` 是 `Scannable` 提供的方法。`CreateTableRequest::new(name, data)` 给请求填上默认模式、默认写选项、空命名空间路径与无 location。

分叉的执行顺序值得细看。`ListingDatabase::create_table` 若发现命名空间路径非空就转给 `namespace_database().create_table()`；否则先算出表 URI（用显式 location 或由表名派生），从 `write_options.lance_write_params` 取出写参数并 `take_request_creation_overrides` 抽出请求级覆盖项，再经 `prepare_write_params` 定型，然后调 `NativeTable::create`。只有当这次调用返回 `Error::TableAlreadyExists` 时，才进入 `handle_table_exists`，把名字、命名空间、location、模式与数据 schema 交给它；其他错误原样上抛。

`handle_table_exists` 是三种模式真正的落点。`Create` 直接返回 `TableAlreadyExists`；`ExistOk(callback)` 构造一个 `OpenTableRequest`（带名字、命名空间、location，其余选项为空），把调用方的 callback 作用上去，打开表，然后比对 schema——要么与输入数据 schema 完全相同，要么经 `lance::datatypes::Schema::try_from` 转换后再比对（因为 Lance 不保留 Arrow 的每个细节，比如定长列表子字段的名字与可空性），不匹配就报 `Schema` 错误；`Overwrite` 在这里是 `unreachable!()`，因为覆盖路径根本不会走到 `handle_table_exists`——它在 `prepare_write_params` 阶段就把写参数改成了 `WriteMode::Overwrite`，让 `NativeTable::create` 自己完成覆盖。这一点很容易误读：三种模式里真正「在已存在时分叉」的只有两种，`Overwrite` 是在建表请求发出之前就改变了请求形态。

<figure class="wiki-viz" data-viz="lancedb-create-table-commit-machine" data-kind="step-machine" data-title="从输入批次推断 schema 到提交首个版本的推进：建表与首次写入是同一次提交"></figure>

## 数据结构长什么样

这一层可以分成三组：模式枚举与请求结构、写参数的组装、Python 侧的入口参数。它们共同的特征是「建表请求自带数据」，这正是建表与首次写入同一次提交的结构基础。

### CreateTableMode：三种语义一个枚举

| 变体 | 携带内容 | 表已存在时 |
|---|---|---|
| `Create`（默认） | 无 | 返回 `Error::TableAlreadyExists` |
| `ExistOk(TableBuilderCallback)` | 一个改 `OpenTableRequest` 的闭包 | 打开旧表，忽略本次数据，校验 schema |
| `Overwrite` | 无 | 把写参数设为 `WriteMode::Overwrite`，重建表 |

### 三档模式共用一个请求结构

`CreateTableMode` 的三个变体不是三个独立的结构体，而是同一个请求里的一枚枚举：源码把它定义在 `database.rs`，由 `handle_table_exists` 在读到本地已有表时消费。三档共用同一份 `CreateTableRequest`，差别只在「定位到表 URI 之后、发现已存在时怎么办」——这也是为什么 `mode` 与 `location`/`namespace_path` 是正交的两个字段：前者是冲突策略，后者是定位信息。把两者混在一个字段里，会让「在哪建」与「已存在怎么办」相互污染，命名空间下推路径就无从复用同一套请求结构。

`ExistOk` 携带闭包而不是一个布尔值，是因为「复用旧表」时调用方往往还要调打开选项（比如索引缓存大小、读参数）；闭包让这些定制成为请求的一部分，而不必另开一个 `open_table` 调用。

### CreateTableRequest：一次请求带上数据

关键字段：`name: String`、`namespace_path: Vec<String>`、`data: Box<dyn Scannable>`、`mode: CreateTableMode`、`write_options: WriteOptions`、`location: Option<String>`、`namespace_client: Option<Arc<dyn LanceNamespace>>`。`data` 可以是空批次——这时建出的是一张空表。因为数据就在请求里，`prepare_write_params` 能从 `request.data.arrow_schema()` 直接拿到 schema，并据此决定写参数（例如 blob 列的存储版本需要提升）。`namespace_client` 在设置后会让查询下推到命名空间服务端，这一层只是把客户端带过去。

### 写参数的组装与覆盖项

`prepare_write_params` 从 `write_options.lance_write_params` 的克隆开始，先 `take_request_creation_overrides` 把请求级覆盖项取出，再按「覆盖项 > 新表配置 > 默认」的顺序决定各项：`data_storage_version`、`enable_v2_manifest_paths`、`enable_stable_row_ids` 都是这样取值的。若 schema 里有 blob 列，`ensure_blob_storage_version` 会把存储格式提升到至少 V2_2，但注释明确写着它「不改变 `enable_stable_row_ids`」。最后，若模式是 `Overwrite`，就把 `write_params.mode = WriteMode::Overwrite`。这条链说明覆盖不是「先删再建」的两个动作，而是同一次建表调用里写参数的一个取值。

### Python 入口：`mode` 与 `exist_ok`

Python 的 `create_table` 同时接收 `mode`（默认 `"create"`，大小写不敏感，可取 `create` / `exist_ok` / `overwrite`）与 `exist_ok`（默认 False）。异步实现里先做输入清洗：`sanitize_create_table` 把 LanceModel 转成 Arrow schema、把任意数据规整成 Arrow 表，并合并 embedding 元数据；随后 `validate_schema` 校验；再把 `exist_ok is None` 归为 False、`mode is None` 归为 `"create"`，若 `mode == "create" and exist_ok` 就把 mode 改成 `"exist_ok"`。注意这两个参数不是正交的：`exist_ok=True` 是 `mode="exist_ok"` 的简写，显式传了 `mode="overwrite"` 时不会被 `exist_ok` 覆盖（因为条件要求 mode 恰为 `"create"`）。数据为空时走 `create_empty_table`，否则走正常的建表写入路径。Python 侧的 `sanitize_create_table` 在 `table.py` 里，是数据归一化函数，不是三种模式的判定处——模式判定在 Rust 的 `handle_table_exists`。

### 命名空间路径与 location：请求里的两个定位字段

`CreateTableRequest.namespace_path` 决定表建在哪个命名空间：空列表表示根命名空间，`ListingDatabase::create_table` 看到非空路径就转给 `namespace_database().create_table()`，由命名空间数据库走自己的建表实现——那条路径与本地目录式建表同构，但多了下推客户端的参与。`location` 则允许调用方显式指定表的存储位置，不给时由 `table_uri(&name)` 从 URI 与表名派生。这两个字段与模式正交：无论 `Create`、`ExistOk` 还是 `Overwrite`，都要先靠它们定位到具体的表 URI，模式只决定「定位之后遇到已存在时怎么办」。理解这一点就能分清「在哪建」与「已存在怎么办」是两个独立问题，前者由路径与 location 回答，后者由模式回答。

<figure class="wiki-viz" data-viz="lancedb-create-table-stable-ids-diff" data-kind="state-diff" data-title="覆盖建表前后稳定行标识设置的差异：覆盖重置，追加或复用保留"></figure>

## 怎么实现的

### 第一步：Python 侧把两个参数收敛成一个模式

异步 `create_table` 在清洗数据后执行那段归一化：`exist_ok` 缺省为 False，`mode` 缺省为 `"create"`，若 `mode` 为 `"create"` 且 `exist_ok` 为真则改为 `"exist_ok"`。这解释了文档里「`exist_ok=True` 就打开已存在表」的说法——它不是独立机制，而是 mode 的一个别名。调用方同时传 `mode="overwrite", exist_ok=True` 时，条件不满足，覆盖优先。

### 第二步：输入数据先归一化再校验

`sanitize_create_table` 若收到 LanceModel 类就先 `to_arrow_schema()`；有数据时用 `_sanitize_data` 规整（含 NaN 向量策略 `on_bad_vectors` 与填充值），并把结果 schema 作为最终 schema；无数据但有 schema 时创建空批次；两者都无则报「Either data or schema must be provided」。若带 metadata，就 `_merge_metadata` 后写回 schema 与数据。随后 `validate_schema` 检查 schema 合法性。这些动作发生在 `asyncio.to_thread` 里，源码注释说明是为了不让用户提供的迭代器占用后台事件循环——这保证了一个使用同步 LanceDB API 的迭代器不会把自己依赖的事件循环堵死。

### 第三步：请求被送进 ListingDatabase

Rust 侧 `create_table` 先判断是否带命名空间路径：非空就转给命名空间数据库处理（那条路径有自己的模式实现与本页同构）；为空则走本地目录式建表。表 URI 来自显式 location 或 `table_uri(&name)` 派生，后者正是目录即表那套规则。`write_options.lance_write_params` 被克隆出来作为写参数起点。

### 第四步：写参数按优先级定型

`take_request_creation_overrides` 从写参数里抽出请求级覆盖项，`prepare_write_params` 以「请求级覆盖 > 连接级新表配置 > 默认」组装：`enable_stable_row_ids` 决定是否为新表启用稳定行标识，`data_storage_version` 与 `enable_v2_manifest_paths` 同理。若 schema 含 blob 列，`ensure_blob_storage_version` 提升存储版本但不动稳定行标识开关。若模式为 `Overwrite`，设 `write_params.mode = WriteMode::Overwrite`。最后 `session` 被挂到写参数上。

### 第五步：先试一次普通建表

`NativeTable::create` 收到表 URI、表名、命名空间、数据、存储包装器、写参数、读一致性间隔与命名空间客户端，返回表句柄。成功就直接把 `NativeTable` 包成 `Arc<dyn BaseTable>` 返回——这一次调用里数据已经写进去，句柄指向首个版本。只有返回 `Error::TableAlreadyExists` 才转入 `handle_table_exists`。这个顺序意味着「表不存在」是快路径，一次调用完成建表与写入；「表已存在」才走额外的分派。

### 第六步：ExistOk 的打开与 schema 比对

`handle_table_exists` 的 `ExistOk(callback)` 分支构造 `OpenTableRequest`（索引缓存、读参数等为空，location 沿用），把调用方的 callback 作用上去，再 `open_table`。随后取 `table.schema()` 与输入数据 schema 比对：直接相等，或把输入 schema 转成 Lance schema 再转回 Arrow 后相等（兼容 Lance 不保留的 Arrow 细节）。不匹配就报 `Schema` 错误，消息是「Provided schema does not match existing table schema」。也就是说 ExistOk 不是无条件忽略本次数据——它忽略数据内容，但仍要求 schema 兼容，避免把一批结构不同的数据误当作同一张表的复用。

### 第七步：Overwrite 为什么不在 handle_table_exists 里

`handle_table_exists` 的 `Overwrite` 分支是 `unreachable!()`。原因在第四步已经埋下：覆盖模式在 `prepare_write_params` 里就把写参数改成了 `WriteMode::Overwrite`，`NativeTable::create` 收到这样的写参数会在建表时替换旧表，因此根本不会返回 `TableAlreadyExists`。这条设计把「覆盖」实现为写参数的一个取值，而不是错误恢复路径——这也解释了为什么覆盖会重置稳定行标识等设置：它是一次新的表创建，不是对旧表的追加写入。

### 第八步：三种模式对旧数据的不同处置

把七步合起来看：`Create` 让已存在成为显式错误，调用方必须自己决定下一步；`ExistOk` 保留旧表与旧数据，本次数据被丢弃，只做 schema 兼容检查；`Overwrite` 用新数据重建表，旧版本仍可通过时间旅行签出但当前指针指向新版本。三者共享同一个入口、同一套写参数组装流程，差别集中在「遇到已存在时写参数怎么变、错误怎么处理」这两点上。

以上八步就是一次 `create_table` 从参数到句柄的完整链路：参数收敛、数据归一化、请求组装、写参数定型、先试建、已存在时分派、覆盖在写参数层提前改变请求形态。

## 一次操作里数据怎么变

下表把三种模式在「表不存在」与「表已存在」两种起点下的行为拆开，看每一步里 schema、写参数、旧数据与返回句柄各自怎么变。

| 步 | 场景 | schema 来源 | 写参数 | 旧数据 | 返回 |
|---|---|---|---|---|---|
| 0 | 三种模式共同 | 输入 `data.arrow_schema()` | 从 `write_options` 克隆并定型 | 未触碰 | 未返回 |
| 1 | 表不存在 | 输入 schema | 常规写参数 | 无 | 新表句柄，指向首个版本 |
| 2 | 已存在 + `Create` | 仍取了输入 schema | 已定型 | 保持不变 | `TableAlreadyExists` 错误 |
| 3 | 已存在 + `ExistOk` | 取旧表 schema 比对 | 已定型，未被使用 | 保持不变 | 旧表句柄，本次数据丢弃 |
| 4 | 已存在 + `Overwrite` | 输入 schema | `mode = WriteMode::Overwrite` | 当前指针指向新数据 | 新表句柄，新版本 |
| 5 | blob 列存在 | 输入 schema | 存储版本提升到 V2_2 | 视模式而定 | 同上 |
| 6 | `ExistOk` schema 不兼容 | 两边 schema | 已定型，未被使用 | 保持不变 | `Schema` 错误 |

第 0 步到第 1 步说明建表与首次写入是同一次提交：schema 从输入数据取、写参数一次性定型、`NativeTable::create` 成功后直接返回带数据的句柄。第 2 步说明 `Create` 把存在性变成显式错误而非静默复用。第 3 步说明 `ExistOk` 的「忽略数据」是忽略数据内容但仍校验 schema。第 4 步说明覆盖在写参数层就把请求变成替换语义，因此不会走 `handle_table_exists`。第 5 步与第 6 步是两条旁路：blob 列的存储版本提升与 schema 不兼容的拒绝。

把「先试建」这一步再看细一点，就能理解为什么三种模式共享同一个入口就够。`NativeTable::create` 既负责在表不存在时创建并写入首批数据，也会在表已存在时返回 `TableAlreadyExists`。调用方没有事先查询存在性——那既多一次往返，又留下「查完到写之间表被别人建走」的竞态。把存在性变成一次建表调用的结果，再让 `handle_table_exists` 处理这个结果，等于把「判断」放到了真正原子操作的旁边。代价是已存在路径要多走一次分派，但大多数管道第一次建表后都是复用或覆盖，这条路径本就不在快路径上。

### 每一步的状态只在一处改变

从上表看，三档模式在「写参数」这一列的行为是不同的：`Create` 与 `ExistOk` 都保持常规写参数（前者直接报错、后者根本不写），只有 `Overwrite` 把 `mode` 改成 `WriteMode::Overwrite`。稳定行标识那列也只在覆盖路径被重置——这也是为什么 f08 讨论的稳定行 ID 配置必须放进写参数而不是表元数据：它需要在覆盖时随写参数一起重建，若存在表元数据里，覆盖后就会残留旧值。理解这一步，就能把「建表模式」与「写参数覆盖」看成同一条链的上下游，而不是两个割裂的机制。

### 空数据与常规数据的分叉

第 0 步里 `data` 可能是空批次：这时 `arrow_schema()` 仍然给出合法的 schema，`create_empty_table` 据此建出零行表。空数据与非空数据走的是同一个 `CreateTableRequest`，区别只在 `NativeTable::create` 收到的批次是否为空。这让「先建空表再慢慢写」与「带首批数据一次建成」两种用法共用同一套模式语义——`ExistOk` 面对空表与满表的处理完全一致，因为它只比 schema、不看行数。

## 关键取舍

### 取舍一：一个入口三种语义，而不是三个接口

好处是调用方不需要先查存在性再分派，省掉一次往返并消除检查与写入之间的竞态；代价是「同一函数名在不同模式下行为差别很大」，需要靠文档与枚举变体把语义讲清楚。`CreateTableMode` 的三个变体各自带注释，就是把这份差异固定在类型里。

### 取舍二：ExistOk 要求 schema 兼容

好处是避免把结构不同的数据误当作同一张表复用——否则调用方会拿到一个字段形状完全不是自己期望的句柄；代价是即便「忽略数据」，也要做一次 schema 比对，并且要处理 Lance 与 Arrow 细节不完全对应的情况（转换后比对）。

### 取舍三：Overwrite 用写参数表达，而非错误恢复

好处是覆盖成为一次干净的新建，不依赖「先试建失败再补救」的控制流；代价是覆盖会重置稳定行标识这类新表设置——它本质上不是一次普通写入，而是换了一张表。选 `Overwrite` 就要接受这个语义，而不是期待它像追加那样保留旧约定。

### 取舍四：exist_ok 是 mode 的便捷别名

好处是兼容习惯 `exist_ok=True` 写法的调用方，代价是两个参数不正交，需要一条明确的归一化规则（`mode == "create"` 时才改写）。源码把这条规则写死在异步入口里，避免两处参数各说各话。

### 取舍五：输入清洗放到线程池

`sanitize_create_table` 在 `asyncio.to_thread` 里跑，好处是使用同步 LanceDB API 的迭代器不会堵住后台事件循环；代价是每次建表多一次线程切换。这是为了让「数据可以来自任意可迭代对象」这个承诺成立而付出的成本。

## 边界与常见误解

**误解一：以为 `ExistOk` 会写入提供的数据。** 恰恰相反，文档明确写着任何提供的数据都被忽略；它只打开已存在的表，并校验输入 schema 与旧表兼容。

**误解二：以为三种模式都在 `handle_table_exists` 里分叉。** `Overwrite` 在 `prepare_write_params` 阶段就把写参数改成 `WriteMode::Overwrite`，`NativeTable::create` 直接覆盖，所以 `handle_table_exists` 里的 `Overwrite` 分支是 `unreachable!()`。

**误解三：以为 `exist_ok=True` 与 `mode` 是正交的两个开关。** 不是：当 `mode` 恰为 `"create"` 且 `exist_ok` 为真时，mode 被改写成 `"exist_ok"`；显式给 `mode="overwrite"` 时不受 `exist_ok` 影响。

**误解四：以为覆盖是一次普通追加写入。** 覆盖走 `WriteMode::Overwrite`，是一次新的表创建，会重置稳定行标识等新表设置；追加才沿用旧表的约定。

**误解五：以为 `ExistOk` 无条件接受任何 schema。** 它会比对旧表 schema 与输入 schema，允许 Lance 转换后等价的形态（因为 Lance 不保留定长列表子字段的名字与可空性），不匹配就报 `Schema` 错误。

**误解六：以为 `sanitize_create_table` 决定建表模式。** 它只做数据归一化（LanceModel 转 Arrow schema、NaN 向量策略、元数据合并），模式判定在 Rust 的 `handle_table_exists` 与写参数组装里。

**误解七：以为数据为空时不能建表。** `CreateTableRequest.data` 可以是空批次；Python 侧在数据为空但有 schema 时走 `create_empty_table`，建出一张空表。

**误解八：以为 blob 列会改变稳定行标识设置。** `ensure_blob_storage_version` 只把存储格式提升到至少 V2_2，注释明确写着它不改变 `enable_stable_row_ids`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/lancedb/src/database.rs` | `CreateTableMode` | 三种模式枚举与 `exist_ok` 构造器 |
| `rust/lancedb/src/database.rs` | `CreateTableRequest` | 名字、数据、模式、写参数的一次请求 |
| `rust/lancedb/src/database/listing.rs` | `create_table` | 先试建，已存在转 `handle_table_exists` |
| `rust/lancedb/src/database/listing.rs` | `handle_table_exists` | Create 报错、ExistOk 打开比对、Overwrite 不可达 |
| `rust/lancedb/src/database/listing.rs` | `prepare_write_params` | 写参数优先级与覆盖模式设置 |
| `rust/lancedb/src/table.rs` | `NativeTable::create` | 建表与首次写入的提交点 |
| `python/python/lancedb/db.py` | `create_table` | `mode` / `exist_ok` 归一化与入口 |

## 参考

- [LanceDB 官方仓库](https://github.com/lancedb/lancedb)：`rust/lancedb/src/database.rs`、`database/listing.rs` 与 `python/python/lancedb/db.py`，本页所有符号的出处。
- [LanceDB 文档：create_table](https://docs.lancedb.com/)：三种建表模式的开发者用法说明。
- [Apache Arrow：Schema 与类型系统](https://arrow.apache.org/docs/python/datatypes.html)：输入批次 schema 推断与 Lance 转换比对的类型背景。

## 与主核 / AI 的关系

主核里「一个入口多语义要用显式枚举」「模式在提交前改变请求形态」「数据归一化与判定分离」三条纪律，在这一页都有对应物，给 agent 系统设计三条启示。

1. **把行为差异编码成枚举变体，而不是布尔开关的组合。** `CreateTableMode` 的三个变体各自携带精确语义，`ExistOk` 还带一个定制闭包；给 agent 设计工具参数时，也应让互斥的行为成为可区分的选项，而不是靠多个布尔的自由组合产生未定义状态。
2. **覆盖与追加要在请求层就分开。** 覆盖不是「先试再补」，而是在写参数里换一个模式；agent 做批量数据更新时，应让「替换」与「追加」在调用形态上就可辨认，避免用重试逻辑误把覆盖变成追加。
3. **输入清洗与业务判定分线程/分层。** `sanitize_create_table` 在线程池里把任意输入规整成 Arrow，模式判定留在 Rust 层；agent 处理用户上传的任意数据时，也应先归一化再判定，并让慢输入不占用调度自己所需的执行资源。
