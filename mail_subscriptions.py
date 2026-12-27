#!/usr/bin/env python3
"""Read-only mailing-list header inventory. No network access to unsubscribe links."""
from __future__ import annotations
import json
import re
import time
from urllib.parse import urlsplit,unquote
import mail_preferences as prefs
import mail_sender_intelligence as senders

WINDOW=90*86400
DISPLAY_LIMIT=60
MAX_HEADER=8192


def init_db(db):
    db.execute('''CREATE TABLE IF NOT EXISTS subscription_checks (
      account TEXT NOT NULL,message_id TEXT NOT NULL,checked_at REAL NOT NULL,
      PRIMARY KEY(account,message_id))''')
    db.execute('''CREATE TABLE IF NOT EXISTS subscription_messages (
      account TEXT NOT NULL,message_id TEXT NOT NULL,list_key TEXT NOT NULL,list_name TEXT NOT NULL,
      sender TEXT NOT NULL,received_at REAL,checked_at REAL NOT NULL,unread INTEGER,
      options TEXT NOT NULL,one_click_claim INTEGER NOT NULL,
      PRIMARY KEY(account,message_id))''')
    db.execute('CREATE INDEX IF NOT EXISTS subscription_group ON subscription_messages(account,list_key,received_at)')


def values(message,name):
    if not isinstance(message,dict): return []
    p=message.get('payload',{}); headers=p.get('headers',[]) if isinstance(p,dict) else []
    if not isinstance(headers,list): return []
    return [row['value'] for row in headers[:512] if isinstance(row,dict) and isinstance(row.get('name'),str)
            and row['name'].casefold()==name.casefold() and isinstance(row.get('value'),str) and len(row['value'])<=MAX_HEADER]


def options(message):
    result=[]
    for value in values(message,'List-Unsubscribe'):
        # Only angle-bracketed URI fields, never arbitrary body URLs or HTML.
        for url in re.findall(r'<([^<>]{1,1800})>',value):
            if any(ord(c)<33 or ord(c)==127 for c in url) or '\\' in url: continue
            if any(ord(c)<32 or ord(c)==127 for c in unquote(url)): continue
            try:
                p=urlsplit(url)
                if p.scheme=='https' and p.hostname and not p.username and not p.password and not p.fragment:
                    if not re.fullmatch(r'[A-Za-z0-9.-]+',p.hostname) or '.' not in p.hostname: continue
                    if p.port not in (None,443): continue
                    kind='HTTPS'
                elif p.scheme=='mailto' and not p.netloc and re.fullmatch(r'[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+',unquote(p.path)):
                    kind='Email'
                else: continue
            except (ValueError,UnicodeError): continue
            entry={'kind':kind,'value':url}
            if entry not in result: result.append(entry)
            if len(result)>=4: return result
    return result


def capture(db,account,mid,message,now=None):
    if not isinstance(message,dict): return False
    now=time.time() if now is None else now
    list_ids=values(message,'List-Id'); list_id=''; label=''
    # Conflicting List-ID headers are not trusted as a grouping key.
    if len(list_ids)==1:
        m=re.fullmatch(r'\s*(.*?)\s*<([A-Za-z0-9_.-]{1,240})>\s*',list_ids[0])
        if m and '.' in m[2]: label=prefs.tidy(m[1],180); list_id=m[2].casefold()
    links=options(message)
    addr=senders.message_address(message)
    key='list:'+list_id+'|sender:'+addr if list_id else ('sender:'+addr if addr and values(message,'List-Unsubscribe') else '')
    labels=message.get('labelIds')
    unread=int('UNREAD' in labels) if isinstance(labels,list) else None
    try:
        stamp=int(message['internalDate'])/1000
        if not 0<stamp<=now+300: stamp=None
    except (KeyError,TypeError,ValueError,OverflowError): stamp=None
    # This table is evidence, not verified sender identity or engagement.
    db.execute('INSERT INTO subscription_checks VALUES(?,?,?) ON CONFLICT(account,message_id) DO UPDATE SET checked_at=excluded.checked_at',(account,mid,now))
    if not key:
        db.execute('DELETE FROM subscription_messages WHERE account=? AND message_id=?',(account,mid)); return False
    one=int(any(v.strip().casefold()=='list-unsubscribe=one-click' for v in values(message,'List-Unsubscribe-Post')))
    db.execute('''INSERT INTO subscription_messages VALUES(?,?,?,?,?,?,?,?,?,?)
      ON CONFLICT(account,message_id) DO UPDATE SET list_key=excluded.list_key,list_name=excluded.list_name,
      sender=excluded.sender,received_at=COALESCE(excluded.received_at,subscription_messages.received_at),
      checked_at=excluded.checked_at,unread=COALESCE(excluded.unread,subscription_messages.unread),
      options=excluded.options,one_click_claim=excluded.one_click_claim''',
      (account,mid,key,label or list_id or addr,addr,stamp,now,unread,json.dumps(links),one))
    return True


