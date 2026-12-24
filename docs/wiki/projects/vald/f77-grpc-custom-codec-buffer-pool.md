---
project: vald
feature: grpc-custom-codec-buffer-pool
title: "自定义 CodecV2 与缓冲池：按消息类型分流编码，按部署容量建借用内存档位"
page_type: feature
schema_version: 2
refs:
  - path: internal/net/grpc/codec.go
    symbols: [Codec, Name, vtprotoMessage, Marshal, Unmarshal, codecOnce, maxTieredBufferPoolSize, InitCodec]
  - path: internal/net/grpc/codec_test.go
    symbols: [TestCodec_Marshal, TestCodec_Unmarshal, TestCodec_nilBuffer, TestCodec_bufferPoolMemoryStability, TestCodec_concurrent]
  - path: internal/servers/server/server.go
    symbols: [New]
---

# 自定义 CodecV2 与缓冲池

## 先讲个场景

一次向量查询或批量插入穿越 RPC 时，业务结构先要成为线上可传输的字节，接收端再把它变成结构。普通系统直接调用 SDK 的代码器即可；高并发时，编码器、临时字节及释放时机也会进入优化范围。vald 的 `internal/net/grpc` 注册了一个同名目标格式的 `CodecV2`，其中做两件事：按消息能否使用快速编码方法选择实现，按配置决定借来的内存是否能够回以归档存储。

这并不意味着同一批消息改用另一种服务协议或强制做压缩，也不是按大小自动换编码器。读取这段源码需要跟踪三件事：字节代表什么、哪条消息类型走哪条路、返回的 `mem.BufferSlice` 从哪里来以及何时交给池。目录中有基准和压力测试的名字，但本页的主结论以实现以及已在源码中存在的断言为准，这些内容不等于本机已实际跑过基准。

## 一句话职责

`Codec` 实现 gRPC `CodecV2` 的 Marshal、Unmarshal、Name 接口，对 VT 消息和一般 proto 消息分别路由，并可选使用借用缓冲；`InitCodec(size)` 用一次初始化决定一个上限受约束的阶梯缓冲池，并将自定义编码器以 `proto` 名字注册。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f77-arch" data-kind="arch-layers" data-title="对象类型、三路 Codec 分支和 gRPC 的编解码边界"></figure>

`Name` 常量是 `proto`，`Codec.Name()` 同样返回它。名字选择当前注册表中对应的编码器，而具体分支判断所给的 Go 对象类型。`vtprotoMessage` 要求 `SizeVT() int`、`MarshalToSizedBufferVT([]byte) (int, error)` 和 `UnmarshalVT([]byte) error`；不满足这些方法的对象即便也是某种 proto 结构，也只是走一般分支或不匹配的那些路径。这个包对消息类型的语义没有规定成一个新的 protobuf 子类，接口是形状契约。

`Marshal` 返回 `mem.BufferSlice`，`Unmarshal` 接收 `mem.BufferSlice` 并写入传入对象。它们是 gRPC 内存接口；不要与普通的 `[]byte` 函数混淆。零大小 VT 类在 Marshal 有提前返回空切片的路径，这类快路与一般的顺序编码无关。调用者一般通过 gRPC 的往返交给你可读的 protobuf 消息；直接调用 Codec 的单元测试需要自己管理 BufferSlice 的释放关系。源码中测试 `TestCodec_Marshal` 把实际内容 Materialize 出来比较结果，也使用真实消息与普通 []int 演示成功、空值和失败两类，不是靠调函数一定返回 nil 或一定返回值判断。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="vald-f77-layout" data-kind="struct-layout" data-title="Codec 的 buffer、fallback，与 BufferSlice 所承载的编码结果各有不同角色"></figure>

