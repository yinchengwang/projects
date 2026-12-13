---
project: pg_tle
feature: p-g--t-l-e--m-a-g-i-c
title: PG_TLE_MAGIC 的版本探测与兼容窗口
page_type: feature
schema_version: 2
refs:
  - path: include/tleextension.h
    symbols: [PG_TLE_MAGIC, PG_TLE_NSPNAME, PG_TLE_EXTNAME, tleCreateExtension, tleExecAlterExtensionStmt]
  - path: src/tleextension.c
    symbols: [tleCreateExtension, tleExecAlterExtensionStmt, CreateExtensionInternal, pg_tle_xact_callback, SET_TLEEXT, tleext, prevTLEState]
  - path: include/compatibility.h
    symbols: [PG_VERSION_NUM, pu_parsetree, _PU_HOOK]
  - path: src/clientauth.c
    symbols: [create_port_subset_str, TLE_CLIENTAUTH_PORT_SUBSET_TYPE]
  - path: src/uni_api.c
    symbols: [PG_MODULE_MAGIC, _PG_init]
---

# PG_TLE_MAGIC 的版本探测与兼容窗口

## 先讲个场景

先看两行代码，它们在同一台机器上、同一个后端进程里、相隔不到一毫秒：

```c
/* PU_hook 里，钩子伪造了一个 ParseState */
pstate->p_sourcetext = pstrdup(PG_TLE_MAGIC);

/* tleCreateExtension 里，执行体进门第一件事 */
if (strncmp(pstate->p_sourcetext, PG_TLE_MAGIC, sizeof(PG_TLE_MAGIC)) == 0)
	SET_TLEEXT;
```

`p_sourcetext` 这个字段在内核里的正经身份是"用户敲的那条 SQL 原文"，只在 `parser_errposition` 把字节偏移换算成字符位置时才被读一次。现在它被塞进了一个 23 字符的固定串 `"pg_tle_6ToRc5wJtKWTHWMn"`，而这个串既不是 SQL、也不来自客户端、更不含任何版本号。它的唯一作用是让下游那个函数知道"这一趟调用不是内核发起的，是我同一个进程里的另一段代码发起的"。

这就是这一页要讲的东西。它看起来像一枚 hack，实际上是一套**进程内、单比特、无参数传递通道**的旁路：不通过参数传，因为 `tleCreateExtension` 的签名是内核 `extension.c` 的拷贝，改成多一个参数就得跟着上游漂移；不通过全局变量传，因为全局变量在钩子里已经被 `SET_TLEEXT` / `UNSET_TLEEXT` 用过一轮，进函数时是干净的；不通过错误上下文传，因为那不是控制流。最后能用的只剩 `ParseState` 里一个"反正要传、反正没人当真"的字符串字段。

第二个问题紧接着来：既然这串东西是内部约定，那它怎么处理版本差异？PostgreSQL 12 到 19 的 `ProcessUtility_hook` 签名不一样，`pgtle.available_extensions()` 的返回列数在 1.5.0 前后不一样，`install_extension()` 的实参个数在 1.5.0 前后也不一样。三处都在变，魔数却一个字符没动。这一页也要说清：**魔数不承载版本，版本判定是另外三套就地判形的机制**，而"兼容窗口"这个词在这里指的是两件不同的事——支持的 PostgreSQL 主版本区间，和一个全局旗标从置位到复位的有效区间。

## 一句话职责

`PG_TLE_MAGIC` 是一个 23 字符的编译期字符串常量，钩子在伪造 `ParseState` 时把它写进 `p_sourcetext`，`tleCreateExtension` 用 `strncmp(..., sizeof(PG_TLE_MAGIC))` 把它读回来，命中就置位全局旗标 `tleext`，从而在不改函数签名的前提下把"这次调用来自 TLE 路径"这一个比特从钩子传进内核逻辑的拷贝；它**不**承担任何版本判定，版本判定由编译期 `PG_VERSION_NUM`、运行期 `TupleDesc` 列数与运行期 `PG_NARGS()` 三套各自就地完成。

## 机制是什么

### 它解决什么

三个问题，一个比一个具体：

1. **跨函数传一个比特，且不能改签名**。`tleCreateExtension` 与 `tleExecAlterExtensionStmt` 是 `src/backend/commands/extension.c` 的整份拷贝，签名必须与内核保持一致，否则每次上游改一次参数就得跟着改一遍。可钩子那头确实需要告诉这头"你是 TLE 路径"，因为同一个函数在内核里还有别的调用者。可选的信道只有参数、全局变量、线程局部量、错误上下文。参数不能改；全局变量在钩子里已经为"拼裸名"开过一次窄窗又关掉了，进函数时是干净值，没法复用；剩下 `ParseState *` 这个已经在签名里的指针，而它指向的结构里恰好有一个"字符串，随便放什么"的字段。

2. **让"是不是 TLE"这件事与"哪个版本的 PostgreSQL"解耦**。魔数是编译期常量，扩展编译时装进去、加载时映射进进程、运行时逐字节比较。它不查 `pg_extension`、不读 GUC、不做网络往返，所以它在一台 PG 12 和一台 PG 19 上的行为完全一致。这一点很重要：`compatibility.h` 用 `#if PG_VERSION_NUM >= ...` 把钩子签名收成一个宏定义头，那个宏在 PG 12/13/14 各展开成不同形状，但魔数比较那一行在所有版本上都是同一行源码。

3. **给"旁路调用"留一条不会误触发的边**。魔数的字面量是 `pg_tle_` 前缀加一段随机字母，普通 SQL 里写不出这个前缀（它是另一个头文件里的宏，客户端拿不到也不需要），所以 `strncmp` 命中就意味着"这条链路一定是我们自己造的"。反过来说，用户能用 SQL 表达的一切——`CREATE EXTENSION`、`ALTER EXTENSION`、嵌套、`IF NOT EXISTS`——都不可能把 `p_sourcetext` 变成这个值。

### 它不解决什么

四条边界，每一条都容易被想当然：

- **不做 ABI 版本校验**。这名字听起来很像 PostgreSQL 的 `PG_MODULE_MAGIC`：那个宏在 `uni_api.c` 里也出现，由 `fmgr.c` 在 `LOAD` 时比对 `PG_MODULE_MAGIC_DATA` 里的 `version` 与 `PG_VERSION_NUM`，不匹配直接拒绝加载——那才是真的版本探测。`PG_TLE_MAGIC` 一个版本号字段都没有，它的值从进仓库那天起没变过一个字符。把两者混为一谈，会以为"改了 PostgreSQL 大版本就得升这个魔数"，实际上完全不相关。

