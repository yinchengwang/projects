---
project: postgres
feature: session-and-guc
page_type: feature
schema_version: 2
refs:
  - path: src/backend/utils/misc/guc.c
    symbols: [SetConfigOption, InitializeGUCOptions, define_custom_variable]
  - path: src/backend/utils/misc/guc_funcs.c
    symbols: [ExecSetVariableStmt]
---

# GUC 与会话配置

<figure class="wiki-viz" data-viz="postgres-j12-session-and-guc" data-kind="flow-chart" data-title="GUC 与会话配置"></figure>

## 一句话职责


GUC 子系统维护一张按名字索引的配置变量表，把「来源」（`GucSource`）与「作用上下文」（`GucContext`）两个轴分开判定，让所有配置写入——配置文件、命令行、SQL `SET`、扩展注册——都走同一条「解析 → 校验 → 生效 → 触发钩子」路径。

讲 GUC 配置系统的状态机：GucSource/GucContext 两轴、ConfigureNames[] 与哈希表、InitializeGUCOptions 的默认值初始化、set_config_with_handle 的判定顺序、GucAction 与 AtEOXact_GUC 的事务语义、占位/替换自定义变量。

## 先讲个场景

改一个参数看上去只是「设一个值」，但 PostgreSQL 要回答好几个互相纠缠的问题：这个值是从哪来的（配置文件、命令行、`ALTER DATABASE`、`ALTER ROLE`、还是某个会话里手敲的 `SET`）？谁有权改它（普通用户、超级用户、还是只有改配置文件并 SIGHUP 才生效）？如果现在这个值来自一个「更高优先级」的地方（比如配置文件里写死了），会话里的 `SET` 该不该生效？`SET` 和 `SET LOCAL` 在事务提交或回滚时该保留还是还原？

GUC（Grand Unified Configuration）用两个正交的枚举来回答前两问：`GucSource` 说「值从哪来」，`GucContext` 说「谁有权改」。一次写入能否成功，既要看上下文是否允许，也要看新来源的优先级是否比当前来源更高。第三问由 `set_config_with_handle` 的分支逻辑处理，第四问靠一个事务级的「栈」：每个 `GucAction`（`SET`/`SET LOCAL`/`SAVE`）都会把旧值压进去，事务结束时由 `AtEOXact_GUC` 按层弹出或提交。

还有一个常被忽略的细节：扩展的参数可以出现在配置文件里，但那时扩展还没有加载、变量还不存在。GUC 为此设计了「占位记录」—— 遇到不认识的名字就先建一个 `PGC_STRING` 的占位，等扩展加载时在哈希表里原地把占位替换成真实变量，并把占位期间攒下的值重放上去。

## 数据结构长什么样


### `struct config_generic`：变量的共性字段

每个 GUC 变量在内存里是一个具体类型的结构（`config_bool`、`config_int`、`config_real`、`config_string`、`config_enum`），它们都以 `struct config_generic` 为共同前缀。这个前缀里有：`name`（变量名）、`context`（`GucContext`）、`group`、`short_desc`/`long_desc`、`flags`（如 `GUC_NO_SHOW_ALL`、`GUC_NOT_IN_SAMPLE`、`GUC_NO_RESET`、`GUC_CUSTOM_PLACEHOLDER`、`GUC_RUNTIME_COMPUTED` 等）、`source`（当前值的 `GucSource`）、`reset_source`、`stack`（事务级保存旧值的栈）、`status`（`GUC_IS_OUT_OF_DATE`、`GUC_PENDING_RESTART` 等）、`vartype`、以及 `check_hook`/`assign_hook`/`show_hook` 等函数指针。具体类型结构里再放 `boot_val`（编译期默认）、`reset_val`（`RESET` 要回到的值）、`session_val`（会话开始时来自客户端/启动包的值）、`source` 等。

### `GUCHashEntry` 与 `GUCMemoryContext`

