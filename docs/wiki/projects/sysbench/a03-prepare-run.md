---
project: sysbench
feature: prepare-run
title: prepare / run / cleanup / help 命令分派
page_type: feature
schema_version: 2
refs:
  - path: src/sysbench.c
    symbols: [main, run_test, print_help, sb_print_test_options, current_test]
  - path: src/sysbench.h
    symbols: [sb_builtin_cmds_t, sb_operations_t, sb_globals_t]
  - path: src/sb_lua.c
    symbols: [sb_load_lua, sb_lua_custom_command_defined, sb_lua_call_custom_command, sb_lua_cmd_prepare, sb_lua_cmd_cleanup, sb_lua_cmd_help, execute_command]
  - path: src/lua/internal/sysbench.cmdline.lua
    symbols: [command_defined, command_parallel, call_command]
  - path: src/lua/oltp_common.lua
    symbols: [cmd_prepare, cmd_warmup]
  - path: src/tests/fileio/sb_fileio.c
    symbols: [fileio_test, file_cmd_prepare, file_cmd_cleanup, file_prepare]
---

# prepare / run / cleanup / help 命令分派

## 先讲个场景

压测一个 OLTP 脚本，标准动线是三条命令、三个独立进程：

```
sysbench oltp_read_write.lua --tables=8 prepare
sysbench oltp_read_write.lua --tables=8 --threads=4 run
sysbench oltp_read_write.lua --tables=8 cleanup
```

第一条建表灌数，第二条真跑事务打报表，第三条删表收尾。三条命令的共同点是：**每敲一次就起一个新进程，跑完就退出**，进程之间不共享任何内存状态。`prepare` 建的表能被 `run` 用到，靠的是数据库里真的多了 `sbtest1` 到 `sbtest8` 这几张表，而不是谁把指针传给了谁。

然后你会遇上四件容易卡住的事。

**第一件：对着内置测试敲 `prepare`，可能直接被拒。** `sysbench cpu prepare` 会打印一句 `The 'cpu' test does not implement the 'prepare' command.` 然后退出失败。cpu 测试压根没有注册 `prepare` 命令槽——它不需要建数据，素数上限一个整数就够了。可是 `sysbench cpu help` 又能正常打印选项列表，退出码还是成功。同一个测试，一个命令被拒、一个命令放行，判据不在命令名本身，而在那张命令槽表里对应槽位是不是空的。

**第二件：`run` 内部也会调一个叫 `prepare` 的东西，但它跟 `prepare` 命令不是一回事。** 进入 `run` 之后，`run_test` 在起线程之前还会调一次测试的 `ops.prepare`，收尾时再调一次 `ops.cleanup`。这两个是同名不同物的钩子：命令槽里的 `prepare` 是进程级的一次性动作（建表、建文件，跑几分钟都行），`ops.prepare` 是压测进程内部、计时器已经初始化之后的一次预检（比如确认文件真的存在）。把两者混为一谈，就会出现"为什么我 prepare 过了，run 里还要 prepare 一遍"的困惑。

**第三件：给 Lua 脚本自定义一个叫 `prepare` 的命令，它会盖掉内置的那条。** 派发代码在比较字面量 `"prepare"` 之前，先问脚本一句"你有没有把这个命令名登记在自己的命令表里"。OLTP 公共脚本正是靠这一点接管了 `prepare`：它把 `cmd_prepare` 登记为并行命令，于是 `prepare` 不走通用命令槽、直接走自定义命令通道，还能按线程数分头建表。

**第四件：敲错命令名不会被当成 `run` 善意执行。** `sysbench cpu rn` 只会打印 `Unknown command: rn` 然后失败退出。它不会回退到默认压测，也不会提示"你是不是想打 run"。命令名是精确字符串匹配，匹配不上就是失败，没有纠错、没有默认。

这一页讲的就是 `main` 里那段四路分派：自定义命令为什么排在最前面并能夺走 `prepare` 这个名字，`help` 为什么有两条完全不同的路径（全局 `--help` 标志和测试名后面的 `help` 命令），以及 `run` 这一路为什么是四条路里唯一要起线程、起计时器、最后还要回头调 `ops.cleanup` 的那条。

## 一句话职责

`main` 把命令行上第二个位置参数保存成 `sb_globals.cmdname`，在测试对象确定、测试专属选项解析完之后，按固定次序判这一个字符串：先问已加载的 Lua 脚本有没有登记同名自定义命令（有就整条接管），再逐字比对 `help`、`prepare`、`cleanup`、`run` 四个字面量，分别走命令槽、走 `run_test` 事件循环或报 `Unknown command`，最后统一在 `end` 标签处收尾释放并以退出码结束进程。

