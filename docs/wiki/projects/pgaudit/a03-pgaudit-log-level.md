---
project: pgaudit
feature: pgaudit-log-level
title: pgaudit.log_level 的校验与 assign：十个名字、一个枚举、三条出口
page_type: feature
schema_version: 2
refs:
  - path: pgaudit.c
    symbols: [check_pgaudit_log_level, assign_pgaudit_log_level, auditLogLevel, auditLogLevelString, LOG_SERVER_ONLY, GUC_LIST_INPUT]
  - path: sql/pgaudit.sql
    symbols: [pgaudit.log_level, pgaudit.log_client]
  - path: expected/pgaudit.out
    symbols: [AUDIT, WARNING]
  - path: README.md
    symbols: [pgaudit.log_level, pgaudit.log_client]
---

# pgaudit.log_level 的校验与 assign：十个名字、一个枚举、三条出口

## 先讲个场景

你被派去给审计做回归测试。测试脚本跑在 `pg_regress` 里，断言方式是"看到某一行输出"——可 pgaudit 默认把 `AUDIT:` 行写进服务端日志，客户端什么都拿不到。你翻 README，找到两行：

```
set pgaudit.log_client = on;
set pgaudit.log_level = notice;
```

跑起来，`NOTICE:  AUDIT: SESSION,3,1,MISC,SET,...` 果然出现在 psql 输出里。测试通了，你把这两行当成"测试专用配方"记下，然后遇到四件解释不通的事。

第一件：你把这套配方原样搬到预发环境去排查一个漏记问题。客户端确实开始回显审计行了，可你同时发现**服务端日志里那批审计行消失了**。你并没有关 `pgaudit.log`，位图也确认是全开——审计在客户端看得见，在 `pg_log` 里却一个字都没有。

第二件：你想"多打点细节"，把 level 调成 `debug`。这一调不是变啰嗦，是**彻底安静**：客户端和服务端同时什么都没有。你以为自己写错了参数名，`SHOW pgaudit.log_level` 却老老实实回显 `debug`。

第三件：你按 `client_min_messages` 的习惯写 `set pgaudit.log_level = 'error'`（那个 GUC 明明接受 `error`），得到一句 `invalid value for parameter "pgaudit.log_level": "error"`。而 README 说的是"按严重级别表来，但 `ERROR`、`FATAL`、`PANIC` 不允许"，你一时分不清是自己记错了表，还是这张表本身就不够用。

第四件：你想一次设两个候选值，写了 `set pgaudit.log_level = notice, warning`。语法层居然没报"只能给一个参数"，而是把两个词拼起来整串拒绝——报错文本里的值赫然是 `notice, warning`。

四件事指向同一件事：**`pgaudit.log_level` 不是一个"等级过滤器"，它是一个把审计行的 `ereport` 换个名字的开关**。名字只有十个合法；认名字的是一段手写 `if/else if`；真正决定这行去哪儿的是 `pgaudit.log_client` 加上 PostgreSQL 自己的 `client_min_messages` / `log_min_messages` 两个阈值，而这三个东西的组合有一个反直觉的空白格。这一页讲的就是这十个名字与那三条出口。

## 一句话职责

`check_pgaudit_log_level` 把十个合法的小写名字逐个映射成 `elog.h` 里的严重级别整数，把结果装进 `guc_malloc` 出来的一块 `int`，通过 `extra` 交给 GUC 系统；`assign_pgaudit_log_level` 只做一件事——趁 `extra` 非空，把这个 `int` 整体赋给 `auditLogLevel`。**编译目标是枚举而不是位图，所以没有累加、没有减法、没有顺序语义**。

## 机制是什么

### 它解决什么

三个具体问题。

第一个：**让回归测试能在客户端看见审计行。** `pg_regress` 比对的是 psql 的标准输出，而 pgaudit 的 `AUDIT:` 行走的是 `ereport`。默认级别 `LOG` 只进服务端日志、不进客户端，于是测试根本拿不到证据。把级别抬到 `NOTICE`（并打开 `log_client`）之后，同一行 `ereport` 就出现在客户端输出里，测试脚本可以逐字比对 CSV 字段。这不是"多打日志"，是**换一个能被观测到的通道**。

第二个：**不新开一条日志通道。** 审计行如果自己写文件、自己开 socket，就得重新处理编码、时间戳、`log_line_prefix`、日志轮转、采集器格式——每一样都是运维必须重配一遍的东西。pgaudit 选择复用 `ereport`：等级一变，这行就自动跟着 PostgreSQL 既有的分发逻辑走，前缀、目标文件、syslog、Windows 事件日志全都白拿。代价是把"去哪儿"的决定权交给了宿主的两条阈值 GUC。

第三个：**拼错必须当场失败。** 审计系统最坏的失败形态是"配错了但看起来在工作"。如果未知 level 被静默忽略、退回默认 `log`，那么测试会显示"audit log 一切正常"，而实际输出的行在另一个通道里。所以 `check_pgaudit_log_level` 在十个分支全落空时 `return false`，让整条 `SET` 被拒。

### 它不解决什么

四条边界。

- **不决定"记不记"。** 那是 `pgaudit.log` 的位图（`auditLogBitmap`）的职责。level 只作用在"已经决定要记、`auditStr` 已经拼好"的那一刻。位图把一条语句筛掉之后，`log_audit_event` 根本走不到 `ereport`，这一页的所有机制都不参与。
- **不保证审计行落盘。** 服务端是否记录由 `log_min_messages` 决定，客户端是否可见由 `client_min_messages` 决定，两个都是宿主 GUC，pgaudit 只负责把 `elevel` 递上去。所以"`pgaudit.log_level = notice` 但服务端日志里没有审计行"不是 bug，是 `18 < 19`。
- **不接受 `error` / `fatal` / `panic`。** 这一条不只是"文档没写"，而是设计上的硬边界：`ERROR` 及以上会中断语句甚至终止后端，一条审计记录绝不能有这种副作用。也不接受 `log_server_only`——它虽然存在于 `elog.h`，但不在任何用户可配的枚举清单里。
- **不做值规范化以外的任何推理。** 它不看第二个参数 `source`，不校验 level 与 `log_client` 是否配套，也不管当前 `client_min_messages` 是多少。你完全可以把 level 设成一个在两端都不可见的取值，它照样接受。

### 三条出口

`auditLogLevel` 在整个文件里只有一个读者，就是 `log_audit_event` 收尾那一次 `ereport`：

```c
ereport(auditLogClient ? auditLogLevel : LOG_SERVER_ONLY,
        (errmsg("AUDIT: %s," INT64_FORMAT "," INT64_FORMAT ",%s,%s",
                ...
```

这一个三元表达式决定了两件事：**级别**（用配置值还是常量 `LOG_SERVER_ONLY`）与 **目标端**（由级别在宿主的两条阈值下展开）。把 `elog.c` 的两个判定函数叠上来，就得到这张表（按默认 `client_min_messages = notice`、`log_min_messages = warning`）：

