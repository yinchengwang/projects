---
project: pgsodium
feature: topic03
title: 安全标签提供者与标签语法校验
page_type: feature
schema_version: 2
refs:
  - path: src/pgsodium.c
    symbols: [pgsodium_object_relabel, pg_strncasecmp, RelationRelationId, AuthIdRelationId, ERRCODE_FEATURE_NOT_SUPPORTED]
  - path: extension/pgsodium--3.1.6--3.1.7.sql
    symbols: [pattern_key_id, pattern_associated_columns, pattern_nonce_column, pattern_view_name, pattern_security_invoker]
  - path: extension/pgsodium--2.0.2--3.0.0.sql
    symbols: [has_mask, pg_shseclabel, mask_columns, priority]
  - path: extension/pgsodium--3.1.8--3.1.9.sql
    symbols: [update_masks, trg_mask_update, encrypted_column, create_mask_view]
  - path: test/tce.sql
    symbols: [throws_ok, lives_ok]
---

# 安全标签提供者与标签语法校验

## 先讲个场景

你要给 `private.foo` 表的 `secret` 列上透明列加密，照文档写下这一句：

```sql
SECURITY LABEL FOR pgsodium ON COLUMN private.foo.secret
  IS 'ENCRYPT WITH KEY ID 8b0f4bb2-... ';
```

它成功了。`\d private.foo` 没有任何变化，`pg_seclabel` 里多了一行，视图 `private.decrypted_foo` 凭空出现，`INSERT` 进去的值用 `SELECT secret` 看是一串 base64。一切正常。

然后你在测试库上把那条 UUID 打错了一个字符——不是少一位，是把 `8b0f` 打成 `8b0e`。DDL 依然成功，视图依然建出来了，`INSERT` 依然成功。但这次 `SELECT secret` 返回的是**明文**。

没有警告，没有错误，没有任何一行日志。你刚刚给一张表贴了一条写着"加密"的标签，而它没加密。

这条缝的形状值得说清楚：**标签的守门人只有不到 60 行 C 代码，它做的事只有一件——按标签挂在什么对象上，比对一个固定长度的前缀。** 前缀之后的一切（UUID 格式对不对、列名存不存在、视图名能不能解析）它一个字都不看，全部交给下游 SQL 在"重建视图"那一步用正则现抽。于是"标签合不合法"和"标签有没有用"变成了两个完全不同的问题，而前者通过不代表后者成立。

这一页讲的就是这道门：`classId` 与 `objectSubId` 两个字段怎么把标签分成五类、`pg_strncasecmp` 的三个长度常数 12 / 17 / 6 各自钉住什么、为什么表标签和列标签的合法前缀**互斥**、五处 `ereport` 里哪两处是永远到不了的死码、以及为什么 `default` 分支给的是 `0A000` 而其它三支给的是 `42602`。看完你会明白一件事：pgsodium 的标签语法检查不是"校验语法"，是"校验你有没有把标签贴对地方"——语法那一半根本不在 C 里。

## 一句话职责

`_PG_init` 通过 `register_label_provider("pgsodium", pgsodium_object_relabel)` 把自己挂成 PostgreSQL 安全标签体系里的一个 provider，此后每条 `SECURITY LABEL FOR pgsodium` 在写入 `pg_seclabel`（角色则是 `pg_shseclabel`）**之前**都会被核心回调进这个 hook；hook 按 `object->classId` 分成"关系"与"角色"两支、再按 `object->objectSubId` 把关系分成"表"与"列"两支，每支只用一个 `pg_strncasecmp` 比对固定长度的前缀（列 12 字节 `ENCRYPT WITH`、表 17 字节 `DECRYPT WITH VIEW`、角色 6 字节 `ACCESS`），不匹配就 `ereport(ERROR)` 让整条 DDL 回滚，其余对象类别一律 `ERRCODE_FEATURE_NOT_SUPPORTED` 拒绝；前缀之后的全部文本原样存进系统表，由 `pgsodium.masking_rule` 视图在重建掩码时才用六个正则表达式解析。

## 机制是什么

### 它解决什么

一个具体问题：**PostgreSQL 允许任意扩展往对象上贴任意文本，而 pgsodium 要在这片自由文本里划出一块自己的领地。**

`SECURITY LABEL` 这个语法本身是通用设施。核心只做三件事：找到 provider、确认你对目标对象有所有权、把标签文本存进 `pg_seclabel`（共享对象存 `pg_shseclabel`）。它对你的文本内容一无所知，也不打算知道。于是每个 provider 都被推到了同一个位置上：**你必须在 DDL 当场决定这段文本要不要接**。

pgsodium 用这条通道承载了透明列加密的全部配置。一条列标签里同时塞进了密钥寻址方式（`KEY ID <uuid>` 或 `KEY COLUMN <列名>`）、附加认证数据的列清单（`ASSOCIATED (a, b)`）、nonce 从哪一列取（`NONCE nonce`）、以及这列要不要用 `security_invoker` 视图。一条表标签里塞的是解密视图的名字。一条角色标签里塞的是"这个角色可以看到哪些表的掩码视图"。

这个设计换来两件很值钱的东西：

1. **配置跟着对象走，不跟着部署走。** 标签存在 `pg_seclabel` 里，`pg_dump` 会带上它（这是核心对标签的承诺），所以"这张表的 `secret` 列用哪把钥匙加密"这件事和表定义一起进了版本库，不需要另一个人维护一份 YAML。
2. **贴错地方的错误在 DDL 当场就暴露。** 表标签只收 `DECRYPT WITH VIEW`，列标签只收 `ENCRYPT WITH`，其它一律拒绝。这个互斥不是靠文档约定，是靠代码里两个不同的前缀长度钉死的。

### 它不解决什么

- **不校验 UUID 格式。** `ENCRYPT WITH KEY ID 不是-uuid` 一样能过 C 层，因为 C 层只比对了前 12 个字节 `ENCRYPT WITH`。UUID 是 `masking_rule` 视图里那条 `[0-9a-f]{8}-...` 正则的事；正则不匹配时 `regexp_match` 返回 `NULL`，那一行的 `key_id` 就是 `NULL`。
- **不校验列是否存在。** `ASSOCIATED (no_such_column)` 能贴上去。`masking_rule` 只把括号里的字符串原样取出来，`mask_columns` 也不去 `pg_attribute` 里核对这些名字。后果在执行期：`quote_assoc` 把这些名字拼成 `new.no_such_column::text`，`INSERT` 时报 `record "new" has no field`。
- **不校验视图名是否合法或是否已存在。** `DECRYPT WITH VIEW` 后面的文本只被一条"必须恰好一个点"的正则捕获，`myschema.decrypted_foo` 这种两段名能过，`foo`、`a.b.c`、`"my-schema"` 都过不了——过不了不报错，`coalesce` 会静默换成默认名 `decrypted_<表名>`。
- **不做跨 provider 的协调。** 同一个对象上可以同时存在别的 provider 的标签（Anon、SELinux 之类）。pgsodium 不检查、不感知，而这个"不感知"在 `masking_rule` 的 `LEFT JOIN` 里留下了一个真实缺陷（见"第九步"）。
- **不保证标签语义随时间稳定。** 标签文本是自由格式，解析规则写在 SQL 补丁文件里，从 3.0.0 到 3.1.7 改过三次（`ASSOCIATED` 从单列变括号多列、`DECRYPT WITH VIEW` 从无到有、`SECURITY INVOKER` 新增）。旧标签在新版本里可能解析出不同的槽位值，pgsodium 不会提示。

### 上下游是谁

