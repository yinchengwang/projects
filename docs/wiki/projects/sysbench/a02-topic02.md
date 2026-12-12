---
project: sysbench
feature: topic02
title: 两阶段命令行解析：先全局后测试专属
page_type: feature
schema_version: 2
refs:
  - path: src/sysbench.c
    symbols: [parse_general_arguments, parse_test_arguments, parse_option, general_args, sb_print_test_options]
  - path: src/sb_options.c
    symbols: [sb_register_arg_set, set_option, sb_find_option, find_option, opt_name_cmp, add_option, read_config, sb_get_value_int]
  - path: src/sb_options.h
    symbols: [sb_arg_t, option_t, SB_OPT, SB_OPT_END, sb_arg_type_t]
  - path: src/sb_lua.c
    symbols: [sb_lua_set_test_args, read_cmdline_options, do_export_options]
  - path: src/lua/internal/sysbench.cmdline.lua
    symbols: [read_cmdline_options]
  - path: src/db_driver.c
    symbols: [db_register, db_parse_arguments, db_args]
---

# 两阶段命令行解析：先全局后测试专属

## 先讲个场景

你敲下这一行：

```
sysbench --threads=4 oltp_read_write --tables=8 --mysql-host=db1 run
```

四个选项、两个位置参数、三种归属。`--threads` 是主程序的通用项，`--tables` 是 oltp 脚本自己声明的项，`--mysql-host` 属于数据库驱动，`oltp_read_write` 是被测对象，`run` 是要执行的动作。它们交错排布，程序一个都没认错，也没要求你把全局项写在前面、测试项写在后面。

三件事会让人卡住。

**第一件：全局项写在测试名后面照样生效。** 上面那行里 `--tables` 在测试名之后，可它是测试项；换成 `--events=1` 放在测试名之后，它就变成全局项并且仍然生效。这说明第一遍扫描根本没有"扫到测试名就停下"这回事——它是走完整条 argv 的。

**第二件：第一遍认的并不是 `general_args[]` 这张表。** 你在 `sysbench.c` 里数得出 `general_args` 只有十六条，`--mysql-host` 不在里面，可它在第一遍就被吃掉了。真正被查的是一张运行期的全局链表 `options`，而这张表在解析开始之前已经被四个模块塞过东西：日志、数据库、随机数、加上通用项自己。

**第三件：一个谁都不认识的 `--foo` 在第一遍不报错。** 它被原样留在 argv 里，等第二遍（测试项解析）才被拒绝，报 `invalid option: --foo`。更怪的是，如果你的命令行里只有 `--unknown` 而没有测试名，这个错误永远不会出现——程序会安静地去读标准输入。

这一页讲的就是这两遍扫描怎样用"把认领过的位置写成 NULL"这一招完成交接：为什么必须先全局后测试，NULL 为什么刚好够用，第一遍凭什么敢对陌生选项不做声，以及那条 `else if (!parse_option(...))` 里藏着的双否。

## 一句话职责

`parse_general_arguments` 走完整条 argv，把两个位置参数（测试名、命令名）抄进 `sb_globals`，并把每一个"此刻已注册进全局选项链表"的 `--name[=value]` 认领下来、就地写成 NULL；`parse_test_arguments` 在测试对象确定之后注册它的 `args` 表，再走一遍同一条 argv，把剩下那些以 `--` 开头的项逐个交给同一个 `parse_option`，认不出就报错退出。两遍之间唯一的交接物就是 argv 里的 NULL。

## 机制是什么

### 它解决什么

一个真实的循环依赖。测试专属选项表在哪，取决于测试是谁；测试是谁，取决于 argv 里第一个不以 `--` 开头的词；而那个词和选项挤在同一条 argv 里，位置任意。想一趟扫描同时干完这两件事，就得在扫描过程中不断"这个还没法判断，先记着"——那等于把状态机写进循环。分成两趟，每趟的目标都单纯：

- **第一趟只需要判断"这个 `--x` 我现在认不认识"**，不需要知道它属不属于测试。认识就吃，不认识就留着，反正后面还有人接手。
- **第二趟开始时，测试对象已经是一个 `sb_test_t *`**，它的 `args` 数组可以直接注册进同一张全局表，于是"认不认识"这件事有了新的答案集合。

关键设计是两趟共用同一个 `parse_option` 和一个全局选项链表。没有两套解析器、没有两次字符串切分逻辑的复制、也没有"通用项解析器"和"测试项解析器"的类型分野——差别只在调用时机，以及谁在调用前把默认值注册进去。

### 它不解决什么

**不解决顺序。** 两趟都不做"全局项必须在测试名前"的约束。`--threads=4` 写在 `run` 后面一样生效，因为第一趟根本不看位置。代价是：你没法用位置表达"这个 `--x` 是给测试的"，只能靠名字。

**不解决重名。** 全局表和测试表共用一条链表，`add_option` 按名字去重。若某测试声明了一个与通用项同名的选项，第二趟的 `sb_register_arg_set` 会找到同一个节点、清空它的值、按测试的默认值和类型重填。没有警告，没有命名空间。

**不做值的语法校验。** 除了布尔类型（`on/true/1/off/false/0` 的词法判断写在 `set_option` 里），整数、尺寸、浮点、字符串都只是 `strdup` 一份存起来。`--threads=abc` 能顺利通过两趟解析，要到 `init()` 里 `sb_get_value_int("threads")` 才炸，而且炸的方式是 `exit(EXIT_FAILURE)`。

**不支持任何简写。** 没有 `-t`，没有前缀匹配，没有 `--` 作为选项终止符。判据是 `strncmp(argv[i], "--", 2)`：以两个连字符开头就是选项，否则就是位置参数。单独一个 `--` 会被当成名字为空的选项，两趟都认不出。

