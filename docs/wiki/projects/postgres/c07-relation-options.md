---
project: postgres
feature: relation-options
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/common/reloptions.c
    symbols: [add_reloption_kind, transformRelOptions, parseRelOptions]
---

# Relation options

<figure class="wiki-viz" data-viz="postgres-c07-relation-options" data-kind="flow-chart" data-title="关系选项（reloptions）：注册、转换与解析"></figure>

## 一句话职责


Relation options 注册各类 relation 可接受的存储参数，将 SQL/catalog 中的文本键值安全解析成访问方法可直接读取的结构化配置。

关系选项是一套把「目录里存的文本参数」变成「内存里类型化字段」的机制：`add_reloption_kind` 与 `add_reloption` 负责注册，`transformRelOptions` 负责 DDL 时的文本合并，`parseRelOptions` 与 `build_reloptions` 负责运行时的解析并填进调用者定义的结构体。

## 先讲个场景


建表时可以写 `CREATE TABLE t (a int) WITH (fillfactor = 70)`；建索引时可以写 `CREATE INDEX ... WITH (fillfactor = 90)`；`ALTER TABLE ... SET (...)` 也能改。这些括号里的参数叫关系选项（reloptions）：它们不是列，也不是普通类型，却决定了这个关系或索引的物理行为 —— 页里留多少空闲空间、自动清理什么时候来、并行构建时用多少并发。
这些参数要活很长：必须存进系统目录，随表一直存在。但「存」和「用」的需求不一样。存要能容纳以后新增的参数而不改目录格式，所以存成文本数组最简单：每个元素是一段 `名字=值`。用则要快、要类型安全：索引分裂时大概每秒好几次问「这张表的填充率是多少」，不能每次都去解析字符串。于是系统在两者之间架了一层：**注册表**说明有哪些选项、属于哪个参数族、什么类型、默认值与取值范围；**转换**负责 DDL 时的文本合并；**解析**负责运行时把文本变成结构体字段。
这一层支撑的不只是堆表。索引访问方法、TOAST 表、视图、属性和其他关系类型各有各的参数族（kind），同名参数可以在不同族里有不同定义。扩展也可以取得自己的 kind 并注册任意数量的选项。这一页讲的就是这个注册、转换、解析、填入结构体的机制，以及扩展怎么接入。它不规定 fillfactor 等参数在行为上怎么被解释 —— 那是各个消费者的职责。

## 数据结构长什么样


### 注册信息：`relopt_gen` 与派生结构

基础结构 `relopt_gen`：`const char *name`（注释说它必须在第一个字段，因为要作为注册表的结束标记来判空）、`desc`、`uint32 kinds`（这个选项属于哪些参数族的位掩码）、`LOCKMODE lockmode`（修改它所需的最小锁级别）、`int namelen`、`relopt_type type`（布尔、三态、整数、实数、枚举、字符串）。派生结构在它之后追加自己类型的东西：`relopt_bool` 只有 `default_val`；`relopt_ternary` 没有默认值（三态本来就是「未设置」有意义）；`relopt_int` 有 `default_val`、`min`、`max`；`relopt_real` 是同样三项的 double 版；`relopt_enum` 有 `members`（字符串到符号值的映射数组，以空结尾）、`default_val`、`detailmsg`；`relopt_string` 有 `default_len`、`default_isnull`（默认是不是空串）、`validate_cb`（对输入的校验回调）、`fill_cb`（往结构体里填的实际方式）、`default_val`。

### 解析出来的中间表示：`relopt_value`

`relopt_value` 每一项对应一个已注册的选项（是该 kind 的候选）：`relopt_gen *gen` 指回注册元数据，`bool isset` 表示用户有没有显式给值，还有一个联合体存值：`bool_val`、`ternary_val`、`int_val`、`real_val`、`enum_val`、`string_val`（字符串另外分配）。解析函数返回的是一个这样的数组。

### 填结构体的对照表：`relopt_parse_elt`

调用者用一张小表告诉 `build_reloptions` 自己期望的结果结构体长什么样：每项是 `{const char *optname; relopt_type opttype; int offset;}` —— 选项名、期望类型、该字段在结果结构体里的字节偏移。框架按这张表把解析到的值填进调用者分配的结构体。堆表与 TOAST 用同一个 `StdRdOptions` 结构：里面是 `fillfactor`、一组 `AutoVacOpts`（自动清理的启用阈值、清理与分析的缩放因子、成本延迟等）、日志相关的选项、`toast_tuple_target` 等。索引各自定义自己的结果结构（例如 btree 的并发构建与去重相关选项）。

