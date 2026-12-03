# 厦航服务器浏览器采集：技术方案与部署

## 目标与边界

固定 Cookie + uds 模式仍保留。新增浏览器模式由服务器上的有界面 Chromium 打开厦航官网订票页，让官网 JavaScript 生成认证请求，监听同一次 shopping 响应后复用原解析器入库。不计算、伪造或长期保存 uds，也不把 Cookie 返回给前端。

本实现验证了官网首页 SHA→MEL 查询生成的 `zh-cn/nticket.html` 地址及单程参数。浏览器模式按官网实际返回的产品采集，不改写官网请求，不能保证官网没有返回的票价也能采到。登录有效期和验证码仍由航司决定，不能保证永久无人值守。

## 服务划分

- `frontend`：连接设置显示采集模式、浏览器状态、维护/交还按钮。
- `backend`：沿用任务队列、请求间隔、每日计数、风控冷却、解析和 MySQL 快照。通过 Docker 内网调用 browser-worker。
- `browser`：Playwright Python + Chromium + Xvfb + Fluxbox + x11vnc + noVNC；单进程、单浏览器、持久化 profile，一个请求只放行一次与目标匹配的 shopping 请求。
- `xiamen_browser_profile` 卷：专用登录状态。更新容器不清空；删卷会丢登录。

调用顺序：任务 → 原 RequestGate → browser `/query` → 官网页面 → 目标 shopping 响应 → 原 response_error/parse_offers → MySQL。只接受相同出发、到达、出发日期、单成人、现金购票的 POST 响应，邻近日历价和其他行程不会混入。

官网页面可能额外调用登录、机场、日历等接口；今日请求次数统计 shopping 查询尝试，不代表浏览器所有网络资源请求的总数。每日及单个任务的查询总数不设上限，任务仍按间隔串行执行。无任务时拦截 shopping，因此远程桌面里的手工机票查询也不会发送 shopping；远程桌面用于登录及验证码处理，报价验证请通过项目的单次查询执行。

## 环境与资源

建议 Linux x86_64，Docker Engine + Compose v2，至少 2 核/4 GB 内存及足够镜像磁盘空间。Chromium 共享内存设置为 1 GB，容器使用非 root 用户。Playwright 镜像和 Python 包固定为同版本 `1.64.1`。首次构建需访问 mcr.microsoft.com、Ubuntu 和 PyPI。

浏览器模式是可选叠加配置，不改变现有 MySQL 卷和数据库配置。不要覆盖服务器已有 `.env`，也不要运行 `down -v`。

## 部署

1. 提交并推送本次代码，再在服务器仓库目录拉取。仅本地修改不会自动出现在服务器。
2. 在服务器现有 `.env` 末尾追加以下两个值，替换示例，不要提交 `.env`：

```dotenv
BROWSER_WORKER_TOKEN=替换为至少32字节随机密钥
BROWSER_VNC_PASSWORD=替换为8个ASCII字符
```

可以分别运行 `openssl rand -hex 32` 和 `openssl rand -hex 4` 生成。VNC 协议仅支持前 8 个字符，入口脚本强制恰好 8 字符；外网保护主要依靠 localhost 绑定和 SSH 隧道。

3. 构建并启动（以后更新也使用这两个文件）：

```bash
docker compose -f docker-compose.prod.yml -f docker-compose.browser.yml config --quiet
docker compose -f docker-compose.prod.yml -f docker-compose.browser.yml up -d --build
docker compose -f docker-compose.prod.yml -f docker-compose.browser.yml ps
docker compose -f docker-compose.prod.yml -f docker-compose.browser.yml logs --tail=80 browser backend
```

首次浏览器健康检查可能需要一分钟。健康只表示服务已启动，不表示官网已登录或查询成功。构建失败不要删除数据卷，先检查镜像下载和日志。

也可以运行 `bash deploy-browser.sh`，它验证配置并部署当前检出的代码，不自动 git pull，不删除数据卷。浏览器模式上线后不要使用原 `deploy.sh`（它只加载普通生产配置）；更新代码后继续使用 `deploy-browser.sh`。

## 首次登录与交还

1. 在你自己的电脑终端建立 SSH 隧道（替换账户和 IP，保持此窗口打开）：

```bash
ssh -N -L 6080:127.0.0.1:6080 用户名@服务器IP
```

