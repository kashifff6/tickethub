"""Online Ticket Booking Management System - Flask application.

All routes and business logic live in this file. Database helpers are in db.py.
"""
import hmac
import os
import re
import secrets
import sqlite3
import uuid
from datetime import date, datetime
from functools import wraps

from flask import Flask, flash, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from db import create_seats, execute_db, init_db, now_str, query_db, transaction

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-key-change-this-in-production")

PAYMENT_METHODS = ["UPI", "Card", "Net Banking", "Cash"]
BANKS = ["State Bank of India", "HDFC Bank", "ICICI Bank", "Axis Bank", "Kotak Mahindra Bank"]
VEHICLE_TYPES = ["Bus", "AC Bus", "Sleeper Bus", "Mini Bus", "Van"]
TRIP_STATUSES = ["Scheduled", "Completed", "Cancelled"]

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_RE = re.compile(r"^\d{10}$")
UPI_RE = re.compile(r"^[\w.\-]{2,}@[A-Za-z]{2,}$")
EXPIRY_RE = re.compile(r"^(0[1-9]|1[0-2])/(\d{2})$")

# Create tables (and the default admin + sample data on first run).
init_db()


# ---------------------------------------------------------------------------
# Template helpers
# ---------------------------------------------------------------------------
@app.template_filter("money")
def money_filter(value):
    try:
        return "\u20b9{:,.2f}".format(float(value or 0))
    except (TypeError, ValueError):
        return value


@app.template_filter("fdate")
def fdate_filter(value):
    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%d %b %Y")
    except (TypeError, ValueError):
        return value


@app.template_filter("ftime")
def ftime_filter(value):
    try:
        return datetime.strptime(value, "%H:%M").strftime("%I:%M %p")
    except (TypeError, ValueError):
        return value


@app.template_filter("fdatetime")
def fdatetime_filter(value):
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").strftime("%d %b %Y, %I:%M %p")
    except (TypeError, ValueError):
        return value


def get_csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_hex(16)
    return session["csrf_token"]


app.jinja_env.globals["csrf_token"] = get_csrf_token


@app.before_request
def protect_from_csrf():
    """Every POST form must carry the token stored in the session."""
    if request.method == "POST":
        sent = request.form.get("csrf_token", "")
        expected = session.get("csrf_token", "")
        if not expected or not hmac.compare_digest(sent, expected):
            flash("Your session expired or the form was invalid. Please try again.", "danger")
            return redirect(request.referrer or url_for("index"))


@app.errorhandler(404)
def page_not_found(error):
    flash("That page does not exist.", "warning")
    return redirect(url_for("index"))


@app.errorhandler(500)
def server_error(error):
    flash("Something went wrong. Please try again.", "danger")
    return redirect(url_for("index"))


# ---------------------------------------------------------------------------
# Access control
# ---------------------------------------------------------------------------
def dashboard_endpoint(role):
    return "admin_dashboard" if role == "admin" else "customer_dashboard"


def role_required(role=None):
    """Require a logged-in user; optionally require a specific role."""
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if "user_id" not in session:
                flash("Please log in to continue.", "warning")
                target = request.full_path if request.method == "GET" else None
                return redirect(url_for("login", next=target))
            if role and session.get("role") != role:
                flash("You do not have access to that page.", "danger")
                return redirect(url_for(dashboard_endpoint(session.get("role"))))
            return view(*args, **kwargs)
        return wrapped
    return decorator


login_required = role_required()
customer_required = role_required("customer")
admin_required = role_required("admin")


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------
def valid_date(text):
    try:
        datetime.strptime(text, "%Y-%m-%d")
        return True
    except (TypeError, ValueError):
        return False


def valid_time(text):
    try:
        datetime.strptime(text, "%H:%M")
        return True
    except (TypeError, ValueError):
        return False


def notify(conn, user_id, message):
    conn.execute(
        "INSERT INTO notifications (user_id, message, created_at, is_read) VALUES (?, ?, ?, 0)",
        (user_id, message, now_str()),
    )


def cancel_booking_tx(conn, booking, reason="cancelled"):
    """Cancel a booking inside an open transaction.

    A Confirmed booking owns a Booked seat, so the seat is released, the trip's
    available_seats goes up by one and the payment is marked Refunded.
    A Pending booking never held a seat, so only its status changes.
    Returns True if something was cancelled.
    """
    if booking["status"] == "Cancelled":
        return False
    conn.execute("UPDATE bookings SET status = 'Cancelled' WHERE id = ?", (booking["id"],))
    if booking["status"] == "Confirmed":
        conn.execute("UPDATE seats SET status = 'Available' WHERE id = ?", (booking["seat_id"],))
        conn.execute(
            "UPDATE trips SET available_seats = available_seats + 1 "
            "WHERE id = ? AND available_seats < total_seats",
            (booking["trip_id"],),
        )
        conn.execute(
            "UPDATE payments SET status = 'Refunded' WHERE booking_id = ? AND status = 'Paid'",
            (booking["id"],),
        )
    notify(conn, booking["user_id"], "Booking #%d was %s." % (booking["id"], reason))
    return True


