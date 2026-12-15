---
project: lancedb
feature: clone-rename-drop
title: 克隆、改名与删除：表级管理动作
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/database.rs
    symbols: [CloneTableRequest, Database, rename_table, drop_table, drop_table_async]
  - path: rust/lancedb/src/database/listing.rs
    symbols: [ListingDatabase, clone_table, rename_table, drop_table, drop_tables, table_uri]
  - path: rust/lancedb/src/database/namespace.rs
    symbols: [LanceNamespaceDatabase, clone_table, rename_table, drop_table]
  - path: rust/lancedb/src/remote/db.rs
    symbols: [RemoteDatabase, rename_table, submit_drop_table, drop_table_async]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [RemoteTable, branch]
  - path: rust/lancedb/src/connection.rs
    symbols: [Connection, CloneTableBuilder, rename_table, drop_table, drop_table_async]
---

# 克隆、改名与删除：表级管理动作

## 先讲个场景

数据科学家要在生产表上做一个破坏性实验，又不想影响线上查询。他先用 `clone_table` 复制出一张实验表，在里面改 schema、灌测试数据；实验结束把表改名归档，最后删除。这三件事看起来都是「动一下目录」的简单操作，但落到 LanceDB 里各有各的边界：克隆目前只有浅克隆可用，克隆体和源表共享数据文件却各有 manifest；改名在嵌入式目录模式根本不支持，企业版和命名空间后端才实现；删除则可能是同步完成，也可能返回一个 Job 让调用方等物理清理结束。本页讲清这三个动作各自走到哪一层、哪些分叉会让它们失败。

一个贯穿三者的约束是后端能力不同。`CloneTableRequest` 带着 `exist_ok`、目标名、命名空间、源 URI、源版本或 tag、浅克隆开关等字段，但 `ListingDatabase` 只实现浅克隆、拒绝命名空间与非浅克隆；`LanceNamespaceDatabase` 直接拒绝 clone；企业版远端则走服务端。理解「哪个后端支持哪个动作」，比记住某个 API 的名字更重要。

<figure class="wiki-viz" data-viz="lancedb-clone-rename-drop-relate" data-kind="graph-relate" data-title="克隆体与源表在文件层面的共享关系"></figure>

## 一句话职责

把表的复制、改名与删除翻译成后端动作：浅克隆共享数据文件但独立 manifest，改名按后端能力分发，删除分同步与异步清理两条路径，失败在入口处就报清楚。

## 机制是什么

### 三个动作都是数据库级操作

`clone_table`、`rename_table`、`drop_table` 不在单张表句柄上，而在 `Database` trait 与 `Connection` 上。表句柄负责读写数据，库句柄才管表的生命周期。`Database` trait 的签名体现了粒度差异：`clone_table(CloneTableRequest)` 带完整请求对象，`rename_table(cur_name, new_name, cur_namespace_path, new_namespace_path)` 带四个参数——改名支持跨命名空间，`drop_table(name, namespace_path)` 带名字与命名空间。`drop_table_async` 另有默认实现，让支持后台清理的后端返回 Job。

### CloneTableRequest 是一个多字段请求

`CloneTableRequest` 带 `exist_ok`、`target_table_name`、`target_namespace_path`、`source_uri`、`source_version`、`source_tag`、`is_shallow`、`namespace_client` 八个字段。构造器 `new(target, source_uri)` 给出默认值：`exist_ok=false`、根命名空间、不指定版本与 tag、`is_shallow=true`、无命名空间客户端。`CloneTableBuilder` 提供链式方法逐个设置，最后 `execute()` 调 `parent.clone_table(request)`。注意 `source_version` 与 `source_tag` 互斥，同时给会报 `InvalidInput`。

### 浅克隆共享数据、独立 manifest

结构体注释写得很清楚：浅克隆创建一个与源表共享底层数据文件的新表，但有独立 manifest，因此两表可以各自独立演进，初始时共享同一份数据、删除与索引文件。这就是为什么删掉源表后浅克隆可能失效——共享的文件被删除或版本清理后，克隆体的 manifest 仍指向它们。深克隆（`is_shallow=false`）在 `ListingDatabase` 里直接报 `Deep clone is not yet implemented`，`CloneTableBuilder::is_shallow(false)` 的文档也明说 not yet implemented。选题里「克隆可分深浅两档」的规划在这里要按实仓修正：请求有深浅开关，但落地只支持浅克隆。