| `pgaudit.log_level` | 枚举值 | `log_client = on` 且到客户端 | 进服务端日志 | 备注 |
|---|---|---|---|---|
| `debug`（=`debug2`） | 13 | 否 | 否 | 两端都不可见，审计静默消失 |
| `info` | 17 | 是（`INFO` 无视 `client_min_messages`） | 否 | 唯一能绕过客户端阈值的档 |
| `notice` | 18 | 是 | 否 | 18 小于 19，服务端日志没有 |
| `warning` | 19 | 是 | 是 | 唯一在默认配置下两端都出现的档 |
| `log`（默认） | 15 | 否 | 是 | 15 低于 `INFO`，靠 `is_log_level_output` 的特例才进服务端 |
| 任意档，`log_client = off` | 16（`LOG_SERVER_ONLY`） | 永不 | 是 | 配置值压根不被读 |

两处需要单独解释。

**第一处：`LOG` 的数值低于 `INFO`，语义却"更重"。** `elog.h` 里 `DEBUG5..DEBUG1` 是 10 到 14，`LOG` 是 15，`LOG_SERVER_ONLY` 16，`INFO` 17，`NOTICE` 18，`WARNING` 19，`ERROR` 21。也就是说 `LOG` 排在一串 `DEBUG` 和 `INFO` 之间，"等级越高数值越大"这条直觉在 `LOG` 这里断掉。`elog.c` 的 `is_log_level_output` 专门为它开了一个分支：`LOG` 与 `LOG_SERVER_ONLY` 既不算"低于 `WARNING`"，也不算"高于 `ERROR`"，而是单独按"`log_min_messages` 是不是 `LOG`、或者是不是不高于 `ERROR`"来判。**所以拿数值比大小去推断"这条审计会不会进日志"必然踩空**，必须照抄这段特例。

<figure class="wiki-viz" data-viz="log-level-dest-matrix" data-kind="matrix-grid" data-title="log_client 与十个 level 在两端的可见性：notice 只到客户端、log 只到服务端、debug 两端都不收"></figure>

**第二处：`LOG_SERVER_ONLY` 与 `LOG` 的差别只在客户端那一侧，而且只在一种情况下显形。** 服务端判定里两者完全等价（同一个分支），差别在 `should_output_to_client`：那里的判据是 `elevel >= client_min_messages`，而 `LOG` 与 `NOTICE`/`WARNING` 一样参与数值比较——只要把 `client_min_messages` 压到 `debug5`（10），`LOG`（15）就满足 `15 >= 10`，审计行会**泄漏给客户端**。`LOG_SERVER_ONLY` 被 `elevel != LOG_SERVER_ONLY` 这一个条件无条件排除，无论阈值多低都不外泄。**pgaudit 在 `log_client = off` 时用 `LOG_SERVER_ONLY` 而不是 `LOG`，换的就是这条硬保证**：审计的目标端不会被另一个会话级 GUC 意外改写。

### 上下游是谁

- **上游**：`SET pgaudit.log_level = 'notice'` 经 `flatten_set_variable_args` 拼成字符串，进 `set_config_option`，在 `parse_and_validate_value` 里调 `call_string_check_hook`，后者重置四个 `GUC_check_*` 钩子变量（errcode 值与 errmsg/errdetail/errhint 三个串）后调 `check_pgaudit_log_level`。
- **下游**：`auditLogLevel` 的唯一读者是 `log_audit_event` 的 `ereport`。没有第二个消费者，也没有任何代码把它反查回字符串。
- **邻居**：`pgaudit.log` 用同一对 check/assign 形状，但它编译的是位图（累加、减法、`GUC_LIST_INPUT` 真正生效）；`pgaudit.log_level` 编译的是一个标量枚举，**它虽然也带了 `GUC_LIST_INPUT`，却完全没有列表语义**（后面「边界与常见误解」里单列这条）。

## 数据结构长什么样

### 两个变量，一个从不被读

```c
static char *auditLogLevelString = NULL;
static int auditLogLevel = LOG;
```

`auditLogLevelString` 只出现两次：声明，以及作为 `DefineCustomStringVariable` 的 `valueAddr`（`&auditLogLevelString`）。**pgaudit 自己的代码一次都不读它。** 它存在的唯一理由是 GUC 变量必须是 `char *`，而 `SHOW pgaudit.log_level`、`pg_settings.setting`、配置文件回写都需要一个文本表示。真值只有 `auditLogLevel` 这一个 `int`。

静态初值写的是 `LOG`（15），与 `boot_val = "log"` 对齐。这不是巧合：`DefineCustomStringVariable` 会在定义时用 boot value 跑一遍同一对钩子，`assign` 把 `auditLogLevel` 再设成 15。**"定义之前"与"定义之后"没有可观测差异**，所以把初值写成 `LOG` 是安全的冗余。

### 十个名字到十个整数

比对是一串 `if / else if`，顺序是 `debug`、`debug5`、`debug4`、`debug3`、`debug2`、`debug1`、`info`、`notice`、`warning`、`log`：

```c
if (pg_strcasecmp(*newVal, "debug") == 0)
    *logLevel = DEBUG2;
else if (pg_strcasecmp(*newVal, "debug5") == 0)
    *logLevel = DEBUG5;
...
else if (pg_strcasecmp(*newVal, "log") == 0)
    *logLevel = LOG;
```

三点值得记。

**`debug` 是 `debug2` 的别名，而且排在十个分支的最前面。** 这不是顺序事故（十个字符串互不相同，顺序不影响结果），但它也没照抄宿主的排法：`client_message_level_options` 里 `{"debug", DEBUG2, ...}` 排在 `debug1` 之后、`log` 之前，而 pgaudit 把 `debug` 提到第一位、把 `debug5` 到 `debug1` 依次排在后面。两者唯一的共同点是"`debug` 与 `debug2` 落同一个整数"。宿主那张表每条还带一个 `hidden` 布尔（`debug` 与 `info` 是 `true`，用来在 `pg_settings.enumvals` 里隐藏该别名），pgaudit 的自建表没有这个元数据，**别名关系只存在于两个分支写了同一个常量这一件事上**。

**`pg_strcasecmp` 而非 `strcmp`。** level 是普通字符串 GUC，不做切词、不做就地小写，所以 `'NOTICE'`、`'Notice'` 都得过。`expected/pgaudit.out` 里 `SET pgaudit.log_level = 'warning'` 与 `'notice'` 全是小写，但大小写不敏感是代码保证的性质，不是用例的性质。

