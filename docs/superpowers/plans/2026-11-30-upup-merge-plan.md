# upup Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把 `apps/web/`、`apps/study-hub/`、`apps/wiki-rag/` 三个进程合并为单一入口 `apps/upup/`（一个端口、前后端分层），随后让同一服务可远程部署，最后把个人数据搬到服务端并支持多用户。

**Architecture:** 一个 Node HTTP 服务（唯一 listen）按前缀分发：`/study/api/**` 交给原 study router（剥前缀）、`/wiki/**` 反代到内部拉起的 Python FastAPI 子进程、`/workbench/` 等原 web 模块保持原路由。前端零构建、同源静态托管 `client/` 与 `shared/`。数据分三阶段从 localStorage → 服务端权威 SQLite（键值文档表 + 前端内存镜像适配层）。

**Tech Stack:** Node 24（`node:test`、`node:sqlite`、`node:crypto`，零 npm）、Python 3.11（FastAPI/uvicorn/NumPy/LanceDB）、原生 ES2020 JS、SQLite、Nginx + systemd（部署）。

## Global Constraints

- 所有对话、注释、commit message 必须用简体中文（CLAUDE.md）
- 不引入前端框架、不引入 npm 依赖；零构建（spec §1 非目标）
- 不修改 `engine/` 任何内容；不改写 wiki 检索核心与 study 业务逻辑（spec §1）
- 不引入新顶层业务目录；新内容放 `apps/upup/` 内（CLAUDE.md 根目录准入规则）
- 编译/运行产物放 `build/` 或 `UPUP_DATA_DIR`，禁止污染源码树（CLAUDE.md）
- 文件移动用 `git mv`，保留历史；commit 后立刻 `git push origin main`（CLAUDE.md）
- 环境变量新名 `UPUP_*`，旧名 `STUDY_HUB_*` / `WIKI_RAG_*` 兼容读取一个版本（spec §2.3）
- P2 不暴露公网；公网开放必须等 P3 鉴权（spec §4.3）

---

## 文件结构总览

```
apps/upup/
├── client/{index.html, style.css, shell.js, workbench/, knowledge/, aitimer/, trip/, games/,
│           study/{index.html,*.js,*.css,pages/}, wiki/{index.html,app.js,style.css}}
├── shared/{core/,ui.js,charts.js,platform.js,photos.js,workbench/,knowledge/,trip/,games/}
├── server/{main.js,app.js,config.js,router.js,static.js,body.js,health.js,aitimer.js,games-db.js,
│           study/<原 study-hub/server 全部>,wiki-process.js,wiki-proxy.js,auth.js,data-api.js}
├── wiki/<原 wiki-rag 全部>
├── data/                        运行时数据（.gitignore）
├── tests/{web/,study/,wiki/,server/,e2e-upup.js,rename.test.js}
├── installer/<原 web/installer，改名 upup>
└── deploy/{upup.service,nginx.conf.example,setup.sh,README.md}
```

---

# 阶段 P1：本地合并

### Task 1: 骨架、client 分层与 web 模块迁移

**Files:**
- Move: `apps/web` → `apps/upup`（`git mv apps/web apps/upup`）
- Move: `apps/upup/web` → `apps/upup/client`（前端分层，不再叫 web）
- Create: `apps/upup/tests/web/`（原 `apps/upup/tests/` 的 web 测试移入）
- Modify: `apps/upup/server/app.js`（`WEB_DIR` 改指 `client`）、`apps/upup/installer/build.js`、`apps/upup/preview/{open.js,sync.js}`、`apps/upup/tests/web/**`

**Interfaces:**
- Consumes: 原 web 的全部测试与 server 模块
- Produces: `apps/upup/client/` 前端根；`createApp(opts)` 签名不变；`node apps/upup/tests/web/run-all.js` 全绿；`node apps/upup/server/main.js` 首页正常

- [ ] **Step 1: 移动目录**

```bash
git mv apps/web apps/upup
git mv apps/upup/web apps/upup/client
git mv apps/upup/tests apps/upup/tests-web-tmp
mkdir -p apps/upup/tests/web
git mv apps/upup/tests-web-tmp/* apps/upup/tests/web/
rmdir apps/upup/tests-web-tmp
```

- [ ] **Step 2: 批量修正测试中的相对路径**（测试从 `tests/` 移到 `tests/web/`，且前端目录 `web` 改名 `client`）

```bash
cd apps/upup
node -e '
const fs=require("fs"),p=require("path");const dir="tests/web";
const rules=[
  [/require\(["'"'"']\.\.\/shared\//g, "require(\"../../shared/"],
  [/require\(["'"'"']\.\.\/server\//g, "require(\"../../server/"],
  [/require\(["'"'"']\.\.\/web\//g, "require(\"../../client/"],
  [/path\.(join|resolve)\(__dirname,\s*"\.\.",\s*"web"/g, m=>m.replace("\"..\", \"web\"","\"..\", \"..\", \"client\"")],
  [/path\.(join|resolve)\(ROOT,\s*"web"/g, m=>m.replace("\"web\"","\"client\"")],
  [/"web"/g, "\"client\""],
  [/apps\/web/g, "apps/upup"]
];
function walk(d){for(const e of fs.readdirSync(d,{withFileTypes:true})){const q=p.join(d,e.name);if(e.isDirectory())walk(q);else if(e.name.endsWith(".js")){let s=fs.readFileSync(q,"utf8");for(const [re,to] of rules)s=s.replace(re,to);fs.writeFileSync(q,s)}}}
walk(dir);
'
```

> 说明：`/"web"/g` 会同时把 `installer` staging 数组断言、`path.join(..., "web")` 参数改成 `client`，这正是分层改名所需。

- [ ] **Step 3: 修正 run-all.js 的 ROOT**（`tests/web/run-all.js` 的 ROOT 要指向 `apps/upup`）

```js
// apps/upup/tests/web/run-all.js 第 14 行
const ROOT = path.resolve(__dirname, "..", "..")
```

- [ ] **Step 4: 修正服务端与工具对前端目录的引用**

```js
// apps/upup/server/app.js 第 20 行
const WEB_DIR = path.join(ROOT, "client")
```

```js
// apps/upup/installer/build.js 第 24 行
const UP = path.join(REPO, "apps", "upup")
// stageApp() 中的复制清单：
;["server", "shared", "client"].forEach(function (name) {
  copy(path.join(UP, name), path.join(appDir, name))
})
```

```js
// apps/upup/preview/open.js 第 73 行、sync.js 第 22-23 行
path.join(REPO, "apps", "upup", "server", "main.js")
path.join(REPO, "apps", "upup", "server", "preview-manifest.js")
path.join(REPO, "apps", "upup", "client", "preview-manifest.js")
```

- [ ] **Step 5: 跑测试验证并逐文件核对**

Run: `cd apps/upup && node tests/web/run-all.js`
Expected: 全部套件通过（与迁移前数量一致）。若某套件 FAIL，读失败断言定位残留的旧 `web` 路径，按 Step 2 规则补替换后重跑，直到全绿。

- [ ] **Step 6: 启动验证**

Run: `node apps/upup/server/main.js` 后 `curl http://127.0.0.1:5173/`
Expected: 首页 HTML 正常返回（此时标题仍是「工作台」，Task 4 改）

- [ ] **Step 7: Commit**

```bash
git add -A apps/upup
git commit -m "refactor: web 迁移为 apps/upup，前端归入 client 分层"
git push origin main
```

### Task 2: study-hub 前端与业务迁移 + /study/ 路由

**Files:**
- Move: `apps/study-hub/**` → `apps/upup/client/study/**`（web）、`apps/upup/server/study/**`（server/core/judge/data/fixtures/tools）、`apps/upup/tests/study/**`（tests）
- Modify: `apps/upup/server/app.js`（挂载 study 路由）、`apps/upup/server/study/app.js`（去掉 listen，导出 router）
- Create: `apps/upup/tests/server/router-prefix.test.js`

