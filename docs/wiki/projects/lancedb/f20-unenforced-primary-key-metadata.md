---
project: lancedb
feature: unenforced-primary-key-metadata
title: 未强制主键与元数据消费：登记在字段上的不可变键
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table/primary_key.rs
    symbols: [validate, install_edit, set_unenforced_primary_key, is_supported_pk_dtype, field_id_to_u32]
  - path: rust/lancedb/src/table.rs
    symbols: [set_unenforced_primary_key]
  - path: rust/lancedb/src/table/schema_evolution.rs
    symbols: [FieldMetadataUpdate, execute_update_field_metadata]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [set_unenforced_primary_key]
  - path: rust/lancedb/src/query/wal_fusion.rs
    symbols: [PkFusion, PkFusionMemory, pk_columns, stamp_surrogate_row_ids, with_pk_fallback]
  - path: rust/lancedb/src/table/query/lsm.rs
    symbols: [pk_columns, create_lsm_plan]
---

# 未强制主键与元数据消费：登记在字段上的不可变键

## 先讲个场景

一张事件表有 event_id 列，业务上每条事件的 id 都应该唯一。开发者希望把这个意图告诉数据库：让 `merge_insert` 知道该按 event_id 配对，让 RTE 实时写路径知道该按 event_id 分片与去重，让混合检索在拿不到稳定行 id 时能用它拼一个替代的 join 键。但同时又有一批历史数据里 id 是重复的，开发者并不想让写入因为重复而失败。

LanceDB 给出的答案是「未强制主键」（unenforced primary key）：调用 `table.set_unenforced_primary_key(["event_id"])`，把这个列登记为主键，但写入时**不做唯一性校验**。它不是一个约束，而是一段写在 schema 字段元数据里的声明——谁要用，谁自己去读。登记成功后不可更改：再调一次想换成别的列会被拒。本页讲清这段登记如何落进字段元数据、哪些请求会被拒绝、以及谁在消费它。Lance 内核对这段元数据如何持久化不在本仓，本页只写到 lancedb 的登记、校验与消费交接处。

<figure class="wiki-viz" data-viz="lancedb-pk-metadata-field-layout" data-kind="struct-layout" data-title="主键登记落在字段元数据里的布局"></figure>

## 一句话职责

`set_unenforced_primary_key` 把单列登记为表主键：只写一段 schema 字段元数据、不校验数据唯一性；`validate` 在提交前拒绝复合键、未知列、不支持类型与重复登记，登记结果供 `merge_insert`、RTE 分片写入和混合检索的替代行标识消费。

## 机制是什么

### 「未强制」是什么意思

`primary_key` 模块（rust/lancedb/src/table/primary_key.rs）的模块注释说得很直接：`set_unenforced_primary_key` 通过写 Lance schema 字段元数据把一列登记为主键；「unenforced」意味着 LanceDB **不检查写入的唯一性**，这个键只是给 `merge_insert` 这类特性消费的元数据。表级注释进一步说明：只支持单列主键，且一旦设定不可更改。翻译成实践就是——同一列可以出现重复值，数据库不会拦；登记只是「贴标签」，不是「立规矩」。

这与传统数据库的主键约束是根本不同的：传统主键在建表/加约束时扫描全表验证唯一性，之后每次写都维护唯一索引；这里一次元数据提交就完事，代价是任何依赖唯一性的机制都必须自己处理重复——比如源侧同一键出现多次时 `merge_insert` 的行为是未定义的。

### 登记落在字段上，不进数据页

`install_edit()` 返回一个 `HashMap<String, Option<String>>`，包含两个键：`LANCE_UNENFORCED_PRIMARY_KEY` 映射到 `None`（表示删除这个旧标记），`LANCE_UNENFORCED_PRIMARY_KEY_POSITION` 映射到 `Some("1")`（表示写入 1 号位置）。位置是 1 起始的；`Schema::unenforced_primary_key` 把位置 0 当作遗留的「没有指定位置」回退，所以登记时会清掉旧的布尔标记，只让位置生效。这两个键是 `lance_core::datatypes` 里的常量，lancedb 只负责组装这段 edit，真正写进 schema 的是底层的 `replace_field_metadata`。

因为这是字段元数据而非数据页内容，登记一次的成本就是一次 schema 提交：不改任何数据行，不重写任何分片。这也解释了为什么时间旅行与分支对它是安全的——元数据变更跟其他变更一样进入新版本。

