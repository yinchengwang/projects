---
project: redis
feature: command-table
page_type: feature
schema_version: 2
refs:
  - path: src/server.c
    symbols: [populateCommandTable, lookupCommand, commandCheckArity]
---

# 命令表与命令元数据

<figure class="wiki-viz" data-viz="redis-a04-command-table" data-kind="flow-chart" data-title="# 命令表与命令元数据"></figure>

## 一句话职责

Redis 把所有命令的定义编译成一张静态表，启动时一次性装配进两张字典，之后按命令名 O(1) 查出实现函数与元数据，并在执行前用 arity 规则挡住参数个数不对的调用。

## 先讲个场景

客户端发来 `SET foo bar`。 Redis 要在执行之前回答几个问题：`SET` 是哪个命令？它的实现在哪里？这个用户有没有权限调它？参数个数对不对？它在集群里该路由到哪个槽？内存不够时要不要拒绝？这些回答不来自命令的实现函数内部，而来自一份独立的**命令元数据**。

这份元数据的本体是 `src/commands/` 下每个命令的 JSON 文件；构建时由工具生成静态数组 `redisCommandTable[]`，每个元素用 `MAKE_CMD` 宏填上命令名、`arity`、标志位、ACL 类别、键规格与 `proc` 函数指针。服务端启动时 `populateCommandTable` 遍历它，给每条命令补全运行时字段并加入字典。收到命令时，`lookupCommand` 查字典：先找顶层命令名，若它是一个带子命令的容器（如 `CONFIG`、`CLIENT`）则再到它的子命令字典里找第二个词；随后 `commandCheckArity` 按 `arity` 校验参数个数——正数必须恰好相等，负数表示至少多少个。这一页讲命令表的装配、两级查找与 arity 校验，以及元数据在其它地方的用途。

## 数据结构长什么样



### `redisCommand`（`server.h`）

```c
struct redisCommand {
    const char *declared_name;   // 命令名（静态）
    sds fullname;                // 运行时复制一份的名字
    const char *summary, *since, *group;
    redisCommandProc *proc;      // 实现函数；容器命令（CONFIG）可为 NULL
    int arity;                   // >0 精确个数；<0 至少 -arity 个（含命令名）
    uint64_t flags;              // CMD_WRITE / CMD_READONLY / CMD_DENYOOM / CMD_ADMIN ...
    int64_t microseconds, calls, rejected_calls, failed_calls;
    uint16_t acl_categories;     // ACL 类别位
    struct redisCommandKeySpec *key_specs;
    int numkeys_spec;
    struct redisCommandKeySpec *legacy_range_key_spec;
    dict *subcommands_dict;      // 子命令字典（容器命令）
    struct redisCommand *parent;
    struct redisCommandArg *args; // 参数元数据
    ...
};
```

`server.commands` 与 `server.orig_commands` 是两个 `dict *`（`server.h` 的 `struct redisServer` 中「Command table」与「Command table before command renaming」）。命令名按大小写不敏感方式查找。

### 静态表与生成源

`src/commands.def` 的 `redisCommandTable[]` 由 `src/commands/` 下的 JSON 生成（源码注释：auto generated from the json files in the commands folder）。每条用 `MAKE_CMD(...)` 宏展开成 `redisCommand` 的初始化器。结束标志是 `declared_name == NULL` 的那一项。

### 命令的标志位、键规格与参数元数据

命令结构体里的标志位是一个六十四位整数的位集合，名字都带统一前缀：表示这是写入命令、只读命令、管理类命令、禁止脚本调用的命令、在内存不足时应被拒绝的命令、高速命令、发布订阅相关、加载时不可用、在集群模式下特殊处理、在脚本里不可用，以及是否属于某种子命令等。键规格描述一个命令的哪些参数位置是键、这些键的查找方式（按名字直接取、按一个范围取、按整数偏移取）、是读取还是写入还是两者都有、以及是否允许在集群中与其他键跨槽。每条键规格包括起止的键位置、步长、一个可选的「键总数由某个参数给出」的指示，以及在集群里路由的方式。参数元数据则为一组参数各记名字、类型、是否可选、是否允许多个，供生成文档与做参数解析提示。

### 命令名在静态表与字典里的关系

