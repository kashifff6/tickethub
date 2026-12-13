"""SQLite helpers for the Online Ticket Booking System.

Every connection is opened in autocommit mode (isolation_level=None).
Anything that must be all-or-nothing (booking, payment, cancellation)
uses the transaction() helper, which runs BEGIN IMMEDIATE so only one
writer can change seats at a time.
"""
import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta

from werkzeug.security import generate_password_hash

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
DB_DIR = os.path.join(BASE_DIR, "database")
DB_PATH = os.path.join(DB_DIR, "database.db")
ADMIN_LOGIN_ID = "kasscode01@gmail.com"
ADMIN_PASSWORD = "kasscode"

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    first_name  TEXT NOT NULL,
    last_name   TEXT NOT NULL,
    email       TEXT NOT NULL UNIQUE,
    phone       TEXT NOT NULL UNIQUE,
    password    TEXT NOT NULL,
    role        TEXT NOT NULL DEFAULT 'customer' CHECK (role IN ('customer', 'admin')),
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vehicles (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    vehicle_number TEXT NOT NULL UNIQUE,
    vehicle_type   TEXT NOT NULL,
    total_seats    INTEGER NOT NULL CHECK (total_seats > 0)
);

CREATE TABLE IF NOT EXISTS trips (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    source          TEXT NOT NULL,
    destination     TEXT NOT NULL,
    travel_date     TEXT NOT NULL,
    departure_time  TEXT NOT NULL,
    arrival_time    TEXT NOT NULL,
    vehicle_id      INTEGER NOT NULL,
    price           REAL NOT NULL CHECK (price > 0),
    total_seats     INTEGER NOT NULL CHECK (total_seats > 0),
    available_seats INTEGER NOT NULL CHECK (available_seats >= 0),
    status          TEXT NOT NULL DEFAULT 'Scheduled'
                    CHECK (status IN ('Scheduled', 'Completed', 'Cancelled')),
    created_at      TEXT NOT NULL,
    FOREIGN KEY (vehicle_id) REFERENCES vehicles (id)
);

CREATE TABLE IF NOT EXISTS seats (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    trip_id     INTEGER NOT NULL,
    seat_number TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'Available' CHECK (status IN ('Available', 'Booked')),
    UNIQUE (trip_id, seat_number),
    FOREIGN KEY (trip_id) REFERENCES trips (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS bookings (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL,
    trip_id      INTEGER NOT NULL,
    seat_id      INTEGER NOT NULL,
    booking_date TEXT NOT NULL,
    total_amount REAL NOT NULL,
    status       TEXT NOT NULL DEFAULT 'Pending'
                 CHECK (status IN ('Pending', 'Confirmed', 'Cancelled')),
    FOREIGN KEY (user_id) REFERENCES users (id),
    FOREIGN KEY (trip_id) REFERENCES trips (id),
    FOREIGN KEY (seat_id) REFERENCES seats (id)
);

CREATE TABLE IF NOT EXISTS payments (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    booking_id     INTEGER NOT NULL,
    amount         REAL NOT NULL,
    payment_method TEXT NOT NULL CHECK (payment_method IN ('UPI', 'Card', 'Net Banking', 'Cash')),
    payment_date   TEXT NOT NULL,
    transaction_id TEXT NOT NULL UNIQUE,
    status         TEXT NOT NULL DEFAULT 'Paid' CHECK (status IN ('Paid', 'Refunded')),
    FOREIGN KEY (booking_id) REFERENCES bookings (id)
);

CREATE TABLE IF NOT EXISTS notifications (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    message    TEXT NOT NULL,
    created_at TEXT NOT NULL,
    is_read    INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (user_id) REFERENCES users (id)
);

CREATE INDEX IF NOT EXISTS idx_trips_search ON trips (source, destination, travel_date);
CREATE INDEX IF NOT EXISTS idx_bookings_user ON bookings (user_id);
CREATE INDEX IF NOT EXISTS idx_seats_trip ON seats (trip_id);
"""


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def get_db():
    """Open a new connection (autocommit, rows behave like dicts, FKs enforced)."""
    conn = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def query_db(sql, args=(), one=False):
    """Run a SELECT and return all rows (or just the first row when one=True)."""
    conn = get_db()
    try:
        rows = conn.execute(sql, args).fetchall()
    finally:
        conn.close()
    if one:
        return rows[0] if rows else None
    return rows


def execute_db(sql, args=()):
    """Run a single INSERT/UPDATE/DELETE and return the new row id."""
    conn = get_db()
    try:
        cur = conn.execute(sql, args)
        return cur.lastrowid
    finally:
        conn.close()


@contextmanager
def transaction():
    """All-or-nothing block. Takes the write lock immediately (BEGIN IMMEDIATE)."""
    conn = get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def create_seats(conn, trip_id, total_seats):
    """Create seat records 1..total_seats for a trip."""
    conn.executemany(
        "INSERT INTO seats (trip_id, seat_number, status) VALUES (?, ?, 'Available')",
        [(trip_id, str(n)) for n in range(1, total_seats + 1)],
    )


def seed_defaults(conn):
    """Default admin account plus a few sample vehicles and trips."""
    now = now_str()
    conn.execute(
        "INSERT INTO users (first_name, last_name, email, phone, password, role, created_at) "
        "VALUES (?, ?, ?, ?, ?, 'admin', ?)",
        ("System", "Admin", ADMIN_LOGIN_ID, "9000000000",
         generate_password_hash(ADMIN_PASSWORD), now),
    )

    vehicles = [
        ("MH12 AB 1001", "AC Bus", 40),
        ("MH12 CD 2002", "Sleeper Bus", 30),
        ("MH14 EF 3003", "Mini Bus", 20),
    ]
    vehicle_ids = []
    for number, vtype, seats in vehicles:
        cur = conn.execute(
            "INSERT INTO vehicles (vehicle_number, vehicle_type, total_seats) VALUES (?, ?, ?)",
            (number, vtype, seats),
        )
        vehicle_ids.append((cur.lastrowid, seats))

    trips = [
        ("Mumbai", "Pune", 1, "07:00", "10:30", 0, 450),
        ("Pune", "Mumbai", 1, "16:00", "19:30", 0, 450),
        ("Pune", "Nashik", 2, "09:15", "13:00", 1, 380),
        ("Nashik", "Mumbai", 3, "06:30", "10:00", 2, 320),
        ("Mumbai", "Nagpur", 2, "20:00", "08:00", 1, 1200),
    ]
    for source, dest, offset, dep, arr, v_index, price in trips:
        vehicle_id, seats = vehicle_ids[v_index]
        travel_date = (date.today() + timedelta(days=offset)).isoformat()
        cur = conn.execute(
            "INSERT INTO trips (source, destination, travel_date, departure_time, arrival_time, "
            "vehicle_id, price, total_seats, available_seats, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'Scheduled', ?)",
            (source, dest, travel_date, dep, arr, vehicle_id, price, seats, seats, now),
        )
        create_seats(conn, cur.lastrowid, seats)


def init_db():
    """Create the database file and tables if needed; seed data on first run."""
    os.makedirs(DB_DIR, exist_ok=True)
    conn = get_db()
    try:
        conn.executescript(SCHEMA)
        conn.execute("BEGIN IMMEDIATE")
        try:
            admin = conn.execute("SELECT id FROM users WHERE role = 'admin' LIMIT 1").fetchone()
            if admin is None:
                seed_defaults(conn)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
