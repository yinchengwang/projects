---
project: usearch
feature: python-keys-integers-bridge
title: "USearch 的 python/usearch/keys.py（32 行）：integers_to_keys 把整数身份用 np.ascontiguousarray(values, dtype='>u8').reshape(-1, 1) 放进 (N, 16) uint8 矩阵的第 8..16 字节（大端），高 8 字节由 zeros 保持 0；keys_to_integers 若 raw[..., :8].any() 为真则抛 ValueError，否则取 raw[..., 8:].view('>u8').reshape(raw.shape[:-1])；__all__ 为 [integers_to_keys, keys_to_integers]；eval.py 里重导出这两个名字"
page_type: feature
schema_version: 2
refs:
  - path: python/usearch/keys.py
    symbols: [np, numpy, npt, __all__, integers_to_keys, values, npt, NDArray, np, uint8, np, ascontiguousarray, dtype, reshape, np, zeros, dtype, uint8, rows, view, np, uint8, keys_to_integers, numpy, uint64, raw, asarray, any, raise, ValueError, low, view, reshape, shape]
---

# USearch 的 python/usearch/keys.py（32 行）：integers_to_keys 把整数身份用 np.ascontiguousarray(values, dtype='>u8').reshape(-1, 1) 放进 (N, 16) uint8 矩阵的第 8..16 字节（大端），高 8 字节由 zeros 保持 0；keys_to_integers 若 raw[..., :8].any() 为真则抛 ValueError，否则取 raw[..., 8:].view('>u8').reshape(raw.shape[:-1])；__all__ 为 [integers_to_keys, keys_to_integers]；eval.py 里重导出这两个名字

## 先讲个场景

USearch 的批量动词（`insert`、`search` 等）要的键是「**16 字节一行**」的 128 位身份。 **但 NumPy 没有 128 位整数类型**——**于是** `python/usearch/keys.py`（32 行）提供两个函数，把普通整数装进 16 字节、或把 16 字节取回整数。 **一次只要一个标量键时不需要它们：`usearch.Key` 能直接读 `int`、`str`、`uuid.UUID`、16 字节原始字节**。


USearch 的批量动词（`insert`、`search` 等）要的键是「**16 字节一行**」的 128 位身份。

**但 NumPy 没有 128 位整数类型**——**于是**「`python/usearch/keys.py`（32 行）提供两个函数」。

**把普通整数装进 16 字节、或把 16 字节取回整数**。

**一次只要一个标量键时不需要它们：`usearch.Key` 能直接读 `int`、`str`、`uuid.UUID`、16 字节原始字节**。

**下面先说表。**

**它在 `python/usearch/` 下**——**于是**「与 `eval.py`、`lib.pyi` 同目录」。

**下面进入正文。**

**再看「这个模块的 `__all__` 两名字」**——**于是**「星号导入只含它们」。

**再看「文件头的 `File: python/usearch/keys.py`」**——**于是**「作者 Ash Vardanian、日期 2026-08-16」。

**再看「这个模块的 `import` 是 `numpy as np`、`numpy.typing as npt`」**——**于是**「只依赖 NumPy」。

**再看「文件里有没有类或常量」**——**于是**「没有，只有两个函数」。

**再看「这个模块的 docstring 开头」**——**于是**「Bridging integer identities to the 128-bit keys」。

**再看「`keys_to_integers` 的返回注解 `npt.NDArray[np.uint64]`」**——**于是**「`uint64`」。
## 一句话职责

**`__all__ = ["integers_to_keys", "keys_to_integers"]`**。 **`integers_to_keys(values)`**：**`packed = np.ascontiguousarray(values, dtype=">u8").reshape(-1, 1)`** → **`rows = np.zeros((packed.shape[0], 16), dtype=np.uint8)`** → **`rows[:, 8:] = packed.view(np.uint8)`** → **`return rows`**。 **`keys_to_integers(keys)`**：**`raw = np.asarray(keys)`** → **`if raw[..., :8].any(): raise ValueError("an identity using its high eight bytes has no 64-bit integer form")`** → **`low = np.ascontiguousarray(raw[..., 8:])`** → **`return low.view(">u8").reshape(raw.shape[:-1])`**。 **返回类型注解**：前者 `npt.NDArray[np.uint8]`、后者 `npt.NDArray[np.uint64]`。

