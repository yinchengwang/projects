---
project: swe-agent
feature: swe-env
title: 沙箱环境与仓库复位
page_type: feature
schema_version: 1
refs:
  - path: sweagent/environment/swe_env.py
    symbols: [SWEEnv, EnvironmentConfig, communicate, reset, hard_reset]
  - path: sweagent/environment/repo.py
    symbols: [Repo, GithubRepoConfig, LocalRepoConfig, _get_git_reset_commands]
---
## 一句话职责

把 Docker/local 等不同部署抽象成统一的 `SWEEnv` 会话，负责仓库投放、基线复位与命令执行。

## 机制是什么

**`SWEEnv` 的 docstring 说它是「the environment in which we solve the tasks」**，构造参数是 `deployment: AbstractDeployment`、`repo`、`post_startup_commands`、`hooks`、`name`。**真正执行 shell 的不是 SWEEnv 自己，而是 SWE-ReX 的 deployment/runtime**——SWE-agent 只做封装。

**默认部署是 Docker**：`EnvironmentConfig.deployment` 的 `default_factory` 是 `DockerDeploymentConfig(image="python:3.11", python_standalone_dir="/root")`。`from_config()` 里 `get_deployment(config.deployment)` 把配置变成运行时对象。Docker / local / modal / dummy 的具体差异全在 SWE-ReX 侧消化。

**仓库来源是一个 `Repo` Protocol**：`base_commit`、`repo_name`、`copy(deployment)`、`get_reset_commands()`。内建实现有 `PreExistingRepoConfig`（容器根已有）、`LocalRepoConfig`（从宿主机上传）、`GithubRepoConfig`（在容器内 clone）、`SWESmithRepoConfig`（镜像 targeted fetch）。**「仓库来源可插拔」让同一套 agent 能跑 SWE-bench、本地项目和 GUI 环境**。

**三级复位语义**：
- `reset()`——`cd /` → `_copy_repo()` → `_reset_repository()` → `on_environment_startup()`；
- `hard_reset()`——`close()` + `start()`，完全重启 deployment；
- `start()`——`_init_deployment()` → `reset()` → 跑 `post_startup_commands`。

## 怎么实现的

**`communicate()`（197–232 行）**是唯一的会话命令入口：
```python
rex_check = "silent" if check else "ignore"
r = asyncio.run(self.deployment.runtime.run_in_session(
    BashAction(command=input, timeout=timeout, check=rex_check)))
output = r.output
if check != "ignore" and r.exit_code != 0:
    ...
    if check == "raise":
        self.close()
        raise RuntimeError(msg)
```
`check` 三态：`ignore`（不取 exit code，最稳定）、`warn`（取但不抛）、`raise`（失败先 `close()` 再抛）。**「失败时主动关闭环境」避免留下半死会话**。

**`_get_git_reset_commands()`（repo.py 31–39 行）**是六步清理：
```python
["git fetch", "git status", "git restore .", "git reset --hard",
 f"git checkout {shlex.quote(base_commit)}", "git clean -fdq"]
```
`_reset_repository()` 拼成 `cd /<repo> && export ROOT=$(pwd -P) && <六步>`，`check="raise"`、`timeout=120`（注释「Sometimes this is slow because it rebuilds some index」）。**每条命令都 `shlex.quote()`，base_commit 不拼进裸 shell**。

**`GithubRepoConfig.copy()`（163–187 行）**用 `GITHUB_TOKEN` 拼 URL（`_get_url_with_token()`），在容器里 `mkdir /<repo> && git init && git remote add origin ... && git fetch --depth 1 origin <commit> && git checkout FETCH_HEAD`。`repo_name` 是 `org__repo` 形式（`_parse_gh_repo_url`）。**浅克隆 + 精确 commit 是可复现性的基础**。

**`LocalRepoConfig.copy()`（109–119 行）**先 `check_valid_repo()`：用 GitPython 检查仓库存在、`is_dirty()`（测试环境除外），然后 upload 整目录到 `/<repo>`，`chown -R root:root`，失败抛 RuntimeError。

**`_init_deployment()`** 启动 deployment、创建 bash session（`startup_source=["/root/.bashrc"]`, `startup_timeout=10`），设置 `LANG=C.UTF-8`、`LC_ALL=C.UTF-8`、`PIP_PROGRESS_BAR=off`、`PAGER=cat`——**环境细节被固定下来以保证 agent 行为可复现**。

**`read_file` / `write_file` / `set_env_variables` / `execute_command`** 都只是对 runtime 对应方法的薄封装；`set_env_variables` 用 `shlex.quote()` 拼 `export`，`execute_command` 是「independent of the session (i.e., as a subprocess)」。

## 关键取舍

**源码事实：** `sweagent/environment/swe_env.py`（276 行）`EnvironmentConfig.deployment` 默认 `DockerDeploymentConfig(image="python:3.11", python_standalone_dir="/root")`（27–30 行）；`communicate()`（197–232 行）`check="raise"` 失败时先 `self.close()`；`hard_reset()`（128–133 行）= `close() + start()`；`_reset_repository()`（149–166 行）`timeout=120` 并注明「rebuilds some index」。`sweagent/environment/repo.py`（258 行）`_get_git_reset_commands()`（31–39 行）六步，`shlex.quote(base_commit)`；`GithubRepoConfig.copy()`（163–187 行）`git fetch --depth 1 origin <commit> && git checkout FETCH_HEAD`；`LocalRepoConfig.check_valid_repo()`（98–107 行）拒绝 dirty 仓库。

