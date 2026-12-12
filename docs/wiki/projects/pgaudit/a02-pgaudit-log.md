---
project: pgaudit
feature: pgaudit-log
title: pgaudit.log 的 token 解析与位图编译：七个位、一道减法、一次整体替换
page_type: feature
schema_version: 2
refs:
  - path: pgaudit.c
    symbols: [check_pgaudit_log, assign_pgaudit_log, auditLogBitmap, LOG_MISC_SET, LOG_EXECUTOR, LOG_ALL]
  - path: sql/pgaudit.sql
    symbols: [pgaudit.log, MISC_SET, misc_set]
  - path: expected/pgaudit.out
    symbols: [AUDIT, misc_set]
  - path: README.md
    symbols: [pgaudit.log, MISC_SET]
  - path: t/010_check_stack.pl
    symbols: [pgaudit.log]
---

# pgaudit.log 的 token 解析与位图编译：七个位、一道减法、一次整体替换

## 先讲个场景

合规要求"除了杂项命令，其他全部都记"。你照着 README 抄一行配置：

```
set pgaudit.log = 'all, -misc';
```

重启、连库、`SHOW pgaudit.log`，返回的就是你写的那串字符串。于是你以为扩展内部存的就是这串文本，日志时按需切词、逐段比对。

然后你遇到三件解释不通的事。

第一件：你后来改主意，只想先关掉 `SET` 这类命令，顺手写了 `set pgaudit.log = '-misc_set'`。你以为这是"在 all 的基础上减掉 misc_set"。结果是一条审计日志都不出了——`SELECT`、`INSERT`、`CREATE TABLE` 全静默。你甚至会怀疑扩展坏了。

第二件：噪音主要来自 `VACUUM`，你想只把它一类关掉、把 `SET` 留着——审计最该看的就是会话参数变更。于是你写 `set pgaudit.log = 'all, -misc'`，跑 `SET search_path TO public`，居然也没记。你翻文档，找到的修法是 `set pgaudit.log = 'all, -misc, misc_set'`——**刚减掉 misc，又要把它补回来**，看起来像自己跟自己打架。

第三件：你在事务里试配置。`BEGIN; set pgaudit.log = 'none'; ROLLBACK;`，回滚之后位图确实回到原值。可你注意到另一件更奇怪的事：`SET pgaudit.log = 'all'` 这条语句自己在日志里有一行，而 `SET pgaudit.log = 'none'` 那条一行都没有。**同一类语句，改配置的动作一个留痕一个不留痕**，差别只在它把位图改成了什么。

三件事指向同一个事实：**`pgaudit.log` 的字符串只是输入格式，扩展真正用的是七个二进制位拼出来的一个 `int`**。`SHOW` 显示的是那个字符串，判断走的是那个 `int`；`MISC` 一个 token 置两位、`ALL` 写满三十二位、负号是减法不是赋值、未知 token 让整条 `SET` 失败。这一页讲的就是这次编译。

## 一句话职责

`check_pgaudit_log` 把逗号分隔的 class 名逐个映射成位模式，用 `|=` 累加、用 `&= ~` 扣除，把结果装进一个 `int` 交给 GUC 系统的 `extra` 槽；`assign_pgaudit_log` 只做一件事——把这个 `int` 整体赋给 `auditLogBitmap`。**解析与赋值被拆成两个函数，中间只靠一个 `int *` 传递**。

## 机制是什么

### 它解决什么

三个具体的工程问题。

1. **判定要便宜到能放进每条语句的热路径。** `log_audit_event` 的决策只有一行：`if (!granted && !(auditLogBitmap & class)) return;`。这是两次内存访问加一次按位与。如果改成"每次判定时切词、逐个 `strcasecmp`"，一条语句可能要做九次字符串比较，而这条路径在 `pgaudit.log = 'all'` 的高频 DML 场景下每条语句都要走。位图把"配置"提前折叠成"一个整数"，让判定成本与 class 数量无关。

2. **配置里要能表达"全集减例外"。** 七个 class 逐个列出再删掉一个，写法又长又容易漏。README 给的标准写法是 `'all, -misc'`。要支持这种写法，解析器必须是有状态的累加器，而不是"把 token 集合转成集合"的无状态映射——因为 `all` 和 `-misc` 的顺序会影响结果（这一点在后面会看到反向写法的反例）。

3. **配置错误必须在 `SET` 当场暴露。** 审计系统最坏的失败是"配错了但看起来在工作"。`pgaudit.log = 'raed'` 如果被当成未知 token 静默忽略，结果是位图为 0、审计全关，而 `SHOW` 还会回显 `raed`，运维没有任何线索。所以 `check_pgaudit_log` 对未知 token 的处理是 `return false`——让 GUC 系统把整条 `SET` 拒掉，客户端当场拿到 `invalid value for parameter "pgaudit.log"`。

### 它不解决什么

四条边界。

- **不认识缩写与别名。** 只有九个 token 合法：`none`、`all`、`ddl`、`function`、`misc`、`misc_set`、`read`、`role`、`write`。没有 `dml`（尽管函数注释里举例写了 `read, write, dml`，代码里并没有 `dml` 分支），没有 `select`、没有 `insert`，也没有 `read_write` 这种组合名。`dml` 会被当成未知 token 拒绝。

- **不做"最少必要"的语义推断。** `-misc` 单独出现时不会推断成"all 减去 misc"，而是"从 0 开始减去 misc"，结果是 0。这是累加器语义的直接后果，不是 bug，但它确实是最容易被误用的一处（`边界与常见误解` 里单列）。

- **不校验位图与其它 GUC 的搭配。** `pgaudit.log = 'read'` 配上 `pgaudit.role = 'auditor'` 是否合理、`log_rows` 在 `ddl` 下有没有意义，`check_pgaudit_log` 一概不看。它只认 token，不看上下文，也不看 `source`（第三个参数完全没用）。

- **不负责让字符串与位图保持同步。** 字符串变量 `auditLog` 在整个文件里只出现两次：一次声明、一次作为 `DefineCustomStringVariable` 的 `valueAddr`。**pgaudit 从不读它**。所以 `SHOW pgaudit.log` 看到的是 GUC 系统维护的文本，而实际行为由位图决定。正常路径（`SET`、`RESET`、事务回滚）上两者由同一次赋值一起更新，看起来一致；**只有一条路上可以不一致**：配置文件里的坏 token 在占位变量回填时被拒，位图退回 0，而字符串仍然是那个坏值。

### 上下游是谁

- **上游**：PostgreSQL 的 GUC 系统。`SET pgaudit.log = ...` 经 `flatten_set_variable_args` 拼成字符串，再进 `set_config_option`，在 `parse_and_validate_value` 里调 `call_string_check_hook`，后者调 `check_pgaudit_log`。

- **下游**：`auditLogBitmap` 的十来个读者。分类决策处读它做位与；`audit_executor_enabled` 读它决定三个执行器 hook 要不要干活；两个事件触发器函数读它做 `~auditLogBitmap & LOG_DDL` 这种否定判断；`ProcessUtility` 后段用 `auditLogBitmap != 0` 做最后一道前置门。

- **邻居**：`pgaudit.log_level` 用的是同一套 check/assign 双函数结构，只是编译目标从位图换成了日志级别枚举。两者可以对照着读，`check_pgaudit_log_level` 里没有累加器、没有负号、也没有 `extra` 之外的共享状态。

<figure class="wiki-viz" data-viz="log-bitmap-map" data-kind="matrix-grid" data-title="七个 class 到七个位的分配：MISC 一个 token 置两位，ALL 写满 32 位，LOG_EXECUTOR 是其中四位的并"></figure>

## 数据结构长什么样

### 七个位、两个端点和一条捷径

位定义整整齐齐占了七个宏，位序就是书写顺序：