### kind 的位分配

`relopt_kind` 是一个枚举的位：`RELOPT_KIND_HEAP`、`RELOPT_KIND_TOAST`、`RELOPT_KIND_BTREE`、`RELOPT_KIND_HASH`、`RELOPT_KIND_GIN`、`RELOPT_KIND_GIST`、`RELOPT_KIND_SPGIST`、`RELOPT_KIND_BRIN`、`RELOPT_KIND_ATTRIBUTE`、`RELOPT_KIND_VIEW` 等，一直到 `RELOPT_KIND_MAX`。内建的是固定的位；扩展调用 `add_reloption_kind()` 得到一个空闲位（从下一个可用位置左移，达到上限就报错）。因为存在 `uint32` 里，这条路最多能容纳 32 个族。注册表数据放在 `TopMemoryContext` 里的动态数组里，每次增加条目后置一个「索引需重建」的标志，下一次按 kind 查找时重建按 kind 分组的指针与计数。

### 存储形式

目录里是 `text[]`：每个元素是 `name=value`（布尔值也是 `=true`/`=false` 这样的文本），不带命名空间前缀。命名空间只出现在 SQL 的输入里（`WITH (myext.foo = 1)`），用于区分不同扩展的同名参数，在转换时匹配与校验，之后不进入目录的文本。

### 为什么用「名字 → 偏移」的对照表而不是反射

`build_reloptions` 并不认识调用者的结构体类型：C 语言没有运行期反射，选项名叫 `fillfactor`，结构体里的字段也许叫 `fillfactor`、也许在嵌套的 `autovacuum` 子结构里。解决办法是让调用者提供一张表 `relopt_parse_elt`，每项写清楚「选项名、类型、该字段在结构体里的字节偏移」。框架解析得到值之后按偏移写入。表本身在每个消费者那里是静态常量，只写一遍，调用时传指针和长度即可。这种设计让同一个解析器服务完全不同的结构体，而代价是偏移必须手工维护 —— 改结构体布局时若忘了改这张表，写到错误的位置不会报错，只会悄悄地坏掉。

## 机制是什么


Reloptions 的声明包括名字、类型、适用 kind、默认值/范围、字符串校验器与所需锁模式。内建和扩展 AM 用 kind 区分 heap、TOAST、各索引 AM 等参数族；扩展可调用 `add_reloption_kind` 取得新的 kind，再注册针对该 kind 的 bool、int、real、enum 或 string 参数。解析结果通常写入 `StdRdOptions` 或 AM 自己定义的字节结构，heap 的 `StdRdOptions` 包含 fillfactor、TOAST 配置以及 `AutoVacOpts` 一类 autovacuum 覆盖值。

`transformRelOptions` 处理 DDL/ALTER 的 `DefElem` 列表，生成保存在 catalog 的 text array 字符串形式，并按 namespace 替换旧值或保留未改的键。`parseRelOptions` 则按目标 kind 找到已注册选项，解析键值、应用默认值并可验证重复、未知选项、类型和值域。该层不规定 tuple 物理编码；fillfactor 等参数的消费者才在页空间策略、vacuum 调度等处解释配置。

这套机制解决的是「配置要可扩展、要持久化、要读取快」三件事之间的张力。可扩展：新增一个参数只需要在注册表里加一条，并在结果结构体里加一个字段，不需要改系统目录。持久化：存成文本数组，任何版本都能读。读取快：打开关系时解析一次，之后读结构体字段。代价是多了一层需要维护的对应关系（注册名、对照表里的偏移、结构体里的字段三者必须对上）。

## 怎么实现的



