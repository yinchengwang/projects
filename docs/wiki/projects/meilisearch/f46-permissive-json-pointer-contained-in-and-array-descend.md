---
project: meilisearch
feature: permissive-json-pointer-contained-in-and-array-descend
title: "一个宽松路径选择器用「两头都算包含」决定要不要继续下探：先试整串、再按点切后缀，遇到数组就透明穿过"
page_type: feature
schema_version: 2
refs:
  - path: crates/permissive-json-pointer/src/lib.rs
    symbols: [Document, SPLIT_SYMBOL, contained_in, visit_leaf_values, root_dot_suffixes, map_leaf_values, map_leaf_values_in_object, map_leaf_values_in_array, rmatch_indices, collect, any]
  - path: crates/file-store/src/lib.rs
    symbols: [FileStore, new, new_update, delete, Error, Result, UPDATE_FILES_PATH, NamedTempFile, Uuid, all_uuids, snapshot]
---

# 一个宽松路径选择器用「两头都算包含」决定要不要继续下探：先试整串、再按点切后缀，遇到数组就透明穿过

## 先讲个场景

文档里有嵌套字段，要按「`jean.age`」这样的路径取其中一个值。难点在于**键名里本身可能含点**：一个对象既可能有 `jean` → `age` 的嵌套，也可能直接有一个字面叫 `jean.age` 的键。

普通 JSON 指针（`/jean/age`）处理不了这个歧义；而这里的选择器语法是「用点连 — 但它**宽松**」：**两种解释都要试**。

这份代码（`permissive-json-pointer`）的做法是双管齐下：**先拿整条选择器在对象里直接查一次**（命中带点的字面键）；**再把选择器按点从右往左切成一串「前缀 + 后缀」对**，每一对都试着下探（命中嵌套）。


第二层麻烦在**「哪些值算叶子」**。一个对象下面可能还有对象、也可能是数组、也可能直接是个字符串。**只有走到「不是对象也不是数组」时才算叶子**——这条判断决定了递归何时停。

第三层是**更新文件的存放**：临时文件要建在哪、命名用什么、什么时候才「正式」变成更新文件。这套约定决定了崩溃后不会留下半成品。
## 一句话职责

`contained_in(selector, key)` 判断 `selector` 是否「包含」`key`（前缀关系 + 边界是点或结尾）。`visit_leaf_values` 先整查、再遍历 `root_dot_suffixes(selector)` 切出的每对 `(前缀, 后缀)` 递归下去。`map_leaf_values` 是它的可变版本，并且用「两头都算包含」来剪枝。

## 机制是什么

### `contained_in` 的三段判定

```
pub fn contained_in(selector: &str, key: &str) -> bool {
    selector.starts_with(key)
        && selector[key.len()..].chars().next().map(|c| c == SPLIT_SYMBOL).unwrap_or(true)
}
```

**这三个条件合起来定义了「路径上的前缀」**：

1. `selector.starts_with(key)` —— `key` 是 `selector` 的前缀；
2. 取 `selector` 在 `key` 之后的那一段（`selector[key.len()..]`）的**第一个字符**；
3. 那个字符必须是 `.`；**或者根本取不到字符**（`map(...).unwrap_or(true)`）。

**第三条 `unwrap_or(true)` 是关键**：当 `selector` 与 `key` 完全相等时，切片是空的、`chars().next()` 返回 `None`——这时应当算匹配。**若写成 `unwrap_or(false)`，「完全相等」反而会被判为不包含。**

文档注释里的例子把边界说清楚了：`animaux.chien` 匹配 `animaux`，但 `animaux.ch` 不匹配 `animaux.chien`、`animaux` 也不匹配 `animaux.chien`（方向相反）。**「包含」在这里是单向的：选择器比键更长才算「选择器包含键」。**

<figure class="wiki-viz" data-viz="meili-f46-permissive-pointer-three-matches" data-kind="flow-chart" data-title="点号切出的一串后缀"></figure>

