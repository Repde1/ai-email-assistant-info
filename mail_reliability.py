#!/usr/bin/env python3
"""Local reliability helpers. No Gmail changes and no external data transfer."""
from __future__ import annotations
import argparse
import csv
from contextlib import closing
from datetime import datetime
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / 'mail_monitor.sqlite3'
HEALTH_PATH = ROOT / 'monitor_health.json'
WATCH_PATH = ROOT / 'watchdog_state.json'
BACKUP_DIR = ROOT / 'backups'
DAY = 86400
OVERLAP = 600
MAX_PAGES = 20
MAX_DISCOVERY_PAGES = 100
MAX_ATTEMPTS = 3
HEALTH_COOLDOWN = 1800

class CoverageError(RuntimeError):
    pass

class ServiceError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)

MESSAGES = {
    'gmail-auth': 'Gmail authorization needs attention. Run python gmail_client.py to reconnect.',
    'gmail-network': 'Gmail API or network is unavailable. The monitor will retry.',
    'ollama': 'Local Ollama or the selected model is unavailable. The monitor will retry.',
    'coverage': 'Gmail discovery is incomplete. The checkpoint was retained; review the log.',
    'database': 'Local database unavailable. Monitor needs attention.',
    'backup': 'Local database backup failed. Check disk space and permissions.',
    'unexpected': 'Monitor error. Check its terminal or service log.',
    'stalled': 'Monitor heartbeat is missing or stale. Check the monitor service.',
    'stopped': 'Monitor is not running.',
}


def private_dir(path):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)
    return path


