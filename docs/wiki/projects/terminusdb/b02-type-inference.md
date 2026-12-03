---
project: terminusdb
feature: type-inference
title: 类型推断与分层约束验证
page_type: feature
schema_version: 1
refs:
  - path: src/core/document/inference.pl
    symbols: [infer_type, check_type, no_unique_type_for_document, candidate_subsumed_, inference_level_set]
  - path: src/core/document/validation.pl
    symbols: [refute_validation_objects, needs_schema_instance_validation, migration_is_weakening]
---
## 一句话职责

`infer_type/5` 为没有显式 `@type` 的 JSON 文档推断唯一主类型，`check_type/6` 则验证给定类型是否匹配，两者共同把「结构像什么」变成可判定的类型判定与 witness。

## 机制是什么

`src/core/document/inference.pl`（2172 行）的 TODO 列表用勾选标记已完成的能力：`[X] Add disjoint union`、`[X] Add enum`、`[X] Add unit`、`[X] Add ID captures`。文件开头的注释里画了一棵继承树：`Top` → `NamedThing{name}` → `Person{name}` / `Company{name,Optional[address]}`，再往下 `CompanyPerson` 与 `Something{name,address}`，并给出反例「insert_document({name:\"Gavin\"}) → Error: Could not find a principal type」——**推断不是「取最像的」，而是必须唯一**，多个候选都匹配时直接拒绝。

`infer_type/4` 系列最终都收敛到 `infer_type_(Schema, Prefixes, Super, Dictionary, Type, Annotated, Captures)`。`Super` 起点是 `'http://terminusdb.com/schema/sys#Top'`，`inference_level_set(0)` 把推断层级清零。`infer_type_or_check_/7` 按 specialization 顺序用 Prolog 的 `=>` 规则分派：`@type` 为 `"@id"` 的引用、`sys:JSON` 的非字典值（用 `escape_at_prefixed_keys/2` 把 `@id` 转成 `@@id` 存入）、显式 `@type` 的子类型判定，最后才是无类型字典的候选枚举。

**候选枚举是「先筛形状、再验约束、再比层级」三段式。** `findall(Candidate-Annotated0-...-Cand_Level, (candidate_subsumed_(Schema, Super, Candidate, Dictionary_Expanded), inference_level_set(0), check_type_candidate_(...), inference_level_read(Cand_Level)), Results)`：先用 `candidate_subsumed_` 按 `schema_matches_shape` 与 `schema_class_subsumed` 筛候选，再逐个跑 `check_type_` 并把异常包成 `thrown(...)`，然后 `exclude(failed_candidate_result, ...)` 去掉 witness/thrown。`split_cardinality_successes/3` 把「成功但有 cardinality_violation」的候选与完全 conforming 的候选分开——**约束违例不淘汰候选，只降低优先级**；只有 conforming 为空才退而使用 violating 候选。最后按 `min_list(Levels, Best_Level)` 选层级最小的候选，若并列则产出 `no_unique_type_for_document` 并列出 candidates。

## 怎么实现的

**入口合并前缀。** `infer_type/6` 先 `database_schema(Database, Schema)`、`default_prefixes(Default_Prefixes)`，再 `put_dict(Prefixes, Default_Prefixes, Merged_Prefixes)`，随后 `inference_level_set(0)` 并调 `infer_type_(... 'sys#Top' ...)`。`infer_type/7` 允许调用方指定 `Super` 起点，用于「在这个类下推断子类型」的场景。前缀合并让 schema 里的短写 `sys:`、`xsd:` 与数据库自定义前缀同时可用。

**推断后的收尾。** `infer_type_/7` 若拿到 `success(Dict)`，会额外 `update_id_field(Dict,Schema,Result)` 补齐 `@id`，再 `update_captures(Result,Middle,Out)` 把捕获到的链接与子文档写回；若拿到 witness，则原样返回并令 `In = Out`（**失败路径不消耗捕获**）。

**校验的分派顺序。** `validation.pl` 的 `refute/2` 是四段式：先 `needs_schema_validation` → `refute_schema`（schema 自身非法则 `!` 截断，不再往下）；再 `needs_schema_instance_validation` → `refute_instance_schema`（blast radius 计算）；再 `only_needs_referential_integrity_validation` → `refute_referential_integrity`；最后 `needs_local_instance_validation` → `refute_instance`。`refute_validation_objects/2` 把这段分派包成对外接口。跳过条件写得很明确：`is_schemaless(Validation_Object)`、`migration_is_weakening(Validation_Object)`、或 `config:trust_migrations` 且 commit_info 已 ground 并带 `migration` 字段。

**捕获状态单子化。** 所有 `check_type_*` 谓词都带 `captures(In, DepH-DepT, SubH-SubT, Out)` 参数，形式上是四元组的差分列表：依赖链接头尾、子文档头尾、输出状态。`update_document_links_monadic/7` 逐父链接处理，遇到 `@id` 是字典时取 `@ref` 走 `capture_ref`，否则校验是 ground 文本；`Subdoc = true` 时把父 id 也记入依赖列表。这让「校验」与「收集链接」在同一次遍历里完成，不必二次扫描文档。

## 关键取舍

**源码事实：** `infer_type_or_check_` 最后一条规则用 `findall(... candidate_subsumed_ ... check_type_candidate_ ... inference_level_read(Cand_Level) ...)`；`split_cardinality_successes/3` 把含 `cardinality_violation_in/1` 的成功归入 Violating；`Best = [Type-success(...)-...-Best_Level]` 才判定唯一，否则产出 `no_unique_type_for_document` 且带 `candidates`。`validation.pl` 的 `needs_schema_instance_validation/2` 要求 `exists(validation_object_changed, Schema_Objects)` 且 `\+ migration_is_weakening(Validation_Object)`；`refute/2` 按顺序分派 schema、schema-instance、referential-integrity、local-instance 四类检查。

**架构推论：** 「唯一性要求」让类型推断不会在歧义输入上蒙混过关，代价是需要人工补 `@type`。

**架构推论：** 「层级最小化」让最具体的类型胜出，符合直觉且可用单测穷举验证。

**架构推论：** 「基数违例降级而非淘汰」让结构近似但约束稍差的候选仍能作为后备，避免全盘失败。

**架构推论：** 「弱化迁移跳过实例校验」让文档元数据改动不触发全量重验，是性能与安全的显式取舍。

而有一处主核明显更强：**主核 `engine/db/` 的类型是 DDL 声明式的**，`CREATE TABLE ... NOT NULL` 与外键在写入时由 catalog 直接约束，错误信息带列名与约束名；TerminusDB 的 inference 靠 Prolog 搜索候选并记录 witness 字典，虽然能给出 `no_unique_type_for_document` 与候选列表，但没有主核那样与列、索引、约束一一对应的系统目录可查——诊断只能读 witness 结构，不能像 `SELECT conname FROM pg_constraint WHERE conrelid=...` 那样枚举约束。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/core/document/inference.pl` | `infer_type` / `check_type` | 类型推断与指定类型校验入口 |
| `src/core/document/inference.pl` | `candidate_subsumed_` / `inference_level_set` | 候选筛选与推断层级计数 |
| `src/core/document/inference.pl` | `no_unique_type_for_document` | 歧义类型的 witness |
| `src/core/document/validation.pl` | `refute_validation_objects` | 分层约束验证总入口 |
| `src/core/document/validation.pl` | `needs_schema_instance_validation` / `migration_is_weakening` | 影响面判定与弱化迁移豁免 |

## 参考

- [TerminusDB 源码仓库](https://github.com/terminusdb/terminusdb)
- [TerminusDB JSON Schema 文档](https://terminusdb.com/docs/json-schema)
- [PostgreSQL 约束文档](https://www.postgresql.org/docs/current/ddl-constraints.html)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的声明式约束检查，类型推断给 agent 工程的启示有五条。

其一，**歧义必须显式失败**。`no_unique_type_for_document` 带候选列表而不是挑一个，agent 在多个工具都声称能处理同一任务时也应报歧义而非随机选择。

其二，**分级优先而不是布尔判定**。cardinality 违例降级为后备候选，agent 的候选评分应支持「可用但不完美」的中间态。

其三，**用层级深度表达特异性**。`inference_level_set` 与 `min_list` 让最具体的候选胜出，agent 的规划器可用「细化步数」衡量方案具体度。

其四，**豁免要有可验证的证据**。`migration_is_weakening` 通过解析 commit_info 里的迁移操作来跳过重验，agent 的缓存命中也必须附带可检查的凭据。

其五，**校验分派要按影响面分层**。schema、实例、引用完整性、局部实例四级依次 refute，agent 的输入校验也应先结构后语义、先全局后局部。
