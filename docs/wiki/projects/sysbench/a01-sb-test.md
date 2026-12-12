---
project: sysbench
feature: sb-test
title: 测试注册表与 sb_test 操作槽
page_type: feature
schema_version: 2
refs:
  - path: src/sysbench.h
    symbols: [sb_test_t, sb_operations_t, sb_builtin_cmds_t, sb_event_t]
  - path: src/sysbench.c
    symbols: [register_tests, find_test, run_test, thread_run, worker_thread, current_test]
  - path: src/sb_list.h
    symbols: [sb_list_item_t, SB_LIST_ADD_TAIL, SB_LIST_FOR_EACH, SB_LIST_ENTRY]
  - path: src/tests/cpu/sb_cpu.c
    symbols: [cpu_test, register_test_cpu, cpu_next_event, cpu_execute_event]
  - path: src/sb_lua.c
    symbols: [sb_load_lua, lua_ops, sbtest, sb_lua_op_thread_run]
---

# 测试注册表与 sb_test 操作槽

## 先讲个场景

你在命令行敲 `sysbench cpu run`，几千毫秒后屏幕上出现 `events per second`。中途你换成 `sysbench fileio prepare`，它去建测试文件而不是压 CPU；再换成 `sysbench oltp_read_write run`，它连数据库跑事务。三个命令长得一模一样：第一个位置是名字，第二个位置是动作。程序没有 if-else 分支表去猜「cpu 该干什么、fileio 该干什么」，也没有一份写死的字符串到函数名的映射。

真正让人困惑的地方在于：**你写的那个名字，从头到尾只被 `strcmp` 比过一次**。`find_test` 拿着 `"cpu"` 沿着一条链表走，比对每个节点的 `sname`，命中就返回一个指针。这个指针里装的是十二个函数指针加一张四格的命令表，此后所有分派都是「取第几个字段、看是不是 NULL、调用」。名字在完成这次查找之后就被彻底丢弃，事件循环里再也看不到 `"cpu"` 这个字符串。

第二件让人困惑的事：`sysbench --help` 打印的「Compiled-in tests」一共五行，`fileio`、`cpu`、`memory`、`threads`、`mutex`。可是 `register_tests` 里明明有七个调用——还有 `db_register()` 和 `sb_rand_register()`。为什么这两个不在列表里？它们注册的东西去哪了？

第三件：`cpu` 这个测试只填了十二个槽里的六个，`prepare`、`thread_init`、`thread_run` 全是 NULL。那主程序凭什么敢在这些槽位是空的情况下照样跑完一次压测？是靠某个 `if` 兜住了，还是靠槽位本身有语义——空表示「用默认实现」，而不是「不支持」？这两种解释听起来都成立，但代码只支持其中一种。

这一页要讲的就是这条链表和这张函数表：为什么注册只往一条链表尾部追加、为什么取回对象要用 `offsetof` 反算指针、为什么十二个槽里有几个可以空着、空着时谁替它干活，以及一个藏在结构体里、声明了却从来没人调用的字段。看懂之后你会明白 sysbench 为什么能只用一份主循环同时驱动 C 写死的基准和 Lua 脚本，也能明白「新增一个内置测试要改几处代码」这个问题的真实答案是「一处，外加一次链接」。

## 一句话职责

`sb_test_t` 是把「一个基准测试」压缩成纯数据的契约：两个名字（`sname` 短名、`lname` 长描述）、一张十二格的操作表 `sb_operations_t`、一张四格的命令表 `sb_builtin_cmds_t`、一份自己的命令行参数表 `args`，以及一个链表节点 `listitem`；`register_tests` 把五个内置测试各自静态定义的这个结构体挂进全局链表 `tests`，`find_test` 用 `strcmp` 按 `sname` 线性查一次，主程序拿到的指针此后就是唯一的分派依据。

## 机制是什么

### 它解决什么

三个具体问题。

**第一，让「测试」成为可枚举的运行时对象，而不是编译期的分支。** 如果要支持「在命令行上写名字就执行对应逻辑」，有两种做法：写成 `if (strcmp(name, "cpu") == 0) cpu_run(); else if (...)` 的长链，或者把每个测试做成一个自描述的结构体，注册进容器。前者每加一个测试就要改主程序，后者不用。sysbench 选后者：`print_help` 遍历同一条链表就能打印出「有哪些测试」，`find_test` 遍历同一条链表就能定位测试，两条路径共用一份数据。

**第二，把「一个测试要提供哪些能力」变成编译期可检查的接口。** 十二个槽位每一个都有明确的函数签名（`sb_op_init`、`sb_op_next_event` 等一整套 typedef），填错类型会在编译期报错，而不是运行期崩溃。`sb_operations_t` 的设计意图是：**新增一个内置测试不需要改主循环一行代码**，只需要定义一个 `sb_test_t` 静态变量、写几个符合签名的函数、写一个 `register_test_xxx` 把节点挂进链表。

**第三，让「C 写死的测试」和「Lua 脚本」共享同一个外壳。** 主程序的 `run_test`、`worker_thread`、报表线程全都只认 `sb_test_t *`，不关心背后是 C 函数还是 Lua 解释器。Lua 脚本被 `sb_load_lua` 包装成一个 `sb_test_t`（一个叫 `sbtest` 的全局静态变量），它的 `ops` 指向一组「调用 Lua 全局函数」的 C 函数。于是 `run_test` 里那些 `test->ops.init()` 的调用，对内置测试是直调 C，对脚本是跨进解释器——主程序完全不知道区别。

### 它不解决什么

**它不解决「同一时刻跑多个测试」。** `tests` 是一条全局链表，但 `current_test` 也是全局单例，`run_test` 一次只处理一个。程序没有「组合测试」的概念，`oltp_read_write` 这种看起来是组合的东西，实际是一个 Lua 脚本内部按顺序调几个语句，对外仍然是一个 `sb_test_t`。

