---
project: diskann
feature: aligned-reader-platform-io
title: 对齐文件读取器：平台在批次里完成 IO，调用方只认读窗口
page_type: feature
schema_version: 2
refs:
  - path: diskann-disk/src/search/provider/aligned_file_reader/traits/aligned_file_reader.rs
    symbols: [AlignedFileReader, Alignment, read]
  - path: diskann-disk/src/search/provider/aligned_file_reader/aligned_read.rs
    symbols: [AlignedRead, new, assert_is_aligned, A512, A1]
  - path: diskann-disk/src/search/provider/aligned_file_reader/factory/file.rs
    symbols: [AlignedFileReaderFactory, AlignedReaderType, build]
  - path: diskann-disk/src/search/provider/aligned_file_reader/reader/windows.rs
    symbols: [WindowsAlignedFileReader, MAX_IO_CONCURRENCY, read]
  - path: diskann-disk/src/search/provider/aligned_file_reader/reader/linux.rs
    symbols: [LinuxAlignedFileReader, MAX_IO_CONCURRENCY, read, submit_aligned_read]
  - path: diskann-disk/src/search/provider/aligned_file_reader/reader/storage_provider.rs
    symbols: [StorageProviderAlignedFileReader, new, read]
  - path: diskann-disk/src/search/provider/aligned_file_reader/platform/windows/file_io.rs
    symbols: [read_file_to_slice, get_queued_completion_status]
---

# 对齐文件读取器：平台在批次里完成 IO，调用方只认读窗口

## 先讲个场景

磁盘索引搜索要走很多个扇区。每次读哪一段、往哪个缓冲写，是算法侧已经确定的；怎样把这些请求交给操作系统，是另一层的事。调用方准备一个连续的 512 字节请求，或准备一长串指向不同偏移的缓冲，交给 `AlignedFileReader::read`。如果一次展开的十二个节点都在等盘，逐个发读再逐个收，就可能把每次盘往返串在总时间里。这里的核心动作是先提交这一批，再等这一批中被提交的请求完成。

但这套接口并不等同于平台无关的设备直读。Windows 用重叠 I/O 和完成端口，Linux 用 io_uring；测试及 macOS 的路径会把文件内容读入内存，再按 `AlignedRead` 复制出来。还有一页很关键的细节：构造请求时的对齐验证，和平台真正提交给内核的并发调度，是两步；平台代码带有 128 条上限的批次，但它只决定何时进入下一批，并不是所有响应都会变成磁盘读取。

<figure class="wiki-viz" data-viz="diskann-f42-layers" data-kind="arch-layers" data-title="从调用方到平台：读接口、对齐请求和具体后端"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-f42-layers.html" title="从调用方到平台：读接口、对齐请求和具体后端" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

`AlignedRead` 记录一个已验证的偏移和可变内存窗口；`AlignedFileReader` 接收一组这样的请求，并负责让它们对应的内容完成写入；`AlignedFileReaderFactory` 按构建配置选出具体读取器。分配缓冲仍然属于调用者，完成 IO 属于平台实现，解释节点字节属于再上层。

## 机制是什么

两层契约分别是“请求是什么”和“怎样完成请求”。`AlignedRead::new` 先在单个请求上做检查，满足后返回一个带类型见证的值。`read(&mut self, read_requests: &mut [AlignedRead<u8, Self::Alignment>])` 接这张请求表的可变引用，结果写入其缓冲，并最终返回 `ANNResult<()>`。不同平台的算法可以决定分多少批、怎样等待、怎样处理错误，但调用者无需在批次构造处写操作系统调用。

`Send + Sync` 限定读取器类型能跨线程共享引用，同时实际读写方法仍需要 `&mut self`。这并不保证多个 `read` 调用共用同一次提交或共用同一个迭代器；需要同时开展两次读取，还需为各自取得读取器实例并安排线程。这里也不是 Rust `Future` 风格的 `poll`：其 `read` 是普通同步函数，成功返回代表当前方法的操作边界已到。调用方暂停等待实现内部发生，而不是得到一个 `AlignedRead` 就立即自行创建平台异步任务。