静态数组里命令名是一个只读字符串指针；装配时会把名字复制成动态字符串存进命令对象的全名字段，然后以它作为键把命令对象指针放进字典。字典的键是名字的一份副本，值是命令对象指针，两份字典各自持有自己的键副本。静态表里还有一个结束哨兵条目，其名字字段为空；遍历时遇到它就停止。运行期间字典里的命令名可能被重命名指令改写（换成新名字作为键，值仍是同一对象），而另一份原始名字的字典保留未改的映射，于是「查当前名字」与「查原始名字」可以从两份字典分别得到答案。

### 命令的统计字段也在这张结构体里

每个命令对象带着自己的运行统计：累计调用次数、被拒绝的次数、执行失败的次数、累计耗时（微秒）、慢查询计数与慢查询耗时的累计与最大值，以及一个可选的延迟直方图指针。这些字段在命令被处理前后由执行路径更新；有专门的重置函数会把某个字典里所有命令（并递归它们的子命令字典）的这些字段清零，同时关闭并置空延迟直方图。也就是说，同一份结构体既承载静态元数据，也承载逐命令的运行计数；按命令维度看统计时，直接从命令表里取这些字段即可。

## 机制是什么


命令定义本体是 `src/commands.def` 里的静态数组 `redisCommandTable[]`，源码注释写明它「auto generated from the json files in the commands folder」——即由 `src/commands/` 下的命令 JSON 生成，每条记录用 `MAKE_CMD` 宏填好命令名、简介、复杂度、首次出现的版本、实现函数指针、arity、命令标志位、ACL 类别、键规格等字段。

`populateCommandTable` 在启动时遍历这张静态表，把每条命令装进运行期的字典。`lookupCommand` 是按参数向量查命令的入口，负责区分「顶层命令」与「容器命令的子命令」两级。`commandCheckArity` 是执行前的元数据校验：命令声明的参数个数与实际收到的对不上就拒掉。

本页只讲命令表的构建、查找与元数据校验；命令被调用之后的执行编排与统计记账是另一页的事，各命令的具体语义也不在本页。

### 为什么命令元数据要独立于实现之外

一个命令除了「做什么」（`proc`）之外，还有一批编组运行时决策要用的属性：只读还是写入、能否在内存不足时被拒（`CMD_DENYOOM`）、属于哪类 ACL 权限（`acl_categories`）、涉及的键在哪里（`key_specs`）、参数怎么解释（`args`）、首次出现在哪个版本（`since`）。这些属性既被 `processCommand` 用来在执行前做拒绝判断，也被 `COMMAND DOCS`、`CLIENT KEYSPECS`、集群路由与 ACL 校验使用。把它们集中在一个结构体里，并在构建时从 JSON 生成，就有了一份单一可核查的元数据源。

## 怎么实现的


**装配。** `populateCommandTable` 从 `redisCommandTable` 的第一项开始向后遍历，以 `declared_name == NULL` 作为数组结束标志。对每条命令做四件事：把 `declared_name` 复制成一份 sds 存进 `c->fullname`；调 `populateCommandStructure` 做递归装配，失败就跳过这条命令；把命令分别 `dictAdd` 进 `server.commands` 和 `server.orig_commands`；最后 `serverAssert(retval1 == DICT_OK && retval2 == DICT_OK)`——两个字典都要求添加成功，命令名重复会直接 panic 而不是静默覆盖。

**递归装配。** `populateCommandStructure` 对每条命令逐项填充运行时字段：

