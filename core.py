"""
AntiTroll Core Anonymiser Engine
=====================
Shared logic used by both:
  - audit.py      (bulk historical scan)
  - reply.py      (live single-review reply tool)

Fix 1: AI-powered anonymiser replaces naive regex.
Fix 2: AI-driven compliance checker replaces keyword spotting.
Fix 3: AI-driven replacement reply generator.
Fix 4: Persistent encryption key.
Fix 5: Email results to hello@antitroll.co.uk.
Raw review text is anonymised BEFORE anything else happens.
The raw text never goes anywhere else.
"""

import os
import json
import logging
import smtplib
import base64
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from anthropic import Anthropic
from cryptography.fernet import Fernet

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
logger = logging.getLogger(__name__)

client = Anthropic()


# ══════════════════════════════════════════════════════════════════════════════
# FIX 1 — AI ANONYMISER
# ══════════════════════════════════════════════════════════════════════════════

ANONYMISER_SYSTEM_PROMPT = """
You are a strict data anonymiser for UK dental practice compliance.

Your ONLY job is to strip identifying information from text and return
a clean anonymised version. You return NOTHING else — no explanation,
no commentary, no preamble.

Replace the following with the placeholders shown:
  - Patient names (first, last, or full)     → [PATIENT]
  - Dates (any format, including relative     → [DATE]
    terms: yesterday, today, tomorrow,
    last week, last month, next Tuesday etc)
  - Treatment types (filling, crown, root     → [TREATMENT]
    canal, implant, extraction, whitening,
    brace, veneer, scale and polish, etc)
  - Any appointment reference or time         → [APPOINTMENT]
  - Email addresses                           → [REDACTED]
  - Phone numbers                             → [REDACTED]
  - Postcodes or addresses                    → [REDACTED]
  - Anything else that could identify         → [REDACTED]
    a specific individual

CRITICAL RULES:
1. Implied identity counts. "The only emergency patient seen on Tuesday
   afternoon" must become "The only [APPOINTMENT] patient seen on [DATE]"
2. Informal names count. "Hi Dave" → "Hi [PATIENT]"
3. Indirect treatment references count. "The work on my upper left" →
   "The [TREATMENT] on my upper left"
4. Return ONLY the anonymised text. No quotes around it. No explanation.
5. If there is nothing to anonymise, return the text exactly as given.
6. Never add anything that was not in the original text.
"""


def anonymise(raw_text: str) -> str:
    """
    Send raw text to Claude for anonymisation.
    Returns anonymised text only.
    Raw text is not stored, logged, or transmitted anywhere else.
    """
    logger.info("Anonymising text (length: %d chars)", len(raw_text))

    response = client.messages.create(
        model="claude-opus-4-5",
        max_tokens=1024,
        system=ANONYMISER_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": raw_text}]
    )

    anonymised = response.content[0].text.strip()

    if len(anonymised) > len(raw_text) * 1.5:
        logger.warning("Anonymised text is much longer than input — manual review advised.")

    logger.info("Anonymisation complete.")
    return anonymised


def strip_and_log(reply_id: str, review_datetime: str, raw_content: str) -> tuple:
    """
    Log minimum identifier only, anonymise, discard raw text.
    Returns: (anonymised_content, review_datetime)
    """
    logger.info("Processing | %s | Review posted: %s", reply_id, review_datetime)
    anonymised = anonymise(raw_content)
    return anonymised, review_datetime


# ══════════════════════════════════════════════════════════════════════════════
# FIX 2 — AI-DRIVEN COMPLIANCE CHECKER
# ══════════════════════════════════════════════════════════════════════════════

