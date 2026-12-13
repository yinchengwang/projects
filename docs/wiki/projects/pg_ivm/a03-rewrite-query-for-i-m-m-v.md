---
project: pg_ivm
feature: rewrite-query-for-i-m-m-v
title: rewriteQueryForIMMV 给隐藏列腾出目标列位置
page_type: feature
schema_version: 2
refs:
  - path: createas.c
    symbols: [rewriteQueryForIMMV, makeIvmAggColumn, ExecCreateImmv]
  - path: matview.c
    symbols: [rewrite_query_for_exists_subquery, rewrite_exists_subquery_walker, getColumnNameStartWith, rewrite_query_for_distinct_and_aggregates]
  - path: pg_ivm.c
    symbols: [create_immv]
  - path: pg_ivm.h
    symbols: [rewriteQueryForIMMV]
  - path: subselect.c
    symbols: [inline_cte]
---

# rewriteQueryForIMMV 给隐藏列腾出目标列位置

## 先讲个场景

开发者敲下这一句：

```sql
SELECT pgivm.create_immv('mv', 'SELECT j, count(*), avg(i) FROM t GROUP BY j');
```

返回的不是列数，是行数。要看列，得再敲一条 `\d mv`，然后看到六列：

```text
 j | count |          avg          | __ivm_count_avg__ | __ivm_sum_avg__ | __ivm_count__
```

用户写了三列，表里有六列。第一反应通常是"我的列串位了吗"，第二反应是"这些多出来的列能不能删掉"，第三反应是"为什么叫 `__ivm_count_avg__` 而不是 `__ivm_count__2`"。三个反应都指向同一个函数：`rewriteQueryForIMMV`。

这件事值得单独一页，因为它处在一个很窄的缝里——**它是唯一一个"既改查询树、又必须保证改完之后列的位置一点不乱"的地方**。三条约束同时压在身上：

第一条，**隐藏列不能不存在**。`count` 与 `sum` 可以纯加减，但"这个聚合值该不该变成 NULL"要靠同组的行数判断；`avg` 更要拆成"求和"与"计数"两个可加减的量，重算时再做一次除法。没有这些列，增量维护的那套公式（引用 `mv.__ivm_count_avg__` 之类）根本拼不出来。

第二条，**用户列必须在前、顺序不变**。建表时 `create_immv_nodata` 是照着 targetList 的**位置**造 `ColumnDef` 的：第一个非 resjunk 项就是第一列，第二个就是第二列。而维护时 `apply_delta` 又是照着 `matviewRel->rd_att` 的 **attname 顺序**拼 SQL 的。两个"按位置对齐"的消费者夹在中间，意味着改写只能往尾部追加，不能在中间插、也不能重排。

第三条，**隐藏列名必须能被子列名复算出来**。同一个定义写法，列名给不给会得到不同的隐藏列名：`mv(a, b)` 建出来的 `sum(j)` 那一列叫 `b`，于是它的记账列叫 `__ivm_count_b__`；不给列名时 `sum(j)` 的默认名是 `sum`，记账列才叫 `__ivm_count_sum__`。这不是装饰——维护期的每一句 `UPDATE` 都要拼出 `__ivm_count_<某列>__` 这种字符串，而它只有 `rd_att` 里的列名这一个输入。名字规则因此必须是一个**纯函数**：给定列名，两个阶段算出同一个结果。

还有一个名字上的坑要先拆掉：这个函数叫 `rewriteQueryForIMMV`，但它**不是查询改写**。用户敲 `SELECT * FROM mv` 时，没有任何东西被改写：IMMV 的 relkind 是 `RELKIND_RELATION`，它没有 `pg_rewrite` 条目、没有 `_RETURN` 规则，查询它跟查询一张普通表在解析器眼里完全一样。这里的 rewrite 指的是"改写**视图定义**"，只在建视图那一次发生，输出是一棵只活在内存里的树，**不进目录**——目录里存的是改写**前**的分析树。

## 一句话职责

`rewriteQueryForIMMV(query, colNames)` 在建表之前把分析后的 `Query` 复制一份并改写成"可直接建表、可被增量维护"的形态——`DISTINCT` 转成 `GROUP BY`、`WHERE` 里的 `EXISTS` 转成 `LATERAL` 子查询加 `HAVING count(*) > 0`、每个非 `count` 聚合追加一列 `__ivm_count_<名>__`、`avg` 再追加一列 `__ivm_sum_<名>__`、最后无条件（有聚合或有 DISTINCT 时）追加一列 `__ivm_count__`；用户列的位置与顺序一个不动，隐藏列全部追加在尾部；它自己只报两种错（列名给多了、`GROUP BY` 键不在目标列里），其余拒绝留给上游的限制检查。

## 机制是什么

### 它解决什么

**问题一：把"语义"压平成"列"。** 增量维护的本质是"用旧值加增量算新值"。`count` 天然可加，`sum` 天然可加，`avg` 不可加——但 `avg × count` 可加。所以 pg_ivm 的做法不是"支持 avg"，而是"把 avg 拆成两个可加的量存成两列，结果列按公式重算"。同理，"这个组里还有没有行"不是靠 `count > 0` 现场数，而是靠一列 `__ivm_count__` 记住多重度。**改写函数的工作就是把查询里的语义关系翻译成一组够用的数值列**，翻译完之后维护代码只做加减，不再理解 SQL。

**问题二：让三种视图形态共用一条维护路径。** 普通投影视图、聚合视图、`DISTINCT` 视图在维护时有不同的定位方式：投影视图靠"全部列当键"定位一行，聚合视图靠 `GROUP BY` 列定位一个组，`DISTINCT` 视图靠"全部列 + 多重度"定位一个去重后的值。改写函数把后者统一成前者——`DISTINCT` 被 `transformDistinctClause` 转成 `GROUP BY`，于是它也变成一个"有 `groupClause`、有 `__ivm_count__`"的聚合形态。这一转，`apply_delta` 里就只需要判断"有没有 `groupClause`"两档，不需要三档。

**问题三：让 `EXISTS` 的布尔语义变成可加减的计数。** `WHERE EXISTS(SELECT 1 FROM b WHERE a.i = b.i)` 的语义是"子查询有没有行"。当 b 里插入一行时，`EXISTS` 从假变真，视图要多一行；删掉最后一行时又变假。可维护版本必须是"数出来的"：把子查询改成 `LATERAL`、在里面加 `count(*)`、把外层条件换成"这个 count 大于零"，再把 count 列提到外层目标列里。这样插入让 count 加一、删除让 count 减一，`> 0` 的结果自然跟着变。

### 它不解决什么

**不检查形态是否可维护。** `check_ivm_restriction` 已经在上一步把所有不支持形态拒掉了，改写函数拿到的树在"结构上"总是合法的。它自己只在两处报错：列名数量、`GROUP BY` 键的 `resjunk`。这两条之所以留在这里，是因为它们需要的信息只有改写函数才有（列名列表、以及"等一下要给目标列追加列"这个意图）。