- **模式过滤。** 带 `CMD_SENTINEL` 标记的命令在哨兵模式下不注册，带 `CMD_ONLY_SENTINEL` 的只在哨兵模式注册；不满足条件时返回 `C_ERR`，该命令不会进字典。
- **ACL 类别推导。** `setImplicitACLCategories` 按标志位补类别：`CMD_WRITE` 补 `ACL_CATEGORY_WRITE`；`CMD_READONLY` 补 `ACL_CATEGORY_READ`（但显式排除 `ACL_CATEGORY_SCRIPTING` 的脚本命令）；`CMD_ADMIN` 补 `ADMIN` 与 `DANGEROUS`；`CMD_PUBSUB` 补 `PUBSUB`；`CMD_FAST` 补 `FAST`；`CMD_BLOCKING` 补 `BLOCKING`。最后一条规则写在注释里：「If it's not @fast is @slow in this binary world」——凡是没被标成 `@fast` 的，一律补上 `ACL_CATEGORY_SLOW`。
- **延迟直方图懒分配。** `c->latency_histogram` 置 `NULL`，注释说明只有命令第一次被执行时才分配内存。
- **旧版键规格。** `populateCommandLegacyRangeSpec` 维护旧的 `(first, last, step)` 键规格，源码注释说明它只为继续支持 `COMMAND INFO` 与 `COMMAND GETKEYS` 的回复格式而保留。
- **ACL 命令 ID。** `c->id = ACLGetCommandID(c->fullname)`，分配一个运行期递增的命令 ID，供 ACL 位图判权使用。
- **子命令。** 若命令带 `subcommands` 数组，逐个递归装配子命令：`sub->fullname` 由 `catSubCommandFullname` 拼成 `"父名|子名"` 的形式，然后 `commandAddSubcommand` 把它塞进父命令的 `subcommands_dict`（键是子命令短名），并给子命令分配自己的 ACL ID。

**两张字典的分工。** `server.commands` 与 `server.orig_commands` 都在 `initServerConfig` 里用 `dictCreate(&commandTableDictType)` 建好后立刻 `populateCommandTable()` 填满。源码注释写明：`server.commands` 会被 `redis.conf` 的 `rename-command` 指令改名，`server.orig_commands` 则「will be unaffected by rename-command statements in redis.conf」。查不到命令时的回退路径是 `lookupCommandOrOriginal`——先查 `server.commands`，查不到再查 `server.orig_commands`；它的注释点名了真实用途：「This is used by functions rewriting the argument vector such as `rewriteClientCommandVector()` in order to set client->cmd pointer correctly even if the command was renamed」，真实调用点在 `src/networking.c`。

**按名查找。** `lookupCommand` 本身只是 `lookupCommandLogic(server.commands, argv, argc, 0)` 的薄封装。`lookupCommandLogic` 的判定顺序是：

1. `base_cmd = dictFetchValue(commands, argv[0]->ptr)` 取顶层命令。
2. `has_subcommands = base_cmd && base_cmd->subcommands_dict`。
3. 若 `argc == 1` 或该命令没有子命令，直接返回 `base_cmd`。源码注释提醒：此时 `base_cmd->proc` 可能是 `NULL`——像 `CONFIG`、`CLIENT`、`CLUSTER` 这类容器命令在 `src/commands.def` 里就是 `proc` 为 `NULL`、`arity` 为 `-2`、只挂一串子命令。
4. 否则（即 `argc > 1` 且有子命令）返回 `lookupSubcommand(base_cmd, argv[1]->ptr)`。源码注释写明限制：「Currently we support just one level of subcommands」。

`lookupCommandLogic` 还带一个 `strict` 参数，源码注释解释了它的语义分界：「`strict` should be used every time we want to look up a command name (e.g. in COMMAND INFO) rather than to find the command a user requested to execute」。`strict` 为真时参数个数必须精确（顶层命令要求 `argc == 1`，子命令要求 `argc == 2`），否则返回 `NULL`。`lookupCommand` 传 `strict = 0`；按字符串查的 `lookupCommandBySdsLogic` 传 `strict = 1`，它先按 `|` 拆分名字（`sdssplitlen`），拆出来的段数小于 1 或大于 2 都直接返回 `NULL`。

**arity 校验。** `commandCheckArity` 的判定条件只有一行：`(cmd->arity > 0 && cmd->arity != argc) || (argc < -cmd->arity)`。语义因此是两种——`arity` 为正表示**精确**个数，为负表示**至少** `|arity|` 个。参数个数包含命令名本身：`src/server.h` 的 `struct redisCommand` 注释写明「it is possible to use -N to say >= N」，而 `src/commands.def` 里的实际取值可见 `GET` 是 2（命令名加一个键）、`INCR` 是 2、`SET` 是 -3（`SET key value` 最少三个）、`DEL` 是 -2、`PING` 是 -1。校验失败时错误信息是 `"wrong number of arguments for '%s' command"`，`%s` 取的是 `cmd->fullname`，所以子命令的报错里会出现 `父名|子名` 的形式。

