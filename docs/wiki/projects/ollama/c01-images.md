---
project: ollama
feature: images
title: 模型注册表与分层
page_type: feature
schema_version: 1
refs:
  - path: server/images.go
    symbols: [GetModel, Manifest, registryOptions]
  - path: server/images.go
    symbols: [templateCapabilitySource]
  - path: server/model_caches.go
    symbols: [modelCaches]
---
## 一句话职责

管模型的存储与共享：一个模型是「一份清单 + 若干层」，相同的层在不同模型之间共用一份。

## 机制是什么

**ollama 的模型存储借鉴了 Docker 镜像的分层思想**，**这是它与「每个模型一个文件」的做法最大的区别**。

**具体说：一个模型由三部分组成**：

1. **Manifest（清单）**：**描述「这个模型由哪些层组成、各层是什么角色」**——**它不含任何实际数据**；
2. **Layers（层）**：**实际的数据**——**权重、词表、模板、投影器（projector）**；
3. **配置**：**运行参数**（温度、上下文长度等）。

**层的关键性质是「内容寻址 + 跨模型共享」**：

- **内容寻址**：**层的名字是它内容的哈希**（`GetSHA256Digest`）——**同样的内容在磁盘上只有一份**；
- **跨模型共享**：**两个模型如果用同一个基座，它们的基座层是同一份**。

**这带来两个直接的产品价值**：

**其一，「拉一个 7B 模型只下载它多出来的那部分」。** **如果基座已经在了，就只下增量**。

**其二，「磁盘占用远小于模型大小之和」。** **用户装 10 个模型，如果它们共用一个 4B 基座，实际占用远小于 10 倍**。

**第三个机制是「模型解析（resolution）」**：**用户输入 `llama3` 可能对应多个具体版本**（不同量化、不同参数集），**系统要按规则挑一个**。

## 怎么实现的

**`server/images.go` 共 1888 行**，**核心函数**：

- **`GetModel`**：**按名字解析出模型**——**这是最核心的入口**；
- **`GetModelForRunner`**：**为特定 runner 解析模型**（不同 runner 可能要不同的变体）；
- **`CopyModel`**：**复制模型**（用于创建新模型的起点）；
- **`PushModel` / `PullModel`**：**推拉模型**（与远端 registry 交互）；
- **`PruneLayers`**：**清理未被任何 manifest 引用的层**——**这是 GC**；
- **`GetSHA256Digest`**：**算内容哈希**。

**`Manifest` 是「模型清单」**——**它引用一组层，每层有 digest（哈希）与大小**。

**`registryOptions` 是「registry 的选项」**——**决定去哪里拉取**（官方源还是自建源）。

**`templateCapabilitySource` 是「模板能力的来源」**——**这揭示了一个细节：模型的 chat 模板可能来自多个地方**：

- **模型仓库自带的模板**；
- **ollama 内置的模板**；
- **用户通过 Modelfile 指定的模板**。

**「能力来源」被显式建模**，说明**「这个模型支持什么」是要查出来的事实，而不是猜的**。

**`modelCaches`（在 `server/model_caches.go`，只有 27 行）是「模型缓存」**：

```go
type modelCaches struct { ... }
```

**27 行说明它只是「几个缓存字段的容器」**——**真正的缓存逻辑在别处**。

**「缓存了什么」从使用点能看出来**：**`server/routes.go` 与 `server/model_thinking.go` 都用到 `modelCaches`**——**「模型能不能输出推理内容（thinking）」这个判断被缓存了**。

**为什么这个判断需要缓存？** **因为它要查模型的能力（模板、参数、解析器）**——**如果每次请求都查一次，会很慢**。**「模型能力在加载时确定、之后不变」是缓存的前提**。

**`PruneLayers` 这个函数的存在揭示了一个重要事实**：**层是内容寻址的，所以会有「孤儿层」**。**孤儿层 = 磁盘上有但没有任何 manifest 引用的层**——**它们来自被删除的模型、或中断的下载**。**「内容寻址必然产生孤儿，必须有 GC」是所有内容寻址存储的共同规律**。

**主核在这个点上有一个精确的对应：PostgreSQL 的表空间与 WAL 段的回收。** **「不再被引用的空间要回收」在数据库里是 autovacuum 的职责**。

**「按名字解析模型」的规则是多层的**：

