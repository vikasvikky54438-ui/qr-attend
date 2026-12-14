import csv
import io
import os
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from functools import wraps

import qrcode
from flask import (
    Flask, Response, make_response, redirect, render_template, request,
    session, url_for
)

from database import (
    add_student, create_database, delete_student, get_students, verify_admin
)

app = Flask(__name__)
# On the server, set a long random SECRET_KEY (see deployment steps).
# The fallback is only for running locally.
app.secret_key = os.environ.get("SECRET_KEY", "qr-attend-development-secret-key")

DB_PATH = "attendance.db"
QR_EXPIRY_MINUTES = 10  # QR codes stop working this long after being generated

# The server runs on UTC, so all times are saved in Indian Standard Time (UTC+5:30)
IST = timezone(timedelta(hours=5, minutes=30))


def now_ist():
    return datetime.now(IST).replace(tzinfo=None)


# ---------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------
def get_db():
    return sqlite3.connect(DB_PATH)


def upgrade_database():
    """Adds the device_id column (one attendance per phone) if it is missing.
    Runs automatically every time the app starts, so no manual step is needed."""
    create_database()  # makes sure all tables exist
    conn = get_db()
    columns = [row[1] for row in conn.execute("PRAGMA table_info(session_attendance)")]
    if "device_id" not in columns:
        conn.execute("ALTER TABLE session_attendance ADD COLUMN device_id TEXT")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_session_device "
        "ON session_attendance (session_id, device_id)"
    )
    conn.commit()
    conn.close()


upgrade_database()


