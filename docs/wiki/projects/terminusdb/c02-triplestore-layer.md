---
project: terminusdb
feature: triplestore-layer
title: 三元组存储与持久层实体
page_type: feature
schema_version: 1
refs:
  - path: src/core/triple/triplestore.pl
    symbols: [xrdf, xquad, xrdf_added, xrdf_deleted, safe_open_named_graph, default_triple_store]
  - path: src/core/transaction/layer_entity.pl
    symbols: [has_layer, layer_id_uri, insert_layer_object]
---
## 一句话职责

`src/core/triple/triplestore.pl` 负责打开归档或 gRPC 三元组存储、按命名图读写四元组，`layer_entity.pl` 则把每个持久层注册成图中可查的 `layer:Layer` 文档。

## 机制是什么

`triplestore.pl` 的模块注释说它「contains the database management predicates responsible for creating collections, graphs and syncing from journals」。整个模块是对 `library(terminus_store)` 的封装层，向上提供 `xrdf/4`、`xquad/5`、`xrdf_added/4`、`xrdf_deleted/4` 等统一接口，屏蔽底层是本地归档还是远程 gRPC。

存储打开有两条路径。`default_triple_store/1` 先看 `grpc_label_endpoint(Endpoint)`：若配置了远端，就 `db_path(Path)` + `assert_database_version_is_current(Path)` + `lru_cache_size(Cache_Size)` 后 `open_grpc_store(Path, Endpoint, 1, Cache_Size, Triple_Store)`；否则 `open_archive_store(Path, Cache_Size, Triple_Store)`。**本地与远端共用同一个 LRU 缓存大小配置**，缓存是存储层而非查询层的职责。另有 `memory_triple_store/1` 用 `open_memory_store` 用于测试与规范化（见 c01）。

三元组存储的可见性由「层（layer）」表达：`xrdf/4` 在层上查询，`xrdf_added/4` 与 `xrdf_deleted/4` 只查当前层的增量三元组——注释明确「Query exactly the current layer (and no deeper)」。写入走 `insert/5` 与 `delete/5`，二者都要求客体 `ground(Z)`，经 `ground_object_storage(Z,S)` 转成存储表示后调用 `nb_add_triple(Builder, X, Y, S)` / `nb_remove_triple`，返回 `Changed = 1` 或 `0`。`nb_` 前缀表示破坏性更新 builder，配合事务对象里的 `write` 字段使用。

`src/core/transaction/layer_entity.pl`（42 行）把层本身变成数据：`insert_layer_object(Context, Layer_Id, Layer_Uri)` 构造 `json{'@type': "layer:Layer", 'layer:identifier': Layer_Id}` 并 `insert_document`；`has_layer/2` 用 `ask(Askable, t(_, layer:identifier, Layer_Id^^xsd:string))` 检查层是否存在；`layer_id_uri/3` 用 `once(ask(...))` 反查层的 URI。它的测试 `test(insert_layer_object)` 在 `with_transaction` 里插入层对象，随后用 `layer_id_uri(Descriptor, Layer_Id, Layer_Uri)` 验证可读回——**层的元数据自己也是一份受版本控制的文档**。

## 怎么实现的

**全局与线程局部存储。** `global_triple_store/1` 把 store 放在动态谓词 `global_triple_store_var/1` 里，设置时用 `with_mutex(sync_storage, ...)` 保证线程安全；`local_triple_store/1` 用 `:- thread_local local_triple_store_var/1`，设置时 `asserta` 新子句而不删旧子句，因此必须配对 `retract_local_triple_store/1` 撤销。`with_triple_store/2` 用 `setup_call_cleanup(set_local_triple_store(...), Goal, retract_local_triple_store(...))` 保证无论成功失败都恢复。`triple_store/1` 的优先级是「局部 → 全局 → 默认」：若都没有，就 `default_triple_store/1` 打开并设为全局。

**查询转换链。** `xrdf/Gs,X,Y,Z` 对 `Gs` 里每个 `read_write_obj` 取 `read_write_obj_reader(G, Layer)`，然后 `pre_convert_node(X,A)` / `pre_convert_node(Y,B)` 与 `object_storage(Z,S)` 把高层 Prolog 项转成存储节点 id，执行底层 `triple(Layer,A,B,S)` 后再 `post_convert_node` 转回。四元组接口 `xquad/5` 同理但带图名。值域扫描类谓词 `xrdf_value_range/6`、`xrdf_interval_relation/6` 把范围查询下推到 terminus-store。