### 复合键、未知列、类型与不可变四道校验

`validate(schema, columns)` 是本地表与远端表共用的校验函数，保证两边拒绝同样的请求、给出同样的消息。它依次检查：

1. `columns` 为空 → `InvalidInput`「a column is required」；
2. 多于 1 列 → 「compound primary keys are not supported, got N columns」；
3. 已有主键 → 「an unenforced primary key is already set on this table; changing it is not supported」；
4. 列不存在 → `schema.field(column)` 返回 `None` 报「column '…' not found on table」；
5. 类型不支持 → 报「has dtype … which is not supported as a primary key. Supported: Int32, Int64, Utf8, LargeUtf8, Binary, LargeBinary, FixedSizeBinary」。

类型白名单由 `is_supported_pk_dtype` 给出，只用 `matches!` 匹配这七种 Arrow 类型。不可变那道校验的注释特别说明：Lance 提交层才是「不可变」的真正来源（它还覆盖并发写竞争），这里的检查只是为了早失败、给出清晰消息。

<figure class="wiki-viz" data-viz="lancedb-pk-register-reject-fork" data-kind="flow-chart" data-title="登记请求在复合键、未知列、重复登记下的拒绝分叉"></figure>

### 谁消费这段元数据

登记不是自娱自乐，有三类消费方：

- **`merge_insert`**：RTE 路径要求 `on` 列等于表的主键（或留空默认用主键），没有主键就无法走实时写路径；标准路径虽不强制用主键，但文档把它作为配对键的自然来源。
- **RTE 分片写入与读**：`enable_rte` 要求表先声明主键（否则 `merge_insert` 无法按它去重与分片）；`create_lsm_plan` 的 `pk_columns` 直接读 `dataset.schema().unenforced_primary_key()`，空则报「the MemWAL LSM scanner requires an unenforced primary key」。
- **混合检索的替代行标识**：`wal_fusion.rs` 里 `PkFusion` 在主键场景下用主键列拼一个代理 `_rowid`，让向量与全文两腿仍能 join；`pk_columns` 读字段元数据直接解析位置与旧布尔标记，因为远端表只有 Arrow schema、没有 Lance schema 的字段 id。

三者都只读元数据、不验证唯一性——这正是「登记供消费、不参与校验」的含义。

## 数据结构长什么样

### 两个元数据键与位置语义

`LANCE_UNENFORCED_PRIMARY_KEY` 是遗留布尔标记，值形如 `"true"`；`LANCE_UNENFORCED_PRIMARY_KEY_POSITION` 是位置标记，值为十进制字符串。`install_edit()` 把前者设为 `None`（删除）、后者设为 `Some("1")`（写入），于是无论旧 schema 里有没有布尔标记，登记后都统一到「位置 1」。位置语义在消费侧被还原：`pk_columns` 先按 position 解析 `u32`，解析不到再回退到布尔标记（值为 truthy 时当作位置 0），然后按「有位置的排前面、按位置升序；遗留的排后面、按声明顺序」排序。这套排序与 Lance 自身保持一致。

### FieldMetadataUpdate 与字段定位

本地路径 `set_unenforced_primary_key` 最终构造 `vec![(field_id_to_u32(field.id, &field.name)?, metadata)]`，调 `dataset.replace_field_metadata(updates)`。`field_id_to_u32` 把 `i32` 的 field id 转成 `u32`，负值报内部错误。远端路径则构造 `FieldMetadataUpdate { path: columns[0].to_string(), metadata: primary_key::install_edit(), replace: false }`，走 `update_field_metadata` 端点；`execute_update_field_metadata` 用 dot-path 定位字段，`replace: false` 表示合并而非整体替换。两条路径最终都由 Lance 提交层完成同样的元数据安装，远端先用 `LanceSchema::try_from(arrow_schema)` 把 Arrow schema 转成 Lance schema 再跑同一份 `validate`。

### PkFusion 的替代行标识

