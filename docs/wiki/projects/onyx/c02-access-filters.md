---
project: onyx
feature: access-filters
title: 访问控制过滤与读时审查
page_type: feature
schema_version: 1
refs:
  - path: backend/onyx/context/search/preprocessing/access_filters.py
    symbols: [build_access_filters_for_user, UserAccessFilters, CCPairAccessFilter]
  - path: backend/onyx/access/access.py
    symbols: [censor_chunks_for_user, get_acl_for_user, get_access_for_documents, PUBLIC_DOC_PAT]
---
## 一句话职责

把用户身份编译成索引侧的 ACL 与 cc-pair 过滤条件，并在结果交还用户前做一次读时审查。

## 机制是什么

**onyx 的权限模型有两层，这是理解过滤机制的前提**：

第一层是**索引侧 ACL**：`DocumentAccess.to_acl()` 产出一串形如 `user_email:...` / `group:...` / `public` 的字符串，写进 chunk 的 ACL 字段。检索时用字符串集合求交决定是否可见。

第二层是**cc-pair 侧访问**：每个「连接器-凭据对」（connector credential pair，简称 cc-pair）可以是 open（谁都能看）、acl（按 ACL 看）、restricted（受控）。有些源（比如配置了「只同步但按读时权限裁剪」的源）在索引里根本不能表达完整权限，只能在读结果时再筛一遍。

`backend/onyx/context/search/models.py` 里的 `CCPairAccessMode` 三个值把这套状态说得很清楚：

```python
class CCPairAccessMode(str, Enum):
    # The cc-pair filter is off. It is built only to hide guarded cc pairs
    # (SYNC_RESTRICTED, or awaiting a first permission sync) from the old ACL
    # filter.
    OFF = "off"
    # Results use the old ACL filter; the cc-pair filter is only compared.
    SHADOW = "shadow"
    # Results use the cc-pair filter.
    ENFORCE = "enforce"
```

**`SHADOW` 这个值是整套设计里最值得注意的一处**：它表示「线上仍按旧 ACL 过滤，但新规则同时算一遍做对照」。**这是灰度切换权限模型的经典手法**——不切流、只对比，差异能被观测到之后再决定是否切 `ENFORCE`。

**`build_access_filters_for_user` 是索引侧过滤的入口**，只有 47 行文件中的 6 行有效逻辑：

```python
def build_access_filters_for_user(user: User, session: Session) -> UserAccessFilters:
    user_acl = get_acl_for_user(user, session)
    return UserAccessFilters(
        access_control_list=list(user_acl),
        cc_pair_access=_build_cc_pair_access_filter(user, user_acl, session),
    )
```

**传入 `acl_filters` 时可以跳过 DB 查询**（见 d01 的 `search_pipeline` 参数注释 `# Pre-fetched ACL filters (skips DB query when provided)`）——这是把「同一轮对话里多处要同一份权限」的重复查询合并掉。

**`_build_cc_pair_access_filter` 给出「什么时候可以不建 cc-pair 过滤器」的两条短路**：

```python
mode = get_cc_pair_access_mode(db_session)
if mode is None:
    if not has_guarded_cc_pairs(db_session):
        return None
    mode = CCPairAccessMode.OFF
access_sets = get_cc_pair_access_sets_for_user(db_session, user)
if mode == CCPairAccessMode.OFF and not access_sets.hidden_restricted_cc_pair_ids:
    return None
```

**「没有受保护 cc-pair 就不建过滤器」是性能优化**：绝大多数自托管部署没有受控源，构造一个空过滤器只是给索引查询增加无意义的 AND 条件。两条短路都先查「有没有需要保护的东西」，再决定要不要做工作。

**`user_acl` 的构造里藏着一个身份边界问题**。`_get_acl_for_user` 的 docstring 写：

```
Addresses the user was renamed away from match too. Indexed ACLs keep
naming the old one until the source system re-syncs, and the alias is
revoked as soon as the address belongs to somebody else.
```

```python
if user.is_anonymous:
    return {PUBLIC_DOC_PAT}
return {
    prefix_user_email(user.email),
    *(prefix_user_email(email) for email in user.prior_emails),
    PUBLIC_DOC_PAT,
}
```

**匿名用户的 ACL 只有 `public` 这一条**——注释写 `Anonymous users only have access to public documents.`。**改名前的旧邮箱也被加进 ACL**，因为索引里的 ACL 字符串要等源系统下次同步才会更新；但这条兼容有明确有效期——「一旦该地址被别人占用，别名立刻撤销」，否则会泄露给新主人。