变量表放在 `GUCMemoryContext` 里，哈希表的每个槽是 `GUCHashEntry`（键是变量名，值是 `config_generic *`）。启动时 `build_guc_variables` 扫描生成的 `ConfigureNames[]` 数组并把每个条目插入哈希。由于只有这一份索引，任何「按前缀」操作（`MarkGUCPrefixReserved` 之类）都用 `hash_seq_init`/`hash_seq_search` 全表扫描。

### 事务级的「值栈」与 `GUC_SET_LOCAL`

`config_generic.stack` 是一个链表，每个节点记录：这是第几层（`level`）、被压下去的值（`prior`，一个 `GucStackVal`）与该层当前值、以及状态（`GUC_SET`、`GUC_LOCAL`、`GUC_SET_LOCAL` 或 `GUC_SAVE`）。`GUCNestLevel` 是当前事务嵌套层数。`SET` 时把旧值压栈并记为 `GUC_SET`；`SET LOCAL` 记为 `GUC_LOCAL`；如果同一层先 `SET` 后 `SET LOCAL`，则把 `SET` 的值存进 `masked` 并把状态升为 `GUC_SET_LOCAL`，这样事务提交时要「回到 `SET` 的语义」（保持到会话结束）而回滚时要「回到 `SET LOCAL` 之前」。

### `GucSource` 的完整序列与优先级

`GucSource` 的枚举顺序本身就是优先级：`PGC_S_DEFAULT`（编译期 `boot_val`）< `PGC_S_DYNAMIC_DEFAULT`（初始化期算出的默认）< `PGC_S_ENV_VAR` < `PGC_S_FILE`（配置文件）< `PGC_S_ARGV`（命令行）< `PGC_S_GLOBAL`（全局设置）< `PGC_S_DATABASE`（`ALTER DATABASE SET`）< `PGC_S_USER`（`ALTER ROLE SET`）< `PGC_S_DATABASE_USER`（`ALTER ROLE IN DATABASE SET`）< `PGC_S_CLIENT`（客户端启动包里的 options）< `PGC_S_OVERRIDE`（强制改默认，如 `ALTER DATABASE` 时连同 `reset_val` 一起改）< `PGC_S_TEST`（仅供测试）< `PGC_S_SESSION`（会话里的 `SET`）。`PGC_S_INTERACTIVE` 插在中间，但它不是一个真正的来源，而是用来决定「来自低于它的来源的错误只记 DEBUG」的分界线。所以「会话里的 SET」优先级最高这一事实，来自 `PGC_S_SESSION` 位于序列末尾。

### `config_string` / `config_int` 的值字段

以 `config_int` 为例：`ival`（当前值）、`boot_val`（编译期默认）、`min`/`max`（范围）、`gen`（生成函数，某些参数值运行时算出，如 `shared_buffers` 可能有生成器）、以及 `reset_val`、`session_val`、`source`、`reset_source`、`scontext` 等。`config_string` 的当前值是 `char *str`，`reset_val` 是另一个字符串指针，`guc_malloc` 在 `GUCMemoryContext` 里分配；还有 `assign_hook`、`show_hook`、`check_hook` 三个钩子，其中 `check_hook` 负责范围/格式校验（返回 false 则按 EL）而 `assign_hook` 负责把值同步到真正的全局变量（如 `work_mem` 的 `assign_hook` 并不存在，执行器直接读 GUC；而 `shared_buffers`、`max_connections` 之类需要重新分配资源的值，`assign_hook` 会做「需要重启」的判断并返回 `repl` 或 `restart`）。

### `GUC_STACK` 的节点与 `GucStackVal`

事务栈节点（`GucStack`）的字段包括：`prev`（指向下一层节点）、`status`（`GUC_SET`/`GUC_LOCAL`/`GUC_SET_LOCAL`/`GUC_SAVE`）、`source`（设置该值的来源）、`scontext`、`level`（嵌套层）、`masked`（`GUC_SET_LOCAL` 时被 `SET LOCAL` 挡住的那个 `SET` 值，一个 `GucStackVal`）、以及 `prior`（进入这一层之前的旧值 `GucStackVal`，即 save 或 local 要恢复到的值）。`GucStackVal` 是一个联合：对 bool/int/real 存一个标量，对 string 存一个 `char *`（在 `GUCMemoryContext` 里分配）。整条链在事务结束或回滚时由 `AtEOXact_GUC` 按 `nestLevel` 逐层弹出。