**不在表里的名字。** `error`（21）、`fatal`（22）、`panic`（24）在 `elog.h` 里有定义、在宿主 `server_message_level_options` 里也有，但这里一个分支都没有。`log_server_only`（16）同样没有分支——它本来就不在宿主的任何用户可见枚举清单里，只出现在 `elog.h` 与内部调用点。所以 README 那句"合法级别见 Message Severity Levels，但 `ERROR`/`FATAL`/`PANIC` 不允许"与代码基本对得上：那张严重级别表里正好是 `debug5` 到 `debug1`、`info`、`notice`、`warning`、`log`，减去三个禁止项就是九个。**唯一的差集是 `debug`**——它是 `debug2` 的别名，在宿主的严重级别表里不单列，而代码里确实接受。按代码为准，合法集合是十个。

### `extra` 里放的是一块四字节的 `int`

```c
int *logLevel;

/* Allocate memory to store the log level */
if (!(logLevel = (int *)guc_malloc(FATAL, sizeof(int))))
    return false;
```

三个要点。

**先分配、后判断。** 分配发生在任何字符串比对之前，所以一条注定失败的 `SET` 也会先拿到 4 字节，再在失败分支里 `guc_free` 还掉。这与"先校验再分配"的直觉相反，但符合 GUC 钩子的形状：`extra` 是唯一出口，能写进去的只有堆上指针，所以必须先有指针。

**`guc_malloc` 而不是 `palloc`。** 这块 `int` 要活到 GUC 记录里，成为 `config_generic.extra`，之后由 `guc_free` 释放（`extra_field_used` / `set_extra_field` 那一套）。用当前上下文的 `palloc` 分配、交给一个活得更久的记录持有，就是悬空指针。`FATAL` 这个级别也与 GUC 系统一致——注释写明"OOM 按指定级别报，只有低于 `ERROR` 才会返回"。所以那行 `if (!(...)) return false` 实际上永远不会命中，它是形状上的对称，不是可达路径。

**失败路径要还。** 十个分支都没命中时：

```c
else
{
    guc_free(logLevel);
    return false;
}
```

这条 `guc_free` 是必须的：`GUCMemoryContext` 活到进程结束，不还就是每次失败 `SET` 泄漏 4 字节，长连接上可以累积。`pgaudit.log` 的 check 函数要还三份资源（累加器、`pstrdup` 副本、切词列表），这里只有一份——**单值枚举的校验比列表解析少了两次分配和两次释放**，这也是它读起来短得多的原因。

### 与位图共享 `extra` 这个通道

两个 GUC 的 check/assign 签名一模一样：`bool check(char **newVal, void **extra, GucSource source)` 与 `void assign(const char *newVal, void *extra)`。同一个 `void *` 槽，`pgaudit.log` 往里塞的是"七位位图编译结果"，`pgaudit.log_level` 往里塞的是"一个枚举值"。**`void *` 在这里既是类型擦除也是契约**：GUC 系统不知道也不关心里面是什么，只负责在赋值时把 check 吐出的指针原样递给 assign；两个 check 函数各自把 `char **` 写成了具体类型，`pgaudit.log` 用 `int *` 装位图，`pgaudit.log_level` 用 `int *` 装枚举——**两个 `int` 语义完全不同，靠上下文而不是靠类型区分**。

<figure class="wiki-viz" data-viz="log-level-check-branches" data-kind="flow-chart" data-title="十个名字的分支与失败出口：debug 走 DEBUG2、debug5..debug1 各走一档、失败时先 guc_free 再返回 false"></figure>

## 怎么实现的

### 第一步：一条 SET 走到 check 函数之前

`SET pgaudit.log_level = 'notice'` 在语法层是 `var_value: opt_boolean_or_string`，值是字符串常量节点。`flatten_set_variable_args` 把它拼成 `notice`，进 `set_config_option`，再进 `parse_and_validate_value`：先 `guc_strdup` 一份，再 `call_string_check_hook`。

关键在于变量定义里那两个标志：

```c
DefineCustomStringVariable(
    "pgaudit.log_level",
    ...,
    &auditLogLevelString,
    "log",
    PGC_SUSET,
    GUC_LIST_INPUT | GUC_NOT_IN_SAMPLE,
    check_pgaudit_log_level,
    assign_pgaudit_log_level,
    NULL);
```

**`GUC_LIST_INPUT` 在这里是个遗留物，而且有可观测后果。** 这个标志的语义是"本变量接受逗号分隔的多值"，`flatten_set_variable_args` 见到它就不再执行"非列表变量只许一个参数"的检查：

```c
if (flags & GUC_LIST_INPUT)
{
    /* NULL represents an empty list. */
    if (list_length(args) == 1) { ... return pstrdup(""); }
}
else
{
    /* Complain if list input and non-list variable. */
    if (list_length(args) != 1)
        ereport(ERROR, ... errmsg("SET %s takes only one argument", name));
}
```

于是两条路分开了：

- 带 `GUC_LIST_INPUT` 的 `pgaudit.log_level`：`SET pgaudit.log_level = notice, warning` 通过语法与扁平化，得到字符串 `notice, warning`，然后在 check 里整串匹配失败，客户端拿到 `invalid value for parameter "pgaudit.log_level": "notice, warning"`。
- 如果去掉这个标志：同一条 `SET` 在更早的地方就被挡下，报的是 `SET pgaudit.log_level takes only one argument`。

**两种报错的时机、文本、甚至报错函数都不同**，而用户看到的差别只在"值里有没有逗号"。这是把 `pgaudit.log` 的定义整段抄过来时最容易连带抄错的一位。

`GUC_LIST_INPUT` 还有第二个后果：`SET pgaudit.log_level = NULL` 不再走 `NULL is an invalid value for ...` 那条，而是被当成空列表、拼成空串，再在 check 里匹配失败，报 `invalid value for parameter "pgaudit.log_level": ""`。空串同样不是十个合法名字之一，所以结论仍是拒绝，只是错误文本变了一个形状。

`GUC_NOT_IN_SAMPLE` 则是个无害的标志：它让 `pg_settings` 在 `postgresql.conf.sample` 里不展示这一项。审计与测试相关的 GUC 普遍带它。

### 第二步：分配先于校验

进入 check 函数后的前三行是分配，第四行才开始比对。这个顺序让失败路径必须显式还内存（前面已述），也让成功路径的形状变得非常整齐：**只有一处写 `*extra`，只有一处 `return true`**。

对照 `pgaudit.log` 的 check：那里有 `pstrdup`、`SplitIdentifierString`、`guc_malloc` 三次分配，失败点分散在切词失败、未知 token 两处，每处都要还不同的东西。`pgaudit.log_level` 只有一次分配、一个失败点，所以整个函数不到五十行。**单值枚举的校验成本与"名字的个数"成正比（十次 `pg_strcasecmp`），与"值的长度"无关**；位图校验的成本与"token 个数"成正比，还要额外付出字符串拷贝。两者都不在热路径上（配置频率远低于语句频率），所以这个差别只在读代码时感觉得到。

### 第三步：十个分支的落点

逐个看三个特殊的分支。

