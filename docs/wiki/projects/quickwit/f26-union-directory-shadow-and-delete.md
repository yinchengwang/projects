---
project: quickwit
feature: union-directory-shadow-and-delete
title: "叠加目录：读穿透找第一个命中的、写只落首个目录、删除却要扫遍所有目录"
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-directories/src/union_directory.rs
    symbols: [UnionDirectory, union_of, find_directory_for_path, convert_open_to_delete_error, get_file_handle, exists, atomic_read, open_write, delete, atomic_write, watch, sync_directory]
---

# 叠加目录：读穿透找第一个命中的、写只落首个目录、删除却要扫遍所有目录

## 先讲个场景
把三者放在一起看，叠加目录其实只做一件事：把「路径到目录」的映射固化成一张有序表，然后按操作类型选择用表头还是用整表。读与写用表头，删用整表，仅此而已。


一个 tantivy 索引需要从多个物理目录读文件。合并两个 split 时，输出的段文件在新目录里，而 `meta.json` 必须被新的替换、其余旧文件还得从原 split 目录读。最简单的做法是把所有文件拷到一起，但那样要复制整个索引。

叠加目录（union directory）是另一种答案：把若干目录排成一个列表，按位置决定谁覆盖谁。它不复制任何字节，只把路径查找变成一次列表扫描。代价是没有「按内容判断该用哪份」的智能——遮蔽完全由调用方决定的顺序造成。

这条路在 Quickwit 里被用得最重的一处是合并：merge_split_directories 造一个只含合并后 meta.json 的内存目录，再把它与输出目录、原 split 目录一起 union_of——meta.json 被影子目录遮蔽，其余文件仍从原 split 读。整个合并过程因此不需要把索引复制到一处。

## 一句话职责

`UnionDirectory` 只持有 `Arc<Vec<Box<dyn Directory>>>`。`find_directory_for_path` 从列表头开始找第一个 `exists(path)` 为真的目录；读操作（`get_file_handle`、`atomic_read`、`exists`）全部走这条查找；写操作（`open_write`、`atomic_write`、`watch`、`sync_directory`）**只发给 `directories[0]`**；而 `delete` 是唯一的例外——它会**遍历所有目录**，把每一份同名文件都删掉。

## 机制是什么

### 遮盖靠列表顺序，不靠文件名规则

结构注释写得很干脆：「若一个路径在所有目录里都存在，列表里第一个包含它的目录会遮蔽其他目录」。这条规则没有任何「按修改时间选新的」或「按扩展名分类」的复杂度——**位置就是优先级**。

`find_directory_for_path` 的实现是一个 `for` 循环，逐个 `directory.exists(path)?`，第一个为真就返回该目录的引用；循环完还没找到就返回 `OpenReadError::FileDoesNotExist(path)`。

因此读的行为是「穿透」：`meta.json` 若在第一个目录里有，就永远从第一个目录读；若不在，才去第二个。这条规则对每一层都成立，于是「第 k 层能读到」等价于「前 k-1 层都没有它」。这正是「影子 `meta.json` 目录 + 原 split 目录」能工作的原因——把只含合并后 `meta.json` 的目录放在列表首位，原 split 目录放在后面。

<figure class="wiki-viz" data-viz="quickwit-f26-union-read-order" data-kind="layer-graph" data-title="三层叠加：读写按不同规则择目录"></figure>

### 写只认第一个目录

`open_write`、`atomic_write`、`watch`、`sync_directory` 四个方法的实现都是同一句：`self.directories[0].…`。没有循环、没有判断——写路径不接受「第一个目录不可写」这种情形，也不做任何回退。

这条设计让叠加目录对写者而言等价于「第一个目录」，其余目录纯读。好处是「写入位置可预测」：只要有文件被写出来，它一定在首目录里。代价是首目录必须可写，若把只读目录放在首位，写入会直接在那一层报错，而不是被转给后面的目录。

### 删除是唯一的多目录操作

`delete` 的注释与实现都值得逐行看。注释说「删除则会被应用到所有包含该文件的目录」，实现是：

```text
found_file = false
for directory in directories:
    match directory.exists(path):
        Ok(true)  => directory.delete(path)?; found_file = true
        Ok(false) => {}
        Err(e)    => return Err(convert_open_to_delete_error(e))
if !found_file: return Err(FileDoesNotExist(path))
```

三处细节各自有理由：

其一，**先 `exists` 再 `delete`**——注释写明「为了支持只读目录」。若直接 `delete`，只读目录会报错从而中断整个删除；先问一句就知道该不该动它。

