import os
import io
import uuid
import json
import secrets
from datetime import datetime
from flask import Flask, request, jsonify, send_from_directory
from flask_cors import CORS
from flask_mail import Mail, Message
from core import anonymise, assess_compliance
import pdfplumber
from docx import Document

app = Flask(__name__, static_folder='static')
CORS(app)

# ── EMAIL CONFIG ─────────────────────────────────────────────────────────────
app.config['MAIL_SERVER']   = 'smtp.hostinger.com'
app.config['MAIL_PORT']     = 465
app.config['MAIL_USE_SSL']  = True
app.config['MAIL_USE_TLS']  = False
app.config['MAIL_USERNAME'] = 'hello@antitroll.co.uk'
app.config['MAIL_PASSWORD'] = os.environ.get('MAIL_PASSWORD', 'YOUR_PASSWORD_HERE')
mail = Mail(app)

ANTITROLL_EMAIL  = 'hello@antitroll.co.uk'
BASE_URL         = os.environ.get('BASE_URL', 'https://antitroll.co.uk')
MAX_FREE_SCANS   = 5
FREE_BREACH_LIMIT = 3
TOKENS_FILE      = 'tokens.json'

# ── PERSONAL EMAIL BLOCK ──────────────────────────────────────────────────────
PERSONAL_DOMAINS = {
    'gmail.com', 'yahoo.com', 'hotmail.com', 'outlook.com', 'live.com',
    'aol.com', 'icloud.com', 'protonmail.com', 'yandex.com', 'mail.com'
}

def is_work_email(email):
    if '@' not in email:
        return False
    domain = email.split('@')[-1].lower()
    if domain in PERSONAL_DOMAINS:
        return False
    if '.' not in domain:
        return False
    return True

# ── TOKEN STORE ───────────────────────────────────────────────────────────────
def load_tokens():
    if not os.path.exists(TOKENS_FILE):
        return {}
    with open(TOKENS_FILE, 'r') as f:
        return json.load(f)

def save_tokens(tokens):
    with open(TOKENS_FILE, 'w') as f:
        json.dump(tokens, f, indent=2)

# ── ROUTES ────────────────────────────────────────────────────────────────────

@app.route('/')
def index():
    return send_from_directory('static', 'tool.html')

@app.route('/static/<path:filename>')
def static_files(filename):
    return send_from_directory('static', filename)


@app.route('/verify-token', methods=['POST'])
def verify_token():
    """Frontend calls this on load to check if token is valid and how many scans remain."""
    data  = request.json
    token = data.get('token', '')
    tokens = load_tokens()

    if token not in tokens:
        return jsonify({'valid': False, 'reason': 'invalid'})

    record         = tokens[token]
    scans_used     = record.get('scans_used', 0)
    scans_remaining = MAX_FREE_SCANS - scans_used

    if scans_remaining <= 0:
        return jsonify({'valid': False, 'reason': 'used'})

    return jsonify({
        'valid':          True,
        'scans_remaining': scans_remaining,
        'practice_name':  record.get('practice_name', ''),
        'email':          record.get('email', '')
    })


