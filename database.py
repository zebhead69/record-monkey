import sqlite3
import os

DB_PATH = os.path.join(os.path.dirname(__file__), 'dashboard.db')

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn

def init_db():
    conn = get_db()
    c = conn.cursor()

    c.executescript('''
        CREATE TABLE IF NOT EXISTS practices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            practice_name TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS complaints (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            practice_email TEXT NOT NULL,
            date_received DATE NOT NULL,
            channel TEXT,
            complainant TEXT,
            is_patient INTEGER DEFAULT 1,
            summary TEXT,
            category TEXT,
            risk_level TEXT DEFAULT 'MEDIUM',
            owner TEXT,
            status TEXT DEFAULT 'NEW',
            acknowledge_deadline DATE,
            response_deadline DATE,
            notes TEXT,
            outcome TEXT,
            redress TEXT,
            learning TEXT,
            date_closed DATE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS complaint_updates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            complaint_id INTEGER REFERENCES complaints(id),
            note TEXT,
            author TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS reviews (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            practice_email TEXT NOT NULL,
            platform TEXT,
            reviewer_name TEXT,
            rating INTEGER,
            content TEXT,
            date_posted DATE,
            risk_level TEXT DEFAULT 'GREEN',
            risk_reasons TEXT,
            reply_drafted TEXT,
            reply_posted INTEGER DEFAULT 0,
            is_complaint INTEGER DEFAULT 0,
            status TEXT DEFAULT 'UNREVIEWED',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS cpd_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            practice_email TEXT NOT NULL,
            registrant_name TEXT,
            registrant_role TEXT,
            date DATE NOT NULL,
            title TEXT NOT NULL,
            provider TEXT,
            hours REAL NOT NULL,
            verifiable INTEGER DEFAULT 1,
            gdc_outcome TEXT,
            description TEXT,
            reflection TEXT,
            evidence_file TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS audit_checks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            practice_email TEXT NOT NULL,
            check_date DATE NOT NULL,
            has_written_procedure INTEGER DEFAULT 0,
            procedure_is_current INTEGER DEFAULT 0,
            staff_trained INTEGER DEFAULT 0,
            all_complaints_logged INTEGER DEFAULT 0,
            logs_complete INTEGER DEFAULT 0,
            deadlines_met INTEGER DEFAULT 0,
            files_separate INTEGER DEFAULT 0,
            learning_recorded INTEGER DEFAULT 0,
            can_export INTEGER DEFAULT 0,
            notes TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    ''')

    conn.commit()
    conn.close()

def get_dashboard_stats(practice_email):
    conn = get_db()
    c = conn.cursor()
    from datetime import date, timedelta
    today = date.today().isoformat()
    week_end = (date.today() + timedelta(days=7)).isoformat()

    stats = {
        'open_complaints': c.execute("SELECT COUNT(*) FROM complaints WHERE practice_email=? AND status NOT IN ('CLOSED')", (practice_email,)).fetchone()[0],
        'overdue': c.execute("SELECT COUNT(*) FROM complaints WHERE practice_email=? AND status NOT IN ('CLOSED') AND response_deadline < ?", (practice_email, today)).fetchone()[0],
        'due_this_week': c.execute("SELECT COUNT(*) FROM complaints WHERE practice_email=? AND status NOT IN ('CLOSED') AND response_deadline BETWEEN ? AND ?", (practice_email, today, week_end)).fetchone()[0],
        'flagged_reviews': c.execute("SELECT COUNT(*) FROM reviews WHERE practice_email=? AND risk_level IN ('RED','AMBER')", (practice_email,)).fetchone()[0],
        'unanswered_reviews': c.execute("SELECT COUNT(*) FROM reviews WHERE practice_email=? AND reply_posted=0", (practice_email,)).fetchone()[0],
        'high_risk': c.execute("SELECT COUNT(*) FROM complaints WHERE practice_email=? AND risk_level='HIGH' AND status NOT IN ('CLOSED')", (practice_email,)).fetchone()[0],
        'total_closed': c.execute("SELECT COUNT(*) FROM complaints WHERE practice_email=? AND status='CLOSED'", (practice_email,)).fetchone()[0],
    }

    avg = c.execute("""
        SELECT AVG(JULIANDAY(date_closed) - JULIANDAY(date_received))
        FROM complaints WHERE practice_email=? AND status='CLOSED' AND date_closed IS NOT NULL
    """, (practice_email,)).fetchone()[0]
    stats['avg_days_to_close'] = round(avg, 1) if avg else 0

    conn.close()
    return stats