- **上游**：`ExecSecLabelStmt`（核心的 `SECURITY LABEL` 执行函数）。它按 provider 名在 `label_provider_list` 里线性查找，找不到就报 `security label provider "pgsodium" is not loaded`；找到后先做 `get_object_address`（这一步会拿锁）、再 `check_object_ownership`（表看 `pg_class.relowner`、角色看 `CREATEROLE` 加 admin option、其余看对象属主），最后才调 `provider->hook(&address, stmt->label)`。
- **上游的约束**：核心在调 hook 之前还过了一道 `SecLabelSupportsObjectType`，它决定**哪些对象类型允许有标签**。表、列、角色、schema、函数、数据库都在允许名单里，索引、触发器、规则不在。这一层是 pgsodium 的 `default` 分支永远见不到索引标签的原因——核心先拦了。
- **下游**：`SetSecurityLabel` 把文本写进 `pg_seclabel`；`pgsodium.masking_rule` 视图把文本解析成十四个列；`pgsodium.update_mask` / `update_masks` 按 `masking_rule` 建视图与触发器；`pgsodium.has_mask` 读角色标签决定给谁授权。
- **不受控的一侧**：标签文本本身。它由 DBA 手写，pgsodium 只存不验，`pg_dump` 原样搬运，跨版本迁移时没有任何转换层。

<figure class="wiki-viz" data-viz="pgsodium-label-dispatch" data-kind="flow-chart" data-title="两个字段的两次分派与五处 ereport：表、列、角色三支各有一条专属消息"></figure>

## 数据结构长什么样

### 钩子的入口只有两个字段

`pgsodium_object_relabel` 的签名来自 `commands/seclabel.h` 里的函数指针类型：

```c
typedef void (*check_object_relabel_type) (const ObjectAddress *object,
                                           const char *seclabel);
```

`ObjectAddress` 是核心用来指代"任何一个数据库对象"的三元组。hook 里真正被读的只有两个字段：

| 字段 | 类型 | 在标签校验里的含义 |
|---|---|---|
| `classId` | `Oid` | 对象属于哪张系统表。`RelationRelationId` = 关系（`pg_class`），`AuthIdRelationId` = 角色（`pg_authid`） |
| `objectId` | `Oid` | 对象在那张表里的 oid。hook **完全不读**它——它只判类别，不判具体是谁 |
| `objectSubId` | `int32` | 子对象编号。表是 `0`，列是 `attnum`（从 1 起） |

第三个字段是整个分派的枢纽。一个 `SECURITY LABEL ... ON TABLE t` 和一个 `... ON COLUMN t.c` 在核心里是同一个 `classId`、**不同**的 `objectSubId`，所以 pgsodium 只用一行 `if (object->objectSubId == 0)` 就把"表"和"列"分开了。没有额外的类型判断，没有 `relkind` 检查。

`objectId` 不被读这件事有个直接后果：**hook 无法知道这条标签贴在哪张表上**。所以它也没法做任何"这个列真的存在吗""这个 UUID 真的在 key 表里吗"的检查——那些都需要 oid，而 oid 在 hook 里是被无视的。这是"只校验形态"这个定位在数据结构层面的根源。

### 两张系统表，不是一张

`SECURITY LABEL` 的存储按"对象是不是共享对象"分叉：

| 表 | 覆盖对象 | pgsodium 涉及的 | 唯一键（决定"一个对象一个 provider 只能有一条标签"） |
|---|---|---|---|
| `pg_seclabel` | 库内对象 | 表、列 | `(objoid, classoid, objsubid, provider)` |
| `pg_shseclabel` | 跨库共享对象 | 角色 | `(objoid, classoid, provider)`，没有 `objsubid` |

角色落在 `pg_shseclabel` 是因为 `pg_authid` 是共享关系；核心的 `GetSecurityLabel` / `SetSecurityLabel` 用 `IsSharedRelation(classId)` 一个判断就把两条路径分开了。pgsodium 侧对应的是两处不同的读取：`masking_rule` 视图读 `pg_seclabel`（表与列），`has_mask` 函数读 `pg_shseclabel`（角色）。

这个分叉解释了一个容易踩空的运维事实：**角色标签根本不会让事件触发器被执行。** 核心的 `standard_ProcessUtility` 在 `case T_SecLabelStmt` 里先问一句 `EventTriggerSupportsObjectType(stmt->objtype)`：只有为真才走 `ProcessUtilitySlow`（那才是会调 `EventTriggerDDLCommandStart` / `EventTriggerDDLCommandEnd` 的慢路径），为假就直接 `ExecSecLabelStmt(stmt)`。而 `EventTriggerSupportsObjectType` 对 `OBJECT_ROLE` 明确返回 `false`（注释写着 "no support for global objects (except subscriptions)"）。所以贴角色标签这条语句**压根没进事件触发器的处理链**，`WHEN TAG IN ('SECURITY LABEL', ...)` 根本轮不到判定。仓库自己的回归测试为此写了一行显式调用 `pgsodium.update_masks()`，注释就是 "labeling roles doesn't fire event trigger"。

### `masking_rule` 视图把一段文本摊成十四个列

`pgsodium.masking_rule` 是标签文本唯一的解析器。它的列就是"从标签里能抽出什么"的完整清单：

| 列 | 类型 | 来源 | 取不到时 |
|---|---|---|---|
| `attrelid` | `oid` | `sl.objoid` | 不可能为空 |
| `attnum` | `integer` | `sl.objsubid` | 不可能为空（只收 `attnum > 0`） |
| `relnamespace` | `regnamespace` | `pg_class.relnamespace` | — |
| `relname` | `name` | `pg_class.relname` | — |
| `attname` | `name` | `pg_attribute.attname` | — |
| `format_type` | `text` | `format_type(atttypid, atttypmod)` | — |
| `col_description` | `text` | `sl.label`（原文照抄） | — |
| `key_id_column` | `text` | `pattern_key_id_column` 的捕获组 | `NULL` |
| `key_id` | `text` | `pattern_key_id` 的捕获组 | `NULL` |
| `associated_columns` | `text` | `pattern_associated_columns` 的捕获组 | `NULL` |
| `nonce_column` | `text` | `pattern_nonce_column` 的捕获组 | `NULL` |
| `view_name` | `text` | 表级标签里的 `pattern_view_name`，否则默认名 | 有 `coalesce` 兜底，永不空 |
| `priority` | `integer` | 常量 `100` | 不可能为空 |
| `security_invoker` | `boolean` | `pattern_security_invoker` 是否命中 | `false` |

十四个列里只有六个来自捕获组，其余是"这行标签挂在哪个对象的哪个列上"的定位信息。`priority` 恒为 `100` 且 `ORDER BY ... priority DESC` 只是为了配合 `DISTINCT ON (attrelid, attnum)` 的语法要求——在一张"每列最多一行"的表里它是装饰品。

`mask_columns` 视图反过来以 `pg_attribute` 为左表、`masking_rule` 为右表做一次 `LEFT JOIN`，得到"这张表每一列 + 它的规则（可能为空）"。这一步的 `LEFT JOIN` 是后面所有"某个列没被加密"行为的开关：连不上就 `NULL`，`NULL` 就表示"这列没有规则"。

<figure class="wiki-viz" data-viz="pgsodium-label-matrix" data-kind="matrix-grid" data-title="对象类型 × 标签前缀的准入矩阵：表级只收 DECRYPT，列级只收 ENCRYPT"></figure>

## 怎么实现的

### 第一步：核心先查所有权，hook 才被叫到

顺序很重要，它决定了 hook 的职责边界：

```c
address = get_object_address(stmt->objtype, stmt->object, &relation,
                             ShareUpdateExclusiveLock, missing_ok);
check_object_ownership(GetUserId(), stmt->objtype, address, stmt->object, relation);
/* ... 列标签的 relkind 白名单在这里 ... */
provider->hook(&address, stmt->label);   /* pgsodium 在这里才拿到控制权 */
SetSecurityLabel(&address, provider->provider_name, stmt->label);
```

