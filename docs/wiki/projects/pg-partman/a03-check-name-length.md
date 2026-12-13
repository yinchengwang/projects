---
project: pg_partman
feature: check-name-length
title: check_name_length 的 63 字节截断与后缀保护
page_type: feature
schema_version: 2
refs:
  - path: sql/functions/check_name_length.sql
    symbols: [check_name_length, p_table_partition, v_suffix, v_new_name]
  - path: sql/functions/create_partition_time.sql
    symbols: [v_partition_suffix, v_partition_name, v_datetime_string]
  - path: sql/functions/create_partition_id.sql
    symbols: [v_partition_name, v_id, check_name_length]
  - path: sql/functions/create_partition.sql
    symbols: [v_template_tablename, v_default_partition, check_name_length]
  - path: sql/functions/show_partition_name.sql
    symbols: [partition_table, suffix_timestamp, v_datetime_string]
  - path: sql/functions/apply_constraints.sql
    symbols: [v_constraint_name, v_existing_constraint_name, check_name_length]
---

# check_name_length 的 63 字节截断与后缀保护

## 先讲个场景

有个团队的日志表叫 `event_stream_for_analytics_pipeline_archive`，40 个字符，日分区。跑到第三年，有人发现查询某一天的数据报 `relation does not exist`，可 `\dt` 里明明有一张名字很像的表。他把两张名字并排一比才看出来：pg_partman 建的是 `..._archive_p2024`，而 `pg_class` 里那张表叫 `..._archive_p20`。**后缀最后两位被吃掉了**，而且从第一天起就吃掉了——只不过早年的后缀短，恰好没吃到而已。

第二个场景更隐蔽：一张中文命名的父表，16 个汉字。按字符数算只比上限多一点点，按字节数算却已经 48 字节。配上日分区的 `_pYYYYMMDD` 后缀，总长 65 字节，超了 2 字节。他以为 PostgreSQL 会报错拦下来，实际是**静默截断**：建表语句成功、返回成功、`part_config` 写入成功，只有子表名字的尾巴悄悄少了一截。

这两个场景指向同一件事：PostgreSQL 的对象名上限是 63 **字节**（不是字符），而 pg_partman 的子表名是"父表名 + 分区后缀"拼出来的。拼接一定会撞上限，撞上之后**后缀才是那个不能丢的部分**——后缀决定这张子表覆盖哪段时间或哪段 ID，丢了它整张表就失去了身份。`check_name_length()` 就是那个负责"撞上限时先砍父名、保住后缀"的 44 行函数，10 个调用点、7 个文件里所有动态拼出来的对象名都要过它一道。

## 一句话职责

`check_name_length(p_object_name text, p_suffix text DEFAULT NULL, p_table_partition boolean DEFAULT FALSE)` 把"父对象名 + 可选后缀"拼成一个不超过 PostgreSQL 标识符上限的字符串：**没超限就原样返回，超限就砍掉对象名的末尾、把后缀完整留在尾部**；`p_table_partition` 为真时在两者之间插一个 `_p` 标记。它是 `IMMUTABLE` 的纯字符串函数，不查目录、不抛错（只有一条入口校验），是整个扩展里唯一直接操作 `name` 类型长度语义的地方。

## 机制是什么

### 它解决什么

三个具体问题，每个都对应一类真实事故。

1. **把"截断"变成可控的、按语义排序的截断**。PostgreSQL 自己的行为是"从末尾截"，因为 `namein` 里只有一句 `pg_mbcliplen(s, len, NAMEDATALEN - 1)`——谁在末尾谁先死。对分区表来说这恰好是最坏的选择：末尾是 `_p20240101` 这种身份信息，砍掉它等于把一百张子表砍成同一个名字前缀。`check_name_length` 做的事情就是把"末尾"这个位置**换成父名的末尾**：先看会不会超，超了就把后缀挪到最前面再截，截完把后缀接回去。截断仍然发生，但被截的是"哪个账本、哪个业务域"这种信息密度低的部分。

2. **让字节与字符两个单位各管一段**。PostgreSQL 的上限是字节，SQL 的 `length()` 与 `substr()` 是字符。混用这两种单位就是 4.x 时代那个版本的真实缺陷（见下面第九步）。当前实现的做法是：**判超限、裁字节这两件事交给 `::name` 强转**（它内部走 `pg_mbcliplen`，知道多字节边界，永远不会把一个汉字劈成两半）；**裁字符这件事交给 `substr`**（它的参数是字符，正好能对上 `length()` 的结果）。两个单位不互相换算，各用各的原生语义。

3. **让"后缀一定在"成为可以依赖的契约**。官方文档对子分区明写：后缀"always guaranteed to be added on in full"，被截掉的只可能是父名部分。这条保证不是靠文档维持的，是靠算法结构维持的——后缀在裁剪时被临时挪到字符串头部，裁剪发生在它后面，回拼时它又回到尾部。**位置变了，字节数没变**。下游所有"按后缀反推边界"的路径（`show_partition_name`、`show_partition_info`、`show_partitions` 的排序）都建立在这一点上。