### 改名是三类后端的三套实现

`ListingDatabase::rename_table` 对任何非空命名空间都报 `NotSupported`，即使都在根命名空间也直接返回 `rename_table is not supported in LanceDB Embedded`。`LanceNamespaceDatabase::rename_table` 构造 `RenameTableRequest`，带当前表 id、新表名与可选新命名空间，交给 namespace 客户端执行；目标名冲突时把 `TableAlreadyExists` 的名字换成新名字再上抛。`RemoteDatabase::rename_table` 用 `$` 复合标识拼出当前表路径，POST `/v1/table/{identifier}/rename/`，body 带 `new_table_name` 与可选 `new_namespace`，成功后把缓存条目从旧键移到新键。三种实现对应三种存储模型，不是同一段代码的三分支。

### 删除是「先摘名、再清文件」

`ListingDatabase::drop_table` 把根命名空间的表交给 `drop_tables`。后者先 `commit_handler.delete(&full_path)` 从编目里删掉表项，再 `object_store.remove_dir_all(full_path)` 物理删除目录。顺序是关键：先摘名让表立即不可见，再慢慢删文件。注释还说明一个细节：批量删除时某个名字失败不能挡住后面的名字——每个名字单独尝试，第一个错误被记下但循环继续，最后统一返回第一个错误。`NotFound` 被映射成 `TableNotFound`，其他错误原样上抛。

### 远端删除返回 Job

企业版 `drop_table` 只是 `submit_drop_table(...).map(|_| ())` 的薄包装，`submit_drop_table` POST `/v1/table/{identifier}/drop/` 后从缓存里移除表。`drop_table_async` 则解析响应里的 `job_id`：有就返回追踪清理的 `Job`，202 但没有合法 id 报 Http 错误，非 202 且无 id 返回一个 done 的 Job。`Connection::drop_table_async` 的文档明确说表可能在物理数据移除前就不可见，调用方要 `Job::wait()` 等清理完成。本地后端在返回句柄前就完成删除。

<figure class="wiki-viz" data-viz="lancedb-clone-rename-drop-rename-machine" data-kind="step-machine" data-title="改名请求从旧名到新名的推进"></figure>

## 数据结构长什么样

### CloneTableBuilder 的链式槽

`CloneTableBuilder` 持有 `parent: Arc<dyn Database>` 与 `request: CloneTableRequest`。链式方法 `exist_ok`、`source_version`、`source_tag`、`target_namespace`、`is_shallow`、`namespace_client` 逐个改 request 字段；`execute()` 克隆 parent、调 `parent.clone_table(request)`，把返回的 `Arc<dyn BaseTable>` 包成 `Table::new(table, parent)`。这个 builder 与 create/open builder 是同一套风格：请求对象攒齐一次，execute 才落地。

### 源引用的三种形态

`source_uri` 可以是本地路径或对象存储 URI。`source_version: Option<u64>` 与 `source_tag: Option<String>` 指定从哪个快照克隆。`ListingDatabase::clone_table` 用 `(source_version, source_tag)` 构造 `Ref`：`(Some(v), None)` 得到 `Ref::Version(None, Some(v))`，`(None, Some(tag))` 得到 `Ref::Tag(tag)`，两者都没有则用源数据集当前版本，两者都给则报 `Cannot specify both source_version and source_tag`。这个 `Ref` 直接传给 Lance 的 `shallow_clone`。

### 删除的目录名拼接

`drop_tables` 对每个表名字拼出 `{name}.{LANCE_EXTENSION}` 作为目录名，再 `base_path.join(dir_name)` 得到完整路径。删除动作同时涉及 commit handler 与 object store：前者删编目项，后者删物理目录。查询串（`self.query_string`）也会拼回 URI，保证 `commit_handler_from_url` 拿到完整的存储配置。这套拼接与 `table_uri` 的目录即表模型对称。

### 远端标识与缓存键