## 机制是什么

### 它解决什么

一个测试对象要对外暴露的动作并不止"跑压测"一个。有的动作是一次性的事后准备（建表、生成文件），有的只是打印说明（`help`），有的是一次短小的事后清理（删表、删文件），只有 `run` 是需要起 N 个线程、装计时器、跑满时长再出报表的主循环。这四种动作的寿命、并行度和失败语义完全不同，却共用同一个命令行入口：`sysbench <测试名> <命令名>`。

`main` 的解法是把命令名当作一个一次性的分派键，而不是一个常驻状态机：测试名先被解析成一个 `sb_test_t *`，命令名原样留在 `sb_globals.cmdname` 里，分派时测试对象贡献一张命令槽表 `builtin_cmds` 和一组事件循环钩子 `ops`，`main` 只负责按名字查槽、查不到就报错。四条路的骨架是同一个：先判"这个测试到底有没有实现这个命令"，有才调用，没有就明确拒掉。

### 它不解决什么

**不解决跨进程的状态衔接。** `prepare`、`run`、`cleanup` 是三次独立进程启动。`main` 在最后的 `end` 标签处把 Lua 状态、计数器、日志、随机数和线程子系统全部释放，进程随即退出。`prepare` 进程建好表之后死去，`run` 进程对责备的全部感知就是"表已经在那儿了"；若表不存在，`run` 也不会自动补建，它只会跑下去然后在第一次 SQL 上失败（或在 fileio 那样有预检的测试里被预检拦下）。衔接的一致性完全由被测对象自己负责：你用 `--tables=8` 建的表，`run` 时就得用同样的 `--tables=8`，参数不一致是你的问题，程序不核对、不缓存、不提醒。

**不做命令名的容错。** 没有前缀匹配、没有大小写折叠、没有"写错了我就当 run"的兜底。`Run`、`RUN`、`rn`、`--run` 全部走进 `Unknown command` 那一支。唯一例外是 Lua 自定义命令：脚本在自己的命令表里登记了什么名字，什么名字就合法——这是脚本说了算，不是主程序放宽了比对。

**`help` 不做成一种命令槽独占的动作。** 有命令槽就调命令槽，没有命令槽但测试有选项表，就打选项表；两者都没有，才打印"does not implement the 'help' command"。也就是说 `help` 是四条路里唯一带二级回退的：槽位为空不等于失败，还可以降级成打印选项说明。

### 上下游是谁

- **上游**：两趟命令行解析（上一页）把第一个位置参数落成 `sb_globals.testname`、第二个落成 `sb_globals.cmdname`，并在找测试时顺手判了一道门槛——内置测试没带命令名直接报错退出，Lua 脚本没带命令名则加载完就成功返回。分派代码运行的前提是命令名字符串已经非空。
- **下游**：`help`/`prepare`/`cleanup` 三条路最终都落到命令槽里的一个函数指针；`run` 那条路落到 `run_test`，后者再依次拨动 `ops` 里的 `init`、`prepare`、`cleanup`、`done` 等钩子。Lua 脚本的函数指针指向 `sb_lua.c` 里的四个转发函数，它们在全局解释器上 `lua_pcall` 出脚本顶层定义的同名函数。
- **邻居**：自定义命令通道是这页最容易被忽略的一条岔路。它排在四条字面量比对之前，所以脚本登记了 `prepare` 就等于夺走了 `prepare` 这个名字；脚本登记了 `warmup` 这种字面量之外的名字，主程序侧不需要改一行代码就能多认一个命令。

<figure class="wiki-viz" data-viz="a03-cmd-dispatch" data-kind="flow-chart" data-title="main 中自定义命令、help、prepare、cleanup、run 与 Unknown command 的次序分派"></figure>

## 数据结构长什么样

这一页只看与命令分派有关的两张槽表和两个字符串，不重复上一页讲过的选项表布局。

### sb_builtin_cmds_t：四格命令槽，只放进程级命令

| 槽 | 类型 | 谁写它 | 谁读它 |
|---|---|---|---|
| `help` | 函数指针 | 测试定义处或 Lua 探测阶段 | `main` 的 `help` 分支 |
| `prepare` | 函数指针 | 同上 | `main` 的 `prepare` 分支 |
| `run` | 函数指针 | **无人写、也无人读** | 无 |
| `cleanup` | 函数指针 | 测试定义处或 Lua 探测阶段 | `main` 的 `cleanup` 分支 |

