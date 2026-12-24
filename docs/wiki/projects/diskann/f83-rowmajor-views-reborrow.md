---
project: diskann
feature: rowmajor-views-reborrow
title: "行主序矩阵视图与借用转换：按行解释切片，拥有数组、重借视图与可复用容量不是一种所有权"
page_type: feature
schema_version: 2
refs:
  - path: diskann-utils/src/lib.rs
    symbols: [Reborrow, ReborrowMut, views, reborrow]
  - path: diskann-utils/src/reborrow.rs
    symbols: [Reborrow, ReborrowMut, Place, Cloned, Copied, BoundTo]
  - path: diskann-utils/src/views/mod.rs
    symbols: [DenseData, MutDenseData, rowmajor]
  - path: diskann-utils/src/views/rowmajor.rs
    symbols: [Matrix, MatrixMut, Layout, row_unchecked, element_unchecked, element, get_element, subview, subview_mut, window_iter, par_window_iter_mut, Owned, Resizable, Ref, Mut, RowCol, TryFromError, try_from_fn, from_fn_with_layout, transpose, try_map]
  - path: diskann-utils/src/views/rowmajor/iter.rs
    symbols: [Rows, RowsMut, Windows, ParMut, row_disjoint_unchecked, window_disjoint_unchecked, size_hint]
---
## 先讲个场景

一处视图描述的是同一个矩阵中某些元素的可访问形状，不是另一份复制。把一批特征按行送入计算时，每个调用方都需要知道每行的宽度以及从哪儿开始。即使有几行，若只传一维切片，行列信息和偏移仍散在各函数参数中，也看不出这份数据究竟属于谁。若外部输入已经连续按行摆放，`rowmajor` 可以给原数据附带形状，用行接口借出该矩阵。需要自己持有它的元素时可选 `Owned`，需要反复换形状、复用余量时可选 `Resizable`。若原数据是列主序，只给它补行列标签并不会触发排序；真正的转置操作会复制和重新摆放。下面看表示拥有或借用的不同类型。

<figure class="wiki-viz" data-viz="diskann-f83-view-owners" data-kind="graph-relate" data-title="同一存储可由拥有矩阵、只读视图或可重借界面描述；这些描述不都拥有分配"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f83-view-owners.html" title="同一存储可由拥有矩阵、只读视图或可重借界面描述；这些描述不都拥有分配" loading="lazy" width="100%" style="min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

`rowmajor` 为连续存储提供带行列布局的矩阵接口，区分拥有、共享和独占视图及可变容量；`Reborrow`/`ReborrowMut` 通过关联的借用目标统一从容器及引用获取较短寿命的访问，区分长期拥有与暂时借用。

## 机制是什么

`Matrix` 有 `Element`、`as_nonnull` 与 `Layout<Element>`。行偏移为 `row*ncols`，元素偏移为 `row*ncols+col`。`MatrixMut` 另提供可写行、可写子视图及 `as_mut_slice`。`Owned`、`Ref`、`Mut` 和 `Resizable` 都提供这些访问的不同能力；下游可以共享矩阵接口，而不把「可读资料」与「能改变存储」合成同一权限。安全入口检查范围，内部无检查入口以已证明范围为前提。

`Reborrow` 把容器转换为适合临时访问的目标：普通切片返回 `&[T]`，`Vec` 返回 `&[T]`，矩阵 `Owned` 返回 `Ref`；`ReborrowMut` 对应可写目标。`Place` 让容器的 Deref 目标经由借用访问；`Cloned` 的 `reborrow` 实际克隆，`Copied` 实际复制，它们没有可变借用委托。`Mut` 可经共享重借得到 `Ref`，但它不能作为独立所有者再开放一份可写访问。`BoundTo` 一类内部类型用来描述借用目标与自引用的关係，不是新的数值矩阵。

<figure class="wiki-viz" data-viz="diskann-f83-subview-range" data-kind="state-diff" data-title="父矩阵3×2取后两行：基址移1×2项，新布局2×2；内存没有重排"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f83-subview-range.html" title="父矩阵3×2取后两行：基址移1×2项，新布局2×2；内存没有重排" loading="lazy" width="100%" style="min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

`Layout<T>` 存 nrows、ncols 与平台类型占位。`Owned<T>` 以 `NonNull<T>` 和布局持有 Box 切片；`Ref<'a,T>` 是同样的地址和形状加共享借用寿命，`Mut<'a,T>` 对应独占借用。它们不自动按行分配多个 Box：行是同一连续段上的指针范围；空列行可以由同一地址表示。`Owned::into_inner` 把存储归还成一个数据切片，布局不再单独管理它。默认不拥有数据的视图不能延长底层借用寿命；共享的 Ref 复制的是描述，复制 Owned 才另取元素并形成两份拥有数据。