- **不参与运行期兼容判定**。PG 版本差异有两种：编译期能定的（钩子签名、`CastCreate` 参数个数、`ProcedureCreate` 参数表、`CreateSchemaCommand` 是否要 `ParseState`）和运行期才能定的（`pgtle.available_extensions()` 的返回列数、`pgtle.clientauth_port_subset` 复合类型的字段数、`install_extension()` 的实参个数）。前者用 `#if`，后者用 `natts` 与 `PG_NARGS()`。魔数两边都不沾。

- **不管旗标的生命周期**。`strncmp` 命中只负责 `SET_TLEEXT` 一次。什么时候复位不归它管：`tleCreateExtension` 在末尾手工 `UNSET_TLEEXT`，而中途任何 `ereport(ERROR)` 都会跳过那一行，真正的兜底是 `pg_tle_xact_callback`——它由 `SET_TLEEXT` 首次置位时注册，在任何事务结束事件上无条件把两个旗标清成假。

- **不区分调用者身份**。它只回答"这次调用来自钩子吗"，不回答"哪个用户、哪个扩展、第几层嵌套"。嵌套判定用的是另一个全局量 `creating_extension`（PG 自己的），日志用的又是 `CurrentExtensionObject`。魔数是一次性的、无载荷的、不可追溯的。

### 上下游是谁

- **上游（写入方）**：`PU_hook`。它在 `T_CreateExtensionStmt` 与 `T_AlterExtensionStmt` 两个分支里各写一次，形态相同：`make_parsestate(NULL)` 造一个空壳，再把 `p_sourcetext` 换成 `pstrdup(PG_TLE_MAGIC)`。

- **下游（读取方）**：只有 `tleCreateExtension`。这一点必须说准——**`tleExecAlterExtensionStmt` 从不读 `pstate->p_sourcetext`**，它在同一个位置直接 `SET_TLEEXT`。所以 ALTER 分支那次写入是一个没人消费的标记，看着与 CREATE 分支对称，实际不对称。

- **邻居**：`compatibility.h` 的 `_PU_HOOK` / `_prev_hook` / `pu_parsetree` 三个宏决定了钩子拿到的是哪种签名、`utilityStmt` 怎么取；`SET_TLEEXT` / `UNSET_TLEEXT` / `pg_tle_xact_callback` 三个东西决定了这个比特置位之后的有效窗口。

<figure class="wiki-viz" data-viz="pgtle-magic-flow" data-kind="flow-chart" data-title="魔数写入与读取的三处：谁写、谁读、哪一处写了没人读"></figure>

## 数据结构长什么样

### 魔数的字面量与它的长度

一条宏，定义在 `include/tleextension.h` 顶部，紧挨着 `PG_TLE_NSPNAME`（`"pgtle"`）与 `PG_TLE_EXTNAME`（`"pg_tle"`）：

```c
#define PG_TLE_MAGIC	"pg_tle_6ToRc5wJtKWTHWMn"
```

数一下：`pg_tle_` 七个字符，后面十六个大小写混排的字母，一共 23 个可见字符。`sizeof(PG_TLE_MAGIC)` 因此是 24——多出来的那一个字节是字符串字面量自带的结尾 `\0`。这个 24 是整段机制里唯一一个"数字"，也是唯一一处容易读漏的地方：`strncmp` 的第三参数写 `sizeof(PG_TLE_MAGIC)` 而不是 `strlen(PG_TLE_MAGIC)`，比较范围就多含了一个 `\0`，于是判据从"前 23 字节相同"变成"前 23 字节相同且第 24 字节是字符串结尾"，等价于整串相等。

同文件里 `PG_TLE_OUTER_STR`（`"$_pgtle_o_$"`）、`PG_TLE_INNER_STR`（`"$_pgtle_i_$"`）与 `TLE_CTL_*` 那一族控制字段常量全部采用同一种写法。这不是巧合，是同一份约定：**凡是拿字符串常量做等值比较的地方，一律用 `sizeof` 让结尾 `\0` 参与比较**，避免退化成前缀匹配。

### `ParseState` 里被借用的那个字段

`ParseState` 是解析器的上下文对象，字段很多：`p_rtable`、`p_ctenamespace`、`p_future_ctes`、`p_paramref_hook`、`p_coerce_param_hook`、`p_sourcetext`……pg_tle 只填一个。

| 字段 | 正常语义 | 在这里的语义 | 谁会读 |
|---|---|---|---|
| `p_sourcetext` | 用户 SQL 原文，仅供 `parser_errposition` 换算字符位置 | 一枚 23 字符的信念标记 | `tleCreateExtension` 的 `strncmp`；`tleerrorConflictingDefElem` 里的 `parser_errposition` |
| `p_rtable` | 本次查询的 range table | 空（`make_parsestate(NULL)` 给 `NIL`） | 无人 |
| `p_paramref_hook` | 参数引用解析回调 | 空 | 无人 |
| `p_next_resno` | 下一个 resno | 初值 | 无人 |

`make_parsestate(NULL)` 的实参是父 `ParseState`，给 `NULL` 表示"我不属于任何外层解析"。这样造出来的对象除了 `p_sourcetext` 之外全是空壳——正好够用，因为下游既不做名字解析、也不建 range table，只做一次 `strncmp`。

值得指出的是这个字段的**双重身份带来的副作用**：`tleerrorConflictingDefElem` 在选项重复时会把 `pstate` 交给 `parser_errposition`，而后者的实现是 `pg_mbstrlen_with_len(pstate->p_sourcetext, location) + 1`——它按 `location` 个字节走一遍源串算字符数。源串现在是那 23 个字符，不是用户的 SQL，所以算出来的位置数字没有意义（而且 `pg_mbstrlen_with_len` 走到结尾 `\0` 就停，不会越界读）。位置数字错了，但不会崩。

### 两个 `static bool` 与四个宏

真正的状态机不在魔数上，在 `src/tleextension.c` 的两个文件级静态变量上：

| 变量 | 初值 | 语义 | 置位点 | 复位点 |
|---|---|---|---|---|
| `tleext` | `false` | "现在按数据库函数解释扩展制品，不碰文件系统" | 12 处 `SET_TLEEXT` | 13 处 `UNSET_TLEEXT` + 事务回调 |
| `tleart` | `false` | "现在是制品安装 API 在自己动 `pgtle` schema" | 5 处 `SET_TLEART` | 6 处 `UNSET_TLEART` + 事务回调 |

四个宏成对出现，但**两侧不对称**：`SET_*` 里藏着一段一次性副作用，`UNSET_*` 只有一句赋值。

```c
#define SET_TLEEXT \
	do { \
		if (!cb_registered) \
		{ \
			RegisterXactCallback(pg_tle_xact_callback, NULL); \
			cb_registered = true; \
		} \
		tleext = true; \
	} while (0)
#define UNSET_TLEEXT \
	do { tleext = false; } while (0)
```