四句话的顺序说明四件事：

1. **贴标签需要所有权，不是权限。** `check_object_ownership` 查的是 `pg_class.relowner`（表）或超级用户（角色），`GRANT UPDATE` 之类完全不管用。所以"谁能给列贴加密标签"这个问题的答案是"表的属主"，而不是"DBA"。
2. **hook 拿到的是一个已经解析好的 `ObjectAddress`。** 目标对象一定存在（`get_object_address` 不存在就报错），所以 hook 不需要处理"表没了"这种情况。
3. **列标签的 `relkind` 白名单在核心里。** 允许带列标签的关系种类是普通表、视图、物化视图、复合类型、外部表、分区表；索引、序列、TOAST 之类直接报 `cannot set security label on relation`。pgsodium 自己完全不看 `relkind`——这个白名单是核心替它挡的。
4. **hook 是"否决权"，不是"改写权"。** 它只能 `return`（放行）或 `ereport(ERROR)`（拒绝）。文本进了 `SetSecurityLabel` 时一个字节都没变。所以标签内容永远是用户写的那串字符，pgsodium 没有规范化层。

### 第二步：`seclabel == NULL` 是"删除标签"，无条件放行

hook 的第一句不是分派，是一道早退：

```c
if (seclabel == NULL)
    return;
```

`SECURITY LABEL ... IS NULL` 在核心里表示"删掉这条 provider 的标签"，走的是 `CatalogTupleDelete` 那条路。pgsodium 对删除不设任何条件——删标签永远合法，不管原来贴的是什么、贴在哪。

这个设计是对的（不然你没法清理一条贴错的标签），但它带来一个不直观的后果：**删除标签不会拆掉已经建好的视图和触发器。** `update_masks()` 的扫描条件是 `label ilike 'ENCRYPT%'`，删掉标签的那一列根本不在结果集里，于是没有任何代码路径会去 `DROP` 它对应的加密触发器和 `decrypted_secret` 列。你删了标签、以为解密完成了，实际上触发器还在把新写入的明文加密成 base64，而视图还在把这串 base64 解回明文读给你看——表里躺着的仍然是密文。要真的解密，得手工 `DROP TRIGGER` 并重写列数据。

### 第三步：`classId` 分两支，`objectSubId` 再分表与列

```c
switch (object->classId)
{
  case RelationRelationId:
      if (object->objectSubId == 0) { /* 表 */ }
      /* 列 */ 
      break;
  case AuthIdRelationId:
      /* 角色 */
      break;
  default:
      ereport(ERROR, (errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
                      errmsg("pgsodium provider does not support labels on this object")));
}
```

三支的分法值得逐条对照核心里"哪些对象允许有标签"的那张白名单：表、列、角色、schema、函数、数据库、语言、大对象、类型、视图……全都能有标签，而 pgsodium 只认前两类（表/列合起来算一类 `classId`，角色单独一类）。剩下的全部落进 `default`。

所以一条 `SECURITY LABEL FOR pgsodium ON SCHEMA private IS 'nope'` 会得到 `0A000`（`ERRCODE_FEATURE_NOT_SUPPORTED`）配一条 `pgsodium provider does not support labels on this object`。仓库的回归测试里专门有两条这样的用例，一条测普通 schema，一条测带引号的 schema 名——后者是为了确认分派发生在**标识符解析之后**，引号不影响 `classId`。

代码里还留着一整段被注释掉的 `case NamespaceRelationId`：原本打算支持 `SECURITY LABEL FOR pgsodium ON SCHEMA public IS 'TRUSTED'`，检查超级用户、只接受 `TRUSTED` 一个词。这段没有启用，所以今天 schema 标签一律被拒。注释留在文件里而不是删掉，等于给未来的自己留了一份"这里曾经想过什么"。

### 第四步：三个前缀，长度 12 / 17 / 6

每一支的判定都是同一个形状：`pg_strncasecmp(seclabel, "字面量", 长度) == 0`。

| 分支 | 字面量 | 长度参数 | 实际含义 |
|---|---|---|---|
| 表（`objectSubId == 0`） | `DECRYPT WITH VIEW` | 17 | 这个表的掩码视图叫什么 |
| 列（`objectSubId != 0`） | `ENCRYPT WITH` | 12 | 这个列怎么加密 |
| 角色（`AuthIdRelationId`） | `ACCESS` | 6 | 这个角色能看哪些表的掩码视图 |

三个数字都能自己数出来：`DECRYPT`（7）+ 空格 + `WITH`（4）= 12，再 + 空格 + `VIEW`（4）= 17；`ENCRYPT`（7）+ 空格 + `WITH`（4）= 12；`ACCESS` 是 6。

`pg_strncasecmp` 的语义是"比较前 n 个字节，大小写不敏感"。三个后果：

1. **只比前缀，不比全文。** `ENCRYPT WITH ANYTHING AT ALL` 通过；`ENCRYPT WITHGARBAGE` 也通过——因为第 12 个字节之后不再比较。这意味着标签的"合法性"在 C 层的定义极窄：**开头对就算对**。
2. **大小写不敏感。** `encrypt with key id ...` 和 `Encrypt With Key ID ...` 一样通过。这一点必须和 SQL 侧对齐：`masking_rule` 的六个 `regexp_match` 全部带 `'i'` 标志，`WHERE sl.label ilike 'ENCRYPT%'` 也是 `ilike`。三层（C 前缀、视图过滤、正则捕获）在大小写上是一致的，所以全小写标签能一路走到底。
3. **没有前导空白容忍。** 长度参数是硬编码的 12，不是 `strspn` 跳过空白，所以 `' ENCRYPT WITH ...'`（前面一个空格）在第 12 个字节上比到的是 `T` 之前的空格，直接不匹配、报错。标签文本一定要顶格写。

### 第五步：表与列的前缀**互斥**，这是刻意的

把第四步那张表横着看，会发现一件比"前缀长度"重要得多的事：**表只能以 `DECRYPT WITH VIEW` 开头，列只能以 `ENCRYPT WITH` 开头。** 两组前缀没有任何交集。

这个互斥是整页最有用的一条规则，因为它把"贴错对象"变成了 DDL 期错误：

- `SECURITY LABEL FOR pgsodium ON TABLE t IS 'ENCRYPT WITH KEY ID ...'` → `'...' is not a valid label for a table`，`42602`（`ERRCODE_INVALID_NAME`）。
- `SECURITY LABEL FOR pgsodium ON COLUMN t.c IS 'DECRYPT WITH VIEW x.y'` → `'...' is not a valid label for a column`，同样 `42602`。

两条消息的措辞也刻意不同：一条说 "for a table"，一条说 "for a column"。运维看到 `42602` 就知道是"贴错地方了"，而不是"贴错了内容"。

角色那一支的 `ACCESS` 前缀与前两个都不同，但它同时**不区分具体对象**——`ACCESS` 之后跟什么都不看。角色标签的内容语义（"这些表名"）完全由 `has_mask` 在运行期用 `LIKE` 处理，见第十步。

### 第六步：每支 `ereport` 之后的那两句 `break` 是死的

三支的代码结构都是"命中就 `return`，不命中就 `ereport(ERROR)` 然后 `break`"。`ereport(ERROR)` 的语义是 `longjmp` 回最近的错误处理点，它**不返回**。所以每个 `break` 都是死码，函数末尾那条 `ereport(ERROR, (errcode(ERRCODE_INVALID_NAME), errmsg("'%s' is not a valid label", seclabel)))` 也是死码。