四格里 `run` 是个死槽：结构体里有这个字段，全仓没有任何一处给它赋值，`main` 的 `run` 分支也不查这张表，而是直接调内部的 `run_test` 函数。换句话说，命令槽表的语义是"进程级的一次性命令"，压测主循环根本不走这张表——它走 `ops` 那组钩子。这和很多人对这张表的直觉相反：`builtin_cmds.run` 不是遗留接口在等你实现，它就是一个被定义出来却从未接入分派的空位，你给它赋值也不会有任何效果。

`help`、`prepare`、`cleanup` 三个槽的共同点是签名一致、返回值是一个进程退出码（成功零、失败非零），调用方式也一致：判空则报错退出，非空则直接赋值给 `rc`，不做任何计时或线程包装。

### sb_operations_t 里的两个同名钩子

事件循环那组钩子 `ops` 里也有 `prepare` 和 `cleanup`，签名和命令槽里那两个完全同形（都是无参数、返回整数），但调用点和时机完全不同。

- `ops.prepare` 只在 `run_test` 里被调一次，位置在三个执行计时器初始化之后、所有工作线程创建之前。判空方式是"为空就静默跳过"，失败才 `return 1` 终止整场压测。
- `ops.cleanup` 只在 `run_test` 的收尾段被调一次，位置在三个计时器全部停表之后、后台报表线程被取消之前。同样是为空跳过、失败则 `return 1`。

判空语义的不对称值得单独记住：命令槽为空是**错误**（打一句 does not implement 然后非零退出），`ops` 钩子为空是**正常**（测试没这一步就跳过）。同一个测试在 `prepare` 命令下可能因为命令槽为空被拒，在 `run` 里却因为 `ops.prepare` 为空而顺利略过——两次判空，两个结论。

Lua 测试在这一层更特殊：`lua_ops` 这张静态表里根本没有填 `prepare` 和 `cleanup` 两格，只有 `init`、`thread_init`、`thread_done`、报表转发和 `done`。所以 Lua 脚本走 `run` 时，`run_test` 里的那两次同名钩子都是空格子、直接跳过；脚本里定义的全局 `prepare` 函数只被命令槽那条路调用，与 `run` 毫无关系。

### cmdname 与 testname 两个全局字符串

两个位置参数落进 `sb_globals` 的两个常量字符串字段，循环结束后才一次性写入。分派全程只读 `cmdname`，没有任何地方回写它。`current_test` 全局指针在分派前被赋成当前测试对象，`help` 的回退路径（打印选项表）靠的就是它去取 `args` 数组——这也是为什么选项打印函数不需要再传测试参数。

自定义命令的登记表不在 C 结构体里，而是躺在 Lua 的 `sysbench.cmdline.commands` 表里：键是命令名字符串，值是一个二元组，第一项是函数，第二项在需要并行时填 `PARALLEL_COMMAND`。C 侧对这张表的全部操作就是两次隔空查询——先问"这个名字登记了吗"，命中后执行时再问"这个名字要并行吗"。

## 怎么实现的

### 第一步：进门先判两道前置门槛

分派代码还没开始，长在 `main` 前半段的就有两道门槛，先过门槛才谈得上命令：

内置测试找到之后若 `cmdname` 为空，立即打印"requires a command argument"并直接返回失败退出码——注意这是 `return` 不是跳收尾段，进程在这里就结束了，后面那套统一释放不会执行。Lua 脚本的待遇不同：加载成功而 `cmdname` 为空，直接以成功退出码返回，因为脚本顶层代码已经在加载时执行过了，"什么都不做"本身就是合法结果。而当测试名不存在或为 `-` 时，程序改走标准输入读脚本的那条岔路，加载完直接返回，命令名字符串就这样被完全忽略——哪怕你敲了 `sysbench - prepare`，`prepare` 也没有任何人去认领它。

过了门槛、`current_test` 指针落定、测试专属选项注册解析完，才轮到真正的四路分派。这个次序意味着：命令分派时选项表已经齐了，`help` 的回退路径能立刻打印最新选项值；也意味着命令写错名字时，你的选项错误（比如 `--tables=abc`）可能先在解析期被接住，分派压根还没开始。

### 第二步：自定义命令的查询在字面量比对之前

```c
if (sb_lua_loaded() && sb_lua_custom_command_defined(sb_globals.cmdname))
{
  rc = sb_lua_call_custom_command(sb_globals.cmdname);
}
else if (!strcmp(sb_globals.cmdname, "help"))
```