<figure class="wiki-viz" data-viz="meili-f46-two-sided-containment" data-kind="matrix-grid" data-title="两头都算包含的剪枝"></figure>

### 「两头都算」是可变版本的剪枝条件

不可变的 `visit_leaf_values` 是「先整查、再按后缀切」，而可变的 `map_leaf_values_in_object` 用的是另一条判据：

```
let should_continue = selectors
    .iter()
    .any(|selector| contained_in(selector, &base_key) || contained_in(&base_key, selector));
```

**注意这里是「或」两侧都算**：选择器包含键（`selector` 更长）**或**键包含选择器（`base_key` 更长）。

这条双向判断的理由写在注释里：

> 「here if the user only specified `doggo` we need to iterate in all the fields of `doggo` so we check the contained_in on both side」

**用户只写了 `doggo` 而没写 `doggo.age`，那么遍历到 `doggo` 时 `base_key`（`doggo`）比选择器（`doggo`）相等，继续下探才能找到它下面的叶子。** 而「选择器包含键」那一侧则处理「用户写了更长的路径，当前这层正好是它的前缀」。

**两个方向的组合让「剪枝」不会剪错**：只要选择器与当前路径谁包含谁都算「还要往下走」。代价是**可能多走几步**（进了某个子树才发现没有匹配的叶子）。

### 数组被透明穿过

`visit_leaf_values` 的数组分支：

```
Some(Value::Array(values)) => {
    for subdocument in values {
        let Value::Object(subdocument) = subdocument else { continue; };
        visit_leaf_values(subdocument, suffix, visit)
    }
}
```

**它只对「对象元素」递归，非对象元素直接 `continue`。** 于是 `{"a": [{"b": 1}]}` 里选择器 `a.b` 能命中——**数组这一层被当作透明的、下标不出现在路径里**。

而 `map_leaf_values_in_array` 多做一件事：**它构建一个 `Vec<usize>` 的下标栈**（`base_array_indices` 加上当前元素的 `i`），传给回调 `mapper(&base_key, &array_indices, value)`。

**于是两个版本的差别是**：不可变版只想知道「命中了哪个值」（数组透明）；可变版还要告诉调用方「在第几个元素里」（下标传下去）。

那条注释「This avoids allocating twice」解释了它为什么先 `with_capacity(len + 1)` 再 `extend_from_slice` 再 `push`——**一次分配、之后每层只改最后一项**。


把这两层放在一起看，这个 crate 的核心是**「用一条判据决定要不要继续下探」**：选择器与当前路径之间是否存在任何包含关系。**有就下探、没有就跳过**——这条剪枝规则让它不至于遍历整棵文档树。
## 数据结构长什么样

### `SPLIT_SYMBOL` 是唯一的语法常量

```
pub const SPLIT_SYMBOL: char = '.';
```

一个点号既是分隔符又是 `contained_in` 的边界判断依据。**把它做成 `pub const` 而不是字面量，意味着「分隔符是点」这件事是公开契约**——调用方若想自己拼路径就得用同一个符号。

而 `contained_in` 里那句 `c == SPLIT_SYMBOL` 与 `root_dot_suffixes` 里的 `path.rmatch_indices('.')` **一处用常量、一处用字面量**。这条不一致不影响正确性，但若哪天改了 `SPLIT_SYMBOL`，后者不会跟着变。

### 三种遍历函数的参数形状

| 函数 | 文档参数 | 回调签名 |
|---|---|---|
| `visit_leaf_values` | `&Document`, `&str`, `&mut F` | `FnMut(&'a Value)` |
| `map_leaf_values_in_object` | `&mut Map`, `&[&str]`, `&str`, `&[usize]`, `&mut impl` | `FnMut(&str, &[usize], &mut Value)` |
| `map_leaf_values_in_array` | `&mut [Value]`, `&[&str]`, `&str`, `&[usize]`, `&mut impl` | 同上 |

