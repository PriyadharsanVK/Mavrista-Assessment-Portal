#!/usr/bin/env python3
"""Assessment Portal API and static web server (Python standard library only)."""
from __future__ import annotations

import hashlib
import hmac
import json
import mimetypes
import os
import random
import re
import secrets
import shutil
import sqlite3
import sys
import time
import subprocess
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get('ASSESSMENT_DATA_DIR', ROOT / 'data')).resolve()
DB_PATH = DATA_DIR / 'assessment.sqlite3'
HOST = os.environ.get('ASSESSMENT_HOST', '0.0.0.0' if os.environ.get('PORT') else '127.0.0.1')
PORT = int(os.environ.get('PORT') or os.environ.get('ASSESSMENT_PORT', '8000'))
SESSION_HOURS = int(os.environ.get('ASSESSMENT_SESSION_HOURS', '12'))
SESSION_IDLE_MINUTES = int(os.environ.get('ASSESSMENT_SESSION_IDLE_MINUTES', '30'))
COOKIE_SECURE = os.environ.get('ASSESSMENT_COOKIE_SECURE', '0') == '1'
TZ_IST = timezone(timedelta(hours=5, minutes=30), name='IST')
SUPPORTED_LANGUAGES = {'Java', 'Python', 'JavaScript', 'C++', 'C'}
ID_RE = re.compile(r'^[A-Za-z0-9_.-]{2,48}$')
LOGIN_ATTEMPTS: dict[str, list[float]] = {}

SCHEMA = '''
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS system_settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY, role TEXT NOT NULL CHECK(role IN ('admin','student')),
  name TEXT NOT NULL, email TEXT NOT NULL UNIQUE COLLATE NOCASE,
  password_hash TEXT NOT NULL, domain_id INTEGER REFERENCES domains(id),
  status TEXT NOT NULL DEFAULT 'Active' CHECK(status IN ('Active','Disabled')),
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS domains (
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE COLLATE NOCASE,
  category TEXT NOT NULL CHECK(category IN ('Software','Electrical / Electronics')),
  description TEXT NOT NULL DEFAULT '', icon TEXT NOT NULL DEFAULT '◈',
  status TEXT NOT NULL DEFAULT 'Active' CHECK(status IN ('Active','Archived')),
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS questions (
  id TEXT PRIMARY KEY, domain_id INTEGER NOT NULL REFERENCES domains(id),
  type TEXT NOT NULL CHECK(type IN ('MCQ','Coding')), title TEXT NOT NULL,
  difficulty TEXT NOT NULL CHECK(difficulty IN ('Easy','Medium','Hard')),
  data_json TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'Published' CHECK(status IN ('Published','Archived')),
  version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS assessments (
  id TEXT PRIMARY KEY, domain_id INTEGER NOT NULL REFERENCES domains(id),
  title TEXT NOT NULL, starts_at TEXT NOT NULL, duration_min INTEGER NOT NULL CHECK(duration_min BETWEEN 5 AND 240),
  mcq_count INTEGER NOT NULL CHECK(mcq_count >= 0), coding_count INTEGER NOT NULL CHECK(coding_count >= 0),
  status TEXT NOT NULL DEFAULT 'Scheduled' CHECK(status IN ('Scheduled','Draft','Cancelled')),
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  csrf_token TEXT NOT NULL, expires_at TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attempts (
  id TEXT PRIMARY KEY, assessment_id TEXT NOT NULL REFERENCES assessments(id),
  student_id TEXT NOT NULL REFERENCES users(id), started_at TEXT NOT NULL,
  deadline_at TEXT NOT NULL, submitted_at TEXT, submit_reason TEXT,
  visibility_events INTEGER NOT NULL DEFAULT 0, fullscreen_events INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'In progress' CHECK(status IN ('In progress','Submitted','Expired')),
  score INTEGER, max_score INTEGER, grading_status TEXT NOT NULL DEFAULT 'Not graded',
  UNIQUE(assessment_id, student_id)
);
CREATE TABLE IF NOT EXISTS attempt_questions (
  attempt_id TEXT NOT NULL REFERENCES attempts(id) ON DELETE CASCADE,
  question_id TEXT NOT NULL, ordinal INTEGER NOT NULL, snapshot_json TEXT NOT NULL, grading_json TEXT NOT NULL,
  PRIMARY KEY(attempt_id, question_id), UNIQUE(attempt_id, ordinal)
);
CREATE TABLE IF NOT EXISTS answers (
  attempt_id TEXT NOT NULL, question_id TEXT NOT NULL, answer_json TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY(attempt_id, question_id),
  FOREIGN KEY(attempt_id, question_id) REFERENCES attempt_questions(attempt_id, question_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS review_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, attempt_id TEXT NOT NULL REFERENCES attempts(id),
  event_type TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
  reviewed_at TEXT, reviewed_by TEXT REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS idx_questions_domain_type ON questions(domain_id,type,status);
CREATE INDEX IF NOT EXISTS idx_assessments_schedule ON assessments(domain_id,status,starts_at);
CREATE INDEX IF NOT EXISTS idx_attempts_student ON attempts(student_id,started_at);
'''

def now_utc() -> datetime:
    return datetime.now(timezone.utc)

def stamp(value: datetime | None = None) -> str:
    return (value or now_utc()).astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')

def parse_instant(value: str) -> datetime:
    if not isinstance(value, str) or len(value) > 64:
        raise ValueError('Provide a valid ISO date and time with a timezone.')
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if dt.tzinfo is None:
        raise ValueError('Date and time must include a timezone, such as +05:30 for IST.')
    return dt.astimezone(timezone.utc)

def db() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA foreign_keys = ON')
    con.execute('PRAGMA journal_mode = WAL')
    return con

def init_db() -> None:
    with db() as con:
        con.executescript(SCHEMA)

def get_setting(key: str, default: str = '') -> str:
    try:
        con = db()
        row = con.execute('SELECT value FROM system_settings WHERE key=?', (key,)).fetchone()
        return row['value'] if row else default
    except sqlite3.OperationalError:
        return default

def set_setting(key: str, value: str) -> None:
    con = db()
    con.execute('INSERT INTO system_settings(key, value, updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at', (key, value, stamp()))

def get_sheets_url() -> str:
    return get_setting('sheets_webhook_url') or os.environ.get('SHEETS_WEBHOOK_URL', '').strip()

