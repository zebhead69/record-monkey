from flask import Flask, render_template, request, jsonify, session, redirect, url_for, flash
from flask_mail import Mail, Message
from flask_cors import CORS
import os, secrets, json
from datetime import datetime, timedelta, date
from dotenv import load_dotenv
from database import init_db, get_db, get_dashboard_stats

load_dotenv()

app = Flask(__name__)
CORS(app)
app.secret_key = os.getenv('SECRET_KEY', secrets.token_hex(32))
app.config['UPLOAD_FOLDER'] = os.path.join(os.path.dirname(__file__), 'static/uploads')

app.config['MAIL_SERVER'] = 'smtp.hostinger.com'
app.config['MAIL_PORT'] = 465
app.config['MAIL_USE_SSL'] = True
app.config['MAIL_USE_TLS'] = False
app.config['MAIL_USERNAME'] = os.getenv('MAIL_USERNAME')
app.config['MAIL_PASSWORD'] = os.getenv('MAIL_PASSWORD')
mail = Mail(app)

access_tokens = {}

init_db()


# ── AUTH ──────────────────────────────────────────────────────────────

@app.route('/login')
def login():
    return render_template('login.html')

@app.route('/logout')
def logout():
    session.clear()
    return redirect('/login')

@app.route('/api/request-access', methods=['POST'])
def request_access():
    email = request.json.get('email', '').strip().lower()
    if not email or '@' not in email:
        return jsonify({'error': 'Please enter a valid email address.'}), 400
    token = secrets.token_urlsafe(32)
    access_tokens[token] = {'email': email, 'expires': datetime.now() + timedelta(hours=24)}
    base_url = os.getenv('BASE_URL', 'http://127.0.0.1:5007')
    link = f"{base_url}/auth?token={token}"
    try:
        msg = Message(
            subject="Your Record Monkey Dashboard access link",
            sender=app.config['MAIL_USERNAME'],
            recipients=[email],
            body=f"Your secure dashboard access link:\n\n{link}\n\nExpires in 24 hours. One use only.\n\n— Record Monkey"
        )
        mail.send(msg)
        return jsonify({'success': True})
    except Exception as e:
        print(f"Email error: {e}")
        return jsonify({'error': 'Failed to send email.'}), 500

@app.route('/auth')
def auth():
    token = request.args.get('token', '')
    entry = access_tokens.get(token)
    if not entry:
        flash('Invalid link. Please request a new one.')
        return redirect('/login')
    if datetime.now() > entry['expires']:
        del access_tokens[token]
        flash('Link expired. Please request a new one.')
        return redirect('/login')
    session['authenticated'] = True
    session['email'] = entry['email']
    del access_tokens[token]
    db = get_db()
    db.execute("INSERT OR IGNORE INTO practices (email) VALUES (?)", (entry['email'],))
    db.commit()
    db.close()
    return redirect('/')


def require_auth():
    if not session.get('authenticated'):
        return redirect('/login')
    return None


# ── DASHBOARD ─────────────────────────────────────────────────────────

@app.route('/')
def dashboard():
    auth = require_auth()
    if auth: return auth
    email = session['email']
    stats = get_dashboard_stats(email)
    db = get_db()
    recent_complaints = db.execute(
        "SELECT * FROM complaints WHERE practice_email=? ORDER BY created_at DESC LIMIT 5", (email,)
    ).fetchall()
    flagged_reviews = db.execute(
        "SELECT * FROM reviews WHERE practice_email=? AND risk_level IN ('RED','AMBER') ORDER BY created_at DESC LIMIT 5", (email,)
    ).fetchall()
    urgent = db.execute(
        "SELECT * FROM complaints WHERE practice_email=? AND status NOT IN ('CLOSED') AND response_deadline <= date('now','+3 days') ORDER BY response_deadline ASC LIMIT 5",
        (email,)
    ).fetchall()
    db.close()
    return render_template('dashboard.html', stats=stats, recent_complaints=recent_complaints,
                           flagged_reviews=flagged_reviews, urgent=urgent, email=email)


# ── COMPLAINTS ────────────────────────────────────────────────────────