## 机制是什么

### `integers_to_keys`

```
def integers_to_keys(values) -> npt.NDArray[np.uint8]:
    packed = np.ascontiguousarray(values, dtype=">u8").reshape(-1, 1)
    rows = np.zeros((packed.shape[0], 16), dtype=np.uint8)
    rows[:, 8:] = packed.view(np.uint8)
    return rows
```

**三步**：**`ascontiguousarray(values, dtype=">u8")`**——**于是**「任意可被 NumPy 读成无符号整数的输入，变一个连续的大端 `uint64` 数组」。 **`.reshape(-1, 1)`**——**于是**「变成 N 行 1 列」。 **`np.zeros((N, 16), dtype=np.uint8)`**——**于是**「造 N×16 的全零字节矩阵」。 **`rows[:, 8:] = packed.view(np.uint8)`**——**于是**「把每个 `uint64` 的 8 个字节写进第 8 到 16 列」。 **`packed.view(np.uint8)`**——**于是**「`(N,1)` 的 `uint64` 大端视图变成 `(N,8)` 的 `uint8`」。 **高 8 字节保持 `zeros` 的 0**——**于是**「身份落在低 8 字节」。 **于是**「每行 16 字节，高 8 全 0、低 8 大端」。

### `keys_to_integers`

```
def keys_to_integers(keys) -> npt.NDArray[np.uint64]:
    raw = np.asarray(keys)
    if raw[..., :8].any():
        raise ValueError("an identity using its high eight bytes has no 64-bit integer form")
    low = np.ascontiguousarray(raw[..., 8:])
    return low.view(">u8").reshape(raw.shape[:-1])
```

**`np.asarray(keys)`**——**于是**「接受任意 `(..., 16)` 的键字节缓冲，例如 `Matches.keys`」。 **`raw[..., :8].any()`**——**于是**「前 8 个字节（高 8 字节）有任何一个非零」。 **有就 `raise ValueError`**——**于是**「拒绝而不是悄悄减半」。 **否则 `low = np.ascontiguousarray(raw[..., 8:])`**——**于是**「取后 8 字节」。 **`.view(">u8")`**——**于是**「当大端 `uint64` 读」。 **`.reshape(raw.shape[:-1])`**——**于是**「去掉最后那个长度 16 的轴」。

<figure class="wiki-viz" data-viz="usearch-f95-python-keys-integers-bridge" data-kind="flow-chart" data-title="USearch 的 python/usearch/keys.py：整数与 16 字节键互转"></figure>

## 数据结构长什么样

**再看「表格里的 dtype 写法」**：**`uint8`、`uint64` 都带 `np.` 前缀或直接写。**

**于是**「两列都能读懂」。


### 两个函数

| 函数 | 输入 | 输出 |
|---|---|---|
| `integers_to_keys(values)` | 可被 NumPy 读成无符号整数的东西 | `(N, 16)` `uint8` |
| `keys_to_integers(keys)` | `(..., 16)` 的键字节 | `(...)` 的 `uint64` |

**于是**「一个打包、一个解包」。 **于是**「都是返回 NumPy 数组」。 **于是**「类型注解是 `npt.NDArray`」。

### 字节布局

| 位置 | 内容 |
|---|---|
| 每行第 0..8 字节 | 高 8 字节，打包时为 0 |
| 每行第 8..16 字节 | 低 8 字节，大端 `uint64` |
| 每行总长 | 16 |

**于是**「`raw[..., :8]` 是高字节」。 **于是**「`raw[..., 8:]` 是低字节」。 **于是**「`>u8` 是大端」。 **于是**「顺序是网络字节序」。