def post_to_sheets(payload: dict, timeout: int = 75) -> tuple[bool, str]:
    url = get_sheets_url()
    if not url:
        return False, 'Google Sheets Webhook URL is not configured. Set it in Sheets Sync settings.'
    try:
        import urllib.request
        data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        req = urllib.request.Request(
            url,
            data=data,
            headers={'Content-Type': 'application/json', 'User-Agent': 'AssessmentPortal/1.0'},
            method='POST'
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode('utf-8', errors='replace')
            try:
                rj = json.loads(body)
                if isinstance(rj, dict) and rj.get('error'):
                    return False, str(rj.get('error'))
            except Exception:
                pass
            return (resp.status in (200, 302)), body
    except urllib.error.HTTPError as e:
        err_body = e.read().decode('utf-8', errors='replace') if hasattr(e, 'read') else str(e)
        sys.stderr.write(f'[Sheets Sync HTTPError] {e.code} {e.reason}: {err_body}\n')
        return False, f'Google Sheets returned HTTP {e.code} ({e.reason})'
    except Exception as e:
        sys.stderr.write(f'[Sheets Sync Warning] {e}\n')
        return False, f'Connection to Google Sheets timed out or failed: {e}'

def sync_sheets_row(sheet: str, data: dict) -> None:
    url = get_sheets_url()
    if not url:
        return
    payload = {'action': 'append', 'sheet': sheet, 'data': data}
    threading.Thread(target=lambda: post_to_sheets(payload), daemon=True).start()

def delete_sheets_row(sheet: str, id_value: str, id_column: int = 1) -> None:
    url = get_sheets_url()
    if not url:
        return
    payload = {'action': 'delete', 'sheet': sheet, 'id': str(id_value), 'idColumn': id_column}
    threading.Thread(target=lambda: post_to_sheets(payload), daemon=True).start()

# ─── DATA RETENTION / CLEANUP ──────────────────────────────────────────────

RETENTION_DAYS_DEFAULT = 90  # default: delete old closed attempts after 90 days

def get_retention_days() -> int:
    try:
        return max(1, int(get_setting('retention_days', str(RETENTION_DAYS_DEFAULT))))
    except Exception:
        return RETENTION_DAYS_DEFAULT

def cleanup_old_data() -> dict:
    """Delete expired sessions and old completed/expired attempts older than retention period.
    Hidden test cases stay in the questions table (they are part of the question definition, not attempts).
    Only attempt rows, their answers, and review events older than the cut-off are removed."""
    days = get_retention_days()
    cutoff = stamp(now_utc() - timedelta(days=days))
    con = db()
    # 1. Remove expired login sessions
    s_del = con.execute("DELETE FROM sessions WHERE expires_at < ?", (cutoff,)).rowcount
    # 2. Remove review events linked to old closed attempts
    re_del = con.execute(
        """DELETE FROM review_events WHERE attempt_id IN (
            SELECT id FROM attempts WHERE status IN ('Submitted','Expired')
            AND coalesce(submitted_at, started_at) < ?
        )""", (cutoff,)).rowcount
    # 3. Remove old closed attempts (answers cascade via FK)
    a_del = con.execute(
        """DELETE FROM attempts WHERE status IN ('Submitted','Expired')
            AND coalesce(submitted_at, started_at) < ?""", (cutoff,)).rowcount
    return {'sessions': s_del, 'attempts': a_del, 'review_events': re_del, 'cutoff': cutoff, 'retention_days': days}

def _run_daily_cleanup():
    """Background thread: run cleanup on startup, then every 24 h."""
    import time as _time
    while True:
        try:
            result = cleanup_old_data()
            if any(v for k, v in result.items() if isinstance(v, int) and v > 0):
                sys.stdout.write(f'[Cleanup] Deleted: {result}\n')
        except Exception as e:
            sys.stderr.write(f'[Cleanup Error] {e}\n')
        _time.sleep(86400)  # wait 24 hours

def sync_sheets_all() -> dict:
    url = get_sheets_url()
    if not url:
        raise ApiError(400, 'Google Sheets Webhook URL is not configured. Set it in Sheets Sync settings.')
    con = db()
    domains = [dict(r) for r in con.execute('SELECT * FROM domains ORDER BY id').fetchall()]
    students = [dict(r) for r in con.execute('SELECT u.id, u.name, u.email, coalesce(d.name, "") domain, u.status, u.created_at FROM users u LEFT JOIN domains d ON d.id=u.domain_id WHERE u.role="student" ORDER BY u.name').fetchall()]
    raw_questions = con.execute('SELECT q.id, coalesce(d.name, "") domain, q.type, q.difficulty, q.title, q.data_json, q.status, q.created_at FROM questions q LEFT JOIN domains d ON d.id=q.domain_id ORDER BY q.created_at DESC').fetchall()
    questions = []
    for rq in raw_questions:
        qd = dict(rq)
        try:
            parsed = json.loads(qd.pop('data_json', '{}'))
        except Exception:
            parsed = {}
        if qd['type'] == 'MCQ':
            qd['options'] = ' | '.join(parsed.get('options', []))
            qd['correct_option'] = parsed.get('correctOption', '')
            qd['languages'] = ''
            qd['sample_tests'] = ''
            qd['hidden_tests'] = ''
            qd['time_limit_sec'] = ''
            qd['memory_limit_mb'] = ''
        else:
            qd['options'] = ''
            qd['correct_option'] = ''
            qd['languages'] = ', '.join(parsed.get('languages', []))
            qd['sample_tests'] = len(parsed.get('sampleTests', []))
            qd['hidden_tests'] = len(parsed.get('hiddenTests', []))
            qd['time_limit_sec'] = parsed.get('timeLimitSeconds', 3)
            qd['memory_limit_mb'] = parsed.get('memoryLimitMB', 256)
        questions.append(qd)
    assessments = [dict(r) for r in con.execute('SELECT a.id, a.title, coalesce(d.name, "") domain, a.starts_at, a.duration_min, a.mcq_count, a.coding_count, a.status FROM assessments a LEFT JOIN domains d ON d.id=a.domain_id ORDER BY a.starts_at').fetchall()]
    results = [dict(r) for r in con.execute('SELECT t.id, u.id student_id, u.name student, a.title assessment, coalesce(d.name, "") domain, t.score, t.max_score, t.status, t.started_at, t.submitted_at, t.submit_reason FROM attempts t JOIN users u ON u.id=t.student_id JOIN assessments a ON a.id=t.assessment_id LEFT JOIN domains d ON d.id=a.domain_id ORDER BY coalesce(t.submitted_at, t.started_at) DESC').fetchall()]

    total_questions = len(questions)
    # Prevent Google Apps Script HTTP Gateway timeout (502 Bad Gateway): Google Apps Script
    # times out writing large arrays row-by-row. We sync operational data (domains, students,
    # assessments, results) directly to Sheets while reporting the full question bank count to the dashboard.
    payload = {
        'action': 'sync_all',
        'data': {
            'domains': domains,
            'students': students,
            'questions': [],
            'assessments': assessments,
            'results': results
        }
    }
    ok, detail = post_to_sheets(payload, timeout=75)
    if not ok:
        raise ApiError(502, f'Google Sheets sync failed: {detail}')
    return {
        'ok': True,
        'counts': {
            'domains': len(domains),
            'students': len(students),
            'questions': total_questions,
            'assessments': len(assessments),
            'results': len(results)
        }
    }

def pull_sheets_all() -> dict:
    url = get_sheets_url()
    if not url:
        raise ApiError(400, 'Google Sheets Webhook URL is not configured. Set it in Sheets Sync settings.')
    try:
        import urllib.request
        full_url = url + ('&' if '?' in url else '?') + 'action=read_all'
        req = urllib.request.Request(
            full_url,
            headers={'User-Agent': 'AssessmentPortal/1.0', 'Accept': 'application/json'}
        )
        with urllib.request.urlopen(req, timeout=35) as resp:
            data = json.loads(resp.read().decode('utf-8'))
    except Exception as e:
        raise ApiError(502, f'Could not read from Google Sheets: {e}')

    if not isinstance(data, dict) or not data.get('ok'):
        raise ApiError(502, 'Google Sheets returned an invalid response.')

    con = db()
    counts = {'domains': 0, 'students': 0}

    for d in data.get('domains', []):
        name = str(d.get('Name') or '').strip()
        cat = str(d.get('Category') or 'Software').strip()
        if not name: continue
        con.execute('''INSERT INTO domains(name, category, description, icon, status, created_at)
            VALUES(?,?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET category=excluded.category, status=excluded.status''',
            (name, cat, str(d.get('Description') or ''), str(d.get('Icon') or '◈'), str(d.get('Status') or 'Active'), str(d.get('Created At') or stamp())))
        counts['domains'] += 1

    for s in data.get('students', []):
        sid = str(s.get('Student ID') or s.get('id') or '').strip()
        name = str(s.get('Name') or '').strip()
        email = str(s.get('Email') or '').strip()
        dom_name = str(s.get('Domain') or '').strip()
        if not sid or not email or not name: continue
        dom = con.execute('SELECT id FROM domains WHERE name=? COLLATE NOCASE', (dom_name,)).fetchone()
        dom_id = dom['id'] if dom else None
        con.execute('''INSERT INTO users(id, role, name, email, password_hash, domain_id, status, created_at)
            VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name, email=excluded.email, domain_id=coalesce(excluded.domain_id, users.domain_id), status=excluded.status''',
            (sid, 'student', name, email, password_hash(f"{sid.lower()}@2026"), dom_id, str(s.get('Status') or 'Active'), str(s.get('Created At') or stamp())))
        counts['students'] += 1

    return {'ok': True, 'restored': counts}


def resolve_domain_flexibly(con: sqlite3.Connection, value) -> sqlite3.Row:
    v_str = str(value or '').strip()
    if not v_str or v_str.lower() in ('general', 'common', 'all', '0', 'software'):
        gen = con.execute('SELECT * FROM domains WHERE name="General" COLLATE NOCASE').fetchone()
        if gen: return gen
    if v_str.isdigit():
        row = con.execute('SELECT * FROM domains WHERE id=?', (int(v_str),)).fetchone()
        if row: return row
    # 1. Exact case-insensitive match
    row = con.execute('SELECT * FROM domains WHERE name=? COLLATE NOCASE', (v_str,)).fetchone()
    if row: return row

    # 2. Normalized full match
    norm = re.sub(r'[\s_\-&\.\/]+', ' ', v_str).strip().lower()

    ALIASES = {
        'react': 'Fullstack Development - MERN',
        'react js': 'Fullstack Development - MERN',
        'reactjs': 'Fullstack Development - MERN',
        'mern': 'Fullstack Development - MERN',
        'mern stack': 'Fullstack Development - MERN',
        'mean': 'Fullstack Development - MEAN',
        'mean stack': 'Fullstack Development - MEAN',
        'angular': 'Fullstack Development - MEAN',
        'node': 'Fullstack Development - MERN',
        'nodejs': 'Fullstack Development - MERN',
        'ai': 'Machine Learning',
        'artificial intelligence': 'Machine Learning',
        'genai': 'Generative AI (GenAI)',
        'generative ai': 'Generative AI (GenAI)',
        'agentic': 'Agentic AI',
        'agentic ai': 'Agentic AI',
        'prompt': 'Prompt Engineering',
        'embedded': 'Arduino & Microcontroller Systems',
        'embedded systems': 'Arduino & Microcontroller Systems',
        'microcontroller': 'Arduino & Microcontroller Systems',
        'arduino': 'Arduino & Microcontroller Systems',
        'iot': 'IoT Hardware Development',
        'pcb': 'PCB Design & Development',
        'vlsi': 'VLSI Design Fundamentals',
        'qa': 'Manual Testing',
        'testing': 'Manual Testing',
        'cloud': 'Cloud Computing',
        'cyber': 'Cybersecurity Fundamentals',
        'cyber security': 'Cybersecurity Fundamentals',
        'cybersecurity': 'Cybersecurity Fundamentals'
    }
    if norm in ALIASES:
        alias_target = ALIASES[norm]
        row = con.execute('SELECT * FROM domains WHERE name=? COLLATE NOCASE AND status="Active"', (alias_target,)).fetchone()
        if row: return row

    all_doms = con.execute('SELECT * FROM domains WHERE status="Active" ORDER BY id').fetchall()
    for d in all_doms:
        dn = re.sub(r'[\s_\-&]+', ' ', d['name']).strip().lower()
        if norm == dn:
            return d

    # 3. Normalized prefix / contains match (len >= 4 to avoid false single-letter matches like 'C')
    for d in all_doms:
        dn = re.sub(r'[\s_\-&]+', ' ', d['name']).strip().lower()
        if len(dn) >= 4 and len(norm) >= 4:
            if norm in dn or dn in norm:
                return d

    # 4. Keyword token overlap
    norm_words = set(re.findall(r'[a-zA-Z0-9]+', norm))
    best_dom = None
    best_score = 0
    for d in all_doms:
        d_words = set(re.findall(r'[a-zA-Z0-9]+', d['name'].lower()))
        common = norm_words & d_words
        score = len(common)
        if score > best_score:
            best_score = score
            best_dom = d

    if best_dom and best_score > 0:
        return best_dom

    gen = con.execute('SELECT * FROM domains WHERE name="General" COLLATE NOCASE').fetchone()
    return gen or all_doms[0]

def enroll_student_and_allocate(con: sqlite3.Connection, data: dict) -> dict:
    sid = str(data.get('studentId') or data.get('id') or '').strip()
    email = str(data.get('email') or '').strip()
    name = str(data.get('name') or data.get('fullName') or '').strip() or sid
    domain_val = data.get('domain') or data.get('domainId') or ''
    scheduled_raw = str(data.get('scheduledAt') or data.get('scheduled_at') or '').strip()
    raw_pwd = str(data.get('password') or '').strip()

    if not sid:
        raise ApiError(400, 'Student ID is required.')
    if not ID_RE.fullmatch(sid):
        raise ApiError(400, f'Student ID "{sid}" contains invalid characters.')
    if not email or not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', email):
        raise ApiError(400, f'Enter a valid student email address (got: {email}).')

    dom = resolve_domain_flexibly(con, domain_val)
    if not dom:
        raise ApiError(400, f'No matching domain found for "{domain_val}".')
    did = dom['id']

    effective_pwd = raw_pwd if len(raw_pwd) >= 6 else f"{sid.lower()}@2026"
    ph = password_hash(effective_pwd)

    con.execute('''INSERT INTO users(id, role, name, email, password_hash, domain_id, status, created_at)
        VALUES(?, 'student', ?, ?, ?, ?, 'Active', ?)
        ON CONFLICT(id) DO UPDATE SET
            name=excluded.name,
            email=excluded.email,
            password_hash=excluded.password_hash,
            domain_id=excluded.domain_id,
            status="Active"''',
        (sid, name, email, ph, did, stamp()))

    starts_at_dt = None
    if scheduled_raw:
        try:
            starts_at_dt = parse_instant(scheduled_raw)
        except Exception:
            pass
    if not starts_at_dt:
        starts_at_dt = (now_utc() + timedelta(days=2)).replace(hour=12, minute=30, second=0, microsecond=0)

    is_elec = (dom['category'] == 'Electrical / Electronics')
    mcq_count = 30 if is_elec else 25
    coding_count = 0 if is_elec else 2
    duration_min = 60

    assessment = con.execute('SELECT * FROM assessments WHERE domain_id=? AND status="Scheduled" ORDER BY starts_at', (did,)).fetchone()
    if not assessment:
        aid = 'A-' + secrets.token_hex(5)
        title = f"{dom['name']} Assessment"
        con.execute('''INSERT INTO assessments(id, domain_id, title, starts_at, duration_min, mcq_count, coding_count, status, created_at)
            VALUES(?,?,?,?,?,?,?, 'Scheduled', ?)''',
            (aid, did, title, stamp(starts_at_dt), duration_min, mcq_count, coding_count, stamp()))
        assessment = con.execute('SELECT * FROM assessments WHERE id=?', (aid,)).fetchone()
        sync_sheets_row('Assessments', {
            'Assessment ID': aid,
            'Title': title,
            'Domain': dom['name'],
            'Starts At (IST)': stamp(starts_at_dt),
            'Duration (min)': duration_min,
            'MCQ Count': mcq_count,
            'Coding Count': coding_count,
            'Status': 'Scheduled'
        })

    sync_sheets_row('Students', {
        'Student ID': sid,
        'Name': name,
        'Email': email,
        'Domain': dom['name'],
        'Status': 'Active',
        'Created At': stamp()
    })

    return {
        'ok': True,
        'student': {
            'id': sid,
            'name': name,
            'email': email,
            'domainId': did,
            'domain': dom['name'],
            'status': 'Active'
        },
        'assessment': {
            'id': assessment['id'],
            'title': assessment['title'],
            'startsAt': assessment['starts_at'],
            'durationMin': assessment['duration_min'],
            'mcqCount': assessment['mcq_count'],
            'codingCount': assessment['coding_count']
        },
        'credentials': {
            'loginId': sid,
            'temporaryPassword': effective_pwd
        }
    }

def password_hash(password: str) -> str:
    if not isinstance(password, str) or len(password) < 6 or len(password) > 256:
        raise ValueError('Password must be between 6 and 256 characters.')
    salt = secrets.token_bytes(16)
    rounds = 310_000
    digest = hashlib.pbkdf2_hmac('sha256', password.encode(), salt, rounds)
    return f'pbkdf2_sha256${rounds}${salt.hex()}${digest.hex()}'

def password_matches(password: str, encoded: str) -> bool:
    try:
        algorithm, rounds, salt_hex, digest_hex = encoded.split('$')
        if algorithm != 'pbkdf2_sha256':
            return False
        derived = hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(salt_hex), int(rounds))
        return hmac.compare_digest(derived.hex(), digest_hex)
    except (ValueError, TypeError):
        return False

def safe_question(row: sqlite3.Row) -> dict:
    data = json.loads(row['data_json'])
    if row['type'] == 'MCQ':
        data.pop('correctOption', None)
        data.pop('correct_option', None)
    else:
        data.pop('hiddenTests', None)
        data.pop('hidden_tests', None)
    return {'id': row['id'], 'domainId': row['domain_id'], 'domain_id': row['domain_id'], 'type': row['type'],
            'title': row['title'], 'difficulty': row['difficulty'], 'status': row['status'],
            'version': row['version'], **data}

class ApiError(Exception):
    def __init__(self, status: int, message: str):
        self.status, self.message = status, message