`SET_TLEART` 与 `SET_TLEEXT` 逐字相同，只差最后赋的那个变量。两段共享同一个 `cb_registered` 守卫，所以无论先置哪个旗标，`pg_tle_xact_callback` 在整个后端生命周期里只注册一次。

### 事务回调的注册语义

`RegisterXactCallback` 在 PG 里的实现是往 `Xact_callbacks` 链表头插一个节点，节点内存从 `TopMemoryContext` 分配、从不释放（也没有对应的 `Unregister` 被调用）。所以"重复注册"的后果不是多做一次清理，而是链上多挂一个永久节点、每次事务结束多跑一遍空转的回调。`cb_registered` 这个 `static bool` 的全部价值就在这——它把"注册"变成一次性动作。

回调本体只有两行，且**不看 `event`**：

```c
static void
pg_tle_xact_callback(XactEvent event, void *arg)
{
	UNSET_TLEART;
	UNSET_TLEEXT;
}
```

`XactEvent` 有 `COMMIT`、`ABORT`、`PRE_COMMIT`、`PARALLEL_*` 等取值，这里一个都不判。理由是不需要：旗标本来就该在"事务结束"这个粒度上回到干净状态，成功路径已经手工清过，再清一次是幂等的；失败路径则是唯一真正需要它的地方。

### 三种探测载体各自读什么

版本相关的判定不在魔数上，分散在三处，读的东西完全不同：

| 探测点 | 判据 | 读什么 | 覆盖的版本差异 |
|---|---|---|---|
| `compatibility.h` | `#if PG_VERSION_NUM >= NNNNNN` | 编译期宏 | 钩子签名、`CastCreate` 参数、`ProcedureCreate` 参数、`CreateSchemaCommand` 是否需要 `ParseState` |
| `pg_tle_available_extensions` | `rsinfo->setDesc->natts` 是 3 还是 8 | 返回元组的描述符 | `available_extensions()` 返回签名在 1.5.0 前后不同 |
| `create_port_subset_str` | `tupdesc->natts` 是 7 还是 8 | 复合类型的描述符 | `clientauth_port_subset` 在 1.5.0 加了 `application_name` |
| `pg_tle_install_extension` | `PG_NARGS() <= 5` | 本次调用实际传了几个实参 | `install_extension()` 在 1.5.0 加了 `schema` 参数 |

四个判据里没有一个读魔数，也没有一个读"pg_tle 自己的版本号"——扩展里根本没有这样一个变量。这是本页第二个要点：**兼容窗口不是靠版本号协商出来的，是靠"用到的那一刻就地量形状、量不出就报错或降级"实现的。**

<figure class="wiki-viz" data-viz="pgtle-flag-window" data-kind="state-diff" data-title="一条 CREATE EXTENSION 里 tleext 的置位、窄窗、长窗与事务回调兜底"></figure>

## 怎么实现的

### 第一步：钩子先造一个空壳 ParseState

`PU_hook` 的 `T_CreateExtensionStmt` 分支在 `funcstat` 命中之后才造 `pstate`：

```c
ParseState *pstate;

/* Set up dummy pstate and mark it as pg_tle */
pstate = make_parsestate(NULL);
pstate->p_sourcetext = pstrdup(PG_TLE_MAGIC);

tleCreateExtension(pstate, n);

cmd_done = true;
```

注释里 "dummy pstate" 与 "mark it as pg_tle" 是两个动作。`make_parsestate(NULL)` 只分配一个 `ParseState`，把可空字段置空；真正"标记"的是下一行。

用 `pstrdup` 而不是直接赋宏，是因为宏是字符串字面量，落在只读段；而 `ParseState` 的存活期内这个字段可能被做指针算术（`parser_errposition` 就会），语义上它应该是一块属于当前内存上下文的内存。这个 `pstate` 没有被 `free_parsestate`——它分配在语句级上下文里，语句或 portal 结束时随上下文销毁，在一次语句的生命周期内不构成泄漏。

### 第二步：执行体进门先认魔数

`tleCreateExtension` 的函数体第一段就是回应那枚标记：

```c
/* Determine if this is a pg_tle extnsion rather than a "real" extension */
if (strncmp(pstate->p_sourcetext, PG_TLE_MAGIC, sizeof(PG_TLE_MAGIC)) == 0)
	SET_TLEEXT;
```

这行代码的注释里有一个拼写错误（`extnsion`），它跟着这段逻辑一起存在了很久，也说明这行从写下来那天起就没被改过。

置位之后，函数体按顺序做四件事，每一件都依赖 `tleext` 为真：`check_valid_extension_name` 拒非法名字；`get_extension_oid(..., true)` 查重并按 `if_not_exists` 决定 `NOTICE` 还是 `ERROR`；`creating_extension` 为真时拒绝嵌套；解析 `options` 里的 `schema` / `new_version` / `cascade` 三个 `DefElem`。

### 第三步：`sizeof` 与 `strlen` 在这一行不是风格问题

如果把第三参数写成 `strlen(PG_TLE_MAGIC)`，比较范围就少一个字节，判据从"整串相等"退化成"前 23 字节相同"。在这个具体场景里两种写法结果一样——因为 `p_sourcetext` 就是 `pstrdup` 出来的同一条串，第 24 字节必然是 `\0`。

但差别在"以后有人改"。假如哪天有人在魔数后面追加一段载荷（比如把扩展名拼进去，形如 `pg_tle_.../my_tle`），`strlen` 版本会继续命中，`sizeof` 版本会全部落空——一次静默的功能全灭。这也是同文件 `TLE_CTL_DIR`、`TLE_CTL_SCHEMA` 那一族比较全部用 `sizeof` 的原因：`sizeof` 版本对"常量被改动"是敏感的，`strlen` 版本对"常量被加长"是迟钝的。迟钝在这里等于危险。

历史上这一行原本是 `strcmp(pstate->p_sourcetext, PG_TLE_MAGIC) == 0`。一次名为 `WIP: strncm`（标题里的拼写也是错的）的提交把它改成现在的 `strncmp` + `sizeof` 形态，同一提交里还把所有控制字段比较统一成同一写法。两种写法在"整串相等"这个判据上等价，改动只是把魔数比较并入了全文件既有的风格。

### 第四步：ALTER 分支写了同一枚标记，但没人读

`T_AlterExtensionStmt` 分支的代码与 CREATE 分支逐行对称，包括那一行 `pstate->p_sourcetext = pstrdup(PG_TLE_MAGIC);`。然后它调用 `tleExecAlterExtensionStmt(pstate, n)`。

