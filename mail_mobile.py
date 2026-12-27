#!/usr/bin/env python3
"""Private local ntfy bridge. Queue generic notices; publish only to loopback."""
from __future__ import annotations
import argparse
import base64
from contextlib import closing
import fcntl
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
from urllib.parse import urlsplit
from mail_tailscale_access import dashboard_authority

ROOT = Path(__file__).resolve().parent
STATE = Path(os.environ.get('XDG_STATE_HOME', Path.home()/'.local/state'))/'ai-mail-assistant'/'mobile'
PORT = 2586
TOPIC = 'ai-mail-alerts'
PUBLISHER = 'mail-publisher'
READER = 'mail-phone'
SERVER = 'ai-mail-ntfy.service'
WORKER = 'ai-mail-mobile.service'
TIMER = 'ai-mail-mobile.timer'
TTL = 86400
MAX_PENDING = 500
# Do not forward caller-supplied text. These are the only supported events.
EVENTS = {
    'Urgent email detected': ('urgent', 'Urgent email detected', 'An email needs urgent review. Open your dashboard.', 5),
    'Urgent email deadline': ('deadline', 'Urgent email deadline', 'A saved email has an approaching deadline. Open your dashboard.', 5),
    'Email reminder': ('reminder', 'Email reminder', 'A snoozed email is ready to review. Open your dashboard.', 3),
    'Daily email digest': ('digest', 'Daily email digest', 'Your daily briefing is ready. Open your dashboard.', 3),
    'Email needs manual review': ('manual', 'Email needs manual review', 'An email could not be classified. Open your dashboard.', 3),
}
DEFAULT_EVENTS = ('urgent', 'deadline', 'reminder', 'digest')


def dashboard_url(value):
    if not isinstance(value, str) or not re.fullmatch(r'https://[a-z0-9][a-z0-9.-]*\.ts\.net/?', value):
        raise ValueError('Use your exact https://...ts.net dashboard URL, without a port or path.')
    p = urlsplit(value)
    if len(p.hostname.split('.'))!=4 or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label) for label in p.hostname.split('.')):
        raise ValueError('Invalid Tailscale hostname.')
    return 'https://'+p.hostname


def private_dir():
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    if STATE.is_symlink() or STATE.stat().st_uid != os.getuid():
        raise ValueError('Invalid private state directory.')
    STATE.chmod(0o700)
    return STATE


def atomic_write(path, text):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def load():
    path = STATE/'config.json'
    if not path.exists():
        return None
    if path.is_symlink() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
        raise ValueError('Mobile config must be owner-only (0600).')
    with path.open(encoding='utf-8') as f:
        cfg = json.load(f)
    if not isinstance(cfg, dict) or type(cfg.get('enabled')) is not bool:
        raise ValueError('Invalid mobile config.')
    dashboard_url(cfg.get('dashboard'))
    for key in ('publisher_password','reader_password'):
        if not isinstance(cfg.get(key),str) or not re.fullmatch(r'[A-Za-z0-9_-]{20,100}',cfg[key]):
            raise ValueError('Invalid private credential.')
    allowed = {v[0] for v in EVENTS.values()}
    if not isinstance(cfg.get('events'),list) or any(not isinstance(x,str) or x not in allowed for x in cfg['events']):
        raise ValueError('Invalid event preferences.')
    return cfg


def save(cfg):
    private_dir()
    atomic_write(STATE/'config.json',json.dumps(cfg,indent=2)+'\n')


def outbox():
    private_dir()
    db=sqlite3.connect(STATE/'outbox.sqlite3',timeout=3)
    db.row_factory=sqlite3.Row
    try:
        db.execute('''CREATE TABLE IF NOT EXISTS queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL,
            created REAL NOT NULL, next_try REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0)''')
        db.commit()
        return db
    except BaseException:
        db.close(); raise


