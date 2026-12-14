from flask import Flask, render_template, request, redirect, session, flash, url_for, jsonify, send_file
import pandas as pd
import os
import re
import math
import time
import threading
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash
import sqlite3
from datetime import datetime
from io import BytesIO
#
app = Flask(__name__)
app.config['UPLOAD_FOLDER'] = 'uploads'
app.config['MASTER_FILE_FOLDER'] = 'master_files'
app.config['TEMPLATE_FOLDER'] = 'templates_files'

# Create necessary directories
for folder in [app.config['UPLOAD_FOLDER'], app.config['MASTER_FILE_FOLDER'], app.config['TEMPLATE_FOLDER']]:
    if not os.path.exists(folder):
        os.makedirs(folder)
        print(f"Created folder at: {os.path.abspath(folder)}")
    else:
        print(f"Folder found at: {os.path.abspath(folder)}")

#app.secret_key = 'heremysecretkey2023_strong_and_random'
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-key")


def _normalized_database_url():
    """Render provides postgres://...; psycopg2 expects postgresql://."""
    url = (os.environ.get("DATABASE_URL") or "").strip()
    if not url:
        return None
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    return url


USE_POSTGRES = bool(_normalized_database_url())


class _DbConn:
    """Wraps SQLite or PostgreSQL so routes can use conn.execute(...).fetchone()."""

    def __init__(self, raw_conn, is_postgres):
        self._conn = raw_conn
        self._is_postgres = is_postgres

    def execute(self, sql, params=None):
        if self._is_postgres:
            sql = sql.replace("?", "%s")
        if self._is_postgres:
            cur = self._conn.cursor()
            if params is not None:
                cur.execute(sql, params)
            else:
                cur.execute(sql)
            return cur
        if params is not None:
            return self._conn.execute(sql, params)
        return self._conn.execute(sql)

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()


def get_db():
    if USE_POSTGRES:
        import psycopg2
        from psycopg2.extras import RealDictCursor

        # Neon free tier suspends the database when idle; the first connection after that can be slow
        # or dropped, so allow time to wake up and retry once before failing the request.
        for attempt in range(2):
            try:
                raw = psycopg2.connect(_normalized_database_url(), cursor_factory=RealDictCursor,
                                       connect_timeout=20, keepalives=1)
                return _DbConn(raw, True)
            except psycopg2.OperationalError:
                if attempt == 1:
                    raise
                time.sleep(2)
    raw = sqlite3.connect("app.db")
    raw.row_factory = sqlite3.Row
    return _DbConn(raw, False)


# --- File storage (kept in the database so files survive restarts on Render) ---
COURSE_FILES = "course"
MASTER_FILES = "master"

_UPSERT_FILE_SQL = """INSERT INTO stored_files (kind, filename, data) VALUES (?, ?, ?)
    ON CONFLICT (kind, filename) DO UPDATE SET data = excluded.data, uploaded_at = CURRENT_TIMESTAMP"""


def save_stored_file(kind, filename, data):
    conn = get_db()
    try:
        conn.execute(_UPSERT_FILE_SQL, (kind, filename, data))
        conn.commit()
    finally:
        conn.close()


def list_stored_files(kind):
    conn = get_db()
    try:
        rows = conn.execute("SELECT filename FROM stored_files WHERE kind = ?", (kind,)).fetchall()
    finally:
        conn.close()
    return sorted(r["filename"] for r in rows if not r["filename"].startswith("."))


def read_stored_file(kind, filename):
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT data FROM stored_files WHERE kind = ? AND filename = ?", (kind, filename)
        ).fetchone()
    finally:
        conn.close()
    return bytes(row["data"]) if row else None


def read_latest_stored_file(kind):
    """Returns (filename, bytes) of the most recently uploaded file of this kind, or None."""
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT filename, data FROM stored_files WHERE kind = ? ORDER BY uploaded_at DESC, id DESC LIMIT 1",
            (kind,),
        ).fetchone()
    finally:
        conn.close()
    return (row["filename"], bytes(row["data"])) if row else None


def delete_stored_file(kind, filename, conn):
    conn.execute("DELETE FROM stored_files WHERE kind = ? AND filename = ?", (kind, filename))


def read_table_bytes(filename, data):
    """Reads an Excel/CSV file from bytes into a DataFrame; None for unsupported types."""
    name = filename.lower()
    if name.endswith((".xlsx", ".xls")):
        return pd.read_excel(BytesIO(data))
    if name.endswith(".csv"):
        return pd.read_csv(BytesIO(data))
    return None


def _import_folder_files(conn):
    for kind, folder in [(COURSE_FILES, app.config["UPLOAD_FOLDER"]), (MASTER_FILES, app.config["MASTER_FILE_FOLDER"])]:
        if not os.path.isdir(folder):
            continue
        paths = [
            os.path.join(folder, f) for f in os.listdir(folder)
            if not f.startswith(".") and not f.startswith("temp_") and os.path.isfile(os.path.join(folder, f))
        ]
        # Oldest first, so the newest master file ends up as the latest one
        for path in sorted(paths, key=os.path.getmtime):
            with open(path, "rb") as fh:
                conn.execute(_UPSERT_FILE_SQL, (kind, os.path.basename(path), fh.read()))
            print(f"Imported {kind} file into database: {os.path.basename(path)}")


SEED_SCHEDULE_FILE = os.path.join("seed_data", "Teaching_Schedule_Fall_2026.xlsx")


def _seed_teaching_schedule(conn):
    if not os.path.isfile(SEED_SCHEDULE_FILE):
        return
    if conn.execute("SELECT COUNT(*) AS cnt FROM course_assignments").fetchone()["cnt"] > 0:
        return
    df = pd.read_excel(SEED_SCHEDULE_FILE)
    for record in df.to_dict(orient="records"):
        conn.execute(
            "INSERT INTO course_assignments (instructor_email, course_code, course_name) VALUES (?, ?, ?)",
            (str(record["Email"]).strip(), str(record["Course Code"]).strip().upper(), str(record["Course Name"]).strip()),
        )
    print(f"Loaded teaching schedule: {len(df)} course assignments")


def init_db():
    conn = get_db()
    if USE_POSTGRES:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS users (
            id SERIAL PRIMARY KEY,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL,
            full_name TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            password_changed BOOLEAN DEFAULT FALSE)"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS submissions (
            id SERIAL PRIMARY KEY,
            instructor_id INTEGER NOT NULL REFERENCES users(id),
            filename TEXT NOT NULL,
            course_name TEXT,
            submitted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS stored_files (
            id SERIAL PRIMARY KEY,
            kind TEXT NOT NULL,
            filename TEXT NOT NULL,
            data BYTEA NOT NULL,
            uploaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (kind, filename))"""
        )
    else:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS users
                 (id INTEGER PRIMARY KEY AUTOINCREMENT,
                  username TEXT UNIQUE NOT NULL,
                  password_hash TEXT NOT NULL,
                  role TEXT NOT NULL,
                  full_name TEXT,
                  created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                  password_changed BOOLEAN DEFAULT 0)"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS submissions
                 (id INTEGER PRIMARY KEY AUTOINCREMENT,
                  instructor_id INTEGER NOT NULL,
                  filename TEXT NOT NULL,
                  course_name TEXT,
                  submitted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                  FOREIGN KEY (instructor_id) REFERENCES users(id))"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS stored_files
                 (id INTEGER PRIMARY KEY AUTOINCREMENT,
                  kind TEXT NOT NULL,
                  filename TEXT NOT NULL,
                  data BLOB NOT NULL,
                  uploaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                  UNIQUE (kind, filename))"""
        )
    id_type = "SERIAL PRIMARY KEY" if USE_POSTGRES else "INTEGER PRIMARY KEY AUTOINCREMENT"
    conn.execute(
        f"""CREATE TABLE IF NOT EXISTS course_assignments (
        id {id_type},
        instructor_email TEXT NOT NULL,
        course_code TEXT NOT NULL,
        course_name TEXT NOT NULL,
        UNIQUE (instructor_email, course_code))"""
    )
    conn.execute("CREATE TABLE IF NOT EXISTS app_meta (key TEXT PRIMARY KEY, value TEXT)")

    # One-time import of files that used to live only in the uploads/ and master_files/ folders.
    # Runs once per database, so courses deleted later never come back after a restart.
    imported = conn.execute("SELECT value FROM app_meta WHERE key = ?", ("folder_files_imported",)).fetchone()
    if imported is None:
        _import_folder_files(conn)
        conn.execute(
            "INSERT INTO app_meta (key, value) VALUES (?, ?)",
            ("folder_files_imported", datetime.now().isoformat()),
        )

    # One-time load of the bundled teaching schedule; later changes are made from the Teaching Schedule page
    seeded = conn.execute("SELECT value FROM app_meta WHERE key = ?", ("teaching_schedule_seeded",)).fetchone()
    if seeded is None:
        _seed_teaching_schedule(conn)
        conn.execute(
            "INSERT INTO app_meta (key, value) VALUES (?, ?)",
            ("teaching_schedule_seeded", datetime.now().isoformat()),
        )

    row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM users WHERE role = 'admin'"
    ).fetchone()
    if row["cnt"] == 0:
        default_admin_password = generate_password_hash("admin@2025", method="pbkdf2:sha256")
        conn.execute(
            "INSERT INTO users (username, password_hash, role, full_name) VALUES (?, ?, ?, ?)",
            ("cecs@cud.ac.ae", default_admin_password, "admin", "Admin User"),
        )
        print("Created default admin user: cecs@cud.ac.ae / admin@2025")

    conn.commit()
    conn.close()


