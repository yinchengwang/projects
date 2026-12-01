---
project: swe-agent
feature: tool-handler
title: 工具装配与命令拦截
page_type: feature
schema_version: 1
refs:
  - path: sweagent/tools/tools.py
    symbols: [ToolConfig, ToolHandler, should_block_action, state_commands, get_state]
  - path: sweagent/tools/bundle.py
    symbols: [Bundle, validate_tools, hidden_tools]
  - path: sweagent/tools/commands.py
    symbols: [Command, invoke_format, BASH_COMMAND]
---
## 一句话职责

把 YAML 定义的命令 bundle 装配成可执行工具集，并在动作执行前做封禁、去重与多行保护。

## 机制是什么

**`ToolConfig` 是「工具集合」的配置模型**，`ToolHandler` 的 docstring 列出四项职责：「Install the tools / Parse commands and handle multiline commands / Decide if an action should be blocked / Get the current state of the environment」。

**三层对象关系**：
- `Bundle`（`bundle.py`）——指向一个目录，加载其中的 `config.yaml`，产出 `commands` 与 `state_command`；
- `Command`（`commands.py`）——单个可执行命令，有 `name` / `docstring` / `signature` / `end_name` / `arguments`；
- `ToolHandler`（`tools.py`）——把多个 bundle 的 commands 汇总、校验、安装进环境，并提供拦截与状态查询。

**`BASH_COMMAND`（commands.py 208–223 行）是内建兜底工具**：`name="bash"`、`signature="<command>"`、`docstring="runs the given command directly in bash"`，一个 required 的 `command` 参数。`ToolConfig.enable_bash_tool=True` 时它会被自动加入 `commands`。

**三道安全闸门**：
1. `blocklist`——`startswith` 匹配（vim/vi/emacs/nano/nohup/gdb/less/tail -f/python -m venv/make）；
2. `blocklist_standalone`——精确匹配整个 action（python/python3/ipython/bash/sh/.../su）；
3. `block_unless_regex`——命中名字但正则不匹配就封（radare2/r2 必须带 `-c`）。

## 怎么实现的

**`Bundle.validate_tools()`（bundle.py 22–41 行）**做四件事：把 `path` 转绝对路径、检查目录存在、读 `config.yaml` 成 `BundleConfig`、校验 `hidden_tools` 都在配置的工具名里。`commands` 属性把每个工具字典变成 `Command(name=tool, **tool_config)`，**过滤掉 `hidden_tools`**。

**`ToolConfig.commands`（tools.py 167–191 行）**是 `cached_property`：先加 `BASH_COMMAND`（记录来源 `Path("<builtin>")`），再遍历 bundles；若 `command.name` 已在 `tool_sources` 就抛 `ValueError`——错误信息同时给出「First definition in」与「Duplicate definition in」，**重名工具是配置错误而非后者覆盖前者**。`tools` 属性再转成 OpenAI function-calling schema 列表。

**`model_post_init()`（198–224 行）**在配置加载时预热缓存（`self.commands` / `self.tools`），设置 `multi_line_command_endings`，生成 `command_docs = generate_command_docs(...)`，把 `format_error_template` 默认设为解析器的模板，并找出 `submit_command` 对应的 `submit_command_end_name`。**若关闭 bash 工具但解析器不是 `FunctionCallingParser`/`JsonParser` 会直接抛 ValueError**——因为无法保证命令来源可控。

**`ToolHandler.install()`** = `_install_commands(env)` + `reset(env)`。`_install_commands()` 上传 bundle 目录到 `/root/tools/<name>`，`chmod +x`，若有 `install.sh` 就 `source`，再用 `_check_available_commands()` 对每个命令跑 `which <command>`——**工具可用性在安装期就被探测**，缺失直接 `RuntimeError("Tool ... is not available in the container.")`。

**`get_state()`** 执行每个 bundle 的 `state_command`（`check="warn"`），再 `_get_state()` 读回 `/root/state.json` 并校验是 dict。**状态来自环境里真实写出的 JSON 文件**，不是 agent 的本地副本。

**`should_block_action()`（353–367 行）**三步：
```python
if any(action.startswith(f) for f in self.config.filter.blocklist): return True
if action in self.config.filter.blocklist_standalone: return True
name = action.split()[0]
if name in self.config.filter.block_unless_regex and not re.search(...): return True
```
注释说明 blocklist 针对「interactive commands like vim」。

**`guard_multiline_input()`** 委托 `_guard_multiline_input(action, self._get_first_multiline_cmd)`；后者只为在 `multi_line_command_endings` 或等于 `submit_command` 的命令建正则，按 match 起始位置排序取第一个。`_guard_multiline_input()` 把首行改成 `cmd << 'EOF'` 形式——**heredoc 保护防止多行参数被 shell 误解析**。

**`check_for_submission_cmd()`** 只查字符串 `<<SWE_AGENT_SUBMISSION>>`。

## 关键取舍