## 机制是什么


配置变量不止一种来源，也不止一个生效范围。GUC 用两个枚举把这两件事拆开：

- `GucSource` 描述**值从哪来**：`PGC_S_DEFAULT`（`boot_val`）、`PGC_S_DYNAMIC_DEFAULT`（初始化期算出来的默认）、`PGC_S_ENV_VAR`、`PGC_S_FILE`、`PGC_S_ARGV`、`PGC_S_GLOBAL`、`PGC_S_DATABASE`、`PGC_S_USER`、`PGC_S_DATABASE_USER`、`PGC_S_CLIENT`、`PGC_S_OVERRIDE`（强制改默认）、`PGC_S_TEST`、`PGC_S_SESSION`（`SET` 命令）。`PGC_S_INTERACTIVE` 不是一个真正的来源值，它是「错误严重度分界线」：位于它之上的来源出错直接报 ERROR，之下的只记 DEBUG。
- `GucContext` 描述**谁有权改**：`PGC_INTERNAL`、`PGC_POSTMASTER`（只能改配置文件并重启）、`PGC_SIGHUP`（改配置文件后 SIGHUP 生效）、`PGC_SU_BACKEND`、`PGC_BACKEND`、`PGC_SUSET`（超级用户）、`PGC_USERSET`（普通用户）。

两个轴是正交的：一个写入请求能否成功，既要看该变量允许的上下文是否覆盖请求方，也要看当前已生效值的来源优先级是否被新请求超越（`record->source > source` 时，若不属于「设默认值」情形就静默忽略并返回 -1）。

变量表本身是**一个**数组 `ConfigureNames[]`（`struct config_generic` 的连续数组，由构建期脚本从配置定义文件生成，不属于 guc.c 的源码），启动时被灌进一张以变量名为键的哈希表。没有第二套按前缀的索引：按前缀操作（例如扩展保留自己的命名空间）靠对哈希表做全表扫描实现。

它管的是**配置值本身的状态机**，不负责某个参数所影响的业务逻辑。`shared_buffers` 改完由缓冲池启动路径去分配内存，`work_mem` 改完由执行器在每次建排序时读一次——GUC 只保证「值合法、被记录、变更时触发变量自己的钩子」，不保证下游在什么时刻读到它。它也不负责把会话设置传给并行 worker：那是并行执行侧读取 GUC 状态再重建，属于另一个机制。

GUC 把「配置变量」抽象成一条记录（`config_generic` 加具体类型的值字段），并围绕它实现三件事：**优先级**（来源越低越容易被更高来源覆盖，`PGC_S_DEFAULT` 最低、`PGC_S_OVERRIDE` 最高；`PGC_S_INTERACTIVE` 是错误严重度分界线而非来源）、**权限**（`GucContext` 决定谁能改：`PGC_USERSET` 任何人都能、`PGC_SUSET` 超级用户、`PGC_SIGHUP` 改配置文件+重载、`PGC_POSTMASTER` 改配置文件+重启、`PGC_INTERNAL` 只能内部改）与**事务语义**（`SET`/`SET LOCAL`/`SAVE` 通过一个带层级的栈记录旧值，`AtEOXact_GUC` 在事务结束时提交或回滚）。三条规则各管一件事，互不替代：优先级管「这个赋值能不能盖过当前值」，权限管「这个来源的人有没有资格改」，事务语义管「这个赋值在什么时候失效」。

## 怎么实现的


