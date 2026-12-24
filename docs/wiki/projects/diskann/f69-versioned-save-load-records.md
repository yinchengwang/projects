---
project: diskann
feature: versioned-save-load-records
title: "版本化保存与加载：带版本号的记录树，兼容由类型自己的旧版分支决定"
page_type: feature
schema_version: 2
refs:
  - path: diskann-record/src/save/mod.rs
    symbols: [Save, Saveable, save_fields, save_to_disk, save]
  - path: diskann-record/src/load/mod.rs
    symbols: [Load, Loadable, load_fields, load_from_disk, load, Version]
  - path: diskann-record/src/value.rs
    symbols: [Versioned, Record, Value, Handle, is_reserved]
  - path: diskann-record/src/version.rs
    symbols: [Version, major, minor]
  - path: diskann-record/src/load/error.rs
    symbols: [Kind, is_recoverable, UnknownVersion, NumberOutOfRange]
---
## 先讲个场景

如果磁盘索引头只写一个魔法数，看到读取器认得的字节便直接解字段，升级时只能选择全部停读或悄悄换掉旧布局。DiskANN 的通用 `diskann-record` 换了一种边界：每个结构体实现自己的 `Save` 与 `Load`，导出有名字的字段树与自己的版本；大块二进制通过句柄引用。读取器先校验记录外形，再按版本分派到同一个类型的正式加载或旧版加载。不同的分支可以识别旧字段，也可能明确承认不能继续读取；读者从这个契约中能看出升级的责任落在哪里。记录里的版本匹配和“文件一定能读”是两件事。例如把一份向量库的配置与一组邻接表、标签一起持久化：配置有自身版本，二进制文件有句柄，读取索引时可以按需打开侧车，而遇到旧配置应当先知道它长什么样。于是保存层应负责把名字、类型和引用放清楚，类型的具体实现负责决定旧版本如何变成当前结构。


## 一句话职责

`diskann-record` 把结构化值转换成 JSON 清单里的版本化字段树，并把二进制内容放在单独的侧车条目中；`Save`、`Load` 为每个类型声明版本，通用容器和遍历逻辑由 crate 提供。

## 机制是什么

`Save` 返回 `Record`，`Record::into_value` 把版本包进 `Value::Object` 的 `Versioned`；`Saveable` 的泛型实现把任意 `Save` 接到 `save` 的逐层处理链。反方向先让通用 `Loadable for T where T: Load<'a>` 识别对象，再比较上下文对象版本和 `T::VERSION`，一致进 `Load::load`，不一致进 `Load::load_legacy`。`load_legacy` 可以识别若干旧版本后重排或重算字段，也可以拒绝；不是框架查一张自动迁移表替所有类型升级。

记录允许标量、数组、嵌套对象与句柄。`Object::field` 用缺失键得到 `MissingField`，读到错误种类得到 `TypeMismatch`，数值转换超界得到 `NumberOutOfRange`；错误加在上下文链，再退回给调用者。没有要求未来版本字段一律被忽略，也没有“只要版本相差一就照常读”的默认允许规则。`Version` 只有两个无符号整数并比较相等，连大小排序都不在通用层自动赋予含义，更不能由版本差推算出迁移顺序。用户若选多个整数表示兼容性，也应在具体读取实现中说明何时采用哪一种。演进的责任主体是用户类型的 `load_legacy`：它能知道哪些字段后来新增、该给默认值还是必须从旧字段推导。


## 数据结构长什么样

`Value` 的字段可呈 `Null`、`Bool`、`Number`、`String`、`Array`、`Object` 或 `Handle`。`Record` 是 `HashMap<Cow<str>, Value>` 的命名成员，键顺序不保证；`Versioned` 另存 `Version`，序列化成对象上的保留字段 `$version`。`Handle` 只存清单目录内相对文件名，序列化是 `{"$handle": "<name>"}`。两种单键对象分别承担版本与外部文件引用，Handle 没有把文件字节塞进 JSON。键所带的是小写英文字段的逻辑标识，其含义由对应的 `Save`/`Load` 代码约定；不是运行时任意可改的数据库列。读取字典时还保留对象成员的值，以便通用层识别数组、可选值和句柄，而不是只得到扁平字符串。