**`debug` 与 `debug2` 落到同一个整数。** 13。所以 `pg_settings` 会把两个不同的输入显示成两个不同的字符串（GUC 存的是你写的那串），而 `auditLogLevel` 里只有一个 13。**这是"字符串与真值可以多对一"的最小例子**：位图那边是"多个 token 映射到同一位组合"，这里是"两个名字映射到同一个枚举"。

**`debug5` 到 `debug1` 是五个独立整数**，10 到 14，彼此之间没有别名关系。`debug` 落 13 就是 `debug2` 那一档。所以 `debug5`（10）比 `debug` 更细（细节最多），`debug1`（14）比 `debug` 更粗——写 `debug` 的人通常以为是"最详细"，实际是五档里从细数第二档。**数值大 = 细节少，这是 `DEBUG5..DEBUG1` 与直觉相反的又一处**，与 `LOG`（15）夹在 `DEBUG1` 和 `INFO`（17）之间是两件独立的事。

**`log` 是默认值，也是唯一一个数值落在 `DEBUG1` 与 `INFO` 之间的档。** 这个位置是宿主的历史包袱（`LOG` 早于 `LOG_SERVER_ONLY` 与 `INFO` 的定义顺序），pgaudit 只是原样引用。前面那张出口表里 `log` 那一行的奇怪行为——"不进客户端、但进服务端"——完全来自这个数值位置加上 `is_log_level_output` 的特例，与 pgaudit 的代码无关。

### 第四步：失败时没有任何提示

十个分支全落空，`guc_free` 之后 `return false`。`call_string_check_hook` 看到失败后做的事是：先看 `GUC_check_errmsg_string` 有没有被设置，没有就用通用格式 `invalid value for parameter "%s": "%s"`；再看 `GUC_check_errdetail_string`，有就加一行 detail。

**pgaudit 在这条路上两个都没设。** 客户端拿到的是一句没有任何提示的通用错误：

```
ERROR:  invalid value for parameter "pgaudit.log_level": "warning,"
```

也就是说，用户不会被告知"到底哪个名字不认识"。更麻烦的是，因为带了 `GUC_LIST_INPUT`，一个拼错的逗号列表会以**整串**出现在错误值里，用户得自己把它拆开逐个试。这是这套实现里最不友好的一处，`关键取舍` 里有专门一条。

对比 `pgaudit.log`：它至少有一条 `GUC_check_errdetail("List syntax is invalid")`，在切词阶段失败时能给出方向。`pgaudit.log_level` 连这条都没有——它不做切词，也就没有"格式错"这一类失败，只有"名字不认识"这一类。**所以看错误文本就能分辨这两个 GUC 的失败**：带 `DETAIL:` 的是 `pgaudit.log` 的格式问题，不带 detail 的单行错误才可能是 level 拼错。

### 第五步：`*extra = logLevel` 是唯一的交接

成功路径的收尾只有两行：

```c
/* Return the log level enum */
*extra = logLevel;

return true;
```

注释写得很直白：把枚举交出去，assign 就不用再查一遍。这句话定义了整对函数的成本模型：**字符串解析恰好发生一次，发生在 check 里；assign 拿到的是已经算好的结果。** 如果 assign 也去比对字符串，那么每次赋值就有两套平行解析逻辑，任何一次改动都可能只改了一边。

`call_string_check_hook` 拿到非空的 `*extra` 之后什么都不做，只让 `set_config_option` 里的 `newextra` 指向它。接下来的分流在 `set_config_option` 的字符串分支里：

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

顺序是：**先压栈、再调 assign、最后挂新值与新 `extra`**。压栈在 assign 之前这一点，决定了事务回滚能还原 `auditLogLevel`——旧的那个 `int` 此刻已经被栈持有，assign 把它覆盖掉也不会丢。

### 第六步：assign 的三行与一个守卫

```c
static void
assign_pgaudit_log_level(const char *newVal, void *extra)
{
    if (extra)
        auditLogLevel = *(int *) extra;
}
```

两个要点。

**`newVal` 完全没用。** 注释写的是"ignoring newVal, which has already been converted to an enum above"。这就是"编译一次、用很多次"的落点：字符串在这里已经是历史，枚举才是结果。如果哪天有人在 assign 里"顺便"读一下 `newVal` 做点判断，就会引入一条与 check 平行的第二套解析逻辑。

**`if (extra)` 的守卫不是防御性编程。** GUC 系统的注释明确写了 `extra may not be set if the assignment is to be suppressed`：`set_config_option` 里的 `newextra` 可能一路保持 `NULL`（check 未被调用，或被 `prohibitValueChange` 那条支路提前 `guc_free` 掉），此时 assign 仍会被调用。正确行为是**保持当前级别不变**，而不是把它置成某个默认值。少了这个守卫，一次被压制的赋值就会把审计级别静默改掉——而 `auditLogLevel` 的取值在外观上完全无法区分"正常"与"被改写"。

与位图那边一样，这是**整体赋值而不是增量修改**：`auditLogLevel = *(int *) extra` 一次换掉整个 `int`。重复 `SET` 同一个值不产生变化，从 `notice` 改成 `warning` 不会残留 18，`RESET` 走 `reset_extra`（定义时算出的 15）直接赋值、不再解析。

### 第七步：唯一的读者与它决定的两件事

`auditLogLevel` 在整份源码里只有一个读者。`log_audit_event` 把 `auditStr` 拼完之后，落日志的动作是一个三元表达式：

```c
ereport(auditLogClient ? auditLogLevel : LOG_SERVER_ONLY, ...)
```

三个后果。

**第一，`log_client = off` 时 `auditLogLevel` 根本不参与。** 你可以把 level 设成任何合法值，行为完全不变——都走 `LOG_SERVER_ONLY`。这解释了场景里的第一件事：配方里 `log_level` 之所以"从没生效过"，是因为真正起作用的是 `log_client`；也解释了为什么 `log_level` 在 README 里被标注为"只在 `log_client` 打开时启用"。

**第二，级别同时改变"名字"和"目标端"。** `NOTICE` 与 `WARNING` 在客户端都能看见，但只有 `WARNING` 能被默认的 `log_min_messages` 收进服务端日志。`NOTICE` 与 `INFO` 都不行。所以"把 level 调高"听起来单调，实际是**把审计行从服务端挪到客户端**——两个目标端此消彼长。

**第三，`info` 是唯一能绕过客户端阈值的档。** `should_output_to_client` 的判据是 `return (elevel >= client_min_messages || elevel == INFO);`——`INFO` 单列一个或条件。所以哪怕把 `client_min_messages` 提到 `error`，`info` 级别的审计行照样发给客户端。反过来，`debug`（13）在 `client_min_messages = notice`（18）下不满足 `13 >= 18`，客户端一个字节都收不到。

### 第八步：为什么 `LOG_SERVER_ONLY` 而不能用 `LOG`

