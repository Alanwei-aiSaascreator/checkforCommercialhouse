# 设备三部署说明（address-check）

本目录是设备三专用配置包。目标机器路径下文统一写作 `D:\checkforCommercialhouse`，请按实际替换。
程序版本：分支 `checkforCommercialHouse`，最新提交 `ec8c05d`（含街景提速、OC 红框截图、反爬保护）。

## 1. 环境准备

1. 安装 **Google Chrome 稳定版**（程序用系统 Chrome，不需要执行 `playwright install`）。
2. 安装 Python 3.13（或 3.11+，需能建 venv）。
3. 拉取代码：

```powershell
git clone -b checkforCommercialHouse https://github.com/Alanwei-aiSaascreator/checkforCommercialhouse.git D:\checkforCommercialhouse
cd D:\checkforCommercialhouse
git pull
```

4. 建虚拟环境并安装依赖：

```powershell
python -m venv --system-site-packages .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

5. 安装代理客户端，并确保 HTTP 代理端口可用。端口按设备三实际值填写，必须同步改 `config.json` 和 `setup_env.ps1` 里的 `PROXY_URL`。

## 2. 外部 API 配置（两个文件，二选一或都配）

程序读取优先级：**环境变量 > data/config.json > 内置默认值**。建议两个都配，保证一致。

### 2.1 `data\config.json`

把本包 `config.json` 复制到项目 `data` 目录：

```powershell
copy deploy_device3\config.json data\config.json
```

仓库里只保留 `config.template.json` 占位模板；**真实 `config.json` 已从 GitHub 排除**，
需要从本机 `deploy_device3\config.json`（已填好 Smarty / DeepSeek 密钥）通过安全渠道复制到设备三。
只在本地副本中填写密钥和服务地址。中转地址应与密钥匹配，代理端口按设备配置。

```json
{
  "smarty_auth_id": "见本地真实 config.json",
  "smarty_auth_token": "见本地真实 config.json",
  "smarty_demo_key": "",
  "deepseek_api_key": "见本地真实 config.json",
  "deepseek_base_url": "REPLACE_WITH_DEEPSEEK_BASE_URL",
  "deepseek_model": "deepseek-v4.1-flash",
  "proxy_url": "http://127.0.0.1:REPLACE_WITH_PROXY_PORT",
  "hunter_api_key": "",
  "apollo_api_key": ""
}
```

### 2.2 环境变量（可选但推荐）

```powershell
powershell -ExecutionPolicy Bypass -File .\deploy_device3\setup_env.ps1
```

`setup_env.ps1` 同样不入库；仓库只有 `setup_env.template.ps1`，先将模板复制为
`setup_env.ps1`，只在副本中填写真实值后运行。脚本写入用户级环境变量，包含：

| 变量 | 值 | 说明 |
|---|---|---|
| `SMARTY_AUTH_ID` / `SMARTY_AUTH_TOKEN` | 见本地真实 config.json | Smarty US Street Address API |
| `SMARTY_DAILY_LIMIT` | `1000000` | 程序内部计数上限；**真实额度以 Smarty 账户为准**，记得关自动续购 |
| `SMARTY_DEMO_KEY` | 选填 | 从环境变量或本地 `smarty_demo_key` 读取，未配置时跳过演示通道 |
| `SMARTY_DEMO_MINE` | `1` | 开启 demo 通道；设 `0` 关闭 |
| `DEEPSEEK_API_KEY` | 见本地真实 config.json | 中转密钥 |
| `DEEPSEEK_BASE_URL` | 见本地配置 | 与密钥配套的 API 基础地址 |
| `DEEPSEEK_VISION_MODEL` | `deepseek-v4.1-flash` | 视觉模型 |
| `PROXY_URL` | `http://127.0.0.1:REPLACE_WITH_PROXY_PORT` | 端口按设备三改 |
| `OPENCORPORATES_LIMIT` | `5` | 同址公司数 ≤5 通过 |
| `OC_MIN_GAP` / `OC_READ_TIMEOUT` | `3` / `60` | 全局串行节流 |
| `OC_BREAKER_FAILS` / `OC_BREAKER_COOLDOWN` | `8` / `900` | 连续失败熔断 |
| `HUNTER_API_KEY` / `APOLLO_API_KEY` | 空 | 邮箱反查未启用 |
| `EMAIL_ENRICH_ENABLED` / `EMAIL_ENRICH_MIN_CONF` | `1` / `50` | |

### 2.3 一键修复（推荐，替代 2.1/2.2 手工操作）

把真实 `config.json` 放到设备三任意路径后，在项目根目录运行：

```powershell
powershell -ExecutionPolicy Bypass -File .\deploy_device3\fix_device3.ps1
```