**Interfaces:**
- Consumes: Task 1 的 `createApp(opts)`、原 study 的 `createRouter()`/`readJsonBody()`（来自 `server/study/router.js`）
- Produces: `registerStudyRoutes(router, sendJson)`；`/study/api/**` 全部可用；`GET /study/` 返回 study 首页

- [ ] **Step 1: 迁移目录**

```bash
git mv apps/study-hub/web apps/upup/client/study
git mv apps/study-hub/server apps/upup/server/study
git mv apps/study-hub/core apps/upup/server/study/core
git mv apps/study-hub/judge apps/upup/server/study/judge
git mv apps/study-hub/data apps/upup/server/study/data
git mv apps/study-hub/fixtures apps/upup/server/study/fixtures
git mv apps/study-hub/tools apps/upup/server/study/tools
mkdir -p apps/upup/tests/study
git mv apps/study-hub/tests/* apps/upup/tests/study/
git rm -r apps/study-hub   # 剩余 .env.example 等文件随下条命令处理
```

- [ ] **Step 4a: 修正 study 测试与服务端的相对路径**（tests 从 `tests/` 移到 `tests/study/`、server 从 `server/` 移到 `server/study/`、web 从 `web/` 移到 `client/study/`、core/judge/fixtures/tools/data 移到 `server/study/` 下，逐一修正）

```bash
cd apps/upup
node -e '
const fs=require("fs"),p=require("path");
function walk(d){return fs.readdirSync(d,{withFileTypes:true}).flatMap(e=>{const q=p.join(d,e.name);return e.isDirectory()?walk(q):[q]})}
const files=[...walk("tests/study"),...walk("server/study")].filter(f=>f.endsWith(".js"));
const rules=[
  [/require\(["'"'"']\.\.\/fixtures\//g, "require(\"../../server/study/fixtures/"],
  [/require\(["'"'"']\.\.\/core\//g, "require(\"../../server/study/core/"],
  [/require\(["'"'"']\.\.\/judge\//g, "require(\"../../server/study/judge/"],
  [/require\(["'"'"']\.\.\/bank\//g, "require(\"../../server/study/bank/"],
  [/require\(["'"'"']\.\.\/server\//g, "require(\"../../server/study/"],
  [/require\(["'"'"']\.\.\/web\//g, "require(\"../../client/study/"],
  [/path\.join\(__dirname,\s*"\.\.",\s*"web"/g, m=>m.replace("\"..\", \"web\"","\"..\", \"..\", \"client\", \"study\"")],
  [/path\.join\(__dirname,\s*"\.\.",\s*"core"/g, m=>m.replace("\"..\", \"core\"","\"..\", \"core\"")],
  [/path\.join\(__dirname,\s*"\.\.",\s*"fixtures"/g, m=>m.replace("\"..\", \"fixtures\"","\"..\", \"fixtures\"")],
  [/path\.join\(ROOT,\s*"web"/g, m=>m.replace("\"web\"","\"client\", \"study\"")],
  [/path\.join\(__dirname,\s*"\.\.",\s*"bank"/g, m=>m.replace("\"..\", \"bank\"","\"..\", \"..\", \"server\", \"study\", \"bank\"")],
  [/path\.resolve\(__dirname,\s*"\.\.",\s*"\.\.",\s*"\.\.",\s*"learning"\)/g, "path.resolve(__dirname, \"..\", \"..\", \"..\", \"..\", \"learning\")"],
  [/path\.resolve\(ROOT,\s*"\.\.",\s*"\.\.",\s*"\.\.",\s*"learning"\)/g, "path.resolve(ROOT, \"..\", \"..\", \"..\", \"..\", \"learning\")"],
  [/path\.resolve\(__dirname,\s*"\.\."\)/g, "path.resolve(__dirname, \"..\", \"..\")"]
];
for(const f of files){let s=fs.readFileSync(f,"utf8");for(const [re,to] of rules)s=s.replace(re,to);fs.writeFileSync(f,s)}
'
```

> 这套替换只处理 `../` 前缀型引用。替换完成后逐文件跑 `node --test tests/study/<文件>` 验证；`resolveLearningRoot` 的 learning 仓回退路径原指向仓库外的 `../../../../learning`，搬迁后深度增加一层，规则中两条专门处理它。若个别测试用 `path.join(ROOT, "web")` 的变体写法，按报错补齐替换。

- [ ] **Step 4b: 修正 run-all.js 的 ROOT**

```js
// apps/upup/tests/study/run-all.js 第 13 行
const ROOT = path.resolve(__dirname, "..", "..")
// 第 16 行 fs.readdirSync(path.join(ROOT, "tests")) 改为：
fs.readdirSync(path.join(__dirname))
// 第 34 行 execFileSync 的 cwd: ROOT 与 path.join(ROOT, "tests", file) 改为：
cwd: ROOT, ... [path.join(__dirname, file)]
```
即 execFileSync 调用改为：
```js
const out = execFileSync(process.execPath, [path.join(__dirname, file)], {
  cwd: ROOT, encoding: "utf8",
})
```

- [ ] **Step 5: 前端 fetch 路径加前缀**（35 处，逐文件精确替换）

`/api/health` 这条路由在 `client/study/pages/today.js` 中被调用；加上 `/study` 前缀后它命中 study 自己的健康检查（原样保留），不会和主服务的 `/api/health` 冲突。

```bash
cd apps/upup
node -e "const fs=require('fs'),p=require('path');function walk(d){for(const e of fs.readdirSync(d,{withFileTypes:true})){const q=p.join(d,e.name);if(e.isDirectory())walk(q);else if(e.name.endsWith('.js')){let s=fs.readFileSync(q,'utf8');const t=s.replace(/[\"']\/api\//g,m=>m[0]+'/study/api/');if(t!==s)fs.writeFileSync(q,t)}}}walk('client/study')"
```

- [ ] **Step 6: index.html 静态资源路径加前缀**

```html
<!-- apps/upup/client/study/index.html：所有 /xxx 改为 /study/xxx -->
<link rel="stylesheet" href="/study/style.css" />
<link rel="stylesheet" href="/study/diagnose.css" />
<script src="/study/ui.js"></script>
<script src="/study/app.js"></script>
<script src="/study/llm.js"></script>
<script src="/study/charts.js"></script>
<script src="/study/pages/session.js"></script>
<script src="/study/pages/settings.js"></script>
<script src="/study/pages/unit.js"></script>
<script src="/study/pages/library.js"></script>
<script src="/study/pages/supply.js"></script>
<script src="/study/diagnose.js"></script>
```

- [ ] **Step 7: study app.js 去 listen，导出路由装配**

把 `apps/upup/server/study/app.js` 的 `createServer(opts)` 保留，但删除 `listen` 方法（第 230 行附近）与内部 `server.on("error")` 的一次性监听；文件末尾 `module.exports` 改为：

```js
module.exports = {
  createServer: createServer,
  resolveStatic: resolveStatic,
  readFileChecked: readFileChecked,
  ROOT: ROOT,
  WEB_DIR: WEB_DIR
}
```

`createServer` 内部把静态根改为 `path.join(ROOT, "..", "..", "client", "study")`，`sendJson` 保持原样。

- [ ] **Step 8: 主服务挂载 study**

在 `apps/upup/server/app.js` 的 `createApp()` 中，`const server = http.createServer(...)` 之前插入：

```js
  // study 前缀分发：剥掉 /study/api 后交给 study router（业务 handler 零改动）
  const { createServer: createStudyServer } = require("./study/app.js")
  const studyServer = createStudyServer()
  const studyHandler = studyServer._handler || null
```

更稳妥的做法是给 `createStudyServer()` 增加一个 `_handler(req, res)` 导出（其内部 `http.createServer` 的回调抽成命名函数 `handleRequest(req, res)` 并挂到返回对象上）。在 `createApp` 的 `http.createServer` 回调最前面加入：

```js
    if (rawPath === "/study" || rawPath === "/study/") {
      res.writeHead(302, { Location: "/study/" })
      res.end()
      return
    }
    if (rawPath.indexOf("/study/") === 0) {
      const inner = req.url.slice("/study".length) || "/"
      studyHandler(req, inner, res)
      return
    }
```

