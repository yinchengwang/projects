---
project: postgres
feature: tuple-attribute-mapping-conversion
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/common/attmap.c
    symbols: [make_attrmap, build_attrmap_by_position]
  - path: src/backend/access/common/tupconvert.c
    symbols: [convert_tuples_by_position, convert_tuples_by_name]
---

# Tuple 属性映射与转换

<figure class="wiki-viz" data-viz="postgres-c11-tuple-attribute-mapping-conversion" data-kind="flow-chart" data-title="元组属性映射与转换：列重排的预编译"></figure>

## 一句话职责


属性映射把输入 TupleDesc 的列号对应到输出 TupleDesc，并在两者物理列序不一致时重排 Datum 形成目标 tuple 或 slot。

`AttrMap` 记录「输出的每一列取输入的第几列」（0 表示空）；`build_attrmap_by_position` 与 `build_attrmap_by_name` 负责构造它；`TupleConversionMap` 与 `convert_tuples_by_*` 把它包装成可逐行重复使用的转换器，`execute_attr_map_tuple` 与 `execute_attr_map_slot` 执行重排。

## 先讲个场景


数据库里的一行数据是「按某个描述符的列顺序」排出来的字节。但在查询执行过程中，同一个逻辑行常常要以不同的列布局出现。最简单的例子是分区表：父表定义了列 (a, b, c)，某个分区可能因为早先做过删列/加列，它的物理列顺序与父表并不完全一样，或者某些位置的列已经被删掉（dropped）只是还占着属性号。再比如，一个查询的结果要送进一个临时的记录存储，接收方的行类型与发送方的行类型可能只是列的顺序不同；又比如某个函数返回 record，调用方拿到的是一个有自己描述符的一行，需要把它按目标类型重排。
处理这种事的办法是：把输入行按它的描述符「解构」成一组值，再按目标描述符把这组值重新排一遍、重新「构造」成字节。重排的规则就是一张映射表 —— 目标第 i 列取输入第几列的值，或者「没有来源」（那一列就填空值）。这张很小的映射表叫 `AttrMap`；把映射、输入与输出描述符、以及逐行用来解构和构造的工作数组打成一个包的叫 `TupleConversionMap`。建好转换器之后每来一行就执行一次，逐行复用这些数组。
这一页讲映射表的含义、按位置匹配与按名称匹配两种建立方式及其对类型与 dropped 列的检查、何时可以判定「根本不用转换」并直接返回空指针、转换器里存了什么、以及执行转换的三种入口。它明确只做**值的位置重排**：不做类型转换（不 coercion），也不推导元组的物理字节偏移。

## 数据结构长什么样


### `AttrMap`

两个字段：`AttrNumber *attnums` 与 `int maplen`。`maplen` 等于输出描述符的属性数（包含被删掉的列，因为它们仍然占据属性号）。`attnums[i]` 对应输出描述符中第 i 个属性（数组下标从 0 开始），它的值是输入描述符里的属性号（`AttrNumber`，从 1 开始，与目录和描述符的约定一致）；如果是 0，表示这个输出列没有任何输入来源，转换时会填入空值。`make_attrmap(maplen)` 分配这个结构并在当前内存上下文里清零数组，所以所有位置最初都是 0；`free_attrmap` 释放它。

### `TupleConversionMap`

`indesc` 与 `outdesc`：输入（源）与输出（目标）描述符，以引用方式存放（不复制）。`attrMap`：上面那张映射。工作数组四个：`invalues` 与 `inisnull`，长度是输入的属性数；`outvalues` 与 `outisnull`，长度是输出的属性数。它们存放解构后的输入值与待构造的输出值，也是空值标记。因为数组在创建转换器时分配一次，之后每一行都用同一对数组覆写，所以转换器不是线程共享的，调用时也必须注意上一次的值会被覆盖。

### 为什么描述符只存指针

描述符（`TupleDesc`）通常由 relcache 或执行器状态拥有，转换器只是短暂地拿它的指针而来。复制一份描述符既昂贵，又要处理那些带约束、默认值表达式的子结构的引用计数。所以约定是：转换器的生命周期必须在两端描述符之内 —— 调用者不能在转换器还活着时释放描述符。同样地，`free_conversion_map` 只释放映射、工作数组与转换器自身，不碰描述符。

### 一张映射能表达什么、不能表达什么

`attnums[i] = j` 只说明「目标第 i 列的值就是输入第 j 列的值」，没有别的。它不能表达「这一列由输入的两列相加得到」，也不能表达「这一列要从 int4 转成 int8」。之所以如此简约，是因为它的用途只是**把已经准备好的值重新排一下**：需要计算或转换的场合，上层执行器会先插入相应的投影（计算）节点，产出的行已经具有了目标侧需要的值，之后才轮到这张映射去对齐位置。理解这一点，就不会在此处寻找类型转换或表达式求值的代码 —— 它们不在这一层。

