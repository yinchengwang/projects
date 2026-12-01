# upup 部署模板（P3 已落地）

本目录提供一套可在 Linux 上落地的部署模板：systemd unit、Nginx 示例与一键准备脚本。
默认适合本地 / 内网 / VPN 使用；公网开放必须完成下方前置条件。

## ⚠️ 安全窗口（务必先读）

- P3 鉴权已落地：账号 + scrypt 密码 + HMAC session + HttpOnly cookie + 登录失败 5 次锁 60 秒；
  所有用户数据按登录用户隔离。**不要再按「无鉴权」的旧口径部署**。
- **公网开放的前置条件（缺一不可）**：
  1. HTTPS（TLS）已配置，Nginx 示例中的 80 端口仅用于本地转发演示（示例本身不含 TLS / 鉴权）；
  2. Nginx 配置反代限速（登录接口按 IP 限速，见下文），后端只监听 `127.0.0.1`；
  3. `/etc/upup.env` 中 `UPUP_SESSION_SECRET` 为固定强随机值（setup.sh 生成，重启不失效）。
- `HOST=0.0.0.0` 只能在受控网络（本机回环、内网或 VPN）里验证，不要在有公网入口的机器上长期这样跑。

## 已知限制

- **单机期 localStorage / IndexedDB 的旧数据不自动迁移**：用户明确决定不做迁移（单机期没有实际使用，不存在迁移需求）。升级到登录模式后，本机旧数据仍留在浏览器里，不会自动上传到服务端；需要的话请手动导出再导入。

## 反向代理与 Secure cookie（P3）

`UPUP_TRUST_PROXY=1` 时，登录接口按 `X-Forwarded-Proto: https` 决定给 cookie 加 `Secure` 标记。
**只有可信反向代理能访问后端时才能启用该开关**——否则客户端可伪造该请求头。
Nginx 示例已透传 `X-Forwarded-Proto` / `X-Forwarded-For`；上线前请：

1. 用 HTTPS 终结在 Nginx（TLS），后端只监听 `127.0.0.1`；
2. 在 Nginx 配置限速（登录接口按 IP 限速，如 `limit_req zone=login burst=5 nodelay`），
   服务端已有按 IP+邮箱的 5 次失败锁 60 秒，但多实例部署时不共享计数，需反代层补充；
3. 启动日志若出现「已启用 UPUP_TRUST_PROXY」告警，确认第 1 条已满足。

## 前置条件（Linux）

- Node ≥ 24（systemd 以 `/usr/bin/node` 启动，先确认 `command -v node` 与之相同；不一致就改 `upup.service` 的 `ExecStart`）。
- `python3` 以及 `python3-venv`、`python3-pip`（Debian/Ubuntu 的 `ensurepip` 常缺，缺了 `python3 -m venv` 会失败）。
- `openssl`（生成 `UPUP_SESSION_SECRET`：P3 鉴权必需，缺失会导致 auth 启动失败）。
- root 权限（创建系统用户、写 `/etc/upup.env`、chown 目录）。

## 文件

| 文件 | 作用 |
|---|---|
| `upup.service` | systemd unit，`User=upup`（setup.sh 创建）、`EnvironmentFile=/etc/upup.env`，工作目录 `/opt/upup` |
| `nginx.conf.example` | 反代示例（80 → 127.0.0.1:5173），含 HTTP/1.1 与 300 秒读超时；不带 TLS/鉴权 |
| `setup.sh` | 建系统用户并授权目录、建 venv 装 wiki 依赖、复制 wiki 语料/脚本、生成 `/etc/upup.env` |

## 部署步骤（Linux，受控网络内）

```bash
# 1. 把 apps/upup 内容放到 /opt/upup（含 client / server / shared / wiki / deploy 等）
# 2. 准备运行环境（第三个参数是源仓根目录，用于复制 docs/wiki/projects 与 scripts/wiki）
sudo bash /opt/upup/deploy/setup.sh /opt/upup /var/lib/upup /path/to/projects

#    setup.sh 会：创建系统用户 upup（若不存在）、chown /opt/upup、/var/lib/upup 与 $PROJECTS_DIR、
#    建 wiki/.venv 并装依赖、把语料/脚本放到 /opt/upup/wiki-projects、
#    生成 /etc/upup.env（umask 077 + chmod 600，重跑复用已有 UPUP_SESSION_SECRET）。
#    注意：wiki 的 PROJECTS_ROOT 写进 env，避免 /opt/upup 下反推到根目录导致语料/脚本失效。
#    语料目录默认是 /opt/upup/wiki-projects，可用环境变量 UPUP_PROJECTS_ROOT_DIR 覆盖。

# 3. 安装 systemd 服务（确认 command -v node 与 ExecStart=/usr/bin/node 一致）
sudo cp /opt/upup/deploy/upup.service /etc/systemd/system/upup.service
sudo systemctl daemon-reload
sudo systemctl enable --now upup

# 4. 校验 /api/health：dataWritable=true，wiki.ok=true（首次加载索引可能要等一会儿）
curl http://127.0.0.1:5173/api/health
# 再校验检索页：curl http://127.0.0.1:5173/wiki/api/health

# 5. 首次部署需按 wiki README 建索引，否则 wiki 检索无数据：
#    进入 wiki 目录运行 tools/ingest.py（见 apps/upup/wiki/README.md）。
#    wiki_refs 门禁所需的源码浅克隆按需放到 $UPUP_PROJECTS_ROOT/.cache/repos/（如 postgres）。
```

`/etc/upup.env` 由 setup.sh 生成，包含：

```
HOST=127.0.0.1
PORT=5173
UPUP_DATA_DIR=/var/lib/upup
UPUP_WIKI_PYTHON=/opt/upup/wiki/.venv/bin/python
UPUP_PROJECTS_ROOT=/opt/upup/wiki-projects
UPUP_WIKI_CORPUS=/opt/upup/wiki-projects/docs/wiki/projects
UPUP_SESSION_SECRET=<openssl rand -hex 32>
```

`UPUP_SESSION_SECRET` 是 P3 鉴权必需项（缺失会导致 auth 启动失败），重跑 setup.sh 会复用旧值。

Nginx 示例的 `client_max_body_size` 为 8m，覆盖 `/api/uploads` 的 5MB 二进制（约 7MB base64）；
`/api/data/*` 自身仍限 2m，二者口径不同是有意的。

## 本机（Windows）说明

本机 wiki 依赖装在 `py -3.12`，默认 `python` 是缺依赖的 hermes venv。
本地启动显式指定解释器（否则 wiki 降级、/api/health 的 wiki.ok=false 属预期）：

```powershell
$env:UPUP_WIKI_PYTHON = "py -3.12"
node apps/upup/server/main.js
```

## 验收（P2，受控网络）

**Linux / 同网段另一设备：**

```bash
HOST=0.0.0.0 PORT=5197 UPUP_DATA_DIR=$(mktemp -d) node apps/upup/server/main.js
# 另一设备访问 http://<主机IP>:5197/ 与 /study/；本机 curl /api/health 确认 dataWritable=true
```

**本机 Windows：**

```powershell
$env:UPUP_WIKI_PYTHON = "py -3.12"
$env:HOST = "0.0.0.0"; $env:PORT = "5197"
node apps/upup/server/main.js
# 浏览器访问 http://127.0.0.1:5197/ 与 /study/
```