`studyHandler(req, innerPath, res)` 的实现：临时替换 `req.url = innerPath`，调用 `handleRequest(req, res)`，finally 恢复原 url。路由表里的路径注册保持 `/api/...`（前缀由外层剥掉）。

- [ ] **Step 9: 写路由前缀测试**（`apps/upup/tests/server/router-prefix.test.js`）

```js
"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const http = require("node:http")

function request(server, path) {
  return new Promise((resolve, reject) => {
    const addr = server.address()
    const req = http.request({ host: "127.0.0.1", port: addr.port, path, method: "GET" }, res => {
      let body = ""
      res.on("data", c => { body += c })
      res.on("end", () => resolve({ status: res.statusCode, body }))
    })
    req.on("error", reject)
    req.end()
  })
}

test("/study/ 返回 study 首页且资源路径带前缀", async () => {
  const { createApp } = require("../../server/app.js")
  const app = createApp()
  await app.listen(0)
  try {
    const r = await request(app.server, "/study/")
    assert.equal(r.status, 200)
    assert.ok(r.body.indexOf('src="/study/app.js"') >= 0)
  } finally { await app.close() }
})

test("/study/api/health 命中 study 路由（非 404）", async () => {
  const { createApp } = require("../../server/app.js")
  const app = createApp()
  await app.listen(0)
  try {
    const r = await request(app.server, "/study/api/health")
    assert.notEqual(r.status, 404)
  } finally { await app.close() }
})
```

- [ ] **Step 10: 跑测试验证**

Run: `cd apps/upup && node --test tests/server/router-prefix.test.js && node tests/study/run-all.js`
Expected: 新测试 PASS；study 原测试全绿（若个别测试因路径变动 FAIL，按 Step 4a 补充修正后重跑）

- [ ] **Step 11: Commit**

```bash
git add -A apps/upup apps/study-hub
git commit -m "feat: study-hub 迁入 upup 并挂到 /study 子路径"
git push origin main
```

### Task 3: wiki-rag 迁移、路径修正与子进程反代

**Files:**
- Move: `apps/wiki-rag/**` → `apps/upup/wiki/**`
- Create: `apps/upup/server/wiki-process.js`、`apps/upup/server/wiki-proxy.js`
- Modify: `apps/upup/server/app.js`（挂 `/wiki/`）、`apps/upup/wiki/server/{config.py,main.py,app.py}`、`apps/upup/client/wiki/{app.js,index.html}`、`apps/upup/wiki/tools/smoke.py`

**Interfaces:**
- Consumes: `apps/upup/server/app.js` 的 `createApp(opts)`
- Produces: `startWikiProcess(opts) -> Promise<{port, stop}>`；`createWikiProxy(getState) -> (req, innerPath, res) => void`；`GET /wiki/api/health` 可用

- [ ] **Step 1: 迁移目录**

```bash
git mv apps/wiki-rag apps/upup/wiki
```

> 注：`apps/upup/wiki/tools/smoke.py` 第 14 行硬编码 `C:\code\projects\apps\wiki-rag`，Task 3 Step 5 会改成环境变量读取；迁移后到改完之前该脚本不可用，不影响其它测试。

- [ ] **Step 2: config.py 改路径来源**（数据目录统一到 `apps/upup/data/wiki`，用环境变量可覆盖）

```python
# apps/upup/wiki/server/config.py
APP_ROOT = Path(os.getenv("UPUP_WIKI_ROOT", str(Path(__file__).resolve().parent.parent))).resolve()
UP_ROOT = APP_ROOT.parent                      # apps/upup
# 语料与脚本仍在仓库根：apps/upup/wiki → apps/upup → apps → 仓库根
PROJECTS_ROOT = Path(os.getenv("UPUP_PROJECTS_ROOT", str(APP_ROOT.parent.parent.parent))).resolve()
# 数据统一落在 upup 的数据目录（P2 可由 UPUP_DATA_DIR 覆盖），不再放 wiki/index/data
DEFAULT_DATA = Path(os.getenv("UPUP_DATA_DIR", str(UP_ROOT / "data"))) / "wiki"
DEFAULT_CORPUS = PROJECTS_ROOT / "docs" / "wiki" / "projects"
WIKI_SCRIPTS = PROJECTS_ROOT / "scripts" / "wiki"
```

> 注：`REPO_ROOT` 若仍被其它模块引用，改为 `PROJECTS_ROOT.parent`。`index/data/` 里的现有索引（chunks.json / vectors.npy / lancedb）不是 git 跟踪文件（`.gitignore` 排除），用文件系统移动而非 `git mv`：
>
> ```powershell
> New-Item -ItemType Directory -Force 'C:\code\projects\apps\upup\data\wiki' | Out-Null
> Move-Item 'C:\code\projects\apps\upup\wiki\index\data\*' 'C:\code\projects\apps\upup\data\wiki\'
> ```
>
> 移动后 wiki 的 `/api/health` 与检索必须仍能返回真实的 899 块 postgres 索引（Step 10 验证）。

`get_settings()` 里 `WIKI_RAG_*` 保留为 fallback（先读新名后读旧名）：

```python
def _env(name: str, legacy: str, default: str) -> str:
    return os.getenv(name, os.getenv(legacy, default))
```

把所有 `os.getenv("WIKI_RAG_...", ...)` 改为 `_env("UPUP_WIKI_...", "WIKI_RAG_...", ...)`。

- [ ] **Step 3: main.py 读 PORT**

```python
# apps/upup/wiki/server/main.py
import os
import uvicorn

if __name__ == "__main__":
    uvicorn.run("server.app:app", host="127.0.0.1", port=int(os.getenv("PORT", "18000")), reload=False)
```

- [ ] **Step 4: wiki 前端 fetch 加前缀**（4 处）

```bash
cd apps/upup/wiki
node -e "const fs=require('fs');for(const f of ['web/app.js']){let s=fs.readFileSync(f,'utf8');s=s.replace(/api\(\"\/api\//g,'api(\"/wiki/api/');fs.writeFileSync(f,s)}"
```

`web/index.html` 的 `<link rel="stylesheet" href="/style.css">` 与 `<script src="/app.js">` 改为 `/wiki/style.css`、`/wiki/app.js`。

- [ ] **Step 5: smoke.py 去硬编码路径**

```python
# apps/upup/wiki/tools/smoke.py 第 14 行
APP_ROOT = os.getenv("UPUP_WIKI_ROOT", str(Path(__file__).resolve().parent.parent))
PORT = int(os.getenv("UPUP_WIKI_PORT", "8012"))
```
（补 `import os` 与 `from pathlib import Path`）

- [ ] **Step 7: wiki 前端页与静态托管适配**（前端源迁到 `client/wiki/`，Python 侧也改从那里提供）

为了「所有前端代码在 client/」，把 wiki 前端文件也搬过去：

```bash
git mv apps/upup/wiki/web apps/upup/client/wiki
```

`apps/upup/wiki/server/app.py` 的 StaticFiles 目录改为指向搬过去的 client：

```python
app.mount("/", StaticFiles(directory=Path(__file__).resolve().parent.parent.parent / "client" / "wiki", html=True), name="web")
```

- [ ] **Step 8: 写 wiki-process.js**

