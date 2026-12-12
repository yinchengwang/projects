---
project: pg_tle
feature: process-utility-c-r-e-a-t-e
title: ProcessUtility 钩子接管 CREATE/ALTER EXTENSION
page_type: feature
schema_version: 2
refs:
  - path: src/tleextension.c
    symbols: [PU_hook, cmd_done, TransactionStmt, tleCreateExtension, filestat, funcstat]
  - path: include/tleextension.h
    symbols: [PG_TLE_MAGIC, PG_TLE_NSPNAME, PG_TLE_EXTNAME, tleCreateExtension, tleExecAlterExtensionStmt]
  - path: include/compatibility.h
    symbols: [_PU_HOOK, _prev_hook, _standard_ProcessUtility, pu_parsetree]
  - path: src/guc-file.l
    symbols: [tleParseConfigFp, DeescapeQuotedString]
  - path: pg_tle--1.1.1.sql
    symbols: [pg_tle_event_trigger_for_drop_function, pg_tle_feature_info_sql_drop]
---

# ProcessUtility 钩子接管 CREATE/ALTER EXTENSION

## 先讲个场景

库里 `CREATE EXTENSION pg_tle` 已经跑完了，`pgtle` schema 在，`pgtle.install_extension()` 也能把一份 PL/pgSQL 脚本写进两张函数。接下来最自然的一步是敲 `CREATE EXTENSION my_tle;`。

这一句如果原封不动交给 PostgreSQL，内核会去 `$libdir/../share/extension/my_tle.control` 找控制文件，找不到就报 `extension "my_tle" is not available`，外加一句 hint 说"这个扩展必须先安装在数据库服务器上"。可这台机器上根本没有、也不打算有 `my_tle.control` —— 它的 control 内容正躺在 `pgtle."my_tle.control"()` 这个函数的返回值里。

于是有人把这两句并排贴进 psql：一句报"控制文件不存在"，另一句却神奇地成功建出了一整套函数。同样的语句、同样的数据库、同样的权限，差别只在于装没装 pg_tle 这个钩子。pg_tle 做的事就是在这句 SQL 走到内核之前把它拦下来，先用 `stat()` 看一眼磁盘上有没有同名控制文件，再回数据库里查有没有同名的控制函数，两者组合出四种局面，只在"文件缺席且函数在场"这一格里把语句整个接管。

这一页讲的就是这次接管：钩子凭什么敢拦、怎么判断该不该拦、把一个只带 `extname` 的语法树改成"从函数里读控制串"的执行路径需要偷换哪几个状态量，以及为什么第三个本该被接管的分支至今还是空的。

## 一句话职责

`PU_hook` 是挂在 `ProcessUtility_hook` 上的扩展函数，它在每条 utility 语句上先做两次放行判断（事务语句、pg_tle 未安装），再按语法树的 `nodeTag` 分派；只有 `T_CreateExtensionStmt` 与 `T_AlterExtensionStmt` 两个标签在"磁盘上没有同名控制文件、但 `pgtle` schema 里有同名零参函数"时会被它接管，接管时它伪造一个带魔数源码文本的 `ParseState` 交给 `tleCreateExtension` 或 `tleExecAlterExtensionStmt`，完事后用一个 `cmd_done` 标记阻止同一条语句再走一遍标准路径。

## 机制是什么

### 它解决什么

三个问题，每一个都对应一类真实的阻塞：

1. **扩展制品没有文件系统落点**。PostgreSQL 的扩展发现完全基于 `$SHAREDIR/extension/<name>.control` 这个路径约定：`get_extension_control_filename` 拼出绝对路径、`AllocateFile` 打开、`tleParseConfigFp` 解析。想在没有超级用户权限、不能往 `share/extension` 写文件的托管数据库里装扩展，就必须把"控制文件"这个概念从磁盘搬到数据库里。pg_tle 的做法是把控制文件内容变成一个返回 `text` 的 SQL 函数，然后把内核里所有"读文件"的调用点成对地换成一个"读函数"的版本。

2. **接管必须发生在内核读文件之前**。这是唯一能改命的时机。`standard_ProcessUtility` 一旦开始执行，控制文件路径就已经拼好、`AllocateFile` 已经失败、`ereport(ERROR)` 已经抛出。所以接管点只能选在 `ProcessUtility` 钩子上——它是语句分派的总入口，拿到的是完整的 `CreateExtensionStmt`（含 `extname`、`options`、`if_not_exists`），也就能整体替换执行体。

3. **同一句 SQL 在两种解释下都要能活**。用户敲的是同一条 `CREATE EXTENSION foo`，区别只在 `foo` 是文件扩展还是 TLE。如果钩子无脑接管所有 `CREATE EXTENSION`，文件扩展会被打断；如果只接管一次之后就不再放行，TLE 里嵌套 `requires` 的普通扩展又装不上。四种组合（文件在不在 × 函数在不在）必须各有明确归属，且归属顺序是"文件优先"。

### 它不解决什么

四条边界，都是容易想当然的地方：

- **不管 `DROP EXTENSION`**。`switch` 里没有 `T_DropStmt` 分支，`tleRemoveExtensionById` 虽然在本文件里定义、在头文件里声明，却在整个仓库里没有任何调用点。TLE 的卸载走两条既有路径：`pg_depend` 上登记的依赖关系让内核的 `performDeletion` 把成员对象一起带走；`pgtle.feature_info` 里登记的特性行靠一个 `ON sql_drop` 的事件触发器清理。删扩展不需要钩子参与。

- **不管 `ALTER EXTENSION ... ADD/DROP`**。`T_AlterExtensionContentsStmt` 分支里只有一句 `/* TODO */` 加一个 `break`。`tleExecAlterExtensionContentsStmt` 这个函数写了、导出了，但从来没有被钩子调用过。所以 `ALTER EXTENSION my_tle ADD FUNCTION ...` 会落到标准路径，而标准路径会去找控制文件，于是报"扩展不可用"。

- **不改写语句、只替换执行体**。它没有修改 `CreateExtensionStmt` 里的任何字段，也没有往 `options` 里注入东西。`CREATE EXTENSION my_tle SCHEMA foo` 里那个 `schema` 选项仍然由 `tleCreateExtension` 自己按 `TLE_CTL_SCHEMA` 解析——钩子只在外面加了一层"这个 `foo` 该不该由 TLE 解释"的判断。

- **不负责函数体的正确性**。控制函数的返回值最终交给 `tleParseConfigFp` 解析，语法错会变成一句"extension control function 里有语法错误"；但函数是不是真的返回一段合法的 control 文本、`requires` 里的扩展名写对没有，钩子一概不管。

### 上下游是谁