### 上下游是谁

- **上游**：`main` 在解析之前先调 `sb_options_init()` 建空链表，再调 `log_register()`、`register_tests()` 把四批默认选项注册进去。所以第一趟开始时表里已经有东西，这是"第一趟认的不止 general_args"的成因。
- **下游**：`init()` 用 `sb_get_value_int/size/string/flag/list` 把字符串翻成值；`sb_print_options` 遍历 `sb_arg_t` 数组打印帮助；`do_export_options` 遍历运行期链表，把每个 `option_t` 翻成 `sysbench.opt` 表项供 Lua 脚本读取。
- **邻居**：`sb_lua.c` 在 `sb_load_lua` 里把脚本声明的 `sysbench.cmdline.options` 翻译成一个 `sb_arg_t` 数组，塞进 `sbtest.args`——于是 Lua 脚本和内置测试在第二趟看来完全同形。

<figure class="wiki-viz" data-viz="a02-argv-two-pass" data-kind="step-machine" data-title="argv 的六步推进：原始数组、全局项被置 NULL、位置参数落位、测试项注册后再置 NULL"></figure>

## 数据结构长什么样

### sb_arg_t：写在源码里的静态声明

选项声明用 `SB_OPT(name, desc, value, type)` 宏，展开成一个指定初始化器，四个字段加一个校验函数指针：

| 字段 | 类型 | x86-64 偏移 | 宽度 | 谁写它 |
|---|---|---|---|---|
| `name` | `const char *` | 0 | 8 | 宏第一个参数 |
| `desc` | `const char *` | 8 | 8 | 宏第二个参数 |
| `value` | `const char *` | 16 | 8 | 宏第三个参数（默认值的字符串形式） |
| `type` | `sb_arg_type_t` | 24 | 4 | 宏第四个参数 |
| `validate` | `sb_opt_validate_t *` | 32 | 8 | 通常为零；Lua 脚本可给 |

结构体 40 字节，`type` 后补 4 字节对齐。它在整个运行期是**只读**的：`sb_register_arg_set` 只读不写，把每一条的四个字段复制进运行期链表。所以一张 `sb_arg_t` 数组可以被反复注册，也可以被 Lua 侧 `sb_lua_set_test_args` 深拷贝一份而不影响原表。

注意 `value` 的类型是 `const char *` 而不是 `int`——默认值从声明那一刻起就是字符串，`"64K"`、`"1.5"`、`"on"` 都不需要额外解释，转换推迟到读取时。

### option_t：运行期那条链表上的节点

| 字段 | 类型 | 偏移 | 宽度 | 作用 |
|---|---|---|---|---|
| `name` | `char *` | 0 | 8 | 堆上的名字，注册时已把 `-` 改写成 `_` |
| `type` | `sb_arg_type_t` | 8 | 4 | 由最后一次注册它的那张表决定 |
| `values` | `sb_list_t` | 16 | 16 | 值链表的哨兵（头节点与普通节点同型） |
| `ignore` | `char` | 32 | 1 | 只被 `write_config` 用，防同一选项写两遍 |
| `validate` | `sb_opt_validate_t *` | 40 | 8 | 从注册它的数组里抄来 |
| `listitem` | `sb_list_item_t` | 48 | 16 | 挂进全局 `options` 链表 |

64 字节。`values` 是**哨兵**而不是指针：空值就是自环，所以"有没有给值"不需要额外的计数字段，`SB_LIST_IS_EMPTY` 一判即知。这也是 `sb_get_value_flag` 的全部实现——布尔项有值即真，无值即假。

`type` 放在名字后面、`values` 前面，看起来随意，但它决定了 `set_option` 的分支走向，而 `set_option` 是唯一会给 `values` 添加节点的地方。

### value_t：一个值一个节点

| 字段 | 类型 | 偏移 | 宽度 |
|---|---|---|---|
| `data` | `char *` | 0 | 8 |
| `ignore` | `char` | 8 | 1 |
| `listitem` | `sb_list_item_t` | 16 | 16 |

32 字节。字符串本体由 `strdup` 分配，`data` 指向它。为什么一个选项要允许**多个**值？因为 `--report-checkpoints=10,20,30` 这种 LIST 类型会被 `strtok` 按逗号切成一串 `value_t`；同理 `--mysql-host=a,b` 是多个主机。`sb_get_value_int` 用的是 `SB_LIST_ONCE`——只看第一个值；`sb_get_value_double` 用 `SB_LIST_FOR_EACH`——取最后一个；这种不一致是历史堆积，但对当前用法没有影响。

### 哨兵 SB_OPT_END 与注册循环

`SB_OPT_END` 展开成 `{ .type = SB_ARG_TYPE_NULL }`——只有类型字段，名字是零。注册循环的终止条件因此是 `set[i].name != NULL`，整个数组不需要长度参数：

```c
for (i = 0; set[i].name != NULL; i++)
{
  option_t * const opt = set_option(set[i].name, set[i].value, set[i].type);
  if (opt == NULL)
    return 1;
  opt->validate = set->validate;
}
```

这行的最后一句值得盯住：它抄的是 `set->validate`，也就是**数组第 0 个元素**的校验指针，不是 `set[i].validate`。于是"每个选项自带一个校验器"这件事在 C 侧是不成立的——同一次注册里，所有选项共享首元素那一个校验函数。Lua 脚本用 `def[4]` 声明的逐项校验器，除了排序后排在第一个的那个，其余都不会生效。

<figure class="wiki-viz" data-viz="a02-arg-table" data-kind="array-segments" data-title="SB_OPT 数组的连续布局与 SB_OPT_END 哨兵：靠 name==NULL 收尾，不存长度"></figure>