<figure class="wiki-viz" data-viz="diskann-f42-request" data-kind="flow-chart" data-title="三重对齐检查：指针、长度或偏移不符时不降级复制"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-f42-request.html" title="三重对齐检查：指针、长度或偏移不符时不降级复制" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

`AlignedRead<'a, T, A: Alignment = A1>` 有 `offset: u64`、`aligned_buf: &'a mut [T]` 和一个 `PhantomData<A>`。偏移是请求指定的文件字节位置，不是节点编号；缓冲是收到完成后的那片可写目标。类型参数 `A` 不占一个运行时字段，但它让请求能挂上 `A512` 这类内存对齐标记。标记实现 `Alignment`，提供字节值 `VALUE: PowerOfTwo`，原始取值由 `raw` 读取。现成有两个单位类型标记：`A1` 对所有整数界为零余数，主要用于没有设备对齐要求的缓冲路径；`A512` 对应五百一十二字节的边界要求。模块还提供构造标记的宏，文档明确允许自定义读取器给自己的标记实现 `Alignment`。

`AlignedFileReader` 的关联类型 `Alignment` 将请求的标记与实现锁在一起：`read` 签名只接受使用本读取器 `Self::Alignment` 的 `AlignedRead`。所以即使 `A1` 和 `A512` 的标记都实现了同一 trait，它们也不只是一个可以随便互换的数字；编译器要求用对表明此次读取的标记类型。若想为另一类要求使用同一平台类，就要在构造窗口、类型别名和实际提交方式上同时履行约定，而非只在注释里说做了对齐。

工厂 `AlignedFileReaderFactory` 本身只存 `file_path: String`，生产路径使用 `AlignedReaderFactory::build` 得到关联类型 `AlignedReaderType`。实现由编译条件选择：常规 Linux 是 `LinuxAlignedFileReader`，常规 Windows 是 `WindowsAlignedFileReader`，macOS 或 miri 是 `StorageProviderAlignedFileReader`。因此“不同平台走同样的读取接口”在编译后可以是不同具体结构，调用点仍只依赖 `AlignedFileReader` 与 `AlignedReaderFactory` 两个 trait。

这个请求表本身只是连续排列的描述，没有先构造一块能够同时容纳所有请求结果的联合内存。每项 `aligned_buf` 是独立借用，可以来自同一缓冲互不重叠的不同切片，也可以来自分开申请的内存；`offset` 指向的文件区间属于调用者另外的安排，元素类型与文件布局未在这一层检查。即使某平台校验偏移和窗口是否整除，也不会自动检查逐个请求的范围是否越过物理文件末尾，或核对该区间究竟能读出多少节点。节点数据要被解释，仍须交给上层并按其自身的边界处理。因此数据结构里写明的是地址与范围的数学约束，不是一次理论上可在任意缓冲区申请的条件保证；有效性要分别结合类型约束和平台执行完成的事实判断。

<figure class="wiki-viz" data-viz="diskann-f42-sequence" data-kind="sequence-diagram" data-title="三组请求的上限与完成：在每批内挂起后再等结果"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-f42-sequence.html" title="三组请求的上限与完成：在每批内挂起后再等结果" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 怎么实现的

### 一个结构同时承载地址、内容窗口和内存约束

`AlignedRead` 把文件偏移和可写切片放在同一个值里，调度和完成使用同一个目标。不能让完成后的结果另落到一份临时缓冲再复制，因为平台层从未获得这样一份额外目的；在直接读取路径，设备被要求把结果写进调用者提交的那片地址。访问函数包括 `offset`、`aligned_buf` 和 `aligned_buf_mut`，供后端读取命令参数或修改内容；临时借用各自随方法签名结束。`PhantomData<A>` 的具体用法声明了它携带类型参数但不持有该标记实例。长度、可写性的业务寿命靠切片借用约束表达；原生句柄还可离开 Rust 借用检查器，因此 unsafe 包装文档着重申明 I/O 挂起期间目标不能挪走、改作他用。

