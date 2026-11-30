# upup：三进程合并、服务化与多用户 —— 设计文档

- 日期：2026-11-30
- 状态：待评审
- 范围：`apps/` 目录下 3 个应用（web / study-hub / wiki-rag），不涉及 `engine/`（C/C++ 工程轨）
- 前置：本设计接续 `2026-11-26-apps-web-merge-design.md`（四个小程序已合并为 `apps/web/`）

---

## 1. 背景与目标

`apps/` 当前形态是「一个合并应用 + 两个独立进程」：

| 应用 | 技术栈 | 端口 | 形态 |
|---|---|---|---|
| `apps/web/` | Node 24 + 原生 ES2020 JS，零 npm 依赖 | 5173 | 5 个模块（workbench / knowledge / aitimer / trip / games）|
| `apps/study-hub/` | Node 24 + `node:sqlite`，零 npm 依赖 | 5174 | 学习中枢（题库 / 判题 / 会话 / 诊断）|
| `apps/wiki-rag/` | Python FastAPI + NumPy/LanceDB | 8000 | Wiki 混合检索（pip 依赖）|

`apps/web/web/index.html` 把后两者当「独立服务」用新标签页打开；`server/health.js` 探测 5174 / 8000 报告在线状态；`installer/launch.js` 刻意避开这两个端口。

**目标**（用户已逐项确认）：

1. 三个进程合并为**一个入口、一个端口**，统一叫 `upup`：一条 `node server/main.js` 启动，Ctrl+C 一起退出
2. 应用名与项目名改成 `upup`：目录 `apps/web/` → `apps/upup/`，对外显示名全部改 upup
3. 前端与后端源码**分层**：所有界面代码进 `client/`，共用纯 JS 进 `shared/`，服务端代码进 `server/`
4. 同一份服务代码可本地跑、也可搬到服务器跑（环境变量注入，无本地/远端代码分支）
5. 个人数据从浏览器 localStorage 搬到服务端，支持多用户（跨设备、跨浏览器，未来小程序复用同一后端）

**非目标**：

- 不做真正的单 OS 进程（Python 检索栈用 JS 重写会丢失语义检索，不划算）
- 不改写 wiki-rag 的检索核心与 study-hub 的业务逻辑
- 不做小程序端、密码找回、多用户协作/分享、语义检索重写
- 不引入前端框架、不引入 npm 依赖（保持零构建）

**已确认的关键决策**：

| 决策点 | 结论 |
|---|---|
| 「合并成一个进程」的层面 | 单入口单端口；内部保留一个 Python 子进程，用户只感知一个服务 |
| 改名范围 | 只改应用，不改 GitHub 仓库名（仍为 `projects`） |
| URL 路由 | 子路径挂载：`/study/`、`/wiki/`，前端绝对路径改前缀 |
| Python 子进程 | 主服务自动拉起 + 就绪轮询 + 退出清理；不可用时优雅降级 |
| 目录结构 | 物理合并成一个 `apps/upup/`，前后端分层 |
| Windows 安装包 | 只打包 Node 部分，Python 不打入；Wiki 入口提示需本机 Python |
| 服务器来源 | 无服务器；先在 P2 本地起服务，未来服务器拉起同一个服务 |
| 数据架构 | 服务端权威（前端弃 localStorage 改调 API），分阶段落地 |
| 任务结构 | 单份规格 + 分阶段计划，按顺序执行 |
| P2 安全窗口 | P2 只做本地模拟部署流程，不真正暴露公网；P3 完成鉴权后再切 `0.0.0.0` |

---

## 2. 最终形态

### 2.1 对外视图

```
一个 Node 服务（upup，默认 5173）
├── /                       upup 首页（原 apps/web 外壳）
├── /workbench/ /knowledge/ /aitimer/ /trip/ /games/   ← 原 web 五模块，路径不变
├── /study/                 学习中枢（前端路径改前缀，API 并入同一 router）
└── /wiki/                  Wiki 检索（Python 子进程反代，外部看不见内部端口）
```

