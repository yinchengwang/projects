---
project: quickwit
feature: merge-scratch-handoff
title: "MergeScratch 一个四字段的「合并现场」：merge_source（MergeSource，本页按源码字面说「一次合并的来源」）、merge_scratch_directory 与 downloaded_splits_directory 两个 TempDirectory、tantivy_dirs: Vec<Box<dyn Directory>>；下载方（MergeSplitDownloader）构造它并 send_message 给执行方（MergeExecutor），执行方用 let MergeScratch { merge_source, tantivy_dirs, merge_scratch_directory, .. } 解构（下载目录被忽略）"
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-indexing/src/models/merge_scratch.rs
    symbols: [MergeScratch, merge_source, MergeSource, merge_scratch_directory, downloaded_splits_directory, tantivy_dirs, TempDirectory, Directory, Vec, Debug]
  - path: quickwit/quickwit-indexing/src/actors/merge_split_downloader.rs
    symbols: [MergeScratch, merge_source, merge_scratch_directory, downloaded_splits_directory, tantivy_dirs, send_message, executor_mailbox, MergeSplitDownloader, download_splits]
  - path: quickwit/quickwit-indexing/src/actors/merge_executor.rs
    symbols: [MergeScratch, merge_source, tantivy_dirs, merge_scratch_directory, as_operation, Instant, merge_execution_semaphore]
---

# MergeScratch 一个四字段的「合并现场」：merge_source（MergeSource，本页按源码字面说「一次合并的来源」）、merge_scratch_directory 与 downloaded_splits_directory 两个 TempDirectory、tantivy_dirs: Vec<Box<dyn Directory>>；下载方（MergeSplitDownloader）构造它并 send_message 给执行方（MergeExecutor），执行方用 let MergeScratch { merge_source, tantivy_dirs, merge_scratch_directory, .. } 解构（下载目录被忽略）

## 先讲个场景

一次 **split 合并**要分两步：**先下载要合并的 split、再执行合并**。 **这两步在两个 actor 里**——**于是需要一个「消息」把下载方准备好的东西交给执行方。** 这个消息就是 `MergeScratch`。


一次 split 合并要分两步：先下载要合并的 split、再执行合并。

**这两步在两个 actor 里**——**于是需要一个「消息」把下载方准备好的东西交给执行方。**

**这个消息就是 `MergeScratch`。** **下面先看它长什么样、再看两方怎么用它。**

**「scratch」这个词**——**是「草稿、临时」的意思**——**于是**它是「合并用的临时现场」。

**它在 `models` 模块下**——**于是**所有「数据模型」都放在那里。

**最后一句**：**`MergeScratch` 是「下载」与「合并」之间的一条消息。**

**它在合并流程里出现的次数不止一次**（下载方与执行方各有）。

**再补一句**：**一次合并由两个 actor 携手完成**——**于是**它们之间的那个消息就成了关键。

**下面进正文。**

**于是**它就成了两个 actor 之间的一条短消息。
## 一句话职责

`MergeScratch` 是一个**四个 `pub` 字段的结构体**：`merge_source: MergeSource`、`merge_scratch_directory: TempDirectory`、`downloaded_splits_directory: TempDirectory`、`tantivy_dirs: Vec<Box<dyn Directory>>`。 **只 `#[derive(Debug)]`**。 **下载方（`MergeSplitDownloader`）构造它并 `ctx.send_message(&self.executor_mailbox, msg)` 发给执行方（`MergeExecutor`）；执行方 `impl Handler<MergeScratch> for MergeExecutor` 里把它解构出来用**。

## 机制是什么

### 四个字段

```
#[derive(Debug)]
pub struct MergeScratch {
    pub merge_source: MergeSource,
    pub merge_scratch_directory: TempDirectory,
    pub downloaded_splits_directory: TempDirectory,
    pub tantivy_dirs: Vec<Box<dyn Directory>>,
}
```

- **`merge_source: MergeSource`**——**一次合并的「来源」**。 **执行方后来 `merge_source.as_operation()`**——**于是**它能把来源变成一个合并操作。
- **`merge_scratch_directory: TempDirectory`**——**合并用的工作目录（临时目录）**。
- **`downloaded_splits_directory: TempDirectory`**——**下载的 split 放在这里的临时目录**。
- **`tantivy_dirs: Vec<Box<dyn Directory>>`**——**一组 Tantivy 的目录对象（trait 对象）**。