**不可变版只需要「值」，可变版需要「完整键、数组下标、以及一个可写引用」。** 这条差异决定了两者的签名——而「两个版本不共用一份实现」也在这里：一个要写、一个不要。

### `FileStore` 的命名与它的一个常量

```
const UPDATE_FILES_PATH: &str = "updates/updates_files";
```

它把更新文件的存放路径固定成一个常量。而 `FileStore` 结构只有一个 `path: PathBuf` 字段——**构造时 `create_dir_all` 确保目录存在**。

`new_update()` 返回 `(Uuid, File)`：`Uuid::new_v4()` 生成一个 v4（随机）标识、`NamedTempFile::new_in(&self.path)` 在指定目录里建临时文件。**两者分开返回，是为了让调用方能先拿到 id、之后用 id 去 `persist`。**


### 一个返回值的三层形态

`map_leaf_values` 的两条返回值路径值得对照：不可变版只给「值」、可变版还给「键与下标」。**这条差异说明可变版要考虑「改完怎么对上原来是哪个位置」**——若只回调值，调用方不知道改的是哪个元素。

而两个版本的文档例子几乎对称（`visit_leaf_values` 例子里 `jean.age` 既命中嵌套的 `8` 又命中字面的 `"young"`）——**它们其实是在演示同一件事的两个视角**。

`Document` 这个类型别名 `Map<String, Value>` 让签名变短。**它出现在所有顶层函数的参数里，于是「顶层必须是一个对象」这条约束由类型表达**——数组不能作为顶层文档。

顺带看 `file-store` 的 `snapshot(uuid, dst)`：它把某个更新文件**复制**到 `dst` 下的 `updates/updates_files` 子目录里，并先 `create_dir_all`。**这里是复制而不是重命名**——因为快照要保留原文件。

`FileStore::new_update_with_uuid` 与 `new_update` 的差别只在「id 由谁给」：前者接收一个 `u128` 再转成 `Uuid`、后者自己 `Uuid::new_v4()`。**两条入口对应两种场景**——「调用方已有 id」与「随便给一个」。「已有 id」那条显然是为了让调用方能预先确定文件名。

`FileStore` 的作者还留了 `new_update_with_uuid` 这样一条「由调用方指定标识」的入口——**它接收 `u128` 而不是 `Uuid`**，于是在结构上就允许传入任意 128 位整数。
## 怎么实现的

### `root_dot_suffixes` 用一个迭代器切出所有切法

```
fn root_dot_suffixes(path: &str) -> impl Iterator<Item = (&str, &str)> {
    path.rmatch_indices('.').map(|(index, _)| (&path[0..index], &path[index + 1..]))
}
```

**`rmatch_indices('.')` 返回所有点号的位置（从右往左）**，每个位置切成 `(前缀, 后缀)` 一对。例如 `"a.b.c"` 得到 `("a.b", "c")` 与 `("a", "b.c")`。

**这条切法穷尽了「第一个点出现在哪」的所有可能**——于是带点字面键（`"a.b"` 整个是一个键）与嵌套（`"a"` 下有 `"b"`）两种解释都被覆盖。

注意它返回 `impl Iterator` 而不分配——**切出来的两段都是 `&str` 切片**，指向原串。

### `FileStore` 的 `persist` 用重命名而不是复制

```
pub fn persist(&self, uuid: Uuid, update_file: File) -> Result<()> {
    update_file.file.persist_non_empty(self.path.join(uuid.to_string()))?;
    Ok(())
}
```

（这段看的是它的意图）临时文件在同一个目录下建、之后**重命名**到最终名字——**同目录内重命名是原子的**，于是「写到一半崩溃」不会留下一个看起来完整的文件。

**「临时文件建在目标目录里」是这条做法成立的前提**：若建在 `/tmp` 而目标在另一个文件系统，重命名会失败、只能退回复制。




`compute_total_size` 在算总大小时用了 `unwrap_or_default()` 接住单个文件的失败——**某个文件算不出大小就按 0 计**。这条「部分失败仍给出总数」的做法让大小统计不会被单个坏文件阻断。
## 一次操作里数据怎么变