实际的 `Codec` 只有 `buffer mem.BufferPool` 与 `fallback encoding.CodecV2` 字段。`InitCodec` 创建的对象使用构造的池，并将该名字原先的 gRPC CodecV2 取为 fallback。零值不是无效对象：如果 buffer 为 nil，支持的消息走普通分配路径；gRPC 中的 fallback 还需依构造或测试环境设定，不能单独拿一个空 Codec 解释所有环境错误。源文件中的 `TestCodec_nilBuffer` 专门配置 nil buffer 与既有 proto 注册器进行若干边界尺寸的编码解码；这能说明未启用池时仍有支持的类型路径，不证明所有运行时都已安装这个回退。

真正被传递的内存关系分两种。`mem.SliceBuffer` 表达普通字节切片的 buffer，通常在无池代码生成、失败或空消息情形出现。借用池时 `mem.NewBuffer(buf,c.buffer)` 把它包装成池能追踪的对象。`buf` 来自池 `Get(allocSize)`，是初始化档位所选的“分配腔”，而实际使用长度可能小于其底层容量。编码成功后截到 n；写入失败则在返回前归还。接收端的 `MaterializeToBuffer` 是从输入关系链获得池总块的中间步骤，之后才让协议引擎读，再由一个 `defer` 释放。消息反序列化后，你通常持有的字段并没有穿上这个 BufferSlice 包装。

`encoding.RegisterCodecV2` 挂在外部 gRPC 注册表上。此文件没有为每条消息再创建一套业务端的缓冲池。这里的 TieredBufferPool 由初始化大小决定档位，与 f76 的连接池和上一页的 pool 不是同一个运行资源：前者供字节的取得了又归还，后者呈现实客户端连接；一个可以独立于另一个有各自生命周期。

### 两种 Message 接口的边界

第一个类型分支先识别 VT 特定方法，其次识别 proto.Message。前者不需要满足更宽的外部 proto 接口才命中，代码对于其编码、解码统一使用 VT 接口；后者在多数 protobuf 消息里能看到，但也不是所有任意业务 Go 值都有。没有匹配到、交给 fallback 说明当前注册对象应当能够处理它，而不是本自定义分支可自行塑造编码格式。Type switch 是运行时根据动态类型做的，不是配置项。

### 同步之外的资源由谁管理

一条消息可能跨过多个调用层，由网络使用、解码或回传；这些名字应指向调用通路，而不是把每个包的缓冲池预设成一个固定大小的内存块。Codec 只知道如何请求内存、包装或使用 mem.Buffer，它不负责判断一个其它层的 Slice 是否仍被读取。被封装的对象引用着到池的释放责任，复制整个对象结构不等于复制其中所有底层缓冲。若调用者只需要复制出独立字节，应走 Mem 的公开显式操作并遵循其生命周期，不要抱有“函数返回后原借用自动安全”的假设。

### 接口和池分别测试

直接调用 `InitCodec` 不是合适的补充方式：一个 `Codec` 可以在测试里配置 `buffer`，有或没有 `fallback` 都不改变已具备的 VT 或 proto 快路径；遇到无法识别的对象才需要它。文件中的 `TestCodec_concurrent` 对同一池的多个调用并行检查实际编码与解码结果，说明该实现必须让借用内存实例相互隔离；单靠一个 Codec 值共享 pool，不能让不同线程读到彼此的未完成缓冲。池负责回收或复制为安全可用的块，并不是整个消息对象也由池共享。这个边界也解释了为何测试里有完整释放循环，不能仅看一次调用没有 panic 就判定没有资源持久残留。

### 一般 proto 的编码、VT 的尺寸

一般 proto 的 Marshal 仍用 SDK 自己的 `proto.Marshal` 形成普通的 `[]byte`，再包成 `mem.SliceBuffer`，不会因 pool 非空就进入池化的 VT 路径；到 Unmarshal 一侧，一般 proto 在 pool 存在时却会使用池化的输入缓冲。可对照类型与方向理解差异。VT 分支则以接口提供的 `SizeVT` 决定本次上层预留多少，再按写回 n 取得有效结果。若尺寸返回为暗示没有内容，会提前返回；若超过它后被写溢出，这段 Codec 没有另做校验，因此第三方 VT 实现本身严守大小契约也是正确性的前提。

