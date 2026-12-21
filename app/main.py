import asyncio
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from typing import Literal
from xml.sax.saxutils import escape

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, EmailStr, Field

from .auth import create_token, current_admin, verify_password
from .db import close_pool, get_pool, init_pool
from .schema import apply_schema, seed, seed_call_sessions
from .vobiz import process_recording
from mangum import Mangum

logging.basicConfig(level=logging.INFO)
OrderStatus = Literal[
    "PENDING_SHOP_APPROVAL", "PENDING_CUSTOMER_CONFIRM", "CONFIRMED", "CANCELLED"
]


@asynccontextmanager
async def lifespan(_: FastAPI):
    pool = await init_pool()
    async with pool.acquire() as conn:
        await apply_schema(conn)
        await seed(conn)
        await seed_call_sessions(conn)
    yield
    await close_pool()


app = FastAPI(title="Harish & Company Order API", version="1.1.0", lifespan=lifespan)


@app.post("/vobiz/answer")
async def vobiz_answer(request: Request):
    form = await request.form()
    call_uuid = str(form.get("CallUUID") or form.get("CallSid") or "")
    phone = str(form.get("From") or "")
    public_base = os.environ.get("VOBIZ_PUBLIC_BASE_URL", "").rstrip("/")
    recording_action = (
        f"{public_base}/vobiz/recording-done"
        if public_base
        else "/vobiz/recording-done"
    )
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
  <Speak>Welcome to Harish and Company. Please state the medicines and quantities you want to order after the beep.</Speak>
  <Record action="{escape(recording_action, {'\"': '&quot;'})}" maxLength="60" playBeep="true" finishOnKey="#" />
</Response>"""
    return Response(content=xml, media_type="application/xml")


@app.post("/vobiz/recording-done")
async def vobiz_recording_done(request: Request):
    form = await request.form()
    call_uuid = str(form.get("CallUUID") or form.get("CallSid") or "")
    phone = str(form.get("From") or "")
    record_url = str(
        form.get("RecordUrl")
        or form.get("RecordingUrl")
        or form.get("recording_url")
        or ""
    )
    if not call_uuid or not phone or not record_url:
        logging.getLogger("harish.vobiz").error(
            "Incomplete VoBiz recording callback: CallUUID=%r From=%r RecordUrl=%r",
            call_uuid,
            phone,
            record_url,
        )
        raise HTTPException(status_code=400, detail="Missing VoBiz call, phone, or recording URL")
    else:
        await process_recording(call_uuid, phone, record_url)

    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<Response><Speak>Thank you. We have received your order and will send "
        "a confirmation shortly.</Speak></Response>"
    )
    return Response(content=xml, media_type="application/xml")

origins = [o.strip() for o in os.environ.get("CORS_ORIGINS", "http://localhost:3000").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_methods=["GET", "POST", "PATCH"],
    allow_headers=["Authorization", "Content-Type"],
)


def money(value: Decimal | None) -> float:
    return float(value or 0)


def iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def search_pattern(q: str | None) -> str | None:
    return f"%{q.strip()}%" if q and q.strip() else None


# ---------- Health & Auth ----------


@app.get("/health")
async def health():
    try:
        await get_pool().fetchval("SELECT 1")
        db_ok = True
    except Exception:  # noqa: BLE001 - health must report, not raise
        db_ok = False
    return {"status": "ok" if db_ok else "degraded", "database": db_ok,
            "time": datetime.now(timezone.utc).isoformat()}


class LoginBody(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=200)


def admin_profile(row) -> dict:
    return {"admin_id": row["id"], "name": row["name"], "email": row["email"], "role": row["role"]}


@app.post("/auth/login")
async def login(body: LoginBody):
    row = await get_pool().fetchrow(
        "SELECT id, name, email, role, password_hash, is_active FROM admins WHERE lower(email) = lower($1)",
        body.email,
    )
    if row is None or not row["is_active"] or not verify_password(body.password, row["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    return {"access_token": create_token(row["id"]), "token_type": "bearer", "admin": admin_profile(row)}


@app.get("/auth/me")
async def me(admin: dict = Depends(current_admin)):
    return admin_profile(admin)


# ---------- Orders ----------

ORDER_LIST_SQL = """
SELECT o.order_id, o.status, o.total_bill, o.created_at,
       c.customer_id, c.name AS customer_name, c.phone AS customer_phone,
       (SELECT count(*) FROM order_items i WHERE i.order_id = o.order_id) AS item_count