### 在发请求之前，先确认三类数值

`AlignedRead::new` 依次检查 `aligned_buf.as_ptr() as usize`、`std::mem::size_of_val(aligned_buf)`、`offset as usize`，每个值都传入 `assert_is_aligned`。它取 `A::VALUE.raw()`，用 `val.is_multiple_of(align)` 判断能否整除；不合格就给出 `ErrorKind::DiskIOAlignmentError`，消息标识是缓冲指针、缓冲长度还是偏移。只要第一个数不对便提前返回，这时根本不会产生可用请求；没有增加一个自动对齐并代为复制的后备分支。源码测试分别使用偏移 1 的缓冲切片、长 100 字节的切片与偏移 1 的请求，确认三种失败都会归入对齐错误。对于 `AlignedRead<u8, A512>`，换算到 Windows 路径的“五百一十二字节内存边界”并不是一个宽泛含义的“缓存行友好”。整块缓冲区从分配器拿出后，对切出的子片也要检查；从一大片对齐内存偏移一个奇数切出开头，会把原本合格的长度一起送进拒绝列表。

### 编译分派而不在每个请求里选择系统

`AlignedReaderFactory` 只要求 `build(&self)` 返回某具体读取器。生产工厂在 `AlignedFileReaderFactory::build` 中用编译条件决定返回哪个类型：非 miri 的 Linux 构造 `LinuxAlignedFileReader`，非 miri 的 Windows 构造 `WindowsAlignedFileReader`，macOS 或 miri 则借 `FileStorageProvider` 调用相应的存储读取路径。调用方持有 `ReaderFactory` 泛型并取 `ReaderFactory::AlignedReaderType`，不靠运行时字符串判断每次 `read` 的主机。测试可以在自定义工厂处另给一个实现，未把生产工厂的选择硬塞进算法。关联类型使构造 `DiskSectorGraph` 时的对齐区也能使用 `AlignedReaderType::Alignment::VALUE`；同一平台制造并使用的请求，其标记约束能传到扇区缓冲分配处。

### Windows 将超过一百二十八个请求切开

`WindowsAlignedFileReader` 持有一个 `IOContext`；创建时打开文件句柄，再以该文件句柄建完成端口。`read` 取 `n_requests`，用 `div_ceil(MAX_IO_CONCURRENCY)` 得到批数；这个常量为 128。每批先按 `batch_start + j` 处理对应请求，最后一批的 `batch_size` 用 `min` 取余数。手头只有同名的平台常量，不能把这个数套用到所有后端。

`read_file_to_slice` 先把一个 `OVERLAPPED` 清零，把文件偏移拆为低三十二位 `Offset` 和高三十二位 `OffsetHigh`；`ReadFile` 指向该请求的可写切片，字节长度由切片大小算出，并传入这个重叠结构。如果 `ReadFile` 返回零且错误为 `ERROR_IO_PENDING`，结果是尚待完成；其他原生错误向上返回，非零则说明提交时已报同步完成。外围 Windows 循环不按这个返回值决定计数，而是为整批准备重叠结构，然后调用 `GetQueuedCompletionStatus` 等待完成通知。包装从不把切片强制清零，因此原本就全零的合法数据不能当作没读完的证物。

### 完成任务的数量同传入请求绑定