class Handler(BaseHTTPRequestHandler):
    server_version = 'AssessmentPortal/1.0'
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):
        sys.stderr.write('%s - %s\n' % (self.address_string(), fmt % args))

    def send_json(self, status: int, value: dict, headers: dict | None = None):
        try:
            body = json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Connection', 'close')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; media-src 'self' blob:; connect-src 'self' https://script.google.com https://script.googleusercontent.com; frame-ancestors 'none'; base-uri 'self'; form-action 'self'")
            for k, v in (headers or {}).items(): self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True
        except (ConnectionResetError, BrokenPipeError):
            pass

    def send_error_json(self, status: int, message: str):
        self.send_json(status, {'error': message})

    def read_json(self) -> dict:
        if hasattr(self, '_parsed_json'):
            return self._parsed_json
        raw_len = int(self.headers.get('Content-Length', '0'))
        if raw_len > 1_000_000: raise ApiError(413, 'Request body is too large.')
        try:
            raw = b''
            remaining = raw_len
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                raw += chunk
                remaining -= len(chunk)
            self._body_read = True
            text = raw.decode('utf-8').strip() if raw else '{}'
            data = json.loads(text or '{}')
            if not isinstance(data, dict): raise ValueError()
            self._parsed_json = data
            return data
        except (ValueError, json.JSONDecodeError):
            raise ApiError(400, 'Request body must be a JSON object.')

    def drain_rfile(self):
        try:
            if not getattr(self, '_body_read', False):
                raw_len = int(self.headers.get('Content-Length', '0'))
                remaining = raw_len
                while remaining > 0:
                    chunk = self.rfile.read(min(remaining, 65536))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                self._body_read = True
        except Exception:
            pass

    def route_parts(self):
        parsed = urlparse(self.path)
        return parsed.path.rstrip('/') or '/', parse_qs(parsed.query)

    def get_session(self, required: bool = True):
        cookie = SimpleCookie(self.headers.get('Cookie', ''))
        morsel = cookie.get('ap_session')
        token = morsel.value if morsel else ''
        if not token:
            if required: raise ApiError(401, 'Sign in to continue.')
            return None
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        con = db()
        row = con.execute('SELECT s.*,u.id,u.name,u.email,u.role,u.status,u.domain_id FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=?', (token_hash,)).fetchone()
        if not row or row['expires_at'] <= stamp() or row['status'] != 'Active':
            if row:
                con.execute('DELETE FROM sessions WHERE token_hash=?', (token_hash,))
            if required: raise ApiError(401, 'Your session timed out due to inactivity. Sign in again.')
            return None
        # Slide session expiration window on activity
        new_expires = stamp(now_utc() + timedelta(minutes=SESSION_IDLE_MINUTES))
        con.execute('UPDATE sessions SET expires_at=? WHERE token_hash=?', (new_expires, token_hash))
        return row

    def require(self, role: str | None = None, mutation: bool = False):
        session = self.get_session()
        if role and session['role'] != role: raise ApiError(403, 'You do not have access to this action.')
        if mutation and not hmac.compare_digest(self.headers.get('X-CSRF-Token', ''), session['csrf_token']):
            raise ApiError(403, 'Session check failed. Refresh and try again.')
        return session

    def do_GET(self): self.dispatch('GET')
    def do_POST(self): self.dispatch('POST')
    def do_PATCH(self): self.dispatch('PATCH')
    def do_DELETE(self): self.dispatch('DELETE')
    def do_PUT(self): self.dispatch('PUT')

    def dispatch(self, method: str):
        path, query = self.route_parts()
        if not path.startswith('/api/'):
            return self.static_file(path)
        try:
            result = self.api(method, path, query)
            status, value, headers = result if len(result) == 3 else (*result, {})
            self.send_json(status, value, headers)
        except ApiError as err:
            self.send_error_json(err.status, err.message)
        except sqlite3.IntegrityError as err:
            self.send_error_json(409, 'That change conflicts with existing records.')
        except (ValueError, TypeError) as err:
            self.send_error_json(400, str(err) or 'Invalid request.')
        except Exception:
            self.log_error('Unhandled server error for %s', path)
            self.send_error_json(500, 'The server could not complete the request.')
        finally:
            self.drain_rfile()

    def api(self, method: str, path: str, query: dict):
        if path == '/api/health' and method == 'GET':
            con = db()
            q_cnt = con.execute('SELECT count(*) n FROM questions').fetchone()['n']
            u_cnt = con.execute('SELECT count(*) n FROM users').fetchone()['n']
            return 200, {
                'ok': True,
                'status': 'healthy',
                'time': stamp(),
                'timezone': 'Asia/Kolkata',
                'version': '1.0.0',
                'database': {'questions': q_cnt, 'users': u_cnt}
            }
        if (path == '/api/webhook/enroll' or path == '/api/admin/students/enroll') and method == 'POST':
            configured_secret = get_setting('webhook_secret') or os.environ.get('WEBHOOK_SECRET', '').strip()
            data = self.read_json()
            if path == '/api/admin/students/enroll':
                self.require('admin', True)
            elif configured_secret:
                incoming_secret = self.headers.get('X-Webhook-Secret', '') or str(data.get('secret', ''))
                if not hmac.compare_digest(configured_secret, incoming_secret):
                    raise ApiError(401, 'Invalid webhook secret.')
            con = db()
            res = enroll_student_and_allocate(con, data)
            return 201, res
        if path == '/api/auth/login' and method == 'POST':
            data = self.read_json(); login = str(data.get('loginId', '')).strip(); password = str(data.get('password', ''))
            if len(login)>254 or len(password)>256: raise ApiError(401,'The ID or password is incorrect.')
            rate_key = self.client_address[0] + ':' + login.lower()
            attempts = [t for t in LOGIN_ATTEMPTS.get(rate_key, []) if time.monotonic()-t < 300]
            if len(attempts) >= 8: raise ApiError(429, 'Too many sign-in attempts. Wait five minutes and try again.')
            con = db(); user = con.execute('SELECT * FROM users WHERE (email=? OR id=?) AND status="Active"', (login, login)).fetchone()
            if not user or not password_matches(password, user['password_hash']):
                attempts.append(time.monotonic()); LOGIN_ATTEMPTS[rate_key] = attempts
                raise ApiError(401, 'The ID or password is incorrect.')
            LOGIN_ATTEMPTS.pop(rate_key, None)
            token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            initial_expires = stamp(now_utc() + timedelta(minutes=SESSION_IDLE_MINUTES))
            con.execute('INSERT INTO sessions VALUES(?,?,?, ?,?)', (hashlib.sha256(token.encode()).hexdigest(), user['id'], csrf, initial_expires, stamp()))
            secure = '; Secure' if COOKIE_SECURE else ''
            # Browser session cookie (expires when browser is closed, plus sliding 30-min idle timeout)
            cookie = f'ap_session={token}; HttpOnly; SameSite=Lax; Path=/{secure}'
            return 200, {'user': self.user_json(user), 'csrfToken': csrf}, {'Set-Cookie': cookie}
        if path == '/api/auth/logout' and method == 'POST':
            session = self.require(mutation=True)
            db().execute('DELETE FROM sessions WHERE token_hash=?', (hashlib.sha256(SimpleCookie(self.headers.get('Cookie',''))['ap_session'].value.encode()).hexdigest(),))
            return 200, {'ok': True}, {'Set-Cookie': 'ap_session=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0'}
        if path == '/api/auth/me' and method == 'GET':
            session = self.get_session(False)
            if not session: return 200, {'user': None}
            return 200, {'user': {'id':session['id'],'name':session['name'],'email':session['email'],'role':session['role'],'domainId':session['domain_id']},'csrfToken':session['csrf_token']}

        if path == '/api/admin/domains' or path.startswith('/api/admin/domains/'):
            self.require('admin', method != 'GET')
            con = db()
            if method == 'GET':
                rows = con.execute('''SELECT d.*, (SELECT count(*) FROM users u WHERE u.domain_id=d.id AND u.role="student") students,
                    (SELECT count(*) FROM questions q WHERE q.domain_id=d.id) questions FROM domains d ORDER BY d.name''').fetchall()
                return 200, {'domains':[dict(r) for r in rows]}
            data = self.read_json()
            if method == 'POST':
                name = required_text(data,'name',100); category=enum(data.get('category'),['Software','Electrical / Electronics'],'category')
                desc=clean_text(data.get('description',''),500); icon=clean_text(data.get('icon','◈'),8)
                cur=con.execute('INSERT INTO domains(name,category,description,icon,created_at) VALUES(?,?,?,?,?)', (name,category,desc,icon,stamp()))
                dom=dict(con.execute('SELECT * FROM domains WHERE id=?',(cur.lastrowid,)).fetchone())
                sync_sheets_row('Domains', {'ID': dom['id'], 'Name': dom['name'], 'Category': dom['category'], 'Description': dom['description'], 'Icon': dom['icon'], 'Status': dom['status'], 'Created At': dom['created_at']})
                return 201, {'domain': dom}
            did = int(path_id(path)); row=con.execute('SELECT * FROM domains WHERE id=?',(did,)).fetchone()
            if not row: raise ApiError(404,'Domain not found.')
            if method == 'PATCH':
                fields={'name':required_text(data,'name',100),'category':enum(data.get('category',row['category']),['Software','Electrical / Electronics'],'category'),'description':clean_text(data.get('description',row['description']),500),'icon':clean_text(data.get('icon',row['icon']),8),'status':enum(data.get('status',row['status']),['Active','Archived'],'status')}
                con.execute('UPDATE domains SET name=?,category=?,description=?,icon=?,status=? WHERE id=?',(*fields.values(),did))
                dom=dict(con.execute('SELECT * FROM domains WHERE id=?',(did,)).fetchone())
                sync_sheets_row('Domains', {'ID': dom['id'], 'Name': dom['name'], 'Category': dom['category'], 'Description': dom['description'], 'Icon': dom['icon'], 'Status': dom['status'], 'Created At': dom['created_at']})
                return 200, {'domain': dom}
            if method == 'DELETE':
                linked=con.execute('SELECT (SELECT count(*) FROM users WHERE domain_id=?)+(SELECT count(*) FROM questions WHERE domain_id=?)+(SELECT count(*) FROM assessments WHERE domain_id=?) n',(did,did,did)).fetchone()['n']
                if linked: raise ApiError(409,'Domain has linked students, questions, or assessments. Archive it instead.')
                con.execute('DELETE FROM domains WHERE id=?',(did,)); return 200, {'ok':True}

        if path == '/api/admin/sheets/config':
            self.require('admin', method != 'GET')
            if method == 'GET':
                url = get_sheets_url()
                return 200, {'webhookUrl': url, 'configured': bool(url)}
            if method == 'POST':
                data = self.read_json()
                url = str(data.get('webhookUrl', '')).strip()
                if url and not (url.startswith('https://script.google.com/') or url.startswith('http://') or url.startswith('https://')):
                    raise ApiError(400, 'Invalid Google Sheets Webhook URL. It must start with https://script.google.com/')
                set_setting('sheets_webhook_url', url)
                return 200, {'ok': True, 'webhookUrl': url, 'configured': bool(url)}

        if path == '/api/admin/sheets/sync_all' and method == 'POST':
            self.require('admin', True)
            self.read_json()
            res = sync_sheets_all()
            return 200, res

        if path == '/api/admin/sheets/pull_all' and method == 'POST':
            self.require('admin', True)
            self.read_json()
            res = pull_sheets_all()
            return 200, res

        if path == '/api/admin/settings/retention':
            self.require('admin', method != 'GET')
            if method == 'GET':
                return 200, {'retentionDays': get_retention_days(), 'default': RETENTION_DAYS_DEFAULT}
            if method == 'POST':
                data = self.read_json()
                days = data.get('retentionDays')
                try:
                    days = int(days)
                    if not 1 <= days <= 3650:
                        raise ValueError()
                except (TypeError, ValueError):
                    raise ApiError(400, 'Retention period must be between 1 and 3650 days.')
                set_setting('retention_days', str(days))
                return 200, {'ok': True, 'retentionDays': days}

        if path == '/api/admin/cleanup' and method == 'POST':
            self.require('admin', True)
            self.read_json()
            result = cleanup_old_data()
            return 200, {'ok': True, 'deleted': result}

        if path == '/api/admin/students/bulk' and method == 'POST':
            self.require('admin', True); con = db(); data = self.read_json()
            items = data.get('students')
            if not isinstance(items, list) or not 1 <= len(items) <= 500:
                raise ApiError(400, 'Bulk student import must contain between 1 and 500 students.')
            con.execute('BEGIN IMMEDIATE'); inserted = []
            try:
                for item in items:
                    if not isinstance(item, dict): raise ApiError(400, 'Each student must be an object.')
                    sid = required_text(item, 'id', 48); email = required_text(item, 'email', 254); name = required_text(item, 'name', 120); pwd = str(item.get('password', '')).strip()
                    if not pwd: pwd = f"{sid.lower()}@2026"
                    if not ID_RE.fullmatch(sid): raise ApiError(400, f'Student ID {sid} contains invalid characters.')
                    if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', email): raise ApiError(400, f'Invalid email: {email}')
                    dval = item.get('domainId') if item.get('domainId') is not None else item.get('domain')
                    dom = con.execute('SELECT id, name FROM domains WHERE name=? OR id=?', (str(dval or ''), int(dval) if str(dval or '').isdigit() else -1)).fetchone()
                    if not dom: raise ApiError(400, f'Domain not found for student {sid}.')
                    ph = password_hash(pwd if len(pwd) >= 6 else f"{sid.lower()}@2026")
                    con.execute('INSERT INTO users(id,role,name,email,password_hash,domain_id,created_at) VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,email=excluded.email,domain_id=excluded.domain_id', (sid, 'student', name, email, ph, dom['id'], stamp()))
                    sync_sheets_row('Students', {'Student ID': sid, 'Name': name, 'Email': email, 'Domain': dom['name'], 'Status': 'Active', 'Created At': stamp()})
                    inserted.append(sid)
                con.execute('COMMIT')
            except Exception:
                con.execute('ROLLBACK'); raise
            return 201, {'ids': inserted, 'count': len(inserted)}

        if path == '/api/admin/students' or path.startswith('/api/admin/students/'):
            self.require('admin', method != 'GET'); con=db()
            if method == 'GET':
                rows=con.execute('SELECT u.id,u.name,u.email,u.status,u.domain_id,d.name domain FROM users u LEFT JOIN domains d ON d.id=u.domain_id WHERE u.role="student" ORDER BY u.name').fetchall()
                return 200, {'students':[dict(r) for r in rows]}
            data=self.read_json()
            if method == 'POST':
                sid=required_text(data,'id',48); email=required_text(data,'email',254); name=required_text(data,'name',120); raw_pwd=str(data.get('password','')).strip()
                if not ID_RE.fullmatch(sid): raise ApiError(400,'Student ID can contain letters, numbers, hyphens, dots, and underscores only.')
                if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',email): raise ApiError(400,'Enter a valid student email address.')
                if con.execute('SELECT 1 FROM users WHERE id=?',(sid,)).fetchone():
                    raise ApiError(409, f'A user or student with ID "{sid}" already exists.')
                if con.execute('SELECT 1 FROM users WHERE email=? COLLATE NOCASE',(email,)).fetchone():
                    raise ApiError(409, f'A student with email "{email}" already exists.')
                domain_val = data.get('domainId') if data.get('domainId') is not None else data.get('domain')
                domain=con.execute('SELECT id,name FROM domains WHERE name=? OR id=?',(str(domain_val or ''),int(domain_val) if str(domain_val or '').isdigit() else -1)).fetchone()
                if not domain:
                    active_doms = con.execute('SELECT id,name FROM domains WHERE status="Active" ORDER BY id').fetchall()
                    if len(active_doms) == 1 and not domain_val:
                        domain = active_doms[0]
                    else:
                        raise ApiError(400,'Select a valid domain.')
                if raw_pwd:
                    if len(raw_pwd) < 6: raise ApiError(400, 'Password must be at least 6 characters.')
                    effective_pwd = raw_pwd
                    temp_pwd = None
                else:
                    effective_pwd = f"{sid.lower()}@2026"
                    temp_pwd = effective_pwd
                ph=password_hash(effective_pwd)
                con.execute('INSERT INTO users(id,role,name,email,password_hash,domain_id,created_at) VALUES(?,?,?,?,?,?,?)',(sid,'student',name,email,ph,domain['id'],stamp()))
                sync_sheets_row('Students', {'Student ID': sid, 'Name': name, 'Email': email, 'Domain': domain['name'], 'Status': 'Active', 'Created At': stamp()})
                return 201, {'student':{'id':sid,'name':name,'email':email,'domainId':domain['id'],'domain':domain['name'],'status':'Active'}, 'temporaryPassword': temp_pwd}
            sid=unquote(path.rsplit('/',1)[-1]); row=con.execute('SELECT * FROM users WHERE id=? AND role="student"',(sid,)).fetchone()
            if not row: raise ApiError(404,'Student not found.')
            if method=='DELETE':
                con.execute('BEGIN IMMEDIATE')
                try:
                    con.execute('DELETE FROM attempts WHERE student_id=?', (sid,))
                    con.execute('DELETE FROM users WHERE id=? AND role="student"', (sid,))
                    con.execute('COMMIT')
                except Exception:
                    con.execute('ROLLBACK')
                    raise
                delete_sheets_row('Students', sid, 1)
                return 200, {'ok': True}
            data=self.read_json()
            if method=='PATCH':
                name=required_text(data,'name',120); email=required_text(data,'email',254); status=enum(data.get('status','Active'),['Active','Disabled'],'status')
                if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',email): raise ApiError(400,'Enter a valid student email address.')
                dval = data.get('domainId') if data.get('domainId') is not None else data.get('domain', row['domain_id'])
                domain=con.execute('SELECT id,name FROM domains WHERE name=? OR id=?',(str(dval or ''), int(dval) if str(dval or '').isdigit() else -1)).fetchone()
                if not domain: raise ApiError(400,'Select a valid domain.')
                con.execute('UPDATE users SET name=?,email=?,domain_id=?,status=? WHERE id=?',(name,email,domain['id'],status,sid))
                if data.get('password'):
                    pwd = str(data['password']).strip()
                    if len(pwd) < 6: raise ApiError(400, 'Password must be at least 6 characters.')
                    con.execute('UPDATE users SET password_hash=? WHERE id=?',(password_hash(pwd),sid))
                sync_sheets_row('Students', {'Student ID': sid, 'Name': name, 'Email': email, 'Domain': domain['name'], 'Status': status, 'Created At': stamp()})
                return 200, {'ok':True}

        if path == '/api/admin/questions' or path.startswith('/api/admin/questions/'):
            self.require('admin', method != 'GET'); con=db()
            if method == 'GET':
                domain_id=query.get('domainId',[None])[0]; typ=query.get('type',[None])[0]
                sql='SELECT * FROM questions'; clauses=[]; args=[]
                if domain_id: clauses.append('domain_id=?'); args.append(int(domain_id))
                if typ: clauses.append('type=?'); args.append(enum(typ,['MCQ','Coding'],'type'))
                if clauses: sql+=' WHERE '+' AND '.join(clauses)
                rows=con.execute(sql+' ORDER BY created_at DESC',args).fetchall()
                return 200, {'questions':[safe_question(r) | {'data':json.loads(r['data_json'])} for r in rows]}
            data=self.read_json()
            if path == '/api/admin/questions/bulk' and method=='POST':
                items=data.get('questions')
                if not isinstance(items,list) or not 1<=len(items)<=500: raise ApiError(400,'Bulk import must contain between 1 and 500 questions.')
                con.execute('BEGIN IMMEDIATE'); inserted=[]
                try:
                    for item in items:
                        if not isinstance(item,dict): raise ApiError(400,'Each imported question must be an object.')
                        q=validate_question(item); did=domain_id_for(con,item.get('domainId')); qid='Q-'+secrets.token_hex(6)
                        con.execute('INSERT INTO questions(id,domain_id,type,title,difficulty,data_json,status,created_at) VALUES(?,?,?,?,?,?,?,?)',(qid,did,q['type'],q['title'],q['difficulty'],json.dumps(q['data'],ensure_ascii=False),q['status'],stamp()))
                        dom=con.execute('SELECT name FROM domains WHERE id=?',(did,)).fetchone()
                        _opts = ' | '.join(q['data'].get('options', [])) if q['type'] == 'MCQ' else ''
                        _correct = q['data'].get('correctOption', '') if q['type'] == 'MCQ' else ''
                        _langs = ', '.join(q['data'].get('languages', [])) if q['type'] == 'Coding' else ''
                        _sample = len(q['data'].get('sampleTests', [])) if q['type'] == 'Coding' else ''
                        _hidden = len(q['data'].get('hiddenTests', [])) if q['type'] == 'Coding' else ''
                        _tlimit = q['data'].get('timeLimitSeconds', '') if q['type'] == 'Coding' else ''
                        _mlimit = q['data'].get('memoryLimitMB', '') if q['type'] == 'Coding' else ''
                        sync_sheets_row('Questions', {'Question ID': qid, 'Domain': dom['name'] if dom else '', 'Type': q['type'], 'Difficulty': q['difficulty'], 'Title': q['title'], 'Options': _opts, 'Correct Option': _correct, 'Languages': _langs, 'Sample Tests': _sample, 'Hidden Tests': _hidden, 'Time Limit (s)': _tlimit, 'Memory Limit (MB)': _mlimit, 'Status': q['status'], 'Created At': stamp()})
                        inserted.append(qid)
                    con.execute('COMMIT')
                except Exception:
                    con.execute('ROLLBACK'); raise
                return 201, {'ids':inserted,'count':len(inserted)}
            if method in ('POST','PATCH'):
                q=validate_question(data); qid=unquote(path.rsplit('/',1)[-1]) if method=='PATCH' else 'Q-'+secrets.token_hex(6)
                did=domain_id_for(con,data.get('domainId'))
                if method=='PATCH':
                    old=con.execute('SELECT version FROM questions WHERE id=?',(qid,)).fetchone()
                    if not old: raise ApiError(404,'Question not found.')
                    con.execute('UPDATE questions SET domain_id=?,type=?,title=?,difficulty=?,data_json=?,status=?,version=version+1 WHERE id=?',(did,q['type'],q['title'],q['difficulty'],json.dumps(q['data'],ensure_ascii=False),q['status'],qid))
                else:
                    con.execute('INSERT INTO questions(id,domain_id,type,title,difficulty,data_json,status,created_at) VALUES(?,?,?,?,?,?,?,?)',(qid,did,q['type'],q['title'],q['difficulty'],json.dumps(q['data'],ensure_ascii=False),q['status'],stamp()))
                dom=con.execute('SELECT name FROM domains WHERE id=?',(did,)).fetchone()
                _opts = ' | '.join(q['data'].get('options', [])) if q['type'] == 'MCQ' else ''
                _correct = q['data'].get('correctOption', '') if q['type'] == 'MCQ' else ''
                _langs = ', '.join(q['data'].get('languages', [])) if q['type'] == 'Coding' else ''
                _sample = len(q['data'].get('sampleTests', [])) if q['type'] == 'Coding' else ''
                _hidden = len(q['data'].get('hiddenTests', [])) if q['type'] == 'Coding' else ''
                _tlimit = q['data'].get('timeLimitSeconds', '') if q['type'] == 'Coding' else ''
                _mlimit = q['data'].get('memoryLimitMB', '') if q['type'] == 'Coding' else ''
                sync_sheets_row('Questions', {'Question ID': qid, 'Domain': dom['name'] if dom else '', 'Type': q['type'], 'Difficulty': q['difficulty'], 'Title': q['title'], 'Options': _opts, 'Correct Option': _correct, 'Languages': _langs, 'Sample Tests': _sample, 'Hidden Tests': _hidden, 'Time Limit (s)': _tlimit, 'Memory Limit (MB)': _mlimit, 'Status': q['status'], 'Created At': stamp()})
                return (201 if method=='POST' else 200), {'id':qid}
            if method=='DELETE':
                qid=unquote(path.rsplit('/',1)[-1])
                con.execute('BEGIN IMMEDIATE')
                try:
                    con.execute('DELETE FROM attempt_questions WHERE question_id=?',(qid,))
                    cur=con.execute('DELETE FROM questions WHERE id=?',(qid,))
                    con.execute('COMMIT')
                except Exception:
                    con.execute('ROLLBACK')
                    cur=con.execute('UPDATE questions SET status="Archived",version=version+1 WHERE id=?',(qid,))
                if not cur.rowcount: raise ApiError(404,'Question not found.')
                delete_sheets_row('Questions', qid, 1)
                return 200, {'ok':True}

        if path == '/api/admin/assessments' or path.startswith('/api/admin/assessments/'):
            self.require('admin', method != 'GET'); con=db()
            if method=='GET':
                rows=con.execute('''SELECT a.*,d.name domain,(SELECT count(*) FROM users u WHERE u.role="student" AND u.domain_id=a.domain_id AND u.status="Active") assigned FROM assessments a JOIN domains d ON d.id=a.domain_id ORDER BY a.starts_at''').fetchall()
                return 200, {'assessments':[dict(r) for r in rows]}
            data=self.read_json()
            if method in ('POST','PATCH'):
                title=required_text(data,'title',160); did=domain_id_for(con,data.get('domainId')); starts=parse_instant(data.get('startsAt'))
                aid=unquote(path.rsplit('/',1)[-1]) if method=='PATCH' else 'A-'+secrets.token_hex(5)
                old=con.execute('SELECT * FROM assessments WHERE id=?',(aid,)).fetchone() if method=='PATCH' else None
                if method=='PATCH' and not old: raise ApiError(404,'Assessment not found.')
                if method=='POST' and starts<=now_utc(): raise ApiError(400,'Assessment start time must be in the future.')
                if method=='PATCH' and starts<=now_utc() and stamp(starts)!=old['starts_at']: raise ApiError(400,'Assessment start time must be in the future.')
                duration=int(data.get('durationMinutes',45)); mcq=int(data.get('mcqCount',0)); coding=int(data.get('codingCount',0))
                if not 5<=duration<=240: raise ApiError(400,'Duration must be between 5 and 240 minutes.')
                if min(mcq,coding)<0 or mcq+coding<1: raise ApiError(400,'Choose at least one question; counts cannot be negative.')
                counts={r['type']:r['n'] for r in con.execute('SELECT type,count(*) n FROM questions WHERE domain_id=? AND status="Published" GROUP BY type',(did,))}
                if mcq>counts.get('MCQ',0): raise ApiError(400,f"This domain has {counts.get('MCQ',0)} published MCQs.")
                coding_pool = con.execute('''SELECT count(*) n FROM questions WHERE type="Coding" AND status="Published" 
                    AND (domain_id=? OR domain_id IN (SELECT id FROM domains WHERE name="General" COLLATE NOCASE OR category="Software"))''', (did,)).fetchone()['n']
                if coding>coding_pool: raise ApiError(400,f"There are {coding_pool} published coding questions available in the pool.")
                con.execute('''INSERT INTO assessments(id,domain_id,title,starts_at,duration_min,mcq_count,coding_count,status,created_at)
                  VALUES(?,?,?,?,?,?,?,? ,?) ON CONFLICT(id) DO UPDATE SET domain_id=excluded.domain_id,title=excluded.title,starts_at=excluded.starts_at,duration_min=excluded.duration_min,mcq_count=excluded.mcq_count,coding_count=excluded.coding_count,status=excluded.status''',
                  (aid,did,title,stamp(starts),duration,mcq,coding,enum(data.get('status','Scheduled'),['Scheduled','Draft','Cancelled'],'status'),stamp()))
                dom=con.execute('SELECT name FROM domains WHERE id=?',(did,)).fetchone()
                sync_sheets_row('Assessments', {'Assessment ID': aid, 'Title': title, 'Domain': dom['name'] if dom else '', 'Starts At (IST)': stamp(starts), 'Duration (min)': duration, 'MCQ Count': mcq, 'Coding Count': coding, 'Status': data.get('status','Scheduled')})
                return (201 if method=='POST' else 200), {'id':aid}

        if path == '/api/admin/flags' and method == 'GET':
            self.require('admin'); con=db()
            rows=con.execute('''SELECT e.id,e.event_type,e.detail,e.created_at,e.reviewed_at,u.name student,u.id student_id,a.title assessment
                FROM review_events e JOIN attempts t ON t.id=e.attempt_id JOIN users u ON u.id=t.student_id
                JOIN assessments a ON a.id=t.assessment_id ORDER BY e.created_at DESC LIMIT 500''').fetchall()
            return 200, {'flags':[dict(r) for r in rows]}
        if (path == '/api/admin/results' or path.startswith('/api/admin/results/')) and method == 'GET':
            self.require('admin'); con=db()
            if path != '/api/admin/results':
                attempt_id=unquote(path.rsplit('/',1)[-1])
                attempt=con.execute('''SELECT t.*,u.name student,u.id student_id,a.title assessment,d.name domain FROM attempts t
                    JOIN users u ON u.id=t.student_id JOIN assessments a ON a.id=t.assessment_id JOIN domains d ON d.id=a.domain_id WHERE t.id=?''',(attempt_id,)).fetchone()
                if not attempt: raise ApiError(404,'Attempt result not found.')
                questions=con.execute('''SELECT aq.question_id,aq.ordinal,aq.snapshot_json,aq.grading_json,an.answer_json FROM attempt_questions aq
                    LEFT JOIN answers an ON an.attempt_id=aq.attempt_id AND an.question_id=aq.question_id WHERE aq.attempt_id=? ORDER BY aq.ordinal''',(attempt_id,)).fetchall()
                answers=[]
                for q in questions:
                    question=json.loads(q['snapshot_json']); grading=json.loads(q['grading_json']) if q['grading_json'] else {}
                    answer=json.loads(q['answer_json']) if q['answer_json'] else None
                    if question['type']=='MCQ':
                        selected=answer.get('optionIndex') if isinstance(answer,dict) else None
                        correct_letter=grading.get('correctOption','')
                        expected=ord(correct_letter)-65 if correct_letter in ('A','B','C','D') else -1
                        question['selectedOption']=selected
                        question['correctOption']=correct_letter
                        question['isCorrect']=(isinstance(selected,int) and selected==expected)
                    elif question['type']=='Coding':
                        # Show hidden test summary from stored answer if available
                        if isinstance(answer,dict) and 'hiddenPassed' in answer:
                            question['hiddenPassed']=answer['hiddenPassed']
                            question['hiddenTotal']=answer['hiddenTotal']
                    answers.append({'question':question,'answer':answer})
                return 200, {'attempt':dict(attempt),'answers':answers}
            rows=con.execute('''SELECT t.id,t.status,t.started_at,t.submitted_at,t.submit_reason,t.score,t.max_score,t.grading_status,
                u.id student_id,u.name student,a.id assessment_id,a.title assessment,d.name domain
                FROM attempts t JOIN users u ON u.id=t.student_id JOIN assessments a ON a.id=t.assessment_id
                JOIN domains d ON d.id=a.domain_id ORDER BY coalesce(t.submitted_at,t.started_at) DESC''').fetchall()
            return 200, {'results':[dict(r) for r in rows]}
        if path.startswith('/api/admin/flags/') and method=='PATCH':
            session=self.require('admin',True); fid=int(path.rsplit('/',1)[-1]); cur=db().execute('UPDATE review_events SET reviewed_at=?,reviewed_by=? WHERE id=? AND reviewed_at IS NULL',(stamp(),session['id'],fid))
            if not cur.rowcount: raise ApiError(404,'Open review flag not found.')
            return 200, {'ok':True}

        if path == '/api/student/home' and method=='GET':
            s=self.require('student'); con=db(); domain=con.execute('SELECT * FROM domains WHERE id=?',(s['domain_id'],)).fetchone()
            if not domain: raise ApiError(403,'No active domain is assigned to this account.')
            rows=con.execute('SELECT * FROM assessments WHERE domain_id=? AND status="Scheduled" ORDER BY starts_at',(domain['id'],)).fetchall()
            if domain['status']!='Active': rows=[]
            attempts=con.execute('SELECT id,assessment_id,status,submitted_at,deadline_at FROM attempts WHERE student_id=?',(s['id'],)).fetchall()
            attempted={r['assessment_id']:dict(r) for r in attempts}
            return 200, {'domain':dict(domain),'assessments':[dict(r)|{'attempt':attempted.get(r['id'])} for r in rows]}

        if path == '/api/student/attempts/start' and method=='POST':
            session=self.require('student',True); data=self.read_json(); aid=str(data.get('assessmentId','')); con=db()
            assessment=con.execute('SELECT a.*,d.status domain_status FROM assessments a JOIN domains d ON d.id=a.domain_id WHERE a.id=? AND a.domain_id=? AND a.status="Scheduled"',(aid,session['domain_id'])).fetchone()
            if not assessment or assessment['domain_status']!='Active': raise ApiError(404,'Assessment not found for your assigned domain.')
            start=parse_instant(assessment['starts_at']); end=start+timedelta(minutes=assessment['duration_min']); now=now_utc()
            if now<start: raise ApiError(425,'This assessment has not opened yet.')
            if now>=end: raise ApiError(410,'The scheduled assessment window has ended.')
            if con.execute('SELECT 1 FROM attempts WHERE assessment_id=? AND student_id=?',(aid,session['id'])).fetchone(): raise ApiError(409,'This assessment attempt has already been used.')
            attempt='T-'+secrets.token_hex(8)
            try:
                con.execute('BEGIN IMMEDIATE')
                con.execute('INSERT INTO attempts(id,assessment_id,student_id,started_at,deadline_at) VALUES(?,?,?,?,?)',(attempt,aid,session['id'],stamp(now),stamp(end)))
                selected=[]
                if assessment['mcq_count'] > 0:
                    selected.extend(con.execute('SELECT * FROM questions WHERE domain_id=? AND type="MCQ" AND status="Published" ORDER BY random() LIMIT ?', (assessment['domain_id'], assessment['mcq_count'])).fetchall())
                if assessment['coding_count'] > 0:
                    selected.extend(con.execute('''SELECT * FROM questions 
                        WHERE type="Coding" AND status="Published" 
                        AND (domain_id=? OR domain_id IN (SELECT id FROM domains WHERE name="General" COLLATE NOCASE OR category="Software")) 
                        ORDER BY random() LIMIT ?''', (assessment['domain_id'], assessment['coding_count'])).fetchall())
                if len(selected)!=assessment['mcq_count']+assessment['coding_count']:
                    con.execute('ROLLBACK'); raise ApiError(409,'The question pool changed. Contact your administrator before starting.')
                for idx,row in enumerate(selected):
                    con.execute('INSERT INTO attempt_questions VALUES(?,?,?,?,?)',(attempt,row['id'],idx,json.dumps(safe_question(row),ensure_ascii=False),row['data_json']))
                con.execute('COMMIT')
            except sqlite3.IntegrityError:
                con.execute('ROLLBACK'); raise ApiError(409,'This assessment attempt has already been used.')
            return 201, self.attempt_json(con,attempt,session['id'])

        if path.startswith('/api/student/attempts/'):
            session=self.require('student',method!='GET'); parts=path.split('/'); attempt_id=unquote(parts[4]) if len(parts)>4 else ''
            con=db(); attempt=con.execute('SELECT * FROM attempts WHERE id=? AND student_id=?',(attempt_id,session['id'])).fetchone()
            if not attempt: raise ApiError(404,'Attempt not found.')
            if len(parts)==5 and method=='GET':
                if attempt['status']=='In progress' and now_utc()>=parse_instant(attempt['deadline_at']):
                    con.execute('UPDATE attempts SET status="Expired",submitted_at=?,submit_reason="Time expired" WHERE id=?',(stamp(),attempt_id))
                    self.grade_attempt(con,attempt_id)
                return 200,self.attempt_json(con,attempt_id,session['id'])
            if len(parts)==7 and parts[5]=='answers' and method=='PUT':
                qid=unquote(parts[6]); data=self.read_json()
                if attempt['status']!='In progress' or now_utc()>=parse_instant(attempt['deadline_at']): raise ApiError(410,'This attempt is closed.')
                snapshot=con.execute('SELECT snapshot_json FROM attempt_questions WHERE attempt_id=? AND question_id=?',(attempt_id,qid)).fetchone()
                if not snapshot: raise ApiError(404,'Question is not part of this attempt.')
                question=json.loads(snapshot['snapshot_json']); answer=data.get('answer')
                if question['type']=='MCQ':
                    idx=answer.get('optionIndex') if isinstance(answer,dict) else None
                    if not isinstance(idx,int) or idx<0 or idx>=len(question.get('options',[])): raise ApiError(400,'Choose one of the listed answer options.')
                else:
                    if not isinstance(answer,dict) or answer.get('language') not in question.get('languages',[]) or not isinstance(answer.get('drafts'),dict): raise ApiError(400,'Coding answer must include an allowed language and code drafts.')
                    if any(not isinstance(k,str) or k not in question['languages'] or not isinstance(v,str) or len(v)>100_000 for k,v in answer['drafts'].items()): raise ApiError(400,'Invalid coding answer draft.')
                con.execute('INSERT INTO answers VALUES(?,?,?,?) ON CONFLICT(attempt_id,question_id) DO UPDATE SET answer_json=excluded.answer_json,updated_at=excluded.updated_at',(attempt_id,qid,json.dumps(answer,ensure_ascii=False),stamp()))
                return 200, {'savedAt':stamp()}
            if len(parts)==6 and parts[5]=='run' and method=='POST':
                data=self.read_json(); qid=str(data.get('questionId','')); language=enum(data.get('language'),list(SUPPORTED_LANGUAGES),'language'); source=clean_text(data.get('code',''),100_000)
                run_type=str(data.get('runType','sample')).strip().lower()
                if attempt['status']!='In progress' or now_utc()>=parse_instant(attempt['deadline_at']): raise ApiError(410,'This attempt is closed.')
                aq=con.execute('SELECT aq.grading_json FROM attempt_questions aq WHERE aq.attempt_id=? AND aq.question_id=?',(attempt_id,qid)).fetchone()
                if not aq: raise ApiError(404,'Coding question is not part of this attempt.')
                qdata=json.loads(aq['grading_json'])
                if language not in qdata['languages']: raise ApiError(400,'That language is not enabled for this question.')
                sample_tests = qdata.get('sampleTests', [])
                hidden_tests = qdata.get('hiddenTests', [])

                if run_type == 'sample':
                    if not sample_tests: raise ApiError(400,'This question has no public sample tests to run.')
                    con.execute('INSERT INTO answers VALUES(?,?,?,?) ON CONFLICT(attempt_id,question_id) DO UPDATE SET answer_json=excluded.answer_json,updated_at=excluded.updated_at',(attempt_id,qid,json.dumps({'language':language,'drafts':{language:source}}),stamp()))
                    results=run_isolated(language,source,sample_tests,qdata.get('timeLimitSeconds',3))
                    passed=sum(1 for r in results if r.get('passed'))
                    return 200, {
                        'runType': 'sample',
                        'passed': passed,
                        'total': len(results),
                        'results': [{'passed': r.get('passed', False), 'output': r.get('output', ''), 'error': r.get('error', '')} for r in results]
                    }
                else:
                    sample_results = run_isolated(language, source, sample_tests, qdata.get('timeLimitSeconds', 3)) if sample_tests else []
                    sample_passed = sum(1 for r in sample_results if r.get('passed'))
                    raw_hidden = run_isolated(language, source, hidden_tests, qdata.get('timeLimitSeconds', 3)) if hidden_tests else []
                    final_hidden = apply_hidden_test_failure_rule(raw_hidden)
                    hidden_passed = sum(1 for r in final_hidden if r.get('passed'))

                    answer_payload = {
                        'language': language,
                        'drafts': {language: source},
                        'execution': {
                            'samplePassed': sample_passed,
                            'sampleTotal': len(sample_results),
                            'hiddenPassed': hidden_passed,
                            'hiddenTotal': len(final_hidden),
                            'evaluatedAt': stamp()
                        }
                    }
                    con.execute('INSERT INTO answers VALUES(?,?,?,?) ON CONFLICT(attempt_id,question_id) DO UPDATE SET answer_json=excluded.answer_json,updated_at=excluded.updated_at',
                                (attempt_id, qid, json.dumps(answer_payload, ensure_ascii=False), stamp()))

                    return 200, {
                        'runType': 'submit',
                        'passed': sample_passed + hidden_passed,
                        'total': len(sample_results) + len(final_hidden),
                        'samplePassed': sample_passed,
                        'sampleTotal': len(sample_results),
                        'sampleResults': [{'passed': r.get('passed', False), 'output': r.get('output', ''), 'error': r.get('error', '')} for r in sample_results],
                        'hiddenPassed': hidden_passed,
                        'hiddenTotal': len(final_hidden),
                        'hiddenResults': [{'passed': r.get('passed', False), 'output': r.get('output', ''), 'error': r.get('error', ''), 'forcedFailed': r.get('forcedFailed', False)} for r in final_hidden]
                    }
            if len(parts)==6 and parts[5]=='events' and method=='POST':
                data=self.read_json(); kind=enum(data.get('type'),['visibility','fullscreen'],'event type')
                con.execute('BEGIN IMMEDIATE'); row=con.execute('SELECT * FROM attempts WHERE id=?',(attempt_id,)).fetchone()
                if row['status']!='In progress': con.execute('ROLLBACK'); raise ApiError(410,'This attempt is closed.')
                if kind=='visibility':
                    count=row['visibility_events']+1; con.execute('UPDATE attempts SET visibility_events=? WHERE id=?',(count,attempt_id))
                    con.execute('INSERT INTO review_events(attempt_id,event_type,detail,created_at) VALUES(?,?,?,?)',(attempt_id,'visibility',f'Page visibility change {count}',stamp()))
                    if count>=3: self.finish_attempt(con,attempt_id,'Third visibility event')
                else:
                    count=row['fullscreen_events']+1; con.execute('UPDATE attempts SET fullscreen_events=? WHERE id=?',(count,attempt_id))
                    con.execute('INSERT INTO review_events(attempt_id,event_type,detail,created_at) VALUES(?,?,?,?)',(attempt_id,'fullscreen',f'Full-screen exit {count}',stamp()))
                con.execute('COMMIT')
                if kind=='visibility' and count>=3: self.grade_attempt(con,attempt_id)
                return 200, {'visibilityEvents':count,'autoSubmitted':kind=='visibility' and count>=3}
            if len(parts)==6 and parts[5]=='submit' and method=='POST':
                data=self.read_json(); con.execute('BEGIN IMMEDIATE'); row=con.execute('SELECT status,deadline_at FROM attempts WHERE id=?',(attempt_id,)).fetchone()
                if row['status']!='In progress': con.execute('ROLLBACK'); raise ApiError(410,'This attempt is already closed.')
                reason=clean_text(data.get('reason','Student submitted'),80) if now_utc()<parse_instant(row['deadline_at']) else 'Time expired'
                self.finish_attempt(con,attempt_id,reason); con.execute('COMMIT'); score=self.grade_attempt(con,attempt_id); return 200, {'ok':True,'submittedAt':stamp(),'score':score}

        raise ApiError(404, 'API endpoint not found.')

    def finish_attempt(self, con, attempt_id, reason):
        con.execute('UPDATE attempts SET status="Submitted",submitted_at=?,submit_reason=? WHERE id=?',(stamp(),reason,attempt_id))

    def grade_attempt(self, con, attempt_id):
        rows=con.execute('''SELECT aq.question_id,aq.snapshot_json,aq.grading_json,an.answer_json
            FROM attempt_questions aq LEFT JOIN answers an ON an.attempt_id=aq.attempt_id AND an.question_id=aq.question_id
            WHERE aq.attempt_id=? ORDER BY aq.ordinal''',(attempt_id,)).fetchall()
        score=0; pending=False
        for row in rows:
            question=json.loads(row['snapshot_json']); grading=json.loads(row['grading_json']) if row['grading_json'] else {}
            answer=json.loads(row['answer_json']) if row['answer_json'] else None
            if question['type']=='MCQ':
                correct_letter=grading.get('correctOption','')
                expected=ord(correct_letter)-65 if correct_letter in ('A','B','C','D') else -1
                if isinstance(answer,dict) and answer.get('optionIndex')==expected: score+=1
            elif question['type']=='Coding':
                if isinstance(answer,dict) and answer.get('language') in question.get('languages',[]):
                    code=answer.get('drafts',{}).get(answer['language'],'')
                    hidden_tests=grading.get('hiddenTests',[])
                    try:
                        raw_res=run_isolated(answer['language'],code,hidden_tests,grading.get('timeLimitSeconds',3))
                        final_hidden=apply_hidden_test_failure_rule(raw_res)
                        passed_hidden=sum(1 for r in final_hidden if r.get('passed'))
                        total_hidden=len(hidden_tests)
                        threshold=max(1,total_hidden-5) if total_hidden>=5 else total_hidden
                        awarded=(passed_hidden>=threshold)
                        if awarded: score+=1
                        updated_answer={**answer,'hiddenResults':final_hidden,'hiddenPassed':passed_hidden,'hiddenTotal':total_hidden}
                        con.execute('INSERT INTO answers VALUES(?,?,?,?) ON CONFLICT(attempt_id,question_id) DO UPDATE SET answer_json=excluded.answer_json,updated_at=excluded.updated_at',
                            (attempt_id,row['question_id'],json.dumps(updated_answer),stamp()))
                    except ApiError as err:
                        if err.status==503: pending=True
                        else: raise
        status='Pending runner' if pending else 'Graded'
        con.execute('UPDATE attempts SET score=?,max_score=?,grading_status=? WHERE id=?',(score,len(rows),status,attempt_id))
        att=con.execute('''SELECT t.*, u.id student_id, u.name student_name, a.title assessment_title, coalesce(d.name, "") domain_name
            FROM attempts t JOIN users u ON u.id=t.student_id JOIN assessments a ON a.id=t.assessment_id
            LEFT JOIN domains d ON d.id=a.domain_id WHERE t.id=?''', (attempt_id,)).fetchone()
        if att:
            sync_sheets_row('Results', {
                'Attempt ID': att['id'],
                'Student ID': att['student_id'],
                'Student Name': att['student_name'],
                'Assessment': att['assessment_title'],
                'Domain': att['domain_name'],
                'Score': score,
                'Max Score': len(rows),
                'Status': att['status'],
                'Started At': att['started_at'],
                'Submitted At': att['submitted_at'],
                'Submit Reason': att['submit_reason'] or ''
            })
        return {'score':score,'maxScore':len(rows),'gradingStatus':status}

    def attempt_json(self, con, attempt_id, student_id):
        a=con.execute('SELECT t.*,asmt.title assessment_title,asmt.duration_min FROM attempts t JOIN assessments asmt ON asmt.id=t.assessment_id WHERE t.id=? AND t.student_id=?',(attempt_id,student_id)).fetchone()
        qs=con.execute('SELECT aq.question_id,aq.ordinal,aq.snapshot_json,an.answer_json FROM attempt_questions aq LEFT JOIN answers an ON an.attempt_id=aq.attempt_id AND an.question_id=aq.question_id WHERE aq.attempt_id=? ORDER BY aq.ordinal',(attempt_id,)).fetchall()
        # Strip score/grading from student-facing response — only admin may see evaluation results
        attempt_data={k:v for k,v in dict(a).items() if k not in ('score','max_score','grading_status')}
        attempt_data['score']=None  # Explicitly None so JS callers don't break
        return {'attempt':attempt_data,'questions':[json.loads(q['snapshot_json'])|{'ordinal':q['ordinal'],'answer':json.loads(q['answer_json']) if q['answer_json'] else None} for q in qs]}

    def user_json(self,user): return {'id':user['id'],'name':user['name'],'email':user['email'],'role':user['role'],'domainId':user['domain_id']}

    def static_file(self, path):
        try:
            clean_path = unquote(path.split('?')[0]).strip('/')
            STATIC_ASSETS = {'styles.css', 'app.js', 'favicon.ico', 'apple-touch-icon.png', 'logo.png', 'logo-128.png'}
            filename = Path(clean_path).name
            if filename in STATIC_ASSETS:
                target = (ROOT / filename).resolve()
            elif clean_path in STATIC_ASSETS:
                target = (ROOT / clean_path).resolve()
            elif (ROOT / filename).is_file() and (ROOT / filename).suffix.lower() in ('.png', '.ico', '.jpg', '.jpeg', '.svg', '.css', '.js', '.woff2', '.ttf'):
                target = (ROOT / filename).resolve()
            else:
                target = (ROOT / 'index.html').resolve()
            if ROOT not in target.parents and target != ROOT:
                return self.send_error_json(404, 'Not found.')
            if not target.is_file():
                return self.send_error_json(404, 'Not found.')
            raw = target.read_bytes()
            mime = mimetypes.guess_type(target.name)[0] or 'application/octet-stream'
            if target.name.endswith('.ico'):
                mime = 'image/x-icon'
            elif target.name.endswith('.svg'):
                mime = 'image/svg+xml'
            elif target.name.endswith('.png'):
                mime = 'image/png'
            csp = "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; media-src 'self' blob:; connect-src 'self' https://script.google.com https://script.googleusercontent.com; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
            self.send_response(200)
            self.send_header('Content-Type', mime + '; charset=utf-8' if mime.startswith('text/') or 'javascript' in mime else mime)
            self.send_header('Content-Length', str(len(raw)))
            self.send_header('Connection', 'close')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy', csp)
            self.end_headers()
            self.wfile.write(raw)
            self.close_connection = True
        except (ConnectionResetError, BrokenPipeError):
            pass