1. `InitializeGUCOptions` 在启动早期运行：先 `pg_timezone_initialize`（因为 `log_line_prefix` 早期就可能带时区，而 `elog` 会在 GUC 就绪前用到它），再 `build_guc_variables` 建立 `GUCMemoryContext` 与哈希表。`build_guc_variables` 先用 `for (int i = 0; ConfigureNames[i].name; i++)` 数出内建变量数以确定哈希容量，再逐条插入。
2. 建表之后，`InitializeGUCOptions` 用 `hash_seq_init` / `hash_seq_search` 遍历每个 `GUCHashEntry`，对每条变量调用 `InitializeOneGUCOption`。这一步**会调钩子**：以 `PGC_BOOL` 分支为例，它先 `call_bool_check_hook(..., PGC_S_DEFAULT, LOG)`，返回假就 `elog(FATAL, "failed to initialize %s to %d")`；通过后再调 `conf->assign_hook(newval, extra)`，最后把值同时写进当前值与 `reset_val`。也就是说默认值不是「绕过校验直接写入」，而是**经过与正常赋值同一组钩子**。
3. `SetConfigOption` 是 GUC 对外的一层薄包装，只做签名收敛：它固定 `GUC_ACTION_SET`、`changeVal = true`、`elevel = 0`、`is_reload = false`，然后转给 `set_config_option`。真正的判定逻辑在 `set_config_option` → `set_config_with_handle` 里。它**不是**「会话专用入口」——配置文件加载、`ALTER SYSTEM`、并行 worker 恢复都在用同一个下层函数，区别只在传入的 `source`、`context` 与 `action`。
4. `set_config_with_handle` 的判定顺序是：按名字查变量（查不到且允许建占位就建占位，否则报错）→ 检查变量是否 `GUC_NO_RESET`（`value == NULL` 的 reset 请求会被拒）→ 计算 `makeDefault`（`changeVal && source <= PGC_S_OVERRIDE && (value != NULL || source == PGC_S_DEFAULT)`，决定是否顺带写 `reset_val` 与栈值）→ 比较 `record->source > source` 决定是否忽略 → 按 `vartype` 分派解析与校验 → 类型 `check_hook` 与 `assign_hook` → 用 `GucAction` 决定往事务级栈上压值。
5. `GucAction` 只有三个值：`GUC_ACTION_SET`（普通 `SET`）、`GUC_ACTION_LOCAL`（`SET LOCAL`）、`GUC_ACTION_SAVE`（函数内的临时赋值，配合 `GUC_ACTION_SAVE` 时不能用于 `GUC_NO_RESET` 变量）。事务语义由 `push_old_value` 与 `GUCNestLevel` 实现：嵌套层级为 0 时什么都不压；同一层级重复设置时按动作合并状态——`SET` 覆盖同层更早的动作（若此前是 `GUC_SET_LOCAL` 状态，先丢掉被遮挡的旧值），`SET` 后紧跟 `SET LOCAL` 时把 `SET` 的值存进 `masked` 并把状态升为 `GUC_SET_LOCAL`。事务结束由 `AtEOXact_GUC(isCommit, nestLevel)` 按层弹出或提交。
6. `ExecSetVariableStmt` 是 SQL 层的接线。它先算 `action = stmt->is_local ? GUC_ACTION_LOCAL : GUC_ACTION_SET`，并行模式下直接拒绝（`cannot set parameters during a parallel operation`）。按 `stmt->kind` 分派：`VAR_SET_VALUE` / `VAR_SET_CURRENT` 调 `set_config_option` 传实际值；`VAR_SET_DEFAULT` 贯穿到 `VAR_RESET`，两者都传 `value = NULL`；`VAR_RESET_ALL` 走 `ResetAllOptions`。传 `NULL` 的含义是「回到 `reset_val`」，不是「无条件回编译期默认」——`reset_val` 在会话建立时已被数据库级/角色级默认改写过，所以 `RESET` 到此为止；只有当事务内发生过叠加赋值，才由 `AtEOXact_GUC` 还原 prior 值。语句末尾还会调 `InvokeObjectPostAlterHookArgStr(ParameterAclRelationId, ...)`，让 `ALTER` 类钩子能观察到这次参数变更。
7. 自定义变量走的是「先占位、后替换」而不是「先真空、后填充」：`find_option(..., create_placeholders = true)` 在遇到未知名字时调 `add_placeholder_variable`，建出一个 `vartype = PGC_STRING`、带 `GUC_CUSTOM_PLACEHOLDER`、`GUC_NO_SHOW_ALL`、`GUC_NOT_IN_SAMPLE` 标志的占位记录，值全是 NULL。等到扩展的 `_PG_init` 调 `define_custom_variable` 时，它先断言新变量自身 `check_GUC_init` 通过，再在哈希表里找同名占位；找到占位就检查它确实是 `GUC_CUSTOM_PLACEHOLDER`（否则 `attempt to redefine parameter` 报 ERROR），`InitializeOneGUCOption` 初始化新变量，用 `hentry->gucvar = variable` **原地替换**哈希槽位，`RemoveGUCFromLists(pHolder)` 摘掉占位登记，然后把占位期间攒下的 `reset_val` 与栈值用 `set_config_option_ext` 逐条重放到真实变量上——重放失败只报 WARNING 而不抛 ERROR，因为扩展可能正加载到一半。