打开 `tleExecAlterExtensionStmt`，从函数头找到函数尾，`pstate` 只出现在两个地方：选项重复时的 `tleerrorConflictingDefElem(defel, pstate)`，以及……没有第三处。它不读 `p_sourcetext`，也从不 `strncmp`。它进门先拒嵌套，再按 `Anum_pg_extension_extname` 扫 `pg_extension` 找那一行，做属主检查，然后无条件 `SET_TLEEXT`，读控制串、解析 `new_version`、找更新路径、跑 `ApplyExtensionUpdates`，末尾 `UNSET_TLEEXT`。

所以钩子里那次写入是**死的**。它不会造成错误，因为 `p_sourcetext` 除了被 `parser_errposition` 读一次之外没有别的消费者；它也不会造成误解之外的成本——一次 `pstrdup` 拷贝 24 字节。但它是这一页最值得记住的一处：**两段代码长得一模一样，可信度却不一样。** 判断"某条路径是否依赖某个机制"只能靠读被调用方的函数体，不能靠读调用点的对称性。

顺带还有一个推论：如果哪天有人把 `pstrdup(PG_TLE_MAGIC)` 从 ALTER 分支删掉，`ALTER EXTENSION` 的 TLE 路径会一切照旧。反过来说，任何"给 ALTER 也加上魔数门"的改动都是纯增负担——它现在的置位位置比"进门认标记"更晚（在属主检查之后），语义上反而更准确：先确认你是这条扩展的属主，再切到 TLE 解释器。

### 第五步：长窗口的边界在哪

`tleCreateExtension` 里的 `SET_TLEEXT` 与末尾的 `UNSET_TLEEXT` 之间隔着整个装配过程：`CreateExtensionInternal`、读控制串、求版本路径、插 `pg_extension` 行、执行安装脚本、补记依赖、再读一次控制串取默认版本。这是全文件最长的置位窗口。

窗口里每一步都可能 `ereport(ERROR)`：控制串语法错、版本不存在、脚本里有语法错、`requires` 里的扩展装不上、权限不够。任何一个都会长跳转出去，跳过末尾那行 `UNSET_TLEEXT`。于是 `tleext` 留在真值上，而这个变量是**进程级**的：同一个后端后续的每一条语句都会看到 `tleext = true`，`get_extension_control_filename` 从此把每个扩展名都翻译成 `<name>.control` 裸名，`get_ext_ver_list` 从此不去 `opendir` 而是走 SPI 查函数。

能兜住这件事的只有 `pg_tle_xact_callback`。它在 `SET_TLEEXT` 首次置位时注册，`XactEvent` 一到就把两个旗标清假。所以正确的读法是：**`UNSET_*` 是快路径上的显式清理，事务回调是慢路径上的兜底，两者不是冗余，是两层。** 少了任何一层都会出问题——只有回调没有 `UNSET`，旗标会在同一事务内一直为真（`XactEvent` 要到事务结束才来），同一个事务里后续的 `ALTER EXTENSION` 就会被错误地按 TLE 解释；只有 `UNSET` 没有回调，一次 `ERROR` 就污染整个后端。

### 第六步：窄窗口为什么不靠魔数

`PU_hook` 里那个只夹一句 `psprintf` 的窗口，靠的是 `SET_TLEEXT` / `UNSET_TLEEXT` 手工成对，与魔数无关：

```c
SET_TLEEXT;
funcname = get_extension_control_filename(n->extname);
UNSET_TLEEXT;
```

它借 `tleext` 只为了一个目的：让 `get_extension_control_filename` 走另一支，把 `<extname>` 拼成 `<extname>.control` 裸名而不是绝对路径。这一段里不能有 `SPI` 调用（会重入）、不能有 `ereport(ERROR)`（会只剩事务回调兜底，而事务回调在子事务里未必按预期跑）、不能读共享状态（`tleext` 是进程私有量，跨进程零可见性）。

魔数与这个窄窗的关系是"互补"而不是"重复"：窄窗解决"同一个函数要返回两种名字"，魔数解决"同一个函数要被两种调用者调用"。两者都借了全局状态，但一个借的是旗标本身，一个借的是旗标之外的一条字符串信道。

### 第七步：版本探测之一——编译期切钩子签名

`ProcessUtility_hook` 的签名在 PG 14 变了（多了 `ReadOnlyTree` 参数），在 PG 13 变了（多了 `QueryCompletion *qc`），在 PG 10 之前根本没有。`compatibility.h` 的解法是把整个函数头做成宏：

```c
#if PG_VERSION_NUM >= 140000
#define _PU_HOOK \
	static void PU_hook(PlannedStmt *pstmt, const char *queryString, bool ReadOnlyTree, \
						ProcessUtilityContext context, ParamListInfo params, \
						QueryEnvironment *queryEnv, \
						DestReceiver *dest, QueryCompletion *qc)

#define _prev_hook \
	prev_hook(pstmt, queryString, ReadOnlyTree, context, params, queryEnv, dest, qc)
```

`tleextension.c` 里只写 `_PU_HOOK`，源码层面看不到任何版本分支。同一个文件里按 `PG_VERSION_NUM` 分层的宏还有 `CAST_CREATE`、`PROCEDURE_CREATE`、`FUNCNAME_GET_CANDIDATES`、`TYPE_CREATE`，以及 `tleextension.c` 里 PG 19 起才需要 `ParseState` 的 `CreateSchemaCommand`。

最低版本是硬拒绝，不是降级：

```c
#if !defined(PG_VERSION_NUM) || PG_VERSION_NUM < 120000
#error "This extension only builds with PostgreSQL 12 or later"
#endif
```

上限则是"向前兼容"：文件里有 `PG_VERSION_NUM >= 190000` 的分支，说明作者对 PG 19 的形状做过适配，但没有 `> 190000` 的拒绝——更高版本会走 19 的分支编译，能不能跑取决于上游有没有再改，而不是取决于这里写没写。

### 第八步：版本探测之二——运行期量返回列数

`pg_tle_available_extensions` 在 1.5.0 改了返回签名。它没法用 `#if` 判，因为编译进去的是新代码、库里装的可能是老 SQL 定义。做法是量当前的元组描述符：

```c
if (rsinfo->setDesc->natts == 3)
	/* 1.5.0 之前的三列 */
else if (rsinfo->setDesc->natts == 8)
	/* 1.5.0 起的八列 */
else
	ereport(ERROR,
			(errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
			 errmsg("pgtle.available_extensions returns an unexpected number of fields: %d",
					rsinfo->setDesc->natts),
			 errdetail("Expected to return 3 or 8 fields.")));
```