init_db()


def _warm_master_cache():
    try:
        load_master_file()
    except Exception as e:
        print(f"Master cache warm-up skipped: {e}")

# load_master_file is defined further down; start the warm-up once the module has finished loading
threading.Timer(1.0, _warm_master_cache).start()

# --- Helper Functions ---

def get_professor_and_course_from_filename(filename_with_ext):
    """Parses filename assuming format: CourseCode_CourseName_ProfessorName.ext"""
    print(f"\n[PARSER] Input Filename: {filename_with_ext}")
    if not filename_with_ext or '.' not in filename_with_ext:
        print("[PARSER] Invalid filename or no extension.")
        return "Other Files", filename_with_ext, "N/A"

    base_name_no_ext = filename_with_ext.rsplit('.', 1)[0]
    parts = base_name_no_ext.split('_')
    print(f"[PARSER] Base: {base_name_no_ext}, Parts: {parts}")

    if not parts:
        print("[PARSER] No parts after splitting by '_'.")
        return "Other Files", base_name_no_ext, "N/A"

    professor_name = "Other Files"
    course_code = "N/A"
    course_name_str = ""

    start_prof_idx = -1
    for i in range(len(parts) - 1, -1, -1):
        title_match = re.match(r"(?i)^(dr|prof)", parts[i])
        if title_match and not parts[i][title_match.end():title_match.end() + 1].islower():
            start_prof_idx = i
            break

    if start_prof_idx != -1:
        title_part = parts[start_prof_idx]
        name_parts_after_title = parts[start_prof_idx+1:]
        
        normalized_title = ""
        actual_name_from_title_part = ""

        if title_part.lower().startswith("dr"):
            normalized_title = "Dr."
            actual_name_from_title_part = title_part[2:].lstrip('._ ')
        elif title_part.lower().startswith("prof"):
            normalized_title = "Prof."
            actual_name_from_title_part = title_part[4:].lstrip('._ ')
            
        full_prof_name_parts = []
        if actual_name_from_title_part:
            full_prof_name_parts.append(actual_name_from_title_part)
        full_prof_name_parts.extend(name_parts_after_title)
        
        if full_prof_name_parts:
            professor_name = f"{normalized_title} {' '.join(full_prof_name_parts)}".strip()
        else:
            professor_name = normalized_title
        
        non_prof_segments = parts[:start_prof_idx]
        print(f"[PARSER] Professor (marker found): '{professor_name}', Remaining for course: {non_prof_segments}")

    elif len(parts) > 1:
        if parts[-1][0].isupper() and not re.match(r"^[A-Z0-9]+$", parts[-1]):
            professor_name = parts[-1].replace(".", " ").strip()
            non_prof_segments = parts[:-1]
            print(f"[PARSER] Professor (heuristic end): '{professor_name}', Remaining for course: {non_prof_segments}")
        else:
            non_prof_segments = parts
    else:
        non_prof_segments = parts

    if non_prof_segments:
        first_segment = non_prof_segments[0]
        code_match = re.match(r"^([A-Za-z]+[0-9]+[A-Za-z0-9]*)$", first_segment)
        if not code_match:
            code_match = re.match(r"^([A-Za-z]{2,4}[0-9]{2,4}[A-Za-z]?)$", first_segment)

        if code_match:
            course_code = first_segment
            course_name_str = " ".join(non_prof_segments[1:]) if len(non_prof_segments) > 1 else course_code
            print(f"[PARSER] Course Code: '{course_code}', Course Name String: '{course_name_str}'")
        else:
            course_name_str = " ".join(non_prof_segments)
            course_code = "N/A"
            print(f"[PARSER] No clear Course Code, Course Name String: '{course_name_str}'")
    else:
        course_name_str = base_name_no_ext
        print(f"[PARSER] No segments for course, Course Name String from base: '{course_name_str}'")

    if not course_name_str.strip() and course_code != "N/A":
        course_name_str = course_code

    final_course_display_name = course_name_str.replace("_", " ").replace("-", " ").strip()
    if not final_course_display_name:
        final_course_display_name = base_name_no_ext

    print(f"[PARSER] Final -> Prof: '{professor_name}', CourseDisplay: '{final_course_display_name}', Code: '{course_code}'")
    return professor_name, final_course_display_name, course_code

def create_professor_course_files_map(uploaded_files_list):
    professor_map = {}
    print(f"[MAPPER] Input files for map: {uploaded_files_list}")
    if not uploaded_files_list:
        print("[MAPPER] No files to map, returning empty professor_map.")
        return professor_map

    for f_name in uploaded_files_list:
        if f_name.startswith('.'): continue

        professor, display_course_name, _ = get_professor_and_course_from_filename(f_name)
        
        if professor not in professor_map:
            professor_map[professor] = []
        
        course_entry = {
            "filename": f_name,
            "display_coursename": display_course_name if display_course_name else f_name.rsplit('.',1)[0]
        }
        professor_map[professor].append(course_entry)
        print(f"[MAPPER] Added to map: Prof='{professor}', CourseEntry='{course_entry}'")
    
    for prof in professor_map:
        professor_map[prof].sort(key=lambda x: x['display_coursename'])
        
    print(f"[MAPPER] Generated professor_map: {professor_map}")
    return professor_map

def get_uploaded_files():
    try:
        return list_stored_files(COURSE_FILES)
    except Exception as e:
        print(f"Error in get_uploaded_files: {e}")
        return []

def _normalize_id(value):
    """Makes IDs comparable whether Excel stored them as text, int or float (e.g. 20220001697.0)."""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return ''
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value).strip()
    if text.endswith('.0') and text[:-2].isdigit():
        text = text[:-2]
    return text

def _is_blank(value):
    return value is None or (isinstance(value, float) and math.isnan(value)) or not str(value).strip()

def _find_master_columns(columns):
    major_col = status_col = advisor_col = None
    for col in columns:
        col_lower = str(col).lower()
        if 'major' in col_lower and not major_col:
            major_col = col
        if 'status' in col_lower and not status_col:
            status_col = col
        if 'advisor' in col_lower and not advisor_col:
            advisor_col = col
    return {'major': major_col, 'status': status_col, 'advisor': advisor_col}

_master_cache = {"key": None, "value": None}
_master_lock = threading.Lock()