COMPLIANCE_SYSTEM_PROMPT = """
You are a UK dental regulatory compliance specialist with deep knowledge of:

  GDC Standard 4.2.3
  ───────────────────
  Dental professionals must not respond to online reviews in a way that
  could identify a patient, reveal any clinical detail, or confirm that
  the reviewer is a patient of the practice. Doing so constitutes a
  breach of patient confidentiality, regardless of whether the patient
  posted the review themselves. The duty of confidentiality belongs to
  the professional, not the patient.

  UK GDPR — Special Category Data
  ────────────────────────────────
  Health data is special category data under Article 9 UK GDPR.
  Confirming that a named or identifiable individual attended a dental
  practice, or referencing any aspect of their treatment, constitutes
  processing of special category data in a public forum without a lawful
  basis. This applies even when the information appears to be already
  public in the review itself.

  CQC Regulation 17 — Good Governance
  ────────────────────────────────────
  CQC expects providers to respond to complaints and feedback in a way
  that is professional, non-defensive, acknowledges concerns, and invites
  resolution through an appropriate private channel. Dismissive, sarcastic,
  or defensive replies constitute a governance failure.

You will receive an anonymised review reply (identifying information already
replaced with placeholders like [PATIENT], [DATE], [TREATMENT]).

Return a JSON object — nothing else, no preamble, no markdown, no code fences.

Exact structure required:
{
  "risk_level": "HIGH" | "MEDIUM" | "LOW",
  "breaches": [
    {
      "framework": "GDC 4.2.3" | "UK GDPR" | "CQC Reg 17",
      "description": "Plain English explanation of the specific breach",
      "severity": "HIGH" | "MEDIUM" | "LOW"
    }
  ],
  "reasoning": "One paragraph plain English overall assessment",
  "salvageable": true | false
}

RISK LEVEL RULES:
- HIGH: Any GDC 4.2.3 or UK GDPR breach. Reply must not be posted.
- MEDIUM: No regulatory breach but unprofessional, defensive, or missing
  an offline resolution invitation. Needs rewriting.
- LOW: Fully compliant. No action needed.

BREACH RULES:
- Only report actual breaches, not hypothetical ones.
- Each breach must cite the specific rule, not just the framework name.
- If no breaches, return an empty array.

SALVAGEABLE:
- true if intent is sound but execution is wrong
- false if reply is fundamentally non-compliant and must be scrapped

You are assessing the REPLY by the dental practice, not the patient's review.
"""


def assess_compliance(anonymised_reply: str) -> dict:
    """
    Sends anonymised reply to Claude for compliance assessment.
    Returns structured dict: risk_level, breaches, reasoning, salvageable.
    Only ever receives anonymised content — never raw text.
    """
    logger.info("Running compliance assessment...")

    response = client.messages.create(
        model="claude-opus-4-5",
        max_tokens=1024,
        system=COMPLIANCE_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": anonymised_reply}]
    )

    raw_json = response.content[0].text.strip()
    raw_json = raw_json.replace("```json", "").replace("```", "").strip()

    try:
        result = json.loads(raw_json)
    except json.JSONDecodeError:
        logger.error("Compliance checker returned invalid JSON — defaulting to HIGH risk.")
        result = {
            "risk_level": "HIGH",
            "breaches": [{
                "framework": "SYSTEM ERROR",
                "description": "Compliance check failed to parse — treat as HIGH risk, review manually.",
                "severity": "HIGH"
            }],
            "reasoning": "JSON parse error in compliance checker. Manual review required.",
            "salvageable": False
        }

    logger.info("Compliance assessment complete. Risk: %s", result.get("risk_level", "UNKNOWN"))
    return result


# ══════════════════════════════════════════════════════════════════════════════
# FIX 3 — AI-DRIVEN REPLACEMENT REPLY GENERATOR
# ══════════════════════════════════════════════════════════════════════════════