**它不解决「测试之间的依赖与顺序」。** 链表的顺序只影响 `--help` 的打印顺序和 `find_test` 在重名时的优先级，没有任何「A 必须先于 B」的语义。五个内置测试彼此完全独立，拉起哪个都不影响别的。

**它不解决「插件式动态加载」。** 注册发生在 `main` 开头，是编译期决定的七个固定调用，没有 `dlopen`、没有目录扫描、没有配置文件声明。想加测试只能改 `register_tests` 并重新编译。

**它不解决「参数校验」。** `args` 只是一张参数表，注册进去之后由 `sb_options` 统一解析，`sb_test_t` 本身不校验任何值的合法性——`--cpu-max-prime=0` 能通过解析，要在 `cpu_init` 里才被拦下。

### 上下游是谁

- **上游**：五个 `register_test_xxx(sb_list_t *tests)` 函数，各自把模块内一个 `static sb_test_t` 的 `listitem` 成员挂到尾插链表上；`db_register()` 与 `sb_rand_register()` 虽然也在 `register_tests` 里被调用，但它们不碰 `tests` 链表——前者把数据库驱动挂进另一条 `drivers` 链表并注册 db 相关选项，后者只注册随机数相关选项。这就是「七个调用、五个测试」的来历。
- **下游**：`find_test` 按 `sname` 查找；`print_help` 遍历打印 `sname - lname`；`run_test` 依次调用 `init`、`prepare`、`thread_run`（或默认循环）、`cleanup`、`done`；`worker_thread` 用 `ops.thread_init`、`ops.thread_run` 或默认 `thread_run`、`ops.thread_done`；两个报表路径用 `ops.report_intermediate` 与 `ops.report_cumulative`，为空时退回默认实现。
- **邻居**：`sb_options` 提供 `args` 的注册与取值；`sb_lua` 提供另一条「构造 `sb_test_t`」的路径；`sb_thread` 提供线程创建，但不认识 `sb_test_t`。

<figure class="wiki-viz" data-viz="sb-test-arch" data-kind="arch-layers" data-title="主程序、测试注册表与 op 表的三层依赖：主程序只认 sb_test_t* 与 ops 函数指针"></figure>

## 数据结构长什么样

### sb_test_t 的六个字段

`sb_test_t` 在头文件里只有六行，但每一行的位置都有理由：

| 字段 | 类型 | x86-64 偏移 | 宽度 | 谁写它 |
|---|---|---|---|---|
| `sname` | `const char *` | 0 | 8 | 测试自己静态初始化 |
| `lname` | `const char *` | 8 | 8 | 测试自己静态初始化 |
| `ops` | `sb_operations_t` | 16 | 96 | 静态初始化，个别测试在 init 里改 |
| `builtin_cmds` | `sb_builtin_cmds_t` | 112 | 32 | 静态初始化 |
| `args` | `sb_arg_t *` | 144 | 8 | 静态初始化 |
| `listitem` | `sb_list_item_t` | 152 | 16 | `register_test_xxx` 写 |

总计 168 字节，无内部 padding（每个字段起始偏移都是 8 的倍数，`ops` 与 `builtin_cmds` 内部全是函数指针，也全是 8 字节对齐）。

`sname` 与 `lname` 分成两个字段而不是一个，是因为它们服务于两条完全不同的路径：`sname` 只用于 `strcmp` 匹配，必须短、必须唯一、必须和命令行上敲的字符逐字节相同；`lname` 只用于 `--help` 打印，可以带空格、可以长、不参与任何判断。把两者合成一个字段会导致「要么帮助信息难看，要么命令行上要敲一句话」。

`listitem` 放在**最后一个字段**是一个可以直接观察到的约定：`SB_LIST_ENTRY(ptr, sb_test_t, listitem)` 宏展开成 `(sb_test_t *)((char *)(ptr) - offsetof(sb_test_t, listitem))`——先算 `listitem` 在结构体里的偏移，再用节点地址减去这个偏移，得到宿主结构体地址。所以「`listitem` 在哪」这件事被 `offsetof` 精确编码了，它不需要是最后一个字段，只要编译器算得出偏移。放在最后只是观感上的整洁。

一个关键细节：`register_test_xxx` 挂进链表的是 `&cpu_test.listitem`，**不是 `&cpu_test`**。链表里流动的永远是指向 `listitem` 成员的指针，取回宿主对象是每次迭代时现算的。这就是为什么 `find_test` 循环体里第一行是 `test = SB_LIST_ENTRY(pos, sb_test_t, listitem);`，而比较发生在下一行。

### sb_operations_t 的十二个槽

操作表十二个字段全是函数指针，顺序即声明顺序：

| # | 字段 | 签名要点 | 调用点 | 可空 |
|---|---|---|---|---|
| 1 | `init` | `int(void)` | `run_test` 最开头 | 是 |
| 2 | `prepare` | `int(void)` | 定时器初始化之后、起线程之前 | 是 |
| 3 | `thread_init` | `int(int thread_id)` | `worker_thread` 里，屏障之前 | 是 |
| 4 | `print_mode` | `void(void)` | `print_run_mode` 末尾 | 是 |
| 5 | `next_event` | `sb_event_t(int thread_id)` | 默认 `thread_run` 循环内 | 是（但循环会崩） |
| 6 | `execute_event` | `int(sb_event_t *, int)` | 默认 `thread_run` 循环内 | 是（同上） |
| 7 | `report_intermediate` | `void(sb_stat_t *)` | `report_intermediate` | 是，空则用默认 |
| 8 | `report_cumulative` | `void(sb_stat_t *)` | `report_cumulative` | 是，空则用默认 |
| 9 | `thread_run` | `int(int thread_id)` | `worker_thread` | 是，空则用默认循环 |
| 10 | `thread_done` | `int(int thread_id)` | `worker_thread` 收尾 | 是 |
| 11 | `cleanup` | `int(void)` | `run_test` 停表之后 | 是 |
| 12 | `done` | `int(void)` | `run_test` 最末尾 | 是 |

