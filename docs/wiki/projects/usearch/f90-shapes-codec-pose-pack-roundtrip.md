---
project: usearch
feature: shapes-codec-pose-pack-roundtrip
title: "点云在「姿态」与「打包」之间往返：检查点存的是每个点云的坐标，载入时再打包一次，于是距离只到存储精度一致"
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/shapes/ram_index.hpp
    symbols: [value, shapes_packed, default_alignment_k, codec, scalar_t, raw_t, value_dtype_k, value_shape_k, storage_requirements, save_pack, load_pack, save, load, view, view_t, ram_index, forkunion_allocator, matrix_shape_t, pack_size, unpack, pack, elements_of]
---

# 点云在「姿态」与「打包」之间往返：检查点存的是每个点云的坐标，载入时再打包一次，于是距离只到存储精度一致

## 先讲个场景

三维形状检索要处理的「值」不是一个向量，而是**一整个点云**：几十到几万个 `[x, y, z]` 坐标。搜索时要比的是两条点云之间的距离（Chamfer、Hausdorff 等），而这些距离函数需要一个**预处理过的表示**——中心化、旋转到主轴、并保留若干约束常数。

这个预处理过的表示叫「打包」（pack）。它是**不透明的字节块**，由下级库（NumKong）生成与读取，格式对本仓不公开。

于是出现一个张力：**索引在内存里要打包格式（为了算距离），检查点却要可移植的形式**。若把打包块原样写进检查点，那份文件就只能被这一版库读；而坐标是稳定的数学对象。

做法是：**检查点存每个点云的坐标（「姿态」），载入时重新打包。**


第二层麻烦在**两种精度**。内存里要的是打包格式（为了批量算距离），磁盘上要的是可跨版本、可跨实现的坐标。**这两者之间没有无损的等价**——打包会舍入。
## 一句话职责

`codec<kit_type_>` 定义了「姿态」与「打包」之间的双向转换：`save(value, output)` 把一个打包值展开成坐标写进输出缓冲，`load(input, value)` 把坐标打包回一个值（用该值自己的分配器）。另有 `save_pack` / `load_pack` 两个更底层的函数直接操作字节，以及 `view(shape)` 把字节解释成 `[points, 3]` 矩阵视图。

## 机制是什么

### 存出去：先算需求，再展开

`save_pack` 的校验顺序值得看：

```
nk_size_t points = 0;
if (status_t const read = status_of(kit_type_::packed_shape(pack.data(), &points, nullptr, ...)); failed(read))
    return read;
if (pose.size() != points * 3 * sizeof(raw_t)) return status_code_t::config_mismatch_k;
if (pose.empty()) return status_code_t::success_k;
return status_of(kit_type_::unpack(pack.data(), reinterpret_cast<raw_t*>(pose.data()), nullptr));
```

**第一步是从打包块问出「里面有几个点」**——注意它只传了输出指针，其余六个参数都是 `nullptr`。也就是说 `packed_shape` 支持「只要点数」这种部分查询。

第二步是**精确相等**检查：输出缓冲的大小必须恰好是 `points * 3 * sizeof(raw_t)`。**不是「至少」，而是「恰好」**——于是「缓冲比需要的大」也会被拒。

第三步对空姿态直接返回成功。**这条早退让「零点的点云」成为一个合法情形**，而不是一个边界错误。

`save` 在调 `save_pack` 之前多做两件事：**先用 `storage_requirements(value)` 算出需要多少字节、比较 `output.size() < pose_bytes` 报 `overflow_k`**；**再问 `pack_size(max_points(), &pack_bytes)`** 得到打包块的大小。注意 `storage_requirements` 用的是 `value.max_points()`（**预留的容量**）而不是实际点数——于是空值也会算出一个非零需求。

`load_pack` 的校验更简单：`pose.size() % point_bytes_k` 非零就报 `malformed_k`（**不是整点数的坐标序列**），否则直接打包。

<figure class="wiki-viz" data-viz="usearch-f90-shapes-codec-roundtrip" data-kind="flow-chart" data-title="姿态与打包之间往返"></figure>

### 读回来：从字节里读出点数，再重新打包

```
std::array const clouds {elements_of<scalar_t>(input)};
auto [packed, status] = value_type_::make(clouds, value.get_allocator(), kit_type_::pack_size, kit_type_::pack);
if (nk::failed(status)) return status_of(status);
value = std::move(packed);
```

**`value.get_allocator()` 这一句是要点**：新的打包值使用**传入值的分配器**。于是「值的内存从哪来」这件事由索引的分配器统一决定，而不是由这个 `codec` 决定。

`std::array const clouds {elements_of<scalar_t>(input)}` 是**单元素数组**——它把输入字节包装成一个「一个点云的列表」，交给 `make` 的通用签名（那个签名显然支持一次打包多个点云，而这里只用了一个）。

