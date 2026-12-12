---
project: cognita_main
feature: settings
title: Settings 的环境校验与派生配置
page_type: feature
schema_version: 2
refs:
  - path: backend/settings.py
    symbols: [Settings, _validate_values]
  - path: backend/types.py
    symbols: [ConfiguredBaseModel, MetadataStoreConfig, VectorDBConfig, QdrantClientConfig]
  - path: backend/modules/model_gateway/model_gateway.py
    symbols: [ModelGateway, MAX_CACHE_SIZE]
  - path: backend/modules/vector_db/qdrant.py
    symbols: [QdrantVectorDB]
  - path: backend/logger.py
    symbols: [LOG_LEVEL]
  - path: backend/server/app.py
    symbols: [PROCESS_POOL_WORKERS]
---

# Settings 的环境校验与派生配置

## 先讲个场景

你把 cognita 的仓拉下来，按 README 的指引 `cp compose.env .env` 再 `docker compose up`。第一次跑，容器起来两秒就退出，日志里一句干净的话：

```
ValueError: MODELS_CONFIG_PATH is not set in the environment
```

你把 `MODELS_CONFIG_PATH="./models_config.yaml"` 补上，再起。这回换了一句：

```
ValueError: ML_REPO_NAME is not set in the environment
```

你去翻 `compose.env`，发现里面明明有一行 `ML_REPO_NAME=''`——填了，但是空串。于是你想了想，把 `LOCAL=true` 打开（`compose.env` 里本来就是 `LOCAL=true`），进程立刻起来了。第三次跑，你在 `.env` 里随手加了一行 `TFY_HOST=https://internal.truefoundry.cloud`，然后发现后端某个地方开始往 `https://internal.truefoundry.cloud/api/llm` 发请求——**这个地址你在任何一个配置文件里都没写过**。

四个现象，四个很自然的问题。第一个：为什么这句话是 `ValueError` 而不是 FastAPI 启动后某个接口返回 500？如果配置错了，等到第一个请求进来再报，日志里至少还能看到"是哪个接口、带了什么参数"。第二个：为什么 `ML_REPO_NAME=''` 算"没填"——空串和缺键在这段代码里被当成了同一件事。第三个：为什么 `LOCAL=true` 能豁免 `ML_REPO_NAME`——这两个东西怎么看都不像有关系，一个是"我要不要用 TrueFoundry 的云服务"，一个是"我的模型配置放在哪个文件"。第四个，也是最容易让人怀疑自己看错文件的一个：`TFY_LLM_GATEWAY_URL` 这个键在 `Settings` 类里**根本没有声明**，它凭什么出现在最终的配置对象上？

更反直觉的是第五个问题，它得等你真的把路径写错才会浮出来：把 `MODELS_CONFIG_PATH` 改成 `"./models_config.typo.yaml"`——一个不存在的文件——`Settings` 一声不吭。那个路径被原样接受、被转成绝对路径、被存进配置对象。进程最后还是起不来，但拦住它的已经不是 `Settings` 了，而是几十毫秒之后 `model_gateway.py` 里那句 `open()`：异常类型从 `ValueError` 变成 `FileNotFoundError`，报错位置从配置模块挪到了下游模块。所以这个类的职责边界非常窄：**它管"你有没有填"，不管"你填的东西在不在"**。

这一页就讲清这五件事：必填字段为什么只有三个、默认值为什么不能随便改成必填、`_validate_values` 这一个方法的五段代码各自在守什么、`TFY_LLM_GATEWAY_URL` 这个未声明键是怎么活下来的、以及为什么"配置错误的报错时机"被刻意钉在了 `import` 那一刻。

## 一句话职责

`Settings` 是 cognita 后端唯一的进程级配置模型：它在模块被 `import` 的瞬间由 `settings = Settings()` 构造一次，从环境变量里收集十七个字段（三个必填、十四个有默认值），用 `_validate_values` 这个 `mode="before"` 的校验器先挡掉"必填项为空"与"非本地模式下没给 ML_REPO_NAME"两种致命缺失、顺手把 `MODELS_CONFIG_PATH` 转成绝对路径并把 `TFY_HOST` 派生成 `TFY_LLM_GATEWAY_URL`，其余一律交给 pydantic 做类型转换与嵌套模型解析，**不碰磁盘、不连网络、不校验文件是否存在**。

## 机制是什么

### 它解决什么

三个具体问题，每一个都能在源码里找到对应的那几行。

**第一，把配置错误的发生点前移到进程生命周期的第一毫秒。** `backend/settings.py` 的最后一行是 `settings = Settings()`，一行模块级语句，不是函数、不是懒加载。这意味着任何 `from backend.settings import settings` 的模块——`logger.py`、`server/app.py`、`model_gateway.py`、`vector_db/client.py`、`metadata_store/client.py`、`indexer.py`——只要被导入，就会触发一次配置构造；配置不合格，`ValueError` 就抛在导入链上，进程直接死。反过来，如果做成 `get_settings()` 懒加载，那么一个配错的进程可以正常启动、正常返回 `/health-check` 200，直到某个下午某个用户点了"新建 collection"才炸，而那时日志里既有请求上下文又有半完成的状态。**"进程起不来"比"请求失败"便宜得多**，这是这一行代码唯一的目的。