- **上游**：`pg_tle_init` 在预加载窗口里把 `ProcessUtility_hook` 装成 `PU_hook`，并把原链头存进 `prev_hook`。所以 `PU_hook` 的每一次调用都是内核 `ProcessUtility` 分派的结果，参数形态由 `_PU_HOOK` 宏按 PG 主版本展开。
- **下游**：`tleCreateExtension` / `tleExecAlterExtensionStmt` 是同一份 `extension.c` 逻辑的改造版，它们内部再调 `CreateExtensionInternal`、`read_extension_control_file`、`execute_extension_script`，整条链都共享 `tleext` 这个全局旗标来决定"读文件还是读函数"。
- **邻居**：`standard_ProcessUtility` 与 `prev_hook` 是两条逃生通道，`cmd_done` 为假时必须二选一转发；`get_extension_oid` 是判断 pg_tle 自身有没有装的总闸；`filestat` / `funcstat` 是这个模块唯一的两次外部存在性探测。

<figure class="wiki-viz" data-viz="pgtle-pu-dispatch" data-kind="flow-chart" data-title="PU_hook 的逐层放行与按 nodeTag 分派：哪条路 return，哪条路接管，哪条路转发"></figure>

## 数据结构长什么样

### 钩子函数里的四个局部量

`_PU_HOOK` 展开后函数体只有四个局部变量，全部是控制流用的，没有一个参与持久化：

| 名字 | 类型 | 初值 | 作用 | 谁改它 |
|---|---|---|---|---|
| `cmd_done` | `bool` | `false` | "这条语句我已经执行过了" | 只有两个接管分支在 `tleCreateExtension` / `tleExecAlterExtensionStmt` 返回后置 `true` |
| `tleExtensionOid` | `Oid` | 未初始化 | `pg_tle` 扩展自身的 OID | `get_extension_oid(PG_TLE_EXTNAME, true)` 一次赋值 |
| `filename` | `char *` | 未初始化 | 磁盘上控制文件的绝对路径 | 每个 `case` 内各自声明，`get_extension_control_filename` 返回 |
| `funcname` | `char *` | 未初始化 | `pgtle` schema 里控制函数的名字 | 同上，但第二次调用 `get_extension_control_filename` 拿到的是裸名 |

`filename` 与 `funcname` 是**同一个函数**的两次返回，差别只在于调用时全局旗标 `tleext` 的值。这是整个文件里最容易被读漏的一处设计，后面"第七步"细说。

### 两个旗标与一个事务回调

`tleext` 与 `tleart` 都是文件级 `static bool`，配套四个宏成对出现：

| 旗标 | 置位宏 | 复位宏 | 语义 | 谁在读 |
|---|---|---|---|---|
| `tleext` | `SET_TLEEXT` | `UNSET_TLEEXT` | "现在按数据库函数解释扩展制品" | `get_extension_control_filename`、`get_extension_aux_control_filename`、`get_extension_script_filename`、`parse_extension_control_file` |
| `tleart` | `SET_TLEART` | `UNSET_TLEART` | "现在是制品安装 API 在动 `pgtle` schema" | `PU_hook` 的 `CreateFunctionStmt` / `AlterFunctionStmt` / `AlterObjectSchemaStmt` 分支 |

两个 `SET_*` 宏里都藏着同一段副作用：第一次置位时 `RegisterXactCallback(pg_tle_xact_callback, NULL)`，并把 `cb_registered` 置真。这个回调在**任何**事务结束事件上无条件把两个旗标清回 `false`。它解决的是"置位之后语句中途 `ereport(ERROR)`，旗标留在真值上污染后续语句"这类问题——旗标是进程级全局量，而错误长跳转不会执行到 `UNSET_*`。

`PU_hook` 里的用法比这个粗粒度更细一档：`SET_TLEEXT` 与 `UNSET_TLEEXT` 之间只夹了一句 `psprintf` 拼名字，连一次 `SPI` 调用都没有。

### 控制函数的查找键

`funcstat` 只有一个形参 `char *procedureName`，内部做三件事：

```c
oidvector  *parameterTypes = buildoidvector(NULL, 0);
Oid			procNamespace = LookupExplicitNamespace(PG_TLE_NSPNAME, false);
oldtup = SearchSysCache3(PROCNAMEARGSNSP,
						 PointerGetDatum(procedureName),
						 PointerGetDatum(parameterTypes),
						 ObjectIdGetDatum(procNamespace));
```

三件事合起来定义了 pg_tle 的命名契约：**`pgtle` schema 下、零个参数、名字恰好等于 `<extname>.control` 的函数**。三个条件缺一个就查不到。

值得单独指出的是它**不查什么**：不查返回类型是不是 `text`，不查 `prosrc` 是不是 SQL，不查这函数是不是 `pg_tle` 扩展的成员。这些检查都在后面更贵的地方才撞墙——`exec_scalar_text_sql_func` 用 `SELECT pgtle."<name>"()` 调用，返回类型不对时 SPI 那一步报错；返回 `NULL` 时 `parse_extension_control_file` 报"扩展不可用"。用一次 `SearchSysCache3` 换"便宜地判断该不该接管"，代价是错误信息被推后了两层。

### 伪造的 ParseState 只填了两个字段

`make_parsestate(NULL)` 造出来的 `ParseState` 有一堆字段是空的，之后只写了一行：

```c
pstate = make_parsestate(NULL);
pstate->p_sourcetext = pstrdup(PG_TLE_MAGIC);
```

`p_sourcetext` 在正常解析流程里是"原始 SQL 文本"，用于 `parser_errposition` 报错定位。在这里它被改造成了**一枚信念标记**：`tleCreateExtension` 进来的第一件事就是比较这个字段的前缀是不是 `PG_TLE_MAGIC`（`"pg_tle_6ToRc5wJtKWTHWMn"`），是就 `SET_TLEEXT`。

这个手法能成立，靠的是 `PG_TLE_MAGIC` 的长度被刻意算进了 `strncmp` 的第三参数——`sizeof(PG_TLE_MAGIC)` 包含结尾 `\0`，所以比较的是"以魔数开头且魔数后面紧接字符串结尾"。普通 SQL 里不可能出现这个前缀，因为它是另一个头文件里的宏，用户拿不到也不该写。

<figure class="wiki-viz" data-viz="pgtle-shadow-matrix" data-kind="matrix-grid" data-title="磁盘控制文件 × 数据库控制函数四种组合的归属"></figure>

## 怎么实现的

### 第一步：TransactionStmt 必须在最前面跳掉

钩子的第一条语句不是查扩展、不是看标签，而是一次身份特判：

```c
if (pu_parsetree && IsA(pu_parsetree, TransactionStmt))
{
	if (prev_hook) { _prev_hook; }
	else { _standard_ProcessUtility; }
	return;
}
```

注释给的理由是准确的：在已经中止的事务里，`ROLLBACK` 这样的 `TransactionStmt` 仍然会被送进 utility 钩子，而 `get_extension_oid` 内部要做 `relcache` 查找，`relcache` 查找必须在一个合法的事务状态里做。

