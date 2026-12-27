"""Local mail schema, classification transactions and deadline registration."""
from datetime import datetime
import json
import re
import sqlite3
import time

import mail_classifier_v4 as ai
import mail_reliability as reliability
import mail_preferences as interests
import mail_priority_feedback as feedback
import mail_sender_intelligence as senders
import mail_threads as threads
import mail_language as language
import mail_subscriptions as subscriptions
import mail_productivity as productivity
import mail_reminders as reminders
import mail_security as security
import mail_delivery as delivery


DB_PATH = reliability.DB_PATH


def open_db(path=DB_PATH):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS mail (
        account TEXT NOT NULL, message_id TEXT NOT NULL,
        sender TEXT NOT NULL DEFAULT '', subject TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL CHECK(status IN ('done','failed')),
        priority TEXT, summary TEXT, action TEXT, deadline TEXT, reason TEXT,
        warnings TEXT, attempts INTEGER NOT NULL, retry_at REAL NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL, error TEXT,
        PRIMARY KEY(account, message_id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS deadline_tasks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        account TEXT NOT NULL, message_id TEXT NOT NULL,
        due_at REAL NOT NULL, source TEXT NOT NULL, base_reason TEXT,
        active INTEGER NOT NULL DEFAULT 1, promoted INTEGER NOT NULL DEFAULT 0,
        completed_at REAL, alerted_at REAL,
        UNIQUE(account,message_id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS mail_receipts (
        account TEXT NOT NULL, message_id TEXT NOT NULL, received_at REAL NOT NULL,
        PRIMARY KEY(account,message_id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS digest_deliveries (
        local_day TEXT PRIMARY KEY, delivered_at REAL NOT NULL
    )""")
    delivery.init_db(db)
    interests.init_db(db)
    reliability.init_db(db)
    feedback.init_db(db)
    senders.init_db(db)
    threads.init_db(db)
    language.init_db(db)
    subscriptions.init_db(db)
    productivity.init_db(db)
    reminders.init_db(db)
    security.init_db(db)
    db.commit()
    return db


def get_state(db, account, mid):
    return db.execute("SELECT status, attempts, retry_at FROM mail WHERE account=? AND message_id=?",
                      (account, mid)).fetchone()


def received_timestamp(message):
    """Use Gmail's internal timestamp, not the sender-controlled Date header."""
    try:
        stamp = int(message['internalDate']) / 1000
        return stamp if stamp > 0 else None
    except (KeyError, ValueError, TypeError, OverflowError):
        return None


def record_receipt(db, account, mid, message):
    stamp = received_timestamp(message or {})
    if stamp is not None:
        db.execute('''INSERT INTO mail_receipts(account,message_id,received_at)
            VALUES (?,?,?) ON CONFLICT(account,message_id)
            DO UPDATE SET received_at=excluded.received_at''', (account, mid, stamp))


NO_ACTION = re.compile(r'^(?:none\b|n/?a\b|not stated\b|no (?:action|reply|response|payment)\b|optional\b|nothing\b)', re.I)
ABS_DATE = r'(?:\d{4}-\d{2}-\d{2}|\d{1,2}\.\s*\d{1,2}\.\s*\d{4}\.?)'
ABS_TIME = r'\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:[Zz]|[+-]\d{2}:\d{2})?'


def parse_deadline(value):
    """Parse exact dates/times or a relative deadline already anchored by v3.3.

    Never restart the clock on a relative deadline. Date-only deadlines end
    at the end of the local calendar day, including the correct DST offset.
    """
    text = (value or '').strip().removeprefix('Service disconnection: ')
    anchored = re.fullmatch(r'(?:within|u roku od|\u0443 \u0440\u043e\u043a\u0443 \u043e\u0434)\s+\d{1,4}\s+[^()]+\(by (' + ABS_TIME + r')\)', text, re.I)
    day_anchor = re.fullmatch(r'(?:today|tomorrow|danas|sutra|\u0434\u0430\u043d\u0430\u0441|\u0441\u0443\u0442\u0440\u0430)\s*\((' + ABS_DATE + r')\)', text, re.I)
    if anchored or day_anchor:
        text = (anchored or day_anchor).group(1)
    try:
        if re.fullmatch(ABS_TIME, text):
            parsed = ai.calendar_deadline(text[:10], text[10:])
        elif re.fullmatch(ABS_DATE, text):
            parsed = ai.calendar_deadline(text, '')
        else:
            return None
        if parsed:
            return parsed[1].timestamp()
    except (ValueError, OverflowError, OSError):
        pass
    return None


def trackable(result):
    action = (result['action'] or '').strip()
    return (result['priority'] in ('important', 'urgent') and action
            and not NO_ACTION.search(action) and not ai.NON_REQUIRED.search(action))


def verified_due(message, result):
    """Require the same earliest, actionable source date used by classification."""
    parsed = parse_deadline(result['deadline'])
    if not message or parsed is None:
        return False
    try:
        source = ai.source_for(message)
        if source.preview or source.warnings:
            return False
        date = source.evidence(datetime.now().astimezone()).earliest
    except (ValueError, UnicodeError, TypeError):
        return False
    return bool(date and date[1] and date[0].strip() == result['deadline'].strip()
                and abs(date[1].timestamp() - parsed) < .001)


def track_result(db, account, mid, result, message=None, legacy=False):
    """Register a deadline without overwriting completion or previous alerts."""
    due = parse_deadline(result['deadline']) if trackable(result) else None
    old = db.execute('SELECT * FROM deadline_tasks WHERE account=? AND message_id=?', (account, mid)).fetchone()
    if due is None:
        if old:
            db.execute('UPDATE deadline_tasks SET active=0,promoted=0 WHERE id=?', (old['id'],))
        return None
    source = ('source-text rule' if verified_due(message, result) else
              'legacy cache estimate' if legacy else 'AI date estimate')
    completed_at = productivity.completion(db, account, mid)
    if old:
        # An email ID refers to the same message even if AI re-extraction changes its date.
        # Preserve completion and alert history on rechecks.
        db.execute('''UPDATE deadline_tasks SET due_at=?,source=?,active=1,
            base_reason=?,promoted=0,completed_at=COALESCE(completed_at,?) WHERE id=?''',
            (due, source, result['reason'], completed_at, old['id']))
        return old['id']
    # Legacy urgent entries may already have notified in the old monitor.
    # Avoid sending a second initial alert just because we added tracking.
    alerted = time.time() if legacy and result['priority'] == 'urgent' else None
    cur = db.execute('''INSERT INTO deadline_tasks
        (account,message_id,due_at,source,base_reason,alerted_at,completed_at)
        VALUES (?,?,?,?,?,?,?)''', (account, mid, due, source, result['reason'], alerted, completed_at))
    return cur.lastrowid


def seed_cached(db):
    """Register old results once; no Gmail or model calls."""
    with db:
        db.execute('BEGIN IMMEDIATE')
        rows = db.execute('''SELECT m.* FROM mail m LEFT JOIN deadline_tasks d
            ON m.account=d.account AND m.message_id=d.message_id
            WHERE m.status='done' AND d.id IS NULL AND m.priority IN ('important','urgent')''').fetchall()
        for row in rows:
            track_result(db, row['account'], row['message_id'], row, legacy=True)


def _capture_metadata(db, account, mid, message, subject):
    record_receipt(db, account, mid, message)
    threads.record_message(db, account, mid, message)
    subscriptions.capture(db, account, mid, message)
    productivity.capture(db, account, mid, message, subject)
    security.capture(db, account, mid, message)


def save_success(db, account, mid, sender, subject, result, warnings, attempts,
                 message=None, trace=None, *, alert_until=None):
    # Current classifier decisions must agree with the original message.
    # Keep legacy history import and explicit local edits backward compatible.
    if (trace and trace.basis and parse_deadline(result['deadline']) is not None
            and not verified_due(message, result)):
        result = dict(result, deadline='Not stated')
        warnings = [*warnings, 'Could not verify the proposed date against this message. No reminder set.']
    with db:
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        before=result['priority']
        result, sender_notes, sender_source=senders.apply(db,account,mid,sender,result,message,warnings,reader=ai.extract_body_with_notes)
        warnings=list(dict.fromkeys([*warnings,*sender_notes]))
        senders.record_decision(db,account,mid,before,result['priority'],sender_source)
        feedback.record_automatic(db,account,mid,result,trace)
        if sender_source!='none':
            db.execute("UPDATE priority_automatic SET source=source || ? WHERE account=? AND message_id=?",
                (' + sender: '+sender_source,account,mid))
        result=feedback.effective(db,account,mid,result)
        db.execute("""INSERT OR REPLACE INTO mail
          (account,message_id,sender,subject,status,priority,summary,action,deadline,reason,
           warnings,attempts,retry_at,updated_at,error)
          VALUES (?,?,?,?,'done',?,?,?,?,?,?,?,0,?,NULL)""",
          (account,mid,sender,subject,result['priority'],result['summary'],result['action'],
           result['deadline'],result['reason'],json.dumps(warnings,ensure_ascii=False),
           attempts,time.time()))
        _capture_metadata(db, account, mid, message, subject)
        # An interrupted scan must not lose the only new-mail alert.
        if alert_until is not None and result['priority'] == 'urgent':
            delivery.enqueue(db, account, mid, alert_until)
        return track_result(db, account, mid, result, message=message)


def save_failure(db, account, mid, sender, subject, attempts, error, message=None):
    now = time.time()
    retry_at = now + 900 * (2 ** (attempts - 1))
    with db:
        db.execute("""INSERT OR REPLACE INTO mail
          (account,message_id,sender,subject,status,attempts,retry_at,updated_at,error)
          VALUES (?,?,?,?,'failed',?,?,?,?)""",
          (account,mid,sender,subject,attempts,retry_at,now,error))
        _capture_metadata(db, account, mid, message, subject)