`RemoteDatabase::rename_table` 用 `build_table_identifier(current_name, cur_namespace_path)` 构造 URL 路径里的复合标识，用 `build_cache_key` 构造缓存键。前者是 `$` 连接的命名空间路径加表名（服务端约定），后者是另一套长度前缀编码——两者用途不同、不能互换。改名时缓存先从旧键移除，再插到新键下；删除时 `submit_drop_table` 只移除旧键。缓存迁移让改名后打开新名字能直接命中已有句柄。

### 命名空间重命名请求

`RenameTableRequest` 来自 namespace 客户端库，字段 `id: Option<Vec<String>>` 是「当前命名空间路径 + 表名」组成的表 id，`new_table_name` 是新名字，`new_namespace_id` 是可选的新命名空间。`LanceNamespaceDatabase::rename_table` 用 `..Default::default()` 填其余字段。`DropTableRequest` 同理，用 `id: Some(table_id)` 定位。注释在 `connection.rs` 里补了一句：目录命名空间支持在其管理的表上改名，包括跨子命名空间；目录列表根表不能改名。

### 四个对象如何拼成一次动作

把上面的结构串起来看：builder 攒请求、库句柄选后端、后端拼标识与路径、物理层执行。克隆这条线上 `CloneTableRequest` 同时携带「目标」（名字、命名空间、`exist_ok`）与「源」（URI、版本或 tag），后端先校验目标再解析源，避免先把源数据集拉起来才发现目标名冲突。改名这条线上，`RenameTableRequest` 与远端 rename body 都只带新名字与新命名空间，旧身份由表 id 或 URL 路径承担——这是「按旧身份定位、按新身份提交」的共同模式。删除这条线上，`DropTableRequest` 与远端 drop URL 同样只负责定位，不需要额外的负载。三者的共同点是：请求对象把「定位信息」与「变更内容」分开装，后端按各自存储模型解释。

### 为什么三套实现不能合并

`CloneTableRequest`、`RenameTableRequest`、`DropTableRequest` 看起来都是「一个 id 加几个字段」，但 `ListingDatabase`、`LanceNamespaceDatabase`、`RemoteDatabase` 对它们的解释完全不同：目录列表用文件路径，命名空间用逻辑表 id，远端用 HTTP 标识与缓存键。若强行在客户端做一层统一模拟（比如把嵌入式改名实现成「建新表、拷数据、删旧表」），就会掩盖「这个后端本来不支持改名」的事实，还会引入拷贝期间的一致性窗口。显式返回 `NotSupported` 让调用方知道能力边界，这是 lancedb 在管理动作上的一致风格。

<figure class="wiki-viz" data-viz="lancedb-clone-rename-drop-delete-fork" data-kind="flow-chart" data-title="删除表时存在分支或依赖视图的分叉"></figure>

## 怎么实现的

### 克隆入口：builder 到后端

`Connection` 没有公开的 clone 方法，而是提供 `clone_table(target, source_uri)` 返回 `CloneTableBuilder`。用户链式配置后 `execute()` 把 request 交给 `parent.clone_table`。三个后端各有实现：`ListingDatabase` 做浅克隆，`LanceNamespaceDatabase` 直接拒绝，`RemoteDatabase` 把请求转成远端格式后发 HTTP。

### ListingDatabase 克隆：五道检查

`ListingDatabase::clone_table` 依次做：① 目标命名空间非空报 `NotSupported`；② `is_shallow=false` 报 `Deep clone is not yet implemented`；③ `validate_table_name` 校验目标名；④ 组装 `ObjectStoreParams` 与 `ReadParams`，算出 `target_uri`，尝试打开目标——存在且 `exist_ok=false` 报 `TableAlreadyExists`，存在且 `exist_ok=true` 跳过克隆，不存在才继续；⑤ 源数据集加载、`Ref` 构造、`shallow_clone` 执行，`DatasetAlreadyExists` 在 `exist_ok=true` 时吞掉。最后用 `NativeTable::open_with_params` 打开克隆体返回。

### 远端克隆：字段协商

`RemoteDatabase::clone_table` 把 `CloneTableRequest` 转成 `RemoteCloneTableRequest`，POST 到服务端。测试里出现 `("index_cache_size", request.index_cache_size.is_some())` 这样的字段存在性断言，说明远端请求按「哪些字段被显式设置」来编码。深克隆在企业版是否可用由服务端决定，客户端只透传开关。