### 它不解决什么

四条边界，都是刻意不做的：

- **不去重、不查冲突**。函数只看一个名字，看不到 schema 里已经有什么。两个分区集的父名共享同一个 63 字节前缀时，它们算出来的子表名会**一模一样**：后建的那个在 `pg_class` 里查到"已存在"，于是 `CONTINUE` 跳过建表——不报错。父名越长越相似，这个风险越高，文档只能劝一句"尽量用短表名"。
- **不保证结果一定 ≤63 字节**。这一点反直觉但确实如此：如果**后缀自身**就 ≥63 字节，先拼再截会把后缀自己截短，`substr(..., length(v_suffix) + 1)` 取到空串，最后返回的是那个超长后缀本身。分区后缀最长也就 17 字节（`_pYYYYMMDD_HH24MISS`），够不到；但 `apply_constraints` 传的后缀是 `'_' || 列名`，列名上限 63 字节，理论上能到 64。这种输入最终由 SQL 解析器的标识符截断兜住（带一条 `NOTICE`），函数本身不管。
- **不区分对象种类**。表、约束、模板表、默认分区用的是同一个函数；`p_table_partition` 只决定要不要 `_p`，不决定别的。约束名要不要 `partmanconstr_` 前缀、默认表要不要 `_default`，都是调用方自己拼好再传进来。
- **不做大小写折叠、不做引号转义**。它返回裸字符串，`format('%I', ...)` 才负责加引号；大小写折叠发生在 SQL 解析阶段，而这里的输入是运行时的文本值。所以传进来的名字必须已经是"解析后"的形态。

### 上下游是谁

- **上游（调用方）**：`create_partition_time`、`create_partition_id` 在补建循环里各调一次，拼子表名；`partition_data_time`、`partition_data_id` 在回填循环里各调一次，拼的是同一批名字；`show_partition_name` 两个分支各调一次（时间后缀与数字后缀），负责"给一个值，反推它该在哪张子表"；`create_partition` 调两次但用途不同——一次拼模板表名（前缀 `template_`、无后缀），一次拼默认分区名（后缀 `_default`、`p_table_partition` 为假）；`apply_constraints` 调一次，拼 `partmanconstr_` 前缀的检查约束名。
- **数据来源**：只有入参。没有目录查询、没有配置表、没有 GUC，所以它可以标 `IMMUTABLE`，`search_path` 也只留 `pg_catalog, pg_temp`。
- **下游**：拼出来的名字会进 `format('%I.%I', ...)`，再 `EXECUTE` 成 `CREATE TABLE` / `ALTER TABLE ... ATTACH PARTITION` / `ALTER TABLE ... ADD CONSTRAINT`。名字到底多长，最终由 PostgreSQL 的标识符解析再判一次——**函数是"预防"，解析器是"兜底"，两层都在，但不能互相替代**。

<figure class="wiki-viz" data-viz="pgpartman-name-length-segments" data-kind="array-segments" data-title="父表名、_p 标记与后缀的三段拼接：字节预算怎么在父名上花掉，后缀怎么保证不动"></figure>

## 数据结构长什么样

### 三个参数与一条返回值：全程只有 text

签名里的三个参数全是 `text`，返回也是 `text`——**没有 `name` 出现在接口上**，`name` 只出现在函数体的一个比较表达式里。这个选择有意义：`text` 能装下任意长度，调用方可以先把"想拼成什么"完整写出来，函数再负责压到合法长度。如果参数类型是 `name`，超长入参在**传参那一刻**就已经被静默截断了，函数连"原始想拼什么"都看不到，也就没有"先挪后缀再截"的余地。

两个默认值也值得记：`p_suffix DEFAULT NULL`、`p_table_partition DEFAULT FALSE`。默认组合意味着"只做长度保护、不加任何装饰"——`create_partition` 拼模板表名时用的就是这个形态（它把 `template_` 前缀直接写进第一个参数）。

### 为什么通篇没有 63 这个常量

函数体里一次都没有出现 `63`，也没有引用 `NAMEDATALEN`。**上限是从类型系统里问出来的，不是硬编码的**：`v_new_name::name != v_new_name` 这一比较，左边是 `name` 类型转换的结果，右边是原始 `text`；PostgreSQL 把 `name` 隐式提升成 `text` 做文本比较，于是"不等"就等价于"这次转换发生了截断"。源码注释把理由写得很直白：上限是**字节**而不是字符，而且 PostgreSQL 可以在编译期把它调大（`NAMEDATALEN` 是编译时常量）。

这个写法的收益是：在 `NAMEDATALEN` 被改成 128 的自编译实例上，这个函数不需要改一行就自动按 128 工作。代价是：**没有地方能提前知道上限是多少**，所以任何"先算算还剩几个字"的逻辑都写不出来——这也是它必须"先拼、再试、不行才重算"的原因。

### 名字的四种形态，只有一种带 `_p`

同样调这一个函数，四个调用点拼出来的东西形态完全不同：

