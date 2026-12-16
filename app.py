import os, sqlite3, secrets, hashlib, smtplib, threading, time
from datetime import datetime, timedelta
from email.message import EmailMessage
from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify
from flask_socketio import SocketIO, emit

APP_DIR=os.path.dirname(os.path.abspath(__file__))
DB=os.path.join(APP_DIR, os.getenv("DATABASE_PATH","railflow.db"))
app=Flask(__name__)
app.secret_key=os.getenv("SECRET_KEY","change-this-secret-before-deployment")
socketio=SocketIO(app, cors_allowed_origins="*", async_mode="threading")
LOCK=threading.RLock()
QUEUE_SECONDS=int(os.getenv("QUEUE_SECONDS_PER_PERSON","15"))
BOOKING_WINDOW=int(os.getenv("BOOKING_WINDOW_SECONDS","180"))
BASE_FARE=float(os.getenv("BASE_FARE","500"))
DEMO_OTP=os.getenv("DEMO_OTP","false").lower()=="true"

def db():
    c=sqlite3.connect(DB, timeout=30)
    c.row_factory=sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    c.execute("PRAGMA journal_mode=WAL")
    return c

def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL, verified INTEGER DEFAULT 0, otp_hash TEXT, otp_expiry TEXT, created_at TEXT);
        CREATE TABLE IF NOT EXISTS trains(id INTEGER PRIMARY KEY, name TEXT NOT NULL, number TEXT NOT NULL, source TEXT NOT NULL, destination TEXT NOT NULL, base_fare REAL NOT NULL, seats INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS queue(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, train_id INTEGER NOT NULL, journey_date TEXT NOT NULL, token TEXT UNIQUE NOT NULL, status TEXT NOT NULL DEFAULT 'WAITING', joined_at TEXT NOT NULL, turn_started TEXT, expires_at TEXT, UNIQUE(user_id,train_id,journey_date), FOREIGN KEY(user_id) REFERENCES users(id), FOREIGN KEY(train_id) REFERENCES trains(id));
        CREATE TABLE IF NOT EXISTS bookings(id INTEGER PRIMARY KEY, booking_ref TEXT UNIQUE NOT NULL, user_id INTEGER NOT NULL, train_id INTEGER NOT NULL, journey_date TEXT NOT NULL, passenger_name TEXT NOT NULL, age INTEGER NOT NULL, gender TEXT NOT NULL, source TEXT NOT NULL, destination TEXT NOT NULL, fare REAL NOT NULL, payment_status TEXT NOT NULL, created_at TEXT NOT NULL, FOREIGN KEY(user_id) REFERENCES users(id), FOREIGN KEY(train_id) REFERENCES trains(id));
        """)
        if c.execute("SELECT COUNT(*) n FROM trains").fetchone()["n"]==0:
            c.executemany("INSERT INTO trains(name,number,source,destination,base_fare,seats) VALUES(?,?,?,?,?,?)",[
            ("Bengaluru Express","12627","Bengaluru","Chennai",500,30),
            ("Karnataka Express","12627K","Bengaluru","Delhi",1200,25),
            ("Shatabdi Demo Express","12007","Bengaluru","Mysuru",350,20),
            ("Chennai Mail","12657","Chennai","Bengaluru",500,30)])
init_db()

def now(): return datetime.utcnow()
def stamp(d=None): return (d or now()).isoformat(timespec="seconds")
def hash_text(s): return hashlib.sha256(s.encode()).hexdigest()
def login_required(fn):
    @wraps(fn)
    def wrapper(*a,**k):
        if not session.get("user_id"): return redirect(url_for("login"))
        return fn(*a,**k)
    return wrapper
def admin_required(fn):
    @wraps(fn)
    def wrapper(*a,**k):
        if not session.get("admin"): return redirect(url_for("admin_login"))
        return fn(*a,**k)
    return wrapper

def send_otp(email, otp):
    host=os.getenv("SMTP_HOST"); user=os.getenv("SMTP_USER"); password=os.getenv("SMTP_PASSWORD")
    if not all([host,user,password]):
        print(f"[DEVELOPMENT OTP] {email}: {otp}")
        return False
    msg=EmailMessage(); msg["Subject"]="RailFlow email verification OTP"; msg["From"]=user; msg["To"]=email
    msg.set_content(f"Your RailFlow verification code is {otp}. It expires in 5 minutes. Do not share it.")
    with smtplib.SMTP(host,int(os.getenv("SMTP_PORT","587"))) as server:
        server.starttls(); server.login(user,password); server.send_message(msg)
    return True

def queue_snapshot(train_id, journey_date):
    with db() as c:
        rows=c.execute("""SELECT q.id,q.user_id,q.token,q.status,q.joined_at,q.turn_started,q.expires_at,u.name
        FROM queue q JOIN users u ON u.id=q.user_id WHERE q.train_id=? AND q.journey_date=? AND q.status IN ('WAITING','CALLED') ORDER BY q.id""",(train_id,journey_date)).fetchall()
    return [dict(r) for r in rows]

def update_queue(train_id, journey_date):
    # FIFO: one active booking opportunity per train/date; expired turns return to waiting inventory.
    with LOCK, db() as c:
        c.execute("UPDATE queue SET status='WAITING',turn_started=NULL,expires_at=NULL WHERE train_id=? AND journey_date=? AND status='CALLED' AND expires_at < ?",(train_id,journey_date,stamp()))
        active=c.execute("SELECT id FROM queue WHERE train_id=? AND journey_date=? AND status='CALLED' LIMIT 1",(train_id,journey_date)).fetchone()
        if not active:
            nxt=c.execute("SELECT id FROM queue WHERE train_id=? AND journey_date=? AND status='WAITING' ORDER BY id LIMIT 1",(train_id,journey_date)).fetchone()
            if nxt:
                start=now(); c.execute("UPDATE queue SET status='CALLED',turn_started=?,expires_at=? WHERE id=?",(stamp(start),stamp(start+timedelta(seconds=BOOKING_WINDOW)),nxt["id"]))
    socketio.emit("queue_changed",{"train_id":train_id,"journey_date":journey_date})

def queue_worker():
    while True:
        try:
            with db() as c:
                combos=c.execute("SELECT DISTINCT train_id,journey_date FROM queue WHERE status IN ('WAITING','CALLED')").fetchall()
            for x in combos: update_queue(x["train_id"],x["journey_date"])
        except Exception as e: print("Queue worker:",e)
        time.sleep(2)
threading.Thread(target=queue_worker,daemon=True).start()

@app.route("/")
def home():
    return render_template("index.html")
@app.route("/register",methods=["GET","POST"])
def register():
    if request.method=="POST":
        name=request.form.get("name","").strip(); email=request.form.get("email","").strip().lower(); pw=request.form.get("password","")
        if not name or "@" not in email or len(pw)<8:
            flash("Enter your name, a valid email and a password of at least 8 characters."); return redirect(url_for("register"))
        otp=f"{secrets.randbelow(1000000):06d}"
        try:
            with db() as c:
                c.execute("INSERT INTO users(name,email,password_hash,otp_hash,otp_expiry,created_at) VALUES(?,?,?,?,?,?)",
                          (name,email,hash_text(pw),hash_text(otp),stamp(now()+timedelta(minutes=5)),stamp()))
        except sqlite3.IntegrityError:
            flash("That email is already registered. Please log in."); return redirect(url_for("login"))
        sent=send_otp(email,otp)
        session["verify_email"]=email
        if not sent: flash("Email server is not configured. For local testing, check the VS Code terminal for the OTP.")
        else: flash("OTP sent to your email. It expires in 5 minutes.")
        return redirect(url_for("verify"))
    return render_template("register.html")
@app.route("/verify",methods=["GET","POST"])
def verify():
    email=session.get("verify_email")
    if not email: return redirect(url_for("register"))
    if request.method=="POST":
        otp=request.form.get("otp","").strip()
        with db() as c:
            u=c.execute("SELECT * FROM users WHERE email=?",(email,)).fetchone()
            if u and u["otp_hash"]==hash_text(otp) and u["otp_expiry"] and datetime.fromisoformat(u["otp_expiry"])>now():
                c.execute("UPDATE users SET verified=1,otp_hash=NULL,otp_expiry=NULL WHERE id=?",(u["id"],))
                session.pop("verify_email",None); session["user_id"]=u["id"]; session["user_name"]=u["name"]
                flash("Email verified. Welcome to RailFlow!"); return redirect(url_for("dashboard"))
        flash("Incorrect or expired OTP. Please register again or contact the demo administrator.")
    return render_template("verify.html",demo_otp=DEMO_OTP)
@app.route("/login",methods=["GET","POST"])
def login():
    if request.method=="POST":
        email=request.form.get("email","").strip().lower(); pw=request.form.get("password","")
        with db() as c: u=c.execute("SELECT * FROM users WHERE email=?",(email,)).fetchone()
        if not u or u["password_hash"]!=hash_text(pw):
            flash("Invalid email or password."); return redirect(url_for("login"))
        if not u["verified"]:
            session["verify_email"]=email; flash("Verify your email first."); return redirect(url_for("verify"))
        session["user_id"]=u["id"]; session["user_name"]=u["name"]
        return redirect(url_for("dashboard"))
    return render_template("login.html")
@app.route("/logout")
def logout():
    session.clear(); return redirect(url_for("home"))
@app.route("/dashboard")
@login_required
def dashboard():
    with db() as c:
        trains=c.execute("SELECT * FROM trains ORDER BY source,destination").fetchall()
        bookings=c.execute("SELECT b.*,t.name train_name FROM bookings b JOIN trains t ON t.id=b.train_id WHERE b.user_id=? ORDER BY b.id DESC",(session["user_id"],)).fetchall()
    return render_template("dashboard.html",trains=trains,bookings=bookings)
@app.route("/join-queue",methods=["POST"])
@login_required
def join_queue():
    train_id=request.form.get("train_id",type=int); journey=request.form.get("journey_date","")
    try: datetime.strptime(journey,"%Y-%m-%d")
    except ValueError: flash("Choose a valid journey date."); return redirect(url_for("dashboard"))
    with db() as c:
        train=c.execute("SELECT * FROM trains WHERE id=?",(train_id,)).fetchone()
        if not train: flash("Train not found."); return redirect(url_for("dashboard"))
        existing=c.execute("SELECT * FROM queue WHERE user_id=? AND train_id=? AND journey_date=?",(session["user_id"],train_id,journey)).fetchone()
        if existing and existing["status"] in ("WAITING","CALLED"):
            qid=existing["id"]
        else:
            token="RF"+secrets.token_hex(3).upper()
            cur=c.execute("INSERT INTO queue(user_id,train_id,journey_date,token,status,joined_at) VALUES(?,?,?,?,?,?)",
                          (session["user_id"],train_id,journey,token,"WAITING",stamp()))
            qid=cur.lastrowid
    update_queue(train_id,journey)
    return redirect(url_for("queue_page",queue_id=qid))
@app.route("/queue/<int:queue_id>")
@login_required
def queue_page(queue_id):
    with db() as c:
        q=c.execute("SELECT q.*,t.name train_name FROM queue q JOIN trains t ON t.id=q.train_id WHERE q.id=? AND q.user_id=?",(queue_id,session["user_id"])).fetchone()
    if not q: return redirect(url_for("dashboard"))
    return render_template("queue.html",q=q,queue_seconds=QUEUE_SECONDS)
@app.route("/api/queue/<int:queue_id>")
@login_required
def queue_status(queue_id):
    with db() as c:
        q=c.execute("SELECT q.*,t.name train_name FROM queue q JOIN trains t ON t.id=q.train_id WHERE q.id=? AND q.user_id=?",(queue_id,session["user_id"])).fetchone()
        if not q: return jsonify({"error":"not found"}),404
        rows=c.execute("SELECT id,status FROM queue WHERE train_id=? AND journey_date=? AND status IN ('WAITING','CALLED') ORDER BY id",(q["train_id"],q["journey_date"])).fetchall()
        pos=next((i+1 for i,r in enumerate(rows) if r["id"]==queue_id),0)
        ahead=max(0,pos-1)
        wait=ahead*QUEUE_SECONDS
        return jsonify({"token":q["token"],"status":q["status"],"position":pos,"estimated_seconds":wait,"expires_at":q["expires_at"],"booking_url":url_for("book",queue_id=queue_id) if q["status"]=="CALLED" else None})
@app.route("/book/<int:queue_id>",methods=["GET","POST"])
@login_required
def book(queue_id):
    with db() as c:
        q=c.execute("SELECT q.*,t.name train_name,t.base_fare,t.seats,t.source train_source,t.destination train_destination FROM queue q JOIN trains t ON t.id=q.train_id WHERE q.id=? AND q.user_id=?",(queue_id,session["user_id"])).fetchone()
    if not q: return redirect(url_for("dashboard"))
    if q["status"]!="CALLED": flash("It is not your turn yet."); return redirect(url_for("queue_page",queue_id=queue_id))
    if q["expires_at"] and datetime.fromisoformat(q["expires_at"])<now():
        update_queue(q["train_id"],q["journey_date"]); flash("Your booking window expired. Please rejoin the queue."); return redirect(url_for("dashboard"))
    if request.method=="POST":
        name=request.form.get("passenger_name","").strip(); age=request.form.get("age",type=int); gender=request.form.get("gender","")
        source=request.form.get("source","").strip(); dest=request.form.get("destination","").strip()
        if not name or age is None or age<0 or age>120 or gender not in ["Male","Female","Other"] or not source or not dest:
            flash("Please enter valid passenger details."); return redirect(url_for("book",queue_id=queue_id))
        factor=0 if age<5 else (.5 if age<=17 else (.8 if age>=60 else 1))
        fare=round(float(q["base_fare"])*factor,2)
        session["pending_booking"]={"queue_id":queue_id,"name":name,"age":age,"gender":gender,"source":source,"destination":dest,"fare":fare}
        return redirect(url_for("payment"))
    return render_template("book.html",q=q)
@app.route("/payment",methods=["GET","POST"])
@login_required
def payment():
    p=session.get("pending_booking")
    if not p: return redirect(url_for("dashboard"))
    if request.method=="POST":
        with LOCK, db() as c:
            q=c.execute("SELECT * FROM queue WHERE id=? AND user_id=?",(p["queue_id"],session["user_id"])).fetchone()
            if not q or q["status"]!="CALLED" or (q["expires_at"] and datetime.fromisoformat(q["expires_at"])<now()):
                session.pop("pending_booking",None); flash("Booking window expired. Please join the queue again."); return redirect(url_for("dashboard"))
            t=c.execute("SELECT * FROM trains WHERE id=?",(q["train_id"],)).fetchone()
            booked=c.execute("SELECT COUNT(*) n FROM bookings WHERE train_id=? AND journey_date=?",(q["train_id"],q["journey_date"])).fetchone()["n"]
            if booked>=t["seats"]:
                c.execute("UPDATE queue SET status='DONE' WHERE id=?",(q["id"],)); session.pop("pending_booking",None)
                flash("Sorry, demo seats are sold out."); update_queue(q["train_id"],q["journey_date"]); return redirect(url_for("dashboard"))
            ref="RFL"+secrets.token_hex(4).upper()
            c.execute("""INSERT INTO bookings(booking_ref,user_id,train_id,journey_date,passenger_name,age,gender,source,destination,fare,payment_status,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",(ref,session["user_id"],q["train_id"],q["journey_date"],p["name"],p["age"],p["gender"],p["source"],p["destination"],p["fare"],"DEMO_SUCCESS",stamp()))
            c.execute("UPDATE queue SET status='DONE' WHERE id=?",(q["id"],))
        session.pop("pending_booking",None); update_queue(q["train_id"],q["journey_date"])
        return render_template("success.html",ref=ref,p=p,journey=q["journey_date"],train=t["name"])
    return render_template("payment.html",p=p)
@app.route("/admin/login",methods=["GET","POST"])
def admin_login():
    if request.method=="POST":
        if request.form.get("username")==os.getenv("ADMIN_USERNAME","admin") and request.form.get("password")==os.getenv("ADMIN_PASSWORD","RailFlow@123"):
            session["admin"]=True; return redirect(url_for("admin"))
        flash("Invalid admin credentials.")
    return render_template("admin_login.html")
@app.route("/admin/logout")
def admin_logout():
    session.pop("admin",None); return redirect(url_for("home"))
@app.route("/admin")
@admin_required
def admin():
    with db() as c:
        users=c.execute("SELECT id,name,email,verified,created_at FROM users ORDER BY id DESC").fetchall()
        queues=c.execute("SELECT q.*,u.name user_name,u.email,t.name train_name FROM queue q JOIN users u ON u.id=q.user_id JOIN trains t ON t.id=q.train_id ORDER BY q.id DESC LIMIT 100").fetchall()
        bookings=c.execute("SELECT b.*,u.email,t.name train_name FROM bookings b JOIN users u ON u.id=b.user_id JOIN trains t ON t.id=b.train_id ORDER BY b.id DESC").fetchall()
        stats={"users":c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"],"queue":c.execute("SELECT COUNT(*) n FROM queue WHERE status IN ('WAITING','CALLED')").fetchone()["n"],"bookings":c.execute("SELECT COUNT(*) n FROM bookings").fetchone()["n"]}
    return render_template("admin.html",users=users,queues=queues,bookings=bookings,stats=stats)
@app.errorhandler(500)
def server_error(e):
    app.logger.exception(e); return render_template("error.html"),500
if __name__=="__main__":
    socketio.run(app,host="0.0.0.0",port=int(os.getenv("PORT","5000")),debug=False)
