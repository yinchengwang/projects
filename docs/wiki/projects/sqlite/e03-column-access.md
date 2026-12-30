---
project: sqlite
feature: column-access
page_type: feature
schema_version: 2
refs:
  - path: src/vdbeapi.c
    symbols: [sqlite3_column_int, sqlite3_column_text, sqlite3_column_type, sqlite3_column_blob]
---

# 结果列读取

<figure class="wiki-viz" data-viz="sqlite-e03-column-access" data-kind="flow-chart" data-title="SQLite 结果列读取：columnMem、类型转换与 column_bytes"></figure>

## 一句话职责

把结果行里已经算好的寄存器值，按调用方给的列号取出来，并按调用方要的格式（整数 / 文本 / 浮点 / Blob）做就地类型转换——`src/vdbeapi.c` 的 `sqlite3_column_int`、`sqlite3_column_text`、`sqlite3_column_type`、`sqlite3_column_blob` 是这条窄门上的四个入口。

## 先讲个场景

sqlite3_step 返回 SQLITE_ROW 之后，应用用 sqlite3_column_int、sqlite3_column_text 等把这一行的列值取出来。这是一个两段式协议：虚拟机在 OP_ResultRow 处把结果行寄存器区的首地址记到 pResultRow 并返回 ROW；然后调用方按列号调 column_* 系列，把寄存器槽里的 Mem 按需求转换成整数、文本或 Blob。

场景一：SELECT 3.14 AS x，sqlite3_column_text(st,0) 得到 "3.14"，紧接着 sqlite3_column_int(st,0) 得到 3 —— 同一个 Mem 被就地转换，第二次读看到的就是转换后的类型。

场景二：取一个 NULL 列。column_text 返回 NULL，column_int 返回 0，column_bytes 返回 0，column_type 返回 SQLITE_NULL —— 全部不报错，因为类型转换并不失败。

这一页讲三件事：两段式协议怎么约定（机制）、columnMem 与类型转换（实现）、以及返回指针的生命周期（取舍）。

### 为什么列读取要分两步

因为虚拟机的一次 step 可能返回很多行：每次 OP_ResultRow 停下来把控制权交回调用方，调用方读完列后再 step 继续。虚拟机内部并不保存一个「当前行」的独立副本 —— 结果行就是寄存器区里的一段 Mem，column_* 直接读它们。MM 这种「寄存器即结果」的设计省掉了拷贝，但也决定了返回指针的生命周期只在当前行有效。

### 类型是懒转换的

SQLite 的值只带一个存储类型：INTEGER、REAL、TEXT、BLOB 或 NULL。column_* 不做类型校验，只是按请求转换：文本 "3.14" 当 int 读就是 3，整数 42 当 text 读就是 "42"。转换结果会写回 Mem 的类型 —— 所以反复用不同方式读同一列，看到的是同一份数据在不同类型下的样子。

## 数据结构长什么样

相关的结构、字段与常量：

- **Vdbe 上的字段**：pResultRow（结果行寄存器区首址）、nResColumn（结果列数）、azColName（列名数组）、pResultSet 等；apVal 是寄存器槽的 Mem 数组。
- **Mem 类型标志**：MEM_Null、MEM_Int、MEM_Real、MEM_Str、MEM_Blob、MEM_IntReal 等，sqlite3_column_type 只映射出五个对外的列类型。
- **返回码**：SQLITE_ROW=100、SQLITE_DONE=101；只有 ROW 状态才能用 column_*。
- **列名相关**：sqlite3_column_name / decltype / table_name / origin_name / database_name，读的都是 prepare 时生成的数组；origin_name 在 TABLE_HAS_COLNAME 未置位时返回 NULL。
- **nullMem**：静态的全零 Mem 槽，columnMem 在 pStmt 无效或状态不对时返回它（安全读，不崩溃）。
- **编码**：sqlite3_column_text 返回 UTF-8；column_text16 返回 UTF-16（主机字节序）。

### Mem 的类型标志与联合值

Mem 是 VDBE 的通用值槽：flags 记录类型（MEM_Int/MEM_Real/MEM_Str/MEM_Blob/MEM_Null 等），u 联合里放 int64、double 或字符串指针与长度（n、z、zMalloc）。列读取的转换就是对标志与联合值的改写入：value_int 把 TEXT 当数字解析并把结果写回整数，value_text 把整数转成字符串并写入缓冲区。

### 结果行寄存器与列数

Vdbe 的 apVal 是寄存器槽数组；结果行的第 i 列是 p->apVal[p->iResult + i …]（具体偏移由 OP_ResultRow 记下的 pResultRow 起算）。nResColumn 是列数；azColName 是每个列名的字符串，由 prepare 阶段生成 —— 在 SELECT 表达式与源表列的映射中确定。

### 列名类接口的四个数组

sqlite3_column_name 读 azColName；sqlite3_column_table_name 读 zTableName 一类数组；sqlite3_column_origin_name 读原始的列名数组；sqlite3_column_database_name 读库名数组。这些数组只在 prepare 完成之后才完成填写 —— 用它们前语句必须已 prepare 成功。

### 返回码与状态

sqlite3_column_* 只在语句处于「有一行可取」的状态（sqlite3_step 刚返回 SQLITE_ROW）时才有意义；sqlite3_data_count 报告某列是否有值。若语句被 reset 或 finalize 后还读列，columnMem 的检查会返回 nullMem，读到的是 0 而不是崩溃。

