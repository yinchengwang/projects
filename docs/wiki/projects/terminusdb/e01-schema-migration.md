---
project: terminusdb
feature: schema-migration
title: 模式迁移计划与弱化推断
page_type: feature
schema_version: 1
refs:
  - path: src/core/document/migration.pl
    symbols: [plan_schema_migration, stage_schema_migration, infer_weakening_migration, operations_are_weakening, type_weaken, perform_instance_migration]
---
## 一句话职责

`plan_schema_migration/4` 从新旧 schema 推断一组迁移操作并验证执行后等于目标，`perform_instance_migration/5` 则把操作实际应用到实例层，实现带版本记录的模式演化。

## 机制是什么

`src/core/document/migration.pl`（6652 行）开头用一整段注释定义了迁移操作语言：`delete_class`、`create_class`、`expand_enum`、`replace_class_base`、`move_class_property`、`upcast_class_property`、`cast_class_property(Class,Property,New_Type,Default_Or_Error)`、`move_class`、`change_key`、`unfoldable`、`abstract` 等。`Default_Or_Error := error | default(Default)` 明确给出缺值策略。

**迁移分弱化与强化两类。** `schema_inference_rule(weakening, Before, After, Operations) :- schema_weakening(...)` 与 `schema_inference_rule(strengthening, ...)` 分别推断。`operations_are_weakening/1` 用 `maplist(operation_is_weakening, L)` 判定一组操作是否全是弱化；源码列出的弱化操作包括 `replace_class_base`、`delete_class_base`、`replace_context_metadata`、`replace_context_documentation` 等。弱化操作的语义是「不影响既有实例」，因此 `validation.pl` 的 `migration_is_weakening/2` 可以直接跳过实例重验。

`plan_schema_migration/4` 用 `once((...))` 在三条来源里选一条：优先推断 weakening；否则若 `Recorded \= []` 用记录的操作；否则尝试 strengthening（捕获 `weakening_failure` 并 fail）。选定后 `Terms \= []`，`interpret_schema_operations(Terms, Before, Expected)` 算出预期 schema，再把 `Expected_JSON` 与 `After_JSON` 用 `atom_json_dict(... [width(0)])` 序列化后 `==` 比较——**推断出的操作必须精确重建目标 schema，否则整个计划失败**。这是 migrate 的正确性闸门。

`stage_schema_migration/4` 用 `dry_run(true), forbid_instance_rewrites(true)` 在事务上预演，再 `create_class_dictionary(Staged, Actual)` 与 Expected 做 `=@=` 比较，不符抛 `apply_unsupported_schema_migration`。`perform_instance_migration/5` 则真实执行，带重试包装 `perform_instance_migration_retry/5`。

类型层面的核心是 `type_weaken/3`：源码测试给出 `type_weaken(Mandatory, Optional, json{})` 成功而反向失败、`type_weaken('xsd:string', ListOfString, json{})` 失败（标量到列表不是弱化）、枚举变更必须是超集否则抛 `class_enum_value_change_not_a_weakening`。`infer_migration/4` 把推断出的操作写进 `commit_info.migration` 字段，让这次提交自带「为什么合法」的证据。

## 怎么实现的

**推断规则。** `schema_inference_rule/4` 有 weakening 与 strengthening 两条，分别调 `schema_weakening` / `schema_strengthening`。前者产出只含弱化操作的列表，`operations_are_weakening/1` 随后 `maplist(operation_is_weakening, L)` 逐条判定。`schema_weakening` 对枚举变更要求新集合是旧集合超集，否则抛带 `reason: class_enum_value_change_not_a_weakening` 的 `weakening_failure`；对新增属性要求 optional，否则 `class_property_addition_not_optional`。

**计划验证。** `plan_schema_migration/4` 的 `once/1` 依次选 weakening 推断、记录操作、strengthening 推断。选定 `Terms` 后必须 `Terms \= []`，再 `interpret_schema_operations(Terms, Before, Expected)` 算出预期 schema。随后把 Expected 与 After 各自序列化为 `atom_json_dict(... [width(0)])` 并用 `==` 严格比较——**只有逐字相同才算计划有效**。`migration_terms_json/4` 处理前缀收缩：若 Before 与 After 的 `@context` 相同，就按 After 的 context 把操作 JSON 收缩回短写，让记录可移植。