**不改用户列名。** 用户给的列名是 `create_immv_nodata` 消费的：它拿 `into->colNames` 逐个覆盖 `ColumnDef` 的名字。改写函数虽然也读 `colNames`，但只用于**隐藏列的命名**，不改 `tle->resname`。所以"用户列名"与"隐藏列名"两条路径是分开的，唯一交叉点是"隐藏列名里嵌了用户列名"。

**不决定索引。** `CreateIndexOnIMMV` 拿的是**改写前**的 `query`（`ExecCreateImmv` 里那两处调用传的都是原始 `query`），所以索引列集来自原始 `groupClause` / `distinctClause` / 基表主键，与隐藏列无关。这解释了为什么 `DISTINCT` 视图的索引建在"全部用户列"上，而不是"全部列 + `__ivm_count__`"上。

**不递归。** 这个名字给人"递归下切整棵树"的错觉，但它是个直线函数，从上到下七步，没有 walker。真正递归的是它调用的那个 `rewrite_query_for_exists_subquery`（下面单独讲）。

### 上下游是谁

- **上游**：`ExecCreateImmv` 里的第三步。顺序是"可变函数检查 → `check_ivm_restriction` → **`rewriteQueryForIMMV`** → `create_immv_nodata` → `StoreImmvQuery` → `RefreshImmvByOid`"。它拿到的 `query` 是 `transformStmt` 的产物，`hasSubLinks`、`hasAggs`、`distinctClause`、`groupClause` 这些标志位都已被分析器填对——改写函数不推导任何东西，只按标志位分叉。
- **下游**：三拨消费者。`create_immv_nodata` 拿**改写后**的 `targetList` 按位置造列（跳过 `resjunk`）；`StoreImmvQuery` 存进目录的是 `into->viewQuery`，也就是**改写前**的分析树（隐藏列不持久化，每次从目录取出来重算）；`RefreshImmvByOid` 之后又调一次 `rewriteQueryForIMMV`、拿新树去跑全量灌数据。
- **邻居**：`makeIvmAggColumn` 是它的唯一子程序（也是 `pg_ivm.h` 里导出的，因为维护路径要复用）；`getColumnNameStartWith` 在 `matview.c`，用来在改写完的树里按前缀找回 `__ivm_exists_count_<n>__` 的列号；`isIvmName` 是同一份前缀约定的另一头，被限制检查用来挡用户列名。

<figure class="wiki-viz" data-viz="a03-rewrite-steps" data-kind="step-machine" data-title="rewriteQueryForIMMV 的七步推进：复制、EXISTS、GROUP BY 校验、DISTINCT 转换、聚合隐藏列、count 列、返回"></figure>

## 数据结构长什么样

### 改写只碰三个字段

整棵树里被改的只有三处，其余一律原样复制：

| 字段 | 形状 | 改法 | 谁读 |
|---|---|---|---|
| `targetList` | `List *`，元素是 `TargetEntry` | 只往**尾部**追加，不插、不删、不重排；`resno` 从 `list_length + 1` 起连续编号 | `create_immv_nodata` 造列、`apply_delta` 拼 SQL、`check_immv_compatibility` 比对 |
| `groupClause` | `List *`，元素是 `SortGroupClause` | 仅在 `DISTINCT` 且**无聚合**时由 `transformDistinctClause` 生成；已有则只做校验不改 | `CreateIndexOnIMMV` 取索引列、`apply_delta` 取分组键 |
| `hasAggs` | `bool` | 追加 `__ivm_count__` 时强制置真 | `apply_delta` 判断走"加计数"还是"纯删插"分支 |

`distinctClause` 是个特例：`DISTINCT` 被转成 `groupClause` 之后，**它没有被清空**。这既是"追加 `__ivm_count__` 的条件写成 `distinctClause || hasAggs`"的原因，也是"`apply_new_delta_with_count` 要用 `distinct` 参数决定是否展开 `generate_series`"的原因——那一位还留着，下游还能看出来"这个视图原本是去重视图"。

### TargetEntry 的四元组在改写里各扮演什么

追加的每一列都是一个 `makeTargetEntry(expr, resno, resname, resjunk)`：

| 字段 | 追加时的取值 | 为什么是这个值 |
|---|---|---|
| `expr` | `ParseFuncOrColumn` 造出来的 `Aggref`，或一个 `Var` | 前者为聚合辅助列，后者为 EXISTS 计数列（指向 LATERAL 子查询的输出列） |
| `resno` | `list_length(targetList) + 1`，用 `next_resno` 递增 | 必须严格连续且紧接用户列之后，否则建表时列序与 `rd_att` 错位 |
| `resname` | `__ivm_count_<名>__` / `__ivm_sum_<名>__` / `__ivm_exists_count_<n>__` / `__ivm_count__` | 维护期要从目录反解的树里按名字找它，名字必须可复算 |
| `resjunk` | 恒为 `false` | 置真就会被 `create_immv_nodata` 跳过，隐藏列建不出来 |

`resjunk` 这一位值得单独说：限制检查里那条"`GROUP BY` 表达式必须出现在 select list"的判据就是 `tle->resjunk`，而改写函数自己追加的列永远置假。也就是说，**这个标志位是"用户列 vs 隐藏列"之外的另一套划分**——它标的是"这一项要不要变成视图的列"，而 `__ivm_` 前缀标的是"这一项是不是内部生成的"。两套划分不重合：用户能写出 `resjunk = true` 的目标列（`GROUP BY i` 里 `i` 不在 select list 时就是），改写函数追加的列则两者都占。

### colNames 的两个舞台

`colNames` 是 `parseNameAndColumns` 从 `mv (a, b)` 里拆出来的字符串列表。它在两个完全不同的地方被消费，容易混淆：

| 阶段 | 消费点 | 用途 | 越界处理 |
|---|---|---|---|
| 建表 | `create_immv_nodata` | 逐个覆盖 `ColumnDef` 的 `colname` | 少给可以（剩余用默认名），多给报错 |
| 改写 | `rewriteQueryForIMMV` 的聚合分支 | 只为**隐藏列**取名 | 索引越界就退回 `tle->resname` |

改写函数里的取法是一行三目：

```c
char *resname = (colNames == NIL || foreach_current_index(lc) >= list_length(colNames) ?
                 tle->resname : strVal(list_nth(colNames, tle->resno - 1)));
```

注意用的是 `tle->resno - 1` 而不是循环计数器：`resno` 是 1 起的位置，减一才是 `colNames` 的 0 起下标。这个对齐关系是"用户列名按位置对应目标列"的又一处体现——如果哪天有人在中间插了一列，这里就会错位，而错位的症状不是崩溃，是"隐藏列名里嵌了隔壁那一列的名字"。

### 隐藏列的完整名册

按出现顺序（也就是 `rd_att` 里的 attnum 顺序）列出改写可能产生的全部列：

| 列名 | 何时出现 | 语义 | 谁写它 |
|---|---|---|---|
| `__ivm_count_<名>__` | 每个**非 count** 聚合 | 这个聚合统计了多少行，用于判断聚合值该不该为 NULL | `makeIvmAggColumn` |
| `__ivm_sum_<名>__` | 仅 `avg` | 分子；`avg = sum / count` 重算 | `makeIvmAggColumn` |
| `__ivm_exists_count_<n>__` | 每个 `EXISTS` 子查询 | 该行匹配了多少条子查询结果；`> 0` 即原 `EXISTS` 为真 | `rewrite_exists_subquery_walker` |
| `__ivm_count__` | 有聚合或有 `DISTINCT` | 组内行数 / 去重元组的多重度 | `rewriteQueryForIMMV` 末尾 |

