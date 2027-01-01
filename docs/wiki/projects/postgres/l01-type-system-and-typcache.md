---
project: postgres
feature: type-system-and-typcache
page_type: feature
schema_version: 2
refs:
  - path: src/backend/utils/cache/typcache.c
    symbols: [lookup_type_cache, lookup_rowtype_tupdesc]
  - path: src/backend/utils/cache/lsyscache.c
    symbols: [getTypeInputInfo, getTypeOutputInfo]
---

# 类型系统与 typcache

<figure class="wiki-viz" data-viz="postgres-l01-type-system-and-typcache" data-kind="flow-chart" data-title="类型系统与 typcache"></figure>

## 一句话职责


类型系统以类型 OID 为稳定身份，将存储表示、文本 I/O、复合行描述和操作符支持函数连接为可查询的元数据契约。

讲 PostgreSQL 类型系统的元数据缓存：pg_type 的基础字段、TypeCacheEntry 的按 flags 惰性填充（btree/hash 操作符族与函数）、复合类型的 TupleDesc 与 pin/release、失效回调，以及 lsyscache 的 getTypeInputInfo/getTypeOutputInfo。

## 先讲个场景

查询里出现 `1 + 2`，内核得知道 `1` 是什么类型、`+` 该调哪个函数、结果又是什么类型；`ORDER BY x` 要知道 `x` 类型的比较函数；`Hash Join` 要知道它的哈希函数。这些信息都来自系统目录 `pg_type`（以及操作符族、过程等），但每次用都去查目录太慢 —— 于是有了 `typcache`：把「一个类型的元数据」缓存到一个 `TypeCacheEntry` 里，按需填充（只加载调用者真正需要的部分，如 btree 比较函数、哈希函数），并用失效回调在目录变化时清除。

`pg_type` 里每个类型有一行：长度（`typlen`）、是否按值传递（`typbyval`）、对齐（`typalign`）、存储策略（`typstorage`）、类别（`typtype`：基类型、复合类型、域、枚举、范围、伪类型）、元素类型与数组类型（`typelem`、`typarray`）、排序规则（`typcollation`）、复合类型对应的 relation OID（`typrelid`）、输入输出函数（`typinput`、`typoutput`）、以及各种操作符类的引用。`TypeCacheEntry` 复制这些基础字段，并额外持有惰性解析出的 btree/hash 操作符族、比较操作符、比较/哈希函数的 `FmgrInfo`。

另一类小工具在 `lsyscache.c`：`getTypeInputInfo(type, &infunc, &ioparam)`、`getTypeOutputInfo(type, &outfunc, &isvarlena)` 直接从系统缓存读 `pg_type` 的某个属性，供「要把一个字符串解析成该类型的值」或「要把值转成文本」的调用方使用。它们不缓存，只是把目录查询包一层。

## 数据结构长什么样



### `FormData_pg_type` 与 `TypeCacheEntry`

`pg_type` 行的关键字段：`oid`、`typname`、`typnamespace`、`typowner`、`typlen`（固定长度，变长为 -1、varlena 为 -1）、`typbyval`（是否按值传递，true 的类型不会 TOAST/不需要 detoast）、`typtype`（`b` 基类型、`c` 复合、`d` 域、`e` 枚举、`r` 范围、`m` 多范围、`p` 伪类型）、`typcategory`（类别，用于隐式类型转换的偏好：`S` 字符串、`N` 数值、`B` 布尔等）、`typispreferred`、`typisdefined`、`typdelim`、`typrelid`（复合类型 → `pg_class` OID）、`typsubscript`、`typelem`、`typarray`、`typinput`/`typoutput`/`typreceive`/`typsend`/`typmodin`/`typmodout`/`typanalyze`/`typbasetype`/`typtypmod`/`typndims`/`typcollation`/`typdefaultbin`/`typdefault`/`typacl` 等。`TypeCacheEntry`（`typcache.h`）的字段以 `type_id` 开头，接着是上述基础属性的副本（`typlen`、`typbyval`、`typalign`、`typstorage`、`typtype`、`typrelid`、`typcollation`、`typelem`、`typarray`），然后是惰性字段：`btree_opf`（操作符族）、`btree_opintype`、`btree_eq_opr`、`btree_cmp_opr`、`btree_hash_func` 等操作符 OID；`btree_eq_func`、`btree_cmp_func`、`hash_func` 等 `FmgrInfo`；`range_descr`（范围类型的 `TypeCacheEntry` 引用）；`tupdesc`（复合类型的 `TupleDesc`）；以及 `flags`（用位掩码记录「哪些字段已填」）。