def load_master_file():
    """Latest master file as (DataFrame, id column). Parsing a big Excel is slow on Render's free CPU,
    so the result is kept in memory and only re-parsed when a newer master file is uploaded."""
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT id, uploaded_at FROM stored_files WHERE kind = ? ORDER BY uploaded_at DESC, id DESC LIMIT 1",
            (MASTER_FILES,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    key = (row["id"], str(row["uploaded_at"]))
    with _master_lock:
        if _master_cache["key"] != key:
            _master_cache["value"] = _parse_master_file()
            _master_cache["key"] = key
        return _master_cache["value"]


def _parse_master_file():
    latest = read_latest_stored_file(MASTER_FILES)
    if latest is None:
        return None
    master_file, data = latest

    try:
        df = read_table_bytes(master_file, data)
        if df is None:
            return None
        
        # Normalize column names
        df.columns = df.columns.str.strip()
        
        # Try to find ID column
        id_col = None
        for col in df.columns:
            col_lower = str(col).lower()
            if any(keyword in col_lower for keyword in ['id', 'student id', 'student_id', 'student number']):
                id_col = col
                break
        
        if not id_col and len(df.columns) > 0:
            id_col = df.columns[0]
        
        if id_col:
            df[id_col] = df[id_col].map(_normalize_id)
            return df, id_col
        return None
    except Exception as e:
        print(f"Error loading master file: {e}")
        return None

def get_master_info():
    """Returns ({student_id: {'Major','Status','Advisor'}}, sorted list of majors) from the latest master file."""
    master_data = load_master_file()
    if master_data is None:
        return {}, []
    master_df, master_id_col = master_data
    cols = _find_master_columns(master_df.columns)

    lookup = {}
    for record in master_df.to_dict(orient='records'):
        student_id = record.get(master_id_col)
        if not student_id:
            continue
        lookup[student_id] = {
            field: (None if col is None or _is_blank(record.get(col)) else str(record.get(col)).strip())
            for field, col in [('Major', cols['major']), ('Status', cols['status']), ('Advisor', cols['advisor'])]
        }
    majors = sorted({info['Major'] for info in lookup.values() if info['Major']})
    return lookup, majors

def apply_master_info(record, master_lookup):
    """Use the latest master file's Major/Status/Advisor, so filters follow the current student list."""
    info = master_lookup.get(_normalize_id(record.get('ID')))
    if info:
        for field, value in info.items():
            if value is not None:
                record[field] = value
    if _is_blank(record.get('Major')):
        record['Major'] = 'Not specified'

def merge_with_master(instructor_df, instructor_id_col):
    """Merge instructor data with master file data"""
    master_data = load_master_file()
    if master_data is None:
        return instructor_df, None
    
    master_df, master_id_col = master_data
    
    # Normalize ID column in instructor data
    instructor_df[instructor_id_col] = instructor_df[instructor_id_col].map(_normalize_id)
    # Drop master columns already present (e.g. a re-uploaded merged file) so they are refreshed, not duplicated
    overlap = [c for c in master_df.columns if c in instructor_df.columns and c != instructor_id_col]
    instructor_df = instructor_df.drop(columns=overlap)
    
    # Merge on ID
    merged_df = instructor_df.merge(
        master_df,
        left_on=instructor_id_col,
        right_on=master_id_col,
        how='left'
    )
    
    return merged_df, _find_master_columns(master_df.columns)

# --- Authentication Decorators ---
def login_required(func):
    def wrapper(*args, **kwargs):
        if not session.get('logged_in'):
            return redirect(url_for('login'))
        return func(*args, **kwargs)
    wrapper.__name__ = func.__name__
    return wrapper

def admin_required(func):
    def wrapper(*args, **kwargs):
        if not session.get('logged_in'):
            return redirect(url_for('login'))
        if session.get('role') != 'admin':
            flash('Admin access required', 'danger')
            return redirect(url_for('index'))
        return func(*args, **kwargs)
    wrapper.__name__ = func.__name__
    return wrapper

def instructor_required(func):
    def wrapper(*args, **kwargs):
        if not session.get('logged_in'):
            return redirect(url_for('login'))
        if session.get('role') != 'instructor':
            flash('Instructor access required', 'danger')
            return redirect(url_for('index'))
        return func(*args, **kwargs)
    wrapper.__name__ = func.__name__
    return wrapper

# --- Routes ---
@app.route('/login', methods=['GET', 'POST'])
def login():
    if 'logged_in' in session:
        return redirect(url_for('index'))
    
    if request.method == 'POST':
        username = request.form['username']
        password = request.form['password']
        
        conn = get_db()
        user = conn.execute('SELECT * FROM users WHERE LOWER(username) = LOWER(?)', (username.strip(),)).fetchone()
        conn.close()
        
        if user and check_password_hash(user['password_hash'], password):
            session['logged_in'] = True
            session['user_id'] = user['id']
            session['username'] = user['username']
            session['role'] = user['role']
            session['full_name'] = user['full_name']
            session['password_changed'] = user['password_changed']
            
            # Redirect instructors to change password if not changed
            if user['role'] == 'instructor' and not user['password_changed']:
                flash('Please change your default password', 'warning')
                return redirect(url_for('change_password'))
            
            flash('Login successful!', 'success')
            return redirect(url_for('index'))
        else:
            flash('Invalid username or password', 'danger')
    
    return render_template('login.html')

@app.route('/logout')
def logout():
    session.clear()
    flash('You have been logged out.', 'info')
    return redirect(url_for('login'))

@app.route('/change-password', methods=['GET', 'POST'])
@login_required
def change_password():
    if request.method == 'POST':
        current_password = request.form.get('current_password', '').strip()
        new_password = request.form.get('new_password', '').strip()
        confirm_password = request.form.get('confirm_password', '').strip()
        
        if not current_password or not new_password or not confirm_password:
            flash('All fields are required', 'danger')
            return render_template('change_password.html')
        
        if new_password != confirm_password:
            flash('New passwords do not match', 'danger')
            return render_template('change_password.html')
        
        # Check password length after stripping whitespace
        if len(new_password) < 6:
            flash(f'Password must be at least 6 characters (you entered {len(new_password)} characters)', 'danger')
            return render_template('change_password.html')
        
        conn = get_db()
        user = conn.execute('SELECT * FROM users WHERE id = ?', (session['user_id'],)).fetchone()
        
        if user and check_password_hash(user['password_hash'], current_password):
            new_password_hash = generate_password_hash(new_password, method='pbkdf2:sha256')
            conn.execute('UPDATE users SET password_hash = ?, password_changed = TRUE WHERE id = ?',
                        (new_password_hash, session['user_id']))
            conn.commit()
            conn.close()
            
            session['password_changed'] = 1
            flash('Password changed successfully!', 'success')
            return redirect(url_for('index'))
        else:
            conn.close()
            flash('Current password is incorrect', 'danger')
    
    return render_template('change_password.html')

@app.route('/')
@login_required
def index():
    if session.get('role') == 'admin':
        return redirect(url_for('admin_dashboard'))
    elif session.get('role') == 'instructor':
        return redirect(url_for('instructor_dashboard'))
    return redirect(url_for('login'))

# --- Admin Routes ---
@app.route('/admin')
@admin_required
def admin_dashboard():
    uploaded_files_list = get_uploaded_files()
    professor_course_files_map_data = create_professor_course_files_map(uploaded_files_list)
    
    # Get submission information
    conn = get_db()
    submissions = conn.execute('''
        SELECT s.*, u.username, u.full_name 
        FROM submissions s 
        JOIN users u ON s.instructor_id = u.id 
        ORDER BY s.submitted_at DESC
    ''').fetchall()
    
    # Get all instructors
    instructors = conn.execute('SELECT * FROM users WHERE role = ?', ('instructor',)).fetchall()
    
    # Get list of instructors who have submitted
    submitted_instructor_ids = set()
    for sub in submissions:
        submitted_instructor_ids.add(sub['instructor_id'])
    
    # Create instructor status list (submitted vs not submitted)
    instructor_status = []
    for instructor in instructors:
        has_submitted = instructor['id'] in submitted_instructor_ids
        # Get submission count for this instructor
        sub_count = conn.execute(
            'SELECT COUNT(*) AS cnt FROM submissions WHERE instructor_id = ?',
            (instructor['id'],),
        ).fetchone()['cnt']
        instructor_status.append({
            'id': instructor['id'],
            'username': instructor['username'],
            'full_name': instructor['full_name'],
            'has_submitted': has_submitted,
            'submission_count': sub_count
        })
    
    conn.close()
    
    # Create a map of filename to instructor
    file_to_instructor = {}
    for sub in submissions:
        file_to_instructor[sub['filename']] = {
            'instructor': sub['full_name'] or sub['username'],
            'submitted_at': sub['submitted_at']
        }
    
    return render_template('admin_dashboard.html',
                         uploaded_files=uploaded_files_list,
                         selected_file=None,
                         professor_course_files_map=professor_course_files_map_data,
                         grouped_course_data=None,
                         selected_file_display_name=None,
                         course_display_name_for_title=None,
                         submissions=submissions,
                         instructors=instructors,
                         instructor_status=instructor_status,
                         file_to_instructor=file_to_instructor)

@app.route('/admin/create-instructor', methods=['GET', 'POST'])
@admin_required
def create_instructor():
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password') or BULK_DEFAULT_PASSWORD  # Default password: Temp@123
        full_name = request.form.get('full_name', '')
        
        if not username:
            flash('Username is required', 'danger')
            return render_template('create_instructor.html')
        
        conn = get_db()
        # Check if username exists
        existing = conn.execute('SELECT * FROM users WHERE LOWER(username) = LOWER(?)', (username,)).fetchone()
        if existing:
            conn.close()
            flash('Username already exists', 'danger')
            return render_template('create_instructor.html')
        
        password_hash = generate_password_hash(password, method='pbkdf2:sha256')
        conn.execute('INSERT INTO users (username, password_hash, role, full_name) VALUES (?, ?, ?, ?)',
                    (username, password_hash, 'instructor', full_name))
        conn.commit()
        conn.close()
        
        flash(f'Instructor account created successfully! Default password: {password}', 'success')
        return redirect(url_for('admin_dashboard'))

    return render_template('create_instructor.html')

BULK_DEFAULT_PASSWORD = 'Temp@123'

@app.route('/admin/create-instructors-bulk', methods=['POST'])
@admin_required
def create_instructors_bulk():
    """Create many instructor accounts from an Excel/CSV file with Name, Email and (optional) Password columns."""
    file = request.files.get('file')
    if not file or file.filename == '':
        flash('No file selected', 'error')
        return redirect(url_for('create_instructor'))

    try:
        df = read_table_bytes(secure_filename(file.filename), file.read())
    except Exception as e:
        flash(f'Could not read file: {e}', 'error')
        return redirect(url_for('create_instructor'))
    if df is None:
        flash('Unsupported file type. Please upload an .xlsx, .xls or .csv file.', 'error')
        return redirect(url_for('create_instructor'))

    columns = {str(col).strip().lower(): col for col in df.columns}
    email_col = next((columns[c] for c in columns if 'email' in c or 'username' in c), None)
    name_col = next((columns[c] for c in columns if 'name' in c and 'user' not in c), None)
    password_col = next((columns[c] for c in columns if 'password' in c), None)
    if email_col is None:
        flash('The file must have an "Email" column.', 'error')
        return redirect(url_for('create_instructor'))

    created, renamed, skipped = [], [], []
    # Hashing is deliberately slow (~0.5s locally, several seconds on Render's free CPU), so hash each
    # distinct password once instead of once per row; otherwise a big file exceeds the server timeout.
    password_hashes = {}
    conn = get_db()
    try:
        for row_number, record in enumerate(df.to_dict(orient='records'), start=2):
            email = '' if _is_blank(record.get(email_col)) else str(record[email_col]).strip()
            if not email:
                continue
            if not re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', email):
                skipped.append(f'row {row_number} ({email}): invalid email')
                continue
            full_name = '' if name_col is None or _is_blank(record.get(name_col)) else str(record[name_col]).strip()
            existing = conn.execute('SELECT id, full_name FROM users WHERE LOWER(username) = LOWER(?)', (email,)).fetchone()
            if existing:
                # Keep the existing password; only refresh the display name if the file has a new one
                if full_name and full_name != (existing['full_name'] or ''):
                    conn.execute('UPDATE users SET full_name = ? WHERE id = ?', (full_name, existing['id']))
                    renamed.append(email)
                else:
                    skipped.append(f'{email}: already exists')
                continue
            password = BULK_DEFAULT_PASSWORD
            if password_col is not None and not _is_blank(record.get(password_col)):
                password = str(record[password_col]).strip()
            if password not in password_hashes:
                password_hashes[password] = generate_password_hash(password, method='pbkdf2:sha256')
            conn.execute('INSERT INTO users (username, password_hash, role, full_name) VALUES (?, ?, ?, ?)',
                         (email, password_hashes[password], 'instructor', full_name))
            created.append(email)
        conn.commit()
    except Exception as e:
        conn.rollback()
        flash(f'Error creating accounts, no accounts were created: {e}', 'error')
        app.logger.error(f"Bulk instructor creation failed: {e}", exc_info=True)
        return redirect(url_for('create_instructor'))
    finally:
        conn.close()

    flash(f'Created {len(created)} instructor account(s). Instructors must change their password on first login.', 'success')
    if renamed:
        flash(f'Updated the name of {len(renamed)} existing account(s) (passwords unchanged).', 'success')
    if skipped:
        flash(f'Skipped {len(skipped)}: ' + '; '.join(skipped), 'error')
    return redirect(url_for('create_instructor'))

@app.route('/admin/instructor-bulk-template')
@admin_required
def instructor_bulk_template():
    output = BytesIO()
    pd.DataFrame({'Name': ['Dr. Example Name'], 'Email': ['example.name@cud.ac.ae'],
                  'Password': [BULK_DEFAULT_PASSWORD]}).to_excel(output, index=False)
    output.seek(0)
    return send_file(output, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                     as_attachment=True, download_name='Instructors_Bulk_Template.xlsx')

@app.route('/admin/manage-accounts', methods=['GET'])
@admin_required
def manage_accounts():
    """View and manage all instructor accounts"""
    conn = get_db()
    instructors = conn.execute('SELECT * FROM users WHERE role = ? ORDER BY created_at DESC', ('instructor',)).fetchall()
    
    # Get submission count for each instructor
    instructor_list = []
    for instructor in instructors:
        sub_count = conn.execute(
            'SELECT COUNT(*) AS cnt FROM submissions WHERE instructor_id = ?',
            (instructor['id'],),
        ).fetchone()['cnt']
        instructor_list.append({
            'id': instructor['id'],
            'username': instructor['username'],
            'full_name': instructor['full_name'],
            'created_at': instructor['created_at'],
            'password_changed': instructor['password_changed'],
            'submission_count': sub_count
        })
    
    conn.close()
    return render_template('manage_accounts.html', instructors=instructor_list)

@app.route('/admin/delete-account/<int:user_id>', methods=['POST'])
@admin_required
def delete_account(user_id):
    """Delete an instructor account"""
    conn = get_db()
    
    # Check if user exists and is an instructor
    user = conn.execute('SELECT * FROM users WHERE id = ? AND role = ?', (user_id, 'instructor')).fetchone()
    
    if not user:
        conn.close()
        flash('User not found or cannot be deleted', 'danger')
        return redirect(url_for('manage_accounts'))
    
    # Prevent deleting own account if somehow an admin tries
    if user_id == session.get('user_id'):
        conn.close()
        flash('You cannot delete your own account', 'danger')
        return redirect(url_for('manage_accounts'))
    
    try:
        # Delete all submissions by this instructor
        conn.execute('DELETE FROM submissions WHERE instructor_id = ?', (user_id,))
        
        # Delete the user account
        conn.execute('DELETE FROM users WHERE id = ?', (user_id,))
        conn.commit()
        conn.close()
        
        flash(f'Account for {user["username"]} has been deleted successfully', 'success')
    except Exception as e:
        conn.rollback()
        conn.close()
        flash(f'Error deleting account: {str(e)}', 'danger')
        app.logger.error(f"Error deleting account {user_id}: {e}", exc_info=True)
    
    return redirect(url_for('manage_accounts'))

@app.route('/admin/upload-master', methods=['GET', 'POST'])
@admin_required
def upload_master():
    if request.method == 'POST':
        if 'file' not in request.files:
            flash('No file part', 'danger')
            return redirect(request.url)
        
        file = request.files['file']
        if file.filename == '':
            flash('No selected file', 'danger')
            return redirect(request.url)
        
        if file:
            filename = secure_filename(file.filename)
            try:
                data = file.read()
                df = read_table_bytes(filename, data)
                if df is None:
                    flash('Unsupported file type. Please upload an .xlsx, .xls or .csv file.', 'danger')
                    return redirect(request.url)
                save_stored_file(MASTER_FILES, filename, data)
                _, majors = get_master_info()
                flash(f'Master file "{filename}" uploaded successfully ({len(df)} students).', 'success')
                if majors:
                    flash(f'Majors found ({len(majors)}): {", ".join(majors)}', 'success')
                else:
                    flash('No "Major" column found in this file, so the major filter will be empty.', 'warning')
            except Exception as e:
                flash(f'Error saving file: {str(e)}', 'danger')
    
    return render_template('upload_master.html')

@app.route('/upload', methods=['GET', 'POST'])
@admin_required
def upload_file_route():
    """Admin manual upload route"""
    if request.method == 'POST':
        if 'file' not in request.files:
            flash('No file part', 'danger')
            return redirect(request.url)
        file = request.files['file']
        if file.filename == '':
            flash('No selected file', 'danger')
            return redirect(request.url)

        if file:
            filename = secure_filename(file.filename)
            if not filename:
                flash('Invalid filename after securing.', 'danger')
                return redirect(request.url)
            try:
                save_stored_file(COURSE_FILES, filename, file.read())
                flash(f'File "{filename}" successfully uploaded.', 'success')
                return redirect(url_for('view_file_route', filename=filename))
            except Exception as e:
                flash(f'Error saving file: {str(e)}', 'danger')
                app.logger.error(f"Error saving {filename}: {e}", exc_info=True)
    
    return redirect(url_for('admin_dashboard'))

# --- Teaching schedule (which instructor teaches which course) ---
def instructor_name_from_email(email):
    """'tamer.mohamed@cud.ac.ae' -> 'Tamer Mohamed' (no Dr./Prof. title)."""
    local = (email or '').split('@')[0]
    words = [w for w in re.split(r'[._\-]+', local) if w]
    return ' '.join(w[:1].upper() + w[1:] for w in words)

def course_file_name(course_code, course_name, instructor_email):
    """Builds CourseCode_Course-Name_First.Last.xlsx, which the filename parser reads back as course + instructor."""
    code = re.sub(r'[^A-Za-z0-9]', '', course_code).upper()
    name = '-'.join(re.findall(r'[A-Za-z0-9]+', course_name)) or code
    instructor = '.'.join(instructor_name_from_email(instructor_email).split()) or 'Instructor'
    return f"{code}_{name}_{instructor}.xlsx"

def get_instructor_courses(email):
    conn = get_db()
    try:
        rows = conn.execute(
            'SELECT course_code, course_name FROM course_assignments WHERE LOWER(instructor_email) = LOWER(?) ORDER BY course_code',
            (email,),
        ).fetchall()
    finally:
        conn.close()
    return [{'code': r['course_code'], 'name': r['course_name'],
             'filename': course_file_name(r['course_code'], r['course_name'], email)} for r in rows]

def get_instructor_course(email, course_code):
    return next((c for c in get_instructor_courses(email) if c['code'] == course_code), None)

@app.route('/admin/teaching-schedule', methods=['GET', 'POST'])
@admin_required
def teaching_schedule():
    """Upload the semester's teaching schedule (Email, Course Code, Course Name). Replaces the previous one."""
    if request.method == 'POST':
        file = request.files.get('file')
        if not file or file.filename == '':
            flash('No file selected', 'error')
            return redirect(url_for('teaching_schedule'))
        try:
            df = read_table_bytes(secure_filename(file.filename), file.read())
        except Exception as e:
            flash(f'Could not read file: {e}', 'error')
            return redirect(url_for('teaching_schedule'))
        if df is None:
            flash('Unsupported file type. Please upload an .xlsx, .xls or .csv file.', 'error')
            return redirect(url_for('teaching_schedule'))

        columns = {str(col).strip().lower(): col for col in df.columns}
        email_col = next((columns[c] for c in columns if 'email' in c), None)
        code_col = next((columns[c] for c in columns if 'code' in c), None)
        name_col = next((columns[c] for c in columns if ('name' in c or 'title' in c) and 'instructor' not in c and 'code' not in c), None)
        if not (email_col and code_col and name_col):
            flash('The file must have "Email", "Course Code" and "Course Name" columns.', 'error')
            return redirect(url_for('teaching_schedule'))

        assignments, skipped = {}, []
        for row_number, record in enumerate(df.to_dict(orient='records'), start=2):
            values = [record.get(email_col), record.get(code_col), record.get(name_col)]
            if all(_is_blank(v) for v in values):
                continue
            if any(_is_blank(v) for v in values):
                skipped.append(f'row {row_number}: missing email, course code or course name')
                continue
            email = str(values[0]).strip()
            code = re.sub(r'\s+', '', str(values[1])).upper()
            assignments[(email.lower(), code)] = (email, code, str(values[2]).strip())

        conn = get_db()
        try:
            conn.execute('DELETE FROM course_assignments')
            for email, code, name in assignments.values():
                conn.execute('INSERT INTO course_assignments (instructor_email, course_code, course_name) VALUES (?, ?, ?)',
                             (email, code, name))
            conn.commit()
        except Exception as e:
            conn.rollback()
            flash(f'Error saving schedule, nothing was changed: {e}', 'error')
            return redirect(url_for('teaching_schedule'))
        finally:
            conn.close()

        flash(f'Teaching schedule saved: {len(assignments)} course assignment(s).', 'success')
        if skipped:
            flash(f'Skipped {len(skipped)}: ' + '; '.join(skipped), 'error')
        return redirect(url_for('teaching_schedule'))

    conn = get_db()
    try:
        rows = conn.execute('SELECT instructor_email, course_code, course_name FROM course_assignments ORDER BY instructor_email, course_code').fetchall()
        accounts = {r['username'].lower(): r['full_name'] for r in conn.execute("SELECT username, full_name FROM users WHERE role = 'instructor'").fetchall()}
        submitted = {r['filename'] for r in conn.execute('SELECT filename FROM submissions').fetchall()}
    finally:
        conn.close()
    assignments = [{
        'email': r['instructor_email'],
        'name': accounts.get(r['instructor_email'].lower()) or instructor_name_from_email(r['instructor_email']),
        'has_account': r['instructor_email'].lower() in accounts,
        'code': r['course_code'],
        'course_name': r['course_name'],
        'submitted': course_file_name(r['course_code'], r['course_name'], r['instructor_email']) in submitted,
    } for r in rows]
    return render_template('teaching_schedule.html', assignments=assignments)

@app.route('/admin/teaching-schedule-template')
@admin_required
def teaching_schedule_template():
    output = BytesIO()
    pd.DataFrame({'Email': ['example.name@cud.ac.ae'], 'Course Code': ['BCS101'],
                  'Course Name': ['Elements Of Computing']}).to_excel(output, index=False)
    output.seek(0)
    return send_file(output, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                     as_attachment=True, download_name='Teaching_Schedule_Template.xlsx')

# --- Instructor Routes ---
GRADE_KEYWORDS = ['numerical grade', 'final mark', 'final grade', 'overall grade', 'total mark', 'total', 'grade']

def _find_id_column(df):
    for col in df.columns:
        if any(keyword in str(col).lower() for keyword in ['id', 'student id', 'student_id', 'student number']):
            return col
    return df.columns[0] if len(df.columns) > 0 else None

def _find_grade_column(df):
    for col in df.columns:
        if any(keyword in str(col).lower() for keyword in GRADE_KEYWORDS):
            return col
    return None

def _record_submission(conn, filename, course_name):
    """One submission row per instructor + course file; re-uploads and edits just refresh the time."""
    existing = conn.execute('SELECT id FROM submissions WHERE instructor_id = ? AND filename = ?',
                            (session['user_id'], filename)).fetchone()
    if existing:
        conn.execute('UPDATE submissions SET submitted_at = CURRENT_TIMESTAMP, course_name = ? WHERE id = ?',
                     (course_name, existing['id']))
    else:
        conn.execute('INSERT INTO submissions (instructor_id, filename, course_name) VALUES (?, ?, ?)',
                     (session['user_id'], filename, course_name))

def _instructor_submissions():
    conn = get_db()
    try:
        rows = conn.execute('SELECT filename, submitted_at FROM submissions WHERE instructor_id = ?',
                            (session['user_id'],)).fetchall()
    finally:
        conn.close()
    return {r['filename']: r['submitted_at'] for r in rows}

def _display_value(value):
    if _is_blank(value):
        return ''
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)

