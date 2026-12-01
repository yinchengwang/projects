---
project: private-gpt
feature: skill-mount
title: 只读技能挂载与执行沙箱
page_type: feature
schema_version: 1
refs:
  - path: private_gpt/components/skills/services/skill_loader.py
    symbols: [SkillLoader, skill_directory_fetch, mounts_for_versions, UriSource, MountFile]
  - path: private_gpt/components/sandbox/sandbox_component.py
    symbols: [SandboxComponent, create_session, SandboxProviderRegistry]
---
## 一句话职责

把已解析的技能版本映射成只读目录挂载点，并按需从对象存储水合内容，再由沙箱组件按配置创建隔离会话承载执行。

## 机制是什么

**private-gpt 的「技能」不是一个函数，而是一整个只读文件夹。** `SkillLoader` 的 docstring 明确：「Every skill is a read-only **folder** mount at `/mnt/skills/{name}/`, backed by the version directory under the `skills` namespace root (`{skills_root}/{storage_prefix}`).」**技能以「版本目录」为单位挂载，更新技能就产生新的路径**——`mounts_for_versions` 的 docstring 说 「an update produces a fresh path (and a fresh hydration when enabled)」。

**挂载点带完整的来源与恢复信息。** `mounts_for_versions(versions)` 对每个 `SkillVersionEntity`：算出 `host_path = skills_root / version.storage_prefix`（`skills_root` 来自 `NamespaceRegistry.root("skills")`，用 `with suppress(KeyError)` 容错），构造 `Mount(target=skill_mount_path(version.frontmatter.name), access="ro", name=f"skill-{version.frontmatter.name}", host_path=host_path, uri_source=UriSource(uri=version.storage_prefix, fetch=self._fetcher(version.storage_prefix), fetch_ref="private_gpt.components.skills.services.skill_loader:skill_directory_fetch"), source=MountSource(namespace="skills", scope=version.id, path=""), etag=version.id)`。**三个关键点：`access="ro"` 保证只读、`etag=version.id` 让版本变化可被识别、`fetch_ref` 是字符串形式的函数路径**。

**`fetch_ref` 的存在是为了跨序列化边界。** 模块级函数 `skill_directory_fetch(prefix, filename=None)` 的 docstring 解释：「Referenced by `UriSource.fetch_ref` so the fetch survives JSON round-trips (tool configs are serialized through the task scheduler).」**因为工具配置要经过 Celery 任务调度器序列化，闭包形式的 `fetch` 无法跨 JSON 往返，必须留下一个可重新导入的函数引用**。这也解释了为什么 `SkillLoader` 里同时保留了 `self._fetcher(prefix)` 闭包与字符串 `fetch_ref`。

**`resolve(skill_filter)` 是入口**：`versions = await self._skill_service.recover_versions(skill_filter)`，然后 `return self.mounts_for_versions([item.version for item in versions])`。**docstring 强调「No downloads here」——解析只产出挂载描述，真正的下载由水合层按需触发**。

## 怎么实现的

**`skill_directory_fetch` 内部从 global injector 重新取组件**：`storage = get_global_injector().get(StorageComponent).get_object_storage(provider=current_settings().skills.storage_provider, local_root_path=str(Path(current_settings().data.local_data_folder) / "storage"), bucket_name=current_settings().s3.durable_bucket_name)`。它返回一个 async `fetch()`，用 `storage.list_files(prefix)` 列文件、`storage.read_file(prefix, fp)` 读内容，构造 `MountFile(path=fp, content=..., permissions=0o444)`——**`0o444` 是文件级别的只读位，与 `Mount.access="ro"` 形成双层只读保证**。

**`SkillLoader.__init__` 自己也持有一个 storage 实例**，用相同参数构造，供 `_fetcher(prefix)` 的即时闭包使用。**「即时闭包 + 可序列化引用」双轨并存**是这套设计的核心巧思。

**`SandboxComponent`（34 行）是执行侧的装配点**：`@singleton` + `@inject`，构造只依赖 `Settings`，内部建一个 `SandboxProviderRegistry(settings)`。`create_session(user_id=None, timeout=None, bundle_specs=None, env=None)` 先读 `provider_name = self._settings.sandbox.provider`，若为 None 直接返回 None（**沙箱可整体关闭**）；否则 `provider = self._registry.get_provider(provider_name)`，`return await provider.create_session(user_id=..., timeout=..., bundle_specs=..., env=...)`。**`bundle_specs: list[Mount] | None` 正是技能挂载进入沙箱的通道**。

**`SandboxSession` 抽象接口（sandbox/base.py）提供完整的执行面**：`exec` / `run_code` / `install_package` / `read_file` / `write_file` / `path_exists` / `is_dir` / `list_dir` / `make_dir` / `chmod` / `get_endpoint` / `close(force=False)`。`SandboxProvider` 提供 `create_session` / `restore_session` / `renew_session` / `kill_session` / `delete_session`。**技能挂载与沙箱会话通过 `bundle_specs` 汇合，再由这些接口承载代码执行**。

## 关键取舍

