from datetime import datetime

from sqlalchemy import Column, Date, DateTime, Integer, JSON, String, Time

from .base import Base


class ScrapeTask(Base):
    """定时任务"""

    __tablename__ = "scrape_task"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(100), nullable=False)
    interval_days = Column(Integer, nullable=False, default=1)  # 1=每天 2=隔天...（weekdays 为空时生效）
    weekdays = Column(String(20), nullable=False, default="")  # 每周执行日，逗号分隔 0-6（0=周一），空=按 interval_days
    time_of_day = Column(Time, nullable=False)  # 每日执行时刻
    window_mode = Column(String(10), nullable=False, default="rolling")  # rolling=滚动窗口 fixed=固定日期段
    days_ahead = Column(Integer, default=1)  # rolling：抓取今天+N天后的航班日期
    days_ahead_to = Column(Integer)  # rolling：范围终点（含），NULL=仅抓 days_ahead 单日
    fixed_date_from = Column(Date)  # fixed：起始航班日期
    fixed_date_to = Column(Date)  # fixed：结束航班日期（含），NULL=仅抓起始日
    enabled = Column(Integer, default=1)
    status = Column(String(20), nullable=False, default="idle")  # idle/running
    next_run_at = Column(DateTime)
    last_run_at = Column(DateTime)
    last_status = Column(String(20))  # success/partial/failed
    min_delay_sec = Column(Integer, nullable=False, default=3)
    max_delay_sec = Column(Integer, nullable=False, default=10)
    created_at = Column(DateTime, default=datetime.now)


class TaskParam(Base):
    """任务-查询参数关联"""

    __tablename__ = "task_param"

    id = Column(Integer, primary_key=True, autoincrement=True)
    task_id = Column(Integer, nullable=False, index=True)
    param_id = Column(Integer, nullable=False, index=True)
    order_index = Column(Integer, nullable=False, default=0)


class TaskRunLog(Base):
    """任务执行日志"""

    __tablename__ = "task_run_log"

    id = Column(Integer, primary_key=True, autoincrement=True)
    task_id = Column(Integer, nullable=False, index=True)
    trigger_type = Column(String(20), nullable=False)  # schedule/manual
    started_at = Column(DateTime)
    finished_at = Column(DateTime)
    status = Column(String(20), nullable=False)  # running/success/partial/failed
    total_params = Column(Integer, default=0)
    ok_params = Column(Integer, default=0)
    message = Column(String(500), default="")
    detail = Column(JSON)
