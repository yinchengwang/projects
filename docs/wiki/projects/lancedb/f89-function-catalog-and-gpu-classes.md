---
project: lancedb
feature: function-catalog-and-gpu-classes
title: "Function 目录与 GPU 类别：不可变版本、绑定字段与可用部署配置"
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/function.rs
    symbols: [FunctionRegistrationRequest, FunctionVersion, FunctionVersionRef, FunctionApplication, FunctionApplication, FunctionArtifactRequest, FunctionImage, GpuClass, validate_gpu_class_name, GPU_CLASS_NAME_ERROR, validate_batch_size_value, validate_max_concurrency_value, validate_row_timeout_value, resolved_environments]
  - path: rust/lancedb/src/connection.rs
    symbols: [create_function_async, get_function, get_function_latest, list_functions, drop_function, list_gpu_classes]
  - path: rust/lancedb/src/remote/sql/function.rs
    symbols: [register_function, describe_function, list_functions, drop_function_outcome, with_catalog_pairing, DropFunctionOutcome]
  - path: rust/lancedb/src/remote/db.rs
    symbols: [create_function_async, get_function, get_function_latest, list_functions, drop_function, list_gpu_classes]
---

# Function 目录与 GPU 类别

## 先讲个场景

团队把一段运行在检索数据上的 Python 处理逻辑交给服务执行，希望结果与具体的源代码、依赖和模型快照一起保存。一次已登记的配置日后仍应可追溯，而不是被下一个修正版本默默覆盖。服务把这样的计算单元命名为 Function；版本用服务分配的标识，定义里附签名、运行时和引用的资源。客户端会为发布版本等待构建结果，在调用前用它绑定到一个明确版本，并核查本次准备申请的 GPU 配额是否符合当前服务允许的类型。

这页关注的是目录中的对象和资源声明，不把它当成已运行的结果。可配置的硬件、当前空闲容量、客户端字段和服务实际批准的预算属于不同层次。还有一个不能只看不可变标签得出的结论：版本文字固定，但在执行时解析的 Secret 可以轮换，所以外部服务和每次输出并不因此被保证静止。

## 一句话职责

远端 Function 目录按名称、namespace 和版本号保存注册请求生成的可执行版本；`FunctionVersionRef` 固定引用具体版本，`FunctionRegistrationRequest` 将源代码制品、签名、运行时、资源预算与秘密引用一起送交。GPU 类别通过服务列举得到名称和每个配置的硬件与限额，作为注册或某次执行的选项。

## 机制是什么

### 同一逻辑名称可以有多个不可变版本

<figure class="wiki-viz" data-viz="lancedb-g71-func-version-history" data-kind="flow-chart" data-title="Function 版本：新注册形成另一版本，引用保持旧版本标识"></figure>

`FunctionVersion` 是某个服务对象的一个版本，其身份由 `name`、`namespace_path` 和 `version` 共同说明。版本字段在反序列化时必须是规范的正整数十进制串，不以新注册覆盖上一版本的源制品，而得到另一个版本记录。`get_function` 根据明确版本查单条；`get_function_latest` 是读出时点的最新快照，后来发布另一个版本不会改变已经拿到的 `FunctionVersion` 对象。`list_functions` 取该范围全部已发布版本，按函数名、数值版本排序。

这是目录查询的对象模型，不是每次运行一个 Python 函数就写一份目录。成功执行可能产出 Arrow 行、失败和重试记录等另建状态；本页不把那种结果写回源版本。`FunctionVersionRef` 可以直接存进应用配置，包含名称、namespace、object_id、location、version 与 image manifest digest；它把对象目录身份和图像摘要分开，所以用户修改显示名字或管理别名不自动改变应执行的字节制品。

### 创建成功的 Job 与已经构造的请求不同

<figure class="wiki-viz" data-viz="lancedb-g71-func-register-request" data-kind="flow-chart" data-title="发布管线：客户端验证与提交、服务侧构建、完成制品登记"></figure>

`create_function_async` 接收 `FunctionRegistrationRequest` 并发一个带 `FunctionVersion` 结果的 Job。不是局部函数返回一个版本号就代表后台构建成功。服务侧的构建过程会生成规范 OCI 镜像并登记完成品，等 Job 的终态产出 `FunctionVersion`。注册接口标注远程专用，嵌入数据库该操作默认不支持；Function 目录不是目标库表，登记也不需要经过当前表版本。

