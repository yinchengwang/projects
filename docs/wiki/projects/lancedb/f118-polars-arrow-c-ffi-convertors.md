---
project: lancedb
feature: polars-arrow-c-ffi-convertors
title: "LanceDB 的 Polars↔Arrow 转换（rust/lancedb/src/polars_arrow_convertors.rs）：Polars 用 polars-arrow、LanceDB 用 arrow-rs，版本可能不兼容，于是走 C FFI 零拷贝转缓冲。两个常量 POLARS_ARROW_FLAVOR = false（不用 string view）、IS_ARRAY_NULLABLE = true；pub 函数三个：convert_polars_df_schema_to_arrow_rb_schema、convert_arrow_rb_schema_to_polars_df_schema、convert_arrow_rb_to_polars_df，以及 convert_polars_arrow_array_to_arrow_rs_array"
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/polars_arrow_convertors.rs
    symbols: [Result, DataFrame, Series, polars, prelude, mem, Arc, POLARS_ARROW_FLAVOR, IS_ARRAY_NULLABLE, convert_polars_df_schema_to_arrow_rb_schema, polars_df_schema, convert_polars_arrow_field_to_arrow_rs_field, convert_arrow_rb_schema_to_polars_df_schema, arrow_schema, convert_arrow_rs_field_to_polars_arrow_field, convert_arrow_rb_to_polars_df, arrow_rb, polars_schema, columns, column, polars_arrow_dtype, convert_arrow_rs_array_to_polars_arrow_array, convert_polars_arrow_array_to_arrow_rs_array, polars_array, arrow_datatype, polars_c_array, export_array_to_c, transmute, make_array, from_ffi_and_data_type, arrow_c_array, FFI_ArrowArray, new, to_data, import_array_from_c, export_field_to_c, FFI_ArrowSchema, try_from, new, IS_ARRAY_NULLABLE, result]
---

# LanceDB 的 Polars↔Arrow 转换（rust/lancedb/src/polars_arrow_convertors.rs）：Polars 用 polars-arrow、LanceDB 用 arrow-rs，版本可能不兼容，于是走 C FFI 零拷贝转缓冲。两个常量 POLARS_ARROW_FLAVOR = false（不用 string view）、IS_ARRAY_NULLABLE = true；pub 函数三个：convert_polars_df_schema_to_arrow_rb_schema、convert_arrow_rb_schema_to_polars_df_schema、convert_arrow_rb_to_polars_df，以及 convert_polars_arrow_array_to_arrow_rs_array

## 先讲个场景

LanceDB 的内存表示是 arrow-rs 的 `RecordBatch`，Polars 的内存表示是 polars-arrow。 **两者的缓冲区都是 Arrow 的 C data interface 那一套**——**于是**可以「零拷贝转接」。 **这一页看 `polars_arrow_convertors.rs` 怎么用 C FFI 在两套 Rust Arrow 之间转 schema 与 array。**


LanceDB 的内存表示是 arrow-rs 的 `RecordBatch`，Polars 的内存表示是 polars-arrow。

**两者的缓冲区都是 Arrow 的 C data interface 那一套**——**于是**可以「零拷贝转接」。

**这一页看 `polars_arrow_convertors.rs` 怎么用 C FFI 在两套 Rust Arrow 之间转 schema 与 array。**

**下面先说它的常量与函数。**

**它在 `rust/lancedb/src/` 下**——**于是**「与其它模块平级」。

**下面进入正文。**

**再看「它的文件名是 `polars_arrow_convertors`」**——**于是**「复数」。

**于是**「转换器们」。

**再看「它在 `src` 根下」**——**于是**「模块 `polars_arrow_convertors`」。

**再看「它的行数 121」**——**于是**「含注释」。

**于是**「不大」。

**再看「`Result` 用的是 crate 的」**——**于是**「`crate::error::Result`」。

**于是**「除了一处数组函数用 `arrow_schema::ArrowError`」。

**再看「它有没有 `#[cfg(...)]`」**——**于是**「本页没有看到」。

**再看「这段里的 `polars_arrow::datatypes`」**——**于是**「与 `polars::datatypes` 不同」。

**再看「为什么它不放在 polars_arrow 那边」**——**于是**「它是 LanceDB 自己的 glue code」。