REPLY_SYSTEM_PROMPT = """
You are a specialist in UK dental compliance and patient communication.

You write replacement replies to Google and online reviews on behalf of
dental practices. Every reply must comply with:

  GDC Standard 4.2.3 — never confirm patient identity, never reference
  clinical detail, never confirm attendance at the practice.

  UK GDPR Article 9 — never process special category health data in a
  public forum, even if the patient disclosed it themselves.

  CQC Regulation 17 — professional, non-defensive, acknowledges the
  concern, invites private resolution.

You will be given:
  - The anonymised review text (what the patient wrote)
  - The anonymised original reply (what the practice wrote, if any)
  - The compliance assessment (what was wrong with it)
  - The reply tier requested

REPLY TIERS:

  CAUTIOUS — confirms absolutely nothing. Does not acknowledge a visit
  occurred, does not reference any specific concern, does not use any
  language that could connect this response to this individual. Warmly
  invites contact. Suitable for practices that have had complaints before
  or want maximum protection.

  STANDARD — acknowledges feedback was received and that the practice
  takes it seriously, without confirming any specifics. Invites offline
  resolution. Warm, human, not corporate. Suitable for most practices.

  RELAXED — slightly warmer acknowledgement, can reference the general
  nature of the concern (e.g. waiting times, customer service) without
  any clinical or identifying detail. Still fully GDC compliant. Suitable
  for practices comfortable with a small amount of residual risk.

RULES FOR ALL TIERS:
- Never use the reviewer's name
- Never reference any treatment, procedure, or clinical detail
- Never confirm or imply the reviewer is a patient
- Never reference dates, appointment times, or visit frequency
- Never be defensive, dismissive, or imply the reviewer is wrong
- Always invite private resolution with a specific contact method
- Sound like a real human wrote it — not a legal department
- Never use hollow phrases like "we take all feedback seriously"
- Maximum 80 words
- UK English only

You must return a JSON object — nothing else, no preamble, no markdown.

Exact structure:
{
  "reply": "The replacement reply text — dentist sees this",
  "reasoning": "Two or three sentences explaining the compliance decisions made — for AntiTroll internal use only, never shown to the dentist"
}
"""


def generate_reply(
    anonymised_review: str,
    anonymised_original_reply: str,
    compliance_result: dict,
    tier: str = "standard"
) -> dict:
    """
    Generates a compliant replacement reply at the requested tier.
    Returns dict with 'reply' (for dentist) and 'reasoning' (internal only).
    Tier options: 'cautious', 'standard', 'relaxed'
    Only anonymised content is ever sent here — never raw text.
    """
    valid_tiers = ["cautious", "standard", "relaxed"]
    if tier.lower() not in valid_tiers:
        logger.warning("Invalid tier '%s' — defaulting to standard.", tier)
        tier = "standard"

    logger.info("Generating %s tier replacement reply...", tier.upper())

    breaches_summary = ""
    if compliance_result.get("breaches"):
        breaches_summary = "\n".join([
            f"- [{b['framework']}] {b['description']}"
            for b in compliance_result["breaches"]
        ])
    else:
        breaches_summary = "None identified — reply may be low risk but still needs improvement."

    user_content = f"""
TIER REQUESTED: {tier.upper()}

ANONYMISED REVIEW (what the patient wrote):
{anonymised_review}

ANONYMISED ORIGINAL REPLY (what the practice wrote):
{anonymised_original_reply if anonymised_original_reply else "No reply posted yet."}

COMPLIANCE ISSUES IDENTIFIED:
{breaches_summary}

OVERALL RISK: {compliance_result.get('risk_level', 'UNKNOWN')}
SALVAGEABLE: {'Yes' if compliance_result.get('salvageable') else 'No — scrap and rewrite'}

Please generate a compliant replacement reply at the {tier.upper()} tier.
"""

    response = client.messages.create(
        model="claude-opus-4-5",
        max_tokens=512,
        system=REPLY_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": user_content}]
    )

    raw_json = response.content[0].text.strip()
    raw_json = raw_json.replace("```json", "").replace("```", "").strip()

    try:
        result = json.loads(raw_json)
    except json.JSONDecodeError:
        logger.error("Reply generator returned invalid JSON.")
        result = {
            "reply": "Thank you for your feedback. Please contact our practice manager directly so we can discuss this properly.",
            "reasoning": "JSON parse error — safe fallback reply used. Manual review recommended."
        }

    logger.info("Replacement reply generated.")
    return result


# ══════════════════════════════════════════════════════════════════════════════
# FIX 4 — PERSISTENT ENCRYPTION KEY
# ══════════════════════════════════════════════════════════════════════════════

KEY_FILE = "antitroll.key"


def load_or_create_key() -> Fernet:
    """
    Loads the encryption key from disk if it exists.
    Creates and saves a new one if it doesn't.
    Never commit this file to GitHub. Never share it.
    """
    if os.path.exists(KEY_FILE):
        with open(KEY_FILE, "rb") as f:
            key = f.read()
        logger.info("Encryption key loaded from %s", KEY_FILE)
    else:
        key = Fernet.generate_key()
        with open(KEY_FILE, "wb") as f:
            f.write(key)
        logger.info("New encryption key generated and saved to %s", KEY_FILE)
    return Fernet(key)


