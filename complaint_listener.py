"""
ANTITROLL — Complaint File Listener
=====================================
Polls scan@antitroll.co.uk via IMAP.
For each new email:
  1. Extracts text from body or attachment (PDF, .txt, .docx)
  2. Anonymises all content through core.py
  3. Runs the Complaint Checker AI assessment
  4. Emails the report back to the sender
  5. Emails the full owner copy to hello@antitroll.co.uk

Run continuously:
    python complaint_listener.py

Or schedule with cron every 5 minutes:
    */5 * * * * /usr/bin/python3 /path/to/complaint_listener.py
"""

import imaplib
import email
import smtplib
import os
import json
import time
import logging
import uuid
from datetime import datetime
from email import policy
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from io import BytesIO
from anthropic import Anthropic

# Optional PDF and DOCX support — install if needed
try:
    import pdfplumber
    PDF_SUPPORT = True
except ImportError:
    PDF_SUPPORT = False
    logging.warning("pdfplumber not installed — PDF attachments will be skipped. Run: pip install pdfplumber")

try:
    import docx
    DOCX_SUPPORT = True
except ImportError:
    DOCX_SUPPORT = False
    logging.warning("python-docx not installed — .docx attachments will be skipped. Run: pip install python-docx")

from core import anonymise

# ── LOGGING ──────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
logger = logging.getLogger(__name__)

# ── CONFIG ────────────────────────────────────────────────────────────────────
IMAP_HOST      = 'imap.hostinger.com'
IMAP_PORT      = 993
SMTP_HOST      = 'smtp.hostinger.com'
SMTP_PORT      = 465
SCAN_EMAIL     = 'scan@antitroll.co.uk'
OWNER_EMAIL    = 'hello@antitroll.co.uk'
EMAIL_PASSWORD = os.environ.get('MAIL_PASSWORD', 'YOUR_PASSWORD_HERE')
POLL_INTERVAL  = 300  # seconds between inbox checks (5 minutes)

anthropic_client = Anthropic()

# ── COMPLAINT CHECKER PROMPT ──────────────────────────────────────────────────
COMPLAINT_CHECKER_PROMPT = """
You are a Complaint Checker AI for UK dental practice compliance.

Your task is to examine a complaint file and assess whether the complaint
has been properly recorded, progressed, evidenced, and closed in line with
general complaint-handling principles (GDC, CQC, NHS).

Your job is NOT to decide whether the complaint outcome was correct.
Your job is to answer: "Has this complaint been properly recorded,
progressed, and closed — or is it still open?"

Review the information provided and assess whether the complaint has been:
1. Recognised as a complaint
2. Logged properly
3. Assigned to an appropriate person or team
4. Acknowledged
5. Progressed with clear actions
6. Responded to
7. Resolved or given an outcome
8. Closed correctly
9. Supported by evidence

For each point, answer: Yes / No / Unclear / Not applicable
For every answer, explain briefly what evidence supports your decision,
or what evidence is missing.

Return a JSON object — nothing else, no preamble, no markdown, no code fences.

{
  "overall_status": "Open" | "Overdue" | "Resolved" | "Closed",
  "summary": "Brief plain English summary of the complaint's current position",
  "checklist": [
    {
      "requirement": "Recognised as a complaint",
      "status": "Yes" | "No" | "Unclear" | "Not applicable",
      "evidence_found": "What evidence supports this",
      "gap": "What is missing or unclear"
    }
  ],
  "key_weaknesses": ["List of main issues preventing closure or proof"],
  "required_actions": ["List of specific next actions needed"],
  "final_decision": "One sentence: This complaint is currently [status] because [reason].",
  "score": "X/9 requirements met"
}

The checklist must cover all 9 requirements in order.
Use plain English. Be practical, objective, and evidence-based.
Do not assume something happened unless it is shown in the file.
"""


# ── TEXT EXTRACTION ───────────────────────────────────────────────────────────