@app.route('/instructor')
@instructor_required
def instructor_dashboard():
    courses = get_instructor_courses(session['username'])
    submissions = _instructor_submissions()
    stored = set(get_uploaded_files())
    for course in courses:
        course['submitted_at'] = submissions.get(course['filename']) if course['filename'] in stored else None
    return render_template('instructor_dashboard.html', courses=courses)

@app.route('/instructor/download-template/<course_code>')
@instructor_required
def download_template(course_code):
    course = get_instructor_course(session['username'], course_code)
    if course is None:
        flash('This course is not assigned to you.', 'error')
        return redirect(url_for('instructor_dashboard'))

    grades = pd.DataFrame(columns=['ID', 'Name', 'Grade'])  # Course is filled automatically on upload
    info = pd.DataFrame({
        'Field': ['Course Code', 'Course Name', 'Instructor', 'Note'],
        'Value': [course['code'], course['name'], instructor_name_from_email(session['username']),
                  'If you teach several lectures/sections of this course, put ALL students in this one file.'],
    })
    output = BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        grades.to_excel(writer, index=False, sheet_name='Grades')
        info.to_excel(writer, index=False, sheet_name='Course Info')
        writer.sheets['Grades'].column_dimensions['A'].width = 15
        writer.sheets['Grades'].column_dimensions['B'].width = 35
        writer.sheets['Course Info'].column_dimensions['A'].width = 15
        writer.sheets['Course Info'].column_dimensions['B'].width = 80
    output.seek(0)
    return send_file(output, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                     as_attachment=True, download_name=course['filename'])

