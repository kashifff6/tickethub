# Online Ticket Booking System

A web app for booking bus tickets, built with Flask and SQLite. Customers can search trips, pick a seat, pay, and get a ticket. Admins manage trips, vehicles, bookings and customers, and can see revenue reports.

I built it to practise the parts of a booking system that are easy to get wrong: not selling the same seat twice, keeping seat counts correct when bookings are cancelled, and keeping customer and admin areas separate.

## Features

**Customers**
- Register and log in (passwords are hashed, input is validated)
- Search trips by source, destination and date (only upcoming trips with free seats show up)
- View trip details, pick a seat, and book it
- Pay with UPI, Card, Net Banking or Cash, with validation for each method
- Get a ticket with a transaction ID after payment
- See booking history and cancel a booking (the seat is released and the payment is marked as refunded)
- In-app notifications for confirmations and cancellations
- Edit profile and change password

**Admins**
- Dashboard with customer, trip, vehicle and booking counts, plus total revenue
- Add, edit and delete trips (seats are created automatically)
- Cancelling a trip cancels all its open bookings and refunds them
- Add and delete vehicles
- View all bookings, filter by status, and cancel any booking
- Customer list with each customer's booking count and total spend
- Reports: revenue, payments by method, top 5 routes, recent bookings

## How booking works

1. A customer picks a seat and confirms. This creates a **Pending** booking. The seat is not held yet.
2. At payment, the app tries to mark the seat as **Booked** only if it is still **Available**.
3. If that succeeds, the payment is recorded and the booking becomes **Confirmed**.
4. If someone else got the seat first, the booking is cancelled and no payment is taken.

Every step that changes seats, payments or bookings runs inside one database transaction (`BEGIN IMMEDIATE`), so it either fully happens or doesn't happen at all. This is what prevents two people from booking the same seat.

## Tech stack

- Python 3, Flask
- SQLite (through the built-in `sqlite3` module, plain SQL with parameterised queries)
- Werkzeug for password hashing
- Jinja2 templates

## Getting started

You need Python 3.9 or newer.

```bash
# 1. Get the code
git clone https://github.com/YOUR-USERNAME/YOUR-REPO-NAME.git
cd YOUR-REPO-NAME

# 2. (Optional) create a virtual environment
python -m venv venv
venv\Scripts\activate          # Windows
source venv/bin/activate       # Mac / Linux

# 3. Install dependencies
pip install -r requirements.txt

# 4. Run it
python app.py
```

Then open http://127.0.0.1:5000 in your browser.

On the first run the app creates `database/database.db`, a default admin account, three vehicles and five sample trips with upcoming dates, so there is something to search right away. To start fresh, stop the app and delete the `database` folder.

### Admin login

The default admin is created from `ADMIN_LOGIN_ID` and `ADMIN_PASSWORD` in `db.py`. Change both before you deploy this anywhere public.

### Secret key

Set your own session secret instead of using the built-in development one:

```bash
export SECRET_KEY="a-long-random-string"      # Mac / Linux
set SECRET_KEY=a-long-random-string           # Windows
```

## Project structure

```
.
├── app.py             # Routes and business logic
├── db.py              # Schema, database helpers, transactions, seed data
├── requirements.txt
├── templates/
│   ├── auth/          # login, register
│   ├── customer/      # search, seats, booking, payment, ticket, history, profile
│   └── admin/         # dashboard, trips, vehicles, bookings, customers, reports
└── database/          # created on first run
```

## Database

Seven tables: `users`, `vehicles`, `trips`, `seats`, `bookings`, `payments` and `notifications`.

- A trip belongs to one vehicle and has many seats.
- A booking links one user, one trip and one seat.
- A payment belongs to one booking.
- Foreign keys are switched on, and `CHECK` constraints keep statuses and seat counts valid (for example, available seats can never go below zero).

## Security notes

- Passwords are hashed with Werkzeug, never stored in plain text
- Every POST form carries a CSRF token that is checked on the server
- Pages are protected by role, so customers cannot open admin pages and the other way round
- Customers can only open their own tickets and payments
- The post-login redirect only accepts paths on the same site
- All SQL uses parameters, not string formatting

## Limitations

- Payments are simulated. The app checks the details look valid but does not talk to a payment provider, and card details are not stored.
- Notifications show in the app only. No emails or SMS are sent.
- SQLite allows one writer at a time, which is fine for a small project but not for heavy traffic.
- `app.run(debug=True)` is for development. Use a proper server such as Gunicorn if you deploy it.

## Ideas for next steps

- Real payment gateway in test mode
- Email confirmations
- Seat-map layout for each vehicle type
- Booking more than one seat in a single order
- Automated tests for the booking and cancellation flows