**第二，把"外部文件入口"压缩成一个必填项。** 三个必填字段里，`METADATA_STORE_CONFIG` 与 `VECTOR_DB_CONFIG` 是两个内嵌小模型（都只有 `provider` 一个必填子字段，外加可选 `config`、`url`、`api_key`），它们的信息量很小，可以直接写成一行 JSON 塞进环境变量。真正装不下环境变量的是模型配置：`models_config.sample.yaml` 里每个 provider 有 `provider_name`、`api_format`、`base_url`、`api_key_env_var`、四个 `*_model_ids` 列表加 `default_headers`，一个部署动辄三五个 provider。**所以"模型配置必须是一个文件路径"不是风格选择，是唯一可行的形态**——于是 `MODELS_CONFIG_PATH` 成了必填，而它的值最终被 `model_gateway.py` 用 `open()` 读进 `yaml.safe_load`。

**第三，把"host 与网关地址"这两个事实压成一个输入。** TrueFoundry 部署里，LLM 网关地址永远是 `<host>/api/llm` 这个形状。如果让运维既填 `TFY_HOST` 又填 `TFY_LLM_GATEWAY_URL`，两处就会漂移：host 换了、网关地址没换，报错会出现在一次 TLS 握手或者一个 404 上，离真正的原因隔着三层。派生之后只有 host 一个输入，另一个是算出来的。

### 它不解决什么

四条边界，都是读代码时最容易高估它的地方。

- **不检查文件是否存在**。`_validate_values` 里对路径只做了 `os.path.abspath`，一次 `os.path.exists` 都没有。把 `MODELS_CONFIG_PATH` 指向一个拼错的文件名，`Settings` 会愉快地接受它。真正炸的地方在 `model_gateway.py` 的模块级 `model_gateway = ModelGateway()`——它在 `import` 时 `open(settings.MODELS_CONFIG_PATH)`，抛的是 `FileNotFoundError`，不是 `ValueError`。这两类异常在启动日志里长得完全不一样，是排查时第一个要分清的东西。
- **不校验 provider 字符串是否被支持**。`VECTOR_DB_CONFIG.provider` 只要求是个字符串。`"qdrant"` 能过，`"Qdrant"`（首字母大写）也能过，`"pinecone"` 同样能过——它们都到 `get_vector_db_client` 里那张 `SUPPORTED_VECTOR_DBS` 字典上才被判死，抛 `Unknown vector db provider`。元数据存储同理，判据是 `METADATA_STORE_REGISTRY` 里有没有那个 key。**`Settings` 负责"形状对不对"，注册表负责"这个名字认不认识"**，两级之间没有重复检查。
- **不做语义校验**。`PROCESS_POOL_WORKERS` 是 `int`，写 `-3` 也能过；消费方 `app.py` 只看 `> 0`，所以负数与 0 等价——都表示"不要进程池"。`LOG_LEVEL` 是 `str`，写 `"20"`（数字）也能过，而 `logger.py` 拿它去 `logging.getLevelName(settings.LOG_LEVEL.upper())`，得到的是字符串 `"Level 20"`，再 `handler.setLevel(...)` 就会报一个跟配置毫无关系的错。
- **不负责保密**。`Settings` 是个 pydantic 模型，`TFY_API_KEY`、`BRAVE_API_KEY`、`UNSTRUCTURED_IO_API_KEY` 都是它的字段，`model_dump()` 会把它们原样倒出来。`QdrantVectorDB.__init__` 第一行就是 `logger.debug(f"Connecting to qdrant using config: {config.model_dump()}")`——`VectorDBConfig` 里的 `api_key` 会跟着这行日志落进 `DEBUG` 级别的输出。这在本地开发时是无害的便利，在生产里就是一条不该出现的记录路径。

### 上下游是谁

- **上游**：进程环境。三种注入方式在仓里都能看到——`docker-compose.yaml` 用 `environment:` 列表逐项透传（`LOCAL`、`MODELS_CONFIG_PATH`、`VECTOR_DB_CONFIG` 等），`truefoundry.yaml` 用 `env:` 映射给 app-set 里每个组件各配一份，`compose.env` 则是本地开发时被 compose 读进去的默认值文件。三者字段名必须完全一致，因为 `Settings` 只认大写字段名。
- **下游**：`logger.py` 是**第一个**消费者，它在模块级就读 `settings.LOG_LEVEL` 来定 handler 级别；`server/app.py` 读 `TFY_SERVICE_ROOT_PATH`（挂到 FastAPI 的 `root_path`）、`ALLOW_CORS` 与 `CORS_CONFIG`（决定要不要装 CORS 中间件）、`PROCESS_POOL_WORKERS`（决定建不建进程池）；`modules/dataloaders/__init__.py` 用 `if settings.TFY_API_KEY:` 决定要不要把 TrueFoundry 加载器注册进 `LOADER_REGISTRY`；`indexer.py` 用 `settings.LOCAL` 决定走内联同步还是远程 job、用 `settings.JOB_FQN` 决定远程 job 的名字。
- **邻居**：`types.py` 里的 `ConfiguredBaseModel` 是 `MetadataStoreConfig` / `VectorDBConfig` / `QdrantClientConfig` 的共同基类（只做了一件事：`use_enum_values=True`），所以 `Settings` 的嵌套字段在解析时会共用这套行为。`QdrantClientConfig` 更进一步开了 `extra="allow"`，让 `VECTOR_DB_CONFIG.config` 这个 `Dict[str, Any]` 里的任意键都能被 Qdrant 客户端吃下去。

## 数据结构长什么样

### 字段分三档

`Settings` 的字段不是一张平铺的清单，而是三档，档位由**有没有默认值**决定，而这个决定又直接决定了"部署时漏填会怎样"：