### 一个结果行在寄存器区里的样子

OP_ResultRow 的参数是结果行里第一个寄存器的编号与列数；它把 pResultRow 指向 apVal 中那一段的起点，然后按列依次把值摆好。列 i 的 Mem 就是 apVal[p->iResultSet + i] 这样的下标。这意味着列读取读取的是虚拟机寄存器区的活内存 —— 不是拷贝，也没有独立的「行」对象。

### nullMem 与状态检查

nullMem 是 static Mem 结构，flags 为 MEM_Null，值全零。columnMem 的检查有三道：pStmt 非空、pStmt->pVm 非空（语句还活着）、i 在 [0, nResColumn) 内；任一不过就返回 nullMem。因此 sqlite3_column_int(NULL, 5) 也返回 0 而不是崩溃 —— 这是 C API 的容错约定。

### 为什么要区分 column_text 与 column_text16

列读取提供两套文本接口：sqlite3_column_text 返回 UTF-8，sqlite3_column_text16 返回 UTF-16（主机本机序）。两者读的是同一个 Mem，调用哪个会决定 Mem 被转成哪种编码 —— 之后 column_bytes 统计的也是该编码下的长度。所以文本编码不仅是输出格式，还会改变「状态」。

## 一次操作里数据怎么变

**一次 sqlite3_column_int(pStmt, i)**：① pStmt 为 NULL 或状态不对时，columnMem 返回静态 nullMem；② columnMem(pStmt, i) 取第 i 个 Mem 槽（越界同样得 NULL 槽）；③ sqlite3_value_int(mem) 把槽值转成 int（文本按前缀截断，浮点截断取整）；④ columnMallocFailure(pStmt)：若 pStmt->mallocFailed 置位，调 sqlite3Error 设为 SQLITE_NOMEM；⑤ 返回 int。

**一次 sqlite3_column_text**：同上，只是第 ③ 步换成 sqlite3_value_text(mem)，返回指向 Mem 内缓冲区的指针。

**一次 sqlite3_column_bytes**：sqlite3_value_bytes(mem)，按当前编码统计字节数（TEXT 时是 UTF-8 长度）。

**一次 sqlite3_column_blob**：sqlite3_value_blob(mem)，文本参数时回退到 value_text 的字节。

### 一次 columnMem 的边界检查

columnMem(pStmt, i)：如果 pStmt 为 NULL 或 pStmt->pVm==NULL（语句已 finalize），返回内部静态 nullMem；如果 i 越界（<0 或 >= nResColumn），同样返回 nullMem。因此 column_* 系列可以安全地在错误状态下调用。这种「失败返回空槽」的设计是 C API 一贯的容错风格 —— 不抛错、只给零值。

### 一次 value_text 的转换细节

sqlite3_column_text(st, i) = sqlite3_value_text(columnMem(st,i))：value_text 会把 Mem 转成 UTF-8 TEXT。转换流程是：若已是 TEXT 直接返回；是 INTEGER/REAL 先格式化（走 sqlite3VdbeMemIntegerize 之类）；是 BLOB 或带编码的文本先换编码。转换后的字符串缓冲区由 Mem 自己的 zMalloc 持有 —— 下一次转换或行结束时被释放。

### 一次 column_bytes 的编码相关性

sqlite3_column_bytes 返回当前编码下的字节数（不转换成 UTF-8，除非之前调过 text）。column_bytes16 返回 UTF-16 下的字节数。调用这两个的顺序影响结果 —— 这正是文档提醒「先取 text 再取 bytes」的原因：先 text 会把 Mem 转成 UTF-8，之后 bytes 才是 UTF-8 的长度；反过来的话取的是转换前的编码。

### 一次 column_table_name 的数组来源

sqlite3_column_table_name 返回的是 prepare 阶段给每列生成的「表名」数组（zTableName 一类）；sqlite3_column_origin_name 返回的是原始列名数组（若该列是表达式，则为 NULL）；sqlite3_column_database_name 是库名。这些名字在 SELECT 编译时就被确定，存在 Vdbe 的若干 char** 成员上 —— 数据读取时只做数组下标。

### 一次 step 之后的列数变化

sqlite3_column_count 报告 RESULT 列的个数，这个数在 prepare 时定死；sqlite3_data_count 在 ROW 状态下与它相同，其他状态下返回 0。列数不变的保证来自「一条语句的投影是不变的」：UNION 的列数、CTE 的列数都在编译期算出。

### 一次 column_value 的用途

sqlite3_column_value 返回 Mem 指针本身，而不是转换后的值。它的约定是：返回的指针只能交给 sqlite3_value_* 接口读，不能假设其他用法；调用方若需并发读，要先持有互斥量。列读取的其他接口都要求单线程内使用，column_value 则是为「把值带出锁外」设计的。

## 边界与常见误解