### argv 的两份拷贝

`main` 的第一件事不是解析，而是复制：

```c
sb_globals.argc = argc;
sb_globals.argv = malloc(argc * sizeof(char *));
memcpy(sb_globals.argv, argv, argc * sizeof(char *));
```

这是**指针数组的浅拷贝**：两份数组元素指向同一批字符串，但 `argv[i] = NULL` 这种改写只落在其中一份上。而两趟解析拿到的都是 `main` 的原始 `argv`，`sb_globals.argv` 那份从不被改写。

后果很有意思：C 侧看到的是被逐段掏空的 argv，Lua 侧通过 `sysbench.cmdline.argv` 看到的却是完整原件。cram 测试里那条用例正是证据——用 `--opt1 --opt2=val` 启动后脚本打印出来的 argv 仍然包含这两个已被吃掉的选项。这不是 bug，"给脚本看原始命令行"和"给自己看剩余待处理项"本来就是两个需求。

## 怎么实现的

### 第一步：注册发生在解析之前，而且分四批

`main` 的开头五步定下了顺序，一步都不能换：

```c
sb_options_init();          /* 空链表自环 */
log_register();             /* 日志：verbosity, percentile, histogram */
register_tests();           /* 五个测试 + db_register + sb_rand_register */
parse_general_arguments();  /* 通用项 16 条在此注册，然后立刻开始第一趟 */
```

`log_register` 内部走 `log_add_handler`，而后者会调 `sb_register_arg_set(handler->args)`；`register_tests` 里的 `db_register` 会为每个已编译进来的驱动注册它的整张 `args` 表（mysql 驱动 16 条、pgsql 驱动 6 条），再注册 `db_args` 的 3 条；`sb_rand_register` 注册 4 条随机数项。

这些都不是 `general_args[]` 的成员，但它们在第一趟之前就已入表，所以第一趟全都认。数一数：通用 16 + 日志 3 + db 3 + 随机 4 + 驱动 16 或 6 = 42 或 32 条。**"全局选项"在实现里的含义是"此刻已在表里"，而不是"声明在 general_args 里"。** `--help` 的输出也印证这一点：它先 `sb_print_options(general_args)`，再分别调 `sb_rand_print_help`、`log_print_help`、`db_print_help`——四段分开打印，因为它们本来就是四张表，只是共用一条链表。

### 第二步：第一趟只做两件事

```c
for (int i = 1; i < argc; i++)
{
  if (strncmp(argv[i], "--", 2))
  {
    if (testname == NULL) { testname = argv[i]; continue; }
    if (cmdname == NULL)  { cmdname  = argv[i]; continue; }
    fprintf(stderr, "Unrecognized command line argument: %s\n", argv[i]);
    return 1;
  }
  else if (!parse_option(argv[i]+2, false))
  {
    argv[i] = NULL;   /* 已被认领，从后续处理中排除 */
  }
}
```

第一件事：不以 `--` 开头的词按出现顺序占据两个槽位，第三个开始直接报错返回——`sysbench foo bar baz` 就是死在这一行。

第二件事：以 `--` 开头的词去掉两个连字符后交给 `parse_option`。注意 `parse_general_arguments` 在循环里**没有做任何位置判断**，它不看 `testname` 是否已经填上，所以 `--events=1` 放在测试名之后照样被认领。这也解释了为什么 `sysbench oltp_read_write --events=1 run` 里 `--events` 不会变成 `cmdname`：它开头是 `--`，压根进不了位置参数的分支。

`sb_globals.testname` 与 `sb_globals.cmdname` 是在循环**结束之后**才写的。所以整个扫描期间这两个全局字段保持零值，不存在"解析中途改了全局、别的路径读到半成品"的窗口。代价是：循环中途 `return 1` 时（位置参数超编），已经写进选项链表的那些值仍然生效——解析失败与状态回滚不是一件事。

### 第三步：parse_option 就地切分等号

```c
tmp = strchr(name, '=');
if (tmp != NULL) { ctmp = *tmp; *tmp = '\0'; value = tmp + 1; }
else             { value = NULL; }

opt = sb_find_option(name);
if (opt != NULL || ignore_unknown)
  rc = set_option(name, value, opt != NULL ? opt->type : SB_ARG_TYPE_STRING) == NULL;
else
  rc = 1;

if (tmp != NULL) *tmp = ctmp;
```

三个细节。

**一是就地改写又还原。** `name` 指向 argv 里的真实字节，切分时把 `=` 写成 `'\0'`，做完再写回去。所以解析结束后 argv 里的字符串仍是 `--tables=8` 的原样，没有被永久撕裂。

**二是类型来自"已注册的那一条"。** `--tables=8` 走的是"找到 `tables` 这个 option，用它的 `type` 去 `set_option`"，所以值最终被当成 INT 存进 `values` 链表。只有 `ignore_unknown` 为真时才会退化成 `SB_ARG_TYPE_STRING`——而这个分支在本仓永远走不到，见第四步。

**三是返回值的含义是"我没认出来"，不是"出错了"。** 认出来但值非法（比如 `--help=maybe`）也返回 1，因为 `set_option` 对布尔项做了词法判断、不认识 `maybe` 就返回 NULL。这两种失败在第一趟的效果完全一样：什么都不做，留给第二趟。

### 第四步：`else if (!parse_option(...))` 这个双否是整页的机关

把那个条件读成中文：**"如果 parse_option 返回 0（认领成功），就把它置 NULL"**。反过来，认领失败时 `else if` 的整体条件为假，循环体不执行，`argv[i]` 原封不动，然后循环继续。