Windows 每批同时挂起 `batch_size` 条读取，随后累计 `n_complete`。若 `get_queued_completion_status` 返回 `Ok(true)`，只加一次并继续；`Ok(false)` 对应端口超时，外围休眠 `ASYNC_IO_COMPLETION_CHECK_INTERVAL`，这个常量为五微秒。实际调用所传的等待常量是 `IO_COMPLETION_TIMEOUT = u32::MAX`；把它当作有界超时定时器会误读代码。底层 `GetQueuedCompletionStatus` 的错误映射为 `WAIT_TIMEOUT` 归未拿到事件、其余归错误。包装返回的 `n_read` 与 `lp_overlapped` 没有在本循环进行请求标识匹配或长度带非零值的校验。重映射完成后，`n_complete` 达到本批大小才开始下一批，最后返回成功。

这里“收完一批再下一批”不表示一个批中必须保持实际完成顺序；完成端口会给已完成请求，哪个先来不由输入顺序决定。另有一个需要单独理解的共享问题：文件包装的注释明确提示，若多个线程在同一完成端口提交与轮询，收到的完成可能属于别的线程，普通的计数或原样缓冲不能独自保证归属。建议用持有读取器和缓冲的独占搜索流程，不把“线程安全包装可被跨线程调用”与“同一端口上多线程交错的读取天然被隔离”画等号。

### Linux 按批排队，再统一进入完成收集

`LinuxAlignedFileReader` 构造时以 `OpenOptions` 打开可读文件，并带 `libc::O_DIRECT`。它创建容量为 `MAX_IO_CONCURRENCY` 的 `IoUring`，把唯一文件描述符注册作编号零，读命令 `Read::new(Fixed(0), …)` 的缓冲地址和长度来自 `AlignedRead`，再设请求的文件偏移及编号。`IOContext` 留住文件与环，即使读方法内不再直接取文件描述符，它也需随对象树存活，不能仅保存一个无主句柄。注册文件和固定缓冲编号是队列资源与读位置的区别，不能把 `Fixed(0)` 当作文件绝对偏移零。

`read` 同样按一百二十八条一批准入，每批逐项 `push` 到提交队列，再调用 `submit_and_wait(batch_size)`，遍历 `ring.completion()` 的项：有负的完成值则以其原生错误映射到项目错误，非负后循环继续。文件末尾布局、共享缓存已经读回来的内容，以及读取重复目标，不会在这一层被自动消去。源码还留下一个关于多条连续批次等待计数的重要测试注释：`submit_and_wait` 可能等待累计完成量，曾有测试发现多批时最后一批没有全部读完；该路径用连续百批请求演示回归风险，不能把其当时注释里的缺陷叙述成当前实现承诺的未完成返回，看到多点批量实现时仍需检查完成计数与收集。

### miri 和 macOS 的存储读取器不是直写设备路径

`StorageProviderAlignedFileReader::new` 通过 `get_length` 与 `open_reader`，把整个文件读进 `Vec<u8>`。它的 `Alignment` 为 `A1`，所以操作系统页缓存、设备扇区要求和这里的字节复制不构成一套兼容保障。`read` 逐项从 `self.data[offset as usize..offset as usize + len]` 复制到入参可写区，输入的顺序对应输出顺序。有“同一接口”不等于全平台性能或对齐约束相同：在内存后备路径，可能只是人为要求，但调用方仍需分配满足该标记的窗口；默认 native 工厂对 macOS 选的是 `A1`，因此单凭类型 `A512` 没有证明这台机器具有相同直读语义。

### 对齐与设备能力并不是同一个证明

接口说明指出，直接 I/O 读取器把 `Alignment` 设成设备扇区大小，缓冲读取路径使用 `A1`。当前两个原生实现把关联类型声明为 `A512`。这在注释说明的常见块设备下解释得通，但不能据此声称所有逻辑设备都有一个固定五百一十二的映射；`AlignedRead::new` 能检查的只是给定的数值是否为标记值的倍数。更细的打开选项属于后端，macOS/miri 走的是将数据一致读进内存的路径。对于调用方，接口的关键承诺是“接受这张对齐请求表并返回完成或错误”；各阶段上有不同的检查点，不能把构造成功、系统接受提交、全部读写完成当成同一个事件。