**借用与拥有有各自的用途。** `Value` 可以借用已存在的字符串或嵌套记录，`into_owned` 将其递归复制为可离开来源数据的结果；侧车句柄本身就拥有文件名，不复制整份二进制数据。内存后端可为测试和工具承接这些树，磁盘后端在界面上是另一套持久化实现。两边共用的不是某种隐式类型标签，而是字段树、版本及句柄语义。根数据的笨重组团不妨放在侧车，保持需要反复查的元数据和字段含义在清单中易定位。

`is_reserved` 将任何以 `$` 开头的键判为框架元数据；`Record::insert` 在插入前返回错误。对读取的 JSON，`Value` 的访客还要求 map 要么有 `$version` 得到 `Object`，要么仅有 `$handle` 得到 `Handle`，没有版本且无句柄会被拒；句柄混有无关键或版本会被拒。这个版本号属于对象而不只是清单根，嵌套子结构各有自己的版本定义，不能把最外层字段当作兼容全部内部形状的开关。

**两个实际可见的小例子。** 二元组字段若有数组形式，保存端可能呈现两个元素的 `Value::Array`；整体结构则是 `Record` 的命名成员生成的带版本对象。二进制向量文件不会自动变成数组中的一堆数值，它由具体的 `Save` 实现调用写入器，把返回的句柄存进相应字段。后续的读取者也通常先取句柄，再决定分块读出多少字节；展示用的对象示意如此，而非主张句柄大小等同于文件内容的字节数。

`Version` 的值写入与加载两侧宣言共同构成契约。`LoadContext` 给根 `Value` 并打开侧车，保存侧则给分配侧车与提交入口；面向用户的借用 `Context` 只是包装，对象读取时的 `Reader` 加缓冲，能返回独立字节流与相对定位。字段树可先从堆构建，不保证读取每个句柄的文件；但是否读、读多少与保留多久由具体 `Load` 控制。


## 怎么实现的

### 1. 从保存字段到生成版本化对象

`save_fields!` 对列出的结构体字段逐个调 `Saveable::save`，失败补上“while serializing field”的上下文前缀，成功放进 `Record::from_iter`。`Record`用 `HashMap`，所以诊断与兼容处理不能依赖字段排列顺序。序列化成功需要写入器的角色与版本声明一致；读回来仍由目标字段类型决定如何解读，`save_fields!` 不替类型检查数值范围。数组按元素递归，标量到各自形式的 `Value`；`None` 与 `Null` 同形，恢复为 `Option` 时 `is_null` 判断缺值。`Save for T` 的 blanket 自动将记录包入自身 `VERSION`，防漏掉外层版本。

### 2. 通用加载不把字段类型静默改掉

`load_fields!` 逐字段调用 `Object::field` 或 `Object::child`，因此会传播原始类型错误。若要继续用通用读取器探索另一个形状，调用处应根据可恢复标记控制分支，而不是笼统捕获一切错误，尤其不能把 `MissingFile` 当成换一种对象版本便能忽略的问题。当前数值转换在发生冻结或精度损失时也会报告越界，符合“严格拒绝”；若要保留原始数值应另有合适的表示。`load` 先取根，`T::load(Context::new(context, value))` 做第一层。数值对目标类型 `try_into`，并非四舍五入；`NonZeroU32` 等先从内层数值读再否定零值，结果是 `NumberOutOfRange`。`single_key` 检查枚举是否恰有一个非保留键，缺键或多键是类型失配，不能把未知变体随意塞成空记录。

### 3. 版本分支不等于旧版字段全兼容

源码有效行为是 `version == T::VERSION` 调 `load`，其余走 `load_legacy`。因此移走某字段就应同时处理旧对象可能仍提供它；反过来旧布局被读到，正式加载分支通常不运行，不要把默认值补在正确分支却等待旧版数据自动获益。若某版本升级涉及喂给转换器的结构体，还要在该实现中核对范围、类型、长度，旧数据只是曾经由你的软件写出不代表它已符合新约束。

### 4. 层级出错保留、可恢复只用于探测

`load::Error` 内包上下文链并标记错误种类与严重性。源码对 `VersionMismatch`、`MissingField`、`TypeMismatch` 标记可恢复，因为另一套解析器可能恰好需要这种形状；对 `UnknownVersion`、`UnknownVariant`、`NumberOutOfRange`、`MissingFile` 标记不可恢复。这些是禁用某些回退的资格判断，而不是承诺第一个分支产生的旧对象已经被接受。`is_recoverable` 是探测式加载的准入条件，而不是建议对文件缺失或校验失败无限重试。`MissingField` 与 `TypeMismatch` 属于可分类的读形状错误；结构错误还可能是数值越界或无已知升级。能重试另一加载器不代表重写后的对象一定等价；尤其各分支若共享解析行为，要明确何时用新规则的试探、何时停止。该策略不替代向量或索引完整性的专门检验。

