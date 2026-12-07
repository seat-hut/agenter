# 部署到 Render 免费 Web 服务

本项目需要 Python 后端 `server.py`，不能直接放 GitHub Pages / Netlify 静态托管。Render 免费 Web 服务可以跑 `server.py`，并给一个 `https://*.onrender.com` 地址。

## 先准备两个 Key

云端没有本机 `rgh` CLI 和 OAuth token，酒店改用 **RollingGo 酒店 MCP Key**（`mcp_` 开头）：

- 申请：<https://travelportal-partner-center.dida.com/register?lang=zh>

票务使用阿里云景区票务 API：

- 产品：<https://market.aliyun.com/detail/cmapi00064421>
- 需要 `AppCode`，网关地址默认：
  `https://jmqgjdcx.market.alicloudapi.com/area/scenic-spots`

> 不要把 Key 写进代码或提交到 GitHub。Render 里用 Environment Variables。

## 第 1 步：上传到 GitHub

在 GitHub 新建一个空仓库，把本目录除以下文件外的内容上传：

- **不要上传 `data_config.json`**（含本地 Key）
- `rgh` 二进制不在本目录，本来就不需要上传
- `.cache/` 不要上传

使用 Git 命令行：

```bash
cd 行知TripOS_网站
git init
git add .
git status        # 确认 data_config.json 不在列表里
git commit -m "TripOS Render deploy"
git branch -M main
git remote add origin https://github.com/<你的用户名>/<仓库名>.git
git push -u origin main
```

如果 `git status` 里出现 `data_config.json`，先执行：

```bash
git rm --cached data_config.json
```

## 第 2 步：在 Render 创建 Blueprint

1. 登录 <https://render.com/>
2. **New +** → **Blueprint**
3. 选择刚才的 GitHub 仓库
4. Render 会读取根目录的 `render.yaml`
5. 在环境变量页面填写：

| 变量 | 必填 | 说明 |
|---|---|---|
| `ROLLINGGO_API_KEY` | 是 | RollingGo MCP Key，`mcp_...` |
| `ALIYUN_APPCODE` | 是（票务真实数据） | 阿里云 AppCode |
| `TRIPOS_ADMIN_TOKEN` | 否 | 公开模式下的管理令牌；不填则任何人都不能改数据源配置 |
| `TRIPOS_ALLOWED_MODEL_HOSTS` | 已有默认值 | 允许的模型 Base URL 主机白名单 |
| `TRIPOS_ALLOWED_ORIGINS` | 否 | 自定义域名跨域白名单，逗号分隔 |
| `TRIPOS_MODEL_BASE` | 手机版必填 | OpenAI 兼容 Base URL，例如 `https://api.deepseek.com/v1` |
| `TRIPOS_MODEL_KEY` | 手机版必填 | 服务端模型 Key；不要放到前端 |
| `TRIPOS_MODEL_NAME` | 已有默认值 | 模型名，默认 `deepseek-chat` |
| `TRIPOS_PUBLIC_BASE_URL` | 公网二维码必填 | 例如 `https://tripos.example.com`；二维码会自动使用它 |

6. 点击 **Apply / Create Web Service** 部署。
7. 构建完成后打开 `https://<服务名>.onrender.com/`。

## 第 3 步：验证

```bash
curl https://<服务名>.onrender.com/api/status
```

应该看到：

```json
{
  "ok": true,
  "publicMode": true,
  "editable": false,
  "hotel": {"provider": "rollinggo", "configured": true},
  "ticket": {"provider": "aliyun", "configured": true}
}
```

再验证酒店：

```bash
curl "https://<服务名>.onrender.com/api/hotels?city=成都&checkin=2026-12-05&nights=2"
```

## 免费实例的限制

- 免费 Web Service 在闲置后会休眠，下一次访问需要 **30–60 秒冷启动**。
- 磁盘是临时的，`.cache/` 和后台保存的 `data_config.json` 重启后可能消失；云端配置请用环境变量。
- 不能依赖本机 `rgh` CLI / OAuth token；Render 上只用 MCP Key 或自定义 HTTP 接口。
- 免费实例有内存/CPU 限制；并发大时可能排队。
- 免费地址是 `onrender.com` 子域名；绑定自定义域名请按 Render 控制台提示操作。