### 文档里说的三件事

**docstring**：**「No NumPy dtype expresses a 128-bit integer」**——**于是**「批量身份用 16 字节行往返」。 **「这两个函数就是整座桥」**——**于是**「标量键不需要，`usearch.Key` 直接读 `int`、`str`、`uuid.UUID` 或 16 字节」。 **「用高 8 字节的身份（如 uuid4）没有 64 位整数形式，所以整批被拒绝」**。


**读完这一节**：**一张函数表、一张字节布局表、一段文档要点**——**于是**形状清楚。

**「一个打包、一个解包」**——**于是**「两个函数」。

**「每行总长 16」**——**于是**「16 字节」。

**再看「函数表的输入列」**——**于是**「第一行写『可被 NumPy 读成无符号整数的东西』」。

**于是**「第二行写 `(..., 16)` 的键字节」。

**再看「字节布局表第一行」**——**于是**「每行第 0..8 字节，高 8 字节」。

**再看「字节布局表里第二行」**——**于是**「每行第 8..16 字节，低 8 字节」。

**于是**「大端 `uint64`」。

**于是**「每行总长 16」。

**于是**「表里三行」。

**再看「文档要点段的三条」**——**于是**「128 位整数无 dtype、两函数是桥、高 8 非零被拒」。

**于是**「三条各一段」。

**于是**「本页照读」。

**再看「两个函数的返回类型」**——**于是**「前者 `uint8` 矩阵、后者 `uint64` 数组」。

**于是**「精度不同」。

**于是**「一个字节一个 64 位」。

**于是**「形状也不同：前者多一维 16、后者少末轴」。

**再看「字节布局表里第三行」**——**于是**「每行总长 16」。

**于是**「与前两行对得上：8 加 8」。

**于是**「三方一致」。


**再看「文档要点段里『标量键不需要』那条」**——**于是**「`usearch.Key` 直接读 `int`、`str`、`uuid.UUID`、16 字节原始字节」。

**于是**「这四种输入都直接可读」。

**再看「两个函数的 `__all__` 位置」**——**于是**「在模块顶、函数之前」。

**于是**「列表两项」。

**再看「函数表两行」**——**于是**「第一行是打包、第二行是解包」。

**于是**「各有一个输入、一个输出」。

**再看「文档要点段的措辞」**——**于是**「『the whole bridge』」。

**于是**「意象是桥」。

**再看「函数的返回注解与体」**——**于是**「注解里是 `npt.NDArray`」。

**于是**「体里实际返回的是 `rows` 或 `reshape` 结果」。

**再看「函数表里『输出』那列」**——**于是**「第一行 `(N, 16)` `uint8`」。

**于是**「第二行 `(...)` 的 `uint64`」。
## 怎么实现的

### 为什么先 `reshape(-1, 1)`

**`values` 可能是一维的 N 个整数**——**于是**「`reshape(-1, 1)` 变 N×1」。 **于是**「`packed.view(np.uint8)` 得 N×8」。 **于是**「`rows[:, 8:]` 是 N×8、形状对上」。 **于是**「`-1` 让 NumPy 自己推行数」。

### 为什么用 `>u8`（大端）而不是 `<u8`

**docstring 说批量身份以「big-endian sixteen-byte rows」往返**——**于是**「`dtype=">u8"`」。 **于是**「写进低 8 字节时是大端顺序」。 **于是**「解包也用 `view(">u8")`」。 **于是**「两端一致」。 **于是**「与宿主字节序无关」。

### 为什么高 8 字节要 `any()` 检查

**「uuid4 之类用了高 8 字节」**——**于是**「没有 64 位整数形」。 **于是**「`raw[..., :8].any()` 为真就 `ValueError`」。 **于是**「不会只取低 8 字节而丢信息」。 **于是**「错误信息写 `an identity using its high eight bytes has no 64-bit integer form`」。