设文档是 `{"jean": {"age": 8}, "jean.age": "young"}`，选择器 `jean.age`。

**第一步整查**：`document.get("jean.age")` 命中那个字符串 `"young"`——交给回调。**于是带点字面键被找到。**

**第二步拆后缀**：`rmatch_indices('.')` 只有一个点，切出 `("jean", "age")`。查 `document.get("jean")` 是个对象，于是递归 `visit_leaf_values(subdocument, "age")`。

**递归里**：先整查 `subdocument.get("age")` 命中 `8`——交给回调。再拆：`"age"` 没有点，`root_dot_suffixes` 为空，结束。**最终回调被调两次：`"young"` 与 `8`。**

**两条解释都命中，都被访问。** 若某个文档只有其中一种，就只有一次回调。

再看数组：文档 `{"dogs": [{"name": "rex"}, "not-an-object", {"name": "lupa"}]}`，选择器 `dogs.name`。拆出 `("dogs", "name")`、`document.get("dogs")` 是数组；遍历元素——第一个是对象、递归到 `{"name": "rex"}` 命中 `"rex"`；`"not-an-object"` 不是对象、`continue`；第三个命中 `"lupa"`。**回调两次，字符串元素被跳过。**

可变版跟着下标：`map_leaf_values_in_array` 对三个元素各记一次 `i`（0、1、2），但只有对象元素才递归——**于是回调拿到的下标是 0 与 2，没有 1**。


第六个场景是「选择器写着 `doggo` 而文档里 `doggo` 下有几十个字段」：`contained_in(&base_key, selector)` 为真（键包含选择器），于是下探，**把 `doggo` 下面所有叶子都回调一遍**。

这条行为是注释里那句「we need to iterate in all the fields of `doggo`」的直接后果。**若只判断「选择器包含键」，这里就会被剪掉**——于是「只写父路径想让它全选中」的用法会失效。

第七个场景是「选择器里有点而文档里没有对应的嵌套」：`jean.age` 在前缀 `jean` 下找不到 `age`，那次递归里 `document.get("age")` 返回 `None`，`root_dot_suffixes("age")` 为空——**回调一次也没被调、也不报错**。

这条「找不到就静默」的行为是这条路径的默认：**它不认为「选择器没匹配上」是错误**。于是调用方拿到的只是一次空回调。

第八个场景是「文档是空对象」：`document.is_empty()` 为真，函数直接返回。**这次连整查都不做**——空对象的整查本来也不会命中，但那条早退省掉了后面的迭代器构造。

第九个场景是「数组里套数组」：`map_leaf_values_in_array` 遇到数组元素仍是数组时再递归 `map_leaf_values_in_array`，**下标栈因此变成两级**——回调能拿到「外层第几、内层第几」。
## 关键取舍

- **宽松路径（两种解释都试）。** 带点字面键与嵌套都能查；代价是两条路径都被访问。
- **`contained_in` 用 `unwrap_or(true)`。** 完全相等算包含；代价是这条「空切片即匹配」容易写反。
- **可变版用「两头都算包含」剪枝。** 两个方向都不会剪错；代价是可能多走几步。
- **数组透明穿过（不可变版）。** 下标不进路径串；代价是「在哪个元素里」这条信息丢失。
- **可变版把下标栈传下去。** 调用方知道下标；代价是每层维护一份 `Vec`。
- **`SPLIT_SYMBOL` 一处用常量一处用字面量。** 两处读起来都清楚；代价是改常量时后者不跟着变。
- **临时文件建在目标目录里再重命名。** 重命名原子；代价是要求同文件系统。

## 边界与常见误解