2. 本机浏览器打开 `http://127.0.0.1:6080/vnc.html`，连接并输入 `.env` 的 VNC 密码。此时看到的是服务器浏览器，不是本机浏览器。
3. 在官网正常登录。验证码由你手动完成。不要在该浏览器处理其他个人业务。
4. 项目管理员打开「厦航连接设置」，点「刷新浏览器状态」，再点「完成登录，交还采集」。交还只是操作交接，不是登录有效性证明。
5. 先对 SHA→MEL 的一天执行单次查询，确认成功后再运行 7 天任务。需要恢复定时执行时，手动启用任务。

不需要开放服务器安全组的 6080、5900、8090 端口；8090 不发布到宿主机，5900 仅容器本机，6080 仅宿主机 localhost。不要改成 `0.0.0.0:6080`。worker API 还要求独立 Bearer 密钥，业务前端只有管理员能切换浏览器模式。

## 维护、失败和续跑

- 管理员可在“厦航连接设置”点击“清除错误并恢复”：清除解析/网络等普通错误及本地冷却，交还浏览器；保留当日计数、请求间隔、报价和历史日志，不自动执行或启用任务。需先停止排队/执行中的任务；浏览器不可用时不会清除状态。航司限流/验证的有效冷却不能通过此入口解除。
- `.env` 是隐藏文件，普通 `ls` 不显示，可用 `ls -la` 查看。生产 Compose 读取项目根目录 `.env`（浏览器密码等配置）；`backend/.env` 用于本机直接启动后端。两者是不同文件。先执行 `cd "$(git rev-parse --show-toplevel)"` 后，再查看根目录 `.env`，避免在不同工作目录下误用 `../.env`。不要将含密码的文件内容发到日志或聊天。

- browser 重启默认进入维护模式；profile 会保留，但需要操作员确认后交还。维护状态不会自动判定登录有效。
- 维护前先停止任务并等待在途请求结束，再点击「进入登录维护」。否则返回冲突，防止人工和自动点击竞争。
- 收到会话失效、风控、页面错误或超时，会暂停本次；不会自动重新登录、绕过验证码或连续重试。保留浏览器现场供检查。
- 浏览器整体查询最多 100 秒，后端 HTTP 等待最多 115 秒；停止任务不会杀掉在途请求，后续日期不再发送。
- 登录后交还只解除会话阻塞，不清空每日计数，也不清除风控冷却。原有停用任务仍需手动启用。
- 同一天恢复最近一次失败/中断任务时，查询范围数量相同、对应快照存在且承运筛选相同的已完成日期可复用，从剩余日期继续。下一天不复用这类续跑检查点，避免把昨日价格当成本次新抓取。完成后的正常重复执行仍遵守原 10 分钟缓存规则。
- 成功数据始终已入库；任务日志里续跑条目有 `resumed: true`。修改任务范围后建议新建任务，避免和原执行记录混淆。

## 可观测性与故障排查

- UI `未连接`：检查 browser 容器健康、内部密钥、网络。
- UI `登录维护中`：连接远程桌面完成登录后交还；不需要复制 Cookie。
- 查询没有响应：可能在登录/验证码页、官网不可达或官网参数结构改变。查看远程浏览器；系统不会把这种情况当成“无优惠”。
- 查询导航只等待文档开始加载（commit），随后以匹配的 shopping 响应为完成依据，不再等待其他脚本触发 DOMContentLoaded。失败提示分别区分未发出查询、参数不匹配、已发出但超时，以及网络请求失败；不会自动重试。
- 维护状态下手动刷新查询页的 shopping 请求会被主动拦截，DevTools 的 ERR_FAILED 不能直接用作原采集失败的证据。
- 远程桌面卡顿时先执行 `free -h`、`docker stats --no-stream`、`vmstat 1 5`。可用内存接近耗尽且没有 Swap 时，优先释放其他进程占用、扩容，或在确认磁盘空间后配置 Swap 缓解；不要仅增加采集超时。容器 BLOCK I/O 是累计值，需结合 vmstat 的实时读写和等待判断磁盘压力。
- shopping HTTP/业务错误：后台保留脱敏状态码分类，回到浏览器检查；不会在日志中记录 Cookie、uds、原始响应或登录页面截图。
- VNC 无法连接：先确认 SSH 隧道和 8 字符密码；不要通过开放公网端口解决。
- 修改环境变量后需要重新创建容器；单独 `restart` 不加载新环境变量。

