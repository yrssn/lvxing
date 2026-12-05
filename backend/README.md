# 比价系统后端

从项目根目录双击 `start-backend.bat` 可以启动本地服务。命令行入口是 backend 目录下的 `python run.py`，Docker 使用 `uvicorn main:app`。服务读取 `backend/.env`，任务调度器按单 worker 运行。

## 代码放在哪里

- [models/](models/) 定义数据库表。用户和系统设置在 `system.py`，九旅比价记录在 `bidding.py`，九旅任务在 `tasks.py`，厦航报价和任务在 `xiamenair.py`。新增模型后，在 `models/__init__.py` 导入它，供启动时建表。
- [routers/](routers/) 定义 HTTP 接口、请求参数和权限要求。厦航任务操作从 `xiamenair.py` 进入，本机采集端配对从 `local_browser.py` 进入。
- [services/](services/) 实现采集逻辑。九旅抓取在 `scraper.py`，厦航查询、报价解析及采集端通信在 `xiamenair/`。
- [schedulers/](schedulers/) 处理定时执行、排队和停止。厦航的断点续跑和失败重试在 `xiamenair.py`。
- [repositories/](repositories/) 封装可复用的数据读写。九旅历史查询、报价保存和去重在 `history.py`。
- [core/](core/) 管理配置、鉴权、数据库连接及启动时的轻量迁移。[sql/](sql/) 存放手工初始化和导入脚本。

例如，要修改厦航任务失败后等多久，从 [任务路由](routers/xiamenair.py) 找到设置入口，在 [任务模型](models/xiamenair.py) 查看保存的字段，在 [厦航调度器](schedulers/xiamenair.py) 查看计算下次执行时间的逻辑。

在 backend 目录运行 `python -m unittest discover -s tests` 可以执行后端测试。