「可空」这一列有两种完全不同的含义，混起来读就会读错代码：

- **其余十个槽**都是「可选钩子」，主程序一律先判 NULL：`init`、`prepare`、`thread_init`、`cleanup` 是 `x != NULL && x(...) != 0` 的两段式（返回非零即整体失败），`print_mode`、`thread_run`、`thread_done`、两个报表、`done` 是单层 `if (x != NULL)`。为空就整段跳过，语义是「这个测试没有这个阶段」。
- **只有第 5、6 号**是「默认路径上的必需品」：默认 `thread_run` 循环无条件调用 `test->ops.next_event(...)` 与 `test->ops.execute_event(...)`，不做 NULL 检查。为空会直接跳空指针。所以「可空」只对填了第 9 号槽的测试成立——Lua 脚本填了 `thread_run`，压根不走默认循环，于是第 5、6 号空着毫无问题；`cpu` 没填 `thread_run`，就必须填第 5、6 号。

这个不对称是整个结构里最容易被误读的地方。它不是设计缺陷，而是「默认实现」与「自定义实现」二选一的直接后果：第 9 号槽有值意味着测试自带主循环，默认循环里的两个依赖自然被绕过。

第 4 号 `print_mode` 位置也很怪：它夹在 `thread_init` 和 `next_event` 中间，但它跟线程毫无关系，只是「打印一下本次运行的参数」这一个动作。位置纯属历史堆积，不影响语义（全部是具名初始化的 `.field = func`，顺序无关）。

### sb_builtin_cmds_t 的四格与一格死字段

命令表只有四个字段：`help`、`prepare`、`run`、`cleanup`，签名都是 `int(void)`（`sb_builtin_cmd_func_t`）。

主程序真正读的只有三个：`help`、`prepare`、`cleanup`。第四个 `run` **在整个仓里没有任何读取点**——`main` 里遇到 `run` 这个 cmdname 时走的是 `run_test(test)`，而不是 `test->builtin_cmds.run()`。也就是说这个字段声明了、占 8 字节、可以被初始化，但永远不会被调用。这是一个真实存在的死字段，不是「留待将来」的钩子——因为 `run_test` 已经承担了它的语义，两者会冲突。

命令表与操作表是两条独立通道，这个分工要看清：**`builtin_cmds` 只在 `main` 的命令分派处被读一次，`ops` 只在运行期被读**。`fileio` 的 `prepare` 出现在两张表里、指向两个不同函数：`builtin_cmds.prepare` 是 `file_cmd_prepare`（建文件），`ops.prepare` 是 `file_prepare`（真正写数据）。前者是「`sysbench fileio prepare` 这条命令」，后者是「`sysbench fileio run` 内部、线程起来之前的准备阶段」——同名不同物，这是理解 sysbench 生命周期最容易踩的坑。

<figure class="wiki-viz" data-viz="sb-test-struct" data-kind="struct-layout" data-title="sb_test_t 的 168 字节：sname/lname 在前、ops 与 builtin_cmds 是两张独立函数表、listitem 供 offsetof 反算"></figure>

### sb_list_item_t 与链表哨兵

链表节点只有两个指针：`next_p` 与 `prev_p`。`sb_list_t` 就是 `sb_list_item_t` 的 typedef——**头节点与普通节点同型**，靠「`next_p` 指回自己」表示空表。`tests` 这个全局变量的类型是 `sb_list_t`，它在 `register_tests` 的第一行被 `SB_LIST_INIT(&tests)` 初始化成自环。

这个设计带来一个直接后果：遍历的终止条件是 `pos != &tests`，而不是 `pos != NULL`。`SB_LIST_FOR_EACH(pos, &tests)` 展开成 `for (pos = (&tests)->next_p; pos != &tests; pos = pos->next_p)`。所以头节点**不是**一个 `sb_test_t`，不能对它做 `SB_LIST_ENTRY`；一旦链表为空，第一次判断就退出，循环体一次都不执行。

`SB_LIST_ADD_TAIL` 写四个指针：新节点的 `prev_p` 指向原尾、`next_p` 指向头、头的 `prev_p` 指向新节点、原尾的 `next_p` 指向新节点。尾插意味着注册顺序 == 遍历顺序 == `--help` 打印顺序。这里有一个 `do { ... } while (0);` 后面多了一个分号的写法，在 `if` 无花括号的场合会变成一个空语句——不影响本项目（所有调用都独占一行），但作为宏的书写习惯值得留意。

## 怎么实现的

### 第一步：五个模块各自静态定义一个 sb_test_t

以 `cpu` 为例，它在自己文件里定义一个 `static sb_test_t cpu_test`，用指定初始化器只填关心的字段：

```c
static sb_test_t cpu_test =
{
  .sname = "cpu",
  .lname = "CPU performance test",
  .ops = {
    .init = cpu_init,
    .print_mode = cpu_print_mode,
    .next_event = cpu_next_event,
    .execute_event = cpu_execute_event,
    .report_cumulative = cpu_report_cumulative,
    .done = cpu_done
  },
  .args = cpu_args
};
```

六个槽有值、六个槽为零。没被点名的字段由 C 的静态初始化规则补零，所以 `builtin_cmds` 整张表是四个空指针，`ops.thread_run` 是空指针。零值在这里是有语义的「不提供」，而不是「忘了填」。

`memory` 测试稍微特殊：它在 `memory_init` 里**运行期改写自己的操作表**，按 `--memory-oper` 的取值把 `execute_event` 换成六个候选函数之一：

