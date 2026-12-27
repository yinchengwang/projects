---
project: lancedb
feature: data-sanitize-coerce-schema
title: "LanceDB 的 data/sanitize.rs（255 行）：pub fn coerce_schema(reader, schema) → Box<dyn RecordBatchReader + Send>，schema 不同时逐批 coerce_schema_batch；coerce_array 对同型 clone、can_cast_types 就 cast、浮点降精度发 warn 并 cast_float_array（Float16/Float32/Float64）、FixedSizeList 元素递归、List 与 LargeList 先 infer_dimension 再比维度；测试 test_coerce_list_to_fixed_size_list 把 Float32 64 维转 Float16 并 Float16→Float64"
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/data/sanitize.rs
    symbols: [cast_array, ArrowNumericType, PrimitiveArray, AsPrimitive, from_iter_values, values, cast_float_array, DataType, Float16, Float32, Float64, ArrowError, SchemaError, Incompatible, change, field, unable, coerce, coerce_array, array, field, data_type, clone, can_cast_types, cast, is_floating, byte_width, warn, precision, Float16Type, Float32Type, Float64Type, as_primitive, FixedSizeList, exp_field, exp_dim, as_fixed_size_list, values, try_new_from_values, List, LargeList, infer_dimension, Int32Type, as_list, Int64Type, i32, i64, map_err, exp_dim, dimension, coerce_schema_batch, batch, schema, RecordBatch, column_by_name, coerce_schema, RecordBatchReader, Send, Box, schema, RecordBatchIterator, clone, batches, repeat_with, map, collect, try_new, test_coerce_list_to_fixed_size_list]
---

# LanceDB 的 data/sanitize.rs（255 行）：pub fn coerce_schema(reader, schema) → Box<dyn RecordBatchReader + Send>，schema 不同时逐批 coerce_schema_batch；coerce_array 对同型 clone、can_cast_types 就 cast、浮点降精度发 warn 并 cast_float_array（Float16/Float32/Float64）、FixedSizeList 元素递归、List 与 LargeList 先 infer_dimension 再比维度；测试 test_coerce_list_to_fixed_size_list 把 Float32 64 维转 Float16 并 Float16→Float64

## 先讲个场景

LanceDB 从别处读进来一个 `RecordBatchReader`，**要把它按目标 `Schema` 强制转换**——**于是**有 `rust/lancedb/src/data/sanitize.rs`（255 行）。 **入口是 `coerce_schema`**：**schema 不一样时，一批一批地转**。 **这一页看它怎么转：同型直接克隆、能 cast 就 `cast`、浮点降精度先 `warn`、定长列表递归转元素、变长 `List` 先推断维度再比**。


LanceDB 从别处读进来一个 `RecordBatchReader`，**要把它按目标 `Schema` 强制转换**——**于是**「有 `rust/lancedb/src/data/sanitize.rs`（255 行）」。

**入口是 `coerce_schema`**：**schema 不一样时，一批一批地转**。

**这一页看它怎么转：同型直接克隆、能 cast 就 `cast`、浮点降精度先 `warn`、定长列表递归转元素、变长 `List` 先推断维度再比**。

**下面先说表。**

**它在 `rust/lancedb/src/data/` 下**——**于是**「与 `inspect.rs`、`scannable.rs` 同目录」。

**下面进入正文。**

**再看「`sanitize.rs` 的 `use` 里 `super::inspect::infer_dimension`」**——**于是**「从兄弟模块引入」。

**于是**「同一个 `data` 目录下」。

**再看「`sanitize.rs` 的 `use arrow_cast::{can_cast_types, cast};`」**——**于是**「两样从 `arrow_cast` 来」

**再看「`sanitize.rs` 里 `half::f16` 的 `use`」**——**于是**「测试与 `cast_array` 都用到 \(f16\)」

**再看「`sanitize.rs` 的版权头」**——**于是**「Apache-2.0、The LanceDB Authors」。

**再看「`sanitize.rs` 的 `use std::{iter::repeat_with, sync::Arc};`」**——**于是**「其中一个就是 `repeat_with`」。

**再看「`sanitize.rs` 的模块 doc」**——**于是**「本页没读到文件头 doc（只有版权头）」