`exist_ok` 请求的是不因同名已有版本而再登记，语义是保留既有版本，而不是让服务覆盖其制品或回退为普通函数。为了维持版本唯一性，不应用客户端侧重试新请求模拟发布成功。创建请求可带刷新环境锁选项，但 typed Rust 注册拒绝 `runtime.environment.build` 中非空字段：外部服务可能提供更宽的协议，不能借此扩大这个客户端校验。

### 版本内容包括代码、镜像和观测到的环境

<figure class="wiki-viz" data-viz="lancedb-g71-func-artifact-layers" data-kind="arch-layers" data-title="源码、环境、镜像和服务测量是不同对象"></figure>

`FunctionArtifactRequest` 用于创建，由 `kind`、`digest`、`entrypoint`、`content` 和适配器 `PythonAdapterSpec` 组成。源代码内容以 `encoding: base64` 与 data 给出；源码摘要和镜像 digest 含义不同。版本上的 `FunctionImage` 通过 `manifest_digest`、`descriptor`、`source` 与所列 `models` 说明完成后的镜像，它独立于目录名称。源码摘要不包括系统依赖、环境变量、Python 版本和 GPU 参数，所以仅凭源码摘要相等不足以确定可复用另一个镜像。

注册时 runtime 是请求规格，版本返回中 `runtime` 是保存后的规格供查看；`resolved_environment` 是服务测得实际安装的包，`resolved_environments` 对多平台镜像以 OCI `os/architecture` 分项。未测量平台缺少项，不等于空环境；空列表可能是真实测得没有依赖。返回版本附带的安装环境是在镜像建成后测得的，SDK 不对安装包策略重新推导。所以发布完成、镜像摘要匹配和某个平台的环境恰好满足运行要求三者要分别核实。所列模型进入不可变镜像对象，不能把哈希改成另一模型内容或假定重新下载就拥有原快照。

## 数据结构长什么样

### 请求字段与执行控件

`FunctionRegistrationRequest` 在 JSON 中确实有 `name`、`artifact`、`signature`、`runtime`，加上可选 `exist_ok`、`refresh_lock`、`batch_size`、`max_concurrency`、`total_cpu_millis`、`total_memory_bytes`、`total_gpu_count`、`row_timeout_seconds`、`retry_policy`、`secret_bindings`、`models`。其中秘密绑定是 `SecretBinding` 的名称引用，值不是在注册 JSON 里直接放入 API 密钥。`signature` 描述输入/输出的类型关系；`FunctionArtifactRequest` 的 source data 与 `models` 是制品/上下文资料，不是一次函数调用的实参。

`PythonRuntimeSpec::PythonV2` 明确带有 `gpu_class` 与 `gpus_per_worker`；`Unrecognized` 仅报告新类型的名称，没有可用来判定的运行参数。运行时 `requires_gpu` 是版本类型上的判断，不是服务已分配 GPU 的凭证，实际设备是否空闲仍看类别与调度条件。

`batch_size` 表示一次可调用批默认的最大行数，执行器可取更少行；`max_concurrency` 是每次逻辑执行中允许的并发用户代码调用上限。`total_cpu_millis` 是一个执行的总 CPU 配额，`total_memory_bytes` 是总内存配额，`total_gpu_count` 是跨一次执行工作者的 GPU 总量，与单工作者可请求设备数分开看。预算为 `None` 时表示没在请求中给出值，调用器不能据缺省值为 0。验证代码对 CPU 与内存的显式零值直接拒绝，batch、并发必须至少为 1。`row_timeout_seconds` 必须是正的有限值，只规范每次 Python 调用，不控制 Function 初始化时间。

### 版本观察面与精确引用