### `lsyscache` 的 I/O 元数据函数

`getTypeInputInfo(Oid type, Oid *typInput, Oid *typIOParam)`：`SearchSysCache1(TYPEOID, ObjectIdGetDatum(type))`，检查 `typisdefined` 与 `typinput != InvalidOid`，返回 `typinput` 与 `typioparam`（对数组/枚举之类是元素类型 OID 或 0）。`getTypeOutputInfo(Oid type, Oid *typOutput, bool *typIsVarlena)`：返回 `typoutput` 与 `typbyval == false`（即 `typIsVarlena = !typbyval`）。`getTypeBinaryInputInfo`/`getTypeBinaryOutputInfo` 类似但取 `typreceive`/`typsend`。这些函数在每次调用时都做一次 syscache 查找（很快，但不像 `TypeCacheEntry` 那样跨调用缓存）。

### `typtype` 的六种类型与它们各自的附加结构

`pg_type.typtype` 决定这个类型是什么样的「东西」，也决定 `typcache` 需要为它解析哪些额外信息：`T`（`TYPTYPE_BASE`，基类型，如 `int4`、`text`）—— 有 I/O 函数、比较函数；`C`（复合类型 `TYPTYPE_COMPOSITE`，如表的行类型、`CREATE TYPE ... AS (...)`）—— `typrelid` 指向 `pg_class` 里那个 `relkind = 'c'` 的行，用它构造 `TupleDesc`；`D`（域 `TYPTYPE_DOMAIN`）—— `typbasetype` 是基类型、`typnotnull`/`typdefault` 是约束，`typcache` 的 `domain_constraints` 记录检查约束；`E`（枚举 `TYPTYPE_ENUM`）—— `pg_enum` 里有 `enumsortorder`，比较按它排；`R`（范围 `TYPTYPE_RANGE`）—— `pg_range` 里有 `rngsubtype`（子类型）等，`typcache` 需要解析 `TypeCacheRangeInfo`；`M`（多范围 `TYPTYPE_MULTIRANGE`）—— 元素是范围。伪类型（`typtype = 'p'`，如 `record`、`any`、`void`、`internal` 等）只在系统内部使用。

### `TypeCacheRangeInfo` 与域信息

范围类型的 `TypeCacheEntry` 里有一个 `rangeInfo`（`TypeCacheRangeInfo`）：`subtype`（子类型 OID）、`typrelid`、`rng_collation`、`rng_cmp_proc_finfo`（子类型的比较函数 `FmgrInfo`）、`rng_canonical_finfo`（规范化函数，可能为 NULL）、`rng_subdiff_finfo`（子类型差值函数，如 `int4` 的减）、`rng_opfamily` 等。这些由 `load_typcache_rangetype` 从 `pg_range` 与子类型的 `TypeCacheEntry` 解析而来（所以范围类型的 cache 依赖子类型的 cache）。域类型的 `TypeCacheEntry` 里有 `domainInfo`（`DomainIOData`）：指向基类型的 `TypeCacheEntry`、约束列表（`DomainConstraintCache` 以链表形式保存，带引用计数，可被 `CacheRegisterRelcacheCallback` 失效）、`notnull` 与默认值相关的标志。这些额外的派生结构在目录变化时用回调重置。

### `TYPECACHE_*` 的 flags 清单与其含义