```c
#define LOG_DDL         (1 << 0)    /* CREATE/DROP/ALTER objects */
#define LOG_FUNCTION    (1 << 1)    /* Functions and DO blocks */
#define LOG_MISC        (1 << 2)    /* Statements not covered */
#define LOG_READ        (1 << 3)    /* SELECTs */
#define LOG_ROLE        (1 << 4)    /* GRANT/REVOKE, CREATE/ALTER/DROP ROLE */
#define LOG_WRITE       (1 << 5)    /* INSERT, UPDATE, DELETE, TRUNCATE */
#define LOG_MISC_SET    (1 << 6)    /* SET ... */

#define LOG_NONE        0               /* nothing */
#define LOG_ALL         (0xFFFFFFFF)    /* All */
```

换成十六进制看：`DDL=0x01`、`FUNCTION=0x02`、`MISC=0x04`、`READ=0x08`、`ROLE=0x10`、`WRITE=0x20`、`MISC_SET=0x40`。七个位挤在最低的一个字节里，第 7 到第 31 位空着。

`LOG_NONE` 是 0——它不是一个"位"，而是"没有位"。这个选择和后面 `-misc` 的行为直接相关：累加器从 0 起，减法只能在已经置起来的位上生效。

`LOG_ALL` 是 `0xFFFFFFFF`，在 `int` 上是 -1。为什么不用 `0x7F`（七个位全 1）？两个原因。第一，`ALL` 的语义是"所有 class"，包括将来加的；写满三十二位意味着新增第 8 个 class 时 `ALL` 不用跟着改。第二，代码里有多处 `~auditLogBitmap & LOG_X` 的否定判断（两个事件触发器函数、以及若干前置门），这种写法读的是"位图里没开这一位"，与位图高位有没有被置起来无关——但把 `ALL` 写成满位，`~` 之后整体为 0，语义上最直白：**"全开"取反就是"全关"**。

第三条宏不是位，是一个掩码：

```c
#define LOG_EXECUTOR    (LOG_READ | LOG_WRITE | LOG_MISC | LOG_FUNCTION)
```

即 `0x2E`。它回答的问题不是"记什么"，而是"哪些 class 需要执行器 hook 在场才能记出来"。`audit_executor_enabled` 拿它做位与：

```c
return (auditLogBitmap & LOG_EXECUTOR) != 0 ||
       (auditRole != NULL && auditRole[0] != '\0');
```

**这是位图编译最直接的下游收益**：`pgaudit.log = 'ddl, role'` 编译出来的位图是 `0x11`，与 `0x2E` 相与为 0，于是 `ExecutorStart`、`ExecutorCheckPerms`、`ExecutorEnd` 三个 hook 全部短路——不压栈、不查 role OID、不为每张表构造对象标识。一条高频 `INSERT` 的审计开销因此从"每语句若干次系统表查找"降到"一次整数比较"。

### 位图单体与字符串单体

状态只有两个变量，都定义在文件靠前的位置：

```c
static char *auditLog = NULL;
static int auditLogBitmap = LOG_NONE;
```

`auditLog` 是 GUC 系统写入的字符串容器。`DefineCustomStringVariable` 把 `&auditLog` 传进去，此后每次赋值成功，GUC 系统会把值 `strdup` 一份挂到这个指针上。但如前所述，**pgaudit 自己的代码从不读它**——它存在的唯一理由是 GUC 变量必须是 `char *` 类型，而 `SHOW`、`pg_settings.setting`、配置文件回写都需要一个文本表示。

`auditLogBitmap` 是唯一的真值来源。它是 `int` 而不是 `uint32`，这带来一个小小的后果：`LOG_ALL` 编译出来是 -1。所有读者用的都是 `&`、`~&`、`!= 0` 三种操作，在补码机器上结论一致，所以这个选择没造成实际问题。

### 两份平行清单：位宏与名字常量

位宏之外还有一份字符串常量表：

```c
#define CLASS_DDL       "DDL"
#define CLASS_FUNCTION  "FUNCTION"
#define CLASS_MISC      "MISC"
#define CLASS_MISC_SET  "MISC_SET"
#define CLASS_READ      "READ"
#define CLASS_ROLE      "ROLE"
#define CLASS_WRITE     "WRITE"

#define CLASS_NONE      "NONE"
#define CLASS_ALL       "ALL"
```

九个常量名、全大写。之所以要单独定义而不直接写字面量，是因为它们被用在三个地方：`check_pgaudit_log` 的比对、`log_audit_event` 里给日志行写 `className`、以及事件触发器里做空值判断。**名字改了要同时改三处**，所以集中定义。

注意 `CLASS_MISC` 与 `CLASS_MISC_SET` 是两个独立常量，但它们在位图上不独立——`MISC` 这一个 token 编译出来是 `LOG_MISC | LOG_MISC_SET`，两位。这个设计在 `数据结构` 层面就已经决定了 `-misc` 会连带关掉 `SET` 记录。

还有一处容易被忽略的对称性：`className` 与 `class` 在 `log_audit_event` 里是**成对推进**的两个局部变量，初值 `CLASS_MISC` / `LOG_MISC`。所有分支都同时改这两个（除了 `T_VariableSetStmt` 那一支：`className = CLASS_MISC` 保持不动，`class = LOG_MISC_SET` 只改位）。所以一条 `SET` 语句在日志里显示的分类名是 `MISC`，而判断它记不记用的是 `MISC_SET` 位——**日志上的名字与决定它出不出现的那一位，可以不是同一个 class**。

<figure class="wiki-viz" data-viz="log-compile-path" data-kind="trace-path" data-title="从 GUC 字符串到 auditLogBitmap 的一次往返：check 把位图塞进 extra，assign 从 extra 取出来赋值"></figure>

## 怎么实现的

### 第一步：一条 SET 走到 check 函数之前

`SET pgaudit.log = 'all, -misc'` 在 GUC 系统里走的路比看上去长。语法层 `var_value` 接受 `opt_boolean_or_string`，所以值是一个字符串常量节点。`flatten_set_variable_args` 把它拼成字符串 `all, -misc`——注意这里**没有做任何 class 语义的识别**，它只负责把 AST 变成文本。

关键在于 `GUC_LIST_INPUT` 这个标志。`pgaudit.log` 定义时带了它：

```c
PGC_SUSET,
GUC_LIST_INPUT | GUC_NOT_IN_SAMPLE,
check_pgaudit_log,
assign_pgaudit_log,
NULL);
```

`flatten_set_variable_args` 里对带这个标志的变量做两件事。第一，允许 `SET` 后面跟多个值：语法是 `var_list: var_value | var_list ',' var_value`，所以 `SET pgaudit.log = read, write` 被解析成两个 `var_value`，不带 `GUC_LIST_INPUT` 的字符串变量在这里会直接报 `SET pgaudit.log takes only one argument`。第二，拼接多个值时用 `", "` 作分隔符，于是 `SET pgaudit.log = read,write` 与 `SET pgaudit.log = read, write` 都变成同一个字符串 `read, write`。

**但"能不能不加引号"取决于 token 是不是保留字**，这条比读上去要细。`var_value` 的本体是 `opt_boolean_or_string`，它接受 `TRUE` / `FALSE` / `ON` 三个字面量加 `NonReservedWord_or_Sconst`，而 `NonReservedWord` 只收 `IDENT` 与三类非保留关键字（`unreserved_keyword`、`col_name_keyword`、`type_func_name_keyword`）。对照 `kwlist.h`：`read`、`write`、`function`、`role`、`set` 都是 `UNRESERVED_KEYWORD`，`none` 是 `COL_NAME_KEYWORD`，`ddl` / `misc` / `misc_set` 根本不是关键字——这八个裸写都能过。**`all` 是 `RESERVED_KEYWORD`**，裸写 `SET pgaudit.log = all` 在语法分析阶段就被拒，报的是 `syntax error at or near "all"`。

负号更不用说：`-` 不是标识符的合法字符，`SET pgaudit.log = all, -misc` 同样在词法阶段失败。**合起来看，只要列表里出现 `all` 或任何负号项，就必须整串加单引号**；纯由非保留关键字组成的短列表（如 `SET pgaudit.log = read, write`、`= ddl`）可以裸写，但这也只是在"碰巧全是非保留字"时才成立，换个 token 就翻车。README、`sql/pgaudit.sql`、`expected/pgaudit.out` 里的每一处赋值都用单引号，没有一处裸写——这不是风格偏好，是唯一处处成立的形态。