`FunctionVersion` 可用读取器取得名字与命名空间、`object_id`、`location`、字符串 `version`、`created_at_millis`、元数据映射、disabled 标志及运行参数。`requested_index_url` 读取的是请求保存的主包索引；订阅额外索引、其他来源和服务默认设置时，缺失主索引仍可能需要这些上下文。多架构 `resolved_environments` 是字典，未知条目不能补齐成统一平台声明。`reference` 会把对象身份、路径与 `image.manifest_digest` 收进 `FunctionVersionRef`；`FunctionApplication` 持有此精确引用以及输入接口名称、输出声明和可选初始化值。后者是在列上应用某版而不是该版目录的别名。

### GPU 类别与目录不是等价的资源表

`GpuClass` 的 `name` 是注册/刷新选项中的稳定类名，`resource_name` 是 Kubernetes 请求的扩展资源名，`gpu_model` 是运维配置的展示模型。类名验证器允许最多 63 个小写英文字母、数字、连字符，禁用首尾横线和空名。类的定义还包括单个 GPU 可用量、`max_gpu_count_per_worker`、每工作者 CPU 额度、内存额度、临时存储额度，这些均为可选。`list_gpu_classes` 从服务列表得到配置，不会根据客户端显卡或 GPU 型号字符串拼接一类别；未知类别也不该套一个假上限。目录中的资源约束是注册时声明的和设备配置有自己的分界，目录读出不代表当前集群一定有未占用的卡。

## 怎么实现的

### Python 运行时与 GPU 的请求

`create_function_async` 在 Connection 将请求和 namespace 传给数据库；`RemoteDatabase` 再调用已配置 SQL 客户端的 `register_function`。`register_function` 对请求调用 `validate`，验证函数名及路径，构造 `CREATE FUNCTION [IF NOT EXISTS] <name> FROM <json-literal>`。JSON 中移去已经体现在 SQL 名称或关键字里的 name 和 exist_ok，余下的注册规格作为字符串文字传给服务。提交标记为 `SqlSubmission::FunctionRegistration`，结果解析成 `Job<FunctionVersion>`。

这一阶段客户端做的是形状/标量校验与提交，并不在本地跑用户 Python，也不把各个秘密实际解析出来。查询是否已被服务接纳、构建是否已成功应通过 job 状态和描述结果确认。提交时的约束与返回体的类型解析也在两端，防止带着新字段但老服务不识别时模型被错误解释。

### 查询单版、最新快照与列举

`get_function(name, version, namespace_path)` 走 `describe_function`，发 `DESCRIBE FUNCTION <name> WITH (version = <version>) FORMAT JSON`。`get_function_latest` 不发版本子句，仍让服务挑出恰好一个当时的版本文档并解析。这是解析时点，返回的不可变对象不会自动把字串改成新版本号；后续该函数发布别的版，使用者手中旧的 `FunctionVersion` 仍对应旧版。`list_functions` 通过分页的 `SHOW FUNCTIONS HISTORY` 得到每条 definition 列，反序列化为 `FunctionVersion`。它只覆盖指定的范围，不递归替调用者遍历子命名空间；版本名更大并不等于能够自动当作最新可见版本。

`with_catalog_pairing` 专门看某些带 `unexpected trailing input after the statement` 的 `InvalidArgument`：没有资源/协议错误码时，这条附带的语法诊断可能意味着 SQL 客户端版本与其 Enterprise 服务配对不一致，错误说明会提示查看配对建议。该函数不识别服务 build，也不能将权限不足或格式 JSON 解码失败统一改述为升级提示。兼容性失败要按原消息保留请求上下文，不能靠换一个未支持的方法重放。

### 删除版本和守护名称

`drop_function` 返回布尔：请求的版本存在并移除时为真，同名完全缺失或版本已删除时可为假。一个未在该名称下发布过的版本不应被当作正常的重复删除；它不被归成 false，而由服务或对应校验报错。删除并非操作整个逻辑函数名字下的全部版本，因 sibling 版本继续保存。只有删除最后可见的版本时才释放名字并安排对象存储清理；不能用某目录没有显示某版就推断所有图像及依赖都已清除。

SQL 客户端内部先读 `DROP FUNCTION IF EXISTS ... WITH (version = ...)` 的 `DropFunctionOutcome.dropped`，它必须是 `"dropped"` 或 `"not_found"` 的一行状态，同时查可选的 warnings 列表。旧保留接口的 bool 丢掉建议信息，底层保留而不是把警告吞进结果里。公共 `drop_function` 等待对象作业，等完再给布尔；`drop_function_async` 继续交给用户保存 Job。中止一次等待不等于反转远端已发生的目录变更。此实现与已存在的授权记录分开，删除版本本身并不自动删掉别处对这些版本的使用引用。