最后 `value = std::move(packed)` —— **整值替换，不是原地填充**。于是任何旧的打包块被释放、新的接管。若 `make` 失败，`value` 保持原样（**这条让失败不破坏调用方的状态**）。


把这两层放在一起看，`codec` 承担的是**一次有损往返的管理**：它把「存什么」与「算什么」解耦，并把「损失到哪一档精度」写进文档。**承认损失，是这段代码最诚实的地方。**
## 数据结构长什么样

### 两个宽度：`scalar_t` 与 `raw_t`

| 类型 | 含义 | 用途 |
|---|---|---|
| `scalar_t` | `kit_type_::scalar_t`（`nk::f16_t` 或 `f32_t`） | 点云的坐标类型 |
| `raw_t` | `scalar_t::raw_t` | 坐标在字节里的原始表示 |

**`raw_t` 的存在让「字节 ↔ 坐标」的转换可以绕开浮点语义**：`save_pack` 把字节 reinterpret 成 `raw_t*` 交给 `unpack`，`load_pack` 把字节 reinterpret 成 `raw_t const*` 交给 `pack`。**两处都只做指针转换，不做数值转换**。

`value_dtype_k` 用 `std::is_same_v<scalar_t, nk::f16_t> ? dtype_t::f16_k : dtype_t::f32_k` 把类型映射成一个枚举——**只有两档，没有第三档**。于是若某天引入第三种宽度（比如 `bf16`），这个三元表达式会静默把它映射成 `f32_k`。

`value_shape_k = matrix_shape_t {0, 3}` 声明了值列的**形状是「行数不定、每行三个元素」**。那个 `0` 表示「行数由实际数据决定」。

### 一个静态断言把对齐要求固定下来

```
static_assert(default_alignment_k >= nk_default_alignment_k, "Values would start packs off NumKong's boundary");
```

**这条断言的意义是：本仓分配的值的起始地址必须满足下级库的对齐要求。** 若两者关系反了，打包块会从非对齐地址开始，下级库的向量化读取就会出错——**而且这类错误在 x86 上可能只是变慢，在 ARM 上可能是硬错误**。

把这条写成 `static_assert` 而不是注释，意味着**它在编译期被强制检查**。代价是若两级对齐要求变化，构建会失败而不是运行期出问题——**这正是想要的。**

<figure class="wiki-viz" data-viz="usearch-f90-two-widths-and-shape" data-kind="matrix-grid" data-title="两个宽度、一个形状、一条对齐断言"></figure>


### 打包块对上层是不透明的

`nk::shapes_packed<scalar_type_, allocator_type_>` 这个名字后面藏着什么，这个头文件不关心。**上层只知道四件事**：它是字节块、它由给定分配器拥有、它有一个 `pack_size(points)` 查出自己该多长、以及它能被 `pack` / `unpack` 双向转换。

这条「不透明」是刻意的：若上层知道打包块的内部布局，它就会开始依赖那个布局，于是下级库的格式演进会变成上层的破坏性变更。**把「只知道四个操作」当成契约，让格式可以独立演进。**

代价是**上层无法做任何基于内容的优化**——比如「两个恰好相同的点云能否共享一个块」，因为没有比较打包块内容的操作。这类优化只能在知道格式的那一层做。

同一份不透明性也意味着**错误只能以状态码的形式出现**：`packed_shape`、`pack`、`unpack`、`pack_size` 各返回一个 `status_t`，而这个 `codec` 逐层转成 `status_code_t`。**没有异常、没有断言，全部走返回值。**

`codec` 本身没有任何字段——**它是一个只带静态方法与一个实例方法的结构**。于是它可以被随建随丢，不需要持有状态。
## 怎么实现的

### `view` 把字节解释成矩阵视图，不做校验

```
view_t view(bytes_view_t shape) const noexcept {
    std::span<scalar_t const> const coordinates = elements_of<scalar_t>(shape);
    return nk::matrix_view<scalar_t>(coordinates.data(), coordinates.size() / 3, 3);
}
```

**`coordinates.size() / 3` 是整数除法**——于是若字节数不是 `3 * sizeof(scalar_t)` 的整数倍，**多余的尾巴被静默丢掉**，返回的矩阵仍然「合法」。

这条行为与 `load_pack` 的 `%` 校验形成对比：**后者拒绝非整点数，前者默默截断**。同一个「字节不是整点数」的问题，在两个入口上有两种处理。

`noexcept` 标记说明这个视图构造不会失败——**它只是把指针与形状包成一个结构，不做任何读取**。

### 索引是 `basic::ram_index` 的一个实例化