def get_bookable_trip(trip_id):
    """A trip a customer may still book: scheduled and not in the past."""
    return query_db(
        "SELECT t.*, v.vehicle_number, v.vehicle_type FROM trips t "
        "JOIN vehicles v ON v.id = t.vehicle_id "
        "WHERE t.id = ? AND t.status = 'Scheduled' AND t.travel_date >= ?",
        (trip_id, date.today().isoformat()),
        one=True,
    )


BOOKING_LIST_SQL = (
    "SELECT b.id, b.user_id, b.trip_id, b.booking_date, b.total_amount, b.status, "
    "t.source, t.destination, t.travel_date, t.departure_time, "
    "s.seat_number, p.status AS payment_status, p.payment_method, "
    "u.first_name, u.last_name, u.email "
    "FROM bookings b "
    "JOIN trips t ON t.id = b.trip_id "
    "JOIN seats s ON s.id = b.seat_id "
    "JOIN users u ON u.id = b.user_id "
    "LEFT JOIN payments p ON p.booking_id = b.id "
)


# ---------------------------------------------------------------------------
# Public pages and authentication
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    return render_template("index.html")


@app.route("/register", methods=["GET", "POST"])
def register():
    if "user_id" in session:
        return redirect(url_for(dashboard_endpoint(session.get("role"))))

    if request.method == "POST":
        first_name = request.form.get("first_name", "").strip()
        last_name = request.form.get("last_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        phone = request.form.get("phone", "").strip()
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")

        errors = []
        if not first_name or not last_name:
            errors.append("First name and last name are required.")
        if not EMAIL_RE.match(email):
            errors.append("Enter a valid email address.")
        if not PHONE_RE.match(phone):
            errors.append("Phone number must be exactly 10 digits.")
        if len(password) < 6:
            errors.append("Password must be at least 6 characters.")
        if password != confirm:
            errors.append("Passwords do not match.")
        if not errors:
            existing = query_db(
                "SELECT email, phone FROM users WHERE email = ? OR phone = ?",
                (email, phone),
            )
            for row in existing:
                if row["email"] == email:
                    errors.append("An account with this email already exists.")
                if row["phone"] == phone:
                    errors.append("An account with this phone number already exists.")
            errors = list(dict.fromkeys(errors))

        if not errors:
            try:
                execute_db(
                    "INSERT INTO users (first_name, last_name, email, phone, password, role, created_at) "
                    "VALUES (?, ?, ?, ?, ?, 'customer', ?)",
                    (first_name, last_name, email, phone, generate_password_hash(password), now_str()),
                )
            except sqlite3.IntegrityError:
                errors.append("That email or phone number is already registered.")
            else:
                flash("Account created. You can log in now.", "success")
                return redirect(url_for("login"))

        for message in errors:
            flash(message, "danger")
        return render_template("auth/register.html", form=request.form)

    return render_template("auth/register.html", form={})


@app.route("/login", methods=["GET", "POST"])
def login():
    if "user_id" in session:
        return redirect(url_for(dashboard_endpoint(session.get("role"))))

    next_url = request.values.get("next", "")
    if not (next_url.startswith("/") and not next_url.startswith("//")):
        next_url = ""

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = query_db("SELECT * FROM users WHERE email = ?", (email,), one=True)

        if user and check_password_hash(user["password"], password):
            session.clear()
            session["user_id"] = user["id"]
            session["role"] = user["role"]
            session["name"] = user["first_name"]
            flash("Welcome back, %s!" % user["first_name"], "success")
            if next_url and user["role"] == "customer":
                return redirect(next_url)
            return redirect(url_for(dashboard_endpoint(user["role"])))

        flash("Incorrect email or password.", "danger")
        return render_template("auth/login.html", email=email, next_url=next_url)

    return render_template("auth/login.html", email="", next_url=next_url)


@app.route("/logout")
def logout():
    session.clear()
    flash("You have been logged out.", "info")
    return redirect(url_for("index"))


# ---------------------------------------------------------------------------
# Customer: dashboard, search, trips, seats
# ---------------------------------------------------------------------------
@app.route("/customer/dashboard")
@customer_required
def customer_dashboard():
    user_id = session["user_id"]
    user = query_db("SELECT * FROM users WHERE id = ?", (user_id,), one=True)
    recent = query_db(
        BOOKING_LIST_SQL + "WHERE b.user_id = ? ORDER BY b.id DESC LIMIT 5", (user_id,)
    )
    counts = query_db(
        "SELECT status, COUNT(*) AS n FROM bookings WHERE user_id = ? GROUP BY status",
        (user_id,),
    )
    stats = {"Pending": 0, "Confirmed": 0, "Cancelled": 0}
    for row in counts:
        stats[row["status"]] = row["n"]
    notifications = query_db(
        "SELECT * FROM notifications WHERE user_id = ? ORDER BY id DESC LIMIT 5", (user_id,)
    )
    execute_db("UPDATE notifications SET is_read = 1 WHERE user_id = ? AND is_read = 0", (user_id,))
    return render_template(
        "customer/dashboard.html",
        user=user, recent=recent, stats=stats, notifications=notifications,
    )


@app.route("/search")
@customer_required
def search():
    source = request.args.get("source", "").strip()
    destination = request.args.get("destination", "").strip()
    travel_date = request.args.get("travel_date", "").strip()
    searched = any(request.args.get(k) is not None for k in ("source", "destination", "travel_date"))

    sql = (
        "SELECT t.*, v.vehicle_number, v.vehicle_type FROM trips t "
        "JOIN vehicles v ON v.id = t.vehicle_id "
        "WHERE t.status = 'Scheduled' AND t.available_seats > 0 AND t.travel_date >= ?"
    )
    args = [date.today().isoformat()]
    if source:
        sql += " AND t.source LIKE ?"
        args.append("%" + source + "%")
    if destination:
        sql += " AND t.destination LIKE ?"
        args.append("%" + destination + "%")
    if travel_date:
        if valid_date(travel_date):
            sql += " AND t.travel_date = ?"
            args.append(travel_date)
        else:
            flash("Enter a valid travel date.", "warning")
            travel_date = ""
    sql += " ORDER BY t.travel_date, t.departure_time"

    trips = query_db(sql, args)
    return render_template(
        "customer/search.html",
        trips=trips, source=source, destination=destination,
        travel_date=travel_date, searched=searched, today=date.today().isoformat(),
    )


@app.route("/trip/<int:trip_id>")
@customer_required
def trip_details(trip_id):
    trip = get_bookable_trip(trip_id)
    if not trip:
        flash("That trip is not available for booking.", "warning")
        return redirect(url_for("search"))
    return render_template("customer/trip_details.html", trip=trip)


@app.route("/trip/<int:trip_id>/seats")
@customer_required
def seat_selection(trip_id):
    trip = get_bookable_trip(trip_id)
    if not trip:
        flash("That trip is not available for booking.", "warning")
        return redirect(url_for("search"))
    seats = query_db("SELECT * FROM seats WHERE trip_id = ? ORDER BY id", (trip_id,))
    return render_template("customer/seat_selection.html", trip=trip, seats=seats)


# ---------------------------------------------------------------------------
# Customer: booking and payment
# ---------------------------------------------------------------------------
@app.route("/trip/<int:trip_id>/book", methods=["GET", "POST"])
@customer_required
def booking(trip_id):
    trip = get_bookable_trip(trip_id)
    if not trip:
        flash("That trip is not available for booking.", "warning")
        return redirect(url_for("search"))

    seat_id = request.values.get("seat_id", type=int)
    if not seat_id:
        flash("Please select a seat first.", "warning")
        return redirect(url_for("seat_selection", trip_id=trip_id))

    seat = query_db("SELECT * FROM seats WHERE id = ? AND trip_id = ?", (seat_id, trip_id), one=True)
    if not seat or seat["status"] != "Available":
        flash("That seat is no longer available. Please choose another one.", "warning")
        return redirect(url_for("seat_selection", trip_id=trip_id))

    if request.method == "POST":
        booking_id = None
        with transaction() as conn:
            # Re-check inside the transaction so two people cannot take one seat.
            row = conn.execute(
                "SELECT status FROM seats WHERE id = ? AND trip_id = ?", (seat_id, trip_id)
            ).fetchone()
            if row and row["status"] == "Available":
                existing = conn.execute(
                    "SELECT id FROM bookings WHERE user_id = ? AND seat_id = ? AND status = 'Pending'",
                    (session["user_id"], seat_id),
                ).fetchone()
                if existing:
                    booking_id = existing["id"]
                else:
                    cur = conn.execute(
                        "INSERT INTO bookings (user_id, trip_id, seat_id, booking_date, total_amount, status) "
                        "VALUES (?, ?, ?, ?, ?, 'Pending')",
                        (session["user_id"], trip_id, seat_id, now_str(), trip["price"]),
                    )
                    booking_id = cur.lastrowid
        if booking_id is None:
            flash("That seat was just taken. Please choose another one.", "warning")
            return redirect(url_for("seat_selection", trip_id=trip_id))
        return redirect(url_for("payment", booking_id=booking_id))

    return render_template("customer/booking.html", trip=trip, seat=seat)


@app.route("/payment/<int:booking_id>", methods=["GET", "POST"])
@customer_required
def payment(booking_id):
    row = query_db(
        BOOKING_LIST_SQL + "WHERE b.id = ? AND b.user_id = ?", (booking_id, session["user_id"]), one=True
    )
    if not row:
        flash("Booking not found.", "danger")
        return redirect(url_for("booking_history"))
    if row["status"] == "Confirmed":
        return redirect(url_for("ticket", booking_id=booking_id))
    if row["status"] == "Cancelled":
        flash("This booking was cancelled.", "warning")
        return redirect(url_for("booking_history"))

    if request.method == "POST":
        method = request.form.get("payment_method", "")
        errors = []
        if method not in PAYMENT_METHODS:
            errors.append("Choose a payment method.")
        elif method == "UPI":
            if not UPI_RE.match(request.form.get("upi_id", "").strip()):
                errors.append("Enter a valid UPI ID, for example name@bank.")
        elif method == "Card":
            number = re.sub(r"\s+", "", request.form.get("card_number", ""))
            if not re.fullmatch(r"\d{16}", number):
                errors.append("Card number must be 16 digits.")
            if not request.form.get("card_name", "").strip():
                errors.append("Enter the name on the card.")
            match = EXPIRY_RE.match(request.form.get("card_expiry", "").strip())
            if not match:
                errors.append("Card expiry must look like MM/YY.")
            else:
                year, month = 2000 + int(match.group(2)), int(match.group(1))
                if (year, month) < (date.today().year, date.today().month):
                    errors.append("This card has expired.")
            if not re.fullmatch(r"\d{3}", request.form.get("card_cvv", "").strip()):
                errors.append("CVV must be 3 digits.")
        elif method == "Net Banking":
            if request.form.get("bank", "") not in BANKS:
                errors.append("Choose your bank.")

        if errors:
            for message in errors:
                flash(message, "danger")
            return render_template("customer/payment.html", b=row, methods=PAYMENT_METHODS,
                                   banks=BANKS, form=request.form)

        outcome = "invalid"
        with transaction() as conn:
            current = conn.execute(
                "SELECT * FROM bookings WHERE id = ? AND user_id = ?", (booking_id, session["user_id"])
            ).fetchone()
            if current and current["status"] == "Pending":
                trip = conn.execute("SELECT status FROM trips WHERE id = ?", (current["trip_id"],)).fetchone()
                # Only succeeds if the seat is still Available.
                taken = conn.execute(
                    "UPDATE seats SET status = 'Booked' WHERE id = ? AND status = 'Available'",
                    (current["seat_id"],),
                ).rowcount
                if taken == 1 and trip["status"] == "Scheduled":
                    transaction_id = "TXN" + datetime.now().strftime("%y%m%d") + uuid.uuid4().hex[:8].upper()
                    conn.execute(
                        "INSERT INTO payments (booking_id, amount, payment_method, payment_date, "
                        "transaction_id, status) VALUES (?, ?, ?, ?, ?, 'Paid')",
                        (booking_id, current["total_amount"], method, now_str(), transaction_id),
                    )
                    conn.execute("UPDATE bookings SET status = 'Confirmed' WHERE id = ?", (booking_id,))
                    conn.execute(
                        "UPDATE trips SET available_seats = available_seats - 1 "
                        "WHERE id = ? AND available_seats > 0",
                        (current["trip_id"],),
                    )
                    notify(conn, session["user_id"],
                           "Booking #%d confirmed. Payment received (%s)." % (booking_id, transaction_id))
                    outcome = "ok"
                else:
                    if taken == 1:  # trip not bookable: undo the seat change
                        conn.execute("UPDATE seats SET status = 'Available' WHERE id = ?", (current["seat_id"],))
                    conn.execute("UPDATE bookings SET status = 'Cancelled' WHERE id = ?", (booking_id,))
                    notify(conn, session["user_id"],
                           "Booking #%d was cancelled because the seat is no longer available." % booking_id)
                    outcome = "unavailable"

        if outcome == "ok":
            flash("Payment successful. Your booking is confirmed!", "success")
            return redirect(url_for("ticket", booking_id=booking_id))
        if outcome == "unavailable":
            flash("Sorry, that seat was booked by someone else. No payment was taken.", "danger")
            return redirect(url_for("search"))
        flash("This booking can no longer be paid for.", "warning")
        return redirect(url_for("booking_history"))

    return render_template("customer/payment.html", b=row, methods=PAYMENT_METHODS, banks=BANKS, form={})


@app.route("/bookings")
@customer_required
def booking_history():
    bookings = query_db(
        BOOKING_LIST_SQL + "WHERE b.user_id = ? ORDER BY b.id DESC", (session["user_id"],)
    )
    return render_template("customer/booking_history.html", bookings=bookings, today=date.today().isoformat())


@app.route("/booking/<int:booking_id>/cancel", methods=["POST"])
@customer_required
def cancel_booking(booking_id):
    result = "missing"
    with transaction() as conn:
        row = conn.execute(
            "SELECT b.*, t.travel_date FROM bookings b JOIN trips t ON t.id = b.trip_id "
            "WHERE b.id = ? AND b.user_id = ?",
            (booking_id, session["user_id"]),
        ).fetchone()
        if row:
            if row["status"] == "Cancelled":
                result = "already"
            elif row["status"] == "Confirmed" and row["travel_date"] < date.today().isoformat():
                result = "past"
            else:
                cancel_booking_tx(conn, row, "cancelled by you")
                result = "ok"
    messages = {
        "ok": ("Booking cancelled. Your seat has been released.", "success"),
        "already": ("That booking is already cancelled.", "info"),
        "past": ("Trips that already happened cannot be cancelled.", "warning"),
        "missing": ("Booking not found.", "danger"),
    }
    flash(*messages[result])
    return redirect(url_for("booking_history"))


@app.route("/ticket/<int:booking_id>")
@login_required
def ticket(booking_id):
    sql = (
        "SELECT b.id, b.user_id, b.booking_date, b.total_amount, b.status, "
        "u.first_name, u.last_name, u.email, u.phone, "
        "t.source, t.destination, t.travel_date, t.departure_time, t.arrival_time, "
        "v.vehicle_number, v.vehicle_type, s.seat_number, "
        "p.payment_method, p.transaction_id, p.payment_date, p.status AS payment_status "
        "FROM bookings b "
        "JOIN users u ON u.id = b.user_id "
        "JOIN trips t ON t.id = b.trip_id "
        "JOIN vehicles v ON v.id = t.vehicle_id "
        "JOIN seats s ON s.id = b.seat_id "
        "LEFT JOIN payments p ON p.booking_id = b.id "
        "WHERE b.id = ?"
    )
    row = query_db(sql, (booking_id,), one=True)
    if not row or (session["role"] != "admin" and row["user_id"] != session["user_id"]):
        flash("Ticket not found.", "danger")
        return redirect(url_for(dashboard_endpoint(session["role"])))
    if row["status"] == "Pending":
        flash("Complete the payment to get your ticket.", "info")
        if session["role"] == "customer":
            return redirect(url_for("payment", booking_id=booking_id))
    return render_template("customer/ticket.html", t=row)


@app.route("/profile", methods=["GET", "POST"])
@customer_required
def profile():
    user = query_db("SELECT * FROM users WHERE id = ?", (session["user_id"],), one=True)

    if request.method == "POST":
        first_name = request.form.get("first_name", "").strip()
        last_name = request.form.get("last_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        phone = request.form.get("phone", "").strip()
        current_password = request.form.get("current_password", "")
        new_password = request.form.get("new_password", "")

        errors = []
        if not first_name or not last_name:
            errors.append("First name and last name are required.")
        if not EMAIL_RE.match(email):
            errors.append("Enter a valid email address.")
        if not PHONE_RE.match(phone):
            errors.append("Phone number must be exactly 10 digits.")
        if query_db("SELECT id FROM users WHERE email = ? AND id != ?", (email, user["id"]), one=True):
            errors.append("Another account already uses this email.")
        if query_db("SELECT id FROM users WHERE phone = ? AND id != ?", (phone, user["id"]), one=True):
            errors.append("Another account already uses this phone number.")

        new_hash = user["password"]
        if new_password or current_password:
            if not check_password_hash(user["password"], current_password):
                errors.append("Current password is incorrect.")
            elif len(new_password) < 6:
                errors.append("New password must be at least 6 characters.")
            else:
                new_hash = generate_password_hash(new_password)

        if errors:
            for message in errors:
                flash(message, "danger")
            return render_template("customer/profile.html", user=user, form=request.form)

        try:
            execute_db(
                "UPDATE users SET first_name = ?, last_name = ?, email = ?, phone = ?, password = ? WHERE id = ?",
                (first_name, last_name, email, phone, new_hash, user["id"]),
            )
        except sqlite3.IntegrityError:
            flash("That email or phone number is already in use.", "danger")
            return render_template("customer/profile.html", user=user, form=request.form)
        session["name"] = first_name
        flash("Profile updated.", "success")
        return redirect(url_for("profile"))

    return render_template("customer/profile.html", user=user, form=user)


# ---------------------------------------------------------------------------
# Admin: dashboard and reports
# ---------------------------------------------------------------------------
def scalar(sql, args=()):
    row = query_db(sql, args, one=True)
    return row[0] if row and row[0] is not None else 0


@app.route("/admin/dashboard")
@admin_required
def admin_dashboard():
    stats = {
        "customers": scalar("SELECT COUNT(*) FROM users WHERE role = 'customer'"),
        "trips": scalar("SELECT COUNT(*) FROM trips"),
        "vehicles": scalar("SELECT COUNT(*) FROM vehicles"),
        "bookings": scalar("SELECT COUNT(*) FROM bookings"),
        "confirmed": scalar("SELECT COUNT(*) FROM bookings WHERE status = 'Confirmed'"),
        "cancelled": scalar("SELECT COUNT(*) FROM bookings WHERE status = 'Cancelled'"),
        "revenue": scalar("SELECT SUM(amount) FROM payments WHERE status = 'Paid'"),
    }
    recent = query_db(BOOKING_LIST_SQL + "ORDER BY b.id DESC LIMIT 5")
    return render_template("admin/dashboard.html", stats=stats, recent=recent)


@app.route("/admin/reports")
@admin_required
def admin_reports():
    stats = {
        "bookings": scalar("SELECT COUNT(*) FROM bookings"),
        "confirmed": scalar("SELECT COUNT(*) FROM bookings WHERE status = 'Confirmed'"),
        "cancelled": scalar("SELECT COUNT(*) FROM bookings WHERE status = 'Cancelled'"),
        "revenue": scalar("SELECT SUM(amount) FROM payments WHERE status = 'Paid'"),
    }
    methods = query_db(
        "SELECT payment_method, COUNT(*) AS payments, SUM(amount) AS total FROM payments "
        "WHERE status = 'Paid' GROUP BY payment_method ORDER BY total DESC"
    )
    routes = query_db(
        "SELECT t.source, t.destination, COUNT(*) AS bookings, SUM(b.total_amount) AS revenue "
        "FROM bookings b JOIN trips t ON t.id = b.trip_id WHERE b.status = 'Confirmed' "
        "GROUP BY t.source, t.destination ORDER BY bookings DESC, revenue DESC LIMIT 5"
    )
    recent = query_db(BOOKING_LIST_SQL + "ORDER BY b.id DESC LIMIT 10")
    return render_template("admin/reports.html", stats=stats, methods=methods, routes=routes, recent=recent)


# ---------------------------------------------------------------------------
# Admin: trips
# ---------------------------------------------------------------------------
def parse_trip_form(form, require_seats):
    """Validate the add/edit trip form. Returns (clean_data, errors, vehicle_row)."""
    data = {
        "source": form.get("source", "").strip(),
        "destination": form.get("destination", "").strip(),
        "travel_date": form.get("travel_date", "").strip(),
        "departure_time": form.get("departure_time", "").strip(),
        "arrival_time": form.get("arrival_time", "").strip(),
        "vehicle_id": form.get("vehicle_id", type=int),
        "status": form.get("status", "Scheduled").strip(),
    }
    errors = []
    if not data["source"] or not data["destination"]:
        errors.append("Source and destination are required.")
    elif data["source"].lower() == data["destination"].lower():
        errors.append("Source and destination must be different.")
    if not valid_date(data["travel_date"]):
        errors.append("Enter a valid travel date.")
    if not valid_time(data["departure_time"]) or not valid_time(data["arrival_time"]):
        errors.append("Enter valid departure and arrival times.")
    if data["status"] not in TRIP_STATUSES:
        errors.append("Choose a valid status.")

    vehicle = None
    if data["vehicle_id"]:
        vehicle = query_db("SELECT * FROM vehicles WHERE id = ?", (data["vehicle_id"],), one=True)
    if vehicle is None:
        errors.append("Choose a vehicle.")

    try:
        data["price"] = float(form.get("price", ""))
        if data["price"] <= 0:
            raise ValueError
    except ValueError:
        errors.append("Price must be a number greater than zero.")
        data["price"] = None

    data["total_seats"] = None
    if require_seats:
        try:
            data["total_seats"] = int(form.get("total_seats", ""))
            if data["total_seats"] < 1:
                raise ValueError
        except ValueError:
            errors.append("Total seats must be a whole number of at least 1.")
        else:
            if vehicle is not None and data["total_seats"] > vehicle["total_seats"]:
                errors.append("This vehicle only has %d seats." % vehicle["total_seats"])
    return data, errors, vehicle


@app.route("/admin/trips")
@admin_required
def admin_trips():
    trips = query_db(
        "SELECT t.*, v.vehicle_number, "
        "(SELECT COUNT(*) FROM bookings b WHERE b.trip_id = t.id AND b.status != 'Cancelled') AS active_bookings "
        "FROM trips t JOIN vehicles v ON v.id = t.vehicle_id "
        "ORDER BY t.id ASC"
    )
    return render_template("admin/trips.html", trips=trips)


@app.route("/admin/trips/add", methods=["GET", "POST"])
@admin_required
def add_trip():
    vehicles = query_db("SELECT * FROM vehicles ORDER BY vehicle_number")
    if request.method == "POST":
        data, errors, vehicle = parse_trip_form(request.form, require_seats=True)
        if not errors:
            with transaction() as conn:
                cur = conn.execute(
                    "INSERT INTO trips (source, destination, travel_date, departure_time, arrival_time, "
                    "vehicle_id, price, total_seats, available_seats, status, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (data["source"], data["destination"], data["travel_date"], data["departure_time"],
                     data["arrival_time"], data["vehicle_id"], data["price"], data["total_seats"],
                     data["total_seats"], data["status"], now_str()),
                )
                create_seats(conn, cur.lastrowid, data["total_seats"])
            flash("Trip added with %d seats." % data["total_seats"], "success")
            return redirect(url_for("admin_trips"))
        for message in errors:
            flash(message, "danger")
        return render_template("admin/add_trip.html", vehicles=vehicles, statuses=TRIP_STATUSES,
                               form=request.form, today=date.today().isoformat())
    return render_template("admin/add_trip.html", vehicles=vehicles, statuses=TRIP_STATUSES,
                           form={"status": "Scheduled"}, today=date.today().isoformat())


@app.route("/admin/trips/<int:trip_id>/edit", methods=["GET", "POST"])
@admin_required
def edit_trip(trip_id):
    trip = query_db("SELECT * FROM trips WHERE id = ?", (trip_id,), one=True)
    if not trip:
        flash("Trip not found.", "danger")
        return redirect(url_for("admin_trips"))
    vehicles = query_db("SELECT * FROM vehicles ORDER BY vehicle_number")

    if request.method == "POST":
        data, errors, vehicle = parse_trip_form(request.form, require_seats=False)
        if vehicle is not None and vehicle["total_seats"] < trip["total_seats"]:
            errors.append("This vehicle has fewer seats (%d) than the trip (%d)."
                          % (vehicle["total_seats"], trip["total_seats"]))
        if errors:
            for message in errors:
                flash(message, "danger")
            return render_template("admin/edit_trip.html", trip=trip, vehicles=vehicles,
                                   statuses=TRIP_STATUSES, form=request.form)

        cancelled_count = 0
        with transaction() as conn:
            conn.execute(
                "UPDATE trips SET source = ?, destination = ?, travel_date = ?, departure_time = ?, "
                "arrival_time = ?, vehicle_id = ?, price = ?, status = ? WHERE id = ?",
                (data["source"], data["destination"], data["travel_date"], data["departure_time"],
                 data["arrival_time"], data["vehicle_id"], data["price"], data["status"], trip_id),
            )
            # Cancelling a trip cancels its open bookings and releases the seats.
            if data["status"] == "Cancelled" and trip["status"] != "Cancelled":
                open_bookings = conn.execute(
                    "SELECT * FROM bookings WHERE trip_id = ? AND status != 'Cancelled'", (trip_id,)
                ).fetchall()
                for b in open_bookings:
                    if cancel_booking_tx(conn, b, "cancelled because the trip was cancelled"):
                        cancelled_count += 1
        message = "Trip updated."
        if cancelled_count:
            message += " %d booking(s) were cancelled and refunded." % cancelled_count
        flash(message, "success")
        return redirect(url_for("admin_trips"))

    return render_template("admin/edit_trip.html", trip=trip, vehicles=vehicles,
                           statuses=TRIP_STATUSES, form=trip)


@app.route("/admin/trips/<int:trip_id>/delete", methods=["POST"])
@admin_required
def delete_trip(trip_id):
    result = "missing"
    with transaction() as conn:
        trip = conn.execute("SELECT id FROM trips WHERE id = ?", (trip_id,)).fetchone()
        if trip:
            used = conn.execute("SELECT COUNT(*) FROM bookings WHERE trip_id = ?", (trip_id,)).fetchone()[0]
            if used:
                result = "used"
            else:
                conn.execute("DELETE FROM seats WHERE trip_id = ?", (trip_id,))
                conn.execute("DELETE FROM trips WHERE id = ?", (trip_id,))
                result = "ok"
    messages = {
        "ok": ("Trip deleted.", "success"),
        "used": ("This trip has bookings, so it cannot be deleted. Set its status to Cancelled instead.", "warning"),
        "missing": ("Trip not found.", "danger"),
    }
    flash(*messages[result])
    return redirect(url_for("admin_trips"))


# ---------------------------------------------------------------------------
# Admin: vehicles
# ---------------------------------------------------------------------------
@app.route("/admin/vehicles")
@admin_required
def admin_vehicles():
    vehicles = query_db(
        "SELECT v.*, (SELECT COUNT(*) FROM trips t WHERE t.vehicle_id = v.id) AS trip_count "
        "FROM vehicles v ORDER BY v.vehicle_number"
    )
    return render_template("admin/vehicles.html", vehicles=vehicles, vehicle_types=VEHICLE_TYPES)


@app.route("/admin/vehicles/add", methods=["POST"])
@admin_required
def add_vehicle():
    number = request.form.get("vehicle_number", "").strip().upper()
    vtype = request.form.get("vehicle_type", "").strip()
    seats = request.form.get("total_seats", type=int)

    if not number or vtype not in VEHICLE_TYPES or not seats or not (1 <= seats <= 100):
        flash("Enter a vehicle number, pick a type and give 1 to 100 seats.", "danger")
    else:
        try:
            execute_db(
                "INSERT INTO vehicles (vehicle_number, vehicle_type, total_seats) VALUES (?, ?, ?)",
                (number, vtype, seats),
            )
            flash("Vehicle %s added." % number, "success")
        except sqlite3.IntegrityError:
            flash("A vehicle with number %s already exists." % number, "danger")
    return redirect(url_for("admin_vehicles"))


@app.route("/admin/vehicles/<int:vehicle_id>/delete", methods=["POST"])
@admin_required
def delete_vehicle(vehicle_id):
    used = scalar("SELECT COUNT(*) FROM trips WHERE vehicle_id = ?", (vehicle_id,))
    if used:
        flash("This vehicle is used by %d trip(s), so it cannot be deleted." % used, "warning")
    else:
        execute_db("DELETE FROM vehicles WHERE id = ?", (vehicle_id,))
        flash("Vehicle deleted.", "success")
    return redirect(url_for("admin_vehicles"))


# ---------------------------------------------------------------------------
# Admin: bookings and customers
# ---------------------------------------------------------------------------
@app.route("/admin/bookings")
@admin_required
def admin_bookings():
    status = request.args.get("status", "")
    if status in ("Pending", "Confirmed", "Cancelled"):
        bookings = query_db(BOOKING_LIST_SQL + "WHERE b.status = ? ORDER BY b.id DESC", (status,))
    else:
        status = ""
        bookings = query_db(BOOKING_LIST_SQL + "ORDER BY b.id DESC")
    return render_template("admin/bookings.html", bookings=bookings, status=status)


@app.route("/admin/bookings/<int:booking_id>/cancel", methods=["POST"])
@admin_required
def admin_cancel_booking(booking_id):
    done = False
    with transaction() as conn:
        row = conn.execute("SELECT * FROM bookings WHERE id = ?", (booking_id,)).fetchone()
        if row:
            done = cancel_booking_tx(conn, row, "cancelled by the administrator")
    if done:
        flash("Booking #%d cancelled and the seat was released." % booking_id, "success")
    else:
        flash("Booking not found or already cancelled.", "warning")
    return redirect(request.referrer or url_for("admin_bookings"))


@app.route("/admin/customers")
@admin_required
def admin_customers():
    customers = query_db(
        "SELECT u.*, COUNT(b.id) AS total_bookings, "
        "COALESCE(SUM(CASE WHEN b.status = 'Confirmed' THEN b.total_amount END), 0) AS total_spent "
        "FROM users u LEFT JOIN bookings b ON b.user_id = u.id "
        "WHERE u.role = 'customer' GROUP BY u.id ORDER BY u.id DESC"
    )
    return render_template("admin/customers.html", customers=customers)


if __name__ == "__main__":
    app.run(debug=True)