- **以为 column_* 得到的指针可以一直用**：返回的指针在下次 step、reset 或 finalize 前有效，类型转换还可能改变它指向的缓冲，调用方应先拷走。
- **以为越界列号会报错**：columnMem 返回 NULL 槽，value_int 给出 0，不报错。
- **以为 column_type 是 SQL 层类型**：它给出 SQLITE_INTEGER/FLOAT/TEXT/BLOB/NULL 五类之一。
- **以为 NULL 列会让 column_text 报错**：返回 NULL 指针，不报错。
- **以为 column_bytes 与 column_text 的顺序无关紧要**：先 text 后 bytes 统计 utf8 长度；反过来可能触发编码转换改变结果。
- **以为 column_* 可以在多线程里安全并发读**：它们不加锁；要并发读须先用 sqlite3_column_value 取 Mem 指针并持有互斥后再读。
- **以为 column_value 返回的 Mem 是拷贝**：它返回的是内部指针 —— 别在释放语句后继续用。
- **以为 column_int 会吞掉 malloc 失败**：columnMallocFailure 会把 pStmt 的错误码设成 SQLITE_NOMEM。

### 指针失效的两个时刻

一次 sqlite3_column_text 返回的指针有两种失效情形：下一行（再次 step/reset）时寄存器槽被复用；同一行内再调一次会转换的 column_* 时，Mem 的缓冲区可能被重新分配。所以文档要求调用方立刻复制。另外 sqlite3_column_value 返回的 Mem* 在多线程下要用 sqlite3_mutex 保护住再读（不能解锁后再解引用它）。

## 机制是什么

SQLite 的「结果行读取」是一个**两段式**协议。

**第一段（产生行）**：虚拟机执行到 `src/vdbe.c` 的 `OP_ResultRow` 操作码时，把结果行寄存器区的首地址记到 `p->pResultRow`（语句对象上的一个指针），把 `rc` 置为 `SQLITE_ROW` 后跳转到 `vdbe_return` 退出虚拟机。调用方拿到的 `SQLITE_ROW` 就意味着「有一行可取」。

**第二段（取列）**：调用方在同一行上按列号 `i`（从 0 开始）调用 `sqlite3_column_*` 系列。这四个函数在 `src/vdbeapi.c` 里的函数体都极短，形状完全一致：

```c
int sqlite3_column_int(sqlite3_stmt *pStmt, int i){
  int val = sqlite3_value_int( columnMem(pStmt,i) );
  columnMallocFailure(pStmt);
  return val;
}
```

也就是说，**每个 `sqlite3_column_XXX` 都是三步**：

1. 调 `columnMem(pStmt, i)` 拿到这一列对应的 `Mem *`（寄存器槽）。
2. 把 `Mem *` 交给对应的 `sqlite3_value_XXX` 做取值与类型转换。
3. 调 `columnMallocFailure(pStmt)` 处理「转换过程中可能发生的内存分配失败」。

`sqlite3_column_text` 调 `sqlite3_value_text`，`sqlite3_column_blob` 调 `sqlite3_value_blob`，`sqlite3_column_type` 调 `sqlite3_value_type`，`sqlite3_column_int` 调 `sqlite3_value_int`。

**关键点：`sqlite3_column_*` 不做「选列」这件事，它做的是「按类型转换着取」。** 同一个 `Mem` 里可能同时存着数值表示和文本表示（`src/vdbeInt.h` 的 `MEM_Str` 标志可以与 `MEM_Int` / `MEM_Real` / `MEM_IntReal` 共存），取哪种表示由调用方调哪个函数决定，转换是**就地**发生的——改的是寄存器本身。

**类型的两套概念**需要分清：

- `sqlite3_column_type` 返回**存储类型**（storage class），取值来自 `src/sqlite.h.in` 的 `SQLITE_INTEGER`（1）、`SQLITE_FLOAT`（2）、`SQLITE_TEXT`（3）、`SQLITE_BLOB`（4）、`SQLITE_NULL`（5）。
- `sqlite3_column_int` / `sqlite3_column_text` 等返回的是**按请求格式转换后的值**，转换后的实际存储类型**不保证**与转换前一致。

**边界**：本机制不负责列的类型定义（类型亲和性、声明类型），那是 C03 的领域；也不负责参数绑定（`sqlite3_bind_*`），那是 E04 的领域。列的值本身由虚拟机算好放在寄存器里，本机制只负责「取出来 + 转换」。

## 怎么实现的

### `columnMem`：唯一的列定位入口

`columnMem` 是 `src/vdbeapi.c` 里的静态函数，四个 `sqlite3_column_XXX` 都走它：

```c
static Mem *columnMem(sqlite3_stmt *pStmt, int i){
  Vdbe *pVm;
  Mem *pOut;

  pVm = (Vdbe *)pStmt;
  if( pVm==0 ) return (Mem*)columnNullValue();
  assert( pVm->db );
  sqlite3_mutex_enter(pVm->db->mutex);
  if( pVm->pResultRow!=0 && i<pVm->nResColumn && i>=0 ){
    pOut = &pVm->pResultRow[i];
  }else{
    sqlite3Error(pVm->db, SQLITE_RANGE);
    pOut = (Mem*)columnNullValue();
  }
  return pOut;
}
```

逐条拆开：

- **语句为空**：`pVm==0` 时返回 `columnNullValue()` 指向的静态 NULL 值对象，不报错。
- **加锁**：`sqlite3_mutex_enter(pVm->db->mutex)`，持连接互斥锁。这保证与 `sqlite3_step` 的执行不并发。
- **正常路径的三个条件**：`pVm->pResultRow!=0`（当前确实有一行结果）、`i<pVm->nResColumn`（列号小于结果列数）、`i>=0`（列号非负）。三者同时成立才返回 `&pVm->pResultRow[i]`。`nResColumn` 是结果列数，取值可由 `sqlite3_column_count` 读到——它的实现就是 `return pVm->nResColumn;`。
- **越界路径**：任一条件不成立就调 `sqlite3Error(pVm->db, SQLITE_RANGE)`。`sqlite3Error`（`src/util.c`）置 `db->errCode = err_code`，并调 `sqlite3ErrorFinish` 清掉旧错误消息；随后返回 `columnNullValue()`——**越界时读到的是 NULL 值，不是崩溃，但连接上的错误码已被置为 `SQLITE_RANGE`**。