def extract_text_from_pdf(attachment_bytes):
    if not PDF_SUPPORT:
        return None
    try:
        with pdfplumber.open(BytesIO(attachment_bytes)) as pdf:
            pages = [page.extract_text() or '' for page in pdf.pages]
            return '\n'.join(pages).strip()
    except Exception as e:
        logger.error("PDF extraction failed: %s", e)
        return None


def extract_text_from_docx(attachment_bytes):
    if not DOCX_SUPPORT:
        return None
    try:
        doc = docx.Document(BytesIO(attachment_bytes))
        return '\n'.join([para.text for para in doc.paragraphs]).strip()
    except Exception as e:
        logger.error("DOCX extraction failed: %s", e)
        return None


def extract_text_from_email(msg):
    """
    Pull all usable text from an email message.
    Checks body (plain text) first, then attachments.
    Returns list of (source_label, text) tuples.
    """
    sources = []

    for part in msg.walk():
        content_type     = part.get_content_type()
        content_disposition = str(part.get('Content-Disposition', ''))
        filename         = part.get_filename()

        # Plain text body
        if content_type == 'text/plain' and 'attachment' not in content_disposition:
            try:
                body = part.get_payload(decode=True).decode('utf-8', errors='replace').strip()
                if len(body) > 50:
                    sources.append(('Email body', body))
            except Exception:
                pass

        # Attachments
        elif filename:
            attachment_bytes = part.get_payload(decode=True)
            if not attachment_bytes:
                continue

            fname_lower = filename.lower()

            if fname_lower.endswith('.pdf'):
                text = extract_text_from_pdf(attachment_bytes)
                if text:
                    sources.append((f'Attachment: {filename}', text))

            elif fname_lower.endswith('.docx'):
                text = extract_text_from_docx(attachment_bytes)
                if text:
                    sources.append((f'Attachment: {filename}', text))

            elif fname_lower.endswith('.txt'):
                try:
                    text = attachment_bytes.decode('utf-8', errors='replace').strip()
                    if text:
                        sources.append((f'Attachment: {filename}', text))
                except Exception:
                    pass

    return sources


# ── COMPLAINT CHECKER ─────────────────────────────────────────────────────────

def run_complaint_check(anonymised_text):
    """Run the anonymised text through the Complaint Checker AI."""
    logger.info("Running Complaint Checker (text length: %d chars)", len(anonymised_text))

    response = anthropic_client.messages.create(
        model='claude-opus-4-5',
        max_tokens=2048,
        system=COMPLAINT_CHECKER_PROMPT,
        messages=[{'role': 'user', 'content': anonymised_text}]
    )

    raw = response.content[0].text.strip()
    raw = raw.replace('```json', '').replace('```', '').strip()

    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        logger.error("Complaint Checker returned invalid JSON")
        return {
            'overall_status': 'Unclear',
            'summary': 'Assessment could not be completed — please resubmit.',
            'checklist': [],
            'key_weaknesses': ['AI parse error — manual review required'],
            'required_actions': ['Resubmit the complaint file'],
            'final_decision': 'This complaint could not be assessed due to a processing error.',
            'score': '0/9'
        }


# ── REPORT BUILDER ────────────────────────────────────────────────────────────

STATUS_COLOURS = {
    'Open':     '#FFB800',
    'Overdue':  '#FF2C2C',
    'Resolved': '#4499FF',
    'Closed':   '#8ffe09',
}

TICK = {'Yes': '✓', 'No': '✗', 'Unclear': '?', 'Not applicable': '—'}
ROW_COLOUR = {'Yes': '#0a1a0a', 'No': '#1a0000', 'Unclear': '#1a1400', 'Not applicable': '#0d0d0d'}


