#!/usr/bin/env python3
"""Local action state and conservative, source-text bill extraction.
No remote writes, AI requests, attachment reads or payment actions.
"""
from __future__ import annotations
from datetime import date, datetime
import re
import time
import mail_classifier_v4 as ai
from mail_amounts import amount_value, normalized, current_balance, explicit_balance
from mail_evidence import detect

DAY = 86400
NO_ACTION = re.compile(r'^(?:none\b|n/?a\b|not (?:stated|applicable)\b|no (?:action|reply|response|payment|follow.up)\b|optional\b|nothing\b|nije potreb|bez akcije|nema (?:akcije|obaveze)|ne treba)', re.I)
BILL_WORD = re.compile(r'\b(?:invoices?|bills?|billing statement|e[ -]?racun|racun za|racun br|uplatnica|faktura)\b', re.I)
AMOUNT_LABEL = re.compile(r'^(?:amount due|total (?:amount )?due|balance due|amount to pay|total payable|invoice total|total amount|amount payable|iznos za uplatu|iznos za placanje|iznos racuna|ukupan iznos|ukupno za uplatu|ukupno za placanje|za uplatu|za placanje|iznos|suma za uplatu)$')
DUE_LABEL = re.compile(r'^(?:payment due(?: date)?|due date|pay(?:ment)? by|due by|due on|pay before|payment deadline|rok (?:za )?uplat[eu]|rok placanja|platiti do|uplatiti do|datum dospeca|valuta placanja|datum valute)$')
PAYEE_LABEL = re.compile(r'^(?:payee|payment recipient|beneficiary|recipient|primalac(?: uplate)?|naziv primaoca|korisnik uplate|u korist|placanje u korist)$')
PAID_NOTICE = re.compile(r'\b(?:paid in full|payment received|invoice (?:is |has been )?paid|no payment (?:is )?required|racun je placen|uplata je evidentirana|uplata je primljena|racun je u potpunosti placen)\b')
OWING = re.compile(r'\b(?:unpaid|overdue|outstanding balance|unsettled|neplacen[ai]?|dugovanje|neizmiren[ai]?)\b')


def exists(db, name):
    return db.execute('SELECT 1 FROM sqlite_master WHERE type=\'table\' AND name=?',(name,)).fetchone() is not None


def init_db(db):
    db.execute('''CREATE TABLE IF NOT EXISTS action_completions (
        account TEXT NOT NULL, message_id TEXT NOT NULL, completed_at REAL NOT NULL,
        PRIMARY KEY(account,message_id))''')
    db.execute('''CREATE TABLE IF NOT EXISTS bill_details (
        account TEXT NOT NULL, message_id TEXT NOT NULL,
        amount TEXT, currency TEXT, payee TEXT, due_date TEXT,
        status TEXT NOT NULL, note TEXT NOT NULL, checked_at REAL NOT NULL,
        PRIMARY KEY(account,message_id))''')


def actionable(row):
    action=str(row['action'] or '').strip()
    return (row['status']=='done' and row['priority'] in ('urgent','important','normal')
            and bool(action) and not NO_ACTION.search(normalized(action))
            and not ai.NON_REQUIRED.search(action))


def completion(db,account,mid):
    if exists(db,'action_completions'):
        row=db.execute('SELECT completed_at FROM action_completions WHERE account=? AND message_id=?',(account,mid)).fetchone()
        if row: return row[0]
    # Legacy completed deadlines predate the unified action table.
    if exists(db,'deadline_tasks'):
        row=db.execute('SELECT completed_at FROM deadline_tasks WHERE account=? AND message_id=?',(account,mid)).fetchone()
        if row: return row[0]
    return None


def record_completion(db,account,mid,when=None):
    # Caller owns the transaction. Do not reset the original completion date.
    init_db(db)
    db.execute('INSERT OR IGNORE INTO action_completions VALUES(?,?,?)',(account,mid,time.time() if when is None else when))


def bill_subject(subject):
    return bool(BILL_WORD.search(normalized(subject)))


def date_value(raw):
    raw=raw.strip().rstrip('.')
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}|\d{1,2}\.\s*\d{1,2}\.\s*\d{4}',raw): return None
    try:
        return (date.fromisoformat(raw) if '-' in raw else date(*reversed([int(x.strip()) for x in raw.split('.')]))).isoformat()
    except ValueError: return None


def labeled_fields(body):
    # Keep original value text. Only labels are normalized for Serbian scripts.
    lines=[line.strip() for line in body.splitlines() if line.strip()]
    patterns=(('amount',AMOUNT_LABEL),('due',DUE_LABEL),('payee',PAYEE_LABEL))
    def kind(label):
        key=normalized(label.rstrip(' :'))
        return next((g for g,p in patterns if p.fullmatch(key)),None)
    def split(line):
        if ':' in line:
            label,value=line.split(':',1)
            group=kind(label)
            if group: return group,value.strip()
        group=kind(line)
        if group: return group,''
        # Some text-only HTML tables produce spaces instead of colons.
        # Match only complete known labels, choosing the longest prefix.
        for gap in reversed(list(re.finditer(r'\s+',line))[:9]):
            group=kind(line[:gap.start()])
            if group: return group,line[gap.end():].strip()
        return None,''
    for i,line in enumerate(lines):
        if len(line)>1000: continue
        group,value=split(line)
        if group:
            if not value and i+1<len(lines) and not split(lines[i+1])[0]:
                value=lines[i+1]
            if value: yield group,value