这不是笔误，是 C 里处理 `ereport` 的惯用写法：编译器不知道 `ereport(ERROR)` 不会返回（这是个宏，展开成 `errstart`/`errfinish` 加 `pg_unreachable` 风格的收尾），不加 `break` 会触发 `-Wimplicit-fallthrough`。所以 `break` 是给编译器的，不是给运行时的。

真正值得记的是那条**末尾的 ereport**：`'%s' is not a valid label` 这条消息在今天的代码里永远到不了。它是"所有分支都没命中"的兜底——一种防御性写法。如果你在日志里看到这条消息，说明 `switch` 的某个分支被改成了 `return` 之外的东西，代码已经不是你读过的样子了。

### 第七步：`default` 给 `0A000`，其余三支给 `42602`

五处 `ereport` 里只有 `default` 那一处用了 `ERRCODE_FEATURE_NOT_SUPPORTED`（`0A000`），其余四处都是 `ERRCODE_INVALID_NAME`（`42602`）。这个区分有语义：

- `0A000` = "这个功能我没有"。`pgsodium provider does not support labels on this object`。看到它就明白：换个对象贴，或者去贴别的 provider。
- `42602` = "这个名字不合法"。`'<你写的整段标签>' is not a valid label for a column`。看到它就明白：对象对了，文本开头不对。

`42602` 是 `ERRCODE_INVALID_NAME`，它在 SQL 标准里对应"invalid name"，用在"标签文本"上有点勉强——更贴的应该是 `22023`（invalid parameter value）。而 `0A000` 用在 schema 上是准确的。两处都是作者有意区分"对象不支持"与"文本不合法"的结果，尽管错误码选得并不完美。

另外值得记一条：**这五处 `ereport` 全部带 `errcode`**。对比同一个文件里 `_PG_init` 那八处取钥错误，一处都没有。这不是前后不一致，而是使用场景不同：`_PG_init` 的错误永远在预加载期被提升成 `FATAL`，SQLSTATE 到不了客户端；而标签校验的错误要原样返回给执行 DDL 的那个 `psql` 会话，错误码会被客户端和测试框架读到（`test/tce.sql` 里就是按 `0A000` / `42602` 断言的）。

### 第八步：前缀之后的一切都交给六个正则

C 层放行之后，标签文本原样进 `pg_seclabel.label`。真正的解析发生在 `pgsodium.masking_rule` 视图里的一段 `WITH const AS (...)`：六个模式字符串先声明成常量，再对每一行标签做 `regexp_match`。

到 3.1.7 为止的六个模式是：

| 常量名 | 模式（原文） | 抓什么 | 3.0.0 时的样子 |
|---|---|---|---|
| `pattern_key_id` | `encrypt +with +key +id +(...uuid...)` | 密钥 UUID | 同（长度未变） |
| `pattern_key_id_column` | `encrypt +with +key +column +([\w\"\-$]+)` | 密钥所在的列名 | `(\w+)`，字符集窄 |
| `pattern_associated_columns` | `(?<=associated) +\(([\w\"\-$, ]+)\)` | 括号里的附加列清单 | `(?<=associated) +(\w+)`，单列无括号 |
| `pattern_nonce_column` | `(?<=nonce) +([\w\"\-$]+)` | nonce 列名 | `(\w+)` |
| `pattern_view_name` | `(?<=decrypt with view) +([\w\"\-$]+\.[\w\"\-$]+)` | 解密视图名 | **不存在**（3.0.5 才加） |
| `pattern_security_invoker` | `(?<=security invoker)` | 只要命中即可 | **不存在**（3.1.7 才加） |

三个细节值得单独说：

**` +` 是"一个或多个空格"，不是"字面加号"。** PostgreSQL 用 POSIX ARE 方言，`+` 是量词。所以 `encrypt +with` 表示 `encrypt` 后面至少一个空格再接 `with`——标签里写两个空格也能过。这条规则让手写标签的排版自由度变大，代价是"空格数量"这个信息在解析时被抹掉了。

**`(?<=...)` 是后行断言，只能定长。** `(?<=associated)` 和 `(?<=nonce)` 都是回看固定长度的词。这带来一个隐蔽的脆弱点：`pattern_nonce_column` 会在标签里**任何**出现 `nonce` 的地方回看。一条把 `NONCE` 写在前面的标签（`ENCRYPT WITH NONCE nonce KEY ID ...`）也能被捕获——只要后面跟着一个标识符。解析器对关键词顺序没有要求，这是宽容，也是"标签不是语法，只是一串可以被正则捞出来的词"的证明。

**`pattern_view_name` 要求恰好一个点。** `[\w\"\-$]+` 的字符集里没有点，所以两段之间的那个 `.` 是唯一的分隔符。`myschema.decrypted_foo` 能过；`"my-schema"."my-view"` 能过（引号和短横都在字符集里，但**中间必须有一个点**）；`decrypted_foo`（没有 schema）过不了，`a.b.c` 过不了。过不了的时候 `coalesce` 兜底成 `relnamespace || '.' || quote_ident('decrypted_' || relname)`——**不报错，静默换成默认名**。你贴了一条写着自定义视图名的表标签，最后建出来的是 `decrypted_<表名>`，而你以为的那个视图名根本没被用上。

### 第九步：`sl2` 的 `LEFT JOIN` 少了一个 provider 谓词

表级标签（视图名）和列级标签（加密参数）是两类不同的行，视图里用一次自连接把它们对上：

```sql
LEFT JOIN pg_catalog.pg_seclabel sl2
       ON sl2.objoid = c.oid AND sl2.objsubid = 0
```

`sl2` 就是"同一张表上的表级标签"。连接条件只有 `objoid` 与 `objsubid = 0` 两项——**没有 `sl2.provider = 'pgsodium'`**。而 `pg_seclabel` 的唯一索引 `pg_seclabel_object_index` 是 `(objoid, classoid, objsubid, provider)`，也就是说**同一张表上每个 provider 都可以有一条表级标签**，两条都满足这个连接条件。

后果不在"多出一行"，而在"多出的那一行可能赢"。视图最后一句是：

```sql
SELECT DISTINCT ON (attrelid, attnum) *
  FROM rules_from_seclabels
 ORDER BY attrelid, attnum, priority DESC;
```

`DISTINCT ON` 保证每个列只留一行，而 `priority` 是常量 `100`（两个来源都是 100），所以 `ORDER BY` 在并列时**无法决定胜负**——PostgreSQL 保留哪一行是执行计划决定的，不是语义决定的。于是一张表上如果还有另一个 provider 的表级标签（Anon、SELinux、某个自研 provider），这一列的 `view_name` 就变成一个不稳定值：可能是你写的 `private.my_view`，也可能是别人的标签文本，或者（正则不匹配时）`coalesce` 兜底出来的默认名 `decrypted_<表名>`。

这个缺陷因此不表现为报错，而表现为**视图名会漂**：同一条 DDL、同一份数据，换个执行计划或换个顺序重跑一次 `update_masks()`，建出来的视图可能叫另一个名字，而旧名字的视图不会被删（`DROP VIEW IF EXISTS` 用的是本次算出来的名字）。运维看到的是"掩码视图有时候叫 `decrypted_foo`、有时候叫 `my_view`"，两次都能查到数据，只是应用里写死的那个视图名偶尔不存在。

3.1.5 的补丁在 `create_mask_view` 里把取规则的那一句从 `SELECT * INTO STRICT` 改成了 `SELECT DISTINCT * INTO STRICT`。这次改动本身是**防御性的**：`masking_rule` 的 `DISTINCT ON` 已经保证每列最多一行，`STRICT` 在这里不会因为"两个 provider 的表级标签"而炸——那一层重复早在视图里被压掉了，只是压掉的方式（并列取舍）不受控。真正的修法是给那个 `LEFT JOIN` 补一句 `AND sl2.provider = 'pgsodium'`，让候选集从一开始就只有本 provider 的行。

