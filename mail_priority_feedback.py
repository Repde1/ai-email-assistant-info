#!/usr/bin/env python3
"""Local priority corrections, provenance, and bounded few-shot retrieval.
No Gmail writes, no model calls outside the existing classification request.
"""
from __future__ import annotations
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from email.utils import parseaddr
import re
import time
import unicodedata

LEVELS=('low','normal','important','urgent')
MAX_EXAMPLES=2
MAX_CANDIDATES=200
STOP=set(('the a an of for on to and or is are in with your you from this that re fw fwd new please '
          'za na od i u je se su po sa obavestenje obaveštenje notification notifications update updates '
          'email mail message messages weekly daily monthly newsletter newsletters bulletin bulletins '
          'news digest digests announcement announcements community club edition editions latest '
          'issue issues recap round roundup report reports information info '
          'nedeljni nedeljna nedeljno dnevni dnevna mesecni mesečni vesti novosti '
          'обавештење вести новости недељни дневни').split())
MIN_TOPIC_WORDS=2
SAME_SENDER_MIN=0.40
OTHER_SENDER_MIN=0.50
STRONG_MATCH_MIN=0.60


def init_db(db):
    db.execute('''CREATE TABLE IF NOT EXISTS priority_automatic (
        account TEXT NOT NULL,message_id TEXT NOT NULL,automatic_priority TEXT NOT NULL,
        automatic_reason TEXT,model_priority TEXT,source TEXT NOT NULL,analyzed_at REAL NOT NULL,
        PRIMARY KEY(account,message_id))''')
    db.execute('''CREATE TABLE IF NOT EXISTS priority_overrides (
        account TEXT NOT NULL,message_id TEXT NOT NULL,priority TEXT NOT NULL CHECK(priority IN ('low','normal','important','urgent')),
        changed_at REAL NOT NULL,PRIMARY KEY(account,message_id))''')
    db.execute('''CREATE TABLE IF NOT EXISTS priority_corrections (
        id INTEGER PRIMARY KEY AUTOINCREMENT,account TEXT NOT NULL,message_id TEXT NOT NULL,
        subject TEXT NOT NULL,sender TEXT NOT NULL,summary TEXT NOT NULL,
        model_priority TEXT,automatic_priority TEXT NOT NULL,previous_priority TEXT NOT NULL,
        corrected_priority TEXT,changed_at REAL NOT NULL)''')
    db.execute('CREATE INDEX IF NOT EXISTS priority_correction_message ON priority_corrections(account,message_id,id DESC)')