```c
switch (memory_oper) {
case SB_MEM_OP_NONE:
  memory_test.ops.execute_event =
    memory_access_rnd ? event_rnd_none : event_seq_none;
  break;
...
}
```

这段代码能生效，前提是**链表里存的是指向 `cpu_test` / `memory_test` 这些静态变量的指针，而不是结构体副本**。注册只写了 `listitem` 的四个指针，`ops` 仍然是那块静态存储；`memory_init` 改的是同一块内存，`find_test` 之后读到的自然是新值。如果注册时做了 `memcpy` 拷贝一份，这个赋值就会写进一个没人看的副本里。

### 第二步：register_test_xxx 只做一次尾插

五个注册函数的形态完全一致，都是三行：

```c
int register_test_cpu(sb_list_t * tests)
{
  SB_LIST_ADD_TAIL(&cpu_test.listitem, tests);

  return 0;
}
```

返回 0 是硬编码的——这五个函数没有任何失败路径。它们不分配内存、不打开文件、不检查重名，只是写四个指针。

### 第三步：register_tests 用加法汇总七个注册器

```c
static int register_tests(void)
{
  SB_LIST_INIT(&tests);

  return register_test_fileio(&tests)
    + register_test_cpu(&tests)
    + register_test_memory(&tests)
    + register_test_threads(&tests)
    + register_test_mutex(&tests)
    + db_register()
    + sb_rand_register()
    ;
}
```

两个细节值得盯住。

**加法而不是短路。** 七个调用全部无条件执行，即使第一个返回非零也不会跳过后面。返回值相加后由 `main` 判断非零即失败。因为五个 `register_test_xxx` 恒返回 0，实际能贡献非零的只有 `db_register` 与 `sb_rand_register`，而它们目前也恒返回 0——所以「Failed to register tests.」这条路在当前的代码里是不可达的。

**混编了两种语义。** 前五个的参数是 `&tests`，它们往测试链表里加节点；后两个没有参数，也不碰 `tests`：`db_register` 初始化的是另一条 `drivers` 链表并注册数据库选项，`sb_rand_register` 只调 `sb_register_arg_set(rand_args)` 注册随机数选项。写在同一串加法里纯粹是为了「启动时要做的注册动作」这一件事的清单完整性，读起来却像「七个测试注册器」。这就是 `--help` 只打印五行的原因。

注册之后链表的实际顺序是：`fileio` → `cpu` → `memory` → `threads` → `mutex`。

<figure class="wiki-viz" data-viz="sb-test-register-flow" data-kind="sequence-diagram" data-title="register_tests 逐个尾插到 find_test 线性查找的往返：五个测试进 tests 链表，db 与 rand 只注册选项"></figure>

### 第四步：find_test 线性扫描，只比 sname

```c
static sb_test_t *find_test(const char *name)
{
  sb_list_item_t *pos;
  sb_test_t      *test;

  SB_LIST_FOR_EACH(pos, &tests)
  {
    test = SB_LIST_ENTRY(pos, sb_test_t, listitem);
    if (!strcmp(test->sname, name))
      return test;
  }

  return NULL;
}
```

五条记录，最坏比五次字符串。用线性扫描而不是哈希表，理由很实在：注册数量是编译期常量且个位数，建哈希表的一次性成本比省下的比较更多。`strcmp` 而不是 `strncmp`、没有大小写折叠、没有前缀匹配——`cpu` 与 `CPU` 是两个不同的名字，`cp` 不会命中 `cpu`。

重名时的行为是「先注册的赢」：尾插保证先注册在前，`find_test` 命中即返回，后面的同名节点永远不会被找到。代码没有重名检查，所以这是一个静默的隐式优先级，而不是被显式维护的规则。

返回 `NULL` 不是错误——`main` 拿到 NULL 后会尝试把这个名字当成 Lua 脚本路径，交给 `sb_load_lua`。这条「内置优先、脚本兜底」的顺序就在 `find_test` 的返回值判断里：

```c
test = find_test(sb_globals.testname);
...
if (test == NULL)
{
  if ((test = sb_load_lua(sb_globals.testname)) == NULL)
    return EXIT_FAILURE;
  ...
}
```

所以一个叫 `cpu` 的 Lua 文件永远不会被加载，因为内置的 `cpu` 先命中了。

### 第五步：main 分流到命令表或 run_test

找到测试后，`main` 先把指针存进全局 `current_test`，解析测试专属参数，然后按 `cmdname` 分四路：`help` 走 `builtin_cmds.help`（为空时退回打印 `args`）、`prepare` 与 `cleanup` 分别要求对应的命令槽非空否则报错、`run` 直接调 `run_test(test)`，其余一律 `Unknown command`。

注意 `help` 的兜底：即使测试没实现 `help` 命令，只要它有自己的 `args` 表，就能打印出「`cpu` options:」加各选项说明。而 `prepare` 与 `cleanup` 没有这层兜底——槽为空就直接报「does not implement」，这是正确行为，因为「准备」这件事无法从参数表推导。

### 第六步：run_test 的顺序与 ops 槽的对应

`run_test` 里十二个槽的调用顺序是固定的：

```c
if (test->ops.init != NULL && test->ops.init() != 0) return 1;
print_run_mode(test);                      /* 内部调 ops.print_mode */
sb_timer_init(&sb_exec_timer);
if (test->ops.prepare != NULL && test->ops.prepare() != 0) return 1;
/* 起 worker / 报表 / 检查点 / 事件生成线程 */
if (sb_barrier_wait(&worker_barrier) < 0) return 1;   /* 回调里才 sb_timer_start */
if (sb_barrier_wait(&report_barrier) < 0) return 1;
sb_thread_join_workers();
sb_timer_stop(&sb_exec_timer);             /* 三个定时器都停 */
if (test->ops.cleanup != NULL && test->ops.cleanup() != 0) return 1;
report_cumulative();                       /* 内部调 ops.report_cumulative */
if (test->ops.done != NULL) (*(test->ops.done))();
```