`LOG` 与 `LOG_SERVER_ONLY` 在服务端判定里等价（`is_log_level_output` 把它们并成同一个分支），所以"进不进 `pg_log`"两者一样。差别只在客户端判定：

```c
if (whereToSendOutput == DestRemote && elevel != LOG_SERVER_ONLY)
{
    if (ClientAuthInProgress)
        return (elevel >= ERROR);
    else
        return (elevel >= client_min_messages || elevel == INFO);
}
return false;
```

`LOG_SERVER_ONLY` 被显式排除在整块逻辑之外，无论 `client_min_messages` 多低都不可能发给客户端。而 `LOG`（15）参与数值比较：把 `client_min_messages` 设成 `debug5`（10），`15 >= 10` 成立，`LOG` 级别的消息就会发给客户端。

**这就是 `log_client = off` 时用常量而不是默认值的原因。** 如果写成 `auditLogClient ? auditLogLevel : LOG`，那么任何把 `client_min_messages` 调到 `debug5` 的会话都会看到审计行——包括那些本来"绝不应该看到自己在被审计"的普通会话。用 `LOG_SERVER_ONLY` 换掉的正是这条泄漏面：**目标端不再是一个可被会话级 GUC 改写的性质，而是一个硬编码的常量。**

<figure class="wiki-viz" data-viz="log-level-extra-handoff" data-kind="state-diff" data-title="check 与 assign 之间的一次交接：extra 从 NULL 到 int*15 再到 int*18，newVal 在 assign 里被忽略"></figure>

### 第九步：初始化与 RESET 走同一对函数

`DefineCustomStringVariable` 不是在定义时把 `auditLogLevel` 设成 15 的，它走的是同一套钩子：`add_guc_variable` → `InitializeOneGUCOption` → `call_string_check_hook(conf, &newval, &extra, PGC_S_DEFAULT, LOG)` → check 用 `boot_val`（`"log"`）算出 15 → `conf->assign_hook(newval, extra)` → `auditLogLevel = 15` → `gconf->extra = gconf->reset_extra = extra`。

三件事由此确定。

1. **`reset_extra` 从这一刻起就是"log 的枚举值"**。之后任何 `RESET pgaudit.log_level` 或 `SET pgaudit.log_level = DEFAULT` 都会把 `reset_extra` 直接交给 assign，不再比对字符串。省十次 `pg_strcasecmp`，也保证"默认值"永远与定义时的语义一致。
2. **`LOG` 级别的检查意味着 boot value 校验失败只会打日志**。`InitializeOneGUCOption` 用 `LOG` 作为 elevel 调 `call_*_check_hook`，返回 false 时只是打一条日志，随后才走 `elog(FATAL, "failed to initialize %s ...")`。pgaudit 没踩这个坑，因为 `"log"` 必然合法。
3. **配置文件回填路径同样经过 check，但失败只报 `WARNING`**。`define_custom_variable` 里对占位变量的重放用的是 `set_config_option_ext(..., WARNING, false)`，注释明说"不想对坏值抛 `ERROR`，因为那会把正在加载的模块搞坏"。所以 `postgresql.conf` 里写 `pgaudit.log_level = noticee` 的后果是：启动成功、打一条 `WARNING`、`auditLogLevel` 停在 15（`log`），而 `SHOW pgaudit.log_level` 回显那个拼错的串。

### 第十步：测试侧怎么把这一页钉住

`sql/pgaudit.sql` 开头三行是整页的入口：

```
SET pgaudit.log = 'all';
SET pgaudit.log_client = ON;
SET pgaudit.log_level = 'notice';
```

紧接着的 `CREATE TABLE` 在 `expected/pgaudit.out` 里对应一行 `NOTICE:  AUDIT: SESSION,4,1,DDL,CREATE TABLE,TABLE,public.tmp,...`。这一行同时钉住三件事：位图全开（记）、`log_client` 开（走配置级别）、level 是 `notice`（前缀是 `NOTICE:`）。

**更有意思的是那句 `SET pgaudit.log_level = 'notice'` 自己也被记了一行**：

```
SET pgaudit.log_level = 'notice';
NOTICE:  AUDIT: SESSION,3,1,MISC,SET,,,SET pgaudit.log_level = 'notice',<not logged>
```

`SET` 的审计记录发生在 `standard_ProcessUtility` **之后**（后段），而赋值发生在它**期间**。所以这条 `SET` 自己就是用**新的**级别打出来的：改级别的那条语句，自己先按新级别现身。这是"level 立即生效"最直接的实证，也顺带说明"改 level 不需要重连"。

`expected/pgaudit.out` 中段还有一处反向证据。`SET pgaudit.log = 'all,-misc_set';` 之后 `SET pgaudit.log_level = 'warning';` 这一行**自己没有任何审计行**——因为新的位图关掉了 `MISC_SET`。同一批语句里，改 level 的留不留痕取决于 `pgaudit.log` 的位图，而留痕时用什么名字取决于 level。**两个 GUC 各管一半，谁也替不了谁。**

同一段里还有三行 `WARNING:  AUDIT: SESSION,3,1,DDL,CREATE EXTENSION,...`，对应 `SET pgaudit.log_level = 'warning';` 之后的 `CREATE EXTENSION pg_stat_statements`。`sql/pgaudit.sql` 在那段写了注释说"这里必须用 warning，因为创建扩展的代码会重置更高的 level 比如 notice"。代码里能确证的相关事实有两条：一是 `CREATE/ALTER EXTENSION` 的审计行是在**执行之前**记的（`ProcessUtility` 前段），理由写在注释里——"否则任何告警都会排在审计行前面，而错误会让它整个丢失"；二是宿主在执行扩展脚本期间确实会把 `client_min_messages` 与 `log_min_messages` 抬到至少 `WARNING`（`extension.c` 里 `execute_extension_script` 打头那几行 `set_config_option("client_min_messages", "warning", ...)`），但那段代码在 `standard_ProcessUtility` 内部，**按 pgaudit 的调用顺序，前段的审计行早就打完了**。而同一个文件后面 `SET pgaudit.log_level = 'notice';` 之后的 `CREATE EXTENSION postgres_fdw` 又确实以 `NOTICE:` 出现。两处用例、同样的调用路径、不同的前缀，注释给的因果链解释不了这个差别。**这一处我按"注释与代码对不上、真实原因未确证"记录，不把推测写成结论**——写页面的价值在于指出这是一处待查的空白，而不是替它编一个自洽的故事。

### 第十一步：与 `pgaudit.log` 的位图校验逐点对照

把两个 check 函数并排放，差异集中在六处：