**查不到命令时的退化路径。** 名字不存在时报错由 `commandCheckExistence` 负责，它把两种情况分开：若 `argv[0]` 本身是个容器命令（`isContainerCommandBySds` 为真），说明是子命令写错了，提示 `"missing subcommand. Try %s HELP."` 或 `"unknown subcommand '%.128s'. Try %s HELP."`；否则提示 `"unknown command '%.128s'"`，并在 `argc >= 2` 时把后续参数拼在后面（拼到 128 字节为止）。函数末尾用 `sdsmapchars(*err, "\r\n", "  ", 2)` 把换行换成空格，源码注释说明原因：参数来自用户，可能含任意字符，不处理会输出非法协议。

**查表本身的省流优化。** `isCommandReusable` 是一个 `static inline` 判断：当上一条命令不为空、没有子命令、且名字与本次 `argv` 匹配时，可以直接复用上次的查表结果，不必再查字典。`processCommand` 与 `preprocessCommand` 都用了它。

### `populateCommandStructure` 递归与标志汇总

`populateCommandStructure(struct redisCommand *c)` 对一条命令做：模式判断（哨兵模式过滤 `CMD_SENTINEL` / `CMD_ONLY_SENTINEL`，不满足 `return C_ERR`）；填充派生字段——`populateCommandLegacyRangeSpec(c)` 根据 `key_specs` 算出旧的适用范围信息；处理 `args`、`acl_categories` 等；若 `c->subcommands_dict` 存在，则遍历子命令对每个子命令递归调用并设置 `parent`，同时把子命令的读/写等标志汇总到父命令的 `flags` 上（这也是为什么以容器名整体判读写属性是可行的）。返回值 `C_OK`/`C_ERR` 决定这条命令是否进入字典。

## 一次操作里数据怎么变



### 子命令 `CONFIG GET` 的一次查找

客户端发 `CONFIG GET maxmemory`，`argv[0]` 是 `"CONFIG"`，`argc = 3`。`lookupCommand(argv, argc)` → `lookupCommandLogic(server.commands, argv, argc, 0)`：`base_cmd = dictFetchValue(commands, "CONFIG")` 得到 CONFIG 这个容器命令，它的 `subcommands_dict` 非空。因为 `argc > 1` 且 `has_subcommands`，进入子命令分支，返回 `lookupSubcommand(base_cmd, "GET")` 即 `dictFetchValue(CONFIG.subcommands_dict, "GET")` 的结果——一个 `proc` 指向 `configGetCommand` 的 `redisCommand`。若客户端只发 `CONFIG`（`argc == 1`），`lookupCommand` 返回的是容器本身，而它的 `proc == NULL`（注释明确点出这个可能），`processCommand` 会因为找不到可执行实现而返回错误（并附带子命令提示）；若发 `CONFIG NOSUCH x`，子命令字典里查不到，同样报错。`commandCheckArity` 随后校验 `GET` 的 arity 与实际参数个数是否相符。

### 启动装配时命令对象的字段一步步填起来

静态数组里的每个命令一开始只有编译期就填好的那部分字段：声明名、简介、参数个数、标志位、类别位、键规格指针、实现函数指针、参数描述指针。启动时遍历到某一条，先把它运行时才有的全名字段设成声明名的一份动态拷贝；随后进入装配例程，它先看模式位决定这条命令要不要注册（哨兵模式相关的位会把不合适的命令直接跳过并让调用方继续下一条）；对要注册的命令补上运行时派生字段——由键规格推出的旧式范围信息、参数描述、以及把各子命令的标志汇总到容器命令上的结果；若这条命令有子命令，还要对子命令逐个递归做同样的事，并把子命令的父指针指向容器。全部完成后，才以名字为键把这条命令对象加进当前字典与原始字典各一次，任一次加入失败就断言崩溃。这样启动结束时，所有命令对象都已带全运行时字段、名字可查、子命令可逐级进入。

### 统计计数怎样随一次调用变化

命令被处理后，执行路径根据结果更新这条命令对象上的几个计数器：成功执行一次则调用次数加一、把本次执行耗时累加进微秒总数、必要时比较并更新最大耗时；参数个数校验失败或权限、内存等检查不通过则在拒绝计数上加一；执行过程中返回了错误结果则在失败计数上加一。因为命令对象是按名字在所有客户端之间共享的单个实例，这些计数对所有会话是累计的；重置统计时遍历命令字典对该名字下的对象清零，并对容器命令递归到它的子命令字典。运行统计与静态元数据放在同一个结构体里，所以查看命令信息时两者可以一起被打印出来。