### 为什么 `raw[..., :8]` 用省略号

**`keys` 可以是任意前导形状**——**于是**「`...` 保留前面所有轴」。 **于是**「取最后轴的 `:8` 与 `8:`」。 **于是**「返回 `reshape(raw.shape[:-1])`」。

### 为什么 `low` 要 `ascontiguousarray`

**取完后 8 字节的 `view(">u8")` 需要连续**——**于是**「`np.ascontiguousarray(raw[..., 8:])`」。 **于是**「若原来是步长非标准也能转」。

### 为什么 `eval.py` 里重导出

**`eval.py` 的 docstring 说**——**于是**「re-exported so a caller reaching for the recall harness finds the identity bridge beside it」。 **于是**「`__all__` 里也有这两个名字」。 **于是**「`eval.py` 第 175–176 行用 `keys_to_integers(keys)` 与 `keys_to_integers(matches.keys)` 比较」。

### 本页不展开的

**`usearch.Key` 怎么读标量**、**批量动词在 C 层怎么收 `(N, 16)`**、**`Matches.keys` 的完整类型**、**`npt` 的导入来源**——**本页没读**。


**再看「`integers_to_keys` 的返回注解」**——**于是**「`npt.NDArray[np.uint8]`」。

**于是**「解包的返回注解 `npt.NDArray[np.uint64]`」。

**于是**「都是 `npt.NDArray`」。

**再看「`packed.view(np.uint8)`」**——**于是**「`uint64` 变 `uint8`」。

**于是**「形状从 N×1 变 N×8」

**于是**「写入 `rows[:, 8:]`」。

**再看「`integers_to_keys` 里 `dtype=">u8"` 是字符串参数」**——**于是**「`ascontiguousarray` 的 `dtype` 关键字」。

**于是**「`u8` 是 `uint64`、`>` 是大端」。

**再看「`keys_to_integers` 的 `reshape(raw.shape[:-1])`」**——**于是**「去掉最后那个轴」。

**于是**「从 `(..., 8)` 得 `(...)`」。

**于是**「但 `.view(">u8")` 后已经是 `(..., 1)`」。

**再看「`rows[:, 8:]` 是切片赋值」**——**于是**「左边的形状 `(N, 8)`」。

**于是**「右边 `packed.view(np.uint8)` 也是 `(N, 8)`」。

**于是**「NumPy 广播对上」。

**再看「`keys_to_integers` 的 `low` 变量」**——**于是**「名字 `low` 表示低 8 字节」。

**于是**「`low.view(">u8")` 直接 view」。

**再看「`integers_to_keys` 接收的 `values` 没写死类型」**——**于是**「形参没有注解」。

**于是**「只对返回值有注解」。

**再看「`eval.py` 里两行调用」**——**于是**「`expected = keys_to_integers(keys)`、`found = keys_to_integers(matches.keys)`」。

**于是**「再比较两数组」。

**再看「`keys_to_integers` 的 `if` 在 `asarray` 之后」**——**于是**「先拿到数组」。

**于是**「再判高 8 字节」。


**再看「`integers_to_keys` 的 `np.` 前缀」**——**于是**「`ascontiguousarray`、`zeros` 都从 `np` 调」。

**于是**「`np.uint8` 同理」。

**再看「`keys_to_integers` docstring 里的 `uuid4`」**——**于是**「举了『用了高 8 字节』的例子」。

**于是**「本页照抄」。

**再看「`integers_to_keys` 的 docstring 里 `insert`、`search`、`their siblings`」**——**于是**「文字里举了这些名」。
## 一次操作里数据怎么变

**再看「这两种方向都在低 8 字节上做文章」**：**打包往低 8 字节写、解包从低 8 字节取，高 8 字节在打包时为 0、在解包时被查。**


**再看「`packed` 的 dtype 抽取方式」**：**`ascontiguousarray(values, dtype=">u8")` 对 `values` 做了类型转换，输入哪怕是 `int64` 或 Python 列表也被当作无符号 64 位大端读。**

