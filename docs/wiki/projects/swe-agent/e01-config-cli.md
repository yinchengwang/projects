---
project: swe-agent
feature: config-cli
title: YAML 配置与命令行合并
page_type: feature
schema_version: 1
refs:
  - path: sweagent/run/common.py
    symbols: [BasicCLI, ConfigHelper, AutoCorrectSuggestion, get_config]
  - path: sweagent/utils/config.py
    symbols: [_convert_path_to_abspath, load_environment_variables]
---
## 一句话职责

把默认 YAML、多个 `--config` 文件、命令行覆盖与环境变量合并成一个经 Pydantic 校验的配置对象。

## 机制是什么

**`BasicCLI` 的 docstring 说明动机**：它基于 `pydantic-settings`，「In principle you could just initialize these via `CliApp.run`, however, we also want to add a `--config` option to load additional config files and some other things.」

**配置来源有四类**，优先级从低到高：
1. 默认配置文件（`CONFIG_DIR / "default.yaml"`，可由 `--no_config_file` 关闭）；
2. 多个 `--config` 文件（按给出顺序 `merge_nested_dicts` 深合并）；
3. 命令行 `--agent.model.name=...` 等点分路径覆盖（`_parse_args_to_nested_dict`）；
4. 环境变量（`BaseSettings` 的 `env_prefix="SWE_AGENT_"`）。

**`ConfigHelper`** 把 Pydantic 配置类转成可读帮助文本——递归展示字段、描述与 `--help_option <full_name>` 提示。

**`AutoCorrectSuggestion`** 处理历史遗留参数：如 `model → agent.model.name`、`data_path` 给出「SWE-A 1.0 不再支持，改用 `--problem_statement.*`」的提示。

## 怎么实现的

**`BasicCLI.get_config()`（`common.py` 227 行起）分四步**：

**Step 1** 用 argparse 加 `--config`（`action="append"`）、`-h`、`--help_option`、`--no_config_file`、`--print_config`；`parse_known_args()` 只吃掉这些，其余留给 Pydantic。

**Step 2** 处理帮助：`--help` 打印 `help_text`（由各 run 脚本的模块 docstring + `ConfigHelper().get_help(RunSingleConfig)` 拼成）；`--help_option` 用 `rpartition(".")` 拆出 module/name，`__import__` 后取类型再打印帮助。

**Step 3** 合并配置：
```python
config_merged = {}
config_files = []
if cli_args.config:
    for _f in cli_args.config:
        _loaded = yaml.safe_load(Path(_f).read_text())
        merge_nested_dicts(config_merged, _loaded)
elif self.default_settings and not cli_args.no_config_file:
    config_file = self.default_config_file
    ...
```
**`merge_nested_dicts()` 来自 `sweagent/utils/serialization.py`**——深合并而非浅覆盖。

**Step 4** 把剩余 CLI 参数写成嵌套 dict 再合并：`_parse_args_to_nested_dict()` 把 `--agent.model.name=gpt-4o` 拆成 `{"agent": {"model": {"name": "gpt-4o"}}}`，数字字符串转 int，最后 `merge_nested_dicts(config_merged, ...)`。

**`maybe_show_auto_correct()`** 在真正构造配置前扫描 CLI 参数，命中旧参数名就打印 Panel 提示。

**错误处理**：`_VALIDATION_ERROR_HELP_TEXT` 专门解释 Pydantic union 类型为何报多行错；`_SETTING_ERROR_HINTS` 提示常见错误（用 `--num-workers` 而非 `--num_workers`、漏了层级 `--model.name` 而非 `--agent.model.name`）。**「用户会犯的错」被编码进帮助文本**。

**`utils/config.py` 的路径处理**：
- `_convert_path_to_abspath(path)`：相对路径基于 `SWE_AGENT_CONFIG_ROOT` 环境变量或 `REPO_ROOT`，`resolve()` 成绝对路径；
- `_convert_paths_to_abspath()`：批量版；
- `_strip_abspath_from_dict()`：递归把能识别为路径的字符串转回相对路径（用于写 replay config）；
- `load_environment_variables(path)`：`path=None` 时先找 cwd 的 `.env`，再找仓库根的 `.env`，用 `dotenv.load_dotenv()` 加载。

**`TemplateConfig.model_post_init()` 与 `Bundle.validate_tools()` 都调 `_convert_path_to_abspath()`**——演示路径与 bundle 路径统一以配置根为基准。

## 关键取舍