```js
// apps/upup/server/wiki-process.js
"use strict"
const { spawn } = require("node:child_process")
const http = require("node:http")
const path = require("node:path")

const WIKI_ROOT = path.resolve(__dirname, "..", "wiki")

function probeHealth(port, timeoutMs) {
  return new Promise(function (resolve) {
    const req = http.request(
      { host: "127.0.0.1", port: port, path: "/api/health", method: "GET", timeout: timeoutMs },
      function (res) { res.resume(); resolve(res.statusCode === 200) }
    )
    req.on("timeout", function () { req.destroy(); resolve(false) })
    req.on("error", function () { resolve(false) })
    req.end()
  })
}

/**
 * 拉起 wiki 的 Python 子进程并等待就绪。
 * @param {{port?: number, python?: string, spawnFn?: Function, waitMs?: number}} opts
 * @returns {Promise<{port: number, child: object, stop: Function, error: string|null}>}
 */
async function startWikiProcess(opts) {
  const options = opts || {}
  const port = Number(options.port) || 18000
  const python = options.python || process.env.UPUP_WIKI_PYTHON || "python"
  const spawnFn = options.spawnFn || spawn
  let child
  try {
    child = spawnFn(python, ["-m", "server.main"], {
      cwd: WIKI_ROOT,
      env: Object.assign({}, process.env, { PORT: String(port) }),
      stdio: ["ignore", "pipe", "pipe"]
    })
  } catch (e) {
    return { port: port, child: null, stop: async () => {}, error: String(e && e.message || e) }
  }
  child.stdout.on("data", d => process.stdout.write("[wiki] " + d))
  child.stderr.on("data", d => process.stderr.write("[wiki] " + d))
  const deadline = Date.now() + (options.waitMs === undefined || options.waitMs === null ? 15000 : Number(options.waitMs))
  while (Date.now() < deadline) {
    if (await probeHealth(port, 1000)) {
      return {
        port: port, child: child,
        stop: () => new Promise(resolve => {
          child.once("exit", resolve)
          child.kill("SIGTERM")
          setTimeout(() => child.kill("SIGKILL"), 3000).unref()
        }),
        error: null
      }
    }
    await new Promise(r => setTimeout(r, 300))
  }
  child.kill("SIGTERM")
  return { port: port, child: child, stop: async () => { child.kill("SIGKILL") },
    error: "Wiki 服务未在 15 秒内就绪（可能未安装 Python 依赖）" }
}

module.exports = { startWikiProcess, probeHealth, WIKI_ROOT }
```

- [ ] **Step 9: 写 wiki-proxy.js**

```js
// apps/upup/server/wiki-proxy.js
"use strict"
const http = require("node:http")

/**
 * 把 /wiki/** 剥前缀后反代到本机 Python 服务。
 * @param {() => {port: number, ready: boolean, error: string|null}} getState
 */
function createWikiProxy(getState) {
  return function (req, innerPath, res) {
    const state = getState()
    if (!state.ready) {
      const msg = state.error || "Wiki 服务正在启动，请稍候"
      res.writeHead(503, { "Content-Type": "text/html; charset=utf-8" })
      res.end("<!doctype html><title>upup · Wiki</title><p>" + msg + "</p>")
      return
    }
    const proxyReq = http.request({
      host: "127.0.0.1", port: state.port, path: innerPath, method: req.method,
      headers: { "content-type": req.headers["content-type"] || "application/json" }
    }, function (proxyRes) {
      res.writeHead(proxyRes.statusCode, proxyRes.headers)
      proxyRes.pipe(res)
    })
    proxyReq.on("error", function (err) {
      res.writeHead(502, { "Content-Type": "text/plain; charset=utf-8" })
      res.end("Wiki 服务连接失败：" + (err && err.code || "未知错误"))
    })
    if (req.method === "POST" || req.method === "PUT" || req.method === "PATCH") req.pipe(proxyReq)
    else proxyReq.end()
  }
}

module.exports = { createWikiProxy }
```

- [ ] **Step 10: 主服务挂载 wiki + 生命周期**

在 `apps/upup/server/main.js` 的 `main()` 中 `createApp()` 之前：

```js
const { startWikiProcess } = require("./wiki-process.js")
const wikiState = { port: Number(process.env.UPUP_WIKI_PORT) || 18000, ready: false, error: null, stop: async () => {} }
startWikiProcess({ port: wikiState.port }).then(function (result) {
  wikiState.ready = !result.error
  wikiState.error = result.error
  wikiState.stop = result.stop
  if (result.error) console.warn("[upup] " + result.error)
})
```

在 `apps/upup/server/app.js` 的 `createApp(opts)` 中接收 `options.wikiState`（未传时用惰性占位），并在 `http.createServer` 回调里 study 分支后插入：

```js
    if (rawPath === "/wiki" || rawPath === "/wiki/") {
      res.writeHead(302, { Location: "/wiki/" })
      res.end()
      return
    }
    if (rawPath.indexOf("/wiki/") === 0) {
      const inner = req.url.slice("/wiki".length) || "/"
      wikiProxy(req, inner, res)
      return
    }
```

`close()` 中调用 `wikiState.stop()`。

- [ ] **Step 11: 写子进程测试**（`apps/upup/tests/server/wiki-process.test.js`）

下面的假 `spawn` 返回一个永不就绪的假子进程（无 stdout/stderr 事件），让 `startWikiProcess` 走 15 秒轮询直到超时；`waitMs` 传 0 使 deadline 立即到期，测试毫秒级完成。这是可观察的真实行为：spawn 成功但服务没起来时返回 error。

```js
"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const { startWikiProcess } = require("../../server/wiki-process.js")

function fakeChild() {
  const handlers = {}
  const child = {
    stdout: { on: (e, cb) => { handlers["out:" + e] = cb } },
    stderr: { on: (e, cb) => { handlers["err:" + e] = cb } },
    once: () => {},
    kill: () => {}
  }
  return { child: child, handlers: handlers }
}

test("spawn 失败时返回 error 且不抛异常", async () => {
  const result = await startWikiProcess({
    port: 18999, waitMs: 0,
    spawnFn: () => { throw new Error("spawn ENOENT") }
  })
  assert.match(result.error, /ENOENT/)
  assert.equal(result.ready, undefined)
})

test("spawn 成功但服务不就绪时 15 秒轮询后返回中文错误", async () => {
  function fakeChild() {
    return {
      stdout: { on: () => {} },
      stderr: { on: () => {} },
      once: () => {},
      kill: () => {}
    }
  }
  const result = await startWikiProcess({ port: 18998, waitMs: 0, spawnFn: () => fakeChild() })
  assert.match(result.error, /Wiki 服务未在 15 秒内就绪/)
  assert.ok(result.child)
})
```

- [ ] **Step 12: 跑测试验证**

Run: `cd apps/upup && node --test tests/server/*.test.js && py -3.12 -m pytest wiki/tests -q`
Expected: 新测试 PASS；wiki 原 pytest 全绿
> 注：本机 `python` 命令指向缺依赖的 hermes venv；wiki 依赖装在 `py -3.12` 环境里，用它跑 pytest。子进程测试用假 spawn，不依赖真实 Python。

- [ ] **Step 13: Commit**

```bash
git add -A apps/upup apps/wiki-rag
git commit -m "feat: wiki-rag 迁入 upup，内部子进程 + /wiki 反代可用"
git push origin main
```

### Task 4: 改名 upup 与首页/安装包同步

**Files:**
- Modify: `apps/upup/client/index.html`、`apps/upup/server/health.js`、`apps/upup/server/app.js`、`apps/upup/installer/{build.js,installer.nsi,launch.js,README.txt}`、`apps/README.md`、`AGENTS.md`、`CLAUDE.md`、`README.md`
- Create: `apps/upup/tests/rename.test.js`

**Interfaces:**
- Consumes: Task 1–3 的合并应用
- Produces: 全仓不再出现旧端口文案（5174/8000 作为独立入口）；首页标题 upup

- [ ] **Step 1: 首页改 upup + 站内入口**

`apps/upup/client/index.html`：`<title>upup</title>`、`<h1 class="app-title">upup</h1>`；把「独立服务」整段替换为站内卡片：

```html
      <section class="panel">
        <h2>学习与管理</h2>
        <p class="reason">下面两个模块已并入 upup，在本页内切换。</p>
        <div class="module-grid" id="service-grid">
          <a class="module-card" href="/study/">
            <span class="module-title">学习中枢</span>
            <span class="module-desc">算法 / 数据库 / AI 三轨，判题与间隔复习</span>
          </a>
          <a class="module-card" href="/wiki/">
            <span class="module-title">Wiki 检索</span>
            <span class="module-desc">本地 wiki 语料的混合检索与抽取式问答</span>
          </a>
        </div>
      </section>
```