`columnNullValue`（`src/vdbeapi.c`）返回指向一个静态 `Mem` 的指针，该 `Mem` 的 `flags` 置为 `MEM_Null`、`z` 置 0、`n` 置 0。源码注释说明用静态对象而不是局部变量，是因为 `Mem` 结构体含 `i64` 成员，在 x86 等某些架构上局部变量可能未对齐，而静态对象能保证对齐。

### `sqlite3_value_type`：把 `Mem` 标志翻译成存储类型

`sqlite3_value_type`（`src/vdbeapi.c`）不读数据，只读 `Mem` 的 `flags`：

```c
int sqlite3_value_type(sqlite3_value* pVal){
  static const u8 aType[] = { ... };
  ...
  return aType[pVal->flags&MEM_AffMask];
}
```

`aType` 是一张 64 项的查表数组，索引是 `pVal->flags & MEM_AffMask`。`MEM_AffMask` 定义在 `src/vdbeInt.h`，值为 `0x003f`（注释写「Mask of affinity bits」），它覆盖了 `MEM_Null`（0x0001）、`MEM_Str`（0x0002）、`MEM_Int`（0x0004）、`MEM_Real`（0x0008）、`MEM_Blob`（0x0010）、`MEM_IntReal`（0x0020）这六个类型位。

查表把标志组合映射到 5 个存储类型码，例如：

- `0x00` → `SQLITE_BLOB`（注释标注「not possible」）
- `0x01` → `SQLITE_NULL`
- `0x02` → `SQLITE_TEXT`
- `0x04` → `SQLITE_INTEGER`
- `0x08` → `SQLITE_FLOAT`
- `0x06`（INTEGER + TEXT）→ `SQLITE_INTEGER`
- `0x0a`（FLOAT + TEXT）→ `SQLITE_FLOAT`
- `0x20` → `SQLITE_FLOAT`（注释标注「INTREAL」）
- `0x10` → `SQLITE_BLOB`

表里那些注释为「not possible」的槽位统一填 `SQLITE_NULL`——它们是留给未来标志组合的占位。

`sqlite3_value_type` 在 `SQLITE_DEBUG` 编译下还有一段交叉校验：它按 `MEM_Null` / `(MEM_Real|MEM_IntReal)` / `MEM_Int` / `MEM_Str` 的顺序独立推导一遍 `eType`，然后断言 `eType == aType[pVal->flags&MEM_AffMask]`。也就是说**查表法与直接判断法在调试构建下必须一致**。

### `sqlite3_column_int` → `sqlite3_value_int` → `sqlite3VdbeIntValue`

`sqlite3_column_int` 拿 `Mem *` 后调 `sqlite3_value_int`，后者是：

```c
int sqlite3_value_int(sqlite3_value *pVal){
  return (int)sqlite3VdbeIntValue((Mem*)pVal);
}
```

注意这里是 `(int)` 截断——`sqlite3_column_int` 返回 32 位整数，超出范围的值被截断；需要完整 64 位必须用 `sqlite3_column_int64`。

`sqlite3VdbeIntValue`（`src/vdbemem.c`）是真正的取值逻辑：

```c
i64 sqlite3VdbeIntValue(const Mem *pMem){
  ...
  flags = pMem->flags;
  if( flags & (MEM_Int|MEM_IntReal) ){
    return pMem->u.i;
  }else if( flags & MEM_Real ){
    return sqlite3RealToI64(pMem->u.r);
  }else if( (flags & (MEM_Str|MEM_Blob))!=0 && pMem->z!=0 ){
    return memIntValue(pMem);
  }else{
    return 0;
  }
}
```

四条分支：

1. `MEM_Int` 或 `MEM_IntReal`：直接取 `pMem->u.i`。
2. `MEM_Real`：调 `sqlite3RealToI64` 把双精度浮点转成 64 位整数（截断而非四舍五入）。
3. `MEM_Str` 或 `MEM_Blob` 且 `pMem->z!=0`：调 `memIntValue(pMem)`。`memIntValue`（`src/vdbemem.c`）调 `sqlite3Atoi64(pMem->z, &value, pMem->n, pMem->enc)` 做字符串到整数的解析。**这一分支会修改 `Mem` 的编码**——`sqlite3VdbeIntValue` 的注释明确写着「If pMem represents a string value, its encoding might be changed」。
4. 其余（NULL 等）：返回 0。

`sqlite3VdbeIntValue` 的函数体注释给出了语义摘要：整数原样返回；浮点返回整数部分；字符串或 Blob 尝试转成整数；SQL NULL 返回 0。

### `sqlite3_column_text` → `sqlite3_value_text` → `sqlite3ValueText` → `valueToText`

`sqlite3_column_text` 调 `sqlite3_value_text`，后者是：

```c
const unsigned char *sqlite3_value_text(sqlite3_value *pVal){
  return (const unsigned char *)sqlite3ValueText(pVal, SQLITE_UTF8);
}
```