四个名字的共同前缀是 `__ivm_`，判据函数是 `isIvmName` 里的 `strncmp(s, "__ivm_", 6)`。约定是"前缀即命名空间"：扩展可以在里面任意加列，用户的列名永远撞不上——代价是用户也不能用这个前缀（限制检查会拒）。

还有三个**不是视图列**但同前缀的名字，混在一起容易搞错：`__ivm_exists_subquery_<n>__` 是 LATERAL 子查询的**别名**；`__ivm_row_number__` 是 `apply_old_delta` 拼 SQL 时临时用的窗口列；`__ivm_meta__` 是外连接主增量里那个 `jsonb` 元信息列。三个都只活在 SQL 文本里，不进 `rd_att`。

<figure class="wiki-viz" data-viz="a03-targetlist-segments" data-kind="array-segments" data-title="改写后目标列的排布：用户列在前、聚合辅助列居中、__ivm_count__ 永远最后，resno 连续无空洞"></figure>

## 怎么实现的

### 第一步：入口只有一处建表调用，另有两处维护调用

`rewriteQueryForIMMV` 是**非 static** 的，声明在 `pg_ivm.h` 里，因为维护路径也要用。三个调用点：

| 调用点 | 传的 colNames | 场景 |
|---|---|---|
| `ExecCreateImmv` | `into->colNames` | 建视图（`create_immv` 与 `restore_immv` 都走这里） |
| `RefreshImmvByOid` | `NIL` | 全量灌数据；此时表已建好，列名以 `rd_att` 为准 |
| `IVM_immediate_maintenance` 的 TRUNCATE 分支 | `NIL` | 不能直接截断的视图要重算，重算前再改一次 |

三处里只有第一处需要 `colNames`——因为只有建表那一次"用户列名"这个信息还在手上。后两处表已经存在，`rd_att` 就是权威，`colNames` 传 `NIL` 让隐藏列名退回 `tle->resname`。这解释了一个容易困惑的现象：**同一个定义，建表时算出来的隐藏列名与维护时算出来的必须一致**，而保证一致的机制是"建表时把用户列名写进 `rd_att`，维护时从 `rd_att` 读回来"——不是靠两边都拿到同一份 `colNames`。

### 第二步：先判列名超量，再复制树

函数开头的顺序是有讲究的：

```c
if (list_length(colNames) > list_length(query->targetList))
    ereport(ERROR, (errcode(ERRCODE_INVALID_PARAMETER_VALUE),
                    errmsg("too many column names were specified")));
rewritten = copyObject(query);
```

**这条检查必须在复制之前、更必须在追加隐藏列之前。** 判据是"用户给的列名个数 > 原始目标列个数"。如果放到追加之后，目标列变长了，用户就可以"合法地"给出比原始列更多的名字，而这些名字会被 `create_immv_nodata` 按位置套到隐藏列头上——症状是"视图里 `__ivm_count__` 被改名叫了 `my_name`"，而维护路径按 `__ivm_count__` 找列，直接找不到。

`copyObject` 而不是原地改，原因是"两个消费者要的形态不同"：`ExecCreateImmv` 紧接着要拿**原始** `query` 去调 `CreateIndexOnIMMV`（那一处传的确实是 `query` 而不是 `rewritten`），而索引列集依赖 `distinctClause` 与 `groupClause` 的原始状态。假如原地改，`DISTINCT` 被转成 `GROUP BY` 之后索引就会走错分支——`DISTINCT` 视图的索引该建在"全部列"上，走了 `groupClause` 分支就只建在分组键上，唯一性不够。返回新树而不是改旧树，让调用方同时握着两种形态。

顺带把"目录里存哪棵树"钉死：`StoreImmvQuery` 存的是 `into->viewQuery`，而这一位由 PostgreSQL 的 `transformCreateTableAsStmt` 在 `objtype == OBJECT_MATVIEW` 时写成 `copyObject(query)`——**分析完但未改写**的那一份。所以每次 `RefreshImmvByOid` 从目录取出来的都是干净的定义，再调一次 `rewriteQueryForIMMV` 不会在已改写的树上二次追加 `__ivm_count__`。这个"存原树、每次重算"的约定是整个设计能容错的前提。

### 第三步：EXISTS 先被整体改写，再补一列计数

`hasSubLinks` 为真时进第一个分支，动作是两段：

```c
rewrite_query_for_exists_subquery(rewritten);          /* 把 EXISTS 变成 LATERAL */
foreach (lc, rewritten->rtable) {                      /* 再回头找它加的计数列 */
    rte = lfirst(lc); varno++;
    if (!rte->subquery || !rte->lateral) continue;
    columnName = getColumnNameStartWith(rte, "__ivm_exists", &attnum);
    countCol = makeVar(varno, attnum, INT8OID, -1, InvalidOid, 0);
    ... 追加 TargetEntry(columnName) ...
}
```

顺序是"先改结构、再补列"，因为补列需要知道"新加的 LATERAL 子查询在 `rtable` 里是第几项"。`varno` 从 0 起、进循环先自增，正好对应 `rtable` 的 1 起编号——`makeVar` 的 `varno` 是 `rtindex`，`attnum` 是子查询 `eref` 里的列号。

判据里有三个细节值得单独记：

- **`rte->subquery && rte->lateral` 两个条件都要**。只判 `subquery` 会误伤用户自己写的子查询（那种没有计数列，`getColumnNameStartWith` 返回 NULL，白跑一趟但要靠下面的 `continue` 兜住）；只判 `lateral` 会误伤用户手写的 `LATERAL`。两个都判，才是"我们刚加进去的那一个"。
- **`getColumnNameStartWith` 按前缀匹配，不是按全名**。它遍历 `rte->eref->colnames`，用 `strncmp` 比前 `strlen(str)` 个字符，返回第一个命中的。所以传 `"__ivm_exists"` 就能匹配到 `__ivm_exists_count_0__`、`__ivm_exists_count_1__` 里的第一个。这个"第一个"的语义是安全的：外层循环对每个 LATERAL RTE 各跑一次，每个 RTE 里只有一个计数列。
- **类型硬编码 `INT8OID`**。`count(*)` 的输出类型就是 `int8`，这里不再查目录确认。硬编码在"列是谁造的"这个前提下是安全的——造它的人就是同一个函数族。

### 第四步：walker 的三个分支与"把条件换成 true"

`rewrite_query_for_exists_subquery` 本体只有几行：先判 `hasAggs`，把计数器置 0，再交给 walker。真正干活的是 `rewrite_exists_subquery_walker`，它按 `nodeTag` 分三个分支：

**`T_Query`**：只看 `jointree->quals`，递归进去；如果递归完发现 `quals` **本身就是一个 `SubLink`**（也就是 WHERE 里只有这一个条件），把它置成 NULL。置 NULL 的理由是"这个条件已经被搬进 LATERAL 的 `HAVING` 里了，留着就是重复"。