def backfill(api,db,account,limit=20,pulse=lambda:None):
    rows=db.execute('''SELECT m.message_id FROM mail m LEFT JOIN subscription_checks c ON c.account=m.account AND c.message_id=m.message_id
      WHERE m.account=? AND c.message_id IS NULL ORDER BY m.updated_at DESC,m.message_id LIMIT ?''',(account,limit)).fetchall()
    checked=found=failed=0
    for r in rows:
        pulse(); mid=r[0]
        try:
            msg=api.get(userId='me',id=mid,format='metadata',metadataHeaders=['From','List-Id','List-Unsubscribe','List-Unsubscribe-Post'],
                fields='id,internalDate,labelIds,payload/headers').execute(num_retries=1)
            if msg.get('id')!=mid: raise ValueError('message mismatch')
            with db: found+=int(capture(db,account,mid,msg))
            checked+=1
        except (ValueError,TypeError,KeyError,AttributeError): failed+=1
        except Exception as exc:
            if getattr(getattr(exc,'resp',None),'status',None) in (404,410):
                with db: db.execute('INSERT OR IGNORE INTO subscription_checks VALUES(?,?,?)',(account,mid,time.time()))
                failed+=1; continue
            raise
    return checked,found,failed


def inventory(db,now=None):
    if not prefs.table_exists(db,'subscription_messages'): return []
    now=time.time() if now is None else now
    # Count only 90-day receipt evidence; legacy unknown receipt times remain visible,
    # but never support an automatic suggestion. Explicit dislikes, not unread counts,
    # determine suggestions. No opening/click tracking is performed.
    rows=db.execute('''SELECT s.*,p.preference,c.skipped,c.topic AS interest_topic,m.subject AS mail_subject,m.priority FROM subscription_messages s
        JOIN mail m ON m.account=s.account AND m.message_id=s.message_id
        LEFT JOIN adaptive_candidates c ON c.account=s.account AND c.message_id=s.message_id AND c.matching_version=?
        LEFT JOIN adaptive_profile p ON p.topic_key=c.topic_key
        ORDER BY s.received_at IS NULL,s.received_at DESC,s.checked_at DESC,s.message_id''',(prefs.MATCHING_VERSION,)).fetchall()
    groups={}
    for r in rows:
        key=(r['account'],r['list_key'])
        if key not in groups:
            groups[key]=dict(r); groups[key].update(count=0,recent=0,disliked=0,liked=0,unread_count=0,known_read=0,important=0)
        g=groups[key];g['count']+=1
        if r['received_at'] is not None and now-WINDOW<=r['received_at']<=now:
            g['recent']+=1
            eligible=(prefs.topic_eligible(r['interest_topic']) and not prefs.operational_subject(r['mail_subject'])
                      and not prefs.security_blocked(db,r['account'],r['message_id']))
            if eligible and r['preference']=='like' and not r['skipped']: g['liked']+=1
            if eligible and r['preference']=='dislike' and not r['skipped']: g['disliked']+=1
            if r['priority'] in ('important','urgent'): g['important']+=1
            if r['unread'] is not None:
                g['known_read']+=1;g['unread_count']+=r['unread']
    for g in groups.values():
        g['sender_mode']=senders.mode(db,g['account'],g['sender']) if g['sender'] else 'auto'
        # A direct reply history or liked message should prevent a suggestion.
        candidate=bool(g['sender'] and g['recent']>=2 and g['disliked']>=2 and not g['liked'] and not g['important'] and g['sender_mode']!='vip')
        evidence=senders.evidence(db,g['account'],g['sender'],now=now) if candidate else {}
        g['reply_evidence']=evidence.get('replies',0)
        g['suggest']=candidate and not g['reply_evidence']
        try: g['options']=json.loads(g['options'])
        except (ValueError,TypeError): g['options']=[]
    return sorted(groups.values(),key=lambda g:(not g['suggest'],g['received_at'] is None,-(g['received_at'] or g['checked_at']),g['list_key']))