- **`contained_in` 是单向的。** 「选择器包含键」要求选择器更长或相等。
- **完全相等算包含。** 靠 `unwrap_or(true)`，写反就错。
- **可变版两头都判断。** 只写父路径也能下探到叶子。
- **不可变版数组透明。** 下标不进路径；可变版才传下标。
- **数组里的非对象元素被跳过。** `let ... else { continue; }`。
- **`root_dot_suffixes` 穷尽所有切法。** 每个点号位置切一刀。
- **`FileStore` 的临时文件建在目标目录内。** 于是重命名不会跨文件系统。

- **`doggo` 会命中 `doggo` 下面所有叶子。** 因为键包含选择器也算继续。
- **`Document` 是对象类型别名。** 数组不能当顶层文档。
- **选择器没匹配上不报错。** 只是回调一次也不被调。
- **`root_dot_suffixes` 返回借用切片。** 不分配新字符串。
- **空文档直接早退。** 连整查都不做。
- **`all_uuids` 跳过以点开头的文件名。** 那些是还没改名的临时文件。
- **`snapshot` 是复制不是重命名。** 它保留原更新文件。
- **数组里套数组时下标栈是两级的。** 回调能拿到每一层的下标。
- **`compute_total_size` 对单个文件失败按零计。** 总数不会因一个坏文件被阻断。
- **`select_values` 返回的是新文档。** 它不修改原文档（那是 `map_leaf_values` 的事）。
## 源码落点

- [分隔符与包含判定](/D:/opensource-repos/search/meilisearch/crates/permissive-json-pointer/src/lib.rs#L9-L31)：`SPLIT_SYMBOL = '.'`、`contained_in` 的三段与 `unwrap_or(true)`、文档注释里的七个例子。
- [先整查再拆后缀](/D:/opensource-repos/search/meilisearch/crates/permissive-json-pointer/src/lib.rs#L62-L88)：空文档早退、`document.get(selector)` 整查、`root_dot_suffixes` 遍历与对象/数组两个分支、`let ... else { continue; }`。
- [穷尽所有切法的迭代器](/D:/opensource-repos/search/meilisearch/crates/permissive-json-pointer/src/lib.rs#L90-L92)：`rmatch_indices('.')` 与 `(&path[0..index], &path[index + 1..])`。
- [两头都算包含的剪枝](/D:/opensource-repos/search/meilisearch/crates/permissive-json-pointer/src/lib.rs#L139-L169)：`base_key` 的拼接、那条「if the user only specified doggo」的注释、`contained_in(selector, &base_key) || contained_in(&base_key, selector)`。
- [下标栈的一次分配](/D:/opensource-repos/search/meilisearch/crates/permissive-json-pointer/src/lib.rs#L171-L194)：`Vec::with_capacity(len + 1)`、`extend_from_slice`、`push(0)`、每层改 `last_mut()` 与那条「avoids allocating twice」。
- [文件存放常量与错误类型](/D:/opensource-repos/search/meilisearch/crates/file-store/src/lib.rs#L9-L27)：`UPDATE_FILES_PATH`、`Error` 的四个变体（含 `#[from]` 转发）。
- [`FileStore` 的构造与新更新](/D:/opensource-repos/search/meilisearch/crates/file-store/src/lib.rs#L29-L50)：`create_dir_all`、`NamedTempFile::new_in(&self.path)`、`Uuid::new_v4()` 与 `(uuid, update_file)` 的返回。

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/permissive-json-pointer/src/lib.rs` 与 `crates/file-store/src/lib.rs`，本页所有符号的出处。
- [serde_json 的 `Value`](https://docs.rs/serde_json/latest/serde_json/enum.Value.html)：本页只用它确认「值有 Object/Array/标量三种形态」这条类型事实。

## 与主核 / AI 的关系

这是「让一条路径同时兼容带点字面键与嵌套」的做法：先整查、再按点穷尽切法、可变版用两头都判断来剪枝、数组透明穿过并把下标带下去。需要记住的三条边界是——`contained_in` 是单向前缀、`unwrap_or(true)` 让完全相等算匹配、以及不可变版丢下标而可变版传下标。把第二条写反，会让「选择器恰好等于键」这条最常见的情况反而匹配不上。