**再看「`sanitize.rs` 的 `use arrow_array::…` 那一长串」**——**于是**「`Array`、`RecordBatch`、`RecordBatchIterator`、`RecordBatchReader`、五个类型」。

**再看「`sanitize.rs` 里 `use lance_arrow::{DataTypeExt, FixedSizeListArrayExt};`」**——**于是**「`is_floating`、`byte_width`、`try_new_from_values` 都来自它」。

**再看「`sanitize.rs` 的 `pub mod sanitize;` 在 `data.rs` 里」**——**于是**「本页没读 `data.rs`」

**于是**「只知它在 `data` 目录」。
## 一句话职责

`coerce_schema(reader, schema)` 返回 `Box<dyn RecordBatchReader + Send>`：**schema 相等时**把 reader 原样包进 `RecordBatchIterator`；**不等时**用 `reader.zip(repeat_with(move || s.clone()))` 给每批配上 schema、`coerce_schema_batch(batch, s)` 逐批转。 **`coerce_schema_batch`**：**batch 的 schema 相等就原样返回**；否则**按目标 `schema.fields()` 逐字段 `column_by_name(field.name())`**、找不到报 `ArrowError::SchemaError("Column {} not found")`、找到就 `coerce_array(c, field)`。 **`coerce_array`**：**同型 `Ok(array.clone())`**；**`can_cast_types(adt, dt)` 就 `cast(&array, dt)`**；**任一边是浮点**则**若 `adt.byte_width() > dt.byte_width()` 发 `warn!("Coercing field {} {:?} to {:?} might lose precision", …)`**、再按 `adt` 三选一调 `cast_float_array`；**`FixedSizeList(exp_field, exp_dim)`** 目标：源同尺寸就递归转元素并 `FixedSizeListArray::try_new_from_values`；源是 `List`/`LargeList` 就先 `infer_dimension::<Int32Type>` / `infer_dimension::<Int64Type>`、与 `exp_dim` 比、不等报 **`expected dimension {} but got {}`**；**其余**返回 `SchemaError`。

## 机制是什么

### `coerce_schema`

```
pub fn coerce_schema(reader: impl RecordBatchReader + Send + 'static, schema: Arc<Schema>)
    -> Result<Box<dyn RecordBatchReader + Send>> {
    if reader.schema() == schema {
        return Ok(Box::new(RecordBatchIterator::new(reader, schema)));
    }
    let s = schema.clone();
    let batches = reader.zip(repeat_with(move || s.clone())).map(|(batch, s)| coerce_schema_batch(batch?, s));
    Ok(Box::new(RecordBatchIterator::new(batches, schema)))
}
```

**先比 `reader.schema() == schema`**——**于是**「schema 一致时不转」。 **否则 `zip` 每批配一个 `schema` 克隆**——**于是**「`move || s.clone()`」。 **`map` 是惰性的**——**于是**「读一批、转一批」。

### `coerce_array` 的浮点分支

```
(adt, dt) if can_cast_types(adt, dt) => cast(&array, dt),
(adt, dt) if (adt.is_floating() || dt.is_floating()) => {
    if adt.byte_width() > dt.byte_width() { warn!(...); }
    match adt { Float16 => cast_float_array::<..>(…), Float32 => …, Float64 => …, _ => unreachable!() }
}
```

**先 `can_cast_types`**——**于是**「常规转换走 `arrow_cast::cast`」。 **浮点之间另走一支**——**于是**「能降精度但会先警告」。 **`cast_float_array` 按 `dt` 三选一**——**于是**「`DataType::Float16/Float32/Float64` 分别 `cast_array::<I, Float16Type/Float32Type/Float64Type>`」。 **`cast_array` 用 `AsPrimitive` 的 `as_()`**——**于是**「逐值转换」。 **其它 `dt` 回 `Err(SchemaError("Incompatible change field: unable to coerce {:?} to {:?}"))`**。

### `FixedSizeList` 与 `List`

**目标 `FixedSizeList(exp_field, exp_dim)` 时**：源同尺寸 → **`coerce_array(actual_sub.values(), exp_field)` 递归转元素** → `try_new_from_values(values.clone(), *dim)`。 **源是 `List`/`LargeList`** → **`infer_dimension` 得 `Option<dim>`** → `None` 报 `Incompatible coerce fixed size list: unable to coerce {:?} from {:?}`；**`dim != exp_dim` 报 `expected dimension {} but got {}`**；**相等**则 `coerce_array(array, exp_field)` 后 `try_new_from_values`。 **其它源**报 `Incompatible coerce fixed size list`。

