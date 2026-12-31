# Ocean ETA · 海运到港日期查询

输入金山文档在线共享表链接，自动拉取最新表格、过滤非海运单、提取标准 11 位箱号（及 SO/提单号）并去重，比对表内原到港日期与船司最新预计/实际到港日期（ETA/ATA），支持每日早上 08:00 自动查询缓存、勾选确认回写原表及一键导出核对 Excel。

## 核心特性

- **打开即看当日数据、零重复扣费**：服务端每天北京时间 `08:00` 自动对当前保留的金山文档链接执行一次查询并持久化结果快照；白天任意次数打开或刷新页面均直接秒开当日数据（0 额外 API 消耗），同时保留顶部输入框随时手动重查或切换新表（历史链接自动归入下拉框）。
- **7 项业务解析避坑内置**：
  1. 按表头名动态定位，兼容不同清关行分表结构；
  2. 自动识别并跳过 `=I10-TODAY()` 等倒计时公式列，锁定真实 `到港时间`；
  3. 统一转换 Excel 序列整数日期（如 `46394`）与文本日期；
  4. 按 `服务类型` 自动过滤铁路/快铁/铁卡/空运单；
  5. 严格从箱号/柜子/SO 列提取箱号或订舱号并校验 ISO 6346 末位校验码，绝不误匹配 `EORI`/`VAT` 列；
  6. 跨分表去重批量并发查船；
  7. 自动检测同柜在表内不同行填了不一致的原到港日期。
- **用户受控的在线表格回写（可选）**：配合金山文档「文档共享脚本」AirScript Webhook（脚本位于 `scripts/kdocs_airscript_writeback.js`），页面检测到日期变动时仅提示不静默改表，由用户在弹窗内勾选确认后再按「分表 + 箱号 + 在途日期校验」动态定位写入 `到港时间` 列。

## 本地运行与测试

```bash
python -m venv .venv
# Windows:
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m uvicorn app.main:app --host 127.0.0.1 --port 18080
```

运行自动化测试：

```bash
.venv\Scripts\python -m pytest
```

## 生产环境部署说明（适配 `server-port-deploy` 规范）

代码目录保持只读，持久化状态存储于代码目录外的独立数据目录（通过 `OCEAN_ETA_DATA_DIR` 指定，如 `/var/lib/ocean-eta`）：

1. **环境变量（秘密值通过 `credentials.py exec --bind` 注入，不落明文 `.env`）**：
   - `OCEAN_ETA_ENV=prod`
   - `OCEAN_ETA_DATA_DIR=/var/lib/ocean-eta`（仅应用运行账号可读写 `0700`）
   - `OCEAN_ETA_REQUIRE_AUTH=0`（如需开启访问口令保护则设为 `1` 并注入 `OCEAN_ETA_PASSWORD_HASH` 与 `OCEAN_ETA_SESSION_SECRET`）
   - `APIFY_API_TOKEN`：Apify API Token（并发查询四家海洋联盟船司及租箱 + 实时余额展示）
   - `KDOCS_AIRSCRIPT_WEBHOOK_URL`、`KDOCS_AIRSCRIPT_TOKEN`（可选）：金山文档共享脚本 Webhook 与令牌，配置后启用网页确认回写原表
2. **健康检查接口**：`GET /health`（返回 `200 OK` 与脱敏状态，不暴露任何凭据值）。
3. **Nginx 反向代理**：因 `/api/query/stream` 使用 SSE 流式推送进度，需配置 `proxy_buffering off;` 与 `proxy_read_timeout 180s;`。