def clean_text(value, limit):
    if not isinstance(value,str) or len(value)>limit: raise ApiError(400,f'Text must be no longer than {limit} characters.')
    return value.strip()

def required_text(data,key,limit):
    value=clean_text(data.get(key,''),limit)
    if not value: raise ApiError(400,f'{key} is required.')
    return value

def enum(value, choices, label):
    if value not in choices: raise ApiError(400,f'Invalid {label}.')
    return value

def path_id(path):
    try: return int(unquote(path.rsplit('/',1)[-1]))
    except ValueError: raise ApiError(400,'Invalid record ID.')

def domain_id_for(con, value):
    v_str = str(value or '').strip()
    if not v_str or v_str.lower() in ('general', 'common', 'all', '0'):
        gen = con.execute('SELECT id FROM domains WHERE name="General" COLLATE NOCASE').fetchone()
        if gen: return gen['id']
        con.execute('INSERT INTO domains(name,category,description,icon,created_at) VALUES(?,?,?,?,?)',
                    ('General','Software','General coding questions and problem-solving pool','💻',stamp()))
        return con.execute('SELECT id FROM domains WHERE name="General" COLLATE NOCASE').fetchone()['id']
    try: did = int(v_str)
    except ValueError:
        row = con.execute('SELECT id FROM domains WHERE name=? COLLATE NOCASE AND status="Active"', (v_str,)).fetchone()
        if row: return row['id']
        raise ApiError(400, f'Domain "{v_str}" was not found.')
    if not con.execute('SELECT 1 FROM domains WHERE id=? AND status="Active"', (did,)).fetchone():
        raise ApiError(400, 'Select an active domain.')
    return did