@app.route('/complaints')
def complaints():
    auth = require_auth()
    if auth: return auth
    email = session['email']
    status_filter = request.args.get('status', '')
    db = get_db()
    if status_filter:
        rows = db.execute("SELECT * FROM complaints WHERE practice_email=? AND status=? ORDER BY date_received DESC", (email, status_filter)).fetchall()
    else:
        rows = db.execute("SELECT * FROM complaints WHERE practice_email=? ORDER BY date_received DESC", (email,)).fetchall()
    db.close()
    return render_template('complaints.html', complaints=rows, status_filter=status_filter, email=email)

@app.route('/complaints/new', methods=['GET', 'POST'])
def new_complaint():
    auth = require_auth()
    if auth: return auth
    if request.method == 'POST':
        email = session['email']
        date_received = request.form['date_received']
        from datetime import datetime, timedelta
        ack_deadline = (datetime.strptime(date_received, '%Y-%m-%d') + timedelta(days=3)).strftime('%Y-%m-%d')
        response_deadline = (datetime.strptime(date_received, '%Y-%m-%d') + timedelta(days=10)).strftime('%Y-%m-%d')
        db = get_db()
        db.execute("""
            INSERT INTO complaints (practice_email, date_received, channel, complainant, is_patient,
                summary, category, risk_level, owner, status, acknowledge_deadline, response_deadline)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        """, (email, date_received, request.form['channel'], request.form['complainant'],
              1 if request.form.get('is_patient') else 0, request.form['summary'],
              request.form['category'], request.form['risk_level'], request.form['owner'],
              'NEW', ack_deadline, response_deadline))
        db.commit()
        db.close()
        return redirect('/complaints')
    return render_template('complaint_new.html', email=session['email'], today=date.today().isoformat())

@app.route('/complaints/<int:complaint_id>')
def view_complaint(complaint_id):
    auth = require_auth()
    if auth: return auth
    db = get_db()
    complaint = db.execute("SELECT * FROM complaints WHERE id=? AND practice_email=?",
                           (complaint_id, session['email'])).fetchone()
    updates = db.execute("SELECT * FROM complaint_updates WHERE complaint_id=? ORDER BY created_at DESC",
                         (complaint_id,)).fetchall()
    db.close()
    if not complaint:
        return redirect('/complaints')
    return render_template('complaint_view.html', complaint=complaint, updates=updates, email=session['email'])

@app.route('/complaints/<int:complaint_id>/update', methods=['POST'])
def update_complaint(complaint_id):
    auth = require_auth()
    if auth: return auth
    db = get_db()
    action = request.form.get('action')
    if action == 'add_note':
        db.execute("INSERT INTO complaint_updates (complaint_id, note, author) VALUES (?,?,?)",
                   (complaint_id, request.form['note'], session['email']))
    elif action == 'update_status':
        new_status = request.form['status']
        if new_status == 'CLOSED':
            db.execute("UPDATE complaints SET status=?, date_closed=?, outcome=?, learning=? WHERE id=?",
                       (new_status, date.today().isoformat(), request.form.get('outcome',''), request.form.get('learning',''), complaint_id))
        else:
            db.execute("UPDATE complaints SET status=? WHERE id=?", (new_status, complaint_id))
    db.commit()
    db.close()
    return redirect(f'/complaints/{complaint_id}')


# ── REVIEWS ───────────────────────────────────────────────────────────

@app.route('/reviews')
def reviews():
    auth = require_auth()
    if auth: return auth
    email = session['email']
    db = get_db()
    rows = db.execute("SELECT * FROM reviews WHERE practice_email=? ORDER BY created_at DESC", (email,)).fetchall()
    db.close()
    return render_template('reviews.html', reviews=rows, email=email)

@app.route('/reviews/new', methods=['GET', 'POST'])
def new_review():
    auth = require_auth()
    if auth: return auth
    if request.method == 'POST':
        email = session['email']
        db = get_db()
        db.execute("""
            INSERT INTO reviews (practice_email, platform, reviewer_name, rating, content,
                date_posted, risk_level, risk_reasons, is_complaint, status)
            VALUES (?,?,?,?,?,?,?,?,?,?)
        """, (email, request.form['platform'], request.form['reviewer_name'],
              request.form['rating'], request.form['content'], request.form['date_posted'],
              request.form['risk_level'], request.form.get('risk_reasons',''),
              1 if request.form.get('is_complaint') else 0, 'UNREVIEWED'))
        db.commit()
        db.close()
        return redirect('/reviews')
    return render_template('review_new.html', email=session['email'], today=date.today().isoformat())


