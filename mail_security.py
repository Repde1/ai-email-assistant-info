#!/usr/bin/env python3
"""Bounded local email link/authentication review. No DNS, requests or AI.
Never follow URLs, store paths/query strings, or independently claim authentication.
"""
from __future__ import annotations
import base64
import binascii
from email.message import Message
from email.utils import getaddresses
from html.parser import HTMLParser
import ipaddress
import json
import re
from mail_content import formatted_html
import time
import unicodedata
from urllib.parse import urlsplit, parse_qsl

VERSION = 2
MAX_HEADERS = 512
MAX_HEADER = 8192
MAX_BYTES = 512 * 1024
MAX_PARTS = 256
MAX_LINKS = 200
MAX_URL = 4096
MAX_DOMAINS = 30
MAX_FINDINGS = 40
METHODS = ('spf', 'dkim', 'dmarc')
RESULTS = {'pass','fail','softfail','neutral','none','temperror','permerror','policy','hardfail'}
URL = re.compile(r'(?i)\b(?:https?://|www\.)[^\s<>"\x00-\x1f]{1,4097}')
SHORTENERS = {'bit.ly','tinyurl.com','t.co','is.gd','ow.ly','buff.ly','cutt.ly','rb.gy','rebrand.ly','shorturl.at'}
REDIRECT_KEYS = {'url','u','redirect','redirect_uri','redirect_url','target','dest','destination','continue','next','link','return','returnurl'}
# Labels and messages are fixed, not copied from email content.
SIGNALS = {
    'display_mismatch':'Displayed URL and destination use different hostnames (could be legitimate tracking).',
    'lookalike':'Destination resembles a sender or displayed hostname without being that hostname.',
    'embedded_identity':'Destination embeds another hostname under an unrelated domain.',
    'userinfo':'URL contains a user-information prefix before its actual destination.',
    'ip_host':'URL uses an IP address or unusual numeric host.',
    'idn':'Internationalized/punycode hostname; verify the spelling in your browser.',
    'shortener':'Shortened link; final destination is unknown.',
    'redirect':'A URL parameter names a different destination; redirects were not followed.',
    'http':'Unencrypted HTTP destination.',
    'non_web':'Potentially risky non-web link scheme (not opened).',
    'malformed':'Malformed or unusual destination; not safely interpreted.',
    'relative':'Relative link with no verified base address; destination unknown.',
    'form':'HTML form present in email; avoid entering credentials in email forms.',
    'reply_mismatch':'Reply-To hostname differs from From; may be legitimate.',
    'auth_fail':'Gmail-style authentication header reports a failure (not independently verified).',
    'auth_ambiguous':'Multiple or malformed Gmail-style authentication results; status uncertain.',
    'secret_request':'Text appears to request that you provide a password, security code or sensitive financial details.',
    'spam_label':'Gmail applied the SPAM label (reason not known).',
}


