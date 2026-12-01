---
project: private-gpt
feature: settings-profiles
title: 多 Profile 配置与环境发现
page_type: feature
schema_version: 1
refs:
  - path: private_gpt/settings/settings_loader.py
    symbols: [active_profiles, load_active_settings, load_settings_from_profile, merge_settings, discover_models_from_environment, discover_exporters_from_environment]
  - path: private_gpt/di.py
    symbols: [create_application_injector, create_loop_injector, get_injector, clean_global_injector, _INJECTOR_KEY]
---
## 一句话职责

把多份 YAML profile 按固定优先级深合并成运行时配置，并允许用环境变量动态追加模型与可观测导出器，同时把 injector 绑定到 asyncio loop 以避免跨进程污染。

## 机制是什么

**private-gpt 的配置不是一个文件，而是「profile 栈」。** `settings_loader.py` 模块导入时就计算 `active_profiles`：`["default"]` 起步，若任一 settings 目录存在 `settings.override.yaml` 就加 `"override"`，再追加 `PGPT_PROFILES` 环境变量逗号分隔的项，若在 unittest 中（`_test_profile = ["tests.fixtures"] in sys.modules`）再加 `"test"`。`unique_list` 保证不重复。**「default → override → 用户 profile → test」的优先级就是列表顺序**。

**`load_settings_from_profile(profile)` 按文件名规则找文件**：default → `settings.yaml`，override → `settings.override.yaml`，其他 → `settings-{profile}.yaml`；在多目录（`PGPT_SETTINGS_FOLDER` 逗号分隔）里**找到第一个就 break**，用 `load_yaml_with_envvars(f)` 解析 YAML（支持环境变量插值），非 dict 抛 `TypeError(f"Config file has no top-level mapping: {path}")`，全找不到抛 `FileNotFoundError`。

**`merge_settings(settings)` 用 `functools.reduce(deep_update, settings, {})`**——**后加载的 profile 深层覆盖先加载的**。这是「配置分层」的核心：基础配置在 `settings.yaml`，部署差异在 override 或 profile 文件里，不必复制整份配置。

**环境变量还能「追加列表项」而不是只覆盖标量。** `discover_models_from_environment` 解析 `PGPT_MODELS_<MODEL_ID>_<PARAMETER>[__<NESTED_PARAM>]`：model_id 与 param 都小写，`__` 生成嵌套 dict（如 `PGPT_MODELS_CLAUDE_CONFIG__TEMPERATURE=0.7` → `{"claude": {"config": {"temperature": "0.7"}, "name": "claude"}}`）；标量键与嵌套键冲突时抛 `ValueError`。`_set_nested_param` 的注释详细记录这些规则。`discover_exporters_from_environment` 同形解析 `PGPT_OBSERVABILITY_EXPORTERS_<ID>_<FIELD>[__<NESTED>]`，并对 `_EXPORTER_LIST_FIELDS = {"tags"}` 做逗号切分，`config.setdefault("type", exporter_id)` 让以类型命名的 id 免写 TYPE。**`load_active_settings` 最后把 discovered 项 append 到 `merged["models"]` 与 `merged["observability"]["exporters"]`，而不是替换**。

## 怎么实现的

**`di.py` 解决的是「injector 生命周期与 asyncio loop 对齐」。** 模块里有两个 RLock：`_global_injector_lock` 与 `_loop_injector_lock`，常量 `_INJECTOR_KEY = "_injector"`。`create_application_injector()` 用 `Injector(auto_bind=True)` 并 `binder.bind(Settings, to=unsafe_typed_settings)`——**把已加载的 Settings 对象直接绑成单例**。

**`create_loop_injector()` 先用 `asyncio.get_running_loop()` 拿到当前 loop，再 `setattr(loop, _INJECTOR_KEY, injector)`**——injector 挂在 loop 对象上而非纯全局。`get_injector()` 优先从当前 loop 取 injector；没有则在锁内回退到 global 或新建一个并挂到 loop；**`allow_to_generate_new_injectors=False` 时若 loop 上没有 injector 就抛 `InjectorNotFoundError` 并提示「PLEASE REVIEW YOUR USAGE OF THIS FUNCTION!」**——这是给严格场景的开关。不在 asyncio loop 中（`RuntimeError`）则走 `_global_injector`。

**`discard_inherited_injectors(loop=None)` 专门处理 fork 问题**：docstring 说「Drop injector references copied by fork without closing their resources.」——把 global 设为 None，并按 loop 删除 `_INJECTOR_KEY` 属性，**但不关闭资源**（因为复制来的句柄不能安全 close）。

**`clean_global_injector` 是异步清理**：遍历 `injector.binder._bindings`，对每个 interface `injector.get(interface)`，若实例有 `close` 就调用；若返回 awaitable 就 await；用 `contextlib.suppress(Exception)` 吞掉单个资源的清理错误，最后删除 loop 上的 injector。**「逐个资源清理 + 错误隔离」**避免了某一个 close 失败导致其余资源泄漏。

## 关键取舍

