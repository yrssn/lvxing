# -*- coding: utf-8 -*-
"""MySQL 持久化：连接管理、建库建表、轻量迁移"""

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from core.config import DB_NAME, DATABASE_URL, SERVER_URL
from models import Base, User

engine = create_engine(DATABASE_URL, pool_pre_ping=True, pool_recycle=3600)
ServerEngine = create_engine(SERVER_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def ensure_database():
    """数据库不存在时自动创建"""
    with ServerEngine.connect() as conn:
        conn.execute(
            text(
                f"CREATE DATABASE IF NOT EXISTS `{DB_NAME}` "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
        )
        conn.commit()


# 已有表的轻量迁移（create_all 不会给已存在的表加列/加索引）
# MySQL 不支持 ADD COLUMN IF NOT EXISTS，靠错误码静默跳过：1060=列已存在 1061=索引已存在
_MIGRATION_STATEMENTS = [
    "ALTER TABLE bidding_record ADD COLUMN source VARCHAR(10) NOT NULL DEFAULT 'manual'",
    "ALTER TABLE bidding_record ADD COLUMN created_at DATETIME DEFAULT CURRENT_TIMESTAMP",
    "ALTER TABLE bidding_record ADD INDEX idx_br_flight_date (flight_date)",
    "ALTER TABLE bidding_record ADD INDEX idx_br_created_at (created_at)",
    "ALTER TABLE bidding_record ADD INDEX idx_br_dpt_arr (dpt, arr)",
    "ALTER TABLE scrape_task ADD COLUMN days_ahead INT NOT NULL DEFAULT 1",
    "ALTER TABLE scrape_task ADD COLUMN days_ahead_to INT NULL",
    "ALTER TABLE scrape_task ADD COLUMN window_mode VARCHAR(10) NOT NULL DEFAULT 'rolling'",
    "ALTER TABLE scrape_task ADD COLUMN fixed_date_from DATE NULL",
    "ALTER TABLE scrape_task ADD COLUMN fixed_date_to DATE NULL",
    "ALTER TABLE scrape_task ADD COLUMN weekdays VARCHAR(20) NOT NULL DEFAULT ''",
    "ALTER TABLE user ADD COLUMN is_admin TINYINT(1) NOT NULL DEFAULT 0",
    "ALTER TABLE xiamen_task ADD COLUMN rest_every INT NOT NULL DEFAULT 10",
    "ALTER TABLE xiamen_task ADD COLUMN repeat_collection INT NOT NULL DEFAULT 0",
    "ALTER TABLE xiamen_task ADD COLUMN failure_retry_hours INT NOT NULL DEFAULT 2",
    "ALTER TABLE xiamen_task ADD COLUMN failure_retry_minutes INT NULL",
    "ALTER TABLE xiamen_task ADD COLUMN retry_log_id INT NULL",
    "ALTER TABLE xiamen_task ADD COLUMN rest_min_seconds INT NOT NULL DEFAULT 180",
    "ALTER TABLE xiamen_task ADD COLUMN rest_max_seconds INT NOT NULL DEFAULT 300",
]


def _run_migrations():
    with engine.connect() as conn:
        for stmt in _MIGRATION_STATEMENTS:
            try:
                conn.execute(text(stmt))
                conn.commit()
            except Exception as e:
                code = getattr(getattr(e, "orig", None), "args", [None])[0]
                if code in (1060, 1061):
                    continue
                print(f"[warn] 迁移语句执行失败（忽略）: {stmt} -> {e}")


def init_db():
    ensure_database()
    Base.metadata.create_all(engine)
    _run_migrations()


def ensure_default_admin():
    """确保存在管理员账号：无管理员时创建默认账号 admin / admin123"""
    from core.auth import hash_password

    db = SessionLocal()
    try:
        if db.query(User).filter(User.is_admin == 1).first():
            return
        existing = db.query(User).filter(User.username == "admin").first()
        if existing:
            existing.is_admin = 1
            db.commit()
            print("[init] 已将账号 admin 提升为管理员")
            return
        db.add(
            User(
                username="admin",
                password_hash=hash_password("admin123"),
                is_admin=1,
                is_active=1,
            )
        )
        db.commit()
        print("[init] 已创建初始管理员账号：admin / admin123（请登录后尽快在「用户管理」中改密）")
    finally:
        db.close()
