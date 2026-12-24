---
project: diskann
feature: aligned-allocation-ownership
title: "对齐分配与所有权封装：Poly 使对象和分配器成对，Bump 只整体归还"
page_type: feature
schema_version: 2
refs:
  - path: diskann-quantization/src/alloc/traits.rs
    symbols: [AllocatorCore, Allocator, AllocatorError, allocate, deallocate]
  - path: diskann-quantization/src/alloc/mod.rs
    symbols: [GlobalAllocator, ScopedAllocator, allocate, deallocate]
  - path: diskann-quantization/src/alloc/aligned.rs
    symbols: [AlignedAllocator, new, alignment, A64, NotPowerOfTwo]
  - path: diskann-quantization/src/alloc/bump.rs
    symbols: [BumpAllocator, next, allocate, deallocate, capacity]
  - path: diskann-quantization/src/alloc/poly.rs
    symbols: [Poly, CompoundError, TrustedIter, new, new_with, new_uninit, into_raw, from_raw, new_uninit_slice, from_iter, assume_init, Deref, Drop]
---
## 先讲个场景

量化表往往有多个小数组，每个数组需要不同的起点对齐，也会在不同时间构造出来。如果一开始只分出大块内存，再把这些数组放进去，那么必须保持两件事：哪些字节已经分给拥有者，以及哪些值确实已存入。分配失败时不应继续取得切片；对象被主动丢弃时也不能把它占用的位置转给新对象。这里用 `Poly<T,A>` 来持有值、指针与分配策略，用 BumpAllocator 解释怎样从同一缓冲继续取空间。下面的例子只谈内存，不把这种方法称为免费或更快的计算。<figure class="wiki-viz" data-viz="diskann-f85-poly-pair" data-kind="struct-layout" data-title="Poly 持有什么：对象指针、分配器和它们的释放责任"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f85-poly-pair.html" title="Poly 持有什么：对象指针、分配器和它们的释放责任" loading="lazy" width="100%" style="min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

`AlignedAllocator` 把 `PowerOfTwo` 保存为二的幂的指数，分配时 `align_to` 原布局，使至少满足要求的边界。它对布局做的委托检查和对请求者返回的可写范围均走 `GlobalAllocator` 这一底层策略。`NotPowerOfTwo` 描述对齐参数不正确的错误类型，实际构造路径用 `PowerOfTwo` 表达前提。提升对齐并不改变数据语义；布局大小与对齐是两个约束，按不是二的幂所算出的偏移也不能自动得到可返还的分配。

`BumpAllocator` 存一个共享的 `Poly<UnsafeCell<[u8]>,AlignedAllocator>` 与原子 `head`。一个请求到来，算法从当前偏移得到向下一个对齐点后的区间，比较它与 `capacity()` 限制，不再给先前释放的小块腾出可重用范围。分配成功后 `head` 增长，小块的 Poly 析构只完成本体清理，不修改 head；底层大块等最后一个相关 Arc 拥有者完成后交还。Rust 允许零大小类型和零字节布局，但 GlobalAllocator 会拒绝零大小的分配请求，Poly 自身对零大小对象有悬空指针对应的构造处理。

再往前一步，Poly 可以在只分配、尚未写入值的 `MaybeUninit` 外壳上工作。可直接存已经把值移入的对象；切片要从迭代器或内存布局填入，所需证据比“有一个数组”更强。`TrustedIter` 的精确长度承诺让只读、既有存储分配一次的代码有前提；泛化遍历器不因为精确长度这个名字就会自动受信。只有在全部位置可读以后，将它转换为普通 T 的包装；中途失败的清理只涉及真正写出过的项目。这些转换不会新造出另一个拥有者。

## 一句话职责

`AllocatorCore` 按布局提供满足大小与对齐的范围，并按原指针、原布局接收返还；`Poly<T,A>` 让值、切片或 trait 对象和它的分配方法成对持有。AlignedAllocator 提高请求对齐，BumpAllocator 按递增的占用位置分配，各小段分别析构，预分配整块由最后的相关分配器拥有者释放。

## 机制是什么

`AllocatorCore::allocate` 接收 `std::alloc::Layout`，成功返回至少满足字节数和对齐的 `NonNull<[u8]>`，否则返回 `AllocatorError`。`deallocate` 要求传入原本由该分配器给出的指针及原布局，是 unsafe 调用。`Allocator` 再加 Clone，让分配器可以随一个拥有者复制；有些克隆共享内存和位置，并非复制一份数据。`Poly` 的释放先析构其中的值，再申请返还。`into_raw` 会把指针和分配器同时交出，不再自动清理。