也就是说第一趟对陌生选项的态度是**沉默放行**，既不改写也不报错。这不是疏漏，而是整个两阶段设计的支点：第一趟没有能力判断"这个 `--x` 是不是测试专属项"，因为测试还没定；它唯一能负责的判断是"是不是我已经注册过的东西"，剩下的全部移交。

这个写法有个容易读错的镜像版本：很多人会把它读成 `if (!parse_option(...)) { 报错 }`，因为函数名以 `parse` 开头，直觉上"解析失败"应该报错。真实语义恰恰相反——返回 0 表示"这是我要的"，非零表示"不是我的"。函数注释也这么写：成功返回 0，否则返回 1。

顺带一个后果：`parse_option` 的第二个参数 `ignore_unknown` 在全仓只有两个调用点，两处都硬编码 `false`。它是死参数。想找"陌生键被放过"的逻辑，得看这里的 `else if` 极性，而不是那个参数名。

<figure class="wiki-viz" data-viz="a02-option-claim" data-kind="flow-chart" data-title="parse_option 的三个出口：命中即认领、未命中则在第一趟沉默放行、第二趟才报 invalid option"></figure>

### 第五步：第二遍才谈得上"非法选项"

```c
if (test->args != NULL && sb_register_arg_set(test->args))
  return 1;

for (int i = 1; i < argc; i++)
{
  if (argv[i] == NULL || strncmp(argv[i], "--", 2))
    continue;

  if (parse_option(argv[i]+2, false))
  {
    fprintf(stderr, "invalid option: %s\n", argv[i]);
    return 1;
  }

  argv[i] = NULL;
}
```

三处不对称，全都有用。

**默认值先注册。** `sb_register_arg_set(test->args)` 在扫描之前跑完，于是"认不认识"的答案集合从"四批全局项"扩展到"全局项 + 该测试的项"。Lua 脚本的 `sbtest.args` 也是在这一刻之前就绪的——它在 `sb_load_lua` 里被建好，而 `sb_load_lua` 发生在 `current_test = test` 之前。

**跳过 NULL 与非选项。** `argv[i] == NULL` 是"第一趟已认领"的标记，跳过；不以 `--` 开头的跳过。所以第二趟真正处理的只有"第一趟留给它的那些 `--x`"。

**认不出就报错。** 这里没有 `else if` 的极性把戏，直接 `parse_option(...)` 非零即 `invalid option`。同一个函数、同一个返回值，在两趟里被解读成相反的意思：第一趟"非零 = 不是我的，放过"，第二趟"非零 = 谁都不是，失败"。这不是矛盾，而是因为第二趟的答案集合已经是全集——全局项、驱动项、随机项、日志项、该测试的全部选项都注册完了，还认不出就真的没人认了。

报错信息也能反推归属：`sysbench --non-existing-option=3 cmdline.lua prepare` 打印 `invalid option: --non-existing-option=3`（带完整的 `--name=value`），而 `sysbench foo bar baz` 打印 `Unrecognized command line argument: baz`（位置参数超编，来自第一趟）。两条信息对应两个不同阶段。

### 第六步：内置测试与 Lua 脚本在同一处接入

两条路径在第二趟之前汇合，接口是同一个字段 `sb_test_t.args`。

**内置测试**：`find_test` 命中后 `test->args` 直接就是模块里的静态数组，比如 `cpu_args` 只有 `cpu-max-prime` 一条，默认 `"10000"`，类型 INT。`sb_register_arg_set` 把它注册进链表，第二趟就能解析 `--cpu-max-prime=5000`。

**Lua 脚本**：`find_test` 未命中，`main` 转 `sb_load_lua`。后者在处理脚本时调 `read_cmdline_options`，通过 `lua_pcall` 执行内部脚本里的 `sysbench.cmdline.read_cmdline_options()`。那个 Lua 函数做四件事：把脚本的 `sysbench.cmdline.options` 表按**键名排序**遍历（`orderedPairs`），用 `ffi.new('sb_arg_t[?]', n)` 在 LuaJIT 侧按 C 布局就地构造一个 `sb_arg_t` 数组，逐格填 name/desc/value/type/validate，最后调 `sb_lua_set_test_args(args, i)` 让 C 侧深拷贝进 `sbtest.args`。

排序这件事有可见后果：脚本里源码顺序是 `table_size`、`range_size`、`tables`……，但 `--help` 打出来是按名字字典序的。也就是说 Lua 测试的选项注册顺序不等于源码顺序——这一点与内置测试相反，内置测试严格按 `SB_OPT` 书写顺序。

在 LuaJIT 侧构造 C 结构体数组这一步，靠的是内部脚本里一份 `ffi.cdef` 手抄的 `sb_arg_t` 与 `sb_arg_type_t` 声明（注释明说是"从 sb_option.h 复制"）。它是全项目唯一一处 C 结构布局被抄进 Lua 的地方，字段顺序一旦改动而这份 cdef 没跟上，`sysbench.cmdline.options` 就会静默错位。

<figure class="wiki-viz" data-viz="a02-tables-trace" data-kind="trace-path" data-title="一个 --tables=8 的轨迹：从 argv 字节、到 option_t 的 values 链表、再到 sysbench.opt.tables"></figure>

### 第七步：配置文件是第三条注册通道

`config-file` 是通用项，类型 `SB_ARG_TYPE_FILE`，默认值 NULL。`set_option` 遇到这个类型不存字符串，而是直接读文件：

```c
case SB_ARG_TYPE_FILE:
  read_config_file(value);
  break;
```

`read_config` 逐行按 `=` 切分，对每个键调 `add_option(options, 键名)`：**表里没有就新建**，然后把值（支持引号、逗号分隔、`#` 注释）追加进 `values`。所以配置文件里的陌生键不会中止启动——它们会变成一堆没人读的 `option_t` 节点，安静地待在链表里。这才是"陌生键不影响启动"的真实机制，和 `ignore_unknown` 那个死参数无关。

