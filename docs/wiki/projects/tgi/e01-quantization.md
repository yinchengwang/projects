---
project: tgi
feature: quantization
title: 量化
page_type: feature
schema_version: 1
refs:
  - path: server/text_generation_server/utils/quantization.py
    symbols: [_QuantizerConfig, _FP8QuantizerConfig, get_loader, _get_quantizer_config, _get_config_json]
---
## 一句话职责

识别模型用的是什么量化格式、读出它的量化参数、挑一个能处理它的加载器。

## 机制是什么

**量化是把权重从高精度压成低精度**——**fp16 → int4，显存省 4 倍，速度也快**。

**但「量化」不是一种技术，而是五种**：

1. **GPTQ**（**基于二阶信息的训练后量化**）；
2. **AWQ**（**基于激活分布的量化，**用「重要权重」保护**）；
3. **Marlin**（**针对 GPTQ 权重的高效 kernel**）；
4. **FP8**（**8 位浮点，**NVIDIA Hopper 的原生格式**）；
5. **bitsandbytes**（**动态量化，**运行时算缩放因子**）。

**每种格式的磁盘布局都不同**，**所以「读权重」这件事要按格式分派**。

**第二个要点是「每个模型可能用不同格式，甚至同一模型的不同层用不同格式」**——**这由 `modules_to_not_convert` 表达**（**「这些层不量化，保持原精度」**）。

**第三个要点是「量化配置的读取要有兜底」**——**不同厂商把配置放在不同文件里**。

## 怎么实现的

**`_QuantizerConfig` 是「量化配置」数据类**：

```python
@dataclass
class _QuantizerConfig:
    bits: int
    checkpoint_format: Optional[str]
    desc_act: bool
    groupsize: int
    quant_method: str
    sym: bool
    weight_block_size: Optional[List[int]]
    modules_to_not_convert: List[str]
```

**八个字段各对应一个量化参数**：

- **`bits`**：**位宽**（4 / 8）；
- **`quant_method`**：**方法名**（gptq / awq / fp8 …）；
- **`groupsize`**：**分组量化的大小**（**每 128 个权重共享一组缩放因子**）；
- **`sym`**：**对称量化**（**有无零点**）；
- **`desc_act`**：**「按激活顺序量化」**（**GPTQ 的一种变体，量化顺序依赖激活**）；
- **`checkpoint_format`**：**权重文件的布局格式**；
- **`weight_block_size`**：**块量化的大小**（**MXFP 格式用**）；
- **`modules_to_not_convert`**：**不量化的层名列表**。

**「`modules_to_not_convert` 是「按名字排除」」**——**这意味着「量化粒度是模块级的」**。

**`_FP8QuantizerConfig` 只一个字段**：

```python
@dataclass
class _FP8QuantizerConfig:
    activation_scale_ub: float
```

**「激活缩放的上界」**——**FP8 量化的动态范围由这个值界定**。**「FP8 只需要这一个参数，其他方法需要八个」——这说明不同量化法的配置复杂度差别很大**。

**「TODO: Split this config to have a single config type per quant method」**——**源码里明确写了要拆成「每种方法一个配置类型」**，**但还没做**。**这是一个诚实的 TODO**。

**`_get_config_json` 是「读配置文件」**：

```python
def _get_config_json(model_id: str, revision: Optional[str], filename: str):
    if os.path.exists(os.path.join(model_id)):
        filename = os.path.join(model_id, filename)
    else:
        filename = hf_hub_download(model_id, filename=filename, revision=revision)
    with open(filename, "r") as f:
        return json.load(f)
```

**「先看本地目录有没有，有就读本地，没有就从 Hub 下载」**——**本地路径优先**（**与 [b01](b01-weights.md) 的缓存策略一致**）。

**`_get_quantizer_config` 是「探测量化方法」**——**它的分支顺序很有讲究**：

```python
bits = 4
groupsize = -1
quant_method = "gptq"
checkpoint_format = None
sym = False
desc_act = False
weight_block_size = None
modules_to_not_convert = []

filename = "config.json"
try:
    data = _get_config_json(model_id, revision, filename)
    # FP8 config
    if data["quantization_config"]["quant_method"] == "fbgemm_fp8":
        return _FP8QuantizerConfig(
            activation_scale_ub=data["quantization_config"]["activation_scale_ub"]
        )
    weight_block_size = data["quantization_config"].get("weight_block_size", None)

    if "zero_point" in data["quantization_config"]:
        sym = not data["quantization_config"]["zero_point"]
        quant_method = "awq"
    elif "sym" in data["quantization_config"]:
        sym = data["quantization_config"]["sym"]
    ...
```

**三个关键点**：