`typcache.h` 里每个 flag 都对应 `TypeCacheEntry` 里的一组字段：`TYPECACHE_EQ_OPR` / `TYPECACHE_EQ_OPR_FINFO`（等值操作符与它的 `FmgrInfo`）、`TYPECACHE_LT_OPR` / `TYPECACHE_LT_OPR_FINFO`、`TYPECACHE_GT_OPR`、`TYPECACHE_CMP_PROC` / `TYPECACHE_CMP_PROC_FINFO`、`TYPECACHE_HASH_PROC` / `TYPECACHE_HASH_PROC_FINFO`、`TYPECACHE_HASH_EXTENDED_PROC`、`TYPECACHE_BTREE_OPFAMILY`（只想要操作符族）、`TYPECACHE_HASH_OPFAMILY`、`TYPECACHE_RANGE_INFO`（范围类型的 `rangeInfo`）、`TYPECACHE_DOMAIN_BASE_INFO` / `TYPECACHE_DOMAIN_CONSTR_INFO`（域类型）。另外有「复合类型」的 `typtupdesc` 不是通过 flags 而是 `lookup_rowtype_tupdesc` 单独取的。这些位是「我请求哪些」，不是「我禁止哪些」；如果没有请求某个 flag，对应字段不会填（0/NULL）。这就是为什么调用方必须传对它真正需要的 flag 集，否则拿到的是空字段。

### `TypeCacheEntry` 里的 `FmgrInfo` 与「函数调用句柄」

`FmgrInfo`（`fmgr.h`）是函数调用的「预解析」结构：`fn_addr`（函数指针，用 `fmgr_info` 之前要先 `fmgr_info(funcOid, &finfo)` 把 OID 解析成函数地址）、`fn_oid`、`fn_nargs`、`fn_strict`、`fn_retset`、`fn_stats`、`fn_extra`（供函数自身缓存的指针）、`fn_mcxt`（分配函数参数的上下文）。`TypeCacheEntry` 里的 `btree_eq_func`/`btree_cmp_func`/`hash_func` 都是 `FmgrInfo`（在 `CacheMemoryContext` 里，用 `fmgr_info_cxt` 填）。这样调用方拿到的就是一个可直接 `FunctionCall2Coll(&entry->btree_eq_func, ...)` 的句柄，而不必每次都按 OID 去找函数地址 —— 这是热路径上省掉一次 `fmgr_info` 的价值。

## 机制是什么



`pg_type` 保存类型定义的基础信息：长度、按值/按引用传递、对齐、存储策略、类型类别、元素/数组关联、复合类型 relation OID、输入输出函数等。`typcache.c` 把被频繁使用的类型元数据及按需解析的 btree/hash 操作符族信息放入 `TypeCacheEntry`；`lsyscache.c` 则从系统缓存取出 I/O 函数 OID 与 I/O 参数，供类型输入输出调用方使用。

typcache 不负责执行输入字符串解析或输出文本格式化，也不定义比较函数本身的语义；它缓存或解析元数据，具体类型函数实现由类型模块负责。复合类型的 `TupleDesc` 具有引用生命周期，调用者必须 release；缓存失效回调会依据系统目录变化清除或重置派生信息，避免继续使用陈旧的类型/操作符契约。

类型系统在运行时的形态就是「一堆从 `pg_type` 读出来的元数据」：长度、是否按值、对齐、存储策略、类别、元素/数组、复合类型的 relation、I/O 函数、操作符类。`typcache` 把这些按类型缓存成 `TypeCacheEntry`，并按 `flags` 惰性解析比基础字段更贵的信息 —— btree/hash 的操作符族、比较/等值操作符、比较/哈希函数及其 `FmgrInfo`。这样做是因为热路径（比较、哈希、排序）每次都要用这些函数，若每次都去查 `pg_class`/`pg_opclass`/`pg_amop`/`pg_proc` 太慢。`lsyscache.c` 则提供一批「直接读一个属性」的函数（`getTypeInputInfo`、`getTypeOutputInfo`、`get_typlenbyvalalign` 等），供不需要整份缓存、只要一两个属性的调用方使用。typcache 不做 I/O 的解析/格式化，也不定义比较语义 —— 那些在类型自己的函数里。

类型系统是「**目录里的定义 + 运行时的元数据缓存 + 类型的函数**」三层。`pg_type` 的每一行是一份「类型定义」（长度、对齐、传递方式、类别、元素/数组、I/O 函数等）；`typcache` 把被反复访问的元数据与按需解析的操作符族/比较函数收进 `TypeCacheEntry`（一个类型一个，跨调用复用），并用失效回调保证目录变化后不会继续用旧信息；真正的「怎么解析一个字符串」「怎么比较两个值」「怎么哈希」写在类型的函数里（`int4in`、`texteq`、`hashtext` 等），由调用方从 `TypeCacheEntry` 里取出函数 OID/`FmgrInfo` 后经 fmgr 调用。这三层分得很清：`typcache` 没有类型 I/O 的实现，类型的 I/O 函数也不知道自己是怎么被查到的。`lsyscache.c` 提供的是「不缓存、直接查一个属性」的接口（`getTypeInputInfo` 等），适合只偶尔用一次的调用方。

