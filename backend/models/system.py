from datetime import datetime

from sqlalchemy import Column, DateTime, Integer, String, Text

from .base import Base


class User(Base):
    """登录用户"""

    __tablename__ = "user"

    id = Column(Integer, primary_key=True, autoincrement=True)
    username = Column(String(50), nullable=False, unique=True)
    password_hash = Column(String(200), nullable=False)
    is_admin = Column(Integer, default=0)
    is_active = Column(Integer, default=1)
    created_at = Column(DateTime, default=datetime.now)


class AppSetting(Base):
    """系统设置（key/value）：cookie、jwt_secret 等"""

    __tablename__ = "app_setting"

    id = Column(Integer, primary_key=True, autoincrement=True)
    setting_key = Column(String(50), nullable=False, unique=True)
    setting_value = Column(Text)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)