这也给了排查一条明确的分界线：拿到 `syntax error at or near "-"` 或 `at or near "all"` 说明问题在引号，拿到 `invalid value for parameter "pgaudit.log"` 才说明问题在 token 拼写——两者永远不会混淆，因为前者连 check 函数都到不了。

拼好的字符串进 `set_config_option`，再进 `parse_and_validate_value`，那里先 `guc_strdup` 一份，然后调 `call_string_check_hook`。后者的职责是包一层 `PG_TRY`、重置 `GUC_check_errcode_value` / `GUC_check_errmsg_string` / `GUC_check_errdetail_string` 三个钩子专用变量，然后调真正的 check 函数。

**`extra` 指针在这一层被初始化为 NULL 并一路传下去**：`set_config_option` 里的局部变量 `void *newextra = NULL`，`parse_and_validate_value` 把它转交给 `call_string_check_hook`，后者再转交给 `check_pgaudit_log` 的第二个参数。所以进入 pgaudit 的 check 函数时，`*extra` 一定是 NULL，check 函数"要么不写、要么写一个 `guc_malloc` 出来的指针"，不需要考虑清理旧值。

### 第二步：SplitIdentifierString 的切词规则

check 函数的第一段是切词，只有四行：

```c
rawVal = pstrdup(*newVal);
if (!SplitIdentifierString(rawVal, ',', &flagRawList))
{
    GUC_check_errdetail("List syntax is invalid");
    list_free(flagRawList);
    pfree(rawVal);
    return false;
}
```

`pstrdup` 是必须的：`SplitIdentifierString` 的契约是"就地改写输入"，它会把每个分隔符改写成 `'\0'`，还会把不带引号的 token 就地转小写。而 `*newVal` 是 GUC 系统刚 `guc_strdup` 出来的、马上就要被存进变量或释放的字符串——不能就地改。

`SplitIdentifierString` 的规则值得逐条说清，因为它决定了"什么样的写法是合法的"：

- **逗号是分隔符，空白包围在 token 两侧都会被跳过。** 所以 `read , write`、`read,write`、`  read  ,  write  ` 三种写法等价。
- **空串是合法输入，返回空列表。** 源码注释明确写了"空字符串在这里当作空列表处理"。于是 `SET pgaudit.log = ''` 会成功，`flagRawList` 是 NIL，后面 `*flags` 保持 0，位图为 0。**空串等于 `none`，不报错。**
- **连续逗号、结尾逗号都是语法错误。** `read,,write` 与 `read,` 都会在 `scan_identifier` 里拿到空 token 而返回 NULL，`SplitIdentifierString` 返回 false，于是走上面那个分支报 `List syntax is invalid`。
- **双引号可以保护含逗号或空白的 token。** 引号内的内容原样保留，连续两个双引号折叠成一个。但引号不配对（少一个闭合）也是 false。
- **不带引号的 token 会被就地转小写**，带引号的不会。
- **token 会被截断到 `NAMEDATALEN - 1`（63 字节）**。这一条对 pgaudit 影响不大——合法的 token 最长 8 个字符，超长的一定是垃圾，截断后仍然匹配不上，照样拒绝。

最后一条规则解释了一个容易看漏的细节：既然宏定义全是全大写（`"READ"`），为什么 `check_pgaudit_log` 用 `pg_strcasecmp` 而不是 `strcmp`？因为**切词时已经把不带引号的 token 就地转成小写了**——`read` 进来、`read` 留下，跟 `"READ"` 用 `strcmp` 比必然不等。而带引号的 token（`'"READ"'`，即字符串里再嵌一层双引号）保留原样大写。`pg_strcasecmp` 一个函数同时覆盖"被转过"与"没被转过"两种形态，这就是它的理由；反过来，如果哪天把宏改成小写，带引号的那条路就会失效。

### 第三步：负号只在 token 的首字符上判定

切出列表之后先分配累加器：

```c
if (!(flags = (int *)guc_malloc(FATAL, sizeof(int))))
    return false;

*flags = 0;
```

这里用 `guc_malloc` 而不是 `palloc`，理由是生命周期：这个 `int` 要活到 GUC 记录里，作为 `extra` 挂在 `config_generic` 上，之后由 GUC 系统用 `guc_free` 释放（`extra_field_used` / `set_extra_field` 那一套）。用当前内存上下文的 `palloc` 分配、然后交给一个活得更久的记录持有，就是典型的悬空指针。pgaudit 这条选对了，并且 `FATAL` 的级别也和 GUC 系统一致——`guc_malloc` 的注释写明"OOM 按指定级别报，只有低于 ERROR 才会返回"。

然后是循环体开头那五行：

```c
char *token = (char *) lfirst(lt);
bool subtract = false;
int class;

/* If token is preceded by -, then the token is subtractive */
if (token[0] == '-')
{
    token++;
    subtract = true;
}
```

判据是**首字符**，不是"包含负号"，也不是"含负号前缀的任意位置"。因为 `SplitIdentifierString` 只按逗号切，`-misc` 整个是一个 token，`token[0]` 就是 `-`。反过来 `misc-`、`-misc-`、`mi-sc` 都会被判成各自的原样 token（`misc-` 不以 `-` 开头，`-misc-` 去掉一个 `-` 后剩 `misc-`），三者都匹配不上任何 `CLASS_*` 常量，于是整条 `SET` 失败。

`token++` 之后指针指向 `misc`，后面的比对就用这个新指针。**注意这里没有"负号必须在开头且后面不能为空"的检查**：`SET pgaudit.log = '-'` 会得到一个空 token，`pg_strcasecmp("", "NONE")` 不匹配……一直到最后一个分支落空，返回 false。所以 `-` 单独出现也是拒绝，只是拒绝的位置从切词挪到了比对。

### 第四步：九个 token 到九个位模式的映射

比对是一串 `if / else if`，顺序是 `NONE`、`ALL`、`DDL`、`FUNCTION`、`MISC`、`MISC_SET`、`READ`、`ROLE`、`WRITE`。这个顺序不影响正确性（九个常量互不相同），但影响可读性：两个特殊值排在最前面，七个 class 基本按位序排。

三个分支值得单独看。

**`MISC` 置两位。** 这是全表唯一一个"一个 token 对应多个位"的分支：

```c
else if (pg_strcasecmp(token, CLASS_MISC) == 0)
    class = LOG_MISC | LOG_MISC_SET;
```

理由要回到 `log_audit_event` 的分类逻辑：`SET` 语句在日志里的分类名是 `MISC`，但判断用的是 `LOG_MISC_SET` 位。如果 `MISC` 这个 token 只置 `LOG_MISC`，那么 `pgaudit.log = 'misc'` 就会打开所有杂项记录却**唯独漏掉 `SET`**——而这正是"配了 misc 却不记 SET"这种最难排查的缺口。于是 `MISC` 被定义成"杂项全家桶"，包含 `MISC_SET`。

**`MISC_SET` 只置一位。** 于是 `MISC` 与 `MISC_SET` 不是嵌套关系的两个名字，而是"全家桶"与"单项"：`misc` 覆盖 `misc_set`，`misc_set` 不覆盖 `misc`。这个非对称只能靠读代码发现，README 的两行描述并列写出来，读者很容易以为是同一层的两个 class。

**`NONE` 是 0。** 把 `LOG_NONE` 也走一遍累加逻辑，意味着 `none` 这个 token 的语义依赖于它在列表里的位置：

- `'none'` → `0 | 0` = 0。
- `'none, read'` → 0，然后置 READ，结果 `0x08`。语义是"从空开始置 READ"，合理。
- `'read, none'` → `0x08 | 0` = `0x08`。**`none` 没有把前面的 read 清掉。**

这是累加器语义的必然结果：`none` 只是"加上零个位"，它不是清零指令，也不是"减法"。想清空得写 `'none'` 单独一项，或者重新 `SET` 一次。同样地，`'all, none'` 不会变成关全部——它是 `0xFFFFFFFF | 0`，还是全开。