## 怎么实现的



1. `lookup_type_cache(type_id, flags)` 首次使用时建立类型缓存 hash、复合类型 relid 映射 hash，并注册 relcache、TYPEOID、CLAOID、CONSTRAINTOID invalidation callbacks。
2. 若 TypeCacheEntry 不存在，先通过 `SearchSysCache1(TYPEOID, type_id)` 验证 `pg_type` 行及 `typisdefined`，再建立缓存项，复制 typlen、typbyval、typalign、typstorage、typtype、typrelid、typelem、typarray、typcollation 等基础字段。
3. 后续按 `flags` 惰性填充所需信息：如 btree/hash opclass、等值/大小比较操作符、比较/哈希函数及其 `FmgrInfo`。缓存项带检查标志，避免重复查找；目录失效后相关标志和派生项可被重建。
4. 对复合类型，`lookup_rowtype_tupdesc(type_id, typmod)` 查找已知 row descriptor 并 `PinTupleDesc`；引用被记录到 `CurrentResourceOwner`，调用者用完必须 `ReleaseTupleDesc`。动态 `record` 类型依 typmod 与记录结构匹配缓存描述符。
5. `getTypeInputInfo` / `getTypeOutputInfo` 分别读取类型目录行，检查类型已定义且 input/output 函数 OID 有效，返回函数 OID 及 typioparam 或 varlena 标志；随后调用者才经 fmgr 调用类型 I/O 函数。
6. 若类型 OID 不存在、仍是 shell type、缺少必要 I/O 函数或复合类型 descriptor 未注册，相关入口给出错误或按 noerror 变体返回 NULL；目录缓存引用在正常路径释放，row descriptor 则由资源所有者与显式 release 生命周期管理。

关键实现细节：**缓存结构与失效**。`typcache` 维护一个哈希表 `TypeCacheHash`（键是类型 OID）与 `TupDescCache`（复合类型的 rowtype 缓存）。`lookup_type_cache` 首次调用时初始化并注册失效回调（`CacheRegisterRelcacheCallback`，以及针对 `TYPEOID`/`CLAOID`/`CONSTRAINTOID` 的 syscache 回调）—— 当 `pg_type`、`pg_opclass`、`pg_amop`/`pg_amproc`、`pg_constraint`（域约束）变化时清除或重置相关字段。**惰性加载的 flags**：`TYPECACHE_BTREE_OPFAMILY`、`TYPECACHE_HASH_OPFAMILY`、`TYPECACHE_EQ_OPR`、`TYPECACHE_LT_OPR`、`TYPECACHE_CMP_PROC`、`TYPECACHE_HASH_PROC`、`TYPECACHE_HASH_EXTENDED_PROC`、`TYPECACHE_RANGE_INFO`、`TYPECACHE_DOMAIN_INFO` 等；`init_typcache_entry` 先填基础字段（`typlen`/`typbyval`/`typalign`/`typstorage`/`typtype`/`typrelid`/`typcollation`/`typelem`/`typarray`），再按 flags 调 `load_typcache_tupdesc`、`load_typcache_rangetype`、`find_typ_cache_btree_functions`、`find_typ_cache_hash_functions`、`load_domain_constraints` 等填充。**`find_typ_cache_btree_functions`**：在 `pg_opclass` 里找 `opcintype = type_id` 且 `opcmethod = BTREE_AM_OID` 的默认 opclass，得到 `opcfamily`；在 `pg_amop` 里找 `amopfamily = opcfamily` 且 `amoplefttype/amoprighttype = type_id` 的等值与排序操作符；在 `pg_amproc` 里找比较过程（`amprocnum = BTORDER_PROC`）。跨类型（如 `int4` 的 btree 操作符族里也有 `int8` 的比较）由 `find_oper_cache_entry` 之类按「操作符族 + 两个类型」查。**`lookup_rowtype_tupdesc`**：先查 `TupDescCache`（键是 `type_id` 与 `typmod` 或记录的列结构），命中则 `PinTupleDesc` 并 `ResourceOwnerRememberTupleDesc` 记到当前资源所有者；未命中则调 `lookup_rowtype_tupdesc_internal` 从 `typrelid` 的 `Relation`（`RelationGetDescr` 拷贝一份到 cache）构造并缓存。调用者用 `ReleaseTupleDesc` 释放 pin。**`lsyscache`** 的 `getTypeInputInfo` 里检查 `typinput == InvalidOid` 则报 `type ... is not a defined type`，`getTypeOutputInfo` 同理；`typbyval` 为假即认为需要 varlena 处理（`isvarlena = !typbyval`）。**shell type（壳类型）**：`typisdefined = false` 的类型（`CREATE TYPE` 尚未完成定义时）在 `lookup_type_cache` 里会报 `type ... is only a shell`。