**「两个 `TempDirectory`」**——**于是**工作目录与下载目录是「谁拥有谁负责清理」的对象（本页按名字说它是临时目录类型）。 **「`Vec<Box<dyn Directory>>`」**——**于是**可以持有任意多个实现了 `Directory` 的目录。 **「`#[derive(Debug)]`」**——**于是**能打印。 **「字段都是 `pub`」**——**于是**别处能直接读。

### 下载方怎么构造它

```
let msg = MergeScratch {
    merge_source,
    merge_scratch_directory,
    downloaded_splits_directory,
    tantivy_dirs,
};
ctx.send_message(&self.executor_mailbox, msg).await?;
Ok(())
```

**用字段简写一次填四个**——**然后 `send_message` 把它交给 `executor_mailbox`**。 **于是**「下载完 → 把现场发过去」是同一个函数里的收尾。 **「`Ok(())`」**——**于是**下载方这个 handler 成功结束。

### 执行方怎么用它

```
let MergeScratch {
    merge_source,
    tantivy_dirs,
    merge_scratch_directory,
    ..
} = merge_scratch;
let merge_operation = merge_source.as_operation();
```

**`impl Handler<MergeScratch> for MergeExecutor`**——**于是**它收到的就是 `MergeScratch`。 **解构时用了 `..`**——**于是**没写出的 `downloaded_splits_directory` 被忽略。 **然后 `merge_source.as_operation()`**——**于是**从来源得到操作。 **「`merge_scratch_directory` 与 `tantivy_dirs` 被绑定成局部变量」**——**于是**后面的合并用它们。

<figure class="wiki-viz" data-viz="quickwit-f47-merge-scratch" data-kind="flow-chart" data-title="MergeScratch：下载方交给执行方的一个「合并现场」"></figure>

<figure class="wiki-viz" data-viz="quickwit-f47-merge-scratch-fields" data-kind="matrix-grid" data-title="MergeScratch：来源、两个临时目录、一组目录"></figure>

### 找它的地方

**`MergeScratch` 在 `quickwit-indexing/src/models/merge_scratch.rs`**——**于是**放在 `models` 模块下（`quickwit_indexing::models::MergeScratch`）。 **使用点有两处**：**`actors/merge_split_downloader.rs`（构造并发送）与 `actors/merge_executor.rs`（解构并执行）**。

## 数据结构长什么样

### 四个字段的类型

| 字段 | 类型 | 是什么 |
|---|---|---|
| `merge_source` | `MergeSource` | 一次合并的来源 |
| `merge_scratch_directory` | `TempDirectory` | 合并工作目录 |
| `downloaded_splits_directory` | `TempDirectory` | 下载的 split 目录 |
| `tantivy_dirs` | `Vec<Box<dyn Directory>>` | 一组 Tantivy 目录 |

**于是**两个「目录」是同一个类型、另两个各不同。 **「`tantivy_dirs` 是一个 `Vec`」**——**于是**它可以为空也可能有多个。 **「`Box<dyn Directory>`」**——**于是**这些目录是 trait 对象、具体类型不限。

### 为什么是 `Box<dyn Directory>`

**`Directory` 是 Tantivy 的 trait**——**于是**不同类型（本地、内存、镜像…）都能塞进来。 **于是**一次合并的输入可以来自几种目录。

### 引用到的类型

**`TempDirectory` 来自 `quickwit_common::temp_dir`**。 **`Directory` 来自 `tantivy`**。 **`MergeSource` 来自 `crate::merge_policy`**。 **于是**这个模型文件只有三个 `use`。

### 它没有方法

**结构体只列了四个字段**——**于是**没有 impl 块、没有额外方法。 **于是**它是一个「纯数据包」。


**它有四个字段、全部 `pub`**——**于是**这个文件里只剩下字段表。

**「`tantivy_dirs` 是个 `Vec`」**——**于是**它可以为空也可以多个。

**「`TempDirectory`」这个名字**——**于是**它是一个「临时目录」类型。

**还有一个细节**：**这个结构体的字段顺序是**——**来源、合并工作目录、下载目录、Tantivy 目录向量**。