实现上有几个值得注意的点：**默认值也过钩子**。`InitializeOneGUCOption` 建表时对每个变量调 `check_hook` 与 `assign_hook`，默认值非法即 `FATAL` —— 代价是钩子必须能在「还没有数据库、没有会话」的极早期上下文里运行，依赖未初始化子系统的变量只能把 `boot_val` 设成不触发那条路径的保守值。**单数组 + 单哈希表**。变量定义由构建期脚本生成 `ConfigureNames[]`，运行期灌进一张哈希表；没有第二套按前缀的索引，`MarkGUCPrefixReserved` 用全表扫描匹配前缀。**设置入口收敛**。`SetConfigOption` 只是固定了参数的薄包装，真正的逻辑在 `set_config_option`/`set_config_with_handle`：查变量（或建占位）→ 拒 `GUC_NO_RESET` → 算 `makeDefault` → 比来源优先级 → 按类型解析 → `check_hook`/`assign_hook` → `push_old_value`。**事务栈**：`GUCNestLevel` 是层数，`push_old_value` 在 `level > 0` 时记录旧值；同一层重复设置要合并状态（`SET` 覆盖同层更早动作；`SET` 后 `SET LOCAL` 存 `masked` 并升为 `GUC_SET_LOCAL`），`AtEOXact_GUC(isCommit, nestLevel)` 在提交或回滚时按层处理。**占位/替换**：扩展定义变量前配置里已出现的名字由 `add_placeholder_variable` 接住（`PGC_STRING` + `GUC_CUSTOM_PLACEHOLDER` 标志、值全空），扩展加载时 `define_custom_variable` 原地替换哈希槽位并重放攒下的值（重放失败只 WARNING，因为扩展可能加载到一半）。

## 一次操作里数据怎么变


把一次 `SET work_mem = '64MB'` 落到具体状态。

`exec_simple_query` 识别这是一条 utility 语句，走 `standard_ProcessUtility` → `ExecSetVariableStmt`。`ExecSetVariableStmt` 看 `stmt->is_local` 为假，令 `action = GUC_ACTION_SET`；`stmt->kind` 是 `VAR_SET_VALUE`，于是调 `set_config_option("work_mem", "64MB", PGC_USERSET, PGC_S_SESSION, GUC_ACTION_SET, true, 0, false)`。