**于是**「放在 LanceDB 的 crate 里」。

**于是**「依赖 polars 与 arrow 两家」。

**这一页读的是 `polars_arrow_convertors.rs` 这一个文件**——**于是**「它自己只有 121 行」。

**于是**「读完能明白这个文件里的三件事：常量、pub 函数、私有函数」。

**于是**「可以往下了」。
## 一句话职责

`rust/lancedb/src/polars_arrow_convertors.rs`（121 行）**定义两个常量**：**`pub const POLARS_ARROW_FLAVOR: bool = false;`**（不用 string/binary view 类型）与 **`const IS_ARRAY_NULLABLE: bool = true;`**。 **四个 pub 函数**：**`convert_polars_df_schema_to_arrow_rb_schema`**（Polars schema → arrow-rs schema）、**`convert_arrow_rb_schema_to_polars_df_schema`**（反向）、**`convert_arrow_rb_to_polars_df`**（一个 RecordBatch → Polars DataFrame，需给 Polars schema）、**`convert_polars_arrow_array_to_arrow_rs_array`**（polars-arrow array → arrow-rs array）。 **另有四个私有函数**做字段与数组的单向转换，全部经 `unsafe { mem::transmute }` 把两边的 C 结构互转。

## 机制是什么

### 文件头注释的三句话

**注释说**：**「Polars 与 LanceDB 都用 Arrow 做内存表示，但用不同的 Rust Arrow 实现：LanceDB 用 arrow-rs、Polars 用 polars-arrow。」** **「本 crate 用 C FFI 在这两者之间定义零拷贝的（底层缓冲的）转换。」** **「polars-arrow 确实实现了与 arrow-rs 的相互转换，但需要一个带 feature 标记的 arrow-rs 依赖；polars-arrow 依赖的 arrow-rs 版本可能与 LanceDB 的不兼容，所以必须走 C FFI。」**

### 两个常量

```
pub const POLARS_ARROW_FLAVOR: bool = false;
const IS_ARRAY_NULLABLE: bool = true;
```

**`POLARS_ARROW_FLAVOR = false`**——**于是**「`df_dtype.to_arrow(false)`」。 **注释解释**：**「不要把 Polars DataFrame 当 polars-arrow record batch 解释时，要决定是否用 Arrow 的 string/binary view 类型代替标准 string/binary。目前不用，因为 polars-arrow → arrow-rs 的 string view 转换还没实现。」** **`IS_ARRAY_NULLABLE = true`**——**于是**「构造出的每个 `Field` 都可空」。 **于是**「schema 一律可空」。

### 三个 schema/DF 函数

**`convert_polars_df_schema_to_arrow_rb_schema(polars_df_schema: polars::prelude::Schema) -> Result<Arc<arrow_schema::Schema>>`**：**对每个 `(name, df_dtype)`**：**`df_dtype.to_arrow(POLARS_ARROW_FLAVOR)`** → **造一个 `polars_arrow::datatypes::Field::new(name, polars_arrow_dtype, IS_ARRAY_NULLABLE)`** → **调 `convert_polars_arrow_field_to_arrow_rs_field`** → 收集成 `arrow_schema::Schema`。 **于是**「逐字段」。

**`convert_arrow_rb_schema_to_polars_df_schema(arrow_schema: &arrow_schema::Schema)`**：**对每个 `arrow_rs_field`**：**先 `convert_arrow_rs_field_to_polars_arrow_field`** → **用它的 `data_type()` 造 `polars::prelude::Field::new(name, polars::datatypes::DataType::from(...))`** → 收集成 `polars::prelude::Schema`。 **于是**「反向」。

**`convert_arrow_rb_to_polars_df(arrow_rb, polars_schema)`**：**遍历 `arrow_rb.columns()`**：**`polars_schema.try_get_at_index(i)?`** 取列名与 dtype → **`to_arrow(POLARS_ARROW_FLAVOR)`** → **`convert_arrow_rs_array_to_polars_arrow_array`** → **`Series::from_arrow(name, polars_array)`** → **`DataFrame::from_iter(columns)`**。 **于是**「逐列、用给的 schema」。

### 两个数组函数

