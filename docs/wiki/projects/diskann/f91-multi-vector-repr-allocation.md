---
project: diskann
feature: multi-vector-repr-allocation
title: "同一多向量矩阵的三种句柄：形状、原始行存储与谁负责释放"
page_type: feature
schema_version: 2
refs:
  - path: diskann-quantization/src/multi_vector/matrix.rs
    symbols: [Repr, ReprMut, ReprOwned, NewOwned, NewCloned, Standard, Overflow, Mat, MatRef, MatMut, from_fn]
  - path: diskann-quantization/src/utils.rs
    symbols: [box_into_nonnull]
---
## 先讲个场景

准备多向量数据时，每条子向量可以含有多个浮点分量，各条长度相同。创建`Mat<Standard<f32>>`后，可以用自己的`get_row`借用行；只读`MatRef`也能看这组数，`MatMut`允许改行。仅复制只读视图不等于复制底层数组。谁创建内存，谁能用行引用改原数，谁在最后负责释放，要看具体的句柄和表示。

例如两行三列的`Standard<usize>`有两路子向量，每条三格，六个值放在同一数组中。数组只分配一次，按`get_row`分别借出各段；行引用在拥有矩阵的借用期间可用来读值，不能各自当作独立的所有权。形状记录行数和列数，而不再存一份数值；`Mat`保留一段指向该数组的原始地址和这份形状，并拥有那些内存。只想读行时用只读视图，想在原数组改值时用可写视图；若另存一份能够独立修改的数据，需要克隆元素并取得新分配。本篇讲`multi_vector::matrix`的通用表示层与`Standard`实现；其他表示具体如何运算，不在本页。


## 一句话职责