### 第五步：累加与减法发生在同一个 int 上

循环体最后三行是全部状态变迁发生的地方：

```c
if (subtract)
    *flags &= ~class;
else
    *flags |= class;
```

两个运算符的语义差异必须说清：

- `|=` 是**置位**，把 `class` 里的 1 位写进 `flags`，其余位不动。重复置同一位是幂等的。
- `&= ~` 是**清位**，把 `class` 里的 1 位从 `flags` 抹掉，其余位不动。重复清同一位也是幂等的。

**两者都不是"赋值"。** 位图从 `*flags = 0` 起，逐 token 演化。所以 `'read, write'` 的结果是 `0x08 | 0x20 = 0x28`，与顺序无关；而 `'all, -misc'` 是 `0xFFFFFFFF & ~0x44 = 0xFFFFFFBB`，与 `'-misc, all'` 的结果 `0xFFFFFFFF` **不同**。

后一件事定义了这套语法的真正模型：**它是一条从左到右求值的指令序列，不是一个集合表达式。** README 说"classes can be subtracted by prefacing the class with a `-` sign"，读起来像是在描述一个集合，实际是三条指令的缩写。

`-misc` 清两位这一点也在这里落地：`class` 已经是 `LOG_MISC | LOG_MISC_SET = 0x44`，`&= ~0x44` 一次清掉两位。所以 `'all, -misc'` 的结果 `0xFFFFFFBB` 里，第 2 位（MISC）和第 6 位（MISC_SET）都是 0。这就是场景里第二件事的答案：`SET search_path` 在 `'all, -misc'` 下不记；要保留 `SET` 记录得写 `'all, -misc, misc_set'`——先用 `-misc` 清两位，再补回 `misc_set` 那一位，结果 `0xFFFFFFFB`。

顺带解释一个验证细节：累积过程中 `flags` 可能是 `0xFFFFFFFF`（即 -1）。执行 `*flags &= ~class` 时，`~class` 是高位置 1 的负数，按位与之后高位仍是 1，结果还是负数。**整个减法过程在 `int` 上做，不涉及无符号转换**，所以在补码机器上没有意外。

### 第六步：未知 token 让整条赋值失败

九个分支都没命中时走 else：

```c
else
{
    guc_free(flags);
    pfree(rawVal);
    list_free(flagRawList);
    return false;
}
```

三处释放对应三份已分配资源：`guc_malloc` 出来的累加器、`pstrdup` 出来的副本、以及 `SplitIdentifierString` 建好的列表。**注意这里的顺序是先释放再返回，不是靠内存上下文兜底**：累加器分配在 GUCMemoryContext 里，那个上下文活到进程结束，不手动 `guc_free` 就是永久泄漏（每次 `SET` 失败泄漏 4 字节，长连接上可以累积）。而 `rawVal` 与 `flagRawList` 属于当前上下文，理论上能靠事务结束回收，但显式释放让这条路径在任何上下文里都正确。

返回 false 之后，`call_string_check_hook` 看到的就是失败。它做的事是：先看 `GUC_check_errmsg_string` 有没有被设置，没有就用通用格式 `invalid value for parameter "%s": "%s"`，再看 `GUC_check_errdetail_string`，有就加一行 detail。**pgaudit 在未知 token 这条路上两个都没设**，所以客户端拿到的是一句没有任何提示的通用错误：

```
ERROR:  invalid value for parameter "pgaudit.log": "all, -mis"
```

也就是说，用户不会被告知"到底是哪个 token 不认识"。这是这套实现里最不友好的一处（`关键取舍` 里有专门一条）。

### 第七步：语法错与未知 token 的报错长得不一样

两条失败路径的文本差异值得单独记一笔，因为排查时它们是唯一的线索。

**语法错**（连续逗号、未闭合引号、结尾逗号）在切词阶段就返回 false，并且设置了 detail：

```c
GUC_check_errdetail("List syntax is invalid");
```

客户端拿到的是两行：`invalid value for parameter "pgaudit.log": "read,,write"` 加 `DETAIL: List syntax is invalid`。

**未知 token** 在比对阶段返回 false，没有设 detail，客户端只拿到一行通用错误。

两条路都返回 false，都让整条 `SET` 失败，但"有没有 detail"这一个比特区分了"你的格式写错了"和"你的词不认识"。这个区分不是刻意设计的对外接口，是两段代码各自写法的副产品——但它确实是运维能利用的唯一信号：**看到 `List syntax is invalid` 就去查逗号与引号，看不到就去查拼写。**

### 第八步：extra 是 check 与 assign 之间唯一的通道

成功路径的收尾是三个释放加一行赋值：

```c
pfree(rawVal);
list_free(flagRawList);

/* Store the bitmap for assign_pgaudit_log */
*extra = flags;

return true;
```

`*extra = flags` 是整个设计的枢纽。GUC 系统不允许 check 函数直接改变量——它的契约是"check 只校验并算出附带数据，assign 才改变量"。所以编译结果必须通过 `extra` 这个 `void *` 槽交出去。

`call_string_check_hook` 拿到非 NULL 的 `*extra` 之后什么都不做，只是让 `set_config_option` 里的 `newextra` 指向它。接下来的分流在 `set_config_option` 的字符串分支里：

```c
if (changeVal)
{
    /* Save old value to support transaction abort */
    if (!makeDefault)
        push_old_value(record, action);

    if (conf->assign_hook)
        conf->assign_hook(newval, newextra);
    set_string_field(record, conf->variable, newval);
    set_extra_field(record, &record->extra, newextra);
    ...
}
```

三个动作的顺序是：先把旧值（含旧的 `extra`）压进 GUC 栈，再调 assign 钩子，最后把新值与新 `extra` 挂到记录上。**压栈在 assign 之前**这一点决定了事务回滚能还原位图——旧的那个 `int` 此刻已经被栈持有，接下来 assign 把它覆盖掉也不会丢。

### 第九步：assign 只做一件事，整块替换

assign 函数一共三行：

```c
static void
assign_pgaudit_log(const char *newVal, void *extra)
{
    if (extra)
        auditLogBitmap = *(int *) extra;
}
```

两个要点。

**第一，`newVal` 完全没用。** 注释写得很直白："Set pgaudit_log from extra (ignoring newVal, which has already been converted to a bitmap above)"。这就是"编译一次、用很多次"的落点：字符串在这里已经是历史，位图才是结果。如果哪天有人想在 assign 里"顺便"读一下 `newVal` 做点什么，就会引入一条与 check 函数平行的第二套解析逻辑——这正是这个拆分要避免的。

**第二，`if (extra)` 的守卫不是防御性编程。** GUC 系统的注释明确写了"extra may not be set if the assignment is to be suppressed"：`set_config_option` 里 `newextra` 可能一路保持 NULL（check 未被调用、或被 `prohibitValueChange` 那条支路提前 `guc_free` 掉），此时 assign 仍会被调用。正确的行为是**保持当前位图不变**，而不是把它置 0。少了这个守卫，一次被压制的赋值就会把审计静默关掉——而 `auditLogBitmap` 是 0 与"审计在工作"在外部几乎无法区分。

**第三（隐含），是整体赋值而不是按位累加。** `auditLogBitmap = *(int *) extra` 把整个 `int` 换掉。所以：

- 重复 `SET pgaudit.log = 'read'` 不会让位图变成别的值，还是 `0x08`。
- 从 `'all'` 改成 `'read'`，结果是 `0x08` 而不是 `0xFFFFFFFF & 0x08`。**旧 class 不会残留**，因为新位图是从 0 重新编译出来的。
- `SET pgaudit.log = DEFAULT` 走的是 `reset_val`（定义时的 `"none"`）回填路径，`reset_extra` 是初始化时算出来的那个 0，于是位图归 0。

这三点合起来回答了一个常见疑问："改 `pgaudit.log` 需要重启吗？"不需要。位图是进程内的一个 `int`，`SET` 当场替换，下一条语句就用新值。

### 第十步：为什么要拆成两个函数