这一行的存在改写了整段分派的优先级。第一个条件问的是"当前是否加载过 Lua 解释器"，第二个条件问 Lua 侧的命令表里有没有这个名字——查询最终落到 `sysbench.cmdline.command_defined`，判据是 `commands[name]` 非空且第一项非空。命中即整条接管：剩下的 `help`、`prepare`、`cleanup`、`run` 字面量比对全部跳过，哪怕命令名恰好就是 `prepare`。

这条通道是 OLTP 脚本的标准入口。公共脚本在加载时把 `prepare`、`warmup`、`prewarm` 三个名字登记进命令表并标为可并行，于是 `oltp_read_write.lua prepare` 走的是这里，而不是后面的命令槽。脚本甚至不定义全局 `prepare` 函数——它只登记一个 `cmd_prepare` 到命令表里，命令槽那条路对这个脚本来说其实是备胎，一次都没被走过。

排在最前面的代价是：字面量命令的语义被脚本单方面覆盖且不留痕迹。C 侧不打印任何"该命令来自自定义登记"的提示，排障时你只能回头去翻脚本的命令表。

### 第三步：help 是唯一带回退的一条路

`help` 分支有三级：

1. 命令槽 `help` 非空：调用它，正常登记 `rc` 为成功，跳收尾段。
2. 命令槽为空但测试有选项数组：打印测试名加 `options:`，调选项打印函数，同样成功跳收尾段。
3. 两者皆空：打一句 does not implement 并**直接返回失败**，注意这里是裸 `return` 而不是跳收尾段——和前面第二步那条自定义通道不同，走到这里时统一释放代码（关解释器、关计数器、关日志）是被跳过的，进程直接以失败码退出。

三级回退让 `cpu help` 这种没有自定义 help 内容的内置测试也能给出有用的输出：它没有 `help` 槽，但有一条 `cpu-max-prime` 选项，于是降级成选项打印。反过来说，一个既没有 help 槽又没有选项表的测试（理论上不存在给选项数组的测试才会这么惨），`help` 就会以最难看的方式失败——不是"什么都没打印友好退出"，而是一句报错加裸退。

另外要和全局 `--help` 标志分开认清：那是上一页解析阶段的通用项，命中后打的是全局帮助（命令列表、通用选项、四批注册项、编译进来的测试清单），在 `init()` 之前就返回，根本走不到这一页的分派代码。一个是全程序的说明书，一个是单个测试的说明书，路径完全不交叠，只是名字撞了。

### 第四步：prepare 与 cleanup 走命令槽，判空即拒

`prepare` 和 `cleanup` 两条路结构完全对称，各自只有两段：判槽为空则打印 does not implement、设失败码、跳收尾段；槽非空则直接调用并把返回码收进 `rc`。这里没有回退、没有降级、没有"跳过当没事发生"——测试没实现这条命令，就是错误。

Lua 测试的槽位在加载阶段填好：解释器建起来之后，探测脚本顶层有没有 `prepare`、`cleanup`、`help` 三个全局函数，有才把对应的 C 转发函数挂进槽。转发函数本身极薄，只是把 `execute_command` 喂上函数名——它先把全部选项导出到 `sysbench.opt`，再在全局解释器上以零参数调用，用 `lua_pcall` 接住返回值（成败都 `lua_pop` 掉，这里 pop 掉的是调用约定里的一个结果槽，真正的成败看 `pcall` 本身）。脚本抛错就报一句函数级错误并打失败标记。

注意内置测试与 Lua 测试在这里的差别：内置测试的槽位是编译期静态填充，一个函数都没有就永远为空；Lua 的槽位是运行期按脚本探测结果逐个挂载，脚本定义了才有。由此 `sysbench cpu prepare` 被拒是一个编译期事实，而某个 Lua 脚本 `prepare` 被拒说明这个脚本根本没写全局 `prepare`——排障时先分清你面对的是哪张表。

fileio 是内置测试里唯一把两格都填满的例子：它同时给命令槽注册了建文件与删文件的实现，又给 `ops` 注册预检钩子。所以 fileio 面对的局面比别的内置测试复杂一层，下一节细说。

### 第五步：run 是唯一不用命令槽的一条路