### 5. 保存路径要让大内容分开

`Context::write(Some("vectors"))` 分配缓冲写入器，最后 `finish` 刷新并把 `Handle` 嵌入字段；同一个名字被重复用于多个侧车时会根据当前计数前缀得到不同文件名，不是覆盖旧侧车。没有 `finish` 的 writer 不能仅因 `Drop` 就当作成功写完。真正清单还须上下文最后完成提交；`save_to_disk` 组合了这两阶段。内存后端可走同一套逻辑，但输出和持久性由该后端提供，不能默认写内存就是已经落盘。

### 6. 版本化结构不等于直接打包 Rust 对象

字段用名字而非结构体在内存的地址偏移匹配，嵌套对象单独有版本。实现一个配置以后加维度，可以在旧版Loader里为不存在的字段赋值；读取器无法用内存镜像法得到这一点。若曾存业务语义变化，如距离规约单位改名，改名与换版本可由实现识别，但框架不计算语义迁移；用户须决定拒绝、推断或改组成新值。句柄自身也只指向二进制字节，载荷有没有版本和解释方式要由读写它的代码管理。

### 7. 磁盘清单之外还有可验证的限制

磁盘保存把环境限制在 64 位，`usize` 与 `isize` 的规范宽度是 64 位；加载仍对窄类型做范围校核。非有限浮点用约定的特殊标记，字符串正好等于标记也存在解释歧义；引用 `value.rs` 的测试与注释，不要假定所有普通文本经过 JSON 往返没有类型切换。序列化字典中的浮点哨兵以及别处额外标志，最终由相应读取逻辑确定。

### 8. 先读元数据，不把按需说成不用整树

`DiskLoadContext::new` 通过 JSON 反序列化获得根清单，记忆已注册文件名集合。清单之外的大块字节只在 `Object::read` 返回的 `Reader` 被实际使用时才打开或读取，因此不强制一并加载全量向量。它不意味着清单被整棵惰性解析：目前源码的类型是摘得出的静态树，文件尚未打开是大块负载的延迟，不是字段嗅探的保证。

**进入兼容逻辑前先认清对象。** 如果根 JSON 是一个未用具名句柄包装的对象，或多了不允许与句柄同现的字段，那么甚至不会到达 `T::load_legacy`。到类型层后才是版本号决定常规与兼容分支；到字段层才判断取到的数字能否放进目标整数。自读、自写最能解释端到端，但遇到别人的清单时需要同时检查这三层，不能都用“版本旧了”解释。

## 一次操作里数据怎么变

保存一个含两份二进制负载的版本化记录：先构造上下文，类型填写普通字段，每个侧车由独立 writer 接受字节，`finish` 后产生句柄，最终 `Save` 交出带版本的字段树。提交清单时，已创建文件仍然保留，临时清单写入最终值并换成正式路径。若中间检查到某个侧车一直未 finished，可以拒绝提交；`Drop` 尽力清理分配过的文件与临时清单，失败清理不保证所有操作系统上一定能删掉。

再打开一份旧版本清单：根对象进入版本判断，旧版方法自己提取字段、重构新值。若后续某个普通字段需要打开侧车，读者再从 `Handle` 的文件名打开独立 Reader；它读到缓冲区或文件字节，并且只有这项读取的工作触发。侧车缺失、句柄不在清单登记集合里或路径不能限定为普通相对文件名时，打开一步就可以失败，而已读到的元数据不会自动变作一份完整新对象。解释旧码的大小与数量是具体加载实现的工作，通用容器并不负责全部内容校验。

如果中途侧车已经写完但最终记录创建或提交失败，磁盘后端会在上下文析构时尽力去掉它拥有的文件；上下文一旦提交，清理由成功的执行路径跳过。因此“文件在目录中”与“记录已提交”不是同义词；一个完整读取最好验证清单以及引用，而不是只看见残留文件便确定某次运行成功。写回旧数据也应是调用者显式重新保存，读取不能靠就地改清单顺带完成升级。

例如一次读取先得到已打开成功的普通数值字段，再读一个登记过的向量句柄并只取需要的部分。此时清单对象的字段值可能已完全在内存，二进制块还只读了一小段；如果后面校验发现不匹配并报错，不会自动回滚已经读出的元数据副本，也不会覆盖磁盘原清单。相反，保存路径每次完成一个小写入器后的 `Handle` 才会出现在最后写出的记录中；对同一用户类型而言，写与读要承诺同样的字段含义。