补充实现细节。**`typcache` 的两个哈希表**：`TypeCacheHash`（键 `type_id`，值 `TypeCacheEntry *`）与 `TupDescCache`（键由 `type_id` 与 `typmod` 或记录列结构组成，值是一个带 pin 计数的 `TupleDesc` 缓存项）。`lookup_type_cache` 用 `hash_search(..., HASH_ENTER, &found)` 拿 entry；没找到则 `init_typcache_entry`。**`flags` 的处理**：`lookup_type_cache(type_id, flags)` 的 `flags` 是一个 `int`，各 `TYPECACHE_*` 位表示「我需要哪些字段」；每个字段对应一组位（例如 `TYPECACHE_EQ_OPR`、`TYPECACHE_EQ_OPR_FINFO`）；`if (!(entry->flags & flag))` 才去加载，避免重复工作。**目录变更的回调**：`RelcacheCallbackFunction` 在 relcache 失效时（例如 `pg_type` 的关系被改）清除 `typ_cache` 里对应的 `tupdesc`；`TypeCacheSyscacheCallback` 在 `TYPEOID`、`CLAOID`（`pg_opclass`）、`CONSTRAINTOID`、`AMOPOID`、`AMPROCOID` 等 syscache 失效时重置相应的派生字段（例如清掉 `btree_*` 使下次重新查操作符族）。**`lookup_rowtype_tupdesc`** 的关键在「引用计数」：缓存项有 `tdrefcount`；`PinTupleDesc` 增加引用并 `ResourceOwnerRememberTupleDesc`（记到当前事务的资源所有者，事务结束时会检查是否都释放了，用于发现泄漏），`ReleaseTupleDesc` 减少引用。**`LookupFuncName`/`typenameTypeId` 等**：`typenameTypeId`（分析类型名）会调 `LookupTypeName` 再 `parseTypeString` 或 `typenameTypeIdAndMod` → 最终得到 `pg_type` 的 OID；这与 typcache 不同 —— 那是从名字找 OID，而 typcache 是「已知 OID 的元数据缓存」。**enum 比较**：`enum_cmp` 用 `pg_enum` 的 `enumsortorder` 比较，并按值缓存（`enum` 的缓存也在 `pg_enum` 的 syscache 上）；`typcache` 对枚举本身没有特殊字段，但 btree 比较会走 `enum_cmp`。

## 一次操作里数据怎么变



看一次「把字符串 `'42'` 转成 int4」的过程：`SELECT '42'::int4`。

语义分析时 `TypeCast` 被 `transformTypeCast` 变换：它调用 `coerce_type` → 构造 `Const`（`consttype = INT4OID`、`constvalue = Int32GetDatum(42)`）。`transformTypeCast` 里，若源是「未知类型」的字符串常量（`UNKNOWNOID`），它用 `stringTypeDatum(typeId, str, typmod)` —— 这个函数先 `getTypeInputInfo(INT4OID, &typinput, &typioparam)` 拿到 `int4in` 的 OID，然后 `OidInputFunctionCall(typinput, "42", typioparam, typmod)` 用 fmgr 调 `int4in("42", Oid, -1)`，它内部用 `pg_strtoint32` 解析返回 `int4` 值。若字符串是 `'abc'`，`int4in` 调 `ereport(ERROR, (errcode(ERRCODE_INVALID_TEXT_REPRESENTATION), errmsg("invalid input syntax for type integer: "abc"")))` —— 这是「类型 I/O 函数负责格式与错误」的体现，typcache 并不知情。