| 用途 | 第一个参数 | 后缀 | `p_table_partition` | 结果形态 |
|---|---|---|---|---|
| 时间子表 | 父表名 | `to_char(..., 'YYYYMMDD')` 或 `'YYYYMMDD_HH24MISS'` | 真 | `父名_p20240101` |
| 数字子表 | 父表名 | `v_id::text` | 真 | `父名_p1000` |
| 默认分区 | 父表名 | `'_default'` | 假 | `父名_default` |
| 模板表 | `'template_' \|\| schema \|\| '_' \|\| 父名` | 无 | 假 | `template_public_父名` |
| 检查约束 | `'partmanconstr_' \|\| 子表名` | `'_' \|\| 列名` | 假 | `partmanconstr_子表名_列名` |

`_p` 只出现在前两行——**它标记的是"这是一张按区间切出来的子表"**，而默认分区和模板表虽然也是子表，语义上不是"某个区间"，所以不带。这个区分不是装饰：`show_partitions` 按 `relpartbound` 而不是按名字前缀来识别子表，`_p` 纯粹是给人看的。

后缀的长度差异直接决定了父名能留多长（字节预算 = 上限减后缀）：

| 后缀 | 字节数 | 父名可用上限 | 中文父名可用字数 |
|---|---|---|---|
| `_p20240101` | 10 | 53 | 17 |
| `_p20240101_000000` | 17 | 46 | 15 |
| `_p` + 20 位负数 ID | 22 | 41 | 13 |
| `_default` | 8 | 55 | 18 |
| `template_` 前缀（不是后缀） | 9 | 54 | 18 |

最后一行是模板表的特殊情况：它的截断发生在**尾部**（普通路径），所以被砍的是父名末尾，`template_` 与 schema 名一起留在头部。

### 调用点：9 处，两种参数组合

全仓 `check_name_length` 调用 9 处，分布在 7 个文件里。按传参方式只有两种写法：

- **位置参数三连**（8 处）：`check_name_length(v_parent_tablename, v_suffix, TRUE)`。第三位永远是 `TRUE`，因为这几处拼的都是真正的区间子表。
- **命名参数只给后缀**（2 处里的 `apply_constraints` 一处）：`check_name_length('partmanconstr_' || v_child_tablename, p_suffix := '_' || v_col)`。`p_table_partition` 走默认值 `FALSE`，于是约束名里没有 `_p`。

还有一处容易被漏掉：`run_maintenance` 自己**不调**这个函数。它想知道"下一个子表该叫什么"，是通过 `show_partition_name` 问的——命名逻辑只有一个出处，维护循环不重复实现一份。

<figure class="wiki-viz" data-viz="pgpartman-name-length-flow" data-kind="flow-chart" data-title="函数体的六段推进：入口校验、后缀合成、乐观拼接、超限探测、反向裁剪、回拼返回"></figure>

## 怎么实现的

### 第一步：入口那条 RAISE 挡住的是什么

函数体第一句是唯一的异常出口：

```
IF p_table_partition IS TRUE AND (NULLIF(p_suffix, '') IS NULL) THEN
    RAISE EXCEPTION 'Table partition name requires a suffix value';
END IF;
```

条件是"要 `_p` 标记，但没有后缀"。`NULLIF(p_suffix, '')` 这个包装说明校验比字面更严：**空串和 NULL 被当成同一件事**。这条校验存在的理由是逻辑上的：`p_table_partition` 为真意味着"这是一张区间子表"，而区间子表的身份**完全由后缀表达**——没有后缀，一百张子表会得到同一个名字 `父名_p`，第二张就撞名。所以这不是防御性编程，是把"子表必须有身份"写成了前置条件。

反过来，`p_table_partition` 为假时后缀可以为空：模板表就是这么调的（第一个参数已经被调用方拼成了 `template_...`），此时函数退化成纯粹的"超长就截断"。

### 第二步：`_p` 是怎么插进去的

```
v_suffix := format('%s%s', CASE WHEN p_table_partition THEN '_p' END, p_suffix);
```

一行里有两个值得说的细节。

**一是 `CASE` 没有 `ELSE`**。`p_table_partition` 为假时这个 `CASE` 求值为 NULL，而 `format` 的 `%s` 把 NULL 当空串渲染，于是 `v_suffix` 等于 `p_suffix` 本身。这条路径能被实测确认：默认分区用 `p_table_partition := FALSE` 加后缀 `'_default'`，而测试里的默认表名是 `id_taptest_table_default` 而不是 `_p_default`——如果 `format` 会把 NULL 传成 NULL，整条 `v_new_name` 都会是 NULL，建表语句在第一步就炸了。

**二是 `_p` 被算进了 `v_suffix`，而不是单独处理**。这一点决定了后面所有逻辑的形状：只要把 `_p` 与后缀合成一个整体，裁剪时"保住后缀"就自动等于"保住 `_p`"，不需要在三个地方各写一次特判。**把两个必须同生共死的片段先合成一个，是这个函数唯一的设计技巧。**

### 第三步：乐观路径——绝大多数情况下到这里就结束了

```
v_new_name := p_object_name || v_suffix;
```