**源码事实：** `sweagent/run/common.py`（387 行）`BasicCLI` docstring（196–205 行）说明基于 pydantic-settings 但要额外支持 `--config`；`get_config()`（227 行起）分四步合并；`_parse_args_to_nested_dict()`（149–183 行）把点分路径转嵌套 dict；`AutoCorrectSuggestion`（73–100 行）；`_VALIDATION_ERROR_HELP_TEXT`（50–61 行）解释 union 类型报错；`_SETTING_ERROR_HINTS`（63–70 行）列出常见错误。`sweagent/utils/config.py`（80 行）`_convert_path_to_abspath()`（42–53 行）用 `SWE_AGENT_CONFIG_ROOT` 或 `REPO_ROOT`；`load_environment_variables()`（60–80 行）先 cwd 后仓库根找 `.env`。

**架构推论：** 「四来源合并」让同一份配置既能写进文件版本化、又能命令行临时覆盖、还能用环境变量注入密钥。

**架构推论：** 「深合并而非覆盖」让多个小 config 可以叠加，但也让「哪个文件最后改了某字段」难以追踪。

**架构推论：** 「自动纠错提示」承认参数名历史包袱，用引导而非静默兼容。

**架构推论：** 「路径相对配置根」让同一份 config 可在不同 cwd 下复用。

**而有一处主核明显更强：「配置来源的可查询性」。** 主核 `engine/db` 的 `engine/db/src/common/config.h` 集中定义所有数值常量，`engine/db/docs/MODALITIES.md` 记录坑编号；swe-agent 的 `merge_nested_dicts()` 合并后**不保留来源信息**，`_config_files` 是事后挂上的属性（`getattr(agent, "_config_files", ["no_config"])[0]`），无法回答「当前 `per_instance_cost_limit` 来自哪个文件」。

对 agent 工程的五条启示：其一，**配置来源分层且优先级明确**（默认→文件→CLI→env）。其二，**深合并支持配置叠加**，但要额外记录来源。其三，**旧参数名用提示而非静默兼容**。其四，**路径基准显式化**（`SWE_AGENT_CONFIG_ROOT`）。其五，**把用户常见错误编进帮助文本**，降低调试成本。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `sweagent/run/common.py` | `BasicCLI` | 四来源配置合并入口 |
| `sweagent/run/common.py` | `get_config` | argparse + 合并 + Pydantic 校验 |
| `sweagent/run/common.py` | `ConfigHelper` | 配置类 → 可读帮助文本 |
| `sweagent/run/common.py` | `AutoCorrectSuggestion` | 旧参数名纠正提示 |
| `sweagent/utils/config.py` | `_convert_path_to_abspath` | 相对路径以配置根为基准 |
| `sweagent/utils/config.py` | `load_environment_variables` | 加载 cwd/仓库根的 .env |

## 参考

- [SWE-agent 源码：common.py](https://github.com/SWE-agent/SWE-agent/blob/main/sweagent/run/common.py)
- [Pydantic Settings 文档](https://docs.pydantic.dev/latest/concepts/pydantic_settings/)
- [SWE-agent 配置教程](https://swe-agent.com/latest/usage/cl_tutorial/)

## 与主核 / AI 的关系

配置合并层与主核（多模态数据库内核 `engine/db/`）在「**多处定义的值如何收敛成唯一运行时真相**」这个问题上同构。

**`merge_nested_dicts()` 四来源合并对应主核 `engine/db/src/common/config.h` 的集中常量定义**：主核把所有魔法数字收进一个头文件，swe-agent 把默认/文件/CLI/env 收进一个 `config_merged` 字典——**「单一运行时配置对象」是共同目标**。

**`_convert_path_to_abspath()` 的 `SWE_AGENT_CONFIG_ROOT` 对应主核的相对路径/根目录约定**：配置与代码解耦，同一份配置在不同 cwd 下可复用。

**`AutoCorrectSuggestion` 对应主核 `engine/db/include/db.h` 的 `DB_E_INVAL`**：旧参数名是无效输入，但选择「提示」而非「报错」，是向后兼容与严格校验的折中。

**`env_prefix="SWE_AGENT_"` 对应主核的环境变量覆盖机制**：`.env` 注入密钥不进版本库，等价于配置系统中「敏感值外置」的纪律。

**`--print_config` 对应主核 `engine/db` 的查询接口**：把最终生效配置打印出来，让人能回答「实际跑的是什么」。

**但有一处主核明显更强：「配置来源的可追踪性」。** 主核 `engine/db` 的公共 API 与文档对数据来源、错误码有明确契约；swe-agent 的 `_config_files` 只是事后挂到 agent 上的属性，**合并后的字段不携带来源标记**，`print_config` 只给最终值，不给「来自哪个文件第几行」。

**对 AI 工程，本页五条启示。** 其一，**配置优先级显式化并在文档中写清**。其二，**深合并支持叠加，但要配一个来源追踪表**。其三，**参数纠错用提示面板**，降低用户挫败感。其四，**路径基准显式环境变量化**。其五，**提供 `--print_config` 式的最终配置导出**，便于复现实验。