| 档位 | 字段 | 漏填的后果 |
|---|---|---|
| 必填（无默认值） | `MODELS_CONFIG_PATH`、`METADATA_STORE_CONFIG`、`VECTOR_DB_CONFIG` | pydantic 报 missing，进程死 |
| 必填但被校验器特殊照顾 | `ML_REPO_NAME`（默认 `""`） | 非本地模式下由 `_validate_values` 抛 `ValueError`，本地模式放过 |
| 有默认值 | 其余十三个 | 静默取默认 |

`ML_REPO_NAME` 之所以落在第二档而不是第一档，是因为它的"必填"是有条件的：`LOCAL=true` 时它毫无意义（本地部署不往 TrueFoundry 上传数据目录）。如果把它写成无默认值的必填字段，pydantic 在 `_validate_values` **之后**的字段校验阶段就会报 missing，那个"本地模式豁免"的分支永远走不到——**条件必填只能靠默认值加自定义校验，不能靠 pydantic 的 required 机制**。这是整份配置里唯一一处必须绕开框架的地方。

### 默认值表

十四个带默认值的字段，每一个的默认值都在表达一个"这个部署形态下最省事的选择"：

| 字段 | 类型 | 默认值 | 谁在读它 |
|---|---|---|---|
| `ML_REPO_NAME` | `str` | `""` | `internal.py` 上传接口、`indexer.py` |
| `LOCAL` | `bool` | `False` | `indexer.py`（内联 or 远程）、`internal.py`（上传接口闸门） |
| `TFY_HOST` | `str` | `""` | 只在校验器里被读，用来派生下一个字段 |
| `TFY_API_KEY` | `str` | `""` | `dataloaders/__init__.py` 的条件注册 |
| `JOB_FQN` | `str` | `""` | `indexer.py` 的远程 job 分支 |
| `LOG_LEVEL` | `str` | `"info"` | `logger.py` 的 handler 级别 |
| `TFY_SERVICE_ROOT_PATH` | `str` | `""` | `app.py` 的 `root_path` |
| `BRAVE_API_KEY` | `str` | `""` | `query_controllers/base.py` 的 web 搜索工具 |
| `UNSTRUCTURED_IO_URL` | `str` | `""` | `parsers/unstructured_io.py` 的请求地址 |
| `UNSTRUCTURED_IO_API_KEY` | `str` | `""` | 同一个文件的请求头 |
| `PROCESS_POOL_WORKERS` | `int` | `1` | `app.py` 的 lifespan |
| `LOCAL_DATA_DIRECTORY` | `str` | `<仓根>/user_data` 的绝对路径 | `routers/internal.py`、`routers/data_source.py` |
| `ALLOW_CORS` | `bool` | `False` | `app.py` 装不装 CORS 中间件 |
| `CORS_CONFIG` | `Dict[str, Any]` | 见下一节 | `app.py` 直接 `**` 展开给 `CORSMiddleware` |

两处值得单看。`PROCESS_POOL_WORKERS` 的默认值是 `1` 而不是 `0`：默认就建一个 worker 的池，等于默认开启"索引作业丢到子进程跑"这条路；想关掉得显式写 `0`。`LOCAL_DATA_DIRECTORY` 的默认值不是常量字符串，而是一段 `os.path.abspath(os.path.join(os.path.dirname(os.path.dirname(__file__)), "user_data"))`——**从 `settings.py` 自己的位置往上退两级**得到仓根，再挂 `user_data`。这个默认值只在"从仓根直接跑 python"时正确，容器里必须被 `docker-compose.yaml` 里那行 `LOCAL_DATA_DIRECTORY=/app/user_data` 覆盖。

### 两个嵌套模型与一个自由字典

`METADATA_STORE_CONFIG` 与 `VECTOR_DB_CONFIG` 不是字符串而是模型，这决定了它们在环境变量里的形态：必须是 JSON。`compose.env` 里就是这么写的——

```
METADATA_STORE_CONFIG='{"provider":"prisma"}'
VECTOR_DB_CONFIG='{"provider":"qdrant","url":"http://qdrant-server:6333", "config": {"grpc_port": 6334, "prefer_grpc": false}}'
```

`MetadataStoreConfig` 只有 `provider`（必填）与 `config`（可选字典）；`VectorDBConfig` 有 `provider`（必填）、`local`（默认 `False`）、`url`、`api_key`、`config`。这五个字段的分工很有意思：`provider` 选实现、`local` 选"嵌入式还是远程"、`url` 与 `api_key` 是连接参数，而 `config` 是**留给具体实现自己解释的黑盒**。

黑盒的边界在 `QdrantVectorDB.__init__` 里被打开：它把 `config.config or {}` 丢给 `QdrantClientConfig.model_validate(...)`，那个模型声明了 `port`、`grpc_port`、`prefix`、`prefer_grpc`、`timeout` 五个字段，同时开着 `extra="allow"`。所以 Qdrant 客户端能接受的任意参数都能从 `VECTOR_DB_CONFIG.config` 里流进去，而 `Settings` 完全不知道它们存在。这是"配置的配置"：**外层模型只管把黑盒搬到正确的位置，黑盒自己校验自己**。顺带还有一个派生：如果 `url` 是 `http(s)://` 开头且 `config` 里没给 `port`，`QdrantVectorDB` 会从 URL 里解析端口，解析不到就按协议默认 443 或 6333 填——这是整个配置链上第二处"派生"，与 `settings.py` 里那处是同一个思路。

### 第四类：没声明的派生键

`TFY_LLM_GATEWAY_URL` 不在上面任何一张表里。`Settings` 类体里没有它，`types.py` 里没有它，全仓 grep 也只有 `settings.py` 这四行提到它：