反过来，配置文件里写测试专属项是无效的。因为 `--config-file` 在第一趟被处理，此时测试还没确定、`test->args` 还没注册，配置里的 `cpu-max-prime` 只是被塞进链表；等到第二趟开头 `sb_register_arg_set(test->args)` 注册默认值，`set_option` 找到同一节点、先 `free_values` 清空、再填入默认值 `"10000"`——配置里写的值被默认值顶掉。想设测试项只能写在命令行上。

还有一处顺序细节：`set_option` 对非布尔类型的空值是**早退**的，但早退发生在 `free_values` 之后。所以"注册默认值"和"给一个空值"在链表上的效果相同——都是"这个选项此刻没有值"。这为下一步那个坑埋了伏笔。

### 第八步：类型转换拖到读取时，错误用 exit 报

`set_option` 对 INT/SIZE/DOUBLE/STRING 的处理完全一致：`add_value(&opt->values, value)`。没有 `strtol`，没有 `sscanf`，没有范围检查。字符串进链表，语法正确与否此刻无人关心。

真正的转换发生在 `init()` 或测试的 `init` 回调里：

- `sb_get_value_int` → `sb_opt_to_int` → `strtol`，遇到尾巴或溢出就 `fprintf` 一句 `Invalid value for the '<name>' option: '<text>'`，然后 **`exit(EXIT_FAILURE)`**。不是返回错误码，不是把全局 error 置位，是直接终止。所以 `--threads=abc` 的错误来自 `init`，不是来自解析器。
- `sb_get_value_size` → 手写循环解析数字与单位后缀，`KMGT` 之外的后缀被识别成"未知修饰符"、结果**静默变成 0**。`--thread-stack-size=64Q` 不会报错，会变成 0 字节。
- `sb_get_value_flag` 只看 `values` 是否为空，所以任何不带 `=` 的布尔项都是假；带 `=on/true/1` 为真，带 `=off/false/0` 为假，其余在 `set_option` 里就被拒。

这种"解析期宽松、读取期严厉"的分工，让错误信息能带上选项名和原文，但也让错误发生的位置离输入很远——一条命令可能要跑完 `sv_options_init`、四批注册、两趟扫描，才在最不起眼的地方报出"Invalid value"。

### 第九步：名字比较忽略连字符与下划线

`add_option` 在存名字之前调 `convert_dashes`，把每个 `-` 改写成 `_`。而 `opt_name_cmp` 逐字符比较时，只要两边一个是 `-` 一个是 `_` 就视为相等：

```c
if ((*s1 != '-' && *s1 != '_') || (*s2 != '-' && *s2 != '_'))
  break;
```

所以 `--cpu-max-prime` 与 `--cpu_max_prime` 等价，`--config_file` 与 `--config-file` 等价。这条规则对 Lua 脚本同样成立：脚本里声明 `["dash-opt"]` 或 `dash_opt`，命令行上两种写法都能命中，而 `sysbench.opt` 里的键名取决于 `add_option` 存下来的那份（即 `dash_opt`）——这就是 cram 测试里用 `--dash-opt` 给值、脚本读 `sysbench.opt.dash_opt` 的原因。

反过来说，大小写敏感、不支持前缀匹配、不支持通配。`--THREADS` 认不出，`--thread` 也认不出。

## 一次操作里数据怎么变

拿开头那行跑一遍，只看 argv、全局 `options` 链表、`sb_globals` 三处状态。

| 步 | 动作 | argv 变化 | options 链表 | 谁在跑 |
|---|---|---|---|---|
| 0 | 进程启动 | 原样七元 | 未初始化 | main |
| 1 | `sb_options_init` | 不变 | 自环、空 | main |
| 2 | `log_register` → 两个 handler 各注册一张表 | 不变 | +verbosity, percentile, histogram | main |
| 3 | `register_tests` → `db_register` → 驱动选项 + `db_args` | 不变 | +db-driver, db-ps-mode, db-debug, +mysql 16 条 | main |
| 4 | `register_tests` → `sb_rand_register` | 不变 | +rand-type, rand-seed, rand-pareto-h, rand-zipfian-exp | main |
| 5 | 第一趟首行 `sb_register_arg_set(general_args)` | 不变 | +通用 16 条 | main |
| 6 | i=1 `--threads=4`：命中 → 置 NULL | argv[1]=NULL | 不变 | main |
| 7 | i=2 `oltp_read_write`：非选项 → testname | 不变 | 不变 | main |
| 8 | i=3 `--tables=8`：未注册 → 返回 1 → **不动** | 不变 | 不变 | main |
| 9 | i=4 `--mysql-host=db1`：命中 → 置 NULL | argv[4]=NULL | 不变 | main |
| 10 | i=5 `run`：非选项 → cmdname | 不变 | 不变 | main |
| 11 | 循环结束，写 `sb_globals.testname` / `cmdname` | 不变 | 不变 | main |
| 12 | `init()` 读 threads / events / time / rate 等 | 不变 | 不变 | main |
| 13 | `print_header` 打版本 | 不变 | 不变 | main |
| 14 | `find_test("oltp_read_write")` → NULL | 不变 | 不变 | main |
| 15 | `sb_load_lua`：读脚本、`read_cmdline_options`、FFI 建数组、深拷贝 | 不变 | 不变 | main |
| 16 | `current_test = test` | 不变 | 不变 | main |
| 17 | 第二趟首行 `sb_register_arg_set(sbtest.args)` | 不变 | +oltp 的全部项（按名字排序） | main |
| 18 | i=1 是 NULL → 跳过 | 不变 | 不变 | main |
| 19 | i=3 `--tables=8`：命中 → 置 NULL | argv[3]=NULL | 不变 | main |
| 20 | 分派 `run` → `run_test(test)` | 不变 | 不变 | main |
| 21 | 脚本读 `sysbench.opt.tables` → 由 `option_t.values` 翻出 8 | 不变 | 不变 | worker |