| 维度 | `pgaudit.log` | `pgaudit.log_level` |
|---|---|---|
| 编译目标 | 七位位图 `int` | 严重级别枚举 `int` |
| 切词 | `SplitIdentifierString` 按逗号切 | 不切，整串比对 |
| 大小写 | 切词时已就地转小写，仍用 `pg_strcasecmp` | 无切词，直接用 `pg_strcasecmp` |
| 多个名字 | 累加 `\|=`、减法 `&= ~`，顺序敏感 | 不可能，只有单值（`GUC_LIST_INPUT` 只是让多值通过语法层） |
| 分配次数 | 三次（副本、列表、累加器），失败点两处 | 一次（枚举），失败点一处 |
| 失败提示 | 切词失败有 `DETAIL`，未知 token 没有 | 一律没有 |

**最容易被忽略的一行是"分配次数"。** 它解释了为什么 `pgaudit.log_level` 的 check 读起来像个小函数：没有中间产物要清理，就没有清理顺序的陷阱。而 `pgaudit.log` 的失败分支要按"累加器、副本、列表"的顺序还三份东西，顺序错了就是泄漏或重复释放。

## 一次操作里数据怎么变

拿 `SET pgaudit.log_level = 'notice'` 走完，起点是会话刚从默认值继承的 `auditLogLevel = 15`（`LOG`），且 `pgaudit.log_client = on`、`pgaudit.log = 'all'`。

| 步 | 动作 | `newVal` | `extra` | `auditLogLevel` | `SHOW pgaudit.log_level` |
|---|---|---|---|---|---|
| 0 | 起点（默认值） | — | `int *`（15，`reset_extra`） | `15` | `log` |
| 1 | `flatten_set_variable_args` 拼出 `notice` | `notice` | 15 | `15` | `log` |
| 2 | `guc_strdup` 一份，进 `parse_and_validate_value` | `notice` | 15 | `15` | `log` |
| 3 | `set_config_option` 的 `newextra` 初值为 `NULL`，连同 `&newextra` 一路传下去 | `notice` | `NULL` | `15` | `log` |
| 4 | `guc_malloc` 出一块 `int`，尚未赋值 | `notice` | `int *`（未初始化） | `15` | `log` |
| 5 | 命中 `pg_strcasecmp("notice", "notice")`，写 `NOTICE` | `notice` | `int *`（18） | `15` | `log` |
| 6 | `*extra = logLevel`，check 返回 true | `notice` | `int *`（18） | `15` | `log` |
| 7 | `push_old_value` 把旧 `(val=log, extra=15)` 压栈 | `notice` | 18 | `15` | `log` |
| 8 | `assign_pgaudit_log_level` 整体替换 | `notice` | 18 | **`18`** | `log` |
| 9 | `set_string_field` 写字符串、`set_extra_field` 挂新 `extra` | `notice` | 18 | `18` | **`notice`** |
| 10 | `ProcessUtility` 后段记这条 `SET`，`ereport` 用 18 | — | 18 | `18` | `notice` |
| 11 | 客户端收到 `NOTICE:  AUDIT: SESSION,...,MISC,SET,...` | — | 18 | `18` | `notice` |

第 7 步与第 8 步之间的顺序是关键：**压栈在 assign 之前**，所以事务里的一次改级别是可回滚的——栈里存的旧 `extra` 就是旧枚举值的完整快照，回滚时 `AtEOXact_GUC` 用它再调一次 `assign`，`auditLogLevel` 整体写回 15。

第 10 步是这一页最容易讲错的地方：**这条 `SET` 自己的审计行用的是第 8 步之后的值**。原因是 `SET` 的赋值发生在 `standard_ProcessUtility` 内部，而审计记录在它之后的后段。所以"把 level 从 `log` 改成 `notice`"这条语句，自己就是以 `NOTICE:` 前缀出现的——`expected/pgaudit.out` 开头第 10 行就是它。反过来说，如果这条 `SET` 改的是 `pgaudit.log` 位图、而新位图把 `MISC_SET` 关掉了，那么同一条语句就不再留痕，此时级别根本不参与判定。**两个 GUC 的作用时机一个在前一个在后：位图在"要不要记"这一层，级别在"记到哪儿"这一层。**

第 11 步之后还有一个不在表里的动作：客户端收到这一行之后，`auditLogLevel` 就停在 18 不动了，直到下一次赋值。它没有"每条语句重新解析一次字符串"的路径，也没有"级别用完就复位"的逻辑。**稳态下这个变量是一个常量，只在 `SET`、`RESET` 与事务回滚这三条路上变化。**

再看三条路径的对照（同一个起点，只改 level 与 `log_client`）：

| 写法 | `extra` 里的值 | 客户端可见的前缀 | 服务端日志里的前缀 |
|---|---|---|---|
| `log_client = off`，level 任意 | 分别算出 15..19，但没人读 | 无 | `LOG:`（`LOG_SERVER_ONLY` 的显示名） |
| `log_client = on`，level `notice` | 18 | `NOTICE:` | 无（`18 < 19`） |
| `log_client = on`，level `warning` | 19 | `WARNING:` | `WARNING:` |
| `log_client = on`，level `debug` | 13 | 无（`13 < 18`） | 无（`13 < 19`） |

第二行与第三行的差别只有一行代码的距离，却是"排查时看得见"与"长期留存里有"的分水岭。**回归测试要的是第二行（客户端可见），生产审计要的是第三行或第一行（服务端留存）。** 把测试配方照抄到生产，得到的是"客户端看得见、日志里没留"——既泄露了"哪些语句被审计"，又没留下证据。

倒数第二行的 `debug` 那一格需要单独强调：它不是"打得更细"，而是**两端都不收**。此时 `errstart` 会直接判定这条消息不值得输出，`ereport` 变成空操作，`auditStr` 白拼一遍。审计从"有"变成"没有"，而 `SHOW pgaudit.log_level` 还会理直气壮地回显 `debug`。

## 关键取舍

### 取舍一：用"字符串 GUC + 手写 check"而不是内建的枚举 GUC

`DefineCustomEnumVariable` 允许一次性传一张 `{名字, 值}` 表，宿主会做值规范化、允许值提示、`SHOW` 回显规范形式，甚至连 `pg_settings.enumvals` 都会自动填好。从代码形状看，pgaudit 没有用它，而是选了字符串 GUC 加一段手写 `if/else if`。

放弃的是**免费的错误提示与自省能力**。手写版本里，`pg_settings.enumvals` 对 `pgaudit.log_level` 是空的，用户想查"合法值有哪些"只能读 README；报错时也只有通用格式，没有"允许值是 A/B/C"的提示。

换来的是**与 `pgaudit.log` 完全一致的形状**。两个 GUC 都是 `PGC_SUSET` + `GUC_LIST_INPUT` + `GUC_NOT_IN_SAMPLE` + check/assign，读一个就懂另一个；`extra` 里都是一个 `int`，assign 都是一行整体赋值。在一个只有两千多行的扩展里，**一致性比自省能力更值钱**：少一种定义方式，就少一处需要单独理解的钩子契约。