`PkFusion` 有两个字段：`columns: Vec<String>` 是主键列名，`injected: Vec<String>` 是调用方没投影、但为了拼代理 id 必须临时加进来的列。`injected` 的存在是因为 `stamp_surrogate_row_ids` 需要从结果批里读到主键列；如果调用方只投影了向量与分数，主键不在其中，就得先注入再在返回前 `strip` 掉。`stamp_surrogate_row_ids` 用 Arrow 的 `RowConverter` 把主键列按首见顺序映射成稠密 `u64`，写进名为 `ROW_ID` 的列——这样所有 reranker（包括硬编码这个名字的第三方实现）无需修改就能跑。

### 记忆窗口 PkFusionMemory

远端表持有一个 `PkFusionMemory(Mutex<Option<Instant>>)`，记住「这张表拒绝过 `_rowid`」这件事。TTL 是 30 秒：`learned()` 检查记录在不在窗口内；`note()` 记下当前时刻；`forget()` 在写规格被本句柄移除时清掉。窗口存在的唯一目的是防止记忆比写规格活得更久——如果别人通过另一个句柄移除了写规格，本机晚一点察觉只会让查询继续走主键（在基准表上仍是合法读），但不会永久错下去。

### 两处 pk_columns 为什么不一样

仓里有两份同名函数，读的是同一个语义却来自不同 schema 形态。RTE 读侧的 `table/query/lsm.rs::pk_columns(dataset)` 拿的是 Lance `Dataset`，直接调 `dataset.schema().unenforced_primary_key()`，拿回的是已经解析好的字段列表，只需 `.name.clone()`。融合路径 `query/wal_fusion.rs::pk_columns(schema)` 拿的却是 Arrow `Schema`，因为远端表只有 `describe` 返回的 Arrow schema、没有 Lance schema 的字段 id；它只能遍历字段的 metadata，手工解析位置标记，解析不到再回退到遗留布尔标记。两处最终都按「有位置的在前、按顺序；遗留的在后、按声明顺序」排列，保证与 Lance 自身一致。理解这层差异，才不会以为其中一处是重复代码。

### 远端路径的 schema 转换

远端 `set_unenforced_primary_key` 先 `check_mutable`，再取 `self.schema().await?` 得到 Arrow schema，用 `LanceSchema::try_from(arrow_schema.as_ref())` 转成 Lance schema，再喂给同一个 `primary_key::validate`。转换失败报 `Error::Schema`。随后它构造 `FieldMetadataUpdate { path: columns[0].to_string(), metadata: install_edit(), replace: false }` 调 `update_field_metadata` 端点——`replace: false` 是关键：它只合并这两个键，不会把字段上的其他元数据（例如计算列声明）整体抹掉。服务端提交层再做与 native 相同的安装与冲突检查。

<figure class="wiki-viz" data-viz="lancedb-pk-consumer-usage-matrix" data-kind="matrix-grid" data-title="主键消费方与各自用途的对应矩阵"></figure>

## 怎么实现的

### 第一步：表层把可迭代列收成字符串切片

`Table::set_unenforced_primary_key<I, S>(&self, columns: I)` 接受任意可迭代、元素可转 `String` 的输入。`new` 把每个元素转成 `String` 收进 `owned`，再借出 `Vec<&str>` 传给 `self.inner.set_unenforced_primary_key(&borrowed)`。表层只做 ergonomics 的转换，所有校验都在下层。注意 `columns` 可以是 `["id"]` 这种数组，也可以是单个元素——但「单列」的约束由 `validate` 决定，不是表层签名。

### 第二步：native 表过 ensure_mutable 与 validate

`NativeTable` 的实现转入 `primary_key::set_unenforced_primary_key`。它先 `ensure_mutable()` 确认句柄可写，再 `dataset.get().await?` 取当前 schema，调 `validate(dataset.schema(), columns)?` 拿到目标 `LanceField`。校验失败时表版本不变。通过后把 `field.metadata.clone()` 拿出来，逐项应用 `install_edit()` 的增删，构造 `(field_id, metadata)` 更新项。

### 第三步：replace_field_metadata 提交并换句柄

`dataset.replace_field_metadata(updates).await?` 是交给底层 Lance 的提交动作；成功后 `table.dataset.update(dataset)` 把句柄换成带新元数据的版本。提交层才是「主键不可变」的真正守卫——它覆盖并发写竞争；`validate` 里的「已设置则拒绝」只是提前给出清晰消息。远端路径同理：先 `check_mutable`、转 schema、`validate`、再 `update_field_metadata`，由服务端提交层完成同样的安装。