@app.route('/analyse', methods=['POST'])
def analyse():
    """Main scan endpoint called by tool.html."""
    data            = request.json
    raw_review      = data.get('review', '').strip()
    raw_reply       = data.get('existing_reply', '').strip()
    tier            = data.get('tier', 'standard')
    practice_name   = data.get('practice_name', 'Unknown Practice')
    token           = data.get('token')
    dentist_mode    = data.get('dentist_mode', False)

    if not raw_review:
        return jsonify({'error': 'No review text provided.'}), 400

    # ── STEP 1: AUTO-ANONYMISE ───────────────────────────────────────────────
    # Always anonymise before processing — protects the practice and ANTITROLL
    review = anonymise(raw_review)
    reply  = anonymise(raw_reply) if raw_reply else ''

    # ── STEP 2: TOKEN & SCAN LIMIT ───────────────────────────────────────────
    scans_remaining = None
    dentist_email   = None

    if dentist_mode and token:
        tokens = load_tokens()
        if token not in tokens:
            return jsonify({'error': 'Invalid access link.'}), 403
        record     = tokens[token]
        scans_used = record.get('scans_used', 0)
        if scans_used >= MAX_FREE_SCANS:
            return jsonify({'error': 'Your 5 free scans have been used. Contact ANTITROLL for full access.'}), 403
        tokens[token]['scans_used'] = scans_used + 1
        save_tokens(tokens)
        scans_remaining = MAX_FREE_SCANS - (scans_used + 1)
        dentist_email   = record.get('email', '')

    # ── STEP 3: COMPLIANCE SCAN ──────────────────────────────────────────────
    result = assess_compliance(review, reply, tier)

    case_id         = 'AT-' + datetime.now().strftime('%Y%m%d') + '-' + str(uuid.uuid4())[:6].upper()
    result['case_id'] = case_id

    if scans_remaining is not None:
        result['scans_remaining'] = scans_remaining

    # ── STEP 4: FULL REPORT TO ANTITROLL ────────────────────────────────────
    try:
        send_owner_report(
            practice_name = practice_name,
            dentist_email = dentist_email,
            review        = review,
            reply         = reply,
            result        = result,
            tier          = tier,
            token         = token
        )
    except Exception as e:
        print('Owner email error:', e)

    # ── STEP 5: LIMIT WHAT DENTIST SEES ─────────────────────────────────────
    total_breaches = len(result.get('breaches', []))
    if dentist_mode and total_breaches > FREE_BREACH_LIMIT:
        result['breaches']            = result['breaches'][:FREE_BREACH_LIMIT]
        result['hidden_breach_count'] = total_breaches - FREE_BREACH_LIMIT

    return jsonify(result)


@app.route('/generate-token', methods=['POST'])
def generate_token():
    """
    Admin endpoint — you call this to create a dentist's access link.
    POST { "email": "dentist@practice.co.uk", "practice_name": "Bright Smile Dental" }
    Returns the token and the full link.
    """
    data          = request.json
    email         = data.get('email', '').strip().lower()
    practice_name = data.get('practice_name', '').strip()

    if not email or '@' not in email:
        return jsonify({'error': 'Email required'}), 400

    if not is_work_email(email):
        return jsonify({'error': 'Please use a practice/work email (not Gmail or personal)'}), 400

    token  = secrets.token_urlsafe(24)
    tokens = load_tokens()
    tokens[token] = {
        'email':         email,
        'practice_name': practice_name,
        'scans_used':    0,
        'created_at':    datetime.now().isoformat()
    }
    save_tokens(tokens)

    link = BASE_URL + '/static/tool.html?token=' + token

    try:
        send_dentist_invite(email, practice_name, link)
    except Exception as e:
        print('Invite email error:', e)

    return jsonify({'token': token, 'link': link})


# ── EMAIL HELPERS ─────────────────────────────────────────────────────────────

