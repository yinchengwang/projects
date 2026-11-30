# upup 部署模板（P2）

本目录提供一套可在 Linux 上落地的部署模板：systemd unit、Nginx 示例与一键准备脚本。
**P2 阶段只做本地 / 内网 / VPN 的模拟部署验证，不真正暴露公网。**

## ⚠️ 安全窗口（务必先读）

- 当前版本**没有任何鉴权**：任何能访问端口的人都能读写全部模块数据（待办、笔记、游戏成绩、学习进度、Wiki 检索）。
- **公网开放的前置条件（缺一不可）**：
  1. P3 的账号与服务端权威数据 / 鉴权完成；
  2. HTTPS（TLS）已配置，Nginx 示例中的 80 端口仅用于本地转发演示。
- `HOST=0.0.0.0` 只能在受控网络（本机回环、内网或 VPN）里验证，不要在有公网入口的机器上长期这样跑。

## 文件

| 文件 | 作用 |
|---|---|
| `upup.service` | systemd unit，`EnvironmentFile=/etc/upup.env`，`User=upup`，工作目录 `/opt/upup` |
| `nginx.conf.example` | 反代示例（80 → 127.0.0.1:5173）；仅示例，不带 TLS/鉴权 |
| `setup.sh` | 在干净 Linux 上建 venv、装 wiki 依赖、生成 `/etc/upup.env` |

## 部署步骤（Linux，受控网络内）

```bash
# 1. 把 apps/upup 内容放到 /opt/upup（含 client / server / shared / wiki 等）
# 2. 准备运行环境（需要 python3、openssl；写 /etc/upup.env 需要 root）
sudo bash /opt/upup/deploy/setup.sh /opt/upup /var/lib/upup

# 3. 安装 systemd 服务
sudo cp /opt/upup/deploy/upup.service /etc/systemd/system/upup.service
sudo systemctl daemon-reload
sudo systemctl enable --now upup

# 4. 查看状态（/api/health 含 version / dataDir / dataWritable / wiki / study）
curl http://127.0.0.1:5173/api/health
```

`/etc/upup.env` 由 setup.sh 生成，包含：

```
HOST=127.0.0.1
PORT=5173
UPUP_DATA_DIR=/var/lib/upup
UPUP_WIKI_PYTHON=/opt/upup/wiki/.venv/bin/python
UPUP_SESSION_SECRET=<openssl rand -hex 32>
```

`UPUP_SESSION_SECRET` 是 P3 鉴权预留项（当前版本不参与运行），提前生成避免后续重启失效。

## 本机（Windows）说明

本机 wiki 依赖装在 `py -3.12`，默认 `python` 是缺依赖的 hermes venv。
本地启动显式指定解释器：

```powershell
$env:UPUP_WIKI_PYTHON = "py -3.12"
node apps/upup/server/main.js
```

Linux 部署时 `setup.sh` 会把 `UPUP_WIKI_PYTHON` 指向 `wiki/.venv/bin/python`，不再依赖系统 Python。

## 验收（P2，受控网络）

```bash
HOST=0.0.0.0 PORT=5197 UPUP_DATA_DIR=$(mktemp -d) node apps/upup/server/main.js
# 从同网段另一设备访问 / 与 /study/；本机访问 /api/health 确认 dataWritable=true
```
