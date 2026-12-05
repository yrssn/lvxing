from datetime import datetime

from sqlalchemy import Column, DateTime, Float, Index, Integer, JSON, String

from .base import Base


class QueryParam(Base):
    """航班信息：预存储查询参数，供定时任务选用"""

    __tablename__ = "query_param"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(100), default="")
    domain = Column(String(20), default="shm")
    dpt = Column(String(10), nullable=False, default="")
    arr = Column(String(10), nullable=False, default="")
    flight_no = Column(String(20), default="")
    cabin = Column(String(10), default="")
    carrier = Column(String(10), default="")
    enabled = Column(Integer, default=1)
    remark = Column(String(200), default="")
    created_at = Column(DateTime, default=datetime.now)


class QueryHistory(Base):
    """一次比价查询"""

    __tablename__ = "query_history"

    id = Column(Integer, primary_key=True, autoincrement=True)
    domain = Column(String(20), default="shm")
    flight_no = Column(String(20), default="")
    dpt = Column(String(10), default="")
    arr = Column(String(10), default="")
    flight_date = Column(String(20), default="")
    cabin = Column(String(10), default="")
    carrier = Column(String(10), default="")
    row_count = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.now)


class BiddingRecord(Base):
    """比价结果中的一行"""

    __tablename__ = "bidding_record"

    id = Column(Integer, primary_key=True, autoincrement=True)
    history_id = Column(Integer, index=True, nullable=False)
    flight_date = Column(String(20), default="")
    dpt = Column(String(10), default="")
    arr = Column(String(10), default="")
    flight_no = Column(String(20), default="")
    main_flight_no = Column(String(20), default="")
    cabin = Column(String(10), default="")
    policy_type = Column(String(100), default="")
    follow_base_price = Column(Float)
    sell_price = Column(Float)
    external_cabin = Column(String(10), default="")
    self_price = Column(Float)
    raw = Column(JSON)
    source = Column(String(10), nullable=False, default="manual")  # manual/task
    created_at = Column(DateTime, default=datetime.now)

    __table_args__ = (
        Index("idx_br_flight_date", "flight_date"),
        Index("idx_br_created_at", "created_at"),
        Index("idx_br_dpt_arr", "dpt", "arr"),
    )