顺序在这里是语义的一部分。如果把 `get_extension_oid` 提到这次判断之前，一个普通的中止事务里敲 `ROLLBACK` 会先在 pg_tle 的钩子里炸一次 `ERROR`（"cannot ... in aborted transaction" 之类），原本能让事务收尾的那条语句反而变成新的错误来源。这也是钩子类扩展最常见的事故形态：拦截逻辑写得太靠前，把内核用来收拾残局的语句也拦了。

注意 `pu_parsetree` 本身是宏 `((Node *) pstmt->utilityStmt)`，`IsA` 又展开成 `nodeTag(nodeptr) == T_##_type_`，而 `nodeTag` 是 `(((const Node*)(nodeptr))->type)`——对 `NULL` 会直接解引用。所以先判空再 `IsA` 这个短路不能省。不过它属于防御性写法：内核自己的 `standard_ProcessUtility` 拿到 `pstmt->utilityStmt` 之后同样不做判空、直接 `switch (nodeTag(parsetree))`，说明进入这条路时 `utilityStmt` 实际上总是非空（纯 `SELECT` 走 `ExecutorStart`，压根不进 utility 路径）。pg_tle 多写这一层判断，是为了让自己不必依赖"内核永远不传空"这个未写进接口契约的前提。

### 第二步：pg_tle 没装就整体放行

第二道门是一次 `get_extension_oid(PG_TLE_EXTNAME, true)`，`missing_ok` 为真所以查不到不报错，只返回 `InvalidOid`：

```c
tleExtensionOid = get_extension_oid(PG_TLE_EXTNAME, true);

if (!OidIsValid(tleExtensionOid))
{
	if (prev_hook) { _prev_hook; }
	else { _standard_ProcessUtility; }
	return;
}
```

这道门的语义比"优化"重得多。钩子是在 `shared_preload_libraries` 窗口里无条件装上的，而 `CREATE EXTENSION pg_tle` 是可以不做的——预加载配了、扩展没建，是一种完全合法且常见的中间状态。此时 `PU_hook` 每天都会被调用成千上万次，它必须能在**不依赖任何 `pgtle` 对象存在**的前提下安全返回。`get_extension_oid` 查的是 `pg_extension` 系统表，只要求事务状态正常，正好满足。

另一个推论：`pg_tle` 被 `DROP EXTENSION` 之后，钩子还在（它属于预加载库，不随扩展消失），但这道门会立刻重新变成"全部放行"。装钩子与装扩展是两件独立的事，这里把它们解耦了。

### 第三步：switch 只认两个标签，第三个是空的

放行两道门之后是 `switch (nodeTag(pu_parsetree))`，八个 `case`：

| `case` | 标签 | 实际行为 |
|---|---|---|
| 1 | `T_CreateExtensionStmt` | 探测 + 接管，成功则 `cmd_done = true` |
| 2 | `T_AlterExtensionStmt` | 探测 + 接管，成功则 `cmd_done = true` |
| 3 | `T_AlterExtensionContentsStmt` | 只有 `/* TODO */` 和 `break` |
| 4 | `T_CreateFunctionStmt` | `pgtle` 保留区检查 + `CREATE OR REPLACE` 的成员函数检查 |
| 5 | `T_AlterFunctionStmt` | 禁止普通用户改 `pgtle` 里的函数 |
| 6 | `T_AlterObjectSchemaStmt` | 禁止把函数挪进 `pgtle` |
| 7 | `T_RenameStmt` | `OBJECT_FUNCTION` 时查成员函数依赖 |
| 8 | `T_AlterOwnerStmt` | 非超级用户改函数属主时查成员函数依赖 |

真正"接管"的只有前两个。第 4 到第 8 个 `case` 是**守卫**：它们检查完就 `break`，语句照样交给标准路径执行，只是该拦的在那里 `ereport`。同一条钩子里混着两种职责——两个替换执行体、五个否决执行——这也是它必须写成一个 `switch` 而不能拆成两个钩子的原因：内核只给了一个 `ProcessUtility_hook` 位置。

### 第四步：文件优先——先 stat 再谈接管

`T_CreateExtensionStmt` 分支的头一段是这次设计的核心：

```c
filename = get_extension_control_filename(n->extname);
if (!filestat(filename))
{
	/* 只有文件缺席才往下走 */
}
```

`get_extension_control_filename` 在 `tleext` 为假时返回绝对路径（`get_share_path(my_exec_path, sharepath)` 拼上 `"/extension/<name>.control"`），`filestat` 就是一次 `stat()`。**这一刻 `tleext` 一定是假**，因为调用发生在任何 `SET_TLEEXT` 之前。

这个顺序保证了"文件扩展优先"。如果同名控制文件在磁盘上，整段接管代码被跳过，语句原封不动交给 `standard_ProcessUtility`，走内核原生路径。`pgtle.install_extension` 那头还有一道对称的闸：装制品时先 `filestat` 一次，命中就报 `control file already exists for the %s extension`。两个方向都堵住，"TLE 顶掉同名文件扩展"这件事在下游装不进来、在上游也拦得住。回归测试里就有一条 `SELECT pgtle.install_extension('plpgsql', ...)` 期望失败——`plpgsql` 是自带控制文件的文件扩展。

一个值得注意的细节：这里 `filestat` 的参数是未校验的 `n->extname`。`check_valid_extension_name` 的注释写着"Check extension name validity before any filesystem access"，但那句注释在 `tleCreateExtension` 里，也就是**接管之后**才会执行。所以 `CREATE EXTENSION "../../etc/passwd"` 这样的引号标识符会先被拼成路径做一次 `stat()`，结果是真还是假会影响后续分支。它只泄漏"某路径存在与否"这一个比特，且只有数据库里有 `CREATE` 权限的人能问，算不上通道，但顺序确实是"先探后验"。

### 第五步：第二次拼名字，这次拿的是裸名

文件缺席之后立刻换旗标：

```c
SET_TLEEXT;
funcname = get_extension_control_filename(n->extname);
UNSET_TLEEXT;

if (funcstat(funcname))
```

同一个函数、同一个参数，在 `tleext` 为真时走另一支：

```c
if (!tleext)
	result = get_extension_control_filename_for_file(extname);
else
	result = psprintf("%s.control", extname);
```

于是 `filename` 是 `/usr/share/postgresql/16/extension/my_tle.control`，`funcname` 是 `my_tle.control`。前者喂给 `stat()`，后者喂给 `SearchSysCache3` —— 因为 `pgtle` 里的函数名本来就该是 `<extname>.control` 这个字符串，不带任何路径。

这两行是整个文件里最短、也最容易被误读为冗余的一段。它之所以必须这样写而不能直接 `psprintf("%s.control", ...)` 一次，是因为那会绕过 `get_extension_control_filename` 里对 `tleext` 的判断——而那个判断在别处（读辅助控制文件、拼脚本名）还要复用。用一个全局旗标 + 一个双分支函数来表达"两种命名空间"，好处是只有一处分支，坏处是每个调用点都得记着先置旗标。