注释把意图写明了：`Use optimistic behavior: in almost all cases v_new_name will be less than allowed maximum. Do "heavy" work only in rare cases.` 先无条件拼一次，因为线上绝大多数表名都在 20 到 40 字节之间，配上 10 到 17 字节的后缀远够不到上限。重活（要两次 `::name` 转换加一次 `substr`）只在真超限时做。

这条乐观路径同时是**唯一一条不改变字符内容的路径**：没超限时函数是恒等映射（除了拼上后缀），返回的字符串与"朴素拼接"逐字相同。可预测性就在这里——运维看到 `父名_p20240101` 能直接对上建表语句。

### 第四步：`::name` 比较为什么是一个可靠的超限探测

```
IF v_new_name::name != v_new_name THEN
```

这一个比较做了三件事，每一件都依赖 PostgreSQL 的类型语义：

1. **`::name` 超长不报错，只截断**。`namein` 的实现是"若长度 ≥ NAMEDATALEN，就用 `pg_mbcliplen` 裁到 NAMEDATALEN-1"。注意 `pg_mbcliplen` 是**按字符边界**裁的：它不会把一个 3 字节的汉字劈成 1 字节加 2 字节。所以这个探测天然是多字节安全的。
2. **比较在文本层面进行**。`name` 到 `text` 是二进制兼容的隐式转换，`name != text` 会先把左边提升成 `text` 再按文本比较。于是"截断发生过"精确地等价于"两个字符串不相等"，不需要另算长度。
3. **它是幂等的**。截断后的结果再转一次 `name` 不会变，所以这个分支只会进一次，不存在"截了还超、越截越短"的循环。

顺带一个对比：同样是把长字符串塞进 `name`，**二进制协议路径**（`namerecv`）会直接 `ERROR: identifier too long`，而**文本转换路径**（`namein`）静默截断。函数用的是后者——它要的正是"静默截断"这个副作用来当探针。

### 第五步：反向拼接——把后缀挪到最前面

```
v_new_name := (v_suffix || p_object_name)::name;
```

超限时做一件看似奇怪的事：把顺序反过来，先后缀、后父名，再整体转 `name`。因为截断永远发生在尾部，这个顺序让**先被砍的变成父名的末尾**——正是我们想砍的那部分。后缀在这一步被临时保护在字符串头部。

这一行的输出是一个最长 63 字节的字符串，内容是 `_p20240101` 加上父名的一段前缀。它同时解决了两个问题：截到多少（由类型系统按字节算）、截在哪（由字符边界决定）。**没有一个数字需要人算。**

### 第六步：`substr` 的字符口径与那个 `+1`

```
v_new_name := substr(v_new_name, length(v_suffix) + 1) || v_suffix;
```

上一行的结果形如"后缀 + 父名前缀"，这一步把后缀切掉、只留父名前缀，然后把后缀接回尾部。

`+1` 是必须的，因为 `substr` 的下标从 1 开始：想让结果从"后缀之后的第一个字符"起，起点就是 `length(v_suffix) + 1`。注释还专门点了边界情况：**`v_suffix` 为空时长度为 0，起点是 1，正好是整个字符串**——如果不写 `+1`，空后缀会走成 `substr(s, 0)`，PostgreSQL 对起点 0 的处理是"从第一个字符开始但长度少一"，会静默吃掉一个字符。

`length()` 与 `substr()` 都是**字符**口径，两者能对上。这里如果换成 `octet_length` 配 `substr`，或者 `length` 配 `substrb`，都会错位——第六步与第四步的单位分工就是整个函数的精髓：**字节的事交给类型系统，字符的事交给字符串函数**。

### 第七步：回拼之后，后缀为什么一定完整

把第五、六步合起来看，最终结果的结构是：

```
(父名去掉尾部后剩下的前缀) || v_suffix
```

父名前缀来自 `(v_suffix || p_object_name)::name` 裁掉头部 `length(v_suffix)` 个字符后的剩余部分。因为那次裁剪保证总字节 ≤ 上限，所以父名前缀的字节数 ≤ 上限减 `v_suffix` 的字节数；再拼回 `v_suffix`，总字节仍然 ≤ 上限。**后缀的字节一个都没动，父名的字节被压到了剩余预算之内。**

还有一个必须承认的副作用：**预算不一定用得满**。假设上限 63、后缀 17 字节，父名可用预算是 46 字节；如果父名是中文，46 字节只够 15 个汉字（45 字节），那剩下的 1 字节装不下第 16 个汉字，于是总长是 62 而不是 63。`pg_mbcliplen` 宁可少裁一个字符也不劈开它。这个"浪费"在运维上表现为：**长中文父表名比同字节数的英文名更早触发截断**，而且触发点不落在整齐的位置上。

### 第八步：多字节字符——两个长度单位各管一段

把这三行放到中文例子上走一遍，能看清两个单位的分工。设父表名 16 个汉字（48 字节），后缀 `_p20240101`（10 字节）：