<figure class="wiki-viz" data-viz="lancedb-f119-data-sanitize-coerce-schema" data-kind="flow-chart" data-title="LanceDB 的 data/sanitize.rs：把读到的批次强制转成目标 schema"></figure>

## 数据结构长什么样

### 函数一览

| 函数 | 作用 |
|---|---|
| `coerce_schema` | 公开入口，返回 boxed reader |
| `coerce_schema_batch` | 一批按 schema 转 |
| `coerce_array` | 一列按 field 转 |
| `cast_float_array<I>` | 源数值转成 `Float16/32/64` |
| `cast_array<I, O>` | 逐值 `as_()` |
| `infer_dimension` | 在 `data/inspect.rs`，推断 `List` 的维度 |

**于是**「五个函数在本文件、一个在 `inspect.rs`」。 **于是**「`coerce_array` 是核心」。

### `coerce_array` 的目标分支

| 条件 | 动作 |
|---|---|
| `array.data_type() == field.data_type()` | `Ok(array.clone())` |
| `can_cast_types(adt, dt)` | `cast(&array, dt)` |
| 任一边 `is_floating()` | warn + `cast_float_array` |
| 目标 `FixedSizeList` | 递归 / 推断维度 |
| 其它 | `SchemaError` |

**于是**「四条路 + 兜底」。 **于是**「浮点路会 warn」。

### 测试 `test_coerce_list_to_fixed_size_list`

**造一个 batch**：列 `fl` 是 `FixedSizeList(Float32 的 item, 64)`、列 `s` 是 `Utf8`、列 `f` 是 `Float16`、列 `i` 是 `Int32`。 **目标 schema**：`fl` 的 item 变 `Float16`、`f` 变 `Float64`、`i` 变 `Int8`。 **`coerce_schema(reader, expected_schema)`** 后 **`batch.schema() == expected_schema`**、**`batch == &expected`**。 **于是**「一个测试把定长列表、浮点、整数都串了一遍」。


**读完这一节**：**一张函数表、一张分支表、一段测试**——**于是**形状清楚。

**「五个函数在本文件」**——**于是**「一个在 `inspect.rs`」。

**「四条路 + 兜底」**——**于是**「同型、可 cast、浮点、定长列表」。

**再看「分支表里第一行」**——**于是**「`array.data_type() == field.data_type()` → `Ok(array.clone())`」。

**于是**「同型不转」。

**再看「分支表里第二行」**——**于是**「`can_cast_types(adt, dt)` → `cast(&array, dt)`」。

**于是**「走 arrow_cast」。

**再看「分支表里第三行」**——**于是**「任一边 `is_floating()` → warn + `cast_float_array`」。

**于是**「浮点之间单列一条」。

**再看「分支表里第四行」**——**于是**「目标 `FixedSizeList` → 递归 / 推断维度」；**兜底** → `SchemaError`。

**再看「函数表里 `cast_float_array` 那一行」**——**于是**「源数值转成 `Float16/32/64`」。

**于是**「三个目标类型」。

**再看「函数表里 `cast_array` 那一行」**——**于是**「逐值 `as_()`」。

**于是**「泛型两参数 `I`、`O`」。

**再看「测试那一段」**——**于是**「`fl` 列的 item 是 `Float32`、目标 `Float16`」。

**于是**「`s` 列 `Utf8` 不变」。

**于是**「`f` 列 `Float16` → `Float64`」。

**于是**「`i` 列 `Int32` → `Int8`」。

**再看「测试里那个 batch 有四列」**——**于是**「`fl`、`s`、`f`、`i`」。

**于是**「四列里两列是浮点列表与浮点、一列字符串、一列整数」。

**于是**「目标 schema 也是四列」。

**于是**「一一对应」。

**再看「函数表里 `coerce_schema` 那一行」**——**于是**「公开入口，返回 boxed reader」。

**于是**「`pub fn`」。

**再看「函数表里 `coerce_schema_batch` 那一行」**——**于是**「一批按 schema 转」。

**于是**「`fn`、非 `pub`」。

