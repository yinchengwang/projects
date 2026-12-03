---
project: terminusdb
feature: json-ld
title: JSON-LD 文档到三元组的映射
page_type: feature
schema_version: 1
refs:
  - path: src/core/document/json_rdf.pl
    symbols: [json_document_triple, json_subdocument_triple, json_type_rdf_type, json_pieces_hash, is_json_document_type]
  - path: src/core/document/json.pl
    symbols: [json_elaborate, insert_document, get_document, idgen_uuid_v7]
  - path: src/core/document/normalize.pl
    symbols: [normalize_document]
---
## 一句话职责

`json_document_triple/3` 把嵌套 JSON 文档展开成 RDF 三元组，`get_document/3` 与 `json_elaborate/3` 则反向把三元组重建为 JSON，中间的 `json_pieces_hash/2` 给深层子文档做内容寻址。

## 机制是什么

TerminusDB 的文档存储是「JSON 进、RDF 存、JSON 出」。`src/core/document/json_rdf.pl`（663 行）的模块注释就叫 JSON RDF，它定义 `json_data_prefix('terminusdb:///json/')` 作为子文档属性的命名空间；`is_json_document_type/1` 判定 `sys:'JSONDocument'`，`is_json_subdocument_type/1` 判定 `sys:'JSON'`。两者的差别是：**文档顶层有严格 `@id` 校验，嵌套 JSON 片段则完全宽松**。

`json_document_triple/3` 对字典首先 `global_prefix_expand(sys:'JSONDocument', ...)` 与 `rdf:type`，然后在 `@id` 存在时用 `do_or_die(string(Doc_Id_Value), error(invalid_jsondocument_at_id_must_be_iri(...)))` 强制它必须是字符串 IRI——注释写明「@id: MUST be string IRI (xsd:anyURI) - strict validation；@type: Treated like sys:JSON - permissive」。其余属性通过 `uri_encoded(segment, Property, Encoded_Property)` 编码后展开为 `json:` 前缀谓词；每个属性值交给 `json_subdocument_triple/2`，若返回一条 `t/3` 就直接用，若返回 `hash(InnerHash, Link)` 则生成 `t(Id, Expanded_Property, Link)`——**深层嵌套被哈希折叠成一个节点引用**。

字面量映射 `json_type_rdf_type/2` 按 Prolog 类型分派：已带类型的 `X^^T` 原样保留（注释提到 `247r2^^xsd:decimal` 来自 preserve parser）、string→xsd:string、rational→xsd:decimal（用 `Val is X` 求值以保住 Rust parser 的 `r(123456,1000)` 精度）、float→xsd:double、其他 number→xsd:decimal、布尔→xsd:boolean、`null`→xsd:token。`json_pieces_hash/2` 先把反向累积的片段 `reverse` 回来，`atomics_to_string(Pieces, Input)` 拼一次，再交给 Rust 的 `utils:sha1_hex`——注释明确这条路径是为消除 `hash_atom+atom_string` 每次提取约 4.6us 的开销。

读取侧的 `src/core/document/json.pl`（18900 行）导出 `json_elaborate/3`、`json_elaborate/8`、`json_elaborate_with_contract/4`、`get_document/3..5`、`insert_document/3..8`。`src/core/document/normalize.pl` 的 `normalize_document/3` 演示了一个完整的往返：开一个 memory store，构造 `layer_descriptor{variety:branch, schema:Schema, instance:Instance}`，用 `insert_document` 写入文档，`nb_commit(Write, New_Instance_Layer)` 提交后 `get_document` 读回——**把「写再读」作为规范化手段**，任何 schema 推导、id 生成、默认值填充都自然体现在结果里。

## 怎么实现的

**写入路径。** `insert_document/3..8` 接收 JSON 字典，先经类型推断（b02）与 schema 校验（b01），再由 `json_document_triple/3` 展开。对字典的每个 `Property-Value`，`uri_encoded(segment, Property, Encoded_Property)` 把键编码进 `json:` 命名空间，`global_prefix_expand` 展开成完整 IRI；值交给 `json_subdocument_triple/2`，返回 `hash(_, Node)` 时只挂一条指向 Node 的三元组。`idgen_uuid_v7/2` 与 `idgen_hash/3` 提供两类 id 生成：时间有序的 UUID v7 与内容哈希。

**字面量编码。** `json_type_rdf_type/2` 用 `=>` 规则按类型分派，先处理已带类型的 `X^^T`，再依次处理 string、rational、float、number、boolean、null。rational 分支的 `Val is X` 把 `r(123456, 1000)` 求值成十进制字面量，避免把精确有理数降成近似浮点。string 分支还注释说 `@@id` / `@@type` 值在字典层校验时应按 xsd:anyURI 处理。

