# Ocean ETA · 金山文档海运到港自动核对看板

输入金山文档在线共享表链接（只读即可，无需申请编辑权限或下载文件），一键自动拉取最新表格、过滤非海运单、清洗提取标准 11 位箱号并去重，实时比对表内原到港日期与船司最新预计/实际到港日期（ETA/ATA），高亮**提前/延误**及**同柜表内日期冲突**，支持一键导出彩色核对 Excel。

## 核心特性

- **纯链接驱动、零复制粘贴**：直接贴入 `https://www.kdocs.cn/l/xxxx` 或微信分享文本，浏览器本地记住历史常用链接；后端免登录直连金山文档底层接口拉取含最新在线修改的 `.xlsx` 并做 `SHA1` 校验。
- **7 项业务解析避坑内置**：
  1. 按表头名动态定位，兼容不同清关行分表结构；
  2. 自动识别并跳过 `=I10-TODAY()` 等倒计时公式列，精准锁定真实 `到港时间`；
  3. 统一转换 Excel 序列整数日期（如 `46394`）与文本日期；
  4. 按 `服务类型` 自动过滤铁路/快铁/铁卡/空运单；
  5. 严格仅从箱号/柜子列提取 `[A-Z]{3}U\d{7}` 并校验 ISO 6346 第 11 位校验码（提示疑似录入笔误），绝不误匹配 `EORI` 列；
  6. 单次请求内跨表按箱号去重查询；
  7. 自动检测并高亮「同柜不同行填了不一致的原到港日期」。
- **零外币卡、无本地缓存数据库（Stateless）**：
  - 主力对接 **17TRACK API v2.4**（国内注册送免费额度，后续支持支付宝/微信扫码；按单号计费，重复实时查询 0 扣费，未知租箱通过 `/changecarrier` 自动探测海洋联盟船司）；
  - 专项对接 **Apify 免绑卡免费档** 补齐 `OOCL`（东方海外）；
  - 未配置 API Key 时支持一键开启「演示模拟船期效果」预览完整看板交互。

## 本地运行与预览

```bash
python -m venv .venv
# Windows:
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m uvicorn app.main:app --host 127.0.0.1 --port 18080
```

浏览器打开 `http://127.0.0.1:18080` 即可预览。运行测试：

```bash
.venv\Scripts\python -m pytest
```

## 生产环境部署说明（适配 `server-port-deploy` 规范）

本项目完全无状态（无需 SQLite/Redis，代码目录对运行账号完全只读），严格适配 `用户 → Nginx (443 HTTPS, --streaming) → 127.0.0.1:18xxx` 架构：

1. **生成访问口令哈希**（从标准输入读取，不进命令行历史）：
   ```bash
   python3 -m app.auth
   ```
2. **环境变量（通过加密凭据库 `credentials.py exec --bind` 注入，不落明文 `.env`）**：
   - `OCEAN_ETA_ENV=prod`
   - `OCEAN_ETA_PASSWORD_HASH`：上一步生成的 `scrypt$...` 口令哈希
   - `OCEAN_ETA_SESSION_SECRET`：随机 32 字节十六进制会话签名密钥
   - `TRACK17_API_KEY`：17TRACK v2.4 密钥
   - `APIFY_API_TOKEN`：Apify API Token（用于 OOCL 追踪）
   - `KDOCS_WPS_SID`（可选）：仅当未来遇到开启“仅登录用户可看”的金山文档时作为降级备用
3. **健康检查接口**：`GET /health`（返回 `200 OK` 与脱敏状态，不暴露任何密钥）。
4. **Nginx 反向代理注意**：因 `/api/query/stream` 采用 SSE 流式返回实时进度，生成 Nginx 配置时需开启 `--streaming`（即 `proxy_buffering off;`）并设置 `--timeout 180`。