**再看「函数表里 `infer_dimension` 那一行」**——**于是**「在 `data/inspect.rs`、推断 `List` 的维度」。

**于是**「不在本文件里定义」。

**再看「一张表五行」**——**于是**「五个函数在本文件」。

**于是**「一个在 `inspect.rs`」。

**再看「测试的名字」**——**于是**「`test_coerce_list_to_fixed_size_list`」。

**于是**「名字只说 list 转 fixed size list」。

**于是**「但测试里还转了浮点与整数列」。

**于是**「名字不如实际广」。

**再看「测试里那个期望的 batch」**——**于是**「`FixedSizeListArray::try_new_from_values(Float16Array::from_iter_values(...), 64)`」。

**于是**「`StringArray` 不变」。

**于是**「`Float64Array`、`Int8Array`」。

**于是**「最后 `assert_eq!(batch, &expected)`」。

**再看「测试 `reader` 怎么造」**——**于是**「`RecordBatchIterator::new(vec![batch.clone()].into_iter().map(Ok), schema.clone())`」。

**于是**「一个 batch」。

**于是**「包成 `Ok`」。

**再看「测试里 `expected_schema` 的 `fl` 列」**——**于是**「`Field::new("fl", DataType::FixedSizeList(Arc::new(Field::new("item", DataType::Float16, true)), 64), true)`」。

**于是**「item 字段可空、外层可空」。

**于是**「与源 schema 的 item 只是类型不同」。

**再看「分支表里『条件』与『动作』两列」**——**于是**「左条件右动作」。

**于是**「五行」。

**再看「测试描述那一行」**——**于是**「`fl` 列 `FixedSizeList(Float32, 64)` 转 `Float16`」

**于是**「另外 `f` 列 `Float16 → Float64`」。

**于是**「`i` 列 `Int32 → Int8`」。
## 怎么实现的

### 为什么先比 schema 再决定转不转

**`if reader.schema() == schema`**——**于是**「相等直接包」。 **于是**「省掉逐列比较」。 **于是**「常见路径零成本」。

### 为什么 `zip(repeat_with)` 而不是 `map(|b| …)` 带外借 schema

**`s.clone()` 进闭包**——**于是**「每批拿一份 `Arc`」。 **于是**「`move` 把 `s` 移进闭包」。 **于是**「`RecordBatchIterator::new(batches, schema)` 要 schema」。 **于是**「原子计数拷贝」。

### 为什么浮点降精度要 warn

**`adt.byte_width() > dt.byte_width()`**——**于是**「`Float64 → Float32` 之类会警告」。 **于是**「`warn!` 里写 `might lose precision`」。 **于是**「仍继续转」。 **于是**「本页不推断 warn 之后的调用方怎么处理」。

### 为什么 `cast_array` 用 `AsPrimitive` 不用 `arrow_cast`

**源码直接 `(*v).as_()`**——**于是**「逐值转」。 **于是**「结果 `PrimitiveArray::from_iter_values`」。 **于是**「包进 `Arc`」。

### 为什么 `List` 要 `infer_dimension`

**`List` 是变长、`FixedSizeList` 是定长**——**于是**「要转就把变长变成定长」。 **于是**「先把每行长度「`length`」拿出来」。 **于是**「全相等才算定长」。 **于是**「`infer_dimension` 在 `inspect.rs`」。 **于是**「本页只看调用点」。

### 为什么 `infer_dimension` 有 `Int32Type` 与 `Int64Type` 两支

**`List` 用 `i32` 偏移、`LargeList` 用 `i64` 偏移**——**于是**「`as_list::<i32>()` 与 `as_list::<i64>()`」。 **于是**「泛型 `infer_dimension<T>` 各调一次」。

### 为什么列按名字找

**`batch.column_by_name(field.name())`**——**于是**「列顺序可能与字段顺序不同」。 **于是**「找不到报 `Column {} not found`」。 **于是**「最后 `RecordBatch::try_new(schema, columns)`」。

### 本页不展开的

**`infer_dimension` 的内部实现**、**`ArrowNumericType`/`AsPrimitive` 的定义**、**`RecordBatchIterator`**、**谁调用 `coerce_schema`**——**本页没读**。


**再看「`coerce_schema` 的返回类型」**——**于是**「`Result<Box<dyn RecordBatchReader + Send>>`」。

**于是**「`Send` 约束」。