**于是**「负数怎么处理本页不推断，只当交给 NumPy 的转换」。


**再看「空批的另一个方向」**：**`keys_to_integers` 对 0 行矩阵 `any()` 为假、取空切片、`reshape` 得 `(0,)`**——**本页只按 NumPy 语义推**。


**再看「打包那条的 `packed.shape[0]`」**：**它就是 `N`，0 行时 `zeros((0, 16))` 也不会崩。**

**于是**「行数从输入推。**于是**「不需要调用方另给 `N`」。


**再看「几行代码全部是 NumPy 表达」**：**没有手写循环、也没有 `struct.pack` 之类的。**

**于是**「`integers_to_keys` 三行、`keys_to_integers` 也是四行（含 `if`）」。


**传入 `[1, 2]` 给 `integers_to_keys`**：**`ascontiguousarray(..., ">u8").reshape(-1,1)`** → **2×1 的 `uint64`**。 **`zeros((2,16), uint8)`** → **2×16 全零**。 **`rows[:, 8:] = packed.view(np.uint8)`** → **低 8 字节变大端 `1`、`2`**。 **返回 2×16 `uint8`**。

**传入一个 `Matches.keys` 给 `keys_to_integers`**：**`np.asarray(keys)`** → **`raw[..., :8].any()`** 为假 → **`ascontiguousarray(raw[..., 8:])`** → **`.view(">u8")`** → **`.reshape(raw.shape[:-1])`** → **`uint64` 数组**。

**传入一个高 8 字节非零的身份**：**`raw[..., :8].any()` 为真** → **`ValueError`**。

**空输入**：**`reshape(-1, 1)` 仍给 0 行** → **`zeros((0, 16))`** → **返回形状 `(0, 16)` 的空矩阵**——**本页不推断下游怎么处理空批**。


**下面按四条路径各走一遍。**

**先把 `[1, 2]` 打包** → 2×16 矩阵。

**再解一个 `Matches.keys`** → `uint64` 数组。

**高 8 字节非零的** → `ValueError`。

**空输入** → `(0, 16)`。

**再看「空输入那步」**——**于是**「`reshape(-1, 1)` 给 0 行」。

**于是**「`zeros((0, 16))`」。

**于是**「返回形状 `(0, 16)`」。

**于是**「本页不推断下游怎么处理空批」。

**再看「打包那例的 `[1, 2]`」**——**于是**「`packed` 是 2×1 的 `uint64`」。

**于是**「`packed.shape[0]` 是 2」。

**于是**「`zeros((2, 16))`」。

**再看「解包那例的 `Matches.keys`」**——**于是**「形状 `(..., 16)`」。

**于是**「`raw[..., :8]` 取高 8」。

**于是**「`any()` 遍历」。

**于是**「为假就取 `raw[..., 8:]`」。

**再看「返回类型那步」**——**于是**「`low.view(">u8")` 得 `uint64` 视图」。

**于是**「`.reshape(raw.shape[:-1])` 得前导形状」。

**于是**「返回 `uint64` 数组」。

**于是**「不复制低 8 字节的原始顺序」。

**再看「解包高 8 非零那步」**——**于是**「`raw[..., :8].any()` 为真」。

**于是**「`raise ValueError`」。

**于是**「调用方拿到异常而非半截结果」。

**再看「打包那步的 `zeros` 之后」**——**于是**「矩阵全零、形状 `(N, 16)`」。

**于是**「先有全部 16 列」。

**于是**「再覆盖后 8 列」。

**再看「解包时 `np.asarray(keys)`」**——**于是**「不强制拷贝」。

**于是**「`raw` 可能是 `keys` 的视图」。

**于是**「后面 `any()` 与切片都是只读」。

**再看「打包结果 `rows` 的类型」**——**于是**「`np.uint8`」。