# ── CPD ───────────────────────────────────────────────────────────────

@app.route('/cpd')
def cpd():
    auth = require_auth()
    if auth: return auth
    email = session['email']
    db = get_db()
    entries = db.execute("SELECT * FROM cpd_entries WHERE practice_email=? ORDER BY date DESC", (email,)).fetchall()
    total_verifiable = db.execute("SELECT SUM(hours) FROM cpd_entries WHERE practice_email=? AND verifiable=1", (email,)).fetchone()[0] or 0
    total_all = db.execute("SELECT SUM(hours) FROM cpd_entries WHERE practice_email=?", (email,)).fetchone()[0] or 0
    registrants = db.execute("SELECT registrant_name, registrant_role, SUM(hours) as total_hours, SUM(CASE WHEN verifiable=1 THEN hours ELSE 0 END) as verifiable_hours FROM cpd_entries WHERE practice_email=? GROUP BY registrant_name, registrant_role", (email,)).fetchall()
    db.close()
    return render_template('cpd.html', entries=entries, total_verifiable=round(total_verifiable,1),
                           total_all=round(total_all,1), registrants=registrants, email=email)

@app.route('/cpd/new', methods=['GET', 'POST'])
def new_cpd():
    auth = require_auth()
    if auth: return auth
    if request.method == 'POST':
        email = session['email']
        db = get_db()
        db.execute("""
            INSERT INTO cpd_entries (practice_email, registrant_name, registrant_role, date,
                title, provider, hours, verifiable, gdc_outcome, description, reflection)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)
        """, (email, request.form['registrant_name'], request.form['registrant_role'],
              request.form['date'], request.form['title'], request.form['provider'],
              float(request.form['hours']), 1 if request.form.get('verifiable') else 0,
              request.form['gdc_outcome'], request.form['description'], request.form['reflection']))
        db.commit()
        db.close()
        return redirect('/cpd')
    return render_template('cpd_new.html', email=session['email'], today=date.today().isoformat())


# ── AUDIT ─────────────────────────────────────────────────────────────

@app.route('/audit')
def audit():
    auth = require_auth()
    if auth: return auth
    email = session['email']
    db = get_db()
    stats = get_dashboard_stats(email)
    total_complaints = db.execute("SELECT COUNT(*) FROM complaints WHERE practice_email=?", (email,)).fetchone()[0]
    closed_with_outcome = db.execute("SELECT COUNT(*) FROM complaints WHERE practice_email=? AND status='CLOSED' AND outcome IS NOT NULL AND outcome!=''", (email,)).fetchone()[0]
    closed_with_learning = db.execute("SELECT COUNT(*) FROM complaints WHERE practice_email=? AND status='CLOSED' AND learning IS NOT NULL AND learning!=''", (email,)).fetchone()[0]
    overdue = stats['overdue']
    cpd_entries = db.execute("SELECT COUNT(*) FROM cpd_entries WHERE practice_email=?", (email,)).fetchone()[0]
    db.close()
    score = 0
    checks = [
        ('Written complaints procedure in place', cpd_entries > 0 or total_complaints > 0),
        ('All complaints logged', total_complaints > 0),
        ('Complaint logs complete with outcomes', closed_with_outcome > 0),
        ('Learning recorded from complaints', closed_with_learning > 0),
        ('No overdue complaints', overdue == 0),
        ('Reviews being monitored', stats['flagged_reviews'] >= 0),
        ('CPD records maintained', cpd_entries > 0),
    ]
    score = sum(1 for _, v in checks if v)
    return render_template('audit.html', checks=checks, score=score, total=len(checks),
                           stats=stats, email=email)


# ── TEMPLATES ─────────────────────────────────────────────────────────

@app.route('/templates')
def templates():
    auth = require_auth()
    if auth: return auth
    return render_template('templates.html', email=session['email'])


if __name__ == '__main__':
    app.run(debug=True, port=5007)