内部两个运行时（Node + 一个隐藏的 Python），但用户只面对一个端口、一个启动命令。

### 2.2 目录结构（物理合并，前后端分层）

```
apps/upup/
├── client/                 所有界面代码
│   ├── index.html          upup 首页外壳（原 web/web/index.html）
│   ├── workbench/ knowledge/ aitimer/ trip/ games/    ← 原样
│   ├── study/              ← 原 study-hub/web/**
│   └── wiki/               ← 原 wiki-rag/web/**
├── shared/                 浏览器安全的纯 JS（原 web/shared/**）
├── server/                 唯一 HTTP 入口
│   ├── main.js app.js router.js static.js             ← 原 web/server，唯一 listen
│   ├── study/              ← 原 study-hub/server/**（去 listen，保留路由与业务）
│   ├── wiki-proxy.js wiki-process.js                  ← 新增：反代 + 子进程管理
│   ├── data/               ← P3 引入的服务端权威数据层
│   └── config.js           ← P2 引入的环境变量集中配置
├── wiki/                   ← 原 apps/wiki-rag/** 整体（Python，保持独立自洽）
├── data/                   ← 运行时数据（UPUP_DATA_DIR 默认指向这里，被 .gitignore 忽略）
├── tests/                  ← 三套测试归位
│   ├── web/ study/ wiki/
│   ├── server/             路由前缀、子进程、鉴权数据测试
│   └── e2e-upup.js
├── installer/              ← 原 web/installer，改名 upup
└── deploy/                 ← P2 新增：systemd unit / Nginx 示例 / setup.sh
```

**`shared/` 独立成层的理由**：现有 `server/games-db.js` require 了 `shared/games/constants.js`，这些纯常量两端共用。把 shared 塞进 client 会让 server 反向依赖 client，边界更脏。约束：`shared/` 只能放浏览器安全的纯 JS，不得引入 `node:*` 或 Python。

**同源托管不变**：零构建前端仍由 server 静态托管 `client/` 与 `shared/`，默认不拆成两个域名（避免 CORS 与鉴权复杂度）。P2 若要独立静态托管，是可选开关。

### 2.3 搬迁映射与路径修正

| 原路径 | 新路径 |
|---|---|
| `apps/web/web/**` | `apps/upup/client/**`（根级模块）|
| `apps/web/shared/**` | `apps/upup/shared/**` |
| `apps/web/server/**` | `apps/upup/server/**`（根级文件）|
| `apps/study-hub/web/**` | `apps/upup/client/study/**` |
| `apps/study-hub/server/**` | `apps/upup/server/study/**` |
| `apps/study-hub/{core,judge,data,fixtures,tools,tests}/**` | `apps/upup/server/study/{...}` / `tests/study/` |
| `apps/wiki-rag/**` | `apps/upup/wiki/**` |
| `apps/web/tests/**` | `apps/upup/tests/web/**` |

必须同步修正的硬编码：

1. `wiki/server/config.py` 的 `APP_ROOT / PROJECTS_ROOT / REPO_ROOT` 相对层数（物理搬迁后变化）→ 改为显式 `UPUP_WIKI_ROOT` 环境变量 + 默认值，测试断言路径
2. `wiki/server/main.py` 硬编码 8000 → 读 `PORT`（内部端口）
3. study-hub 前端 35 处 `"/api/..."` → `"/study/api/..."`
4. wiki 前端 4 处 `fetch("/api/...")` → `fetch("/wiki/api/...")`
5. study-hub `.env` 路径、`STUDY_HUB_LEARNING_ROOT` 等 → 保留旧名读取一个版本，新名 `UPUP_STUDY_*`
6. wiki 的 `WIKI_RAG_*` → 新名 `UPUP_WIKI_*`，保留旧名兼容读取一个版本

---

## 3. P1：本地合并

### 3.1 路由合并机制

两套极简 router 不兼容（study 的 `router.js` 带 `readJsonBody`，web 的不带），**不强行合成一张表**。主服务按前缀分发：