```python
tfy_host = values.get("TFY_HOST")
tfy_llm_gateway_url = values.get("TFY_LLM_GATEWAY_URL")
if tfy_host and not tfy_llm_gateway_url:
    tfy_llm_gateway_url = f"{tfy_host.rstrip('/')}/api/llm"
    values["TFY_LLM_GATEWAY_URL"] = tfy_llm_gateway_url
```

它能活下来，全靠类体第一行的 `model_config = ConfigDict(extra="allow")`。pydantic v2 默认对多出来的键是 `ignore`（丢掉），`allow` 则把它保留成模型的额外属性。所以 `values["TFY_LLM_GATEWAY_URL"] = ...` 这一句写进去的键，不会在字段校验阶段被丢弃，而是变成 `settings.TFY_LLM_GATEWAY_URL`。

这也解释了为什么这个类要开 `extra="allow"`：**它需要在自己的类体里生产一个自己没有声明的字段**。如果哪天有人把这一行改成 `extra="forbid"`，程序会在构造时抛 `Extra inputs are not permitted`，报错信息指向的是那个"多出来"的键，跟真正的改动原因（派生逻辑）毫无关系——这类改动是最容易在 code review 里被当成"收紧校验"而放过的。

<figure class="wiki-viz" data-viz="cognita-settings-fields" data-kind="struct-layout" data-title="Settings 的字段分档：三个必填、一个条件必填、十三个有默认值、一个未声明的派生键"></figure>

## 怎么实现的

### 第一步：`extra="allow"` 先定容错姿态

类体的第一行就是 `model_config = ConfigDict(extra="allow")`，它比任何字段都早生效。这一行的语义是"遇到我不认识的键，别丢、也别报错，挂到实例上"。三个后果同时成立：派生键 `TFY_LLM_GATEWAY_URL` 能存活；运维在 `.env` 里拼错一个字段名（`LOG_LEVLE`）不会让进程死，只会让 `settings.LOG_LEVEL` 悄悄取默认值 `info`；反过来，**拼写错误从"启动失败"退化成"行为不对"**，这是这个选择最贵的代价。

真实的翻车路径是这样的：`TFY_API_KEY` 写成 `TFY_KEY`，`Settings` 不报错；`modules/dataloaders/__init__.py` 里 `if settings.TFY_API_KEY:` 判假，TrueFoundry 加载器不进 `LOADER_REGISTRY`；用户建了一个 truefoundry 数据源，索引作业跑到加载阶段才报"不认识的 data source type"。**从错的 `.env` 到真正的报错，中间隔了一个 HTTP 请求和一次数据库写入。**

### 第二步：`before` 校验器只收 dict，且跑在字段校验之前

```python
@model_validator(mode="before")
@classmethod
def _validate_values(cls, values: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(values, dict):
        raise ValueError(
            f"Unexpected Pydantic v2 Validation: values are of type {type(values)}"
        )
```

`mode="before"` 是关键：它在 pydantic 做字段级校验**之前**拿到原始输入字典，此时 `METADATA_STORE_CONFIG` 还是一串 JSON 文本、`PROCESS_POOL_WORKERS` 还是字符串 `"2"`、`LOCAL` 还是字符串 `"true"`。所以这个校验器里能用的只有"键在不在、值真不真"，不能假设任何类型。第一段 `isinstance(values, dict)` 守的是另一件事：pydantic 在某些构造路径下会传进来一个模型实例或者别的对象，那时候 `values.get(...)` 会直接 `AttributeError`，而这个检查把它换成一句能读的 `ValueError`。

这段检查的存在本身说明作者被这个问题咬过一次——报错文本里那半句 `Unexpected Pydantic v2 Validation` 是留给搜索用的关键词：**你看到这句话，说明问题不在业务代码，在某个把非字典塞进 `Settings(...)` 的调用点。**

### 第三步：必填路径只做 `abspath`，不碰磁盘

```python
if not values.get("MODELS_CONFIG_PATH"):
    raise ValueError("MODELS_CONFIG_PATH is not set in the environment")

models_config_path = os.path.abspath(values.get("MODELS_CONFIG_PATH"))

if not models_config_path:
    raise ValueError(
        f"{models_config_path} does not exist. "
        f"You can copy models_config.sample.yaml to {settings.MODELS_CONFIG_PATH} to bootstrap config"
    )

values["MODELS_CONFIG_PATH"] = models_config_path
```

三行代码、两个分支，第一个分支是活的，第二个是死的。`os.path.abspath` 对任何非空字符串都返回非空字符串，所以 `if not models_config_path` 永远不成立——这段"文件不存在"的提示打不出来。更细的一层：就算它成立，消息体里引用了模块级名字 `settings`，而此刻正在执行的正是 `settings = Settings()` 这一行，全局名 `settings` 还没绑定，会先抛 `NameError`。**双重不可达**：一个条件恒假，一个分支里的消息本身也会炸。

活的只有前半段：`if not values.get("MODELS_CONFIG_PATH")`。注意它用的是 `not`，所以空串 `""` 与缺键走同一条路——这与 `compose.env` 里 `ML_REPO_NAME=''` 被当成"没填"是同一套判据。真正的存在性检查被推给了 `model_gateway.py`，那里的 `open()` 会抛 `FileNotFoundError`，只是它发生在配置模块的下游，不属于这一页的职责。

路径被转成绝对路径这件事本身有意义：进程可能从任意工作目录启动，而 `MODELS_CONFIG_PATH` 在 `compose.env` 里写的是 `"./models_config.yaml"`，相对路径的基准是启动时的工作目录，不是仓根。转成绝对路径并写回 `values`，等于**在配置构造的那一刻把"相对谁"这件事钉死**，下游拿到的是一个不依赖 cwd 的路径。