若只需要取得指定对齐的一个值，AlignedAllocator 可将布局的 align 抬到请求边界；若需要在同一个预分配区供多个值使用，Bump 通过共享 head 向前推进。两种方法都可与 Poly 配合，但一个适合作为上层分配策略，另一个明确不逐项收还。非普通对象的初始化条件还包括哪些位置已经写入，指针是否非空并不足以判断。普通值的大小/对齐、已拥有的容量和能够读的项目是三套信息。

## 数据结构长什么样

多份 `Poly` 不必然共享同一分配器，更不是一个拥有者的数个指针副本。切片为空不等于分配失败，拥有者可为零元素持有对齐的非空指针。

不同布局分配器可选择不同的对齐，实际内存布局仍是拥有元素。`Poly` 的读访问借自拥有对象，而 `DerefMut` 的独占性使修改不能与另一次已活跃借用互不协调。对于切片，普通 API 返回元素的范围，`MaybeUninit` 提供的是等待写入的槽；初始化完成后类型改变，但大小及地址不必另申请。

首先看普通值：它的大小和对齐由 T 布局决定；分配区可能还留白，但 T 自身不因某分配器的策略自动变大。切片则增加元素数，内存仍是连续 T 元素；是否分配、能否立即使用同一指针，要与初始化状态分开。`Deref` 从 Poly 取只读对象或切片，`DerefMut` 通过独占借用访问元素，并不改变指针的所有关系。`Owned` 区别于借用它的 `Ref`：不在 Poly 中的独立引用，不能越出拥有者而继续存活。 Poly 的地址字段不持有类型对应的布局头；能读到这一地址不代表你能从它重新建立一个能够正确析构的拥有者。切片的长度、元素有效性和所属策略必须连起来说明。

<figure class="wiki-viz" data-viz="diskann-f85-bump-carve" data-kind="array-segments" data-title="一次分配后留白，然后才到下一个对齐起点；128字节例显示A与B的局部范围"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f85-bump-carve.html" title="一次分配后留白，然后才到下一个对齐起点；128字节例显示A与B的局部范围" loading="lazy" width="100%" style="min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

空壳可能有长度但尚未写出 T 的有效表示；即便字节都是零，也不等于各建模类型已有合法默认值。常规切片接口只接受完整构造后的元素，创建时先有 MaybeUninit，再根据实际写入进度升级；这段过程不改变内存储存归属。

全局分配器的逻辑简单，由 `NonNull<[u8]>` 返回字节数和起始地址，之后用原布局释放。`ScopedAllocator<'a>` 借用另一个支持调试输出的分配器；其克隆对象仍仅活得这么长，不能通过复制指针把借用延长。`BumpAllocator::as_ptr()` 给出基础地址，`capacity()` 给总字节额度；但 `head` 是共享增量，两个连续请求会受到并发提交影响，并非在调用前查询出的差值就必定仍够用。分配器的共享是正确性责任，不等同于把任意拥有的切片开放为共享写。

<figure class="wiki-viz" data-viz="diskann-f85-unsafe-border" data-kind="flow-chart" data-title="从未初始化存储到拥有值的Poly：初始化证据、析构和分配器返还"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f85-unsafe-border.html" title="从未初始化存储到拥有值的Poly：初始化证据、析构和分配器返还" loading="lazy" width="100%" style="min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 怎么实现的

### 1. 对齐按布局抬高

`AlignedAllocator::A4` 到 `A4096` 代表该明确边界，可由 `new(PowerOfTwo)` 另建。若 T 需八字节对齐而策略承诺六十四，传给全局分配的布局应抬到六十四；不是把元素的尺寸强行补到六十四。释放也用 `align_to` 生成与分配一致的布局。原始地址还可能来自分配器对较强布局的正确满足，不能只取一个地址满不满足某个整除就断定分配器正确。

### 2. GlobalAllocator 明确零大小是错误

`GlobalAllocator::allocate` 若收到零字节布局直接返回错误，其他布局调用全局 `alloc`，将空地址转成 Err，成功则用长度组装字节范围。它自己不含额外头数据；返还时会收到合法的裸指针和布局。因此想要不减机制地处理零大小值，必须看 Poly 专门的构造，而不能假设全局入口总会给悬空位置。