`sqlite3_value_text` 固定用 `SQLITE_UTF8` 编码。`sqlite3_value_text16` 用 `SQLITE_UTF16NATIVE`，`sqlite3_value_text16be` / `sqlite3_value_text16le` 分别用 `SQLITE_UTF16BE` / `SQLITE_UTF16LE`（这三者被 `#ifndef SQLITE_OMIT_UTF16` 包住）。

`sqlite3ValueText`（`src/vdbemem.c`）是转换的分派点：

```c
const void *sqlite3ValueText(sqlite3_value* pVal, u8 enc){
  if( !pVal ) return 0;
  ...
  if( (pVal->flags&(MEM_Str|MEM_Term))==(MEM_Str|MEM_Term) && pVal->enc==enc ){
    return pVal->z;
  }
  if( pVal->flags&MEM_Null ){
    return 0;
  }
  return valueToText(pVal, enc);
}
```

三条分支：

1. **已有零结尾的文本且编码匹配**（`MEM_Str` 与 `MEM_Term` 同时置位，且 `pVal->enc==enc`）：直接返回 `pVal->z`，零拷贝。
2. **NULL 值**：返回 0（空指针）。
3. **其余**：调 `valueToText(pVal, enc)` 做转换。

`valueToText`（`src/vdbemem.c`，标注 `SQLITE_NOINLINE`）：

```c
static SQLITE_NOINLINE const void *valueToText(sqlite3_value* pVal, u8 enc){
  ...
  if( pVal->flags & (MEM_Blob|MEM_Str) ){
    if( ExpandBlob(pVal) ) return 0;
    pVal->flags |= MEM_Str;
    if( pVal->enc != (enc & ~SQLITE_UTF16_ALIGNED) ){
      sqlite3VdbeChangeEncoding(pVal, enc & ~SQLITE_UTF16_ALIGNED);
    }
    ...
    sqlite3VdbeMemNulTerminate(pVal); /* IMP: R-31275-44060 */
  }else{
    sqlite3VdbeMemStringify(pVal, enc, 0);
    ...
  }
  ...
}
```

- **Blob / Str 分支**（原本就是文本或 Blob）：先 `ExpandBlob(pVal)`——这是个宏，定义在 `src/vdbeInt.h`：`#define ExpandBlob(P) (((P)->flags&MEM_Zero)?sqlite3VdbeMemExpandBlob(P):0)`，即只有当 `MEM_Zero` 置位（表示「Blob 尾部带若干零字节」）时才真正调 `sqlite3VdbeMemExpandBlob` 把零填充尾巴展开成普通 Blob。展开失败（返回非 0）就直接返回 0。然后置上 `MEM_Str`，编码不匹配就调 `sqlite3VdbeChangeEncoding` 转码，最后 `sqlite3VdbeMemNulTerminate` 补零结尾符。
- **数值分支**（`else`，即 `MEM_Int` / `MEM_Real` / `MEM_IntReal`）：调 `sqlite3VdbeMemStringify(pVal, enc, 0)`。`sqlite3VdbeMemStringify`（`src/vdbemem.c`）先 `sqlite3VdbeMemClearAndResize(pMem, nByte)` 分配缓冲区，`nByte` 是该函数内的局部常量 **32**；然后 `vdbeMemRenderNum(nByte, pMem->z, pMem)` 渲染数字，`pMem->enc = SQLITE_UTF8`，置 `MEM_Str|MEM_Term`；`bForce` 传 0，所以 `MEM_Int` / `MEM_Real` / `MEM_IntReal` 三个标志**保留**——数值表示和文本表示共存于同一个 `Mem`。最后 `sqlite3VdbeChangeEncoding(pMem, enc)`。

`sqlite3_value_text` 这条路径的最终返回：若 `pVal->enc` 已经等于目标编码，返回 `pVal->z`；否则返回 0。

### `sqlite3_column_blob` → `sqlite3_value_blob`

`sqlite3_column_blob` 调 `sqlite3_value_blob`，后者：

```c
const void *sqlite3_value_blob(sqlite3_value *pVal){
  Mem *p = (Mem*)pVal;
  if( p->flags & (MEM_Blob|MEM_Str) ){
    if( ExpandBlob(p)!=SQLITE_OK ){
      assert( p->flags==MEM_Null && p->z==0 );
      return 0;
    }
    p->flags |= MEM_Blob;
    return p->n ? p->z : 0;
  }else{
    return sqlite3_value_text(pVal);
  }
}
```

- **Blob / Str 分支**：`ExpandBlob` 展开零填充尾巴，然后置 `MEM_Blob`。返回 `p->n ? p->z : 0`——**长度为 0 的 Blob 返回空指针**，这一点在 `src/sqlite.h.in` 的官方文档里写明：「The return value from sqlite3_column_blob() for a zero-length BLOB is a NULL pointer」。
- **其他分支（数值、NULL）**：直接 `return sqlite3_value_text(pVal)`，即**退回到取文本**（对数值就是先转成文本再当字节串用）。

注意 `sqlite3_column_blob` 的注释说明了为什么要调 `columnMallocFailure`：「Even though there is no encoding conversion, value_blob() might need to call malloc() to expand the result of a zeroblob() expression.」

### `columnMallocFailure`：把 OOM 变成语句级错误码

每个 `sqlite3_column_XXX` 在取值之后都调 `columnMallocFailure(pStmt)`。这个静态函数的函数体注释说明了它的来历：