1. **精确匹配**；
2. **大小写不敏感匹配**；
3. **「模型名:标签」**（如 `llama3:8b`）——**标签是最具体的版本**；
4. **模糊匹配**（`llama` 匹配 `llama3`）——**有歧义时要报错并列出候选**。

**「模糊匹配有歧义要报错」是一条重要纪律**——**不能随便挑一个**。**这与主核的「搜索路径解析」是同一形态**（`search_path` 里多个匹配时按顺序取第一个，但 `llama3` 这种模糊匹配有多个候选时报错更安全）。

## 关键取舍

**源码事实：** `server/images.go` 共 1888 行；函数含 `GetModel` / `GetModelForRunner` / `CopyModel` / `PruneLayers` / `PushModel` / `PullModel` / `GetSHA256Digest`；类型含 `Model` / `Manifest` / `registryOptions` / `templateCapabilitySource`。

**源码事实：** `server/model_caches.go` 仅 27 行，定义 `modelCaches`；`modelCaches` 被 `server/routes.go` 与 `server/model_thinking.go` 使用。

**架构推论：** 「内容寻址 + 跨模型共享」是**「用空间换下载量」的经典取舍**。**Docker 镜像、Git 对象、Nix 商店、conda 包全用同一套机制**——**「相同内容只存一份」是分发系统的通用优化**。**主核的多模态数据也可以照此设计**——**同一张图片被十个会话引用时，磁盘上只需一份**。

**架构推论：** 「孤儿层需要 GC」是**「内容寻址的必然副作用」**。**PostgreSQL 删表后文件还在（要 VACUUM）、Docker 删镜像后层还在（要 prune）**——**「引用计数式清理」是所有共享存储的必备组件**。

**架构推论：** 「模型能力缓存」的前提是**「能力在模型加载后不变」**。**这与主核的「统计信息在数据不变时不变」是同一前提**——**PostgreSQL 的 `ANALYZE` 就是「能力变了要重算」的机制**。

**架构推论：** 「模板能力有多个来源」暴露了**「同一个语义有多个权威来源」**的问题。**ollama 必须回答「模板到底听谁的」**，**所以才有 `templateCapabilitySource` 这个显式字段**——**「来源要显式记录，因为它决定优先级」**。

**架构推论：** 「模糊匹配有歧义要报错」是**「用户输入的模糊性不能靠猜」**的纪律。**这与 llama.cpp 的 `was_explicit`（记录模板是显式指定还是推测）是同一类认识**——**「推测的东西要标记出来，推测失败要明确报错」**。

**架构推论：** 「按 runner 解析模型」说明**「同一个模型名在不同执行器下可能是不同的东西」**。**ollama 的 runner 有 CPU、CUDA、ROCm、Metal 多种**，**某些量化在某些硬件上不被支持**——**所以「模型 × 硬件」的组合要分别解析**。

