---
project: typesense
feature: file-utils-hardlink-copy-move
title: "目录复制先试硬链接再退回真复制：一次系统调用换掉一次数据搬迁，以及那个不递归的枚举器"
page_type: feature
schema_version: 2
refs:
  - path: src/file_utils.cpp
    symbols: [directory_exists, create_directory, file_exists, copy_dir, mv_dir, rename_path, delete_path, dir_enum_count]
---

# 目录复制先试硬链接再退回真复制：一次系统调用换掉一次数据搬迁，以及那个不递归的枚举器

## 先讲个场景

索引备份、快照与恢复都要**复制一个目录**。最直接的做法是逐文件读、逐文件写——代价与目录总字节数成正比。若源与目标在同一个文件系统上，有一件事可以把这次搬迁降到几乎零成本：**硬链接**。它是同一份数据块多一个名字，调用成本是一次元数据操作。

难点在于**硬链接只在同一文件系统内可用**。跨挂载点时 `link` 会失败，必须退回真复制。于是「先试链接、失败再复制」成为一条自然的策略——而这条策略里最微妙的部分是：**链接失败这条路径必须被明确容忍，不能当成错误上报。**


还有第三层考虑：**移动目录时不能碰到自己**。把 `a` 移进 `a/b` 若不加判断，会把 `a/b` 最先搬走，随后源目录的结构就变了。这条边界在代码里用一个路径比较挡住。

这三层合起来，`file_utils.cpp` 的八十五行覆盖了「判断存在」「创建」「复制」「移动」「删除」「计数」六类目录与文件操作——**是整个索引落盘路径的基础设施**。
## 一句话职责

`copy_dir(from, to)` 建目标目录后逐文件尝试 `link`，失败则 `butil::CopyFile`；任一步不可恢复地失败就返回 `false`。`mv_dir(from, to)` 走 `butil::ReplaceFile`（同盘时是一次改名）。其余七个函数都是 `stat`/`butil` 的一行包装。

## 机制是什么

### 一次 `link` 换掉一次数据搬迁

```
if (0 != link(src_file.c_str(), dst_file.c_str())) {
    if (!butil::CopyFile(butil::FilePath(src_file), butil::FilePath(dst_file))) {
        LOG(WARNING) << "copy " << src_file << " to " << dst_file << " failed";
        return false;
    }
}
```

**两级错误处理是关键**：`link` 返回非零只说明「链接这条路不通」，是**预期内**的情形（跨盘、目标已存在、文件系统不支持），于是**静默降级**；而 `CopyFile` 失败则说明连退路都不通了，于是**打警告并返回 `false`**。

这条「先试后降级」的三行代码里没有 `errno` 检查——**它不区分 `link` 失败的具体原因**。不论是因为跨挂载点、还是因为目标文件已存在、还是因为权限不足，一律走复制。**这条粗粒度让代码简单**，代价是「其实该报错的失败」（比如权限不足）也会被复制路径掩盖——若复制同样因权限失败，最终会报复制失败，错误消息会指向复制而不是链接。

### 为什么备份场景选硬链接

`copy_dir` 上方有一句注释：「tries to hard link first」。**这句话没说理由，但理由是清楚的**：备份与快照的目标是「保留一份可独立访问的文件树」，而**硬链接恰好满足这点**——它给了第二个名字，访问行为与真副本相同。

代价是**硬链接共享数据块**：若有人写第一个名字的内容，第二个名字看到的内容也变。对备份来说这条通常是可接受的，因为备份树本来不该被写入；但如果某处把它当作「独立副本」去改，就会同时改掉源数据。

**这条隐含前提没有写在代码里**，是读这段代码时需要自己补上的判断。

<figure class="wiki-viz" data-viz="typesense-f35-hardlink-copy-fallback" data-kind="flow-chart" data-title="硬链接优先，失败再复制"></figure>

### 枚举器只给一层：`copy_dir` 不递归

`butil::FileEnumerator` 的构造参数里有一个 `false`——**这是「不递归」**。`copy_dir` 传的过滤是 `FileEnumerator::FILES`（只要文件），`mv_dir` 传的是 `FILES | DIRECTORIES`（文件与目录都要）。

于是 `copy_dir` **只复制一层**：若源目录下有子目录，那些子目录**不会被枚举到**（因为过滤只认文件），也就不会被复制。而 `mv_dir` 会枚举到子目录，对它们调用 `ReplaceFile`。