**第二个大机制是「读时审查」**。`censor_chunks_for_user` 在 `backend/onyx/access/access.py` 里只有几行：

```python
"""EE post-query censoring for sources whose access is decided per user at
read time. Every path that hands chunk content to a user runs it, not only
search, since the index ACL alone lets those chunks through."""
return fetch_ee_implementation_or_noop(
    "onyx.external_permissions.post_query_censoring",
    "_post_query_chunk_censoring",
    chunks,
)(chunks=chunks, user=user)
```

docstring 那句 **`Every path that hands chunk content to a user runs it, not only search`** 是安全纪律的核心：审查必须压在「交还给用户」的每一条路径上，而不是只在搜索入口。**社区版用 `noop` 实现兜底，所以这段代码在两种版本里都能跑**。

## 怎么实现的

**`UserAccessFilters` 把两类过滤并列成两个字段**：

```python
class UserAccessFilters(BaseModel):
    access_control_list: list[str]
    cc_pair_access: CCPairAccessFilter | None
```

而 `IndexFilters` 又多一个字段：

```python
forced_document_set: list[str] | None = None
```

`models.py` 里的注释把三者分得很清：

```
Operator-forced document-set scope (NAMES, not IDs). When set, retrieval is
restricted to these sets via a standalone AND clause — distinct from
`document_set` (a user/persona OR-scope). Set only on the Search UI path
(from FORCED_DOCUMENT_SET_NAMES); None = no restriction.
```

**「OR 范围 vs AND 限制」是两种完全不同的语义**：用户的 `document_set` 是「在这些集合里任一即可」（放宽），运维强制的 `forced_document_set` 是「必须同时在这些集合里」（收紧）。`search_pipeline` 里 `force_configured_document_scope=True` 只对 Search UI 生效，聊天与其它调用方一律 `False`——**这是一条刻意限域的硬限制，注释写明 `# Left False for chat and every other caller, so they are unaffected.`**。

**`_build_index_filters` 在合成过滤器时还会校验文档集访问权**：

```python
# When the caller supplies document set names, enforce that the user has view
# access to each one. This closes the API-layer bypass where a user could
# override the persona's configured document sets with arbitrary names.
if db_session is not None:
    require_document_set_access(db_session, base_filters.document_set, user)
```

注释直接点名了它要堵的漏洞：**API 调用方可以传任意文档集名字覆盖 persona 的配置**。「用户传入的过滤器先过一遍访问校验」这条规则，是防止「过滤条件本身成为越权通道」的关键。

**`apply_search_start_floor` 把 persona 的时间下限做成「只能收紧不能放宽」**：

```python
"""The persona's search_start_date is a floor on the updated-at range that a
request can raise but never loosen."""
...
start=max(floor_starts)
```

**请求可以把起点抬高，但不能把它降回去**——用 `max` 一个函数表达「只能收紧」的单向约束。

**`censor_chunks_for_user` 之外的另一条读路径是文件访问**。`user_can_access_chat_file` 的 docstring 把「一个 file_id 可能是五种资产」这件事摊开：UserFile、persona 附加文件、chat message 文件、chat 输出文件（生成图片/发布文件/缩略图）、connector 文档。它按「最便宜的先查」排列：

```
- `UserFile` owned by the user.
- `UserFile` attached to a `Persona` the user can read ...
- `ChatMessage.files` of a session the user owns ...
- A chat output file whose chat session the user may read ...
- `Document` whose ACL grants access (covers connector-ingested files).
```

末尾还有一条 TODO 坦白说这条路不优雅：`split /chat/file into per-asset-class endpoints so the URL carries the access context and one indexed lookup suffices, instead of fanning out 4–5 queries across unrelated classes on every request.`

**`_user_can_access_connector_file` 在 Python 里重演了 OpenSearch 的 cc-pair 规则**。它的注释写 `# The query-time cc-pair rule of the OpenSearch filter, applied in Python.`——**同一套权限语义有两份实现**：一份在索引查询 DSL 里，一份在文件读取的 Python 代码里。这是「权限规则无法只写一处」的现实代价，也是最容易漂移的地方。

**`get_access_for_documents` 用 versioned implementation 做 CE/EE 分流**：

```python
versioned_get_access_for_documents_fn = fetch_versioned_implementation(
    "onyx.access.access", "_get_access_for_documents"
)
```