`run` 分支只有一行有效代码：`rc` 由 `run_test` 的返回值映射成退出码（非零失败、零成功）。它不查 `builtin_cmds.run` 那个死槽，不问测试实现没实现 `run`——能走到这里说明测试对象已经被找到，压测主循环直接开跑。理解这点就理解了全页的骨架不对称：另三条命令是"测试实现了才放行"，`run` 是"测试存在就放行"，因为 `run_test` 自己就是主程序提供的外壳，测试只需填事件生成与执行两格钩子就能跑。

`run_test` 内部的顺序是这一页的信息密度最高的一段，拆成四拍看：

- **拍前**：调 `ops.init`（失败即返），打测试模式，然后把三个执行计时器全部初始化清零。
- **拍二**：调 `ops.prepare`。这就是 `run` 内部那个同名钩子——它运行在计时器已初始化、线程还没起的窗口里。fileio 在这里校验预置文件齐不齐、够不够大，不齐就警告并失败，不会带着缺失的文件起线程。
- **拍三**：起后台线程与工作线程，过屏障开始计时，跑事件循环，直到事件数或时长到限或全局错误置位。
- **拍四**：停三个计时器、把周期报表开关清零、打一句 Done，然后调 `ops.cleanup`，最后才取消后台线程、打累计报表、毁执行互斥锁、调 `ops.done`，以全局错误标志的真假决定整场成败。

## 一次操作里数据怎么变

把同一测试的三条命令摆在一起，只看三样东西：定时器、工作线程、命令槽返回值，差异就一目了然。

| 维度 | `prepare` 命令 | `run` 命令 | `cleanup` 命令 |
|---|---|---|---|
| 计时器 | 不初始化（未进 `run_test`） | 进 `run_test` 后初始化三只，起跑时启动 | 不初始化 |
| 线程 | 无（除非自定义并行） | 工作线程加按需后台线程，过屏障起跑 | 无（除非自定义并行） |
| 调用对象 | `builtin_cmds.prepare` 一次 | `ops.init`→`ops.prepare`→事件循环→`ops.cleanup`→`ops.done` | `builtin_cmds.cleanup` 一次 |
| 槽为空时 | 报错退出、失败码 | `builtin_cmds.run` 不查；`ops` 空钩子跳过 | 报错退出、失败码 |
| 耗时进报表 | 不进（独立进程，无报表） | 执行计时器覆盖事件期，`ops.prepare` 在计时器启动之前不计入样本 | 不进 |

<figure class="wiki-viz" data-viz="a03-prepare-vs-run" data-kind="state-diff" data-title="prepare 命令与 run 命令下计时器和线程状态的差异"></figure>

四点细节把上表钉死：

**第一，耗时不进报表不是因为"跳过计时"，而是因为它们根本不在同一个进程里。** `prepare` 慢也好快也好，都发生在另一个进程的一次性函数调用里，那个进程退出时不打任何压测报表。`run` 进程的执行计时器只覆盖自己的事件循环窗口，`ops.prepare` 那一次预检发生在计时器初始化清零之后、计时启动之前，连样本都算不上。

**第二，`run` 内部的 `ops.cleanup` 在停表之后。** 代码顺序是三个计时器先停、周期报表开关清零、打 Done，再调 `ops.cleanup`。所以报表口径上这一步的耗时既不在执行时间里、也不会被随后（且仅当全局无错误时）打印的累计报表吸收。文件头对 `ops.cleanup` 写的是"线程退出后、计时器停表前调用"——那句注释与代码相反，真实顺序以停表在前为准，写脚本的人若在 `ops.cleanup` 里假定计时器还在跑，就会读到已经冻结的旧值。

**第三，`ops.cleanup` 失败会短路掉后续收尾。** `run_test` 在 `ops.cleanup` 非零时直接返回，那之后本来要做的取消报表线程、取消事件生成线程、取消检查点线程、打累计报表、毁互斥锁、调 `ops.done` 全部跳过。这与一般"先收尾再看错误"的直觉相反——这里清理钩子本身失败，等于收尾流程的后半段被一刀切断。

**第四，`ops.done` 的返回值被丢弃。** 它被调用但结果无人接，整场压测的成败只看全局错误标志一个布尔量。所以测试的 `done` 钩子里把事办砸了（比如关文件失败），退出码不会因此变红，除非它顺手把全局错误标志置了位。

### 换成 fileio 的 prepare 再 run 会怎样