**`T_BoolExpr`**：只在 `AND_EXPR` 时逐项递归。递归完，如果某一项原本是 `SubLink`，就地换成 `makeConst(BOOLOID, ..., true)`——一个恒真常量。这一步比置 NULL 保守：`AND` 里还有别的条件，整个 `quals` 不能清空，只能用"真"占位。`OR` 与 `NOT` 直接不管，因为限制检查已经把它们拒了。

**`T_SubLink`**：核心。五件事按序做：

1. 给子查询的 `targetList` 追加一列 `count(*)`，名 `__ivm_exists_count_<n>__`，`n` 从 0 起。
2. `subselect->hasAggs = true`——加了聚合就必须置位，否则规划器不认。
3. `addRangeTableEntryForSubquery(pstate, subselect, alias, true, true)` 造 RTE，`lateral` 参数传真；RTE 追加到外层 `rtable` 尾部，`RangeTblRef` 追加到外层 `fromlist` 尾部。
4. 用 `OpernameGetOprid` 查出 `pg_catalog.>` 在 `(int8, int4)` 上的 OID，`make_opclause` 造 `count(*) > 0`，塞进 `subselect->havingQual`。**类型组合是 `int8` 对 `int4`**，因为 `count` 返 `int8`、常量 `0` 造的是 `int4`；直接写 `int8 > int8` 反而查不到操作符。
5. 外层 `query->hasSubLinks = false`——`EXISTS` 已经没了，这个标志位要跟着改，否则后面的规划阶段还会去找不存在的子链接。

`n` 用 `(*count)++` 在 `T_SubLink` 分支里递增，别名与列名共用这个序号，于是 `__ivm_exists_subquery_0__` 与 `__ivm_exists_count_0__` 成对出现。**这个配对是维护期能找回列的前提**：`apply_delta` 要靠"这个 RTE 是 lateral 子查询"+"它里面有 `__ivm_exists` 前缀的列"两个条件判断"被改的表是不是在 EXISTS 子查询里"，进而决定用 `__ivm_exists_count_*` 而不是 `__ivm_count__` 当计数列。

walker 在每个分支入口都先 `check_stack_depth()`。不是防御性冗余：`T_BoolExpr` 会按合取项递归，用户可以写几百层嵌套 `AND`，PostgreSQL 的惯例是递归入口显式查栈深，避免被一条查询打成段错误（那是崩溃，不是报错）。

### 第五步：GROUP BY 键必须在目标列里

第二个分支只做校验，不改结构：

```c
foreach (lc, rewritten->groupClause) {
    SortGroupClause *scl = lfirst(lc);
    TargetEntry *tle = get_sortgroupclause_tle(scl, rewritten->targetList);
    if (tle->resjunk)
        ereport(ERROR, ... "GROUP BY expression not appearing in select list is not supported ...");
}
```

`SELECT count(i) FROM t GROUP BY i` 就是被这条拒的形态：`i` 是分组键，但没出现在 select list 里，分析器给它造了个 `resjunk` 的目标项。拒的理由是"视图里没有一列存着分组键的值"——`apply_delta` 要靠 `groupClause` 定位一行，而定位的凭据是 `rd_att` 里的列；`resjunk` 项不进 `rd_att`，定位键就断了。

注意这条**只在 `groupClause` 非空时跑**，而且跑在 `DISTINCT` 转换之前。顺序不能反：反过来 `SELECT DISTINCT i FROM t` 会被转出 `groupClause`，然后如果那个 `i` 恰好是 `resjunk`（实际不会，`DISTINCT` 的每一列都必须在 select list 里），就会误杀。当前顺序下这条只对**用户手写的** `GROUP BY` 生效，语义清晰。

### 第六步：DISTINCT 只在无聚合时转成 GROUP BY

```c
else if (!rewritten->hasAggs && rewritten->distinctClause)
    rewritten->groupClause = transformDistinctClause(NULL, &rewritten->targetList,
                                                     rewritten->sortClause, false);
```

三个条件缺一不可：

- **`else if`**：`groupClause` 非空就不进——用户自己写了 `GROUP BY` 又写了 `DISTINCT`（冗余但合法），以用户的为准，不重复转换。
- **`!hasAggs`**：已经有聚合就不再转。`SELECT DISTINCT count(*) FROM t` 这种写法里 `DISTINCT` 是多余的（聚合本来就只有一行），转了反而把 `count(*)` 当成分组键。
- **`distinctClause` 非空**：`DISTINCT ON` 到不了这里（限制检查已拒），所以这里只可能是普通 `DISTINCT`。

`transformDistinctClause` 是 PostgreSQL 分析器里的现成函数，pg_ivm 借它把 `distinctClause` 翻译成等价的 `SortGroupClause` 列表。借它的好处是"翻译规则与内核完全一致"——包括 `ORDER BY` 里的表达式怎么并进分组键、`resjunk` 怎么处理。代价是它接受 `sortClause` 参数，而 pg_ivm 的视图定义里 `sortClause` 一定是 `NIL`（`ORDER BY` 已被限制检查拒），这个参数永远传空列表。

转换完之后**没有清 `distinctClause`**，这一点前面提过：下游两条判据都靠它。若清了，`__ivm_count__` 不会追加（条件里有它），`apply_new_delta_with_count` 也不会知道"这个视图要去重"。

### 第七步：makeIvmAggColumn 的两条追加分支

聚合分支遍历**原始的用户目标列**（此时尾部还没被追加过任何东西，所以 `foreach` 不会碰到自己刚生成的列），对每个 `IsA(tle->expr, Aggref)` 调用 `makeIvmAggColumn`，结果攒进 `aggs`，循环结束后一次性 `list_concat`：

```c
AttrNumber next_resno = list_length(rewritten->targetList) + 1;
foreach (lc, rewritten->targetList) {
    if (IsA(tle->expr, Aggref))
        makeIvmAggColumn(pstate, (Aggref *) tle->expr, resname, &next_resno, &aggs);
}
rewritten->targetList = list_concat(rewritten->targetList, aggs);
```

`makeIvmAggColumn` 里两条互不排斥的分支：

**非 `count` 的聚合 → 加一列 `count(同参数)`。** 实现方式是"造一个带假参数的 `count` 调用，再把 `Aggref->args` 覆盖成原聚合的参数"：

```c
node = ParseFuncOrColumn(pstate, fn->funcname, list_make1(dmy_arg), NULL, fn, false, -1);
((Aggref *) node)->args = aggref->args;
```

为什么要这么绕：`count` 不带参数时要走 `agg_star`，带参数时走普通聚合，两条路径的类型检查不同；先造一个"看起来合理"的 `count(const int4)` 再覆盖参数，可以跳过"参数的表达式类型与聚合签名匹配"这一轮检查——而这一轮检查此时做不了，因为参数表达式还没被塞进去。这是 PostgreSQL 扩展里造节点时的常见手法，代价是"如果覆盖后的参数类型真的不匹配 `count`，错误会推迟到规划阶段"。