顺带说，`GUC_LIST_INPUT` 在这个选择里是个纯粹的负担——它是从 `pgaudit.log` 抄过来的，给 level 带来了"多值能通过语法层再被整串拒绝"的怪行为，以及 `NULL` 变成空串的第二条错误路径。**如果重写，第一件事应当是把这一位去掉。**

### 取舍二：复用 `ereport` 而不是自建审计通道

代价是**审计行的目的地不完全由 pgaudit 决定**。`log_min_messages`、`client_min_messages`、`log_destination`、`logging_collector` 全都能改变结果，而 pgaudit 一个都不校验、不警告。场景里第一、第二件事都是这个代价的账单：level 与两条宿主阈值任意组合，就有一批"配置成功但不产生任何可见输出"的格子。

换成"审计行直写独立文件"会怎样？审计与业务日志彻底解耦，`log_min_messages` 调错不会影响审计落盘，`log_statement = none` 也不会让审计跟着静默。可代价是一整套基础设施要重做：文件轮转、编码、权限、采集器对接、崩溃时的半行处理，还要解释"为什么审计日志和 PostgreSQL 日志的时间戳格式不一样"。

**用"目的地受宿主 GUC 影响"换掉"一整套日志基础设施"，在一个扩展里没有第二种答案。** 但这个取舍必须被写进文档——README 只说了"`log_level` 只在 `log_client` 打开时生效"，没说"`notice` 不会进服务端日志"。**缺的这半句，就是运维把预发环境配成"客户端可见、日志无痕"的原因。**

### 取舍三：允许客户端可见（`log_client` + `log_level` 这个组合本身）

代价是**被审计者能看见审计**。`log_client = on` 时，一条被记的语句会在执行它的会话里回显 `AUDIT:` 行，内容包括语句文本与参数（若 `log_parameter` 打开）。这既是回归测试能工作的原因，也是"审计痕迹暴露给操作者"的原因——照抄测试配方到生产，等于告诉每个用户"你这条语句被记了，用的是哪个 class"。

换来的是**可测试性**。没有这条通道，`pg_regress` 只能去解析服务端日志文件，而那需要控制 `logging_collector`、`log_destination`、文件路径与轮转，测试与部署环境强耦合。README 把这条取舍写得很直白："这个设置用于回归测试，也可能对终端用户做测试有用；不建议在生产环境使用，因为它可能把哪些语句正在被记录泄露给用户。"

**"测试专用开关"必须在代码里显式命名为测试专用，而不是靠文档提醒。** `pgaudit.log_level` 的描述里那句 "not intended to be used in a production environment" 就是这次取舍的书面记录——但它只是一句 `long_desc`，`SET` 的时候没有任何警告。这是一个可以改进的点：既然已经知道这个组合在生产上有害，为什么不在 `log_client` 从 `off` 变 `on` 时打一条 `WARNING`？

### 取舍四：不接受 `error` 及以上

代价是**少了一半的表达能力**。`log_min_messages` 支持 `error`、`fatal`、`panic`，`client_min_messages` 支持 `error`；`pgaudit.log_level` 到 `warning` 就停。想在 `log_min_messages = error` 的部署里让审计进去，做不到——只能调宿主的阈值。

换来的是**审计永远不改变控制流**。`ereport(ERROR, ...)` 会中断语句、回滚事务；`FATAL` 会终止后端；`PANIC` 会拉倒整个实例。一条审计记录的职责是"在旁边记一笔"，它绝不能成为业务失败的原因。把这三个级别从合法集合里拿掉，等于用类型系统表达了一条不变量：**审计失败不能导致业务失败。**

同一个理由也解释了为什么没有 `log_server_only`：让用户能写 `log_server_only` 就等于让用户能手工模拟 `log_client = off` 的行为，而这个行为已经由 `log_client` 表达了——两个开关表达同一件事，就会出现"两个都设了但方向相反"这种无法解释的状态。

## 边界与常见误解

**误解一：以为 `pgaudit.log_level` 决定"记不记"。** 不是。它只作用在"已经决定要记、`auditStr` 已经拼好"之后的 `ereport` 上。一条被 `pgaudit.log` 位图筛掉的语句，`log_audit_event` 根本走不到 `ereport`，level 设成什么都不影响。反过来，位图全开时把 level 设成 `debug` 也一样"不记"——但那是"记了却没人收"，与"没记"在日志上看起来一样、在 `errstart` 里不一样。

**误解二：以为设了 `log_level` 就能在客户端看见审计行。** 不是。`ereport` 的三元表达式是 `auditLogClient ? auditLogLevel : LOG_SERVER_ONLY`——`log_client = off` 时 `auditLogLevel` **一次都不被读**。README 那句"`pgaudit.log_level` 只在 `pgaudit.log_client` 为 `on` 时启用"是准确的，但很多人只抄了前半句就以为"设了 level 就生效"。

**误解三：以为 `log_level = 'notice'` 的审计行仍会进服务端日志。** 不是。默认 `log_min_messages = warning`（19），`NOTICE` 是 18，`18 >= 19` 不成立，服务端日志什么都没有。唯一在默认配置下两端都出现的是 `warning`。**这是"预发环境配了 level 却查不到审计"最常见的原因**，而 README 对此完全没提。反过来，`log`（默认值）只进服务端、不进客户端，也是同一个数值比较的结果。

**误解四：以为 `log_level = 'debug'` 只是"更啰嗦"。** 不是。`debug` 等价 `debug2`（13），在默认的 `client_min_messages = notice`（18）与 `log_min_messages = warning`（19）之下两端都不满足阈值，`errstart` 直接判定这条消息不值得输出。**审计从"有"变成"没有"**，而 `SHOW pgaudit.log_level` 会回显 `debug`，`SHOW pgaudit.log` 还是全开。想用它调试，必须同时把 `log_min_messages` 或 `client_min_messages` 降到 `debug2` 以下——两件事都做才有效。

**误解五：以为 README 说的"按严重级别表、去掉 ERROR/FATAL/PANIC"就是全部规则。** 差一个。按代码，合法集合是 `debug`、`debug5`、`debug4`、`debug3`、`debug2`、`debug1`、`info`、`notice`、`warning`、`log` 这十个；严重级别表里 `debug` 不单列（它是 `debug2` 的别名），但代码确实接受它。所以照表写 `debug` 会"意外地成功"，而写 `log_server_only`（表里也没有，`elog.h` 里却有）会失败。另外容易混的是宿主的两个**枚举清单**：`client_min_messages` 接受 `error` 但**不接受** `fatal`/`panic`，`log_min_messages` 三个都接受——`pgaudit.log_level` 一个都不接受。按 `client_min_messages` 的习惯写 `'error'` 就会撞上 `invalid value`。