判据是"当前这个函数被声明成几列"，不是"pg_tle 是哪个版本"。两个信息源的区别在升级场景里很关键：`ALTER EXTENSION pg_tle UPDATE` 之后二进制是新的、SQL 函数也换成了新的，两处一致；但如果在升级中途出错，可能出现二进制新、函数旧，这时按列数判就能自动退到老分支。第三个分支的 `errdetail` 直接写出"期望 3 或 8"，是一句给未来维护者的说明——再改签名就得在这里加一个数字。

同一形状的探测在 `create_port_subset_str` 里也有一份，量的是复合类型的字段数：7 个字段走老格式、8 个走新格式（多了 `application_name`），否则报 `"pgtle.clientauth" feature encountered an unexpected number of fields in the "pgtle.pgtle_clientauth_port_subset" composite type: %d`。

### 第九步：版本探测之三——运行期量实参个数

`pgtle.install_extension()` 在 1.5.0 加了第六个参数 `schema`。函数体里用 `PG_NARGS()` 判：

```c
/*
 * The schema argument was added in pg_tle 1.5.0; when an older version of
 * the extension is installed, the SQL function has only five arguments.
 */
if (PG_NARGS() <= 5 || PG_ARGISNULL(5) || !PG_GETARG_DATUM(5))
	extschema = NULL;
```

`PG_NARGS()` 是 `fcinfo->nargs`，即"这次调用实际按哪个签名进来的"。它比 `natts` 更细一层：`natts` 描述返回/参数类型的形状，`nargs` 描述本次调用的实参个数。两者都在运行期可得，都不需要预先知道版本号。

三种探测合起来覆盖了 pg_tle 关心的全部版本差异。它们的共同点是**就地判形、判不出就明确报错**：`#error` 让编译失败、`errdetail` 说明期望值、`nested ... not supported` 让不支持的组合立刻停下。没有一处是"猜一个默认值然后继续跑"。

### 第十步：不匹配时报什么——两条 hint 的对照

这是"版本/位置不匹配"最容易被忽略的地方。文件分支与 TLE 分支抛的是**同一条 `errmsg`**，差别在 `errdetail` 与 `errhint`：

| 分支 | `errdetail` | `errhint` |
|---|---|---|
| `!tleext`（读文件） | `Could not open extension control file "%s": %m.` | `The extension must first be installed on the system where PostgreSQL is running.` |
| `tleext`（读函数） | `Could not find extension control function "%s": %m.` | `The extension must first be installed in the current database.` |

两句 hint 一句说"装到系统上"，一句说"装到当前库里"。这个措辞差异是整个错误体系里唯一的指路信息：用户看到 `extension "foo" is not available` 时，能不能一眼判断"我该 `pgtle.install_extension` 还是该找 DBA 放文件"，全靠这一句。而它是否出现，取决于 `tleext` 那一刻是真是假——也就是说，取决于钩子有没有为这次调用置位。

请注意因果链：**魔数命中 → `SET_TLEEXT` → 走函数分支 → 用户看到 "in the current database"**。如果魔数比较写错了（比如被改成前缀比较，或者 `pstrdup` 那行被误删），用户拿到的不会是"魔数错误"这种提示——`strncmp` 不命中就是静默不置位，然后代码走文件分支，报那句 "on the system where PostgreSQL is running"。**错误信息会指向完全错误的方向，且没有任何日志留下痕迹。**

### 第十一步：`tleext` 的十二处置位各是什么角色

同一个变量被 12 处置位（不含宏定义），按角色分四类：

| 角色 | 位置 | 窗口宽度 | 依赖魔数吗 |
|---|---|---|---|
| 认标记 | `tleCreateExtension` 进门 | 整个装配过程（最长） | 是 |
| 直接置位 | `tleExecAlterExtensionStmt` 属主检查之后 | 整段更新过程 | 否 |
| 拼裸名 | `PU_hook` 的 CREATE / ALTER 两个分支 | 一句 `psprintf`（最窄） | 否 |
| 就地读控制串 | `pg_tle_available_extensions`、`pg_tle_available_extension_versions`、`pg_tle_extension_update_paths`、`pg_tle_set_default_version` 两处、`pg_tle_set_extension_schema` | 一次 `parse_extension_control_file` 或一次求路径 | 否 |
| 保存与还原 | `CreateExtensionInternal` 入口按 `filestat` 重判 + 末尾 `prevTLEState != tleext` 分支 | 覆盖一次递归装配 | 否 |

只有第一类依赖魔数。其余十一处都是在"明确知道自己要读函数不读文件"的上下文里直接置位——它们不需要信道，因为置位点在同一个函数体内。魔数存在的唯一理由就是那第一类：**跨函数、跨签名、跨内核逻辑拷贝的一次性置位。**

`CreateExtensionInternal` 那两处值得单独看一眼：入口 `prevTLEState = tleext;` 记下原值，用**不看旗标**的 `get_extension_control_filename_for_file` 拼路径、`filestat` 判这个扩展名到底是文件扩展还是 TLE，然后按结果重设；末尾 `if (prevTLEState != tleext)` 再按需还原。这段逻辑服务的是 `CASCADE`：递归装 `requires` 里列的普通扩展时，内层必须按新名字重新判定，否则会拿着 `tleext = true` 去查一个根本不存在的 `pgtle."postgres_fdw.control"()`。用 `!=` 而不是无条件写回，是为了不去无谓地触碰 `SET_TLEEXT` 里那段注册副作用。

### 第十二步：`tleart` 只有五处置位、三处读

`tleart` 的角色比 `tleext` 单一：它标记"现在是 pg_tle 自己的制品 API 在动 `pgtle` schema"，用来让钩子里的三条守卫放行。置位点 5 处——`install_extension`、`install_extension_version_sql`、`install_update_path`、`set_default_version`、`set_extension_schema`，每个都是一次 `SPI_exec` 之前置真、之后置假。读取点只有 3 处，形态统一是 `... && !tleart`：

- `T_CreateFunctionStmt`：往 `pgtle` 里建函数时，非制品 API 的调用要被拦。
- `T_AlterFunctionStmt`：改 `pgtle` 里的函数时同样。
- `T_AlterObjectSchemaStmt`：往 `pgtle` 里搬函数时同样。

三条守卫还有一个共同的内层判断：`creating_extension` 为真且当前扩展名等于 `PG_TLE_EXTNAME` 时，说明"正在装的正是 pg_tle 自己"，此时额外要求 `filestat` 能看到 `pg_tle.control`，否则报 `control file not found for the pg_tle extension`——一句反向的自我检查：pg_tle 自己必须是文件扩展，不能是 TLE 制品。

`RenameStmt` 与 `AlterOwnerStmt` 那两个分支不读 `tleart`，它们走的是另一条路：`check_pgtle_used_func`，查 `pgtle.feature_info` 里的引用关系。两条守卫线（旗标线、引用线）**互不重叠**，这也是"`tleart` 读点只有三处"而不是五处的原因。