```c
static void columnMallocFailure(sqlite3_stmt *pStmt)
{
  Vdbe *p = (Vdbe *)pStmt;
  if( p ){
    assert( p->db!=0 );
    assert( sqlite3_mutex_held(p->db->mutex) );
    p->rc = sqlite3ApiExit(p->db, p->rc);
    sqlite3_mutex_leave(p->db->mutex);
  }
}
```

要点：

- 它检查的**不是**转换本身的返回值，而是 `db->mallocFailed` 标志——SQLite 的内存分配失败是**延迟上报**的，`sqlite3ValueText` / `valueToText` / `sqlite3VdbeMemStringify` 在分配失败时把 `db->mallocFailed` 置位并返回 0，而 `sqlite3_column_XXX` 拿到的是 0（空指针）而不是错误码。
- `sqlite3ApiExit`（`src/malloc.c`）是所有 API 出口的错误闸门：`if( db->mallocFailed || rc )` 才走 `apiHandleError(db, rc)`；`apiHandleError` 在 `db->mallocFailed || rc==SQLITE_IOERR_NOMEM` 时 `sqlite3OomClear(db)`、`sqlite3Error(db, SQLITE_NOMEM)` 并返回 `SQLITE_NOMEM_BKPT`。
- 把结果写回 `p->rc`——**语句对象的错误码**。注释写明后果：「The next call to _step() (if any) will return SQLITE_ERROR and _finalize() will return NOMEM.」也就是说，OOM 不会从 `sqlite3_column_*` 直接返回给调用方（这些函数的返回类型装不下错误码），而是**寄存**在语句上，等下一次 `sqlite3_step` 或 `sqlite3_finalize` 把它带出来。
- `sqlite3_mutex_leave(p->db->mutex)`：`columnMem` 里加的锁在这里被释放。**四个 `sqlite3_column_XXX` 的锁是「借」来的**——`columnMem` 加锁，`columnMallocFailure` 解锁，两者必须配对。

### `sqlite3_column_value` 与 `sqlite3_column_bytes` 的对照

同族里另有两个函数，行为与上面四个不同源：

- `sqlite3_column_value`（`src/vdbeapi.c`）直接返回 `columnMem(pStmt, i)` 得到的 `Mem *`，并把 `MEM_Static` 标志换成 `MEM_Ephem`（源码写法：`pOut->flags &= ~MEM_Static; pOut->flags |= MEM_Ephem;`）。`src/sqlite.h.in` 的文档警告说这个对象是「unprotected sqlite3_value」，在多线程环境下只应配合 `sqlite3_bind_value()` 和 `sqlite3_result_value()` 使用。
- `sqlite3_column_bytes` / `sqlite3_column_bytes16` 调 `sqlite3_value_bytes` / `sqlite3_value_bytes16`，后者分别转调 `sqlite3ValueBytes(pVal, SQLITE_UTF8)` 与 `sqlite3ValueBytes(pVal, SQLITE_UTF16NATIVE)`。

## 关键取舍

- **转换是就地的，不是拷贝出来的**：类型转换直接改写结果行寄存器里的 `Mem`（`valueToText` 置 `MEM_Str`、`sqlite3VdbeMemStringify` 保留 `MEM_Int`/`MEM_Real` 标志）。好处是同一行的多个列可以用不同格式反复取，省掉一次复制；代价是**取值顺序会影响后续取值**——`src/sqlite.h.in` 的官方文档写明 `sqlite3_column_type()` 的返回值「only meaningful if no automatic type conversions have occurred for the value in question. After a type conversion, the result of calling sqlite3_column_type() is undefined, though harmless.」
- **同一列的多次读取必须同序**：`src/sqlite.h.in` 列出了一份「必须遵守的调用顺序」清单，例如 `sqlite3_column_text()` 后跟 `sqlite3_column_bytes()`、`sqlite3_column_blob()` 后跟 `sqlite3_column_bytes()` 是允许的；但 `sqlite3_column_bytes()` 先于 `sqlite3_column_text()` 就会拿到过时长度。文档的建议是「先调 `sqlite3_column_text()` / `sqlite3_column_blob()` / `sqlite3_column_text16()` 强制一次转换，再调 `sqlite3_column_bytes()` / `sqlite3_column_bytes16()` 取长度」。
- **零长度 Blob 返回 NULL 指针而不是非空指针**：`sqlite3_value_blob` 的 `return p->n ? p->z : 0;` 是这个约定在源码里的落点。代价是调用方无法用「指针非空」区分「零长度 Blob」与「NULL 值」——必须配合 `sqlite3_column_type()` 判断。
- **越界不崩溃但会污染连接错误码**：`columnMem` 的越界分支调 `sqlite3Error(pVm->db, SQLITE_RANGE)`，把 `SQLITE_RANGE` 写进 `db->errCode`，同时返回一个 NULL 值对象。好处是错误可观测；代价是**之后的 `sqlite3_errmsg()` 会看到这条范围错误**，即使调用方自己没在意过越界。
- **OOM 不从列读取 API 返回，而是寄存到语句上**：`columnMallocFailure` 把 `sqlite3ApiExit` 的结果写进 `p->rc`，由下一次 `sqlite3_step` / `sqlite3_finalize` 带出。好处是 `sqlite3_column_*` 的签名保持干净（`int` / 指针）；代价是**调用方必须检查 step / finalize 的返回值**，否则会静默丢数据。
- **NULL 值与「值本身是 NULL」共用一个指针表示**：`sqlite3_value_text` 对 `MEM_Null` 返回 0，`sqlite3_value_blob` 对零长度也返回 0。区分手段只有 `sqlite3_column_type()`。
- **`sqlite3_column_int` 返回 32 位**：`sqlite3_value_int` 的实现是 `return (int)sqlite3VdbeIntValue((Mem*)pVal);`，截断发生在 `sqlite3_value_int` 这一层。需要 64 位整数必须显式用 `sqlite3_column_int64`（走 `sqlite3_value_int64`，直接返回 `sqlite3VdbeIntValue` 的 64 位结果，不截断）。

