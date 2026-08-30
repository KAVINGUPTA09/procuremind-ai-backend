import os
from collections.abc import Generator
from dotenv import load_dotenv

from sqlalchemy import create_engine
from sqlalchemy.orm import (
    Session, sessionmaker, DeclarativeBase
)
from sqlalchemy.pool import NullPool

load_dotenv()
Database_URL = os.getenv("DATABASE_URL")

if not Database_URL:
    raise ValueError("DATABASE_URL environment variable is not set.")

# Clean url if needed for psycopg
clean_url = Database_URL

# Fix for Supabase Transaction Pooler (PgBouncer) + Psycopg 3
engine = create_engine(
    clean_url,
    echo=False,
    poolclass=NullPool,
    connect_args={
        "prepare_threshold": None  # Psycopg3 prepared statements disable karne ke liye None use hota hai
    }
)

SessionLocal = sessionmaker(
    bind=engine,
    class_=Session,
    expire_on_commit=False,
    autoflush=False
)

class Base(DeclarativeBase):
    pass

def get_db() -> Generator[Session, None, None]:
    databasesession = SessionLocal()
    try:
        yield databasesession
    finally:
        databasesession.close()