## 边界与常见误解


1. **「命令表是运行时从 JSON 解析出来的」——不是。** JSON 是构建时的源，运行时用的是生成的静态数组 `redisCommandTable[]`；启动时只是把静态项装配进字典。
2. **「查找只接受精确名字」——大小写不敏感。** `dictFetchValue` 用的命令字典是不区分大小写的；`SET`/`set`/`Set` 都指向同一命令。
3. **「每个命令都有 proc」——容器命令没有。** `CONFIG`、`CLIENT` 等有子命令的容器 `proc == NULL`；`argc == 1` 时 `lookupCommand` 返回的是容器本身。
4. **「arity 为负表示不接受参数」——相反。** 负数表示「至少 `-arity` 个参数」；正数表示「必须恰好这么多个参数」。`arity` 为 0 时校验不会拦任何参数个数。
5. **「命令重名会静默覆盖」——会 panic。** `populateCommandTable` 用 `serverAssert(retval1 == DICT_OK && retval2 == DICT_OK)`，往 `commands` 或 `orig_commands` 加同一名字失败就崩溃。
6. **「`rename-command` 后原名不可查」——仍可查 `orig_commands`。** `lookupCommandOrOriginal` 同时看 `server.commands` 与 `server.orig_commands`；后者不被 `rename-command` 修改。

7. **「命令名长度有限制」——没有专门的命令名长度限制，但查找是按字典键比较，名字由回复协议层解析为动态字符串后传入。** 名字的比较是大小写不敏感的；一个命令的名字被重命名成与另一个命令同名时，后加入的那个会在字典写入时失败，由断言或重命名路径的检查拦住。
8. **「子命令的元数据与顶层命令互相独立」——不是。** 子命令有指向容器的父指针，容器命令的标志位汇总是把子命令的读/写等属性合并上来的；因此对容器名整体检查权限或只读属性，会覆盖其所有子命令的相应属性。

## 关键取舍


**源码事实：** 命令表是静态数组加两张字典，运行时只有查表，没有解析或分派开销；子命令只支持一级，两级以上的名字拆分会被 `lookupCommandBySdsLogic` 直接判为非法。**源码事实：** `server.commands` 与 `server.orig_commands` 并存，前者会被 `rename-command` 改名，后者保持原样，靠 `lookupCommandOrOriginal` 在查不到时回退。**源码事实：** ACL 类别、ACL 命令 ID、legacy 键规格都在装配期一次性算好；只有延迟直方图是懒分配的。**源码事实：** 命令名在两个字典里重复添加，用 `serverAssert` 断言成功——重复命令名是启动期错误而不是运行期错误。

**架构推论：** 把命令元数据做成「编译期生成的静态表 + 启动期一次装配」，换来运行期零解析开销与 O(1) 查表；代价是新增或修改命令必须重新生成 `src/commands.def`，且启动时要遍历整张表。**架构推论：** `strict` 与非 `strict` 两套查找语义分开，把「精确地查一个命令名」和「查用户实际请求执行的东西」区分开，避免 `COMMAND INFO` 之类的元数据查询因为参数个数不同而查错对象。**架构推论：** 保留 legacy `(first, last, step)` 键规格是向后兼容成本——新旧两套键描述并存，代价是每条命令多一份元数据，换来 `COMMAND INFO` 旧回复格式不必破坏。**架构推论：** 两张字典是运维改名能力与「改名后仍要能正确识别命令」之间的折中：只留一张，改名后重写参数向量的路径就会失去命令身份；留两张则每次回退查找多一次 `dictFetchValue`。**架构推论：** arity 用一个整数同时表达「精确」与「至少」两种约束，是用符号位省字段的典型做法，可读性换来的是排查时必须先看符号才能判断语义。

### 生成表与写死手工条目

