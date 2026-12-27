"""Local sender modes, explicit correction evidence and bounded Sent metadata sampling.
No Gmail mutations, no additional OAuth scopes and no additional inference calls.
A From address is a matching hint, not proof of sender authentication.
"""
from __future__ import annotations
from email.utils import getaddresses
import re
import time
import mail_priority_feedback as feedback
import check_mail_v3 as base

MODES=('auto','vip','muted')
DAY=86400
REPLY_DAYS=90
CORRECTION_DAYS=180
MIN_THREADS=3
MIN_CORRECTIONS=2
SAMPLE_SIZE=100
FETCH_BUDGET=20
SYNC_INTERVAL=6*3600
RETRY_INTERVAL=900
# Additional conservative veto for muting, including service-loss warnings
# that do not exactly match the classifier's narrower positive rules.
MUTE_GUARD=re.compile(r"\b(?:disconnect(?:ed|ion)?|terminat(?:e|ed|ion)|suspension|suspended|disabled|cut off|"
    r"overdue|past due|due|immediately|today|tomorrow|within|before|mandatory|required|must|please|kindly|"
    r"failed|failure|blocked|locked|compromised|breach|warning|alert|deadline)\b|"
    r"isklju[cč]|obustav|hitno|obavez|najkasnije|rok|danas|sutra|molimo|"
    r"искључ|обустав|хитно|обавез|најкасније|рок|данас|сутра|молимо",re.I)