### 另一个入口与真实效果

外部注册表的 proto 实现尤其是 fallback 在初始化之前先保存，之后本包再注册自定义 Codec。`Once` 的作用不是保护任意时间再次用新大小重建池，也不是给 rpc 调用订阅更新。服务初始化路径给 `grpc.InitCodec` 传入该服务的最大消息配置，若进程混合不同配置，谁先触发初始化不是由这一文件中的延迟调用自动按请求归属。这样的设计便于注册一次共用一个进程内的有限档位体系，但要求服务组合时记住作用范围。不同进程当然可以有不同的注册实例。

## 怎么实现的

### 初始化：可配置的只有池的档位预算

<figure class="wiki-viz" data-viz="vald-f77-pool-flow" data-kind="flow-chart" data-title="InitCodec 的档位选择：默认档、取严格小于 size 的默认档，或倍增最大档直到预算"></figure>

`InitCodec` 由 `codecOnce.Do` 保护，多次调用不会重新注册修改配置。它接受 int 参数，先与 `maxTieredBufferPoolSize` 比较，最大取 256 MiB。如果值小于或等于零，分档选择直接返回默认数组；若大于零，先找默认档中首个大于 size 的档，有则取它之前的项。若第一个默认档就过预算，则用默认首档和 size 中更小者，因此所选的单个档并不必然超过输入值。若 size 比全部默认档大，则从最大档开始左移倍增，到达到或超过 size 时用 min 夹到 size，向数组追加直到此值。

默认档的起点为 2 KiB，后面有四、八、十二、十六、二十四、三十二、六十四、一百二十八、二百五十六、五百一十二 KiB 和一 MiB。配置中的 256 MiB 是初始化的最大预算，不等于基础默认档列表里预列了全部尺寸，也并非每一条缓冲只能用到这个值。若实际请求更大，`mem` 池的分配适配和本文件在编码时的 `max(size,2048)` 需要按两者职责读：选档输入、请求容量和实际消息字节数不是同一件事。代码把该数组交给 `mem.NewTieredBufferPool`，再注册 `Codec`，日志中记录规范化后的 size。

