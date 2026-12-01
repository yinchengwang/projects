---
project: transformer-engine
feature: quantized-tensor
title: 量化张量
page_type: feature
schema_version: 1
refs:
  - path: transformer_engine/pytorch/quantized_tensor.py
    symbols: [QuantizedTensor, QuantizedTensorStorage, Quantizer, InnerTensor]
  - path: transformer_engine/pytorch/tensor/__init__.py
    symbols: [tensor_cast_func, module_cast_func]
---
## 一句话职责

把「量化后的数据 + 它的高精度外壳」伪装成一个普通 `torch.Tensor`，让量化版算子能复用标准张量的接口。

## 机制是什么

**量化张量的核心矛盾是「数据是真的量化了，但接口要看起来没变」**。

**TE 的答案是「代理类（proxy class）」**：**`QuantizedTensor` 继承 `torch.Tensor`，**但对外的 `shape` / `dtype` / `stride` 都是「量化前的逻辑属性」，**真正的量化数据藏在内部**。

**docstring 说得很清楚**：

> This is a proxy class with the interface of a standard PyTorch tensor, but with data that has been encoded with some quantization scheme. Derived classes should implement the quantization scheme by overriding the `quantize_` and `dequantize` functions.

**「派生类只需实现 `quantize_` 与 `dequantize`」**——**量化方案（FP8 / MXFP8 / NVFP4）的差异被收敛到两个方法**。

**第二个要点是「fake_dtype」**——**构造时可以传一个 `fake_dtype`**，**让张量「假装」自己是某种类型**。**这是为了兼容「某些算子只接受特定 dtype」的场景**。

**第三个要点是「`dtype` 属性被缓存」**——**注释说「自定义张量的属性访问要走昂贵的 Pyobject 查找，而 dtype 创建后不变，所以缓存到成员变量」**。**这是一个真实的性能细节**。

## 怎么实现的

**`QuantizedTensor.__new__` 用 `_make_wrapper_subclass` 构造**：

```python
class QuantizedTensor(torch.Tensor):
    """Abstract base class for tensor with quantized data

    This is a proxy class with the interface of a standard PyTorch
    tensor, but with data that has been encoded with some quantization
    scheme. Derived classes should implement the quantization scheme
    by overriding the `quantize_` and `dequantize` functions.
    """

    def __new__(cls, shape, dtype, *, fake_dtype=None, requires_grad=False,
                device=None, stride=None, storage_offset=0):
        if fake_dtype is not None and fake_dtype != dtype:
            raise ValueError(f"fake_dtype ({fake_dtype}) does not match dtype ({dtype})")
        # For stride, We are assuming only contiguous tensors
        stride = _stride_from_shape(shape) if stride is None else stride
        instance = torch.Tensor._make_wrapper_subclass(
            cls, shape, strides=stride, storage_offset=storage_offset,
            dtype=dtype, layout=torch.strided, requires_grad=requires_grad,
            device=torch.cuda.current_device() if device is None else device,
        )
        instance._requires_grad = requires_grad
        instance._dtype = dtype
        return instance
```

**五个关键点**：

1. **`_make_wrapper_subclass`**：**PyTorch 官方的「张量子类」机制**，**让自定义类表现得像张量**；
2. **「`fake_dtype` 必须匹配 `dtype`」**——**断言二者一致**，**否则「伪装」会造成语义混乱**；
3. **「假设连续张量」**——**注释明说「we are assuming only contiguous tensors」**，**量化张量不支持任意 stride**；
4. **「从 C++ 调用时直接传 stride」**——**注释说「When creating this object from C++ code, we provide the stride computed from shape to avoid the PyobjectVectorCall overhead」**——**避免 C++ 回调 Python 的开销**；
5. **「缓存 `_dtype` 与 `_requires_grad`」**——**避免昂贵的属性查找**。

**`dtype` 属性的实现**：

```python
@property
def dtype(self) -> torch.dtype:
    """
    Return the high precision data type of the tensor
    Attribute access of custom tensors goes through an
    expensive Pyobject lookup. Since dtype for a tensor is never
    change after creation, we cache it in a member varia...
    """
```

**「返回高精度 dtype」**——**注意：量化张量对外报告的 dtype 是量化前的类型**，**这正是「代理」的意义**。

**类族**：