**于是**「可跨线程」。

**再看「`coerce_schema_batch` 的表头」**——**于是**「`batch.schema() == schema` 时立刻 `return Ok(batch)`」。

**于是**「省掉逐列」

**再看「`coerce_array` 的第二条路 `can_cast_types`」**——**于是**「`arrow_cast::can_cast_types(adt, dt)`」。

**于是**「能 cast 就 `cast(&array, dt)`」。


**再看「浮点分支里 `adt` 的三选一 `match`」**——**于是**「`Float16`/`Float32`/`Float64`」。

**于是**「`_ => unreachable!()`」。

**再看「`cast_float_array` 的返回类型」**——**于是**「`std::result::Result<Arc<dyn Array>, ArrowError>`」。

**于是**「`Ok(cast_array(...))`」。

**再看「`infer_dimension::<Int32Type>` 的 `map(|d| d as i64)`」**——**于是**「把 `i32` 维度转 `i64`」。

**于是**「与 `Int64Type` 那支统一」。

**再看「`values.clone()` 在 `try_new_from_values` 之前」**——**于是**「`values` 是 `Arc`、克隆便宜」。

**于是**「`try_new_from_values` 要 `FieldRef` 与 `usize`」。


**再看「`coerce_array` 里 `cast` 的返回」**——**于是**「`arrow_cast::cast(&array, dt)` 返回 `Result<ArrayRef, ArrowError>`」。

**于是**「错误类型是 `ArrowError`」。

**再看「`infer_dimension` 的 `None` 意味着什么」**——**于是**「各行长度不一致」。

**于是**「不是定长列表」。

**于是**「`coerce_array` 里报 `Incompatible coerce fixed size list`」。

**再看「`cast_array` 的泛型约束」**——**于是**「`I::Native: AsPrimitive<O::Native>`」。

**于是**「`(*v).as_()`」。

**于是**「`PrimitiveArray::from_iter_values` 收 `Iterator`」。


**再看「`cast_float_array` 的 `_` 分支」**——**于是**「回 `Err(ArrowError::SchemaError(...))`」。

**于是**「文案以 `Incompatible change field:` 开头」。

**再看「`coerce_schema_batch` 最后一行」**——**于是**「`RecordBatch::try_new(schema, columns)`」。

**于是**「列数不匹配会 `Err`」。

**再看「`FixedSizeList` 那条的 `data_type()` 判断」**——**于是**「源 `DataType::List(_) | DataType::LargeList(_)`」。

**于是**「两支」。

**再看「`test` 模块在 `sanitize.rs` 里 `use super::*;`」**——**于是**「能调 `coerce_schema`」。

**于是**「也能用私有函数」。

**再看「`DataType::List(_)` 的 `as_list::<i32>()`」**——**于是**「拿到 `ListArray`」。

**于是**「再交给 `infer_dimension::<Int32Type>`」。

**再看「`Array` 里的 `Float16Type`」**——**于是**「`cast_float_array::<I>` 的 `match` 里三处 `cast_array::<I, XxxType>`」。


**再看「`coerce_array` 的 `(adt, dt)` 元组匹配」**——**于是**「`match (array.data_type(), field.data_type())`」。

**于是**「arm 用 `(adt, dt) if …`」。
## 一次操作里数据怎么变

**再看「`coerce_array` 的那句第一个 `if`」**：**`if array.data_type() == field.data_type() { return Ok(array.clone()); }`**

**于是**「同型的列不进入 `match`」。


**再看「`List` 那支的 `let Some(dim) = (match adt { … }) else { … };`」**：**`match` 返回 `Option<i64>`。**

**于是**「`let Some(dim)` 解构、`None` 走 `else` 分支报错」。


**再看「`FixedSizeList` 同尺寸那例的 `*dim`」**：**`dim` 从 `DataType::FixedSizeList(_, dim)` 绑定，是 `&i32`。**

**于是**「用 `*dim` 解引用成 `i32`」。

**于是**「`try_new_from_values` 要这个尺寸」。


**再看「`coerce_schema` 的 `reader` 参数」**：**`impl RecordBatchReader + Send + ...`，按值进。**

**于是**「按值进去、被 `zip` 消费」。

**于是**「不借调用方的 reader」。


