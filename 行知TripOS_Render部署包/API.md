# 行知 TripOS · 酒店接入 API

这是网站智能体实际使用的本地 HTTP API。它由 [server.py](server.py) 提供，把 RollingGo 酒店查询、票务查询和配置封装成独立的 JSON 接口，方便脱离网页单独调用。

- Base URL：`http://127.0.0.1:8090`（手机版同一服务，入口 `/m`）
- 本机默认可用 `127.0.0.1`；手机访问用 `--host 0.0.0.0`，公网部署用 HTTPS 域名。
- 酒店当前使用 **RollingGo CLI（本机已登录）**，返回真实 RollingGo 酒店结果。
- 票务配置阿里云 AppCode 后返回真实接口结果；未配置或阿里云失败时会回退腾讯地图 POI（只有景区信息，没有票价）。
- 响应统一 UTF-8 JSON；错误会返回 `ok:false` 和 `error`。

## 1. 查看数据源状态

```http
GET /api/status
```

示例：

```bash
curl http://127.0.0.1:8090/api/status
```

关键返回：

```json
{
  "ok": true,
  "hotel": {
    "provider": "rgh",
    "label": "RollingGo CLI（本机登录）",
    "configured": true,
    "keySaved": false,
    "rghPath": "C:\\Users\\19881\\.dsh\\skills\\rollinggo-hotel-booking\\bin\\rgh.exe",
    "mock": false
  },
  "ticket": {
    "provider": "mock",
    "label": "Mock 联调数据",
    "configured": true,
    "mock": true
  },
  "cacheHours": 24
}
```

## 2. 查询真实酒店

```http
GET /api/hotels?city=上海&keyword=外滩&checkin=2026-12-05&nights=1&refresh=1
```

参数：

| 参数 | 必填 | 说明 |
|---|---|---|
| `city` | 否 | 城市/县/区/镇，默认 `上海`；例如 `安吉县`、`莫干山镇` |
| `keyword` | 否 | 具体地点/景点/地铁站/机场；为空表示按城市查 |
| `checkin` | 否 | 入住日期 `YYYY-MM-DD`，默认明天 |
| `nights` | 否 | 晚数，1–14，默认 1 |
| `refresh` | 否 | `1` 绕过 24 小时缓存，强制重新查询 |

PowerShell：

```powershell
Invoke-RestMethod "http://127.0.0.1:8090/api/hotels?city=上海&keyword=外滩&checkin=2026-12-05&nights=1&refresh=1"
```

返回（节选真实结果）：

```json
{
  "ok": true,
  "kind": "hotel",
  "provider": "rgh",
  "label": "RollingGo CLI（本机登录）",
  "configured": true,
  "cached": false,
  "updatedAt": "2026-11-30T09:16:00+08:00",
  "query": {
    "city": "上海",
    "keyword": "外滩",
    "checkin": "2026-12-05",
    "nights": 1
  },
  "items": [
    {
      "name": "上海裕景大饭店",
      "star": "4 星",
      "type": "房型以详情页为准",
      "price": 1074,
      "currency": "CNY",
      "address": "浦东大道535号",
      "distance": "距外滩 2.9 km",
      "rating": null,
      "tags": ["当地连锁", "单体酒店", "商务中心", "宴会厅"],
      "image": "https://image-cdn.rollinggo.cn/...",
      "bookingUrl": "https://rollinggo.cn/pages/hotel/detail/index?id=...",
      "source": "RollingGo CLI（本机登录）",
      "mock": false
    }
  ],
  "mock": false
}
```

说明：

- `price` 是 RollingGo 返回的参考展示价；最终下单价以 RollingGo 价格确认为准。
- `bookingUrl` 是可直接打开的 RollingGo 预订详情页。
- 结果默认缓存 24 小时；需要实时重查加 `refresh=1`。

## 2.5 查询酒店房型与报价

```http
GET /api/hotel-detail?hotelId=29527&checkin=2026-12-05&nights=1&refresh=1
```