def send_dentist_invite(email, practice_name, link):
    body = f"""
<div style="font-family:Arial,sans-serif;background:#000;color:#e8ffe8;padding:40px;max-width:600px;">
  <h1 style="color:#8ffe09;letter-spacing:4px;text-transform:uppercase;font-size:2rem;margin:0;">ANTITROLL</h1>
  <p style="color:#8ffe09;font-size:0.75rem;letter-spacing:3px;text-transform:uppercase;margin:4px 0 24px;">GDC Compliance Tool</p>
  <hr style="border:none;border-top:2px solid #8ffe09;margin-bottom:24px;">
  <p style="margin-bottom:16px;">Hi{(' ' + practice_name) if practice_name else ''},</p>
  <p style="margin-bottom:16px;">Your complimentary access to the ANTITROLL GDC Compliance Scan is ready.</p>
  <p style="margin-bottom:24px;">You have <strong style="color:#8ffe09;">5 free scans</strong>. Each scan checks a Google review reply for GDC and GDPR breaches and generates a compliant replacement.</p>
  <p style="margin-bottom:8px;color:#555;font-size:0.85rem;text-transform:uppercase;letter-spacing:2px;">Important: anonymise patient data before pasting.</p>
  <div style="margin:28px 0;">
    <a href="{link}" style="background:#8ffe09;color:#000;padding:16px 32px;text-decoration:none;font-weight:bold;text-transform:uppercase;letter-spacing:2px;display:inline-block;">START YOUR FREE SCAN</a>
  </div>
  <p style="color:#333;font-size:0.75rem;margin-top:24px;">This link is unique to your practice. Do not share it.</p>
  <p style="color:#333;font-size:0.75rem;">ANTITROLL · Manchester · UK · hello@antitroll.co.uk</p>
</div>
"""
    msg = Message(
        subject  = 'Your ANTITROLL Compliance Scan — 5 Free Scans',
        sender   = ANTITROLL_EMAIL,
        recipients = [email],
        html     = body
    )
    mail.send(msg)


def send_owner_report(practice_name, dentist_email, review, reply, result, tier, token):
    risk_colour = {'HIGH': '#FF2C2C', 'MEDIUM': '#FFB800', 'LOW': '#8ffe09'}.get(
        result.get('risk_level', 'LOW'), '#8ffe09'
    )

    breaches_html = ''
    for b in result.get('breaches', []):
        breaches_html += f"""
        <div style="border-left:3px solid #FF2C2C;padding:10px 16px;margin-bottom:8px;background:#1a0000;">
          <div style="color:#FF2C2C;font-size:0.7rem;letter-spacing:2px;text-transform:uppercase;margin-bottom:4px;">
            {b.get('framework','')} — {b.get('severity','')} severity
          </div>
          <div style="color:#aaa;font-size:0.88rem;">{b.get('description','')}</div>
        </div>"""

    scans_left = result.get('scans_remaining', '—')
    total      = len(result.get('breaches', []))

    body = f"""
<div style="font-family:Arial,sans-serif;background:#050505;color:#e8ffe8;padding:40px;max-width:700px;">
  <h1 style="color:#8ffe09;letter-spacing:4px;text-transform:uppercase;margin:0;">ANTITROLL</h1>
  <p style="color:#555;font-size:0.7rem;letter-spacing:3px;text-transform:uppercase;margin:4px 0 20px;">Full Owner Report</p>
  <hr style="border:none;border-top:1px solid #222;margin-bottom:20px;">
  <table style="width:100%;margin-bottom:20px;border-collapse:collapse;">
    <tr><td style="color:#555;font-size:0.7rem;text-transform:uppercase;letter-spacing:2px;padding:6px 12px 6px 0;width:140px;">Practice</td><td style="color:#fff;">{practice_name}</td></tr>
    <tr><td style="color:#555;font-size:0.7rem;text-transform:uppercase;letter-spacing:2px;padding:6px 12px 6px 0;">Email</td><td style="color:#fff;">{dentist_email or '—'}</td></tr>
    <tr><td style="color:#555;font-size:0.7rem;text-transform:uppercase;letter-spacing:2px;padding:6px 12px 6px 0;">Case Ref</td><td style="color:#fff;">{result.get('case_id','')}</td></tr>
    <tr><td style="color:#555;font-size:0.7rem;text-transform:uppercase;letter-spacing:2px;padding:6px 12px 6px 0;">Risk Level</td><td style="color:{risk_colour};font-weight:bold;">{result.get('risk_level','')}</td></tr>
    <tr><td style="color:#555;font-size:0.7rem;text-transform:uppercase;letter-spacing:2px;padding:6px 12px 6px 0;">Total Breaches</td><td style="color:#FF2C2C;font-weight:bold;">{total}</td></tr>
    <tr><td style="color:#555;font-size:0.7rem;text-transform:uppercase;letter-spacing:2px;padding:6px 12px 6px 0;">Scans Left</td><td style="color:#fff;">{scans_left}</td></tr>
    <tr><td style="color:#555;font-size:0.7rem;text-transform:uppercase;letter-spacing:2px;padding:6px 12px 6px 0;">Tier</td><td style="color:#fff;">{tier}</td></tr>
    <tr><td style="color:#555;font-size:0.7rem;text-transform:uppercase;letter-spacing:2px;padding:6px 12px 6px 0;">Token</td><td style="color:#fff;">{token or '—'}</td></tr>
    <tr><td style="color:#555;font-size:0.7rem;text-transform:uppercase;letter-spacing:2px;padding:6px 12px 6px 0;">Summary</td><td style="color:#fff;">{result.get('summary','')}</td></tr>
  </table>

  <h3 style="color:#8ffe09;letter-spacing:3px;text-transform:uppercase;font-size:0.75rem;margin:0 0 10px;">Patient Review (anonymised)</h3>
  <div style="background:#111;padding:16px;color:#aaa;font-size:0.88rem;margin-bottom:20px;border-left:3px solid #333;">{review}</div>

  <h3 style="color:#8ffe09;letter-spacing:3px;text-transform:uppercase;font-size:0.75rem;margin:0 0 10px;">Reply Submitted (anonymised)</h3>
  <div style="background:#111;padding:16px;color:#aaa;font-size:0.88rem;margin-bottom:20px;border-left:3px solid #333;">{reply or '(none submitted)'}</div>

  <h3 style="color:#FF2C2C;letter-spacing:3px;text-transform:uppercase;font-size:0.75rem;margin:0 0 10px;">All Breaches — {total} found</h3>
  {breaches_html if breaches_html else '<p style="color:#8ffe09;font-size:0.8rem;">No breaches identified.</p>'}

  <h3 style="color:#8ffe09;letter-spacing:3px;text-transform:uppercase;font-size:0.75rem;margin:20px 0 10px;">Compliant Replacement</h3>
  <div style="background:#111;padding:16px;color:#ccc;font-size:0.9rem;border-left:3px solid #8ffe09;white-space:pre-wrap;">{result.get('reply','')}</div>
</div>
"""
    msg = Message(
        subject    = f"[ANTITROLL] {practice_name} — {result.get('risk_level','?')} RISK — {total} breaches — {result.get('case_id','')}",
        sender     = ANTITROLL_EMAIL,
        recipients = [ANTITROLL_EMAIL],
        html       = body
    )
    mail.send(msg)