社区版 `_get_access_for_documents` 会主动丢弃所有 group 与 external group，注释写 `# MIT version will wipe all groups and external groups on update`。**「社区版没有高级权限，但要让数据结构保持一致」是靠这份降级实现完成的**，而不是让 EE 另起一套模型。

## 关键取舍

**源码事实：** `backend/onyx/context/search/models.py`（590 行）定义 `class CCPairAccessMode(str, Enum)` 三个值（`OFF` / `SHADOW` / `ENFORCE`，其中 `SHADOW` 注释原文 `Results use the old ACL filter; the cc-pair filter is only compared.`）、`class CCPairAccessFilter(BaseModel)`（字段 `mode` / `open_cc_pair_ids` / `acl_cc_pair_ids` / `user_acl` / `hidden_restricted_cc_pair_ids`）、`class UserAccessFilters(BaseModel)`（字段 `access_control_list` / `cc_pair_access`），以及 `IndexFilters.forced_document_set` 注释 `Operator-forced document-set scope (NAMES, not IDs)... distinct from `document_set` (a user/persona OR-scope)... None = no restriction.`。`backend/onyx/context/search/preprocessing/access_filters.py`（47 行）定义 `build_access_filters_for_user`、`_build_cc_pair_access_filter`，短路原文 `if mode is None: if not has_guarded_cc_pairs(db_session): return None` 与 `if mode == CCPairAccessMode.OFF and not access_sets.hidden_restricted_cc_pair_ids: return None`。`backend/onyx/access/access.py`（386 行）定义 `censor_chunks_for_user`、`get_acl_for_user`、`_get_acl_for_user`、`get_access_for_documents`、`_get_access_for_documents`、`user_can_access_chat_file`、`_user_can_access_connector_file`、`get_censoring_enabled_sources`；`_get_acl_for_user` 原文 `if user.is_anonymous: return {PUBLIC_DOC_PAT}` 及 `prior_emails` 别名与 `the alias is revoked as soon as the address belongs to somebody else`；`_get_access_for_documents` 注释 `# MIT version will wipe all groups and external groups on update`；`_user_can_access_connector_file` 注释 `# The query-time cc-pair rule of the OpenSearch filter, applied in Python.`；`censor_chunks_for_user` docstring 原文 `Every path that hands chunk content to a user runs it, not only search`；`user_can_access_chat_file` 末尾 TODO `split /chat/file into per-asset-class endpoints... instead of fanning out 4–5 queries`。

**架构推论：** `SHADOW` 模式是**把权限模型切换做成可观测的灰度**：线上行为不变、新规则只做对照。这比「直接切 ENFORCE 再回滚」安全得多，代价是两套规则要在一段时间内同时维护。

**架构推论：** 「没有受保护对象就不建过滤器」是**把空查询优化成零查询**。两次短路都在问「有东西要保护吗」，而不是先构造过滤器再让索引层判空——省掉的是 DB 往返，不是几行 Python。

**架构推论：** 把 `prior_emails` 加进 ACL 并注明「别名会随地址被占用而撤销」，是**对『身份随时间变化』这一现实的显式建模**。它承认索引数据滞后于用户表，但又给兼容加了一个明确的失效条件。

**架构推论：** `forced_document_set` 的 AND 语义与 `document_set` 的 OR 语义并存，是**把「用户想要的范围」和「运维强制的范围」分开表示**。混在一起就会出「用户传个名字就能绕过 persona 配置」的漏洞——`require_document_set_access` 正是为堵这个漏洞存在。

**架构推论：** 读时审查压在「所有交还路径」而不是「搜索入口」，是**把安全边界放在出口而非入口**。这是正确的方向：入口可能有很多，出口只有一个。但代价是 `_user_can_access_connector_file` 要在 Python 里重写一遍 OpenSearch 的 cc-pair 规则——**同一语义两份实现，是长期漂移风险**。

**而有一处主核明显更强：「权限规则要能集中声明并被数据库强制」。** onyx 把 ACL 编译成字符串集合传给索引，再把同一规则在 Python 里复述一遍；**主核可以用 `ALTER TABLE ... ENABLE ROW LEVEL SECURITY` 加 policy，让所有查询路径无条件走同一条规则**——不存在「某个入口忘了审查」的问题。