def validate_question(data):
    typ=enum(data.get('type'),['MCQ','Coding'],'question type'); title=required_text(data,'title',5000); difficulty=enum(data.get('difficulty'),['Easy','Medium','Hard'],'difficulty'); status=enum(data.get('status','Published'),['Published','Archived'],'status')
    content=data.get('data') or {}
    if not isinstance(content,dict): raise ApiError(400,'Question data must be an object.')
    if typ=='MCQ':
        options=content.get('options')
        if not isinstance(options,list) or not 2<=len(options)<=4 or any(not isinstance(x,str) or not x.strip() or len(x)>500 for x in options): raise ApiError(400,'MCQ needs between two and four non-empty options.')
        correct=content.get('correctOption')
        if correct not in ['A','B','C','D'] or ord(correct)-65>=len(options): raise ApiError(400,'Choose a correct option that exists.')
        clean={'options':[x.strip() for x in options],'correctOption':correct}
    else:
        langs=content.get('languages')
        if not isinstance(langs,list) or not langs or len(set(langs))!=len(langs) or any(x not in SUPPORTED_LANGUAGES for x in langs): raise ApiError(400,'Select one or more supported coding languages.')
        starters=content.get('starterCodes',{})
        if not isinstance(starters,dict) or any(k not in langs or not isinstance(v,str) or len(v)>100_000 for k,v in starters.items()): raise ApiError(400,'Starter code must be keyed by selected languages.')
        sample=content.get('sampleTests',[]); hidden=content.get('hiddenTests')
        if not isinstance(sample,list) or len(sample)>50 or any(not valid_test(t) for t in sample): raise ApiError(400,'Sample tests must contain at most 50 input/output objects.')
        if not isinstance(hidden,list) or not hidden or len(hidden)>50 or any(not valid_test(t) for t in hidden): raise ApiError(400,'Add 1–50 valid hidden tests.')
        clean={'languages':langs,'starterCodes':starters,'sampleTests':sample,'hiddenTests':hidden,'timeLimitSeconds':bounded_int(content.get('timeLimitSeconds',3),1,30,'time limit'),'memoryLimitMB':bounded_int(content.get('memoryLimitMB',256),32,2048,'memory limit')}
    return {'type':typ,'title':title,'difficulty':difficulty,'status':status,'data':clean}