**`avg` → 再加一列 `sum(同参数)`。** 参数用原聚合的 `aggargtypes` 逐类型造 NULL `Const` 占位（`makeConst` 时 `constisnull = true`），再走同样的"覆盖 args"手法。`avg` 的输出类型也要留：`append_set_clause_for_avg` 需要 `format_type_be_qualified(aggref->aggtype)` 来做除法后的类型转换。

隐藏列的 `resname` 由 `makeObjectName("__ivm_count", resname, "_")` 生成，得到 `__ivm_count_<resname>__`。用 `makeObjectName` 而不是 `psprintf` 的理由是它会做 `NAMEDATALEN` 截断——`resname` 本身可能已经接近 63 字节，拼上前后缀会超长。截断后的名字能不能被维护期重新算出来？能，因为维护期用的是同一条代码路径、同一个截断规则。

### 第八步：__ivm_count__ 是最后追加的那一列

```c
if (rewritten->distinctClause || rewritten->hasAggs) {
    fn = makeFuncCall(SystemFuncName("count"), NIL, COERCE_EXPLICIT_CALL, -1);
    fn->agg_star = true;
    node = ParseFuncOrColumn(pstate, fn->funcname, NIL, NULL, fn, false, -1);
    tle = makeTargetEntry(node, list_length(rewritten->targetList) + 1,
                          pstrdup("__ivm_count__"), false);
    rewritten->targetList = lappend(rewritten->targetList, tle);
    rewritten->hasAggs = true;
}
```

这一列有三个"永远"：

- **永远最后**。它排在所有隐藏列之后，所以 attnum 最大。维护期有三处代码按"最后一列"假设它（虽然实际都是按名字找，但顺序稳定让调试时 `\d mv` 的输出可读）。
- **永远叫 `__ivm_count__`**。不像别的隐藏列那样嵌用户列名，因为它记的是"这一组有多少行"，与某一列无关。
- **永远无条件追加**（在条件满足时）。哪怕视图里已经有 `count(*)`，也照样再加一个。理由是不做"能不能复用已有列"的分析——源码里 `makeIvmAggColumn` 的注释承认了这一点（`XXX: If there are same expressions explicitly in the target list, we can use this instead of adding new duplicated one`），但没做。重复的代价只是多一列 `int8`，而省下的是"复用判断错了会导致维护算错"的风险。

`fn->agg_star = true` 这一行是关键：`count` 不带参数时靠这个标志位表示"数行"，而不是"数某个表达式"。`ParseFuncOrColumn` 看到 `agg_star` 就直接造 `count(*)` 的 `Aggref`，不去解析参数列表（此时参数列表是 `NIL`，正常路径会报"count 需要参数"）。

### 第九步：改写后的树被三拨人按三种方式读

改写函数返回的树不是终点，它被三拨人用三种方式消费，每一拨都依赖"用户列在前、隐藏列在后"这个不变量：

**第一拨，`create_immv_nodata` 按位置造列。** 它遍历 `tlist`，跳过 `resjunk`，每项造一个 `ColumnDef(colname, exprType, exprTypmod, exprCollation)`。这里"跳过 resjunk"与"按顺序"合起来才等价于"按 attnum 造列"——如果目标列里有 `resjunk` 插在中间，隐藏列的位置就会前移。改写函数追加的列全是非 junk，所以这个前提成立。

**第二拨，`apply_delta` 按 `rd_att` 的名字拼 SQL。** 它同时遍历 `query->targetList` 与 `matviewRel->rd_att`，用下标 `i` 同步推进，但取的是**属性名**而不是 `tle->resname`：

```c
i = 0;
foreach (lc, query->targetList) {
    TargetEntry *tle = (TargetEntry *) lfirst(lc);
    Form_pg_attribute attr = TupleDescAttr(matviewRel->rd_att, i);
    char *resname = NameStr(attr->attname);
    i++;
    if (tle->resjunk) continue;
    ...
}
```

这里有个容易看错的细节：传给 `apply_delta` 的 `query` 是**改写前**的那一份（`IVM_immediate_maintenance` 里 `query` 来自 `get_immv_query`，而带隐藏列的 `rewritten` 是另一份局部树）。所以这个循环只走过用户列，`i` 停在用户列数上——隐藏列一个都不进循环体，它们是靠 `append_set_clause_for_*` 里现拼的 `IVM_colname("count", resname)` 这类字符串引用的，不需要遍历。

那为什么非要从 `rd_att` 取名字而不用 `tle->resname`？因为**两者确实不一样**。`tle->resname` 是分析器给的默认名（`sum`、`count`、`avg`），而 `rd_att` 里的名字是 `colNames` 覆盖之后的结果（`a`、`b`、`c`）。`create_immv_nodata` 造列时用的是 `into->colNames`，覆盖发生在那一层；改写函数从不修改 `tle->resname`。于是"用户给不给列名"这个差异，只能从 `rd_att` 读回来。这一步是整条链上"名字唯一权威"的交接点。

**第三拨，`check_immv_compatibility` 按列比对。** `restore_immv` 路径上，它逐列比 `attname` / `atttypid` / `atttypmod` / `attcollation`。这里比的是**改写后的** tlist 与已有表的 `rd_att`——也就是说恢复时如果新旧版本的隐藏列名不同（`__ivm_count_sum__` 改成别的），这条会报 `table definition mismatch with view definition`。这是跨版本升级时的真实风险点，也是"隐藏列名是一种持久化格式"的最好证据。

### 第十步：维护路径上有第二份实现

`matview.c` 里有个 `rewrite_query_for_distinct_and_aggregates`，做的事情与 `rewriteQueryForIMMV` 的第五到第八步几乎一样：遍历 targetList 调 `makeIvmAggColumn`、按 `__ivm_exists` 前缀找回 EXISTS 计数列、必要时 `transformDistinctClause`、最后追加 `__ivm_count__`。

为什么有两份？因为两边拿到的输入不同：

| 维度 | `rewriteQueryForIMMV`（建表） | `rewrite_query_for_distinct_and_aggregates`（维护） |
|---|---|---|
| 输入来源 | `transformStmt` 的产物，用户列名在 `colNames` 里 | 目录取出的改写前树，用户列名从 `rd_att` 读回来 |
| 列名从哪来 | `colNames` 或 `tle->resname` | 已经在上一段被 `rd_att` 的 attname 覆盖过 |
| EXISTS 计数列判据 | `rte->subquery && rte->lateral` | `rte->subquery`（不要求 lateral） |
| `DISTINCT` 转换条件 | `!hasAggs && distinctClause`（且只在无 `groupClause` 时） | `!groupClause && !hasAggs` |
| `__ivm_count__` | 有条件追加 | 无条件追加 |

两份实现的存在是真实的维护负担：改一处必须改两处，而"只改一处"的症状不是崩溃，是"建表时列叫 `__ivm_count_b__`、维护时按 `__ivm_count_sum__` 找"，报错在运行期才出现。第 4 行那个 `lateral` 条件的差异就是这个形态——建表路径要靠它区分"我们加的"与"用户写的"，维护路径此时树已经定型，不再需要区分。