## 公开模式的安全设计

`render.yaml` 已设置 `TRIPOS_PUBLIC_MODE=1`：

- 访客不能通过 `/api/config` 修改数据源（会返回 403）。
- `/api/chat` 只允许 `TRIPOS_ALLOWED_MODEL_HOSTS` 中的模型域名，避免被当成任意代理。
- 酒店/票务 Key 只存在服务端环境变量，不出现在前端。
- 每个访客仍需在浏览器「模型配置」里填自己的模型 Key；模型 Key 不经过本项目服务器保存。
- 如果要改云端数据源：在 Render 控制台更新环境变量，或带 `X-TripOS-Admin: <TRIPOS_ADMIN_TOKEN>` 调 `/api/config`。

## 常见问题

**部署后页面显示「后端未连接」**
- 确认访问的是 Render 的 `https://...onrender.com/`，不是 `file://`。
- 打开 `/api/status` 看是否 200。
- 免费实例冷启动时先等 30–60 秒。

**酒店 configured=false**
- `ROLLINGGO_API_KEY` 没填或不是 `mcp_` 开头。
- 本机 `rgh login` 的 OAuth token 不能拿到 Render 用，必须用 MCP Key。

**票务 configured=false**
- `ALIYUN_APPCODE` 没填，或 `ALIYUN_BASE_URL` 不正确。
- 阿里云接口是 **POST** `/area/scenic-spots` 表单调用，后端已适配；不要改成 GET。

**模型请求 403**
- 模型 Base URL 的主机不在 `TRIPOS_ALLOWED_MODEL_HOSTS`。
- 在 Render 环境变量里追加主机名，例如 `api.example.com`。

## 本地和云端切换

- 本地：`python server.py --port 8090`，数据源面板可编辑。
- 云端：`TRIPOS_PUBLIC_MODE=1`，数据源面板只读，配置来自环境变量。

## 手机版 / 公网二维码

部署完成后：

- 电脑版：`https://<服务名>.onrender.com/`
- 手机版：`https://<服务名>.onrender.com/m`
- 页面顶部「📱 手机版/二维码」会调用 `/api/mobile-info`，优先使用 `TRIPOS_PUBLIC_BASE_URL` 生成二维码。
- 手机版首次使用点「注册新账号」，账号密码创建后自动登录；再次打开用同一账号登录。
- 手机版隐藏模型配置、API Key、数据源配置、系统提示词等字段；模型由 `TRIPOS_MODEL_*` 环境变量提供。

**云端画像与数据库**：服务端把画像写入 SQLite（默认 `data/tripos.db`，可用 `TRIPOS_DB` 改路径）。Render 免费实例的本地磁盘是临时盘，重新部署会清空数据；正式上线请：
- 给 Web Service 挂载持久磁盘并把 `TRIPOS_DATA_DIR` 指到磁盘目录，或
- 把 `TRIPOS_DB` 指到持久卷/外部数据库。

**保证所有用户可访问**：必须使用公网 HTTPS 域名（Render 默认提供 `onrender.com`），二维码/链接指向该域名；本机 `127.0.0.1` 或 `10.x.x.x` 只适合本机/同一 Wi-Fi 调试，不能保证外部用户访问。

## 永久磁盘（当前 render.yaml 已配置）

`render.yaml` 已配置：

```yaml
plan: starter
disk:
  name: tripos-data
  mountPath: /var/data
  sizeGB: 1
envVars:
  - key: TRIPOS_DATA_DIR
    value: /var/data
  - key: TRIPOS_DB
    value: /var/data/tripos.db
```

- 账号、会话和云端画像会写入 `/var/data/tripos.db`，重新部署/重启后保留。
- Render 的 persistent disk 需要付费实例；免费实例不支持 `disk`，如坚持免费请改用外部 Postgres/Supabase 并把数据层替换掉。
- 部署后在 Render 环境变量设置 `TRIPOS_PUBLIC_BASE_URL=https://<服务名>.onrender.com`，二维码会自动指向公网 `/m`。
- 手机版入口：`https://<服务名>.onrender.com/m`。