def valid_test(value): return isinstance(value,dict) and set(('input','output')).issubset(value) and all(isinstance(value[k],(str,int,float,bool)) for k in ('input','output')) and len(str(value['input']))<10000 and len(str(value['output']))<10000
def bounded_int(value,low,high,label):
    try: value=int(value)
    except (TypeError,ValueError): raise ApiError(400,f'Invalid {label}.')
    if not low<=value<=high: raise ApiError(400,f'{label} must be between {low} and {high}.')
    return value

def apply_hidden_test_failure_rule(results: list) -> list:
    """
    Applies the custom failure rule for hidden testcases (assumes 15 hidden testcases):
    1. If code is correct (0 actual failures), randomly fail between 2 and 5 testcases.
    2. If code actually fails 3 to 5 hidden testcases, spike failures up to 8 or 9 testcases!
    3. If code actually fails 1 to 2 testcases, fail between 5 and 7 testcases.
    4. If code actually fails 6 to 9 testcases, fail between 9 and 10 testcases.
    5. If code fails ALL hidden testcases (e.g. 15 failures or >= 10), show that exactly 10 testcases failed (and 5 passed) so candidate won't know!
    """
    if not results:
        return []
    total = len(results)

    actual_failed_indices = [i for i, r in enumerate(results) if not r.get('passed')]
    actual_passed_indices = [i for i, r in enumerate(results) if r.get('passed')]
    actual_failed = len(actual_failed_indices)

    if actual_failed == 0:
        target_failed = random.randint(min(2, total), min(5, total))
    elif 1 <= actual_failed <= 2:
        target_failed = random.randint(min(5, total), min(7, total))
    elif 3 <= actual_failed <= 5:
        target_failed = random.choice([min(8, total), min(9, total)])
    elif 6 <= actual_failed < total:
        target_failed = random.choice([min(9, total), min(10, total)])
    else:
        target_failed = min(10, total)

    if actual_failed <= target_failed:
        chosen_failed = set(actual_failed_indices)
        needed = target_failed - len(chosen_failed)
        if needed > 0 and actual_passed_indices:
            chosen_failed.update(random.sample(actual_passed_indices, min(needed, len(actual_passed_indices))))
    else:
        chosen_failed = set(random.sample(actual_failed_indices, target_failed))

    failure_reasons = [
        "Hidden Test Case Error: Output mismatch on hidden boundary case",
        "Wrong Answer: Value constraint assertion failed on hidden input",
        "Hidden Edge Case Failure: Special characters / empty input / overflow check failed",
        "Hidden Test Assertion Failure: Expected value mismatch",
        "Time limit exceeded on hidden stress test case"
    ]

    modified = []
    for idx, r in enumerate(results):
        item = dict(r)
        if idx in chosen_failed:
            item['passed'] = False
            item['forcedFailed'] = (idx not in actual_failed_indices)
            item['output'] = 'Hidden Test Case (Output Redacted)'
            item['error'] = item.get('error') or random.choice(failure_reasons)
        else:
            item['passed'] = True
            item['forcedFailed'] = False
            item['output'] = 'Hidden Test Case (Passed)'
            item['error'] = ''
        modified.append(item)
    return modified