**但两份不冲突，因为它们不会同时跑在同一次操作上。** 建表时走 `ExecCreateImmv` → `rewriteQueryForIMMV`，跑完的树进目录；维护时从目录取树 → 先在 `rewrite_query_for_preupdate_state` 前面把 `resname` 换成 `rd_att` 的名字 → 再走 `rewrite_query_for_distinct_and_aggregates`。两条路径串行，不交叉。

### 第十一步：CTE 内联为什么不在这个函数里

视图定义里的 `WITH` 在**建表阶段**是原样保留的：`rewriteQueryForIMMV` 不碰 `cteList`，`StoreImmvQuery` 把带 CTE 的树存进目录。CTE 是在**维护阶段**才被内联成子查询的——`rewrite_query_for_preupdate_state` 里逐个数 `cteList`，对 `cterefcount > 0` 的调用 `inline_cte`，然后把 `cteList` 置 `NIL`。

为什么不在这里内联？因为 `inline_cte` 的签名要一个 `PlannerInfo`（它读 `root->parse` 来遍历），而建表阶段没有 `PlannerInfo`——那一步还没进规划器。维护阶段有，因为 `rewrite_query_for_preupdate_state` 是被 `IVM_immediate_maintenance` 调的，那已经在执行器边缘了。真正要动 `PlannerInfo` 的那一步（`root.parse = query`）在维护路径里是手工搭的假 `root`，只为满足 `inline_cte` 的参数形状。

这也是"为什么维护期不再依赖 WITH 名字"的答案：内联之后 `RTE_CTE` 变成 `RTE_SUBQUERY`、`ctename` 与 `ctelevelsup` 被清空，维护期的所有判据都只看 `rtekind`，不看名字。而建表阶段保留 CTE 是必要的——`get_immv_def` 反解出来的定义文本要能还原用户写的 `WITH`。

### 第十二步：这个函数为什么不能递归

`rewriteQueryForIMMV` 只处理**顶层**的 `DISTINCT`、`groupClause`、聚合与 EXISTS。子查询里的同名结构一个都不碰。这不是遗漏，是限制检查配合出来的分工：

- 子查询里的 `DISTINCT` 被限制检查拒（`sublevels_up > 0 && distinctClause`）。
- 子查询里的聚合被限制检查拒（`sublevels_up > 0 && hasAggs`）。
- 子查询里的 `EXISTS` 被限制检查拒（`nested sublink`）。

三条拒干净了，改写函数就没有"下切"的理由。反过来看：如果改写函数做了递归，它就得处理"子查询的隐藏列怎么进外层目标列"这个问题——而外层目标列只能放 `Var`（指向子查询的输出列），意味着每一层都要有"提到上层"的机制。`EXISTS` 那条改写正是这么干的（`makeVar(varno, attnum, INT8OID, ...)`），所以它是唯一需要递归的结构——而它的递归也只走 `jointree->quals` 一条路，不碰 `targetList`、不碰 `rtable` 里的子查询。

于是整页的形状可以一句话概括：**一个直线的七步函数，加一个只管 `EXISTS` 的三分支 walker**。名字给人的"递归改写整棵树"的印象是错的。

<figure class="wiki-viz" data-viz="a03-exists-rewrite" data-kind="tree-ops" data-title="rewrite_exists_subquery_walker 的分叉：Query 走 quals、BoolExpr 只在 AND 里续、SubLink 换成 LATERAL 加 HAVING"></figure>

## 一次操作里数据怎么变

把"数据怎么变"理解成"目标列怎么变"——这个函数的全部产出就是一串 `TargetEntry`。走三个真实定义，逐个看改写前后。

前置：`t(i int primary key, j int)` 有 100 行，`b(i int primary key, k int)` 有 5 行。以下每一步都只改 `targetList`（或 `groupClause` / `hasAggs`），其余字段不动。

### 例一：聚合视图，不给列名

输入 `SELECT j, count(*), avg(i) FROM t GROUP BY j`：

| 步 | 动作 | targetList 长度 | 新增/变化的项 |
|---|---|---|---|
| 0 | 起点（分析器产出） | 3 | `j`、`count`、`avg` |
| 1 | 列名数量检查 | 3 | 3 > 3 不成立，通过 |
| 2 | `copyObject` | 3 | 无变化（新树） |
| 3 | `hasSubLinks` 为假 | 3 | 跳过 EXISTS 分支 |
| 4 | `groupClause` 非空，逐个查 `resjunk` | 3 | `j` 非 junk，通过 |
| 5 | `hasAggs` 真，遍历聚合 | 3 → 5 | `count` 那列不加（`makeIvmAggColumn` 里 `strcmp(aggname,"count")` 相等就跳过）；`avg(i)` 追加 `__ivm_count_avg__` 与 `__ivm_sum_avg__` 两列 |
| 6 | 追加 `__ivm_count__` | 5 → 6 | `__ivm_count__` |
| 7 | 返回 | 6 | 用户 3 列 + 隐藏 3 列 |

长度 3 + 2 + 1 = 6 这个算式值得自己数一遍：源码里 `next_resno` 的递增全靠人工保证（`makeIvmAggColumn` 里每追加一列就 `(*next_resno)++`），多一次少一次都不会报错——只会在建表时列序错位，而错位的症状是"某个隐藏列的值指向了另一个聚合"。

最终 `\d mv` 的列序：

```text
 j | count | avg | __ivm_count_avg__ | __ivm_sum_avg__ | __ivm_count__
```

`j` 的 `resno` 是 1，`count` 是 2，`avg` 是 3，隐藏三列是 4、5、6。`next_resno` 从 4 起，`makeIvmAggColumn` 里两次 `(*next_resno)++` 用掉 4 与 5，最后 `__ivm_count__` 用 `list_length + 1` = 6。

### 例二：同一个定义，给列名 `mv(a, b)`

输入 `create_immv('mv(a, b)', 'SELECT i, sum(j) FROM t GROUP BY i')`：

| 步 | 动作 | 结果 |
|---|---|---|
| 0 | 起点 | `i`、`sum` |
| 1 | 列名检查 | 2 > 2 不成立，通过 |
| 5 | 聚合分支，`sum` 的 `resname` 取 `colNames[1]` | 追加 `__ivm_count_b__`（**不是** `__ivm_count_sum__`） |
| 6 | 追加 `__ivm_count__` | 长度 3 |

最终列：`a | b | __ivm_count_b__ | __ivm_count__`。第一列 `a` 是 `create_immv_nodata` 用 `colNames[0]` 覆盖出来的，不经过改写函数；第二列同理叫 `b`；而隐藏列名里的 `b` 是改写函数用 `colNames[1]` 拼的。**两处用了同一份 `colNames`，但落地方式完全不同**——一处改 `ColumnDef`，一处改 `TargetEntry.resname`。

这个例子还说明"隐藏列名跟着用户列名走"的实际后果：`mv(a,b)` 与不带给列名的版本，隐藏列名不同（`__ivm_count_b__` vs `__ivm_count_sum__`），但维护逻辑完全一样——维护期从 `rd_att` 读名字，读到什么用什么。所以列名不影响正确性，只影响可读性与跨版本兼容性检查。

### 例三：DISTINCT 与 EXISTS 各走一条路