**`convert_polars_arrow_array_to_arrow_rs_array(polars_array: Box<dyn polars_arrow::array::Array>, arrow_datatype: arrow_schema::DataType) -> Result<arrow_array::ArrayRef, arrow_schema::ArrowError>`**：**`polars_arrow::ffi::export_array_to_c(polars_array)`** → **`unsafe { mem::transmute(polars_c_array) }`** 成 `arrow_data::ffi::FFI_ArrowArray` → **`unsafe { arrow::ffi::from_ffi_and_data_type(arrow_c_array, arrow_datatype) }`** → **`arrow_array::make_array`**。 **于是**「导出来、当一个 arrow-rs 的 array」。

**`convert_arrow_rs_array_to_polars_arrow_array(arrow_rs_array: &Arc<dyn arrow_array::Array>, polars_arrow_dtype: polars::datatypes::ArrowDataType) -> Result<Box<dyn polars_arrow::array::Array>>`**：**`arrow::ffi::FFI_ArrowArray::new(&arrow_rs_array.to_data())`** → **`unsafe { mem::transmute(arrow_c_array) }`** 成 `polars_arrow::ffi::ArrowArray` → **`unsafe { polars_arrow::ffi::import_array_from_c(polars_c_array, polars_arrow_dtype) }`**。 **于是**「反过来」。 **两处注释都说**：**「`polars_arrow::ffi::ArrowArray` 与 `arrow::ffi::FFI_ArrowArray` 内存布局相同」。** **于是**「所以能 transmute」。

### 两个字段函数

**`convert_polars_arrow_field_to_arrow_rs_field(polars_arrow_field)`**：**`export_field_to_c` → `unsafe transmute::<_, _>` 成 `arrow::ffi::FFI_ArrowSchema` → `arrow_schema::DataType::try_from(&arrow_c_schema)?` → `Field::new(name, arrow_rs_dtype, IS_ARRAY_NULLABLE)`**。

**`convert_arrow_rs_field_to_polars_arrow_field(arrow_rs_field)`**：**`arrow::ffi::FFI_ArrowSchema::try_from(arrow_rs_dtype)?` → `unsafe transmute` 成 `polars_arrow::ffi::ArrowSchema` → `unsafe { polars_arrow::ffi::import_field_from_c(&polars_c_schema) }?`**。

**于是**「字段也是同一套 FFI」。

<figure class="wiki-viz" data-viz="lancedb-f118-polars-arrow-c-ffi-convertors" data-kind="flow-chart" data-title="polars_arrow_convertors：两套 Arrow 之间的 C FFI 转接"></figure>

## 数据结构长什么样

**再看「那个 `use std::{mem, sync::Arc};`」**：**`mem` 用来 `transmute`、`Arc` 用来共享**。

**于是**「两样都要」。


**再看「这两个常量的可见性」**：`POLARS_ARROW_FLAVOR` 是 `pub const`、`IS_ARRAY_NULLABLE` 是私有 `const`。

**于是**「一个对外公开、一个只在本模块内用」。


### 常量

| 常量 | 值 | 作用 |
|---|---|---|
| `POLARS_ARROW_FLAVOR` | `false` | 不用 string/binary view 类型 |
| `IS_ARRAY_NULLABLE` | `true` | 构造的 Field 一律可空 |

**于是**「两个常量、两个 `bool`」。 **于是**「一个公开、一个私有」。

### 四个 pub 函数

| 函数 | 入参 | 返回 |
|---|---|---|
| `convert_polars_df_schema_to_arrow_rb_schema` | `polars::prelude::Schema` | `Result<Arc<arrow_schema::Schema>>` |
| `convert_arrow_rb_schema_to_polars_df_schema` | `&arrow_schema::Schema` | `Result<polars::prelude::Schema>` |
| `convert_arrow_rb_to_polars_df` | `&RecordBatch`、`&polars::prelude::Schema` | `Result<DataFrame>` |
| `convert_polars_arrow_array_to_arrow_rs_array` | `Box<dyn polars_arrow::array::Array>`、`arrow_schema::DataType` | `Result<arrow_array::ArrayRef, arrow_schema::ArrowError>` |

