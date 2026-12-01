---
project: flashrank
feature: cache-dir
title: 缓存目录与惰性准备
page_type: feature
schema_version: 1
refs:
  - path: flashrank/Ranker.py
    symbols: [_prepare_model_dir, cache_dir, model_dir, model_path]
---
## 一句话职责

把模型定位拆成 `cache_dir → model_dir → model_path` 三级路径，并在权重文件缺失时惰性触发下载。

## 机制是什么

**路径规划发生在 `Ranker.__init__` 的第 51–54 行，一共四行**：

```python
self.cache_dir: Path = Path(cache_dir)
self.model_dir: Path = self.cache_dir / model_name
model_file = model_file_map[model_name]
self.model_path = self.model_dir / model_file
```

**用 `pathlib.Path` 而不是字符串拼接，是这里唯一的实现选择。** `/` 运算符负责加分隔符，**在不同平台上自动适配**。`cache_dir` 参数可以是字符串（`default_cache_dir = "/tmp"`），构造时统一转成 `Path`。

**三级路径各有语义**：`cache_dir` 是所有模型的公共根（默认 `/tmp`，README 的 Lambda 示例用 `/opt`）；`model_dir = cache_dir / model_name` 把每个模型隔离到自己的子目录；`model_path = model_dir / model_file` 指向具体 ONNX/GGUF 文件。**模型名既是注册表键，又是目录名**——`ms-marco-TinyBERT-L-2-v2` 既是 `model_file_map` 的键，也是解压目录名。

**`_prepare_model_dir`（第 72–84 行）只做两件事**：

```python
if not self.cache_dir.exists():
    self.logger.debug(f"Cache directory {self.cache_dir} not found. Creating it..")
    self.cache_dir.mkdir(parents=True, exist_ok=True)

if not self.model_path.exists():
    self.logger.info(f"Downloading {model_name}...")
    self._download_model_files(model_name)
```

**第一个检查是「目录缺失就建」**，`parents=True` 让多级父目录一起创建，`exist_ok=True` 让并发或重复初始化不报错。**日志用 `debug` 级别**——创建目录是常规准备动作。

**第二个检查是「文件缺失就下」**，`if not self.model_path.exists()` 是唯一的下载触发条件。**日志用 `info` 级别**——下载是昂贵动作，值得让用户看见。**注意检查的是最终权重文件 `model_path`，不是 zip 或目录**——只要权重文件在，就不重新下载，即使其他配置文件缺失也不会触发。

## 怎么实现的

**调用顺序固定：日志 → 路径 → 准备 → 后端。** `Ranker.__init__` 第 48 行先 `logging.basicConfig`，第 51–54 行算路径，第 55 行 `self._prepare_model_dir(model_name)`，第 57 行起才构造 `llm_model` 或 `session`。**这个顺序保证后端构造时 `model_path` 一定存在**——不会出现 `InferenceSession` 打开不存在文件的半成品状态。

**惰性准备让 `Ranker(...)` 的构造成本可控。** 第一次用某个模型时下载 + 解压，之后每次只做两次 `exists()` 检查（一次目录、一次文件）。**README 的 Lambda 部署模式正是利用这一点：预热时下载到 `/opt`，warm 调用时直接读缓存**。

**`model_path.exists()` 的粒度是「整个权重文件」。** ONNX 模型实际上还需要 `config.json`、`tokenizer.json`、`special_tokens_map.json`、`tokenizer_config.json` 等配套文件（见 `_get_tokenizer`），但 `_prepare_model_dir` 只检查 ONNX 文件本身。**如果权重在但配套文件被删，`_get_tokenizer` 会在后面 `open()` 时抛 `FileNotFoundError`**——这是「检查点选得太窄」的一个边界。

**日志级别的分工很清晰。** 目录创建是 `debug`（默认 INFO 级别下不可见），下载是 `info`（默认可见）。**`log_level` 参数通过 `getattr(logging, log_level.upper(), logging.INFO)` 设置，非法值退到 INFO**——所以默认情况下用户只会看到「Downloading ...」这一行。

## 关键取舍