### 第六步：SET_TLEEXT 的窗口只有一行

`SET_TLEEXT` 与 `UNSET_TLEEXT` 之间只有一句 `psprintf`。这个"极窄窗口"是刻意的：

- 里面不能有 `SPI` 调用。一旦有，`SPI` 可能执行用户 SQL，用户 SQL 里若再出现 `CREATE EXTENSION`，钩子会重入，而此刻 `tleext` 为真，重入的那一层会把文件探测也翻译成函数探测，行为彻底错乱。
- 里面不能有 `ereport` 到 `ERROR` 的分支。`SET_TLEEXT` 的复位靠 `UNSET_TLEEXT` 或事务回调二选一；如果这里抛错，就只剩事务回调兜底，而事务回调是 `XactEvent` 触发的，在子事务（`SAVEPOINT` / PL/pgSQL 的 `BEGIN ... EXCEPTION`）里未必按预期跑。
- 里面不能读共享状态。`tleext` 是进程私有变量，`SET` 之后同一个后端里所有代码看到的都是新值，跨进程没有任何可见性，所以这个窗口不能跨函数指针调用。

接管的第二个动作是探函数，探测本身不需要旗标（`funcstat` 直接按名字查 syscache）。所以这个窗口纯粹是为"拼那个裸名"开的。把它理解成"一个函数调用的参数求值期间临时切换解释器"比较贴切。

### 第七步：伪造 pstate 并把语句交出去

`funcstat` 命中之后，接管正式成立：

```c
pstate = make_parsestate(NULL);
pstate->p_sourcetext = pstrdup(PG_TLE_MAGIC);

tleCreateExtension(pstate, n);

cmd_done = true;
```

`make_parsestate(NULL)` 的实参是父 `ParseState`，给 `NULL` 表示"我不是任何解析上下文的一部分"。这样造出来的 `pstate` 里 `p_rtable`、`p_ctenamespace`、`p_future_ctes` 全是 `NIL`，`p_paramref_hook` 是空。对一个只用来传递"我是 TLE"这个信念、以及在出错时提供 `parser_errposition` 上下文的对象来说，这个空壳足够了。

`p_sourcetext` 用 `pstrdup(PG_TLE_MAGIC)` 而不是直接赋宏，是因为宏是字符串字面量，位于只读段；`ParseState` 的持有者可能对 `p_sourcetext` 做长度计算或指针算术，指到只读段虽然当前安全，但语义上应该是一块属于当前内存上下文的内存。

这个 `pstate` 没有被 `free_parsestate`。它分配在语句级的内存上下文里，语句（或 portal）结束时随上下文销毁，所以在一次语句的生命周期内不构成泄漏。反过来说，如果有人把 `PU_hook` 里的这段逻辑搬到一个长期存活的上下文里（比如后台进程的主循环），它就会变成每次调用漏一个 `ParseState`。

### 第八步：tleCreateExtension 进门先认魔数

接管之后的执行体是改造版的 `CREATE EXTENSION`。它做的第一件事就是回应那枚信念标记：

```c
if (strncmp(pstate->p_sourcetext, PG_TLE_MAGIC, sizeof(PG_TLE_MAGIC)) == 0)
	SET_TLEEXT;
```

于是 `tleext` 在这里被第二次置真——第一次是钩子里为拼名字开的那一小段，中间已经被 `UNSET` 掉了。这不是冗余，而是**两个不同作用域的置位**：钩子那次只覆盖拼名字，这次覆盖整个 `CREATE EXTENSION` 的执行过程，包括读控制文件、找更新路径、执行安装脚本。

接下来它按顺序做四件事：

1. `check_valid_extension_name(stmt->extname)` —— 拒空名、拒 `--`、拒首尾横线、拒目录分隔符、只允许字母数字与 `_ - @`。
2. 查重：`get_extension_oid(stmt->extname, true)` 有值则按 `stmt->if_not_exists` 决定 `NOTICE` 后返回 `InvalidObjectAddress`，还是直接 `ERROR`。
3. 拒绝嵌套：`creating_extension` 为真时报 `nested CREATE EXTENSION is not supported`。
4. 解析 `options`：按 `TLE_CTL_SCHEMA` / `TLE_CTL_NEW_VER` / `TLE_CTL_CASCADE` 三个常量匹配 `DefElem`，遇到别的就 `elog(ERROR, "unrecognized option: %s")`。

第 4 步里那个 `elog` 值得单独看。内核的 `CreateExtensionStmt` 目前只有这三个选项，但将来若加第四个（历史上加过 `CASCADE`），pg_tle 这份拷贝会以一条内部错误的形式挡住它，而不是静默忽略。对一个复制了内核逻辑的模块来说，"不认识的选项就炸"是比"忽略未知项"更安全的默认值。

### 第九步：CreateExtensionInternal 的状态保存与还原

真正的装配在 `CreateExtensionInternal` 里，它开头有一段专门处理旗标：

```c
prevTLEState = tleext;
filename = get_extension_control_filename_for_file(extensionName);

if (filestat(filename))
	UNSET_TLEEXT;
else
	SET_TLEEXT;
```

注意这里调用的是 `get_extension_control_filename_for_file`——那个**不看旗标**的版本。原因很直接：它要判断的是"这个名字到底是文件扩展还是 TLE"，如果按当前旗标去解释，答案会被旗标本身污染，成了自证。

这段逻辑服务的是 `CASCADE`。`CREATE EXTENSION tle_a CASCADE` 会递归去装 `requires` 里列的扩展，那些扩展可能是普通文件扩展。递归进去时若不先把 `tleext` 按新名字重新判定，内层会拿着 `tleext = true` 去读一个根本不存在的 `pgtle."postgres_fdw.control"()`，报一句与根因无关的错误。

函数末尾把它还原：

```c
if (prevTLEState != tleext)
{
	if (prevTLEState)
		SET_TLEEXT;
	else
		UNSET_TLEEXT;
}
```

用 `!=` 而不是无条件写回，是为了不去无谓地触碰 `SET_TLEEXT` 里那段"注册事务回调"的副作用。这个细节不影响正确性（`cb_registered` 有守卫），但它让"我只在需要时改状态"这件事在代码里显式可见。

### 第十步：ALTER EXTENSION 分支是同一套骨架

`T_AlterExtensionStmt` 分支与 CREATE 分支逐行对称：`get_extension_control_filename` + `filestat` 探文件，`SET_TLEEXT` + 再拼 + `UNSET_TLEEXT` 探函数，命中则造 `pstate`、写魔数、调 `tleExecAlterExtensionStmt`、置 `cmd_done`。

差别全在被调用的那个函数里，共三处：