把命令表从 JSON 生成而非手写：好处是同一份元数据可以同时产出 `redisCommandTable[]`、命令文档（`COMMAND DOCS` 的数据）、`COMMAND COUNT` 等，并且不会出现文档与结构体的 `arity`/`flags` 不一致；代价是修改任何一个命令的属性都要改 JSON 并重新生成代码。运行时仍保留一份字典（而不是每次二分静态数组）是为了 O(1) 按名字查找，并且支持 `rename-command` 对映射的修改与 `orig_commands` 的双份保留。

## 源码落点



| 路径 | 符号 | 作用 |
|---|---|---|
| `src/server.c` | `populateCommandTable` | 遍历静态命令表，装配后写入 `server.commands` 与 `server.orig_commands` 两张字典 |
| `src/server.c` | `lookupCommand` | 按参数向量查命令，区分顶层命令与一级子命令 |
| `src/server.c` | `commandCheckArity` | 校验实际参数个数是否符合命令声明的 arity 规则 |

### 符号与文件对应

- `src/commands.def`：`redisCommandTable[]` 与各 `MAKE_CMD` 条目（由 `src/commands/*.json` 生成）。
- `src/commands/`：各命令的 JSON 元数据（arity、flags、key_specs、arguments、acl_categories 等）。
- `src/server.c`：`populateCommandTable`、`populateCommandStructure`、`populateCommandLegacyRangeSpec`、`lookupCommandLogic`、`lookupCommand`、`lookupSubcommand`、`lookupCommandBySds`、`lookupCommandByCString`、`lookupCommandOrOriginal`、`commandCheckArity`、`resetCommandTableStats`。
- `src/server.h`：`struct redisCommand`、`struct redisServer` 的 `commands` / `orig_commands`、`CMD_*` 标志常量、`CMD_SENTINEL` / `CMD_ONLY_SENTINEL`。

### 装配与查找的代码位置

- `src/server.c` 里从静态表装配到字典的函数在文件中部，遍历用的静态数组在生成的 `src/commands.def`；
- `populateCommandStructure`（递归装配）与 `populateCommandLegacyRangeSpec`（由键规格推出旧范围信息）在同一文件；
- `lookupCommandLogic`、`lookupCommand`、`lookupSubcommand` 负责按参数向量两级查找，`lookupCommandBySds`、`lookupCommandByCString` 与 `lookupCommandOrOriginal` 是按名字查的变体；
- `commandCheckArity` 是参数个数校验；`resetCommandTableStats` 把统计字段清零并递归子命令。

## 参考


- [Redis 源码：server.c](https://github.com/redis/redis/blob/unstable/src/server.c) —— 命令表装配、查找与 arity 校验的实现。
- [Redis 源码：commands.def](https://github.com/redis/redis/blob/unstable/src/commands.def) —— 自动生成的命令定义表，含每条命令的 arity、标志位与 ACL 类别。
- [Redis 命令：COMMAND](https://redis.io/docs/latest/commands/command/) —— 命令元数据的对外查询入口。
- [Redis 命令：COMMAND INFO](https://redis.io/docs/latest/commands/command-info/) —— 查询单个或多个命令的完整元数据。
- [Redis 开发文档：键规格](https://redis.io/docs/latest/develop/reference/key-specs/) —— 键规格（key specs）的语义与新旧两套描述的关系。

- [Redis 源码：src/server.c（命令表装配与查找）](https://github.com/redis/redis/blob/unstable/src/server.c)
- [Redis 源码：src/commands/ 下的命令 JSON 元数据](https://github.com/redis/redis/tree/unstable/src/commands)
- [Redis 文档：COMMAND 命令家族与命令元数据](https://redis.io/docs/latest/commands/command/)

## 与主核 / AI 的关系

「静态表 + 启动装配 + O(1) 查表」是可迁移的元数据模式：主核若把算子、计划节点、权限规则也做成启动期装配的静态表，就能获得同样的运行期零开销。但主核是多写者引擎，命令表的读写需要并发保护，Redis 的单线程假设在这里不能照搬。arity 校验的思路可直接借用到主核的语句参数校验上——用「精确个数 / 至少 N 个」两种语义覆盖绝大多数算子，比逐个算子写判断更省事。AI 侧若把 Redis 当向量缓存，命令表决定了 AI 侧只能调用 Redis 已注册的命令，新增能力必须走 Redis 的命令注册路径或模块 API，不能靠旁路写入。