fileio 同时占齐了两层：命令槽负责单次进程的建文件与删文件，`ops` 负责压测进程内的预检与关闭。于是 `fileio prepare` 是真建文件，`fileio run` 时 `ops.prepare` 是真校验——文件不存在就警告"你忘了跑 prepare 吗"，文件大小与本次参数对不上就报期望与实际两个数值和一句"参数是不是和 prepare 时不一致"的提示，然后整场在起线程之前就失败了。反过来说，对 cpu 这类没有命令槽也没有文件依赖的测试，`prepare` 命令被拒是必然的，它的 `run` 里 `ops.prepare` 又是空槽直接跳过，两个"prepare"对它而言一个不存在、一个是空转——这正是同名钩子的语义分层：存在性由命令槽决定，看管性由 `ops` 钩子决定，两个层面互不承诺。

### 换成自定义 warmup 与并行 prepare 会怎样

OLTP 脚本登记了 `warmup` 和别名 `prewarm`，走自定义通道且标着并行。`sb_lua_call_custom_command` 先问并行标志：标了并行且线程数大于一，就按线程数起一组工作线程，每个线程建自己的解释器状态后执行同一个命令函数，最后逐一汇合；否则就在全局解释器上单线程执行。`cmd_prepare` 按"线程号对总表数取模步进"的式子分表建表——线程数必须小于表数才有意义，表数是一时分不完就剩线程空转。并行通道有个隐蔽点：工作线程里命令的返回值被直接丢弃，汇合时收到的只是线程创建或汇合本身的成败——某个线程的建表在 Lua 层报错，只会留下日志里的一句致命错误，进程退出码不一定变红。脚本作者若想让并行 `prepare` 的失败如实传到退出码，需要在命令函数里绕行，或干脆不标并行。

<figure class="wiki-viz" data-viz="a03-custom-command" data-kind="sequence-diagram" data-title="自定义命令从 command_defined 查询到并行分发再到 call_command 的往返"></figure>

## 关键取舍

### 取舍一：run 不走命令槽，直接进 run_test

放弃的是"所有命令在结构上对称"的整齐：命令槽表明明有四格，却只用三格，`run` 格成了一个从未接线的死字段，后来读代码的人必须回头查分派行才知道它是死的。换过来若让 `run` 也走命令槽，`main` 的四条路会对称得多，但每个测试都必须自己实现一遍起线程、屏障、计时的外壳——而这恰恰是主程序最想替测试代劳的部分：事件循环外壳有几百行，真正的测试差异只有事件生成与执行两格钩子。**用一张表的一个死槽位，换掉每个测试复制一遍主循环外壳**，代价只是结构体设计上留了个空位，还是值得的。

### 取舍二：自定义命令排在最前面，夺走字面量名字

放弃的是字面量命令的稳定性：脚本登记了 `prepare`，内置的 `prepare` 语义就被替换且无从恢复，排障时光看命令行分不清这条 `prepare` 到底走哪条通道。换过来若把自定义查询放到字面量比对之后，脚本就永远抢不到 `prepare` 这个名字，OLTP 那种"公共脚本整体接管建表逻辑、按线程分表并行"的能力就无处安放，脚本作者只能改走全局 `prepare` 函数那条命令槽通道——而那条通道是单线程的，并行建表也就没了。**用一次性的优先级让位，换掉脚本层对命令面的完全掌控**，代价是字面量命令的含义不再全局一致、只在所加载的脚本上下文里才有确定答案。

### 取舍三：help 命令做三级回退，且失败方式不统一

放弃的是失败形态的一致性：前两级回退是友好降级，第三级却是直接裸退、跳过统一收尾释放，进程状态收尾的一致性就此破了个口。换过来若让 `help` 也像 `prepare` 一样判空即拒，很多没有 help 槽的内置测试（cpu 就是）敲 `help` 就只能得到一句拒绝，看不到自己唯一的那条选项是什么——而对使用者来说"能列出选项"恰好是 `help` 最有用的部分。**用一级友好降级换掉无用的一句拒绝**，代价是实现上多了一个裸退分支和几处容易被后来者误读的控制流。

### 取舍四：三条一次性命令各自一个进程，不做常驻状态机

放弃的是进程内状态带来的便利：`prepare` 建完的上下文（如已打开的连接、已分配的缓冲）随进程一起死掉，`run` 进程要从零重新解析、重新连接、重新准备语句。换过来若做成一个常驻进程用内部状态机切换 prepare 与 run 阶段，`run` 就能直接复用 `prepare` 留下的连接与语句——听起来省事，但压测的计时边界会被"prepare 还没退干净就开始计样本"这类交叠污染，测不准；而且每场压测动辄跑十几分钟，常驻进程的内存与句柄管理成本远高于重启进程一次。**用进程边界换掉计时边界的干净与实现的心智负担**，代价是每次命令都要重走一遍加载与解析。