def build_report_html(result, case_id, source_label):
    status        = result.get('overall_status', 'Unclear')
    status_colour = STATUS_COLOURS.get(status, '#ffffff')
    checklist     = result.get('checklist', [])
    weaknesses    = result.get('key_weaknesses', [])
    actions       = result.get('required_actions', [])

    checklist_rows = ''
    for item in checklist:
        s      = item.get('status', 'Unclear')
        symbol = TICK.get(s, '?')
        bg     = ROW_COLOUR.get(s, '#0d0d0d')
        colour = '#8ffe09' if s == 'Yes' else '#FF2C2C' if s == 'No' else '#FFB800' if s == 'Unclear' else '#555'
        checklist_rows += f"""
        <tr style="background:{bg};">
          <td style="padding:10px 14px;color:#ccc;font-size:0.85rem;border-bottom:1px solid #1a1a1a;">{item.get('requirement','')}</td>
          <td style="padding:10px 14px;color:{colour};font-weight:bold;font-size:0.85rem;border-bottom:1px solid #1a1a1a;white-space:nowrap;">{symbol} {s}</td>
          <td style="padding:10px 14px;color:#777;font-size:0.8rem;border-bottom:1px solid #1a1a1a;">{item.get('evidence_found','—')}</td>
          <td style="padding:10px 14px;color:#888;font-size:0.8rem;border-bottom:1px solid #1a1a1a;">{item.get('gap','—')}</td>
        </tr>"""

    weakness_items = ''.join([f'<li style="margin-bottom:6px;color:#aaa;">{w}</li>' for w in weaknesses])
    action_items   = ''.join([f'<li style="margin-bottom:6px;color:#ccc;">{a}</li>' for a in actions])

    return f"""
<div style="font-family:Arial,sans-serif;background:#050505;color:#e8ffe8;padding:40px;max-width:740px;">

  <h1 style="color:#8ffe09;letter-spacing:4px;text-transform:uppercase;margin:0;font-size:2rem;">ANTITROLL</h1>
  <p style="color:#555;font-size:0.7rem;letter-spacing:3px;text-transform:uppercase;margin:4px 0 24px;">Complaint Checker Report</p>
  <hr style="border:none;border-top:2px solid #8ffe09;margin-bottom:28px;">

  <table style="width:100%;margin-bottom:28px;border-collapse:collapse;">
    <tr><td style="color:#555;font-size:0.7rem;text-transform:uppercase;letter-spacing:2px;padding:5px 12px 5px 0;width:130px;">Case Ref</td><td style="color:#fff;">{case_id}</td></tr>
    <tr><td style="color:#555;font-size:0.7rem;text-transform:uppercase;letter-spacing:2px;padding:5px 12px 5px 0;">Source</td><td style="color:#fff;">{source_label}</td></tr>
    <tr><td style="color:#555;font-size:0.7rem;text-transform:uppercase;letter-spacing:2px;padding:5px 12px 5px 0;">Score</td><td style="color:#8ffe09;font-weight:bold;">{result.get('score','—')}</td></tr>
    <tr><td style="color:#555;font-size:0.7rem;text-transform:uppercase;letter-spacing:2px;padding:5px 12px 5px 0;">Date</td><td style="color:#fff;">{datetime.now().strftime('%d %b %Y · %H:%M')}</td></tr>
  </table>

  <div style="padding:20px 24px;margin-bottom:28px;border:3px solid {status_colour};background:rgba(255,255,255,0.02);">
    <div style="font-family:Arial Black,sans-serif;font-size:2.2rem;color:{status_colour};letter-spacing:3px;text-transform:uppercase;margin-bottom:8px;">{status.upper()}</div>
    <div style="font-size:0.9rem;color:#888;line-height:1.6;">{result.get('summary','')}</div>
  </div>

  <h3 style="color:#8ffe09;letter-spacing:3px;text-transform:uppercase;font-size:0.75rem;margin:0 0 12px;">Checklist Assessment</h3>
  <table style="width:100%;border-collapse:collapse;margin-bottom:28px;">
    <thead>
      <tr style="background:#111;">
        <th style="padding:10px 14px;text-align:left;color:#555;font-size:0.65rem;letter-spacing:3px;text-transform:uppercase;border-bottom:2px solid #222;">Requirement</th>
        <th style="padding:10px 14px;text-align:left;color:#555;font-size:0.65rem;letter-spacing:3px;text-transform:uppercase;border-bottom:2px solid #222;">Status</th>
        <th style="padding:10px 14px;text-align:left;color:#555;font-size:0.65rem;letter-spacing:3px;text-transform:uppercase;border-bottom:2px solid #222;">Evidence Found</th>
        <th style="padding:10px 14px;text-align:left;color:#555;font-size:0.65rem;letter-spacing:3px;text-transform:uppercase;border-bottom:2px solid #222;">Gap / Action</th>
      </tr>
    </thead>
    <tbody>{checklist_rows}</tbody>
  </table>

  <h3 style="color:#FF2C2C;letter-spacing:3px;text-transform:uppercase;font-size:0.75rem;margin:0 0 10px;">Key Weaknesses</h3>
  <ul style="padding-left:20px;margin-bottom:28px;">{weakness_items if weakness_items else '<li style="color:#555;">None identified.</li>'}</ul>

  <h3 style="color:#8ffe09;letter-spacing:3px;text-transform:uppercase;font-size:0.75rem;margin:0 0 10px;">Required Next Actions</h3>
  <ul style="padding-left:20px;margin-bottom:28px;">{action_items if action_items else '<li style="color:#555;">No actions required.</li>'}</ul>

  <div style="border-left:3px solid {status_colour};padding:14px 20px;background:#0d0d0d;margin-bottom:28px;">
    <p style="color:#ccc;font-size:0.9rem;margin:0;">{result.get('final_decision','')}</p>
  </div>

  <hr style="border:none;border-top:1px solid #1a1a1a;margin-bottom:16px;">
  <p style="color:#222;font-size:0.6rem;line-height:1.6;">
    All content was anonymised before processing. No patient names, dates of birth, NHS numbers or
    identifying details were transmitted to or stored by ANTITROLL. This report is for practice
    guidance only and does not constitute legal advice. ANTITROLL · Manchester · UK · hello@antitroll.co.uk
  </p>
</div>
"""