def validate_filename_format(filename):
    """
    Validate filename follows format: CourseCode_CourseName_InstructorName.ext
    Returns (is_valid, error_message)
    """
    if not filename or '.' not in filename:
        return False, "Filename must have an extension"
    
    base_name = filename.rsplit('.', 1)[0]
    parts = base_name.split('_')
    
    if len(parts) < 3:
        return False, "Filename must follow format: CourseCode_CourseName_InstructorName (e.g., BCS201_LogicForComputerScience_DrHamza)"
    
    # Check if first part looks like a course code (letters followed by numbers)
    course_code_match = re.match(r"^[A-Za-z]{2,6}[0-9]{2,4}[A-Za-z0-9]*$", parts[0])
    if not course_code_match:
        return False, f"First part '{parts[0]}' does not look like a valid course code (e.g., BCS201, ENG102)"
    
    # Check if last part looks like an instructor name (should have letters)
    instructor_part = parts[-1]
    if not re.search(r'[A-Za-z]', instructor_part):
        return False, f"Last part '{instructor_part}' does not look like an instructor name"
    
    return True, None

@app.route('/instructor/upload', methods=['GET', 'POST'])
@instructor_required
def instructor_upload():
    if request.method == 'GET':
        return redirect(url_for('instructor_dashboard'))

    course = get_instructor_course(session['username'], request.form.get('course_code', ''))
    if course is None:
        flash('Please choose one of your courses before uploading.', 'error')
        return redirect(url_for('instructor_dashboard'))

    file = request.files.get('file')
    if not file or file.filename == '':
        flash('No file selected', 'error')
        return redirect(url_for('instructor_dashboard'))

    filename = course['filename']
    try:
        df = read_table_bytes(secure_filename(file.filename), file.read())
        if df is None:
            flash('Unsupported file type. Please upload an .xlsx, .xls or .csv file.', 'error')
            return redirect(url_for('instructor_dashboard'))

        id_col = _find_id_column(df)
        if id_col is None:
            flash('Could not identify ID column in file', 'error')
            return redirect(url_for('instructor_dashboard'))
        df = df[~df[id_col].map(_is_blank)]
        if df.empty:
            flash('The file has no student rows. Please fill in at least one student ID.', 'error')
            return redirect(url_for('instructor_dashboard'))
        if _find_grade_column(df) is None:
            flash('Could not find a "Grade" column in the file.', 'error')
            return redirect(url_for('instructor_dashboard'))

        # Every row belongs to the chosen course
        course_col = next((c for c in df.columns if str(c).strip().lower() == 'course'), 'Course')
        df[course_col] = course['name']

        merged_df, _ = merge_with_master(df, id_col)
        output = BytesIO()
        merged_df.to_excel(output, index=False)
        save_stored_file(COURSE_FILES, filename, output.getvalue())

        conn = get_db()
        try:
            _record_submission(conn, filename, course['name'])
            conn.commit()
        finally:
            conn.close()

        flash(f'{course["code"]} - {course["name"]}: {len(merged_df)} student(s) uploaded successfully.', 'success')
        return redirect(url_for('instructor_course', course_code=course['code']))
    except Exception as e:
        flash(f'Error processing file: {str(e)}', 'error')
        app.logger.error(f"Error processing upload for {filename}: {e}", exc_info=True)
        return redirect(url_for('instructor_dashboard'))