### 第四步：`TFY_HOST` 派生只用 `rstrip` 与字符串拼接

```python
tfy_host = values.get("TFY_HOST")
tfy_llm_gateway_url = values.get("TFY_LLM_GATEWAY_URL")
if tfy_host and not tfy_llm_gateway_url:
    tfy_llm_gateway_url = f"{tfy_host.rstrip('/')}/api/llm"
    values["TFY_LLM_GATEWAY_URL"] = tfy_llm_gateway_url
```

三个细节。`rstrip("/")` 只剥右边：`https://host/` 与 `https://host` 都得到 `https://host/api/llm`，不会拼出双斜杠。判据是 `tfy_host and not tfy_llm_gateway_url`，两个条件都必须成立——host 为空时不派生（否则会得到一个 `/api/llm` 这种没有主机的地址），已有值时不覆盖。字符串拼接里写死 `/api/llm`，没有做成可配的后缀，等于把"TrueFoundry 的 LLM 网关路径"当成常量。

"已有值时不覆盖"这道保护值得单独说一句：它读的是 `values` 字典，而 `TFY_LLM_GATEWAY_URL` 不是一个声明的字段，所以环境变量里的同名键不会被 pydantic-settings 当成字段读进来。**这道保护实际只对"显式传参构造 `Settings(TFY_LLM_GATEWAY_URL=...)`"生效**，对"在 `.env` 里写一行 `TFY_LLM_GATEWAY_URL=`"不生效。想真正手工指定网关地址，得走显式传参那条路。

### 第五步：本地模式豁免写在最后一个 `if` 里

```python
if not values.get("LOCAL", False) and not values.get("ML_REPO_NAME", None):
    raise ValueError("ML_REPO_NAME is not set in the environment")
```

一个 `and` 把两种失败并成一条消息。`not values.get("LOCAL", False)` 这一半的意思是"不是本地模式"；`not values.get("ML_REPO_NAME", None)` 这一半的意思是"没给仓库名"。两者同时成立才报错，于是：

- `LOCAL=true` + `ML_REPO_NAME=""` → 放过（本地开发的标准姿势，`compose.env` 就是这一组）。
- `LOCAL=false` + `ML_REPO_NAME="cognita-internal"` → 放过（`truefoundry.yaml` 里 app-set 的写法）。
- `LOCAL=false` + `ML_REPO_NAME=""` → 报错。

注意 `LOCAL` 在这一步读的是原始字典里的值，此时它可能还是字符串 `"true"` 而不是 `True`。`"true"` 在 Python 里是真值，`"false"` 也是真值——**如果有人在 `.env` 里写 `LOCAL=false`（而不是删掉这一行），这一半判断会判成"是本地模式"，从而放过 `ML_REPO_NAME` 的检查**，然后 `LOCAL` 在字段校验阶段被 pydantic 正确解析成 `False`，于是进程带着 `LOCAL=False` 与空 `ML_REPO_NAME` 跑起来。这是一处真实的判据不一致：校验器看到的是字符串的真值性，下游看到的是布尔值。

### 第六步：模块级单例把校验时机锁在 `import`

`settings = Settings()` 是模块最后一行。它的位置不是随意的：放在类定义之后，保证 `Settings` 已经可用；没有包在 `if TYPE_CHECKING` 或者函数里，保证导入即校验。整个仓里有十一个模块 `from backend.settings import settings`，其中 `logger.py` 的导入链几乎覆盖了所有入口——所以"谁先导入谁触发"这个问题在实践中没有意义，**任何一条路径都会在几十毫秒内撞上这次构造**。

这个设计的代价是**无法测试**。没有一个 `get_settings()` 之类的工厂函数，就没有"每个用例拿一份干净配置"的入口；测试要么改环境变量再 `importlib.reload`，要么 monkeypatch 整个 `settings` 对象。这也是 `PROCESS_POOL_WORKERS` 这类字段在测试里必须走 monkeypatch 的原因——它们是模块级常量的形态，不是可注入的依赖。

### 第七步：默认路径从 `__file__` 往上退两级

```python
LOCAL_DATA_DIRECTORY: str = os.path.abspath(
    os.path.join(os.path.dirname(os.path.dirname(__file__)), "user_data")
)
```

`__file__` 是 `backend/settings.py`，第一层 `dirname` 得到 `backend/`，第二层得到仓根，再 `join("user_data")`，最后 `abspath` 把可能存在的相对成分规整掉。这个写法的好处是不依赖 cwd；坏处是**它假设了目录结构恰好是"后端包直接挂在仓根下"**。一旦有人把 `backend/` 挪进 `src/`，这个默认值会静默变成 `<仓根>/../user_data`——不会报错，只会让上传接口把文件写到仓外去。

容器里这个默认值必然被覆盖（`LOCAL_DATA_DIRECTORY=/app/user_data`），所以它真实服务的是"从仓根 `python -m backend.server.app`"这种本地跑法。`routers/internal.py` 里还有一道基于它的路径校验：`if not folder_path.startswith(settings.LOCAL_DATA_DIRECTORY)`，用前缀匹配挡目录穿越——这段校验的正确性完全依赖 `LOCAL_DATA_DIRECTORY` 是个规整过的绝对路径，`abspath` 在这里是它的前提。

<figure class="wiki-viz" data-viz="cognita-settings-validate" data-kind="flow-chart" data-title="_validate_values 的三条出口：缺配置路径、非本地模式缺仓库名、以及全部通过的继续路径"></figure>

## 一次操作里数据怎么变

拿三次真实的冷启动走完。三次都从同一个仓、同一个 `compose.env` 出发，只改其中一个变量。