## 一次操作里数据怎么变

先把一块满足对齐条件的分配交给构造器，创建三个目标槽。这一步还只有空或复用中的字节；新建的多字节请求拥有可写切片，不拥有内嵌的数组。`AlignedRead::new(offset, slice)` 读取地址的三个数值完成校验，然后打包地址与前缀长度。平台句柄构造时哪一条失败，可能在此之前就已阻断；例如路径打开或创建完成端口失败，根本还不会进入 `read`。构造读取器本身不代表文件已经在设备上读为最新，调用者未提交的请求不自动执行。

以三百条请求为例，Windows 先把前 128 条分别交给重叠操作，再在端口循环收满 128 个通知；它才启动 128 条下一批，最后 44 条再单独作为一批，在下一轮收集完后返回。Linux 同数目的请求也是按相同上限划分批次，但驱动方式是对环推入提交并等待、再翻完成队列。一个批内尚未完成的请求仍占用其对应目标窗口；已成功的下一条不能让你重排、提前释放另一条正在写的缓冲。全部完成后才能把整张表里的缓冲用于搜索，或者至少逐个消费已经确认完成的项。完成返回到执行解析时，向量和邻居才会被提取成节点内容；本层读取一个扇区，不等于已经完成图搜索的一次操作。

若某条完成后端错误，应当放弃依赖未验证结果的整次材料解析并重新准备读取。不能把其余尚未收齐的槽当作已经装载，也不能只凭返回 `Err` 就断定零字节被写入；批量调用中前几项可能已执行。锁和借用约束会阻止把此请求在它自己的 `read` 方法中移出，而原生异步寄存器还会在更低的层级借用地址，因此不适当的 transmute、裸指针重挂或尖灭后的后台读取仍不属于接口支持行为。`offset()` 与 `aligned_buf_mut()` 分享的借用生命周期保障同一时刻的合法访问；不能把返回的字节切片留成另一个更长寿的独立结果后改写请求。

## 关键取舍

让请求自己携带对齐见证把一部分调用错误前移，也使 `Alignment` 能在分配位置被使用。代价是多了一层类型参数、只能为对接的后端设置一致的标记；不能把任意 `Vec<u8>` 包装成 `AlignedRead<u8, A512>`，因为构造时的检查会拒绝。对运行时指定未知对齐尺寸的使用者来说，当前提供的类型见证与自定义后端可扩展，但文档没有承诺为每个数提供免注册并行注册表。

批量并发换到更细的控制会引入批内收集、超时和完成归属问题。每项都用不小的目标窗口且必须等待它；当请求数量极大时，批数随总长度增加，而不是硬件无限加压。Windows 端前置提交时可能立即完成，外围仍按完成计数；Linux 端逐批保证提交与收集位置，错误检查看完成结果；存储读取器不连原生异步队列，只复制内存。各有边界，但这三路都无需算法调用方重写读窗口或他们的节点切片公式。

## 边界与常见误解