这里还有结构表示与内存余量的两个区别。持有者表示内存和原所有权仍留着，其可变分配还可因缩放移动；view 则只是描述当下一个基址范围和借用寿命。若 Ref 与 Owned 相对般相同，前者并不因其有方法而增多一项拥有权。另一个关于行布局的细节是行列宽始终由父或子 Layout 给出，不能从一个 slice 地址和首行中的元素个数倒推出真实行数。例如第二行从何时开始取决于 ncols，不取决于第一个数是什么。

`Resizable<T>` 用 `Vec<T>` 保存所有有效初始化元素以及也许超过形状的余量，`Layout` 只圈出有效矩阵范围；监督条件为 `data.len() >= layout.num_elements()`。因此 `capacity()` 是 Vec 的追加空间基准，不等于已经读了数据，形状外缓冲不等于还有有效矩阵项。`Rows` 或 `Windows` 保留下一段的起始指针和行宽，`Windows` 还保留剩余行数、非零 batchsize。最后一段可能变少行，目标矩阵的第零行只指本窗口的第一行，非父矩阵的首行。每个迭代结果不送还新拥有者，只借回由来源拥有的范围。

`Resizable` 的余量还承载另一个状态：`data.len()` 可以大于 layout 中圈出的物理有效项目数。布局外的 Vec 元素仍在内存中属于这个容器，但 Matrix 只允许合法有效范围；两者不能混为“数据变短就会销毁”或“有分配可见”。文档示意清零形状但不缩容量，这样之后更改形状可重用分配。最后的长度和容量信息会由迭代窗口及尺寸提示改变，但它们只反映当前读取计划，并不会复制所有行。

<figure class="wiki-viz" data-viz="diskann-f83-window-last" data-kind="array-segments" data-title="五行按两行窗口切成三段：各段保留列宽，尾段只有完整的一行"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f83-window-last.html" title="五行按两行窗口切成三段：各段保留列宽，尾段只有完整的一行" loading="lazy" width="100%" style="min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 怎么实现的

### 1. 从所给数据建立经过验证的布局

`LayoutError::check` 把行×列用 checked_mul 算成元素数，再与 `size_of::<T>()` 相乘并检查字节跨度不超过 `isize::MAX`。`try_from_data` 先验证布局再看 `data.len()` 是否等于元素数，错误不改数据形状，而是返回带数据的 `TryFromError`。`row_vector`、`column_vector` 只把同一个单维序列分别标成 1×len 或 len×1，不移动元素；它们不是两种数据方向转换。`from_fn_with_layout`、`from_fn` 经已检查布局写入；真正创建需要容量的入口不允许把未初始化空间冒充合法元素。

### 2. 读行时检查边界，无检查路径列出前提

`row(row)` 用断定再做行切片，`get_row(row)` 越界返回 None。`get_element` 同时查行列，`element` 错误会触发断言；`row_unchecked`、`element_unchecked` 本身 unsafe，调用者必须保证界限。拥有者、借者的非空基址与有效范围构成接口前提，所以更底层用指针访问不需每 slot 再检查一次。越界不能由提前取一条 `as_slice` 而变成合法，从原始起始到全部元素的可读范围依然由对象约束。变灰视作删除或改写也不正确：无检查函数无额外改写的必然副作用。

### 3. 子视图只换偏移，较早的父视界不能泄漏

`subview(start..end)` 拒绝 `start > end` 或 `end > nrows`，合法时设基址加 `start*ncols`，新布局 `(end-start,ncols)`。它继承父的借期；新地址都与父 extent 重叠，因此有可读 Subview 时仍不能取得父的独占可写权限。`subview_mut` 则要求从父独占视图获取，合法两个可变子段只是先后使用不同作用域，或由分成不相交范围的任务执行。没有运算把地址重置为“子矩阵块的地址”；相关借用都追溯到同一个父存储。用第一块写、第二块读不会因两者各有切片而自动安全。

### 4. 行的顺序与并行有不同权限

`Rows::next` 检查剩余行数，按 ncols 生成共享切片后推进指针；`RowsMut::next` 每次产出的可写行域不相交，并维护后一指针。`Windows::next` 每次扣至多 batchsize 行，余下继续；`size_hint` 用 ceil(remaining/batchsize) 表示预计窗口数。`par_rows_mut`/`par_window_iter_mut` 在 Rayon 中分别划分互不重叠元素行域。开启该接口还受 feature 约束；并行函数运行时要分类元素是 Send 还是 Sync，不能把可变工作者全视作只读需求。借用迭代器并不是底层数据的新拥有者，顺序 yield 共用切片允许共享读取；对可写行序列，不能同时保存两份指向重叠行域的旧借用后再写。