头文件里对这两个槽的注释与代码**不一致**，而且是两处：

- 头文件写 `prepare` 是「called after timers start, but before thread execution」，但代码里 `sb_timer_init` 只做复位，真正的 `sb_timer_start` 在 `threads_started_callback` 里、由所有工作线程到齐后的屏障触发。所以 `prepare` 实际运行在**计时开始之前**，它的耗时不计入 `time_total`。
- 头文件写 `cleanup` 是「called after exit from thread, but before timers stop」，但代码先 `sb_timer_stop` 三次、后调 `cleanup`。所以 `cleanup` 实际运行在**计时停止之后**，它的耗时同样不计入统计。

两条注释都把顺序说反了。按注释去理解，你会以为 `prepare` 的建表时间被算进 QPS 分母；实际不会。这个差异不影响正确性（不计入反而是想要的），但会影响阅读者对「时间花在哪」的判断。

### 第七步：worker_thread 从全局拿 test，不走参数

工作线程的入口参数只有 `sb_thread_ctxt_t *`（两个字段：`pthread_t thread` 加 `unsigned int id`），它拿不到 `sb_test_t`。所以线程内第一件事是读全局：

```c
sb_test_t * const test = current_test;
```

`const` 修饰的是指针本身（不能改 `test` 指向），不是指向的内容。这个全局读取发生在所有线程都创建完之后、屏障之前，而 `current_test` 在 `main` 里早就写好了，所以没有竞争。

然后按三档决定跑哪个循环：

```c
if (test->ops.thread_run != NULL)
  rc = test->ops.thread_run(thread_id);
else
  rc = thread_run(test, thread_id);
```

第三档是 `thread_init`：非空则先调，失败就 `sb_globals.error = 1` 并把屏障走一遍以免主线程永久阻塞，然后直接返回。`thread_done` 只在 `rc == 0` 时被调用——事件循环返回非零意味着这个线程是异常退出，此时不做收尾。

### 第八步：默认循环与 Lua 覆盖的对照

默认 `thread_run` 是十一行：

```c
while (sb_more_events(thread_id) && rc == 0)
{
  event = test->ops.next_event(thread_id);
  if (event.type == SB_REQ_TYPE_NULL) break;
  sb_event_start(thread_id);
  rc = test->ops.execute_event(&event, thread_id);
  sb_event_stop(thread_id);
}
```

四个失败出口：`sb_more_events` 返回假（时间到、事件数到、全局错误、限流模式下队列异常）、`rc != 0`（执行失败）、`event.type == SB_REQ_TYPE_NULL`（测试主动说「没有更多事件」）、以及循环正常走完。

`next_event` 与 `execute_event` 拆成两个槽，是为了让「生成」与「执行」可以有不同的代价与不同的线程亲和性：`next_event` 返回一个 `sb_event_t` 结构体**按值传递**（含一个 `int type`、一个 `sb_test_t *test`、一个联合体），`execute_event` 拿到它的指针。`cpu` 的 `next_event` 只设 `type` 就返回，联合体成员未初始化；`cpu_execute_event` 里写了 `(void)r;`，明确表示不读请求体——两边对「请求体可以不初始化」这件事是心照不宣的。

Lua 走的是完全不同的路：`sb_load_lua` 先把 `sbtest.ops = lua_ops` 整表拷贝，再按脚本里是否定义了 `thread_run` 决定覆写第 9 号槽。`lua_ops` 静态填了 6 个槽（`init`、`thread_init`、`thread_done`、两个报表、`done`），第 5、6 号留空。一旦脚本定义了 `thread_run`（`internal/sysbench.lua` 里就定义了一个），第 9 号被换成 `sb_lua_op_thread_run`，那个函数只是 `lua_pcall` 到脚本里的 `thread_run`，而脚本那份循环自己调 `sb_more_events`、`sb_event_start`、`sb_event_stop` 三个 C 函数（通过 LuaJIT 的 FFI 直接调用），中间那段 `pcall(event, thread_id)` 就是「执行一个事件」。于是第 5、6 号槽空着也完全成立。

没有 `event()` 函数的脚本会在 `sb_lua_op_init` 里被拦下并报 `cannot find the event() function`——这是 `init` 槽的职责，而不是注册期的检查。

<figure class="wiki-viz" data-viz="sb-test-ops-matrix" data-kind="matrix-grid" data-title="五个内置测试与 Lua 脚本在 12 个 ops 槽上的填法对照：谁走默认循环、谁自带 thread_run"></figure>

## 一次操作里数据怎么变

拿 `sysbench cpu run --threads=2` 走一遍。页大小、库大小之类无关变量全部略去，只看 `tests` 链表与 `current_test`。