# ── EMAIL HELPERS ─────────────────────────────────────────────────────────────

def send_email(to, subject, html_body, reply_to=None):
    msg = MIMEMultipart('alternative')
    msg['Subject'] = subject
    msg['From']    = SCAN_EMAIL
    msg['To']      = to
    if reply_to:
        msg['Reply-To'] = reply_to
    msg.attach(MIMEText(html_body, 'html'))

    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT) as server:
        server.login(SCAN_EMAIL, EMAIL_PASSWORD)
        server.sendmail(SCAN_EMAIL, to, msg.as_string())
    logger.info("Email sent to %s", to)


def send_report_to_sender(sender_email, result, case_id, source_label):
    status  = result.get('overall_status', 'Unclear')
    score   = result.get('score', '—')
    subject = f'[ANTITROLL] Complaint Checker Report — {status} — {score} — {case_id}'
    html    = build_report_html(result, case_id, source_label)
    send_email(sender_email, subject, html)


def send_owner_copy(sender_email, result, case_id, source_label, anonymised_text):
    status  = result.get('overall_status', 'Unclear')
    score   = result.get('score', '—')
    subject = f'[ANTITROLL OWNER] Complaint Check — {sender_email} — {status} — {score} — {case_id}'

    report_html = build_report_html(result, case_id, source_label)

    extra = f"""
<div style="font-family:Arial,sans-serif;background:#050505;color:#e8ffe8;padding:40px;max-width:740px;margin-bottom:0;">
  <h3 style="color:#8ffe09;letter-spacing:3px;text-transform:uppercase;font-size:0.75rem;margin:0 0 10px;">Sender</h3>
  <p style="color:#ccc;margin-bottom:24px;">{sender_email}</p>
  <h3 style="color:#8ffe09;letter-spacing:3px;text-transform:uppercase;font-size:0.75rem;margin:0 0 10px;">Anonymised Text Submitted</h3>
  <div style="background:#111;padding:16px;color:#aaa;font-size:0.82rem;white-space:pre-wrap;border-left:3px solid #333;">{anonymised_text[:3000]}{'...' if len(anonymised_text) > 3000 else ''}</div>
</div>
"""
    send_email(OWNER_EMAIL, subject, extra + report_html)