`set_config_option` 只是把参数转给 `set_config_with_handle`（带一个空 handle）。后者按名字在哈希表里找到 `work_mem` 的 `config_int`（类型是整数，单位 kB）。先算 `makeDefault`：`changeVal` 为真、`source`（`PGC_S_SESSION`）不比 `PGC_S_OVERRIDE` 高，但 `value != NULL`，所以条件 `value != NULL || source == PGC_S_DEFAULT` 成立？—— 注意源码的这个表达式还带 `source <= PGC_S_OVERRIDE` 的前提，会话里的 `SET` 满足它，但因为 `value != NULL` 时 `makeDefault` 为假（它只对「设默认值/重置」这类请求为真），所以不会改写 `reset_val`。然后比较来源：若当前来源是 `PGC_S_FILE`（优先级更低），则 `record->source > source` 为假，不忽略。接着按类型解析 `"64MB"` 为 65536（kB），检查范围（`check_hook`），最后用 `action = SET` 把旧值压上事务级栈（若 `GUCNestLevel > 0`，即确实在事务中）。事务提交时 `AtEOXact_GUC(true, nestLevel)` 遍历栈，把 `GUC_SET` 的变更保留下来（清掉栈节点，`reset_val` 不变）；若事务回滚，则恢复栈里保存的旧值。

如果语句是 `SET LOCAL work_mem = '64MB'`，`action` 变成 `GUC_ACTION_LOCAL`，事务提交时 `AtEOXact_GUC` 会把值恢复为之前的值 —— 也就是说 `SET LOCAL` 的效果只在事务内有效。若在同一事务里先 `SET work_mem = '32MB'`、再 `SET LOCAL work_mem = '64MB'`，栈节点的状态变成 `GUC_SET_LOCAL` 并保存了 `masked` 值；提交时最终值是 `32MB`（`SET` 的效果），回滚时则回到 `SET` 之前的值。

### 对比：一条 `ALTER SYSTEM SET` 的数据变化

`ALTER SYSTEM SET work_mem = '64MB'` 不走 `ExecSetVariableStmt` 的 `SET` 分支，而是把设置写进 `postgresql.auto.conf`（并调用 `pg_reload_conf()` 风格的流程）。因此它的数据变化是「写文件」而不是「改内存」：文件被写入一行 `work_mem = '64MB'`；随后通过 SIGHUP 触发的重载调用 `ProcessConfigFile(PGC_S_FILE)`，把文件里的每个参数用 `set_config_option(name, value, context, PGC_S_FILE, GUC_ACTION_SET, true, 0, true)` 重新应用。因为来源是 `PGC_S_FILE`（优先级低于 `PGC_S_SESSION`），如果某个会话已经用 `SET work_mem` 改过值，那个会话不会被配置文件重载覆盖；而普通会话在重载后读到的是新的 `PGC_S_FILE` 值。这条路径也解释了为什么「一次 `ALTER SYSTEM`」的生效需要重载（默认 `SIGHUP` 是自动发给所有后端并触发 `ProcessConfigFile` 的），以及为什么重启级的参数会带上 `pending_restart` 标志。

### 另一个细节：`GUC_IS_OUT_OF_DATE`

某些变量在值改了之后，`GetConfigOption*` 类接口或下游读取时可能发现它「过时」：GUC 用一个状态位 `GUC_IS_OUT_OF_DATE`（以及 `config_generic.status`）标记。典型场景是 `shared_buffers` 这种需要重启的变量：会话里设了新值会立刻反映在 `SHOW shared_buffers` 上，但实际内存池大小要重启才变，于是 `pending_restart` 之类的视图列由此产生。另外，当配置文件加载时某个变量已由更高来源覆盖，GUC 不会把它标成过时，而是保持原值并记下来源 —— 这使得「重启后生效」的判断必须结合来源与实际应用状态一起看。

## 边界与常见误解