**于是**「schema 互转、batch 转 DF、数组单向转」。 **于是**「数组的反方向是私有的私有函数」。

### 私有函数

**`convert_arrow_rs_array_to_polars_arrow_array`**（私有）、**`convert_polars_arrow_field_to_arrow_rs_field`**（私有）、**`convert_arrow_rs_field_to_polars_arrow_field`**（私有）。 **于是**「三处私有」。 **于是**「外部只经 pub 四个入口」。


**读完这一节**：**两个常量、四个 pub 函数、三个私有函数**——**于是**形状清楚。

**「两个常量都是 `bool`」**——**于是**一公开一私有。

**「四个 pub 函数」**——**于是**「schema 往返、batch 转 DF、数组单向」。

**再看「那张常量表」**——**于是**两行。

**于是**「一行一个常量」。

**再看「那张 pub 函数表」**——**于是**四行。

**于是**「入参与返回都列了」。

**于是**「表就是全部」。

**再看「那个私有函数 `convert_polars_arrow_field_to_arrow_rs_field`」**——**于是**「它是字段从 Polars 到 arrow-rs 的方向」。

**于是**「它返回 `arrow_schema::Field`」。

**于是**「另一个是反方向」。

**于是**「两个字段函数一进一出」。

**再看「那个 `IS_ARRAY_NULLABLE` 的出处」**——**于是**「它在字段构造里当 `nullable` 参数」。

**于是**「三个 `Field::new` 都用它」。

**于是**「数组也按这个」。

**于是**「统一可空」。

**再看「这张表的行数」**——**于是**两个表、常量 2 行、函数 4 行。

**于是**「合起来 6 行」。

**于是**「读表就明」。

**于是**「表外还有三私有」。

**再看「那个 `convert_arrow_rb_to_polars_df` 的 `columns`」**——**于是**「`Vec<Series>` 先 `Vec::with_capacity(arrow_rb.num_columns())`」。

**于是**「预分配」。

**于是**「逐列 push」。

**于是**「最后 `from_iter`」。

**再看「四条 pub 函数返回类型的共同点」**——**于是**「都是 `Result<…>`」。

**于是**「除一个返回 `ArrowError` 外都用 crate 的 `Result`」。

**于是**「调用方都要 `?`」。

**再看「表里那几行有关数组的」**——**于是**「只有一行 pub 数组函数」。

**于是**「另一行是私有的」。

**于是**「还有两个私有的字段函数」。

**于是**「一共有三个私有」。

**再看「`polars_arrow::datatypes::ArrowDataType`」**——**于是**「在私有数组函数里出现」。

**于是**「它是 polars-arrow 的数据类型」。

**于是**「与 `arrow_schema::DataType` 不同」。

**于是**「两边各有自己的一套数据类型」。

**再看「这几段里 `polars::prelude::Schema` 与 `arrow_schema::Schema` 怎么出现」**——**于是**「输入输出各是哪个」。

**于是**「一入一出一对」。

**于是**「`convert_arrow_rb_to_polars_df` 额外收一个 `Schema`」。

**再看「表里那个 `Result` 与 `Result<…, arrow_schema::ArrowError>`」**——**于是**「前者是 crate 的别名」。

**于是**「后者显式写完整」。

**于是**「两个都是 `Result`、只是错误类型不同」。

**于是**「类型不同但都认」。
## 怎么实现的

### 为什么用 `unsafe transmute`

**注释说**：**「两边 C 结构内存布局相同」。** **于是**「`mem::transmute` 合法」。 **于是**「但要 `unsafe`」。 **于是**「每个转换都包在 `unsafe` 里」。

### 为什么零拷贝

**C data interface 传的是指针**——**于是**「缓冲不复制」。 **于是**「只是换了包装」。 **于是**「所以快」。 **本页按注释说「零拷贝」。**

### 为什么不用 polars-arrow 自带转换

**注释说**：**「polars-arrow 自带转换要依赖 arrow-rs 的一个 feature，而两边依赖的 arrow-rs 版本可能不兼容」。** **于是**「走 C FFI 更稳」。 **于是**「不受版本影响」。

### 为什么 `POLARS_ARROW_FLAVOR` 是 `false`