**而构造函数是「字段简写」的**——**于是**`MergeScratch { merge_source, … }` 那样写。

**于是**不需要自己定义构造器、也不用 `new`。

**读完这一节**：**四个字段、四种类型、两个临时目录**——**于是**这个结构的形状很好记。

**`MergeSource` 与 `TempDirectory` 各是 Quickwit 自己的类型**，**`Directory` 是 Tantivy 的**。

**于是**这个模型横跨了两个库。

**最后再看一眼「顺序」**——**它按「来源 → 工作目录 → 下载目录 → 目录列表」排。**

**于是**与「合并的流程」大致对应。

**还有一个名字值得注意**：**`merge_scratch_directory` 带 `scratch` 这个词**——**于是**它是「草稿目录」。

**而 `downloaded_splits_directory` 带 `downloaded`**——**于是**它是「下载目录」。

**两个名字各自说明用途。**

**那段 `use` 也很能说明问题**：**`TempDirectory`、`Directory`、`MergeSource` 三个导入**——**于是**它只依赖这三样。

**读完这一段**：**四个字段各有各的用途、两个目录各管一边。**

**于是**这个模型不复杂、但很完整。

**这个结构体在 `merge_scratch.rs` 里、只占二十几行**——**于是**读起来快。

**它没有关联常量、没有关联函数**——**于是**只有字段。

**于是**能看出它是一个纯传递用的容器。

**另外，它所在的文件还有版权头与三个 `use`**——**于是**「字段」那部分只占整个文件的一小段。

**于是**这个文件从头到尾都是「声明」。

**最后再来一句**：**这张表就到此为止、不再多说。**
## 怎么实现的

### 为什么把这些打包成一个消息

**下载方与执行方是两个 actor**——**于是**它们之间要传消息。 **把「要合并什么 + 目录 + 目录列表」打成一个**——**于是**消息里带着完整现场、不用分几次传。 **于是**执行方收到就能开始。

### 为什么两个临时目录的类型是 `TempDirectory`

**目录用完要清理**——**于是**用「拥有即负责」的类型，**随着 `MergeScratch` 被消费/丢弃而清理**（本页按类型名推断，不展开其析构）。 **于是**不用手动删。

### 为什么执行方解构时用 `..`

**它只需要 `merge_source`、`tantivy_dirs`、`merge_scratch_directory`**——**于是**没写出的字段用 `..` 省略。 **于是**「下载目录」在解构里被忽略（本页不推断它在别处怎么处理）。

### 为什么只 derive `Debug`

**它要被日志打印**——**于是** `Debug`。 **没有 `Clone`**——**于是**不能直接复制它。 **于是**「一次合并现场只交给一个执行方」。

### 本页不展开的

**`MergeSource` 的定义与 `as_operation()` 的实现**、**`TempDirectory` 的析构行为**——**本页只按用法说**。


**再补一句**：**`MergeScratch` 本身没有任何实现代码**——**于是**它的行为全靠几个字段的类型（`TempDirectory` 的自动清理、`Directory` 的 trait 对象）。

**于是**「怎么实现」这一节其实在讲「为什么这样装」。**

**下面逐条说。**

**下面逐条说。**

**第一条**：**消息里带着 `Box<dyn Directory>`**——**于是**执行方拿到的是「目录对象」、而不是路径。

**第二条**：**目录随结构体走**——**于是**没被消费时会随它丢弃。

**还有一个观察**：**`MergeSplitDownloader` 里 `download_splits` 是它的另一个方法**——**于是**下载目录相关的逻辑在那边。

**而 `MergeScratch` 只是这两步之间的「交接物」。**

**再看下载方**：**它是 `MergeSplitDownloader` 这个 actor**——**于是**它的 `handle` 里构造并发送。

**于是**「下载方」与「执行方」各一个 actor、靠这个消息连接。

**再看那个 `MergeExecutor` 里对 `merge_source` 的用法**：**它会调 `as_operation` 拿操作**——**于是**「从来源变成操作」是这一步。

**于是**「来源」与「操作」是两个类型。

**还有**：**这个结构体所在的模块是 `models`**——**于是**它是「模型」而不是「逻辑」。