| 步 | 动作 | tests 链表 | current_test | 谁在跑 |
|---|---|---|---|---|
| 0 | 进程启动 | 未初始化（零值） | NULL | main |
| 1 | `register_tests` 首行 `SB_LIST_INIT(&tests)` | 自环、空 | NULL | main |
| 2 | `register_test_fileio` 尾插 | fileio | NULL | main |
| 3 | `register_test_cpu` 尾插 | fileio→cpu | NULL | main |
| 4 | `register_test_memory` / `threads` / `mutex` 尾插 | 五个节点 | NULL | main |
| 5 | `db_register` / `sb_rand_register` | 五个节点（不变） | NULL | main |
| 6 | `parse_general_arguments` 认出 testname=cpu、cmdname=run | 五个节点 | NULL | main |
| 7 | `find_test("cpu")` 走到第二个节点命中 | 五个节点 | NULL | main |
| 8 | `current_test = test` | 五个节点 | 指向 cpu_test | main |
| 9 | `parse_test_arguments` 注册 `cpu_args` 并解析 `--cpu-max-prime` | 五个节点 | cpu_test | main |
| 10 | cmdname 是 `run` → `run_test(test)` | 五个节点 | cpu_test | main |
| 11 | `ops.init` 即 `cpu_init` 读 `cpu-max-prime` | 五个节点 | cpu_test | main |
| 12 | `print_run_mode` → `ops.print_mode` 打印 CPU 模式 | 五个节点 | cpu_test | main |
| 13 | `ops.prepare` 为 NULL，整段跳过 | 五个节点 | cpu_test | main |
| 14 | 建 2 个 worker 线程 | 五个节点 | cpu_test | main + 2 worker |
| 15 | 每个 worker 读 `current_test` 到局部 const 指针 | 五个节点 | cpu_test | 2 worker |
| 16 | `ops.thread_init` 为 NULL，跳过；各自 `sb_barrier_wait` | 五个节点 | cpu_test | 2 worker + main |
| 17 | 最后一个到达者触发回调：`sb_timer_start` 并置 `threads_running` | 五个节点 | cpu_test | 回调线程 |
| 18 | `ops.thread_run` 为 NULL → 走默认 `thread_run(cpu_test, id)` | 五个节点 | cpu_test | 2 worker |
| 19 | 循环内 `next_event` 造 `type=SB_REQ_TYPE_CPU`、`execute_event` 试除 | 五个节点 | cpu_test | 2 worker |
| 20 | 时间到 → `sb_more_events` 返假 → 循环退出，`thread_done` 为空 | 五个节点 | cpu_test | 2 worker |
| 21 | 主线程 join 完，停三个定时器 | 五个节点 | cpu_test | main |
| 22 | `ops.cleanup` 为 NULL，跳过 | 五个节点 | cpu_test | main |
| 23 | `report_cumulative` → `ops.report_cumulative` 打 CPU speed | 五个节点 | cpu_test | main |
| 24 | `ops.done` 即 `cpu_done`，返回 0 | 五个节点 | cpu_test | main |

四点值得留意。

**第一，第 2 到第 5 步写的全是链表指针，`cpu_test` 里的 `ops` 一个字节都没动。** 注册阶段的全部副作用就是 20 次指针写（`SB_LIST_ADD_TAIL` 每插一个节点改 4 个指针，5 个节点共 20 次），加上首行 `SB_LIST_INIT` 的 2 次。这也解释了为什么 `memory_init` 能安全地改 `ops.execute_event`：它改的是 `memory_test` 这块静态存储，链表里只有指向它的指针。

**第二，第 7 步之后名字就没用了。** 从第 8 步开始，代码里再也没有 `"cpu"` 这个字符串参与判断。第 16 步以后连 `main` 都不再持有 `test` 参数——worker 线程是重新从 `current_test` 读的。

**第三，第 13、20、22 步是三处「跳过」。** 三处都对应 `ops` 里的空指针，但跳过的方式不同：13 与 22 是 `if (x != NULL && x() != 0)` 的两段式判断，跳过时整行不执行；20 是 `else if (test->ops.thread_done != NULL)`，跳过发生在 `rc == 0` 的分支里，`rc != 0` 时也会跳过但原因完全不同。

**第四，第 17 步的计时起点不在第 13 步。** `sb_timer_init` 只把 `min_time` 设成 `UINT64_MAX`、把 `sum_time` 与 `events` 清零，`sb_timer_start` 才真正记 `time_start`，而它在屏障回调里。所以 `ops.prepare` 若存在（`fileio` 就有），那段耗时落在「定时器已复位、尚未开始」的窗口里，既不进 `time_total` 也不进任何延迟统计。

### 换成 `sysbench cpu` 不带命令会怎样

第 7 步命中后，`main` 会发现 `cmdname == NULL`，直接打印「The 'cpu' test requires a command argument」并退出——内置测试必须给命令。而 Lua 脚本路径相反：没有命令时 `sb_load_lua` 加载脚本后返回成功、什么都不执行，行为是「只加载不运行」。同一个「缺命令」在两个分支上的处理完全不同，这个不对称藏在 `main` 的两段 `if` 里。

### 换成 `sysbench oltp_read_write run` 会怎样

第 7 步 `find_test` 返回 NULL（内置测试里没有这个名字），`main` 转去 `sb_load_lua`，后者把全局 `sbtest` 的 `sname` 设成脚本 basename、`ops` 设成 `lua_ops`、`builtin_cmds` 按脚本里是否有 `prepare`/`cleanup`/`help` 函数逐格填、`args` 由脚本的 `sysbench.cmdline.options` 生成。返回的指针同样是 `sb_test_t *`，`current_test` 照样指向它，第 11 步之后的所有代码一行都不用改。唯一的区别落在第 18 步：`ops.thread_run` 非空，走 Lua 的循环。

## 关键取舍

### 取舍一：链表线性查找，不上哈希表

代价是每次启动多几次 `strcmp`，并且「重名」这件事变成静默的先到先得，没有报错。五个测试的世界里这点代价可以忽略，但代价的另一面更真实：**链表顺序成了隐式语义**。`--help` 的打印顺序、重名时的优先级，都由注册调用在 `register_tests` 里的书写顺序决定。改动那七行的顺序，会改变用户看到的帮助输出。

换成哈希表会怎样：多一份静态表、多一次初始化、多一个「哈希算出来的顺序与注册顺序不一致」的新问题，换来的只是把一个位数次的字符串比较变成一次。**用「顺序即语义」换掉恒定时间的查找**，在注册项是编译期常量的场景里是划算的。

### 取舍二：十二个槽允许为空，用「空即默认」代替「必须全填」

代价是空指针的语义按槽位分裂成两种（可选钩子 vs 默认路径依赖），读者必须逐个记住哪几个能空、空了自己会不会崩。第 5、6 号槽在没填 `thread_run` 时是硬依赖，这一点没有任何编译期或运行期检查保护——`memory` 与 `cpu` 都填了，`threads`、`mutex`、`fileio` 也都填了，所以这个坑目前没被踩到，但它是结构性的。