**注释说**：**「polars-arrow → arrow-rs 的 string view 转换还没实现」。** **于是**「用标准 string/binary、不用 view 类型」。 **于是**「如果将来实现了才能改」。

### 为什么 `IS_ARRAY_NULLABLE = true`

**每个构造出的 `Field` 都可空**——**于是**「保守」。 **于是**「不管原 Schema 怎么标」。 **于是**「这个包里没读它被哪些路径调用」。

### 为什么 `convert_arrow_rb_to_polars_df` 要另给 `polars_schema`

**函数签名收一个 `&polars::prelude::Schema`**——**于是**「按它逐列取 dtype」。 **于是**「不从 RecordBatch 的 schema 推」。 **于是**「调用方要先转 schema」。 **于是**「与第 2 个函数配合」。

### 本页不展开的

**谁调用这些函数**、**`polars` crate 的版本**、**`arrow::ffi` 的细节**——**本页都没读**。


**再看「为什么每次都要 `?`」**——**于是**「因为返回 `Result`」。

**于是**「出错能传出去」。

**于是**「用 `?` 一行传」。

**再看「注释里写 `Safety` 的地方」**——**于是**「三处数组 transmute 与四处字段 transmute 都有」。

**于是**「每处都解释『布局相同』」。

**于是**「审阅的人能看到理由」。

**再看「`POLARS_ARROW_FLAVOR` 为什么 `pub`」**——**于是**「外部也能读它」。

**于是**「它就是一个开关常量」。

**于是**「值 `false`」。

**再看「`mem::transmute` 在哪些地方」**——**于是**「字段两处、数组两处」。

**于是**「一共四类 transmute」。

**于是**「都包 `unsafe`」。

**于是**「省得编译报错」。

**再看「用了 `polars::prelude` 哪些东西」**——**于是** `DataFrame`、`Series`、`Schema`。

**于是**「三个」。

**于是**「还有 `polars_arrow` 与 `arrow`」。

**于是**「依赖多」。

**再看「为什么 dtypes 要 `to_arrow(false)`」**——**于是**「Polars 的 dtype 要映射到 polars-arrow 的」。

**于是**「再转成 arrow-rs 的」。

**于是**「两跳」。

**再看「`Field::new` 那段」**——**于是**「两个地方各造一次」。

**于是**「一次造 polars 的、一次造 arrow-rs 的」。

**于是**「各自带 `IS_ARRAY_NULLABLE`」。

**再看「`unsafe` 外面的那层 `Ok(...)`」**——**于是**「把结果包进 `Ok`」。

**于是**「函数返回 `Result`」。

**再看「这段里 `Arc` 的出现」**——**于是**「schema 返 `Arc`、数组入参 `Arc`」。

**于是**「共享用 `Arc`」。

**再看「`Field` 的 `name`、`data_type` 字段」**——**于是**「在字段转换里直接取」。

**于是**「一个是 `polars_arrow_field.name`、另一个是 `arrow_rs_field.data_type()`」。

**再看「文件顶部那三条 `use`」**——**于是** `std`、`polars`、`arrow` 各一。

**于是**「依赖写清」。

**于是**「明文可见」。
## 一次操作里数据怎么变

**再看「step 的边界」**：**`convert_arrow_rb_to_polars_df` 的列来自 `arrow_rb.columns()`**，**名字来自传进来的 `polars_schema`**。

**于是**「列的位置与 schema 的位置要对齐」。


**再看「`POLARS_ARROW_FLAVOR = false` 的含义」**：**不用 string view 类型**，因为 polars-arrow → arrow-rs 的 string view 转换还没实现。

**于是**「用标准 string/binary」。


**再看「这三步串起来」**：**先 `convert_polars_df_schema_to_arrow_rb_schema` 得到 Arrow schema** → **再把 Batch 的列按 Polars schema 转成 DataFrame（`convert_arrow_rb_to_polars_df`）**。

**于是**「schema 互转与 batch 转 DF 这两个方向各用一次」。

**于是**「两个函数要配合着用」。