1. 注册时，`add_reloption_kind` 将下一个可用 bit 左移分配给扩展 kind，并在达到 `RELOPT_KIND_MAX` 时报告超限；`add_reloption` 将 option 元数据放入 TopMemoryContext 中的动态表，并标记需要重建解析索引。
2. 每个 `relopt_gen` 带 option 名、kind mask、类型、锁模式和名字长度；对应类型结构还持有 default/min/max、enum 成员或 string validator。kind mask 允许参数仅对特定关系类型有效，而同名参数可分别属于 heap、btree 等不同 kind。
3. DDL 侧 `transformRelOptions` 遍历已有 text array 与新 `DefElem`：同 namespace 同名旧项被替换，其他旧项保留；检查 namespace 是否被允许，RESET 禁止携带值；新选项序列化为 `name=value`，不写 namespace 到 catalog array。无显式参数值时按布尔 true 解释。
4. 读配置时 `parseRelOptions` 根据 `kind` 选出候选定义，先把每个 option 置为未显式提供，再由 `parseRelOptionsInternal` 匹配 text array 项。启用 validate 时对重复项、未知名称、bool/int 范围、enum 成员、字符串回调执行错误检查；不验证模式用于读已存 catalog 值，避免把历史合法配置按新输入流程处理。
5. `build_reloptions` 按选项表和结构体字段偏移分配解析结果、填入默认值/已设置值；local reloptions 可额外执行整组 validator。字符串值采用独立或尾随分配，调用方需按返回结构生命周期管理。
6. `heap_reloptions` 按 relation kind 选 HEAP 或 TOAST kind 的参数集合；TOAST 关系还调整默认 fillfactor 与 analyze 阈值。实际打开关系时解析结果挂在 `rd_options`，消费者通过 relation option accessor 或结构字段读取，而不是每次重新解析 text array。

关于「校验分两层」再说明一点：`transformRelOptions` 面向的是 SQL 语法层面的合法性问题（命名空间对不对、RESET 有没有带值、值是不是留空），它不关心某个参数是否存在、类型是否正确；那部分在解析时做。这样做的好处是同一个转换函数可以在不知道参数具体定义的情况下完成文本合并（比如它做合并时并不需要知道 fillfactor 是何物）。另一层含义是：`validate` 为假的分支让老的、在某些方面不再合法的目录值继续可读，这为升级留余地。

还有一个容易踩的点是选项之间的依赖：有些参数只在另一个参数打开时才有意义，这种校验不可能逐个参数做，只能等所有值都填进结构体之后再用整组的 `validator` 检查。这就是 `build_reloptions` 最后一个参数存在的理由。

再补充两点。其一，`parseRelOptions` 得到的值数组是临时分配（当前内存上下文）的，只在构建过程中有用；`build_reloptions` 会把它释放或交给调用者决定，最终留在关系上的只是结果结构体。字符串选项的处理比较特别：在值数组里是一个指针，在结果结构体里可能被复制到结构体尾部或另行分配，这取决于调用者是否要求字符串值以这种形式保存；销毁结果结构体时要记得这一点。

其二，注册表的「按 kind 分组」是惰性重建的：新增选项时设置一个标志，下一次需要按 kind 查找时才重新整理。因为注册发生在进程启动或扩展加载时，之后多是只读访问，这样就把开销摊到了真正使用之前。

## 一次操作里数据怎么变


### 注册一个选项

内建参数大多通过 `add_bool_reloption`、`add_int_reloption`、`add_real_reloption`、`add_enum_reloption`、`add_string_reloption` 注册：每个函数先算出派生结构的尺寸，在 `TopMemoryContext` 里分配，填上 name、desc、kinds、lockmode、类型与自己的默认值/范围/成员/校验回调，再调 `add_reloption`。`add_reloption` 把这条元数据放进一个按 kind 组织的动态数组（`relopt_*` 数组，每个 kind 一个指针与一个计数，还有一个总数组），并在增加条目后标记索引过期。`add_reloption_kind` 返回一个尚未被占用的位：它先判断是否已经达到上限，再把当前的下一位分配出去并记录种类数。扩展通常在模块的初始化函数里做这两件事。

### DDL 时：transformRelOptions

`transformRelOptions(oldOptions, defList, nameSpace, ...)` 处理一次 `CREATE` 或 `ALTER` 的选项设置。它先把 `oldOptions`（一个文本数组 Datum）拆成一个字符串列表；遍历本次的 `DefElem` 列表，每个是一个 `name`、一个 `arg` 与 `defaction`（设置或重置）。对每一项：名字前面若带命名空间，就与传入的 `nameSpace` 比较，不属于这个命名空间的项要拒绝（由调用者根据场景决定）；把旧列表中同命名空间的同名项移除（这也就是「替换」）；检查 `RESET` 形式不能带 `arg`；若 `arg` 为空则按布尔真处理；否则把 `name` 与 `value_to_text(arg)` 拼成 `name=value`。处理完后，没有被替换的旧项保持原位保留，新项追加到末尾。最后把这些字符串按某种顺序拼接成一个新的文本数组 Datum 返回，由调用者写进目录。注意：这里的合并是**文本层面**的 —— 它并不校验值的类型与范围；真正的类型校验发生在解析时（并且有些检查需要看当前数据库状态或依赖类型输入函数，只有解析时做才合适）。