| 维度 | `tleCreateExtension` | `tleExecAlterExtensionStmt` |
|---|---|---|
| 入口检查 | 查重 + 拒嵌套 + 解析三个选项 | 拒嵌套 + 按名字查 `pg_extension` 行（查不到即 `ERROR`） |
| 权限 | 交给 `execute_extension_script` 里的 `superuser` 判断 | 显式 `PG_EXTENSION_OWNERCHECK`，不是属主就 `aclcheck_error` |
| 版本 | 从 `options` 或控制文件的 `default_version` 取目标版本 | 取当前 `extversion` 作为 from，与目标比对，相同就 `NOTICE` 后返回 |

`tleExecAlterExtensionStmt` 里那句 `if (strncmp(oldVersionName, versionName, MAXPGPATH) == 0)` 之后再 `return InvalidObjectAddress`，是一个"幂等但不静默"的处理：版本已经对了就发一条 `NOTICE` 说"已经装了这个版本"，而不是当作成功什么都不说。

### 第十一步：cmd_done 与统一转发的三处重复

函数末尾：

```c
if (!cmd_done)
{
	if (prev_hook) { _prev_hook; }
	else { _standard_ProcessUtility; }
}
```

这个三元组在本文件里出现三次：`TransactionStmt` 放行、未安装放行、末尾统一转发。三次都是手写的同一段，没有抽成一个宏或函数。原因大概是宏套宏容易在 PG 12–19 的签名漂移里出错——`_prev_hook` 与 `_standard_ProcessUtility` 本身已经是按版本展开的宏，再包一层就得处理参数个数的差异（PG 14 起多一个 `ReadOnlyTree`）。

代价是维护面：这条转发逻辑有三份拷贝，任何一处漏写都会让某个分支的钩子链断掉。具体后果是"该转发的时候没转发"——语句被静默吞掉，psql 里表现为没有任何输出、也没有报错。这比报错难查得多。

`cmd_done` 本身是个单比特状态，但它承担的责任比看起来重：它区分"我执行了这个语句"和"我只是看了一眼这个语句"。对 `CREATE EXTENSION` 来说，若接管成功后仍转发给 `standard_ProcessUtility`，内核会再执行一次创建，第二次撞上"extension already exists"，于是用户看到一条成功建立的扩展 + 一条错误。

### 第十二步：GUC 与控制串解析其实在下一层

标题提的"GUC 校验"不发生在钩子里，而在控制串解析那一层。`tleParseConfigFp` 是内核 `guc-file.l` 的改造版：它用同一套 flex 词法把 `name = value` 逐行切开，`GUC_STRING` 类型的值经 `DeescapeQuotedString` 去掉引号并还原转义，然后交给 `parse_extension_control_file` 逐字段匹配。

匹配是"白名单 + 报错"的形态：`TLE_CTL_DIR`、`TLE_CTL_DEF_VER`、`TLE_CTL_MOD_PATH`、`TLE_CTL_COMMENT`、`TLE_CTL_SCHEMA`、`TLE_CTL_RELOCATABLE`、`TLE_CTL_SUPERUSER`、`TLE_CTL_TRUSTED`、`TLE_CTL_ENCODING`、`TLE_CTL_REQUIRES` 十个字段各有一个 `else if`，落不到任何一个就 `unrecognized parameter "%s" in file "%s"`。

解析完之后有一段"强制改写"，这是 TLE 与文件扩展语义分岔最集中的地方：

```c
if (tleext)
{
	control->directory = NULL;
	control->module_pathname = NULL;
	control->relocatable = false;
	control->superuser = false;
	control->trusted = false;
	control->encoding = -1;
	check_requires_list(control->requires);
}
```

`directory` 与 `module_pathname` 被清空，因为它们都指向文件系统路径，对 TLE 无意义；`relocatable`、`superuser`、`trusted` 全被强制写成假，所以用户在控制函数里写 `trusted = true` 也不会让非超级用户获得提权——`execute_extension_script` 里的 `switch_to_superuser` 分支被 `!tleext` 挡在外面。这一条与"TLE 从不切到 bootstrap 超级用户"是同一件事的两面。

值得一提的是这里的 `strncmp` 长度参数：`strncmp(item->name, TLE_CTL_DIR, sizeof(TLE_CTL_DIR))` 用的是 `sizeof` 而不是 `strlen`。`TLE_CTL_DIR` 是 `"directory"`，`sizeof` 为 10（九字符加结尾 `\0`），所以比较是"前九字符相等、第十字符是 `\0`"，等价于整串相等。写成 `strlen` 就会退化成前缀比较，那么控制串里写 `directoryx = /tmp` 会被当成合法的 `directory` 接受，而这个值后面要喂给 `get_extension_script_directory` 拼路径。

### 第十三步：DROP EXTENSION 为什么不在这条链上

这是这一页最需要说清的一处。`switch` 里没有 `T_DropStmt`，`tleRemoveExtensionById` 没有调用点——但 TLE 扩展确实能正常 `DROP EXTENSION`，两条机制接管了这件事：

**其一，依赖关系让成员对象跟着走**。建 TLE 时 `recordDependencyOn(&address, &ctlfunc, DEPENDENCY_NORMAL)` 把扩展对象与控制函数绑在一起，`record_sql_function_dependencies` 再把每个版本脚本函数绑上。`DROP EXTENSION my_tle` 走内核 `performDeletion`，沿 `pg_depend` 找到这些成员并一起删掉，不需要任何钩子参与。

**其二，`feature_info` 行靠事件触发器清理**。`pgtle.feature_info` 里存的是"哪个函数属于哪个特性"的映射，它无法用 `pg_depend` 表达，所以在安装脚本里挂了一个 `ON sql_drop` 的事件触发器 `pg_tle_event_trigger_for_drop_function`，由 `pg_tle_feature_info_sql_drop()` 遍历 `pg_event_trigger_dropped_objects()` 逐条处理。这个函数体里有一个容易读漏的分叉：`TG_TAG` 是 `DROP EXTENSION` 时**删**掉对应的 `feature_info` 行（异常里捕 `insufficient_privilege` 后静默继续），不是 `DROP EXTENSION` 时反而查一遍，行数大于零就 `RAISE EXCEPTION 'Function is referenced in pgtle.feature_info'`。所以它同时是一道**防误删守卫**——普通用户 `DROP FUNCTION` 一个还被特性引用的函数会被这句挡住。

**其三，制品本身不在 `pg_extension` 里**。`pgtle.install_extension()` 只是往 `pgtle` schema 里写了两个函数，没有创建 `pg_extension` 行，所以 `DROP EXTENSION my_tle` 在"制品已装但扩展未建"的状态下会报 `extension "my_tle" does not exist`——这是正常的，卸载走的是 `pgtle.uninstall_extension()`。