### 执行资源声明和带版本的初始化

`FunctionRetryPolicy` 是注册时可指定的失败重试策略，属于执行行为选项，与调度器是否重投提交没有同一保证。`row_timeout_seconds` 的验证是正有限，不保证单个调用在期限内被调度或结果一定在既定时刻被观察。`FunctionApplication` 带有具体引用和输入/输出声明，初始化字段随后由服务对照已知初始化 schema 验证并保存 Arrow 行，JSON 字段只是传输前置；稍后注册的浮点初始化值可以出现，早期通用参数值却做了另一个约束。不要把两种脚标对应的数据都当注册时固定字面的输入。

`SecretBinding` 引用名不作为 secret 值发出；服务在实际执行时解析所绑定的 Secret，轮换该对象里的内容会改变相同 Function 版本的运行环境。`FunctionVersion` 的 `reference` 有固定 `manifest_digest`，虽然版本身份和镜像制品保持引用，但可变的秘密值不因此快照化。多架构环境中，以 `resolved_environments` 的平台键和对应的实际包列表为准；源码得复制并不允许忽略某项构建配置，GPU 需符合可列举的类别和调度条件。`models` 快照声明也不应被理解成可绕过 Secret 配置和授权策略。

### GPU 类别列举与未知能力

`RemoteDatabase::list_gpu_classes` 请求服务提供配置列表，SQL 客户端中注册和描述对并行服务器版本做具体的错误配对提示，而无配置或不支持时以 `NotSupported` 返回。`GpuClass` 的 `gpu_class`/每工作者上限等属性声明只由服务枚举，客户端 `validate_gpu_class_name` 是名称形状校验。真正的部署是否超额交由服务及运行环境的配额约束。`list_gpu_classes` 的成功填出配置不代表可运行任意大模型或卡数量；实际作业可能在调度/请求资源阶段才因环境拒绝，这是另一个阶段。

### 持久身份与制品回读的区别

客户端只要求不下载镜像也能读取目录身份与元数据，源码与环境的摘要不替代实际制品，服务通过 `FunctionVersion` 返回 manifest digest 和可读摘要；客户端比较 source digest 只能证明源码相等。镜像独立于目录名，多平台实际包版本也无须一致，所以回读数据使用 `resolved_environments` 按平台而不是把所有包合成一个公共环境。字段的明示 None 与 unknown 都有用途：预算未声明不强制是 0，`disabled` 是版本状态并非调用执行中只经过某个检查的推论。应用应同时保存精确版本引用和产生结果的任务/运行边界。

## 一次操作里数据怎么变

先有一个已存在的函数 `score` 版本 v1。它的请求包含源码 artifact 摘要、runtime 和可选的 GPU 预算，经服务构建，目录返回任务结果的 `FunctionVersion`。应用把 v1 具体 `name + namespace + object_id + version + manifest_digest` 存起来。早先取到的 `get_function_latest` 返回值也是当时那一份 v1，不会随着后来的 v2 一起改变。；接下来发布新源码的 v2，这既不改 v1 的镜像 digest，也不会让先前手里那一份值变成 v2。列举可以同时露出 v1、v2，服务还是会按实际来源与版本对二者独立查询。

如新增请求尝试发布另一个 v1，已被占用的编号不会又被写入一条同名版本。请求的 `exist_ok` 与默认错误策略决定保留还是拒绝，不能为了发布新配置而把它当作可按任意参数覆盖的命令。列举的数值顺序不保证一次成功发布就是全局最新；get_latest 另有服务解析时点。

执行某列时绑定 v1，指定相应初始化字段和服务可用预算。服务会解析 Secret 并在运行中记录可见环境。若最终决定删除 v1，同一函数名下的其他版本和引用仍需专门处理；只有删掉最后可见版才释放纪念名称并触发清理。另一运行曾发出过结果并不证明目录仍留着这个版本，也不说明物理删除已完成。查询、调用和生命周期结果均应保留任务或运行标识。