### 3. 原子 head 只负责提交偏移

`BumpAllocator::allocate` 先从基址和 head 计算下一个对齐起点及其加请求长度后的尾位置，检查是否在容量内以及算术是否溢出，再提交。CAS 失败时取最新旧 head 重算，成功后产出长 `layout.size()` 的切片。相邻分配的状态在相邻值时如此，但在并发字译者之间可能由另一次成功请求先推进。返回的是自己这次提交的范围，非未来任意请求可继续写的位置。

### 4. Bump 空返还不等于各元素无析构

`BumpAllocator::deallocate` 不更新 head，这是为了防止已交给另一个拥有者的字节再次被交出。Poly 的 Drop 将先调用 `drop_in_place`；若 T 有代码需要释放内部资源，这一步必须完成、且只完成一次。`Arc` 的内层缓冲则在最后拥有者结束后才析构并释放，释放大块与其 Clone 保留的单笔小范围不可直接比较。一个对象已经析构，另一对象的分配器拥有权仍可能活着，这两件事不能推断彼此。

### 5. 未初始化状态不只是全零

`Poly::new` 向申请空间写值；`new_uninit` 或 `new_uninit_slice` 只提供 `MaybeUninit` 外壳，值可以是任意字节，不能以默认零值代替已经写入的合法 T。`new_uninit_slice` 先由 `Layout::array` 算出所需空间，并处理零字节布局。`assume_init` 是 unsafe：由初始化的人证明全部位置已就绪。对于含需要清理解构分支的值，不能提前称覆盖好了。

### 6. from_iter 需要长度承诺并记录填写进度

`Poly<[T],A>::from_iter` 先按 `TrustedIter::len` 申请空间；合法的 slice、Range、Vec 消费迭代器等被明确实现过。普通可自己编写命中式遍历器可能返回不实长度，因此接口不给所有迭代器。内部 Guard 记录已经写入的位置；若迭代器、写入等导致 panic，Guard 会把已写值逐个清理，未填的槽没有假定成 T。成功完成才解除保护并转为有效切片包装；这不是异常重试入口。

### 7. 新拥有者、借用和释放必须用不同入口

`Poly::new_with` 先为 T 分配，传入分配器克隆给构造闭包，成功才把构造值写进该位置；错误分成申请失败与构造失败。`into_raw` 解出原始指针和分配器，取消自动析构，后继若 `from_raw` 重组须满足原生来源、对齐与有效 `T`。若调用者只想取只读切片，不应把 ownership 拆开。`ScopedAllocator` 借用寿命，Deref 依附拥有者，任何裸指针都不是延长资源的凭据。

### 8. 复制对象与复制策略是两层

为 Poly 执行克隆时，涉及值守住的元素能否 Clone 和如何复制；如果容器持有的是切片，则各元素各自复制。对于分配器，Clone 可能共享 Bump 的内部资源，也可能别的实现有自己定义。仅依据“两者都叫 Clone”猜内存是新缓冲还是同源栈区；表中没有此区分。`new_with` 的闭包等嵌套构造应让对象和其分配器都遵守期限，不能假设特殊情况下的任意自引用安全。

## 一次操作里数据怎么变

对一个有 `DerefMut` 的拥有者，可以覆盖已有元素；这没有偷偷替换分配区的长度或对齐。未初始化的覆盖、写越界、在元素仍需要析构时失去所有权，都应避免。读值之前先满足前提，查结果之前也未必要对每行整片重分配。

由 A 定义请求方式，由 T 定义每个对象的大小与对齐。指针只是位置，`Poly` 的拥有义务还包括析构和将空间交给正确的管理者。例如一个重复伪随机的示例不是本体，不是在读取结束时直接 free，而是先会经过存储中的析构和符合原布局的返还。

从模板请求看，先以一个整数为对象，由 `Poly::new` 提供值，`Deref` 可读这个值。如果再把已有元素填成切片，读取需要元素数与范围，逐项初始化完成后才不是 `MaybeUninit` 的外壳。如果一个对象内另外需要持有内存，那部分可以用同一类分配器，也可以另走不同策略，两个拥有者的析构分别发生。