- **`QuantizedTensorStorage`**：**量化数据的存储**；
- **`InnerTensor`**：**内部张量**（**真正存量化字节的那个**）；
- **`_SavedQuantizedTensor` / `_SavedTensorRef`**：**autograd 保存用的包装**；
- **`Quantizer`**：**量化器**——**一个独立类**，**负责「怎么量化」**。

**`tensor_cast_func` 与 `module_cast_func`** 是「类型转换的统一入口」——**`tensor.to(dtype)` 与 `module.to(dtype)` 被接管**，**让量化张量在 `.to()` 时有正确行为**。

**「量化器（`Quantizer`）与量化张量（`QuantizedTensor`）分离」是本组最值得学的设计**——**「数据」与「怎么造数据」分开**，**与 Megatron 的 `ShardedTensorFactory` 是同一思路**。

## 关键取舍

**源码事实：** `transformer_engine/pytorch/quantized_tensor.py`（1188 行）定义 `class QuantizedTensor(torch.Tensor)`（docstring「This is a proxy class with the interface of a standard PyTorch tensor, but with data that has been encoded with some quantization scheme. Derived classes should implement the quantization scheme by overriding the quantize_ and dequantize functions.」）、`__new__` 用 `torch.Tensor._make_wrapper_subclass(...)`，`fake_dtype` 校验、「assuming only contiguous tensors」、从 C++ 调用时直接传 stride 以避免 PyobjectVectorCall 开销、`dtype` 属性 docstring「Return the high precision data type of the tensor…cache it in a member variable」；另有 `QuantizedTensorStorage` / `InnerTensor` / `_SavedQuantizedTensor` / `_SavedTensorRef` / `Quantizer` / `QuantizedTensorStorage`。`transformer_engine/pytorch/tensor/__init__.py`（115 行）定义 `tensor_cast_func` / `module_cast_func`。

**架构推论：** 「代理类让量化张量表现得像普通张量」是**「不改变接口而改变实现」**的典范。**这与主核的「内部用压缩格式，对外 API 不变」是同一纪律**。

**架构推论：** 「量化器与量化张量分离」是**「数据与制造方法解耦」**。**与 Megatron 的 `ShardedTensorFactory`、DeepSpeed 的模块注入策略是同一族抽象**。

**架构推论：** 「缓存 dtype 避免属性查找」是**「 hot path 上的 Python 开销要抠」**。**这与 DeepSpeed 的 `timed_op` 缓存签名是同一类细节**。

**架构推论：** 「只支持连续张量」是**「用约束换简单实现」**。**与 Megatron P2P 的「固定三维形状」是同一取舍**。

**架构推论：** 「从 C++ 传 stride 避免回调 Python」是**「跨语言边界的调用要最小化」**。**这与主核的「跨模块调用要传完整参数、不要回调」是同一纪律**。

**而有一处主核明显更强：「压缩格式要对优化器透明」。** **TE 的量化张量对 PyTorch 算子透明，但 autograd 仍需专门的 `_SavedQuantizedTensor` 包装**；**PG 的 TOAST 对上层完全透明**——**优化器、索引、查询 planner 都不知道值被压缩了**。

对 agent 工程最直接的价值有五条。其一，**「代理类让实现变化不影响接口」**：agent 的底层模型切换不该改变上层接口。其二，**「数据与制造方法解耦」**：agent 的对象构造要用工厂。其三，**「hot path 上的开销要抠」**：agent 的频繁访问属性要缓存。其四，**「用约束换简单实现」**：agent 的简化假设要显式说明。其五，**「跨语言/跨模块调用要最小化」**：agent 的组件边界要传完整参数。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `transformer_engine/pytorch/quantized_tensor.py` | `QuantizedTensor` | 量化张量代理类（继承 torch.Tensor） |
| `transformer_engine/pytorch/quantized_tensor.py` | `__new__` | 用 `_make_wrapper_subclass` 构造（假设连续张量） |
| `transformer_engine/pytorch/quantized_tensor.py` | `dtype` 属性 | 返回高精度 dtype（缓存避免 Pyobject 查找） |
| `transformer_engine/pytorch/quantized_tensor.py` | `Quantizer` | 量化器（与张量分离） |
| `transformer_engine/pytorch/quantized_tensor.py` | `InnerTensor` / `QuantizedTensorStorage` | 内部存储 |
| `transformer_engine/pytorch/quantized_tensor.py` | `_SavedQuantizedTensor` / `_SavedTensorRef` | autograd 保存包装 |
| `transformer_engine/pytorch/tensor/__init__.py` | `tensor_cast_func` / `module_cast_func` | `.to()` 的类型转换接管 |