@app.route('/instructor/course/<course_code>', methods=['GET', 'POST'])
@instructor_required
def instructor_course(course_code):
    """Shows the instructor's submission for one course as a table, with editable grades."""
    course = get_instructor_course(session['username'], course_code)
    if course is None:
        flash('This course is not assigned to you.', 'error')
        return redirect(url_for('instructor_dashboard'))

    data = read_stored_file(COURSE_FILES, course['filename'])
    if data is None:
        flash('You have not uploaded a file for this course yet.', 'error')
        return redirect(url_for('instructor_dashboard'))
    df = read_table_bytes(course['filename'], data)
    grade_col = _find_grade_column(df)

    if request.method == 'POST':
        if grade_col is None:
            flash('This file has no Grade column to edit. Please upload a new file instead.', 'error')
            return redirect(url_for('instructor_course', course_code=course_code))
        new_grades, errors = [], []
        for i in range(len(df)):
            raw = (request.form.get(f'grade_{i}') or '').strip()
            if raw == '':
                new_grades.append(None)
                continue
            try:
                value = float(raw)
                new_grades.append(int(value) if value.is_integer() else value)
            except ValueError:
                errors.append(f'row {i + 1}: "{raw}" is not a number')
                new_grades.append(raw)
        if errors:
            flash('Not saved. Grades must be numbers (-1 = Incomplete, -2 = FNA): ' + '; '.join(errors), 'error')
            return redirect(url_for('instructor_course', course_code=course_code))

        df[grade_col] = pd.Series(new_grades, index=df.index, dtype='object')
        output = BytesIO()
        df.to_excel(output, index=False)
        save_stored_file(COURSE_FILES, course['filename'], output.getvalue())
        conn = get_db()
        try:
            _record_submission(conn, course['filename'], course['name'])
            conn.commit()
        finally:
            conn.close()
        flash('Grades updated successfully.', 'success')
        return redirect(url_for('instructor_course', course_code=course_code))

    columns = [str(c) for c in df.columns]
    rows = [[_display_value(v) for v in record] for record in df.itertuples(index=False)]
    grade_index = list(df.columns).index(grade_col) if grade_col is not None else None
    return render_template('instructor_course.html', course=course, columns=columns, rows=rows,
                           grade_index=grade_index, submitted_at=_instructor_submissions().get(course['filename']))