```
template <typename kit_type_, typename key_type_ = uuid128_t, ...>
using ram_index = basic::ram_index<
    value<typename kit_type_::scalar_t, typename std::allocator_traits<allocator_type_>::template rebind_alloc<char>>,
    key_type_, u32_t, typename kit_type_::distance_t, ...>;
```

**这一段全是对 `basic::ram_index` 的参数装配**，没有新逻辑。四个要点：

1. 值类型是 `value<scalar_t, rebound_alloc<char>>`——**分配器被 rebound 成 `char`**，因为打包块是字节块；
2. 内部 id 类型固定为 `u32_t`；
3. 距离类型取自 `kit_type_::distance_t`；
4. 键类型默认 `uuid128_t`。

**这是一条「类型级别的配置」**：整个索引的行为差异全在这五个模板参数里，而这个 `using` 不做任何运行期的事。


`view` 返回的 `nk::matrix_view<scalar_t>` 是一个**轻量三元组**（指针、行数、列数），不拥有数据。于是「看一眼某个值的坐标」不需要拷贝——**这条零拷贝让上层能在打包格式上直接做某些几何查询**。
## 一次操作里数据怎么变

设一个点云有 4 个点、坐标是 `f32`。`storage_requirements` 算出 `4 * 3 * 4 = 48` 字节。

`save(value, output)`：`output.size()` 若是 48，不小于 48，继续；`value` 非空；`pack_size(4, &pack_bytes)` 得到打包块长度（假设 60 字节）；调 `save_pack({value[0], 60}, output.first(48))`。

`save_pack` 从打包块读出 `points = 4`；检查 `output.size() == 4 * 3 * 4` 成立；非空；调 `unpack` 把 4 个点的坐标写进输出。**输出里现在是 12 个 `f32` 值。**

载入时 `load(input, value)`：`input` 是那 48 字节；`elements_of<scalar_t>(input)` 把它包成一个坐标序列；`make` 用 `value.get_allocator()` 分配一个 60 字节的打包块并填入；`value` 被整值替换。

**注意这里的不对称**：写出去的是 48 字节坐标，读回来时中间经过一次 `pack`——**打包块内部的舍入可能与原来那一次不同**。文档注释把这一点写明了：**「distances after a reload agree with those before it to the storage precision, rather than bit for bit」**。

再看 `view`：某打包块展开后是 50 字节（`f32` 坐标，50 不是 12 的倍数）。`view` 返回一个 `4` 行 `3` 列的矩阵（`50 / 12 = 4`），**剩下的 2 字节被丢掉**。若调用方期望「视图完整反映字节」，这里就会少两个字节。

最后看那条 `static_assert`：若本仓的 `default_alignment_k` 小于 `nk_default_alignment_k`，**这个头文件在任何构建里都会编译失败**——包括那些根本不使用 shapes 索引的构建，只要它们包含了这个头。


第六个场景是「`output` 缓冲比需求大」：`save` 里 `output.size() < pose_bytes` 为假，于是继续；但 `save_pack` 里 `pose.size() != points * 3 * sizeof(raw_t)` 为真（因为把 `output.first(pose_bytes)` 传进去了，那个 `first` 已经截到精确大小）。**两级检查配合的结果是「外层允许大缓冲、内层要求精确」**——而 `first` 这一步就是这个转变发生的地方。

若没有 `output.first(pose_bytes)`，内层的精确检查会因为外层的大缓冲而失败。**这条一行代码是两级契约之间的桥。**

第七个场景是「`pack_size` 与实际点数不一致」：`save` 用 `value.max_points()` 问大小，而 `save_pack` 从打包块里读出实际点数。若一个值预留了一百个点但只装了四个，两次算出的字节数不同——**前者给的是预留需求、后者检查的是实际需求**。

于是「按预留容量准备缓冲、按实际点数写」成为这条路径的真实语义。**若调用方按 `storage_requirements` 准备缓冲，它会比实际需要的大，而内层的 `first` 会把它截到正确大小。**
## 关键取舍

- **检查点存坐标而非打包块。** 可跨版本、可被图形侧共用；代价是载入时多一次打包，且距离只到存储精度一致。
- **`save_pack` 要求输出缓冲恰好等于需求。** 严格；代价是「多给一点」也会被拒。
- **空姿态直接返回成功。** 空点云合法；代价是调用方要自己判断「空」是否有意义。
- **`storage_requirements` 用 `max_points()` 而非实际点数。** 需求固定；代价是空值也算出非零字节数。
- **`value` 用整值替换而非原地填充。** 失败不破坏原值；代价是旧打包块被释放。
- **`view` 不做整点校验。** 构造零成本；代价是多余字节被静默丢弃。
- **对齐要求写成 `static_assert`。** 编译期强制；代价是这个头不能在任何对齐不达标的平台上使用。