换成「必须填满全部十二个」会怎样：每个测试都要为 `prepare`、`cleanup`、`thread_done` 写三个空函数 `return 0;`。`cpu` 现在只填 6 个槽、40 行代码，填满要膨胀一倍，且多出来的都是噪音。**用「读者要知道哪几个能空」换掉「每个测试写六个空函数」**，是 C 里接口可选的常见做法，代价是把一部分契约从编译器转移到了文档。

### 取舍三：注册在 main 开头硬编码，不做动态发现

代价是新增测试必须改 `register_tests` 并重新编译，且七个调用混编了「加测试」与「注册选项」两种语义。想做一个第三方测试插件，只能改源码。

换成目录扫描或 `dlopen` 会怎样：要引入「测试描述文件」「符号命名约定」「加载失败如何处理」一整套机制，而 sysbench 的定位是单文件可执行、零运行期依赖的压测工具——它的扩展点本来就不是二进制插件，而是 Lua 脚本。**用「改一行源码 + 重编译」换掉整套插件加载器**，这是与「Lua 脚本作为一等公民」配套的选择：真要扩展，写脚本比写插件便宜。

### 取舍四：链表节点嵌在结构体里，用 offsetof 反算宿主

代价是每个测试的 `sb_test_t` 必须暴露 `listitem` 字段，且取回对象要靠一个容易写错的宏（`SB_LIST_ENTRY` 的参数顺序是 `ptr, type, member`，写反了编译器不一定报错）。同时，节点指针与宿主指针是两个不同的地址，调试时打印 `pos` 看到的值与 `&cpu_test` 不相等，容易误判。

换成「链表节点里直接存 `void *data` 指向宿主」会怎样：`sb_list_item_t` 从 16 字节变成 24 字节，多一次间接寻址，且每个使用者都要自己维护 `data` 字段的一致性。**用「一次指针减法」换掉「每个节点多存一个指针」**，这是内核风格侵入式链表的经典取舍：省内存、省一次解引用，代价是类型安全靠宏的纪律。

## 边界与常见误解

**误解一：以为 `register_tests` 注册了七个测试。** 实际只有五个。`db_register()` 与 `sb_rand_register()` 也在那串加法里，但前者初始化的是 `drivers` 链表（数据库驱动，跟 `tests` 是两条完全不同的链表）、后者只调 `sb_register_arg_set(rand_args)` 注册随机数选项。判断依据不是函数名，而是「有没有对 `&tests` 做 `SB_LIST_ADD_TAIL`」。

**误解二：以为 `builtin_cmds.run` 是 `run` 命令的实现。** 声明了，占 8 字节，静态初始化为空，而全仓没有任何一行读它。`main` 里 `cmdname` 等于 `"run"` 时走的是 `run_test(test)`，与这张表无关。所以给 `builtin_cmds.run` 填函数不会有任何效果，这是一个真实存在的死字段。

**误解三：以为 `ops.prepare` 与 `builtin_cmds.prepare` 是同一个东西。** 它们是两个槽、两条通道，可以在同一个测试里指向不同函数。`fileio` 就是这样：命令表里的 `prepare` 是 `file_cmd_prepare`（`sysbench fileio prepare` 这条命令做的事），操作表里的 `prepare` 是 `file_prepare`（`sysbench fileio run` 内部、线程起来之前的准备）。前者由 `main` 调一次，后者由 `run_test` 调一次，两者都可能被执行，取决于是哪条命令。

**误解四：以为 `ops` 里十二个槽都必须非空才能跑。** `cpu` 只填了六个。空的槽分两类：`init`/`prepare`/`print_mode`/`cleanup`/`done` 这类是可选钩子，主程序带 NULL 检查跳过；`next_event`/`execute_event` 却是默认循环的硬依赖，空的会跳空指针。安全的判据不是「空不空」，而是「有没有填 `thread_run`」——填了就走自带循环，默认循环连同它的两个依赖一起被绕过。

**误解五：以为头文件注释描述的调用时机就是代码的行为。** 两处都写反了：`prepare` 的注释说「定时器开始之后」，实际在 `sb_timer_start` 之前（计时从屏障回调才开始）；`cleanup` 的注释说「定时器停止之前」，实际在三次 `sb_timer_stop` 之后。结论是这两个阶段的耗时都不计入 `time_total`，与注释暗示的相反。

**误解六：以为链表里存的是 `sb_test_t` 的副本。** 存的是 `&cpu_test.listitem`，一个指向结构体内部成员的指针；宿主对象始终是那个 `static sb_test_t`。所以 `memory_init` 在运行期改 `memory_test.ops.execute_event` 能被后续调用看到——如果注册时拷贝过，这个赋值就写进了一个没人读的副本。同理，`find_test` 返回的指针与 `&cpu_test` 相等，可用于身份比较。

**误解七：以为 `current_test` 与 `run_test` 的 `test` 参数是同一个来源。** `run_test(test)` 用的是 `main` 里的局部变量 `test`，而报表路径（`report_intermediate`、`report_cumulative`）读的是全局 `current_test`，worker 线程也读全局。两者在正常流程里指向同一个对象（`current_test` 在 `run_test` 之前就被赋值），但它们是两个独立的存储位置——`current_test` 的赋值点在 `main` 里，且发生在 `parse_test_arguments` 之前。

**误解八：以为 `sname` 之外的字段参与分派。** `lname` 只用于 `--help` 打印，`args` 只用于选项注册与打印，`listitem` 只用于链表。`find_test` 只比 `sname`，且是 `strcmp` 精确相等——没有前缀匹配、没有大小写折叠、没有别名。