**哈希折叠。** `json_subdocument_triple/3` 用 `State = state(["Dict("], [])` 累积片段，逐项递归展开，末尾 `json_pieces_hash(Pieces_Rev, Hash)`。`reverse/2` 把反向累积的片段归位，`atomics_to_string` 一次拼好输入串，再交给 Rust 侧 `utils:sha1_hex` 计算——这条路径刻意避开了 Prolog 里逐片 `hash_atom` 的高开销。

**读取与规范化。** `get_document/3..5` 从三元组重建 JSON，`json_elaborate/3` 把图节点展开成带 `@id` / `@type` 的字典。`normalize_document/3` 把「写后读」作为规范化：在 memory store 上构造只含 instance 与 schema 的 `layer_descriptor`，调 `call_catch_document_mutation(Document, insert_document(...))` 写入并 `nb_commit`，再用 `get_document` 读回 `Normalized`；若读回失败则抛 `normalized_document_retrieval_failed`。这样任何 id 填充、默认值、类型推导都在读回结果里自然体现。

## 关键取舍

**源码事实：** `json_document_triple/3` 对 `@id` 用 `do_or_die(string(Doc_Id_Value), error(invalid_jsondocument_at_id_must_be_iri(Doc_Id_Value), _))`；`json_subdocument_triple/2` 的返回值区分 `t(_,_,_)` 与 `hash(_, Node)`；`json_pieces_hash/2` 用 `utils:sha1_hex(Input, Hash)` 且注释点名 4.6us 开销；`json_type_rdf_type/2` 把 rational 评值为 xsd:decimal；`normalize_document/3` 用 `open_memory_store(Memory_Store)` + `nb_commit` + `get_document` 做往返。

**架构推论：** 「顶层严格、嵌套宽松」让文档 id 有确定语义，而 sys:JSON 片段可承载任意结构。

**架构推论：** 「内容寻址折叠」让深层相同子结构共享节点，代价是读取时要依赖哈希反查。

**架构推论：** 「数值分类型保精度」把 Rust parser 的 rational 一路带到 xsd:decimal，避免浮点误差。

**架构推论：** 「写读往返做规范化」复用现有写入路径，避免再写一套 normalization 逻辑。

而有一处主核明显更强：**主核 `engine/db/` 的 JSONB 是 PostgreSQL 原生类型**，有 `jsonb_path_query`、`GIN` 索引与 `jsonb_pretty` 等一整套 SQL 可查询能力；TerminusDB 把 JSON 拆成三元组后，深层结构靠哈希节点与 `json:` 前缀谓词表示，查询要写 WOQL 路径或经过 `get_document` 重建——没有 `jsonb` 那样的索引与 SQL 表达式直接操作能力。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/core/document/json_rdf.pl` | `json_document_triple` / `json_subdocument_triple` | JSON 到三元组的展开与哈希折叠 |
| `src/core/document/json_rdf.pl` | `json_type_rdf_type` / `json_pieces_hash` | 字面量类型映射与内容寻址 |
| `src/core/document/json_rdf.pl` | `is_json_document_type` | 文档类型判定 |
| `src/core/document/json.pl` | `json_elaborate` / `insert_document` / `get_document` | 展开、写入与读取 |
| `src/core/document/json.pl` | `idgen_uuid_v7` | 文档 id 生成 |
| `src/core/document/normalize.pl` | `normalize_document` | 写读往返规范化 |

## 参考

- [TerminusDB 源码仓库](https://github.com/terminusdb/terminusdb)
- [JSON-LD 1.1 规范](https://www.w3.org/TR/json-ld11/)
- [PostgreSQL JSONB 文档](https://www.postgresql.org/docs/current/datatype-json.html)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 JSONB 支持，JSON-LD 映射给 agent 工程的启示有五条。

其一，**严格边界、宽松内部**。顶层 `@id` 必须合法，嵌套 sys:JSON 随意；agent 的输入校验也应对入口字段严格、对自由文本字段宽松。

其二，**相同子结构共享节点**。内容寻址哈希让重复子文档只存一份，agent 的上下文缓存也应对相同内容复用而非重复嵌入。

其三，**精度语义贯通全栈**。rational 保到 xsd:decimal 而不是降成 float，agent 的金额、时间等字段也要声明精度并全程保持。

其四，**规范化用往返实现**。`normalize_document` 靠写后读得到规范形态，agent 的格式规整可复用现有写入路径，而不是另起一套。

其五，**性能热点要有实测依据**。4.6us 的哈希转换开销被写进注释并改用 Rust 实现，agent 的优化决策也应基于测量而非直觉。