def exists(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='priority_overrides'").fetchone())


def safe(value, n):
    return ' '.join(''.join(c for c in str(value or '') if not unicodedata.category(c).startswith('C')).split())[:n]


def address(value):
    # Display names alone do not count as sender matches.
    try: a=parseaddr(safe(value,300))[1].casefold()
    except ValueError: return ''
    return a if re.fullmatch(r'[^\s@<>]+@[^\s@<>]+',a) else ''


def words(value):
    return {w for w in re.findall(r'[^\W\d_]+',unicodedata.normalize('NFKC',safe(value,600)).casefold()) if len(w)>=3 and w not in STOP}


def override(db,account,mid):
    if not exists(db): return None
    row=db.execute('SELECT priority FROM priority_overrides WHERE account=? AND message_id=?',(account,mid)).fetchone()
    return row[0] if row else None


def record_automatic(db,account,mid,result,trace=None):
    model=trace.model_priority if trace else None
    source=trace.source if trace else 'automatic; raw not recorded'
    db.execute('''INSERT INTO priority_automatic VALUES (?,?,?,?,?,?,?)
        ON CONFLICT(account,message_id) DO UPDATE SET automatic_priority=excluded.automatic_priority,
        automatic_reason=excluded.automatic_reason,model_priority=excluded.model_priority,
        source=excluded.source,analyzed_at=excluded.analyzed_at''',
        (account,mid,result['priority'],result['reason'],model,source,time.time()))


def effective(db,account,mid,result):
    priority=override(db,account,mid)
    if priority is None: return dict(result)
    return dict(result,priority=priority,reason='Manually set by you; automatic rating: '+result['priority'].upper()+'.')


def ensure_automatic(db,row):
    account,mid=row['account'],row['message_id']
    old=db.execute('SELECT * FROM priority_automatic WHERE account=? AND message_id=?',(account,mid)).fetchone()
    if old: return old
    # Existing cache entries do not contain raw model outputs. If a deadline
    # promoted a legacy rating, retain its original IMPORTANT as the baseline.
    task=db.execute('SELECT promoted,base_reason FROM deadline_tasks WHERE account=? AND message_id=?',(account,mid)).fetchone()
    p,reason=row['priority'],row['reason']
    if task and task['promoted'] and p=='urgent': p,reason='important',task['base_reason']
    db.execute('INSERT INTO priority_automatic VALUES (?,?,?,?,?,?,?)',
        (account,mid,p,reason,None,'legacy saved rating; raw unavailable',row['updated_at']))
    return db.execute('SELECT * FROM priority_automatic WHERE account=? AND message_id=?',(account,mid)).fetchone()


def correct(db,account,mid,choice,*,track_result):
    """Store one explicit user change atomically; never send a notification.
    choice='reset' removes the active training example but retains audit history.
    Caller passes the monitor's existing deadline registration function.
    """
    if choice not in (*LEVELS,'reset') or not isinstance(account,str) or not isinstance(mid,str) or not (0<len(account)<=512 and 0<len(mid)<=128):
        return False
    init_db(db)
    try:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute("SELECT * FROM mail WHERE account=? AND message_id=? AND status='done'",(account,mid)).fetchone()
        if not row or row['priority'] not in LEVELS:
            db.rollback(); return False
        previous=override(db,account,mid)
        if (choice=='reset' and previous is None) or (choice==row['priority'] and previous in (None,choice)):
            db.commit(); return True
        auto=ensure_automatic(db,row)
        if choice=='reset':
            db.execute('DELETE FROM priority_overrides WHERE account=? AND message_id=?',(account,mid))
            p,reason=auto['automatic_priority'],auto['automatic_reason']
        else:
            p,reason=choice,'Manually set by you; automatic rating: '+auto['automatic_priority'].upper()+'.'
            db.execute('''INSERT INTO priority_overrides VALUES (?,?,?,?) ON CONFLICT(account,message_id)
                DO UPDATE SET priority=excluded.priority,changed_at=excluded.changed_at''',(account,mid,choice,time.time()))
        db.execute('''INSERT INTO priority_corrections(account,message_id,subject,sender,summary,model_priority,
            automatic_priority,previous_priority,corrected_priority,changed_at) VALUES (?,?,?,?,?,?,?,?,?,?)''',
            (account,mid,safe(row['subject'],500),safe(row['sender'],300),safe(row['summary'],400),auto['model_priority'],
             auto['automatic_priority'],row['priority'],None if choice=='reset' else choice,time.time()))
        db.execute('UPDATE mail SET priority=?,reason=? WHERE account=? AND message_id=?',(p,reason,account,mid))
        # Preserve the existing verified deadline and completion/alert history.
        # Lower manual priority disables reminders; resetting/raising re-enables
        # a parseable, actionable task, but never sends an alert from this form.
        old=db.execute('SELECT * FROM deadline_tasks WHERE account=? AND message_id=?',(account,mid)).fetchone()
        task_id=track_result(db,account,mid,dict(row,priority=p,reason=reason),legacy=True)
        if task_id is not None and old and old['due_at']==db.execute('SELECT due_at FROM deadline_tasks WHERE id=?',(task_id,)).fetchone()[0]:
            db.execute('UPDATE deadline_tasks SET source=? WHERE id=?',(old['source'],task_id))
        db.commit(); return True
    except BaseException:
        db.rollback(); raise


def matching_corrections(db,account,mid,sender,subject):
    """Require meaningful subject overlap even when From addresses match.
    No sender-only inference; account isolation and explicit corrections only.
    From is a matching hint, not authenticated sender identity.
    """
    if not exists(db): return []
    addr,terms=address(sender),words(subject)
    if len(terms)<MIN_TOPIC_WORDS: return []
    rows=db.execute('''SELECT c.*,o.priority AS chosen FROM priority_overrides o
        JOIN priority_corrections c ON c.id=(SELECT MAX(x.id) FROM priority_corrections x
           WHERE x.account=o.account AND x.message_id=o.message_id)
        WHERE o.account=? AND o.message_id<>? AND c.corrected_priority=o.priority
        AND c.automatic_priority<>o.priority ORDER BY c.id DESC LIMIT ?''',(account,mid,MAX_CANDIDATES)).fetchall()
    matches=[]
    for r in rows:
        other=words(r['subject']); overlap=terms & other
        same=bool(addr and addr==address(r['sender']))
        if len(overlap)<MIN_TOPIC_WORDS: continue
        similarity=len(overlap)/max(1,len(terms|other))
        if similarity < (SAME_SENDER_MIN if same else OTHER_SENDER_MIN): continue
        score=similarity+(0.25 if same else 0)
        matches.append((score,r['id'],r,same,similarity))
    matches.sort(key=lambda x:(x[0],x[1]),reverse=True)
    return matches


def examples_from(matches):
    return [{'subject':safe(r['subject'],100),'summary':safe(r['summary'],90),'user_priority':r['chosen']}
            for _,_,r,_,_ in matches[:MAX_EXAMPLES]]


def examples_for(db,account,mid,sender,subject):
    return examples_from(matching_corrections(db,account,mid,sender,subject))


@dataclass
class Trace:
    examples:list=field(default_factory=list)
    ratings:list=field(default_factory=list)
    fast:bool=False
    learned_important:bool=False
    applied_learning:bool=False
    preferred_routine:str|None=None
    selected_rating:str|None=None
    basis:str=''
    @property
    def model_priority(self):
        return self.selected_rating or (max(self.ratings,key=LEVELS.index) if self.ratings else None)
    @property
    def source(self):
        if self.fast:
            return 'routine rule (no model)'
        source = 'AI + local rules' if self.ratings else 'automatic; raw not recorded'
        if self.basis:
            source += ' + ' + self.basis
        if self.applied_learning:
            level = 'IMPORTANT' if self.learned_important else self.preferred_routine.upper()
            source += ' + learned ' + level + ' preference'
        return source

_CONTEXT=ContextVar('mail_priority_feedback',default=None)

@contextmanager
def classification(db,account,mid,sender,subject):
    matches=matching_corrections(db,account,mid,sender,subject)
    # Only a strong, same-address match and consistent explicit IMPORTANT
    # feedback can trigger the local preference boost. Conflicts veto it.
    # We do not automatically transfer URGENT or downgrade risk classifications.
    strong=any(same and similarity>=STRONG_MATCH_MIN for _,_,r,same,similarity in matches)
    consistent=bool(matches) and all(r['chosen']=='important' for _,_,r,_,_ in matches)
    trace=Trace(examples_from(matches),learned_important=strong and consistent)
    # A correction between low and normal transfers only to a matching
    # recurring subject at the same address, never to a new obligation.
    choices = {r['chosen'] for _,_,r,_,_ in matches}
    if len(choices) == 1 and choices <= {'low','normal'} and any(
            same and similarity >= .8 for _,_,r,same,similarity in matches):
        trace.preferred_routine = next(iter(choices))
    token=_CONTEXT.set(trace)
    try: yield trace
    finally: _CONTEXT.reset(token)


def has_examples():
    trace=_CONTEXT.get()
    return bool(trace and trace.examples)


def mark_fast():
    trace=_CONTEXT.get()
    if trace: trace.fast=True


def record_basis(selected, basis):
    trace = _CONTEXT.get()
    if trace:
        trace.selected_rating = selected
        trace.basis = basis


def apply_learned_priority(result, *, complete=True, routine=False):
    """Match preferences after evidence checks. Never create a task or urgency."""
    trace = _CONTEXT.get()
    if not complete or not trace or result['priority'] not in ('low','normal'):
        return result,[]
    choice = 'important' if trace.learned_important else trace.preferred_routine if routine else None
    if not choice or result['priority'] == choice:
        return result,[]
    trace.applied_learning=True
    return dict(result,priority=choice,
                reason=f'Similar sender and subject match your saved {choice.upper()} feedback.'), [
        'Priority adjusted by matching explicit user feedback.']


def classify_envelope(base,envelope,model,debug=False):
    """Use one model, retry and validation path, with or without corrections."""
    trace = _CONTEXT.get()
    if trace and trace.examples:
        envelope = dict(envelope, local_feedback=trace.examples)
    result, retry = base.classify_envelope(envelope,model,debug)
    if trace and result['priority'] in LEVELS:
        trace.ratings.append(result['priority'])
    return result,retry


def audit(db,limit=15):
    if not exists(db): return 0,0,[]
    total=db.execute('SELECT COUNT(*) FROM priority_corrections WHERE corrected_priority IS NOT NULL').fetchone()[0]
    active=db.execute('SELECT COUNT(*) FROM priority_overrides').fetchone()[0]
    rows=db.execute('SELECT * FROM priority_corrections ORDER BY id DESC LIMIT ?',(limit,)).fetchall()
    return total,active,rows