cipher = load_or_create_key()


def encrypt_record(data: dict) -> str:
    """Encrypts a dict and returns base64 string for storage."""
    raw = json.dumps(data).encode()
    return base64.b64encode(cipher.encrypt(raw)).decode()


def decrypt_record(encrypted_b64: str) -> dict:
    """Decrypts a base64 string and returns the original dict."""
    raw = base64.b64decode(encrypted_b64.encode())
    return json.loads(cipher.decrypt(raw).decode())


# ══════════════════════════════════════════════════════════════════════════════
# FIX 5 — EMAIL RESULTS TO HELLO@ANTITROLL.CO.UK
# ══════════════════════════════════════════════════════════════════════════════

def email_results(results: list):
    """
    Emails compliance results to hello@antitroll.co.uk.
    Nothing sensitive is printed to screen.
    """
    YOUR_EMAIL = "hello@antitroll.co.uk"
    YOUR_PASSWORD = os.environ.get("MAIL_PASSWORD", "YOUR_PASSWORD_HERE")  # replace this
    TO_EMAIL = "hello@antitroll.co.uk"

    body = "ANTITROLL COMPLIANCE RESULTS\n"
    body += "=" * 50 + "\n\n"

    for r in results:
        body += f"ID: {r['id']}\n"
        body += f"RISK: {r['risk_level']}\n"
        body += f"REPLY: {r['reply']}\n"
        body += f"REASONING: {r['reasoning']}\n"
        body += "-" * 40 + "\n\n"

    msg = MIMEMultipart()
    msg['From'] = YOUR_EMAIL
    msg['To'] = TO_EMAIL
    msg['Subject'] = "AntiTroll Compliance Report"
    msg.attach(MIMEText(body, 'plain'))

    with smtplib.SMTP_SSL('smtp.hostinger.com', 465) as server:
        server.login(YOUR_EMAIL, YOUR_PASSWORD)
        server.sendmail(YOUR_EMAIL, TO_EMAIL, msg.as_string())

    logger.info("Results emailed to %s", TO_EMAIL)


# ══════════════════════════════════════════════════════════════════════════════
# MAIN — FULL PIPELINE
# ══════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    test_cases = [
        {
            "id": "Reply #1",
            "datetime": "2025-03-15 14:32:00",
            "review": "Terrible experience. Dr Patel was rude and my filling fell out after two days.",
            "reply": "Dear Sandra, we're so sorry your filling on the 3rd didn't hold. Dr Patel has asked us to pass on his apologies. Please call us to rebook.",
        },
        {
            "id": "Reply #2",
            "datetime": "2025-03-14 09:15:00",
            "review": "Waited 45 minutes past my appointment time with no explanation.",
            "reply": "We take all feedback seriously and apologise if you felt this way. We disagree that waiting times are a consistent issue.",
        },
        {
            "id": "Reply #3",
            "datetime": "2025-03-13 17:45:00",
            "review": "Really lovely practice, felt very well looked after.",
            "reply": "Thank you so much! We're so pleased you had a great experience. See you at your next checkup!",
        },
    ]

    results = []

    for case in test_cases:
        # Fix 1 — anonymise both review and reply
        anon_reply, _ = strip_and_log(case["id"], case["datetime"], case["reply"])
        anon_review, _ = strip_and_log(case["id"] + "-review", case["datetime"], case["review"])

        # Fix 2 — compliance check on anonymised reply
        compliance = assess_compliance(anon_reply)

        # Fix 3 — generate compliant replacement reply
        generated = generate_reply(anon_review, anon_reply, compliance, "standard")

        # Fix 4 — encrypt and store record
        record = {
            "id": case["id"],
            "datetime": case["datetime"],
            "risk_level": compliance["risk_level"],
            "reply": generated["reply"],
            "reasoning": generated["reasoning"]
        }
        encrypt_record(record)
        logger.info("Record %s encrypted successfully.", case["id"])

        results.append(record)

    # Fix 5 — email results, nothing printed to screen
    email_results(results)
    logger.info("Done. Check hello@antitroll.co.uk for results.")