### 第四步：merge_insert 用 on 对齐主键

当表带 RTE 写规格时，`lsm_dispatch_decision` 取 `dataset.schema().unenforced_primary_key()` 得到 `pk_cols`；如果调用方给的 `on` 非空且不等于 `pk_cols`，报「`on` columns … must match the table's unenforced primary key …; pass an empty `on` to default to the primary key」。留空的 `on` 默认用主键。这一步把「登记」变成「实际按它配对」——没有主键，RTE 路径根本走不通。

### 第五步：读侧用主键去重与造代理 id

RTE 读路径 `create_lsm_plan` 调 `pk_columns` 从数据集拿主键列名，扫描器按主键去重、新代次胜出；混合检索在 `_rowid` 被拒时由 `with_pk_fallback` 走 `PkFusion::resolve`：`prepare_leg` 用 `inject_pk_columns` 把主键列补进两腿的投影，`stamp` 把两腿的主键映射成同一个 `ROW_ID`，融合完成后 `strip` 掉代理列与注入列。若表没有主键，`stamp_surrogate_row_ids` 报「hybrid search on an RTE table needs an unenforced primary key to deduplicate on, and this table declares none」。

## 一次操作里数据怎么变

### 登记只改元数据不改行

一次成功的登记产生一个新版本，但数据行一字不动：`replace_field_metadata` 只改 schema 里那个字段的 metadata map——删掉旧的布尔标记、写入位置 1。表的数据文件、分片布局、索引都不变。这一点和 add/delete 产生的新版本在「版本前进」上相同，但在「改了什么」上完全不同：这里是 schema 级变更，不是行级变更。

### 登记后写入不做唯一性校验

因为「unenforced」，即使主键列有重复值，add 与 merge_insert 都照常写入。真正遇到重复键的是消费方：`merge_insert` 在源侧同一键出现多次时行为未定义（可能复制出多行）；RTE 去重时新代次胜出，但重复键的先后由写入顺序决定。开发者若需要唯一性，必须在写入前自己保证源侧键唯一——数据库不会替你检查。

### 不可变意味着只能「一次提交」

第二次登记会撞上 `validate` 的第三道校验，直接报「already set … changing it is not supported」，版本不变。想换主键只能删列重建或覆盖表——那会产生一个全新的表身份。远端表还额外用 `PkFusionMemory::forget()` 处理写规格移除后的记忆失效，避免 30 秒窗口过后仍误走主键路径。

### 消费链条上的一次融合

把混合检索放进时间线看，登记的用途更具体：查询先按 `_rowid` 走，RTE 表会拒绝；`with_pk_fallback` 捕获包含「does not support with_row_id」的错误——这是与服务端约定好的一句话，而非错误码；若调用方显式要 `_rowid`，直接报「cannot return _rowid」；否则记下这次拒绝，`PkFusion::resolve` 读 schema 得到主键列，算出哪些列没被投影需要注入。`prepare_leg` 把主键补进向量腿与全文腿，`stamp` 把两腿各自按首见顺序映射成同一个 `ROW_ID`，融合算法照常按 `_rowid` 去重，最后 `strip` 去掉代理与注入列。主键在这里只是「稳定的 join 材料」，没有任何唯一性承诺被检查。

### 并发提交下的失败面

`validate` 通过不等于登记一定成功。`ensure_mutable` 只检查句柄身份；真正的不可变与冲突由 Lance 提交层裁决。如果两个写者同时给一张没有主键的表登记不同列，两边都可能通过 `validate`，但提交层只会让一个成功，另一个收到冲突错误。这是「不可变由提交层兜底」的实际含义——应用层不持有跨进程的锁，正确性来自版本化提交的原子性。调用方应把登记当成一次可能失败的版本提交来重试，而不是当成一次必定成功的配置修改。

## 关键取舍

### 一次元数据提交 vs 全量唯一性检查

不校验唯一性让登记几乎零成本，也避免了为历史脏数据做全表扫描。代价是唯一性责任外推给调用方，且消费方必须自己处理重复——这正是 `merge_insert` 多匹配未定义、`stamp_surrogate_row_ids` 用首见顺序做稳定映射的原因。选这个设计就是选「轻登记、重消费」。

### 共用 validate 保证本地与远端一致