## 与主核 / AI 的关系

本机制在整条链路上处于「执行结果」与「应用」之间：往上，`src/vdbe.c` 的 `OP_ResultRow` 产出 `SQLITE_ROW` 并把 `p->pResultRow` 指向结果行寄存器区；往下，四个 `sqlite3_column_XXX` 把寄存器里的 `Mem` 翻译成调用方要的字节形态。

**架构推论：** 主数据库内核（`engine/db/`）若采用 SQLite 这套「行驱动 + 按需转换」的接口形状，核心约束是：**值的存储形态与对外暴露形态分离**。`Mem` 用一组标志位（`MEM_Null` / `MEM_Str` / `MEM_Int` / `MEM_Real` / `MEM_Blob` / `MEM_IntReal`）同时承载多种表示，转换时保留原表示、只追加目标表示。这比「每列只存一种类型、按类型分派读取函数」的方案多占内存，但换来的是「同一行可以按整数、按文本、按字节串多次取」而不必重算。

**架构推论：** `columnMallocFailure` 把 OOM 寄存到语句对象而不是从列读取 API 直接抛出，这个设计对主核的启示是：**错误上报的通道要与 API 签名匹配**。`sqlite3_column_int` 的返回类型是 `int`，装不下 `SQLITE_NOMEM`；于是 SQLite 选了「语句级错误码 + 下次 step/finalize 带出」的方案。主核若提供类似的 `int` 返回型取值接口，需要同等机制，否则 OOM 会退化成「静默返回 0」。