1. **「先给一套默认值再按实际覆盖」**——**万一配置文件缺字段也有值可用**；
2. **「FP8 提前返回」**——**它的配置结构完全不同，**不能走通用路径**；
3. **「用『有没有某个键』来推断量化方法」**——**`zero_point` 存在说明是 AWQ（AWQ 用非对称量化有零点，GPTQ 用 `sym` 字段）**。

**第 3 点很巧妙但也很脆**：**「靠字段存在性反推格式」**。**这依赖各量化库写配置时的具体约定**——**一旦某个库改了字段名，探测就会错**。

**注释写得更直接**：

> We should probably do this with Pydantic JSON deserialization, but for now we'll stay close to the old `_set_gptq_params`.

**「我们知道有更好的做法（用 Pydantic 反序列化），但现在先保持与老代码一致」**——**这是一种「先兼容、后重构」的工程表态**。

**「`except Exception:` 后 fallback 到 `quantize_config.json`」**——**配置可能在 `config.json` 里，也可能在 `quantize_config.json` 里**。

**`get_loader` 是「按量化方法选加载器」**——**它会调用 `can_use_gptq_marlin` 判断「GPU 架构能不能用 Marlin kernel」**。

## 关键取舍

**源码事实：** `server/text_generation_server/utils/quantization.py`（221 行）定义 `@dataclass _QuantizerConfig`（字段 `bits` / `checkpoint_format` / `desc_act` / `groupsize` / `quant_method` / `sym` / `weight_block_size` / `modules_to_not_convert`）与 `_FP8QuantizerConfig`（`activation_scale_ub`）；函数 `_get_config_json`（本地路径优先，否则 `hf_hub_download`）/ `_get_quantizer_config` / `get_loader`；注释含「TODO: Split this config to have a single config type per quant method」与「We should probably do this with Pydantic JSON deserialization, but for now we'll stay close to the old _set_gptq_params.」。

**源码事实：** `_get_quantizer_config` 先给默认值（`bits=4`、`groupsize=-1`、`quant_method="gptq"`），读 `config.json` 后若 `quant_method == "fbgemm_fp8"` 直接返回 `_FP8QuantizerConfig`；若 `"zero_point" in quantization_config` 则 `sym = not zero_point` 且 `quant_method = "awq"`，否则若 `"sym" in quantization_config` 则取该值；`except Exception:` 时改读 `quantize_config.json`。

**架构推论：** 「用字段存在性反推量化方法」是**「格式探测」**的经典做法。**它的脆弱性与收益成正比**：**不用读完整 schema 就能判断，但依赖具体约定**。**主核若要支持多种序列化格式，同样会面对「怎么认出用户给的是哪种格式」**。

**架构推论：** 「FP8 提前返回专用配置类型」是**「配置结构不同的分支不能走通用路径」**。**这与主核的「不同模态有不同的元数据布局，不能塞进同一张表」是同一规律**。

**架构推论：** 「先给默认值再按实际覆盖」是**「配置解析的容错底线」**。**外部来源的配置（HF 仓库里的 JSON）不能假设完整**——**用户的模型可能是手工改过的**。

**架构推论：** 「用 Pydantic 会更好，但先保持与老代码一致」是**「重构要排在功能之后」的工程表态**。**这条纪律的价值在于「避免在加新功能的同时改老逻辑，导致 bug 无法定位」**。

**架构推论：** 「`modules_to_not_convert` 按名字排除」是**「粒度是模块级而非张量级」**。**这限制了灵活性，但换来了实现的简单**。

**而有一处主核明显更成熟：「量化要能被验证」。** **TGI 只能相信配置文件里写的量化方法**；**主核若做多模态的量化存储，应该有「读回来验证数值范围」的手段**——**因为量化后的数据在磁盘上无法目视检查**。