## 航线导入、搜索和数据导出

- 在实际业务数据库中执行 `backend/sql/import_mf_routes_2026.sql`，共 50 条单向候选航线。脚本不指定数据库名，需先在数据库工具中选中业务库；不要导入系统库。重复执行跳过已有出发/到达组合，仅补充已有记录空白的名称和备注，不覆盖启停状态、不创建任务。已有停用航线需在“航班信息”启用后才会进入任务选择列表。
- 清单来自用户，并未核验整份清单的实时开航和班次。泉州使用 JJN；厦门—沙巴按中文目的地与括注使用 BKI，而不是 BWN。参考：[泉州晋江航空资料](https://yinlei.org/x-plane10/doc/ZSQZ.pdf)、[马来西亚民航局机场代码表](https://www.caam.gov.my/wp-content/uploads/2025/07/250411-Glossary-on-International-and-Domestic-Airports-in-Malaysia.pdf)。
- 导入后点击“刷新可用航线列表”。任务和单次查询的航线选择器支持三字码、中文名称和备注，支持 `xmn-lhr`、`XMN → LHR`、`厦门`、`希思罗` 等关键词。同一航线多条记录的中文说明会合并用于搜索。
- “厦航优惠数据”点击“导出筛选结果 CSV”，导出当前表单筛选条件下的全部匹配结果，不受当前分页影响；含舱等、采集时间、航班日期、航班号、承运和最新快照筛选。最多 50000 条，超过需缩小范围。CSV 含 UTF-8 BOM，可使用 Excel 打开；导出仅读取数据库，不发送航司查询。
- 此次功能更新部署后端和前端即可，无需重建浏览器：在项目根目录执行 `docker compose -f docker-compose.prod.yml -f docker-compose.browser.yml up -d --build --no-deps backend frontend`。

## 回退

```bash
docker compose -f docker-compose.prod.yml -f docker-compose.browser.yml stop browser
docker compose -f docker-compose.prod.yml up -d --build --force-recreate backend frontend
```

回退恢复原 HTTP Cookie + uds 模式；在连接设置更新有效凭据。保留 browser 卷用于将来恢复；孤立 browser 容器保持停止即可，不要批量删除数据库卷。

## 验证记录与上线验收

### 远程窗口顶部或地址栏显示不全

在“厦航连接设置”点击“重置浏览器窗口”。该操作先退出窗口的最大化/全屏状态，再把窗口移至虚拟屏幕内，不关闭页面、不清除登录数据；采集中需先停止任务并等待当前请求结束。

浏览器启动采用原生窗口尺寸 1360×900、位置 (20,20)，不再将网页 viewport 固定为整个 1440×1000 虚拟屏幕大小，从而为地址栏、窗口边框及桌面任务栏留出空间。noVNC 的 `?resize=scale` 仅缩放远程画面，不能修复远程窗口本身移出屏幕的问题。

首次更新此功能需重新构建 browser、backend、frontend 三个服务；后续窗口偏移直接使用上述按钮。部署后仍需在服务器确认实际显示效果。

开发验证：现有后端离线测试、浏览器请求匹配与访问控制测试、续跑测试、前端构建、Compose 合并语法检查。官网页面实测确认查询地址及未登录时的登录跳转。

当前开发机 Docker Linux daemon 未启动，未完成镜像构建和 Linux noVNC 实机联调；没有使用你的有效登录会话完成 7 天官网采集。因此不能把本次交付视为线上已验证。上线按顺序验收：

1. 四个服务启动，browser healthy；宿主机仅 localhost:6080 监听。
2. SSH 隧道可见浏览器，登录后重建 browser 容器仍保留会话目录。
3. 交还后单天查询成功，日期和航线匹配，报价入库。
4. 7 天任务途中手动停止并续跑，已完成日期不重复请求。
5. 维护状态不发送 shopping；非管理员不能切换模式；重启后需要交还。
6. 次日再跑确认获取新快照，不错误复用昨日续跑数据。

官方参考：[Playwright Docker](https://playwright.dev/python/docs/docker)、[浏览器持久化上下文](https://playwright.dev/python/docs/api/class-browsertype#browser-type-launch-persistent-context)。