**于是**它只描述「有什么」、不描述「怎么做」。

**还有一个**：**两个 actor 文件都在 `actors` 目录下**——**于是**「actor 与 model」分开存放。

**还有一条**：**两个临时目录的类型是 `quickwit_common::temp_dir::TempDirectory`**——**于是**它来自公共库。
## 一次操作里数据怎么变

**下载方（`MergeSplitDownloader::handle`）**：**准备好 `merge_source`、`merge_scratch_directory`、`downloaded_splits_directory`、`tantivy_dirs`** → **构造 `MergeScratch`** → **`ctx.send_message(&self.executor_mailbox, msg).await?`** → `Ok(())`。

**执行方（`MergeExecutor::handle`）**：**收到 `merge_scratch: MergeScratch`** → **解构出入三个字段（`..` 略去下载目录）** → **`merge_source.as_operation()`** → **之后按这个操作继续** → 返回 `Result<(), ActorExitStatus>`。

**「于是」**：**下载方把现场交给执行方、执行方从现场取出要用的部分。** **数据流的走向是「一个消息 → 一次解构」。**


**下面把从「准备好」到「执行」的四个字段流向走一遍。**

**先看 `merge_source`**：**下载方放进去、执行方解构出来 → 调 `as_operation()` → 得到一个合并操作。**

**再看两个目录**：**`merge_scratch_directory` 被执行方解构绑定；`downloaded_splits_directory` 用 `..` 忽略。**

**再看 `tantivy_dirs`**：**执行方解构绑定后用作输入。**

**于是**四个字段里三个在执行方被用到。

**再看「下载方怎么拿到三个输入」**：**`merge_source`、`merge_scratch_directory`、`downloaded_splits_directory` 与 `tantivy_dirs` 都是 `handle` 里的局部变量**——**于是**构造消息时直接搬过来。

**而 `tantivy_dirs` 是从下载得到的**（本页按名字推断）**——**于是**它装着要合并的那些目录。

**于是**「下载方准备好、执行方接过去」这条链完整。

**再看「执行方收到后」**：**它先 `let start = Instant::now()` 记时间**——**于是**可以算这次合并耗时。

**而 `merge_execution_semaphore` 那段**——**本页未展开**，**只看解构。**

**再看 `send_message` 那一下**：**它把 `msg` 交出去**——**于是**所有权转到执行方。

**而下载方之后不再持有它**。

**再看一件事**：**这两个临时目录的类型是 `TempDirectory`**——**于是**它们的生命周期跟着它。

**于是**「消息被消费」与「目录被清理」大致同步。

**最后看那个 `Ok(())`**：**下载方在发送之后成功返回**——**于是**它这边结束。

**而执行方接着开始**——**于是**「交接」完成。

**再看那个 `merge_execution_semaphore`**——**本页不展开它怎么用**、**只说执行方会用到它来限制并发**（按名字）。

**这一段把四个字段的去向说清楚了**。

**再加上一点**：**执行方的参数里有 `ctx: &ActorContext<Self>`**——**于是**它是个 async actor 方法。

**于是**「一次合并」是在一个异步处理里跑的。

**这一段也讲到了执行方那一步，并且把四个字段的去向说清了。**
## 关键取舍

- **把现场打成一个结构体。** 消息完整；代价是「它带所有权（`Box<dyn Directory>`）」。
- **四个字段全 `pub`。** 构造与解构都简单；代价是「没有封装」。
- **字段简写构造。** 代码短；代价是「变量名与字段名必须一致」。
- **两个 `TempDirectory`。** 目录靠类型管清理；代价是「生命周期跟着结构体」。
- **`tantivy_dirs` 用 `Box<dyn Directory>`**——**于是**输入可以是不同实现。
- **只 derive `Debug`。** 能打印；代价是「不能克隆」。
- **执行方解构用 `..`。** 只取需要的字段；代价是「没取的那字段会被忽略」。
- **用 `send_message` 传。** actor 之间的消息；代价是「异步、带 `.await`」。


**把四样装进一个结构体**——**于是**消息里就能一次传完。

**代价是这个结构体拥有这两个目录对象**——**于是**它的生命周期要跟着「合并」走。

**还有一个**：**没有为它写 `Drop`**——**于是**清理交给 `TempDirectory`。