四点值得留意。

**第一，argv 只被写 NULL，从不被删除或重排。** 两趟之后 argv 变成"空洞数组"：位置参数与陌生项还在原处，认领过的位置全变 NULL。第二趟靠 `argv[i] == NULL` 跳过，靠原下标继续前进——所以下标在两趟之间始终稳定，这是"就地打标记"相比"删元素压缩数组"的唯一好处，也是最关键的好处。

**第二，第 8 步是整个流程的分水岭。** 此刻 `--tables` 是一个孤儿：既没被认领，也没被报错，就那么在 argv 里等着。它要等到第 17 步 `sbtest.args` 注册后才获得身份。如果第 14 步 `find_test` 命中了一个内置测试而不是加载脚本，第 17 步注册的就是那张静态数组，`--tables` 就会在第 19 步被拒——同一个位置、同一个词，结局取决于测试是谁。

**第三，`sb_globals.argv` 那份拷贝从头到尾没被碰过。** 第 15 步 Lua 初始化时 `sysbench.cmdline.argv` 就是把这份原件逐项 `lua_pushstring` 进去的。所以脚本看到的是"用户敲的完整命令行"，包括那两个已经被 C 侧吃掉并置 NULL 的选项。两份数组共享字符串本体，只有指针位不同。

**第四，选项的读取时机分散在三处。** `init()` 读通用项；第一次 `db_create` 通过 `pthread_once` 触发 `db_parse_arguments` 读 `db-driver` / `db-ps-mode` / `db-debug`；测试的 `init` 回调读自己的项（`cpu_init` 里 `sb_get_value_int("cpu-max-prime")`）。所以一条命令行上的选项并不是在解析完成时就被"生效"，而是在各自被需要的那一刻才被翻开。

### 换成 `sysbench --unknown` 会怎样

第一趟：i=1 是 `--unknown`，`parse_option("unknown", false)` 返回 1，`else if` 不成立，argv[1] 原样保留。循环结束，testname 与 cmdname 都是 NULL。

`main` 随后走到 `sb_globals.testname == NULL` 的那个分支：把 testname 置 NULL、打一句 "Reading the script from the standard input"，然后 `sb_load_lua(NULL)` 读标准输入，**加载完直接 return**。`parse_test_arguments` 一次都没被调用，于是 `--unknown` 从未被检查，程序安静退出。

这就是第一趟"沉默放行"的极端后果：不是"错误被推后"，而是"错误可能永远不会被发现"。cram 测试里那条 `sysbench --unknown <<EOF` 期望零输出，正是这个行为的固化。

### 换成 `sysbench - prepare < script.lua` 会怎样

`-` 不以 `--` 开头，于是成为 testname。`main` 的条件是 `sb_globals.testname != NULL && strcmp(sb_globals.testname, "-")`——第二个子句为假，整段被跳过，同样落到"读标准输入"的分支，同样加载完就 return。

于是 `prepare` 这个 cmdname 被完全忽略：脚本顶层代码执行了，`prepare` 函数没有。cram 测试 `sysbench - prepare` 的期望输出只有脚本的顶层打印，没有 `prepare`。这与"内置测试缺命令就报错、Lua 脚本缺命令就只加载"的既有不对称是同一类现象，只是更彻底。

## 关键取舍

### 取舍一：用"置 NULL"做阶段交接，而不是复制数组或维护索引表

代价是 argv 成了一个会被改写的可变结构，而它同时是"用户输入的原始记录"（Lua 侧要看的）和"待处理的工作队列"。为化解这个矛盾，`main` 只能在开头多复制一份指针数组，多一次 malloc、多一次 memcpy、多一处 `free`。

换成"每趟各自维护一个已处理下标集合"会怎样：多一个 `bool processed[argc]` 或一条索引链表，多一份生命周期管理，还要保证两趟对同一份下标集合的理解一致。**用一次浅拷贝加一堆 NULL 换掉一个额外的数据结构**，在 argc 通常个位数的场景里是划算的：NULL 是 C 里最便宜、最不会写错的"已处理"标记，而且天然与"跳过"语义重合。

### 取舍二：值一律按字符串存，把类型转换推到读取时

代价是错误发现得晚，且报错位置分散：`--threads=abc` 在 `init()` 里 `exit`，`--file-block-size=abc` 在 fileio 的 `init` 里报，`--tables=abc` 则在 Lua 侧读取时变成 0 或 nil。同一种错误，用户看到的时机和文案都不同。

换成"解析时就按 type 定型"会怎样：`option_t` 要变成带联合体的变体结构，`set_option` 要写八种转换分支，配置文件（无类型上下文）还得补一套推断规则，而 Lua 的 `sysbench.opt` 又要把定型值反向转成脚本能读的东西。**用"统一存字符串、按需转换"换掉"一个带联合体的值类型"**，让注册、解析、导出三条路径共用同一份数据形状——代价就是把校验责任下放给了每一个读取点。

### 取舍三：单一全局选项链表，不做命名空间

代价是重名无保护：测试项与通用项同处一张表，谁后注册谁改类型和值。`--mysql-host` 与某个脚本里叫 `mysql_host` 的项会撞在一起。想排查"我这个选项怎么被别人的默认值盖了"，得回到注册顺序上去数。