## 参考

- [Transformer Engine 源码仓库](https://github.com/NVIDIA/TransformerEngine)
- [Transformer Engine 源码：transformer_engine/pytorch/quantized_tensor.py](https://github.com/NVIDIA/TransformerEngine/blob/main/transformer_engine/pytorch/quantized_tensor.py)
- [PyTorch 张量子类文档](https://pytorch.org/docs/stable/notes/subclassing.html)
- [PostgreSQL TOAST 文档](https://www.postgresql.org/docs/current/storage-toast.html)

## 与主核 / AI 的关系

Transformer Engine 的量化张量与主核（多模态数据库内核）在「**底层表示变了，但上层看到的接口不能变**」这个问题上同构——**而 PG 的 TOAST 是这个思想最经典的实现**。

**「代理类让量化张量表现得像普通张量」在主核里有极其精确的对应：PostgreSQL 的 TOAST。**

**PG 的一个大字段值可能被压缩、可能被外置到 TOAST 表，**但对 SQL 层来说它仍然是「一个 text 值」**——**`SELECT col` 拿到的内容，不管底层的 `attstorage` 是 `plain` 还是 `extended`**。**「底层表示变化对上层透明」是两边共同的核心纪律**。

**而两边都有一个「逃逸口」**：**TE 的量化张量对 autograd 需要专门的 `_SavedQuantizedTensor` 包装**；**PG 的 TOAST 对某些操作（如 `substring`）有「内联展开」的优化——**不是完全无痕**。

**「量化器与量化张量分离」在主核里有精确对应：PostgreSQL 的类型系统与类型转换函数。** **PG 的 `pg_type` 定义类型，`pg_cast` 定义「怎么从类型 A 转成类型 B」**——**「值」与「转换方法」分开注册**。**TE 的 `Quantizer` 与 `QuantizedTensor` 是同一结构**。

**「缓存 dtype 避免属性查找」在主核里有一个技术上的对照：PostgreSQL 的 `TupleDesc` 的 `natts` 与 `attrs` 缓存。** **PG 在 `RelationGetDescr(rel)` 里缓存元组的列描述**，**避免每次访问都查 catalog**——**「 hot path 上的元数据要缓存」**。

**「只支持连续张量」在主核里有极其精确的对应：PostgreSQL 的 `VARATT_IS_EXTERNAL` 与「只有压缩/外置两种形态」。** **PG 的变长字段不支持「任意分段的存储形态」**——**只有「内联」「压缩」「外置」三种离散形态**。**「用受限的表示集合换简单实现」是两边一致的取舍**。

**「从 C++ 传 stride 避免回调 Python」在主核里有精确对应：PG 的内部函数与 SPI 的边界。** **PG 的核心用 C 写，**SPI（SQL 过程接口）是「进入 SQL 层的昂贵边界」**——**核心代码要尽量减少跨 SPI 的调用**。**TE 的「C++ 不回调 Python 算 stride」是同一纪律在跨语言场景的体现**。

**「TOAST 对优化器完全透明」这个对照值得特别强调**：**PG 的 planner 在做代价估算时，**不需要知道一个值是否被 TOAST 压缩**——**优化器与存储层彻底解耦**。**TE 的量化张量虽然对普通算子透明，**但 autograd 与特定的 kernel 仍需要知道「这是量化的」**——**「透明」是不完全的**。

**这个差距对 agent 系统的启示很具体**：**agent 若用「代理对象」包装底层模型或工具，**理想状态是上层完全不知道代理的存在**；**但现实中总有「必须知道」的组件（缓存、序列化、监控）**——**要把这些「不透明的例外」集中管理**，**而不是散落在各处**。

对 agent 工程最直接的价值有五条。其一，**「代理类让实现变化不影响接口」**：agent 的底层模型切换不该改变上层接口。其二，**「值与转换方法解耦」**：agent 的对象构造与转换要用独立组件。其三，**「hot path 上的元数据要缓存」**：agent 的频繁访问属性要缓存。其四，**「用受限的表示集合换简单实现」**：agent 的简化假设要显式说明。其五，**「不透明的例外要集中管理」**：agent 的代理包装要集中处理例外。**