再看一次「执行器比较两个 int4 值」：`ExecEvalExpr` 的表达式节点里有一个 `OpExpr`（`opno = int4eq 的 OID`），它的 `ExecInitExpr` 阶段用 `fmgr_info` 把 `opfuncid`（`int4eq`）填成 `FmgrInfo`；真正求值时用 `FunctionCall2Coll` 调 `int4eq`。Hash Join 之类需要对「比较两个值」做泛化处理（如 `ExecTuplesMatch`）的地方，则用 `lookup_type_cache(INT4OID, TYPECACHE_EQ_OPR | TYPECACHE_LT_OPR)` 取 `btree_eq_opr`、`btree_cmp_opr`；需要哈希时用 `TYPECACHE_HASH_PROC` 取 `hash_proc`。`lookup_type_cache` 第一次为此类请求找操作符族（`pg_opclass`、`pg_amop`、`pg_amproc`）并填入 `FmgrInfo`，之后直接用缓存的函数指针。

### 再看一次 `lookup_type_cache` 对一个 复合类型（表行类型）的调用

查询 `SELECT (row(1,2)).f1` 或一个返回 `record` 的函数结果被解列时，内核需要知道这个复合类型的列。比如表 `t(a int, b text)` 的行类型 `t`（一个 `typtype = 'c'` 的类型）：`lookup_type_cache(t 的 OID, 0)` 建项，基础字段得 `typrelid = t 在 pg_class 里的 OID`；随后 `lookup_rowtype_tupdesc(t 的 OID, -1)` 查 `TupDescCache`：没有则从 `typrelid` 打开 `Relation`、用 `RelationGetDescr` 拷贝一份 `TupleDesc`（并把 `tdrefcount` 初始化为 1）、放进缓存；命中时 `PinTupleDesc`（引用 +1）。调用者使用 `TupleDesc` 的列定义（`attname`、`atttypid`、`atttypmod` 等）后 `ReleaseTupleDesc`（引用 -1）。当 `Relation` 失效（表 `ALTER TABLE ADD COLUMN` 之后）：relcache 回调把缓存里的这份 `TupleDesc` 清掉；下次 `lookup_rowtype_tupdesc` 重新从新的 `pg_class`/`pg_attribute` 构造 —— 因此看到的列变化会生效。如果这时某个调用者还 pin 着旧的那份，它的引用计数让旧对象继续有效，直到它 release。

### `getTypeInputInfo` 的错误情形

`getTypeInputInfo` 对不存在的 OID 会在 `SearchSysCache1` 返回 NULL 时 `elog(ERROR, "cache lookup failed for type %u", ...)`；对 `typisdefined = false` 的壳类型报 `type ... is not yet defined`（或类似）；对 `typinput = 0` 报 `type ... is not a defined type`。这些错误都会以 `ERROR` 级别抛出（长跳到错误处理器，事务中止）。对照 `typcache`：`lookup_type_cache` 对壳类型也会报错（`type %u is only a shell`）；但 `lookup_rowtype_tupdesc_noerror` 之类允许返回 NULL。

### 一次 `ORDER BY` 对 text 列的排序：collation 参与的类型元数据

`SELECT * FROM t ORDER BY name`（`name` 是 `text`）：规划阶段排序键是 `Var`（`text`），要的排序函数是 `text` 的 btree 比较函数。`tuplesort` 初始化时调用 `lookup_type_cache(TEXTOID, TYPECACHE_CMP_PROC_FINFO | TYPECACHE_BTREE_OPFAMILY)` 拿到 `btree_cmp_func`（即 `bttextcmp` 的 `FmgrInfo`）与 `btree_opf`；排序时每次比较以 `FunctionCall2Coll(&finfo, collation, a, b)` 调用它，其中 `collation` 来自表达式的 `exprCollation`（对 `name` 是列的 collation，通常是数据库默认 collation；若列定义时指定了 `COLLATE "C"` 则是 `C` collation）。`bttextcmp` 按传入的 collation 做比较 —— 同一个 `TypeCacheEntry`、同一个函数，不同 collation 的比较结果可以不同。这就是「typcache 只提供函数，语义由函数 + collation 决定」的一个直接例子：缓存的是「函数是谁」，不是「怎么比」。