1. 乐观拼接得到 26 个字符、58 字节——**没超，直接返回**。
2. 换成后缀 `_p20240101_000000`（17 字节）：拼接结果 33 字符、65 字节，超了 2 字节。
3. `(v_suffix || p_object_name)::name` 裁到 63 字节。字符串是"17 字节后缀 + 48 字节汉字"，63 - 17 = 46 字节留给汉字，46 里能放 15 个汉字（45 字节），第 16 个会被劈开，所以裁掉整个第 16 个 → 得到 62 字节的"后缀 + 15 汉字"。
4. `length(v_suffix) + 1` 是 18（字符口径，后缀全是 ASCII，字符数等于字节数）。`substr` 从第 18 个字符起，正好是 15 个汉字的全部。
5. 回拼后缀，最终 62 字节、32 字符。

如果第 3 步换成"按字节 `substr` 裁 46 字节"，就会把第 16 个汉字切成 1 字节的残片，得到一个非法 UTF-8 序列——PostgreSQL 在把它写进目录时要么拒绝要么替换成乱码。**类型转换替我们避开了这个坑，而且是自动的。**

### 第九步：从 4.5.1 到 5.0.0 的那次改写

这一页最值得记住的事实是：**当前实现是 5.0.0 才有的，之前的版本按字符算预算**。4.5.x 的写法是纯算术：

```
IF char_length(p_object_name) + char_length(p_suffix) >= 61 THEN
    v_new_length := 61 - char_length(p_suffix);
    v_new_name := substring(p_object_name from 1 for v_new_length) || '_p' || p_suffix;
```

三处问题叠在一起：`char_length` 数的是字符而不是字节；常数 `61` 是"63 减去 `_p` 两个字节"手算出来的，`NAMEDATALEN` 一变就错；`>=` 与 `61` 的组合在恰好卡边界时也会多裁一个字符。对纯 ASCII 表名这些偏差都碰不到，对中文或长名就会漏判——**漏判的后果不是报错，是后缀被解析器截掉**。

5.0.0 把这段算术整体换成了 `::name` 探测加反向拼接，顺手把 `_p` 从"拼接时插入"改成"合进 `v_suffix`"。这次改写没有改接口（三个参数没变），也没有改文档承诺（后缀仍然保证完整），改的是**判断依据**：从"人算的常数"变成"类型系统的事实"。

同一时期还有一处与长度无关的变更值得并排放：`SECURITY DEFINER` 一直挂到这个函数上（理由是它被触发器函数调用，作者不想破坏老安装），到 5.2.0 才摘掉，改成普通 `IMMUTABLE` 函数。摘掉的依据写在注释里——它是纯字符串函数，不读任何需要提权的东西。

### 第十步：超限之后，下游拿到的名字是什么

名字被裁短会产生三种下游后果，都不是"报错"，而是"看起来正常"：

1. **建表用的是裁过的名字**。`CREATE TABLE %I.%I` 里的 `%I` 不做长度检查，真正的截断发生在解析器的 `truncate_identifier`，而且它会发一条 `NOTICE: identifier ... will be truncated`。也就是说：函数已经裁过一次，解析器还可能再裁一次——正常情况下第二次什么都不做，因为函数保证 ≤ 上限；只有"后缀自身超长"那条路径会让解析器接手。
2. **反推与建表必须算出同一个名字**。`show_partition_name` 用同一套参数（父名、`to_char` 出来的后缀、`TRUE`）调同一个函数，所以两侧结果逐字相同。这条一致性是硬需求：`run_maintenance` 先问"下一个子表叫什么"，再拿这个名字去 `pg_class` 里查，任何偏差都会让维护以为子表不存在而反复重试。
3. **撞名变成静默跳过**。`create_partition_id` / `create_partition_time` 的存在性检查只按 `(nspname, relname)` 查，不看 `relpartbound`。两个分区集算出了同一个子表名时，后者的检查会命中前者的表，于是 `CONTINUE`——不建表、不报错、不告警。那个区间的数据继续留在默认分区里，直到有人跑 `check_default`。

<figure class="wiki-viz" data-viz="pgpartman-name-length-diff" data-kind="state-diff" data-title="截断前后同一条名字的字节构成：父名被削、_p 与后缀整体后移，总量压回上限"></figure>

## 一次操作里数据怎么变

拿一张父表 `event_stream_for_analytics_pipeline_archive`（44 字符 / 44 字节）建日分区集，把 `create_partition_time` 的一轮补建摊开看：

| 步 | 谁在动 | 输入 | `v_suffix` | `v_partition_name` | 字节 |
|---|---|---|---|---|---|
| 0 | 起点 | —— | —— | 建集前无子表 | —— |
| 1 | `calculate_time_partition_info` | 间隔 `1 day` | —— | `datetime_string` = `YYYYMMDD` | 8 |
| 2 | `create_partition_time` | `v_time` | `_p20240101` | `父名_p20240101` | 54 |
| 3 | 同上（下一轮，改成小时分区） | 间隔 `1 hour` | `_p20240101_0000` | `父名_p20240101_0000` | 61 |
| 4 | 同上（间隔再细到秒） | `_p20240101_000000` | 17 | 乐观拼接 61 字节 → 未超，原样返回 | 61 |
| 5 | 父名换成 60 字符的长名 | `_p20240101_000000` | 17 | 拼接 77 字节 → 超限 → 反向裁 → `父名前 46 字节_p20240101_000000` | 63 |
| 6 | `show_partition_name` | 某个时间值 | 同一步算出的后缀 | 与第 5 步**逐字相同** | 63 |
| 7 | `run_maintenance` | 拿第 6 步的名字查目录 | —— | 命中则跳过，不命中则补建 | —— |