**误解六：以为 `SET pgaudit.log_level = notice, warning` 会取第一个或最后一个。** 不是。`pgaudit.log_level` 定义了 `GUC_LIST_INPUT`，所以 `flatten_set_variable_args` 不执行"只许一个参数"的检查，两个值被拼成 `notice, warning`（分隔符是逗号加空格）整串交给 check，十个分支全落空，整条 `SET` 被拒。若没有这个标志，报的会是 `SET pgaudit.log_level takes only one argument`。**两种报错文本指向同一个死路，但排查方向完全不同**：看到 `invalid value` 且值里带逗号，说明是"多值被拼起来整串拒绝"，不是"逗号是分隔符、应该分成两个"。

**误解七：以为改了 `log_level` 要重连或重启。** 不需要。级别是进程内的一个 `int`，`SET` 当场通过 assign 整体替换。而且**改它的那条 `SET` 自己就按新级别打**——赋值发生在 `standard_ProcessUtility` 期间，审计记录在后段，`expected/pgaudit.out` 开头那行 `NOTICE:  AUDIT: ...,MISC,SET,...` 紧跟着 `SET pgaudit.log_level = 'notice'` 就是实证。`pgaudit.log_level` 的上下文是 `PGC_SUSET`，所以 `ALTER ROLE ... SET pgaudit.log_level`、`ALTER DATABASE ... SET` 都有效。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `pgaudit.c` | `check_pgaudit_log_level` | 分配一块 `int`、十个 `pg_strcasecmp` 分支、写 `*extra`；失败时 `guc_free` 后返回 false |
| `pgaudit.c` | `assign_pgaudit_log_level` | 从 `extra` 整体取出枚举赋给 `auditLogLevel`，`extra` 为 NULL 时保持原值 |
| `pgaudit.c` | `auditLogLevel` | 唯一真值来源，静态初值 `LOG`，全文件只有一个读者 |
| `pgaudit.c` | `auditLogLevelString` | GUC 系统的文本容器，pgaudit 自身从不读取 |
| `pgaudit.c` | `LOG_SERVER_ONLY` | `log_client = off` 时使用的常量级别，客户端侧被无条件排除 |
| `pgaudit.c` | `GUC_LIST_INPUT` | 让多值通过语法层、再被 check 整串拒绝的那一位；对单值枚举是遗留负担 |
| `sql/pgaudit.sql` | `pgaudit.log_level` | 各 level 组合的回归用例，含 `notice` / `warning` 两种前缀的对照 |
| `sql/pgaudit.sql` | `pgaudit.log_client` | 与 level 成对设置，`RESET` 顺序用来证明"关掉客户端回显"的行为 |
| `expected/pgaudit.out` | `AUDIT` | 期望输出里 `NOTICE:` / `WARNING:` 两种前缀的审计行 |
| `expected/pgaudit.out` | `WARNING` | 创建扩展那段的级别，与注释里的因果说明放在一起看 |
| `README.md` | `pgaudit.log_level` | 严重级别表加三个禁止项的描述、`log_client` 联动说明、生产不建议用的警告 |
| `README.md` | `pgaudit.log_client` | "只在 `log_client` 打开时启用"这条唯一的官方联动说明 |

## 参考

- [pgAudit 官方仓库](https://github.com/pgaudit/pgaudit)：`pgaudit.c` 里 `check_pgaudit_log_level` 与 `assign_pgaudit_log_level` 是本文全部符号的出处，README 的 `pgaudit.log_level` 一节是本文纠正的那段描述。
- [PostgreSQL 文档：日志严重级别](https://www.postgresql.org/docs/current/runtime-config-logging.html#RUNTIME-CONFIG-SEVERITY-LEVELS)：`DEBUG5..PANIC` 的完整清单与 `LOG` / `LOG_SERVER_ONLY` 的特殊位置，本文出口表的两列阈值判定都从这里来。
- [PostgreSQL 文档：client_min_messages](https://www.postgresql.org/docs/current/runtime-config-client.html#GUC-CLIENT-MIN-MESSAGES)：客户端阈值与本页"`notice` 只到客户端"的直接依据，注意它的合法值集合与 `log_min_messages` 不同。
- [PostgreSQL 文档：自定义选项](https://www.postgresql.org/docs/current/custom-options.html)：`check` 与 `assign` 两个钩子的契约、`extra` 槽的生命周期、"赋值可能被压制时 `extra` 为 NULL"这条守卫的依据。
- [PostgreSQL 文档：错误消息报告](https://www.postgresql.org/docs/current/error-message-reporting.html)：`elog.c` 里 `should_output_to_server` / `should_output_to_client` 的语义说明，本文对 `INFO` 特例与 `LOG_SERVER_ONLY` 排除条件的解释以此为准。

## 与主核 / AI 的关系

主核的配置目前是"读一个结构体、逐字段校验"，没有"配置值编译成快速判定结构"这一层，也基本没有"同一条消息按配置换通道"的设计。对照这一页，四条工程启示：

1. **"记不记"与"看得见吗"必须分成两个开关。** pgaudit 把前者交给位图、后者交给 `log_client` + `log_level`，代价是两者组合出一批"配置成功但什么都看不见"的格子。给 agent 写可观测性配置时同理：采样率、级别、目标端应当各自独立，并且**在启动时用一张组合表校验**，把"这个组合不会产生任何输出"这类问题在配置阶段就报出来，而不是等运维去日志里找一条不存在的记录。

2. **单值枚举与位图是两种不同的编译目标，不要用同一套解析代码。** `pgaudit.log_level` 用十次 `strcasecmp`、零切词、一次分配；`pgaudit.log` 用切词、累加、减法、三次分配。把两者强行合并成"通用列表解析器"会让单值路径凭空获得列表语义（`GUC_LIST_INPUT` 的被抄过去就是活证据）。**配置解析器要按"值的形状"分派，而不是按"都叫配置"合并。**

3. **日志级别不是亮度旋钮，它是路由。** 直觉上"级别越高越啰嗦"，实际是"级别把消息挪到另一个目标端"：`notice` 去客户端、`log` 去服务端、`warning` 两边都去、`debug` 两边都不去。这个反直觉来自 `LOG` 在 `elog.h` 里的数值位置（15，夹在 `DEBUG1` 与 `INFO` 之间）加上一段专门的特例判定。**任何"级别"配置都该附一张"哪个目标端会收到"的表**，否则用户会按数值大小去推断，而推断必然错。

4. **拒绝的分支要回答"拒绝的是哪一段"。** `pgaudit.log_level` 在未知名字上只给通用错误，配合 `GUC_LIST_INPUT` 还会把整串多值塞进错误值里，用户只能自己二分。同一份代码里 `pgaudit.log` 至少在切词失败时给了 `DETAIL: List syntax is invalid`。**既然已经决定"拼错必须硬失败"，那一行 `GUC_check_errmsg("unrecognized log level: %s")` 的成本几乎为零，换掉的是用户十次试探。** 给 agent 写校验时，凡是 `return false` 的地方都该问一句：拒绝的原因有没有被说出来。