### 第十三步：兼容窗口的上下界从哪来

把"兼容窗口"这个词落到实处，它有两个互不相干的下界与上界：

**PostgreSQL 主版本窗口**：下界是 12，由 `#error` 硬拒；上界是"19 及以后"，由 `PG_VERSION_NUM >= 190000` 的分支向前兼容。窗口内的每一档（12/13/14/15/16/17/18/19）在 `compatibility.h` 里都有对应的 `#if`，28 处 `PG_VERSION_NUM` 判断构成一张覆盖表。

**旗标有效窗口**：下界是"某处 `SET_*` 执行的那一刻"，上界是"对应 `UNSET_*` 执行或事务结束回调跑到"。这中间可能隔着几千行、几十次函数调用、若干次 `SPI` 执行。窗口的正确性靠两层保证：显式 `UNSET` 覆盖成功路径，事务回调覆盖失败路径。

两个窗口没有交集，也不该有：前者是编译期问题，后者是运行期问题。把它们混在一起谈，就会得出"升级 PostgreSQL 要改魔数"或"魔数能探测版本"这类错误结论。

## 一次操作里数据怎么变

拿一次成功的 TLE 安装走完，只看与魔数和旗标相关的状态。库里已 `CREATE EXTENSION pg_tle`，`pgtle."my_tle.control"()` 已写好，磁盘上没有 `my_tle.control`，执行 `CREATE EXTENSION my_tle;`。

| 步 | 谁在动 | 动作 | `tleext` | `tleart` | `cb_registered` |
|---|---|---|---|---|---|
| 0 | 起点 | 语句已解析成 `CreateExtensionStmt` | `false` | `false` | `false` |
| 1 | `PU_hook` | 过 `TransactionStmt` 特判与 `get_extension_oid` 门 | `false` | `false` | `false` |
| 2 | `PU_hook` | 拼绝对路径、`filestat` 返回假 | `false` | `false` | `false` |
| 3 | `PU_hook` | `SET_TLEEXT`，拼裸名 | `true` | `false` | `true`（注册回调） |
| 4 | `PU_hook` | `UNSET_TLEEXT`，窄窗关闭 | `false` | `false` | `true` |
| 5 | `PU_hook` | `funcstat` 命中，造 `pstate` | `false` | `false` | `true` |
| 6 | `PU_hook` | `p_sourcetext = pstrdup(PG_TLE_MAGIC)` | `false` | `false` | `true` |
| 7 | `tleCreateExtension` | `strncmp` 命中 24 字节 | `true` | `false` | `true` |
| 8 | `tleCreateExtension` | 名字校验、查重、拒嵌套、解析选项 | `true` | `false` | `true` |
| 9 | `CreateExtensionInternal` | `prevTLEState = true`，`filestat` 假，`SET_TLEEXT` | `true` | `false` | `true` |
| 10 | `CreateExtensionInternal` | 读控制串，六个字段被强制改写 | `true` | `false` | `true` |
| 11 | `CreateExtensionInternal` | 插 `pg_extension` 行、跑安装脚本 | `true` | `false` | `true` |
| 12 | `CreateExtensionInternal` | `prevTLEState == tleext`，不改 | `true` | `false` | `true` |
| 13 | `tleCreateExtension` | 再读一次控制串取默认版本，`UNSET_TLEEXT` | `false` | `false` | `true` |
| 14 | `PU_hook` | `cmd_done = true`，不转发 | `false` | `false` | `true` |
| 15 | 事务结束 | `pg_tle_xact_callback` 两行清空 | `false` | `false` | `true` |

六点值得留意。**第一，第 3 步是 `tleext` 第一次置真，也是 `cb_registered` 唯一一次从假变真**——两件事在同一个宏里，所以"旗标置过一次"与"回调已注册"在这个后端里此后永远同时为真。**第二，第 4 步把旗标清回假，但回调不撤销**，`cb_registered` 保持真。这让第 7 步的 `SET_TLEEXT` 变成纯赋值，不再碰注册。**第三，第 6 步写进去的 24 字节里，前 23 字节是魔数、第 24 字节是 `\0`**，`strncmp` 的比较范围正好覆盖到它。**第四，第 7 到第 13 步是长窗口**，中途任一步 `ERROR` 都会跳到第 15 步（事务回滚也触发回调），旗标被兜住。**第五，第 15 步在成功路径上是多余的**（第 13 步已清干净），它的价值全在失败路径。**第六，整张表里 `tleart` 一直是假**——这次操作没碰任何制品 API，制品是之前用 `install_extension` 写好的。

### 如果魔数比较失败会怎样

把第 6 步的 `pstrdup(PG_TLE_MAGIC)` 删掉（或把比较的第三参数改成 `strlen` 并在魔数后面追加了东西），第 7 步不命中：

`tleext` 保持假。`tleCreateExtension` 继续往下跑：`check_valid_extension_name` 过、查重过、选项解析过，然后调 `CreateExtensionInternal`。那里 `prevTLEState = false`，`filestat` 返回假，于是 `SET_TLEEXT`——**旗标又被置真了**。

这个 顺序很关键：魔数只影响"进函数时旗标是否已置真"，不影响"后面会不会置真"。所以一次魔数失效**不会让 CREATE 路径崩掉**，它只是让第 8 步那四件事在 `tleext = false` 下跑一遍——名字校验、查重、拒嵌套、选项解析都不读 `tleext`，所以结果一样。真正的差异出现在 `CreateExtensionInternal` 之后的 `record_sql_function_dependencies` 与"再读一次控制串取默认版本"那一段：`tleCreateExtension` 末尾那次 `read_extension_control_file` 会以 `tleext` 的真假决定读文件还是读函数。此时是假，于是它拼出绝对路径、`AllocateFile` 失败、报 `Could not open extension control file` 加 "on the system where PostgreSQL is running"。

所以魔数失效的症状是：安装本身成功了，最后一步取默认版本时报一句指向磁盘的错误。这种"半成功 + 误导性错误"比直接崩溃难查得多，也解释了为什么这一行值得单独写一页。

### 如果 `UNSET_TLEEXT` 被 `ERROR` 跳过会怎样

第 9 到第 13 步之间任何一处报错（比如安装脚本里有个语法错），控制流长跳转到事务回滚，第 13 步的 `UNSET_TLEEXT` 不执行。此时：

- 事务回调在 `XactEvent` 上跑到，两行 `UNSET_*` 把旗标清假。这是正常路径，一切照旧。
- 如果没有那个回调，`tleext` 会留在真值上，`cb_registered` 也是真，于是**后续所有语句**都按 TLE 解释扩展。表现是：`CREATE EXTENSION plpgsql` 会去查 `pgtle."plpgsql.control"()`，查不到就报 `Could not find extension control function`，而不是正常安装。整个后端从此不可用，直到重连。