| 步 | 环境 | `_validate_values` 里发生什么 | 结果 |
|---|---|---|---|
| 1 | `cp compose.env .env`（`LOCAL=true`、`MODELS_CONFIG_PATH` 有值、`ML_REPO_NAME=''`） | `MODELS_CONFIG_PATH` 非空 → `abspath` → 写回；`TFY_HOST` 为空 → 不派生；`LOCAL` 为 `"true"` → 第二个 `if` 不成立 | 通过，进入字段校验 |
| 2 | 同上但删掉 `MODELS_CONFIG_PATH` | `values.get(...)` 返回 `None` → 抛 `ValueError: MODELS_CONFIG_PATH is not set in the environment` | 进程死，`settings` 未绑定 |
| 3 | 同上但 `LOCAL` 改成 `false` 字符串 | 第一个 `if` 通过；`not values.get("LOCAL")` 里 `"false"` 是真值 → 整个 `and` 为假 → **不报错** | 通过，随后 `LOCAL` 被解析成 `False` |

第三行就是前面提过的那处判据不一致。把它和第四行对照组一起看更清楚：

| 步 | 环境 | 发生了什么 | 结果 |
|---|---|---|---|
| 4 | `LOCAL` 整行删掉、`ML_REPO_NAME=''` | `values.get("LOCAL", False)` 返回 `False` → `not False` 为真；`ML_REPO_NAME` 空 → `not ''` 为真 | 抛 `ValueError: ML_REPO_NAME is not set in the environment` |
| 5 | 第 4 行基础上加 `ML_REPO_NAME=cognita-internal` | 两半都为假 | 通过 |
| 6 | 第 5 行基础上加 `TFY_HOST=https://tf.example.com/` | 派生：`rstrip("/")` → `https://tf.example.com`；拼接 → `https://tf.example.com/api/llm`；写回 `values` | 通过，`settings.TFY_LLM_GATEWAY_URL` 可用 |
| 7 | 第 6 行基础上把 `MODELS_CONFIG_PATH` 指向不存在的文件 | 非空 → `abspath` → 写回，**没有存在性检查** | `Settings` 通过；稍后 `model_gateway` 的 `open()` 抛 `FileNotFoundError` |

三处对照值得记住。

**第一，第 2 步与第 4 步的报错顺序是有保证的。** 两个 `if` 在同一个函数里顺序执行，`MODELS_CONFIG_PATH` 的检查在前。所以"两个都没填"的人永远先看到 `MODELS_CONFIG_PATH` 的消息，补上之后才会看到 `ML_REPO_NAME` 的消息——**一次只报一个错，修一个才露下一个**。这是启动期校验的常见体验问题：它没有做"收集所有错误一起报"，因为 `mode="before"` 的校验器只能抛第一个异常。

**第二，第 3 步的 `LOCAL=false` 是个真实的坑。** 字符串 `"false"` 在 Python 里是真值，`values.get("LOCAL", False)` 取到的就是这个字符串。判据因此从"是不是本地模式"退化成"这个键有没有被写成一个非空字符串"。`compose.env` 里写的是 `LOCAL=true`，恰好方向一致，所以本地开发不会踩；只有在某个部署里有人把 `LOCAL` 从 `true` 改成 `false` 想切换成云模式时，这个坑才会响——而那时 `ML_REPO_NAME` 的检查已经被绕过了。

**第三，第 6 步的派生结果不在字段清单里。** 你把 `settings.model_dump()` 打出来会看到 `TFY_LLM_GATEWAY_URL` 这个键，但 `Settings.model_fields` 里没有它。两者的差集就是"额外属性"的集合，也是排查"这个值到底哪来的"时唯一该看的地方。

<figure class="wiki-viz" data-viz="cognita-settings-derive" data-kind="state-diff" data-title="设置 TFY_HOST 前后 values 字典的逐键对照：路径被 abspath、网关地址被派生、已有值不被覆盖"></figure>

### 为什么不在字段里声明 `TFY_LLM_GATEWAY_URL`

如果把它声明成 `TFY_LLM_GATEWAY_URL: str = ""`，会发生什么？pydantic-settings 会把它当成一个可被环境变量覆盖的字段，于是出现两种含义混在同一个名字上：环境变量里给了值 → 用它；没给 → 派生。这在语义上是**更正确**的（手工指定优先于派生），但作者选了另一条路：不声明，靠 `extra="allow"` 承载，校验器里自己判"已有值不覆盖"。

一个可能的理由是兼容 pydantic-settings 的字段解析顺序：如果声明了字段，`before` 校验器里拿到的 `values` 里可能已经有环境变量来源的值，也可能还没有，取决于版本行为；不声明则永远只有"显式传参"这一条来路，判断简单。**这是一个"用不着依赖框架的顺序保证"的选择**，代价是这个键在类型提示里看不见——IDE 补全不了 `settings.TFY_LLM_GATEWAY_URL`，全仓四行引用也没有任何类型检查兜着。

## 关键取舍

### 取舍一：必填项只验"有没有填"，不验"填得对不对"

代价很直接：把 `MODELS_CONFIG_PATH` 拼错一个字母，进程能起来，然后在下游用 `FileNotFoundError` 死掉，异常类型与消息都跟配置模块无关。排查的人得先意识到"这不是 settings 的问题"。同理，`provider` 写成 `"Qdrant"` 也要等到 `get_vector_db_client` 才报 `Unknown vector db provider`。