## 边界与常见误解

**误解一：以为 `builtin_cmds.run` 会在 `run` 命令时被调用。** 不会。全仓没有任何地方给这格赋值，分派代码里也没有一行读它。`run` 只认内部 `run_test` 函数；你若在测试定义里填了这个槽位想劫持压测入口，结果是填了等于没填。想影响压测入口只能填 `ops` 里的钩子。

**误解二：以为 `run` 内部的 `ops.prepare` 就是 `prepare` 命令的实现。** 不全是。两者同名同形，但调用点、判空语义、时机全不同：命令槽版是进程级建表建文件、槽空则报错拒绝；`ops` 版是计时器初始化之后、线程启动之前的一次预检、槽空则跳过。Lua 测试更只有前者，`run` 里那次 `ops.prepare` 对 Lua 脚本永远是空转。fileio 把两版都实现了，所以它能"命令时真建、run 时真验"，别的测试两版的缺席方式各不相同。

**误解三：以为敲 `help` 没实现就会友好打印"无帮助"然后成功。** 分三种：有槽调槽，无槽但有选项表就打印选项，均成功；两者皆无时才报错而且是裸退失败，统一释放都跳过。更常见的情况是把全局 `--help` 标志和 `<测试名> help` 命令混为一谈——前者在解析期就返回、压根不进分派，后者才是走这页三级回退的那条。

**误解四：以为命令名写错会回退到 `run` 或至少给个猜测。** 精确匹配、匹配不上就是 `Unknown command` 失败退出，没有建议、没有默认。唯一能让"任意名字"合法的是 Lua 脚本在自己的命令表里登记它——那不是容错，是脚本扩展了命令面。

**误解五：以为 `prepare` 耗时会被算进压测吞吐，或者反过来 `run` 的报表包含建表时间。** 都不会。它们是两个进程，执行计时器只存在于 `run` 进程里且覆盖的是事件循环窗口。`ops.prepare` 的那一次预检发生在计时器初始化清零之后、启动之前，连边都不沾。

**误解六：以为 `ops.cleanup` 在停表之前调用（文件头注释如此写）。** 代码是三个计时器先停表、清周期报表开关、打 Done，然后才调 `ops.cleanup`。注释与代码相反，运行时以代码为准——在该钩子里读执行计时器只能读到冻结值。

**误解七：以为缺命令的内置测试和缺命令的 Lua 脚本遭遇相同。** 内置测试缺命令名是直接失败退出；Lua 脚本缺命令名是加载完即成功返回，顶层代码的副作用已经发生。同一条"忘写命令"的命令行，两种测试一个红一个绿，判据不在命令本身而在测试类型。

**误解八：以为脚本登记自定义 `prepare` 后，命令槽的 `prepare` 仍是兜底。** 自定义查询排在字面量比对之前，登记命中就整条接管，命令槽一次都不会被 consult。若登记的函数在 Lua 里抛错，报错路径走的是自定义通道的 `call_command` 错误处理，和命令槽那条 `execute_command` 的报错文案是两套东西。