`SELECT DISTINCT j FROM t`：

| 步 | 动作 | 结果 |
|---|---|---|
| 0 | 起点 | `j`，`distinctClause` 非空 |
| 4 | `groupClause` 为 NIL，跳过校验 | — |
| 5 | `!hasAggs && distinctClause` → `transformDistinctClause` | `groupClause` 变成 `[j]`，`distinctClause` **保留** |
| 6 | `hasAggs` 假，跳过聚合分支 | 长度仍 1 |
| 7 | `distinctClause` 非空 → 追加 `__ivm_count__` | 长度 2，`hasAggs` 置真 |

`SELECT a.i, a.j FROM a WHERE EXISTS(SELECT 1 FROM b WHERE a.i = b.i)`：

| 步 | 动作 | 结果 |
|---|---|---|
| 0 | 起点 | `a.i`、`a.j`，`hasSubLinks` 真 |
| 3a | `rewrite_query_for_exists_subquery` | 子查询加 `count(*) AS __ivm_exists_count_0__`；外层 `rtable` 多一个 LATERAL RTE（`rtindex` 2）；`fromlist` 多一个 `RangeTblRef`；`quals` 从 `SubLink` 变 NULL；`hasSubLinks` 变假 |
| 3b | 遍历 `rtable` 找 `__ivm_exists` 前缀列 | 在第 2 项命中，`attnum` = 2（子查询输出是 `1, count`，`1` 是常量列） |
| 3c | 追加 `Var(2, 2, int8)` | `targetList` 长度 3，第三列名 `__ivm_exists_count_0__` |
| 4–7 | 其余分支全跳过 | 长度 3 |

最终列：`i | j | __ivm_exists_count_0__`。这里 `attnum` 是 2 而不是 1，因为原 `EXISTS` 子查询的 `SELECT 1` 已经占了一列——`count(*)` 追加在它后面。若用户写 `SELECT k FROM b`，`attnum` 仍是 2（`count` 永远追加在尾部）。

三条压成一句话：**改写的全部效果都能用"目标列变长了几列、每列叫什么、`resno` 是多少"描述完**，没有第四种变化。

## 关键取舍

### 取舍一：只往尾部追加，不做列重排

放弃的是"隐藏列紧邻它服务的那个聚合列"这个可读性。理想排布是 `j, count, __ivm_count_count__, avg, __ivm_count_avg__, __ivm_sum_avg__`——每个聚合后面跟着它的记账列，读 `\d mv` 时一眼能对上。实际是全部堆在尾部。

换来的是**两个"按位置对齐"的消费者可以完全不改**。`create_immv_nodata` 靠位置造列，`apply_delta` 靠下标同步推进 `targetList` 与 `rd_att`，两个都用"用户列在前"这个不变量。若允许插入，`apply_delta` 里的 `i` 就必须区分"用户列区间"与"隐藏列区间"，而那个区间边界要额外存进目录——多一个持久化字段、多一处能写错的地方。尾部追加的代价只是 `\d` 不好读。

### 取舍二：隐藏列名嵌用户列名，而不是用序号

放弃的是名字的稳定性。`__ivm_count_b__` 在用户改列名（`mv(a, b)` → `mv(a, cnt)`）时就变了，而序号方案（`__ivm_count_2__`）不会。这直接影响跨版本兼容：`check_immv_compatibility` 逐列比名字，列名一变就报 `table definition mismatch`。

换来的是**维护期能"按语义"找回列**。`apply_delta` 要处理 `avg` 时，它需要"这个 `avg` 列的分子在哪"——嵌入列名让它可以拼出 `__ivm_sum_<该列名>__`，直接找到。序号方案要么再存一张映射表，要么靠"第几个 avg"这种脆弱假设。嵌名把关联关系编码进了字符串，代价是字符串成了持久化格式的一部分。

### 取舍三：建表与维护各写一份追加逻辑

放弃的是单一实现。`rewriteQueryForIMMV` 与 `rewrite_query_for_distinct_and_aggregates` 的后半段高度重复（前面给过对照表，五处差异全是细节）。

换来的是**两个调用点各自只依赖自己拿得到的信息**。建表路径拿得到 `colNames`、也需要判断"这个 LATERAL 是不是我们加的"；维护路径拿不到 `colNames`、也不需要那个判断（树已定型）。合成一个函数就得给两套可选参数、内部再用 `if` 分叉——分叉数不比现在少，而"哪条路径会走到哪个分支"变得不可从签名看出。两份实现至少让"哪份服务于哪个阶段"一目了然。

### 取舍四：重复的 count(*) 不做复用

放弃的是列数最省。`SELECT count(*) FROM t` 建出来的视图会有两列 `count` 与 `__ivm_count__`，值完全一样。源码注释里承认了这一点（"如果有相同表达式在目标列里，可以复用它"），但没实现。

换来的是**追加逻辑无需分析目标列**。要复用就得判断"已有列里有没有一个 `count(*)` 且它的语义与我要的完全一致"——`count(*)` 与 `count(i)` 不同（后者不计 NULL），`count(*) FILTER (WHERE ...)` 也不同（已被拒但判据在别处）。这些判断每加一个特例，就多一条可能判错的路。多存一列 `int8` 的成本是 (行数 × 8 字节)，对 IMMV 这种本来就要放大数据的结构可以忽略。

## 边界与常见误解

**误解一：以为 `rewriteQueryForIMMV` 是"查询改写"。** 名字骗人。用户敲 `SELECT * FROM mv` 时没有任何改写发生：IMMV 的 `relkind` 是 `RELKIND_RELATION`（`create_immv_internal` 里写死的），它没有 `pg_rewrite` 条目、没有 `_RETURN` 规则，全仓 `CreateRule` 零命中。所以查询 IMMV 与查询普通表在解析器眼里完全一样，走的是普通表扫描 + 它自己那个唯一索引。这个名字里的 rewrite 指的是"改写**视图定义**"，只在建视图那一次发生，产出物被 `nodeToString` 存进目录。

**误解二：以为这个函数是递归的。** 不是。它是直线七步，没有任何 walker。带递归的是它调用的 `rewrite_exists_subquery_walker`（三个分支，只走 `jointree->quals`）。之所以给人递归的错觉，是因为"改写函数"这个说法通常指"下切整棵树"，而这里绝大多数工作都发生在顶层。

**误解三：以为 `colNames` 会被用来改用户列名。** 不会。改写函数只拿它给**隐藏列**取名。用户列名是 `create_immv_nodata` 用 `into->colNames` 逐个覆盖 `ColumnDef` 的 `colname` 得到的——那是另一条路径、另一个函数、发生在改写之后。两处读同一份列表，一个改 `ColumnDef`、一个改 `TargetEntry.resname`，互不影响。

**误解四：以为 `DISTINCT` 被转成 `GROUP BY` 之后 `distinctClause` 就清空了。** 没清。这正是"`__ivm_count__` 的追加条件写成 `distinctClause || hasAggs`"能生效的原因——`DISTINCT` 视图转完之后 `hasAggs` 还是假（转换不改这一位），只有 `distinctClause` 还留着能认出它。清空的后果是 `DISTINCT` 视图不会加 `__ivm_count__`，去重丢失多重度，删一行就会把整组删掉。