**源码事实：** `private_gpt/settings/settings_loader.py`（224 行）的 `active_profiles` 依次是 `["default"]` + override（若存在）+ `PGPT_PROFILES` 拆分 + `_test_profile`；`merge_settings` 用 `functools.reduce(deep_update, settings, {})`；`discover_models_from_environment` 的 docstring 原文「PGPT_MODELS_GPT4_API_KEY=sk-123 -> {"gpt4": {"api_key": "sk-123", "name": "gpt4"}}」。`private_gpt/di.py`（153 行）定义 `_INJECTOR_KEY = "_injector"`，`create_loop_injector` 把 injector `setattr` 到 loop；`discard_inherited_injectors` 的 docstring 是「Drop injector references copied by fork without closing their resources.」

**架构推论：** 「profile 栈 + deep_update」让配置可分层覆盖，但**只有「找到第一个文件就 break」**，多目录同名 profile 不会合并——与「profile 内合并」是两种不同语义。

**架构推论：** 「环境变量追加模型列表」让容器化部署无需改 YAML，但**值与 YAML 的类型可能不一致**（环境变量总是 str，docstring 里 temperature 是 `"0.7"` 字符串）——**类型安全靠下游 pydantic 转换**。

**架构推论：** 「injector 绑 loop」避免了全局单例在多 loop（如测试）里互相污染，但**引入 fork 后必须显式 `discard_inherited_injectors` 的运维纪律**。

**架构推论：** 「清理时 suppress 所有异常」保证清理流程走完，但**资源清理失败被静默吞掉**，排查泄漏时缺乏痕迹。

**而有一处主核明显更强：「配置来源与生效状态要可查询」。** private-gpt 的 `active_profiles` 是模块级变量，**没有「哪个字段来自哪个 profile / 环境变量」的查询接口**；PG 的 `pg_settings.source`（`postgresql.conf` / `ALTER SYSTEM` / user） precisely 回答这个问题。

对 agent 工程最直接的价值有五条。其一，**「配置要分层合并」**：default + override + 场景 profile。其二，**「容器部署要支持环境变量注入」**：且能追加列表项。其三，**「单例生命周期要绑定执行上下文」**：loop-scoped injector。其四，**「fork 后要显式丢弃继承引用」**：避免资源误用。其五，**「配置来源要可查询」**：agent 要能回答「这个值从哪来」。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `private_gpt/settings/settings_loader.py` | `active_profiles` | profile 优先级列表 |
| `private_gpt/settings/settings_loader.py` | `load_active_settings` | 合并并追加发现项 |
| `private_gpt/settings/settings_loader.py` | `load_settings_from_profile` | 按 profile 找 YAML |
| `private_gpt/settings/settings_loader.py` | `merge_settings` | deep_update 合并 |
| `private_gpt/settings/settings_loader.py` | `discover_models_from_environment` | 环境变量发现模型 |
| `private_gpt/settings/settings_loader.py` | `discover_exporters_from_environment` | 环境变量发现导出器 |
| `private_gpt/di.py` | `create_application_injector` | 创建 injector 并绑定 Settings |
| `private_gpt/di.py` | `create_loop_injector` | injector 挂到 asyncio loop |
| `private_gpt/di.py` | `clean_global_injector` | 逐个资源异步清理 |

## 参考

- [private-gpt 源码仓库](https://github.com/zylon-ai/private-gpt)
- [private-gpt 设置加载源码](https://github.com/zylon-ai/private-gpt/blob/main/private_gpt/settings/settings_loader.py)
- [PostgreSQL pg_settings 文档](https://www.postgresql.org/docs/current/view-pg-settings.html)

## 与主核 / AI 的关系

private-gpt 的多 profile 配置与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）在「**配置的来源、优先级与生效状态必须可解释**」这个问题上同构。

**「profile 栈 + deep_update」在主核里有极其精确的对应：PG 的配置层级。** `postgresql.conf` → `ALTER SYSTEM` → 命令行 `-c` → 会话 `SET`，后加载覆盖先加载；private-gpt 的 default → override → PGPT_PROFILES → test 是同一模式，但**后者没有 `pg_settings.source` 那样的来源查询**。

**「环境变量追加模型列表」在主核里有对应：`shared_preload_libraries` 与 `ALTER SYSTEM SET ...`。** 都是「无需改主配置文件即可注入扩展」，**PG 的变更可通过 `pg_settings.pending_restart` 追溯**。

**「injector 绑定 loop」在主核里有对应：后端/会话状态绑定（`pg_backend_pid`、`pg_stat_activity`）。** 资源归属于执行上下文而非全局，**避免跨上下文污染**。

**「fork 后丢弃继承 injector」在主核里有对应：`fork` 后 PG 子进程的共享内存处理与 `pg_prewarm`。** **显式管理生命周期**是共同纪律。

**而有一处主核明显更强：「配置来源与生效状态要可查询」。** private-gpt 的 `active_profiles` 只是列表，**没有字段级来源追踪**；PG 的 `pg_settings.source` / `pg_settings.pending_restart` 精确回答「这个值从哪来、改了是否要重启」。

对 agent 工程最直接的价值有五条。其一，**「配置要分层合并」**：default + override + 场景。其二，**「容器部署要支持环境变量注入」**：且能追加列表项。其三，**「单例生命周期要绑定执行上下文」**：loop-scoped。其四，**「fork 后要显式丢弃继承引用」**。其五，**「配置来源要可查询」**：agent 要能回答「值从哪来」。**