# --- Shared Routes (for both admin and instructor) ---
@app.route('/view-file', methods=['GET'])
@login_required
def view_file_route():
    uploaded_files_list = get_uploaded_files()
    professor_course_files_map_data = create_professor_course_files_map(uploaded_files_list)
    filename = request.args.get('filename')
    
    current_professor_for_title = None
    current_course_display_name_for_title = None

    if filename and filename in uploaded_files_list:
        try:
            df = read_table_bytes(filename, read_stored_file(COURSE_FILES, filename))
            if df is None:
                flash(f"Unsupported file type: {filename}", "warning")
                return render_template('upload.html', uploaded_files=uploaded_files_list, selected_file=filename, 
                                    professor_course_files_map=professor_course_files_map_data, 
                                    grouped_course_data=None, selected_file_display_name=filename, 
                                    course_display_name_for_title="Unsupported File")

            current_professor_for_title, current_course_display_name_for_title, _ = get_professor_and_course_from_filename(filename)

            grouped_course_data_for_view = {
                current_professor_for_title: [{
                    "course_name": current_course_display_name_for_title,
                    "table_html": df.to_html(classes='data dataframe', index=False, escape=False)
                }]
            }
            
            # Get submission info if admin
            file_to_instructor = {}
            if session.get('role') == 'admin':
                conn = get_db()
                sub = conn.execute('SELECT s.*, u.username, u.full_name FROM submissions s JOIN users u ON s.instructor_id = u.id WHERE s.filename = ?', 
                                 (filename,)).fetchone()
                conn.close()
                if sub:
                    file_to_instructor[filename] = {
                        'instructor': sub['full_name'] or sub['username'],
                        'submitted_at': sub['submitted_at']
                    }
            
            return render_template('upload.html',
                               grouped_course_data=grouped_course_data_for_view,
                               uploaded_files=uploaded_files_list,
                               selected_file=filename,
                               professor_course_files_map=professor_course_files_map_data,
                               selected_file_display_name=current_course_display_name_for_title,
                               course_display_name_for_title=current_course_display_name_for_title,
                               file_to_instructor=file_to_instructor)
        except Exception as e:
            flash(f"Error processing file {filename}: {str(e)}", "danger")
            app.logger.error(f"Error viewing {filename}: {e}", exc_info=True)
            prof_temp, course_temp, _ = get_professor_and_course_from_filename(filename)
            current_professor_for_title = prof_temp
            current_course_display_name_for_title = course_temp

    # Get submission info for fallback case
    file_to_instructor = {}
    if session.get('role') == 'admin' and filename:
        conn = get_db()
        sub = conn.execute('SELECT s.*, u.username, u.full_name FROM submissions s JOIN users u ON s.instructor_id = u.id WHERE s.filename = ?', 
                         (filename,)).fetchone()
        conn.close()
        if sub:
            file_to_instructor[filename] = {
                'instructor': sub['full_name'] or sub['username'],
                'submitted_at': sub['submitted_at']
            }
    
    return render_template('upload.html',
                       uploaded_files=uploaded_files_list,
                       selected_file=filename if filename and filename in uploaded_files_list else None,
                       professor_course_files_map=professor_course_files_map_data,
                       grouped_course_data=None,
                       selected_file_display_name=current_course_display_name_for_title,
                       course_display_name_for_title=current_course_display_name_for_title,
                       file_to_instructor=file_to_instructor)

@app.route('/risk-analysis', methods=['GET'])
@login_required
def risk_analysis_route():
    students_at_risk = analyze_student_data()
    _, master_majors = get_master_info()
    majors = sorted(set(master_majors) | {str(s['Major']) for s in students_at_risk})
    return render_template('risk_analysis.html', students_at_risk=students_at_risk, majors=majors)

def analyze_borderline_students():
    """Analyze all borderline students across all courses"""
    all_files = get_uploaded_files()
    borderline_students = []
    SPECIFIC_BORDERLINE_GRADES = [54, 59, 64, 69, 74, 79, 88, 89]
    
    # Get instructor information from submissions
    master_lookup, _ = get_master_info()

    conn = get_db()
    submissions_map = {}
    for sub in conn.execute('SELECT s.filename, u.full_name, u.username FROM submissions s JOIN users u ON s.instructor_id = u.id').fetchall():
        submissions_map[sub['filename']] = sub['full_name'] or sub['username']
    conn.close()

    for file_name in all_files:
        try:
            df = read_table_bytes(file_name, read_stored_file(COURSE_FILES, file_name))
            
            if df is None or df.empty: continue

            # Robust grade column identification
            grade_col_name = None
            grade_keywords = ['numerical grade', 'final mark', 'final grade', 'overall grade', 'total mark', 'total', 'grade']
            for col in df.columns:
                col_lower = str(col).lower()
                if any(keyword in col_lower for keyword in grade_keywords):
                    grade_col_name = col
                    break
            
            if not grade_col_name:
                if df.shape[1] >= 4:
                    grade_col_name = df.columns[df.shape[1] - 4]
                else:
                    continue
            
            df[grade_col_name] = pd.to_numeric(df[grade_col_name], errors='coerce')
            df.dropna(subset=[grade_col_name], inplace=True)

            # Filter for borderline grades
            borderline_in_file = df[df[grade_col_name].apply(lambda x: x >= 0 and math.floor(x) in SPECIFIC_BORDERLINE_GRADES if pd.notna(x) else False)]

            professor, course_display, _ = get_professor_and_course_from_filename(file_name)
            
            # Get instructor from submissions map, fallback to professor name from filename
            instructor_name = submissions_map.get(file_name, professor)

            for record in borderline_in_file.to_dict(orient='records'):
                record['professor'] = professor
                record['course'] = course_display
                record['source_file'] = file_name
                record['Instructor'] = instructor_name
                
                # Normalize column names for display
                for key in list(record.keys()):
                    if 'major' in str(key).lower():
                        record['Major'] = record.pop(key)
                    elif 'status' in str(key).lower():
                        record['Status'] = record.pop(key)
                    elif 'advisor' in str(key).lower():
                        record['Advisor'] = record.pop(key)
                    elif 'id' in str(key).lower() and 'ID' not in record:
                        record['ID'] = record.pop(key)
                    elif 'name' in str(key).lower() and 'Name' not in record:
                        record['Name'] = record.pop(key)
                    elif 'grade' in str(key).lower() and 'Grade' not in record:
                        record['Grade'] = record.pop(key)
                apply_master_info(record, master_lookup)
                
                borderline_students.append(record)
            
        except Exception as e:
            print(f"Error processing file {file_name} for borderline analysis: {e}")
            app.logger.error(f"Borderline analysis error in {file_name}: {e}", exc_info=True)
    return borderline_students

@app.route('/admin/view-all-borders')
@admin_required
def view_all_borders():
    """View all borderline students across all courses"""
    borderline_students = analyze_borderline_students()
    return render_template('view_all_borders.html', borderline_students=borderline_students)

@app.route('/admin/delete-courses', methods=['GET', 'POST'])
@admin_required
def delete_courses():
    """Delete courses with checkbox selection"""
    if request.method == 'POST':
        selected_files = request.form.getlist('selected_files')
        
        if not selected_files:
            flash('No courses selected for deletion', 'warning')
            return redirect(url_for('delete_courses'))
        
        deleted_count = 0
        failed_count = 0
        failed_files = []
        
        # Open database connection once
        conn = get_db()
        
        try:
            for filename in selected_files:
                try:
                    # Delete the stored course file
                    delete_stored_file(COURSE_FILES, filename, conn)
                    print(f"Deleted file: {filename}")
                    
                    # Delete from database submissions
                    conn.execute('DELETE FROM submissions WHERE filename = ?', (filename,))
                    deleted_count += 1
                    print(f"Deleted database record for: {filename}")
                    
                except Exception as e:
                    print(f"Error deleting file {filename}: {e}")
                    failed_count += 1
                    failed_files.append(filename)
                    app.logger.error(f"Error deleting {filename}: {e}", exc_info=True)
            
            # Commit all database deletions at once
            conn.commit()
            
        except Exception as e:
            conn.rollback()
            print(f"Database error during deletion: {e}")
            flash(f'Database error during deletion: {str(e)}', 'danger')
        finally:
            conn.close()
        
        if failed_count == 0:
            flash(f'Successfully deleted {deleted_count} course file(s)', 'success')
        else:
            flash(f'Deleted {deleted_count} file(s), {failed_count} failed: {", ".join(failed_files)}', 'warning')
        
        return redirect(url_for('delete_courses'))
    
    # GET request - show list of courses
    uploaded_files_list = get_uploaded_files()
    professor_course_files_map_data = create_professor_course_files_map(uploaded_files_list)
    
    # Get submission info for each file
    conn = get_db()
    file_to_instructor = {}
    for sub in conn.execute('SELECT s.*, u.username, u.full_name FROM submissions s JOIN users u ON s.instructor_id = u.id').fetchall():
        file_to_instructor[sub['filename']] = {
            'instructor': sub['full_name'] or sub['username'],
            'submitted_at': sub['submitted_at'],
            'course_name': sub['course_name']
        }
    conn.close()
    
    # Create a flat list of all courses with their info
    all_courses = []
    for professor, course_list in professor_course_files_map_data.items():
        for course_info in course_list:
            filename = course_info['filename']
            submission_info = file_to_instructor.get(filename, {})
            all_courses.append({
                'filename': filename,
                'display_name': course_info['display_coursename'],
                'professor': professor,
                'instructor': submission_info.get('instructor', 'N/A'),
                'submitted_at': submission_info.get('submitted_at', 'N/A'),
                'course_name': submission_info.get('course_name', 'N/A')
            })
    
    return render_template('delete_courses.html', all_courses=all_courses)

