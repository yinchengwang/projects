---
project: mem0
feature: identity-scoping
title: 身份作用域与查询边界
page_type: feature
schema_version: 1
refs:
  - path: mem0/memory/main.py
    symbols: [_IDENTITY_KEYS, _strip_identity_keys, _build_filters_and_metadata, _validate_and_trim_entity_id, _build_session_scope]
---
## 一句话职责

把 `user_id` / `agent_id` / `run_id` / `actor_id` 从调用方自由传入的 metadata 中剥离，统一校验成记忆的租户边界与查询边界，防止跨作用域串数据。

## 机制是什么

**Mem0 用「身份参数」而非 metadata 决定记忆归属。** 模块级常量 `_IDENTITY_KEYS = ENTITY_PARAMS | {"actor_id"}`（`ENTITY_PARAMS = {"user_id","agent_id","run_id"}`）是唯一真相来源。

源码注释点明了动机（`main.py` 138–140 行）：

> Tenant-scoping fields that caller-supplied metadata must never set, on either the creation or the update path (issues #4490, #6277, #6655).

`_strip_identity_keys` 有两个分支：**创建路径**传空 `existing_payload`，metadata 里任何身份键都被丢弃并告警；**更新路径**传现有 payload，若重发相同值静默接受，只有值变了才告警。这是「幂等重发不打扰用户，越权改作用域才报警」。

**`_reject_top_level_entity_params` 拦的是另一类错误**：`search()` / `get_all()` 不接受顶层 `user_id=...`，必须用 `filters={"user_id":...}`；命中就抛 ValueError 并给出用法提示。`add()` 是例外——它接受顶层实体参数。

**`_validate_and_trim_entity_id` 是统一的 ID 归一化点**：非字符串强转 `str`（兼容整数主键），去首尾空白，拒绝空串与含内部空白的串。注释解释为何放在这里：

> Callers commonly pass integer ids (e.g. a database primary key). Coerce to str at this single validation point so scoping stays consistent across add/search/get_all/delete_all instead of crashing on `.strip()`.

## 怎么实现的

**`_build_filters_and_metadata`（314–404 行）是整个作用域机制的核心。** 它返回两个字典：

- `base_metadata_template`：写入时的 metadata 模板，只含实体参数提供的身份 + 清理后的自由 metadata；
- `effective_query_filters`：查询时的过滤条件，额外可含 `actor_id`。

关键点在创建路径的清理顺序（360–365 行）：

```python
base_metadata_template = (
    _strip_identity_keys(deepcopy(input_metadata), {}, context="add()")
    if input_metadata else {}
)
```

**先剥离再 re-pin**，避免调用方通过 metadata 把记忆写进未请求的作用域（注释引用 issue #6655）。随后逐个校验 user/agent/run_id，写入两个字典；一个都没有就抛 `Mem0ValidationError`，`error_code="VALIDATION_001"`。

**actor 有独立的优先级规则**：`resolved_actor_id = actor_id or effective_query_filters.get("actor_id")`——显式参数优先于 filters，且只进查询 filters、不进存储 metadata，因为「actor 通常由消息内容在后续阶段派生」。

**`_build_session_scope` 把 filters 压成确定性字符串**（412–419 行）：按排序后的 `user_id/agent_id/run_id` 拼 `key=value`，值经 `_escape_scope_value` 做 `%`/`&`/`=` 的百分号转义，用 `&` 连接。这个字符串就是 SQLite `messages` 表的 `session_scope`，也是「最近 10 条消息」的分区键——**身份边界不仅过滤向量检索，还隔离会话上下文**。

**`search()` 里还有一层防御**：1471–1475 行要求 filters 至少含一个实体键，否则报错；1457–1470 行对 filters 里的三个 ID 逐个做 `_validate_and_trim_entity_id`。**写入路径与查询路径共用同一套校验函数**，是这套设计最值得借鉴的地方。

## 关键取舍

**源码事实：** `mem0/memory/main.py` 135–140 行定义 `ENTITY_PARAMS = frozenset({"user_id","agent_id","run_id"})` 与 `_IDENTITY_KEYS = ENTITY_PARAMS | {"actor_id"}`；143–162 行 `_strip_identity_keys` 的 docstring 说明「On the creation path there is no prior payload, so pass an empty dict and every identity key present in metadata is dropped with a warning」。314–404 行 `_build_filters_and_metadata` 的 docstring 第 331–332 行写明「identity scope is set from the entity params only; identity keys in input_metadata are dropped」。391–397 行缺实体参数时抛 `Mem0ValidationError`，`error_code="VALIDATION_001"`。412–419 行 `_build_session_scope` 用 `_escape_scope_value` 转义 `%`/`&`/`=`。

**架构推论：** 「身份只认参数不认 metadata」堵住了最危险的越权写入路径——**自由字段与系统字段必须分离**。

**架构推论：** 「创建丢弃、更新比对」在安全性与升级体验间取平衡：**静默忽略相同值，显式告警冲突值**。

**架构推论：** 「单一校验点」让 add/search/get_all/delete_all 行为一致，**避免每个入口各写一遍 strip 导致分歧**。

**架构推论：** 「scope 字符串做会话分区」把多租户边界从向量层延伸到历史消息层——**作用域要贯穿所有存储**。

**而有一处主核明显更强：** 主核用 catalog 的表/列元数据与 `db_exec` 参数绑定统一处理对象归属；mem0 的租户边界靠 Python 层约定与字符串过滤，**没有存储层强制约束**——一旦有人绕过 SDK 直接写向量库，隔离就失效。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `mem0/memory/main.py` | `_IDENTITY_KEYS` / `_strip_identity_keys` | 身份字段剥离（140 / 143 行） |
| `mem0/memory/main.py` | `_build_filters_and_metadata` | 存储模板 vs 查询过滤（314 行） |
| `mem0/memory/main.py` | `_validate_and_trim_entity_id` | ID 统一校验（175 行） |
| `mem0/memory/main.py` | `_build_session_scope` | 会话分区键（412 行） |

## 参考

- [Mem0 源码：mem0/memory/main.py](https://github.com/mem0ai/mem0/blob/main/mem0/memory/main.py)
- [Mem0 文档：Memory 作用域](https://docs.mem0.ai/core-concepts/memory-types)
- [PostgreSQL 行级安全文档](https://www.postgresql.org/docs/current/ddl-rowsecurity.html)

## 与主核 / AI 的关系

身份作用域与主核的租户隔离在「边界应该在哪一层强制」这一问题上形成鲜明对照。

**其一，系统字段与用户字段分离。** `_strip_identity_keys` 把身份键从自由 metadata 中剥离，对应主核 catalog 里系统列与用户列的区分——**元数据不能越权改写系统语义**。

**其二，写入边界与查询边界同源。** `_build_filters_and_metadata` 用一个函数产出两个字典，对应主核 `pg_settings.source` 对配置来源的追踪——**同一份真相，不同视图**。

**其三，会话分区键。** `_build_session_scope` 的百分号转义拼接对应主核 `pg_locks` 对锁对象的规范化标识——**复合键要可确定性重建**。

**其四，校验单点化。** `_validate_and_trim_entity_id` 被 add/search/get_all/delete_all 共用，对应主核类型输入函数 `typinput` 的统一入口——**校验逻辑不能每个入口各写一份**。

**其五，存储层强制力差距。** 主核有 MVCC 快照可见性 + 行级安全，边界在存储层；mem0 靠 Python 层过滤，绕过 SDK 直写向量库就失效——**「边界要能被存储层执行，而不是靠调用者自觉」**。

**而有一处主核明显更强：** 主核 `VACUUM FULL` / `pg_locks` 让隔离与并发状态可观测；mem0 的作用域只是 payload 里的字符串字段，**没有存储级约束、没有隔离级别、没有审计谁能改边界**。

对 agent 工程的五条启示。其一，**身份字段绝不从自由文本解析**：agent 的租户/用户标识走显式参数。其二，**创建与更新区别对待**：相同值幂等、冲突值告警。其三，**单一校验点**：所有入口共享一套归一化。其四，**边界贯穿所有存储**：向量、历史、实体都要带同一 scope。其五，**边界要可审计**：谁能改作用域必须留痕。