这次修复值得记两个教训：

1. **`DISTINCT` 压掉的是行，不是不确定性。** 当排序键是常量、靠 `DISTINCT ON` 消歧时，剩下来的那一行是哪一行没有任何保证。`DISTINCT` 让"行数"可预测，却没让"内容"可预测——两者是不同的问题。
2. **`INTO STRICT` 只是碰巧没炸。** 它把"返回多行"变成硬报错，这是好事；但这里之所以没报错，是因为上游视图已经先把重复压掉了。如果哪天有人把 `masking_rule` 的 `DISTINCT ON` 去掉（比如为了暴露"同一列有多条标签"这个异常），`create_mask_view` 会在另一个地方炸——而那时错误消息（`query returned more than one row`）离真正的病因（`sl2` 缺谓词）已经很远了。

顺带一个正面细节：`view_name` 的 `coalesce` 兜底让"没有表级标签"成为一种正常工作模式——单列加密不需要表标签，默认视图名 `decrypted_<表名>` 就够了。表标签只在你要自定义视图名（或者要 `security_invoker`）时才需要。代价是"兜底"与"解析失败"共用同一条出口，两者在结果上无法区分。

### 第十步：`has_mask` 是 `LIKE` 子串匹配，不是列表解析

角色标签那一支的 C 层只看了前 6 个字节 `ACCESS`，剩下的文本（"这个角色能看哪些表"）由 `has_mask` 在运行期解释：

```sql
CREATE FUNCTION pgsodium.has_mask(role regrole, source_name text)
  RETURNS boolean AS $$
  SELECT EXISTS(
    SELECT 1 FROM pg_shseclabel
     WHERE objoid = role
       AND provider = 'pgsodium'
       AND label ilike 'ACCESS%' || source_name || '%')
$$ LANGUAGE sql;
```

三个拼接点拼出一个 `LIKE` 模式：`ACCESS%` + 表名 + `%`。翻译成人话是"这条角色标签的文本里，`ACCESS` 之后任意位置出现过这个表名"。

这不是解析，是**子串匹配**，于是有三类行为与直觉不同：

1. **授权会从长名扩散到它的前缀。** 方向很容易搞反，值得用两组具体字符串走一遍。标签写 `ACCESS public.foobar`，然后对 `public.foo` 求值：模式是 `ACCESS%public.foo%`（含结尾的 `%`），而标签文本 `ACCESS public.foobar` 里确实出现了 `public.foo` 这个子串（它就是 `public.foobar` 的前九个字节），于是 `has_mask` 返回真。反方向不成立：标签写 `ACCESS public.foo`、对 `public.foobar` 求值，模式 `ACCESS%public.foobar%` 在文本 `ACCESS public.foo` 里找不到——那个 `bar` 不在。所以**给角色授了 `public.foobar`，`public.foo` 的名字也被一并授了**；反过来不会。在一个有 `orders` 和 `orders_archive` 的库里，这条差别足够把一张你以为屏蔽了的表露出来。
2. **`%` 和 `_` 没有被转义。** `source_name` 来自 `relid::regclass::text`，如果表名里含 `%` 或 `_`（`_` 在 `LIKE` 里是单字符通配），模式会变形。表名 `my_table` 会让 `my_table` 匹配上 `myXtable` 这类命名。这不是注入（拼进去的是标识符不是字面量），但它让"精确指定表"这件事做不到。
3. **`ACCESS` 之后什么都不写也能过 C 层，但授权不生效。** 标签 `ACCESS` 能过 C 层的前缀比较（6 字节恰好等于字面量），但模式 `ACCESS%<表名>%` 在文本 `ACCESS` 里找不到表名，于是没有任何角色被授权。DDL 成功、什么也没发生——和"打错 UUID"是同一类静默失败。

另外注意这张表是 `pg_shseclabel` 而不是 `pg_seclabel`：角色的标签在共享目录里，`has_mask` 查对了表。这也是为什么"角色标签不触发事件触发器"那条要在测试里手工 `update_masks()`——按核心的 `EventTriggerSupportsObjectType`，`OBJECT_ROLE` 压根不走事件触发器那条路径。

<figure class="wiki-viz" data-viz="pgsodium-label-trace" data-kind="trace-path" data-title="一条列标签的两次落地：DDL 当场只比前缀，重建时才解析出槽位"></figure>

## 一次操作里数据怎么变

拿一次真实路径走完：`private.foo` 表属主是 `alice`，表上还没有任何标签，`private.foo.secret` 是 `text` 列，`pgsodium.key` 里有一把 `key_type = 'aead-det'` 的键，`pgsodium.enable_event_trigger` 是 `on`。

```sql
SECURITY LABEL FOR pgsodium ON COLUMN private.foo.secret
  IS 'ENCRYPT WITH KEY ID 8b0f4bb2-1a3c-4d5e-8f90-112233445566';
```

| 步 | 动作 | `label_provider_list` | `pg_seclabel` | `masking_rule` 行 | 表上的触发器 / 视图 |
|---|---|---|---|---|---|
| 0 | 起点 | 1 个节点（`pgsodium`） | 无本表行 | 无 | 无 |
| 1 | 解析 `SECURITY LABEL` 语句，`get_object_address` 拿到列的 `ObjectAddress` | 不变 | 不变 | 不变 | 不变 |
| 2 | `check_object_ownership`：`alice` 是表属主，通过 | 不变 | 不变 | 不变 | 不变 |
| 3 | 核心做列标签的 `relkind` 白名单检查：`private.foo` 是普通表，通过 | 不变 | 不变 | 不变 | 不变 |
| 4 | 调 `pgsodium_object_relabel(&addr, "ENCRYPT WITH KEY ID ...")` | 不变 | 不变 | 不变 | 不变 |
| 5 | `seclabel != NULL`，不早退；`classId == RelationRelationId`，`objectSubId == 2`（列），走列分支 | 不变 | 不变 | 不变 | 不变 |
| 6 | `pg_strncasecmp(label, "ENCRYPT WITH", 12) == 0` → `return` | 不变 | 不变 | 不变 | 不变 |
| 7 | `SetSecurityLabel` 写入 | 不变 | 新增 1 行：`objsubid=2`, `provider='pgsodium'`, `label` 全文 | 不变 | 不变 |
| 8 | DDL 结束，事件触发器 `pgsodium_trg_mask_update` 触发 | 不变 | 不变 | 视图被重新求值 | 不变 |
| 9 | `trg_mask_update` 检查 `current_setting('pgsodium.enable_event_trigger')` 为 `on` | 不变 | 不变 | 不变 | 不变 |
| 10 | 从 `pg_event_trigger_ddl_commands()` 找到 `object_type = 'table column'` 的命令，调 `update_mask(objoid)` | 不变 | 不变 | 不变 | 不变 |
| 11 | `update_mask` 先 `disable_security_label_trigger()`，再按 `label ilike 'ENCRYPT%'` 逐条调 `create_mask_view` | 不变 | 不变 | 不变 | 不变 |
| 12 | `create_mask_view` 里 `SELECT DISTINCT * INTO STRICT rule FROM masking_rule` | 不变 | 不变 | 这一行被算出来：`key_id` = 那个 UUID，`key_id_column` = `NULL`，`view_name` = `private.decrypted_foo`（默认名），`security_invoker` = `false` | 不变 |
| 13 | 拼出 `CREATE VIEW private.decrypted_foo AS SELECT id, secret, CASE ... crypto_aead_det_decrypt(...) ... END AS decrypted_secret FROM private.foo` 并 `EXECUTE` | 不变 | 不变 | 不变 | 视图 `private.decrypted_foo` 出现 |
| 14 | 遍历 `mask_columns` 里 `key_id` 或 `key_id_column` 非空的列，建加密函数与 `BEFORE INSERT OR UPDATE OF secret` 触发器 | 不变 | 不变 | 不变 | 触发器 `foo_encrypt_secret_trigger_secret` 挂上 |
| 15 | 按 `has_mask` 给被屏蔽角色授权（本例没有角色标签，空转） | 不变 | 不变 | 不变 | 不变 |
| 16 | `enable_security_label_trigger()`，收尾 | 不变 | 不变 | 不变 | 不变 |

