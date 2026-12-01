# NodeSeek DM Archive (`nodeseek-dm-archive`)

轻量、零第三方依赖的 **NodeSeek 私信全量自动归档与历史检索系统**（纯 Python 3 标准库 + SQLite + Tampermonkey 油猴脚本），专门解决 NodeSeek 私信列表仅展示最近有限条会话、旧联系人与交易记录被挤出列表后难以找回的痛点。

---

## 为什么采用「油猴脚本 + 自建轻量后端」？

NodeSeek 全站启用了 Cloudflare `cf-mitigated: challenge` 防护，纯服务端带 Cookie 定时抓包会频繁因 `cf_clearance` 过期或 IP 变化触发 `403`。

本方案在已登录的真实浏览器中通过油猴脚本只读拉取私信接口，并将完整逐条消息增量同步到你自己的局域网 / 服务器 SQLite 归档库：
- **零 Cloudflare 拦截**：直接复用你日常浏览 NodeSeek 时的登录态，无需手动导 Cookie。
- **逐条永久存档**：不仅缓存联系人列表，而是按 `message_id` 增量保存与每个联系人的每一条消息正文，旧会话被挤出列表后依然完整可查。
- **按需差量拉取**：每次同步由后端比对本地已有最大 `message_id`，仅对确实有新消息或缺失历史的会话发请求；多会话拉取自动间隔 `1.5s`，遇到 `403/429` 立即停止并进入 `15` 分钟全局冷却。
- **绝不发送测试消息**：100% 只读访问 NodeSeek，不向系统账号或任何用户发送探测消息。

---

## 核心特性

1. **自动增量同步与失败自愈**
   - 访问 `/notification` 私信页或点开具体对话时自动同步；日常浏览 NodeSeek 其他页面按冷却周期（默认 10 分钟）静默检查一次。
   - 发送私信后自动将新消息同步入库；单次超长对话自动按 400 条分片上传；历史失败的会话会被自动重新排队自愈。
2. **NodeSeek 站内嵌入「完整私信归档」面板**
   - 在 `/notification` 页面内以封闭 Shadow DOM (`mode: "closed"`) 注入独立历史检索弹窗，页面脚本无法读取其中的归档私信或凭据。
   - 支持按用户名、自定义备注、UID、历史聊天正文关键词全文搜索，一键筛选「已挤出前 10」的旧会话，并可一键跳转回原私信对话。
3. **手动输入 UID 一键回补旧对话**
   - 对于安装脚本前已被挤出私信列表的旧联系人，只要记得对方 UID（或有对方主页 `/space/<uid>`、私信链接 `to=<uid>`），支持批量粘贴一键按 `1.5s` 间隔拉取归档。
4. **独立 Web 查看器与数据导出**
   - 内置单文件暗色 Web 检索界面，支持多账号切换、联系人备注管理、一键导出全部或单人对话为 **Markdown / JSON**。
   - 登录后点击 **「一键安装油猴脚本」**，服务端通过 60 秒短效票据（最多允许 3 次读取以兼容浏览器与油猴双请求）动态预填 `ARCHIVE_PUBLIC_URL`、`@connect` 主机名与 `ARCHIVE_TOKEN`，Tampermonkey 直接弹出安装确认，代码模板本身零明文密钥。
5. **安全设计**
   - 零第三方依赖（纯 Python 3.10+ 标准库 + SQLite WAL）。
   - Web 端使用 Origin 隔离的 `sessionStorage` + HMAC-SHA256 Bearer 会话令牌（不签发跨端口 Cookie），带登录失败频控、导出响应头白名单校验、服务日志自动剔除 `?q=` 查询串。
   - 后端严格校验消息参与方 `(owner_uid, peer_uid)`，禁止多账号切换错归档或 `message_id` 跨会话改绑。

---

## 快速部署

### 方式一：宿主机 Python 3 直接运行（推荐，零依赖）

```bash
git clone https://github.com/morggna/nodeseek-dm-archive.git
cd nodeseek-dm-archive

mkdir -p secrets data && chmod 700 secrets data
python3 -c '
import secrets
print(f"ARCHIVE_TOKEN={secrets.token_urlsafe(32)}")
print(f"SESSION_SECRET={secrets.token_urlsafe(32)}")
print("ARCHIVE_BIND_HOST=127.0.0.1")
print("ARCHIVE_BIND_PORT=18790")
print("ARCHIVE_PUBLIC_URL=http://127.0.0.1:8790")
print("ARCHIVE_DB_PATH=./data/nodeseek_dm.sqlite3")
' > secrets/service.env
chmod 600 secrets/service.env

# 按需将 ARCHIVE_PUBLIC_URL 改为你的局域网 IP（如 http://192.168.1.100:8790）或域名（如 https://nsdm.example.com）
set -a && source secrets/service.env && set +a
python3 server.py
```

生产环境常驻运行请参考 [deploy/nodeseek-dm-archive.service.example](deploy/nodeseek-dm-archive.service.example) 和 [deploy/Caddyfile.example](deploy/Caddyfile.example)。

> **公网 VPS 部署提示**：请配合独立域名或子域名启用 HTTPS 反代（例如 `https://nsdm.example.com`，见 `deploy/Caddyfile.example` 方式 B），并将 `ARCHIVE_PUBLIC_URL` 设为该完整域名；当前不支持挂载在 `/subpath` 子路径下。

### 方式二：Docker Compose

```bash
git clone https://github.com/morggna/nodeseek-dm-archive.git
cd nodeseek-dm-archive
cp .env.example .env
# 编辑 .env：填写随机 ARCHIVE_TOKEN / SESSION_SECRET，并将 ARCHIVE_PUBLIC_URL 改为实际访问地址
docker compose up -d --build
```

---

## 使用步骤

1. 浏览器打开你配置的 `ARCHIVE_PUBLIC_URL`（如 `http://192.168.1.100:8790/` 或 `https://nsdm.example.com`），输入 `ARCHIVE_TOKEN` 登录。
2. 点击右上角 **「一键安装油猴脚本」**，在 Tampermonkey 中确认安装（已自动填好服务地址、Token 和 `@connect`）。
3. 打开 `https://www.nodeseek.com/notification#/message?mode=list`，当前列表的私信与逐条正文会自动同步入库。
4. 点击页面中的 **「完整私信归档」** 即可全文检索历史对话；点击 **「按 UID 回补旧对话」** 可批量输入旧联系人的 UID 或个人主页链接补齐更早的记录。

---

## 运行测试

```bash
python3 -m unittest discover -s tests -v
node --check userscript/nodeseek-dm-archive.user.js
```

## 目录结构

```text
nodeseek-dm-archive/
├── db.py                                     # SQLite 存储、差量同步、参与方校验与导出引擎
├── server.py                                 # 纯标准库 HTTP API、鉴权与一次性油猴脚本下发
├── index.html                                # 单文件 Web 检索查看前端
├── userscript/
│   └── nodeseek-dm-archive.user.js           # Tampermonkey 脚本模板（无明文密钥）
├── tests/
│   └── test_archive.py                       # 单元与 HTTP 集成测试
├── deploy/
│   ├── nodeseek-dm-archive.service.example   # systemd 服务示例
│   └── Caddyfile.example                     # Caddy 局域网/公网反代示例
├── Dockerfile
├── docker-compose.yml
├── .env.example
└── LICENSE
```

## 许可协议

[MIT License](LICENSE)