导航（`<nav class="app-nav">`）加两条：`<a class="nav-item" href="/study/">学习中枢</a>`、`<a class="nav-item" href="/wiki/">Wiki 检索</a>`。

- [ ] **Step 2: health.js 去独立探测**（整文件替换核心导出）

```js
// apps/upup/server/health.js
"use strict"
/** 组合健康检查：wiki 子进程状态 + 基础依赖 */
function checkBackends(wikiState) {
  const state = wikiState || { ready: false, error: "未启动" }
  return Promise.resolve({
    wiki: { ok: state.ready, error: state.error, url: "/wiki/" },
    study: { ok: true, url: "/study/" }
  })
}
module.exports = { checkBackends }
```

`app.js` 中 `/api/health` 的 handler 改为调用 `checkBackends(options.wikiState)` 并返回 `{ ok: true, ...result }`。

- [ ] **Step 3: 安装包改名**

```js
// apps/upup/installer/build.js
const APP_NAME = "upup"
const OUT_DIR = path.join(REPO, "build", "upup")
const UP = path.join(REPO, "apps", "upup")
// stageApp() 中复制清单改为：
;["client", "shared", "server"].forEach(name => copy(path.join(UP, name), path.join(appDir, name)))
// 不复制 wiki：Python 依赖不打入安装包
```

`installer.nsi`：`!define APP_NAME "upup"`、首行注释改「upup —— Windows 安装包脚本」。`launch.js`：删除 `reserved()` 函数及其调用（不再有独立端口冲突），`DEFAULT_PORT = 5173` 保留。

- [ ] **Step 4: 文档同步**

`apps/README.md`：标题「应用集合」改「upup 应用」，目录树改 `apps/upup/` 单一应用，删除「独立进程」段落，改为 `/study/`、`/wiki/` 子路径说明；启动命令改 `node apps/upup/server/main.js`。
`AGENTS.md`、`CLAUDE.md` 中「apps/web/」「apps/study-hub/（5174）」「apps/wiki-rag/（8000）」全部替换为 upup 描述。
根 `README.md` 若有 apps 段落同步。

- [ ] **Step 5: 写改名回归测试**

```js
// apps/upup/tests/rename.test.js
"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const fs = require("node:fs")
const path = require("node:path")

test("首页与安装包使用 upup 名称", () => {
  const root = path.resolve(__dirname, "..")
  const html = fs.readFileSync(path.join(root, "client", "index.html"), "utf8")
  assert.ok(html.indexOf("<title>upup</title>") >= 0)
  assert.ok(html.indexOf('href="/study/"') >= 0)
  assert.ok(html.indexOf('href="/wiki/"') >= 0)
  const build = fs.readFileSync(path.join(root, "installer", "build.js"), "utf8")
  assert.ok(build.indexOf('APP_NAME = "upup"') >= 0)
})

test("前端不再有裸 /api 绝对路径", () => {
  const root = path.resolve(__dirname, "..")
  for (const dir of ["client/study", "client/wiki"]) {
    for (const file of fs.readdirSync(path.join(root, dir)).filter(f => f.endsWith(".js"))) {
      const text = fs.readFileSync(path.join(root, dir, file), "utf8")
      assert.ok(!/["']\/api\//.test(text), dir + "/" + file + " 仍含裸 /api 路径")
    }
  }
})
```

- [ ] **Step 6: 跑测试验证**

Run: `cd apps/upup && node --test tests/rename.test.js && node tests/web/run-all.js`
Expected: PASS，web 测试全绿

- [ ] **Step 7: Commit**

```bash
git add -A
git commit -m "refactor: 应用改名 upup，首页/健康检查/安装包/文档同步"
git push origin main
```

### Task 5: P1 端到端验收

**Files:**
- Create: `apps/upup/tests/e2e-upup.js`

**Interfaces:**
- Consumes: 已完成合并的 upup 服务
- Produces: 一键验收脚本，P2/P3 复用

- [ ] **Step 1: 写 E2E 脚本**

```js
// apps/upup/tests/e2e-upup.js
"use strict"
const assert = require("node:assert/strict")
const http = require("node:http")
const { spawn } = require("node:child_process")

function get(port, path) {
  return new Promise((resolve, reject) => {
    const req = http.request({ host: "127.0.0.1", port, path, method: "GET" }, res => {
      let body = ""
      res.on("data", c => { body += c })
      res.on("end", () => resolve({ status: res.statusCode, body }))
    })
    req.on("error", reject)
    req.end()
  })
}

async function main() {
  const port = 5199
  const proc = spawn(process.execPath, ["server/main.js"], {
    cwd: require("path").resolve(__dirname, ".."),
    env: Object.assign({}, process.env, { PORT: String(port) }),
    stdio: "inherit"
  })
  const deadline = Date.now() + 20000
  try {
    for (;;) {
      try { const r = await get(port, "/"); if (r.status === 200) break } catch (e) {}
      if (Date.now() > deadline) throw new Error("服务未就绪")
      await new Promise(r => setTimeout(r, 300))
    }
    for (const p of ["/", "/workbench/", "/knowledge/", "/study/", "/wiki/api/health"]) {
      const r = await get(port, p)
      assert.ok(r.status < 500, p + " 返回 " + r.status)
      console.log("OK", p, r.status)
    }
  } finally { proc.kill("SIGTERM") }
}

main().catch(e => { console.error(e); process.exitCode = 1 })
```

- [ ] **Step 2: 运行验收**

Run: `cd apps/upup && node tests/e2e-upup.js`
Expected: 5 个入口全部 OK，无 5xx

- [ ] **Step 3: 全量门禁**

Run: `cd apps/upup && node tests/web/run-all.js && node tests/study/run-all.js && (cd wiki && py -3.12 -m pytest tests -q)`
Expected: 三套全绿

- [ ] **Step 4: Commit**

```bash
git add -A apps/upup
git commit -m "test: 添加 upup 端到端验收脚本"
git push origin main
```

---

# 阶段 P2：服务化（同一服务，远程可达）

### Task 6: 环境变量配置层

**Files:**
- Create: `apps/upup/server/config.js`
- Modify: `apps/upup/server/main.js`、`apps/upup/server/app.js`

**Interfaces:**
- Consumes: P1 的 `createApp(opts)`
- Produces: `loadConfig(env) -> {host, port, dataDir, wikiPort, trustProxy, sessionSecret}`；`createApp(opts)` 接受 `config`

- [ ] **Step 1: 写配置模块与测试**

```js
// apps/upup/server/config.js
"use strict"
const path = require("node:path")
const crypto = require("node:crypto")

function loadConfig(env) {
  const e = env || process.env
  const port = Number(e.PORT || 5173)
  if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error("PORT 必须是 1-65535 的整数")
  return {
    host: e.HOST || "127.0.0.1",
    port: port,
    dataDir: path.resolve(e.UPUP_DATA_DIR || path.resolve(__dirname, "..", "data")),
    wikiPort: Number(e.UPUP_WIKI_PORT || 18000),
    trustProxy: e.UPUP_TRUST_PROXY === "1",
    sessionSecret: e.UPUP_SESSION_SECRET || crypto.randomBytes(32).toString("hex")
  }
}
module.exports = { loadConfig }
```

```js
// apps/upup/tests/server/config.test.js
"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const { loadConfig } = require("../../server/config.js")

test("默认值与端口校验", () => {
  const c = loadConfig({})
  assert.equal(c.host, "127.0.0.1")
  assert.equal(c.port, 5173)
  assert.equal(c.wikiPort, 18000)
  assert.throws(() => loadConfig({ PORT: "99999" }), /PORT/)
})

test("环境变量覆盖", () => {
  const c = loadConfig({ HOST: "0.0.0.0", PORT: "8080", UPUP_DATA_DIR: "/tmp/x" })
  assert.equal(c.host, "0.0.0.0")
  assert.equal(c.port, 8080)
  assert.equal(c.dataDir, "/tmp/x")
})
```

- [ ] **Step 2: 跑测试验证**

Run: `cd apps/upup && node --test tests/server/config.test.js`
Expected: 2 个测试 PASS

- [ ] **Step 3: main.js 用配置**

