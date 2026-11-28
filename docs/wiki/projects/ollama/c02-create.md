---
project: ollama
feature: create
title: 模型创建
page_type: feature
schema_version: 1
refs:
  - path: server/create.go
    symbols: [CreateHandler, manifestListRequestError]
  - path: server/create_split_gguf.go
    symbols: [modelLayer]
---
## 一句话职责

把用户手里的东西变成一个可运行的模型：从 Modelfile、从 GGUF、从 safetensors——都归一成「清单 + 层」。

## 机制是什么

**「模型创建」是 ollama 最能体现「产品化」的一环**——**因为它让用户不必自己准备 GGUF**。

**三种输入来源**：

1. **Modelfile**：**ollama 自己的声明式格式**——**`FROM llama3`、`PARAMETER temperature 0.7`、`SYSTEM 你是一个助手`**；
2. **GGUF 文件**：**llama.cpp 的格式**——**已经是 ollama 的内部格式了，只需要登记**；
3. **safetensors 目录**：**Hugging Face 的格式**——**要转成 GGUF**。

**「从 safetensors 转」是最重的一条路**——**因为 safetensors 是「每个张量一个文件」的格式，而 GGUF 是「一个文件里装所有层」**。**这个转换要重新组织布局、量化、计算哈希**。

**第二个难点是「模型能力（capabilities）的推导」。** **一个模型是否支持工具调用、是否支持推理（thinking）、是否支持嵌入——这些不是文件里直接写的，是从模型架构推导出来的**。

**「从 Modelfile 创建」还有个更微妙的问题：Modelfile 里可以引用基础模型并修改参数**，**所以「创建」实际上是「派生」**——**新模型与基础模型共享大部分层**。

## 怎么实现的

**`server/create.go` 共 1291 行**，**核心函数**：

- **`CreateHandler`**：**HTTP 处理器**；
- **`createModel`**：**从 Modelfile 创建**；
- **`convertModelFromFiles`**：**从文件（GGUF / safetensors）转换**；
- **`convertModelFromFilesWithMediaType`**：**带媒体类型的转换**（**多模态模型的 projector 要单独处理**）；
- **`convertDraftModelFromFiles`**：**从文件创建 draft 模型**（**投机解码用**）；
- **`createConfigLayer`**：**创建配置层**——**把 `PARAMETER` 写成一个层**；
- **`detectModelTypeFromFile` / `detectModelTypeFromFiles`**：**探测模型类型**；
- **`createSafetensorsModel`**：**从 safetensors 创建**；
- **`ggufLayersWithMediaType`**：**带媒体类型的 GGUF 层**；
- **`isProjectorGGUF`**：**判断是不是 projector（多模态适配器）**；
- **`isSafetensorsMetadataFile`**：**判断是不是 safetensors 的元数据文件**；
- **`joinNonEmpty`**：**把非空片段拼起来**；
- **`linkOrCopyFile`**：**链结或复制文件**（**大文件优先硬链结以省空间**）。

**「`capabilitiesFromInfo` 与 `capabilitiesValue`」揭示了「能力」的实现方式**：

```go
func capabilitiesFromInfo(info capabilitiesInfo) []capability
func capabilitiesValue(caps []capability) int
```

**「能力用位值编码」**——**这样能力集可以作为一个整数传递与比较**。**这与 llama.cpp 的 `TENSOR_*` 标志位、lmdeploy 的能力位是同一手法**。

**「`manifestListRequestError` 与 `newManifestListRequestError`」是「请求错误类型」**——**又一个专门的错误类型**，**让上层能区分「请求本身不合法」与「创建过程失败」**。

**「`manifestListChildSignature` 与 `newManifestListChildSignature`」**——**「清单的子项签名」**。**这说明清单本身是有结构的（有子项），而每个子项有签名**——**签名用来判断「子项是否变了」**。

**「`manifestListChildCapabilities`」**——**子项的能力**。

**`dtypeClass` 是「数据类型分类」**——**safetensors 转 GGUF 时要决定每个张量的目标类型**（**fp16 / bf16 / f32 / 量化类型**）。

**`nonZeroInt` / `maxCreateInfoInt` 是「参数解析的辅助」**。

**`server/create_split_gguf.go` 里的 `modelLayer`**——**「模型的层」**。**这个文件专门处理「拆分 GGUF」**——**一个大 GGUF 可以拆成多个层**（**这与内容寻址的层模型配合**）。

**「`linkOrCopyFile`」这个函数名值得注意**——**「链结或复制」**。**ollama 的层是文件**，**同一份数据被多个模型引用时，**「硬链结」可以让磁盘上只有一份**。**这是内容寻址之外的第一层去重手段**（**因为相同 hash 的层本来就只有一份，但不同 hash 的相同内容还是会重复**）。

