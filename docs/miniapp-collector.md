# 小程序采集端：操作与技术说明

## 当前交付范围

连接设置保留“服务器采集”“本地采集”，增加第三个“小程序采集（试验）”。浏览 Tab 不切换执行端，需明确点击“启用”。任务执行期间不能切换或更新凭据。已有任务、数据、浏览器登录配置保留。

此版小程序请求由**后端服务器直接发出**，无须启动浏览器或本地采集程序，不会弹浏览器窗口。它不是手机后台自动化，也不借用本地电脑网络。服务器出网仍然可能影响查询。现有“本地采集”仍使用本机浏览器。

## 填写与使用

1. 在 Reqable 中找到厦航 `csapi-2a.xiamenair.com` 的 `/offer/api/v3/offer/shopping?preBusiness=0&type=I` 请求。选航班列表查询：请求体 `lowestFare: true`，`itineraries` 不带指定 `segments`。
2. 打开连接设置 → 小程序采集，复制**同一条成功请求**的四项请求头值：
   - `accessToken`：使用该请求的值；程序会同时设置 `accessToken` 和 `access_token`。
   - `uds`：该次请求的 uds，不混用网页端或其他抓包的值。
   - `device`：完整复制。
   - `User-Agent`：完整复制。
3. “请求头版本设置”默认来自本次样本：`av=7.0.0`、`os=ios`、Referer 为 `https://servicewechat.com/wxf1c98c0261d2bcf5/775/page-frame.html`。以后抓包值变化时相应更新。即使在 Windows 微信抓包，也按实际请求头填写，不擅自改 os。
4. 点击“保存凭据”，再点击“启用小程序采集”。保存不表示查询已经验证成功。
5. 选择一条航线和未来日期，点击“查询并保存”。查询结果写入原有厦航优惠数据页面。命中该渠道近 10 分钟缓存时会明确提示，不代表刚发出新请求。
6. 验证成功后再执行原有采集任务。若从其他渠道切换过来，使用“重新执行当前任务”验证新渠道；“继续执行”仍会保留原记录已经完成的部分。

不需要填写 Host、Content-Length、sw8、X-Tingyun、微信 SdkReport 参数。请求内容改变后，HTTP 客户端自动计算 Content-Length。`priceCalendar` 是价格日历，本次不调用；`lowestFare: false` 且带 segments 的 shopping 是指定行程详情，本次任务使用列表请求。

凭据过期后，正常进入小程序登录、查询并重新抓包，更新完整四项，再点击“清除错误并恢复”。航司风控冷却不会因保存凭据或切换采集端而被清空。删除凭据需先切换至其他采集端。

## 实测与限制

2026-12-03 在开发者本机，使用用户提供的当前凭据直接请求 SHA → MEL、2026-12-04：HTTP 200、业务 code=0、success=true，约 2.73 秒，现有解析器识别出 6 条限时优惠。其中 MF8512 / MF803 含税总价 CNY 1757.00，与用户截图一致。请求未下单，未把真实凭据写入项目文件。

这是一次本机接口验证，**不是服务器速度测试或长期稳定性证明**。凭据有效时长、跨网络使用情况、持续运行和国内航线尚未验证。当前协议按抓到的国际查询 `type=I` 接入。列表请求使用最低报价，不代表已经穷举详情页全部品牌、升级舱位和加价选项。现有入库规则仍只保留明确识别为限时优惠且满足筛选的报价。

任务默认请求间隔为 30 至 60 秒，每 10 次休息 180 至 300 秒。可在「厦航采集任务」中修改额外休息的频率和时长，次数填 0 即可关闭。2.73 秒是单次接口响应耗时，调度等待另计。凭据过期时任务暂停并提示更新，网络错误、解析失败和限流按原有规则处理。

## 技术实现

- `backend/routers/miniapp.py` 提供管理员凭据接口。`backend/services/xiamenair/miniapp.py` 实现凭据加密及独立 HTTP 传输，固定厦航域名、关闭自动重定向，超时为 45 秒。请求范围仅限航班查询。
- `backend/services/xiamenair/local_browser.py` 管理 `server/local/miniapp` 模式切换、配对及本地心跳状态。切换后由操作者启动任务。
- `backend/services/xiamenair/collector.py` 管理请求锁、限速、业务错误判断、解析与事务入库。小程序缓存使用 `XiamenQuery.source=mini_man/mini_task`，网页缓存使用 `manual/task`。
- `frontend/src/components/XiamenMiniapp.vue`：保存凭据、启用后的单航线试查、错误恢复。原浏览器功能继续由原组件管理。
- `backend/tests/test_miniapp.py`：离线覆盖管理员权限、加密、不回显、错误输入脱敏、忙碌保护、切换、缓存隔离、请求形状和不自动重登。

凭据以 Fernet 密文存于 AppSetting 的 `xiamen_miniapp_credentials`，密钥由现有 JWT secret 加独立用途标识派生。无需修改数据库表结构。API 只返回是否配置及更新时间，不返回密文或原文，参数校验错误也不回显提交值。JWT secret 与密文同在数据库，此加密不能防御完整数据库泄露；数据库备份仍需保护。更换 JWT secret 后需要重新保存凭据。提交凭据时使用 HTTPS 或已有 SSH 隧道。

## 发布与回退

后端新增 cryptography 依赖，需要重建后端镜像，同时重建前端。发布前停止采集任务并等待当前查询结束；确认本次代码已经提交并同步到部署仓库，再在服务器项目目录执行：

```bash
git pull --ff-only
docker compose -f docker-compose.prod.yml -f docker-compose.browser.yml up -d --build --no-deps backend frontend
```

本次未修改浏览器 worker，无需为此重建浏览器容器。首次上线默认沿用原采集端，不自动切换到小程序。要回退，停止任务后在连接设置启用原服务器或本地采集端即可。文档中的构建命令不代表已经完成线上部署。