### 改名：嵌入式直接拒绝

`ListingDatabase::rename_table` 先检查两个命名空间参数，非空就报 `NotSupported`；即使都在根命名空间，最终也返回 `rename_table is not supported in LanceDB Embedded`。这不是遗漏，而是「目录列表根表不能改名」的明确策略——目录模型下表 URI 由名字拼出，改名等于搬目录，嵌入式没有实现。

### 改名：命名空间后端

`LanceNamespaceDatabase::rename_table` 构造 `RenameTableRequest`，调 namespace 客户端的 `rename_table`。目标名冲突时把错误里的名字换成 `new_name` 再抛出，让调用方看到的是「新名字被占用」而不是旧名字。这条路径支持跨命名空间改名。

### 改名：远端后端

`RemoteDatabase::rename_table` 拼当前标识与新旧缓存键，POST rename 端点，成功后把缓存条目迁到新键。body 里只有 `new_table_name` 与可选 `new_namespace`，不传旧名字——旧名字在 URL 路径里。这保证服务端按 URL 定位、按 body 改名。

### 删除：目录列表的同步路径

`ListingDatabase::drop_table` 对根命名空间调 `drop_tables`。后者逐名执行 `commit_handler.delete` 与 `remove_dir_all`，`NotFound` 映射成 `TableNotFound`。批量删除用一个 `first_error` 记录首个失败但继续处理其余名字，最后统一返回——这让「删光所有表」不会因为一个坏名字半途而废。

### 删除：命名空间的委托

`LanceNamespaceDatabase::drop_table` 构造 `DropTableRequest`，把 namespace 客户端错误经 `map_namespace_lance_error` 映射后上抛。表 id 是命名空间路径加表名的组合，定位与改名一致。

### 删除：远端的异步路径

`RemoteDatabase::submit_drop_table` POST drop 端点、从缓存移除条目、返回 `(request_id, response)`。`drop_table` 把响应压成 `()`，`drop_table_async` 解析 `job_id` 或 202 状态决定返回可等待的 Job 还是 done Job。客户端因此能在服务端物理清理尚未完成时继续其他工作，等 Job 完成再确认资源释放。

## 一次操作里数据怎么变

### 克隆后两表的关系

浅克隆完成后，源表与克隆体各有自己的 manifest，但数据文件、删除文件与索引文件是共享的。在克隆体里 add 一行，只推进克隆体的 manifest 版本，源表看不到；在源表里 drop columns，源表 manifest 更新，克隆体仍按旧 manifest 读共享文件。麻烦出在删除：如果源表的文件被物理清理，克隆体的 manifest 就会指向不存在的对象——这就是「删源表后浅克隆可能失效」的具体机制。深克隆本应复制全部文件来切断这种依赖，但当前未实现。

### 改名后名字与缓存怎么变

远端改名成功后，旧标识不再指向表，新标识在服务端生效；客户端缓存从旧键迁到新键，所以随后 `open_table(new_name)` 能命中同一份句柄状态。命名空间改名把表 id 从旧路径迁到新路径，跨命名空间时 id 的命名空间部分也变。嵌入式不做改名，目录名始终是表名拼出来的那个，没有任何搬迁发生。

### 删除后的可见性与清理

目录列表删除先 `commit_handler.delete` 摘名，再 `remove_dir_all` 删目录——这两步之间表已经不可见，但文件还在；崩溃在中间只留下孤儿文件，不影响编目一致性。远端异步删除先让表不可见（缓存移除、服务端摘名），物理清理作为 Job 在后台跑；`Job::wait()` 返回才算真正释放。调用方若不等 Job 就重建同名表，可能撞上尚未清理的旧文件。

### 失败时的状态

克隆在写任何东西之前完成所有校验：命名空间、深浅、名字、目标存在性、源版本/tag 互斥。深克隆不支持、目标名冲突、源不存在都在 `shallow_clone` 之前报错，不留半克隆。改名在服务端成功后才迁缓存；失败时缓存保持旧键。删除在批量场景下部分成功是允许的：失败的名字保留，其余继续删，第一个错误统一上报。