**误解九：以为文件头里 `ops.prepare` 写"计时器启动后调用"是虚构的。** 这条与代码一致（初始化在前、调用在中间、线程启动在后），只是它对 `ops.cleanup` 那句写反了。两句注释一真一假，这正是逐字回源码核对的价值——不能整份采信，也不能整份推翻。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/sysbench.c` | `main` | 前置门槛、自定义查询、四路分派与 `end` 收尾段全集 |
| `src/sysbench.c` | `run_test` | 唯一压测入口：`ops.init`、计时器初始化、`ops.prepare`、线程与屏障、`ops.cleanup`、`ops.done` 的全顺序 |
| `src/sysbench.c` | `print_help` | 全局 `--help` 标志的输出：命令清单、四批选项、编译内测试名单 |
| `src/sysbench.c` | `sb_print_test_options` | `help` 第二级回退的选项打印入口，靠 `current_test` 取表 |
| `src/sysbench.c` | `current_test` | 分派前落定的当前测试指针，选项打印与后续路径共用 |
| `src/sysbench.h` | `sb_builtin_cmds_t` | 四格命令槽表，`run` 格无人赋值无人读取 |
| `src/sysbench.h` | `sb_operations_t` | 事件钩子表；`prepare` 与 `cleanup` 与命令槽同名但时机判空全不同 |
| `src/sysbench.h` | `sb_globals_t` | `testname` 与 `cmdname` 两个全局字符串字段 |
| `src/sb_lua.c` | `sb_load_lua` | 探测顶层 `prepare`/`cleanup`/`help` 并挂命令槽、整表赋值 `lua_ops` |
| `src/sb_lua.c` | `sb_lua_cmd_prepare` | Lua 命令槽转发到脚本全局 `prepare` 函数 |
| `src/sb_lua.c` | `sb_lua_cmd_cleanup` | Lua 命令槽转发到脚本全局 `cleanup` 函数 |
| `src/sb_lua.c` | `sb_lua_cmd_help` | Lua 命令槽转发到脚本全局 `help` 函数 |
| `src/sb_lua.c` | `execute_command` | 命令槽通路的执行体：先导出选项再零参 `pcall` |
| `src/sb_lua.c` | `sb_lua_custom_command_defined` | 问 `sysbench.cmdline.commands` 表里有无该名字 |
| `src/sb_lua.c` | `sb_lua_call_custom_command` | 自定义通道入口：判并行则起工作线程组，否则单线程直调 |
| `src/lua/internal/sysbench.cmdline.lua` | `command_defined` | 命令表命中判据：表非空且第一项非空 |
| `src/lua/internal/sysbench.cmdline.lua` | `command_parallel` | 并行判据：第二项等于 `PARALLEL_COMMAND` |
| `src/lua/internal/sysbench.cmdline.lua` | `call_command` | 按名取函数执行并把返回值归一成成败真值 |
| `src/lua/oltp_common.lua` | `cmd_prepare` | 并行建表命令体：按取模步进分表 |
| `src/lua/oltp_common.lua` | `cmd_warmup` | 预热命令体（`warmup`/`prewarm`），同样登记为并行 |
| `src/tests/fileio/sb_fileio.c` | `fileio_test` | 唯一同时填满两层 prepare/cleanup 的内置测试定义 |
| `src/tests/fileio/sb_fileio.c` | `file_cmd_prepare` | fileio 的命令槽版 prepare：真建文件 |
| `src/tests/fileio/sb_fileio.c` | `file_cmd_cleanup` | fileio 的命令槽版 cleanup：真删文件 |
| `src/tests/fileio/sb_fileio.c` | `file_prepare` | fileio 的 `ops` 版 prepare：起线程前校验预置文件 |

## 参考

- [sysbench 官方仓库](https://github.com/akopytov/sysbench)：`src/sysbench.c` 里 `main` 的分派段与 `run_test` 的四拍顺序是本页全部结论的出处。
- [sysbench README：使用方法](https://github.com/akopytov/sysbench/blob/master/README.md)：prepare、run、cleanup 三段动线的用户视角说明，可与源码里的判空与分派逻辑对照阅读。
- [sysbench 自定义命令相关测试（t 目录）](https://github.com/akopytov/sysbench/tree/master/t)：命令行级的可执行用例，覆盖未知命令、缺命令与自定义命令的实际行为。

## 与主核 / AI 的关系

主核的动线是单进程常驻：起服务、等请求、关服务，命令面只有一个"起"和"停"。sysbench 这页的分派设计给了三条可迁的工程参照：

1. **同名钩子要把调用点和判空语义一起写清，不能只看名字。** `prepare` 在这页出现两次（命令槽与 `ops` 钩子），签名相同、语义全异，靠名字猜必然错。给主核设计插件钩子时，钩子名若会被两个层面复用，要把"谁调、判空算不算错、时机在哪两步中间"写进接口文档，而不是只留一个函数名。
2. **扩展点要排在字面量之前并留痕。** 自定义命令排在最前让脚本夺走了 `prepare` 名字——这是刻意设计而非疏漏，但全程无日志留痕，排障成本很高。做 agent 工具的命令面扩展时同理：允许使用者注册同名覆盖命令没有原罪，缺的是"这次走的是覆盖通道"的一行日志。
3. **进程边界是最干净的状态隔离。** 三条命令三个进程，状态只经外部介质（数据库与文件）传递，计时边界天然不被建表耗时污染。对照主核里"同一进程内 warmup 与正式计时"的老问题，隔离优先于复用——复用连接的省事，远抵不过边界含糊带来的报表失真。
4. **失败形态也是接口。** 同一页里有裸退、跳收尾段和正常收尾三种失败出口，行为差异对使用者不可见、对排障致命。设计命令分派时把每条失败出口的收尾动作写成一张表再实现，不要让控制流的偶然决定资源的释放范围。