对 agent 工程最直接的价值有五条。其一，**「内容寻址 + 共享」**：agent 的技能包、提示词模板、工具定义都可以按内容寻址共享。其二，**「孤儿需要 GC」**：agent 的存储要有引用计数式清理。其三，**「能力缓存的前提是能力不变」**：agent 的模型能力判断可以缓存。其四，**「来源要显式记录」**：agent 的模板从哪来必须能说清。其五，**「模糊匹配有歧义要报错」**：agent 的模型名解析不能随便挑一个。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/images.go` | `GetModel` | 按名字解析模型 |
| `server/images.go` | `GetModelForRunner` | 为特定 runner 解析模型 |
| `server/images.go` | `Manifest` | 模型清单（引用一组层） |
| `server/images.go` | `GetSHA256Digest` | 内容哈希（层的寻址依据） |
| `server/images.go` | `CopyModel` | 复制模型 |
| `server/images.go` | `PruneLayers` | 清理未被引用的层 |
| `server/images.go` | `PushModel` / `PullModel` | 与远端 registry 交互 |
| `server/images.go` | `registryOptions` | registry 选项 |
| `server/images.go` | `templateCapabilitySource` | 模板能力来源 |
| `server/model_caches.go` | `modelCaches` | 模型能力缓存容器 |

## 参考

- [ollama 源码仓库](https://github.com/ollama/ollama)
- [ollama 源码：server/images.go](https://github.com/ollama/ollama/blob/main/server/images.go)
- [ollama 文档：模型与 Modelfile](https://github.com/ollama/ollama/blob/main/docs/modelfile.md)
- [OCI 镜像规范（分层与内容寻址）](https://github.com/opencontainers/image-spec)

## 与主核 / AI 的关系

ollama 的模型注册表与分层存储和主核（多模态数据库内核）在「**大对象怎么存、怎么复用、怎么回收**」这个问题上同构——**主核的多模态数据同样面临这三个问题**，**而 ollama 的答案更接近「对象存储」的思路，主核的答案更接近「文件系统」的思路**。

**「内容寻址 + 跨模型共享」在主核里有精确对应：PostgreSQL 的大对象（TOAST）与表空间。** **PG 把大字段外置到 TOAST 表**，**多个行可以引用同一个 TOAST 值**——**「同一份大数据只存一次」**。**ollama 的层是同一思想，只是寻址方式从「行号」变成了「内容哈希」**。

**「内容寻址 vs 位置寻址」是这一层的核心区分。** **PostgreSQL 的 TOAST 值由「表空间 + OID + chunk 号」定位**——**位置寻址**；**ollama 的层由 SHA-256 定位**——**内容寻址**。**两者的差别直接决定了「能不能自动去重」**：**位置寻址下，同一份数据存两次就是两份；内容寻址下自动只有一份**。

**主核的多模态存储有一个「天然去重」的机会而被位置寻址浪费了**——**同一张图片被十个会话引用，如果按行号存储就是十份**。**这正是「主核若要支持多模态共享，存储层需要内容寻址或显式的去重表」的意义**。

**「孤儿层需要 GC」在主核里有精确对应：VACUUM。** **PostgreSQL 删除一张表后，它的文件还在磁盘上**——**要等 autovacuum 或手动 VACUUM 才回收**。**ollama 的 `PruneLayers` 是同一职责**——**「引用计数式清理是共享存储的必备组件」**。

**但两者的 GC 难度不同，这揭示了一个重要差别。** **PostgreSQL 的 autovacuum 能从系统表里知道「哪些页还活着」**——**因为表的行数与页号在系统表里是可查的**；**ollama 的 `PruneLayers` 要「扫描所有 manifest，看有没有引用这个层」**——**这是全量扫描**。**「能否增量地知道引用关系」决定了 GC 的成本**——**主核有 OID 引用计数可以做增量，ollama 只能扫**。

**「模板能力有多个来源」在主核里有非常有意思的对照。** **PostgreSQL 的配置来源有四层**——**会话级（`SET`）、数据库级（`ALTER DATABASE`）、集群级（`ALTER SYSTEM`）、启动参数**——**优先级明确**。**ollama 的模板来源（模型自带 / 内置 / Modelfile）也是多层的**。

**但两者的优先级规则不同**：**PostgreSQL 的规则是「越具体的越优先」（会话 > 数据库 > 集群 > 启动参数），而 ollama 的规则是「用户在 Modelfile 里写的最优先」**。**「具体性优先」是通用规律**。

**「按 runner 解析模型」在主核里对应「同一个索引在不同访问方法下能力不同」。** **PostgreSQL 的同一列可以建 btree、gin、gist 索引，**但**「用哪个索引」由优化器按代价选**；**ollama 的同一个模型名在不同 runner 上可能解析成不同的量化变体**。

**「能力缓存」对应主核的「统计信息缓存」。** **PostgreSQL 的 `pg_statistic` 里的分布信息被优化器缓存**，**改完数据要 `ANALYZE` 才会更新**——**ollama 的 `modelCaches` 是同一形态**。

**而有一处 ollama 领先于传统数据库：「层可以独立于模型被推拉」。** **PostgreSQL 的 `pg_dump` 是「导出整个数据库」**（或单个表的 dump），**但**没有「只同步与另一个库不同的部分」这个概念**（那是逻辑复制的强项但语义不同）。**ollama 的 `PushModel` / `PullModel` 天然是增量的**——**「同步差异」在内容寻址下是免费的**。

对 agent 工程最直接的价值有五条。其一，**「内容寻址 + 共享」**：agent 的技能包、提示词模板、工具定义都可以按内容寻址共享。其二，**「孤儿需要 GC」**：agent 的存储要有引用计数式清理。其三，**「能否增量知道引用关系决定 GC 成本」**：agent 的大对象存储要设计成能增量判定引用。其四，**「来源与优先级要显式」**：agent 的配置来源（用户 / 内置 / 默认）必须有明确优先级。其五，**「推拉天然增量」**：agent 的资源同步可以直接复用内容寻址。