压成四句话：

**第一到第六步是"只看形态"**：所有权、`relkind`、`classId`、`objectSubId`、12 字节前缀。这五道判定全部在内存里完成，一个系统表都没读，一次磁盘访问都没有。所以这一段的延迟与表大小、标签长度、key 表内容完全无关。

**第七步是唯一一次写入**，而且是核心写的，不是 pgsodium 写的。pgsodium 在这一步已经退出，它递出去的只是一句 `return`。

**第八到第十二步是"解析"**，全部发生在 SQL 层，全部发生在 DDL 的尾声。标签文本在这一段被六个正则摊成十四个列。如果 UUID 打错了，错在这一段：`key_id` 变成 `NULL`，而 `key_id_column` 也是 `NULL`。

**第十三到第十五步是"落地"**，产出物是两个数据库对象（视图 + 触发器）加一组授权。它们读的是 `masking_rule` 的结果，所以第 12 步解析出什么，这里就建什么——包括"两个 key 槽位都是 `NULL` 时 `CONTINUE`，什么都不建"。

### 打错一个字符之后，第 12 步之后发生什么

把 UUID 改成 `8b0e...`（一个十六进制字符变了，长度没变）：

- 第 6 步照样通过（C 层只看前 12 字节）。
- 第 7 步照样写入。
- 第 12 步，`pattern_key_id` 要求 `[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}`。`8b0e4bb2-1a3c-4d5e-8f90-112233445566` 完全符合这个形状——**它仍然是一个合法 UUID 的写法**。所以 `key_id` 被正常抓出来，值是 `8b0e...`。
- 第 13 步建视图成功（视图里引用的是 UUID 字面量，不校验存在性）。
- 第 14 步建触发器成功（同理）。
- 真正的失败推迟到 `INSERT`：`encrypted_column` 拼出的表达式里 `pgsodium.crypto_aead_det_encrypt(..., '<uuid>'::uuid, ...)` 走 `decrypted_key` 视图 `SELECT * INTO STRICT ... WHERE id = key_uuid`，找不到行 → `INTO STRICT` 报 `query returned no rows`。

所以"UUID 打错"有两种截然不同的失败形态，取决于你打错成什么：

| 打错成 | C 层 | `regexp_match` | 后果 |
|---|---|---|---|
| 另一个合法 UUID | 通过 | 命中 | `INSERT` 时报 `query returned no rows`（`decrypted_key` 查不到） |
| 长度不变但含非十六进制字符（如 `zzzz...`） | 通过 | **不命中** | `key_id` 与 `key_id_column` 都是 `NULL` → 第 14 步 `CONTINUE` → **列完全没加密，明文照常落库，零报错** |
| 少几位 / 多几位 | 通过 | 不命中 | 同上：明文落库 |
| 写成 `KEY COLUMN key_id`（列名拼错） | 通过 | 命中（`key_id_column = 'key_id'`） | `INSERT` 时报 `record "new" has no field "key_id"` |

第二行和第三行是这一页最该记住的：**"标签语法错"的惩罚不是报错，是静默退化成不加密。** 一个把 UUID 手打成 `KEY ID 8b0f`（少了很多位）的 DBA，会得到一条通过校验的标签、一个建出来的视图、一个不存在的触发器，和一张明文表。

## 关键取舍

### 取舍一：C 层只校验形态，不解析语义

放弃的是**定位精度**。标签里的 UUID 是不是真的在 `key` 表里、`ASSOCIATED` 后面的列名是否存在、`VIEW` 后面的两段名能不能解析成 `regclass`——这些问题在 DDL 当场一个都答不出来，全部推迟到重建视图或 `INSERT` 时。而推迟之后的报错往往指向"`INTO STRICT` 查不到行"或"`record "new" has no field`"，离"你的标签打错了"隔着好几层。

换来的是**校验逻辑不重复实现**。语义解析需要六个正则、`pg_class`/`pg_attribute` 的两次连接、以及 key 表的一次存在性查询；把它们搬到 C 里意味着同一套规则要在 C 和 SQL 各写一遍，还要在两处保持一致。pgsodium 选择了"只有 SQL 一处"——`masking_rule` 是唯一的解析器，C 层只做"这标签贴对地方了吗"这一件不需要知道标签内容的事。**用诊断质量换了一份规则只有一个副本。**

### 取舍二：把配置塞进一段自由文本，而不是建一张配置表

放弃的是**可机读的契约**。`ENCRYPT WITH KEY ID <uuid> ASSOCIATED (a, b) NONCE n` 这串东西没有 schema、没有版本号、没有校验和。词序可以乱（正则用后行断言，不要求顺序），空格可以多（` +`），大小写随意（`'i'`）。好处是宽容，坏处是"合法的标签"这个集合的边界只能靠读六个正则才知道，而它们散在补丁文件里。

换来的是**和 `pg_dump` 的零成本兼容**。标签是核心的数据结构，`pg_dump` 天然会导出它、`pg_restore` 天然会重放它、`pg_upgrade` 天然会搬运它。如果 pgsodium 自己建一张 `pgsodium.column_config` 表，那么"备份恢复后加密配置还在不在"就变成 pgsodium 自己必须回答的问题，而且它没法参与核心的依赖排序——表可能比配置表先恢复。**把配置寄生在核心已经保证会跟随对象走的那张表上，换来的是备份语义的一致性。**

顺带的代价是语法演进没有版本门：3.0.5 把 `ASSOCIATED (x)` 从单列改成括号多列，旧标签 `ASSOCIATED x` 在新正则下**不再匹配**（`(?<=associated) +\(...\)` 要求括号），于是老集群升级后那一列的 `associated_columns` 静默变成 `NULL`，认证数据从"这些列"退化成空串。升级不会报错，解密也不会失败（因为加密和解密用的是同一套退化后的规则），但密文的认证边界变了。

### 取舍三：表级标签与列级标签分两层

放弃的是**一条标签说清全部**。要自定义视图名，得写第二条 `ON TABLE`；要让视图 `security_invoker`，还得写在表标签里（3.1.7 起）。两张标签之间没有外键、没有一致性检查——表标签可以指向一个不存在的视图名（静默换成默认名），列标签可以在没有表标签的情况下独立存在（用默认视图名）。

换来的是**一个视图服务多列**。一张表上五个加密列共享同一个解密视图和同一个视图名，这符合使用直觉：应用查的是"这张表的解密视图"，不是"这一列的解密视图"。如果只允许一条标签，那么视图名要么重复写五遍，要么放进全局配置——前者冗余，后者把配置从对象上挪走了。

代价就是第九步那个 `sl2` 的 `LEFT JOIN` 缺陷：两层标签靠一次自连接对上，而这次自连接漏了 provider 谓词，于是"另一个 provider 也在这张表上放了表级标签"这件完全合法的事会污染 `view_name` 的取值——不报错，只是视图名变成一个由执行计划决定的值。