拆分的直接原因是 GUC 的钩子契约：check 可能被调用多次而不产生副作用（比如 `pg_settings` 的自省、`ALTER SYSTEM` 的校验、配置文件解析时先验值），assign 只在"值真的要生效"时被调一次。把解析放 check、把赋值放 assign，正好对上这个次数差异。

如果合成一个函数会怎样？两种写法都坏：

- **全放 check**：check 里直接改 `auditLogBitmap`，那么一次被拒绝的 `SET`（比如 `SET pgaudit.log = 'read'` 在事务里被后续错误回滚）就没有还原点。GUC 的栈机制只压 `config_generic` 的字段（`val`、`extra`、`source`、`scontext`、`srole`），**不压扩展自己的全局变量**。位图一旦被 check 改掉，回滚时没有任何东西能把它换回来。
- **全放 assign**：assign 拿到的是字符串 `newVal`，它得重新切词、重新比对。一次赋值成功只调一次 assign，看着没问题；但 `push_old_value` 压栈时也会走 assign 路径（用栈里的旧 `extra`），旧 `extra` 是 NULL（因为 check 没算），于是位图被置成 0 或者保持旧值——取决于守卫怎么写，两种都不是"还原到上一个值"。

拆开之后，可变状态只有一份（`auditLogBitmap`），它的每次变迁都对应一次 assign 调用，而每次 assign 调用都对应一个来自 check 的完整位图。**"整体替换"这个性质让还原变得平凡：栈里存的旧 `extra` 就是旧位图的完整快照。**

### 第十一步：初始化路径也走同一对函数

`DefineCustomStringVariable` 不是在定义时就把 `auditLogBitmap` 设成 0 的，它走的是同一套钩子：

`add_guc_variable` → `InitializeOneGUCOption` → `call_string_check_hook(conf, &newval, &extra, PGC_S_DEFAULT, LOG)` → check 用 `boot_val`（`"none"`）算出一个 0 → `conf->assign_hook(newval, extra)` → `auditLogBitmap = 0` → `gconf->extra = gconf->reset_extra = extra`。

三件事由此确定：

1. **`auditLogBitmap` 的静态初值 `LOG_NONE` 与钩子算出来的值一致**，所以"定义之前"与"定义之后"没有可观测差异。这不是巧合，是 `boot_val = "none"` 与 `LOG_NONE = 0` 的刻意对齐。
2. **`reset_extra` 从这一刻起就是"none 的位图"**。之后任何一次 `RESET pgaudit.log` 或 `SET pgaudit.log = DEFAULT` 都会把 `reset_extra` 直接交给 assign，不再重新编译。省一次切词，也保证"默认值"永远与定义时的语义一致，即使将来改了 `check_pgaudit_log`。
3. **`LOG` 级别的检查意味着 boot value 校验失败只会打日志**。如果哪天有人把 `boot_val` 改成拼错的 token，`InitializeOneGUCOption` 会走 `elog(FATAL, "failed to initialize %s ...")` 那条路——`call_*_check_hook` 返回 false 而 elevel 是 LOG 时是"打一条日志然后返回 false"，随后的 FATAL 才是致命的。pgaudit 没踩这个坑，因为 `"none"` 必然合法。

### 第十二步：位图的十来个读者

位图编译完之后被谁读，决定了它必须满足什么性质。逐个看：

**分类决策**（`log_audit_event`）：`if (!granted && !(auditLogBitmap & class)) return;`。这里要求位图对每个 `class` 常量都有正确的位——包括 `LOG_MISC_SET` 这个只在 `SET` 语句上出现的位。

**执行器开关**（`audit_executor_enabled`）：`(auditLogBitmap & LOG_EXECUTOR) != 0`。这里要求 `LOG_EXECUTOR` 的四个位与"需要执行器 hook"的四个 class 严格对应。如果哪天 `LOG_MISC_SET` 也需要执行器（目前不需要，`SET` 走 `ProcessUtility`），这个宏要跟着改。

**`ProcessUtility` 前段的三处**：`auditLogBitmap & LOG_FUNCTION` 决定 DO 块要不要在执行前先记；`auditLogBitmap & LOG_DDL` 决定 `CREATE/ALTER EXTENSION` 要不要先记；`auditLogBitmap & LOG_MISC` 决定 `CLOSE` 要不要立即记。三处都是**单一位**判断，所以 `'all, -misc'` 会精确地关掉第三处而不影响前两处。

**`ProcessUtility` 后段的 `auditLogBitmap != 0`**：位图全零时连 `log_audit_event` 都不调。这是个便宜的短路——位图为 0 意味着没有任何 class 会被记，而对象审计（`granted`）的事件已经在 `log_select_dml` 那条路上记完了，这里不必再试。

**`ExecutorCheckPerms` 的 `auditLogBitmap != 0`**：与 audit role 的有效性做或判断，决定要不要做 DML 审计。

**两个事件触发器**：`pgaudit_ddl_command_end` 用 `if (~auditLogBitmap & LOG_DDL && ~auditLogBitmap & LOG_ROLE) PG_RETURN_NULL();`——DDL 与 ROLE 任一位开着就继续；`pgaudit_sql_drop` 用 `if (~auditLogBitmap & LOG_DDL) PG_RETURN_NULL();`——**只认 DDL，不认 ROLE**。

这个非对称有一个可以直接推出来的后果：`pgaudit.log = 'role'` 时 `sql_drop` 整个空转，被删对象的信息一个都不收集；而 `ddl_command_end` 虽然因为 `LOG_ROLE` 位继续跑，它查的 `pg_event_trigger_ddl_commands()` 却拿不到东西——`utility.c` 里 `T_DropStmt` 那条分支明确写着 `/* no commands stashed for DROP */`，DROP 的对象不进 `commandList`。两件事叠加，`'role'` 配置下 DROP 类语句不会有对象类型与对象名。**位图决定的不只是"记不记"，还决定"补不补得上对象字段"**——这是位图所有读者里唯一一对会改变日志内容完整性的。

顺带把另一件容易被赖到位图头上的事分清：`expected/pgaudit.out` 中段那批 `DDL,DROP TABLE,,,` 的空对象列**不是位图造成的**，而是那段用例跑在 `DROP EXTENSION pgaudit` 之后——事件触发器随扩展一起消失，任何 DDL 都补不出对象信息。同一个 `DROP TABLE` 在扩展装着的区域（如 `DDL,DROP TABLE,TABLE,test.test2,...`）字段是齐的。**同一个现象两种成因：位图关了触发器，或者触发器压根没装。**

还有一条与位图无关但常被一起记错的：`DROP ROLE` 的对象列永远是空的，因为 `EventTriggerSupportsObjectType(OBJECT_ROLE)` 返回 false，`utility.c` 里 `T_DropStmt` 分支直接走 `ExecDropStmt` 快路径，事件触发器根本不会被调。所以 `expected/pgaudit.out` 里每一行 `ROLE,DROP ROLE,,,...` 的双逗号都不是配置问题。

<figure class="wiki-viz" data-viz="log-bitmap-steps" data-kind="step-machine" data-title="'all, -misc' 的六步推进：从零起、置满、清两位、再把 misc_set 补回来"></figure>

### 第十三步：事务回滚时位图怎么回去

`BEGIN; SET pgaudit.log = 'read'; ROLLBACK;` 之后位图回到事务前的值，机制在 `push_old_value` 与 `AtEOXact_GUC` 那一对里。

`push_old_value` 在 assign 之前被调用，它把当前生效值（`val`、`extra`、`source`、`scontext`、`srole`）复制进一个新的 `GucStack` 节点。**`extra` 是连同那个 `int` 一起被复制的**——不是深拷贝，是指针复制，并且 `set_extra_field` / `extra_field_used` 会检查这个指针是否仍被某处引用，只有无人引用时才 `guc_free`。所以旧位图的那 4 字节在事务期间一直活着。

回滚时 `AtEOXact_GUC` 遍历栈，把栈里的值重新应用一遍：