### 哈希与 `hash_extended_proc`

`lookup_type_cache(INT4OID, TYPECACHE_HASH_PROC | TYPECACHE_HASH_EXTENDED_PROC)` 会填 `hash_proc`（`hashint4`）与 `hash_extended_proc`（在较新版本中，支持带 seed 的「扩展哈希」，用于分区/哈希连接的抗碰撞改进）。`hash_extended_proc` 的接口是 `(value, seed) -> uint64`，`hash_proc` 是 `(value) -> uint32`。调用方根据场景选：普通哈希用 `hash_proc`，需要扩展哈希时用 `hash_extended_proc`。两者都是按 flags 惰性解析的（不请求就不填）。

## 边界与常见误解


- **误解：`typcache` 负责解析输入字符串或格式化输出。** 不。它只提供元数据（I/O 函数 OID、比较/哈希函数、操作符族）；`enum_in`/`int4in`/`int4out` 等类型函数才负责格式与错误。
- **误解：`typcache` 定义了比较函数的语义。** 不。比较函数由各类型实现（`text` 按 collation、`enum` 按 `enumsortorder` 等）。
- **误解：`TupleDesc` 可以直接长期持有。** 不。它带引用计数/资源所有者跟踪，调用者必须 `ReleaseTupleDesc`（或使用 `lookup_rowtype_tupdesc_copy` 的拷贝）。
- **误解：`TypeCacheEntry` 里的 opclass 字段总是可用。** 它们按 `flags` 惰性填充，使用前要确认请求了对应的 flag（否则字段是 0/NULL）。
- **误解：目录变了缓存自动更新。** 不是主动的：靠注册的失效回调清除/重置派生信息，之后首次访问才重建。
- **误解：复合类型的 OID 就是它的列类型。** 复合类型在 `pg_type` 里有 `typrelid` 指向 `pg_class` 中对应的行；动态 `record` 类型没有固定的 `pg_type` 行，靠 `typmod` 与列结构匹配。
- **边界**：本页讲类型元数据缓存（`typcache`）与 I/O 函数元数据的取用（`lsyscache`）。类型输入输出函数的实现、比较/哈希算法、sort support、操作符族的完整模型都在别的页面。

- **误解：`typcache` 是「类型的全部运行时信息」。** 它只是元数据缓存：类型 I/O 的解析算法、比较/哈希语义、操作符的语义都在类型函数里。`typcache` 里存的是「函数是谁（OID/FmgrInfo）」而不是「函数怎么做」。
- **边界**：类型的名字解析（`typenameTypeId`、`LookupTypeName`、`parseTypeString`）负责「从名字到 OID」，与本页的「已知 OID 的元数据缓存」互补，属于另一条路径（语义分析/DDL 侧）。

## 关键取舍


- **源码事实：**TypeCacheEntry 按 flags 惰性加载 opclass、比较/哈希过程及 FmgrInfo，并注册系统缓存失效回调。**架构推论：**只为调用者真正需要的能力付出目录查找与初始化成本，代价是 entry 有分阶段有效性标记和失效逻辑；若一次缓存所有可能信息，冷类型访问会做大量无用工作，且目录变化后需更复杂地统一重建。
- **源码事实：**类型输入输出函数 OID 由 `getTypeInputInfo` / `getTypeOutputInfo` 提取，执行时由调用点调用；元数据层对未定义类型或缺失函数明确报错。**架构推论：**将类型元数据和解析/格式化算法分离，让自定义类型可注册自己的 I/O 实现；若把通用解析器写死在类型系统里，每种类型格式演进都需要改核心分派逻辑。
- **源码事实：**`lookup_rowtype_tupdesc` 对返回描述符 pin 并由 `CurrentResourceOwner` 跟踪，要求调用者 release。**架构推论：**缓存 descriptor 可跨调用复用，同时通过引用计数保护使用期间生命周期；若返回未受管理的裸指针，缓存重建/资源清理时可能造成悬垂访问。