## 边界与常见误解

- **往返不是逐位相等。** 文档明说「storage precision, rather than bit for bit」。
- **`save_pack` 要求输出恰好等于需求。** 不是「至少」。
- **`storage_requirements` 按预留容量算。** 空值也有非零需求。
- **`load` 用传入值的分配器。** 内存来源由索引决定，不由 `codec` 决定。
- **`load` 失败时原值保持不变。** 成功才整值替换。
- **`view` 对非整点字节会静默截断。** 与 `load_pack` 的拒绝行为不同。
- **`value_dtype_k` 只有两档。** 第三种宽度会被映射成 `f32_k`。
- **对齐断言影响所有包含该头的构建。** 不只是 shapes 索引。

- **外层允许大缓冲、内层要求精确。** 桥是 `output.first(pose_bytes)`。
- **打包块不透明，上层只有四个操作。** 于是无法做基于内容的优化。
- **`storage_requirements` 按预留算、`save_pack` 按实际算。** 两者不同，靠 `first` 对齐。
- **错误全部走状态码。** 打包块那一层不抛异常。
- **`codec` 没有字段。** 全部方法都是静态的或只依赖传入参数的。
- **`view` 返回的是视图不是数据。** 它不拥有字节，字节的生命周期由调用方管。
- **空点云是合法情形。** `save_pack` 对空姿态直接返回成功。
- **两种宽度只有 `f16` 与 `f32`。** 第三种会被映射成后者，静默而无报错。
- **`save` 返回状态而不是抛异常。** 所有失败路径都由调用方判断。
- **`ram_index` 内部 id 固定为 `u32`。** 不是可配置的。
- **`load_pack` 拒绝非整点数，`view` 却截断。** 同一问题在两个入口上有两种处理。
## 源码落点

- [值与对齐断言](/D:/opensource-repos/vector/usearch/include/usearch/shapes/ram_index.hpp#L47-L56)：`value` 的 alias、`shapes_packed` 与 `static_assert(default_alignment_k >= nk_default_alignment_k, ...)`。
- [两个宽度与一个形状](/D:/opensource-repos/vector/usearch/include/usearch/shapes/ram_index.hpp#L58-L72)：`scalar_t` / `raw_t`、`value_dtype_k` 的两档三元、`value_shape_k = matrix_shape_t{0, 3}`、`storage_requirements` 用 `max_points()`。
- [展开时的三条校验](/D:/opensource-repos/vector/usearch/include/usearch/shapes/ram_index.hpp#L74-L92)：`packed_shape` 的六参数 `nullptr`、`pose.size() != points * 3 * sizeof(raw_t)`、空姿态早退、`unpack` 的 reinterpret。
- [打包时的整点校验](/D:/opensource-repos/vector/usearch/include/usearch/shapes/ram_index.hpp#L94-L104)：`pose.size() % point_bytes_k` 与 `malformed_k`。
- [`save` 的两级检查](/D:/opensource-repos/vector/usearch/include/usearch/shapes/ram_index.hpp#L106-L122)：`overflow_k`、`pack_size(value.max_points(), &pack_bytes)`、`output.first(pose_bytes)`。
- [载入的整值替换](/D:/opensource-repos/vector/usearch/include/usearch/shapes/ram_index.hpp#L124-L136)：单元素 `std::array`、`value.get_allocator()`、失败不改原值、`std::move(packed)`。
- [视图的不校验截断](/D:/opensource-repos/vector/usearch/include/usearch/shapes/ram_index.hpp#L138-L150)：`coordinates.size() / 3` 与 `matrix_view` 的 `(data, rows, 3)`。
- [索引的参数装配](/D:/opensource-repos/vector/usearch/include/usearch/shapes/ram_index.hpp#L152-L166)：`rebind_alloc<char>`、固定 `u32_t`、`kit_type_::distance_t`、默认 `uuid128_t`。

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`include/usearch/shapes/ram_index.hpp`，本页所有符号的出处。
- [NumKong 的 `shapes_packed`](https://github.com/ashvardanian/NumKong)：本页只用它确认「打包块是不透明字节、由 `pack`/`unpack`/`pack_size`/`packed_shape` 四个函数操作」这条接口事实。

## 与主核 / AI 的关系

这是「把内存里的高效表示与磁盘上的可移植表示分开」的一个具体做法：检查点存坐标、载入时重新打包、并明确承认「距离只到存储精度一致」。需要记住的三条边界是——往返不是逐位相等、`save_pack` 要求输出恰好等于需求、以及 `view` 对非整点字节会静默截断。把第一条当成「存进去就能原样读回来」的等值关系，会在跨版本或跨实现迁移后看到无法解释的距离偏差。