def exists(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mail_security'").fetchone() is not None


def init_db(db):
    db.execute('''CREATE TABLE IF NOT EXISTS mail_security (
      account TEXT NOT NULL, message_id TEXT NOT NULL, version INTEGER NOT NULL,
      level TEXT NOT NULL, report TEXT NOT NULL, checked_at REAL NOT NULL,
      PRIMARY KEY(account,message_id))''')


def hdrs(part):
    """Keep duplicates. No truncated authentication results are trusted."""
    if not isinstance(part,dict): return {}, True
    rows=part.get('headers',[])
    if not isinstance(rows,list): return {},True
    partial=len(rows)>MAX_HEADERS; out={}
    for row in rows[:MAX_HEADERS]:
        if not isinstance(row,dict): partial=True;continue
        k,v=row.get('name'),row.get('value')
        if not isinstance(k,str) or not isinstance(v,str) or len(k)>128 or len(v)>MAX_HEADER:
            partial=True;continue
        # Unfold legitimate header folding; reject other newlines and controls.
        v=re.sub(r'\r?\n[ \t]+',' ',v)
        if any(ord(c)<32 and c!='\t' or ord(c)==127 for c in v):
            partial=True;continue
        out.setdefault(k.lower(),[]).append(v)
    return out,partial


def auth_segments(value):
    """Split at semicolons outside comments/quoted strings. Reject broken syntax."""
    parts=[]; buf=[]; depth=0; quoted=False; escaped=False
    for c in value:
        if escaped:
            if not depth: buf.append(c)
            escaped=False;continue
        if c=='\\' and (depth or quoted):
            escaped=True
            if not depth: buf.append(c)
            continue
        if depth:
            if c=='(': depth+=1
            elif c==')':
                depth-=1
                if not depth: buf.append(' ')
            if depth>16: raise ValueError('comment nesting')
            continue
        if c=='"': quoted=not quoted;buf.append(c);continue
        if not quoted and c=='(': depth=1;continue
        if not quoted and c==')': raise ValueError('unbalanced comment')
        if not quoted and c==';': parts.append(''.join(buf).strip());buf=[];continue
        buf.append(c)
    if depth or quoted or escaped: raise ValueError('unfinished header')
    parts.append(''.join(buf).strip())
    return parts


def authentication(headers, partial=False):
    unknown=dict.fromkeys(METHODS,'not reported')
    matches=[]; malformed=False
    for value in headers.get('authentication-results',[]):
        try: parts=auth_segments(value)
        except ValueError:
            if re.match(r'^\s*mx\.google\.com(?:\s|;|$)',value,re.I): malformed=True
            continue
        if re.fullmatch(r'mx\.google\.com(?:\s+\d+)?',parts[0],re.I): matches.append(parts[1:])
    if partial or malformed or len(matches)>1:
        return {'source':'ambiguous or incomplete','results':dict.fromkeys(METHODS,'uncertain')}
    if not matches:
        return {'source':'no matching Gmail-style report','results':unknown}
    statuses={k:set() for k in METHODS}
    for part in matches[0]:
        m=re.match(r'^([a-z0-9_-]+)(?:/\d+)?\s*=\s*([a-z0-9_-]+)(?=\s|$)',part,re.I)
        if m and m[1].lower() in statuses:
            statuses[m[1].lower()].add(m[2].lower() if m[2].lower() in RESULTS else 'unrecognized')
    return {'source':'mx.google.com (reported, not verified)','results':{k:next(iter(v)) if len(v)==1 else 'mixed' if v else 'not reported' for k,v in statuses.items()}}


def hostname(value):
    if not isinstance(value,str) or not value or len(value)>253 or any(c in value for c in '%\\/@?#'):
        return ''
    value=value.rstrip('.')
    if not value or any(ord(c)<33 or unicodedata.category(c) in ('Cf','Cc','Cs') for c in value): return ''
    try:
        return str(ipaddress.ip_address(value))
    except ValueError: pass
    try: a=value.encode('idna').decode('ascii').lower()
    except UnicodeError: return ''
    if len(a)>253 or not all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',p) for p in a.split('.')): return ''
    return a


def displayed_hostname(label):
    """Recognize a *bare* hostname only when the visible label looks like one.

    Keep explicit URLs on the existing path. A syntactically valid DNS label
    is not necessarily a public hostname: engagement counters (1.4k), dates,
    versions and decimal amounts also pass hostname(). Accept an IP literal
    or a dotted name with an alphabetic/IDNA-style final label. This is a
    local heuristic, not a public-suffix lookup or proof of ownership.
    """
    label = label.strip()
    if not label or len(label) > 253 or not re.fullmatch(r'[^\s/:@<>]+', label):
        return ''
    host = hostname(label)
    if not host or '.' not in host:
        return ''
    try:
        return str(ipaddress.IPv4Address(host))
    except ValueError:
        pass
    suffix = host.rsplit('.', 1)[1]
    if re.fullmatch(r'[a-z]{2,63}|xn--[a-z0-9-]{1,59}', suffix):
        return host
    return ''


def addresses(values):
    try: parsed=getaddresses(values[:12])
    except (ValueError,TypeError,IndexError,RecursionError): return []
    return sorted({host for _,addr in parsed if '@' in addr and (host:=hostname(addr.rsplit('@',1)[1]))})[:12]


def related(a,b):
    # Exact and dot-boundary subdomains only, not a guessed public suffix.
    return bool(a and b and (a==b or a.endswith('.'+b) or b.endswith('.'+a)))


def one_edit(a,b):
    if a==b or abs(len(a)-len(b))>1: return False
    if len(a)==len(b):
        mismatches=[i for i,(x,y) in enumerate(zip(a,b,strict=True)) if x!=y]
        return len(mismatches)==1 or (len(mismatches)==2 and mismatches[1]==mismatches[0]+1 and a[mismatches[0]]==b[mismatches[1]] and a[mismatches[1]]==b[mismatches[0]])
    if len(a)>len(b): a,b=b,a
    i=next((i for i,(x,y) in enumerate(zip(a,b,strict=False)) if x!=y),len(a))
    return a==b[:i]+b[i+1:]


def resembling(actual,claimed):
    if related(actual,claimed) or not claimed or not actual: return set()
    if claimed+'.' in actual or actual.startswith(claimed.replace('.','-')+'-'):
        return {'embedded_identity'}
    a,b=actual.split('.'),claimed.split('.')
    if len(a)==len(b) and len(a)>=2 and a[1:]==b[1:] and min(len(a[0]),len(b[0]))>=5 and one_edit(a[0],b[0]):
        return {'lookalike'}
    return set()


def url_details(value):
    """Return normalized domain only plus flags; never return secret URL data."""
    flags=set(); raw=value.strip()
    if len(raw)>MAX_URL or any(ord(c)<33 or ord(c)==127 for c in raw) or '\\' in raw:
        return '',{'malformed'},[]
    if not raw or raw.startswith('#'): return '',set(),[]
    if raw.lower().startswith('www.'): raw='https://'+raw
    if raw.startswith('//'): raw='https:'+raw
    try:
        p=urlsplit(raw)
        scheme=p.scheme.lower()
        if scheme in ('mailto','tel','cid','sms'): return '',set(),[]
        if not scheme: return '',{'relative'},[]
        if scheme not in ('http','https'): return '',{'non_web'},[]
        host=hostname(p.hostname)
        _=p.port
        if not host: return '',{'malformed'},[]
        if p.username is not None or p.password is not None: flags.add('userinfo')
        if scheme=='http': flags.add('http')
        if any(x.startswith('xn--') for x in host.split('.')) or any(ord(c)>127 for c in p.hostname): flags.add('idn')
        try: ipaddress.ip_address(host);flags.add('ip_host')
        except ValueError:
            if all(re.fullmatch(r'(?:\d+|0x[0-9a-f]+)',x,re.I) for x in host.split('.')): flags.add('ip_host')
        if host in SHORTENERS: flags.add('shortener')
        if '.' not in host and ':' not in host: flags.add('ip_host')
        targets=set()
        try:
            for key,val in parse_qsl(p.query,keep_blank_values=False,max_num_fields=100):
                if key.casefold() not in REDIRECT_KEYS or len(val)>MAX_URL: continue
                if val.startswith('//'): val='https:'+val
                u=urlsplit(val)
                if u.scheme.lower() in ('http','https') and (dest:=hostname(u.hostname)) and not related(host,dest): targets.add(dest)
        except (ValueError,UnicodeError): pass
        if targets: flags.add('redirect')
        return host,flags,sorted(targets)[:5]
    except (ValueError,UnicodeError,TypeError): return '',{'malformed'},[]


class Links(HTMLParser):
    def __init__(self,add,flag):
        super().__init__(convert_charrefs=True); self.add=add;self.flag=flag;self.anchor=None;self.suppressed=[];self.text=[];self.size=0
    def flush(self):
        if self.anchor is not None:
            href,text=self.anchor;self.add(href,''.join(text));self.anchor=None
    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        if tag in ('script','style','head','template'):
            self.suppressed.append(tag);return
        if self.suppressed: return
        if tag=='a':
            self.flush()
            if isinstance(a.get('href'),str): self.anchor=[a['href'],[]]
        elif tag=='area' and isinstance(a.get('href'),str): self.add(a['href'],a.get('alt') or '')
        elif tag=='form':
            self.flag('form')
            if isinstance(a.get('action'),str): self.add(a['action'],'')
        elif tag=='img' and self.anchor is not None and isinstance(a.get('alt'),str):
            self.anchor[1].append(a['alt'][:500])
    def handle_startendtag(self,tag,attrs):
        self.handle_starttag(tag,attrs);self.handle_endtag(tag)
    def handle_endtag(self,tag):
        if self.suppressed:
            if tag==self.suppressed[-1]: self.suppressed.pop()
            return
        if tag=='a': self.flush()
    def handle_data(self,data):
        if self.suppressed:return
        if self.size<MAX_BYTES: self.text.append(data);self.size+=len(data)
        if self.anchor is not None:
            if sum(map(len,self.anchor[1]))<2000: self.anchor[1].append(data[:2000])
        else:
            for m in URL.finditer(data): self.add(m.group().rstrip('.,);]}!'),'')
    def close(self): super().close();self.flush()


SECRET_REQUEST=re.compile(r'(?i)\b(?:send|reply\s+with|provide|give|share|forward|submit|enter|upload|pošaljite|unesite|dostavite|prosledite|пошаљите|унесите|доставите|проследите)\s+(?:(?:us|me|your|the|a|svoj[uae]?|vaš[uae]?|nam|свој[уае]?|ваш[уае]?|нам)\s+){0,4}(?:password|passcode|bank details|one[- ]time (?:code|password)|(?:verification|security|login|2fa) code|(?:credit )?card (?:number|details)|cvv|pin\b|lozink[uae]|sigurnosni kod|verifikacioni kod|број картице|лозинк[уае]|сигурносни код|верификациони код)\b')
NEGATED=re.compile(r'(?i)\b(?:never|do not|don.t|not|nikad|nemojte|ne|никада|немојте|не)\s+(?:\w+\s+){0,2}$')


def _inspect_message(message):
    if not isinstance(message,dict): message={}
    payload=message.get('payload',{})
    headers,header_partial=hdrs(payload)
    auth=authentication(headers,header_partial)
    sender=addresses(headers.get('from',[]))
    reply=addresses(headers.get('reply-to',[]))
    signals=set();domains=set();findings=[];seen_findings=set();seen_urls=set();notes=set()
    if header_partial: notes.add('Some headers were missing, malformed or exceeded scan limits.')
    if auth['source']=='ambiguous or incomplete': signals.add('auth_ambiguous')
    if any(v in ('fail','softfail','hardfail') for v in auth['results'].values()): signals.add('auth_fail')
    if sender and reply and not any(related(s,r) for s in sender for r in reply): signals.add('reply_mismatch')
    labels=message.get('labelIds',[])
    if isinstance(labels,list) and 'SPAM' in labels: signals.add('spam_label')
    state={'parts':0,'bytes':0,'links':0,'body':False,'seen':0}
    def flag(code): signals.add(code)
    def add(value,shown=''):
        if not isinstance(value,str): return
        # Bounded even for repeated URLs or excessive HTML anchors.
        state['seen']+=1
        if state['seen']>MAX_LINKS:
            notes.add('Link scan limit reached; some destinations were not inspected.');return
        value=value.strip()
        if not value or value.startswith('#'):return
        signature=(value[:MAX_URL+1],shown[:2000])
        if signature in seen_urls:return
        seen_urls.add(signature)
        host,flags,targets=url_details(value)
        if not host and not flags:return
        state['links']+=1
        visible=set()
        for match in URL.finditer(shown[:2000]):
            displayed,_,_=url_details(match.group().rstrip('.,);]}!'))
            if displayed: visible.add(displayed)
        # Also support a simple hostname used as the entire visible label.
        displayed=displayed_hostname(shown)
        if displayed:visible.add(displayed)
        if host:
            domains.add(host)
            if any(not related(host,v) for v in visible): flags.add('display_mismatch')
            for reference in set(sender)|visible:
                flags.update(resembling(host,reference))
        signals.update(flags)
        if flags:
            key=(host,tuple(sorted(flags)),tuple(sorted(visible)),tuple(targets))
            if key not in seen_findings:
                seen_findings.add(key)
                if len(findings)<MAX_FINDINGS:
                    findings.append({'host':host or '(unresolved)','flags':sorted(flags),'displayed':sorted(visible)[:5],'redirect_hosts':targets})
                else: notes.add('Only the first flagged destinations are listed.')
    def text_signals(text):
        for m in SECRET_REQUEST.finditer(text):
            if not NEGATED.search(text[max(0,m.start()-80):m.start()]):
                flag('secret_request');break
    def walk(part,depth=0):
        state['parts']+=1
        if depth>24 or state['parts']>MAX_PARTS:
            notes.add('MIME scan limit reached.');return
        if not isinstance(part,dict):notes.add('Malformed MIME part.');return
        meta,bad=hdrs(part)
        if bad: notes.add('Some MIME headers were not inspected.')
        disposition=meta.get('content-disposition',[''])[0].lower()
        if part.get('filename') or disposition.startswith('attachment'):
            notes.add('Attachments not inspected.');return
        mime=part.get('mimeType','')
        if not isinstance(mime,str): notes.add('Malformed MIME type.');return
        mime=mime.split(';',1)[0].strip().lower()
        children=part.get('parts',[])
        if not isinstance(children,list): notes.add('Malformed MIME part list.');return
        if children:
            # Check both HTML and plain-text alternatives: the clickable target can
            # be absent from the plain-text version used by the AI summarizer.
            for child in children[:MAX_PARTS]:
                if state['parts']>=MAX_PARTS: notes.add('MIME scan limit reached.');break
                walk(child,depth+1)
            if len(children)>MAX_PARTS:notes.add('MIME scan limit reached.')
            return
        if mime not in ('text/plain','text/html'):
            if mime: notes.add('Non-text content not inspected.')
            return
        body=part.get('body',{})
        if not isinstance(body,dict):notes.add('Malformed MIME body.');return
        data=body.get('data','')
        if not data:
            if body.get('attachmentId'):notes.add('Separately stored body not fetched.')
            return
        if not isinstance(data,str) or len(data)>MAX_BYTES*2 or state['bytes']>=MAX_BYTES:
            notes.add('Body size limit reached.');return
        try:
            encoded=re.sub(r'\s+','',data).encode('ascii')
            raw=base64.b64decode(encoded+b'='*(-len(encoded)%4),altchars=b'-_',validate=True)
        except (ValueError,binascii.Error,UnicodeError):notes.add('Invalid body encoding.');return
        if state['bytes']+len(raw)>MAX_BYTES:notes.add('Body size limit reached.');return
        state['bytes']+=len(raw)
        m=Message();m['content-type']=meta.get('content-type',[mime])[0]
        try: text=raw.decode(m.get_content_charset() or 'utf-8',errors='strict')
        except (UnicodeError,LookupError,TypeError,ValueError):
            text=raw.decode('utf-8',errors='replace');notes.add('Some characters could not be decoded reliably.')
        state['body']=True
        if mime=='text/html' or formatted_html(text):
            try:
                parser=Links(add,flag);parser.feed(text);parser.close();text_signals(' '.join(parser.text))
            except (ValueError,TypeError,AssertionError,UnicodeError):notes.add('HTML could not be completely parsed.')
        else:
            for match in URL.finditer(text): add(match.group().rstrip('.,);]}!'))
            text_signals(text)
    walk(payload)
    if not state['body']:notes.add('No readable full text body was available.')
    # Strong indicators are still review cues, not proof of phishing. Never
    # equate a routine external link or an authentication failure alone with fraud.
    severe={'userinfo','lookalike','embedded_identity','non_web','secret_request','spam_label'}
    combined=('display_mismatch' in signals and bool(signals & {'auth_fail','form','ip_host','secret_request'})) or ('form' in signals and 'auth_fail' in signals)
    level='review' if signals & severe or combined else 'caution' if signals else 'incomplete' if notes else 'not flagged'
    return {'version':VERSION,'level':level,'authentication':auth,'from_domains':sender,'reply_to_domains':reply,'signals':sorted(signals),
            'domains':sorted(domains)[:MAX_DOMAINS],'domain_count':len(domains),'link_count':state['links'],'findings':findings,'notes':sorted(notes)}


def inspect_message(message):
    try:
        return _inspect_message(message)
    except (ValueError,TypeError,UnicodeError,KeyError,AttributeError,IndexError,RecursionError):
        # Malformed untrusted content must not prevent the primary email scan.
        # Do not turn a parser failure into a clean security result.
        return {'version':VERSION,'level':'incomplete','authentication':{'source':'scan incomplete','results':dict.fromkeys(METHODS,'uncertain')},
                'from_domains':[],'reply_to_domains':[],'signals':[],'domains':[],'domain_count':0,
                'link_count':0,'findings':[],'notes':['Malformed content prevented a complete security scan.']}


def capture(db,account,mid,message):
    if not isinstance(message,dict):return None
    report=inspect_message(message)
    db.execute('''INSERT INTO mail_security VALUES(?,?,?,?,?,?)
        ON CONFLICT(account,message_id) DO UPDATE SET version=excluded.version,level=excluded.level,report=excluded.report,checked_at=excluded.checked_at''',
        (account,mid,VERSION,report['level'],json.dumps(report,ensure_ascii=True),time.time()))
    return report


def get(db,account,mid):
    if not exists(db):return None
    row=db.execute('SELECT report FROM mail_security WHERE account=? AND message_id=? AND version=?',(account,mid,VERSION)).fetchone()
    if row:
        try: value=json.loads(row[0])
        except (TypeError,ValueError):return None
        if isinstance(value,dict) and value.get('level') in ('review','caution','incomplete','not flagged'):return value
    return None


def recent(db,now,limit=8):
    """Receipt time only; never treat backfill as a new message."""
    if not exists(db) or not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mail_receipts'").fetchone():return {},[]
    source=''' FROM mail m JOIN mail_receipts r ON m.account=r.account AND m.message_id=r.message_id
        LEFT JOIN mail_security s ON m.account=s.account AND m.message_id=s.message_id AND s.version=?
        WHERE r.received_at BETWEEN ? AND ?'''
    params=(VERSION,now-86400,now)
    counts={row[0]:row[1] for row in db.execute("SELECT COALESCE(s.level,'not checked'),COUNT(*)"+source+' GROUP BY 1',params)}
    rows=[]
    for row in db.execute("SELECT m.account,m.message_id,m.subject,m.sender,r.received_at,s.level,s.report"+source+" AND s.level IN ('review','caution') ORDER BY CASE s.level WHEN 'review' THEN 0 ELSE 1 END,r.received_at DESC LIMIT ?",(*params,limit)):
        item=dict(row)
        try:item['report']=json.loads(item['report'])
        except (ValueError,TypeError):continue
        rows.append(item)
    return counts,rows


def backfill(api,db,account,limit=20):
    """Only previously cached messages; no classification, actions or alerts."""
    rows=db.execute('''SELECT m.message_id FROM mail m LEFT JOIN mail_security s ON s.account=m.account AND s.message_id=m.message_id AND s.version=?
        WHERE m.account=? AND s.message_id IS NULL ORDER BY m.updated_at DESC,m.message_id LIMIT ?''',(VERSION,account,limit)).fetchall()
    done=flagged=failed=0
    for row in rows:
        mid=row[0]
        try:
            message=api.get(userId='me',id=mid,format='full').execute(num_retries=1)
            if not isinstance(message,dict) or message.get('id')!=mid:raise ValueError('message mismatch')
        except (TypeError,ValueError,KeyError,AttributeError):failed+=1;continue
        except Exception as exc:
            if getattr(getattr(exc,'resp',None),'status',None) not in (404,410):raise
            failed+=1
            # A deleted message is explicitly incomplete, not permanently retried.
            message={'payload':{}}
        with db:
            report=capture(db,account,mid,message)
        done+=1;flagged+=int(report['level'] in ('review','caution'))
    return done,flagged,failed
