"""A small synchronous messaging prototype for the reconstruction experiment."""

import hashlib
import os
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    MetaData,
    String,
    Table,
    create_engine,
    func,
    select,
)
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

from reconstruction.timing import add_timing_middleware, instrument_engine

metadata = MetaData()
threads = Table(
    "reconstruction_threads",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("participant_hash", String(64), nullable=False, unique=True),
)
messages = Table(
    "reconstruction_messages",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("thread_id", String(36), ForeignKey(threads.c.id), nullable=False),
    Column("sender_id", String(36), nullable=False),
    Column("body", String(2000), nullable=False),
    Column("created_at", DateTime, nullable=False),
    Column("is_deleted_by_sender", Boolean, nullable=False, default=False),
    Index("ix_reconstruction_messages_thread_created", "thread_id", "created_at"),
)


class CreateThread(BaseModel):
    with_user_id: str = Field(min_length=1, max_length=36)


class SendMessage(BaseModel):
    body: str = Field(min_length=1, max_length=2000)


POOL_SIZE = 10
POOL_MAX_OVERFLOW = 10


def make_engine(url: str) -> Engine:
    engine = create_engine(url, pool_size=POOL_SIZE, max_overflow=POOL_MAX_OVERFLOW, pool_pre_ping=True)
    instrument_engine(engine)
    return engine


def create_app(engine: Engine) -> FastAPI:
    app = FastAPI(title="Messaging reconstruction")
    add_timing_middleware(app)

    @app.post("/threads", status_code=201)
    def create_thread(request: CreateThread, sender_id: str = Query(..., min_length=1, max_length=36)):
        pair = "|".join(sorted((sender_id, request.with_user_id)))
        participant_hash = hashlib.sha256(pair.encode()).hexdigest()
        thread_id = str(uuid4())
        try:
            with engine.begin() as conn:
                conn.execute(threads.insert().values(id=thread_id, participant_hash=participant_hash))
        except IntegrityError:
            with engine.connect() as conn:
                thread_id = conn.execute(
                    select(threads.c.id).where(threads.c.participant_hash == participant_hash)
                ).scalar_one()
            return {"id": thread_id, "created": False}
        return {"id": thread_id, "created": True}

    @app.post("/threads/{thread_id}/messages", status_code=201)
    def send_message(
        thread_id: str, request: SendMessage, sender_id: str = Query(..., min_length=1, max_length=36)
    ):
        message = {
            "id": str(uuid4()),
            "thread_id": thread_id,
            "sender_id": sender_id,
            "body": request.body,
            "created_at": datetime.now(timezone.utc).replace(tzinfo=None),
            "is_deleted_by_sender": False,
        }
        with engine.begin() as conn:
            if conn.execute(select(threads.c.id).where(threads.c.id == thread_id)).scalar_one_or_none() is None:
                raise HTTPException(status_code=404, detail="Thread not found")
            conn.execute(messages.insert().values(**message))
        return {key: message[key] for key in ("id", "sender_id", "body", "created_at")}

    @app.delete("/threads/{thread_id}/messages/{message_id}", status_code=204)
    def delete_message(thread_id: str, message_id: str, sender_id: str = Query(..., min_length=1, max_length=36)):
        with engine.begin() as conn:
            owner = conn.execute(
                select(messages.c.sender_id).where(
                    (messages.c.id == message_id)
                    & (messages.c.thread_id == thread_id)
                    & (messages.c.is_deleted_by_sender.is_(False))
                )
            ).scalar_one_or_none()
            if owner is None:
                raise HTTPException(status_code=404, detail="Message not found")
            if owner != sender_id:
                raise HTTPException(status_code=403, detail="Only the sender can delete a message")
            conn.execute(
                messages.update().where(messages.c.id == message_id).values(is_deleted_by_sender=True)
            )

    @app.get("/threads/{thread_id}/messages")
    def read_messages(thread_id: str, page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=100)):
        with engine.connect() as conn:
            if conn.execute(select(threads.c.id).where(threads.c.id == thread_id)).scalar_one_or_none() is None:
                raise HTTPException(status_code=404, detail="Thread not found")
            visible = (messages.c.thread_id == thread_id) & (messages.c.is_deleted_by_sender.is_(False))
            total = conn.execute(select(func.count()).select_from(messages).where(visible)).scalar_one()
            rows = conn.execute(
                select(messages.c.id, messages.c.sender_id, messages.c.body, messages.c.created_at)
                .where(visible)
                .order_by(messages.c.created_at)
                .offset((page - 1) * page_size)
                .limit(page_size)
            ).mappings().all()
        return {"messages": [dict(row) for row in rows], "total": total, "page": page}

    return app


def app_from_env() -> FastAPI:
    return create_app(make_engine(os.environ["RECONSTRUCTION_DATABASE_URL"]))