### 5. 矩阵的伸缩有两种透明不同目的

`Resizable::resize_with` 先重新验证布局。若新需要超过 `data.len()`，用指定闭包创建缺少的元素；否则只改 layout，释放或重塑不需移动旧值。成功调用的新形状不是重新清零，`resize` 只借用 `T::default` 初始化实际补出来的部分；之前形状外还存在的数据仍可能出现在新的有效区域。`clear` 把 layout 置 0×0 并保留分配，`shrink_to_fit` 则截断 data 到最后有效元素并释放多余容量。`Resizable -> Owned` 转换同样截断多余尾部，`Owned -> Resizable` 可保留底层数组而不拷贝。两者返回都仍是独立的拥有状态，不创造共享可写所有权。

### 6. 改变排列与改变标签要分辨

`Matrix::transpose` 分配新的 Owned，遍历 `(row,col)`，从原 `(col,row)` 克隆。新第一行是原来的第一列，而不是原结构体中的行列名交换。所见底层结果不等于旧矩阵原地被置换；`Layout::transpose` 只是交换形状描述，可在知道数据应怎样重新读时作准备。不能对这个 layout 直接使用同基址而不搬运，否则连续区间仍按原位置解释。`try_map` 产生新元素类型的矩阵，通过 `rebind` 重新检查字节上界再收集新元素；新数据由集合决定，和旧值共享不自动成立。`subview`/迭代器切行行为，和真正转置复制不是同一种变更。

### 7. 借用目标并非总是同一地址

对 `Vec<T>` 的 `Reborrow` 返回切片；`Ref` 重借仍返回 Ref，`Mut` 共享重借返回 Ref，可写重借仍为 Mut；`Cloned`/`Copied` 分别调用 clone/copy 并返回自身类型。这解释了为何这些重借需要读目标，而非假定每个 trait 都是“取出原来的引用”。`ReborrowMut` 为可变切片、Vec、Box、矩阵及可变包装等特定类型实现，Cloned/Copied 没有返回原存储的可写重借。底层 `unsafe` 仅用于真实成立时的手动视图转换，不能凭重借能力的表面一致来安全管理原始指针和释放。

### 8. 单个元素引用与整块切片的边界

`get_element` 返回叶子的共享引用，`rows` 返回行切片；内部的整块读取比一个元素宽，仅因前一步范围已由安全原语证明。通过 `subview` 取两列再调用 `element(0,3)` 会越界，不同于从原父矩阵看第四列还宽。尤其取最后一行时，继承列宽仍是原列宽，新布局的行号不会影响列界限。释放或修改形状时会重新取得独立控制权；以前创建的 Ref 若仍活的借用，编译器会拒绝冲突修改或所有者消耗。不要把外部的繁重计算代替这条存活约束。

## 一次操作里数据怎么变

试一例三行两列的 `Owned`，按内存顺序为 `[10,11,20,21,30,31]`。行零是前两项，余下的各自成行。假定调用 `subview(1..3)`，基址移到索引二而非重新拷贝，新的形状2×2。新矩阵(1,0)映射到父矩阵(2,0)，值为三十。再对子视图 `transpose`，新 Owned 存储为 `[20,30,21,31]`：第一行来自父矩阵第一列，且不再位于原基址。原六个值及次序不变。若只把旧 Ref 的行列标签互换，地址不会随之交换，连续行的主序列还留在原位。

某些情况下并不建立任何实际动态内存，仍可声明一个空形状，例如 `0×2` 或 `2×0` 的布局在界限内。它们各自的总元素均为零，但并不说明行界一样：前者没有有效行，后者保持两个空行。对后者取可写行迭代，会出现多个零长度可变切片；后续不得把它们误当真正的非空槽。题目所举六数是具体数据，不能靠后方内存里还留有旧值来为新的矩阵取额外元素，也不能将空行数按列宽整除的结果代替布局里的真实数值。

也可以只借只读矩阵以说明借用期：由 Owned 取得 Ref，子矩阵再借出某个行范围，二者都从未获得释放权限。要改变同一元素，则需先借独有视图，读取结束并离开其使用区域后，才能再由父取得下一次独占。若编译期发现仍有未结束读借，后续写操作会被拒，而不是在运行时用某个标志悄悄复制或回滚。将 Ref 传入通用辅助函数时，其函数返回的引用继续带来源寿命；只要原拥有者已交出到别处，原旧引用不可继续使用，数据和借用约束要保持在一起。