- **源码事实：TypeCacheEntry 按 flags 惰性加载 opclass、比较/哈希过程及 FmgrInfo，并注册系统缓存失效回调。** 架构推论：只为调用者真正需要的能力付出目录查找与初始化成本，代价是 entry 有分阶段有效性标记和失效逻辑；若一次缓存所有可能信息，冷类型访问会做大量无用工作，且目录变化后需更复杂地统一重建。
- **源码事实：类型输入输出函数 OID 由 `getTypeInputInfo`/`getTypeOutputInfo` 提取，执行时由调用点调用；元数据层对未定义类型或缺失函数明确报错。** 架构推论：将类型元数据和解析/格式化算法分离，让自定义类型可注册自己的 I/O 实现；若把通用解析器写死在类型系统里，每种类型格式演进都需要改核心分派逻辑。
- **源码事实：`lookup_rowtype_tupdesc` 对返回描述符 pin 并由 `CurrentResourceOwner` 跟踪，要求调用者 release。** 架构推论：缓存 descriptor 可跨调用复用，同时通过引用计数保护使用期间生命周期；若返回未受管理的裸指针，缓存重建/资源清理时可能造成悬垂访问。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/utils/cache/typcache.c` | `lookup_type_cache` | 按类型 OID 创建/更新缓存项，并依请求惰性解析操作符与函数信息。 |
| `src/backend/utils/cache/typcache.c` | `lookup_rowtype_tupdesc` | 获取并 pin 复合类型 TupleDesc，接入资源所有者生命周期。 |
| `src/backend/utils/cache/lsyscache.c` | `getTypeInputInfo` | 从 `pg_type` 读取输入函数 OID 与 I/O 参数并验证定义。 |
| `src/backend/utils/cache/lsyscache.c` | `getTypeOutputInfo` | 读取输出函数 OID 与 varlena 属性并验证可输出性。 |

- `src/backend/utils/cache/typcache.c`：`lookup_type_cache`、`cache_typcache_tupdesc`、`lookup_rowtype_tupdesc`、`lookup_rowtype_tupdesc_copy`、`lookup_rowtype_tupdesc_noerror`、`find_typ_cache_btree_functions`、`find_typ_cache_hash_functions`、`TypeCacheHash`、`TupDescCache`、失效回调。
- `src/backend/utils/cache/lsyscache.c`：`getTypeInputInfo`、`getTypeOutputInfo`、`getTypeBinaryInputInfo`、`getTypeBinaryOutputInfo`、`get_typlenbyvalalign`、`get_typlen`、`get_typbyval`、`get_typcollation`、`getBaseType`、`getBaseTypeAndTypmod`、`get_element_type`、`get_array_type`、`get_enum_value` 等。
- `src/include/utils/typcache.h`：`TypeCacheEntry`、`TYPECACHE_*` flags、`lookup_type_cache` 声明；`src/include/catalog/pg_type.h`：`FormData_pg_type`、`TYPOID`。
- `src/backend/utils/adt/`：各类型的 I/O 函数（`int4in`、`int4out`、`enum_in` 等）。

## 参考

- [PostgreSQL 文档：系统目录 pg_type](https://www.postgresql.org/docs/current/catalog-pg-type.html) —— 说明类型元数据字段与类型输入输出函数登记。
- [PostgreSQL 官方源码：typcache](https://github.com/postgres/postgres/blob/master/src/backend/utils/cache/typcache.c) —— 对照类型缓存、目录失效与 row descriptor 生命周期。

## 与主核 / AI 的关系


暂无直接对应。主核可以参照将类型元信息、I/O 函数和比较契约分离的方式；类型缓存失效与 TupleDesc 引用规则需要根据主核自己的目录和资源管理协议实现。

类型系统的「缓存 + 惰性加载 + 失效回调」是怎样的：类型定义在目录里、运行时被按需缓存成结构化的元数据，跨多个目录（`pg_type`、`pg_opclass`、`pg_amop`、`pg_amproc`、`pg_constraint`）的查找结果合并到一个 `TypeCacheEntry`；每个字段有「已填」标志，目录变化靠回调统一清除。对自研内核的启发：其一，类型的元数据与算法（I/O、比较、哈希）分离，让新类型只需注册函数；其二，热路径上的元数据必须缓存，且要设计好失效机制（否则 DDL 后会用旧函数）；其三，复合类型的 `TupleDesc` 这种「共享且有生命周期的对象」必须用引用计数 + 资源所有者跟踪使用期，而不是返回裸指针。