**这两个函数的行为差异不是疏漏，而是各自用途的直接后果**：复制通常针对平铺的索引文件目录，移动则要处理带子目录的树。

`dir_enum_count` 用同样的 `FILES | DIRECTORIES` 过滤**只数一层**——于是它给出的是「直接子项数」，不是递归总数。函数名没有体现这一点。


把这三种手法并排看，它们的共同点很清楚：**都在把「搬动数据」换成「换个名字」**。硬链接换掉复制、`ReplaceFile` 换掉复制再删、指针交换换掉清空。**三条都是元数据操作替代内容操作**，而三条都各有一个前提（同盘、同名语义、不并发读）。
## 数据结构长什么样

### 七个一行函数与两个复合函数

| 函数 | 实现 | 说明 |
|---|---|---|
| `directory_exists` | `stat` + `S_IFDIR` 检查 | 存在且是目录 |
| `create_directory` | `butil::CreateDirectory` | 一行转发 |
| `file_exists` | `stat` + **`!S_IFDIR`** 检查 | 存在且不是目录 |
| `rename_path` | `butil::Move` | 一行转发 |
| `delete_path` | `butil::DeleteFile(path, recursive)` | 递归与否由参数给 |
| `dir_enum_count` | 枚举计数 | **只数一层** |
| `copy_dir` / `mv_dir` | 复合逻辑 | 见上 |

**`file_exists` 与 `directory_exists` 用的是同一个 `stat` 加一个相反的类型判断**。这条对称写法意味着：一个符号链接若指向目录，两者可能同时为真或同时为假——具体取决于 `stat` 是否跟随链接（`stat` 跟随、`lstat` 不跟随，这里用 `stat`，于是跟随）。

<figure class="wiki-viz" data-viz="typesense-f35-mv-dir-self-guard" data-kind="matrix-grid" data-title="移到子目录时的自引用守卫"></figure>

`file_exists` 的返回值语义也值得看：它是「存在且不是目录」，于是**一个目录路径传进去会得到 `false`**。若某处用 `file_exists` 检查「这个路径可用吗」，遇到目录就会误判为不可用。**函数名比它的行为更宽**，这是这一族包装函数的通病。


### 这一族函数的共同形态：包住系统调用

七个函数里有五个的形态是「包一次系统调用」：`create_directory` 包 `CreateDirectory`、`rename_path` 包 `Move`、`delete_path` 包 `DeleteFile`、`directory_exists` 与 `file_exists` 各包一次 `stat`。

**包装的价值在于把第三方库的命名空间收进本仓自己的名字里**。调用方 import 的是 `file_utils.h`，看到的是 `create_directory` 而不是 `butil::CreateDirectory`——于是日后换底层实现只需改这一个文件。这与 R71 那页里 `internal/sync` 的别名是同一类收拢动作，区别是这里包的是函数而非类型。

而 `copy_dir` 与 `mv_dir` 是**真正有逻辑的两个**：它们各自承担一段前置检查、一次枚举、以及一次逐项操作。**七个函数里只有这两个值得逐行读。**

### `delete_path` 的 `recursive` 是唯一显式的策略参数

七个函数里只有 `delete_path` 把「要不要递归」暴露成参数。其余函数的递归性**被写死在实现里**：`copy_dir` 不递归、`dir_enum_count` 不递归。

这条不对称是有意的：**删除的破坏性最大**，所以它的范围必须由调用方显式给出；而复制与计数的范围由函数名隐含。代价是调用方要记住「复制不递归」这条隐含约定。

`butil::FileEnumerator` 是这一族里唯一被反复使用的类型：四个函数各建一个实例（`copy_dir`、`mv_dir`、`dir_enum_count` 各一次，`delete_path` 则交给库自己）。**它的构造参数是「起始路径、是否递归、过滤类型」三样**，而两个布尔/枚举参数正好对应这一节讨论的两条策略。

`butil::FilePath` 是另一个被反复构造的类型：它把一段路径文本包成一个对象，提供 `BaseName()` 取末段。**`BaseName()` 是这段代码里唯一用到的路径解析能力**——拼源与目标路径时，两侧各取一次末段再拼回去。
## 怎么实现的

### `mv_dir` 的自引用守卫

```
if (name.value() == to_path) {
    // handle edge case when moving a directory into a subdirectory
    continue;
}
```

**这条 `continue` 处理的是一个真实的边界情形**：把目录移进它自己的子目录。若不跳过，枚举到那个子目录时就会尝试把它移到自身之下，形成「目标包含在源之内」的循环。