def set_preferences(enabled, events):
    """Update only local alert preferences, never credentials or service settings.
    Serialize with the sender and queue writes; reject edits while a delivery
    batch is in progress rather than blocking the dashboard during network I/O.
    """
    if type(enabled) is not bool or not isinstance(events,(list,tuple)) or any(not isinstance(e,str) or e not in {v[0] for v in EVENTS.values()} for e in events):
        raise ValueError('Invalid mobile preferences.')
    if load() is None: raise ValueError('Run --setup first.')
    private_dir()
    with (STATE/'worker.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with closing(outbox()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            cfg=load()
            if cfg is None: raise ValueError('Run --setup first.')
            cfg['enabled']=enabled; cfg['events']=list(dict.fromkeys(events))
            if not enabled or not events:
                db.execute('DELETE FROM queue')
            else:
                placeholders=','.join('?' for _ in cfg['events'])
                db.execute('DELETE FROM queue WHERE kind NOT IN ('+placeholders+')',cfg['events'])
            save(cfg)
    return True


def queue_notice(title, *, now=None):
    """Return True only after a supported event is durably queued. Never send email content."""
    event=EVENTS.get(title)
    if not event: return False
    cfg=load()
    if not cfg or not cfg['enabled'] or event[0] not in cfg['events']: return False
    now=time.time() if now is None else now
    with closing(outbox()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        cfg=load()
        if not cfg or not cfg['enabled'] or event[0] not in cfg['events']: return False
        db.execute('DELETE FROM queue WHERE created<=?',(now-TTL,))
        if db.execute('SELECT COUNT(*) FROM queue').fetchone()[0]>=MAX_PENDING:
            # Reserve capacity for urgent alerts by dropping oldest non-urgent event first.
            if event[3]==5:
                n=db.execute("DELETE FROM queue WHERE id=(SELECT id FROM queue WHERE kind NOT IN ('urgent','deadline') ORDER BY id LIMIT 1)").rowcount
                if not n: raise RuntimeError('Mobile queue full.')
            else: raise RuntimeError('Mobile queue full.')
        db.execute('INSERT INTO queue(kind,created,next_try) VALUES (?,?,?)',(event[0],now,now))
    return True


def request(method, path, *, password=None, user=PUBLISHER, data=None):
    """No external URLs, redirects, environment proxies or caller-controlled headers."""
    headers={}
    if password is not None:
        headers['Authorization']='Basic '+base64.b64encode((user+':'+password).encode('ascii')).decode('ascii')
    if data is not None: headers['Content-Type']='application/json'
    conn=http.client.HTTPConnection('127.0.0.1',PORT,timeout=4)
    try:
        conn.request(method,path,body=data,headers=headers)
        with conn.getresponse() as response:
            status=response.status
            response.read(4096)
            return status
    finally:
        conn.close()


def publish(cfg, event):
    _,title,message,priority=event
    # The stored base is shared with ntfy on 8443. Apply the mail port only to links.
    hostname = urlsplit(dashboard_url(cfg['dashboard'])).hostname
    url = 'https://' + dashboard_authority(hostname) + '/'
    # Keep the standard tap action and expose an explicit view button and URL.
    # Only the validated private dashboard URL is included, never email data.
    payload=json.dumps({'topic':TOPIC,'title':title,'message':message+'\n\n'+url,
                        'priority':priority,'click':url,
                        'actions':[{'action':'view','label':'Open dashboard','url':url,'clear':False}]})
    code=request('POST','/',password=cfg['publisher_password'],data=payload.encode('utf-8'))
    if code!=200: raise OSError('ntfy rejected publish (HTTP '+str(code)+').')
    return True


def quiet_now(now):
    import mail_reminders
    path=ROOT/'mail_monitor.sqlite3'
    if not path.exists(): return False
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
        return mail_reminders.quiet(db,now)


def drain(*,now=None,limit=10):
    cfg=load()
    if not cfg or not cfg['enabled']: return 0,0
    now=time.time() if now is None else now
    private_dir()
    # Serializes multiple timer/manual deliveries without blocking enqueue during network I/O.
    with (STATE/'worker.lock').open('a') as lock:
        try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError: return 0,0
        cfg=load()
        if not cfg or not cfg['enabled']: return 0,0
        with closing(outbox()) as db:
            with db:
                db.execute('DELETE FROM queue WHERE created<=?',(now-TTL,))
            by_kind={x[0]:x for x in EVENTS.values()}
            rows=db.execute("SELECT * FROM queue WHERE next_try<=? ORDER BY CASE WHEN kind IN ('urgent','deadline') THEN 0 ELSE 1 END,id LIMIT 50",(now,)).fetchall()
            sent=failed=0
            for row in rows:
                if sent+failed>=limit: break
                event=by_kind.get(row['kind'])
                if not event or event[0] not in cfg['events']:
                    with db: db.execute('DELETE FROM queue WHERE id=?',(row['id'],))
                    continue
                if event[3]!=5:
                    try:
                        if quiet_now(now): continue
                    except (OSError,sqlite3.Error):
                        # Fail closed for nonurgent messages if settings unavailable.
                        continue
                try:
                    publish(cfg,event)
                except (OSError,http.client.HTTPException):
                    with db:
                        db.execute('UPDATE queue SET attempts=attempts+1,next_try=? WHERE id=?',
                                   (now+min(900,30*2**min(row['attempts'],5)),row['id']))
                    failed+=1
                    # Same local server; don't block repeatedly during outage.
                    break
                else:
                    with db: db.execute('DELETE FROM queue WHERE id=?',(row['id'],))
                    sent+=1
            return sent,failed


def ntfy_env(password=None):
    env={k:v for k,v in os.environ.items() if not k.startswith('NTFY_')}
    if password is not None: env['NTFY_PASSWORD']=password
    return env


def run_ntfy(binary,command,*args,password=None):
    subprocess.run([binary,command,'--config',str(STATE/'server.yml'),*args],
                   env=ntfy_env(password),check=True,timeout=30)


def unit_quote(value):
    value=str(value)
    if any(ord(c)<32 or ord(c)==127 for c in value): raise ValueError('Invalid service path.')
    return '"'+value.replace('\\','\\\\').replace('"','\\"').replace('%','%%').replace('$','$$')+'"'


def write_units():
    folder=Path(os.environ.get('XDG_CONFIG_HOME',Path.home()/'.config'))/'systemd/user'
    q=unit_quote
    # Launch ntfy via our wrapper to remove inherited NTFY_* overrides.
    python=ROOT/'.venv/bin/python'
    if not python.is_file(): raise ValueError('Project .venv/bin/python missing.')
    # All file paths are absolute; do not set WorkingDirectory. Unlike ExecStart,
    # systemd does not strip quotes in WorkingDirectory= and rejects quoted paths.
    common='UMask=0077\nEnvironment='+q('XDG_STATE_HOME='+str(STATE.parent.parent))+'\n'
    units={
        SERVER:'[Unit]\nDescription=Private AI Mail ntfy server\n\n[Service]\nType=simple\n'+common+'ExecStart='+q(python)+' '+q(ROOT/'mail_mobile.py')+' --serve\nRestart=on-failure\nRestartSec=5s\n\n[Install]\nWantedBy=default.target\n',
        WORKER:'[Unit]\nDescription=Publish queued AI Mail notifications\nAfter='+SERVER+'\n\n[Service]\nType=oneshot\n'+common+'ExecStart='+q(python)+' '+q(ROOT/'mail_mobile.py')+' --flush\nTimeoutStartSec=60s\n',
        TIMER:'[Unit]\nDescription=Flush AI Mail notification queue\n\n[Timer]\nOnActiveSec=10s\nOnUnitInactiveSec=15s\nAccuracySec=2s\nUnit='+WORKER+'\n\n[Install]\nWantedBy=timers.target\n',
    }
    for name,text in units.items(): atomic_write(folder/name,text)


def ctl(*args,check=True,capture_output=False):
    try:
        return subprocess.run(['systemctl','--user',*args],check=check,timeout=60,
                              capture_output=capture_output,text=True)
    except subprocess.CalledProcessError as exc:
        raise ValueError('systemctl --user '+ ' '.join(args)+
                         ' failed (exit '+str(exc.returncode)+').') from exc


def unit_state(unit):
    """Load the definition for inspection; do not assume it stays in memory."""
    result=ctl('show','--property=LoadState','--property=ActiveState',unit,
               check=False,capture_output=True)
    props=dict(line.split('=',1) for line in result.stdout.splitlines() if '=' in line)
    state=props.get('ActiveState')
    if result.returncode or props.get('LoadState')!='loaded' or not state:
        raise ValueError('Cannot inspect '+unit+' (load state: '+
                         props.get('LoadState','unknown')+'). Run: systemctl --user cat '+unit)
    return state


def stop_if_running(unit):
    # Oneshot units may be garbage-collected immediately after their last job.
    # Stopping an unloaded/inactive unit can fail even when its file exists.
    if unit_state(unit) in ('inactive','failed'):
        return
    result=ctl('stop',unit,check=False)
    # The worker may have finished between inspection and the stop request.
    # Only tolerate a stop failure when the unit is actually no longer active.
    if unit_state(unit) not in ('inactive','failed'):
        raise ValueError('Could not stop '+unit+' (exit '+str(result.returncode)+').')


def wait_for_server(*, require_auth=False):
    """Wait for actual HTTP readiness, not just systemd Type=simple startup."""
    deadline=time.monotonic()+25
    while True:
        try:
            if (not require_auth or (STATE/'auth.db').is_file()) and request('GET','/v1/health')==200:
                return
        except (OSError,http.client.HTTPException):
            pass
        if time.monotonic()>=deadline:
            raise ValueError('ntfy did not become ready or create auth.db. Check: journalctl --user -u ai-mail-ntfy.service -n 60 --no-pager')
        time.sleep(.5)


def setup(url):
    if os.geteuid()==0: raise ValueError('Run setup without sudo.')
    binary=shutil.which('ntfy')
    if not binary: raise ValueError('Install ntfysh-bin first (ntfy binary not found).')
    url=dashboard_url(url)
    private_dir()
    cfg=load() or {'enabled':False,'events':list(DEFAULT_EVENTS),
                   'publisher_password':secrets.token_urlsafe(24),'reader_password':secrets.token_urlsafe(24)}
    cfg['dashboard']=url; cfg['enabled']=False
    save(cfg)
    # Own isolated instance, not /etc/ntfy or an existing system service.
    # Stop the timer first to prevent new worker jobs. On first setup,
    # inactive units must not be stopped merely because their files exist.
    write_units()
    ctl('daemon-reload')
    for unit in (TIMER,WORKER,SERVER):
        stop_if_running(unit)
    with socket.socket() as sock:
        sock.settimeout(.3)
        if sock.connect_ex(('127.0.0.1',PORT))==0:
            raise ValueError('Port 2586 already in use. No existing server will be replaced.')
    config={'base-url':url+':8443','listen-http':'127.0.0.1:'+str(PORT),
            'auth-file':str(STATE/'auth.db'),'auth-default-access':'deny-all',
            'cache-file':str(STATE/'cache.db'),'cache-duration':'24h',
            'enable-login':True,'enable-signup':False,'behind-proxy':False}
    # JSON-quoted scalars are valid YAML. No public upstream/Firebase settings.
    atomic_write(STATE/'server.yml',''.join(k+': '+json.dumps(v)+'\n' for k,v in config.items()))
    # ntfy CLI user/access commands require an existing auth database. The
    # server creates it on first startup; never create an empty file ourselves.
    ctl('start',SERVER)
    try:
        wait_for_server(require_auth=True)
    finally:
        stop_if_running(SERVER)
    # Edit the SQLite user/ACL database while the server is stopped, so its
    # next start loads the updated permissions even if it caches ACLs.
    for name,key,permission in [(PUBLISHER,'publisher_password','wo'),(READER,'reader_password','ro')]:
        run_ntfy(binary,'user','add','--ignore-exists',name,password=cfg[key])
        run_ntfy(binary,'user','change-pass',name,password=cfg[key])
        run_ntfy(binary,'access',name,TOPIC,permission)
    ctl('start',SERVER)
    try:
        wait_for_server(require_auth=True)
        anon=request('GET','/'+TOPIC+'/json?poll=1')
        if anon not in (401,403): raise ValueError('Anonymous topic access not denied; refusing to enable mobile alerts.')
        reader=request('GET','/'+TOPIC+'/json?poll=1',password=cfg['reader_password'],user=READER)
        if reader!=200: raise ValueError('Reader login test failed (HTTP '+str(reader)+').')
        publisher_read=request('GET','/'+TOPIC+'/json?poll=1',password=cfg['publisher_password'])
        if publisher_read not in (401,403): raise ValueError('Publisher unexpectedly has read access.')
        ctl('enable',SERVER)
        ctl('enable','--now',TIMER)
    except BaseException:
        for unit in (TIMER,WORKER,SERVER):
            try:
                stop_if_running(unit)
            except (ValueError,OSError,subprocess.SubprocessError):
                print('Cleanup could not stop '+unit+'; inspect it with systemctl --user status.')
        raise
    cfg['enabled']=True; save(cfg)
    print('Private ntfy configured. Check Tailscale Serve port 8443 before exposing it. Use --phone-info for login details.')


def main():
    p=argparse.ArgumentParser(description=__doc__)
    g=p.add_mutually_exclusive_group(required=True)
    g.add_argument('--setup',metavar='DASHBOARD_URL'); g.add_argument('--phone-info',action='store_true')
    g.add_argument('--test',action='store_true'); g.add_argument('--flush',action='store_true'); g.add_argument('--serve',action='store_true')
    g.add_argument('--status',action='store_true'); g.add_argument('--disable',action='store_true'); g.add_argument('--enable',action='store_true')
    g.add_argument('--events',nargs='+',choices=sorted({x[0] for x in EVENTS.values()}))
    a=p.parse_args(); os.umask(0o077)
    if a.setup: setup(a.setup); return 0
    if a.serve:
        binary=shutil.which('ntfy')
        if not binary: raise ValueError('ntfy binary not found.')
        os.execve(binary,[binary,'serve','--config',str(STATE/'server.yml')],ntfy_env())
    if a.flush:
        sent,failed=drain()
        if sent or failed: print(f'Mobile queue: {sent} accepted by ntfy, {failed} failed (retry scheduled).')
        return 0
    cfg=load()
    if not cfg: raise ValueError('Run --setup first.')
    if a.phone_info:
        print('Server: '+dashboard_url(cfg['dashboard'])+':8443\nTopic: '+TOPIC+'\nUsername: '+READER+'\nPassword: '+cfg['reader_password'])
    elif a.test:
        publish(cfg,('test','AI Mail test','Your private notification channel is working.',3)); print('Test accepted by ntfy. Check your phone.')
    elif a.disable:
        set_preferences(False,cfg['events'])
        print('Automatic mobile alerts disabled; pending queue cleared. Desktop alerts unchanged.')
    elif a.enable:
        anon=request('GET','/'+TOPIC+'/json?poll=1')
        reader=request('GET','/'+TOPIC+'/json?poll=1',password=cfg['reader_password'],user=READER)
        if anon not in (401,403) or reader!=200: raise ValueError('Private server check failed; run --setup again.')
        ctl('enable','--now',TIMER)
        set_preferences(True,cfg['events']); print('Automatic mobile alerts enabled.')
    elif a.events:
        set_preferences(cfg['enabled'],a.events); print('Enabled categories: '+', '.join(dict.fromkeys(a.events)))
    elif a.status:
        with closing(outbox()) as db:
            pending=db.execute('SELECT COUNT(*) FROM queue').fetchone()[0]
        print('Mobile alerts: '+('enabled' if cfg['enabled'] else 'disabled')+'\nCategories: '+', '.join(cfg['events'])+f'\nPending: {pending}\nServer: '+dashboard_url(cfg['dashboard'])+':8443')
    return 0

if __name__=='__main__':
    try: raise SystemExit(main())
    except (ValueError,OSError,sqlite3.Error,RuntimeError,subprocess.SubprocessError,http.client.HTTPException) as exc:
        # No credentials, response bodies or message contents in errors.
        print('Mobile notification command failed: '+(str(exc) if isinstance(exc,ValueError) else type(exc).__name__))
        raise SystemExit(1)