**于是**「`dtype=np.uint8`」。

**于是**「每格一个字节」。

**于是**「与下游要的 `uint8` 矩阵一致」。

**再看「`rows[:, 8:] = …` 这一行」**——**于是**「左边 `rows` 是 `uint8`」。

**于是**「右边也是 `uint8`」。

**于是**「 dtype 一致」。

**于是**「直接赋值」。

**再看「这一节的最后一步」**——**于是**「四条路径都以『返回或抛异常』结尾」。

**于是**「没有一条路径静默返回半截结果」。

**再看「批量的方向」**——**于是**「`integers_to_keys` 是给 `insert`、`search` 等批量动词准备键」。

**于是**「`keys_to_integers` 是读回命中的键」。
## 关键取舍

- **用 `(N, 16)` `uint8` 行表示 128 位身份。** NumPy 支持；代价是「没有 128 位整数类型」。
- **大端（`>u8`）。** 与宿主无关；代价是「非本机顺序」。
- **打包先 `zeros` 再填低 8 字节。** 高 8 必为 0；代价是「一次分配」。
- **解包遇高 8 非零就 `ValueError`。** 不做静默减半；代价是「带 uuid 的批被拒」。
- **`raw[..., :8]` 用省略号。** 支持任意前导维；代价是「`any()` 要遍历」。
- **`ascontiguousarray` 保证连续。** `view` 安全；代价是「可能需要复制」。
- **`-1` 自动推行数。** 调用方不必算 N；代价是「输入形状不当时行为靠 NumPy」。
- **`npt.NDArray` 注解。** 类型清楚；代价是「import numpy.typing」。
- **`__all__` 只两个名字。** 导出面小；代价是「其它名字不在星号导入里」。
- **`eval.py` 再导出。** 召回测试顺手可用；代价是「两处 `__all__`」。


**返回注解用 `npt.NDArray`**——**于是**「带元素类型」。

**用 `.view(np.uint8)` 不复制**——**于是**「原 `packed` 的字节被被写进 rows」。

**`dtype` 用字符串 `>u8`**——**于是**「不写 `np.dtype`」。

**`reshape(raw.shape[:-1])` 恢复前导形状**——**于是**「去掉了末尾轴」。

**切片赋值 `rows[:, 8:] = …` 不改其它列**——**于是**「前 8 列保持 0」。

**取低字节叫 `low`**——**于是**「与 `raw[..., :8]` 高字节对称」。

**形参 `values` 不注解**——**于是**「任何 NumPy 能读的都行」。

**`raw` 能视图就视图**——**于是**「`np.asarray` 不强制复制」。


**先转数组再检查**——**于是**「检查作用于 NumPy 数组」。

**用 `np.zeros` 而不用 `np.empty`**——**于是**「保证清零」。

**遇到 uuid4 身份就整批拒绝**——**于是**「不返回可能错误的结果」。

**矩阵 dtype 用 `uint8`**——**于是**「Byte 级表示」。
## 边界与常见误解

- **高 8 字节非零时抛 `ValueError`，不是截断。** 这里不做静默减半。
- **`integers_to_keys` 是整数 → 键；`keys_to_integers` 是键 → 整数。** 名字方向别记反。
- **键是 16 字节大端、身份放在低 8 字节。** 前 8 字节为 0。
- **标量键不用这两个函数**：`usearch.Key` 直接读 `int`、`str`、`uuid.UUID`、16 字节。
- **`np.asarray(keys)` 不复制，能视图成视图。** `ascontiguousarray` 才可能要复制。
- **`eval.py` 只是重导出、不是在别处再实现。** 两处 `__all__` 都有这两个名字。