对 agent 工程最直接的价值有五条。其一，**「权限切换要有 SHADOW 阶段」**：先只对比不切流，差异可见了再 enforce。其二，**「空权限域要做零查询短路」**：没有受保护对象就别构造过滤器。其三，**「身份历史要入 ACL，但要写失效条件」**：改名/换邮箱的兼容必须有截止点。其四，**「用户范围与强制范围分字段」**：OR 与 AND 语义不能混，否则 API 层能越权。其五，**「规则要只写一处」**：onyx 在索引 DSL 与 Python 各写一遍 cc-pair 规则是明确的债务；agent 的工具权限应当像 PG 的 RLS 一样集中在策略层。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `backend/onyx/context/search/preprocessing/access_filters.py` | `build_access_filters_for_user` | 编译用户 ACL + cc-pair 过滤器（47 行文件） |
| `backend/onyx/context/search/preprocessing/access_filters.py` | `_build_cc_pair_access_filter` | 两条短路决定「要不要建 cc-pair 过滤器」 |
| `backend/onyx/context/search/models.py` | `CCPairAccessMode` | `OFF` / `SHADOW` / `ENFORCE` 三态灰度模型 |
| `backend/onyx/context/search/models.py` | `CCPairAccessFilter` | open / acl / restricted 三组 cc-pair ID 与用户 ACL |
| `backend/onyx/context/search/models.py` | `UserAccessFilters` / `IndexFilters` | ACL 二元组与 OR/AND 双范围语义 |
| `backend/onyx/context/search/models.py` | `BaseFilters` | 文档集、源、时间、标签的用户可选过滤器 |
| `backend/onyx/access/access.py` | `get_acl_for_user` | 用户身份 → ACL 字符串集合（含匿名与 prior_emails） |
| `backend/onyx/access/access.py` | `censor_chunks_for_user` | EE 读时审查入口，社区版 noop |
| `backend/onyx/access/access.py` | `user_can_access_chat_file` | 五类资产的统一文件访问判定 |
| `backend/onyx/access/access.py` | `_user_can_access_connector_file` | 在 Python 里复述 OpenSearch 的 cc-pair 规则 |

## 参考

- [onyx 源码仓库](https://github.com/onyx-dot-app/onyx)
- [onyx 源码：access_filters.py](https://github.com/onyx-dot-app/onyx/blob/main/backend/onyx/context/search/preprocessing/access_filters.py)
- [PostgreSQL 行级安全策略](https://www.postgresql.org/docs/current/ddl-rowsecurity.html)
- [OpenSearch 文档级安全](https://opensearch.org/docs/latest/security/access-control/document-level-security/)

## 与主核 / AI 的关系

onyx 的权限过滤与主核 `engine/db/` 在「**如何把用户身份变成数据访问约束**」上直接对照，而 PG 的 RLS 是更完整的答案。

**ACL 字符串集合与 `pg_locks` / 角色系统。** onyx 把用户身份编译成 `user_email:*` / `group:*` / `public` 字符串集合，让索引按集合求交；PG 用 `pg_authid` / `pg_auth_members` 把角色关系存成表，检查时走系统缓存。差别是 PG 的角色关系可查询、可 ALTER，onyx 的 ACL 只是查询参数。

**`SHADOW` 模式与 `EXPLAIN ANALYZE` 的对照执行。** onyx 在 SHADOW 下同时算新旧两套规则、只对比不切流；PG 的 `EXPLAIN ANALYZE` 会实际跑一遍并报行数。两者都是「不改变线上结果地观察新路径」的手法。

**读时审查与 RLS policy。** `censor_chunks_for_user` 要在每个出口调用，漏一处就是越权；PG 的 `CREATE POLICY ... USING (...)` 把规则绑在表上，所有查询自动套用。**这是 onyx 明显弱于主核的一处：安全边界靠人工守出口，而不是数据库强制。**

**优先邮箱与 `pg_settings.source` 的来源追踪。** `prior_emails` 的兼容逻辑要区分「当前身份」「历史身份」「别名是否已失效」；PG 用 `pg_settings.source` 明确每个值的来源（配置文件/命令行/ALTER SYSTEM）。onyx 只保留了一个集合，没有「哪条来自历史」的元信息。

**五类文件资产与 TOAST。** `user_can_access_chat_file` 一个 `file_id` 要查五类资产，按最便宜的先查；PG 把大字段放进 TOAST 表，但访问路径由系统目录统一决定，不需要应用猜五条路径。

**对 agent 的启示。** 其一，权限模型切换要设 SHADOW 灰度期；其二，空权限域短路，不做无效查询；其三，身份历史可入 ACL 但必须写失效条件；其四，用户范围与强制范围分字段，OR/AND 不混；其五，把权限规则集中到一处强制，避免「索引一条、应用一条」的漂移——这是 onyx 相对主核最大的差距，也是 agent 工具权限最该避免的坑。