把原矩阵经 `From<Owned>` 送给 `Resizable`，增加形状到1×6时仍只六元素。之后设成2×2，只前四项是有效矩阵，改形状不会删最后两项；转回 `Owned` 会在铸造新的拥有视图前截掉余量。调用 clear 把视觉形状置成0×0，还能保留底层分配，随后重新设较大形状时可复用；先写自己需要的新值，不能依赖任意旧的余量。若从可变矩阵按lines分派修改，需要确认各行各任务不相交；共享 Ref 读取与独占 Mut 写入不能同时持有同一个底层可变对象。

## 关键取舍

一维切片简单，有很多数据消费函数可复用，但调用方须自己管理行宽和指针推进。行主序矩阵允许一次描述形状及其借用，多个行列操作共享同一范围检查与偏移公式；需遵守其布局前提及接口风险。可重借能跨容器、切片和包装保持生命期关系，减少为单个临时值任意造拥有副本的机会；一些包装的复制行为仍不同，不是每种都能借回内存。保留余量的矩阵便于重分配少一些，却必须知道旧值可能是未指定的，只有显式初始化或改写才适合消费。各种 API 能为局部计算提供更直接形状，不意味着共享所有权的成本消失或数据一般都能随手转换。

## 边界与常见误解

- **不是行列与数据长度对上就能按行列读。** `try_from_data` 只验证形状与传入长度，不知道原来的物理排列是否已按行摆放；原列主序输入要重排，不能只贴标签。另一方面，已经行主序的数据不必复制才可暂时当作矩阵。
- **不是拥有、重借和视图都拥有自己的副本。** `Owned::clone` 能形成独立数据，Ref 重借借回原内存；`Cloned`、`Copied` 的目标是拷贝。`Place` 委托目标也不等于直接拥有树第二份。
- **不是所有索引代码都返回 None。** `get_row`、`get_element`、`subview` 按范围可以返回 None；`row`、`element` 为断言路径，无检查方法本身 unsafe。每个限制的接受值和结果要按各方法看，不以为有一个安全名称就永不 panic。
- **不是清空、缩容、改窗口都删除尾部。** 设小形状保留 `Resizable` 的底层数据；转成 Owned 和 `shrink_to_fit` 才截断。清空后的容量仍存在，新形状不保证尾部初始化为使用者所需的值。
- **不是泛化重借消除借用约束。** 视图及其借用受父对象寿命约束，`Mut` 不能复制成两份独占。Rayon 可变窗口只在输出区间被正确证明不重叠时安全，并非另有一个免边界、免元素线程标记的写入入口。

## 源码落点

| 位置 | 符号 | 观察点 |
|---|---|---|
| `diskann-utils/src/views/rowmajor.rs` | `Matrix`、`MatrixMut`、`Layout`、`get_element` | 行主序公式、形状与读写边界 |
| `diskann-utils/src/views/rowmajor.rs` | `Owned`、`Ref`、`Mut`、`Resizable`、`from_fn_with_layout` | 拥有量、借用、有效长度与重新初始化 |
| `diskann-utils/src/views/rowmajor.rs` | `subview`、`subview_mut`、`transpose`、`par_window_iter_mut` | 范围、重排与可写分块 |
| `diskann-utils/src/views/rowmajor/iter.rs` | `Rows`、`RowsMut`、`Windows`、`ParMut` | 指针游标、尾块与互不重叠界 |
| `diskann-utils/src/reborrow.rs` | `Reborrow`、`ReborrowMut`、`Place`、`Cloned`、`Copied` | 不同重借目标及拷贝区别 |

## 参考

- [DiskANN 源码](https://github.com/microsoft/DiskANN)：`diskann-utils` 的 `views::rowmajor`、迭代工具与重借 trait 实现。
- [Rust 切片](https://doc.rust-lang.org/std/primitive.slice.html)：连续内存范围、可变借用与索引边界的语言基础。

## 与主核 / AI 的关系

主核可以把一批评分矩阵或中间数借作行主序计算，再按行窗口分配给不同任务；要对它改写时先获取独占权限，写不同位置的分派才可并行。AI 特征缓存也可有统一宽度，但仅按列摆放不因行视图而变正确。先用小矩阵核实行切片和实际数据的转置、余量形状及借用退出，再测吞吐。这里管的是布局、访问和存储生命周期，不是推理算法质量或硬件内核算子的处理精度。