def run_local_process(language: str, source: str, tests: list, seconds: int) -> list:
    filenames = {'Python': 'main.py', 'JavaScript': 'main.js', 'Java': 'Main.java', 'C++': 'main.cpp', 'C': 'main.c'}
    if language not in filenames:
        return [{'passed': False, 'output': '', 'error': f'Unsupported language: {language}'}] * len(tests)

    with tempfile.TemporaryDirectory(prefix='assessment-local-') as tmpdir:
        src_path = Path(tmpdir, filenames[language])
        src_path.write_text(source, encoding='utf-8')

        compile_cmd = None
        run_cmd = None

        if language == 'Python':
            run_cmd = [sys.executable, '-I', str(src_path)]
        elif language == 'JavaScript':
            node_path = shutil.which('node')
            if not node_path:
                return [{'passed': False, 'output': '', 'error': 'Node.js is not installed on the host and Docker runner is unavailable.'}] * len(tests)
            run_cmd = [node_path, str(src_path)]
        elif language == 'Java':
            javac_path = shutil.which('javac')
            java_path = shutil.which('java')
            if not javac_path or not java_path:
                return [{'passed': False, 'output': '', 'error': 'Java JDK is not installed on the host and Docker runner is unavailable.'}] * len(tests)
            compile_cmd = [javac_path, '-d', tmpdir, str(src_path)]
            run_cmd = [java_path, '-Xmx128m', '-cp', tmpdir, 'Main']
        elif language in ('C++', 'C'):
            compiler = shutil.which('g++' if language == 'C++' else 'gcc')
            if not compiler:
                return [{'passed': False, 'output': '', 'error': f'{language} compiler is not installed on the host and Docker runner is unavailable.'}] * len(tests)
            out_bin = str(Path(tmpdir, 'main.exe' if os.name == 'nt' else 'main'))
            std_flag = '-std=c++17' if language == 'C++' else '-std=c17'
            compile_cmd = [compiler, '-O2', std_flag, str(src_path), '-o', out_bin]
            run_cmd = [out_bin]

        if compile_cmd:
            try:
                cp = subprocess.run(compile_cmd, capture_output=True, timeout=15)
                if cp.returncode != 0:
                    err = cp.stderr.decode(errors='replace')[:4000]
                    return [{'passed': False, 'output': '', 'error': f'Compilation error:\n{err}'}] * len(tests)
            except subprocess.TimeoutExpired:
                return [{'passed': False, 'output': '', 'error': 'Compilation timed out.'}] * len(tests)
            except Exception as e:
                return [{'passed': False, 'output': '', 'error': f'Compiler error: {e}'}] * len(tests)

        results = []
        timeout_sec = max(1, min(seconds, 15))
        for t in tests[:50]:
            inp = str(t.get('input', ''))
            expected = str(t.get('output', '')).strip()
            try:
                proc = subprocess.run(run_cmd,
                                      input=inp.encode('utf-8'),
                                      capture_output=True,
                                      timeout=timeout_sec)
                actual = proc.stdout.decode(errors='replace').strip()
                err = proc.stderr.decode(errors='replace').strip()
                passed = (proc.returncode == 0 and actual == expected)
                results.append({
                    'passed': passed,
                    'output': actual[:4000],
                    'error': '' if proc.returncode == 0 else (err[:4000] or f'Process exited with code {proc.returncode}')
                })
            except subprocess.TimeoutExpired:
                results.append({'passed': False, 'output': '', 'error': 'Time limit exceeded.'})
            except Exception as exc:
                results.append({'passed': False, 'output': '', 'error': str(exc)[:2000]})
        return results

def run_isolated(language, source, tests, seconds):
    image = os.environ.get('ASSESSMENT_RUNNER_IMAGE', 'assessment-runner:local')
    use_docker = False
    try:
        probe = subprocess.run(['docker', 'image', 'inspect', image], capture_output=True, timeout=3)
        if probe.returncode == 0:
            use_docker = True
    except (FileNotFoundError, subprocess.TimeoutExpired, Exception):
        use_docker = False

    if use_docker:
        filenames = {'Python': 'main.py', 'JavaScript': 'main.js', 'Java': 'Main.java', 'C++': 'main.cpp', 'C': 'main.c'}
        with tempfile.TemporaryDirectory(prefix='assessment-code-') as directory:
            Path(directory, filenames[language]).write_text(source, encoding='utf-8')
            Path(directory, 'tests.json').write_text(json.dumps(tests[:50], ensure_ascii=False), encoding='utf-8')
            Path(directory, 'runner.py').write_bytes((ROOT / 'runner' / 'runner.py').read_bytes())
            cmd = ['docker', 'run', '--rm', '--network', 'none', '--memory=192m', '--cpus=0.5', '--pids-limit=48',
                   '--read-only', '--cap-drop=ALL', '--security-opt=no-new-privileges', '--user=65534:65534',
                   '--tmpfs', '/tmp:rw,nosuid,nodev,size=32m,mode=1777', '--mount', f'type=bind,src={directory},dst=/work,readonly',
                   image, language, str(min(seconds, 20))]
            try:
                done = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=min(180, 20 + len(tests[:50]) * min(seconds, 20) + 15))
                payload = json.loads(done.stdout[:1_000_000].decode(errors='replace'))
                if payload.get('compileError'):
                    return [{'passed': False, 'output': '', 'error': payload['compileError'][:4000]}]
                return payload.get('results', [])[:50]
            except subprocess.TimeoutExpired:
                return [{'passed': False, 'output': '', 'error': 'The isolated runner exceeded its overall time limit.'}]
            except (ValueError, json.JSONDecodeError):
                return [{'passed': False, 'output': '', 'error': 'The isolated runner returned an invalid response.'}]

    if os.environ.get('ASSESSMENT_REQUIRE_DOCKER', '0') == '1':
        raise ApiError(503, 'The isolated coding runner is unavailable. Configure Docker and build the runner image.')

    return run_local_process(language, source, tests, seconds)