三条合起来解释了为什么钩子可以不管 DROP：删扩展这件事，内核的依赖机制已经足够，而 pg_tle 额外的簿记用事件触发器就够。多挂一个 `T_DropStmt` 分支只会增加一条需要维护的路径。

<figure class="wiki-viz" data-viz="pgtle-create-trace" data-kind="trace-path" data-title="CREATE EXTENSION 从钩子入口到魔数 pstate 的实际路径"></figure>

## 一次操作里数据怎么变

拿一次成功的 TLE 安装走完：库里已 `CREATE EXTENSION pg_tle`，`pgtle."my_tle.control"()` 与 `pgtle."my_tle--1.0.sql"()` 都已由 `install_extension` 写好，磁盘上没有 `my_tle.control`。执行 `CREATE EXTENSION my_tle;`。

| 步 | 谁在动 | 动作 | 关键状态 |
|---|---|---|---|
| 0 | 起点 | 语句已解析成 `CreateExtensionStmt` | `tleext = false`、`tleart = false`、`cmd_done` 尚未存在 |
| 1 | 内核 | `ProcessUtility` 分派，链头是 `PU_hook` | 参数含 `PlannedStmt`、`queryString`、`ReadOnlyTree`（14+） |
| 2 | `PU_hook` | `IsA(pu_parsetree, TransactionStmt)` 为假 | 不 return，继续 |
| 3 | `PU_hook` | `get_extension_oid("pg_tle", true)` 返回有效 OID | 过第二道门 |
| 4 | `PU_hook` | `nodeTag` 命中 `T_CreateExtensionStmt` | 声明 `cmd_done = false` |
| 5 | `PU_hook` | `get_extension_control_filename("my_tle")`，`tleext` 为假 | 返回 `/…/extension/my_tle.control` |
| 6 | `PU_hook` | `filestat` 返回假 | 文件扩展缺席，进入接管候选 |
| 7 | `PU_hook` | `SET_TLEEXT`，再拼一次名字 | `tleext = true`，`funcname = "my_tle.control"`，事务回调已注册 |
| 8 | `PU_hook` | `UNSET_TLEEXT` | `tleext = false`，窗口关闭 |
| 9 | `PU_hook` | `funcstat("my_tle.control")` 命中 | 接管成立 |
| 10 | `PU_hook` | `make_parsestate(NULL)`，`p_sourcetext = PG_TLE_MAGIC` | 信念标记就位 |
| 11 | `tleCreateExtension` | `strncmp` 命中魔数 | `tleext = true`（第二次置位） |
| 12 | `tleCreateExtension` | 名字校验通过，`get_extension_oid("my_tle")` 无效 | 不重名，继续 |
| 13 | `tleCreateExtension` | `creating_extension` 为假 | 不嵌套，继续 |
| 14 | `tleCreateExtension` | 解析 `options`，没有 `schema`/`new_version`/`cascade` | 三个 `DefElem *` 都是 `NULL` |
| 15 | `tleCreateExtension` | 调 `CreateExtensionInternal` | `prevTLEState = true`，`filestat` 假，`SET_TLEEXT` |
| 16 | `CreateExtensionInternal` | 读 `pgtle."my_tle.control"()`，解析成 `ExtensionControlFile` | 六个字段被强制改写，`requires` 经 `check_requires_list` |
| 17 | `CreateExtensionInternal` | 插入 `pg_extension` 行，执行 `pgtle."my_tle--1.0.sql"()` | `creating_extension = true`，成员对象登记依赖 |
| 18 | `CreateExtensionInternal` | 末尾 `prevTLEState == tleext`，不改 | 仍为 `true` |
| 19 | `tleCreateExtension` | `UNSET_TLEEXT` | `tleext = false` |
| 20 | `PU_hook` | `cmd_done = true`，跳过末尾转发 | 标准路径不执行 |
| 21 | 事务提交 | `pg_tle_xact_callback` 跑 | `tleart = false`、`tleext = false` |

六点值得留意。**第一，第 7 到第 8 步的窗口里没有任何函数调用**，只有一次 `psprintf`，这是它能避开重入的前提。**第二，第 11 步把 `tleext` 又置真了一次**，与第 7 步不是同一个作用域：前者只覆盖拼名字，后者覆盖整段执行。**第三，第 15 步的 `prevTLEState` 记的是真**，所以第 18 步的 `!=` 判定不成立，旗标保持原样——如果这次是 `CASCADE` 装一个文件扩展，`prevTLEState` 同样是真但 `filestat` 会命中，第 15 步内部就 `UNSET`，第 18 步才把这层差异还原回去。**第四，第 16 步那次强制改写会让控制函数里写的 `trusted = true` 失效**，所以 TLE 永远不会走提权分支。**第五，第 20 步是"用户看到一条成功"的唯一保证**：`cmd_done` 为假的话，内核会再建一次，第二次撞"already exists"。**第六，第 21 步的事务回调在成功路径上是多余的**（旗标已经手工清干净），它的价值全在失败路径——第 12 到第 19 步任何一处 `ereport` 都会跳到它，把两个旗标复位。

### 同名文件扩展在场时这条路径怎么走

把 `my_tle.control` 真的放到 `$SHAREDIR/extension/` 下，同样敲 `CREATE EXTENSION my_tle`：

第 1 到第 4 步完全一样——`TransactionStmt` 判断、`get_extension_oid` 门、`nodeTag` 分派都没变。第 5 步拼出的路径一样，第 6 步 `filestat` 返回真，于是 `if (!filestat(...))` 整块被跳过，`cmd_done` 保持假，第 20 步照常转发给 `standard_ProcessUtility`。用户拿到的是文件扩展的执行结果，`pgtle."my_tle--1.0.sql"()` 一次都没被读过。

这条路径上 pg_tle 唯一的开销是两次系统调用级操作：一次 `get_extension_oid`（syscache 命中，通常是一次哈希查找）加一次 `stat()`。对一条 DDL 来说可以忽略，但它确实发生在**每一条** `CREATE EXTENSION` 上——包括 `CREATE EXTENSION pg_tle` 自己。

### 两个都不在场时为什么还要转发

第三种组合是文件没有、函数也没有。此时两个 `if` 都不成立，`cmd_done` 为假，语句转发给标准路径，内核拼出同一个控制文件路径、`AllocateFile` 失败、报 `extension "my_tle" is not available` 外加那句 hint。

这个"放行让内核报错"的选择比"自己报一条漂亮错误"更好：错误码、hint、errdetail 全是内核维护的，措辞随版本走，用户和工具（比如 `pg_available_extensions` 的消费者）都认得这一套。pg_tle 自己插嘴只会多出一个需要跟着上游改的错误文案。

反过来，如果接管条件写成"文件不在就接管"，函数不在时那条语句会进 `tleCreateExtension`，撞在 `read_extension_control_file` 里报"Could not find extension control function"，与文件扩展用户习惯的错误形态完全不同。判据必须是"文件缺席 **且** 函数在场"这个合取，不能省任何一项。