**再看「七条路径之间没有共享状态」**：**`coerce_schema` 是纯函数式的：给定 reader 与 schema，产出新的 reader。**

**于是**「不修改原 reader」。


**schema 相等**：**`reader.schema() == schema`** → **`RecordBatchIterator::new(reader, schema)`** 原样。

**schema 不等**：**`reader.zip(repeat_with(move || s.clone()))`** → **每批调 `coerce_schema_batch`** → **`RecordBatchIterator::new(batches, schema)`**。

**一批同 schema**：**`batch.schema() == schema`** → **`Ok(batch)`**。

**一列同型**：**`array.data_type() == field.data_type()`** → **`Ok(array.clone())`**。

**一列可 cast**：**`can_cast_types` 真** → **`cast(&array, dt)`**。

**浮点降精度**：**`byte_width` 变小** → **`warn!`** → **`cast_float_array`** → **`cast_array`** 逐值转。

**`List` → `FixedSizeList`**：**`infer_dimension` 得 `Some(dim)`** → **与 `exp_dim` 比** → **相等就 `coerce_array(array, exp_field)` → `try_new_from_values`**。


**下面按七条路径各走一遍。**

**schema 相等** → 原样包进迭代器。

**schema 不等** → 逐批调 `coerce_schema_batch`。

**一批同 schema** → `Ok(batch)`。

**一列同型** → `Ok(array.clone())`。

**一列可 cast** → `cast`。

**浮点降精度** → `warn!` 后转。

**`List` → `FixedSizeList`** → 推断、比维度、递归。

**再看「一批同 schema 那例」**——**于是**「`batch.schema() == schema` → `Ok(batch)`」。

**于是**「不逐列」。

**于是**「整个 batch 原样返回」。

**再看「一列同型那例」**——**于是**「`array.data_type() == field.data_type()` → `Ok(array.clone())`」。

**于是**「不转」。

**于是**「只克隆 `Arc`」。

**再看「浮点降精度那例的 warn 条件」**——**于是**「`adt.byte_width() > dt.byte_width()`」。

**于是**「降了才警告」。

**于是**「升精度不警告」。

**再看「`List` → `FixedSizeList` 那例」**——**于是**「`infer_dimension` 得 `Some(dim)`」。

**于是**「与 `exp_dim` 比」。

**于是**「相等就 `coerce_array(array, exp_field)` 再 `try_new_from_values`」。

**再看「`FixedSizeList` 同尺寸那例」**——**于是**「`actual_sub.values()` 递归转元素」。

**于是**「再 `try_new_from_values(values.clone(), *dim)`」。

**于是**「`dim` 从源读、`*dim`」。

**再看「`List` 维度不等那例」**——**于是**「报 `expected dimension {} but got {}`」。

**于是**「是 `SchemaError`」。

**于是**「不静默截断」。


**再看「`infer_dimension` 那两步的 `map(|d| d as i64)`」**——**于是**「`List` 支加了这个 `map`」。

**于是**「`LargeList` 支直接给 `Option<i64>`」。

**再看「`cast_float_array` 那一步」**——**于是**「`DataType::Float16` → `cast_array::<I, Float16Type>(arr)`」。

**于是**「`Float32` → `Float32Type`」。

**于是**「`Float64` → `Float64Type`」。

**再看「schema 不等那步」**——**于是**「`reader.zip(repeat_with(move || s.clone()))`」。

**于是**「每批配一份 `s`」。

**于是**「`.map(|(batch, s)| coerce_schema_batch(batch?, s))`」。


**再看「`coerce_schema` 的 `let s = schema.clone();`」**——**于是**「要一份给闭包」。

**于是**「最后的 `schema` 还在」。

**于是**「`RecordBatchIterator::new(batches, schema)` 用它」。

**再看「逐字段那段」**——**于是**「`schema.fields().iter().map(|field| { … })`」。

**于是**「`batch.column_by_name(field.name())`」。

**于是**「`coerce_array(c, field)`」。

**再看「`Stream` 的收集」**——**于是**「测试里 `stream.collect::<Vec<_>>()`」。

**于是**「`RecordBatchIterator` 迭代出 `Result<RecordBatch>`」。

**于是**「`batches.len() == 1`」。

**再看「找不到列那例」**——**于是**「`column_by_name` 给 `None`」。

**于是**「`ok_or_else` 报 `Column {} not found`」。