**误解五：以为 `__ivm_count__` 只在聚合视图里有。** `DISTINCT` 视图也有——因为 `DISTINCT` 被转成了 `GROUP BY`，语义上已经是"按全部列分组"，多重度就是组内行数。反过来，**纯投影视图（无聚合无 DISTINCT）没有这一列**：它的每一行都直接对应基表的一行，多重度恒为 1，不需要记。

**误解六：以为隐藏列名是固定清单。** 不是。`__ivm_count_<名>__` 与 `__ivm_sum_<名>__` 里的 `<名>` 是用户列名，`__ivm_exists_count_<n>__` 里的 `<n>` 是 EXISTS 子查询的序号（从 0 起，按遍历顺序）。所以同一个 SQL 文本在不同列名、不同 EXISTS 数量下会产生不同列名。这也是为什么限制检查用"前缀"而不是"精确清单"来保护这个命名空间——清单会随定义变化，前缀不会。

**误解七：以为 `EXISTS` 改写是"把布尔换成计数"这么简单。** 它连带改了四个字段：子查询 `targetList`（加 count）、子查询 `hasAggs`（置真）、子查询 `havingQual`（变成 `count > 0`）、外层 `hasSubLinks`（置假）。四个字段少改一个都会出问题——少改 `hasAggs` 规划器不认聚合，少改 `hasSubLinks` 规划阶段还会去找已被清掉的子链接。

**误解八：以为 `restore_immv` 不看隐藏列。** 看，而且逐列严比。`check_immv_compatibility` 比 `attname` / `atttypid` / `atttypmod` / `attcollation` 四项，隐藏列也在里面。所以"从 1.x 升级到 1.y 时隐藏列命名规则变过"这种改动，会让老表的 restore 报 `table definition mismatch`。隐藏列名因此是一种**持久化格式**，改它等于改文件格式。

**误解九：以为 `GROUP BY` 键的 `resjunk` 检查在限制检查里。** 不在。它在这页这个函数里，位置在限制检查之后。所以一条同时有 `LIMIT` 和 `GROUP BY i`（`i` 不在目标列）的定义，先报 `LIMIT`。两条检查分属两个阶段，报错顺序由阶段决定。

**误解十：以为改写只在建表时跑一次。** 建表跑一次，之后 `refresh_immv`（灌数据）与"TRUNCATE 需要重算"两条路径还会再各跑一次，都传 `colNames = NIL`。**但每次跑的都是"从目录取出的原始定义"**，不是上一次改写的结果——否则第二遍会把 `__ivm_count__` 再追加一次。目录里存的那棵树是**未改写**的（`StoreImmvQuery` 存的是 `into->viewQuery`），改写只发生在内存里。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `createas.c` | `rewriteQueryForIMMV` | 主体：七步直线改写，唯一建表调用点在 `ExecCreateImmv` |
| `createas.c` | `makeIvmAggColumn` | 聚合辅助列：非 `count` 加 `__ivm_count_<名>__`，`avg` 再加 `__ivm_sum_<名>__` |
| `createas.c` | `ExecCreateImmv` | 位置：可变函数 → 限制检查 → 改写 → 建表 → 灌数据 |
| `matview.c` | `rewrite_query_for_exists_subquery` | `EXISTS` 改写的入口，先判"聚合与 EXISTS 不能共存" |
| `matview.c` | `rewrite_exists_subquery_walker` | 三分支递归：`T_Query` 走 quals、`T_BoolExpr` 只在 AND 里续、`T_SubLink` 换 LATERAL |
| `matview.c` | `getColumnNameStartWith` | 按前缀在 RTE 的 `eref` 里找回 `__ivm_exists_count_<n>__` 的列号 |
| `matview.c` | `rewrite_query_for_distinct_and_aggregates` | 维护路径上的第二份追加实现，五处细节与建表版不同 |
| `pg_ivm.c` | `create_immv` | 上游：`transformStmt` 产出被改写的 `Query`，`colNames` 也在这里拆出来 |
| `pg_ivm.h` | `rewriteQueryForIMMV` | 跨文件声明：必须导出，因为维护路径也要调 |
| `subselect.c` | `inline_cte` | CTE 内联工具，被维护路径调用；建表路径保留 CTE 便于反解 |

## 参考

- [pg_ivm 官方仓库](https://github.com/sraoss/pg_ivm)：本文所有符号的出处，`createas.c` 与 `matview.c` 里两份追加逻辑可对照阅读。
- [pg_ivm README 的 Restrictions 一节](https://github.com/sraoss/pg_ivm/blob/main/README.md)：明确写了"聚合视图会自动追加若干以 `__ivm` 开头的列"，并给 `__ivm_count_avg__` 与 `__ivm_sum_avg__` 的例子。
- [PostgreSQL CREATE MATERIALIZED VIEW](https://www.postgresql.org/docs/current/sql-creatematerializedview.html)：原生物化视图不会追加任何列，对照可知这组隐藏列是增量维护的产物而非物化视图语义。
- [PostgreSQL 规则系统与 pg_rewrite](https://www.postgresql.org/docs/current/rules.html)：解释视图为什么靠 `_RETURN` 规则改写，用来核实本文"查询 IMMV 时没有改写"的判断。
- [PostgreSQL 扩展的节点操作](https://www.postgresql.org/docs/current/xfunc-c.html)：`copyObject`、`makeTargetEntry`、`ParseFuncOrColumn` 这些节点构造工具的背景。

## 与主核 / AI 的关系

对照这一页，五条工程启示：

1. **"往里加东西"比"重排已有东西"安全一个量级。** 只往尾部追加这条约束，让两个按位置对齐的消费者不需要任何改动。反过来，任何"为了可读性把新列插到相关列旁边"的优化，都要同时改建表、维护、兼容性检查三处。凡是存在"按位置消费"的接口，追加是唯一安全的扩展方式。
2. **内部字段名一旦进了持久化，它就是格式。** `__ivm_count_b__` 里嵌了用户列名，于是列名成了跨版本兼容性检查的判据。设计内部状态时，"这个字段会不会被写进磁盘/目录/日志"应当是决定命名规则的第一个问题——会的话，可读性要服从可复算性。
3. **同一个语义有两份实现时，要在注释里写明差异清单。** 这里两份追加逻辑有五处细节不同，靠读代码才能发现。更省事的做法是在两处各留一行注释指向对方并列出差异；否则"改一处忘另一处"的缺陷会在运行期才暴露。
4. **名字会骗人，签名不会。** `rewriteQueryForIMMV` 听起来像查询改写、听起来像递归，两条都错。给 agent 的工具命名同理：`rewrite`、`fix`、`normalize` 这类词承载不了"改哪一层、什么时候跑、改的是定义还是访问路径"这些关键信息，得靠文档或更强的名字补上。
5. **"能复用已有列"的优化往往不值。** 多存一列 `int8` 的代价可以忽略，而"判断已有列能否复用"要处理的语义特例没有上限。当一个优化需要"证明两件事在语义上完全等价"才能安全时，默认不做它，除非有测量数据支持。