## 关键取舍

框架用带名字的树换来可读性和兼容分支，而名为值与列表会扩大 JSON 体量；把大向量留在侧车则保住清单轻量化。集中管理件不涉及全局写入事务：侧车先写完和清单最后改名提供发布顺序，没提交仍可能有文件，有提交清单也依赖各引用在查到时有效。类型自行控制版本比自动覆盖全部形状更清楚，但需要实现者认真保留旧格式处理。这里只描述泛型保存工具，不宣称所有磁盘图或 provider 的目录恰好使用同一清单实现。

## 边界与常见误解

- **不是每个不匹配版本都自动失败或自动兼容。** 差异版本都会进 `load_legacy`；它可升级，也可返回 `UnknownVersion`。是否可恢复还要看错误种类与调用点。
- **不是只有根对象有版本。** `Versioned` 是任何嵌套 `Save` 字段转出的 `Value::Object`，只给根加标志不能保证内部老形状被识别。
- **不是改名或删列就自动兼容。** 标识符到字段名的映射由读写实现给出；没有自动迁移 DSL，也没有把任意 JSON 字段赋予 Rust 结构的承诺。
- **不是文件磁盘清单写完就等价所有负载都安全。** 本框架不负责校验业务数据，也不保证每个字节都 fsync；它提供的顺序和清理是当前磁盘后端的实现约定。
- **不是框架存在就意味着每个索引都走它。** 本页依据 `diskann-record`；有些 provider 有独立格式与保存入口，不能把两者路径合并解读。
- **不是每份输入都能被“尽力补救”。** 没有 `$version` 的任意 JSON map、带多余字段的纯句柄对象、缺登记侧车、无法放入目标整数类型的数值，各有独立的验证点。版本兼容只处理已经通过容器形式的对象，不能代替那些检查。

## 源码落点

| 位置 | 符号 | 作用 |
|---|---|---|
| `diskann-record/src/save/mod.rs` | `Save`、`Saveable`、`save_fields!` | 类型版本及字段树生成 |
| `diskann-record/src/load/mod.rs` | `Load`、`Loadable`、`load_fields!` | 版本分派与反序列化 |
| `diskann-record/src/value.rs` | `Value`、`Versioned`、`Record`、`Handle` | 对象与句柄格式 |
| `diskann-record/src/version.rs` | `Version` | 版本值比较与表示 |

## 参考

- [DiskANN 仓](https://github.com/microsoft/DiskANN)：通用持久化工具的位置与更新。
- [diskann-record crate](https://github.com/microsoft/DiskANN/tree/main/diskann-record)：文档声明与实现、单测并列的源码目录；本页按其当前实现说明。

## 与主核 / AI 的关系

主核保存索引时常既要存矩阵又要存参数，而业务报告或模型配置也会演进，像这里的版本树与小文件引用都值得作为范式：语义变体由类型解释，通用层只管容器、定位与失败。它省的是各模块重复解析开关和写文件的工作，不是替你验证算法修复、决定模型版本或生成向量。例如迁移模型元数据时，阅读器可以取到旧字段并检查其含义，但模型是否改了向量维度、是否需要重建索引仍应由业务层决定。用户对历史兼容的承诺应体现在可测试的 `load_legacy` 中，而非只写在发布说明里。


<figure class="wiki-viz" data-viz="diskann-f69-record-layers" data-kind="arch-layers" data-title="三层职责：记录树定字段，上下文管存取，类型实现决定兼容"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f69-record-layers.html" title="三层职责：记录树定字段，上下文管存取，类型实现决定兼容" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>


<figure class="wiki-viz" data-viz="diskann-f69-version-branches" data-kind="flow-chart" data-title="版本号决定进入常规或旧版分支；能否恢复仍由具体错误和实现决定"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f69-version-branches.html" title="版本号决定进入常规或旧版分支；能否恢复仍由具体错误和实现决定" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>


<figure class="wiki-viz" data-viz="diskann-f69-record-schema" data-kind="struct-layout" data-title="清单里的对象、句柄与版本在结构上分开，不能把 $version 当成二进制文件头"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f69-record-schema.html" title="清单里的对象、句柄与版本在结构上分开，不能把 $version 当成二进制文件头" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>