其二，**任何一个目录删除失败就立刻 `?` 返回**。没有「尽力而为、失败也继续删后面的」这种语义：中途某层报错，剩下的目录不会被处理。因此删除不是原子的，也不是幂等的——报错之后系统里可能已经删了一半。

其三，**`found_file` 只用来区分「一处都没删到」**。若所有目录都答 `exists == false`，最后返回 `DeleteError::FileDoesNotExist`，而不是静默成功。这条让「文件本来就不在」与「删成功了」区分得开。

<figure class="wiki-viz" data-viz="quickwit-f26-union-delete-sweep" data-kind="flow-chart" data-title="删除的四条去向：命中即删、跳过缺失、遇错即返、全无则报不存在"></figure>

## 数据结构长什么样

`Arc<Vec<Box<dyn Directory>>>` 这层嵌套有三重作用：`Arc` 让克隆便宜、`Vec` 保序、`Box<dyn Directory>` 让数量不确定的目录实现被当成同一种东西。若换成 `Vec<Arc<dyn Directory>>`，克隆整份列表就仍要复制 `Vec` 本身；这里的取舍是「列表不可变、只在构造时建立」。

因为列表在构造后不再改变，`find_directory_for_path` 不需要任何同步——它是纯顺序扫描，没有锁、没有缓存、没有索引。这份简单性换来的是每次读都要做若干次 `exists` 探测，而探测器本身又是一次目录层的调用。

### 一个字段与一个转换函数

| 成员 | 形态 | 说明 |
|---|---|---|
| `directories` | `Arc<Vec<Box<dyn Directory>>>` | 目录列表，位置即优先级 |
| `union_of` | 关联函数 | 接受 `Vec<Box<dyn Directory>>`，包进 `Arc` |
| `find_directory_for_path` | 私有方法 | 首个存在该路径的目录 |

`Arc<Vec<...>>` 而非 `Vec<...>` 让 `UnionDirectory` 派生 `Clone`：克隆只是复制一个引用计数，不复制目录列表，也不复制任何文件。这与 `Debug` 派生一起，使它可被放进 tantivy 的目录链而无需额外包装。

`UnionDirectory` 的 `Debug` 输出会展开 `directories` 列表的长度，但不会展开每层目录的内容；排查「列表顺序是否排错」时，看的就是这一行。

`convert_open_to_delete_error` 是把 `OpenReadError` 映射成 `DeleteError` 的转换。两个变体一一对应（`FileDoesNotExist`、`IoError`），第三个 `IncompatibleIndex` 没有对应的删除语义，于是被包成一个 `Unsupported` 的 `io::Error`，且 `filepath` 填的是 `PathBuf::from("/")`——一个占位路径，因为该错误并不真的指向某个文件。

这份映射表只有三行，但每一行都对应一种「删除路径上可能遇到读错误」的情形：文件本来就不在、某层 IO 出问题、以及索引本身不兼容。前两种能原样带到 `DeleteError`，第三种只能降级为「不支持」——因为 `DeleteError` 里没有「索引不兼容」这一项。


### 与其它目录实现的差别

`quickwit-directories` 里还有几个目录包装，各自解决一件事：`CachingDirectory` 缓存字节区间、`HotDirectory` 用预置的 hotcache 服务读、`StorageDirectory` 把对象存储当目录、`BundleDirectory` 把一个文件当多个文件。`UnionDirectory` 与它们都不同——它不缓存字节、不预置内容、不做格式转换，只决定「去问哪一层」。

因此它可以与其中任何一个叠加：把 `UnionDirectory` 放在最外层，里面每一层都可能是 `CachingDirectory` 或 `StorageDirectory`。它不理解下层的任何语义，只依赖 `Directory` 那组方法的返回值。
- **目录列表的顺序一旦定错，读到的就是错误的文件而不会报错。** 叠加层不做内容校验，`meta.json` 被旧版本遮蔽时打开索引仍会成功。

## 怎么实现的

### 目录列表的三重嵌套各有分工

这份「列表只在构造时建立」的前提，让 `UnionDirectory` 不必在任何方法里做同步：没有 `RwLock`、没有版本号、也没有热替换。代价是列表内容无法在运行期调整——若要在同一实例上加层，只能重建整个叠加。

因为列表在构造后不再改变，`find_directory_for_path` 不需要任何同步——它是纯顺序扫描，没有锁、没有缓存、没有索引。这份简单性换来的是每次读都要做若干次 `exists` 探测，而探测器本身又是一次目录层的调用。