**源码事实：** `flashrank/Ranker.py`（250 行）第 51–54 行用 `Path(cache_dir)`、`cache_dir / model_name`、`model_file_map[model_name]` 拼出三级路径；`_prepare_model_dir`（72–84 行）用 `self.cache_dir.mkdir(parents=True, exist_ok=True)` 建目录、`if not self.model_path.exists(): self._download_model_files(model_name)` 触发下载，分别用 `logger.debug` 与 `logger.info`。`default_cache_dir = "/tmp"`（`Config.py` 第 10 行）。

**架构推论：** 「三级路径」让根目录可替换（Lambda 用 `/opt`），模型间互不干扰。

**架构推论：** 「exist_ok=True + exists() 检查」让初始化幂等，重复构造 Ranker 不会重复下载。

**架构推论：** 「只检查权重文件」让准备逻辑极简，但对配套配置文件的缺失没有防御。

**架构推论：** 「下载用 INFO、建目录用 DEBUG」用日志级别区分昂贵动作与常规动作。

**架构推论：** 「模型名既是键又是目录名」让注册表与缓存布局对齐，减少一层映射。

**而有一处主核明显更强：** 主核用 `pg_settings.source` 与 `pg_locks` 能观察配置来源和并发初始化状态；flashrank 的缓存准备没有锁，**两个进程同时首次下载同一模型会各自下载并覆盖 zip，缺少互斥保护**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `flashrank/Ranker.py` | `_prepare_model_dir` | 惰性准备检查方法 |
| `flashrank/Ranker.py` | `cache_dir` | 缓存根路径 |
| `flashrank/Ranker.py` | `model_dir` | 单模型目录 |
| `flashrank/Ranker.py` | `model_path` | 权重文件完整路径 |

## 参考

- [flashrank 源码仓库](https://github.com/PrithivirajDamodaran/FlashRank)
- [flashrank 源码：flashrank/Ranker.py](https://github.com/PrithivirajDamodaran/FlashRank/blob/main/flashrank/Ranker.py)
- [flashrank Deployment patterns（README）](https://github.com/PrithivirajDamodaran/FlashRank#deployment-patterns)

## 与主核 / AI 的关系

**三级路径 `cache_dir → model_dir → model_path` 对应主核的 `data_directory → base/ → relfilenode`。** PG 用 `data_directory` 指定根，`base/<database oid>/` 隔离数据库，`relfilenode` 定位物理文件；flashrank 用 `cache_dir`（默认 `/tmp`）、`cache_dir / model_name`、`model_dir / model_file` 三层定位权重。**都是「根 + 逻辑分区 + 具体文件」的层次结构**。

**`_prepare_model_dir` 的「缺则建、缺则下」对应主核的初始化幂等性。** `cache_dir.mkdir(parents=True, exist_ok=True)` 用 `exist_ok=True` 保证重复调用不报错，`if not self.model_path.exists(): self._download_model_files(...)` 保证已缓存模型不重复下载。主核里 `InitPostgres` 对数据目录的检查、`CREATE TABLE IF NOT EXISTS` 都是同一类幂等纪律。

**日志级别随流程变化，对应主核的 `log_min_messages`。** `_prepare_model_dir` 里「创建目录」用 `logger.debug`，「下载模型」用 `logger.info`——**用日志级别区分「常规准备」与「昂贵动作」**。PG 里 `DEBUG` / `INFO` / `NOTICE` 的划分也是这个意图：真正影响用户的动作才升到 INFO/NOTICE。

**默认 `/tmp` 的部署陷阱对应主核的 `PGDATA` 权限校验。** README 明说 Lambda 只读文件系统下要用 `cache_dir="/opt"`；PG 启动时会严格校验 `PGDATA` 存在、属主正确、权限 0700。**flashrank 只在 `mkdir` 失败时抛文件系统异常，没有主动的权限/只读检查**——这是轻量的代价。

对 agent 工程最直接的价值有五条。其一，**路径拆成三级**：根目录、逻辑分区、具体文件，便于替换某一级。其二，**准备动作要幂等**：`exist_ok=True` + `exists()` 检查让重复初始化安全。其三，**昂贵动作要打 INFO 日志**：下载、初始化这类动作值得让用户看见。其四，**默认缓存目录要考虑只读环境**：`/tmp` 适合本地，serverless 需覆盖。其五，**检查放在消费之前**：后端构造前先保证文件存在，避免半初始化状态。