- **误解：GUC 一改，下游立刻用新值。** 不保证。GUC 只负责「值合法、被记录、变更时触发变量自己的钩子」；下游在自己需要的时刻读它（`work_mem` 在建排序时读、`shared_buffers` 需要重启）。
- **误解：`SET` 等于改配置文件。** 完全不同：`SET` 是 `PGC_S_SESSION` 来源的会话级变更，不写盘；要持久化得用 `ALTER SYSTEM`（写入 `postgresql.auto.conf`）。
- **误解：`RESET` 回到编译期默认。** 不，`RESET` 回到 `reset_val`，它可能已被数据库级/角色级默认（`ALTER DATABASE ... SET`、`ALTER ROLE ... SET`）改写过。
- **误解：在一个会话 `SET` 后另一个会话立刻可见。** 不会，每个会话有自己的 GUC 值；并行 worker 的 GUC 恢复是并行执行侧的事，不在本页。
- **误解：默认值不会被校验。** `InitializeOneGUCOption` 会调 `check_hook`/`assign_hook`，失败即 `FATAL`。
- **误解：变量表按前缀有索引。** 没有：只有一个 `ConfigureNames[]` 生成的数组和一张按名哈希表，前缀操作靠全表扫描。
- **边界**：本页只讲配置值本身的状态机。各参数的业务效果、下游何时读值、并行 worker 的 GUC 恢复都属于别的机制页。

- **误解：`SET` 会说明「值被谁用了」。** 不会。GUC 只把值存下来，读取方各自在需要时来读；调用 `GetConfigOption*` 得到的永远是当前 GUC 值，不代表某个已有对象（比如一次排序用的内存）会跟着变。
- **误解：`PGC_S_INTERACTIVE` 是一个来源。** 它只是错误严重度的分界线：来源在它之上（更接近 `PGC_S_SESSION`）的错误报 `ERROR`，之下只记 `DEBUG`。

## 关键取舍