### 取舍四：`0A000` 与 `42602` 两种错误码，而不是一种

放弃的是**统一的错误码**。客户端要处理"标签贴错"这一类错误，得同时匹配 `0A000`（对象类型不支持）和 `42602`（文本不合法），还得看消息文本区分"表"和"列"。

换来的是**两类错误在语义上分开**。`0A000` 说"这条路根本不存在"，修法是换对象或换 provider；`42602` 说"路对了，名字不对"，修法是改文本。运维看到的第一个字母就能决定下一步动作，不需要读完那句 `errmsg`。对一个"贴错标签会导致数据以明文落库"的机制来说，把"贴错对象"和"贴错内容"分开报，比省一个错误码值钱得多。

## 边界与常见误解

**误解一：以为 C 层校验了标签内容的合法性。** 它只比对了前缀的 12 / 17 / 6 个字节。`ENCRYPT WITH` 之后写什么都不影响 DDL 是否成功——UUID 格式、列是否存在、nonce 列是否真有、`ASSOCIATED` 括号是否闭合，全部由 `masking_rule` 的正则在重建时现抽，抽不到就是 `NULL`。**"标签贴上了"和"标签管用"之间隔着一次正则匹配，而匹配失败不报错。**

**误解二：以为 `ENCRYPT WITH` 可以贴到表上。** 不能。表（`objectSubId == 0`）只接受 `DECRYPT WITH VIEW` 开头，列（`objectSubId != 0`）只接受 `ENCRYPT WITH` 开头，两组前缀没有交集，贴错就是 `42602` 加一条 "is not a valid label for a table"。这个互斥是整页唯一一处真正在"校验语法"的地方，也是唯一一处错误会在 DDL 当场出现的地方。

**误解三：以为标签大小写敏感。** 不敏感。C 层用 `pg_strncasecmp`，视图用 `regexp_match(..., 'i')` 与 `ilike`，三层一致。`encrypt with key id ...` 能一路走到底。但**前导空白不容忍**——长度参数是硬编码的 12，`' ENCRYPT WITH ...'` 会在第 12 个字节上错位，直接拒。

**误解四：以为 UUID 打错会在 DDL 时报错。** 不会，而且分两种。打成另一个**格式合法**的 UUID：DDL、建视图、建触发器全部成功，第一次 `INSERT` 报 `query returned no rows`（`decrypted_key` 的 `INTO STRICT` 找不到）。打成**格式不合法**的串（少几位、含非十六进制字符）：`regexp_match` 返回 `NULL`，`key_id` 与 `key_id_column` 双双为 `NULL`，`mask_columns` 把这列当成"没有规则"，`create_mask_view` 里 `CONTINUE` 跳过——**列根本没有加密触发器，明文直接落库，一声不响**。而且 `decrypted_columns` 对两个 key 槽位全空的列只输出原列名、不加别名，所以连 `decrypted_secret` 这个列都不会出现，视图看起来就是一张明文的表。后者是这套机制最危险的一种失败。

**误解五：以为 `SECURITY LABEL ... IS NULL` 会把加密拆掉。** 不会。`IS NULL` 在 hook 里走的是第一句 `if (seclabel == NULL) return;` 无条件放行，核心随后删除那一行。但 `update_masks()` 只扫描 `label ilike 'ENCRYPT%'` 的行，被删掉标签的列根本不在扫描结果里，所以**已经建好的解密视图和加密触发器都留着**。删标签只让"下一次重建"不再处理这列：新数据继续被触发器加密，旧触发器继续把密文解成明文给你看，而 `masking_rule` 里已经没有这列的规则了。

**误解六：以为角色标签是"表名列表"。** 是子串匹配。`has_mask` 把标签、表名、两个 `%` 拼成 `LIKE` 模式，语义是"`ACCESS` 之后任意位置出现过这个表名"。于是标签 `ACCESS public.foobar` 会让 `has_mask(role, 'public.foo')` 也返回真（`public.foo` 是 `public.foobar` 的前缀）。另外 `_` 与 `%` 没被转义，含下划线的表名会让模式多出一个单字符通配位。要精确授权就得避免前缀撞名。

**误解七：以为标签都存在 `pg_seclabel` 里。** 表与列在 `pg_seclabel`，**角色在 `pg_shseclabel`**（共享目录，没有 `objsubid` 列）。这个分叉的可见后果是"角色标签不触发掩码重建"：核心在 `standard_ProcessUtility` 里对 `T_SecLabelStmt` 先判 `EventTriggerSupportsObjectType`，而它对 `OBJECT_ROLE` 返回 `false`，于是这条语句直接 `ExecSecLabelStmt`，连 `ProcessUtilitySlow` 都不进——事件触发器执行链根本没有启动。所以贴完 `ACCESS` 标签后要手工 `pgsodium.update_masks()`。仓库的 `test/tce.sql` 里那句显式调用就是这个原因。

**误解八：以为 schema 也能贴 pgsodium 标签。** 不能，`0A000`。`default` 分支把除 `RelationRelationId` 与 `AuthIdRelationId` 之外的一切都拒了，尽管代码里留着一段被注释掉的 `NamespaceRelationId` 分支（原本想支持 `'TRUSTED'`）。核心是允许 schema 有标签的，所以这条拒绝完全来自 pgsodium 自己。

**误解九：以为 `priority` 这个列在做优先级仲裁。** 它恒等于 `100`，`ORDER BY attrelid, attnum, priority DESC` 只是为了满足 `DISTINCT ON` 的语法要求。真正让"每列只有一条规则"成立的是 `pg_seclabel` 的唯一键 `(objoid, classoid, objsubid, provider)`——同一列同一个 provider 最多一条标签。`priority` 是给"将来可能有多个来源"预留的位置，今天不起作用。