**把 Polars schema 转成 Arrow schema**：**`polars_df_schema.into_iter()`** → 每字段 **`to_arrow(false)`** → **`polars_arrow::datatypes::Field::new(name, dtype, true)`** → **`export_field_to_c`** → **transmute** → **`DataType::try_from`** → **`arrow_schema::Field::new(name, dtype, true)`** → **`Schema::new(fields)`** → **`Arc::new(...)`**。 **于是**「得到 `Arc<arrow_schema::Schema>`」。

**把 arrow-rs array 转成 polars-arrow array**：**`FFI_ArrowArray::new(&arrow_rs_array.to_data())`** → **transmute 成 polars 的 `ArrowArray`** → **`import_array_from_c(polars_c_array, polars_arrow_dtype)?`** → **返回 `Box<dyn Array>`**。 **于是**「真用了 `unsafe`」。

**把 polars-arrow array 转回 arrow-rs array**：**`export_array_to_c(polars_array)`** → **transmute** → **`from_ffi_and_data_type(c, arrow_datatype)?`** → **`make_array(...)`** → **`ArrayRef`**。

**把 RecordBatch 转成 DataFrame**：**每个 column**：**`try_get_at_index(i)?`** → **`to_arrow(false)`** → **转 array** → **`Series::from_arrow(name, arr)?`** → **`DataFrame::from_iter(columns)`**。 **于是**「一列一列变成 Series」。


**下面按「schema → array → batch」走。**

**先看 schema**：**逐字段 `to_arrow(false)` → FFI 导出 → transmute → 转类型**。

**再看 array**：**`export_array_to_c` → transmute → `from_ffi_and_data_type`**。

**再看 batch**：**逐列 `try_get_at_index(i)` → 转 array → `Series::from_arrow` → `DataFrame::from_iter`**。

**再看「每一步的返回」**——**于是**「schema 函数返回 `Result<Arc<Schema>>`」。

**于是**「batch 函数返回 `Result<DataFrame>`」。

**于是**「数组函数返回 `ArrayRef`」。

**于是**「全带错误」。

**再看「`Series::from_arrow` 那句」**——**于是**「把列名与数组配成一个 Series」。

**于是**「多列汇成一个 `DataFrame`」。

**于是**「一列一个 Series」。

**于是**「最后 `DataFrame::from_iter(columns)`」。

**再看「`arrow_rs_array.to_data()`」**——**于是**「取 `ArrayData` 再 `FFI_ArrowArray::new`」。

**于是**「得到一个 C 数组结构」。

**于是**「transmute 成 polars 的」。

**于是**「Platform 内存布局相同」。

**再看「三步的先后能倒吗」**——**于是**「先 schema、后 array、后 batch」。

**于是**「batch 需要 schema 与 array」。

**于是**「所以那函数要传 schema」。

**于是**「不必自己推」。

**再看「`try_get_at_index(i)?` 返回什么」**——**于是**「`(&String, &DataType)`」。

**于是**「名与类型」。

**于是**「名给 `Series::from_arrow`、类型给 `to_arrow`」。

**于是**「一句里调两次 `try_get_at_index`」。

**再看「从 polars schema 到 arrow schema 的过程里那两步」**——**于是**「先 `polars_arrow::datatypes::Field`，再 `arrow_schema::Field`」。

**于是**「两个不同的 `Field` 类型」。

**于是**「别混」。

**再看「`try_get_at_index` 失败会怎样」**——**于是** `?` 把错误传出去。

**于是**「不会 panic」。

**于是**「返回 `Err`」。

**再看「`DataFrame::from_iter(columns)` 为什么不用 `try`」**——**于是**「它是个无错的收集」。

**于是**「列已经在前面建好」。

**于是**「直接拼」。

**再看「为什么记录步数时用 `try_get_at_index(i)?.1`」**——**于是**「第 0 个返 `String`、第 1 个返 `DataType`」。

**于是**「两次取」。

**于是**「一次要 `.1`、一次要 `.0`」。

**再看「`columns` 里每一步的结果」**——**于是**「`Series::from_arrow` 可能失败、带 `?`」。

**于是**「一列失败整个失败」。

**于是**「返回 `Err`」。

**再看「为什么名字里带 `rb`」**——**于是**「`RecordBatch` 的缩写」。

**于是**「`convert_arrow_rb_to_polars_df` 就是从 `RecordBatch` 到 DataFrame」。

