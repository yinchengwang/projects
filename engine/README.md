# Engineering Track

工程轨道 —— α 工程作品集。多模态数据库内核、SDK、CI/CD、Docker。

## 数据库主线

本轨道内的**唯一长期维护的数据库内核**是 [`db/`](db/)（从零手写的独立多模态内核，自带 Makefile、L0–L4 分层依赖门禁与独立测试协议）：

- 构建与测试走 `db/` 自带的 MinGW Make + shell 测试（见 `db/README.md`），**不入根工程 CMake 图**，这是有意的例外
- 严格 `-Werror` 零警告门禁，改完必跑 `sh tools/check_deps.sh`
- 主核的公开 API 是 `db/include/db.h`

原先并列的 `src/db/`（PostgreSQL 风格 CMake 工程内核）已于 **2026-11-18 退役** ——
源码、公开头、测试、CMake 接线（含 `cmake/ModalityProfiles.cmake` / `MultimodalConfig.cmake`）
全部删除。**本轨道现在只有一个数据库内核**：`db/`。

嵌入式 SDK（`src/sdk/`）是另一条独立线：不链接主核，自己也只依赖 SQLite 一个外部库。

## 构建与测试

> 本节的 CMake 命令覆盖 `src/` `tools/` `test/` 等子工程；**主数据库 `db/` 不在该图内**，它的构建与测试命令见 `db/README.md`。

```bash
# Configure & build
cmake -B ../build/engineering -S . -DBUILD_TESTING=ON
cmake --build ../build/engineering --parallel 4

# Run tests
ctest --test-dir ../build/engineering --output-on-failure
ctest --test-dir ../build/engineering -R <name> --output-on-failure

# Coverage (GCC/lcov)
cmake -B ../build/engineering -S . -DENABLE_COVERAGE=ON
```

```bash
# 主数据库内核（engine/db）—— 需 MinGW + Git Bash
export PATH="/c/mingw64/bin:$PATH"
cd db
mingw32-make clean && mingw32-make all   # -Wall -Wextra -Werror，零警告
sh tools/check_deps.sh                   # L0–L4 依赖方向门禁
sh test/run.sh                           # unit + integration
mingw32-make check                       # 全套
```

编译产物输出到 `build/engine/`，测试/运行产物输出到 `test-results/engine/`。

## Canonical 内容

| 目录 | 说明 |
|---|---|
| `src/` | 库代码（algo-prod/, cpp/, ds/, redis/, sdk/） |
| `include/` | 公共头文件 |
| `test/` | gtest 测试 |
| `sdk/` | 多语言 SDK |
| `tools/` | 工程专用工具 |
| `cmake/` | CMake 工具（ProjectUtils.cmake） |
| `test_data/` | 测试夹具 |

## 资产归属

`engine/` 是以下所有内容的唯一 canonical 位置：
- 顶层 `sdk/`、Docker 文件——已迁入
- RAG 系统——随冻结轨一并退役（原在 `engine/src/db/executor/rag/`）
- 根目录 `include/` 中工程头文件——已审计归入 `engine/include/`
- 根目录 `test_data/` 中复用测试夹具——已迁入
- 工程专用工具——从根 `tools/` 拆分迁入 `engine/tools/`

不可引用 `learning/` 任何路径（该目录已切出为独立仓 `yinchengwang/learning`）。

## 前端归属

前端**不属于** engineering track。

原先的 4 个微信小程序已重写为原生 Web 页面，并与学习中枢、Wiki 检索一起并入仓库根的
`apps/upup/`（Node 服务，默认 5173，统一入口）：

| 模块 | 路径 | 页面数 |
|---|---|---|
| 程序员工作台（DevBench） | `/workbench/` | 18 |
| 知识中心（Reading Radar） | `/knowledge/` | 17 |
| AI 简报 | `/aitimer/` | 3 |
| 足迹 | `/trip/` | 3 |
| 游戏 | `/games/` | 5 |
| 学习中枢 | `/study/` | — |
| Wiki 检索 | `/wiki/` | — |

`/study/` 是同进程路由；`/wiki/` 是 Python 子进程 + 反代，两者都是 upup 的子路径，不是独立端口服务。

详见 `../apps/README.md`。