### 运行时：parseRelOptions

`parseRelOptions(options, validate, kind)`：先按 `kind` 从注册表中取出所有属于这一族的选项定义（若索引过期会先重建）；从文本数组中逐项拆出键值；对每一项查找同名且属于该族的定义：找不到时，`validate` 为真就报错「unrecognized parameter」，为假（读已存目录值）就忽略。对同一个选项出现两次的情况，`validate` 为真时报错；为假时后者覆盖（或保留最后的值）。然后按类型解析值：布尔接受 true/false/on/off 等；整数用 `strtol` 并检查 `min`/`max`；实数用 `strtod`；枚举在 members 里查字符串；字符串如果有 `validate_cb` 就调用它。结果写进 `relopt_value` 数组的对应项并置 `isset`。没在文本里出现的候选，其 `isset` 保持假。返回值是一个 `relopt_value` 数组（以 `gen` 为空的项标记结束，因为分配时多留了一个哨兵）。

### 从值到结构体：build_reloptions

`build_reloptions(options, validate, kind, structure_size, relopt_parse_elt *tab, nrelopts, validator)`：调用 `parseRelOptions` 拿到值数组；`allocateReloptStruct(base_size, options, numoptions)` 按基础大小加上字符串所需的额外空间分配结果结构体；对 `tab` 里的每一项，用名字在值数组中查找，若找到且 `isset` 就按类型写入结构体中 `offset` 处（整数、实数、布尔直接写，字符串则把指针或内联内容放进去并记住长度）；若没设置，就写入注册时的默认值。最后，如果调用者给了整组 `validator`，就以整组已填好的结构体与值数组为参数调用它做跨选项检查（例如 TOAST 的 `autovacuum_enabled` 与分析阈值之间的一致性）。结果返回给调用者保存。

### 挂到关系上并读取

`heap_reloptions(relkind, reloptions, validate)` 是堆表的入口：`relkind` 为 TOAST 类时用 `RELOPT_KIND_TOAST`，其他堆类用 `RELOPT_KIND_HEAP`；两者共用 `StdRdOptions` 结构但各有自己的默认值（TOAST 的默认填充率与自动清理阈值与普通表不同，因为它们写得更满、清理更积极）。索引的入口是 `index_reloptions`，它把活转给该索引访问方法的 `amoptions` 回调（例如 btree 的选项解析函数），由那一个函数自己调 `build_reloptions` 与自己的结构体/对照表。结果被挂在关系的 `rd_options` 上，生命周期随 relcache。上层读取时用的是访问器函数（例如 `RelationGetFillFactor(rel, defaultFillFactor)` 返回填充率或默认值），或者由消费者直接读结构字段。运行时不会再去解析目录里的文本。

## 边界与常见误解


- 以为 reloptions 就是列选项或普通 GUC：不是。它们属于某个具体的关系或索引，存在目录里，随对象存在。
- 以为 DDL 时就会校验值：转换只做文本合并；大多数类型与范围校验发生在解析时（有的校验还需要看当前对象状态）。
- 以为目录里存的是结构体：不是，存的是文本数组；结构体在开放关系时由 relcache 解析出来挂在 `rd_options`。
- 以为名字在全局唯一：不是。同一个名字（比如 fillfactor）可以在多个 kind 里各有自己的定义；解析时按 kind 筛选。
- 以为命名空间被保存进目录：不是。命名空间只用于 SQL 输入的匹配与校验，目录中的文本不含它。
- 以为 `ALTER` 没提到的旧项会被清掉：不会。转换时只替换本次同名（同命名空间）的项，其余的保留。
- 以为 `RESET` 可以带值：不可以，`transformRelOptions` 会检查并拒绝。
- 以为可以无限注册新的 kind：不可以，`uint32` 位掩码，上限约 32 个族，超过会报错。
- 以为 `validate = false` 等于不解析：它仍然解析并填值，只是对未知名字、重复项、越界容忍（用于读历史存档的值）。
- 以为选项本身定义行为：不是。解析出的字段还要由消费者解释；例如 fillfactor 怎么用由页分裂/插入的代码决定。
- 以为字符串选项的内容指向输入文本：不是，`build_reloptions` 会把字符串复制到结果结构体的附加空间里（或另行分配），其生命周期由调用者管理。

## 关键取舍