- **源码事实：`ConfigureNames[]` 是单数组 + 一张哈希表，没有前缀索引。** `build_guc_variables` 线性数数组长度、`get_guc_variables` 全量取指针后 `qsort` 按名排序；`MarkGUCPrefixReserved` 用 `hash_seq_init` 全表扫描匹配前缀，`reserved_class_prefix` 只是一个保留前缀列表。放弃的是「按前缀 O(log n) 查找」，换来只有一份权威数据结构、不会出现两份索引不一致。若加前缀索引，`define_custom_variable` 原地替换槽位、`free_placeholder` 删除记录这些改动都要同步维护索引，而这类操作在运行期极稀疏。
- **源码事实：`InitializeOneGUCOption` 会调 `check_hook` 与 `assign_hook`，失败即 `elog(FATAL)`。** 这意味着编译期默认值也要过变量作者写的校验，一个写错的默认值在启动阶段就会明确失败，而不是带着非法值跑起来。代价是钩子必须能在「还没有任何会话、没有数据库连接」的极早期上下文里安全执行；如果钩子依赖某个尚未初始化的子系统，就只能把 `boot_val` 设成不触发那条路径的保守值。
- **源码事实：`SetConfigOption` 固定 `GUC_ACTION_SET`，事务级语义靠 `GucAction` 与 `push_old_value` 区分。** 把「改值」与「改值的可回滚性」拆成两个参数，好处是配置文件加载这类不具事务性的路径不必伪造一个事务上下文；代价是同名动作有两个同义词（`SetConfigOption` 与 `set_config_option(..., GUC_ACTION_SET, ...)`），调用点必须清楚自己走的是哪一条。
- **源码事实：`RESET` 传 `value = NULL` 回到 `reset_val`，而不是回 `boot_val`。** `reset_val` 在启动与会话建立时已被 `PGC_S_DATABASE` / `PGC_S_USER` 等更高优先级来源改写过，所以 `RESET` 的语义是「回到本会话看到的默认」。代价是同一句 `RESET` 在不同角色、不同数据库下结果不同；若统一回 `boot_val`，`ALTER DATABASE ... SET` 与 `ALTER ROLE ... SET` 就失去意义。
- **源码事实：自定义变量必须先占位再替换，且重放失败只报 WARNING。** 占位让配置文件里写扩展参数不至于在扩展加载前就报「未知变量」，而「只警告不报错」保证一个非法值不会打断扩展自身的加载流程。代价是存在「记录存在但无效」的中间态（`GUC_CUSTOM_PLACEHOLDER` 且值为 NULL），读取方必须能区分它与正常未设置；若不允许占位，那么加载顺序就必须严格到「配置文件解析晚于所有扩展 `_PG_init`」。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/utils/misc/guc.c` | `InitializeGUCOptions` | 启动期建立变量哈希表，逐条调 `InitializeOneGUCOption` 灌入默认值并执行校验/赋值钩子 |
| `src/backend/utils/misc/guc.c` | `SetConfigOption` | 对外薄包装：固定 `GUC_ACTION_SET` 与 `changeVal = true` 后转给 `set_config_option` |
| `src/backend/utils/misc/guc.c` | `define_custom_variable` | 扩展注册：查同名占位、原地替换哈希槽位、重放占位期攒下的 reset 与栈值 |
| `src/backend/utils/misc/guc_funcs.c` | `ExecSetVariableStmt` | SQL `SET` / `SET LOCAL` / `RESET` / `RESET ALL` 到 `set_config_option` 的分派与并行模式拒绝 |

- `src/backend/utils/misc/guc.c`：`InitializeGUCOptions`、`build_guc_variables`、`InitializeOneGUCOption`、`SetConfigOption`、`set_config_option`、`set_config_with_handle`、`push_old_value`、`AtEOXact_GUC`、`ResetAllOptions`、`define_custom_variable`、`add_placeholder_variable`、`MarkGUCPrefixReserved`。
- `src/backend/utils/misc/guc_funcs.c`：`ExecSetVariableStmt` 及各 `SET`/`SHOW`/`RESET` 相关的 SQL 函数。
- `src/include/utils/guc.h` 与 `guc_int.h`：`GucSource`、`GucContext`、`GucAction`、`config_generic` 等定义。
- `src/backend/utils/misc/guc_tables.c`（或生成的配置定义）：`ConfigureNames[]`。

## 参考

- [PostgreSQL 文档：参数设置](https://www.postgresql.org/docs/current/config-setting.html) —— 支撑 `SET` / `RESET` / `SET LOCAL` 的用户可见语义与作用范围
- [PostgreSQL 文档：pg_settings 视图](https://www.postgresql.org/docs/current/view-pg-settings.html) —— 支撑 `pending_restart`、`source`、`context` 三列与 GUC 内部字段的对应关系
- [PostgreSQL 官方源码：GUC 核心实现](https://github.com/postgres/postgres/blob/master/src/backend/utils/misc/guc.c) —— 支撑变量表构建、`GucSource`/`GucContext` 判定、`push_old_value` 与 `define_custom_variable` 的实际流程
- [PostgreSQL 官方源码：SET/RESET 语句接线](https://github.com/postgres/postgres/blob/master/src/backend/utils/misc/guc_funcs.c) —— 支撑四种语句分支与 `value = NULL` 的 reset 语义

## 与主核 / AI 的关系


主核当前没有等价的「多来源 + 多上下文」配置子系统，配置主要以启动参数与编译期常量为表达。对照时可借鉴两点：一是把「值的合法性判定」与「值生效后触发谁」拆开，合法性判定放在写入路径而不是读取路径；二是需要重启的参数要有显式的待生效状态（GUC 用 `GUC_PENDING_RESTART` 位标记并由 `pg_settings.pending_restart` 对外暴露），而不是静默丢弃用户请求。但不应据此推断主核存在同名变量表、相同钩子机制或事务级配置栈。

GUC 是「配置即数据」的一个较完整的实现：把来源、权限、事务语义拆成三个独立维度，每一种都用明确的数据结构表达；把「默认值」也当成一次经过校验的赋值；把「扩展的配置」用占位机制接住「配置先于代码」的时序问题。对自研内核的启发是：配置系统不要只做成「一个全局变量加一个 setter」—— 一旦有了多层来源（默认、配置文件、会话、函数临时保存）和事务回滚，就需要一个能记录旧值并支持分层的状态机，以及一条清晰的「谁能改」的权限规则。