这条守卫**用整条路径比较而不是「是否是子目录」的判定**，于是它只能挡住「枚举项正好等于目标路径」这一种。若目标在更深一层（比如 `to` 是源内的二级子目录），这条比较不会命中——**于是这条守卫的覆盖范围是有限的**。

### `copy_dir` 与 `mv_dir` 的前置检查几乎一致

两个函数开头都是：

1. `stat(from_path)` 失败或不是目录 → 打警告、返回 `false`；
2. `CreateDirectory(to_path)` 失败 → 打警告、返回 `false`。

**同一段前置检查写了两遍。** 这是可以抽取的，但保持两遍让每个函数「读起来自成一体」——对一个只有两条路径的模块来说，**重复两段五行代码比引入一个共享辅助函数更省认知**。

### `AppMetrics::window_reset` 指针交换式的双缓冲（同仓对照）

`src/app_metrics.cpp` 里有一个与文件操作无关但同属「低成本换名字」的手法：

```
delete counts;
counts = current_counts;
current_counts = new spp::sparse_hash_map<...>();
```

**这不是「清空」，而是把指针换过去**：上一窗口的映射被丢弃、本窗口的映射成为「当前」、然后新建一个空映射作为「下一窗口写入目标」。于是在两个窗口之间**没有任何一次遍历或清空**——成本只是两次指针赋值加一次分配。

代价是**每个窗口分配一个新的哈希表**。若窗口很短（比如 10 秒），分配频率就很高。这条取舍与硬链接那条是同一类：**用「换个名字」替代「搬动内容」。**


这八十五行里没有一处 `try`/`catch`——**错误全部用返回值与日志表达**。`stat` 失败、`CreateDirectory` 失败、`link` 失败、`CopyFile` 失败、`ReplaceFile` 失败各有一条 `LOG(WARNING)` 与一条 `return false`。**这条「每条失败都打一条日志」的纪律值得学**：它让「返回了假但不知道为什么」不发生。
## 一次操作里数据怎么变

设从 `/data/idx` 复制到 `/backup/idx`，源目录里有 `a.bin`、`b.bin` 与子目录 `nested/`。

`copy_dir` 先 `stat` 确认 `/data/idx` 是目录、`CreateDirectory` 建出 `/backup/idx`。枚举器以 `FILES` 过滤，于是**只看到 `a.bin` 与 `b.bin`**——`nested/` 不在结果里。

对 `a.bin`：`link("/data/idx/a.bin", "/backup/idx/a.bin")`。若两者同盘、目标不存在，返回 0，成功。**复制完成，而数据块没有任何移动。**

对 `b.bin`：若源在另一块盘上，`link` 返回 EXDEV，进入 `CopyFile` 分支，**真读真写**。若复制成功，继续。

**结果是混合的**：同盘的文件是硬链接，跨盘的文件是真副本。**这个混合状态对调用方不可见**——`copy_dir` 只返回一个布尔值。

再看 `mv_dir` 的守卫：设 `to_path` 是 `/data/idx/nested/inner`（源内的子目录）。枚举源时若拿到 `nested`，`name.value()` 是 `/data/idx/nested`，与 `to_path` 不等，于是不跳，把 `nested` 移到 `/data/idx/nested/inner/nested`——**目标落在源之内，形成嵌套移动**。这条守卫挡不住这个情形。

最后看 `window_reset`：一次调用后，`counts` 指向上一窗口累积的那张表、`current_counts` 是新的空表。**读 `get()` 拿的是上一窗口的完整数据**，于是「窗口刚切完」的那一瞬间读到的不是空值而是完整值。


第六个场景是「目标文件已存在」：`link` 在目标存在时返回非零（`EEXIST`），于是进入 `CopyFile` 分支。**`CopyFile` 遇到已存在的目标会覆盖它**——于是「复制到已有目录」这件事在硬链接与真复制两条路径上的语义一致（都是覆盖），不需要额外判断。

这条一致性是隐性的：若 `link` 在目标存在时改为返回成功（某些系统上链接到已有名字的确是一种语义），覆盖行为就会不一致。**当前实现依赖 `link` 返回失败这条平台约定。**

第七个场景是「源目录为空」：枚举器第一次 `Next()` 就返回空路径，循环零次，`copy_dir` 返回 `true`。**空目录被复制成空目录**，`CreateDirectory` 已经建好了目标。