参数：`hotelId`（来自 `/api/hotels` 的 `hotelId`，优先）、`name`（无 ID 时按名称模糊匹配）、`checkin`、`nights`、`roomCount`、`adultCount`、`refresh`。

返回真实房型列表：房型名、床型、早餐、取消政策、房间面积/楼层、参考价与预订链接。只读查询，不锁价、不下单。价格 15 分钟缓存，`refresh=1` 强制重查。

```json
{
  "ok": true,
  "kind": "hotel-detail",
  "items": [
    {
      "roomName": "豪华双床房",
      "price": 702,
      "bedType": "2 张单人床",
      "meal": "不含早餐",
      "cancelPolicy": "不可免费取消",
      "features": ["WiFi", "有窗", "35-40㎡", "25-37层"]
    }
  ]
}
```

> 上游 CLI 日志中可能带有 `{ ... }`，服务端已做容错解析，不会因此返回错误。

## 3. 查询景区票务

```http
GET /api/tickets?city=上海&keyword=迪士尼&date=2026-12-05
```

参数：`city`、`keyword`、`date`（`YYYY-MM-DD`）。

阿里云「全国景点查询」的接口是 **POST** `/area/scenic-spots`（表单参数 `keyword`、`page` 等），不是 GET。`server.py` 已按 POST 表单调用，并从返回的 `data.list[].priceList[].entityList[]` 解析票价；不要再改回 GET，否则网关会返回 404。

```json
{
  "ok": true,
  "provider": "aliyun",
  "label": "阿里云景区票务 API",
  "items": [
    {
      "attraction": "东方明珠",
      "name": "东方明珠成人观光B票",
      "type": "成人票",
      "price": 150,
      "originalPrice": 160,
      "source": "阿里云景区票务 API"
    }
  ]
}
```

如果阿里云未配置、额度用尽或接口报错，服务会回退到腾讯地图 POI：只返回景区名称/地址/坐标，`price` 为 `null`，并在响应里带 `fallback: "tmap"` 和 `fallbackReason`。另外，该云市场产品的部分票价记录较旧（历史日期），页面已标注「以景区官方当日公示为准」，不要把它当成实时库存价。

**购票链接**：`bookingUrl` 优先返回已知景区的官方购票/官网，未收录时返回飞猪景点搜索；前端票务卡不展示门票价格，只给出官方 / 携程 / 飞猪 / 美团 / 同程 / 去哪儿入口。携程/美团旧关键词搜索链接实测 404 或跳转异常，已不再作为关键词搜索链接使用。

**兜底策略**：真实票务源未配置或查询失败时，自动改用腾讯地图 POI 查询景区基础信息（地址、类别、坐标），此时 `price` 为 `null`，响应含 `fallback: "tmap"` 与 `fallbackReason`。腾讯地图不提供门票价格，页面会明确标注「票价以官方为准」，不会伪造价格。使用兜底需在 `~/.tencentmap/tempkey.json` 中配置腾讯位置服务 Key。

## 4. 模型请求代理（绕开浏览器 CORS）

```http
POST /api/chat
Content-Type: application/json
```

前端把 OpenAI 兼容请求交给本机 `server.py`，由后端转发到模型服务商并流式返回。这样即使服务商不允许浏览器跨域（CORS），也能正常对话。

请求体：

```json
{
  "base": "https://api.deepseek.com/v1",
  "key": "sk-...",
  "model": "deepseek-chat",
  "messages": [{"role": "user", "content": "帮我规划安吉县 3 天 2 晚"}],
  "stream": true,
  "temperature": 0.7,
  "tools": []
}
```

说明：

- `base` 和 `key` 只用于本次转发，`server.py` 不落盘保存。
- 支持流式 SSE；响应原样透传。
- 只允许本机页面调用；公网部署需加鉴权。
- 当前前端优先走此代理，代理不可用时自动回退浏览器直连。

## 5. 查看 / 保存数据源配置

```http
GET /api/config
```

返回当前数据源配置（不返回已保存的 Key 明文，只返回 `keySaved` / `keyConfigured` 状态）。