FROM orders o
JOIN customers c ON c.customer_id = o.customer_id
WHERE ($1::text IS NULL OR o.status = $1)
ORDER BY o.created_at DESC
LIMIT 500
"""


@app.get("/orders")
async def list_orders(status: OrderStatus | None = None, _: dict = Depends(current_admin)):
    rows = await get_pool().fetch(ORDER_LIST_SQL, status)
    return [
        {
            "order_id": r["order_id"],
            "customer_id": r["customer_id"],
            "customer_name": r["customer_name"],
            "customer_phone": r["customer_phone"],
            "item_count": r["item_count"],
            "total_bill": money(r["total_bill"]),
            "status": r["status"],
            "created_at": iso(r["created_at"]),
        }
        for r in rows
    ]


@app.get("/orders/summary")
async def orders_summary(_: dict = Depends(current_admin)):
    row = await get_pool().fetchrow(
        """
        SELECT
          count(*) FILTER (WHERE status = 'PENDING_SHOP_APPROVAL') AS pending_shop_approval,
          count(*) FILTER (WHERE status = 'PENDING_CUSTOMER_CONFIRM') AS pending_customer_confirm,
          count(*) FILTER (WHERE status = 'CONFIRMED') AS confirmed,
          COALESCE(sum(total_bill) FILTER (WHERE status <> 'CANCELLED'), 0) AS total_bill_value
        FROM orders
        """
    )
    return {**dict(row), "total_bill_value": money(row["total_bill_value"])}


async def load_order(conn, order_id: str) -> dict:
    order = await conn.fetchrow(
        """
        SELECT o.*, c.name AS customer_name, c.phone, c.shop_or_clinic_name, c.address,
               a.name AS approved_by_name
        FROM orders o
        JOIN customers c ON c.customer_id = o.customer_id
        LEFT JOIN admins a ON a.id = o.shop_approved_by
        WHERE o.order_id = $1
        """,
        order_id,
    )
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found")
    items = await conn.fetch(
        """
        SELECT i.item_id, i.medicine_id, i.requested_qty, i.approved_qty, i.unit_price,
               m.name, m.pack_size, m.stock_qty
        FROM order_items i
        JOIN medicines m ON m.medicine_id = i.medicine_id
        WHERE i.order_id = $1
        ORDER BY i.item_id
        """,
        order_id,
    )
    return {
        "order_id": order["order_id"],
        "status": order["status"],
        "call_transcript": order["transcript"],
        "total_bill": money(order["total_bill"]),
        "created_at": iso(order["created_at"]),
        "shop_verified_by": order["approved_by_name"],
        "shop_verified_at": iso(order["shop_approved_at"]),
        "customer_verified_at": iso(order["customer_confirmed_at"]),
        "cancelled_at": iso(order["cancelled_at"]),
        "customer_id": order["customer_id"],
        "customer_name": order["customer_name"],
        "customer_phone": order["phone"],
        "shop_or_clinic_name": order["shop_or_clinic_name"],
        "address": order["address"],
        "items": [
            {
                "item_id": i["item_id"],
                "medicine_id": i["medicine_id"],
                "name": i["name"],
                "pack_size": i["pack_size"],
                "stock_qty": i["stock_qty"],
                "requested_qty": i["requested_qty"],
                "approved_qty": i["approved_qty"],
                "unit_price": money(i["unit_price"]),
                "line_total": money(
                    i["unit_price"] * (i["approved_qty"] if i["approved_qty"] is not None else i["requested_qty"])
                ),
            }
            for i in items
        ],
    }


@app.get("/orders/{order_id}")
async def get_order(order_id: str, _: dict = Depends(current_admin)):
    async with get_pool().acquire() as conn:
        return await load_order(conn, order_id)


class ApproveItem(BaseModel):
    medicine_id: str = Field(min_length=1, max_length=64)
    approved_qty: int = Field(ge=0, le=100000)


class ApproveBody(BaseModel):
    items: list[ApproveItem] = Field(min_length=1, max_length=200)


@app.post("/orders/{order_id}/shop-approve")
async def shop_approve(order_id: str, body: ApproveBody, admin: dict = Depends(current_admin)):
    async with get_pool().acquire() as conn:
        async with conn.transaction():
            status = await conn.fetchval("SELECT status FROM orders WHERE order_id = $1 FOR UPDATE", order_id)
            if status is None:
                raise HTTPException(status_code=404, detail="Order not found")
            if status != "PENDING_SHOP_APPROVAL":
                raise HTTPException(status_code=409, detail=f"Order is {status}, not awaiting shop approval")

            rows = await conn.fetch(
                """
                SELECT i.item_id, i.medicine_id, i.requested_qty, i.unit_price, m.stock_qty, m.name
                FROM order_items i JOIN medicines m ON m.medicine_id = i.medicine_id
                WHERE i.order_id = $1
                FOR UPDATE OF i, m
                """,
                order_id,
            )
            existing = {r["medicine_id"]: r for r in rows}
            if len(existing) != len(rows):
                raise HTTPException(status_code=409, detail="Order has duplicate medicine lines")
            submitted: dict[str, int] = {}
            for item in body.items:
                if item.medicine_id in submitted:
                    raise HTTPException(status_code=422, detail=f"{item.medicine_id} submitted twice")
                submitted[item.medicine_id] = item.approved_qty
            if set(submitted) != set(existing):
                raise HTTPException(status_code=422, detail="Every line item must be submitted exactly once")

            for medicine_id, qty in submitted.items():
                r = existing[medicine_id]
                if qty > r["requested_qty"]:
                    raise HTTPException(status_code=422, detail=f"{r['name']}: approved quantity exceeds requested")
                if qty > r["stock_qty"]:
                    raise HTTPException(status_code=422, detail=f"{r['name']}: only {r['stock_qty']} in stock")
            if sum(submitted.values()) == 0:
                raise HTTPException(status_code=422, detail="Approve at least one unit, or cancel the order")

            total = Decimal("0")
            for medicine_id, qty in submitted.items():
                r = existing[medicine_id]
                await conn.execute("UPDATE order_items SET approved_qty = $1 WHERE item_id = $2", qty, r["item_id"])
                await conn.execute(
                    "UPDATE medicines SET stock_qty = stock_qty - $1 WHERE medicine_id = $2", qty, medicine_id
                )
                total += r["unit_price"] * qty
            await conn.execute(
                """
                UPDATE orders SET status = 'PENDING_CUSTOMER_CONFIRM', total_bill = $1,
                       shop_approved_at = now(), shop_approved_by = $2
                WHERE order_id = $3
                """,
                total, admin["id"], order_id,
            )
        return await load_order(conn, order_id)


@app.post("/orders/{order_id}/customer-confirm")
async def customer_confirm(order_id: str, _: dict = Depends(current_admin)):
    async with get_pool().acquire() as conn:
        async with conn.transaction():
            status = await conn.fetchval("SELECT status FROM orders WHERE order_id = $1 FOR UPDATE", order_id)
            if status is None:
                raise HTTPException(status_code=404, detail="Order not found")
            if status != "PENDING_CUSTOMER_CONFIRM":
                raise HTTPException(status_code=409, detail=f"Order is {status}, not awaiting customer")
            await conn.execute(
                "UPDATE orders SET status = 'CONFIRMED', customer_confirmed_at = now() WHERE order_id = $1",
                order_id,
            )
            await conn.execute(
                "UPDATE call_sessions SET token_used_at = now() "
                "WHERE draft_order_id = $1 AND token_used_at IS NULL",
                order_id,
            )
        return await load_order(conn, order_id)


@app.post("/orders/{order_id}/cancel")
async def cancel_order(order_id: str, _: dict = Depends(current_admin)):
    async with get_pool().acquire() as conn:
        async with conn.transaction():
            status = await conn.fetchval("SELECT status FROM orders WHERE order_id = $1 FOR UPDATE", order_id)
            if status is None:
                raise HTTPException(status_code=404, detail="Order not found")
            if status not in ("PENDING_SHOP_APPROVAL", "PENDING_CUSTOMER_CONFIRM"):
                raise HTTPException(status_code=409, detail=f"Order is {status} and cannot be cancelled")
            if status == "PENDING_CUSTOMER_CONFIRM":
                # Stock was reserved at shop approval; release it.
                await conn.execute(
                    """
                    UPDATE medicines m SET stock_qty = m.stock_qty + r.qty
                    FROM (SELECT medicine_id, sum(approved_qty) AS qty FROM order_items
                          WHERE order_id = $1 AND approved_qty IS NOT NULL GROUP BY medicine_id) r
                    WHERE m.medicine_id = r.medicine_id
                    """,
                    order_id,
                )
            await conn.execute(
                "UPDATE orders SET status = 'CANCELLED', cancelled_at = now() WHERE order_id = $1", order_id
            )
            # A cancelled order's confirmation link must stop working immediately.
            await conn.execute(
                "UPDATE call_sessions SET expires_at = now() "
                "WHERE draft_order_id = $1 AND token_used_at IS NULL AND expires_at > now()",
                order_id,
            )
        return await load_order(conn, order_id)


# ---------- Inventory ----------


@app.get("/inventory")
async def list_inventory(
    q: str | None = Query(default=None, max_length=100),
    low_stock: bool = False,
    _: dict = Depends(current_admin),
):
    rows = await get_pool().fetch(
        """
        SELECT medicine_id, name, pack_size, price, stock_qty, description
        FROM medicines
        WHERE ($1::text IS NULL OR name ILIKE $1 OR medicine_id ILIKE $1)
          AND (NOT $2 OR stock_qty < 10)
        ORDER BY medicine_id
        """,
        search_pattern(q), low_stock,
    )
    return [{**dict(r), "price": money(r["price"])} for r in rows]


# ---------- Customers ----------


@app.get("/customers")
async def list_customers(q: str | None = Query(default=None, max_length=100), _: dict = Depends(current_admin)):
    rows = await get_pool().fetch(
        """
        SELECT customer_id, name, phone, shop_or_clinic_name, address, created_at
        FROM customers
        WHERE ($1::text IS NULL OR name ILIKE $1 OR phone ILIKE $1
               OR shop_or_clinic_name ILIKE $1 OR customer_id ILIKE $1 OR address ILIKE $1)
        ORDER BY created_at DESC
        """,
        search_pattern(q),
    )
    return [{**dict(r), "created_at": iso(r["created_at"])} for r in rows]


# ---------- Call sessions ----------


@app.get("/call-sessions")
async def list_call_sessions(
    q: str | None = Query(default=None, max_length=100), _: dict = Depends(current_admin)
):
    rows = await get_pool().fetch(
        """
        SELECT s.session_id, s.customer_phone, s.draft_order_id, s.call_status,
               CASE WHEN s.token_used_at IS NOT NULL THEN 'USED'
                    WHEN s.expires_at <= now() THEN 'EXPIRED'
                    ELSE 'ACTIVE' END AS token_status,
               s.token_used_at, s.created_at, s.expires_at,
               o.status AS order_status
        FROM call_sessions s
        LEFT JOIN orders o ON o.order_id = s.draft_order_id
        WHERE ($1::text IS NULL OR s.session_id ILIKE $1 OR s.customer_phone ILIKE $1
               OR s.draft_order_id ILIKE $1)
        ORDER BY s.created_at DESC
        LIMIT 500
        """,
        search_pattern(q),
    )
    return [
        {
            **dict(r),
            "token_used_at": iso(r["token_used_at"]),
            "created_at": iso(r["created_at"]),
            "expires_at": iso(r["expires_at"]),
        }
        for r in rows
    ]


_db_init_lock = asyncio.Lock()


# Ensures the asyncpg pool is created on Lambda cold starts
# because Mangum runs with lifespan="off".
@app.middleware("http")
async def ensure_db_pool(request: Request, call_next):
    try:
        get_pool()
    except RuntimeError:
        async with _db_init_lock:
            try:
                get_pool()
            except RuntimeError:
                pool = await init_pool()
                async with pool.acquire() as conn:
                    await apply_schema(conn)
                    await seed(conn)
                    await seed_call_sessions(conn)
    return await call_next(request)


@app.get("/")
async def root():
    return {"service": "harishandcompany-api", "time": datetime.now(timezone.utc).isoformat()}


# AWS Lambda entrypoint
handler = Mangum(app, lifespan="off")