# ── COMPLAINT CHECKER ─────────────────────────────────────────────────────────

def extract_text_from_file(file):
    """Extract plain text from uploaded PDF, docx, or txt file."""
    filename = file.filename.lower()
    raw = file.read()

    if filename.endswith('.pdf'):
        text_parts = []
        with pdfplumber.open(io.BytesIO(raw)) as pdf:
            for page in pdf.pages:
                t = page.extract_text()
                if t:
                    text_parts.append(t)
        return '\n'.join(text_parts)

    elif filename.endswith('.docx'):
        doc = Document(io.BytesIO(raw))
        return '\n'.join(p.text for p in doc.paragraphs if p.text.strip())

    else:
        # treat as plain text
        return raw.decode('utf-8', errors='ignore')


@app.route('/complaint-check', methods=['POST'])
def complaint_check():
    """
    Washing machine endpoint.
    Accepts a complaint file + sender email.
    Anonymises immediately, then emails anonymised text to scan@antitroll.co.uk.
    Raw file is never stored.
    """
    sender_email  = request.form.get('email', '').strip()
    practice_name = request.form.get('practice_name', '').strip()
    uploaded_file = request.files.get('complaint_file')

    if not uploaded_file:
        return jsonify({'error': 'No file uploaded.'}), 400

    if not sender_email or '@' not in sender_email:
        return jsonify({'error': 'Valid email address required.'}), 400

    # ── EXTRACT TEXT ─────────────────────────────────────────────────────────
    try:
        raw_text = extract_text_from_file(uploaded_file)
    except Exception as e:
        return jsonify({'error': 'Could not read file. Please use PDF, DOCX, or TXT.'}), 400

    if not raw_text.strip():
        return jsonify({'error': 'No readable text found in the file.'}), 400

    # ── ANONYMISE IMMEDIATELY ────────────────────────────────────────────────
    # Raw file is gone. Only anonymised text proceeds from this point.
    try:
        clean_text = anonymise(raw_text)
    except Exception as e:
        return jsonify({'error': 'Anonymisation failed. Please try again.'}), 500

    # ── BUILD CASE ID ─────────────────────────────────────────────────────────
    case_id = 'CC-' + datetime.now().strftime('%Y%m%d') + '-' + str(uuid.uuid4())[:6].upper()

    # ── EMAIL TO SCAN INBOX ───────────────────────────────────────────────────
    try:
        body = f"""
<div style="font-family:Arial,sans-serif;background:#050505;color:#e8ffe8;padding:40px;max-width:700px;">
  <h1 style="color:#8ffe09;letter-spacing:4px;text-transform:uppercase;margin:0;">RECORD MONKEY</h1>
  <p style="color:#00f6f7;font-size:0.7rem;letter-spacing:3px;text-transform:uppercase;margin:4px 0 20px;">Complaint Checker — Inbound</p>
  <hr style="border:none;border-top:1px solid #222;margin-bottom:20px;">
  <table style="width:100%;margin-bottom:20px;border-collapse:collapse;">
    <tr><td style="color:#00f6f7;font-size:0.7rem;text-transform:uppercase;letter-spacing:2px;padding:6px 12px 6px 0;width:160px;">Case Ref</td><td style="color:#fff;">{case_id}</td></tr>
    <tr><td style="color:#00f6f7;font-size:0.7rem;text-transform:uppercase;letter-spacing:2px;padding:6px 12px 6px 0;">Sender Email</td><td style="color:#fff;">{sender_email}</td></tr>
    <tr><td style="color:#00f6f7;font-size:0.7rem;text-transform:uppercase;letter-spacing:2px;padding:6px 12px 6px 0;">Practice</td><td style="color:#fff;">{practice_name or '—'}</td></tr>
    <tr><td style="color:#00f6f7;font-size:0.7rem;text-transform:uppercase;letter-spacing:2px;padding:6px 12px 6px 0;">Anonymised</td><td style="color:#8ffe09;font-weight:bold;">YES — raw file never stored</td></tr>
  </table>
  <h3 style="color:#8ffe09;letter-spacing:3px;text-transform:uppercase;font-size:0.75rem;margin:0 0 10px;">Anonymised Complaint Text</h3>
  <div style="background:#111;padding:16px;color:#aaa;font-size:0.88rem;border-left:3px solid #8ffe09;white-space:pre-wrap;">{clean_text}</div>
  <p style="color:#333;font-size:0.7rem;margin-top:24px;">Reply to: {sender_email}</p>
</div>
"""
        msg = Message(
            subject    = f'[COMPLAINT CHECKER] {case_id} — from {sender_email}',
            sender     = ANTITROLL_EMAIL,
            recipients = ['scan@antitroll.co.uk'],
            reply_to   = sender_email,
            html       = body
        )
        mail.send(msg)
    except Exception as e:
        print('Complaint check email error:', e)
        return jsonify({'error': 'Could not send for processing. Please try again.'}), 500

    return jsonify({
        'success':  True,
        'case_id':  case_id,
        'message':  'Your complaint is in the wash. Report coming to ' + sender_email
    })


if __name__ == '__main__':
    app.run(debug=True, port=5006)