**误解十：以为自定义视图名一定生效。** 只有恰好一个点、且两段都在 `[\w"\-$]` 字符集里的写法能被 `pattern_view_name` 抓到。`decrypted_foo`（无 schema）、`a.b.c`（两个点）都抓不到，`coalesce` 会静默回退到默认名 `decrypted_<表名>`，DDL 不报错。所以"我明明写了 `DECRYPT WITH VIEW myview`，为什么建出来的是 `decrypted_foo`"这个问题的答案是：你的写法没被正则认出来。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/pgsodium.c` | `pgsodium_object_relabel` | 标签校验 hook 的全部实现：早退、`classId` 分派、`objectSubId` 分表列、三个前缀比对、五处 `ereport` |
| `src/pgsodium.c` | `pg_strncasecmp` | 前缀比较函数，大小写不敏感、只比前 n 字节；三个长度常数 12 / 17 / 6 由它消费 |
| `src/pgsodium.c` | `RelationRelationId` | 关系对象的 `classId`；表与列共用它，靠 `objectSubId` 区分 |
| `src/pgsodium.c` | `AuthIdRelationId` | 角色对象的 `classId`；只接受 `ACCESS` 前缀，标签存进 `pg_shseclabel` |
| `src/pgsodium.c` | `ERRCODE_FEATURE_NOT_SUPPORTED` | `default` 分支的错误码（`0A000`），与其余四处的 `ERRCODE_INVALID_NAME`（`42602`）区分 |
| `extension/pgsodium--3.1.6--3.1.7.sql` | `pattern_key_id` | 抓密钥 UUID 的正则，要求标准五段格式；抓不到就是 `NULL` |
| `extension/pgsodium--3.1.6--3.1.7.sql` | `pattern_associated_columns` | 3.0.5 起改成括号包裹多列；旧式单列标签在新正则下不再命中 |
| `extension/pgsodium--3.1.6--3.1.7.sql` | `pattern_nonce_column` | 后行断言抓 `NONCE` 之后的标识符；对关键词顺序没有要求 |
| `extension/pgsodium--3.1.6--3.1.7.sql` | `pattern_view_name` | 3.0.5 才出现的模式，要求恰好一个点；抓不到时 `coalesce` 回退默认视图名 |
| `extension/pgsodium--3.1.6--3.1.7.sql` | `pattern_security_invoker` | 3.1.7 新增，无捕获组，只用"是否命中"这一个布尔信息 |
| `extension/pgsodium--2.0.2--3.0.0.sql` | `has_mask` | 角色标签的解释器：`label ilike 'ACCESS%' || source_name || '%'` 的子串匹配 |
| `extension/pgsodium--2.0.2--3.0.0.sql` | `pg_shseclabel` | 角色标签的存储位置；与表/列的 `pg_seclabel` 分属两套目录 |
| `extension/pgsodium--2.0.2--3.0.0.sql` | `mask_columns` | 把 `pg_attribute` 左连接到 `masking_rule`，连不上即表示"这列没有规则" |
| `extension/pgsodium--2.0.2--3.0.0.sql` | `priority` | 恒为 `100` 的常量列，只为配合 `DISTINCT ON` 的排序语法 |
| `extension/pgsodium--3.1.8--3.1.9.sql` | `create_mask_view` | 按解析出的槽位建视图与加密触发器；两个 key 槽位都空时 `CONTINUE` 跳过 |
| `extension/pgsodium--3.1.8--3.1.9.sql` | `trg_mask_update` | 事件触发器入口：跳过扩展内 DDL、尊重 `pgsodium.enable_event_trigger`、只处理表与表列 |
| `extension/pgsodium--3.1.8--3.1.9.sql` | `update_masks` | 全库重建：只扫 `label ilike 'ENCRYPT%'` 且表属主是当前会话用户的行 |
| `extension/pgsodium--3.1.8--3.1.9.sql` | `encrypted_column` | 把槽位拼成 `new.<列> = ... crypto_aead_det_encrypt(...)` 的表达式 |
| `test/tce.sql` | `throws_ok` | 标签拒绝路径的契约样本：schema 拒绝是 `0A000`，表/列贴错是 `42602` |
| `test/tce.sql` | `lives_ok` | 合法标签的样本，含带引号 schema、带引号列名、角色 `ACCESS` 列表三种写法 |

## 参考

- [pgsodium 官方仓库](https://github.com/michelp/pgsodium)：`src/pgsodium.c` 里的 `pgsodium_object_relabel` 与本页逐条对应，`test/tce.sql` 是标签拒绝路径的可执行规格。
- [pgsodium README 的 Transparent Column Encryption 一节](https://github.com/michelp/pgsodium#transparent-column-encryption)：`ENCRYPT WITH KEY ID` / `KEY COLUMN` / `ASSOCIATED` / `NONCE` 四种写法的上游原文与示例。
- [PostgreSQL 文档：SECURITY LABEL](https://www.postgresql.org/docs/current/sql-security-label.html)：provider 机制、`IS NULL` 删除语义、以及"只有对象属主或超级用户能贴标签"这条前置条件。
- [PostgreSQL 源码 `commands/seclabel.c`](https://github.com/postgres/postgres/blob/master/src/backend/commands/seclabel.c)：`ExecSecLabelStmt` 调 hook 的确切位置（在 `SetSecurityLabel` 之前）、`label_provider_list` 的线性查找、以及 `register_label_provider` 的 `TopMemoryContext` 归属。
- [PostgreSQL 文档：系统目录 `pg_seclabel`](https://www.postgresql.org/docs/current/catalog-pg-seclabel.html)：`objoid`/`classoid`/`objsubid`/`provider`/`label` 五列，以及唯一索引如何保证"一个对象一个 provider 一条标签"。
- [PostgreSQL 文档：正则表达式（ARE 方言）](https://www.postgresql.org/docs/current/functions-matching.html)：`regexp_match` 的返回形态、`(?<=...)` 后行断言的定长限制、以及在 `'i'` 标志下 `[0-9a-f]` 会同时匹配 `A-F`。
- [PostgreSQL 文档：事件触发器](https://www.postgresql.org/docs/current/event-trigger-definition.html)：`pg_event_trigger_ddl_commands()` 的 `object_type` 取值，解释为什么角色标签不会触发掩码重建。

## 与主核 / AI 的关系

这一页的机制对"让 agent 写配置解析或 DDL 校验"有直接参考价值，六条：

1. **"校验通过了"和"配置生效了"必须分成两个可观测的事件。** pgsodium 把二者合成了一个：DDL 成功只说明前缀对，不说明配置有用；而"有用"这件事直到第一次 `INSERT` 才暴露，且暴露方式是"明文落库"这种不可观测的形态。让 agent 生成这类校验时，要它把"我校验了什么、我没校验什么、没校验的部分失败时表现成什么"写成三条并列的断言，而不是一句"标签合法"。

2. **前缀匹配必须显式声明长度语义，并留一条"多余内容"的测试。** 三个魔数 12 / 17 / 6 与三组字面量之间是手工对齐的，改任何一处字面量都会让长度失配——而失配的后果是"合法标签被拒"（`ENCRYPT WITH` 写成 `ENCRYPTWITH` 就会），或者"非法标签被放过"。`sizeof("ENCRYPT WITH") - 1` 这种写法比裸 `12` 更难写错；而"前缀匹配只匹配前缀"这个性质，必须有一条 `ENCRYPT WITHGARBAGE` 的用例来钉住。

3. **正则解析要给出"抓不到"的显式分支，不能让 `coalesce` 悄悄兜底。** `view_name` 用 `coalesce` 回退默认名，让"写了自定义名但没被认出"变成静默行为；`key_id` 用 `NULL` 传播，让"UUID 打错"退化成"不加密"。两处都是同一个模式：**解析失败应该有独立的可观测信号，而不是流进一个合法的默认值。**

4. **`LIKE` 不是解析器。** `has_mask` 用 `label ilike 'ACCESS%' || source_name || '%'` 处理一张表名清单，得到的是子串匹配——前缀撞名会扩散授权、`_` 与 `%` 会变成通配。任何"用户写一段文本、我用 `LIKE` 去匹配其中一项"的设计都该改成结构化存储（一张 `(role, relid)` 的授权表），或者至少先按分隔符 split 成数组再精确比较。

5. **跨命名空间的连接要带完整的谓词。** `masking_rule` 里那次 `LEFT JOIN pg_seclabel sl2 ON objoid = ... AND objsubid = 0` 少了 `provider = 'pgsodium'`，于是另一个 provider 的合法表级标签也进了候选集，再被 `DISTINCT ON` 用常量 `priority` 随便挑一行——本 provider 的视图名就此变成一个不受控的值。这条 bug 的形状极其常见：**连接条件写全了"是什么对象"，漏掉了"是谁的"**。让 agent 写跨表连接时，要求它逐条说明每个谓词在过滤什么；凡是"这张表可能有别的写入者"的情况，都要有 provider / tenant / namespace 这一类归属谓词。更进一步：**当 `DISTINCT ON` 的排序键是常量时，"留下一行"不等于"留下正确的一行"**，这类"消歧但不确定"的写法比直接报错更难查。

6. **错误码是给机器读的，不是给日志读的。** `0A000` 与 `42602` 的区分让"贴错对象"和"贴错内容"在客户端可编程地区分；而 `_PG_init` 那八处没带 `errcode` 的错误，只能靠字符串匹配。同一个仓里两种风格并存，恰好说明了分界线：**会被客户端捕获、需要程序分支处理的错误，必须给错误码；只在启动期出现、注定变成 `FATAL` 的错误，给不给都一样。**