**预演。** `stage_schema_migration/4` 调 `perform_instance_migration_on_transaction(Before, Operations, Staged, _, [dry_run(true), forbid_instance_rewrites(true)])`，再用 `create_class_dictionary(Staged, Actual)` 与 Expected 做 `=@=`（变量等价）比较；不符抛 `apply_unsupported_schema_migration`。预演成功后再把 instance_objects 的 write 置空返回 After。

**实际执行与记录。** `perform_instance_migration/5` 用 `perform_instance_migration_retry/5` 包一层重试，最终 `perform_instance_migration_on_transaction/5` 应用操作。`infer_migration/4` 把新 Validations 转回事务对象，算出 Before/After 的 class dictionary，推断操作，执行 `perform_migration_rule/5`，再把 `atom_json_dict(Migration, Operations_List, [default_tag(json), width(0)])` 写进 `commit_info.migration`——**迁移理由成为提交文档的一部分**。

## 关键取舍

**源码事实：** `plan_schema_migration/4` 最后比较 `atom_json_dict(Expected_JSON, Expected, [width(0)])` 与 `After_JSON` 并 `Expected_JSON == After_JSON`；`stage_schema_migration/4` 传 `[dry_run(true), forbid_instance_rewrites(true)]`；`type_weaken('xsd:string', List, json{})` 的测试断言失败；`operations_are_weakening/1` 是 `maplist(operation_is_weakening, L)`；`infer_migration/4` 把操作写进 `commit_info` 的 `migration` 字段。

**架构推论：** 「推断后必须精确重建」把迁移计划变成可验证的证明，而非启发式猜测。

**架构推论：** 「弱化豁免重验」让元数据改动不触发全库扫描，但依赖操作分类的正确性。

**架构推论：** 「先 dry-run 再真实执行」把不可应用计划挡在写之前，代价是一次额外预演。

**架构推论：** 「迁移写进 commit_info」让每次 schema 变更自带理由，便于审计与重现。

而有一处主核明显更强：**主核 `engine/db/` 的 DDL 有明确的 `ALTER TABLE ... ALTER COLUMN TYPE USING ...` 与事务性 catalog 更新**，约束与索引在系统目录里可查；TerminusDB 的迁移靠 Prolog 推断操作列表并预演重建 schema，表达力覆盖嵌套文档，但「这次迁移改了什么」只能读 commit_info 里的操作 JSON，不能像 `SELECT ... FROM information_schema.columns` 那样查询模式历史。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/core/document/migration.pl` | `plan_schema_migration` | 迁移计划推断与精确重建校验 |
| `src/core/document/migration.pl` | `stage_schema_migration` | dry-run 预演与预期比对 |
| `src/core/document/migration.pl` | `infer_weakening_migration` / `operations_are_weakening` | 弱化迁移推断与分类 |
| `src/core/document/migration.pl` | `type_weaken` | 类型弱化判定 |
| `src/core/document/migration.pl` | `perform_instance_migration` | 实例层实际改写 |

## 参考

- [TerminusDB 源码仓库](https://github.com/terminusdb/terminusdb)
- [数据库 schema migration 综述（Wikipedia）](https://en.wikipedia.org/wiki/Schema_migration)
- [PostgreSQL ALTER TABLE 文档](https://www.postgresql.org/docs/current/sql-altertable.html)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 DDL 事务，模式迁移给 agent 工程的启示有五条。

其一，**变更计划必须可验证重建**。推断出的操作执行后要 `==` 目标 schema，agent 的改写计划也应先证明等价再落地。

其二，**区分安全变更与破坏性变更**。弱化迁移可豁免重验，agent 的上下文更新也应标记哪些字段变化是安全的。

其三，**先 dry-run 再实写**。预演带 `forbid_instance_rewrites`，agent 的高风险操作应先生成影响报告。

其四，**变更理由随提交保存**。commit_info.migration 记录操作来源，agent 的决策也应把「为什么改」与「改了什么」一起持久化。

其五，**类型兼容要显式定义**。`type_weaken` 拒绝标量到列表，agent 的输出格式演进也要明确哪些转换是向后兼容的。