第八个场景是「`dir_enum_count` 数出的不是总数」：一个目录有三个文件与两个子目录、子目录里各有一百个文件，`dir_enum_count` 返回 5。**若某处用它检查「目录大小」或「文件数上限」，就会低估两个数量级。**
## 关键取舍

- **先试硬链接再复制。** 同盘零搬迁；代价是复制结果可能是「部分链接部分副本」的混合状态。
- **`link` 失败静默降级、`CopyFile` 失败才报错。** 代码简单；代价是权限类失败会被掩盖成复制失败。
- **不检查 `errno`。** 不区分失败原因；代价是错误消息指向退路而不是根因。
- **`copy_dir` 只枚举一层文件。** 针对平铺索引目录；代价是子目录静默不被复制。
- **`mv_dir` 的自引用守卫用整路径比较。** 挡住「移进直接子目录」；代价是更深的嵌套挡不住。
- **前置检查在两个函数里重复写两遍。** 每个函数自成一体；代价是五行重复。
- **`window_reset` 用指针交换而不是清空。** 窗口切换零遍历；代价是每窗口一次分配。


七条取舍的共同背景是**这段代码跑在索引落盘的关键路径上**。备份慢一秒、恢复慢一秒都会直接体现在可用性上，所以宁可接受「混合状态」「错误消息不精确」这类诊断上的代价，也要把数据搬迁降到最低。
## 边界与常见误解

- **`copy_dir` 不递归。** 子目录不会被复制，因为枚举过滤只认文件。
- **复制结果可能是硬链接与真副本的混合。** 取决于每个文件是否与目标同盘。
- **硬链接共享数据块。** 写副本会同时改源；这条前提代码里没写。
- **`link` 的失败原因一律被容忍。** 权限不足会被降级到复制，错误消息指向复制。
- **`file_exists` 对目录返回 `false`。** 它检查的是「存在且不是目录」。
- **`dir_enum_count` 只数直接子项。** 不是递归总数。
- **`mv_dir` 的守卫用整路径比较。** 更深层嵌套的自引用挡不住。

- **目标已存在时两条路径都覆盖。** 一致性依赖 `link` 在目标存在时返回失败。
- **七个函数里只有两个有逻辑。** 其余是系统调用的包壳。
- **只有 `delete_path` 显式暴露递归参数。** 复制与计数的范围由函数名隐含。
- **空源目录复制成空目标目录并返回成功。** 不会因为「没东西可复制」而报错。
- **`dir_enum_count` 返回的是直接子项数。** 有子目录时会严重低估。
- **没有 `try`/`catch`，错误全走返回值与日志。** 每条失败都有一条对应警告。
## 源码落点

- [两个存在性检查的对称写法](/D:/opensource-repos/search/typesense/src/file_utils.cpp#L8-L20)：`stat` + `S_IFDIR` 与 `stat` + `!S_IFDIR` 的对偶。
- [硬链接优先的三行](/D:/opensource-repos/search/typesense/src/file_utils.cpp#L22-L50)：`link` 失败静默降级、`CopyFile` 失败才打警告并返回假、枚举器只取 `FILES`。
- [移动的自引用守卫](/D:/opensource-repos/search/typesense/src/file_utils.cpp#L52-L86)：`FILES | DIRECTORIES` 过滤、`name.value() == to_path` 的 `continue` 与那句「handle edge case」。
- [一行转发与只数一层](/D:/opensource-repos/search/typesense/src/file_utils.cpp#L88-L104)：`rename_path`、`delete_path` 的 `recursive` 参数、`dir_enum_count` 的非递归计数。
- [双缓冲的指针交换](/D:/opensource-repos/search/typesense/src/app_metrics.cpp#L88-L99)：`window_reset` 里三次指针赋值与一次分配。

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)：`src/file_utils.cpp` 与 `src/app_metrics.cpp`，本页所有符号的出处。
- [POSIX `link` 的错误码](https://pubs.opengroup.org/onlinepubs/9699919799/functions/link.html)：本页只用它确认「跨文件系统时 `link` 返回 `EXDEV`」这条事实。

## 与主核 / AI 的关系

这是「用一次元数据操作换掉一次数据搬迁」的一个具体做法：同盘时硬链接、跨盘时退回复制，两级错误处理把「预期内失败」与「真的失败」分开。需要记住的三条边界是——复制结果可能是混合状态、`copy_dir` 不递归、以及硬链接共享数据块这一点代码里没写。把第一条忽略，会在一个「部分备份是链接」的场景里，以为备份已独立而实际改到了源数据。
