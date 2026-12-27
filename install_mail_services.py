#!/usr/bin/env python3
"""Install/manage optional Linux systemd user services. Run without sudo."""
from __future__ import annotations
import argparse
import fcntl
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from mail_reliability import ROOT, atomic_write

MONITOR='ai-mail-monitor.service'
DASHBOARD='ai-mail-dashboard.service'
WATCHDOG='ai-mail-watchdog.service'
TIMER='ai-mail-watchdog.timer'
UNITS=(MONITOR,DASHBOARD,WATCHDOG,TIMER)
ENABLED=(MONITOR,DASHBOARD,TIMER)


def quote(value):
    s=str(value)
    if any(ord(c)<32 or ord(c)==127 for c in s): raise ValueError('Control characters in installation path.')
    return '"'+s.replace('\\','\\\\').replace('"','\\"').replace('%','%%').replace('$','$$')+'"'


def unit_text(root):
    root=Path(root).absolute(); python=root/'.venv/bin/python'
    common=f'WorkingDirectory={str(root).replace("%", "%%")}\nUMask=0077\nEnvironment=DBUS_SESSION_BUS_ADDRESS=unix:path=%t/bus\n'
    def service(desc,script,flags=''):
        return (f'[Unit]\nDescription={desc}\n\n[Service]\nType=simple\n{common}'
                f'ExecStart={quote(python)} {quote(root/script)}{flags}\n'
                'Restart=on-failure\nRestartSec=20s\nTimeoutStopSec=25s\n\n[Install]\nWantedBy=default.target\n')
    return {MONITOR:service('AI Mail Assistant monitor','mail_monitor_v3_5.py'),
            DASHBOARD:service('AI Mail Assistant dashboard','mail_dashboard_v5.py'),
            WATCHDOG:'[Unit]\nDescription=AI Mail Assistant heartbeat watchdog\n\n[Service]\nType=oneshot\n'+common+f'ExecStart={quote(python)} {quote(root/"mail_reliability.py")} --watchdog\nTimeoutStartSec=30s\n',
            TIMER:'[Unit]\nDescription=Check AI Mail Assistant health every minute\n\n[Timer]\nOnActiveSec=2min\nOnUnitActiveSec=1min\nAccuracySec=10s\nUnit='+WATCHDOG+'\n\n[Install]\nWantedBy=timers.target\n'}


def config_dir():
    return Path(os.environ.get('XDG_CONFIG_HOME',Path.home()/'.config'))/'systemd/user'


def ctl(*args,check=True):
    return subprocess.run(['systemctl','--user',*args],check=check)


def install():
    root=ROOT
    for required in ('.venv/bin/python','mail_monitor_v3_5.py','mail_dashboard_v5.py','mail_reliability.py','token.json'):
        if not (root/required).is_file(): raise ValueError('Missing '+required+'. Finish installation/Gmail authorization first.')
    # Avoid duplicate manual processes. Existing services must also be stopped.
    with (root/'.mail_monitor.lock').open('a') as lock:
        try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError: raise ValueError('A monitor is running. Stop it before installing services.') from None
        with socket.socket() as sock:
            sock.settimeout(.2)
            if sock.connect_ex(('127.0.0.1',8765))==0: raise ValueError('Dashboard port 8765 is already in use. Stop the old dashboard first.')
        folder=config_dir(); folder.mkdir(parents=True,exist_ok=True)
        for name,contents in unit_text(root).items():
            atomic_write(folder/name,lambda out,contents=contents:out.write(contents))
    ctl('daemon-reload')
    ctl('enable','--now',*ENABLED)
    print('Installed and enabled login-time user services. Check status and logs below.')
    ctl('status','--no-pager',*ENABLED,check=False)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('action',choices=('install','start','stop','status','disable','uninstall','logs'))
    args=p.parse_args(); os.umask(0o077)
    if os.geteuid()==0: raise ValueError('Run as your normal desktop user, without sudo.')
    if not shutil.which('systemctl'): raise ValueError('systemd user services are unavailable. Use manual startup.')
    if args.action=='install': install()
    elif args.action=='start': ctl('start',*ENABLED)
    elif args.action=='stop': ctl('stop',TIMER,WATCHDOG,MONITOR,DASHBOARD)
    elif args.action=='status': return ctl('status','--no-pager',*ENABLED,check=False).returncode
    elif args.action=='disable': ctl('disable','--now',*ENABLED); ctl('stop',WATCHDOG,check=False)
    elif args.action=='uninstall':
        ctl('disable','--now',*ENABLED,check=False); ctl('stop',WATCHDOG,check=False)
        for unit in UNITS: (config_dir()/unit).unlink(missing_ok=True)
        ctl('daemon-reload')
        print('Services removed; project files, database and backups retained.')
    else:
        return subprocess.run(['journalctl','--user','-u',MONITOR,'-u',DASHBOARD,'-u',WATCHDOG,'-n','80','--no-pager']).returncode
    return 0

if __name__=='__main__':
    try: raise SystemExit(main())
    except (ValueError,OSError,subprocess.CalledProcessError) as exc:
        print('Service setup/command failed: '+(str(exc) if isinstance(exc,ValueError) else type(exc).__name__))
        print('Manual monitor/dashboard startup still works. Check systemctl --user status.')
        raise SystemExit(1)