```c
void *newextra = newvalue.extra;

if (*conf->variable != newval ||
    gconf->extra != newextra)
{
    if (conf->assign_hook)
        conf->assign_hook(newval, newextra);
    set_string_field(gconf, conf->variable, newval);
    set_extra_field(gconf, &gconf->extra, newextra);
    changed = true;
}
```

于是 `assign_pgaudit_log` 被以旧 `extra` 调用，`auditLogBitmap` 被整体写回旧值。**还原之所以是一次赋值，全靠"位图是自包含的整数"这个性质**：如果 `auditLogBitmap` 是某种增量状态（比如一个 `List` 或一堆布尔标志的集合），还原就得逐个字段处理。

有一个细节值得核对：回滚后 `SHOW pgaudit.log` 显示的也是旧字符串。原因是 `set_string_field(gconf, conf->variable, newval)` 就在同一个 `if` 块里、紧挨着 `assign_hook` 那一行——两者一起被还原。所以"字符串回退、位图没回退"这种分裂在稳态下不存在。**这条路径的不变量是：位图与字符串总是由同一个 if 块一起改，要么都前进要么都回退。** 真正能打破它的只有配置文件的回填路径——那条路上 `set_config_option_ext` 用的是 `WARNING` 级别，失败了照样往下走，字符串被写进去而 check 从未产出位图（`reset_extra` 那边的 0 生效）。

### 第十步半：`SHOW` 为什么不能当状态检查用

由上面的不变量可以推出一条运维结论：`SHOW pgaudit.log` 回显的是**你写过什么**，不是**现在开出什么**。日常路径上两者等价，所以它能当检查用；唯一不等价的时刻恰好是最需要检查的时刻——配置文件里 token 拼错、启动只打了一条 `WARNING`、审计实际全关。这时 `SHOW pgaudit.log` 会理直气壮地回显那个拼错的串。

要真正看位图，只能靠行为反推：在测试库上跑一句已知 class 的语句，看有没有 `AUDIT:` 行。这也是 `sql/pgaudit.sql` 的做法——它不检查位图，它检查日志行。

### 第十四步：测试侧怎么把位图钉住

三处测试各自钉住一个侧面。

`sql/pgaudit.sql` 里的 `SET pgaudit.log = 'ALL, -MISC, MISC_SET';` 是最直接的一处：它把三个 token 的组合结果与随后的三类语句对上——`SET search_path` 出 `MISC`，`INSERT` 出 `WRITE`，`VACUUM` 不出（VACUUM 是 MISC，被 `-MISC` 关掉）。`expected/pgaudit.out` 里对应的几行就是位图的对外投影。

`sql/pgaudit.sql` 里还有 `SET pgaudit.log = 'all,-misc_set';`（不带空格）一处，验证 `SplitIdentifierString` 对空白的宽容。同一文件里 `SET pgaudit.log = 'Role'`、`'Read, writE'`、`'NONE'`、`'read, WRITE'` 这些大小写混写的用例，验证的是 `pg_strcasecmp` 那条路。

`t/010_check_stack.pl` 里 `$node->append_conf('postgresql.conf', "pgaudit.log = 'all'")` 走的是配置文件路径：值在 `_PG_init` 之前就被解析过（那时变量还不存在，进的是占位变量），等 `DefineCustomStringVariable` 定义真变量时再回填。**这条路径同样经过 `check_pgaudit_log`，同样算出一个位图**，只是失败时打 `WARNING` 而不是报错——a01 页讲过这条回填机制的细节，这里只强调它对位图的后果：配置文件里写错 token，位图会退回 `none` 的 0，而启动照常成功。这是"位图为 0 但看起来配了东西"的第二种成因（第一种是配了 `none`）。

## 一次操作里数据怎么变

拿 `SET pgaudit.log = 'all, -misc, misc_set'` 走完，起点是位图已经被上一次 `SET pgaudit.log = 'read'` 设成 `0x08` 的会话。

| 步 | 动作 | `flagRawList` | `flags`（累加器） | `auditLogBitmap` | 该语句自己记不记 |
|---|---|---|---|---|---|
| 0 | 起点（上一次 SET 的结果） | — | — | `0x08`（READ） | — |
| 1 | `flatten_set_variable_args` 拼出 `all, -misc, misc_set` | — | — | `0x08` | — |
| 2 | `pstrdup` 出副本，`SplitIdentifierString` 切三个 token | `all` `-misc` `misc_set` | — | `0x08` | — |
| 3 | `guc_malloc` + `*flags = 0` | 同上 | `0x00` | `0x08` | — |
| 4 | token `all`：无负号，`\|= LOG_ALL` | 同上 | `0xFFFFFFFF` | `0x08` | — |
| 5 | token `-misc`：有负号，`&= ~(MISC\|MISC_SET)` | 同上 | `0xFFFFFFBB` | `0x08` | — |
| 6 | token `misc_set`：无负号，`\|= LOG_MISC_SET` | 同上 | `0xFFFFFFFB` | `0x08` | — |
| 7 | `*extra = flags`，check 返回 true | 已释放 | `0xFFFFFFFB` | `0x08` | — |
| 8 | `push_old_value` 把旧 `extra`（`0x08`）压栈 | — | — | `0x08` | — |
| 9 | `assign_pgaudit_log` 整体替换 | — | — | **`0xFFFFFFFB`** | — |
| 10 | `ProcessUtility` 后段判 `auditLogBitmap != 0` 为真 | — | — | `0xFFFFFFFB` | **记**（`SET` 落 `MISC` / `MISC_SET` 位） |

第 9 步到第 10 步之间是关键：**这条 `SET pgaudit.log` 语句自己是用新位图判断的**。所以只要新位图里 `MISC_SET` 或 `MISC` 位开着，这条改配置的语句就会被记进审计日志——`expected/pgaudit.out` 里 `SET pgaudit.log = 'ALL, -MISC, MISC_SET'` 紧跟着一行 `AUDIT: SESSION,82,1,MISC,SET,...` 就是这条路径的实证。

反过来，`SET pgaudit.log = 'NONE'` 之后位图是 0，那条 `SET` 自己不记——同一个文件末尾 `SET pgaudit.log = 'NONE';` 后面没有任何 `AUDIT:` 行，也是实证。**"关掉审计"这个动作本身是否留痕，取决于它把位图改成什么**，这是个很容易被忽略的可观测性缺口。

最能说明"用新位图判断自己"的一对证据在同一个文件里紧挨着：`SET pgaudit.log = 'ALL, -MISC, MISC_SET';` 之后紧跟 `NOTICE: AUDIT: SESSION,82,1,MISC,SET,...`（新位图开着 `MISC_SET`，于是这条 `SET` 被记）；而末尾那句 `SET pgaudit.log = 'all,-misc_set';` 之后**什么都没有**（新位图恰好把 `MISC_SET` 清掉，于是这条 `SET` 自己落不进日志）。同一个命令、同样改的是 `MISC_SET` 位，一条留痕一条不留——差别全在赋值之后那一刻的位图值。

第 4 步到第 6 步的中间值也值得看清。执行完第 4 步，累加器是 `0xFFFFFFFF`，此时如果 `SET` 的字符串到 `all` 就结束了，位图就是全开；第 5 步把它压到 `0xFFFFFFBB`——注意低字节是 `0xBB = 1011 1011`，第 2 位与第 6 位是 0，其余七位是 1；第 6 步补回第 6 位，低字节变成 `0xFB = 1111 1011`。所以"清两位再补一位"的净效果是：与 `0xFFFFFFFF` 相比只少了 `LOG_MISC` 那一位（`0x04`）。**这就是 `'all, -misc, misc_set'` 与 `'all'` 在位图上的全部差别**——一个 `0x04`。而这一位恰好只控制 `VACUUM`、`RESET`、`DISCARD` 这些"真·杂项"，`SET` 由第 6 位（`0x40`）控制、已被第三个 token 补回。所以那串看着自相矛盾的写法其实是精确的：**先清掉整个杂项家族，再单独把 `SET` 这一支要回来**——这是在只有九个 token 的前提下，表达"要 `SET` 记录、不要 `VACUUM` 噪音"的唯一方式。