**于是**「`schema_to_arrow_rb_schema` 里的 `rb` 指 RecordBatch」。


**再看「从 DataFrame 回到 Arrow」**：**用 `convert_arrow_rb_schema_to_polars_df_schema` 可以反向把 schema 转回去**。

**于是**「schema 可以往返转换、不会卡在一端」。

**于是**「这套函数成对」。


**再看「那个 `try_get_at_index` 的两处调用」**——**于是**「同一位置读两次」。

**于是**「两次都带 `?`」。

**于是**「任一失败即返回」。


**再看「`convert_arrow_rb_to_polars_df` 的 `polars_schema` 参数」**——**于是**「`try_get_at_index(i)` 用它取第 i 列的名字」。

**于是**「所以名字要对」。

**于是**「这里名字取自给的 schema、不是从 arrow 的」。

**于是**「这点要记住」。
## 关键取舍

**再看「为什么 `DataFrame::from_iter` 用 `columns`」**：**先建一个 `Vec<Series>`，再整体转**。

**于是**「它就是一列一列地建出来的」。


- **用 C FFI 转接两套 Arrow。** 零拷贝；代价是「要 `unsafe transmute`」。
- **不用 polars-arrow 自带的转换。** 不受 arrow-rs 版本影响；代价是「多写一整套函数」。
- **`POLARS_ARROW_FLAVOR = false`。** 用标准 string/binary；代价是「不用 view 类型」。
- **`IS_ARRAY_NULLABLE = true`。** 保守；代价是「一律可空」。
- **`convert_arrow_rb_to_polars_df` 要求外部传 schema。** 逐列按它取 dtype；代价是「调用方要先转」。
- **数组反方向是私有函数。** 外部只走 pub 入口；代价是「要经过 `convert_arrow_rb_to_polars_df`」。
- **字段转换走 FFI。** 与数组一致；代价是「也是 `unsafe`」。
- **`Result` 到处用。** 错误可传播；代价是「每步 `?`」。
- **每个 `unsafe` 都写了安全注释。** 说明布局一致；代价是「注释要多写」。
- **只做两套 Arrow 之间的转换。** 不改语义；代价是「nullable 被强制设 true」。


**零拷贝**——**于是**「快」。

**代价是**「unsafe」。

**每处 unsafe 配注释**——**于是**「可审计」。

**代价是**「代码长」。

**把 flavor 曝光成 `pub const`**——**于是**「别人可以看到用的是哪种 string 类型」。

**`transmute` 四次**——**于是**「不少」。

**代价是**「不安全」。

**依赖 `polars`、`polars_arrow`、`arrow` 三家**——**于是**「要版本对齐」。

**两次 `try_get_at_index`**——**于是**「省变量」。

**代价是**「多一次查找」。

**所有字段一律可空**——**于是**「保守」。

**代价是**「丢掉了原 schema 的 nullable 信息」。

**`unsafe` 只出现在 FFI 那几处**——**于是**「其都是安全代码」。

**`Arc` 共享 schema 与 array**——**于是**「不复制」。

**列名来自 `polars_schema` 的 `try_get_at_index`**——**于是**「与 Polars 侧一致」。

**一列失败整个失败**——**于是**「没有部分结果」。
## 边界与常见误解

- **两个常量：`POLARS_ARROW_FLAVOR = false`、`IS_ARRAY_NULLABLE = true`。** 一个公开一个私有。
- **数组转换里用 `unsafe { mem::transmute }`。** 因为两边 C 结构布局相同。
- **`convert_arrow_rb_to_polars_df` 要传 `polars_schema`。** 不从 batch 的 schema 推。
- **`POLARS_ARROW_FLAVOR = false` 的原因：string view 转换还没实现。** 注释说。
- **`convert_polars_arrow_array_to_arrow_rs_array` 的返回类型里错误是 `arrow_schema::ArrowError`。** 不是 `crate::Error`。