换成"通用表 + 测试表 + 驱动表各一张，查找时按优先级依次问"会怎样：`find_option` 要变成三段查找，`do_export_options` 要合并三个来源，`sb_print_options` 要按来源分组，而配置文件那种"没有类型上下文"的键又得决定往哪张表放。**用一条链表加"后注册者赢"换掉三层查找与优先级规则**，代价是把冲突从编译期/注册期推到了运行期的静默覆盖上。

### 取舍四：位置参数与选项共用一趟扫描，不做"先切分再解析"

代价是第一趟必须对陌生选项沉默，于是"未知选项"的错误被推后，某些路径（标准输入）上甚至不会发生。用户敲错一个字母，得到的可能是"程序什么都没干就退出了"。

换成"先按 `--` 前缀把 argv 切成选项段与位置段、再分别解析"会怎样：切分本身就要决定"`--tables` 属于哪一段"，而这个答案依赖于测试是谁——循环依赖又回来了。**用"沉默放行 + 第二趟兜底"换掉一个需要预知测试身份的切分器**，本质上是用一次延迟换掉一次猜测。

## 边界与常见误解

**误解一：以为第一趟只认 `general_args[]`。** 实际认的是"解析开始时全局链表里已有的全部选项"，包括 `log_register` 注册的 `verbosity/percentile/histogram`、`db_register` 注册的 `db-*` 与各驱动整张表、`sb_rand_register` 注册的四个 `rand-*`。所以 `--mysql-host=db1` 写在测试名前后都能在第一趟被吃掉，尽管它从不出现在 `general_args` 里。判断依据不是"在不在那张数组里"，而是"注册发生在 `parse_general_arguments` 之前还是之后"。

**误解二：以为陌生选项会在第一趟报错。** 不会。`else if (!parse_option(...))` 的极性决定：只有认领成功才执行 `argv[i] = NULL`，认领失败时循环体整个跳过、连注释都不留。陌生选项被原样移交给第二趟，由它打印 `invalid option: --x`。而如果整条命令行没有测试名（只剩 `--unknown`），程序改去读标准输入，第二趟永不执行，这个错误就彻底消失了。

**误解三：以为 `parse_option` 的 `ignore_unknown` 参数在起作用。** 全仓两个调用点都是 `parse_option(argv[i]+2, false)`，没有一处传 `true`。这个参数是死参数，连带着它对应的 `SB_ARG_TYPE_STRING` 退化分支也走不到。配置文件里的陌生键之所以不中止启动，是因为 `read_config` 用 `add_option` 把它们**建成新的 `option_t` 节点**（没有校验、没有白名单），跟这个参数无关。

**误解四：以为 `--` 是"选项结束"标记。** 不是。判据是 `strncmp(argv[i], "--", 2)`，裸 `--` 会被当成名字为空字符串的选项，`sb_find_option("")` 必然找不到，于是第一趟放过、第二趟报 `invalid option: --`。整个程序也没有任何 `argv[i] == "--"` 的判断。

**误解五：以为参数值在解析阶段就被校验过。** 只有布尔项例外。INT/SIZE/DOUBLE 在 `set_option` 里只是 `strdup` 进 `values`，`--threads=abc`、`--time=1x` 都能顺利通过两趟。真正的校验在 `sb_get_value_int` / `sb_opt_to_int`，而且是 `exit(EXIT_FAILURE)`。更隐蔽的是 SIZE：`KMGT` 之外的后缀被当成"未知修饰符"，结果静默取 0，连 `exit` 都没有。

**误解六：以为 `--threads` 不带值会沿用默认值 1。** 不会。`set_option` 先 `free_values(&opt->values)` 把默认值清掉，再判断"非布尔且值为空"就早退——于是链表里留下一个**没有值**的节点。`sb_get_value_int` 对空值返回 0，`init()` 于是报 `Invalid value for --threads: 0.`。同类操作在 `--time`、`--events` 上更安静：直接变成 0，`init` 只会打印 "Both event and time limits are disabled"。

**误解七：以为配置文件里能预设测试专属项。** 按代码路径推不出来。`--config-file` 在第一趟被处理，配置里的键成为普通 `option_t`；第二趟首行 `sb_register_arg_set(test->args)` 找到同名节点后先清空再填默认值，配置值被顶掉。命令行上写的同名项反而有效，因为它在第二趟的扫描里被重新赋值。结论：配置文件适合放全局项与驱动项，不适合放测试项。

**误解八：以为 Lua 侧看到的是"被裁剪过的" argv。** 相反。`main` 开头把 argv 浅拷贝进 `sb_globals.argv`，两趟解析改写的都是原始 `argv`，那份拷贝从不被碰。`sb_lua_new_state` 把拷贝逐项推进 `sysbench.cmdline.argv`，所以脚本能看到每个已被 C 侧吃掉的选项。同一个进程里，"待处理队列"和"原始命令行"是两份数据。

