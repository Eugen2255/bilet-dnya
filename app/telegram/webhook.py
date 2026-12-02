import os
from secrets import compare_digest
from typing import Annotated

import psycopg
from fastapi import APIRouter, Header, HTTPException, Request
from psycopg import Connection
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from app.queue import enqueue_delivery


router = APIRouter()
# Telegram updates are a few kilobytes. The limit stops unauthenticated memory exhaustion.
MAX_UPDATE_BYTES = 1024 * 1024


class Update(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)
    update_id: int = Field(ge=0, le=2**63 - 1)


def store_update(connection: Connection, update: Update) -> None:
    with connection.transaction(), connection.cursor() as cursor:
        row = cursor.execute("""
            INSERT INTO telegram_updates (update_id, payload) VALUES (%s, %s)
            ON CONFLICT (update_id) DO NOTHING RETURNING update_id
        """, (update.update_id, Jsonb(update.model_dump()))).fetchone()
        if row is not None:
            enqueue_delivery(cursor, f"telegram_update:{update.update_id}", "telegram_update",
                             {"updateId": update.update_id})


def check_secret(token: str) -> None:
    secret = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
    if not secret:
        raise HTTPException(503, "Webhook unavailable")
    if not compare_digest(token.encode(), secret.encode()):
        raise HTTPException(403, "Invalid webhook token")


@router.post("/telegram/webhook")
async def receive_webhook(
    request: Request,
    token: Annotated[str, Header(alias="X-Telegram-Bot-Api-Secret-Token")] = "",
) -> dict[str, bool]:
    # The endpoint is public: check the secret and the size before reading and parsing the body.
    check_secret(token)
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_UPDATE_BYTES:
        raise HTTPException(413, "Update too large")
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_UPDATE_BYTES:
            raise HTTPException(413, "Update too large")
    try:
        update = Update.model_validate_json(body)
    except ValidationError:
        raise HTTPException(422, "Invalid update") from None
    return await run_in_threadpool(telegram_webhook, update, token)


def telegram_webhook(update: Update, token: str = "") -> dict[str, bool]:
    check_secret(token)
    database_url = os.getenv("DATABASE_URL", "")
    if not database_url:
        raise HTTPException(503, "Database unavailable")
    try:
        with psycopg.connect(database_url, autocommit=True, connect_timeout=2) as connection:
            store_update(connection, update)
    except (psycopg.OperationalError, psycopg.errors.UndefinedTable):
        raise HTTPException(503, "Database unavailable") from None
    return {"ok": True}