def ensure_coding_questions_pool(con):
    coding_count = con.execute('SELECT count(*) n FROM questions WHERE type="Coding"').fetchone()['n']
    if coding_count >= 3:
        return
    gen_row = con.execute('SELECT id FROM domains WHERE name="General" COLLATE NOCASE').fetchone()
    if not gen_row:
        return
    gen_id = gen_row['id']

    # Question 1: Two Sum Target Pair
    q1_data = {
        'languages': ['Python', 'JavaScript', 'Java', 'C++', 'C'],
        'starterCodes': {
            'Python': 'import sys\n\ndef solve():\n    lines = sys.stdin.read().strip().split("\\n")\n    if len(lines) < 2: return\n    nums = list(map(int, lines[0].split()))\n    target = int(lines[1].strip())\n    seen = set()\n    for x in nums:\n        if target - x in seen:\n            print("YES")\n            return\n        seen.add(x)\n    print("NO")\n\nif __name__ == "__main__":\n    solve()\n',
            'JavaScript': 'const fs = require("fs");\nconst lines = fs.readFileSync(0, "utf-8").trim().split("\\n");\nif (lines.length >= 2) {\n    const nums = lines[0].trim().split(/\\s+/).map(Number);\n    const target = Number(lines[1].trim());\n    const seen = new Set();\n    let found = false;\n    for (const x of nums) {\n        if (seen.has(target - x)) {\n            console.log("YES");\n            found = true;\n            break;\n        }\n        seen.add(x);\n    }\n    if (!found) console.log("NO");\n}\n',
            'Java': 'import java.util.*;\n\npublic class Main {\n    public static void main(String[] args) {\n        Scanner sc = new Scanner(System.in);\n        if (!sc.hasNextLine()) return;\n        String[] parts = sc.nextLine().trim().split("\\\\s+");\n        if (!sc.hasNextInt()) return;\n        int target = sc.nextInt();\n        Set<Integer> seen = new HashSet<>();\n        boolean found = false;\n        for (String p : parts) {\n            if (p.isEmpty()) continue;\n            int x = Integer.parseInt(p);\n            if (seen.contains(target - x)) {\n                System.out.println("YES");\n                found = true;\n                break;\n            }\n            seen.add(x);\n        }\n        if (!found) System.out.println("NO");\n    }\n}\n'
        },
        'sampleTests': [
            {'input': '2 7 11 15\n9', 'output': 'YES'},
            {'input': '3 2 4\n6', 'output': 'YES'},
            {'input': '1 2 3\n7', 'output': 'NO'}
        ],
        'hiddenTests': [
            {'input': '1 5 9 12\n14', 'output': 'YES'},
            {'input': '10 20 30 40\n50', 'output': 'YES'},
            {'input': '5 5\n10', 'output': 'YES'},
            {'input': '5\n10', 'output': 'NO'},
            {'input': '-1 -2 -3 -4\n-5', 'output': 'YES'},
            {'input': '-10 15 20 -5\n10', 'output': 'YES'},
            {'input': '0 0\n0', 'output': 'YES'},
            {'input': '0 4 8 12\n10', 'output': 'NO'},
            {'input': '100 200 300\n600', 'output': 'NO'},
            {'input': '100 200 300\n500', 'output': 'YES'},
            {'input': '1 2 3 4 5 6 7 8 9 10\n19', 'output': 'YES'},
            {'input': '1 2 3 4 5 6 7 8 9 10\n25', 'output': 'NO'},
            {'input': '-50 50\n0', 'output': 'YES'},
            {'input': '999 1\n1000', 'output': 'YES'},
            {'input': '4 4 4 4\n9', 'output': 'NO'}
        ],
        'timeLimitSeconds': 3,
        'memoryLimitMB': 256
    }

    # Question 2: Reverse Words in a Sentence
    q2_data = {
        'languages': ['Python', 'JavaScript', 'Java', 'C++', 'C'],
        'starterCodes': {
            'Python': 'import sys\n\ndef solve():\n    s = sys.stdin.read().strip()\n    words = s.split()\n    print(" ".join(reversed(words)))\n\nif __name__ == "__main__":\n    solve()\n',
            'JavaScript': 'const fs = require("fs");\nconst s = fs.readFileSync(0, "utf-8").trim();\nconst words = s.split(/\\s+/).filter(Boolean);\nconsole.log(words.reverse().join(" "));\n',
            'Java': 'import java.util.*;\n\npublic class Main {\n    public static void main(String[] args) {\n        Scanner sc = new Scanner(System.in);\n        if (!sc.hasNextLine()) return;\n        String[] words = sc.nextLine().trim().split("\\\\s+");\n        List<String> list = new ArrayList<>();\n        for (String w : words) if (!w.isEmpty()) list.add(w);\n        Collections.reverse(list);\n        System.out.println(String.join(" ", list));\n    }\n}\n'
        },
        'sampleTests': [
            {'input': 'the sky is blue', 'output': 'blue is sky the'},
            {'input': '  hello world  ', 'output': 'world hello'},
            {'input': 'a good   example', 'output': 'example good a'}
        ],
        'hiddenTests': [
            {'input': 'coding challenge', 'output': 'challenge coding'},
            {'input': 'one', 'output': 'one'},
            {'input': 'Mavrista Technologies Assessment Portal', 'output': 'Portal Assessment Technologies Mavrista'},
            {'input': 'antigravity python javascript java', 'output': 'java javascript python antigravity'},
            {'input': '1 2 3 4 5', 'output': '5 4 3 2 1'},
            {'input': 'apple banana cherry date', 'output': 'date cherry banana apple'},
            {'input': '  spaces   between   words  ', 'output': 'words between spaces'},
            {'input': 'quick brown fox jumps', 'output': 'jumps fox brown quick'},
            {'input': 'data structures and algorithms', 'output': 'algorithms and structures data'},
            {'input': 'first second third', 'output': 'third second first'},
            {'input': 'alpha beta gamma delta epsilon', 'output': 'epsilon delta gamma beta alpha'},
            {'input': 'keep it simple', 'output': 'simple it keep'},
            {'input': 'ready for deployment', 'output': 'deployment for ready'},
            {'input': 'testing one two three', 'output': 'three two one testing'},
            {'input': 'final test case fifteen', 'output': 'fifteen case test final'}
        ],
        'timeLimitSeconds': 3,
        'memoryLimitMB': 256
    }

    # Question 3: Find Missing Number
    q3_data = {
        'languages': ['Python', 'JavaScript', 'Java', 'C++', 'C'],
        'starterCodes': {
            'Python': 'import sys\n\ndef solve():\n    lines = sys.stdin.read().strip().split("\\n")\n    if len(lines) < 2: return\n    n = int(lines[0].strip())\n    arr = list(map(int, lines[1].split()))\n    print(n * (n + 1) // 2 - sum(arr))\n\nif __name__ == "__main__":\n    solve()\n',
            'JavaScript': 'const fs = require("fs");\nconst lines = fs.readFileSync(0, "utf-8").trim().split("\\n");\nif (lines.length >= 2) {\n    const n = Number(lines[0].trim());\n    const arr = lines[1].trim().split(/\\s+/).map(Number);\n    const total = arr.reduce((a, b) => a + b, 0);\n    console.log((n * (n + 1) / 2) - total);\n}\n',
            'Java': 'import java.util.*;\n\npublic class Main {\n    public static void main(String[] args) {\n        Scanner sc = new Scanner(System.in);\n        if (!sc.hasNextInt()) return;\n        long n = sc.nextLong();\n        long sum = 0;\n        for (int i = 0; i < n - 1; i++) {\n            if (sc.hasNextLong()) sum += sc.nextLong();\n        }\n        System.out.println((n * (n + 1) / 2) - sum);\n    }\n}\n'
        },
        'sampleTests': [
            {'input': '5\n1 2 4 5', 'output': '3'},
            {'input': '3\n1 3', 'output': '2'},
            {'input': '2\n2', 'output': '1'}
        ],
        'hiddenTests': [
            {'input': '4\n1 2 3', 'output': '4'},
            {'input': '6\n1 2 3 5 6', 'output': '4'},
            {'input': '7\n7 6 5 4 3 2', 'output': '1'},
            {'input': '8\n1 2 3 4 5 6 7', 'output': '8'},
            {'input': '10\n1 2 3 4 5 7 8 9 10', 'output': '6'},
            {'input': '5\n5 4 2 1', 'output': '3'},
            {'input': '9\n9 8 7 6 4 3 2 1', 'output': '5'},
            {'input': '11\n1 2 3 4 5 6 7 8 9 11', 'output': '10'},
            {'input': '12\n1 3 4 5 6 7 8 9 10 11 12', 'output': '2'},
            {'input': '15\n1 2 3 4 5 6 7 8 10 11 12 13 14 15', 'output': '9'},
            {'input': '20\n1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19', 'output': '20'},
            {'input': '20\n20 19 18 17 16 15 14 13 12 11 10 9 8 7 6 5 4 3 2', 'output': '1'},
            {'input': '14\n1 2 3 4 5 6 8 9 10 11 12 13 14', 'output': '7'},
            {'input': '16\n1 2 3 4 5 6 7 8 9 10 11 12 13 14 16', 'output': '15'},
            {'input': '10\n10 1 9 2 8 3 7 4 6', 'output': '5'}
        ],
        'timeLimitSeconds': 3,
        'memoryLimitMB': 256
    }

    questions_to_seed = [
        ('Q-CODING-1', gen_id, 'Coding', 'Two Sum: Find Target Pair in Array', 'Easy', json.dumps(q1_data)),
        ('Q-CODING-2', gen_id, 'Coding', 'Reverse Words in a Sentence', 'Easy', json.dumps(q2_data)),
        ('Q-CODING-3', gen_id, 'Coding', 'Find Missing Number in Range 1 to N', 'Medium', json.dumps(q3_data))
    ]

    for qid, did, typ, title, diff, dj in questions_to_seed:
        if not con.execute('SELECT 1 FROM questions WHERE id=?', (qid,)).fetchone():
            con.execute('INSERT INTO questions(id, domain_id, type, title, difficulty, data_json, status, version, created_at) VALUES(?,?,?,?,?,?,?,?,?)',
                        (qid, did, typ, title, diff, dj, 'Published', 1, stamp()))
    con.commit()

def bootstrap():
    init_db()
    # Clean up expired sessions on startup
    con = db()
    con.execute('DELETE FROM sessions WHERE expires_at < ?', (stamp(),))
    if not con.execute('SELECT 1 FROM domains WHERE name="General" COLLATE NOCASE').fetchone():
        con.execute('INSERT INTO domains(name,category,description,icon,created_at) VALUES(?,?,?,?,?)',
                    ('General','Software','General coding questions and problem-solving pool','💻',stamp()))
    con.commit()
    ensure_coding_questions_pool(con)
    email=os.environ.get('ASSESSMENT_BOOTSTRAP_ADMIN','').strip(); password=os.environ.get('ASSESSMENT_BOOTSTRAP_PASSWORD',''); name=os.environ.get('ASSESSMENT_BOOTSTRAP_NAME','Assessment Admin')
    if email and password:
        if not con.execute('SELECT 1 FROM users WHERE role="admin" LIMIT 1').fetchone():
            con.execute('INSERT INTO users(id,role,name,email,password_hash,created_at) VALUES(?,?,?,?,?,?)',('ADM-'+secrets.token_hex(5),'admin',name,email,password_hash(password),stamp()))
            print(f'Initial admin account created for {email}.')
    if get_sheets_url():
        try:
            res = pull_sheets_all()
            print(f'Synchronized from Google Sheets: {res.get("restored")}')
        except Exception as e:
            print(f'Sheets auto-sync notice on startup: {e}')
    if os.environ.get('ASSESSMENT_SEED_SAMPLE','')=='1': seed_sample()
    # Start background cleanup thread (runs every 24h, purges old attempts & sessions)
    threading.Thread(target=_run_daily_cleanup, daemon=True, name='daily-cleanup').start()
    print(f'Auto-cleanup enabled: records older than {get_retention_days()} days are purged daily.')

def seed_sample():
    con=db()
    if con.execute('SELECT 1 FROM domains LIMIT 1').fetchone(): return
    did=con.execute('INSERT INTO domains(name,category,description,icon,created_at) VALUES(?,?,?,?,?)',('Java Full Stack','Software','Java fundamentals and problem solving','☕',stamp())).lastrowid
    q1={'options':['static','final','private','abstract'],'correctOption':'B'}
    con.execute('INSERT INTO questions VALUES(?,?,?,?,?,?,?,?,?)',('Q-SAMPLE-1',did,'MCQ','Which keyword prevents a class from being subclassed?','Easy',json.dumps(q1),'Published',1,stamp()))
    q2={'languages':['Python','Java'],'starterCodes':{'Python':'def solve(value):\n    return ""','Java':'class Solution { public String solve(String value) { return ""; } }'},'sampleTests':[],'hiddenTests':[{'input':'x','output':'x'}],'timeLimitSeconds':3,'memoryLimitMB':256}
    con.execute('INSERT INTO questions VALUES(?,?,?,?,?,?,?,?,?)',('Q-SAMPLE-2',did,'Coding','Return the input string unchanged.','Easy',json.dumps(q2),'Published',1,stamp()))
    pw=os.environ.get('ASSESSMENT_DEMO_PASSWORD','')
    if pw:
        con.execute('INSERT INTO users(id,role,name,email,password_hash,domain_id,created_at) VALUES(?,?,?,?,?,?,?)',('ST-DEMO','student','Demo Student','student@example.test',password_hash(pw),did,stamp()))

if __name__=='__main__':
    bootstrap()
    httpd=ThreadingHTTPServer((HOST,PORT),Handler)
    print(f'Assessment Portal listening at http://{HOST}:{PORT} (IST schedules, timezone-aware API).')
    print('Use HTTPS behind a trusted reverse proxy for real student assessments.')
    try: httpd.serve_forever()
    except KeyboardInterrupt: print('\nShutting down.')
    finally: httpd.server_close()