换成"校验器里就 `open()` 一下"会怎样？`Settings` 会在 `import` 期读磁盘——这在一个被十一个模块导入的单例上是不可接受的：单元测试里 `import backend.settings` 也得有一个真实文件存在，配置模块从"纯数据"变成"有 I/O 副作用"。**用"错误晚一点、但配置模块保持纯净"换掉"错误早一点、但 import 就有 I/O"**，这个交易在测试友好性上明显划算，代价是把定位成本推给了运维。

### 取舍二：条件必填靠默认值加手写 `if`，不靠 pydantic 的 required

代价是"必填"这件事在类型上不可见：`ML_REPO_NAME: str = ""` 看起来完全可选，只有读到校验器最后那个 `if` 才知道它在非本地模式下是硬要求。而且这段逻辑重复了 pydantic 已经做过的事（判空），只是判据不同（要区分本地模式）。

换成"两个模型类：本地一个、云上一个"会怎样？`Settings` 变成两套 schema，十四个公共字段要么继承要么复制，而消费方全都是 `from backend.settings import settings` 一个名字——那就得在导入处做选择，等于把"这个部署是哪种形态"这个信息传播到每一个消费者。**用一处手写 `if` 换掉一整套按部署形态分叉的配置类型**，代价是这段逻辑只能靠人读。

### 取舍三：`extra="allow"`，而不是 `forbid` 或 `ignore`

代价是拼错的键静默通过。`LOG_LEVLE=DEBUG` 不会报错，只会让日志级别停在默认的 `info`，然后有人花半小时怀疑"为什么 DEBUG 日志不出来"。

换成 `forbid` 会怎样？`Settings` 自己派生出来的 `TFY_LLM_GATEWAY_URL` 会立刻触发 `Extra inputs are not permitted`——**类不允许自己有未声明的键，而代码偏偏要造一个**。要两者兼得就得把派生键也声明成字段，于是回到上一个取舍里那个"依赖框架顺序"的问题。`ignore` 更不行，派生键会被直接丢掉，整个派生逻辑白写。**`allow` 是唯一能让"校验器生产未声明键"这件事成立的选项**，代价是失去了对拼写错误的防线。

### 取舍四：单例在 `import` 期构造，不做懒加载

代价是没有干净的测试注入点，也没有"改了环境变量再重新读一次"的官方姿势。`PROCESS_POOL_WORKERS`、`ALLOW_CORS` 这类字段在测试里只能靠 monkeypatch 模块属性来改，而且改的是所有模块共享的同一个对象。

换成 `get_settings()` 加 `lru_cache` 会怎样？调用方从 `settings.X` 变成 `get_settings().X`，十一个导入点全要改；而且它只把"什么时候第一次构造"从 import 挪到了第一次调用，本质没变，照样没有按用例隔离的能力。真要可测试，得走 FastAPI 的依赖注入，那是一次跨全仓的重构。**用"import 即校验、全局一个对象"换掉"可注入、可隔离"**，在这个规模的项目里是合理的，但它把"配置不是依赖"这个假设写死进了每一个模块。

## 边界与常见误解

**误解一：以为 `Settings` 会检查 `MODELS_CONFIG_PATH` 指向的文件存不存在。** 实际只做 `os.path.abspath`，一次 `os.path.exists` 都没有——那段写着 "does not exist" 的报错分支因为 `abspath` 永不返回空串而不可达。文件不存在会在下游 `model_gateway.py` 的 `open()` 上以 `FileNotFoundError` 出现。

**误解二：以为 `LOCAL=true` 只是"给前端看的开发模式开关"。** 它至少在四个地方改变行为：豁免 `ML_REPO_NAME` 的必填检查、让 `indexer.py` 走内联同步而不是触发远程 job、让 `routers/internal.py` 的上传接口可用（非本地模式直接返回 500）、以及被前端通过 `VITE_USE_LOCAL` 读走。**一个布尔字段同时是"配置校验的豁免凭证"和"运行路径的分叉开关"**，这是它最容易被低估的地方。

**误解三：以为 `TFY_LLM_GATEWAY_URL` 是声明过的字段。** 类体里没有它，`model_fields` 里也没有它，它是校验器写进 `values` 之后被 `extra="allow"` 保留成额外属性的。所以它既拿不到类型提示，也不会出现在任何"必填/可选"的文档里——想知道它存在，只能读到那四行。

**误解四：以为"已有显式值不被覆盖"是给环境变量准备的。** 判据读的是 `values` 字典，而这个键不是声明字段，环境变量里的同名键不会被 pydantic-settings 当成字段读入。所以这道保护只在显式传参构造 `Settings(TFY_LLM_GATEWAY_URL=...)` 时生效；在 `.env` 里写一行 `TFY_LLM_GATEWAY_URL=https://my-gw` 不会覆盖派生结果。

**误解五：以为 `LOCAL` 在校验器里已经是布尔值。** `mode="before"` 拿到的是原始字典，`LOCAL` 此时可能是字符串 `"true"` 或 `"false"`，两者在 Python 里都是真值。所以 `LOCAL=false`（写成字符串）会被判成"是本地模式"，从而放过 `ML_REPO_NAME` 检查；随后字段校验把它正确解析成 `False`，进程带着 `LOCAL=False` 与空 `ML_REPO_NAME` 跑起来。

**误解六：以为 `PROCESS_POOL_WORKERS` 的语义是"进程数"。** 消费方 `app.py` 只看 `if settings.PROCESS_POOL_WORKERS > 0`，所以 `0` 与负数等价，都表示"不建进程池"；而 `indexer.py` 在 `pool` 为 `None` 时改走当前事件循环里内联执行。默认值 `1` 意味着"默认就开池"。另外 `restart_pool()` 重建池时**没有**传 `mp_context=mp.get_context("spawn")`，与首次创建不一致——首次用 spawn 是为了避开 fork 与事件循环的冲突，重启那次退回了平台默认。