def extract_bill(subject,body):
    # Only classify a bill candidate from its subject or explicit bill context.
    # The original email is untrusted: all fields are claims, not verification.
    body=ai.active_text(body or '')
    source=normalized(body)
    fields=list(labeled_fields(body))
    current = current_balance(body)
    balance = current or explicit_balance(body)
    if not bill_subject(subject) and not (BILL_WORD.search(source[:2000]) and
                                          (balance or any(k=='amount' for k,v in fields))):
        return None
    groups={'amount':set(),'due':set(),'payee':set()}; invalid=set()
    for key,val in fields:
        if key=='amount': parsed=amount_value(val)
        elif key=='due': parsed=date_value(val)
        else:
            parsed=val if 1<=len(val)<=180 and not re.search(r'https?://|www\.|[<>\x00-\x1f]',val,re.I) else None
        if parsed is None: invalid.add(key)
        else: groups[key].add(parsed)
    if current and 'amount' not in invalid:
        # A separate invoice total or prior charge is not the balance due.
        groups['amount'] = {current[1]}
    elif balance and not groups['amount'] and 'amount' not in invalid:
        groups['amount'].add(balance[1])
    def unique(key):
        return next(iter(groups[key])) if len(groups[key])==1 and key not in invalid else None
    amount=unique('amount'); due=unique('due'); payee=unique('payee')
    notes=[]
    for key,label in [('amount','amount/currency'),('due','due date'),('payee','payment recipient')]:
        if len(groups[key])>1: notes.append('Conflicting '+label+' fields')
        elif key in invalid: notes.append('Unclear '+label)
        elif not groups[key]: notes.append('No explicit '+label)
    paid=bool(PAID_NOTICE.search(source))
    conflict=False
    if paid:
        # A conditional receipt or an earlier installment must not mark a
        # new obligation as already paid in the bill view.
        facts = detect(subject, body, None, datetime.now().astimezone())
        paid = facts.paid
        conflict = paid and bool(OWING.search(source) or any(d.kind == 'payment' for d in facts.demands))
    status='paid_notice' if paid and not conflict else 'needs_review' if notes or conflict else 'details'
    if conflict: notes.append('Conflicting paid/unpaid wording')
    if paid and not conflict: notes.append('Email claims payment received; not independently verified')
    if not body.strip(): notes.append('No readable body; attachment may contain bill')
    return dict(amount=amount[0] if amount else None,currency=amount[1] if amount else None,payee=payee,due_date=due,status=status,note='; '.join(notes) or 'Explicit labeled fields found')


def capture(db,account,mid,message,subject=''):
    if not isinstance(message,dict): return False
    try:
        payload=message.get('payload',{})
        subject=ai.headers(payload).get('subject',subject)
        body,notes=ai.extract_body_with_notes(payload)
    except (ValueError,TypeError,KeyError,AttributeError,UnicodeError):
        return False # Do not replace an existing extraction after a parse failure.
    extracted=extract_bill(subject,body)
    if extracted is None: return False
    if notes: extracted['note']+='; MIME extraction limitations; verify original'
    db.execute('''INSERT INTO bill_details(account,message_id,amount,currency,payee,due_date,status,note,checked_at)
        VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(account,message_id) DO UPDATE SET
        amount=excluded.amount,currency=excluded.currency,payee=excluded.payee,due_date=excluded.due_date,
        status=excluded.status,note=excluded.note,checked_at=excluded.checked_at''',
        (account,mid,*(extracted[k] for k in ('amount','currency','payee','due_date','status','note')),time.time()))
    return True


def bill(db,account,mid):
    if not exists(db,'bill_details'): return None
    row=db.execute('SELECT * FROM bill_details WHERE account=? AND message_id=?',(account,mid)).fetchone()
    return dict(row) if row else None


def backfill(api,db,account,limit=20):
    # Only fetch original bodies of bill-like saved subjects. Existing details
    # aren't overwritten by absent sources; never touch primary classification.
    rows=db.execute('''SELECT m.message_id,m.subject FROM mail m LEFT JOIN bill_details b
      ON b.account=m.account AND b.message_id=m.message_id
      WHERE m.account=? AND b.message_id IS NULL ORDER BY m.updated_at DESC''',(account,)).fetchall()
    chosen=[r for r in rows if bill_subject(r['subject'])][:limit]
    done=failed=0
    for row in chosen:
        try:
            message=api.get(userId='me',id=row['message_id'],format='full').execute(num_retries=2)
        except Exception as exc:
            if getattr(getattr(exc,'resp',None),'status',None) not in (404,410): raise
            failed+=1; continue
        with db:
            if capture(db,account,row['message_id'],message,row['subject']): done+=1
            else: failed+=1
    return done,failed


def undated_actions(db):
    if not exists(db,'action_completions'): return []
    rows=db.execute('''SELECT m.*,r.received_at,COALESCE(a.completed_at,d.completed_at) AS completed_at,
        d.id AS deadline_id,d.active AS deadline_active FROM mail m
        LEFT JOIN mail_receipts r ON r.account=m.account AND r.message_id=m.message_id
        LEFT JOIN deadline_tasks d ON d.account=m.account AND d.message_id=m.message_id
        LEFT JOIN action_completions a ON a.account=m.account AND a.message_id=m.message_id
        WHERE m.status='done' AND (d.id IS NULL OR d.active=0)
        ORDER BY CASE m.priority WHEN 'urgent' THEN 0 WHEN 'important' THEN 1 ELSE 2 END,
        r.received_at DESC,m.updated_at DESC''').fetchall()
    return [dict(r) for r in rows if actionable(r) or r['completed_at'] is not None]