- **三张表：函数表、字节布局表、文档要点段。** 形状清楚。
- **打包与解包是两个函数。** 名字方向别记反。
- **每行 16 字节。** 高 8 与低 8 各有位置。
- **函数表的输入列两行各不相同。** 一行是整数、一行是键字节。
- **空输入返回 `(0, 16)` 矩阵**——**于是**「本页不推断下游处理空批」。
- **字节布局表三行：高 8、低 8、总长。** 表里都写清楚了。
- **`[1, 2]` 打包得 2 行。** `packed.shape[0]` 是 2。
- **文档要点段有三条**：无 128 位 dtype、两个函数是桥、高 8 被拒。
- **解包改 `Matches.keys` 不会动原数组。** 只是读。
- **两个函数返回类型不同**：`uint8` 矩阵与 `uint64` 数组两种。
- **`reshape(raw.shape[:-1])` 去掉的正是最后那个轴。** 前导形状保留。
- **解包高 8 非零调用方拿 `ValueError`。** 不是半截结果。
- **8 加 8 等于 16。** 布局表对得上。
- **`zeros` 先把 16 列都置零。** 之后才覆盖后 8 列。
- **前 8 列靠 `zeros` 保持为 0。** 切片赋值只写后 8 列。
- **`eval.py` 用 `keys_to_integers(keys)` 与 `keys_to_integers(matches.keys)` 比。** 两数组比较。
- **`__all__` 是列表、恰好两项。** 位置在模块顶部。
- **打包结果 `rows` 的 dtype 是 `np.uint8`。** 一格一字节。
- **`keys_to_integers` 先 `asarray` 再判高 8。** 不是先判再转。
- **`np.` 前缀调 `ascontiguousarray` 与 `zeros`。** 都在 `np` 下。
- **`rows[:, 8:]` 那么写是切片赋值。** 不返回副本。
- **四条路径都以返回或抛异常结束。** 没有静默半截。
- **返回注解是 `npt.NDArray`。** 体里返回的是 `rows` 或 reshape 结果。
- **`integers_to_keys` 给 `insert`、`search` 等批量动词准备键。** 反向函数读回命中键。
- **函数表输出列：`(N, 16)` `uint8` 与 `(...)` 的 `uint64`。** 形状不同。
## 源码落点

- [`__all__` 与模块 docstring](/D:/opensource-repos/vector/usearch/python/usearch/keys.py#L1-L21)：「No NumPy dtype expresses a 128-bit integer」、「a scalar key needs neither」。
- [`integers_to_keys`](/D:/opensource-repos/vector/usearch/python/usearch/keys.py#L21-L28)：`np.ascontiguousarray(values, dtype=">u8").reshape(-1, 1)`、`np.zeros((packed.shape[0], 16), dtype=np.uint8)`、`rows[:, 8:] = packed.view(np.uint8)`。
- [`keys_to_integers`](/D:/opensource-repos/vector/usearch/python/usearch/keys.py#L31-L43)：`raw[..., :8].any()`、`raise ValueError("an identity using its high eight bytes has no 64-bit integer form")`、`low.view(">u8").reshape(raw.shape[:-1])`。
- [`eval.py` 的重导出与用法](/D:/opensource-repos/vector/usearch/python/usearch/eval.py#L23-L35)：`from usearch.keys import integers_to_keys, keys_to_integers`、`__all__` 含两名。

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`python/usearch/keys.py`，本页所有符号的出处。
- [USearch 官方文档](https://usearch.unum.ai/)：本页只用它说明 USearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 USearch 的 `python/usearch/keys.py`：`integers_to_keys` 用 `ascontiguousarray(values, dtype=">u8").reshape(-1,1)` 后把低 8 字节 `.view(np.uint8)` 写进 `(N,16)` 的 `rows[:, 8:]`，高 8 字节由 `zeros` 保持 0；`keys_to_integers` 若 `raw[..., :8].any()` 为真就 `ValueError`，否则取 `raw[..., 8:]` 后 `.view(">u8")`、`reshape(raw.shape[:-1])`。需要记住三条边界——**16 字节大端、身份在低 8 字节**、**高 8 非零被拒而不是截断**、**标量键不需要它，`usearch.Key` 直接读**。