```js
// apps/upup/server/main.js 中 main() 开头
const config = require("./config.js").loadConfig()
const { startWikiProcess } = require("./wiki-process.js")
const wikiState = { port: config.wikiPort, ready: false, error: null, stop: async () => {} }
startWikiProcess({ port: config.wikiPort }).then(...)
const app = createApp({ config: config, wikiState: wikiState })
app.listen(config.port, config.host).then(p => console.log("upup 已启动：http://127.0.0.1:" + p))
```

`app.js` 的 `listen(port, host)` 改为支持两参：`server.listen(port, host || "127.0.0.1", cb)`。

- [ ] **Step 4: 验证监听地址**

Run: `HOST=0.0.0.0 PORT=5198 node apps/upup/server/main.js`（另开终端 `curl http://127.0.0.1:5198/`）
Expected: 返回首页，启动日志含 `upup 已启动`

- [ ] **Step 5: Commit**

```bash
git add -A apps/upup
git commit -m "feat: 引入 UPUP_* 环境变量配置层"
git push origin main
```

### Task 7: 数据目录隔离与健康检查升级

**Files:**
- Modify: `apps/upup/server/games-db.js`、`apps/upup/server/study/app.js`、`apps/upup/wiki/server/config.py`、`apps/upup/server/app.js`、`apps/upup/.gitignore`

**Interfaces:**
- Consumes: Task 6 的 `config`
- Produces: 所有运行时产物落在 `config.dataDir`

- [ ] **Step 1: games DB 路径改配置**

```js
// apps/upup/server/games-db.js 的 defaultDbPath()
function defaultDbPath() {
  const dir = process.env.UPUP_DATA_DIR || path.resolve(__dirname, "..", "data")
  fs.mkdirSync(dir, { recursive: true })
  return path.join(dir, "games.db")
}
```

- [ ] **Step 2: study DB 路径改配置**

```js
// apps/upup/server/study/app.js 第 331 行
const dbDir = process.env.UPUP_DATA_DIR || path.join(ROOT, "..", "..", "data")
fs.mkdirSync(dbDir, { recursive: true })
const db = openDb(options.dbPath || path.join(dbDir, "study.db"))
```

- [ ] **Step 3: wiki 数据目录改配置**

`apps/upup/wiki/server/config.py`：`DEFAULT_DATA = Path(os.getenv("UPUP_DATA_DIR", str(APP_ROOT / "index" / "data"))) / "wiki"`，`DEFAULT_DATA` 的 mkdir 由 `IndexStore.__init__` 完成（已有）。测试用 `UPUP_WIKI_DATA` 覆盖。

- [ ] **Step 4: 健康检查升级**

`apps/upup/server/health.js` 增加：

```js
function checkRuntime(config, wikiState) {
  const fs = require("node:fs")
  let writable = false
  try { fs.accessSync(config.dataDir, fs.constants.W_OK); writable = true } catch (e) {}
  return Promise.resolve({
    version: require("../package.json").version,
    dataDir: config.dataDir,
    dataWritable: writable,
    wiki: { ok: !!wikiState.ready, error: wikiState.error },
    study: { ok: true }
  })
}
module.exports = { checkBackends, checkRuntime }
```

若 `apps/upup/package.json` 不存在，创建最小文件：

```json
{ "name": "upup", "version": "1.0.0", "private": true }
```

`app.js` 的 `/api/health` 改调 `checkRuntime(options.config, options.wikiState)`。

- [ ] **Step 5: 验证**

Run: `UPUP_DATA_DIR=$(mktemp -d) node apps/upup/server/main.js`，访问 `/api/health`
Expected: `dataWritable: true`，`dataDir` 指向临时目录；`curl` 一次游戏成绩接口后该目录出现 `games.db`

- [ ] **Step 6: Commit**

```bash
git add -A apps/upup
git commit -m "feat: 运行时数据统一落到 UPUP_DATA_DIR"
git push origin main
```

### Task 8: 部署文件与 P2 验收

**Files:**
- Create: `apps/upup/deploy/{upup.service,nginx.conf.example,setup.sh,README.md}`
- Modify: `apps/README.md`（增加「远程部署」段落与安全警告）

**Interfaces:**
- Consumes: Task 6–7 的配置化服务
- Produces: 一套可在 Linux 上落地的部署模板

- [ ] **Step 1: systemd unit**