四点值得留意。

**第一，第 4 步与第 5 步之间没有"渐变"，只有"跳变"。** 父名从 44 字节长到 60 字节，第 4 步还是恒等映射，第 5 步立刻进入裁剪分支。也就是说：**任何一次父名长度的小改动都可能让一批子表的命名规则整体切换**，从 `父名_p后缀` 变成 `父名前缀_p后缀`。切过去之后旧子表还在，名字形态却不同了——这正是文档里"长名相似的多个分区集可能撞名"的来源。

**第二，第 5 步的 63 字节里，有 1 到 2 个字节是"用不上"的。** 父名可裁 46 字节，`pg_mbcliplen` 只会停在字符边界上；若父名是多字节字符，实际用到 45 或 44 字节。所以"刚好 63"这件事只在纯 ASCII 父名上成立。

**第三，第 6 步的一致性靠的是"同一个函数 + 同一套入参"，不是靠约定。** 两侧都算 `to_char(时间, v_datetime_string)`，都传 `TRUE`，都走这 44 行。任何一侧单独改（比如为了"更好看"在别处直接字符串拼接）都会让维护与建表分叉。

**第四，第 7 步是撞名的暴露点，但它不报错。** 如果第 5 步的超长父名与另一个分区集的父名共享 63 字节前缀，`run_maintenance` 会认为子表已经存在而跳过，数据继续进默认分区。发现它的手段不是看日志，是跑 `check_default` 看默认分区行数。

### 为什么不用哈希后缀来避免撞名

一个自然的想法：超限时把父名替换成它的哈希（比如前 8 字节），后缀完整保留，名字既不超限也不会撞。pg_partman 没这么做，因为**名字要给人读**。分区表的运维场景里，人要在 `\dt` 列表里一眼认出"这是哪张表、哪段时间"，哈希前缀把这条信息彻底抹掉。当前做法保留了父名的**前缀**（业务域、账本名通常在开头），砍掉的是尾部的修饰词——这是"可读性优先于唯一性"的取舍。

### 为什么不把上限做成参数

三个参数里没有"最大长度"。函数从 `::name` 转换里问上限，调用方也就没法把它调小或调大。想调大只能重编译 PostgreSQL（`NAMEDATALEN` 是编译期常量，改它会让目录格式与二进制协议全变）——这已经超出扩展的能力范围。把上限固定成"运行时事实"而不是"配置项"，避免了"配置写 100 但数据库只认 63"这种更糟的分叉。

## 关键取舍

### 取舍一：截父名而不是截后缀

代价是**父名的可辨识度随规模下降**。`event_stream_for_analytics_pipeline_archive_p20240101` 与 `event_stream_for_analytics_pipeline_archive_p20240102` 在后缀之外完全一样，这是好事；但两张不同业务的长表如果前缀也相似，它们的子表名会被裁成同一个串，直接撞名。文档只能建议"被分区的表名尽量短"，没有代码层面的检测。

反过来（截后缀、保父名）会怎样：PostgreSQL 自己就是这个行为，蠢在"子表身份丢失"——所有子表变成同一个名字前缀，`pg_class` 里一片同名前缀的表，`ATTACH` 时按名字找不到对应边界。**保后缀是唯一能让"名字 → 区间"这个反推成立的选择。**

### 取舍二：用 `::name` 探测，不用常数

代价是**每次超限都要做两次类型转换**，且"上限是多少"在代码里不可见——读代码的人必须知道 `name` 是 63 字节类型才能理解这句比较。调试时也没法 `RAISE` 出一个数字来看预算用了多少，只能自己算。

换成硬编码 63 会怎样：代码更直白，`63 - length(suffix)` 一眼就懂。但 `NAMEDATALEN` 一旦在编译期被调大（社区有 128 的补丁分支），硬编码 63 会让函数在明明还有空间时就开始截断——**表现为"名字莫名变短"，而不是报错**。参考 `namerecv` 的写法就知道，PostgreSQL 自己连错误消息里的 `%d` 都用 `NAMEDATALEN` 而不是字面量。

### 取舍三：`IMMUTABLE` 而不是 `STABLE`

代价是**它不能依赖任何目录信息**，包括"当前 schema 里已有哪些名字"。于是它无法做撞名检测，也无法根据实际存在的对象调整策略。收益是它能在常量折叠、表达式索引、`CHECK` 约束里使用，且不产生任何快照开销——对一个在补建循环里每张子表调用一次的函数来说，这个开销差别是可测的。