读走穿透、写落首位，这两条规则不是同一条规则的两种说法，而是两个独立约定。若写成「读也落首位」，开发者就失去了「按层遮盖」的能力；若写成「写也穿透」，一次写就会在多层里产生同名文件，之后读到哪一份将取决于顺序，而不是取决于谁写的。

删除之所以是第三条规则，也是因为这个矛盾：它既不能只作用于首位（否则后面的副本留了下来，下次读穿透到它时又读到旧内容），也不能不处理缺失层（否则只读目录会阻断整个删除）。于是它选择扫遍所有层，用 `exists` 把只读层排除在外。

### `exists` 把「找不到」翻译成 false

`exists` 是唯一不直接把错误抛出的读方法。它调 `find_directory_for_path`，然后 match 三种情形：`Ok(_)` 给 `true`；`Err(FileDoesNotExist(_))` 给 `false`；其余错误原样上抛。

这个翻译必要，因为 `exists` 的返回类型是 `Result<bool, OpenReadError>`——它有能力报告错误，也有能力报告「不存在」。而 `find_directory_for_path` 的失败用 `FileDoesNotExist` 表示「哪一层都没有」，这恰好是 `exists` 想要的 `false`。

注意 `find_directory_for_path` 内部对每层目录的 `exists(path)?` 用的是 `?`：某一层的 `exists` 本身报错（例如 IO 错）会立刻中断扫描，而不是当作「这层没有」。于是「扫描被打断」与「扫完没有」在 `exists` 里被区分成 `Err` 与 `false`。

### 只读目录是这套设计的前提

`delete` 里「先 exists 再 delete」这条注释点出了整份实现的前提：**目录可能只读**。若列表里混入只读目录（例如挂着远端存储的只读视图），写与删都必须绕开它；写绕开的方式是「只发给首目录」，删绕开的方式是「先问存在不存在」。

两个绕开方式不对称：写完全不考虑后面目录的意愿，删则逐层询问。这个不对称来自语义——写在叠加语义下只有「一处最终位置」，而删除的语义是「让这个路径在这份叠加里彻底消失」，必须对每一份都动手。

## 一次操作里数据怎么变

设列表是 `[shadow, original]`：`shadow` 里只有合并后的 `meta.json`，`original` 里是原 split 的全部文件。

打开索引时 tantivy 读 `meta.json`：`find_directory_for_path` 先问 `shadow.exists("meta.json")`，为真，直接返回 `shadow`，读到的是合并后的版本；合并后的 `meta.json` 提到的段文件都在 `original` 里，后续读继续穿透下去。再读某个段文件 `.term`：`shadow.exists` 为假，转问 `original.exists`，为真，从原 split 读。**两条读路径各自只扫一到两层，代价是列表长度而不是文件数。**

写一个文件：`open_write` 直接落到 `shadow`，与 `original` 无关。若 `shadow` 是 `RamDirectory`，写进去的字节只在内存里——这也是「影子目录」这个名字的由来：它是一层临时的、只为遮盖而存在的目录。

删除 `meta.json`：`delete` 逐层走。`shadow.exists` 为真，删掉，`found_file = true`；`original.exists` 若也为真（原 split 里也有同名文件），同样删掉。于是这份叠加里 `meta.json` 彻底消失，两个物理目录都干净。

删除一个不存在的文件：两层都答 `exists == false`，循环结束 `found_file` 仍为假，返回 `FileDoesNotExist`。调用方据此知道「本来就没有」，而不是「删成功」。

最后看一个中途出错的例子：`shadow` 删成功、`original` 那层的 `exists` 报了个 IO 错。此时 `delete` 立刻返回 `DeleteError::IoError`，`shadow` 里那份已经被删掉了——叠加状态停在半途，没有回滚。

再看读与写在同一次操作里交错的情形。tantivy 打开索引时既读 meta.json 也写新的段文件：读走穿透、写到首目录，两条路径在同一个 UnionDirectory 实例上并行发生，而它对两者的处理规则完全不同。这就是为什么叠加目录不能被当作「一个更好的目录」来理解——它是两个规则的组合体。
第三个场景是重复删除：第一次调用删掉两层里的同名文件，第二次调用时两层都答 `exists == false`，返回 `FileDoesNotExist`。这与第一次的返回值不同，但系统状态没有变化——因此把返回值当作「这次做了什么」会误判。

第四个场景是写入之后的可见性：新写的段文件只在首目录里存在，随后 `exists` 在首层就命中，读自动从首层取；而后面的目录从未收到这次写，因此它们那份同名路径（若存在）会一直保持旧内容，直到有人显式删除。