```
请求
├─ /study/api/**  → server/study/router.js（原样，前端路径改前缀即可）
├─ /study/**      → client/study/ 静态文件
├─ /wiki/api/**   → 剥掉 /wiki 前缀 → 127.0.0.1:<内部端口>（FastAPI 路由零改动）
├─ /wiki/**       → 剥前缀后由 FastAPI 的 StaticFiles 托管 client/wiki/
└─ 其余            → 原 web 路由 + client/ 静态文件
```

「剥前缀」是重点：Python 侧不改任何路由（`/api/ask`、`/api/projects` 原样），前端只改 fetch 路径。study 侧同理，业务 handler 零改动。

`/api/health` 不再探测 5174/8000，改为返回内部 wiki 子进程状态；删除 `installer/launch.js` 的 `reserved(5174/8000)` 逻辑。

### 3.2 Python 子进程生命周期

- 启动：主服务 `spawn("python", ["-m", "server.main"], { cwd: <upup>/wiki, env: { PORT: <内部端口>, ... } })`
- 内部端口默认 18000，只绑 127.0.0.1，环境变量 `UPUP_WIKI_PORT` 可覆盖
- 就绪：轮询 `GET /api/health`，最多 15 秒；期间 `/wiki/` 返回「Wiki 服务启动中」
- 降级：Python 不可用（缺依赖）时主服务照常启动，`/wiki/` 显示中文提示与安装命令（沿用 aitimer 空态模式）
- 退出：`SIGTERM` + 超时 `SIGKILL`，跟随主进程 Ctrl+C / stop 脚本
- 日志：子进程 stdout/stderr 打主服务控制台，前缀 `[wiki]`

### 3.3 改名清单

- 目录 `apps/web/` → `apps/upup/`
- 首页标题「工作台」→「upup」，导航加 `/study/`、`/wiki/` 站内入口（去掉 `target="_blank"` 与独立端口文案）
- `installer/build.js`：`APP_NAME` → `upup`，产物目录 `build/upup/`，staging 加 study 业务代码；Python 不打入
- `installer/installer.nsi`、`start.vbs`、`stop.vbs`、`README.txt` 中文文案同步
- 文档：`apps/README.md`、`AGENTS.md`、`CLAUDE.md`、根 `README.md` 的端口/目录描述同步

### 3.4 P1 验收

1. `node apps/upup/server/main.js` 一条命令启动，首页显示 upup
2. `/workbench/`、`/knowledge/`、`/study/`、`/wiki/` 四个入口都能打开并正常交互（还有 `/aitimer/`、`/trip/`、`/games/`，共七个模块入口）
3. study 判题真实跑通（fixtures 的 C++/Python 用例），wiki 检索返回真实引用
4. 三套测试全绿：web 与 study 的 `node tests/run-all.js`、wiki 的 `python -m pytest tests -q`（路径迁移到 `apps/upup/tests/` 下）
5. 只剩一个对外端口；内部 Python 端口只绑回环

---

## 4. P2：服务化（同一服务，远程可达）

核心原则：**一份代码，本地远端同构**。P2 不改业务代码，只给 P1 的产物加配置层。

### 4.1 配置注入（全部环境变量，无本地/远端分支）

| 变量 | 默认 | 本地 | 远端（未来） |
|---|---|---|---|
| `HOST` | `127.0.0.1` | 默认 | `0.0.0.0` |
| `PORT` | `5173` | 默认 | 守护进程指定 |
| `UPUP_DATA_DIR` | `apps/upup/data/` | 默认 | 持久化目录（如 `/var/lib/upup`）|
| `UPUP_WIKI_PORT` | `18000` | 默认 | 内部回环，不对外 |
| `UPUP_TRUST_PROXY` | `0` | 默认 | `1`（信任 Nginx 的 X-Forwarded-*）|
| `UPUP_SESSION_SECRET` | 开发随机值 | 临时 | 固定强随机值，生产必填 |