**最后**：**这个模型不带任何逻辑**——**于是**它只是「把四样东西装一袋」。

**这样的设计让「两方」解耦**——**于是**每一边只管自己那一步。

**这个结构体没有 `Default`**——**于是**不能凭空造一个「空现场」。

**于是**它必须四个字段都填。

**另外**：**`Box<dyn Directory>` 是 trait 对象**——**于是**具体类型在运行期决定。

**这个模型的名字用 `Scratch`**——**于是**它是「中间产物」、不是「最终结果」。

**为「跨 actor 传一次现场」专门建一个结构**——**于是**类型上就说明「这是一次合并的输入」。
## 边界与常见误解

- **`MergeScratch` 没有方法。** 只有字段。
- **执行方解构时忽略 `downloaded_splits_directory`。** 用 `..`。
- **`tantivy_dirs` 是 `Vec<Box<dyn Directory>>`。** 不是单个目录。
- **它没有 `Clone`。** 只有 `Debug`。
- **两个临时目录是两个不同的字段。** 不是一个。

- **四个字段都是 pub。** 都能从外面读。
- **执行方解构用了 `..`。** 忽略下载目录。
- **`merge_source` 在执行方被转成操作。** 通过 `as_operation`。
- **构造函数是字段简写。** 没用 `new`。
- **`tantivy_dirs` 是下载得到的。** 按字段名。
- **执行方在解构之前先记了开始时间。** 用于耗时计算。
- **信号量那段本页没展开。** 只看解构。
- **`send_message` 交出所有权。** 下载方之后不再持有。
- **字段顺序与流程大致对应。** 来源、工作目录、下载目录、目录列表。
- **两个临时目录是 `TempDirectory`。** 清理跟着生命周期。
- **消息被消费与目录清理大致同步。** 按类型名推断。
- **下载方发送后返回成功。** 它这边结束。
- **执行方接着开始。** 交接完成。
- **执行方会限制并发。** 通过那个信号量。
- **本页不展开信号量用法。** 只按名字。
- **这个结构体没有关联函数。** 里面就只有那四个字段值。
- **全文二十几行、只有字段。** 是一个纯容器。
## 源码落点

- [`MergeScratch` 的四个字段](/D:/opensource-repos/search/quickwit/quickwit/quickwit-indexing/src/models/merge_scratch.rs#L20-L26)：`#[derive(Debug)] pub struct MergeScratch { pub merge_source: MergeSource, pub merge_scratch_directory: TempDirectory, pub downloaded_splits_directory: TempDirectory, pub tantivy_dirs: Vec<Box<dyn Directory>> }`。
- [下载方构造并发送](/D:/opensource-repos/search/quickwit/quickwit/quickwit-indexing/src/actors/merge_split_downloader.rs#L82-L88)：`let msg = MergeScratch { merge_source, merge_scratch_directory, downloaded_splits_directory, tantivy_dirs }; ctx.send_message(&self.executor_mailbox, msg).await?;`。
- [执行方解构与用来源](/D:/opensource-repos/search/quickwit/quickwit/quickwit-indexing/src/actors/merge_executor.rs#L86-L105)：`impl Handler<MergeScratch> for MergeExecutor`、`let MergeScratch { merge_source, tantivy_dirs, merge_scratch_directory, .. } = merge_scratch; let merge_operation = merge_source.as_operation();`。

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit/quickwit-indexing/src/models/merge_scratch.rs` 及两个 actor 文件，本页所有符号的出处。
- [Tantivy 的 `Directory` trait](https://docs.rs/tantivy/latest/tantivy/trait.Directory.html)：本页的 `tantivy_dirs` 里装的就是它。

## 与主核 / AI 的关系

这一页是 Quickwit 合并流程里在两个 actor 之间传的一个消息结构 `MergeScratch`：四个字段（合并来源、两个临时目录、一组 Tantivy 目录对象）。下载方构造它并 `send_message` 给执行方；执行方解构时用 `..` 忽略下载目录、拿 `merge_source.as_operation()` 得到操作。需要记住三条边界——它没有 `Clone` 只有 `Debug`、两个临时目录是两个独立字段、以及 `tantivy_dirs` 是 `Box<dyn Directory>` 的向量。