服务启动的 [server.New 调用点](https://github.com/vdaas/vald/blob/master/internal/servers/server/server.go) 可以查到 `grpc.InitCodec(srv.grpc.maxMsgSize)`。结合其 `Once` 含义，一次进程中哪一个 Server 初始化先运行，会决定正在注册的那个池的容量配置，而不是每个 RPC 客户端按自己的最大消息值重造注册。这里仅定位初始化时机；消息大小上限有没有在传输层被校验，这一点不能由本调用代替确认，还应看相应 gRPC 服务选项和 gRPC SDK。

### 编码：先决定类型，再问要不要借内存

<figure class="wiki-viz" data-viz="vald-f77-compare-paths" data-kind="matrix-grid" data-title="按消息接口和 pool 有无逐分支对照：压缩的是分配次数，不是把消息格式换个编码器"></figure>

VT 情况下，代码先调用 `SizeVT()`。返回零则直接给空 BufferSlice，无 `Get` 和 `Put`。非零并返回成功时，若无 pool，则 `make([]byte,size)` 后调用 `MarshalToSizedBufferVT(buf[:size])`，再用实际 n 截取作为 SliceBuffer 返回；如果写失败则直接给 err。若有 pool，先 `c.buffer.Get(max(size,2048))`，这个下限是为了让池化条件成立——源码注释提示借用块容量应大于 1024；申请结果可能与要求容量相同或更大。然后在该内存的前 size 区域写入，再以 n 截取、用 `mem.NewBuffer` 包装。此处传递错误时不发送不可靠的写入内容；出错还做了 `c.buffer.Put(buf)`。

一般 proto.Message 不用 VT 方法。无池或没有适用 VT、但已命中一般接口时，调用 `proto.Marshal(m)` 得到普通字节数组，`mem.SliceBuffer` 包起来即可，不强制进入池。一般 proto 在 Marshal 中也不会因消息大小为零就提前作 VT 分支判断，而是调用外部 `proto.Marshal` 后再包装。默认的其它类型则转发到 `c.fallback.Marshal(obj)`。测试中普通数组输出原编码器的类型错误，配对一般 proto 则成功，这种类型区分的观察点在调试“为什么是 fallback 报错”时很有用。不要仅因 fallback 选项名相近，就写成它会自动用一种完全不同的序列化方式表示任意对象。

该文件对一般 proto 在 Marshal 中直接调用 `proto.Marshal` 再包成 `mem.SliceBuffer`；不因为 buffer 非空就给此路径强制池化。VT 是另一个接口集合，不能只看 RFC 或消息名中的 proto 后缀。`SizeVT` 的返回值要足够装实际编码数据；这个适配层不重新量它的字段正确性，若第三方手写实现契约不对，缓冲区问题会归因到该消息或编码器，不应误称此 Codec 做了自动的泛型检查。

### 解码：从输入 BufferSlice 变为目标消息

`Unmarshal(data,obj)` 先判断目标对象，不是先去查询编码格式名。VT 在没有池时用 `data.Materialize()` 取得连续字节后交给 `m.UnmarshalVT`。有池则 `data.MaterializeToBuffer(c.buffer)`，返回的 buf 为本次借来的缓冲；`defer buf.Free()` 在解码函数退出时请求归还，实际读取的窗是 `buf.ReadOnlyData()`。这个只读视图表达该次解析不应对借用内容直接修改，不意味目标消息的所有字段与借用内存无任何实现关联。它是否还会复制、保存或自行获取独立备份，要看另一层反序列化生成的代码，不宜按 Codec 直接断言。

一般 proto.Message 同样对有无 pool 分路，最后分别调 `proto.Unmarshal(buf,m)` 或 `proto.Unmarshal(buf.ReadOnlyData(),m)`。它从 BufferSlice 中取得可读内存，不是只在现成的 []byte 上解一次。未匹配前两类时交 `fallback.Unmarshal(data,obj)`，因此 fallback 的错误表现可能和本包独特的 BufferSlice 适配层不同。匹配成功但数据内容非法，错误仍由外部 protobuf 或 VT 反序列化方法发出，这一层不自称做业务消息安全性或维度检查。

对实际使用池的路径，预算是从开始 `MaterializeToBuffer` 到 Unmarshal 返回，而调用者如何持有新的 Message 又是后续一环。无论结果返回成功还是错误，已进入那个作用域的 defer 都会调用 Free；不是只有成功的消息才应释放。不是 `buf.Free()` 就回所有上游 BufferSlice 原件，它只针对本次计过账获得的那个缓冲关系。`TestCodec_bufferPoolMemoryStability` 以带缓冲对象实际收发和解开、随后按接口 Free，用循环观察内存是否因借用而不释放。另一些检查直接取得字节先比较再释放。

### 生命周期与测试所揭示的观察范围

<figure class="wiki-viz" data-viz="vald-f77-slice-lifetime" data-kind="timeline-gantt" data-title="有池编码的借用时间轴：Get 到构造 BufferSlice，交给网络消费者再回池"></figure>

一些看起来只与分配器有关的事也约束了代码分支。Pool 的 `Get` 返回的是持有的池块，类似 `mem.NewBuffer` 会把它与一个 finalizer 关联以便未归还时的跟踪。本层把内存的引用传向 gRPC，编码返回函数并不一定意味着不再使用，也不自行调用 Free。借用的用户若忽略归还处理，内存压力可能随着仍活对象的引用留存，而不是每次产生一个立刻消失的临时切片。错误 class 与缓冲归还是两个方向的账：Marshal 写入失败时本层释放自己的那一个；发送失败时上游收到的 SliceBuffer 的释放由网络层按所有权交接完成，不应在本层猜它每次都已从网络借用过。

源码测试还有广义的边界例子。`TestCodec_nilBuffer` 通过不同大小读取并比较解码结果；`TestCodec_bufferPoolMemoryStability` 在多次 Marshal、Unmarshal、BufferSlice.Free 循环后观察堆分配增量，并设置了测试允许阈值；`TestCodec_concurrent` 采用多个并发调用及不同长度消息。它们是说明测试设计意图的证据，不是本页给库做的额外性能承诺。源码注释记录这些用例的目的，不能转换成本机测得吞吐提升、零泄漏，或者所有池大小下稳定时间都一样。RPC 层若禁用 pool 或未调用初始化，就不进入那一套额外缓冲策略，仍然可能有普通分配。

## 一次操作里数据怎么变

拿一条 VT 消息，序列化一个普通对象，进入 Marshal 后先 SizeVT 得到 size。无池时创建新的足以放下内容的字节数组，把编码数据写入并缩成 n，别把返回 SliceBuffer 一定当作借来的池块。有池时会向阶梯池申请 max(size,2048) 可用容量，写成功后更新为前 n 个有效字节，并包装一个记录为何时归还的 mem.Buffer。数据本身仍是该协议的消息字节，池的应用只是让结果来自可复用的可控存储。

接收端不要求执行者固定为遥控 Service 启动那一个 Codec 对象：同一注册下的客户端与服务端解析都在类型分派下。它已经拿到 BufferSlice，再按目标消息接口解；先确认有无池再决定是 Materialize 还是 MaterializeToBuffer。有池随后读缓冲，交给 VT 或 proto 方法，形成新的对象。若缓冲仍指向它，当前解码引擎怎样使用数据要由读到的方法决定；解码结束时 Free 表示该次读取不再借用输入的缓冲，而不表明输出的字段已经不再是那个池中的字节。对方如果持有输出结构中的值，应是在消息自身或下游确定的数据，不把原缓冲需要一直活着作为调用契约。

当对象是普通 proto、而不是 VT，Marshal 会用 proto.Marshal 形成普通字节，不论 c.buffer 有无。若对象连 proto.Message 都没有，原生编码的错误可能来自 fallback。例如 []int 没有该接口，并不因本包名为 proto 就成为有效消息。若数据本身不符合格式，则由 VT 或普通解析抛出，仍有两种不同的错误来源。池配置只可能在初始化时决定：一旦通过 Once 注册成功，之后以及重复调用试图换 size 不会替换该池。这里所说的注册范围也是对相应进程而言，客户端是否会即时遵照还依赖它接入和分配的编码器选择，不能从这段注释直接断言所有服务都以某种大小池化。

## 关键取舍

- **锁定目标编码格式，只替换生成、读取与临时内存适配。** 名字仍为 proto，可在不改变上层消息定义的前提下做接口级优化；驱使用自行生成的 VT 方法或一般 proto 编解码。这减少了重编协议的必要，不意味着自己实现为每种类型生成完整编解码，也不提供任何人造内容的检查。
- **借来的内存与消息编码分层。** 只在可借用时向池申请，空消息、无池或其他未命中路径有自己的处理。让分配与归还集中在 mem 接口上，避免每一处都写原生 make 和猜测释放。代价是借用生命周期与所有权要服从下游而不是仅在 Marshal 返回时结束。
- **一次性注册、大小需求从全局先到者确定。** Once 保护注册，池档由服务启动时实际传入的大小形成，复用以避免多次复写。因此入参和档位不隐含分之任意的自动伸缩；一个进程中混用不同消息预算的服务，也不能期待每个都获得独立初始档。

## 边界与常见误解

- **“名为 proto 就所有对象都进入 VT 专用实现”不成立。** 只有满足这三个方法的对象走 VT；一般 proto 走 proto.Marshal/Unmarshal；其他对象交原 CodecV2。测试中的普通切片也没有因为名字对上了而变成合法 proto。
- **“有 buffer 就 Marshal 一定 Go 池，Unmarshal 也自然有池”不成立。** 普通 proto 编码直接 proto.Marshal，未向本 Codec 的池请求；解码的一般 proto 有用池路径，取决于手里目标对象类型。无 pool 时 VT 与一般 proto 都另走 materialize。
- **“初始化预算只影响池大小，不改变支持的消息尺寸”中前半部分需限域。** 该预算是对新 TieredBufferPool 档位的选择，消息超出原来档位时可在池的适配下取用，或编码端明确提高请求大小。它不会在本层给 payload 截断，也没有把整条消息长度自动限制为预算；大小限制应从服务处置机制看。
- **“每一档都恰好按预设档位分配或复用”不成立。** VT 有池编码申请至少两 KiB；请求可能落在更大的档中。调用 Get 成功、实际 n 更小是正常，池复用奖励由池和内存接口决定，而非声明所有字节数量都能无损贴合。
- **“Marshal 对象被丢弃后，借来的内存就归还了”不成立。** 需要一方 Free 其 BufferSlice 或 buf；仅失去 Go 引用不能代替所有权归还协议。一般对象中的正常值也不保证带有 BufferSlice 的释放方法；要遵守的是具体编码、网络接口返回的借用。
- **“池初始化后可以按新配置重新建或对每条消息分别调”不成立。** InitCodec 用 Once，只执行第一次有效执行体；多个调用不会把已注册的对象换成按新 size 的另一个，也不为每条消息重造阶梯池。
- **“有 benchmark 或有并发循环的测试，就证明所有负载下都更快或没有内存泄漏”不成立。** 这里只列了源码及测试所陈述的检查，并未在本机执行基准来测量性能。实际收益与消息分布、池忙、释放时机、网络协议等有关。

## 源码落点

| 路径与符号 | 观察点 |
| --- | --- |
| `internal/net/grpc/codec.go` 的 `Codec`、`vtprotoMessage`、`Name` | 实例字段、类型接口与按名注册 |
| 同文件 `Marshal`、`Unmarshal` | 对池有无、VT、一般 proto 与其他类型分别处理 |
| 同文件 `InitCodec`、`codecOnce`、`maxTieredBufferPoolSize` | 池档预算、边界归一化、注册 |
| `internal/net/grpc/codec_test.go` 的 `TestCodec_Marshal`、`TestCodec_Unmarshal` | 空消息、实际编码字节及非法输入设计 |
| 同文件的 `TestCodec_nilBuffer`、`TestCodec_bufferPoolMemoryStability`、`TestCodec_concurrent` | 无池路径、循环归还与并发测试代码 |
| `internal/servers/server/server.go` 的 `New` | 服务用 maxMsgSize 调用初始化 |

## 参考

- [自定义 CodecV2 与阶梯池](https://github.com/vdaas/vald/blob/master/internal/net/grpc/codec.go)
- [Codec 测试与借用边界](https://github.com/vdaas/vald/blob/master/internal/net/grpc/codec_test.go)
- [服务端初始化调用点](https://github.com/vdaas/vald/blob/master/internal/servers/server/server.go)

## 与主核 / AI 的关系

向量服务传输的结果可能有大量小数、标识与结构嵌套，消息编解码开销可以和查索引本身一样影响有效吞吐。这个组件做的是把同一种 protobuf 格式经由不同的接口和可复用内存处理，不修改召回算法，也不决定哪条模型更准确。借用调用可以使临时分配减少，或按需从池取块；不能仅凭本实现推导每个负载都减少内存峰值或复制次数。对处理推理批次的系统，可以借用其分层方式：编码能力由消息选择，内存预算由部署选择；不能用测得的某个局部调用开销替代整次推理或存储流程的测量。