## 关键取舍

### 取舍一：用 stat 探测文件系统，而不是查共享内存里的名字表

代价是每条 `CREATE EXTENSION` / `ALTER EXTENSION` 都要做一次 `stat()`，即使结果是"文件在"，也换不来任何缓存。NFS 上的 `$SHAREDIR` 会让这个调用变成一次网络往返。

换成"启动时扫一遍 `$SHAREDIR/extension`，把名字缓存进内存"会怎样：省掉每次 `stat`，但要在预加载窗口里做一次目录遍历与内存分配，而那个窗口对"做了多少事"极其敏感（`_PG_init` 里连 `ShmemInitStruct` 都不能调）。更要紧的是缓存与磁盘可能不同步——管理员在运行期往 `share/extension` 放了新控制文件，缓存不会知道。

**用一次 `stat()` 的确定性，换掉一份需要失效协议的缓存，这是这一页第一个值得记住的取舍。**

### 取舍二：文件扩展优先，TLE 永不可遮蔽同名文件扩展

代价是 TLE 的命名空间被文件扩展完全压制。用户装了一个叫 `foo` 的 TLE，之后管理员又往磁盘放了 `foo.control`，那么此后 `CREATE EXTENSION foo` 建的是文件扩展，之前装的 TLE 制品变成了一堆没人读的死函数——没有任何警告。

换成"TLE 优先"或"看谁先装"会怎样：TLE 一旦能遮蔽文件扩展，那么在有 `postgres_fdw.control` 的机器上装一个叫 `postgres_fdw` 的 TLE，就能让所有 `CREATE EXTENSION postgres_fdw` 走 TLE 路径。对托管数据库的租户来说这是提权面。

**用"命名冲突时静默偏向文件扩展"，换掉"TLE 可以劫持任意扩展名"，对一个允许低权限用户装制品的系统是必须的。**

### 取舍三：复制内核的 extension.c 而不是包一层

代价是这个文件 5,574 行里绝大部分是 `src/backend/commands/extension.c` 的拷贝，跟着 PostgreSQL 主版本漂移。仓库里已经有 `#if PG_VERSION_NUM >= 190000` 这类针对未来版本的分支，说明这份拷贝必须持续跟。

换成"钩子里只改 `read_extension_control_file` 一个函数指针"会怎样：做不到。内核里读控制文件、读脚本文件、拼脚本名、列可用版本、找更新路径，是五六个分散在数千行里的静态函数，没有统一的间接层。要改语义只能整体复制。

**用一份必须跟着上游改的 5,574 行拷贝，换到"完全不依赖内核是否暴露 extension.c 内部接口"这个独立性，这是 pg_tle 能装在多个 PG 大版本上的根本原因。**

### 取舍四：v1 里留一个 TODO，而不是删掉那个 case

`T_AlterExtensionContentsStmt` 分支里只有 `/* TODO */`，`tleExecAlterExtensionContentsStmt` 写了却没人调。这看起来是死代码，但它有明确的信息价值：它告诉读者"这条路径我们想过、没做"，也告诉后来者"这里不是漏了，是空的"。

代价是 `ALTER EXTENSION my_tle ADD FUNCTION f` 会走标准路径并报"控制文件不存在"，错误信息对 TLE 用户是误导性的。

换成"删掉这个 case"会怎样：`default: break;` 一样会落到标准路径，行为不变，但"我们考虑过"这条信息消失了。**用一条会误导人的错误信息，换掉"意图不可考"的代码形态，对一个还在演进的模块是可接受的。**

## 边界与常见误解

**误解一：以为钩子会接管 `DROP EXTENSION`。** 实际 `switch` 里没有 `T_DropStmt`，`tleRemoveExtensionById` 在整个仓库里零调用点。删除靠 `pg_depend` 上登记的依赖 + 一个 `ON sql_drop` 事件触发器清理 `feature_info`。想找"pg_tle 在哪里处理卸载"，答案不在这个钩子里。

**误解二：以为 `T_AlterExtensionContentsStmt` 分支会做点什么。** 它只有 `/* TODO */` 加 `break`。`ALTER EXTENSION my_tle ADD/DROP FUNCTION` 会走标准路径并报"扩展不可用"，因为标准路径要读控制文件。函数 `tleExecAlterExtensionContentsStmt` 存在且被导出，但没有任何调用点。

**误解三：以为 `funcstat` 会检查控制函数的返回类型。** 它只做一次 `SearchSysCache3(PROCNAMEARGSNSP, name, 零参oidvector, pgtle的OID)`，命中就算"存在"。返回类型不对要等到 `exec_scalar_text_sql_func` 里的 `SELECT pgtle."x.control"()` 由 SPI 报错，返回 `NULL` 要等到 `parse_extension_control_file` 里 "Could not find extension control function"。用一次便宜查找换一次晚到的错误，是这个函数的取舍。

**误解四：以为 `SET_TLEEXT` / `UNSET_TLEEXT` 是成对出现的。** 在 `PU_hook` 里确实成对（只夹一句 `psprintf`），但在 `tleCreateExtension`、`tleExecAlterExtensionStmt`、`pg_tle_available_extensions` 等处都是"置真 → 干活 → 复位"的长窗口，中途任何一个 `ereport(ERROR)` 都会跳过复位。真正兜底的是 `SET_TLEEXT` 首次置位时注册的 `pg_tle_xact_callback`，它在任何事务结束事件上无条件把两个旗标清成假。

**误解五：以为 `tleext` 是"是否在 TLE 上下文里"的单一事实。** 它在本文件里一共有 12 处 `SET_TLEEXT`，按角色分四类：钩子两处（`CREATE` 与 `ALTER` 各一次，为拼裸名开一个只夹 `psprintf` 的窄窗）、`tleCreateExtension` 凭魔数一处、`tleExecAlterExtensionStmt` 直接一处、`CreateExtensionInternal` 两处（入口按 `filestat` 重判 + 末尾还原分支）。剩下六处散在 `pg_tle_available_extensions`、`pg_tle_available_extension_versions`、`pg_tle_extension_update_paths`、`pg_tle_set_default_version`（两次）、`pg_tle_set_extension_schema` 这些制品 API 里。十二处共享一个变量，靠 `prevTLEState` 与事务回调维持一致性。理解这个变量要同时理解这四类角色，而不是只记住"钩子里置了一次"。

**误解六：以为控制文件里的 `trusted = true` 能让非超级用户装 TLE。** 解析完控制串之后有一段 `if (tleext)` 的强制改写，把 `directory`、`module_pathname` 清空，把 `relocatable`、`superuser`、`trusted` 全部写成假。所以 `execute_extension_script` 里那个 `switch_to_superuser` 分支对 TLE 永远不进入。