## 关键取舍

### 浅克隆共享 vs 深拷贝

浅克隆几乎瞬时完成、不复制数据，代价是两表的物理生命周期耦合：删源表或清理其旧版本可能伤到克隆体。深拷贝能彻底隔离，但当前未实现。调用方必须知道「克隆体不是独立备份」，不能拿它当长期归档。

### 后端能力分发 vs 统一模拟

三个后端对同一 API 给出不同答案：嵌入式不支持改名、命名空间不支持克隆、远端都支持但异步清理。与其在客户端模拟所有能力（比如嵌入式改名去搬目录），不如显式报 `NotSupported`，让调用方清楚自己用的后端缺什么。

### 同步删除 vs 异步 Job

嵌入式删除同步完成、简单但阻塞；远端异步返回 Job、能让调用方继续工作，代价是要理解「表不可见」与「文件已清理」是两个时刻。两套语义通过 `drop_table` / `drop_table_async` 两个 API 显式区分，而不是在一个方法里按耗时切换行为。

## 边界与常见误解

- **深克隆还没实现**：`CloneTableRequest` 有 `is_shallow` 开关，但 `is_shallow=false` 在嵌入式里直接报 `Deep clone is not yet implemented`；选题里「深浅两档」只是请求层的规划。
- **克隆体不是备份**：浅克隆与源表共享数据文件，删源表或清理其旧版本会让克隆体的 manifest 指向失效对象；长期归档要用独立导出。
- **嵌入式目录表不能改名**：`ListingDatabase::rename_table` 无条件报 `NotSupported`，包括根命名空间；只有命名空间后端与企业版实现改名。
- **source_version 与 source_tag 互斥**：同时给会报 `Cannot specify both source_version and source_tag`，两者都不给就用源表当前版本。
- **exist_ok 只跳过克隆动作**：目标表已存在且 `exist_ok=true` 时不读源、不克隆，直接打开现有目标表返回，不要以为它会覆盖。
- **批量删除不短路**：`drop_tables` 里一个名字失败会被记下但循环继续，最后返回第一个错误；不要以为删到失败处就停。
- **异步删除返回时表已不可见**：`drop_table_async` 返回 Job 只代表摘名完成，物理清理还在后台；不等 `Job::wait()` 就重建同名表有风险。
- **标识拼接与缓存键是两套编码**：`build_table_identifier` 用 `$` 连接命名空间路径与表名，`build_cache_key` 用长度前缀编码，二者不可互换。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/lancedb/src/database.rs` | `CloneTableRequest` / `Database` | 克隆请求字段与三个表级管理动作的 trait 签名 |
| `rust/lancedb/src/database/listing.rs` | `clone_table` / `rename_table` / `drop_tables` | 浅克隆五道检查、改名拒绝、同步删除与批量容错 |
| `rust/lancedb/src/database/namespace.rs` | `rename_table` / `drop_table` | 命名空间后端的请求构造与错误映射 |
| `rust/lancedb/src/remote/db.rs` | `rename_table` / `submit_drop_table` / `drop_table_async` | 远端改名缓存迁移与异步删除 Job |
| `rust/lancedb/src/connection.rs` | `CloneTableBuilder` / `rename_table` / `drop_table_async` | 公开入口与 builder 链式配置 |

## 参考

- [LanceDB 官方文档](https://docs.lancedb.com/)
- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)
- [Lance 数据集浅克隆说明](https://github.com/lancedb/lance)

## 与主核 / AI 的关系

表级管理动作把「表的生命周期」做成后端能力协商的例子：同一套 API 在不同后端给出不同答案，客户端显式报不支持而不是悄悄模拟。主核 `engine/db/` 的 catalog 操作也面临类似问题——DDL 的可行范围取决于存储后端，能力边界必须在计划期说清。

对 AI 工程而言有四个要点：克隆实验表要接受浅克隆的文件共享边界，别当备份用；改名先确认后端支持，嵌入式目录表直接失败；删除要走「不可见 → 清理」两阶段语义，异步删除必须等 Job；批量删除的部分成功要单独处理失败名字。把「后端能力 + 生命周期阶段 + 失败语义」显式建模，agent 才能安全地编排表的创建、实验与回收。