[`Mat<T>`](<D:/opensource-repos/vector/diskann/diskann-quantization/src/multi_vector/matrix.rs#L587-L603>)是拥有者，保存指针和其表示`repr`。`MatRef`借出只读行，`MatMut`借出可写行。`Standard<T>`用二维形状说明怎样把一整块元素切成等宽行；`ReprOwned`与`NewOwned`则规定怎样取得、释放一份适合该表示的内存。它们共同保证行访问与持有关系相配，而不是`MatRef`自己管理内存。

<figure class="wiki-viz" data-viz="diskann-f91-repr-handles" data-kind="struct-layout" data-title="一个拥有者与只读、可变借用：同一数组，访问范围和释放责任不同"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f91-repr-handles.html" title="一个拥有者与只读、可变借用：同一数组，访问范围和释放责任不同" loading="lazy" width="100%" style="min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 机制是什么

`Repr`是最低层的排布接口：给出`nrows`、`layout`和无检查的行读取方法。`ReprMut`增加可变行方法，并要求不同下标取出的可变行互不相交。`ReprOwned`继续要求给出与该表示兼容的释放方法。构造侧的`NewRef`、`NewMut`、`NewOwned`分别从现有切片或新分配初始化；它们不是另外几种运行算法。`Mat`、`MatRef`、`MatMut`将资源和访问限制分别表现为拥有、只读借用和可变借用。

对于`Standard<T>`，`nrows`是条数、`ncols`是每条向量长度。元素按行连续存放，第`i`行从`i*ncols`开始，长度`ncols`。矩阵布局是连续`nrows*ncols`个元素的数组布局，而非每条向量独立分配。因此`get_row`取得原生`&[T]`，不构造投影、不用先调用算法距离。`repr`与`Mat`记录在一起，阅读行就必须知道当前使用的是哪种表示；同为字节指针不代表两种布局已经算出了相同的行画法。

<figure class="wiki-viz" data-viz="diskann-f91-repr-creation-drop" data-kind="flow-chart" data-title="从定长填充到释放：标准矩阵的 Box 转入指针，Drop 按形状重构后销毁"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f91-repr-creation-drop.html" title="从定长填充到释放：标准矩阵的 Box 转入指针，Drop 按形状重构后销毁" loading="lazy" width="100%" style="min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

`Standard<T>`只存`nrows`、`ncols`及类型标记`PhantomData<T>`。两个尺寸是`usize`，类型标记不存一份T数组；因此该形状类型可复制、复制不复制矩阵内容。相等比较的是两个尺寸，两个形状即使元素总个数相等，行列不同也不相等；形状与数据切片是分别检查的对象。例如两行三列与三行两列都有六个元素，却把每一行分为不同的长度。两行三列的第零行是首三个元素，三行两列的第零行只有前两个。取数时元素的`size_of::<T>()`才进入布局计算，标准数组按六个T连续存放。`Overflow`带原行数、列数与元素大小，`Standard::new`既检查元素总数能否由`usize`表示，也检查所得元素宽度的数组是否能满足字节大小限制；成功构造验证形状和预算，方便后续构造器据此分配；尚未取得数值数组。

`Mat<T: ReprOwned>`的字段是`ptr: NonNull<u8>`、`repr: T`、`_invariant: PhantomData<fn(T)->T>`。原始字节按`repr`的规则来解释，生命周期不受一个借用参数限制。类型级`Send`/`Sync`跟随表示的对应约束，不表示共享的矩阵会自动加锁。`MatRef<'a,T:Repr>`有指针、表示和`PhantomData<&'a T>`；`MatMut<'a,T:ReprMut>`有相应可变借用的生命周期，具体只读/只写行如何返回由表示决定。若想从视图重取所有权，`to_owned`/`NewCloned`是单独的复制构造。

普通切片可以构造只读视图，已有可变切片可构造有写权限的视图；`NewRef`先验证实际切片与形状相符。`NewOwned`则被要求返回与`ReprOwned::drop`兼容的指针。`ReprOwned`文档的契约要求指针与同一表示匹配，只释放一次，之后不得再解引用；这些是扩展实现必须遵守的条件，不能从少量量化、分块类型可编译，推出任何外部自定义表示都已验证。

按标准布局，`Standard<T>`的行访问是带类型的切片；通用`MatRef<T>`的行类型由`T::Row`提供。因此读一个拥有矩阵、读借来的视图，可以复用同一类行接口。某表示的列不必都是普通`f32`分量，也可以承载量化码等字节，具体由`repr`和`get_row`定义。仅由`as_raw_ptr`给出的地址不能确定如何解释这些元素。若从可变引用取只读视图，`Reborrow`缩短借出的权限范围，直到归还前不能通过原来源再次可变访问。

## 怎么实现的

本节把取得数组、取得可写行、建立新副本和释放资源分开。通用类型规定它们必须怎样配合，具体的有权读取、分配和释放由表示类型给出；下面的路径以标准矩阵为例。

### 1. 创建形状之后，另外分配并填满

`Standard::new(rows,cols)`把行列乘积和内存预算检查放在取得任何数组之前。`std::alloc::Layout::array`也以该形状算字节排布。创建标准拥有矩阵时，`Box<[T]>`先建成合法长度的数组，`box_to_mat`用`box_into_nonnull`取非空指针。`box_into_nonnull`的参数是`b: Box<[T]>`，其中的`b`是待移交的定长数组。它接收`Box::into_raw(b)`的结果并包装为`NonNull`，不再由原来的Box局部变量自动析构；`Mat`随后接管这份内存。

`Mat::new(repr, initializer)`经对应`NewOwned`，例如传`Defaulted`便是把缺省初始化得到的定长数组放进新对象；`Mat::from_fn(repr,f)`直接按元素总数依次调用生成器。入口给出的是已经取得形状的矩阵值。它不检查每个值是有限数、归一化、索引编号还是另有用途。

### 2. 按形状切行，分别授只读与可变行引用

`Standard`的行方法以基地址加`i*ncols`取得第`i`行的元素起点，把长度设为`ncols`后形成行切片。只读和可变两份实现分别返回`&[T]`与`&mut [T]`。`Mat`、`MatRef`、`MatMut`的公开`get_row`先检查`i < num_vectors()`，越界返回`None`；通过检查才把下标交给表示层。内部行方法中的`debug_assert`仅作开发期检查。对应可变入口同样先判断行号，再借出该项的可写切片。

同一对象的只读视图和可变视图与拥有对象共享起始地址，取行并不新建对象。借用规则使读取期间不能通过可变行另写这一份数据；释放内存时也需要保证没有仍可用的行借用。这些方法的可用范围来自构造之前的形状和切片长度检查，以及上一节列出的匹配释放契约。`as_raw_ptr`交出的是只读地址，不转移释放责任。

### 3. 可变切片权限随借用归还

`Standard`的`NewMut`先用形状要求检查切片长度。合法时由`as_nonnull_mut`取得非空地址，`MatMut`保存该地址与规格。它的`repr`属性和`vector_dim`、`get_row`等访问仍可用；要改某一格，经`get_row_mut`或`rows_mut`把这一行作为`&mut [T]`借出。每次取得的可变行有自身的借用范围；返回的行并不拥有数组。若调用者只需要借出更短的只读视图，它可以把权限收缩在该借用上，而不把原矩阵移交给算法。

### 4. 行视图不改行列配置，只改变元素

`MatMut`来自已有可变切片时，`NewMut`先比对期望元素数。方法给的`get_row_mut`或`rows_mut`交出对原存储的可写切片。`Standard`的行数、每条宽度来自表示而未改变，改的是元素；它不是可变长度的二维列表，不从矩阵行增删子向量。一条向量上的改动在行借用结束后仍由拥有对象保存。若希望之后只读访问，可以用`as_view`或更通用的`Reborrow`借出只读视图，二者不执行元素复制。

### 5. 独立副本经 `NewCloned` 构造，不由裸指针共享

`MatRef::to_owned`经`Standard`的`NewCloned`逐项克隆元素，再装入一份新分配的矩阵。它让副本与旧值独立；这里要求元素的`Clone`，不另要求它们为`Copy`。反过来，`Clone for Mat`需要`NewCloned`。`as_view`与`as_view_mut`不创建那份拷贝。取得同一数据的只读借用是权限变化；独立拥有副本必须与旧分配分开，才能分别处理写入和释放。复制原有只读视图不会产生这份新分配。

### 6. `Drop`按表示释放，对应获取时的约定

`Mat::drop`把自身的指针和表示交给`self.repr.drop`。标准表示的释放代码按同一`nrows*ncols`构造一个`Box<[T]>`，交给Box析构完成释放；它与创建时通过Box取得的数组匹配。这里没有再借一个`Slice`长期持有该数组，也不是使用一套独立的`Vec::from_raw_parts`二次释放规则。拥有层把释放操作交给具体表示，不假定它的扩展布局都是直角数组长度或同一种释放规则。

`ReprOwned`从分配入口到`Drop`都由类型契约约束：同一表示负责相应的布局和释放。构造函数用`unsafe`取得指针是内部代价，公开的切片入口仍要检查长度。此设计适用于标示为安全接口的局部操作；延长手动`from_raw_parts`和原始指针寿命、跨线程并发改写、通过FFI拿错分配器，都不由这一个实现代为证明。本篇也不以源码有`unsafe`就声称内存安全已验证。


## 一次操作里数据怎么变

先确认六个值由原数和副本各自持有。以下对原数的写回，与借用存续期间的只读访问不同。

先取一个数据片的前六个`usize`，用成功校验的两行三列形状来划分。用`Mat::from_fn`生成时，生成器逐格被调用六次；按`10*i+j`给值，第零行得`[0,1,2]`，第一行得`[10,11,12]`。原矩阵的行下标从零起，两条有效行分别在这两段，读第一行第二个分量是十一。读第一行时偏移是一个行宽，即从数组第零项开始，行内第二个分量位于起始后第二项；读第二行则先跳过整个第一行。再将第一行第二列改为六十：原来的拥有矩阵从这一位置读到六十，行数、每条宽度都没有改变。

接着取同一形状的两个拥有矩阵：从原矩阵的只读视图运行`to_owned`，副本先得到按顺序相同的六个值，但副本的数组由`NewCloned`另建。更改副本某一格，原矩阵对应格不变；原矩阵对象销毁时，仍保留其独立副本，不把同一存储释放两次。三行与两列本身是独立于元素的形状。改变它不会自动改变原矩阵的行数，也不能靠乘法结果同为六就认为行列等价。只有五个元素的切片则会被`NewRef`拒绝，不向缺的位置补数。独立副本构造完成后，持有`Mat`的一方与另外借用原数组的视图，各自受各自的生存范围约束。

复制原来的`MatRef`、而不调用`to_owned`时，后者只多出一个指向同一借用范围的句柄。两份视图不能分别用来释放原数组，也没有各自独立的元素可写。原数组并不因为生成了两个形状而另排数据。按三行两列来切，第零行含首两个元素，第二行含末两个元素。前面的三行两列描述如果错移给它，会把原来的行界混淆。

<figure class="wiki-viz" data-viz="diskann-f91-repr-rows-copy" data-kind="state-diff" data-title="同一六元素数组的两行三列解读，以及拥有副本的独立写入"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f91-repr-rows-copy.html" title="同一六元素数组的两行三列解读，以及拥有副本的独立写入" loading="lazy" width="100%" style="min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 关键取舍

用布局接口统一形状、逐行引用和资源管理，多个表示可以复用查行、迭代和视图转换的代码。对于标准表示，一个`Box<[T]>`里的连续行使整体扫描与按行切片共用数据；错开数据到每条独立分配并非此路径。这样的统一让部分操作需要unsafe扩展契约，类型检查并不能验证所有行长度分配或对齐承诺。复制、借用和可变访问分开控制成本与权限；`Clone for Mat`经`NewCloned`生成新数组；只读`MatRef`自身可复制，不代表再次复制数组。是否适合高并发或其它存储介质不由句柄形状单独决定。

## 边界与常见误解

- **同一矩阵可以有不同的句柄，但不是几个不相关的矩阵。** 拥有、只读和可变视图可以指向同一份存储，只因类型、可变权限和生命周期不同；原始切片用于构造，释放仍应走创建时对应的所有权路径。
- **形状正确、存储连续，不等于数据没有别的类型含义。** `Standard<T>`不存每行的业务类型或逐行长度，读取返回元素。即使数据能作为某个量化的字节装入，也不保证距离或检索结果对这些元素有意义。
- **行共享一个底层数组，并非每条另分配一次。** 标准表示的每一行是同一数组的一个区段；调用者遍历返回的行引用时，不应另把这些行当作互不相关的拥有对象。释放拥有矩阵的是`Mat`，而不是已经缩回的切片借用。
- **源码有实现，不代表所有内存使用情形已测到。** 本页核对接口契约、实现和源码中的检查方法；类型级编译示例、常规越界/错误样例所能说明的范围有限。没有重新运行Rust测试、压力测试、内存检查工具或性能基准。

## 源码落点

| 位置 | 符号 | 观察点 |
|---|---|---|
| `diskann-quantization/src/multi_vector/matrix.rs` | `Repr`、`ReprMut`、`ReprOwned`、`NewOwned`、`NewCloned` | 行列/布局接口、可写区段、构造与配套释放约定 |
| `diskann-quantization/src/multi_vector/matrix.rs` | `Standard`、`Overflow`、`Mat::from_fn` | 规格、乘积与字节预算、连续存储 |
| `diskann-quantization/src/multi_vector/matrix.rs` | `Mat`、`MatRef`、`MatMut`、`MatRef::to_owned` | 持有与借用、只读及可写行、逐项复制 |
| diskann-utils/src/lib.rs | `Reborrow`、`ReborrowMut` | 由可变引用取得临时只读/可变视图的辅助接口 |
| `diskann-utils/src/views/rowmajor.rs` | `Matrix`、`Ref`、`Owned` | 标准数据的连续排布；本页只讨论其中被适配的多向量层 |

## 参考

- [DiskANN 源码](https://github.com/microsoft/DiskANN)：`diskann-quantization/src/multi_vector/matrix.rs`的表示接口、矩阵句柄、`Standard`构造与释放。其它内核或量化接口如何处理数据不由本页公式覆盖。
- [Rust `Box::into_raw`](https://doc.rust-lang.org/std/boxed/struct.Box.html#method.into_raw)：把Box转为裸指针并停止自动析构的含义；本文对照本地代码说明构造路径，未执行此链接文档的示例。

## 与主核 / AI 的关系

多向量模型可能按小段生成多个嵌入，内存层保存这些已提供的数字，并管理访问权限。把一次性填充的矩阵交给算法，可以让计算用只读视图；需要产生独立结果时再复制。入索引、重排或量化是否改变数值，由其它功能规定，本层不替它们决定向量是否可信。