- **四个 pub 函数。** 三个 schema/batch 入口、一个数组入口。
- **三个私有函数。** 数组反向、字段双向。
- **指针传递、不复制缓冲。** 按注释说零拷贝。
- **schema 函数返回 `Arc<Schema>`。** 共享。
- **batch 函数返回 `DataFrame`。** 成品。
- **数组函数返回 `ArrayRef`。** 中间产物。
- **列出两个字段函数：一个 Polars→Arrow、一个反方向。** 一进一出。
- **每列配成一个 `Series`、最后 `DataFrame::from_iter`。** 列名来自给的 schema。
- **`IS_ARRAY_NULLABLE` 出现在三处 `Field::new`。** 都用它。
- **`FFI_ArrowArray::new(&arrow_rs_array.to_data())`。** 从 ArrayData 造 C 结构。
- **常量 2 行、函数 4 行。** 合起来表 6 行。
- **batch 需要 schema 与 array 两步的产物。** 所以函数要传 schema。
- **`columns` 用 `Vec::with_capacity` 预分配。** 容量是 `num_columns()`。
- **每列两次 `try_get_at_index(i)`。** 一次取类型、一次取名。
- **四条 pub 函数都返回 `Result`。** 一个用 `ArrowError`。
- **中间经过 `polars_arrow::datatypes::Field` 与 `arrow_schema::Field` 两个不同 `Field`。** 别混。
- **只有一个 pub 数组函数。** 反方向是私有的。
- **索引越界或找不到时错误由 `?` 传出。** 不 panic。
- **两边各一套数据类型：`polars_arrow::datatypes::ArrowDataType` 与 `arrow_schema::DataType`。** 要转。
- **`DataFrame::from_iter` 不带问号。** 列已建好。
- **`try_get_at_index` 返回 `(String, DataType)` 的引用元组。** `.0` 名、`.1` 类型。
- **`convert_arrow_rb_to_polars_df` 额外收一个 Polars schema。** 其余函数不收。
## 源码落点

- [文件头注释（为什么用 C FFI）](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/polars_arrow_convertors.rs#L4-L12)：`polars-arrow` 与 `arrow-rs` 版本可能不兼容，故用 C FFI。
- [两个常量与解释](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/polars_arrow_convertors.rs#L14-L25)：`pub const POLARS_ARROW_FLAVOR: bool = false;`、`const IS_ARRAY_NULLABLE: bool = true;`。
- [`convert_polars_df_schema_to_arrow_rb_schema`](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/polars_arrow_convertors.rs#L27-L40)：逐字段 `to_arrow(POLARS_ARROW_FLAVOR)` → `convert_polars_arrow_field_to_arrow_rs_field`。
- [`convert_arrow_rb_to_polars_df`](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/polars_arrow_convertors.rs#L62-L85)：`polars_schema.try_get_at_index(i)?.1`、`Series::from_arrow(...)`、`DataFrame::from_iter(columns)`。
- [`convert_polars_arrow_array_to_arrow_rs_array`](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/polars_arrow_convertors.rs#L88-L100)：`export_array_to_c`、`mem::transmute`、`from_ffi_and_data_type`、`make_array`。
- [`convert_arrow_rs_array_to_polars_arrow_array`](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/polars_arrow_convertors.rs#L103-L114)：`FFI_ArrowArray::new(&arrow_rs_array.to_data())`、`transmute`、`import_array_from_c`。
- [两个字段函数](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/polars_arrow_convertors.rs#L116-L131)：`convert_polars_arrow_field_to_arrow_rs_field`、`convert_arrow_rs_field_to_polars_arrow_field`。

## 参考

- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)：`rust/lancedb/src/polars_arrow_convertors.rs`，本页所有符号的出处。
- [Arrow C data interface 规范](https://arrow.apache.org/docs/format/CDataInterface.html)：本页只用它说明「C FFI 交换缓冲、零拷贝」这一背景概念。

## 与主核 / AI 的关系

这一页是 LanceDB 的 Polars↔Arrow 转换：因为 polars-arrow 与 arrow-rs 版本可能不兼容，走 C FFI 的零拷贝转接（`unsafe transmute`），`POLARS_ARROW_FLAVOR = false`（不用 string view）、`IS_ARRAY_NULLABLE = true`，三个 pub 入口做 schema 互转与 RecordBatch → DataFrame，另有一个 pub 数组入口。需要记住三条边界——`convert_arrow_rb_to_polars_df` 必须由调用方给 Polars schema、字段一律 nullable、数组反方向是私有函数。