**于是**「一个 `SchemaError`」。

**再看「`infer_dimension` 给 `Some(dim)` 之后」**——**于是**「`dim` 是 `i64`」。

**于是**「`*exp_dim as i64` 比」。

**于是**「不匹配来往报错」。

**再看「`cast(&array, dt)` 那一步的输入」**——**于是**「`&array` 是 `&Arc<dyn Array>`」。

**于是**「`dt` 是目标 `DataType`」。

**于是**「`cast` 解引用到 `dyn Array`」。

**再看「`RecordBatchIterator::new(batches, schema)` 里的 `batches`」**——**于是**「`batches` 是 `map` 出来的迭代器」。

**于是**「每个元素 `Result<RecordBatch>`」。

**于是**「与 `RecordBatchIterator::new` 的泛型对上」。
## 关键取舍

- **schema 相等就直接返回。** 省工作；代价是「只比了引用相等」。
- **逐批 `coerce_schema_batch`。** 惰性 `map`；代价是「错误晚到」。
- **按名字找列。** 列顺序无关；代价是「找不到就报错」。
- **同型 `clone`。** 不复制数据；代价是「还是 `Arc`」。
- **浮点降精度只 warn。** 继续转；代价是「精度丢了的提示」。
- **`cast_array` 用 `AsPrimitive::as_()`。** 快、逐值；代价是「不走 arrow_cast」。
- **`FixedSizeList` 递归转元素。** 支持嵌套；代价是「`try_new_from_values` 可能失败」。
- **`List` 先 `infer_dimension`。** 支持变长转定长；代价是「要全行等长、否则报错」。
- **`Int32Type` / `Int64Type` 两支。** `List` 与 `LargeList`；代价是「两支代码」。
- **目标字段多出来的在源 batch 里找不到就报错。** 严格；代价是「不补 `null`」。


**返回 `Box<dyn RecordBatchReader + Send>`**——**于是**「动态分派、可跨线程」。

**先比 `batch.schema() == schema`**——**于是**「常见路径最快」。

**能 `can_cast_types` 就走通用 `cast`**——**于是**「覆盖多数类型」。

**`cast_float_array` 返回 `Arc<dyn Array>`**——**于是**「与 `coerce_array` 一致」。

**两支返回都转成 `i64`**——**于是**「再与 `exp_dim` 比」。

**`try_new_from_values` 用 `values.clone()`**——**于是**「不丢原引用」。

**代价是**「多一次克隆」。

**`infer_dimension` 返回 `Option`**——**于是**「调用方要自己判 `None` 这个分支」。

**`cast_array` 泛型 `I`、`O` 两个参数**——**于是**「一个函数管所有数值转换」。

**`RecordBatch::try_new` 要求列数与字段数一致**——**于是**「按目标 schema 的字段逐个找」。

**`List` 与 `LargeList` 写在同一 `match` 分支**——**于是**「共用后半段」。

**测试写在同一文件里**——**于是**「能测私有函数」。

**`as_list::<i32>()` 与 `as_list::<i64>()` 分两支**——**于是**「按偏移宽度选」。

**`match adt` 里 `_ => unreachable!()`**——**于是**「假定 `is_floating()` 只有三种」
## 边界与常见误解

**再看「`coerce_array` 的那句第一个 `if`」**：**它先用 `data_type()` 相等性判断，再进 `match`。**

**于是**「同型不进入后面的匹配」。


- **schema 相等时直接原样返回、不转。** 不是每批都比。
- **浮点降精度（`byte_width` 变小）发 `warn!` 后继续转。** 不是拒绝。
- **`List` → `FixedSizeList` 要求每行等长。** 否则 `infer_dimension` 给 `None` 报错。
- **维度不等报 `expected dimension {} but got {}`。** 不是静默截断。
- **找不到的列报 `Column {} not found`。** 不会补 `null`。
- **测试只用一个用例。** 它把 `fl`（定长列表）从 `Float32` 转成 `Float16`、把 `f` 从 `Float16` 转成 `Float64`、把 `i` 从 `Int32` 转成 `Int8`。