保存配置：

```http
POST /api/config
Content-Type: application/json
```

示例（酒店用本机 RollingGo CLI）：

```json
{
  "hotel": {
    "provider": "rgh",
    "rghPath": ""
  },
  "ticket": {
    "provider": "mock"
  },
  "cacheHours": 24
}
```

说明：

- `provider=rgh`：使用本机已登录的 RollingGo CLI，不需要 API Key。
- `provider=rollinggo`：使用 RollingGo 酒店 MCP，需要 `apiKey`（`mcp_` 开头）。
- `provider=custom`：使用 `customUrl` 和自定义 `headers`。
- 留空 `apiKey` / `appCode` 表示保留已保存的值。
- 配置写入本机 [data_config.json](data_config.json)，不会通过 HTTP 直接暴露该文件。

## 6. 测试数据源

```http
POST /api/test
Content-Type: application/json

{"kind":"all"}
```

`kind` 可为 `hotel`、`ticket` 或 `all`。返回每个数据源的 `ok`、`items` 数量、`error` 等。

## 7. 清空查询缓存

```http
GET /api/refresh
```

返回已清理的缓存文件数。下一次查询会重新请求数据源。

## 8. RollingGo 上游接入信息

本项目通过本机 CLI 连接 RollingGo，使用的是 **OAuth 登录凭证**，不是可公开分发的 API Key：

- 酒店 MCP：`https://mcp.rollinggo.cn/mcp`
- OAuth 中转：`https://api.rollinggo.store`
- 授权页：`https://api.rollinggo.cn/oauth2/authorize`
- CLI：`rgh`（本机路径见 `/api/status` 的 `rghPath`）
- 登录：`rgh login`
- 状态：`rgh status`
- 登出：`rgh logout`

⚠️ 登录 token 保存在本机 `C:\Users\19881\.hotel-cli`，属于个人凭证，**不要发到聊天、截图或公开仓库**。

## 7.5 智能体工具元数据

```http
GET /api/tools
```

返回 OpenAI 兼容的 tools 定义（`search_hotels` / `get_hotel_detail` / `search_tickets`）。前端智能体据此发起 Function Calling，并把工具结果回填给模型；模型不支持工具调用时自动降级为意图识别直查。

## 9. 安全与使用边界

- 该 API 仅监听 `127.0.0.1`，适合本机使用；公网部署需要额外鉴权、限流和 HTTPS。
- `/api/config` 仅允许本机页面调用；不要把它直接暴露到公网。
- 酒店搜索是只读查询；预订/取消需要用户明确确认，不能自动下单。
- RollingGo 价格与库存会随日期、房型、取消政策变化；响应中的 `price` 只是参考展示价。
- 票务 Mock 数据仅用于联调，不是真实票价。

## 10. 手机版账号与云端画像

```http
GET  /api/mobile-info
POST /api/auth/register   {"username":"...","password":"..."}
POST /api/auth/login      {"username":"...","password":"..."}
GET  /api/auth/me         Authorization: Bearer <token>
POST /api/auth/logout     Authorization: Bearer <token>
GET  /api/profile         Authorization: Bearer <token>
POST /api/profile         Authorization: Bearer <token>
     {"profile":{"facts":[],"prefs":[],"contexts":[],"firstTripAt":0,"updatedAt":0}}
```

- 账号密码使用 PBKDF2-SHA256 加盐哈希；登录返回 30 天 Bearer token。
- profile 存在服务端 SQLite（`TRIPOS_DB`，默认 `data/tripos.db`）；部署到有持久磁盘的云主机后即为云端画像。
- `/api/mobile-info` 返回 `url` 和 `lanUrl`，供手机版链接/二维码使用；公网部署设置 `TRIPOS_PUBLIC_BASE_URL=https://你的域名`。
- 手机版不接收 Base URL / API Key；`/api/chat` 使用服务端 `TRIPOS_MODEL_BASE`、`TRIPOS_MODEL_KEY`、`TRIPOS_MODEL_NAME`。