**写入与删除。** `insert/5` 先 `do_or_die(ground(Z), error(instantiation_error, _))`，再 `ground_object_storage(Z,S)`，`read_write_obj_builder(G, Builder)` 取出 builder，`nb_add_triple(Builder, X, Y, S)` 成功则 `Changed=1`；`delete/5` 对称调用 `nb_remove_triple`。`delete_all/1` 用 `forall(xrdf([G],S,P,O), delete(G,S,P,O,_))` 逐条删——注释没把它当成批量优化，语义简单直接。

**层实体的图操作。** `insert_layer_object/3` 构造的 JSON 文档经 `insert_document(Context, Document, Layer_Uri)` 写入，因此层对象走的是与普通文档完全一样的推断、校验与提交路径。`has_layer/2` 与 `layer_id_uri/3` 用 `ask/2` 在图里查 `layer:identifier`，后者用 `once/1` 保证唯一——**层标识到 URI 是多对一或一对一的映射，不能 nondet**。测试里先 `setup_temp_store`、`ensure_label(testlabel)`，再在 `with_transaction` 中插入并断言可读回，验证这条闭环。

## 关键取舍

**源码事实：** `default_triple_store/1` 的 gRPC 分支调用 `open_grpc_store(Path, Endpoint, 1, Cache_Size, Triple_Store)`，本地分支调用 `open_archive_store(Path, Cache_Size, Triple_Store)`；`xrdf_added/4` 的注释写「Query exactly the current layer (and no deeper)」并调用 `triple_addition(Layer,A,B,S)`；`insert/5` 用 `do_or_die(ground(Z), error(instantiation_error, _))`；`insert_layer_object/3` 构造 `json{'@type': "layer:Layer", 'layer:identifier': Layer_Id}`。

**架构推论：** 「本地与远端同接口」让事务层不必知道自己跑在哪种存储上，代价是 gRPC 延迟被隐藏在 `xrdf/4` 的枚举里。

**架构推论：** 「增量三元组独立接口」让 diff、索引与校验只取变更部分，不必全量扫描层。

**架构推论：** 「层即文档」让版本图可以直接引用层 URI，层元数据与业务数据共用同一套权限与提交路径。

**架构推论：** 「写入要求 ground 客体」把未绑定变量的写入挡在存储层之外，避免半实例化的三元组进入图。

而有一处主核明显更强：**主核 `engine/db/` 的 buffer pool 与页管理是显式的**，`pg_buffercache` 可查每个页的脏状态与命中，`shared_buffers` 可按实例调优；TerminusDB 的 `lru_cache_size/1` 只是传给 `open_archive_store` 的一个整数，没有可查询的缓存命中率、脏页刷新策略或按表隔离——缓存行为是黑盒，调优只能靠改配置重启再测。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/core/triple/triplestore.pl` | `default_triple_store` / `xrdf` | 存储打开与图查询统一接口 |
| `src/core/triple/triplestore.pl` | `xrdf_added` / `xrdf_deleted` | 当前层增量三元组读取 |
| `src/core/triple/triplestore.pl` | `safe_open_named_graph` / `xquad` | 命名图与四元组访问 |
| `src/core/transaction/layer_entity.pl` | `insert_layer_object` / `has_layer` | 层对象写入与存在性检查 |
| `src/core/transaction/layer_entity.pl` | `layer_id_uri` | 层标识到 URI 的反查 |

## 参考

- [TerminusDB 源码仓库](https://github.com/terminusdb/terminusdb)
- [terminus-store 仓库](https://github.com/terminusdb/terminus-store)
- [PostgreSQL buffer management 文档](https://www.postgresql.org/docs/current/storage-buffer.html)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 buffer pool 与页管理，三元组存储层给 agent 工程的启示有五条。

其一，**远端与本地统一接口**。gRPC 与归档存储共用 `xrdf/4`，agent 的工具适配层也应对上层隐藏后端差异。

其二，**增量访问单独成接口**。`xrdf_added` / `xrdf_deleted` 让下游只消费变化，agent 的事件流也应提供增量通道而非全量轮询。

其三，**元数据与实体同储**。层本身是 `layer:Layer` 文档，agent 的运行状态也应作为可查询数据，而不是藏在日志里。

其四，**拒绝未绑定写入**。`insert/5` 要求客体 ground，agent 的工具参数校验同样应在执行前确认所有必需字段已解析。

其五，**缓存配置显式化**。`lru_cache_size` 虽简单但至少是单一决策点；agent 的上下文缓存也应集中配置，避免散落在各组件里。