这条对比是整页最有说服力的一处：**同一个"没有复位"，在有回调时是完全无害的，在没有回调时是不可恢复的。**

## 关键取舍

### 取舍一：用 `ParseState` 里一个语义不匹配的字段，而不是给函数加参数

代价是这枚标记对读者完全不可见——`tleCreateExtension` 的签名与内核 `extension.c` 里的 `CreateExtension` 一模一样，光看签名不可能知道"这个函数有两种调用者"。要发现它必须读函数体第一行，而那一行看上去像一句防御性判断。另外这个字段还有第二个消费者（`parser_errposition`），意味着标记写进去之后，任何在这一层报错的位置信息都会失真。

换成"给函数加一个 `bool is_tle` 参数"会怎样：接口立刻诚实，两种调用者一目了然，`parser_errposition` 也不会被污染。但那个签名是内核逻辑的拷贝，加参数意味着这份拷贝在内核改签名时必须多改一处，而 pg_tle 的首要目标就是"内核怎么改，我这份拷贝跟着改一处就够"。多一个自有参数，就多一处永远不存在的上游对应物。

**用一个语义被借用的既有字段，换掉"内核拷贝的签名与上游保持一致"这个可以机械核对的性质，这是 pg_tle 能在 8 个 PG 大版本上共用一份源码的前提。**

### 取舍二：魔数不带版本号

代价是它无法回答"库里装的 SQL 定义是哪个版本"这类问题。真实场景里这确实有过：1.5.0 改了 `available_extensions()` 的返回签名，如果有版本号可以直接判，现在只能量 `natts`。量形状比读版本号脆——将来若出现"3 列改成 8 列又改回 3 列"这种循环，判据就失效。

换成"魔数里带 pg_tle 版本号，形如 `pg_tle_1_5_3_xxxx`"会怎样：`strncmp` 的判据立刻变成"版本也参与匹配"，那么升级 pg_tle 之后，老的后端进程（预加载了老版本库）与新 SQL 定义之间就会互相不认——而这恰恰是 `ALTER EXTENSION pg_tle UPDATE` 中间态的常态。魔数不带版本，所以升级过程中无论二进制是新的还是旧的，只要两边都是 pg_tle，"这是一次 pg_tle 调用"这个判断永远成立。

**用"探测不到版本、只能就地量形状"的麻烦，换掉"升级中途两边互相不认"的故障，这是自动升级路径能工作的必要条件。**

### 取舍三：无条件清空，而不是按 `XactEvent` 分类处理

代价是每次事务结束都多跑两行赋值，包括那些根本没碰过旗标的事务。在一个每秒几千条事务的库上，这两行是纯开销。

换成"只在 `ABORT` 时清，`COMMIT` 时让显式 `UNSET` 负责"会怎样：节省两行赋值，但一旦某条成功路径上有人漏写 `UNSET_TLEEXT`（这个文件有 12 处置位、13 处复位、5 处置位、6 处复位，漏一处的概率不低），旗标就会跨事务泄漏，而跨事务泄漏比跨语句泄漏难查得多——它会在下一个完全无关的会话动作上暴露。回调不看 `event` 正是为了让"漏写"退化成"多清一次"。

**用每个事务两行无谓赋值，换掉"显式复位漏写导致跨事务污染"这类只在生产环境偶发的故障。**

### 取舍四：探测不到就报错，而不是猜一个默认

代价是三处探测都带着一段"不可能走到这里"的分支，以及 `errdetail` 里写死的期望值（"Expected to return 3 or 8 fields."）。这些字符串将来都要跟着改。

换成"`natts` 不认识的当 8 列处理"会怎样：省掉一个分支，但一旦真的出现没见过的形状，错误会以"某个字段类型不匹配"的形式出现在很远的地方，与根因（签名变了）相隔十几层。`errdetail` 把期望值写出来，是给未来维护者的唯一线索。

**用几条将来必须维护的错误文案，换掉"形状不认识时静默猜错"的可能。**

## 边界与常见误解

**误解一：以为 `PG_TLE_MAGIC` 是 ABI 版本校验，跟 `PG_MODULE_MAGIC` 是一类东西。** 完全不是。`PG_MODULE_MAGIC` 在 `uni_api.c` 里出现，由 `fmgr.c` 在加载库时比对 `version` 与 `PG_VERSION_NUM`，不匹配拒绝加载——那才是版本探测。`PG_TLE_MAGIC` 里一个版本号字段都没有，值从进仓库起没变过一个字符，只在进程内做一次字符串比较。

**误解二：以为 CREATE 与 ALTER 两个分支对称，所以 `tleExecAlterExtensionStmt` 也认魔数。** 它不认。钩子里那次 `pstrdup(PG_TLE_MAGIC)` 对 ALTER 是死写入，`tleExecAlterExtensionStmt` 从函数头到函数尾没有一处读 `p_sourcetext`，它在属主检查之后直接 `SET_TLEEXT`。判断"某条路径是否依赖某机制"只能读被调用方，不能读调用点的形状。

**误解三：以为魔数比较是前缀匹配，所以后面可以接载荷。** `sizeof(PG_TLE_MAGIC)` 是 24，含结尾 `\0`，所以判据是"前 23 字节相同且第 24 字节是字符串结尾"，等价于整串相等。真要往后拼载荷，这一行会全部落空。同文件的 `TLE_CTL_*` 那一族常量用的是同一套写法，理由一样。

**误解四：以为魔数失效会立刻报"魔数错误"。** 不会。`strncmp` 不命中就是静默不置位，代码继续往下走，`CreateExtensionInternal` 入口的 `filestat` 会重新置位，安装照常完成；直到最后"再读一次控制串取默认版本"时才以 `Could not open extension control file` 加 "on the system where PostgreSQL is running" 的形式失败。错误信息指向磁盘，不指向魔数。

**误解五：以为 `tleext` 的复位只靠那 13 处 `UNSET_TLEEXT`。** 那 13 处只覆盖成功路径。任何一处 `ereport(ERROR)` 都会跳过它们，真正的兜底是 `SET_TLEEXT` 首次置位时注册的 `pg_tle_xact_callback`，它在任何 `XactEvent` 上无条件清两个旗标。只有 `UNSET` 没有回调，一次 `ERROR` 就会污染整个后端直到重连。

**误解六：以为 `cb_registered` 是个没用的防御。** `RegisterXactCallback` 在 PG 里是往 `Xact_callbacks` 链表头插一个 `TopMemoryContext` 分配的节点，从不释放。没有这个 `static bool`，每次 `SET_TLEEXT`（12 处）都会挂一个新节点，回调会被执行十几遍。它的作用不是"防重复清理"，是"防链表无限增长"。