@app.route('/admin/view-all-submissions')
@admin_required
def view_all_submissions():
    """View all instructor submissions in detail"""
    conn = get_db()
    submissions = conn.execute('''
        SELECT s.*, u.username, u.full_name 
        FROM submissions s 
        JOIN users u ON s.instructor_id = u.id 
        ORDER BY s.submitted_at DESC
    ''').fetchall()
    
    # Get all instructors with their submission status
    instructors = conn.execute('SELECT * FROM users WHERE role = ?', ('instructor',)).fetchall()
    submitted_instructor_ids = set()
    for sub in submissions:
        submitted_instructor_ids.add(sub['instructor_id'])
    
    instructor_status = []
    for instructor in instructors:
        has_submitted = instructor['id'] in submitted_instructor_ids
        sub_count = conn.execute(
            'SELECT COUNT(*) AS cnt FROM submissions WHERE instructor_id = ?',
            (instructor['id'],),
        ).fetchone()['cnt']
        instructor_status.append({
            'id': instructor['id'],
            'username': instructor['username'],
            'full_name': instructor['full_name'],
            'has_submitted': has_submitted,
            'submission_count': sub_count
        })
    
    conn.close()
    
    return render_template('view_all_submissions.html', 
                         submissions=submissions,
                         instructor_status=instructor_status)

def analyze_student_data():
    all_files = get_uploaded_files()
    students_at_risk = []
    
    # Get instructor information from submissions
    master_lookup, _ = get_master_info()

    conn = get_db()
    submissions_map = {}
    for sub in conn.execute('SELECT s.filename, u.full_name, u.username FROM submissions s JOIN users u ON s.instructor_id = u.id').fetchall():
        submissions_map[sub['filename']] = sub['full_name'] or sub['username']
    conn.close()

    for file_name in all_files:
        try:
            df = read_table_bytes(file_name, read_stored_file(COURSE_FILES, file_name))
            
            if df is None or df.empty: continue

            # Robust grade column identification
            grade_col_name = None
            grade_keywords = ['numerical grade', 'final mark', 'final grade', 'overall grade', 'total mark', 'total', 'grade']
            for col in df.columns:
                col_lower = str(col).lower()
                if any(keyword in col_lower for keyword in grade_keywords):
                    grade_col_name = col
                    break
            
            if not grade_col_name:
                if df.shape[1] >= 4:
                    grade_col_name = df.columns[df.shape[1] - 4]
                    print(f"Warning: Grade column not found by name in {file_name}. Using fallback: {grade_col_name}")
                else:
                    print(f"Error: Not enough columns or grade column not found in {file_name} for risk analysis.")
                    continue
            
            df[grade_col_name] = pd.to_numeric(df[grade_col_name], errors='coerce')
            df.dropna(subset=[grade_col_name], inplace=True)

            at_risk_in_file = df[df[grade_col_name] < 50]

            professor, course_display, _ = get_professor_and_course_from_filename(file_name)
            
            # Get instructor from submissions map, fallback to professor name from filename
            instructor_name = submissions_map.get(file_name, professor)

            for record in at_risk_in_file.to_dict(orient='records'):
                # Try to get Major, Status, Advisor from merged data
                record['professor'] = professor
                record['course'] = course_display
                record['source_file'] = file_name
                record['Instructor'] = instructor_name  # Add instructor column
                
                # Normalize column names for display
                for key in list(record.keys()):
                    if 'major' in str(key).lower():
                        record['Major'] = record.pop(key)
                    elif 'status' in str(key).lower():
                        record['Status'] = record.pop(key)
                    elif 'advisor' in str(key).lower():
                        record['Advisor'] = record.pop(key)
                    elif 'id' in str(key).lower() and 'ID' not in record:
                        record['ID'] = record.pop(key)
                    elif 'name' in str(key).lower() and 'Name' not in record:
                        record['Name'] = record.pop(key)
                    elif 'grade' in str(key).lower() and 'Grade' not in record:
                        record['Grade'] = record.pop(key)
                apply_master_info(record, master_lookup)
                
                students_at_risk.append(record)
            
        except Exception as e:
            print(f"Error processing file {file_name} for risk analysis: {e}")
            app.logger.error(f"Risk analysis error in {file_name}: {e}", exc_info=True)
    return students_at_risk

@app.route('/api/search-student/<student_id>', methods=['GET'])
@login_required
def api_search_student(student_id):
    all_uploaded_files = get_uploaded_files()
    found_records = []

    for file_name in all_uploaded_files:
        try:
            df = read_table_bytes(file_name, read_stored_file(COURSE_FILES, file_name))
            if df is None or df.empty: continue

            student_id_col_name, student_name_col_name, grade_col_name = None, None, None
            id_keywords = ['student id', 'id', 'student_id', 'student number', 'student no']
            name_keywords = ['student name', 'name']
            grade_keywords = ['numerical grade', 'final mark', 'final grade', 'overall grade', 'total mark', 'total', 'grade']

            for col in df.columns:
                col_lower = str(col).lower()
                if not student_id_col_name and any(keyword in col_lower for keyword in id_keywords):
                    student_id_col_name = col
                if not student_name_col_name and any(keyword in col_lower for keyword in name_keywords):
                    student_name_col_name = col
                if not grade_col_name and any(keyword in col_lower for keyword in grade_keywords):
                    grade_col_name = col
            
            if not student_id_col_name and len(df.columns) > 0: student_id_col_name = df.columns[0]
            if not student_name_col_name and len(df.columns) > 1: student_name_col_name = df.columns[1]
            if not grade_col_name and len(df.columns) >= 4: grade_col_name = df.columns[df.shape[1] - 4]

            if not student_id_col_name or not grade_col_name:
                print(f"Skipping {file_name} for student search: Critical columns (ID or Grade) not identified.")
                continue
            
            df[student_id_col_name] = df[student_id_col_name].astype(str).str.strip()
            student_rows = df[df[student_id_col_name] == str(student_id).strip()]

            if not student_rows.empty:
                professor, course_display, _ = get_professor_and_course_from_filename(file_name)
                for index, row_data in student_rows.iterrows():
                    num_grade = pd.to_numeric(row_data.get(grade_col_name), errors='coerce')
                    s_name = str(row_data.get(student_name_col_name, "N/A")).strip() if student_name_col_name else "N/A"
                    
                    record = {
                        "studentId": str(row_data.get(student_id_col_name)).strip(),
                        "studentName": s_name,
                        "professor": professor,
                        "course": course_display,
                        "numericalGrade": float(num_grade) if pd.notna(num_grade) else None,
                    }
                    found_records.append(record)
        except Exception as e_file:
            print(f"Error processing file {file_name} for student search: {e_file}")
            app.logger.error(f"Student search error in {file_name}: {e_file}", exc_info=True)

    if not found_records:
        return jsonify({"error": f"No records found for Student ID {student_id}"}), 404
    return jsonify(found_records)

if __name__ == '__main__':
    app.run(debug=True, host='192.168.0.152', port=6001, use_reloader=False)

    #flask run -h 10.100.81.52 -p 5005
    #find . -name '*.DS_Store' -type f -delete
    #ngrok http http://10.100.81.42:5005  
    #ipconfig getifaddr en0  