缺任何一个都不启动失败——全部有合理默认，本地开发零配置。`server/config.js` 集中读取并校验（端口范围、数据目录可写），启动日志打印当前配置。

### 4.2 部署拓扑（未来有服务器时）

```
浏览器 ──HTTPS──> Nginx ──HTTP──> Node upup (127.0.0.1:5173)
                    │                    ├─ 静态 client/
                    │                    ├─ 业务 API + 数据
                    └─ 终止 TLS          └─ 内部拉起 Python wiki (127.0.0.1:18000)
```

- Nginx 终止 TLS（Let's Encrypt）、反代到 Node、限制 body 大小与超时；不认识 study/wiki 子路径差异
- Node 只绑回环，不直接暴露公网；HTTPS 由 Nginx 终止，Node 无 TLS 逻辑
- `deploy/upup.service`（systemd）：`Restart=always`、工作目录、`EnvironmentFile=/etc/upup.env`、日志走 journald
- `deploy/setup.sh`：装 Python venv + `pip install -r wiki/requirements.txt`、建数据目录、生成 secret、装 Nginx 配置
- `/api/health` 升级为部署健康检查：版本、wiki 状态、数据目录可写性、依赖可用性（g++/python）

### 4.3 安全窗口处理

P2 阶段服务若暴露公网，任何人都能访问全部模块（无鉴权）。因此：

- P2 只做**本地模拟部署流程**：`HOST=0.0.0.0` 仅在本地/内网验证，部署文档醒目标注「此阶段仅适合个人使用且限制 IP / 内网 / VPN」
- 真正公网开放必须等 P3 鉴权落地；`deploy/README.md` 给出从 P2 切到公网的前置条件检查清单

### 4.4 P2 验收

1. `HOST=0.0.0.0 PORT=<端口> UPUP_DATA_DIR=<临时目录> node server/main.js` 能起，从另一台机器访问首页与各模块正常
2. `/api/health` 报告全部依赖状态；故意破坏某项（改名数据目录）能反映出来
3. `deploy/setup.sh` 在干净 Linux 上跑完，systemd 能开机自启
4. 所有数据文件都落在 `UPUP_DATA_DIR`，源码树不再新增运行时产物

---

## 5. P3：账号、服务端权威数据与多用户

### 5.1 核心洞察：现有数据天然是键值文档

前端 30+ 个调用方都只通过 `shared/core/storage.js` 的 9 个函数读写 `key → JSON value`。服务端数据模型无需复杂表结构：

```
users(id, email, password_hash, salt, created_at)
user_buckets(user_id, bucket, data_json, updated_at)   -- bucket: db / games / study
sessions(token_hash, user_id, expires_at)
```

`data_json` 直接存现有 `exportAll()` 的 `{ data: { key: value } }` 结构。**业务代码零改动**——这是本方案最大的价值。

### 5.2 账号与鉴权（零 npm 依赖）

- 邮箱 + 密码，密码用 Node 内置 `crypto.scrypt` + 随机 salt
- 登录发 HttpOnly / SameSite=Lax Cookie，token 32 字节随机值，只存哈希
- 中间件按 session 取 `user_id`；所有用户数据接口**从不信任客户端传来的 user_id**
- 首次部署用 CLI `node server/main.js --create-user <邮箱>` 建管理员；不做注册开放、不做密码重置（YAGNI）
- TLS 由 Nginx 终止（P2 拓扑不变）；Cookie 加 Secure（仅 HTTPS 时）、HttpOnly、SameSite
- 上传限制类型与 5MB 大小，文件名用随机 ID；`UPUP_SESSION_SECRET` 生产必填

### 5.3 前端适配层：保持同步接口

`localStorage` 是同步的，全改 `await` 会波及 30+ 调用方。保留 `storage.js` 同步签名，内部换内存镜像 + 后台写队列：