**架构推论：** `columnMem` 的 `i<pVm->nResColumn && i>=0` 双重边界检查，加上 `sqlite3Error(db, SQLITE_RANGE)`，说明这一层把「越界」当作**可恢复的运行时错误**而不是编程错误。这与 `sqlite3_bind_*` 的处理形成对照——`sqlite3_bind_int64` 在 `i<=0 || (--i)>=p->nVar` 时同样返回 `SQLITE_RANGE`，但走的是 `sqlite3Error(p->db, SQLITE_RANGE)` 后 `sqlite3_mutex_leave` 并**直接把 `SQLITE_RANGE` 返回给调用方**，因为绑定 API 的返回类型是 `int`、装得下错误码。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| src/vdbeapi.c | `sqlite3_column_int` | 取整数值：`sqlite3_value_int(columnMem(pStmt,i))` 后调 `columnMallocFailure`，返回 32 位 int |
| src/vdbeapi.c | `sqlite3_column_text` | 取 UTF-8 文本：`sqlite3_value_text(columnMem(pStmt,i))` 后调 `columnMallocFailure`，返回零结尾的 `const unsigned char *` |
| src/vdbeapi.c | `sqlite3_column_type` | 取存储类型：`sqlite3_value_type(columnMem(pStmt,i))` 后调 `columnMallocFailure`，返回 `SQLITE_INTEGER`/`SQLITE_FLOAT`/`SQLITE_TEXT`/`SQLITE_BLOB`/`SQLITE_NULL` 之一 |
| src/vdbeapi.c | `sqlite3_column_blob` | 取 Blob 字节：`sqlite3_value_blob(columnMem(pStmt,i))` 后调 `columnMallocFailure`；零长度 Blob 返回空指针 |
| src/vdbeapi.c | `columnMem` | 静态函数，唯一的列定位入口：`pVm==0` 返回 `columnNullValue()`；加连接互斥锁；`pResultRow!=0 && i<nResColumn && i>=0` 时返回 `&pResultRow[i]`，否则 `sqlite3Error(db, SQLITE_RANGE)` 并返回 `columnNullValue()` |
| src/vdbeapi.c | `columnNullValue` | 静态函数，返回指向静态 `Mem` 的指针，该对象 `flags=MEM_Null`、`z=0`、`n=0`，用静态对象保证 `i64` 成员对齐 |
| src/vdbeapi.c | `columnMallocFailure` | 静态函数，把 `sqlite3ApiExit(p->db, p->rc)` 结果写回语句的 `p->rc`，并 `sqlite3_mutex_leave` 释放 `columnMem` 加的锁；OOM 经此寄存到语句上 |
| src/vdbeapi.c | `sqlite3_value_int` | `(int)sqlite3VdbeIntValue((Mem*)pVal)`，32 位截断发生在这里 |
| src/vdbeapi.c | `sqlite3_value_text` | `sqlite3ValueText(pVal, SQLITE_UTF8)` |
| src/vdbeapi.c | `sqlite3_value_type` | 查表 `aType[pVal->flags&MEM_AffMask]` 把 `Mem` 标志翻译成存储类型码；`SQLITE_DEBUG` 下另有一段独立推导的交叉断言 |
| src/vdbeapi.c | `sqlite3_value_blob` | Blob/Str 分支调 `ExpandBlob` 后置 `MEM_Blob` 并 `return p->n ? p->z : 0`；其他分支 `return sqlite3_value_text(pVal)` |
| src/vdbeapi.c | `sqlite3_column_count` | `return pVm->nResColumn;`，`columnMem` 的边界判断用的就是同一个字段 |
| src/vdbeapi.c | `sqlite3_column_value` | 直接返回 `columnMem` 得到的 `Mem *`，把 `MEM_Static` 换成 `MEM_Ephem` |
| src/vdbe.c | `OP_ResultRow` | 结果行产生点：`p->pResultRow = &aMem[pOp->p1]` 后 `rc = SQLITE_ROW; goto vdbe_return;`，`columnMem` 依赖的指针由它设置 |
| src/vdbemem.c | `sqlite3VdbeIntValue` | 四分支取整数：`MEM_Int`/`MEM_IntReal` 直接取 `u.i`；`MEM_Real` 走 `sqlite3RealToI64`；`MEM_Str`/`MEM_Blob` 走 `memIntValue`；其余返回 0 |
| src/vdbemem.c | `memIntValue` | `sqlite3Atoi64(pMem->z, &value, pMem->n, pMem->enc)`，把字符串解析成 64 位整数 |
| src/vdbemem.c | `sqlite3ValueText` | 文本分派：已是零结尾文本且编码匹配则零拷贝返回 `pVal->z`；`MEM_Null` 返回 0；否则调 `valueToText` |
| src/vdbemem.c | `valueToText` | `SQLITE_NOINLINE`；Blob/Str 分支 `ExpandBlob` → 置 `MEM_Str` → `sqlite3VdbeChangeEncoding` → `sqlite3VdbeMemNulTerminate`；数值分支调 `sqlite3VdbeMemStringify` |
| src/vdbemem.c | `sqlite3VdbeMemStringify` | 数值转文本：局部常量 `nByte = 32` 决定缓冲区大小，`sqlite3VdbeMemClearAndResize` 分配，`vdbeMemRenderNum` 渲染，置 `MEM_Str|MEM_Term`；`bForce` 传 0 时保留 `MEM_Int`/`MEM_Real`/`MEM_IntReal` 标志 |
| src/vdbemem.c | `sqlite3VdbeMemExpandBlob` | 把带 `MEM_Zero` 零填充尾巴的 Blob 展开成动态分配的普通 Blob，分配失败返回 `SQLITE_NOMEM` |
| src/vdbeInt.h | `MEM_AffMask` | 类型位掩码，值 `0x003f`，`sqlite3_value_type` 查表的索引来源 |
| src/vdbeInt.h | `MEM_Null` / `MEM_Str` / `MEM_Int` / `MEM_Real` / `MEM_Blob` / `MEM_IntReal` | `Mem` 的六个类型标志位，值依次为 `0x0001` / `0x0002` / `0x0004` / `0x0008` / `0x0010` / `0x0020` |
| src/vdbeInt.h | `MEM_Zero` | `0x0400`，表示 Blob 尾部附带零填充字节数，是 `ExpandBlob` 展开的触发条件 |
| src/vdbeInt.h | `MEM_Term` | `0x0200`，表示 `Mem.z` 已零结尾，是 `sqlite3ValueText` 零拷贝分支的前提 |
| src/vdbeInt.h | `MEM_Ephem` | `0x4000`，`sqlite3_column_value` 把 `MEM_Static` 换成它的目标标志 |
| src/vdbeInt.h | `ExpandBlob` | 宏：`(((P)->flags&MEM_Zero)?sqlite3VdbeMemExpandBlob(P):0)` |
| src/util.c | `sqlite3Error` | `db->errCode = err_code` 并调 `sqlite3ErrorFinish` 清旧消息；`columnMem` 越界时用它置 `SQLITE_RANGE` |
| src/malloc.c | `sqlite3ApiExit` | 统一错误闸门：`db->mallocFailed || rc` 非零时转 `apiHandleError`；`columnMallocFailure` 用它把 OOM 变成 `SQLITE_NOMEM_BKPT` |

## 参考

- [Result Values From A Query（sqlite3_column_* 官方文档）](https://sqlite.org/c3ref/column_blob.html)
- [sqlite3_column_text（官方文档）](https://sqlite.org/c3ref/column_text.html)
- [sqlite3_column_int（官方文档）](https://sqlite.org/c3ref/column_int.html)
- [Data Type Conversions In SQLite（官方文档）](https://sqlite.org/datatype3.html)
- [The SQLite Bytecode Engine（VDBE 官方文档）](https://sqlite.org/opcode.html)
- [Architecture of SQLite（SQLite 官方架构文档）](https://sqlite.org/arch.html)
- [SQLite 源码浏览：src/vdbeapi.c（官方 Fossil 仓库）](https://sqlite.org/src/file/src/vdbeapi.c)
- [sqlite/sqlite 仓库中的 src/vdbeapi.c（GitHub 镜像）](https://github.com/sqlite/sqlite/blob/master/src/vdbeapi.c)
- [sqlite/sqlite 仓库中的 src/vdbemem.c（GitHub 镜像）](https://github.com/sqlite/sqlite/blob/master/src/vdbemem.c)