### 输入与输出描述符在转换器里的角色

`TupleConversionMap` 持有两端的 `TupleDesc`，不是因为它们决定映射（映射自身已经是一串列号），而是因为执行每一行时还需要它们：解构输入要输入描述符（知道每列是什么、怎么对齐），构造输出要输出描述符。这就是为什么工作数组会在创建时按两端各自的属性数分配好，而不是每次转换临时计算长度。

## 机制是什么


`AttrMap` 的 `attnums[]` 以输出列为索引，保存对应输入列的 1-based attnum；0 表示输出列无对应输入值，转换时产生 NULL。映射器支持按位置或按列名匹配，都会忽略 dropped 列并检查匹配列的类型约束。`TupleConversionMap` 除映射外还保存输入/输出描述符引用与 Datum/NULL 工作数组，供 tuple 运行时转换复用。

本页只负责描述符之间的属性对应及值重排，不改变源/目标描述符，不推导元组物理字段偏移，也不做类型 coercion。位置匹配用于列顺序本来应一致的接口；名称匹配适用于继承/分区等列号可能不同的关系。若映射为一一同序且无需处理 missing attribute，设置函数返回 NULL，调用方可以直接使用原 tuple/slot。

这一层解决的问题是「同一个逻辑行在不同地方有不同的列布局」，解法是显式的「列对应表」。它刻意只做位置重排这一件事：不改变列的类型（类型不匹配就报错），不推测应该怎么算，也不构造缺失的计算。需要类型转换时，上层会先做一次表达式层面的强制转换，然后才走到这张映射。这样分工的好处是这一层极简单、极快，任何复杂度都留在能表达语义的层次。

## 怎么实现的



1. `make_attrmap(maplen)` 在当前 memory context 分配 `AttrMap` 及零初始化的 `attnums[]`；长度按目标（输出）描述符属性数计算，dropped 输出列因初始化为 0 而保持空映射。
2. `build_attrmap_by_position` 顺序扫描输出属性，跳过 dropped 项，并在输入端向前寻找下一个非 dropped 属性。每对位置列都检查 type OID 及适用的 typmod；非 dropped 列数量不符或类型不匹配时报 datatype mismatch。
3. `build_attrmap_by_name` 对每个非 dropped 输出列按名称搜索输入描述符，找到后要求 type 与 typmod 精确一致，写入实际输入 attnum。`nextindesc` 从上次匹配附近继续搜索，兼顾常见同序关系；找不到列时依 `missing_ok` 决定置 0 还是报错。
4. 两种路径都经 `check_attrmap_match` 判断是否无需转换；同序对应且没有输入 `atthasmissing` 时释放临时映射并返回 NULL，否则保留 map。dropped 列仅在两端都 dropped 且物理属性约束相容时可视为无需转换。
5. `convert_tuples_by_position` / `convert_tuples_by_name` 包装映射构造。需要转换时分配 `TupleConversionMap` 和可复用工作数组；描述符只被引用不被复制，因此必须比 map 活得更久。
6. 执行 tuple 转换时先按输入描述符解构到 Datum/NULL 数组，再按目标列索引从 `attnums[]` 选值，最后用目标描述符 form 新 tuple。slot 转换走类似的重排；0 输入映射被显式写成 NULL。map 与工作数组由 `free_conversion_map` 释放。

关于「无需转换」的判断为什么重要：在分区表扫描或记录接收等路径里，往往绝大多数情况下输入与输出的描述符布局完全一样，转换只是浪费。让建转换器的人返回空指针、调用方检查空指针直接走快路径，这避免了每行都要解构再重构一遍。反过来，这也要求调用方必须正确检查这个返回值，不能假设总是得到一个转换器。

还有一点是 `atthasmissing` 的影响：往一张表里加一个带默认值的列时，已有行并没有这个值在数据里，描述符里留着 missing 值，解构时遇到缺的属性就用它。如果转换器判定「同序、无 dropped、无需转换」而直接使用原元组，那 missing 值就丢了 —— 所以检查时必须把这个条件也考虑进去。

关于两种匹配路径在与 dropped 列交互时的细节：被删的列在描述符里仍然占着一个属性号，只是标记为 dropped，名字也改成了不常见的占位值。按位置匹配时，它会在「扫描输入找下一个非删除属性」的那一步把它跳过，同时在输出侧跳过，于是被删的列不参与配对；按名称匹配时，它不会成为任何输出列的同名候选，因此输入侧的 dropped 列也被自然忽略。两端都是 dropped 的同一个位置在物理上仍然占着同样的槽位，`check_attrmap_match` 在判断是否无需转换时要照顾到这种情形 —— 只要两端的物理属性约束一致，物理上直接使用原元组是可行的。