- **三张表：函数表、分支表、测试说明。** 形状清楚。
- **schema 相等时不转、直接原样返回。** 别以为总在转。
- **浮点降精度只 warn，仍继续转。** 不是拒绝。
- **分支表第一行同型返回 `Ok(array.clone())`。** 是克隆不是转换。
- **一批同 schema 时整个 batch 原样返回。** 不逐列。
- **分支表第三行是浮点之间、第四行是定长列表。** 兜底 `SchemaError`。
- **一列同型也是克隆 `Arc`、不转换。** 与 `coerce_schema_batch` 同理。
- **函数表里 `cast_float_array` 支持三个目标类型。** `Float16/32/64`。
- **浮点是在降精度（`byte_width` 变小）的时候才 warn。** 升精度不警告。
- **测试里 `s` 列 `Utf8` 不变、`f` 列 `Float16 → Float64`、`i` 列 `Int32 → Int8`。** 一篇测试串了好几种。
- **`List` → `FixedSizeList` 相等后还要递归转元素。** 用 `coerce_array(array, exp_field)`。
- **测试里那个 batch 有四列 `fl`、`s`、`f`、`i`。** 目标 schema 也是四列。
- **`FixedSizeList` 同尺寸时递归转的是 `actual_sub.values()`。** 不是整列。
- **`coerce_schema` 是 `pub`、`coerce_schema_batch` 不是。** 表里写了各自的可见性。
- **`List` 维度不等时报 `SchemaError`。** 不会静默截断。
- **函数表五行在本文件、一行在 `data/inspect.rs`。** 别把它们混在一起看。
- **`cast_float_array` 按目标 `DataType` 三选一。** 分别是 `Float16Type`、`Float32Type`、`Float64Type`。
- **测试名字只提 list 转 fixed size list。** 但测试里还转了浮点与整数。
- **`repeat_with(move || s.clone())` 每批给一份 `s`。** 不是一次用完。
- **测试最后一行是 `assert_eq!(batch, &expected)`。** 比较的是整批的数据。
- **逐字段那段从 `schema.fields().iter()` 来。** 列按 `field.name()` 找。
- **测试里把流 `collect::<Vec<_>>()` 得到一个结果。** 断言 `batches.len() == 1`。
- **测试的 `reader` 用 `into_iter().map(Ok)` 把 batch 包进去。** 一个 batch。
- **找不到列时 `column_by_name` 给 `None`。** 被 `ok_or_else` 转成错误。
- **测试的 `expected_schema` 里 item 字段与源只差类型。** 可空性不变。
## 源码落点

- [`coerce_schema`](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/data/sanitize.rs#L166-L179)：`reader.schema() == schema`、`repeat_with(move || s.clone())`、`RecordBatchIterator::new(batches, schema)`。
- [`coerce_array` 的浮点分支](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/data/sanitize.rs#L52-L80)：`can_cast_types`、`is_floating()`、`byte_width()`、`warn!`、`cast_float_array`。
- [`FixedSizeList` 与 `List` 分支](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/data/sanitize.rs#L81-L140)：`dim == exp_dim`、`infer_dimension::<Int32Type>`、`infer_dimension::<Int64Type>`、`expected dimension`。
- [`coerce_schema_batch`](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/data/sanitize.rs#L143-L164)：`batch.schema() == schema`、`column_by_name`、`Column {} not found`。
- [测试 `test_coerce_list_to_fixed_size_list`](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/data/sanitize.rs#L194-L255)：`FixedSizeList(Float32 item, 64)` 目标 `Float16`、`Float16 → Float64`、`Int32 → Int8`。

## 参考

- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)：`rust/lancedb/src/data/sanitize.rs`，本页所有符号的出处。
- [LanceDB 官方文档](https://lancedb.github.io/lancedb/)：本页只用它说明 LanceDB 这个项目本身。

## 与主核 / AI 的关系

这一页是 LanceDB 的 `data/sanitize.rs`：`coerce_schema` 把 `RecordBatchReader` 按目标 `Schema` 逐批强转；同型 clone、`can_cast_types` 就走 `cast`、浮点降精度先 `warn!` 再 `cast_float_array`；目标 `FixedSizeList` 时源同尺寸递归转元素、源 `List`/`LargeList` 先 `infer_dimension` 并比维度；列表按名字找、找不到报 `Column {} not found`。需要记住三条边界——**schema 相等直接原样**、**浮点降精度只 warn 不拒绝**、**变长转定长要求每行等长**。