再看一次事务回滚的完整数据流，起点设为事务前位图是 `0x28`（`read, write`）：

| 步 | 动作 | GUC 栈 | `auditLogBitmap` | `SHOW pgaudit.log` |
|---|---|---|---|---|
| 0 | `BEGIN` 之前 | 空 | `0x28` | `read, write` |
| 1 | `SET pgaudit.log = 'read'`：check 算出 `0x08` | 空 | `0x28` | `read, write` |
| 2 | `push_old_value` 压入 `(val=read,write, extra=0x28)` | 一层 | `0x28` | `read, write` |
| 3 | assign 写位图、`set_string_field` 写字符串 | 一层 | **`0x08`** | **`read`** |
| 4 | 事务内执行 `INSERT` | 一层 | `0x08` | `read` |
| 5 | `ROLLBACK`：`AtEOXact_GUC` 弹栈并用旧 `extra` 调 assign | 空 | **`0x28`** | **`read, write`** |

第 4 步是这条路径的实用价值所在：事务内的 `INSERT` 不会被记，因为位图在第 3 步已经变成只开 READ。第 5 步回滚把字符串与位图**一起**还原（同一个 `if` 里两个 set 函数挨着调），所以稳态下不存在"字符串回退了、位图没回退"的状态。真正的不一致窗口只在 `AtEOXact_GUC` 执行到一半时可观测，长度是几条赋值指令。

还有一条不在表里的路径：`RESET pgaudit.log`。它既不走 check 也不重新编译，而是把 `reset_extra`（定义时算出的那个 0）直接交给 assign。所以 `RESET` 的位图结果与 `SET pgaudit.log = 'none'` 相同，但前者一次切词都不做。这个差别在性能上无关紧要，在语义上却有个后果：**如果将来改了 `check_pgaudit_log` 对 `none` 的处理（比如让 `none` 顺带清其它位），`RESET` 不会跟着变**，因为 `reset_extra` 是定义那一刻的快照。这是"编译结果被缓存两次"（一次在 assign，一次在 `reset_extra`）的代价。

### 三个反直觉的落点

**落点一：`-misc` 单独出现是"关掉一切"。** 累加器从 0 起，`0 &= ~0x44` 还是 0。所以 `SET pgaudit.log = '-misc_set'` 的位图是 0，审计全静默。这不是 bug，但它与"减法是在全集上做"的直觉相反。想表达"除了 misc_set 都要"必须写 `'all, -misc_set'`。

**落点二：`none` 不是清零指令。** `'read, none'` 是 `0x08`。`none` 只贡献 0 位，位置无关。所以在列表中间写 `none` 完全无害也无用。

**落点三：`'all, -misc'` 之后 `SET` 也不记了。** 因为 `-misc` 清的是 `LOG_MISC | LOG_MISC_SET` 两位。想留 `SET` 记录必须显式补回 `misc_set`，或者改用 `'all, -misc, misc_set'`。README 那句"Enable session logging for all commands except MISC"在这个细节上是准确的——`SET` 真的不算在内——但"except MISC"读起来像只影响一类杂项，实际影响的是杂项加 SET 两类。

<figure class="wiki-viz" data-viz="log-bitmap-diff" data-kind="state-diff" data-title="三种写法前后 auditLogBitmap 的差异：'-misc' 单独出现、'all, -misc'、'all, -misc, misc_set'"></figure>

## 关键取舍

### 取舍一：把字符串编译成位图，而不是每次判定时解析

代价是**多一份状态、多一处可能不同步的地方**。`auditLog` 字符串与 `auditLogBitmap` 整数在稳态下一致，但它们由 GUC 系统的两条不同路径维护，任何"绕过 assign 直接改位图"的代码都会制造分裂。

换成"每次判定时解析 `auditLog`"会怎样？判定路径上多出切词、九次 `strcasecmp` 与一次 `guc_malloc`（或者一个固定大小的栈上缓冲，但要处理超长列表）。在 `pgaudit.log = 'all'` 的 OLTP 场景下，这是每条语句都要付的成本，而收益只是"少一个变量"。**用一份可能不同步的缓存换掉每条语句的字符串解析，这在审计这种"判定频率远高于配置频率"的场景里没有第二种答案。**

### 取舍二：未知 token 拒绝整条赋值，而不是忽略它

代价是**升级或迁移时的一次硬失败**。从别的审计工具迁过来的人会写 `pgaudit.log = 'dml'`，会写 `'select, insert'`，会写 `'read_write'`——这些全部报错。而错误信息还不告诉你是哪个 token 错了（没有 `GUC_check_errmsg`），用户只能自己二分。

换成"跳过不认识的 token，打一条 WARNING"会怎样？`pgaudit.log = 'raed'` 变成"启动成功、位图为 0、审计全关"。这正是 pgaudit 在 `shared_preload_libraries` 那道门上坚决避免的失败形态（a01 页的取舍一），在这里同样成立：**审计配置的失败必须显眼。** 代价是牺牲了一部分容错性，换来"位图为 0 只可能因为用户真的写了 none"这个强不变量。

### 取舍三：`MISC` 一个 token 置两位，而不是拆成 `MISC` 与 `MISC_SET` 两个独立位

代价是**减法会超量**。`-misc` 关掉的不是一类而是两类，且 `MISC` 与 `MISC_SET` 不是同一层的名字（一个含另一个）。这套非对称语义只能靠文档和读代码传达。

换成"`misc` 只置 `LOG_MISC`"会怎样？`pgaudit.log = 'misc'` 就漏掉 `SET`——而 `SET` 是审计里最有价值的一类（改 `search_path`、改 `role`、改会话参数都在这里）。漏记而不报错，比多记一类严重得多。反过来，让 `misc_set` 也置两位（即两个 token 完全等价）会怎样？那 `-misc_set` 就会连带关掉 `VACUUM`、`DISCARD` 这些真·杂项，用户想只关 `SET` 就没了手段。

**"全家桶包含单项、单项不包含全家桶"是唯一能同时满足"配 misc 不漏 SET"与"能单独关 SET"的形状。** 代价是减法超量，而这个代价可以用"再补回来"抵消：`'all, -misc, misc_set'`。

### 取舍四：`LOG_ALL` 写满三十二位，而不是七个位全 1

代价是 `auditLogBitmap` 在 `int` 上会出现负值（-1），任何"位图必须是非负整数"的假设都会错。日志里如果打印位图，会看到 `-5` 这种数字而不是 `0xFFFFFFFB`。

换成 `0x7F` 会怎样？在现有的所有判定上都等价（`&` 与 `~&` 都只用低七位）。差别只在两处：一是将来加第 8 个 class 时，`ALL` 必须同步改成 `0xFF`，漏改就会出现"`all` 不含新 class"的静默缺口；二是 `~auditLogBitmap` 的高位会变成 1，虽然被 `& LOG_X` 掩掉，但读代码的人得额外确认一次。

**用"一个可能出现负数的 int"换掉"ALL 与位定义必须同步维护"这条耦合，在七个位已经排到第 6 位、还在往上长的场景里是划算的。** 如果位定义已经稳定在七位不再增，`0x7F` 会更干净。

## 边界与常见误解

**误解一：以为 `-misc` 是"在 all 的基础上减掉 misc"。** 不是。累加器从 `*flags = 0` 起，`-misc` 执行的是 `0 &= ~0x44`，结果还是 0。**减法只能在已经置起来的位上生效**，所以"只写负号项"等于"把所有 class 关掉"。正确写法必须显式给出全集：`'all, -misc'`。这个坑在场景里就是第一件事，它是累加器语义的直接后果，不是实现缺陷。

**误解二：以为 `-misc` 只关掉"杂项"，不影响 `SET`。** 不是。`MISC` 这个 token 编译出来是 `LOG_MISC | LOG_MISC_SET` 两位，所以 `-misc` 也清 `LOG_MISC_SET`。验证方式很直接：`SET pgaudit.log = 'all, -misc'` 之后执行一句 `SET search_path TO public`，`expected/pgaudit.out` 对应的用例里这条**没有** `AUDIT:` 行；改写成 `'all, -misc, misc_set'` 之后 `SET` 就回来了。日志上 `SET` 的分类名仍然显示 `MISC`（`className` 与 `class` 是两个变量），所以看日志名会误以为它属于 `MISC` 类。