## 关键取舍

- **顺序即优先级，无其他规则。** 实现简单、行为可预测；代价是调用方必须自己排好列表，排错就是读错文件。
- **写只落首目录。** 写入位置唯一且可预测；代价是首目录必须可写，只读目录不能排在首位。
- **删除扫遍所有目录。** 让「删除」在叠加语义下彻底；代价是最坏情况下要做 N 次 `exists` 加 N 次 `delete`。
- **删除遇错即返，不回滚。** 语义直接；代价是失败后系统里可能只删了一部分。
- **`exists` 把缺失翻译成 `false`。** 符合 tantivy 的 `Directory` 契约；代价是「扫描被打断」与「确实不存在」需要调用方用错误类型区分。

## 边界与常见误解

- **首目录只读会让写入失败而不是改道。** `open_write` 没有回退逻辑。
- **删除不是幂等的。** 删一个不存在的路径返回 `FileDoesNotExist`；把它当「成功」处理会误判。
- **删除失败可能留下半删状态。** 循环里 `?` 一旦触发，后面目录不再处理，也没有补偿动作。
- **`IncompatibleIndex` 会被降级成不支持的错误。** 它在删除路径上没有对应语义，`filepath` 被填成 `/` 这个占位值。
- **叠加不会合并文件内容。** 同名文件只取首份，不是「读两处取并集」。
- **叠加列表在构造后不可改。** union_of 收下 Vec 就包进 Arc，没有提供增删目录的方法；想换组合只能新建一个实例。
- **目录数量影响的是每次查找的层数。** 读一个文件的代价与列表长度成正比，与文件总数无关；层数很多时单次读会变成多轮 exists 探测。

- **删除按路径扫，不按目录指定。** 想只删某一层的副本，叠加层没有提供这种入口。
- **列表在构造后不可增删。** `union_of` 收下 `Vec` 就包进 `Arc`，没有提供修改方法；换组合只能新建实例。
- **删除的返回值只区分「删到过」与「一处都没有」。** 它不报告删了几层，也不报告哪层删掉——想审计删除范围只能另加日志。
## 源码落点

- [结构注释与构造函数](/D:/opensource-repos/search/quickwit/quickwit/quickwit-directories/src/union_directory.rs#L25-L51)：遮盖规则、写入落首目录、删除作用于所有目录三条注释与 `union_of`。
- [路径查找](/D:/opensource-repos/search/quickwit/quickwit/quickwit-directories/src/union_directory.rs#L45-L57)：`find_directory_for_path` 的首次命中扫描与最终 `FileDoesNotExist`。
- [错误转换](/D:/opensource-repos/search/quickwit/quickwit/quickwit-directories/src/union_directory.rs#L59-L70)：`convert_open_to_delete_error` 的两个一一对应与一个降级。
- [读方法族](/D:/opensource-repos/search/quickwit/quickwit/quickwit-directories/src/union_directory.rs#L72-L92)：`get_file_handle`、`exists`、`atomic_read` 的三种处理方式。
- [写方法族](/D:/opensource-repos/search/quickwit/quickwit/quickwit-directories/src/union_directory.rs#L94-L122)：`open_write`、`atomic_write`、`watch`、`sync_directory` 全部指向 `directories[0]`。
- [删除的循环](/D:/opensource-repos/search/quickwit/quickwit/quickwit-directories/src/union_directory.rs#L94-L114)：先 `exists` 的理由、`found_file` 标志与 `?` 的中断语义。

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit/quickwit-directories/src/union_directory.rs`，本页所有符号的出处。
- [tantivy 的 `Directory` trait](https://docs.rs/tantivy/latest/tantivy/directory/trait.Directory.html)：本页只用它核对「读方法返回 `OpenReadError`、删方法返回 `DeleteError`、写方法返回 `OpenWriteError`」这一契约形态，不引用其默认实现。

## 与主核 / AI 的关系

叠加目录是「不复制字节而改变可见性」的一种做法：它把「哪个文件生效」变成一个列表顺序问题。合并 split、临时遮盖 `meta.json`、把只读视图与可写层拼在一起，都是这条机制的用例。需要留意的是它对写与删的不对称处理——写只认首目录，删要扫遍全部且遇错即停；把删除当成「删一个地方」会在多层叠加下留下副本，把它当成幂等操作会在失败路径上重复尝试。顺序一旦定下，读、写、删三种操作的落点就全部确定，运行期不再有任何协商余地。
