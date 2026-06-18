#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Модуль базы данных (Этап 3).
Схема:
    users (1) ──────< jobs (1) ──────< output_files
    id PK               job_id PK         id PK
    username            user_id FK        job_id FK
    password_hash       filename          name
    role                uploaded_at
                        status
                        tables_count
                        duration_sec
                        error_message
"""

from datetime import datetime
from pathlib import Path

from flask_login import UserMixin
from sqlalchemy import (
    create_engine, Column, String, Integer, Float,
    Text, DateTime, ForeignKey
)
from sqlalchemy.orm import declarative_base, sessionmaker, relationship

# ======================== РАСПОЛОЖЕНИЕ БД ========================
DATA_DIR = Path(__file__).parent.parent / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "app.db"

engine = create_engine(
    f"sqlite:///{DB_PATH.as_posix()}",
    echo=False,
    connect_args={"check_same_thread": False},
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
Base = declarative_base()


# ================================================================
#  МОДЕЛЬ: ПОЛЬЗОВАТЕЛЬ
# ================================================================
class User(Base, UserMixin):
    """
    Пользователь системы.
    UserMixin добавляет is_authenticated, is_active, get_id()
    которые требует flask-login.
    role: 'user' — обычный пользователь, 'admin' — администратор.
    """
    __tablename__ = "users"

    id            = Column(Integer, primary_key=True, autoincrement=True)
    username      = Column(String(64), unique=True, nullable=False)
    password_hash = Column(String(256), nullable=False)
    role          = Column(String(16), default="user", nullable=False)

    # Все задания пользователя
    jobs = relationship("Job", back_populates="user",
                        cascade="all, delete-orphan")

    def get_id(self) -> str:
        """flask-login требует строку."""
        return str(self.id)

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


# ================================================================
#  МОДЕЛЬ: ЗАДАНИЕ
# ================================================================
class Job(Base):
    __tablename__ = "jobs"

    job_id        = Column(String, primary_key=True)
    user_id       = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"),
                           nullable=False)
    filename      = Column(String, nullable=False)
    uploaded_at   = Column(DateTime, default=datetime.now)
    status        = Column(String, default="pending")
    tables_count  = Column(Integer, default=0)
    duration_sec  = Column(Float, default=0.0)
    error_message = Column(Text, nullable=True)

    user  = relationship("User", back_populates="jobs")
    files = relationship("OutputFile", back_populates="job",
                         cascade="all, delete-orphan",
                         order_by="OutputFile.id")

    def to_dict(self) -> dict:
        return {
            "job_id":        self.job_id,
            "filename":      self.filename,
            "uploaded_at":   self.uploaded_at.isoformat() if self.uploaded_at else None,
            "status":        self.status,
            "tables_count":  self.tables_count or 0,
            "duration_sec":  self.duration_sec or 0.0,
            "output_files":  [f.name for f in self.files],
            "error_message": self.error_message,
            "username":      self.user.username if self.user else None,
        }


# ================================================================
#  МОДЕЛЬ: ФАЙЛ РЕЗУЛЬТАТА
# ================================================================
class OutputFile(Base):
    __tablename__ = "output_files"

    id     = Column(Integer, primary_key=True, autoincrement=True)
    job_id = Column(String, ForeignKey("jobs.job_id", ondelete="CASCADE"),
                    nullable=False)
    name   = Column(String, nullable=False)

    job = relationship("Job", back_populates="files")


# ======================== ИНИЦИАЛИЗАЦИЯ ========================
def init_db() -> None:
    Base.metadata.create_all(engine)