def atomic_write(path, writer):
    """Write a private file beside the destination, then atomically replace it."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.'+path.name+'.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as out:
            writer(out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
    return path


def write_json(path, obj):
    return atomic_write(path, lambda out: json.dump(obj, out, ensure_ascii=False, indent=2, allow_nan=False))


def read_json(path):
    try:
        with Path(path).open(encoding='utf-8') as src:
            obj = json.load(src)
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def init_db(db):
    db.execute('''CREATE TABLE IF NOT EXISTS catchup_state (
        account TEXT PRIMARY KEY, covered_until INTEGER NOT NULL)''')
    db.execute('''CREATE TABLE IF NOT EXISTS catchup_queue (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        account TEXT NOT NULL, message_id TEXT NOT NULL, window_end INTEGER NOT NULL,
        UNIQUE(account,message_id))''')
    db.execute('CREATE INDEX IF NOT EXISTS catchup_order ON catchup_queue(account,window_end,seq)')
    db.commit()


def checkpoint(db, account, now, days=1):
    with db:
        db.execute('INSERT OR IGNORE INTO catchup_state VALUES (?,?)', (account, int(now)-days*DAY))
    return db.execute('SELECT covered_until FROM catchup_state WHERE account=?',(account,)).fetchone()[0]


def discover_window(api, db, account, lo, hi, *, budget, page_limit=MAX_PAGES, pulse=lambda:None):
    """Discover all inbox IDs in a bounded time window. Split crowded windows.

    Queue each completed page transactionally. Only the caller advances coverage
    after the entire range was listed. Partial listings are safe to replay.
    Epoch bounds overlap by one second to include boundary messages.
    """
    if hi <= lo:
        return
    token = None
    seen_tokens = set()
    for _ in range(page_limit):
        if budget[0] <= 0:
            raise CoverageError('Discovery request budget reached; no incomplete checkpoint advanced.')
        budget[0] -= 1
        pulse()
        kwargs = dict(userId='me', q=f'in:inbox after:{max(0,lo-1)} before:{hi+1}',
                      maxResults=100, includeSpamTrash=False)
        if token:
            kwargs['pageToken'] = token
        data = api.list(**kwargs).execute(num_retries=2)
        if not isinstance(data, dict) or not isinstance(data.get('messages', []), list):
            raise CoverageError('Invalid Gmail listing.')
        with db:
            for item in data.get('messages', []):
                mid = item.get('id') if isinstance(item,dict) else None
                if not isinstance(mid,str) or not mid or len(mid)>256:
                    raise CoverageError('Invalid Gmail message ID.')
                state = db.execute('SELECT status,attempts FROM mail WHERE account=? AND message_id=?',(account,mid)).fetchone()
                if state and (state[0]=='done' or state[1]>=MAX_ATTEMPTS):
                    continue
                db.execute('''INSERT INTO catchup_queue(account,message_id,window_end) VALUES (?,?,?)
                    ON CONFLICT(account,message_id) DO UPDATE SET window_end=MAX(window_end,excluded.window_end)''',
                    (account,mid,hi))
        token = data.get('nextPageToken')
        if not token:
            return
        if not isinstance(token,str) or token in seen_tokens:
            raise CoverageError('Gmail pagination repeated an invalid token.')
        seen_tokens.add(token)
    if hi-lo <= 60:
        raise CoverageError('Too many messages in a one-minute window; checkpoint retained.')
    middle = (lo+hi)//2
    # Recent half first. Cached/queued IDs make duplicate pages harmless.
    discover_window(api,db,account,middle,hi,budget=budget,page_limit=page_limit,pulse=pulse)
    discover_window(api,db,account,lo,middle,budget=budget,page_limit=page_limit,pulse=pulse)


def discover(api, db, account, now=None, days=1, pulse=lambda:None):
    """Recent sweep every scan plus one historical day per pass when behind."""
    now = int(time.time() if now is None else now)
    cursor = checkpoint(db,account,now,days)
    if cursor > now:
        raise CoverageError('Clock moved backwards; fix system time before continuing.')
    recent = now-DAY
    budget = [MAX_DISCOVERY_PAGES]
    discover_window(api,db,account,recent,now,budget=budget,pulse=pulse)
    if cursor < recent:
        target = min(cursor+DAY,recent)
        discover_window(api,db,account,max(0,cursor-OVERLAP),target,budget=budget,pulse=pulse)
        # If the historical window joins the recent sweep, coverage is contiguous.
        end = now if target >= recent else target
    else:
        end = now
    with db:
        db.execute('UPDATE catchup_state SET covered_until=? WHERE account=?',(end,account))
    return end


def prune_queue(db, account):
    with db:
        db.execute('''DELETE FROM catchup_queue WHERE account=? AND EXISTS
            (SELECT 1 FROM mail m WHERE m.account=catchup_queue.account AND m.message_id=catchup_queue.message_id
            AND (m.status='done' OR m.attempts>=?))''',(account,MAX_ATTEMPTS))


def pending(db,account,limit=5,now=None):
    now = time.time() if now is None else now
    prune_queue(db,account)
    sql = '''SELECT q.message_id,COALESCE(m.attempts,0) AS attempts FROM catchup_queue q
        LEFT JOIN mail m ON m.account=q.account AND m.message_id=q.message_id
        WHERE q.account=? AND (m.message_id IS NULL OR (m.status='failed' AND m.attempts<? AND m.retry_at<=?))'''
    rows=db.execute(sql+' ORDER BY q.window_end DESC,q.seq ASC LIMIT ?', (account,MAX_ATTEMPTS,now,limit)).fetchall()
    # Reserve one slot for historical work, while prioritizing fresh mail.
    if limit>1 and len(rows)==limit:
        oldest=db.execute(sql+' ORDER BY q.window_end ASC,q.seq DESC LIMIT 1',(account,MAX_ATTEMPTS,now)).fetchone()
        if oldest and oldest[0] not in {r[0] for r in rows}:
            rows[-1]=oldest
    return [(r[0],r[1]) for r in rows]


def backlog(db,account):
    prune_queue(db,account)
    return db.execute('SELECT COUNT(*) FROM catchup_queue WHERE account=?',(account,)).fetchone()[0]


def classify_error(exc, stage=''):
    if isinstance(exc,ServiceError): return exc.code
    if isinstance(exc,CoverageError): return 'coverage'
    if isinstance(exc,sqlite3.Error): return 'database'
    name=type(exc).__name__
    status=getattr(getattr(exc,'resp',None),'status',None)
    if name=='RefreshError' and getattr(exc,'retryable',False): return 'gmail-network'
    if status==401 or name in ('RefreshError','DefaultCredentialsError','InvalidGrantError'):
        return 'gmail-auth'
    if stage=='ollama' or (isinstance(exc,RuntimeError) and 'ollama' in str(exc).lower()):
        return 'ollama'
    if stage=='gmail' or status is not None or name in ('TransportError','HttpError','TimeoutError'):
        return 'gmail-network'
    return 'unexpected'


def desktop_notify(title, body):
    binary=shutil.which('notify-send')
    if not binary: return False
    try:
        subprocess.run([binary,'-a','AI Mail Assistant','-u','critical','--',title,body],
                       timeout=10,check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        return True
    except (OSError,subprocess.SubprocessError):
        return False


class Health:
    def __init__(self,path=HEALTH_PATH,*,interval=300,notifier=desktop_notify,enabled=True):
        self.path=Path(path); self.interval=interval; self.notifier=notifier; self.enabled=enabled
        self.state=read_json(self.path)
        self.state.update(pid=os.getpid(),started_at=time.time(),interval=interval,notifications=enabled)

    def update(self,status,**fields):
        self.state.update(status=status,heartbeat=time.time(),**fields)
        write_json(self.path,self.state)

    def pulse(self,stage='working'):
        self.update('working',stage=stage)

    def fault(self,code):
        now=time.time()
        alerts=self.state.get('fault_alerts',{})
        if not isinstance(alerts,dict): alerts={}
        self.update('degraded',error=code,stage='retrying')
        if self.enabled and (code not in alerts or now-alerts[code]>=HEALTH_COOLDOWN):
            if self.notifier('AI Mail Assistant needs attention',MESSAGES.get(code,MESSAGES['unexpected'])):
                alerts[code]=now
                self.update('degraded',last_fault_alert=now,last_fault_code=code,fault_alerts=alerts)

    def success(self,**fields):
        self.update('healthy',error=None,stage='idle',last_success=time.time(),last_fault_code=None,**fields)


def health_view(path=HEALTH_PATH,now=None):
    now=time.time() if now is None else now
    state=read_json(path)
    try:
        age=max(0,now-float(state['heartbeat']))
        threshold=max(1200,float(state.get('interval',300))+900)
        if not math.isfinite(age) or not math.isfinite(threshold): raise ValueError
    except (KeyError,TypeError,ValueError):
        return 'unknown','No monitor heartbeat yet.',state
    if state.get('status')=='stopped': return 'stopped',MESSAGES['stopped'],state
    if age>threshold: return 'stalled',MESSAGES['stalled'],state
    status=state.get('status','unknown')
    if status=='degraded': return status,MESSAGES.get(state.get('error'),MESSAGES['unexpected']),state
    if status=='healthy': return status,'Last scan completed; monitor is active.',state
    return status,'Monitor is starting or processing a scan.',state


def watchdog(*,path=HEALTH_PATH,state_path=WATCH_PATH,now=None,notifier=desktop_notify):
    now=time.time() if now is None else now
    status,detail,health=health_view(path,now)
    # Active monitors already send their own fault alerts. This catches silent
    # exits/stalls and retries if a prior notification could not be delivered.
    if status not in ('stalled','unknown','stopped','degraded'):
        write_json(state_path,{})
        return False
    if health.get('notifications') is False:
        return False
    code=health.get('error') if status=='degraded' else status
    if status=='degraded' and code in health.get('fault_alerts',{}) and now-health['fault_alerts'][code]<HEALTH_COOLDOWN:
        return False
    previous=read_json(state_path)
    if previous.get('code')==code and now-previous.get('at',0)<HEALTH_COOLDOWN:
        return False
    if notifier('AI Mail Assistant watchdog',detail):
        write_json(state_path,{'code':code,'at':now})
        return True
    return False


def readonly(path):
    db=sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=10)
    db.row_factory=sqlite3.Row
    return db


def backup_database(path=DB_PATH,folder=BACKUP_DIR,*,now=None,keep=7,automatic=False):
    """Consistent SQLite online backup; atomic publication and verified integrity."""
    now=time.time() if now is None else now
    folder=private_dir(folder)
    stamp=datetime.fromtimestamp(now).strftime('%Y-%m-%d' if automatic else '%Y-%m-%d_%H%M%S_%f')
    dest=folder/(('daily-' if automatic else 'manual-')+stamp+'.sqlite3')
    if automatic and dest.exists(): return dest
    fd,temp=tempfile.mkstemp(prefix='.backup-',suffix='.sqlite3',dir=folder); os.close(fd)
    try:
        with closing(readonly(path)) as src, closing(sqlite3.connect(temp,timeout=10)) as dst:
            src.backup(dst,pages=128,sleep=.05)
            if dst.execute('PRAGMA quick_check').fetchone()[0]!='ok':
                raise sqlite3.DatabaseError('Backup integrity check failed.')
        os.chmod(temp,0o600); os.replace(temp,dest)
        if automatic:
            for old in sorted(folder.glob('daily-????-??-??.sqlite3'),reverse=True)[keep:]:
                old.unlink()
        return dest
    finally:
        if os.path.exists(temp): os.unlink(temp)


def export_data(path=DB_PATH,folder=None,fmt='json',now=None):
    """JSON exports mail, tasks and preferences; CSV exports mail only."""
    now=time.time() if now is None else now
    folder=private_dir(folder or ROOT/'exports')
    dest=folder/('mail-'+datetime.fromtimestamp(now).strftime('%Y-%m-%d_%H%M%S_%f')+'.'+fmt)
    with closing(readonly(path)) as db:
        db.execute('BEGIN')
        if fmt=='json':
            tables=('mail','mail_receipts','deadline_tasks','adaptive_profile','adaptive_candidates','digest_deliveries','catchup_state','catchup_queue','priority_automatic','priority_overrides','priority_corrections','sender_preferences','sender_reply_samples','sender_sync_state','sender_decisions','conversation_threads','conversation_links','conversation_members','summary_preferences','source_languages','localized_summaries','subscription_checks','subscription_messages','action_completions','bill_details')
            existing={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            data={name:[dict(r) for r in db.execute('SELECT * FROM '+name)] for name in tables if name in existing}
            write_json(dest,{'exported_at':datetime.fromtimestamp(now).astimezone().isoformat(),'tables':data})
        elif fmt=='csv':
            cur=db.execute('SELECT * FROM mail ORDER BY updated_at DESC')
            names=[c[0] for c in cur.description]
            def safe(value):
                # Neutralize spreadsheet formula injection, preserve underlying DB.
                if isinstance(value,str) and value.lstrip().startswith(('=','+','-','@','\t','\r','\n')):
                    return "'"+value
                return value
            def write(out):
                writer=csv.writer(out); writer.writerow(names)
                writer.writerows([safe(v) for v in r] for r in cur)
            atomic_write(dest,write)
        else: raise ValueError('Unsupported export format.')
    return dest


def main():
    p=argparse.ArgumentParser(description=__doc__)
    g=p.add_mutually_exclusive_group(required=True)
    g.add_argument('--health',action='store_true'); g.add_argument('--watchdog',action='store_true')
    g.add_argument('--backup',action='store_true'); g.add_argument('--export',choices=('json','csv'))
    a=p.parse_args(); os.umask(0o077)
    if a.health:
        status,detail,state=health_view(); print(status.upper()+': '+detail)
        if state.get('last_success'): print('Last successful scan:',datetime.fromtimestamp(state['last_success']).astimezone().isoformat())
        if 'pending' in state: print('Queued emails:',state['pending'])
        if state.get('covered_until'): print('Discovery covered through:',datetime.fromtimestamp(state['covered_until']).astimezone().isoformat())
        return 0 if status in ('healthy','working') else 1
    if a.watchdog: watchdog(); return 0
    path=backup_database() if a.backup else export_data(fmt=a.export)
    print('Saved:',path); return 0

if __name__=='__main__':
    try: raise SystemExit(main())
    except (OSError,sqlite3.Error,ValueError) as exc:
        print('Reliability command failed:',type(exc).__name__); raise SystemExit(1)