**源码事实：** `private_gpt/components/skills/services/skill_loader.py`（149 行）的 `SkillLoader` docstring 原文「Every skill is a read-only **folder** mount at `/mnt/skills/{name}/`」；`mounts_for_versions` 构造 `Mount(..., access="ro", ..., uri_source=UriSource(uri=version.storage_prefix, fetch=..., fetch_ref="private_gpt.components.skills.services.skill_loader:skill_directory_fetch"), ..., etag=version.id)`；`skill_directory_fetch` 的 docstring 说明「the fetch survives JSON round-trips (tool configs are serialized through the task scheduler)」，`MountFile` 的 `permissions=0o444`。`private_gpt/components/sandbox/sandbox_component.py`（34 行）的 `create_session` 在 `settings.sandbox.provider is None` 时返回 None，否则 `await provider.create_session(user_id=..., timeout=..., bundle_specs=..., env=...)`。

**架构推论：** 「技能即只读文件夹」比「技能即单个函数」更适合携带脚本、数据文件与依赖描述，但**也把内容安全完全交给沙箱隔离**。

**架构推论：** 「fetch_ref 字符串 + 即时闭包双轨」解决了序列化边界问题，但**要求函数路径在任何 worker 进程都可导入**——路径写错会在远端水合时才暴露。

**架构推论：** 「etag = version.id」让挂载缓存失效有依据，但**依赖调用方正确比较 etag**——框架本身不强制。

**架构推论：** 「沙箱 provider 为 None 就关闭」让部署可以零成本禁用，但**此时技能挂载仍会被解析出来**——下游需要能处理「有挂载描述但无沙箱」。

**而有一处主核明显更强：「外部内容的权限要在存储层强制而非靠约定」。** private-gpt 的 `access="ro"` 与 `0o444` 是挂载层的约定，**沙箱内进程若逃逸出权限模型仍可能改写**；PG 的表级 `GRANT SELECT` 与列级权限在存储层强制，`pg_locks` / `pg_roles` 还能查询授权状态。

对 agent 工程最直接的价值有五条。其一，**「技能要按版本目录挂载」**：更新产生新路径。其二，**「只读要在多层强制」**：access + 文件权限。其三，**「跨序列化边界要留下可导入引用」**：闭包要配 fetch_ref。其四，**「解析与水合要分离」**：resolve 只产描述。其五，**「外部内容权限要存储层强制」**：agent 沙箱不能只靠挂载约定。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `private_gpt/components/skills/services/skill_loader.py` | `SkillLoader` | 技能版本 → 挂载描述 |
| `private_gpt/components/skills/services/skill_loader.py` | `mounts_for_versions` | 构造只读 Mount |
| `private_gpt/components/skills/services/skill_loader.py` | `skill_directory_fetch` | 可序列化的水合函数 |
| `private_gpt/components/skills/services/skill_loader.py` | `UriSource` | 带 fetch_ref 的 URI 来源 |
| `private_gpt/components/skills/services/skill_loader.py` | `MountFile` | 只读文件（0o444） |
| `private_gpt/components/sandbox/sandbox_component.py` | `SandboxComponent` | 沙箱会话装配 |
| `private_gpt/components/sandbox/sandbox_component.py` | `create_session` | 带 bundle_specs 创建会话 |

## 参考

- [private-gpt 源码仓库](https://github.com/zylon-ai/private-gpt)
- [private-gpt 技能加载源码](https://github.com/zylon-ai/private-gpt/blob/main/private_gpt/components/skills/services/skill_loader.py)
- [PostgreSQL 权限与 GRANT 文档](https://www.postgresql.org/docs/current/ddl-priv.html)

## 与主核 / AI 的关系

private-gpt 的只读技能挂载与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）在「**外部内容要以最小权限引入执行环境**」这个问题上同构。

**「技能即只读文件夹挂载」在主核里有对应：PG 的 `CREATE FOREIGN TABLE` 与 `GRANT SELECT`。** 外部数据以受控方式引入，权限在存储层强制；**private-gpt 的 `access="ro"` + `0o444` 是挂载层约定，安全强度低于 PG**。

**「版本号作为 etag」在主核里有对应：MVCC 的 xmin/xmax 与 `pg_snapshot_xmin`。** **「用版本号判断数据是否变化」**是共同纪律。

**「fetch_ref 可序列化引用」在主核里有对应：`pg_proc` 的函数 OID 与 `pg_depend`。** SQL 里存的是函数标识而非函数对象，跨进程仍可解析——**「存引用而非存对象」**是共同设计。

**「解析与水合分离」在主核里有对应：`EXPLAIN` 与 `EXPLAIN ANALYZE`。** 前者只产计划（描述），后者才真正执行（水合）——**「计划与执行分离」**。

**而有一处主核明显更强：「外部内容的权限要在存储层强制而非靠约定」。** private-gpt 的只读靠挂载标记，**沙箱逃逸或错误配置都可能破坏**；PG 的 `GRANT SELECT` 在存储层强制，`pg_locks` / `pg_roles` 可查询授权状态。

对 agent 工程最直接的价值有五条。其一，**「技能要按版本目录挂载」**。其二，**「只读要在多层强制」**。其三，**「跨序列化边界要留下可导入引用」**。其四，**「解析与水合要分离」**。其五，**「外部内容权限要存储层强制」**：agent 沙箱不能只靠挂载约定。**