**误解九：以为注册失败会中止后续注册。** 那串加法不是短路求值：七个调用全部执行完，返回值相加后才由 `main` 判断。由于五个 `register_test_xxx` 恒返回 0，这条路目前不可达。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/sysbench.h` | `sb_test_t` | 六字段契约：两个名字、两张函数表、参数表、链表节点 |
| `src/sysbench.h` | `sb_operations_t` | 十二个操作槽的声明顺序与签名来源 |
| `src/sysbench.h` | `sb_builtin_cmds_t` | 四格命令表，其中 `run` 是死字段 |
| `src/sysbench.h` | `sb_event_t` | 按值传递的请求体：`type`、`test`、联合体 `u` |
| `src/sysbench.c` | `register_tests` | 七项注册的加法汇总，其中两项不碰 `tests` |
| `src/sysbench.c` | `find_test` | 链表线性扫描，只比 `sname`，未命中返回 NULL 交给 Lua 路径 |
| `src/sysbench.c` | `run_test` | 十二槽的调用顺序：init → print_mode → prepare → 线程 → 停表 → cleanup → 报表 → done |
| `src/sysbench.c` | `thread_run` | 默认事件循环：`sb_more_events` + `next_event` + `execute_event` |
| `src/sysbench.c` | `worker_thread` | 从全局 `current_test` 取测试，三档选择 `thread_run` 实现 |
| `src/sysbench.c` | `current_test` | 全局单例，报表与工作线程的共同读取点 |
| `src/sb_list.h` | `sb_list_item_t` | 双指针节点，头节点同型、自环表示空 |
| `src/sb_list.h` | `SB_LIST_ADD_TAIL` | 尾插四步指针写，注册顺序即遍历顺序 |
| `src/sb_list.h` | `SB_LIST_FOR_EACH` | 以头节点为哨兵的遍历，终止条件是 `pos != &tests` |
| `src/sb_list.h` | `SB_LIST_ENTRY` | 用 `offsetof` 从成员地址反算宿主指针 |
| `src/tests/cpu/sb_cpu.c` | `cpu_test` | 只填六个槽的静态定义样板 |
| `src/tests/cpu/sb_cpu.c` | `register_test_cpu` | 三行注册器：尾插加返回 0 |
| `src/tests/cpu/sb_cpu.c` | `cpu_next_event` | 只设 `type`，联合体成员不初始化 |
| `src/tests/cpu/sb_cpu.c` | `cpu_execute_event` | 忽略请求体，试除求素数 |
| `src/sb_lua.c` | `sb_load_lua` | 把脚本包装成 `sb_test_t`，按函数存在性逐格填命令表 |
| `src/sb_lua.c` | `lua_ops` | 静态填六槽的 Lua 操作表，第 5、6 号留空 |
| `src/sb_lua.c` | `sbtest` | 全局静态 `sb_test_t`，Lua 路径的宿主对象 |
| `src/sb_lua.c` | `sb_lua_op_thread_run` | 覆写第 9 号槽后，把控制权交给脚本的 `thread_run` |

## 参考

- [sysbench 官方仓库](https://github.com/akopytov/sysbench)：本文所有符号的出处，`src/sysbench.h` 里的三张表与 `src/sysbench.c` 里的注册、查找、分派覆盖了整条骨架。
- [sysbench 文档：通用命令行选项](https://github.com/akopytov/sysbench/blob/master/README.md)：`--threads`、`--time`、`--report-interval` 等全局项与测试专属项的两阶段解析背景。
- [sysbench 内置 Lua 脚本目录](https://github.com/akopytov/sysbench/tree/master/src/lua)：`oltp_*.lua` 与 `internal/sysbench.lua`，后者定义了脚本侧的 `thread_run` 循环，正是覆写第 9 号槽的对象。
- [Linux man-pages: pthread_create(3)](https://man7.org/linux/man-pages/man3/pthread_create.3.html)：工作线程入口只收一个 `void *`，这是 `sb_thread_ctxt_t` 只带 id 与句柄、测试对象必须从全局读的直接原因。

## 与主核 / AI 的关系

主核的命令分派是 `switch (opcode)` + 巨型函数，没有「测试/负载」这一层抽象，也没有可枚举的运行时对象表。对照这一页，四条工程启示：

1. **「按名字找到实现」这件事，应该在边界处只发生一次。** `find_test` 之后名字就被丢弃，之后全是函数指针。反过来，如果每个函数内部都再比一次名字，名字就成了一条贯穿全栈的隐式参数——而那正是重构时最难删的东西。给 agent 设计路由层时，同样应该要求「解析一次、之后只传句柄」。
2. **函数表里「空」必须有唯一含义。** 这张表里空有两种含义（可选钩子 / 默认路径依赖），代价是读者要背一张例外清单。更好的做法是让「需要默认实现」的槽位永远非空（注册时填上默认函数），「不需要」的槽位才允许空——这样「空」只表示一件事。
3. **注册函数的命名要反映它注册了什么。** `register_tests` 里混进两个不注册测试的调用，靠的是一句注释和读者的记忆力。命名与结构不一致的地方，就是后来者读错的地方。`register_options` 与 `register_test` 分成两个函数、由调用方分别调，代价为零。
4. **静态结构体 + 指针注册，允许运行期改写。** `memory` 测试在 `init` 里换 `execute_event` 是合法且有用的模式，前提是链表存指针而非副本。这个模式对 agent 也有用：把「策略」做成可替换的函数指针字段，比在调用点写 `if (mode == X)` 更容易扩展——但要在文档里写清「这块内存是共享的，改了对所有持有者可见」。
5. **注释与代码对不上时，以代码为准并以注释为线索。** `prepare` 与 `cleanup` 的时机注释都写反了，而它们在头文件里，看起来比 .c 更权威。任何「注释说 X、代码做 Y」的地方都值得记一笔——它往往意味着行为改过而注释没跟上，也往往意味着真正的语义比注释更微妙。