## 关键取舍

**源码事实：** `server/create.go` 共 1291 行；函数含 `CreateHandler` / `createModel` / `convertModelFromFiles` / `convertModelFromFilesWithMediaType` / `convertDraftModelFromFiles` / `createConfigLayer` / `createManifestList` / `createSafetensorsModel` / `detectModelTypeFromFile` / `detectModelTypeFromFiles` / `ggufLayersWithMediaType` / `isProjectorGGUF` / `isSafetensorsMetadataFile` / `joinNonEmpty` / `linkOrCopyFile` / `capabilitiesFromInfo` / `capabilitiesValue` / `manifestListChildCapabilities` / `dtypeClass`；类型含 `manifestListRequestError` / `manifestListChildSignature` / `createSafetensorsErrorResponse`。

**源码事实：** `server/create_split_gguf.go` 定义 `modelLayer`；存在 `newManifestListRequestError` / `newManifestListChildSignature` / `nonZeroInt` / `maxCreateInfoInt`。

**架构推论：** 「从 Modelfile 创建其实是派生」揭示了**「声明式配置 = 对基础模型的覆盖」**这一产品哲学。**这与 Docker 的 `FROM` + `RUN` + `ENV` 是同一模型**——**「配置是叠加在基础上的层」**。**主核若做「模型注册」，也可照此设计**。

**架构推论：** 「能力用位值编码」是**「能力集要能紧凑传递与快速比较」**的考虑。**如果用 `[]string`，每次比较都要逐个比字符串**。**位值编码让能力比较变成整数比较**。**这与 llama.cpp 的标志位、sglang 的 capability bits 是同一手法**。

**架构推论：** 「子项签名」揭示了**「清单是有层级的，且层级内的变化要可检测」**。**这是增量更新的基础**——**「哪一层变了」比「清单变了」更有用**。**这与主核的「页级 checksum」与「文件级 checksum」是同一思路**。

**架构推论：** 「链结或复制」的二选一揭示了**「物理去重可以在逻辑去重之外再做一层」**。**内容寻址保证「相同 hash 只有一份」，但「不同 hash 的相同内容」（比如同一模型的不同量化版本里的公共部分）仍会重复**。**硬链结是零成本的补充**——**代价是「删除时要小心引用计数」**。

**架构推论：** 「safetensors → GGUF 的转换是重活」揭示了**「格式转换的成本取决于布局差异有多大」**。**safetensors 是「一文件一张量」，GGUF 是「一文件所有层 + 元信息」**——**这个差异比「同格式不同量化」大得多**。

**架构推论：** 「专门的请求错误类型」是**「区分『用户的输入不对』与『系统出问题了』」**的纪律。**这在 API 层极重要**——**前者返回 400，后者返回 500**。**这与主核的「SQL 语法错误 vs 内部错误」是同一分类**。