native 与 remote 两条路径都把请求喂给同一个 `primary_key::validate`，错误文案逐字一致；远端还用 `LanceSchema::try_from` 把 Arrow schema 转成 Lance schema 再校验。这让「同一条非法请求在本地和远端得到同样拒绝」成立，代价是两条路径都得先取到 schema——远端那次 `describe` 往返无法省掉。

### 不可变由提交层兜底

`validate` 的「已设置则拒绝」只是早失败，真正的不可变由 Lance 提交层保证（覆盖并发竞争）。这比在应用层用锁可靠，但意味着 `validate` 通过不代表最终一定成功——并发写仍可能让提交失败，调用方要能接受提交层返回的冲突错误。

## 边界与常见误解

- **「主键」不等于唯一约束**：写入不做唯一性检查，重复值能进表；把 `set_unenforced_primary_key` 当成传统主键约束用会踩坑。
- **只支持单列**：复合键直接报「compound primary keys are not supported」，哪怕 `columns` 是可迭代对象也一样；要复合语义只能自己造一个组合列。
- **登记后不可改**：第二次调用会报「already set … changing it is not supported」；想换键得重建表。
- **类型白名单只有七种**：Int32、Int64、Utf8、LargeUtf8、Binary、LargeBinary、FixedSizeBinary；浮点、布尔、日期、struct 等都不接受。
- **远端表只有 Arrow schema**：`wal_fusion.rs` 的 `pk_columns` 直接读字段元数据而非 `LanceSchema::unenforced_primary_key()`，因为远端只有 `describe` 返回的 Arrow schema，没有字段 id——这是两处 pk_columns 实现不同的原因。
- **替代 `_rowid` 是临时的**：`PkFusion` 被标注为 RTE 不支持 `_rowid` 的 stopgap，代理 id 在融合后会被 `strip` 掉，不会出现在结果里；显式要 `_rowid` 的查询会被拒。
- **登记通过不等于提交成功**：并发写可能让两边都过 `validate`，但最终只有一个登记被提交层接受，另一个收到冲突错误；要把登记当可能失败的版本提交来重试。
- **远端多一次 schema 往返**：远端登记要先 `describe` 拿 Arrow schema 再转 Lance schema，本地则直接持有；调用远端登记时要注意这次网络往返与转换失败的可能。
- **位置标记才作数**：遗留布尔标记只作为回退，登记后会清掉它；自己手写字段元数据时若只写布尔标记，排序会落在有位置标记的字段之后。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/lancedb/src/table/primary_key.rs` | `validate` / `install_edit` / `set_unenforced_primary_key` | 共用校验、元数据 edit、native 提交 |
| `rust/lancedb/src/table.rs` | `set_unenforced_primary_key` | 表层可迭代参数收束 |
| `rust/lancedb/src/table/schema_evolution.rs` | `FieldMetadataUpdate` / `execute_update_field_metadata` | dot-path 字段元数据更新 |
| `rust/lancedb/src/remote/table.rs` | `set_unenforced_primary_key` | 远端校验与 update_field_metadata 端点 |
| `rust/lancedb/src/query/wal_fusion.rs` | `PkFusion` / `pk_columns` / `stamp_surrogate_row_ids` | 混合检索的代理行标识 |
| `rust/lancedb/src/table/query/lsm.rs` | `pk_columns` / `create_lsm_plan` | RTE 读侧主键去重 |

## 参考

- [LanceDB 官方文档](https://docs.lancedb.com/)
- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)
- [LanceDB 混合检索文档](https://docs.lancedb.com/guides/hybrid-search)

## 与主核 / AI 的关系

未强制主键是「把意图写进元数据、让各消费方自行兑现」的范例，与主核 `engine/db/` 里由约束系统强制执行的键约束形成对照：前者轻登记、把责任交给写入方与消费方，后者重校验、把不变量收在内核。两者没有优劣之分，只是在「历史脏数据容忍度」与「消费方复杂度」之间取了不同的点。

对 AI 工程而言有三个要点：登记主键前先自己保证源侧键唯一，否则 merge 与融合的结果会随写入顺序变化；把「登记成功」当成一次 schema 提交纳入版本管理，别以为它不改数据就没有版本；看到 `_rowid` 相关报错时知道那是 RTE 尚不支持稳定行 id 的临时绕行，不是查询写错了。理解这三点，agent 才能正确地设计写入前去重与结果对齐策略。