### 取舍四：先拼再试，不做前置预算

代价是**超限路径要做三次字符串操作**（拼接、反向拼接、`substr` 回拼），而"先算长度再决定怎么拼"只需要一次。收益是没超限时只做一次拼接——线上绝大多数情况走这条路。而且"算预算"本身就得先知道上限，又绕回了取舍二。

对一个"每次维护最多调用几十次、每次几十纳秒"的函数来说，这个优化方向其实无关性能，**真正的动机是让正确路径（不截断）的代码最短**：一行拼接，谁读都不会错。

## 边界与常见误解

**误解一：以为上限是 63 个字符。** 是 63 **字节**（`NAMEDATALEN - 1`，默认 `NAMEDATALEN = 64`）。UTF-8 下一个汉字 3 字节，所以中文父名的可用长度是英文的三分之一。文档里那句"63 bytes (NOT characters)"是全篇最容易被跳过的括号。

**误解二：以为超长会报错。** 三条路径都不报错：`::name` 强转静默截断（`namein` 直接 `pg_mbcliplen`）；SQL 解析器截断标识符时只发 `NOTICE`；`format('%I')` 根本不检查长度。只有二进制协议路径（`namerecv`）会 `ERROR: identifier too long`——而 pg_partman 全程走文本。**"建表成功"不等于"名字如你所愿"。**

**误解三：以为后缀可能被截。** 正常情况下不会：后缀在裁剪时被挪到字符串最前面，裁剪发生在它后面。唯一的例外是**后缀自身 ≥63 字节**——此时先拼再截会把后缀自己截短，`substr` 取到空串，函数返回超长后缀本身，最后由解析器截断（这次被截的就是后缀了）。分区后缀最长 17 字节，够不到这条路径；`apply_constraints` 的 `'_' || 列名` 理论上能到 64 字节。

**误解四：以为 `_p` 是后缀的一部分（比如后缀本来就写成 `_p20240101`）。** 不是。调用方传的后缀是 `20240101`（`to_char` 的产物）或 `1000`（`v_id::text`），`_p` 是函数在 `p_table_partition` 为真时补的，并且**被合进 `v_suffix` 一起保护**。默认分区与模板表传 `FALSE`，所以它们的名字里没有 `_p`——`id_taptest_table_default` 就是证据。

**误解五：以为默认分区的名字是 `父名_p_default`。** 是 `父名_default`。`create_partition` 调它时显式给了 `p_table_partition := FALSE`，因为默认分区不覆盖任何具体区间，不需要那个"我是区间子表"的标记。

**误解六：以为撞名会报错。** 不会。`create_partition_*` 的存在性检查只看 `(nspname, relname)`，撞上就 `CONTINUE`。于是"两个长名相似的分区集共享 63 字节前缀"这件事的表现是：后建的那个分区集**悄悄少了一批子表**，数据持续落进默认分区。1.4.0 的 CHANGELOG 对同类问题写过一句警告：老版本升级后可能出现重复的子表、函数与触发器。

**误解七：以为函数对任何输入都返回合法名字。** 两个反例：后缀 ≥63 字节时返回可能超长；`p_table_partition` 为真但后缀为空时直接 `RAISE EXCEPTION`（`NULLIF(p_suffix, '')` 把空串也当缺失）。它是个"尽力而为"的裁剪器，不是"保证合法"的校验器。

**误解八：以为模板表名也会保后缀。** 不会。模板表走的是普通路径（`p_table_partition` 为假），截断发生在**尾部**，被砍的是父名末尾。所以 `template_public_<长父名>` 在超限时丢掉的是父名的后半段——两个父名共享前半段时，模板表名会撞在一起，而 `create_partition` 用的是 `CREATE TABLE IF NOT EXISTS`，撞上就**静默复用**已有的模板表，两个分区集共享同一份模板属性。