**源码事实：** `sweagent/tools/tools.py`（430 行）`ToolConfig.commands`（167–191 行）用 `tool_sources` 字典检测重名工具并抛 `ValueError`；`model_post_init()`（206–211 行）禁止非 function-calling/json 解析器关闭 bash；`should_block_action()`（353–367 行）三段拦截；`_check_available_commands()`（287–290 行）对每个命令 `which`。`sweagent/tools/bundle.py`（57 行）`validate_tools()`（22–41 行）校验路径、config.yaml 与 hidden_tools。`sweagent/tools/commands.py`（223 行）`BASH_COMMAND`（209–223 行）是内建命令，`invoke_format` 属性（102–131 行）支持自定义 signature 与默认 `cmd arg1 arg2`。`sweagent/tools/utils.py` 的 `_guard_multiline_input()`（8–36 行）用 heredoc 包装多行命令。

**架构推论：** 「重名即错误」比「覆盖」更安全——避免模型看到两个同名工具却不知道哪个生效。

**架构推论：** 「安装期探测可用性」把工具缺失变成启动失败而非运行时诡异行为。

**架构推论：** 「状态取自环境 JSON」让状态与真实环境一致，支持工具自定义 state_command 扩展。

**架构推论：** 「关闭 bash 需结构化解析器」承认自由文本解析器无法约束命令来源。

**而有一处主核明显更强：「能力协商的显式契约」。** 主核 `engine/db/src/spi/registry.c/h` 用虚拟表注册表做「名字 → StorageAM」映射，`engine/db/include/db.h` 用 `DB_E_NOTSUP` 表示「这张表/这个索引没这个能力」且明确不能悄悄改道；swe-agent 的 `blocklist` 只告诉模型「不支持」，没有区分「永久不支持」与「条件支持」，也没有能力查询接口。

对 agent 工程的五条启示：其一，**工具集要在启动时自检**（重名、可用性、解析器兼容）。其二，**拦截要放在唯一执行入口之前**，三段式覆盖前缀/精确/条件。其三，**状态从被管理的环境读回**，不维护易漂移的本地副本。其四，**多行参数用 heredoc 而非字符串拼接**。其五，**能力不支持要显式返回码**，像 `DB_E_NOTSUP` 一样可被程序分支处理。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `sweagent/tools/tools.py` | `ToolConfig` | 工具集合配置模型 |
| `sweagent/tools/tools.py` | `ToolHandler` | 安装/解析/拦截/状态四职责 |
| `sweagent/tools/tools.py` | `should_block_action` | 三段式 shell 拦截 |
| `sweagent/tools/tools.py` | `state_commands` / `get_state` | 从环境 JSON 读回状态 |
| `sweagent/tools/bundle.py` | `Bundle` | YAML bundle 装载 |
| `sweagent/tools/bundle.py` | `hidden_tools` | 隐藏工具白名单校验 |
| `sweagent/tools/commands.py` | `Command` | 命令定义与 invoke_format |
| `sweagent/tools/commands.py` | `BASH_COMMAND` | 内建 bash 工具 |

## 参考

- [SWE-agent 源码：tools.py](https://github.com/SWE-agent/SWE-agent/blob/main/sweagent/tools/tools.py)
- [SWE-agent 工具配置文档](https://swe-agent.com/latest/config/)
- [SWE-ReX 文档](https://github.com/SWE-agent/SWE-ReX)

## 与主核 / AI 的关系

工具装配与拦截层和主核（多模态数据库内核 `engine/db/`）在「**外部可调用能力如何注册、校验与约束**」这个问题上同构。

**「Bundle → Command → ToolConfig.commands」对应主核 `engine/db/src/spi/registry.c/h`**：注册表把名字映射到 StorageAM 实现，`bundle.py` 把 YAML 工具名映射到 `Command` 对象；两者都是「名字 → 可执行实现」的解析表。`ToolConfig.commands` 的重名检测对应注册表的唯一性约束。

**「安装期 which 探测」对应主核 `engine/db/src/spi/` 的能力协商**：`engine/db/include/db.h` 的 `DB_E_NOTSUP` 表示能力缺失必须显式报错；`_check_available_commands()` 的 `RuntimeError("Tool ... is not available in the container.")` 是同类纪律——**启动期就把能力缺失暴露，而不是留到运行时**。

**「should_block_action 三段拦截」对应主核 `engine/db/src/common/latch.h` 的 `latch_lock()` / `latch_unlock()` 协议**：两者都是全局约束，必须成对/统一入口执行，调用方无法绕过。

**「state 从 `/root/state.json` 读回」对应主核 `pager_get()` → `PageFrame`**：状态/数据必须来自被管理的真实对象，不信任本地缓存。

**「hidden_tools 过滤」对应主核 `engine/db/src/spi/index_am.h` 的能力标志**：某实现可以隐藏/不暴露某些操作，调用方只会看到可用集合。

**但有一处主核明显更强：「能力协商的标准化」。** 主核 `engine/db/src/spi/storage_am.h` / `index_am.h` / `pushdown.h` 是定稿接口，配合 `DB_E_NOTSUP` 形成「能做什么/不能做什么」的契约；swe-agent 的 blocklist 是硬编码字符串列表，隐藏工具只是配置过滤，**没有「查询某工具是否支持某参数组合」的结构化能力接口**。

**对 AI 工程，本页五条启示。** 其一，**工具注册要集中且唯一**，重名立即报错。其二，**启动期探测依赖**，缺工具就 fail-fast。其三，**拦截逻辑三段覆盖**，前缀/精确/条件一个不漏。其四，**状态读回自环境**，不缓存易漂移副本。其五，**能力边界用类型化返回码表达**，而非散落的字符串提示。