对 agent 工程最直接的价值有五条。其一，**「外部配置不能假设完整」**：agent 读用户提供的配置要先给默认值。其二，**「格式探测靠约定，脆弱但省事」**：agent 接多种模型格式时要认清这条路的代价。其三，**「配置结构不同的分支要单独走」**：agent 的多模态元数据不能塞进同一套解析。其四，**「重构排在功能之后」**：agent 加新功能时不要同时改老逻辑。其五，**「压缩后的数据要有验证手段」**：agent 的量化缓存要能自检。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/text_generation_server/utils/quantization.py` | `_QuantizerConfig` | 量化配置数据类（八个参数） |
| `server/text_generation_server/utils/quantization.py` | `_FP8QuantizerConfig` | FP8 专用配置（激活缩放上界） |
| `server/text_generation_server/utils/quantization.py` | `_get_config_json` | 读配置文件（本地优先，否则 Hub 下载） |
| `server/text_generation_server/utils/quantization.py` | `_get_quantizer_config` | 探测量化方法并填参数 |
| `server/text_generation_server/utils/quantization.py` | `get_loader` | 按量化方法选权重加载器 |

## 参考

- [TGI 源码仓库](https://github.com/huggingface/text-generation-inference)
- [TGI 源码：server/text_generation_server/utils/quantization.py](https://github.com/huggingface/text-generation-inference/blob/main/server/text_generation_server/utils/quantization.py)
- [GPTQ 论文（arXiv:2210.17323）](https://arxiv.org/abs/2210.17323)
- [AWQ 论文（arXiv:2306.00978）](https://arxiv.org/abs/2306.00978)

## 与主核 / AI 的关系

TGI 的量化层与主核（多模态数据库内核）在「**数据被压缩存储后，系统怎么知道它是什么、怎么读回来**」这个问题上同构——**而这在数据库里有一个非常成熟的完整答案：TOAST 的压缩与外部存储**。

**「量化配置是一张参数表」在主核里有精确对应：PostgreSQL 的 `pg_attribute.attstorage` 与列压缩。** **PG 的每一列都有 `attstorage`（plain / external / extended / main）**，**决定这一列的值怎么存**——**「同样的逻辑类型，不同的物理表示，各有各的参数」**。**TGI 的 `_QuantizerConfig` 是同一形态**——**只是 PG 是「每列一个存储策略」，TGI 是「每模型一个量化策略」**。

**「不同量化方法用不同配置结构」在主核里有精确对应：PostgreSQL 的 `pg_column_compression()`。** **PG 的一个字段可能「没压缩、压缩了、还外置了」**，**查询 `pg_column_compression()` 能知道实际状态**。**主核的多模态字段也会有同样的多形态问题**——**「一段图像可能是原图、压缩图、量化后的向量」**。

**「用字段存在性反推格式」在主核里有非常有意思的对照：PostgreSQL 的 `pg_type` 与输入函数。** **PG 判断一个值是什么类型，靠的是「类型 OID + 该类型的输入函数」**——**「类型系统是显式的，不靠猜」**。**TGI 的量化探测靠「看配置里有没有某个键」，是更弱的机制**。

**这个对照点出一个重要的设计方向**：**主核的多模态存储若要支持多种编码格式，**「靠字段存在性猜」是脆弱的，**「显式记录编码类型」才可靠**。

**「先给默认值再按实际覆盖」在主核里有精确对应：PostgreSQL 的列默认值与 `ALTER TABLE ADD COLUMN`。** **PG 加一列时，存量行的该列取「默认值」，新行取显式值**——**「先有兜底，再按实际情况覆盖」**。

**「`modules_to_not_convert` 按名字排除」在主核里有精确对应：PostgreSQL 的 `ALTER TABLE ... ALTER COLUMN TYPE` 的例外处理**——**不是所有列都能一起改类型**（**外键列、索引列、被视图引用的列都要排除**）。**「按名字列出例外」是所有「批量改 schema」场景的通用做法**。

**「用 Pydantic 会更好，但先保持与老代码一致」在主核里有精确对应：主核的 `tools/check_deps.sh` 分层门禁。** **主核的做法是「用工具强制约束结构」，而不是靠约定**。**TGI 用 TODO 记着这件事，**主核用脚本强制**——**两种风格，一个更被动一个更主动**。

**而有一处主核明显更成熟：「压缩后的数据要能被验证」。** **PG 有 `pg_checksums` 与 `pg_verify_checksums`**，**能逐页验证数据完整性**——**这在数据被压缩、外置、分段之后尤其重要**。**TGI 的量化权重一旦读错，只能在推理时表现为「输出乱码」，无法定位**。

**更具体的对照是 PG 的 `pg_waldump`**——**能解析 WAL 记录并显示内容**，**「二进制格式也要有可读的检查工具」**。

**「外部配置不能假设完整」在主核里也有对照：PostgreSQL 的 `postgresql.conf` 的容错解析。** **PG 遇到不认识的配置项会警告而不是拒绝启动**（**`unrecognized configuration parameter` 是警告**）——**「外部配置要宽容」**。

对 agent 工程最直接的价值有五条。其一，**「同一逻辑值多种物理表示，各有参数」**：agent 的缓存条目要记录自己的编码方式。其二，**「格式探测靠猜是脆弱的，显式记录才可靠」**：agent 的多模态编码要显式存类型。其三，**「外部配置要宽容，先给默认值」**：agent 读用户配置要先有兜底。其四，**「按名字列出例外」**：agent 的批量改配置要能排除特例。其五，**「压缩后的数据要有验证工具」**：agent 的量化缓存要能自检与排查。