**误解七：以为兼容判定有统一入口，比如某个 `pgtle.version()` 之类的握手。** 没有。`compatibility.h` 里没有版本变量，`tleextension.c` 里也没有。四处探测各自就地判形：编译期看 `PG_VERSION_NUM`、运行期看 `natts`（两处）、运行期看 `PG_NARGS()`。要回答"这个 pg_tle 支不支持某种形状"，只能一处一处查。

**误解八：以为 `pstate` 在钩子里造出来是要拿去解析 SQL 的。** 它不解析任何东西。`make_parsestate(NULL)` 造出的对象里 `p_rtable`、`p_ctenamespace`、`p_paramref_hook` 全是空，下游只读 `p_sourcetext` 一个字段。唯一的副作用是 `tleerrorConflictingDefElem` 会把选项的字节偏移交给 `parser_errposition`，在一个 23 字符的源串上算出一个没有意义的位置数字（不会越界，因为 `pg_mbstrlen_with_len` 走到结尾 `\0` 就停）。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/tleextension.h` | `PG_TLE_MAGIC` | 那枚 23 字符的信念标记，`sizeof` 为 24 |
| `include/tleextension.h` | `PG_TLE_NSPNAME` | `pgtle`，与控制函数命名、`tleart` 守卫的命名空间判断共用 |
| `include/tleextension.h` | `PG_TLE_EXTNAME` | `pg_tle`，自我检查分支据此判断"装的是不是自己" |
| `src/tleextension.c` | `tleCreateExtension` | 唯一读魔数的地方，命中才 `SET_TLEEXT` |
| `src/tleextension.c` | `tleExecAlterExtensionStmt` | 对称的 ALTER 执行体，但**不读**魔数，直接置位 |
| `src/tleextension.c` | `CreateExtensionInternal` | `prevTLEState` 保存、按 `filestat` 重判、末尾按需还原 |
| `src/tleextension.c` | `pg_tle_xact_callback` | 两行无条件清空，失败路径上唯一的兜底 |
| `src/tleextension.c` | `SET_TLEEXT` | 置位宏，首次调用带 `RegisterXactCallback` 副作用 |
| `src/tleextension.c` | `tleext` | 双旗标之一，12 处置位、13 处复位、5 处读 |
| `src/tleextension.c` | `prevTLEState` | 级联装配时的保存量与还原判据 |
| `include/compatibility.h` | `PG_VERSION_NUM` | 编译期版本探测的唯一依据，共 28 处判断 |
| `include/compatibility.h` | `_PU_HOOK` | 把 PG 10/13/14 三代钩子签名收成一个定义头 |
| `include/compatibility.h` | `pu_parsetree` | `(Node *) pstmt->utilityStmt`，各分支统一取语法树 |
| `src/clientauth.c` | `create_port_subset_str` | 运行期按 `tupdesc->natts` 判 7 或 8 个字段 |
| `src/clientauth.c` | `TLE_CLIENTAUTH_PORT_SUBSET_TYPE` | 被量的那个复合类型名 |
| `src/uni_api.c` | `PG_MODULE_MAGIC` | 对照物：真正的 ABI 版本校验 |
| `src/uni_api.c` | `_PG_init` | 三个 init 的入口，钩子与旗标机制在这里被装进进程 |

<figure class="wiki-viz" data-viz="pgtle-version-probe" data-kind="matrix-grid" data-title="三套版本探测各自判什么、在哪判、判不出来报什么"></figure>

## 参考

- [pg_tle 官方仓库](https://github.com/aws/pg_tle)：`include/tleextension.h` 里的 `PG_TLE_MAGIC` 与 `src/tleextension.c` 里的三处引用，本文全部符号的出处。
- [PostgreSQL 文档：Extensions](https://www.postgresql.org/docs/current/extend-extensions.html)：控制文件字段、`CREATE EXTENSION` 的装配顺序，以及 `extversion` 与升级路径的语义。
- [PostgreSQL 文档：Foreign Function Interface](https://www.postgresql.org/docs/current/xfunc-c.html)：`PG_MODULE_MAGIC` 与 `PG_NARGS()` 的定义，本文用来对照"什么才是真的版本校验"。
- [PostgreSQL 文档：Transaction Callbacks](https://www.postgresql.org/docs/current/xact-processing.html)：`RegisterXactCallback` 与 `XactEvent` 的取值，解释为什么回调不看事件类型。
- [PostgreSQL 源码：parse_node.c 的 parser_errposition](https://github.com/postgres/postgres/blob/master/src/backend/parser/parse_node.c)：`p_sourcetext` 的唯一正经消费者，本文"位置数字失真"那一条的依据。

## 与主核 / AI 的关系

主核里没有"跨函数传一个比特又不能改签名"这种需求——它的内部接口可以随便改。但这一页的四条思路对设计 agent 系统是有用的：

1. **总有些信息只能靠旁路通道传，那就让它最小、最不可猜、最好追。** 魔数是一个 23 字符的随机串，不可猜（用户写不出来）、最小（一个比特）、可追（全仓只有一处定义、三处引用，`grep` 一次就能看全）。反面做法很多：藏进 GUC、藏进 `application_name`、藏进注释——那些都不可追或会被用户改。给 agent 设计内部握手时，"这个标记能不能被一次搜索全部找出来"是个硬指标。

2. **版本探测要就地判形，不要造一个全局版本号。** pg_tle 没有 `pgtle.version()`，四处探测各自量自己关心的那个形状。这比集中式版本号麻烦，但对"二进制是新的、SQL 定义是旧的"这种中间态是唯一能活的方案。agent 系统里的"工具 schema 变了"、"模型能力变了"、"历史格式变了"是同一类问题：与其维护一个全局能力矩阵，不如在用到的那一刻量一次，量不出就明确报错。

3. **复位机制要有两层，且第二层必须无条件。** 显式 `UNSET` 是快路径，事务回调是兜底，回调不判事件类型。这套结构的价值在失败路径上：只要兜底是无条件的，"某处忘了复位"这个 bug 就退化成"多清一次"，而不是"状态永久污染"。agent 的循环里同理——上下文、锁、临时开关都需要这样一层无条件清理，且它必须挂在"回合结束"这个必然触发的边界上，而不是挂在"正常结束"上。

4. **对称的代码不等于对称的行为。** CREATE 与 ALTER 两个分支逐行相同，但 `tleExecAlterExtensionStmt` 不读魔数。这类"看着对称、实际不对称"的地方是代码审查最该盯的：不能靠调用点的形状推断被调用方的行为，必须打开函数体看它到底读了哪些字段。同理，agent 里两个看起来一样的工具调用，落到实现层的语义可能完全不同。