**误解三：以为 `none` 是个清空指令。** 不是。`none` 的位模式是 0，`|= 0` 与 `&= ~0` 都不改变累加器，所以 `'read, none'` 的结果是 `0x08`，`'none, read'` 也是 `0x08`。想让位图归零只能写单独的 `'none'`（此时累加器初值 0，结果 0），或者 `RESET pgaudit.log`（走 `reset_extra`）。顺带一句：`SET pgaudit.log = ''` 也是 0——`SplitIdentifierString` 把空串当空列表，循环体一次都不执行。

**误解四：以为 `all` 之后再写 `none` 会关掉全部。** 不是。`'all, none'` 是 `0xFFFFFFFF | 0`，还是全开。**这条语法里没有"清零令牌"**，唯一的归零方式是单独的 `none` 或 `RESET`。这一点与某些配置系统里 `all` / `none` 互为开关的直觉相反。

**误解五：以为 `SHOW pgaudit.log` 回显的就是位图。** 不是。`SHOW` 读的是 GUC 的 `val.stringval`，`auditLogBitmap` 是另一个变量。正常路径上两者由同一次赋值一起更新（check 算位图、assign 写入、`set_string_field` 写字符串），所以看起来一致。**唯一能分裂它们的是配置文件回填路径**：坏 token 让 check 返回 false，`set_config_option_ext` 只打 `WARNING` 就继续，位图退回 `reset_extra`（0），字符串却已经存进了那个坏值。于是 `SHOW pgaudit.log` 显示 `raed`、位图 0、审计全关——这是最危险的一种配置错误，因为它与"配了 `none`"在外部表现上完全一样（a01 页把它列在边界里，这里补上位图侧的后果）。

**误解六：以为 `pgaudit.log` 改了要重启。** 不需要。位图是进程内的 `int`，`SET` 当场通过 assign 整体替换，下一条语句立即用新值。`pgaudit.log` 的上下文是 `PGC_SUSET` 而不是 `PGC_POSTMASTER`，所以 `ALTER ROLE ... SET pgaudit.log`、`ALTER DATABASE ... SET pgaudit.log` 都有效，且各自在会话开始时生效一次。需要重启的是 `shared_preload_libraries`，那是另一件事。

**误解七：以为未知 token 会被忽略。** 不会。九个分支全落空就 `return false`，整条 `SET` 被拒，客户端拿到 `invalid value for parameter "pgaudit.log"`。而且**没有任何"哪个 token 错了"的提示**——pgaudit 没设 `GUC_check_errmsg`，只有切词阶段的语法错会带 `DETAIL: List syntax is invalid`。所以排查时的经验法则是：有 detail 查逗号与引号，没 detail 查拼写。另一个相关事实：函数注释里的示例写的是 `"read, write, dml"`，但 `dml` 并不在九个合法 token 里，照抄注释会失败。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `pgaudit.c` | `check_pgaudit_log` | 切词、识别负号、九个 token 映射、累加与减法、写 `*extra` |
| `pgaudit.c` | `assign_pgaudit_log` | 从 `extra` 整体取出位图赋给 `auditLogBitmap`，`extra` 为 NULL 时保持原值 |
| `pgaudit.c` | `auditLogBitmap` | 唯一真值来源，静态初值 `LOG_NONE`，被十来个读者以位与/否定判断消费 |
| `pgaudit.c` | `LOG_MISC_SET` | 第 6 位，`MISC` token 会连带置起的那一位，`-misc` 会连带清掉的那一位 |
| `pgaudit.c` | `LOG_EXECUTOR` | `READ|WRITE|MISC|FUNCTION` 四位掩码，决定三个执行器 hook 是否短路 |
| `pgaudit.c` | `LOG_ALL` | `0xFFFFFFFF`，写满三十二位以便新增 class 时不必同步维护 |
| `sql/pgaudit.sql` | `pgaudit.log` | 各 GUC 组合的回归用例，含大小写混写、有无空格、负号项 |
| `sql/pgaudit.sql` | `MISC_SET` | `'MISC_SET'` 单独开与 `'all, -misc'` 下的对比用例 |
| `sql/pgaudit.sql` | `ALL, -MISC, MISC_SET` | 三段式组合用例，验证"先清两位再补一位"的语义 |
| `expected/pgaudit.out` | `all, -misc, misc_set` | 期望输出里对应的 `AUDIT:` 行，位图的对外投影 |
| `README.md` | `pgaudit.log` | 九个 token 的官方描述与"负号可减法"的说法 |
| `README.md` | `MISC_SET` | 与 `MISC` 并列描述，未说明两者在位图上的包含关系 |
| `t/010_check_stack.pl` | `pgaudit.log` | 配置文件路径的 `'all'`，验证占位变量回填后位图正确 |

## 参考

- [pgAudit 官方仓库](https://github.com/pgaudit/pgaudit)：本文全部符号的出处，`pgaudit.c` 里 `check_pgaudit_log` 与 `assign_pgaudit_log` 是完整实现。
- [PostgreSQL 文档：自定义选项](https://www.postgresql.org/docs/current/custom-options.html)：`check` 与 `assign` 两个钩子的契约、`extra` 槽的生命周期、`GUC_LIST_INPUT` 对多参数 `SET` 的影响，本文的宿主机制都在这里。
- [PostgreSQL 文档：SET](https://www.postgresql.org/docs/current/sql-set.html)：`SET name TO value` 的多值与引号规则，以及 `SET LOCAL` 与事务边界的语义。
- [PostgreSQL 文档：配置参数函数](https://www.postgresql.org/docs/current/functions-admin.html#FUNCTIONS-ADMIN-SET)：`set_config` 与 `current_setting` 的等价关系，位图不会被这些函数绕过（它们同样走 `set_config_option`）。

## 与主核 / AI 的关系

主核的扩展配置目前是"读一个结构体、逐字段校验"，没有"配置值编译成快速判定结构"这一层。对照这一页，四条工程启示：

1. **热路径的判定要与配置的文本形式解耦。** pgaudit 把"人能读的配置"与"机器要用的判定"分成两个变量，中间隔一次编译。给 agent 写策略引擎时同理：策略文本（YAML、NL 描述）应当编译成位图、枚举或谓词树，而不是在每次工具调用时重新解析文本。判定的成本应当只与"判定结构的复杂度"相关，与"配置文本的长度"无关。

2. **"整体替换"比"增量修改"更容易还原。** 位图之所以能在事务回滚时一次赋值就回去，是因为它是自包含的完整快照。任何配置状态如果设计成"改一个字段"的增量模型，还原就必须知道改之前是什么，于是要么多存一份历史、要么在错误路径上丢状态。**设计可回滚的配置时，优先让每次变更产出一个完整的新值。**

3. **失败信息里的"有没有 detail"就是可诊断性预算。** pgaudit 在语法错上给 detail、在未知 token 上不给，代价是后者不可自助排查。这不是疏忽而是取舍的边界没画准：既然已经决定"未知 token 必须硬失败"，就应当同时给出"哪个 token 不认识"——`GUC_check_errmsg` 一行代码的成本，换掉用户二分排查的十次尝试。**给 agent 写校验时，凡是"拒绝"的分支都该回答"拒绝的是哪一段"。**

4. **语义上的非对称必须有名字。** `MISC` 含 `MISC_SET`，而 `MISC_SET` 不含 `MISC`；这个关系在代码里靠一行 `|` 表达，在 README 里靠两行并列描述，读者几乎必然会误判一次。如果当初把它们叫成 `MISC` 与 `MISC_ONLY_SET`，或者在 `pgaudit.log` 的 `long_desc` 里写清"`misc` 包含 `misc_set`"，这个坑就不存在。**当一个标识符的语义不是它的字面意思时，名字或描述必须承担这个差异。**