对 agent 工程最直接的价值有五条。其一，**「声明式配置 = 对基础模型的覆盖」**：agent 的技能定义该用这种叠加模型。其二，**「能力用位值编码」**：agent 的能力集要能紧凑传递与快速比较。其三，**「子项签名支撑增量更新」**：agent 的技能包要能检测哪一项变了。其四，**「链结做第二层去重」**：agent 的存储可以再省一层空间。其五，**「区分用户输入错误与系统错误」**：agent 的 API 要分开报。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/create.go` | `CreateHandler` | 模型创建的 HTTP 处理器 |
| `server/create.go` | `createModel` | 从 Modelfile 创建（派生） |
| `server/create.go` | `convertModelFromFiles` | 从文件转换（GGUF / safetensors） |
| `server/create.go` | `convertModelFromFilesWithMediaType` | 带媒体类型（多模态 projector） |
| `server/create.go` | `createSafetensorsModel` | 从 safetensors 创建 |
| `server/create.go` | `createConfigLayer` | 把 PARAMETER 写成配置层 |
| `server/create.go` | `detectModelTypeFromFile` / `_FromFiles` | 探测模型类型 |
| `server/create.go` | `capabilitiesFromInfo` / `capabilitiesValue` | 能力位值的编码与解码 |
| `server/create.go` | `manifestListRequestError` | 请求不合法的错误类型 |
| `server/create.go` | `manifestListChildSignature` | 清单子项签名（判断变化） |
| `server/create.go` | `linkOrCopyFile` | 链结或复制（大文件优先链结） |
| `server/create.go` | `dtypeClass` | safetensors 张量的目标类型分类 |
| `server/create_split_gguf.go` | `modelLayer` | 拆分 GGUF 时的层 |

## 参考

- [ollama 源码仓库](https://github.com/ollama/ollama)
- [ollama 源码：server/create.go](https://github.com/ollama/ollama/blob/main/server/create.go)
- [ollama 文档：Modelfile 参考](https://github.com/ollama/ollama/blob/main/docs/modelfile.md)
- [safetensors 格式规范](https://github.com/huggingface/safetensors)

## 与主核 / AI 的关系

ollama 的模型创建与主核（多模态数据库内核）的 **`CREATE TABLE` / `CREATE INDEX` / 扩展安装**在「**如何把用户手里的东西变成系统里的对象**」这个问题上同构——**而且两边都要处理「声明式配置 vs 现成文件」的双重来源**。

**「从 Modelfile 创建其实是派生」在主核里有精确对应：PostgreSQL 的表继承与模板数据库。** **PG 的 `CREATE TABLE child () INHERITS (parent)`**——**子表继承父表的结构与数据**；**`CREATE DATABASE t TEMPLATE base`**——**新库从模板库复制**。**这与「基于基础模型加参数派生出新模型」是同一形态**。

**更贴近的对照是 PG 的扩展（extension）机制**：**`CREATE EXTENSION` 会把一个「声明式的对象定义」（控制文件）实例化成系统里的实际对象**。**Modelfile 就是 ollama 的控制文件**。

**「能力用位值编码」在主核里有非常成熟的对应：PostgreSQL 的 `aclitem` 与权限位。** **PG 的权限是 `ACL_INSERT` / `ACL_SELECT` 等一组位常量**——**「一组独立的能力用位表示」**。**这与 llama.cpp 的 `TENSOR_*` 标志、sglang 的 capability bits 是同一手法**。

**「子项签名支撑增量更新」在主核里有精确对应：页级 checksum。** **PostgreSQL 的每个页有 `pd_checksum`，`pg_verify_checksums` 能逐页验证**——**「子项有签名，就能定位到「哪一项坏了」」**。**ollama 的 `manifestListChildSignature` 是同一思路**——**只是签名的对象是「层的清单」而不是「页」**。

**「链结做第二层去重」在主核里有精确对应：表空间的复用与硬链结。** **PostgreSQL 的 `CREATE TABLESPACE ... LOCATION` 可以指向已有目录**；**而 `ALTER DATABASE ... SET TABLESPACE` 与 `pg_basebackup` 的增量同步都靠「相同文件不重复拷贝」**。**「物理层去重独立于逻辑层去重」在两边都成立**。

**「safetensors → GGUF 转换是重活」在主核里对应「外部格式导入」。** **PostgreSQL 的 `COPY FROM PROGRAM` 与 `\copy` 从 CSV 导入是轻量的**（**因为 CSV 与表结构对齐**），**但从另一个数据库导出的 dump 再导入是重的**（**因为要重建整个对象图与依赖顺序**）。**「格式差异越大，转换越重」是一条普遍规律**。

**「区分用户输入错误与系统错误」在主核里有教科书级的对应。** **PostgreSQL 有 5 个 SQLSTATE 类别**——**`22xxx`（数据异常）、`23xxx`（完整性约束违反）、`25xxx`（事务状态非法）、`28xxx`（授权失败）、`40xxx`（事务回滚）**。**每一类对应不同的处置方式**。**ollama 的 `manifestListRequestError` 是这条纪律的简化版**。

**而有一处 ollama 明显更简洁：「模型创建只有一条路径，没有权限模型」。** **PostgreSQL 的 `CREATE` 要检查权限、要分配 OID、要写系统表、要处理并发创建**；**ollama 的 `createModel` 只是「组装清单 + 落层」**。**这个差距来自两者的定位**：**数据库是「多租户的服务」，ollama 是「单机的工具」**。

**「探测模型类型」在主核里对应 `CREATE TABLE` 的类型解析。** **PG 要从字符串解析出类型名、解析精度与时区修饰**（`numeric(10,2)`、`timestamp with time zone`）——**「输入是一段文本，输出是一个确定的类型」**。**ollama 的 `detectModelTypeFromFile` 是同一形态**。

对 agent 工程最直接的价值有五条。其一，**「声明式配置 = 对基础模型的覆盖」**：agent 的技能定义该用这种叠加模型。其二，**「能力用位值编码」**：agent 的能力集要能紧凑传递与快速比较。其三，**「子项签名支撑增量更新」**：agent 的技能包要能检测哪一项变了。其四，**「链结做第二层去重」**：agent 的存储可以再省一层空间。其五，**「区分用户输入错误与系统错误」**：agent 的 API 要分开报，且要能据此决定是否可重试。