脚本会要求输入真实 config.json 路径和本机代理端口，随后自动写 `data/config.json`、
设置全部环境变量并重启服务。此脚本不含任何密钥，可入库。

### 2.4 城市清单缓存（超级轮次全量城市）

前端默认只显示代码内置的城市短清单（加州 8 个）。全量清单在 `data\state_cities_ca.json`，
属于运行数据、不随普通部署自动生成；设备三首次访问 CommercialCafe sitemap 被拦时，
城市勾选框会一直只有 8 个。仓库里已放一份全量加州城市清单（275 个，无密钥），部署后执行：

```powershell
copy deploy_device3\state_cities_ca.json data\state_cities_ca.json
powershell -ExecutionPolicy Bypass -File .\_restart_server.ps1
```

刷新网页重新勾选「超级轮次」即可显示 275 个城市。其他州需在设备二生成对应
`state_cities_XX.json` 后同样复制。

### 2.5 不需要 key 的外部依赖

- **Google Maps**：浏览器直接访问，无 API key；依赖代理和系统 Chrome。出口 IP 被 Google 标成 `unusual traffic` 会触发 reCAPTCHA，换节点或等待冷却。
- **OpenCorporates**：免 key；靠浏览器验证页 + 全局串行 + 熔断。
- **Census Geocoder**：免 key；`https://geocoding.geo.census.gov/...`。

## 3. 浏览器登录态（Crexi 必需）

主配置 `data\chrome_profile` 带 Crexi 登录态。两种方式二选一：

**A. 从设备二整目录复制（最快）**——先停掉设备二服务，再执行：

```powershell
robocopy "C:\Users\Administrator\checkforCommercialhouse\data\chrome_profile" "D:\checkforCommercialhouse\data\chrome_profile" /E /COPY:DAT /R:1 /W:1
robocopy "C:\Users\Administrator\checkforCommercialhouse\data\chrome_profile_feeds" "D:\checkforCommercialhouse\data\chrome_profile_feeds" /E /COPY:DAT /R:1 /W:1
```

不需要复制 `chrome_profile_w*`、`chrome_profile_*_aux`，程序会自动创建。

**B. 设备三手动登录**——复制本包 `_crexi_login.py` 到项目根目录后执行：

```powershell
.venv\Scripts\python.exe _crexi_login.py
```

会开一个可见 Chrome 停在 Crexi 登录页，人工完成登录/手机验证后关闭窗口，登录态即保存在 `data\chrome_profile`。

## 4. 数据库（按需）

- 全新部署：不复制 `app.db`，程序会自动建表。
- 需要继承历史记录/去重缓存/失败档案：停掉源设备服务后复制 `data\app.db` 到设备三同名路径。

`data\loopnet_state.json` 是 LoopNet 当日请求计数，建议从设备二一起复制（防止重启后重复撞 Akamai 配额）；不复制则会自动新建。

## 5. 外部 API 自检

把本包 `verify_external_apis.py` 复制到项目根目录：

```powershell
copy deploy_device3\verify_external_apis.py .
.venv\Scripts\python.exe verify_external_apis.py
.venv\Scripts\python.exe verify_external_apis.py --smarty
```

`--smarty` 会真实调用一次 Smarty（消耗 1 次额度）。脚本只打印状态和出口 IP，不打印密钥。全部 `[OK]` 即外部装配完成。

## 6. 启动

把本包 `_restart_server.ps1` 覆盖到项目根目录（或直接用仓库自带最新版），然后：

```powershell
powershell -ExecutionPolicy Bypass -File D:\checkforCommercialhouse\_restart_server.ps1
```

期望输出：

```
new PID=... alive=True
port8000: ... LISTENING
GET / -> 200
```

也可以双击 `start.bat`。打开 `http://127.0.0.1:8000/` 验证页面正常。

## 7. 常见故障

- **Smarty 402**：账户额度用完或 key 无权；检查 Smarty 后台 Usage / auto-renew，不要只改程序里的 `SMARTY_DAILY_LIMIT`。
- **DeepSeek 400 / 空 content**：确认 base_url、model、key 三项与 config.json 一致；中转偶发空回复程序会自动重试。
- **Google reCAPTCHA**：换代理出口 IP；当前代码会快速跳过，不会卡住。
- **OpenCorporates 一直验证页**：确认代理可用；连续失败 8 次会熔断 900 秒，到期自动恢复。
- **Crexi 404 / Access Denied**：登录态失效，重跑 `_crexi_login.py`。
- **PowerShell 启动报 `Item has already been added: http_proxy`**：`_restart_server.ps1` 已处理大小写重复代理变量，使用仓库最新版。
