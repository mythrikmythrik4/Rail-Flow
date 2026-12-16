# RailFlow – Tatkal Virtual Queue Booking Prototype

A college-project prototype. It is **not connected to IRCTC**, does not issue real railway tickets, and does not process real payments.

## Features
- Registration, password login, email OTP verification
- Shared server-side FIFO queue with unique tokens
- Live queue position and estimated waiting time (configurable seconds per person)
- Turn notification and limited booking window
- Passenger details and configurable age-based demo fare
- Simulated payment and booking reference
- Admin dashboard for users, queue and demo bookings

## Run locally (Windows / VS Code)
1. Install Python 3.10–3.12 (recommended).
2. Open this folder in VS Code.
3. In the terminal:
   ```powershell
   py -m venv .venv
   .venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   python app.py
   ```
4. Open http://127.0.0.1:5000

If PowerShell blocks activation, run `Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass` and activate again.

## Email OTP setup
For real email delivery, configure SMTP environment variables before starting the app. For Gmail, enable 2-Step Verification and create an App Password; use that App Password as `SMTP_PASSWORD` (not your normal Gmail password). Do not commit credentials to GitHub.
If SMTP is not configured, OTP is printed in the VS Code terminal for local testing. That fallback is for development only; configure SMTP before sharing a deployed link.

## Admin
Default local demo login:
- Username: `admin`
- Password: `RailFlow@123`

Change both using environment variables before deployment. Never deploy with the default password.

## Deploy to Render
1. Push this folder to a GitHub repository.
2. In Render, create a new Web Service from that repository.
3. Build command: `pip install -r requirements.txt`
4. Start command: `gunicorn --worker-class gthread --threads 100 --timeout 120 app:app`
5. Add environment variables: `SECRET_KEY`, `ADMIN_USERNAME`, `ADMIN_PASSWORD`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`.
6. Add a persistent disk and set `DATABASE_PATH` to a file on that disk if you want SQLite data to survive service restarts. For serious concurrent/public deployment use PostgreSQL and multiple worker-safe queue locking rather than SQLite.
7. Socket.IO sticky-session / multi-instance configuration may be required for scaling beyond one web instance. Start with one instance for the class demo.

## Queue behaviour
The server maintains one FIFO queue per train and journey date. A user receives a token when joining. The first waiting user is called; others see their position and an estimated wait. `QUEUE_SECONDS_PER_PERSON` controls the displayed estimate; it is an estimate, not a guaranteed countdown. The active user's booking opportunity lasts `BOOKING_WINDOW_SECONDS`.

## Demo fares
The sample fare multipliers are project assumptions, not IRCTC rules: under 5 = free; 5–17 = 50%; 18–59 = full fare; 60+ = 80%. Change these in `app.py` if your guide requires another model.

## Security / limitations
- Use HTTPS in production.
- Use strong secret/admin credentials and SMTP app password environment variables.
- Add rate limiting, CAPTCHA, CSRF protection, secure cookie settings and PostgreSQL before a public production launch.
- This is a learning prototype, not a production reservation or payment system.