def login_required(view):
    """Redirects to the login page if the admin is not logged in."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "admin" not in session:
            return redirect(url_for("admin_login"))
        return view(*args, **kwargs)
    return wrapped


def session_status(created_at, is_active):
    """Returns 'Active', 'Closed' or 'Expired'."""
    if not is_active:
        return "Closed"
    created = datetime.fromisoformat(created_at)
    if now_ist() - created > timedelta(minutes=QR_EXPIRY_MINUTES):
        return "Expired"
    return "Active"


def csv_response(filename, header, rows):
    """Builds a CSV download. utf-8-sig makes Excel open it correctly."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(header)
    writer.writerows(rows)
    return Response(
        buffer.getvalue().encode("utf-8-sig"),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


def fetch_records(session_id=None, q=""):
    """Attendance records joined with student details, newest first."""
    sql = """
        SELECT s.name, s.roll_number, sa.session_id, sa.marked_at
        FROM session_attendance sa
        JOIN students s ON s.id = sa.student_id
        WHERE 1 = 1
    """
    params = []

    if session_id:
        sql += " AND sa.session_id = ?"
        params.append(session_id)

    if q:
        sql += " AND (s.name LIKE ? OR s.roll_number LIKE ?)"
        params.extend([f"%{q}%", f"%{q}%"])

    sql += " ORDER BY sa.marked_at DESC"

    conn = get_db()
    rows = conn.execute(sql, params).fetchall()
    conn.close()
    return rows


# ---------------------------------------------------------------
# Public pages
# ---------------------------------------------------------------
@app.route("/")
def home():
    return render_template("index.html")


@app.route("/admin-login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        email = request.form["email"]
        password = request.form["password"]

        if verify_admin(email, password):
            session["admin"] = email
            return redirect(url_for("admin_dashboard"))

        return render_template(
            "admin_login.html",
            error="Invalid email or password"
        )

    return render_template("admin_login.html")


@app.route("/logout")
def logout():
    session.pop("admin", None)
    return redirect(url_for("home"))


# ---------------------------------------------------------------
# Dashboard (Phase 2)
# ---------------------------------------------------------------
@app.route("/admin-dashboard")
@login_required
def admin_dashboard():
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("SELECT COUNT(*) FROM students")
    total_students = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM attendance_sessions")
    total_sessions = cursor.fetchone()[0]

    # JOIN so records of deleted students are not counted
    cursor.execute("""
        SELECT COUNT(*)
        FROM session_attendance sa
        JOIN students s ON s.id = sa.student_id
    """)
    total_records = cursor.fetchone()[0]

    # Present / absent for the most recent session
    cursor.execute("SELECT id FROM attendance_sessions ORDER BY id DESC LIMIT 1")
    latest = cursor.fetchone()

    present_latest = 0
    if latest:
        cursor.execute("""
            SELECT COUNT(*)
            FROM session_attendance sa
            JOIN students s ON s.id = sa.student_id
            WHERE sa.session_id = ?
        """, (latest[0],))
        present_latest = cursor.fetchone()[0]

    conn.close()

    absent_latest = max(total_students - present_latest, 0)

    # Overall attendance % = records / (students x sessions)
    possible = total_students * total_sessions
    attendance_percent = round(total_records / possible * 100, 1) if possible else 0

    stats = {
        "total_students": total_students,
        "total_sessions": total_sessions,
        "total_records": total_records,
        "present_latest": present_latest,
        "absent_latest": absent_latest,
        "attendance_percent": attendance_percent,
        "has_session": latest is not None,
    }

    return render_template("admin_dashboard.html", stats=stats)


# ---------------------------------------------------------------
# Students
# ---------------------------------------------------------------
@app.route("/students", methods=["GET", "POST"])
@login_required
def students():
    message = None

    if request.method == "POST":
        name = request.form["name"]
        roll_number = request.form["roll_number"]
        email = request.form["email"]

        if add_student(name, roll_number, email):
            message = "Student added successfully!"
        else:
            message = "This roll number already exists!"

    return render_template(
        "students.html",
        message=message,
        students=get_students()
    )


@app.route("/delete-student/<int:student_id>", methods=["POST"])
@login_required
def remove_student(student_id):
    delete_student(student_id)
    return redirect(url_for("students"))


# ---------------------------------------------------------------
# QR generation
# ---------------------------------------------------------------
@app.route("/generate-qr", methods=["GET", "POST"])
@login_required
def generate_qr():
    if request.method == "POST":
        token = str(uuid.uuid4())
        created_at = now_ist().isoformat(timespec="seconds")

        conn = get_db()
        conn.execute(
            "INSERT INTO attendance_sessions (token, created_at) VALUES (?, ?)",
            (token, created_at)
        )
        conn.commit()
        conn.close()

        os.makedirs("static/qr_codes", exist_ok=True)

        attendance_url = url_for(
            "mark_attendance",
            token=token,
            _external=True
        )

        qr = qrcode.make(attendance_url)
        qr.save(f"static/qr_codes/{token}.png")

        return render_template(
            "generate_qr.html",
            token=token,
            qr_image=f"qr_codes/{token}.png",
            expiry=QR_EXPIRY_MINUTES,
        )

    return render_template("generate_qr.html", token=None)


# ---------------------------------------------------------------
# Attendance records (Phase 1)
# ---------------------------------------------------------------
@app.route("/attendance-records")
@login_required
def attendance_records():
    selected_session = request.args.get("session_id", type=int)
    q = request.args.get("q", "").strip()

    conn = get_db()
    rows = conn.execute(
        "SELECT id, created_at FROM attendance_sessions ORDER BY id DESC"
    ).fetchall()
    conn.close()

    sessions_list = [
        {"id": row[0], "label": row[1].replace("T", " ")}
        for row in rows
    ]

    records = []
    for name, roll_number, session_id, marked_at in fetch_records(selected_session, q):
        date_part, _, time_part = marked_at.partition("T")
        records.append({
            "name": name,
            "roll_number": roll_number,
            "session_id": session_id,
            "date": date_part,
            "time": time_part,
        })

    return render_template(
        "attendance_records.html",
        records=records,
        sessions_list=sessions_list,
        selected_session=selected_session,
        q=q,
    )


# ---------------------------------------------------------------
# Session management (Phase 3)
# ---------------------------------------------------------------
@app.route("/sessions")
@login_required
def sessions_page():
    conn = get_db()
    rows = conn.execute("""
        SELECT a.id, a.created_at, a.is_active, COUNT(sa.id)
        FROM attendance_sessions a
        LEFT JOIN session_attendance sa ON sa.session_id = a.id
        GROUP BY a.id
        ORDER BY a.id DESC
    """).fetchall()
    conn.close()

    sessions_list = [
        {
            "id": r[0],
            "created_at": r[1].replace("T", " "),
            "status": session_status(r[1], r[2]),
            "count": r[3],
        }
        for r in rows
    ]

    return render_template(
        "sessions.html",
        sessions_list=sessions_list,
        expiry=QR_EXPIRY_MINUTES,
    )


@app.route("/close-session/<int:session_id>", methods=["POST"])
@login_required
def close_session(session_id):
    conn = get_db()
    conn.execute(
        "UPDATE attendance_sessions SET is_active = 0 WHERE id = ?",
        (session_id,)
    )
    conn.commit()
    conn.close()
    return redirect(url_for("sessions_page"))


# ---------------------------------------------------------------
# Reports (Phase 4) - CSV files open directly in Excel
# ---------------------------------------------------------------
@app.route("/export-attendance.csv")
@login_required
def export_records():
    """Exports the records, respecting the same filters as the records page."""
    selected_session = request.args.get("session_id", type=int)
    q = request.args.get("q", "").strip()

    rows = []
    for name, roll_number, session_id, marked_at in fetch_records(selected_session, q):
        date_part, _, time_part = marked_at.partition("T")
        rows.append([name, roll_number, session_id, date_part, time_part])

    return csv_response(
        "attendance_records.csv",
        ["Name", "Roll number", "Session", "Date", "Time"],
        rows,
    )


@app.route("/export-summary.csv")
@login_required
def export_summary():
    """One row per student: sessions attended and attendance percentage."""
    conn = get_db()
    total_sessions = conn.execute(
        "SELECT COUNT(*) FROM attendance_sessions"
    ).fetchone()[0]

    students_rows = conn.execute("""
        SELECT s.name, s.roll_number, COUNT(sa.id)
        FROM students s
        LEFT JOIN session_attendance sa ON sa.student_id = s.id
        GROUP BY s.id
        ORDER BY s.roll_number
    """).fetchall()
    conn.close()

    rows = []
    for name, roll_number, attended in students_rows:
        percent = round(attended / total_sessions * 100, 1) if total_sessions else 0
        rows.append([name, roll_number, attended, total_sessions, f"{percent}%"])

    return csv_response(
        "attendance_summary.csv",
        ["Name", "Roll number", "Sessions attended", "Total sessions", "Attendance %"],
        rows,
    )


@app.route("/student-report/<int:student_id>.csv")
@login_required
def student_report(student_id):
    """Every session for one student, marked Present or Absent."""
    conn = get_db()
    student = conn.execute(
        "SELECT name, roll_number FROM students WHERE id = ?",
        (student_id,)
    ).fetchone()

    if not student:
        conn.close()
        return "Student not found.", 404

    sessions_rows = conn.execute("""
        SELECT a.id, a.created_at, sa.marked_at
        FROM attendance_sessions a
        LEFT JOIN session_attendance sa
            ON sa.session_id = a.id AND sa.student_id = ?
        ORDER BY a.id
    """, (student_id,)).fetchall()
    conn.close()

    rows = []
    for session_id, created_at, marked_at in sessions_rows:
        rows.append([
            session_id,
            created_at.replace("T", " "),
            "Present" if marked_at else "Absent",
            marked_at.replace("T", " ") if marked_at else "",
        ])

    return csv_response(
        f"student_{student_id}_report.csv",
        ["Session", "Session started", "Status", "Marked at"],
        rows,
    )


# ---------------------------------------------------------------
# Student attendance page (public, opened by scanning the QR code)
# ---------------------------------------------------------------
@app.route("/mark-attendance/<token>", methods=["GET", "POST"])
def mark_attendance(token):
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute(
        "SELECT id, is_active, created_at FROM attendance_sessions WHERE token = ?",
        (token,)
    )
    attendance_session = cursor.fetchone()

    if (
        not attendance_session
        or session_status(attendance_session[2], attendance_session[1]) != "Active"
    ):
        conn.close()
        return "This attendance session is invalid, closed or expired."

    message = None

    # Each phone/browser gets a random id, remembered in a cookie for a year
    device_id = request.cookies.get("device_id") or uuid.uuid4().hex

    if request.method == "POST":
        roll_number = request.form["roll_number"].strip()

        cursor.execute(
            "SELECT id FROM students WHERE roll_number = ?",
            (roll_number,)
        )
        student = cursor.fetchone()

        cursor.execute(
            "SELECT 1 FROM session_attendance WHERE session_id = ? AND device_id = ?",
            (attendance_session[0], device_id)
        )
        device_already_used = cursor.fetchone()

        if device_already_used:
            message = "This phone has already marked attendance for this session."

        elif student:
            try:
                cursor.execute(
                    """INSERT INTO session_attendance
                    (session_id, student_id, marked_at, device_id)
                    VALUES (?, ?, ?, ?)""",
                    (
                        attendance_session[0],
                        student[0],
                        now_ist().isoformat(timespec="seconds"),
                        device_id
                    )
                )
                conn.commit()
                message = "Attendance marked successfully!"

            except sqlite3.IntegrityError:
                message = "Attendance already marked for this session."

        else:
            message = "Student roll number not found."

    conn.close()

    response = make_response(
        render_template("mark_attendance.html", message=message)
    )
    response.set_cookie(
        "device_id",
        device_id,
        max_age=60 * 60 * 24 * 365,
        httponly=True,
        samesite="Lax",
        secure=request.is_secure,
    )
    return response


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