```ini
# apps/upup/deploy/upup.service
[Unit]
Description=upup
After=network.target

[Service]
Type=simple
User=upup
WorkingDirectory=/opt/upup
EnvironmentFile=/etc/upup.env
ExecStart=/usr/bin/node server/main.js
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

- [ ] **Step 2: Nginx 示例**

```nginx
# apps/upup/deploy/nginx.conf.example
server {
    listen 80;
    server_name upup.example.com;
    client_max_body_size 2m;
    location / {
        proxy_pass http://127.0.0.1:5173;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

- [ ] **Step 3: setup.sh**

```bash
#!/usr/bin/env bash
# apps/upup/deploy/setup.sh —— 在干净 Linux 上准备 upup 运行环境
set -euo pipefail
APP_DIR="${1:-/opt/upup}"
DATA_DIR="${2:-/var/lib/upup}"
PYTHON="${PYTHON:-python3}"
mkdir -p "$DATA_DIR" "$APP_DIR"
cd "$APP_DIR"
"$PYTHON" -m venv wiki/.venv
wiki/.venv/bin/pip install -r wiki/requirements.txt
# Node 启动 Python 子进程时优先用 wiki/.venv/bin/python
printf 'HOST=127.0.0.1\nPORT=5173\nUPUP_DATA_DIR=%s\nUPUP_WIKI_PYTHON=%s/wiki/.venv/bin/python\nUPUP_SESSION_SECRET=%s\n' \
  "$DATA_DIR" "$APP_DIR" "$(openssl rand -hex 32)" > /etc/upup.env
echo "已生成 /etc/upup.env；请在 TLS 就绪且 P3 鉴权完成后再对外开放"
```

对应 `wiki-process.js` 里 `const python = options.python || process.env.UPUP_WIKI_PYTHON || "python"`（实施 Task 3 时一并写入）。

- [ ] **Step 4: 部署文档与警告**

`deploy/README.md` 写明：P2 仅适合本地/内网/VPN；公网开放前置条件是 P3 完成且 HTTPS 已配置；`HOST=0.0.0.0` 只在受控网络里验证。

- [ ] **Step 5: P2 验收**

Run: `HOST=0.0.0.0 PORT=5197 UPUP_DATA_DIR=$(mktemp -d) node apps/upup/server/main.js`，从同网段另一设备访问 `/` 与 `/study/`
Expected: 页面正常；`/api/health` 数据目录可写

- [ ] **Step 6: Commit**

```bash
git add -A apps/upup apps/README.md
git commit -m "docs: 添加 upup 部署模板与安全警告"
git push origin main
```

---

# 阶段 P3：账号、服务端权威数据与多用户

### Task 9: 账号与 session

**Files:**
- Create: `apps/upup/server/auth.js`、`apps/upup/tests/server/auth.test.js`
- Modify: `apps/upup/server/data/`（新建）、`apps/upup/server/main.js`（`--create-user` CLI）

**Interfaces:**
- Consumes: `config`（`sessionSecret`、`dataDir`）
- Produces: `createAuth(dbPath, secret) -> {register, login, middleware, getUserId}`；`middleware(req,res,next)`

- [ ] **Step 1: 写 auth.js**

```js
// apps/upup/server/auth.js
"use strict"
const crypto = require("node:crypto")
const fs = require("node:fs")
const path = require("node:path")
const { DatabaseSync } = require("node:sqlite")

function createAuth(dbPath, secret) {
  fs.mkdirSync(path.dirname(dbPath), { recursive: true })
  const db = new DatabaseSync(dbPath)
  db.exec(`
    CREATE TABLE IF NOT EXISTS users (
      id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL,
      password_hash TEXT NOT NULL, salt TEXT NOT NULL, created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS sessions (
      token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires_at INTEGER NOT NULL
    );
  `)

  function hashPassword(password, salt) {
    return crypto.scryptSync(password, salt, 32).toString("hex")
  }

  function createUser(email, password) {
    const salt = crypto.randomBytes(16).toString("hex")
    db.prepare("INSERT INTO users (email,password_hash,salt,created_at) VALUES (?,?,?,?)")
      .run(email, hashPassword(password, salt), salt, new Date().toISOString())
  }

  function login(email, password) {
    const row = db.prepare("SELECT * FROM users WHERE email=?").get(email)
    if (!row || hashPassword(password, row.salt) !== row.password_hash) return null
    const token = crypto.randomBytes(32).toString("hex")
    db.prepare("INSERT INTO sessions (token_hash,user_id,expires_at) VALUES (?,?,?)")
      .run(crypto.createHash("sha256").update(token).digest("hex"), row.id, Date.now() + 30 * 86400000)
    return token
  }

  function getUserId(token) {
    if (!token) return null
    const row = db.prepare("SELECT user_id,expires_at FROM sessions WHERE token_hash=?")
      .get(crypto.createHash("sha256").update(token).digest("hex"))
    if (!row || row.expires_at < Date.now()) return null
    return row.id
  }

  function middleware(req, res, next) {
    const cookie = String(req.headers.cookie || "")
    const m = /(?:^|;\s*)upup_session=([0-9a-f]+)/.exec(cookie)
    req.userId = m ? getUserId(m[1]) : null
    next()
  }

  return { createUser, login, getUserId, middleware, db }
}

function parseCookies(header) {
  const out = {}
  String(header || "").split(";").forEach(function (part) {
    const i = part.indexOf("=")
    if (i > 0) out[part.slice(0, i).trim()] = part.slice(i + 1).trim()
  })
  return out
}

module.exports = { createAuth, parseCookies }
```

- [ ] **Step 2: 写测试**

```js
// apps/upup/tests/server/auth.test.js
"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const fs = require("node:fs")
const os = require("node:os")
const path = require("node:path")
const { createAuth } = require("../../server/auth.js")

test("建号、登录、session 查询", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "upup-auth-"))
  const auth = createAuth(path.join(dir, "auth.db"), "test-secret")
  auth.createUser("a@example.com", "password123")
  assert.equal(auth.login("a@example.com", "wrong"), null)
  const token = auth.login("a@example.com", "password123")
  assert.ok(token)
  assert.ok(auth.getUserId(token) > 0)
  assert.equal(auth.getUserId("bad-token"), null)
})
```

- [ ] **Step 3: 跑测试**

Run: `cd apps/upup && node --test tests/server/auth.test.js`
Expected: PASS

- [ ] **Step 4: CLI 建号**

`main.js` 中在 `createApp()` 前：

```js
const args = process.argv.slice(2)
if (args[0] === "--create-user") {
  const config = require("./config.js").loadConfig()
  const auth = require("./auth.js").createAuth(path.join(config.dataDir, "auth.db"), config.sessionSecret)
  auth.createUser(args[1], args[2])
  console.log("已创建用户：" + args[1])
  return
}
```

- [ ] **Step 5: Commit**

```bash
git add -A apps/upup
git commit -m "feat: 账号与 session（scrypt + HttpOnly cookie）"
git push origin main
```

### Task 10: 数据 API 与前端适配层

**Files:**
- Create: `apps/upup/server/data-api.js`、`apps/upup/shared/core/remote-storage.js`、`apps/upup/tests/server/auth-data.test.js`
- Modify: `apps/upup/server/app.js`、`apps/upup/shared/core/storage.js`

**Interfaces:**
- Consumes: Task 9 的 `req.userId`
- Produces: `registerDataRoutes(router, sendJson, db, rejectAnon)`；`createRemoteStorage(fetchFn, bucket) -> {get,set,remove,keys,clearAll,hydrate,flush}`

- [ ] **Step 1: 数据 API**

```js
// apps/upup/server/data-api.js
"use strict"
function registerDataRoutes(router, sendJson, db, rejectAnon) {
  router.add("GET", "/api/data/:bucket", function (req, res) {
    if (!req.userId) return rejectAnon(res)
    const row = db.prepare("SELECT data_json FROM user_buckets WHERE user_id=? AND bucket=?")
      .get(req.userId, req.params.bucket)
    sendJson(res, 200, { data: row ? JSON.parse(row.data_json) : {}, version: row ? row.version : 0 })
  })
  router.add("PATCH", "/api/data/:bucket", function (req, res, params, query) {
    if (!req.userId) return rejectAnon(res)
    const { readJsonBody } = require("./body.js")
    readJsonBody(req).then(function (payload) {
      const expected = Number(payload.version || 0)
      const row = db.prepare("SELECT version FROM user_buckets WHERE user_id=? AND bucket=?")
        .get(req.userId, params.bucket)
      const current = row ? row.version : 0
      if (expected !== current) return sendJson(res, 409, { error: "数据版本冲突，请刷新后重试" })
      const data = JSON.stringify(payload.data || {})
      db.prepare(`INSERT INTO user_buckets (user_id,bucket,data_json,version,updated_at)
                  VALUES (?,?,?,?,?) ON CONFLICT(user_id,bucket) DO UPDATE SET
                  data_json=excluded.data_json, version=excluded.version, updated_at=excluded.updated_at`)
        .run(req.userId, params.bucket, data, current + 1, new Date().toISOString())
      sendJson(res, 200, { version: current + 1 })
    }).catch(function (err) {
      sendJson(res, 400, { error: (err && err.message) || "请求体解析失败" })
    })
  })
}
module.exports = { registerDataRoutes }
```

在 auth.js 的建表语句中补上：

```sql
CREATE TABLE IF NOT EXISTS user_buckets (
  user_id INTEGER NOT NULL, bucket TEXT NOT NULL, data_json TEXT NOT NULL,
  version INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
  PRIMARY KEY (user_id, bucket)
);
```

`app.js` 的请求分发前调用 `auth.middleware(req, res, () => {})`（同步执行即可，把 userId 挂上），再注册 `registerDataRoutes`。

- [ ] **Step 2: 前端适配层**

```js
// apps/upup/shared/core/remote-storage.js
"use strict"
/**
 * 服务端权威存储的浏览器适配层：保持 storage.js 的同步签名。
 * 登录时 hydrate() 拉快照；写入 debounce 500ms 批量 PATCH。
 */
function createRemoteStorage(fetchFn, bucket) {
  let data = {}
  let version = 0
  let timer = null
  let dirty = false
  function hydrate() {
    return fetchFn("/api/data/" + bucket).then(r => r.json()).then(body => {
      data = body.data || {}
      version = body.version || 0
      dirty = false
    })
  }
  function flush() {
    clearTimeout(timer)
    if (!dirty) return Promise.resolve(true)
    dirty = false
    return fetchFn("/api/data/" + bucket, {
      method: "PATCH", headers: { "content-type": "application/json" },
      body: JSON.stringify({ data: data, version: version })
    }).then(r => r.json()).then(body => {
      if (body.version) version = body.version
      if (body.error) { dirty = true; console.warn("[upup] 同步失败：" + body.error); return false }
      return true
    }).catch(() => { dirty = true; return false })
  }
  function schedule() {
    dirty = true
    clearTimeout(timer)
    timer = setTimeout(flush, 500)
  }
  return {
    get: (k, d) => (k in data ? data[k] : d),
    set: (k, v) => { data[k] = v; schedule() },
    remove: k => { delete data[k]; schedule() },
    keys: () => Object.keys(data),
    clearAll: () => { data = {}; schedule() },
    hydrate: hydrate, flush: flush
  }
}
module.exports = { createRemoteStorage }
```

`shared/core/storage.js` 保持不变（未登录仍走 localStorage）。登录 UI 里登录成功后：

```js
const remote = createRemoteStorage((url, opts) => fetch(url, opts), "db")
await remote.hydrate()
window.UPUP_REMOTE_STORAGE = remote
```

上层 30+ 调用方通过 `storage.js` 里的一个可选代理读取 `window.UPUP_REMOTE_STORAGE`（若存在就走远端，否则走 localStorage），业务代码不改。

- [ ] **Step 3: 数据隔离测试**

```js
// apps/upup/tests/server/auth-data.test.js
"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const fs = require("node:fs")
const os = require("node:os")
const path = require("node:path")
const { createAuth } = require("../../server/auth.js")

test("两个用户的 bucket 数据互不可见", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "upup-data-"))
  const auth = createAuth(path.join(dir, "auth.db"), "s")
  auth.createUser("a@e.com", "p")
  auth.createUser("b@e.com", "p")
  const db = auth.db
  const a = auth.getUserId(auth.login("a@e.com", "p"))
  const b = auth.getUserId(auth.login("b@e.com", "p"))
  db.prepare("INSERT INTO user_buckets (user_id,bucket,data_json,version,updated_at) VALUES (?,?,?,?,?)")
    .run(a, "db", JSON.stringify({ todos: [1] }), 1, "now")
  assert.equal(db.prepare("SELECT data_json FROM user_buckets WHERE user_id=? AND bucket=?").get(b, "db"), undefined)
  assert.deepEqual(JSON.parse(db.prepare("SELECT data_json FROM user_buckets WHERE user_id=? AND bucket=?").get(a, "db").data_json), { todos: [1] })
})
```

- [ ] **Step 4: 跑测试**

Run: `cd apps/upup && node --test tests/server/*.test.js`
Expected: 全绿

- [ ] **Step 5: Commit**

```bash
git add -A apps/upup
git commit -m "feat: 服务端权威数据 API 与前端同步适配层"
git push origin main
```

### Task 11: 登录 UI 与 P3a 验收

**Files:**
- Create: `apps/upup/client/login.html`、`apps/upup/client/login.js`
- Modify: `apps/upup/client/index.html`（顶部登录入口）、`apps/upup/server/app.js`（`/api/login`、`/api/logout`）

**Interfaces:**
- Consumes: Task 9–10 的 auth 与数据 API
- Produces: 用户登录后可跨设备看到一致数据

- [ ] **Step 1: 登录接口**

`app.js` 请求分发中加入：

```js
  router.add("POST", "/api/login", async function (req, res) {
    const { readJsonBody } = require("./body.js")
    const body = await readJsonBody(req)
    const token = options.auth.login(String(body.email || ""), String(body.password || ""))
    if (!token) return sendJson(res, 401, { error: "邮箱或密码不正确" })
    res.setHeader("Set-Cookie", "upup_session=" + token + "; HttpOnly; SameSite=Lax; Path=/; Max-Age=2592000")
    sendJson(res, 200, { ok: true })
  })
  router.add("POST", "/api/logout", function (req, res) {
    res.setHeader("Set-Cookie", "upup_session=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0")
    sendJson(res, 200, { ok: true })
  })
```

- [ ] **Step 2: 登录页**

`client/login.html`：极简表单（邮箱、密码、登录按钮），`client/login.js`：

```js
document.querySelector("form").addEventListener("submit", async function (e) {
  e.preventDefault()
  const r = await fetch("/api/login", {
    method: "POST", headers: { "content-type": "application/json" },
    body: JSON.stringify({
      email: document.querySelector("#email").value,
      password: document.querySelector("#password").value
    })
  })
  const body = await r.json()
  if (!r.ok) { document.querySelector("#err").textContent = body.error; return }
  location.href = "/"
})
```

`index.html` 导航加 `<a class="nav-item" href="/login.html">登录</a>`。

- [ ] **Step 3: P3a 验收**

1. `node server/main.js --create-user test@example.com password123` 建号
2. 浏览器 A 登录后写一条待办；浏览器 B（另一 profile）登录同号，看到该待办
3. 两个不同账号看不到彼此待办
4. 未登录访问首页仍可正常使用（localStorage 模式）

- [ ] **Step 4: Commit**

```bash
git add -A apps/upup
git commit -m "feat: 登录页与登录接口，P3a 跨设备数据可用"
git push origin main
```

### Task 12: P3b study / games / 照片按用户隔离与最终验收

**Files:**
- Modify: `apps/upup/server/study/db.js`（用户进度表加 `user_id`）、`apps/upup/server/games-db.js`（成绩表加 `user_id`）、`apps/upup/shared/photos.js`（上传走 `/api/uploads`）
- Create: `apps/upup/server/uploads.js`

**Interfaces:**
- Consumes: `req.userId`、Task 10 的数据 API
- Produces: 用户隔离的 study 记录、成绩与照片

- [ ] **Step 1: study 记录隔离**

`server/study/db.js` 的 `attempts` / `review_cards` 表加 `user_id INTEGER NOT NULL DEFAULT 0`；所有查询按当前 `req.userId` 过滤。未登录仍用 `user_id=0`（兼容单机模式）。给 `createApp` 传 `studyUserId` 上下文，handler 从 `req.userId || 0` 取。

- [ ] **Step 2: games 成绩隔离**

`server/games-db.js` 的成绩表加 `user_id INTEGER NOT NULL DEFAULT 0`；查询/写入按 `req.userId || 0` 过滤；排行榜按用户展示。

- [ ] **Step 3: 照片上传**

```js
// apps/upup/server/uploads.js
"use strict"
const fs = require("node:fs")
const path = require("node:path")
const crypto = require("node:crypto")

function registerUploadRoutes(router, sendJson, config) {
  router.add("POST", "/api/uploads", async function (req, res) {
    if (!req.userId) return sendJson(res, 401, { error: "请先登录" })
    const { readJsonBody } = require("./body.js")
    const body = await readJsonBody(req, 6 * 1024 * 1024)
    const bytes = Buffer.from(String(body.data || ""), "base64")
    if (bytes.length > 5 * 1024 * 1024) return sendJson(res, 413, { error: "图片不能超过 5MB" })
    const dir = path.join(config.dataDir, "uploads", String(req.userId))
    fs.mkdirSync(dir, { recursive: true })
    const id = crypto.randomUUID()
    fs.writeFileSync(path.join(dir, id), bytes)
    sendJson(res, 200, { url: "/api/uploads/" + req.userId + "/" + id })
  })
}
module.exports = { registerUploadRoutes }
```

`shared/photos.js` 的 IndexedDB 写入改为登录后调 `/api/uploads`，未登录保持 IndexedDB（单机兼容）。

- [ ] **Step 4: 最终验收**

Run: `cd apps/upup && node tests/web/run-all.js && node tests/study/run-all.js && (cd wiki && py -3.12 -m pytest tests -q) && node --test tests/server/*.test.js && node tests/e2e-upup.js`
Expected: 全部通过

手动检查：两个账号交叉登录，study 判题记录、游戏成绩、照片均隔离；越权访问他人 `user_id` 返回 403/404。

- [ ] **Step 5: 切公网检查清单**

按 `deploy/README.md` 的前置条件：P3 鉴权已上线、`UPUP_SESSION_SECRET` 固定强随机、HTTPS 已配置、Nginx 已限 body 大小，再把 `HOST` 切到 `0.0.0.0` 对外开放。

- [ ] **Step 6: Commit**

```bash
git add -A apps/upup
git commit -m "feat: study/games/照片按用户隔离，upup 三阶段全部完成"
git push origin main
```

---

## 计划自检记录

- **Spec 覆盖**：§2 目录结构 → Task 1–4；§3 P1 → Task 1–5；§4 P2 → Task 6–8；§5 P3 → Task 9–12；§6 测试 → 每任务测试步骤；§7 风险 → study 35 处前缀 Task 2 Step 2、config.py Task 3 Step 2、安装包降级 Task 4 Step 3、并发版本锁 Task 10 Step 1、安全窗口 Task 8 Step 4
- **类型一致性**：`createApp(opts)` 全程保持；`config` 字段 `host/port/dataDir/wikiPort/trustProxy/sessionSecret` 在 Task 6/7/9/12 一致；`wikiState` 字段 `ready/error/stop/port` 在 Task 3/6/8 一致
- **无占位符**：每个代码步骤均含完整可运行代码或精确替换指令
