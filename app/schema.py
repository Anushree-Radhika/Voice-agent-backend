"""Idempotent schema setup and demo seed data for the Harish & Company portal."""

import hashlib
import logging
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import asyncpg

from .auth import hash_password

logger = logging.getLogger("harish.schema")

SCHEMA_STATEMENTS = [
    "CREATE EXTENSION IF NOT EXISTS pg_trgm",
    """
    CREATE TABLE IF NOT EXISTS admins (
        id SERIAL PRIMARY KEY,
        name TEXT NOT NULL,
        email TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL,
        role TEXT NOT NULL DEFAULT 'SHOP_ADMIN',
        is_active BOOLEAN NOT NULL DEFAULT TRUE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS customers (
        customer_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        phone TEXT NOT NULL,
        shop_or_clinic_name TEXT,
        address TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS medicines (
        medicine_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        pack_size TEXT NOT NULL,
        price NUMERIC(10, 2) NOT NULL CHECK (price >= 0),
        stock_qty INTEGER NOT NULL DEFAULT 0 CHECK (stock_qty >= 0),
        description TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS orders (
        order_id TEXT PRIMARY KEY,
        customer_id TEXT NOT NULL REFERENCES customers(customer_id),
        status TEXT NOT NULL CHECK (status IN (
            'PENDING_SHOP_APPROVAL', 'PENDING_CUSTOMER_CONFIRM', 'CONFIRMED', 'CANCELLED'
        )),
        transcript TEXT,
        total_bill NUMERIC(12, 2) NOT NULL DEFAULT 0,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        shop_approved_at TIMESTAMPTZ,
        shop_approved_by INTEGER REFERENCES admins(id),
        customer_confirmed_at TIMESTAMPTZ,
        cancelled_at TIMESTAMPTZ
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS order_items (
        item_id SERIAL PRIMARY KEY,
        order_id TEXT NOT NULL REFERENCES orders(order_id) ON DELETE CASCADE,
        medicine_id TEXT NOT NULL REFERENCES medicines(medicine_id),
        requested_qty INTEGER NOT NULL CHECK (requested_qty > 0),
        approved_qty INTEGER CHECK (approved_qty >= 0),
        unit_price NUMERIC(10, 2) NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS orders_status_idx ON orders (status, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS order_items_order_idx ON order_items (order_id)",
    "CREATE SEQUENCE IF NOT EXISTS order_number_seq START 1001",
    """
    CREATE TABLE IF NOT EXISTS call_sessions (
        session_id TEXT PRIMARY KEY,
        customer_phone TEXT NOT NULL,
        draft_order_id TEXT REFERENCES orders(order_id) ON DELETE SET NULL,
        call_status TEXT NOT NULL CHECK (call_status IN ('ACTIVE', 'COMPLETED', 'DROPPED')),
        token_used_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        expires_at TIMESTAMPTZ NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS call_sessions_created_idx ON call_sessions (created_at DESC)",
    "CREATE INDEX IF NOT EXISTS call_sessions_order_idx ON call_sessions (draft_order_id)",
]

TOKEN_TTL = timedelta(hours=24)

MEDICINES = [
    ("MED-0001", "Actorab D 30mg/20mg Capsule SR", "Strip of 10 capsules", "81.45", 10, "Rabeprazole + Domperidone. Acidity and GERD."),
    ("MED-0002", "Doxinurin 25mg Tablet", "Strip of 10 tablets", "64.20", 4, "Doxofylline. Bronchodilator for asthma and COPD."),
    ("MED-0003", "Dolo 650 Tablet", "Strip of 15 tablets", "33.60", 240, "Paracetamol 650mg. Fever and mild pain."),
    ("MED-0004", "Pan 40 Tablet", "Strip of 15 tablets", "155.00", 86, "Pantoprazole 40mg. Gastric ulcers and acidity."),
    ("MED-0005", "Azithral 500 Tablet", "Strip of 5 tablets", "119.50", 0, "Azithromycin 500mg. Bacterial infections."),
    ("MED-0006", "Augmentin 625 Duo Tablet", "Strip of 10 tablets", "223.50", 32, "Amoxicillin + Clavulanic acid."),
    ("MED-0007", "Telma 40 Tablet", "Strip of 15 tablets", "246.00", 58, "Telmisartan 40mg. Hypertension."),
    ("MED-0008", "Glycomet GP 1 Tablet", "Strip of 15 tablets", "112.80", 7, "Glimepiride + Metformin. Type 2 diabetes."),
    ("MED-0009", "Shelcal 500 Tablet", "Strip of 15 tablets", "126.40", 120, "Calcium + Vitamin D3 supplement."),
    ("MED-0010", "Allegra 120mg Tablet", "Strip of 10 tablets", "218.00", 3, "Fexofenadine. Allergic rhinitis."),
    ("MED-0011", "Montair LC Tablet", "Strip of 10 tablets", "247.50", 44, "Montelukast + Levocetirizine."),
    ("MED-0012", "Ecosprin 75 Tablet", "Strip of 14 tablets", "5.06", 300, "Aspirin 75mg. Antiplatelet."),
    ("MED-0013", "Cetzine 10mg Tablet", "Strip of 10 tablets", "21.30", 0, "Cetirizine. Allergy relief."),
    ("MED-0014", "Becosules Capsule", "Strip of 20 capsules", "48.90", 150, "Vitamin B-complex with Vitamin C."),
    ("MED-0015", "ORS Electral Powder", "Sachet of 21.8g", "22.00", 9, "Oral rehydration salts."),
]

CUSTOMERS = [
    ("CUS-001", "Dr. Ramesh Iyer", "+91 98450 12345", "Iyer Family Clinic", "14, 3rd Cross, Jayanagar 4th Block, Bengaluru 560011", 40),
    ("CUS-002", "Sunita Sharma", "+91 99001 45678", "Sharma Medicals", "Shop 7, MG Road, Indiranagar, Bengaluru 560038", 35),
    ("CUS-003", "Dr. Anil Kulkarni", "+91 98860 77210", "Kulkarni Child Care", "22, 1st Main, Malleshwaram, Bengaluru 560003", 30),
    ("CUS-004", "Mohammed Farooq", "+91 97411 33098", "Farooq Pharma", "88, Commercial Street, Shivajinagar, Bengaluru 560001", 22),
    ("CUS-005", "Lakshmi Narayan", "+91 90080 56712", "Sri Lakshmi Medical Stores", "5, Temple Road, Basavanagudi, Bengaluru 560004", 18),
    ("CUS-006", "Dr. Priya Menon", "+91 96320 81144", "Menon Diabetes Centre", "301, HSR Layout Sector 2, Bengaluru 560102", 12),
    ("CUS-007", "Venkatesh Rao", "+91 94480 22367", "Rao Health Mart", "41, BTM 2nd Stage, Bengaluru 560076", 6),
    ("CUS-008", "Dr. Kavitha Reddy", "+91 98441 90023", "Reddy Polyclinic", "9, Whitefield Main Road, Bengaluru 560066", 2),
]

# (customer_id, status, minutes_ago, transcript, [(medicine_id, requested_qty, approved_qty)])
ORDERS = [
    ("CUS-001", "PENDING_SHOP_APPROVAL", 12,
     "Customer: Hello, Harish and Company? This is Dr. Ramesh from Iyer Clinic.\n"
     "Agent: Yes doctor, please tell me your order.\n"
     "Customer: I need Actorab D, the 30/20 SR capsule, fifteen strips. Dolo 650, twenty strips. And Pan 40, ten strips.\n"
     "Agent: Actorab D fifteen, Dolo 650 twenty, Pan 40 ten. Anything else?\n"
     "Customer: Add five strips of Ecosprin 75 also. That's all.\n"
     "Agent: Noted. The shop will verify stock and send you a confirmation.",
     [("MED-0001", 15, None), ("MED-0003", 20, None), ("MED-0004", 10, None), ("MED-0012", 5, None)]),
    ("CUS-002", "PENDING_SHOP_APPROVAL", 27,
     "Customer: Namaste, Sunita from Sharma Medicals.\n"
     "Agent: Namaste ji, what would you like to order?\n"
     "Customer: Doxinurin 25 tablet, ten strips. Azithral 500, six strips. And Cetzine, twenty strips.\n"
     "Agent: Doxinurin ten, Azithral six, Cetzine twenty. Confirming?\n"
     "Customer: Haan, correct.",
     [("MED-0002", 10, None), ("MED-0005", 6, None), ("MED-0013", 20, None)]),
    ("CUS-006", "PENDING_SHOP_APPROVAL", 48,
     "Customer: Hi, this is Dr. Priya Menon.\n"
     "Agent: Good afternoon doctor.\n"
     "Customer: Glycomet GP 1, twelve strips. Telma 40, eight strips. Shelcal 500, ten strips please.\n"
     "Agent: Got it. Glycomet GP 1 twelve, Telma 40 eight, Shelcal ten.",
     [("MED-0008", 12, None), ("MED-0007", 8, None), ("MED-0009", 10, None)]),
    ("CUS-004", "PENDING_SHOP_APPROVAL", 95,
     "Customer: Farooq from Farooq Pharma speaking.\n"
     "Agent: Yes sir.\n"
     "Customer: Allegra 120, five strips. Montair LC, ten strips. Electral, twenty sachets.\n"
     "Agent: Allegra five, Montair LC ten, Electral twenty. Done.",
     [("MED-0010", 5, None), ("MED-0011", 10, None), ("MED-0015", 20, None)]),
    ("CUS-003", "PENDING_CUSTOMER_CONFIRM", 180,
     "Customer: Kulkarni Child Care here.\n"
     "Agent: Hello doctor.\n"
     "Customer: Dolo 650 thirty strips and Becosules twenty strips.\n"
     "Agent: Noted, Dolo thirty and Becosules twenty.",
     [("MED-0003", 30, 30), ("MED-0014", 20, 20)]),
    ("CUS-005", "PENDING_CUSTOMER_CONFIRM", 240,
     "Customer: Lakshmi from Sri Lakshmi Medicals.\n"
     "Agent: Yes madam.\n"
     "Customer: Augmentin 625 ten strips, Pan 40 fifteen strips.\n"
     "Agent: Augmentin ten, Pan 40 fifteen.",
     [("MED-0006", 10, 8), ("MED-0004", 15, 15)]),
    ("CUS-007", "CONFIRMED", 60,
     "Customer: Venkatesh from Rao Health Mart.\n"
     "Customer: Shelcal ten strips, Ecosprin twenty strips.\n"
     "Agent: Shelcal ten, Ecosprin twenty. Will send for confirmation.",
     [("MED-0009", 10, 10), ("MED-0012", 20, 20)]),
    ("CUS-008", "CONFIRMED", 130,
     "Customer: Reddy Polyclinic, Dr. Kavitha.\n"
     "Customer: Telma 40 ten strips, Montair LC five strips.\n"
     "Agent: Telma ten, Montair five. Noted.",
     [("MED-0007", 10, 10), ("MED-0011", 5, 5)]),
    ("CUS-001", "CONFIRMED", 1500,
     "Customer: Dr. Ramesh again.\n"
     "Customer: Dolo 650 twenty five strips.\n"
     "Agent: Dolo twenty five, noted.",
     [("MED-0003", 25, 25)]),
    ("CUS-002", "CANCELLED", 2900,
     "Customer: Sunita here. Augmentin twenty strips.\n"
     "Agent: Noted.\n"
     "Customer: Actually cancel it, I got it from another distributor.",
     [("MED-0006", 20, None)]),
]


async def apply_schema(conn: asyncpg.Connection) -> None:
    for statement in SCHEMA_STATEMENTS:
        await conn.execute(statement)


async def seed(conn: asyncpg.Connection) -> None:
    admin_email = os.environ.get("ADMIN_SEED_EMAIL", "admin@harishandcompany.in")
    admin_password = os.environ.get("ADMIN_SEED_PASSWORD", "harish@123")
    has_admin = await conn.fetchval("SELECT EXISTS (SELECT 1 FROM admins)")
    if not has_admin:
        await conn.execute(
            "INSERT INTO admins (name, email, password_hash, role) VALUES ($1, $2, $3, $4)",
            "Harish Kumar", admin_email, hash_password(admin_password), "OWNER",
        )
        logger.info("Seeded admin account %s", admin_email)

    has_medicines = await conn.fetchval("SELECT EXISTS (SELECT 1 FROM medicines)")
    if has_medicines:
        return

    now = datetime.now(timezone.utc)
    async with conn.transaction():
        await conn.executemany(
            "INSERT INTO medicines (medicine_id, name, pack_size, price, stock_qty, description) "
            "VALUES ($1, $2, $3, $4, $5, $6)",
            [(m[0], m[1], m[2], Decimal(m[3]), m[4], m[5]) for m in MEDICINES],
        )
        await conn.executemany(
            "INSERT INTO customers (customer_id, name, phone, shop_or_clinic_name, address, created_at) "
            "VALUES ($1, $2, $3, $4, $5, $6)",
            [(c[0], c[1], c[2], c[3], c[4], now - timedelta(days=c[5])) for c in CUSTOMERS],
        )
        prices = {m[0]: Decimal(m[3]) for m in MEDICINES}
        admin_id = await conn.fetchval("SELECT id FROM admins ORDER BY id LIMIT 1")

        for customer_id, status, minutes_ago, transcript, items in reversed(ORDERS):
            created = now - timedelta(minutes=minutes_ago)
            seq = await conn.fetchval("SELECT nextval('order_number_seq')")
            order_id = f"ORD-{seq}"
            approved = status in ("PENDING_CUSTOMER_CONFIRM", "CONFIRMED")
            total = sum(
                prices[mid] * (aq if approved and aq is not None else rq)
                for mid, rq, aq in items
            )
            await conn.execute(
                "INSERT INTO orders (order_id, customer_id, status, transcript, total_bill, created_at, "
                "shop_approved_at, shop_approved_by, customer_confirmed_at, cancelled_at) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)",
                order_id, customer_id, status, transcript, total, created,
                created + timedelta(minutes=6) if approved else None,
                admin_id if approved else None,
                created + timedelta(minutes=25) if status == "CONFIRMED" else None,
                created + timedelta(minutes=10) if status == "CANCELLED" else None,
            )
            await conn.executemany(
                "INSERT INTO order_items (order_id, medicine_id, requested_qty, approved_qty, unit_price) "
                "VALUES ($1, $2, $3, $4, $5)",
                [(order_id, mid, rq, aq, prices[mid]) for mid, rq, aq in items],
            )
    logger.info("Seeded demo inventory, customers and orders")


def _sid(seed_value: str) -> str:
    return "CA" + hashlib.sha1(seed_value.encode()).hexdigest()[:32]


async def seed_call_sessions(conn: asyncpg.Connection) -> None:
    """Backfills one call session per seeded order, plus a live and a dropped call."""
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM call_sessions)"):
        return
    orders = await conn.fetch(
        """
        SELECT o.order_id, o.status, o.created_at, o.customer_confirmed_at, o.cancelled_at, c.phone
        FROM orders o JOIN customers c ON c.customer_id = o.customer_id
        """
    )
    if not orders:
        return
    now = datetime.now(timezone.utc)
    rows = []
    for o in orders:
        started = o["created_at"] - timedelta(minutes=4)
        expires = o["cancelled_at"] if o["status"] == "CANCELLED" else started + TOKEN_TTL
        rows.append(
            (_sid(o["order_id"]), o["phone"], o["order_id"], "COMPLETED",
             o["customer_confirmed_at"], started, expires)
        )
    rows.append((_sid("live-call"), "+91 98860 77210", None, "ACTIVE", None,
                 now - timedelta(minutes=1), now + TOKEN_TTL))
    dropped_at = now - timedelta(minutes=35)
    rows.append((_sid("dropped-call"), "+91 98765 40021", None, "DROPPED", None,
                 dropped_at, dropped_at + TOKEN_TTL))
    await conn.executemany(
        "INSERT INTO call_sessions (session_id, customer_phone, draft_order_id, call_status, "
        "token_used_at, created_at, expires_at) VALUES ($1, $2, $3, $4, $5, $6, $7)",
        rows,
    )
    logger.info("Seeded %d call sessions", len(rows))