- 登录后 `GET /api/data/:bucket` 拉全量快照进内存
- `get/set/remove` 只操作内存镜像，业务代码一行不改
- 写入 debounce 500ms 批量 `PATCH /api/data/:bucket`，失败重试并在界面提示
- **未登录时回退到现有 localStorage 行为**——P1/P2 单机使用不受影响，登录是可选的跨设备开关
- 多标签页并发写：版本号乐观锁，冲突时重拉快照

### 5.4 分两步实施

| 步骤 | 内容 |
|---|---|
| P3a 账号 + web 五模块 | 账号 API、`user_buckets`、storage 适配层、登录 UI、导出/导入复用现有格式 |
| P3b study / games / 照片 | study 的 SQLite 区分「全局题库内容」与「用户进度」（后者加 `user_id`）；games 成绩/存档迁到 `user_buckets`；照片从 IndexedDB 迁到 `UPUP_DATA_DIR/uploads/<user_id>/` |

### 5.5 与未来小程序/远端的衔接

服务端 API 是普通 HTTP + JSON，小程序可直接调同一套接口（鉴权届时可换小程序登录换取 session，或复用邮箱密码）。**本次不做小程序端**。

### 5.6 P3 验收

1. 两个账号在两台设备登录，待办/复习记录/成绩完全隔离；同一账号跨设备看到一致数据
2. 断网写入后恢复，队列自动补传，无数据丢失
3. study 判题记录按用户隔离，题库内容仍全局共享
4. 照片跨设备可见，越权访问他人 `user_id` 返回 403/404
5. 未登录单机模式仍完整可用（兼容 P1/P2）

---

## 6. 测试策略

| 层级 | 内容 | 命令 |
|---|---|---|
| 单元测试 | 现有三套测试原样迁移，改路径不改断言 | web / study：`node tests/run-all.js`；wiki：`python -m pytest tests -q` |
| 路由测试 | 前缀分发、`/study/api`、`/wiki/api` 剥前缀反代、静态挂载 | `tests/server/router-prefix.test.js` |
| 子进程测试 | 假 `spawn` 注入：就绪轮询、超时降级、退出清理 | `tests/server/wiki-process.test.js` |
| 改名回归 | 断言无残留旧名（标题/端口/目录）| `tests/rename.test.js` |
| P3 数据测试 | 登录/隔离/同步队列/并发写、越权 403 | `tests/server/auth-data.test.js` |
| E2E | 一条命令起服务，依次访问首页 + 四模块 + 判题 + 检索 | `tests/e2e-upup.js` |

全部零 npm 依赖（wiki 的 pytest 除外），沿用现有 `node:test` + 自建 DOM stub。每阶段完成后必须跑完对应门禁再进入下一阶段。

---

## 7. 风险清单

1. **study-hub 35 处 `"/api/..."` 硬编码**（最高）—— 漏一处会出现「页面打开但功能静默 404」。缓解：全局 grep + E2E 覆盖所有页面
2. **wiki `config.py` 路径计算** —— 物理搬迁后 `PROJECTS_ROOT` 层数变化，索引与语料根目录指错。缓解：改显式环境变量 + 测试断言
3. **安装包不含 Python** —— 安装后 Wiki 入口必须优雅降级。缓解：沿用 aitimer 空态模式
4. **P3 同步写入并发** —— 多标签页同时写同一 bucket 丢更新。缓解：版本号乐观锁 + 冲突重拉
5. **P2 安全窗口** —— 已定：不暴露公网，P3 后再切。缓解：部署文档醒目警告
6. **双 router 合并** —— 不合成一张表，按前缀分发，避免 `readJsonBody` 等语义差异引发回归

---

## 8. 文档与实施计划

```
docs/superpowers/specs/2026-11-30-upup-merge-design.md   ← 本设计（一份，含三阶段）
docs/superpowers/plans/2026-11-30-upup-merge-plan.md     ← writing-plans 生成的实施计划
```

实施计划按 P1 → P2 → P3 顺序拆成有依赖的批次，每批独立验收；P3 内部再拆 P3a / P3b。