**误解七：以为 `CORS_CONFIG` 会与默认值合并。** 它是 `Field(default_factory=lambda: {...})`，默认值本身完整（`allow_origins`、`allow_credentials`、`allow_methods`、`allow_headers` 四项）。一旦通过环境变量给了部分 JSON，`pydantic-settings` 会**整块替换**而不是逐键合并，缺的键就真的缺了，`app.py` 里 `**settings.CORS_CONFIG` 展开给 `CORSMiddleware` 时可能直接 `TypeError`。`default_factory` 在这里只解决"可变默认值不共享"，不解决"部分覆盖"。

**误解八：以为类型标注能挡住所有坏值。** `LOG_LEVEL: str = "info"` 只要求是字符串，写 `"20"` 也能过；`logger.py` 拿它去做 `logging.getLevelName("20".upper())`，得到的是字符串 `"Level 20"`，不是整数级别，随后 `handler.setLevel(...)` 会在一个跟配置命名毫无关系的位置报错。**类型对、语义错的值，`Settings` 一个都挡不住。**

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `backend/settings.py` | `Settings` | 十七个字段、`extra="allow"`、`CORS_CONFIG` 的 `default_factory` |
| `backend/settings.py` | `_validate_values` | `mode="before"` 校验器：非字典拦截、路径 `abspath`、`TFY_HOST` 派生、本地模式豁免 |
| `backend/types.py` | `ConfiguredBaseModel` | 嵌套配置模型的共同基类，只做 `use_enum_values=True` |
| `backend/types.py` | `MetadataStoreConfig` | `provider` 必填 + `config` 自由字典 |
| `backend/types.py` | `VectorDBConfig` | `provider` / `local` / `url` / `api_key` / `config` 五段分工 |
| `backend/types.py` | `QdrantClientConfig` | `extra="allow"` 的"配置的配置"，含 `port` / `grpc_port` / `prefer_grpc` 等 |
| `backend/modules/vector_db/qdrant.py` | `QdrantVectorDB` | 把 `VECTOR_DB_CONFIG.config` 展开成客户端参数，并在 `port` 缺失时从 URL 推 |
| `backend/modules/model_gateway/model_gateway.py` | `ModelGateway` | `MODELS_CONFIG_PATH` 的唯一真实读取点，`open()` 与 `yaml.safe_load` |
| `backend/modules/model_gateway/model_gateway.py` | `MAX_CACHE_SIZE` | 与 `PROCESS_POOL_WORKERS` 同为进程级常量，但它是硬编码不是配置 |
| `backend/logger.py` | `LOG_LEVEL` | 配置的第一个消费者，模块级就把 `settings.LOG_LEVEL` 转成 handler 级别 |
| `backend/server/app.py` | `PROCESS_POOL_WORKERS` | 决定建不建进程池；`restart_pool` 与首次创建参数不一致 |

## 参考

- [pydantic-settings 官方文档](https://docs.pydantic.dev/latest/concepts/pydantic_settings/)：`BaseSettings` 如何从环境变量收集字段、复杂字段（字典、嵌套模型）为什么要求 JSON 形态，以及 `extra` 取值的实际效果。
- [pydantic 校验器文档](https://docs.pydantic.dev/latest/concepts/validators/)：`model_validator(mode="before")` 的调用时机——它在字段校验之前拿到原始输入，所以这里只能用字典语义，不能假设任何类型。
- [cognita 官方仓库](https://github.com/truefoundry/cognita)：`backend/settings.py` 与 `compose.env`、`truefoundry.yaml` 三份环境样例的对照，本文所有字段与默认值的出处。
- [Docker Compose 环境变量](https://docs.docker.com/compose/environment-variables/)：`environment:` 列表与 `env_file` 的区别，解释了 `compose.env` 里的键为什么必须以大写原样出现在容器里。

## 与主核 / AI 的关系

主核的配置面是"命令行 + 配置文件 + 环境变量"三路并存，且没有一处像 `Settings` 这样在 import 期做一次集中裁决。对照这一页，五条工程启示：

1. **配置错误的报错时机，比报错消息更重要。** `settings = Settings()` 把失败点钉在进程启动的第一个毫秒，代价是无法测试，收益是永远不会有"半套配置的进程在跑"。给 agent 设计配置入口时，先决定"错在第几毫秒报"，再决定消息怎么写——顺序反过来就会写成一条永远打不出来的友好提示。
2. **"必填"在类型上不可见时，必须有一条能读的注释或者一节文档。** `ML_REPO_NAME: str = ""` 在类型上完全可选，它的必填性藏在 `_validate_values` 最后一个 `if` 里。这类"隐形必填"是接手项目时最贵的一类知识。
3. **派生值不要和声明字段混在同一个命名空间里。** `TFY_LLM_GATEWAY_URL` 靠 `extra="allow"` 活着，于是它既没有类型提示、也没有文档，只能靠 grep 找。要么把它声明成字段并接受框架的顺序保证，要么给它一个独立的命名空间（比如 `settings.derived.llm_gateway_url`）。
4. **字符串真值与布尔字段是两件事。** `mode="before"` 里看到的是 `"false"` 这个非空字符串，判真；字段校验后是 `False`，判假。任何"在校验器里提前判断某个开关"的代码都要先显式转换，否则同一个变量在流程的两端有两种语义。
5. **宽松的 `extra` 策略要用日志补偿。** `allow` 让拼写错误静默通过，那就该在构造完成后把所有"未声明的键"打一条日志——多写五行，能省掉后来者半小时的"为什么这个变量没生效"。