- **“全平台都用原生异步”不准确。** 源码的生产分派是 Linux io_uring、Windows 重叠 I/O 加完成端口、macOS/miri 通过现有存储读取器复制内存。仅凭接口命名不应把手动拷贝后备说成直读。
- **对齐检查不内部修补。** `AlignedRead::new` 失败给 `DiskIOAlignmentError`，没有修正指针或拷贝成中间缓冲再提交的实现。后半路径也更接近整个文件读入内存，不要把对齐和设备直读选项自动带上。
- **预留内存不等于加重叠操作。** 在 Windows 的 `read` 里可见预分配 `MAX_IO_CONCURRENCY` 个重叠结构，提交主要由 `ReadFile` 决定；端口只取完成通知，似乎“从完成端口直接发起一次读”并非此实现。
- **大批量不是全量同时进入内核。** `MAX_IO_CONCURRENCY` 是各处批次上限，外部扇区图的 `max_n_batch_sector_read` 是另一次容量检查；Linux 与 Windows 都分批收齐才继续下一批。若是并发执行，外围库层调度可能使两个慢请求的等待重叠；但并非每次读都会触发真实设备操作，实际延迟还受文件、目标窗口和系统状态影响。
- **原生包装并非自动隔离多线程。** 平台注释指出了共享句柄的说明次序和端口完成归属；`Send + Sync` 只说明能力而不是每批读取另有完整的所有权分离。
- **直读后端也不执行 SQL 式版本校验。** 上层处理图和查询状态；本层完成条件不保证提交后另一并发写者没变文件，也不将零字节变化推断为有效节点。
- **清单的 `file_io.rs` 和 `ssd_io_context` 一侧只是机制补充。** 它们辅助读硬件限制；本页 `source` 取各层接口与真实实现，不把文档的“多平台原生实现”写成不存在的更多操作系统分支。

## 源码落点

| 源码位置 | 符号 | 作用 |
|---|---|---|
| `diskann-disk/src/search/provider/aligned_file_reader/traits/aligned_file_reader.rs` | `AlignedFileReader`、`read`、`Alignment` | 定义请求批的可调用接口和关联对齐标记 |
| `diskann-disk/src/search/provider/aligned_file_reader/aligned_read.rs` | `AlignedRead::new`、`assert_is_aligned` | 三项数值验证、地址与目标窗口 |
| `diskann-disk/src/search/provider/aligned_file_reader/factory/file.rs` | `AlignedFileReaderFactory`、`AlignedReaderType`、`build` | 编译期选择平台读取器 |
| `diskann-disk/src/search/provider/aligned_file_reader/reader/windows.rs` | `WindowsAlignedFileReader::read`、`MAX_IO_CONCURRENCY` | 重叠读、完成端口和分批收齐 |
| `diskann-disk/src/search/provider/aligned_file_reader/reader/linux.rs` | `LinuxAlignedFileReader::read`、`submit_aligned_read` | 注册文件、提交读命令、处理完成 |
| `diskann-disk/src/search/provider/aligned_file_reader/reader/storage_provider.rs` | `StorageProviderAlignedFileReader::new`、`read` | macOS/miri 的内存后备读 |

## 参考

- [DiskANN](https://github.com/microsoft/DiskANN)：这些契约与原生后端以当前 Rust 仓库的实现为准。
- [微软：同步与异步 I/O](https://learn.microsoft.com/windows/win32/fileio/synchronous-and-asynchronous-i-o)：重叠结构保存偏移，内核完成后给出完成信息。
- [微软：`ReadFile`](https://learn.microsoft.com/windows/win32/api/fileapi/nf-fileapi-readfile) 与 [`GetQueuedCompletionStatus`](https://learn.microsoft.com/windows/win32/api/ioapiset/nf-ioapiset-getqueuedcompletionstatus)：错误码与端口完成是两种观察角。
- [Linux `io_uring` 手册](https://man7.org/linux/man-pages/man7/io_uring.7.html)：队列与提交、完成语义的底层背景。

## 与主核 / AI 的关系

主核的异步页读可以借见这里明确接口、对齐、较慢设备提交、完成归属的分层。检查对象最好从方法名走向具体完成证据，而不只写一句“并发更快”：提交一个 128 条的 Windows 批次后，程序必须在目标缓冲与句柄仍有效时收到足够完成项，才允许拿它们算距离或返回结果。AI 服务把同一套策略在本地开发机与大内存资产文件之间切换时，应该把后端和可接受的资源代价记录下来；测试环境的 `A1` 内存后备通过，并不能说明生产直读时任意切片可通过。存储读取器的代码简单地按请求顺序复制，仍可在这种分层下保持算法调用不变，只是不再把这个读描述称作一次真实的磁盘异步访问。