另一点是 `execute_attr_map_slot` 与 `execute_attr_map_tuple` 的差别：前者作用在执行器的元组槽上，可以直接在槽与槽之间搬数据，并能按目的槽的类型决定把值放成哪种形式；后者作用在堆元组上，输出一个新的堆元组（分配并构造字节）。记录接收器这类地方用元组版；执行器内的投影转换多用槽版。

## 一次操作里数据怎么变


### 建立映射：按位置

`build_attrmap_by_position(indesc, outdesc, msg)`：先 `make_attrmap(outdesc->natts)`。然后同时扫描两端：对输出的每一个属性，如果它是 dropped 的，`attnums` 就保持 0 并跳过一个输出位置；否则在输入端找到下一个非 dropped 的属性（跳过被删的输入列），检查两者类型是否兼容（类型 OID 相同；对适用的类型再看 typmod 是否一致）；若输出或输入有一方的非 dropped 属性先扫完了而另一方还有，或类型不符，就 `ereport(ERROR, ...)`，错误消息用调用者给的 `msg`（例如「查询的类型与目标类型不匹配」之类）。每匹配一对就记下输入那边的属性号（1-based）。这样得到的映射是「按位置一一对应，但跳过被删的列」。调用者用它表示「输出列的顺序本来就应当与输入一致，只是删过列」，如果哪里的列顺序错了，它不会去按名字纠正，而是报类型或列数不符 —— 因为按位置匹配的约定就是「位置即契约」。

### 建立映射：按名称

`build_attrmap_by_name(indesc, outdesc, missing_ok)`：对输出的每一个非 dropped 属性，拿它的名字去输入的属性里找同名的非 dropped 列。找到则检查类型完全相同（类型 OID 与 typmod）。它维护一个「从上次匹配处继续找」的起点（注释里提到的 `nextindesc`），因为常见情形是同序的，这样能少扫很多项。找不到同名输入列时：如果 `missing_ok` 为真，该输出的映射保持 0（转换时得到空值）；否则报错。按名称匹配适合继承与分区这类「列号可能不同，但列名相同」的情形。`build_attrmap_by_name_if_req` 是它的变体：若最终看来不需要转换就返回 NULL，不分配转换器。

### 何时无需转换

`check_attrmap_match(indesc, outdesc)`（或其逻辑）判断两件事：属性数是否相同，以及映射是否恰好是「同序的一一对应」（每个输出 i 都对应输入 i+1，没有 0 的位置）。此外还要看输入有没有 `atthasmissing` 的属性 —— 有的话，解构输入时可能要用描述符里的 missing 值，而直接拿原元组当输出就会缺这些值，所以不能直通。只有都满足才认为不需要转换：各个建转换器的函数于是释放刚建好的映射并返回 NULL。调用方拿到 NULL 就按「直接使用原元组/原 slot」处理 —— 这是一个关键的快路径，避免了大量本无必要的逐行解构与重构造。注意：被删的列在两端都是 dropped 且物理布局一致时，也可以在物理层面认为无需重排，但要判断得保守。

## 边界与常见误解


- 以为转换器会做类型转换：不会。类型（含 typmod）不匹配就是错误，值的类型转换应当由表达式层的强制转换完成。
- 以为返回 NULL 是失败：不是，NULL 表示「不需要转换，可直接使用原输入」。
- 以为映射里的列号是从 0 开始的：不是。`attnums[i]` 的值与描述符的属性号一致，从 1 开始；0 是「没有来源」。
- 以为映射数组的长度等于输入列数：不是，长度是输出属性数（含 dropped）。
- 以为按位置匹配可以容忍列顺序不同：不能。它按位置逐对检查类型，顺序不同多半就报类型不符；需要按名匹配时要用另一条路径。
- 以为 dropped 列会被匹配：不会。按名称时不会匹配；按位置时两端的 dropped 列都被跳过。
- 以为 `missing_ok` 为真时找不到的列会报错：不，映射保持 0，该列变成空值。
- 以为转换器复制了描述符：没有。它只保存指针，所以两端描述符必须比它活得长。
- 以为转换器可以跨行并发使用：不行。工作数组是共用的，每行转换都会覆写它们。
- 以为转换会分配新的值数据：一般不会。值只是从输入数组挪到输出数组，新元组的字节是重新构造的，但值的指向未变（按引用的值仍指向原来的内存）。
- 以为有 missing 值的输入也可直接直通：不行，`check_attrmap_match` 对此会拒绝直通，因为需要把描述符里的 missing 值填进行里。

## 关键取舍