执行某列时绑定 v1，指定输入输出逻辑、初始化项和可用的这次预算。服务解析的密钥在调用时取当前值。日志可能说明 v1 的同一对象却出现不同鉴权值；这类变化未改写 v1 版本字段。对感知到的环境问题应引用运行记录的代码/依赖平台和实际镜像 digest，而不是只给函数名称。如果一次操作只删掉 v1，它不替换或抹去同一名称的其他版本；保留着 v2 时，名称并未因删除一条旧版而释放。成功删掉最后版本还只是登记层结果，底层对象清理在其后推进。

## 关键取舍

- **不可变版本，换可回溯定位。** 修改需要新制品及对应版本记录，保留来源、运行环境和 GPU 设置；先前的函数应用和查询能保持精确身份。但环境或 Secret 内容可更新，版本名称与摘要不能替代执行观测与稳定性声明。
- **精确引用或最新快照分开，换可控集成。** `get_latest` 适合查询当下应选用的可用最新版，明确发布和审计保存精确 `FunctionVersionRef`。二者读写时点不同，不能把 list 内更靠后的版本或历史对象隐式变为最新。
- **列举类别，换可配置参数说明。** 运维可提供明确 GPU 名称、资源类和容量，客户端按名申请并检查格式，同时让服务检验真实可调度性；不靠固定 SKU 表假定 GPU 型号。不同环境有不同属或部分配置缺失时，客户端不自行拼补。

## 边界与常见误解

- **“发布 job 返回了就代表可执行，或删一个版等于删函数。”** 等 Job 才能获得构件登记结果；目录中有版本不代表平台已成功调度，也不能全部按 CPU 执行。删除是逐版本处理，最后一项删除才释放名字，触发清理并不等价于物理字节已经释放。
- **“源码摘要相等可以照搬旧镜像，runtime 字段就是实测安装包。”** `source_digest` 不覆盖依赖、环境、Python 版本和硬件；`runtime` 是保存的规格，只有按平台测得的 resolved 字段描述观测环境。缺少平台测量不能按空依赖处理，也只查匹配的版本和平台。
- **“本地 `GpuClass` 名字对得上就能任意请求卡，零预算总是省略。”** GPU 类需由服务列举/配置，类名合法性不提供部署能力，预算 None 与数值 0 不同。验证拒绝零 CPU、内存与无效并发/批量，但实际分配、超额和命名平台执行还涉及远端约束。
- **“同一 version 就代表一切固定，密钥轮转也只影响另外的对象。”** 版本标识及镜像制品固定，秘密绑定在执行时解析当前凭证，轮换改变同版本使用时能取到的内容。结果是否稳定还要看声明与执行。

## 源码落点

- `rust/lancedb/src/function.rs`：`FunctionRegistrationRequest`、`FunctionVersion`、`FunctionVersionRef`、`FunctionApplication`、`FunctionArtifactRequest`、`FunctionImage`、`GpuClass` 与验证器。
- `rust/lancedb/src/connection.rs`：`create_function_async`、`get_function`、`get_function_latest`、`list_functions`、`drop_function` 和 `list_gpu_classes`。
- `rust/lancedb/src/remote/sql/function.rs`：`register_function`、`describe_function`、`list_functions`、`drop_function_outcome`、`with_catalog_pairing`。
- `rust/lancedb/src/remote/db.rs`：远端入口、分页与错误响应、删除任务结果和 GPU 配置读取。

## 参考

- [LanceDB Function 目录模型](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/function.rs)：组件结构、版本、资源和服务端环境测量。
- [LanceDB Function SQL 适配](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/remote/sql/function.rs)：注册、查询、列举和删除的具体操作。
- [LanceDB 远端数据库调用](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/remote/db.rs)：目录与 GPU 类别的远程边界。

## 与主核 / AI 的关系

模型推理或重排等处理可以被包成服务目录的精确版本，便于把结果归因到对应代码、模型快照和硬件配置；可检索的上下文不应误以为是恒定不变的函数语义。模型目录管理不等于数据库向量表检索，也不保证每次执行同结果；引用 Secrets 的动态性和 jobs 的延迟应在应用重试、溯源和内容再生成中设计。