**误解七：以为钩子在拼接控制文件路径之前会先校验扩展名。** 不会。`filestat` 用的是未经 `check_valid_extension_name` 的 `n->extname`，那句"先校验再碰文件系统"的注释在 `tleCreateExtension` 里，属于接管之后。所以 `CREATE EXTENSION "../../etc/passwd"` 会先拼出一个越界路径做一次 `stat()`，命不命中会影响后续分支。它只泄漏一个比特，但顺序确实是先探后验。

**误解八：以为 `CREATE EXTENSION IF NOT EXISTS` 在 TLE 路径上加了并发保护。** `tleCreateExtension` 里的查重就是一次 `get_extension_oid(stmt->extname, true)`，之后按 `stmt->if_not_exists` 决定发 `NOTICE` 还是 `ERROR`；整条路径上没有 `LockDatabaseObject` 之类的排它锁（源码里搜不到任何 `Lock*Object` 调用）。所以两个并发会话同时 `CREATE EXTENSION my_tle` 会各自查到"不存在"、各自往下走，最后由 `pg_extension` 上 `extname` 的唯一索引 `pg_extension_name_index` 兜底——报出来的是一条索引冲突，而不是那句友好的 `extension "my_tle" already exists`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/tleextension.c` | `PU_hook` | 被装的钩子本体：两道放行、八路 `switch`、三处转发 |
| `src/tleextension.c` | `cmd_done` | 单比特状态，区分"执行过"与"只看了一眼" |
| `src/tleextension.c` | `TransactionStmt` | 最前面的特判，避免在中止事务里做 `relcache` 查找 |
| `src/tleextension.c` | `filestat` | 一次 `stat()`，文件扩展优先的唯一依据 |
| `src/tleextension.c` | `funcstat` | 一次 `SearchSysCache3`，按"pgtle + 零参 + 名字"查控制函数 |
| `src/tleextension.c` | `tleCreateExtension` | 凭魔数置旗标，做完查重、选项解析后调 `CreateExtensionInternal` |
| `src/tleextension.c` | `tleExecAlterExtensionStmt` | ALTER 分支的执行体，多一道属主检查与"已是该版本"的 `NOTICE` |
| `src/tleextension.c` | `CreateExtensionInternal` | `prevTLEState` 保存、按 `filestat` 重判、末尾按需还原 |
| `src/tleextension.c` | `pg_tle_xact_callback` | 任何事务结束时无条件清掉 `tleart` 与 `tleext` |
| `include/tleextension.h` | `PG_TLE_MAGIC` | 那枚信念标记，`p_sourcetext` 的前缀就等于"我是 TLE" |
| `include/tleextension.h` | `PG_TLE_NSPNAME` | `pgtle`，保留区与控制函数的命名空间 |
| `include/tleextension.h` | `PG_TLE_EXTNAME` | `pg_tle`，第二道门查的那个扩展名 |
| `include/compatibility.h` | `_PU_HOOK` | 把 PG 10/13/14 三代钩子签名收成一个定义头 |
| `include/compatibility.h` | `_prev_hook` | 按版本展开成正确的链式转发调用 |
| `include/compatibility.h` | `_standard_ProcessUtility` | 无前驱时的逃生通道 |
| `include/compatibility.h` | `pu_parsetree` | `(Node *) pstmt->utilityStmt`，各分支统一取语法树 |
| `src/guc-file.l` | `tleParseConfigFp` | 用同一套 GUC 词法解析控制串，逐字段白名单匹配 |
| `src/guc-file.l` | `DeescapeQuotedString` | 去掉 `GUC_STRING` 的引号并还原转义 |
| `pg_tle--1.1.1.sql` | `pg_tle_event_trigger_for_drop_function` | `ON sql_drop` 的事件触发器，删除时清 `feature_info` |
| `pg_tle--1.1.1.sql` | `pg_tle_feature_info_sql_drop` | 遍历 `pg_event_trigger_dropped_objects()` 逐条删 |

## 参考

- [pg_tle 官方仓库](https://github.com/aws/pg_tle)：本文所有符号的出处，`src/tleextension.c` 里的 `PU_hook` 与两个接管分支覆盖整条路径。
- [PostgreSQL 文档：Extensions](https://www.postgresql.org/docs/current/extend-extensions.html)：控制文件字段、`CREATE EXTENSION` 语义与 `$SHAREDIR/extension` 的路径约定。
- [PostgreSQL 文档：Event Triggers](https://www.postgresql.org/docs/current/event-triggers.html)：`sql_drop` 事件与 `pg_event_trigger_dropped_objects()`，本文"DROP 不在钩子上"那一条的依据。
- [PostgreSQL 文档：Database Object Management Functions](https://www.postgresql.org/docs/current/functions-info.html)：`pg_extension` 目录与 `pg_depend` 的依赖登记，解释卸载为什么能离开钩子完成。
- [pg_tle hooks 文档](https://github.com/aws/pg_tle/blob/main/docs/04_hooks.md)：上游对 `ProcessUtility` 接管的说明与 `shared_preload_libraries` 前置条件。

## 与主核 / AI 的关系

主核的 SQL 执行入口是"解析 → 重写 → 计划 → 执行"四段固定流水线，没有给扩展留"在分派处整体替换某类语句"的接缝。对照这一页，四条工程启示：

1. **接管点要选在"信息最全、副作用最少"的那一刻**。`ProcessUtility` 钩子拿得到完整的 `CreateExtensionStmt`（含 `extname`、`options`、`if_not_exists`），又还没开始读文件，所以既能判断、又能整体替换。选早了拿不到语法树，选晚了文件已经打开。给 agent 设计拦截点时，同样要问"这个点上我要的信息齐了吗、我已经做了什么不可撤销的事"。

2. **判据要写成合取，且优先承认对方的权威**。接管条件严格是"文件缺席 **且** 函数在场"，文件在就无条件让路。把判据写成析取（任一条件成立就接管）会让"两个都在"这一格变成两套语义竞争，冲突时没有裁判。设计插件式覆盖时，"原实现优先、只有它缺席才轮到我"是最省事的裁决规则。

3. **全局开关要用"极窄窗口"约束，而不是靠自律**。`SET_TLEEXT` 与 `UNSET_TLEEXT` 之间只有一句 `psprintf`，一旦有人往里加一次 `SPI` 调用就会重入出错。这类约束靠注释守不住，值得在代码结构上硬性隔开（比如把"拼名字"抽成一个自成一体的小函数）。agent 写"临时改全局状态再改回来"的代码时，窗口宽度是最该被审视的量。

4. **错误要让最懂的人报**。"两个都不在场"时不抢着自己报错，而是转发让内核报它的标准错误。内核的措辞随版本更新、工具的匹配规则也认那一套；自己插嘴只会多出一份需要跟着上游改的文案。同理，agent 处理"我不认识这个输入"时，把错误留给上游解析器往往比自造一条更好。