比较一片一百二十八字节的区域：第一项从偏移零占十二字节，下一项要六十四字节起点且长六字节。对齐把第二项放在六十四，结束在七十。十二至六十四这段是本轮空隙，不是元素数据；之后下一个起点从七十开始，再按自己请求对齐。如果当前头已经超过容量限制，就不交付小范围；对齐的代价不只在元素数量。

让第一项先结束：析构它拥有值，head 仍不回退，后一项仍可读取自己区间。让最终持有这个大缓冲的克隆也结束，才轮到整片归还。如果本地还留着曾经指向第一项的切片，它已失效；另一项拥有的范围仍然有效，不能因指针地址从未改变就当两值仍都可访问。

## 关键取舍

例如只是读取了某次分配得到的地址，不能据此让它比原 Poly 活得更久。多线程场景还须区分共享只读和独占写：分配器能够并发更新增长位置，不自动证明指向同一元素的普通引用也能无同步读写。需要共享时，应让不变范围和线程条件在程序中也成立。

Bump 用一次较大申请和多笔内部分配，换来无需逐项返还的简化模型；代价是可能保留空隙与剩余空间直到整体结束，也要为请求失败和共享拥有者设计好。AlignedAllocator 提高布局对齐以满足特定布局需求，却不保证更快的计算。Poly 的可自定义分配器便于将存储与策略配对，却要求 不安全的初始化与释放前提确实成立。对于少量短命对象，默认分配器与 Box 也许更直接；不要仅凭分配器名称就断定一定少一次申请或更有效。

## 边界与常见误解

- **不是高对齐就是更大的存储单元。** `size_of::<T>()` 不变；为对齐增加的地址间隔与容量余量是不同概念，应再看布局大小、边界和实际容量。对齐也不能自动提高数值精度或检索质量。
- **不是 Bump 释放小块后空间可立即再用。** 它的单次 deallocate 不回退增长位置，只有最后一个相关分配器持有者结束后整体缓冲才释放。对象析构和空间返还先后来定，不能持已释放对象的指针继续读。
- **不是 MaybeUninit 能用零值代替合法对象。** 未初始化位模式没有可读假设；只有写完每元素才能转普通切片。失败时保护的是实际写出的槽，也更不能将未经初始化内存交给任意析构。
- **不是仅有一块字节就算拥有对象。** Poly 自己记着所有权与布局，借用检查可限制下一位使用者，单纯指针不带有策略。不要把 from_raw 或 assume_init 当更短的正常构造写清；必须有它的相关前提。
- **不是分配器共享意味着数据可随意共享写。** Bump 的并发分配用原子坐标，仍不使已有的普通可变切片自动安全共享。所有权、线程共享借用的条件须按具体对象和受访元素满足。

## 源码落点

| 位置 | 符号 | 观察点 |
|---|---|---|
| `diskann-quantization/src/alloc/traits.rs` | `AllocatorCore`、`Allocator`、`AllocatorError` | 对齐大小范围、Clone 与返还条件 |
| `diskann-quantization/src/alloc/aligned.rs` | `AlignedAllocator`、`alignment`、`allocate` | 布局上抬与全局委托 |
| `diskann-quantization/src/alloc/bump.rs` | `BumpAllocator`、`next`、`allocate` | 共享余量、原子偏移与整块回收 |
| `diskann-quantization/src/alloc/poly.rs` | `Poly`、`new_uninit_slice`、`from_iter`、`Drop` | 配对所有权、初始化进度与析构 |
| `diskann-quantization/src/alloc/mod.rs` | `GlobalAllocator`、`ScopedAllocator` | 系统入口与借用分配器 |

## 参考

- [DiskANN 源码](https://github.com/microsoft/DiskANN)：`diskann-quantization` 的 alloc 模块及其对齐、Bump、Poly 测试。
- [Rust `std::alloc::Layout`](https://doc.rust-lang.org/std/alloc/struct.Layout.html)：大小、对齐与分配布局的语言基础，用于区分通用布局和自定义释放责任。

## 与主核 / AI 的关系

量化结果常由多个数组及码表组成。若它们共享分配器，读取码和表既受当前形状约束，也受整个拥有者存活约束。指针虽仍在，不说明已构造的对象仍活着，额外空间也不代表可输出数据。批处理中的平凡临时对象，直接托管能够满足需求就无须为专用分配器增加复杂性；例如只需改变暂时对齐、统一释放批处理内存时，再核对策略、释放路径和失败时的清理。