def exists(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sender_preferences'").fetchone())


def init_db(db):
    db.execute('''CREATE TABLE IF NOT EXISTS sender_preferences (
        account TEXT NOT NULL,address TEXT NOT NULL,mode TEXT NOT NULL CHECK(mode IN ('vip','muted')),
        updated_at REAL NOT NULL,PRIMARY KEY(account,address))''')
    db.execute('''CREATE TABLE IF NOT EXISTS sender_reply_samples (
        account TEXT NOT NULL,message_id TEXT NOT NULL,thread_id TEXT NOT NULL,
        address TEXT,received_at REAL NOT NULL,PRIMARY KEY(account,message_id))''')
    db.execute('CREATE INDEX IF NOT EXISTS sender_reply_lookup ON sender_reply_samples(account,address,received_at,thread_id)')
    db.execute('''CREATE TABLE IF NOT EXISTS sender_sync_state (
        account TEXT PRIMARY KEY,next_sync REAL NOT NULL,last_success REAL,status TEXT NOT NULL)''')
    db.execute('''CREATE TABLE IF NOT EXISTS sender_decisions (
        account TEXT NOT NULL,message_id TEXT NOT NULL,base_priority TEXT NOT NULL,
        final_priority TEXT NOT NULL,source TEXT NOT NULL,decided_at REAL NOT NULL,
        PRIMARY KEY(account,message_id))''')


def addresses(value):
    if not isinstance(value,str) or not value or len(value)>4000 or any(ord(c)<32 or ord(c)==127 for c in value): return []
    try: parsed=getaddresses([value])
    except (ValueError,TypeError): return []
    out=[]
    for _,a in parsed:
        a=a.casefold()
        # Conservative ASCII addr-spec validation; ambiguous or exotic addresses
        # are left to the normal classifier, never silently treated as muted.
        if not re.fullmatch(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\.[a-z0-9-]+",a) or len(a)>254:
            return []
        out.append(a)
    return out


def address(value):
    a=addresses(value)
    return a[0] if len(a)==1 else ''


def header_values(message,name):
    payload=message.get('payload',{})
    headers=payload.get('headers',[]) if isinstance(payload,dict) else []
    if not isinstance(headers,list) or len(headers)>1000: return []
    return [r.get('value') for r in headers if isinstance(r,dict) and isinstance(r.get('name'),str) and r['name'].casefold()==name.casefold()]


def message_address(message):
    vals=header_values(message,'From')
    return address(vals[0]) if len(vals)==1 else ''


def mode(db,account,addr):
    if not addr or not exists(db): return 'auto'
    r=db.execute('SELECT mode FROM sender_preferences WHERE account=? AND address=?',(account,addr)).fetchone()
    return r[0] if r else 'auto'


def set_mode(db,account,addr,choice,*,mid=None):
    """Only explicit UI actions may change sender modes. No retrospective relabeling."""
    if choice not in MODES or not isinstance(account,str) or not 0<len(account)<=512: return False
    init_db(db)
    with db:
        db.execute('BEGIN IMMEDIATE')
        if mid is not None:
            if not isinstance(mid,str) or not 0<len(mid)<=128: return False
            row=db.execute('SELECT sender FROM mail WHERE account=? AND message_id=?',(account,mid)).fetchone()
            addr=address(row[0]) if row else ''
        else:
            # Global list edits must target an existing explicit preference.
            if not isinstance(addr,str) or address(addr)!=addr or mode(db,account,addr)=='auto': return False
        if not addr: return False
        if choice=='auto':
            db.execute('DELETE FROM sender_preferences WHERE account=? AND address=?',(account,addr))
        else:
            db.execute('''INSERT INTO sender_preferences VALUES (?,?,?,?) ON CONFLICT(account,address)
                       DO UPDATE SET mode=excluded.mode,updated_at=excluded.updated_at''',(account,addr,choice,time.time()))
    return True


def evidence(db,account,addr,mid='',now=None):
    now=time.time() if now is None else now
    empty=dict(mode='auto',replies=0,positive=0,negative=0,learned=False)
    if not addr or not exists(db): return empty
    chosen=mode(db,account,addr)
    replies=db.execute('''SELECT COUNT(DISTINCT thread_id) FROM sender_reply_samples
        WHERE account=? AND address=? AND received_at BETWEEN ? AND ?''',(account,addr,now-REPLY_DAYS*DAY,now+300)).fetchone()[0]
    pos=neg=0
    # Latest active explicit corrections only. Automatically learned ratings,
    # repeated edits to one message, resets and this message do not count.
    if feedback.exists(db):
        for r in db.execute('''SELECT c.sender,c.automatic_priority,o.priority FROM priority_overrides o
            JOIN priority_corrections c ON c.id=(SELECT MAX(x.id) FROM priority_corrections x
               WHERE x.account=o.account AND x.message_id=o.message_id)
            WHERE o.account=? AND o.message_id<>? AND o.changed_at BETWEEN ? AND ?
            AND c.corrected_priority=o.priority ORDER BY c.id DESC LIMIT 500''',
            (account,mid,now-CORRECTION_DAYS*DAY,now+300)):
            if address(r[0])!=addr: continue
            if r[2]=='important' and r[1] in ('low','normal'): pos+=1
            elif r[2] in ('low','normal') and r[1] in ('important','urgent'): neg+=1
    learned=neg==0 and (pos>=MIN_CORRECTIONS or replies>=MIN_THREADS)
    return dict(mode=chosen,replies=replies,positive=pos,negative=neg,learned=learned)


def explicit_preferences(db):
    if not exists(db): return []
    return db.execute('SELECT * FROM sender_preferences ORDER BY updated_at DESC,account,address').fetchall()


def sync_states(db):
    if not exists(db): return []
    return db.execute('SELECT * FROM sender_sync_state ORDER BY account').fetchall()


def has_action(result):
    a=str(result.get('action','')).strip().casefold().strip(' .')
    return a not in ('','none','none apparent','none stated','not stated','n/a','no action','no action required','no action needed','no reply required')


def apply(db,account,mid,sender,result,message,warnings,*,reader,now=None):
    """Pure local adjustment after classifier rules. A manual email override is applied later.
    Never lower important/urgent, never create urgent, never change action/date.
    """
    original=dict(result); p=original['priority']; source='none'
    if p not in ('low','normal') or not message or not exists(db): return original,[],source
    addr=message_address(message)
    if not addr or addr!=address(sender) or addr==address(account): return original,[],source
    stats=evidence(db,account,addr,mid,now)
    if stats['mode']=='auto' and not stats['learned']: return original,[],source
    # Do not act on incomplete, malformed or preview-only content. A routine
    # fast-path note alone is not incomplete (full body was checked by rules).
    if any(not str(w).startswith(('Fast path:', 'Priority adjusted by matching explicit user feedback')) for w in warnings):
        return original,[],source
    try:
        body,notes=reader(message.get('payload',{}))
    except (ValueError,UnicodeError,TypeError): return original,[],source
    if not body.strip() or notes: return original,[],source
    labels=message.get('labelIds',[])
    bulk=bool(header_values(message,'List-Id') or header_values(message,'List-Unsubscribe') or
              (isinstance(labels,list) and any(x in ('CATEGORY_PROMOTIONS','CATEGORY_SOCIAL') for x in labels)))
    no_deadline=str(original.get('deadline','')).strip().casefold().strip(' .') in ('','not stated','none','n/a')
    if stats['mode']=='muted':
        text=str(sender)+'\n'+str(header_values(message,'Subject'))+'\n'+body
        if (p=='normal' and not has_action(original) and no_deadline and not base.RISK.search(text)
            and not MUTE_GUARD.search(text) and not base.personal_request(body) and not base.SERVICE_WARNING.search(body)):
            return dict(original,priority='low',reason='Routine mail from a sender you muted.'),['Sender preference lowered routine mail only.'], 'muted routine'
        return original,[],source
    if bulk: return original,[],source
    if stats['mode']=='vip':
        return dict(original,priority='important',reason='You marked this sender VIP; direct mail prioritized.'),['VIP preference; not an urgency alert.'],'VIP'
    if stats['learned'] and p=='normal':
        reason='Repeated explicit IMPORTANT corrections' if stats['positive']>=MIN_CORRECTIONS else 'Replies in multiple recent conversations'
        return dict(original,priority='important',reason=reason+' suggest this sender matters to you.'),['Learned sender importance; not an urgency alert.'],'learned sender'
    return original,[],source


def record_decision(db,account,mid,before,after,source):
    db.execute('''INSERT INTO sender_decisions VALUES (?,?,?,?,?,?) ON CONFLICT(account,message_id)
        DO UPDATE SET base_priority=excluded.base_priority,final_priority=excluded.final_priority,
        source=excluded.source,decided_at=excluded.decided_at''',(account,mid,before,after,source,time.time()))


def parse_sent(message,account,now):
    """Count only observed SENT messages with a reply header and one To address.
    No body, subject or Message-ID header values are retained.
    """
    try: stamp=int(message['internalDate'])/1000
    except (KeyError,TypeError,ValueError,OverflowError): return None,'',now
    thread=message.get('threadId','')
    if not isinstance(thread,str) or not 0<len(thread)<=128: return None,'',stamp
    labels=message.get('labelIds',[])
    to=header_values(message,'To')
    refs=header_values(message,'In-Reply-To')
    # References alone may occur in forwards. Use In-Reply-To and exclude
    # multi-recipient/CC/BCC messages and self-addressed mail.
    cc=header_values(message,'Cc')+header_values(message,'Bcc')
    valid=(isinstance(labels,list) and 'SENT' in labels and len(to)==1 and len(refs)==1 and
        isinstance(refs[0],str) and bool(re.fullmatch(r'\s*<[^<>\s]+>\s*',refs[0])) and not any(cc) and
        now-REPLY_DAYS*DAY<=stamp<=now+300)
    addr=address(to[0]) if valid else ''
    return (addr if addr and addr!=address(account) else None),thread,stamp


def sync_replies(api,db,account,*,now=None,pulse=lambda:None,budget=FETCH_BUDGET):
    """Bounded recent sample, not a complete reply history. Retry incomplete batches.
    At most one list request and 20 unseen metadata fetches per scan. No email
    bodies are fetched. Errors are optional-feature errors, not inbox failures.
    """
    now=time.time() if now is None else now
    row=db.execute('SELECT * FROM sender_sync_state WHERE account=?',(account,)).fetchone()
    if row and row['next_sync']>now: return 'not due',0
    last=row['last_success'] if row else None
    count=0
    try:
        pulse()
        data=api.list(userId='me',q=f'in:sent after:{int(now-REPLY_DAYS*DAY)}',maxResults=SAMPLE_SIZE,
            labelIds=['SENT'],includeSpamTrash=False,fields='messages(id),nextPageToken').execute(num_retries=0)
        ids=list(dict.fromkeys(x['id'] for x in data.get('messages',[])[:SAMPLE_SIZE]
            if isinstance(x,dict) and isinstance(x.get('id'),str) and 0<len(x['id'])<=128))
        unseen=[mid for mid in ids if not db.execute('SELECT 1 FROM sender_reply_samples WHERE account=? AND message_id=?',(account,mid)).fetchone()]
        for mid in unseen[:budget]:
            pulse()
            try:
                msg=api.get(userId='me',id=mid,format='metadata',metadataHeaders=['To','Cc','Bcc','In-Reply-To'],
                    fields='id,threadId,internalDate,labelIds,payload(headers)').execute(num_retries=0)
            except Exception as exc:
                if getattr(getattr(exc,'resp',None),'status',None) not in (404,410): raise
                msg={}
            addr,thread,stamp=parse_sent(msg,account,now)
            with db:
                db.execute('INSERT OR IGNORE INTO sender_reply_samples VALUES (?,?,?,?,?)',(account,mid,thread,addr,stamp))
            count+=1
        done=len(unseen)<=budget
        status='sampled (latest 100 maximum)' if done else 'sampling in progress'
        next_sync=now+SYNC_INTERVAL if done else now
        if done: last=now
    except Exception as exc:
        # Never include API exception text, which can contain credentials or URLs.
        # Database failures must still propagate to the monitor health path.
        import sqlite3
        if isinstance(exc,sqlite3.Error): raise
        status='reply sampling unavailable; will retry';next_sync=now+RETRY_INTERVAL
    with db:
        db.execute('DELETE FROM sender_reply_samples WHERE account=? AND received_at<?',(account,now-REPLY_DAYS*DAY))
        db.execute('''INSERT INTO sender_sync_state VALUES (?,?,?,?) ON CONFLICT(account)
            DO UPDATE SET next_sync=excluded.next_sync,last_success=excluded.last_success,status=excluded.status''',
            (account,next_sync,last,status))
    return status,count