**误解九：以为这个函数只在建表时用。** 反推、回填、约束三条路径都在用：`show_partition_name` 用它算"某个值该在哪张子表"（名字必须与建表侧逐字一致），`partition_data_time/id` 用它算回填目标表，`apply_constraints` 用它拼约束名。**命名逻辑只有这一处实现**，改它等于同时改建表、反推、回填、约束四条路径的名字。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `sql/functions/check_name_length.sql` | `check_name_length` | 44 行函数体：入口校验、后缀合成、乐观探测、反向裁剪 |
| `sql/functions/check_name_length.sql` | `p_table_partition` | 决定要不要插 `_p`，也决定"空后缀"是否合法 |
| `sql/functions/check_name_length.sql` | `v_suffix` | `_p` 与调用方后缀的合成体，裁剪时被整体保护 |
| `sql/functions/check_name_length.sql` | `v_new_name` | 乐观拼接与反向截断复用的同一个变量 |
| `sql/functions/create_partition_time.sql` | `v_partition_suffix` | `to_char(v_time, v_datetime_string)` 的产物，8 或 15 字符 |
| `sql/functions/create_partition_time.sql` | `v_partition_name` | 拼进 `CREATE TABLE` 与 `ATTACH PARTITION` 的名字 |
| `sql/functions/create_partition_time.sql` | `v_datetime_string` | 后缀长度的源头，由间隔是否小于一天决定 |
| `sql/functions/create_partition_id.sql` | `v_id` | 数字后缀的来源，位数随 ID 增长而变长 |
| `sql/functions/create_partition_id.sql` | `v_partition_name` | 数字版子表名，与时间版共用同一个裁剪函数 |
| `sql/functions/create_partition.sql` | `v_template_tablename` | 唯一走"前缀 + 无后缀"形态的名字 |
| `sql/functions/create_partition.sql` | `v_default_partition` | 唯一用 `p_table_partition := FALSE` 的子表名 |
| `sql/functions/show_partition_name.sql` | `partition_table` | 由值反推的名字，必须与建表侧逐字相同 |
| `sql/functions/show_partition_name.sql` | `suffix_timestamp` | 反推得到的时间后缀取值点 |
| `sql/functions/apply_constraints.sql` | `v_constraint_name` | 后缀保护服务于"让列名留在末尾、避免撞名" |
| `sql/functions/apply_constraints.sql` | `v_existing_constraint_name` | 按 `partmanconstr_%` 反查，前缀必须存活 |
| `sql/functions/calculate_time_partition_info.sql` | `datetime_string` | `YYYYMMDD` 或 `YYYYMMDD_HH24MISS`，后缀长度的来源 |

## 参考

- [pg_partman 源码仓库](https://github.com/pgpartman/pg_partman)：`sql/functions/check_name_length.sql` 是全文出处，44 行里包含了入口校验、后缀合成、乐观探测与反向裁剪。
- [pg_partman 官方文档](https://github.com/pgpartman/pg_partman/blob/main/doc/pg_partman.md)：`Naming Length Limits` 一节明写"63 bytes (NOT characters)"，并说明数字分区下后缀会随时间变长。
- [PostgreSQL 文档：SQL 语法与标识符长度](https://www.postgresql.org/docs/current/sql-syntax-lexical.html)：标识符被截断到 `NAMEDATALEN - 1` 字节，超长时发出 `NOTICE` 而不是错误。
- [PostgreSQL 文档：`format` 函数](https://www.postgresql.org/docs/current/functions-string.html)：`%s` 对 NULL 参数的渲染规则，解释了 `CASE` 缺 `ELSE` 时后缀为什么仍能拼出来。
- [PostgreSQL 源码 `src/backend/utils/adt/name.c`](https://github.com/postgres/postgres/blob/master/src/backend/utils/adt/name.c)：`namein` 的 `pg_mbcliplen` 截断与 `namerecv` 的报错行为，是"静默截断 vs 硬错误"两条路径的分界。
- [pg_partman CHANGELOG](https://github.com/pgpartman/pg_partman/blob/main/CHANGELOG.md)：1.4.0 记录了"保证分区后缀"的首次实现与其后遗警告，5.0.0 与 5.2.0 记录了本函数的两次重写。

## 与主核 / AI 的关系

主核没有"对象名有长度上限"这种约束——它的标识符是内核解析器的事，账本层的键通常被当作不定长字符串处理。对照这一页，五条工程启示：

1. **长度上限要问类型系统，不要问常量。** `::name` 比较那一行让函数在 `NAMEDATALEN` 变更时自动适配，代价是可读性。给 agent 设计"截断到某个外部系统上限"的工具时，上限应该来自那个系统的权威接口（类型、schema、响应头），而不是抄一个数字到代码里——抄来的数字在对端升级那天会变成静默错误。
2. **截断必须按语义重要性排序，而不是按位置。** 从末尾截是默认行为，也是最坏行为，因为标识符的末尾往往是最有区分度的部分（时间戳、ID、版本）。设计任何"名称预算"逻辑前先回答一个问题：**这段字符串里哪一段丢了就失去身份？** 然后把它保护起来、让别的部分先死。
3. **区分"静默截断"与"硬失败"两条路径，并明确选哪条。** 同一个 `name` 类型，文本转换静默截断、二进制协议硬报错。选静默截断的前提是**上游已经算好了长度**——pg_partman 正是这么分工的：函数负责裁，解析器负责兜底。反过来，如果上游什么都没算就把长名丢给解析器，静默截断就是事故。
4. **多字节环境下，"字符"与"字节"两个单位必须各管一段，不能互相换算。** 这里的做法是：裁字节用类型转换（它知道字符边界），裁字符用 `substr`（它按字符计数）。反面教材是 4.5.x 的 `char_length` + 硬编码 `61`——对 ASCII 永远对，对中文永远错，而且错得无声。
5. **"名字"是一条跨四个函数的隐式契约，必须有唯一出处。** 建表、反推、回填、约束四条路径都调同一个函数，任何一处图省事直接字符串拼接，都会让"名字 → 区间"的对应关系分叉，且症状是"维护反复重试、数据落进默认表"。给 agent 拆模块时，"拼名字"这类看似琐碎的逻辑最容易被复制到各处——它应该被收敛成一个可单测的纯函数。