- 源码事实：catalog 存储形式是可变文本数组，而运行时按 kind 解析为字段结构；`parseRelOptions` 支持 `validate` 开关。架构推论：灵活可扩展的 catalog 表示与运行期高效读取分离，代价是每次构建 relcache 配置要做一次解析；若直接在 catalog 增加每种 option 专用列，查询快但扩展 AM/新参数需要系统目录迁移。
- 源码事实：`add_reloption_kind` 用 bit mask 分配 kind，选项按 kind 筛选；同名 `fillfactor` 可因 AM kind 而有不同定义。架构推论：一套 parser 可服务多 AM 而保留参数语义边界；若用全局名字唯一表，索引与 heap 的同名参数将冲突或必须人为加前缀。
- 源码事实：`transformRelOptions` 保留 namespace 区分并按 namespace 替换，namespace 不写进最终 `name=value` 文本；未知或无效 namespace 在转换时拒绝。架构推论：namespace 是 SQL 输入路由与验证边界，不是持久化 option key 的组成部分；若省略 namespace 校验，不同扩展的选项可能被静默接收或覆盖。
- 源码事实：每个选项元数据记录 lockmode，整数、实数和字符串有各自验证路径，整组本地选项可注册 validator。架构推论：参数可声明修改时所需锁强度，并兼顾单字段与跨字段约束；统一只做字符串解析会把非法组合推迟到实际消费处，错误更难定位。

- **目录存文本、运行时存结构体**：两者各取所长；代价是打开关系时要解析一次。
- **按 kind 的位掩码分组**：同名参数可在不同对象类型中有不同定义；代价是每个 kind 占一位，总数有限。
- **三态布尔选项**：能区分「没设」「设真」「设假」，对「继承默认」有意义；代价是解析与读取比普通布尔多一个状态。
- **字符串选项的复制**：生命周期独立于输入文本；代价是分配与释放要小心处理。
- **validate 开关**：新输入与旧存档分开处理；代价是两条验证强弱不同的路径。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/common/reloptions.c` | `add_reloption_kind` | 为扩展访问方法发放新的 kind bit，供之后注册与解析其私有选项族。 |
| `src/backend/access/common/reloptions.c` | `transformRelOptions` | 将 DDL `DefElem` 按 namespace 与旧 text array 合并、校验并序列化为 catalog 形式。 |
| `src/backend/access/common/reloptions.c` | `parseRelOptions` | 按目标 kind 筛选注册表并从存储文本恢复带默认值/设置标志的结构化选项。 |

- `src/include/access/reloptions.h`：`relopt_gen` 及各派生结构、`relopt_value`、`relopt_parse_elt` 与对外函数声明。
- `src/backend/access/common/reloptions.c`：注册、转换、解析、填结构体全部实现。
- `src/backend/access/heap/heapam.c` 等：`heap_reloptions` 与消费者对 `rd_options` 的读取。

## 与主核 / AI 的关系


主核使用自身配置结构控制对象与索引行为，并无 PostgreSQL `reloptions` text-array + AM kind parser 的直接对应。可参考集中注册、类型校验和运行期结构化配置的模式；不要将 PostgreSQL fillfactor 或 autovacuum 参数名视作主核已有配置。

这是「配置注册表 + 插件扩展点」的一个典型实现：内核预先占据有限的位，扩展领取一个空闲位成为新的参数族，再在同一张表里登记自己的参数定义。这样内核不需要知道扩展的任何具体参数，解析入口却能统一服务所有族。类似的设计在需要「让外部模块注册配置项/扩展能力」的系统中很常见。

## 参考


- [PostgreSQL 文档：CREATE TABLE 存储参数](https://www.postgresql.org/docs/current/sql-createtable.html#SQL-CREATETABLE-STORAGE-PARAMETERS) —— 说明 relation storage parameters 的 SQL 设置入口。
- [PostgreSQL 官方源码：relation options parser](https://github.com/postgres/postgres/blob/master/src/backend/access/common/reloptions.c) —— 支撑 kind 注册、选项变换与解析/验证流程。

- [PostgreSQL 官方文档：CREATE TABLE 的参数（storage_parameters）](https://www.postgresql.org/docs/current/sql-createtable.html)
- [PostgreSQL 源码：reloptions.c](https://github.com/postgres/postgres/blob/master/src/backend/access/common/reloptions.c)
- [PostgreSQL 源码：reloptions.h](https://github.com/postgres/postgres/blob/master/src/include/access/reloptions.h)
- [PostgreSQL 官方文档：自动清理的参数](https://www.postgresql.org/docs/current/routine-vacuuming.html)