**架构推论：** 「deployment 抽象交给 SWE-ReX」让 swe-agent 专注 agent 逻辑，代价是运行时行为要靠外部库保证。

**架构推论：** 「六步 git 清理」把可复现基线写成显式命令序列，而不是依赖容器快照。

**架构推论：** 「失败即 close」避免半死会话继续接收命令产生更难诊断的状态。

**架构推论：** 「check 三态」区分了稳定性优先与严格性优先的场景。

**而有一处主核明显更强：「恢复的原子性与持久化保证」。** 主核 `engine/db/src/wal/recovery.c/h` 做分析/重放/回滚，`wal_group.c` 做 group commit，`engine/db/src/common/crc.c/h` 提供 crc32 校验；swe-agent 的 `hard_reset()` 只是 destroy + recreate 容器，**没有事务性恢复、没有日志重放，重试一次就丢掉上一次环境的全部状态**。

对 agent 工程的五条启示：其一，**执行环境抽象要与决策逻辑解耦**（SWE-ReX 负责 runtime）。其二，**基线复位要显式列出命令**，不要隐含在镜像里。其三，**失败时主动销毁环境**，避免脏会话。其四，**校验和引用要 quote**，防止 commit/路径注入。其五，**reset 与 hard_reset 分级**，轻量复位与完全重启分开。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `sweagent/environment/swe_env.py` | `SWEEnv` | 统一环境会话封装 |
| `sweagent/environment/swe_env.py` | `EnvironmentConfig` | deployment/repo/启动命令配置 |
| `sweagent/environment/swe_env.py` | `communicate` | 会话内命令执行（check 三态） |
| `sweagent/environment/swe_env.py` | `reset` / `hard_reset` | 轻量复位 / 完全重启 |
| `sweagent/environment/repo.py` | `Repo` | 仓库来源协议 |
| `sweagent/environment/repo.py` | `GithubRepoConfig` | 容器内浅克隆到指定 commit |
| `sweagent/environment/repo.py` | `LocalRepoConfig` | 宿主机仓库上传 + dirty 检查 |
| `sweagent/environment/repo.py` | `_get_git_reset_commands` | 六步基线清理 |

## 参考

- [SWE-agent 源码：swe_env.py](https://github.com/SWE-agent/SWE-agent/blob/main/sweagent/environment/swe_env.py)
- [SWE-ReX 仓库](https://github.com/SWE-agent/SWE-ReX)
- [SWE-bench 数据集与评测](https://www.swebench.com/)

## 与主核 / AI 的关系

沙箱环境与仓库复位层和主核（多模态数据库内核 `engine/db/`）在「**如何把系统带回一个已知一致状态**」这个问题上同构。

**`_get_git_reset_commands()` 六步清理对应主核 `engine/db/src/wal/recovery.c/h`**：分析/重放/回滚是数据库把崩溃后的状态拉回一致点，git fetch/reset/checkout/clean 是工作树把修改后状态拉回 `base_commit`——**两者都把「恢复」定义为一组显式、可复现的操作**。

**`hard_reset()` = close + start 对应主核 `engine/db/src/storage/pager.c` 的 buffer pool 生命周期**：`pager.c/h` 负责页读写与 Clock 置换，关闭再打开意味着缓存全丢、从磁盘重载；`hard_reset()` 也丢掉整个容器状态重新开始。

**`communicate()` 的 `check` 三态对应主核 `db_exec()` 的 `DB_E_*` 返回码语义**：`ignore`/`warn`/`raise` 是对错误严重性的分级处理，`DB_E_IO`/`DB_E_CORRUPT`/`DB_E_TXN` 也是让调用方按严重性分支。

**`shlex.quote()` 的 commit 引用对应主核 `engine/db/src/query/parser.c/h` 的参数化处理**：SQL 参数化防注入，shell quote 防命令注入——**外部输入进入解释器前必须转义**。

**`Repo` Protocol 对应主核 `engine/db/src/spi/storage_am.h` 的存储 AM 接口**：多种来源（preexisting/local/github/swesmith）实现同一协议，调用方只依赖协议。

**但有一处主核明显更强：「恢复的持久性与校验」。** 主核 `engine/db/src/wal/` 的 append / 截断 / 扫描 + `engine/db/src/common/crc.c/h` 的 crc32 保证日志不被静默损坏，`wal_group.c` 的 group commit 给出持久化协议；swe-agent 的 `hard_reset()` 是破坏性重建，**没有日志、没有校验、无法恢复到「上一步执行到哪」的中间一致点**。

**对 AI 工程，本页五条启示。** 其一，**环境抽象独立一层**，决策代码不碰 deployment 细节。其二，**基线复位显式化**，六步 git 命令比镜像快照更可审计。其三，**失败销毁环境**，脏会话比无会话更危险。其四，**所有外部字符串 quote**，commit/URL/路径都不能裸拼。其五，**reset 分级**，轻量复位与完全重启要分开，匹配重试的不同阶段。