**误解九：以为 `sb_register_arg_set` 会逐条应用每个选项自己的校验器。** 它抄的是 `set->validate`，即数组首元素的那一个，循环里没有用 `set[i]`。所以 Lua 脚本给每个选项写的 `def[4]` 校验函数，只有排序后排第一的那个会真正生效——而 Lua 选项是按名字排序遍历的，谁排第一取决于脚本里选项的字典序。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/sysbench.c` | `parse_general_arguments` | 第一趟：填两个位置参数、认领即置 NULL、陌生项沉默放行 |
| `src/sysbench.c` | `parse_test_arguments` | 第二趟：先注册 `test->args`，再逐项解析，认不出报 `invalid option` |
| `src/sysbench.c` | `parse_option` | 就地切分等号、按已注册类型调 `set_option`、返回值是"认没认出来" |
| `src/sysbench.c` | `general_args` | 十六条通用项，`SB_OPT_END` 收尾；在第一趟开始时才注册 |
| `src/sysbench.c` | `sb_print_test_options` | 打印 `current_test->args`，内置测试与 Lua 脚本共用 |
| `src/sb_options.c` | `sb_register_arg_set` | 把一张 `sb_arg_t` 数组灌进全局链表；校验器取 `set->validate` |
| `src/sb_options.c` | `set_option` | 唯一的写入点：去重、清空、按类型分支、FILE 类型触发读配置文件、空值早退 |
| `src/sb_options.c` | `sb_find_option` / `find_option` | 线性扫描全局链表，名字比较忽略连字符与下划线 |
| `src/sb_options.c` | `opt_name_cmp` | `-` 与 `_` 视为同义，其余逐字节相对 |
| `src/sb_options.c` | `add_option` | 去重后尾插，存名字前把 `-` 改写成 `_` |
| `src/sb_options.c` | `read_config` | 配置文件逐行按 `=` 切分，陌生键直接建成新节点 |
| `src/sb_options.c` | `sb_get_value_int` | 读取期转换，坏值 `exit(EXIT_FAILURE)` |
| `src/sb_options.h` | `SB_OPT` / `SB_OPT_END` | 声明宏与哨兵：只填 `type`，用 `name == NULL` 收尾 |
| `src/sb_options.h` | `sb_arg_t` | 40 字节只读声明：name/desc/value/type/validate |
| `src/sb_options.h` | `option_t` | 64 字节运行期节点，`values` 是哨兵而非指针 |
| `src/sb_options.h` | `sb_arg_type_t` | 八种类型，`SB_ARG_TYPE_NULL` 兼作哨兵标记 |
| `src/sb_lua.c` | `read_cmdline_options` | 通过 `lua_pcall` 让内部脚本产出 `sb_arg_t` 数组 |
| `src/sb_lua.c` | `sb_lua_set_test_args` | 深拷贝 Lua 侧数组进 `sbtest.args`，补 `name == NULL` 哨兵 |
| `src/sb_lua.c` | `do_export_options` | 遍历全局链表，把每个 `option_t` 翻成 `sysbench.opt` 的一项 |
| `src/lua/internal/sysbench.cmdline.lua` | `read_cmdline_options` | 按键名排序遍历 `sysbench.cmdline.options`，FFI 构造 C 数组 |
| `src/db_driver.c` | `db_register` | 在第一趟之前注册各驱动整张 `args` 表与三条 `db-*` |
| `src/db_driver.c` | `db_parse_arguments` | 推迟到首次 `db_create`（`pthread_once`）才读 `db-*` 的值 |
| `src/db_driver.c` | `db_args` | 三条数据库通用选项，靠 `db_register` 而非 `general_args` 入表 |

## 参考

- [sysbench 官方仓库](https://github.com/akopytov/sysbench)：本文所有符号的出处，`src/sysbench.c` 的两趟扫描与 `src/sb_options.c` 的全局链表构成了整条解析链。
- [sysbench README：通用选项与测试选项](https://github.com/akopytov/sysbench/blob/master/README.md)：`--threads`、`--time` 等通用项与各测试专属项的使用说明，是理解"两阶段"为何对用户透明的最好材料。
- [sysbench 内部脚本目录](https://github.com/akopytov/sysbench/tree/master/src/lua/internal)：`sysbench.cmdline.lua` 定义了 `read_cmdline_options`，是把 Lua 表翻译成 C 结构体数组的那一层。
- [LuaJIT FFI 语义文档](https://luajit.org/ext_ffi_semantics.html)：解释为什么内部脚本要手抄一份 `sb_arg_t` 的 `cdef`、以及 `ffi.new('sb_arg_t[?]', n)` 分配出来的内存按 C 布局排布。

## 与主核 / AI 的关系

主核的命令行只有一层：`main` 解出自己的开关，解析失败就打印 usage 退出，没有"先确定子命令、再解析子命令的选项"这一层。对照这一页，四条工程启示：

1. **循环依赖要用"两趟 + 标记"拆开，不要用状态机硬写。** 这里的第一趟不判断"这个选项属于谁"，只判断"是不是我已经注册过的"，剩下的原样留给下一趟。判断标准越窄，两趟的边界就越清楚。给 agent 设计命令解析时同样可以照搬：第一趟只解决"目标是谁"，第二趟才谈"目标要什么"。
2. **"沉默放行"必须有一个负责兜底的阶段，否则就是丢错。** 第一趟不报错是对的，前提是第二趟一定会跑。标准输入那条路径上第二趟不跑，错误就消失了——这是本页最值得记住的失败模式：延迟报错的前提是"延迟之后一定会有人检查"，而提前 `return` 会悄悄绕过这个前提。
3. **用数据形状做交接，比用控制流做交接更稳。** 两趟之间没有任何共享的控制状态，只有一个"这个位置是 NULL"的约定。相比之下，"第一趟解析到哪一步了"这类状态要被两趟共同维护，很容易写错。把交接物做成数据（哪怕是 NULL），比做成"记得调用顺序"可靠得多。
4. **错误信息要能反推阶段。** `Unrecognized command line argument` 来自位置参数超编，`invalid option` 来自选项不识别，`Invalid value for the 'x' option` 来自读取期转换——三处文案对应三个阶段。用户报错时给出的原文，往往比他自己描述的复现步骤更准确地指出问题在哪个阶段。
5. **文档与代码不一致时，看调用点的实参。** `ignore_unknown` 这个名字会让人以为"陌生键被放过"靠它，两个调用点都传 `false` 才是真相。同理注释里 "An option from general_args" 也不准确——它实际含的选项比那张表多得多。名字与注释是线索，实参与控制流才是事实。