- **按位置匹配保持“位置即契约”，按名称匹配允许不同 attnum。** 位置算法不尝试用列名修复错序，而是逐项核对类型；因此上游输出列顺序错了会报类型/列数错误，而非静默重排。名称算法适配继承/分区关系的重排，但付出名称扫描与重复匹配检查成本。选择不同策略能让调用者明确列对应规则。
- **类型不一致时报错，不在此处做隐式转换。** 源码要求 type OID 与 typmod 满足兼容条件，执行期只是 Datum 搬运与重新构造 tuple。放弃“尽量转型”的通用性，避免将类型转换规则、错误语义和隐式 coercion 混入低层列映射；调用方若要类型转换，应在表达式/类型系统层显式完成。
- **返回 NULL 表示物理上不需重排，而非始终分配转换器。** 一一对应时释放 map，可节省逐行解构/重构成本；代价是调用方需识别 NULL 快路径。真实 caller 包括 `tstoreReceiver.c` 的 `convert_tuples_by_position`，它在描述符不兼容时需要转换，而同序时可不创建转换对象。

- **按位置 vs 按名称两套匹配**：调用者要显式选择并承担后果；代价是没有一种「自动猜」的匹配。
- **类型不匹配即报错**：这一层不动类型；代价是调用者需要先做类型适配。
- **无需转换返回 NULL 的快路径**：省掉大量无谓的逐行工作；代价是每个调用点都要判空。
- **描述符只存引用**：避免复制描述符与处理引用计数；代价是生命周期必须由调用方保证。
- **工作数组预先分配并复用**：每行转换少一次分配；代价是转换器不可重入或并发共用。
- **`attnums` 用 1-based、0 为空**：与属性号约定一致；代价是执行时要做一次减一。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/common/attmap.c` | `make_attrmap` | 按输出属性数建立零初始化的输出列到输入列映射 |
| `src/backend/access/common/attmap.c` | `build_attrmap_by_position` | 跳过 dropped 列按序配对，并验证类型/列数兼容性 |
| `src/backend/access/common/attmap.c` | `build_attrmap_by_name` | 依属性名重排输入 attnum，检查类型并处理缺失列策略 |
| `src/backend/access/common/tupconvert.c` | `convert_tuples_by_position` | 构建位置映射，并为必要的重排配置可复用执行工作区 |
| `src/backend/access/common/tupconvert.c` | `convert_tuples_by_name` | 构建名称映射，返回名称重排所需的转换描述 |
| `src/backend/access/common/tupconvert.c` | `execute_attr_map_tuple` | 解构输入 tuple、按映射重排，再按目标描述符构造新 tuple |

- `src/include/access/attmap.h`：`AttrMap` 定义与 `make_attrmap`、`build_attrmap_by_position`、`build_attrmap_by_name` 声明。
- `src/backend/access/common/attmap.c`：映射构造与 `check_attrmap_match`。
- `src/backend/access/common/tupconvert.c`：`convert_tuples_by_position`、`convert_tuples_by_name`、`execute_attr_map_tuple`、`execute_attr_map_slot`、`execute_attr_map_cols`、`free_conversion_map`。

## 与主核 / AI 的关系


暂无直接对应。主核如需适配不同列序，可借鉴“映射构建与逐行转换分离、同序时走无转换快路径”；此机制本身不提供 schema migration 或类型转换服务。

这里的模式是「先建一个 plan，再三番五次地执行它」：把「哪个列对应哪个列」的判断一次做完，之后每一行只是机械地按数组下标搬运。这种「元编程」式的预编译想法在数据流系统里很常见 —— 把模式匹配的开销从每行移到每批数据开头。另一个点是「直通」的返回值约定：以空表示「无需处理」，在很多地方都是值得认识的快路径设计。

## 参考


- [PostgreSQL 官方源码：属性映射](https://github.com/postgres/postgres/blob/master/src/backend/access/common/attmap.c) —— 支撑位置/名称匹配、dropped 列和类型兼容规则
- [PostgreSQL 官方源码：Tuple 转换](https://github.com/postgres/postgres/blob/master/src/backend/access/common/tupconvert.c) —— 支撑转换 map 生命周期、执行重排与快路径

- [PostgreSQL 源码：attmap.h](https://github.com/postgres/postgres/blob/master/src/include/access/attmap.h)
- [PostgreSQL 源码：tupconvert.h](https://github.com/postgres/postgres/blob/master/src/include/access/tupconvert.h)
- [PostgreSQL 源码：tupconvert.c](https://github.com/postgres/postgres/blob/master/src/backend/access/common/tupconvert.c)
- [PostgreSQL 官方文档：继承与分区表](https://www.postgresql.org/docs/current/ddl-partitioning.html)