def send_error_reply(sender_email, case_id, reason):
    html = f"""
<div style="font-family:Arial,sans-serif;background:#050505;color:#e8ffe8;padding:40px;max-width:600px;">
  <h1 style="color:#8ffe09;letter-spacing:4px;text-transform:uppercase;margin:0;">ANTITROLL</h1>
  <p style="color:#555;font-size:0.7rem;letter-spacing:3px;text-transform:uppercase;margin:4px 0 24px;">Complaint Checker</p>
  <hr style="border:none;border-top:2px solid #8ffe09;margin-bottom:24px;">
  <p style="margin-bottom:16px;">We received your email (Case Ref: {case_id}) but could not process it.</p>
  <p style="color:#FF2C2C;margin-bottom:24px;"><strong>{reason}</strong></p>
  <p>Please ensure you send:</p>
  <ul style="color:#aaa;line-height:2;">
    <li>A PDF, Word document (.docx), or plain text (.txt) file</li>
    <li>All patient names, dates, and treatment details anonymised before sending</li>
  </ul>
  <p style="margin-top:24px;color:#555;">Reply to this email or contact hello@antitroll.co.uk if you need help.</p>
</div>
"""
    send_email(sender_email, f'[ANTITROLL] Submission Error — {case_id}', html)


# ── IMAP LISTENER ─────────────────────────────────────────────────────────────

def process_inbox():
    logger.info("Connecting to IMAP...")
    try:
        mail = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT)
        mail.login(SCAN_EMAIL, EMAIL_PASSWORD)
        mail.select('INBOX')

        _, message_ids = mail.search(None, 'UNSEEN')
        ids = message_ids[0].split()

        if not ids:
            logger.info("No new emails.")
            mail.logout()
            return

        logger.info("%d new email(s) found.", len(ids))

        for msg_id in ids:
            try:
                process_single_email(mail, msg_id)
            except Exception as e:
                logger.error("Failed processing email %s: %s", msg_id, e)

        mail.logout()

    except Exception as e:
        logger.error("IMAP connection failed: %s", e)


def process_single_email(mail, msg_id):
    _, data   = mail.fetch(msg_id, '(RFC822)')
    raw_email = data[0][1]
    msg       = email.message_from_bytes(raw_email, policy=policy.default)

    sender  = msg.get('From', '')
    subject = msg.get('Subject', '(no subject)')
    case_id = 'CC-' + datetime.now().strftime('%Y%m%d') + '-' + str(uuid.uuid4())[:6].upper()

    # Extract sender email address
    sender_email = email.utils.parseaddr(sender)[1]
    logger.info("Processing email from %s | Subject: %s | Case: %s", sender_email, subject, case_id)

    # Extract text sources
    sources = extract_text_from_email(msg)

    if not sources:
        logger.warning("No usable text found in email %s", case_id)
        send_error_reply(
            sender_email, case_id,
            'No readable attachment found. Please attach a PDF, .docx, or .txt file.'
        )
        mail.store(msg_id, '+FLAGS', '\\Seen')
        return

    # Combine all sources
    combined_raw = '\n\n---\n\n'.join([f"[{label}]\n{text}" for label, text in sources])
    source_label = ', '.join([label for label, _ in sources])

    # Anonymise everything before AI sees it
    logger.info("Anonymising content...")
    anonymised = anonymise(combined_raw)

    # Run complaint check
    result = run_complaint_check(anonymised)

    # Send report to practice
    send_report_to_sender(sender_email, result, case_id, source_label)

    # Send full owner copy
    send_owner_copy(sender_email, result, case_id, source_label, anonymised)

    # Mark as read
    mail.store(msg_id, '+FLAGS', '\\Seen')
    logger.info("Case %s complete — %s", case_id, result.get('overall_status', '?'))


# ── MAIN LOOP ─────────────────────────────────────────────────────────────────

if __name__ == '__main__':
    logger.info("ANTITROLL Complaint Listener started.")
    logger.info("Polling %s every %d seconds.", SCAN_EMAIL, POLL_INTERVAL)

    while True:
        process_inbox()
        time.sleep(POLL_INTERVAL)
