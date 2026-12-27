#!/usr/bin/env python3
"""Local, persistent email snooze/reminder state. No Gmail or AI calls."""
from __future__ import annotations
from datetime import datetime, timedelta, time as clock_time
import math
import re
import time

from mail_delivery import delivery_lock
from mail_timing import DEADLINE_WINDOW as WINDOW

MAX_DELAY = 366 * 86400


def exists(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mail_snoozes'").fetchone() is not None


def init_db(db):
    db.execute('''CREATE TABLE IF NOT EXISTS mail_snoozes (
        account TEXT NOT NULL,message_id TEXT NOT NULL,wake_at REAL NOT NULL,
        created_at REAL NOT NULL,notified_at REAL,released_at REAL,
        PRIMARY KEY(account,message_id))''')
    db.execute('''CREATE TABLE IF NOT EXISTS reminder_settings (
        id INTEGER PRIMARY KEY CHECK(id=1), quiet_enabled INTEGER NOT NULL,
        quiet_start INTEGER NOT NULL,quiet_end INTEGER NOT NULL)''')
    db.execute('INSERT OR IGNORE INTO reminder_settings VALUES (1,0,1320,420)')


def settings(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reminder_settings'").fetchone():
        return (False,1320,420)
    row=db.execute('SELECT quiet_enabled,quiet_start,quiet_end FROM reminder_settings WHERE id=1').fetchone()
    return (bool(row[0]),row[1],row[2]) if row else (False,1320,420)


def clock_label(minutes):
    return f'{minutes//60:02d}:{minutes%60:02d}'


def minute_of_day(value):
    if not isinstance(value,str) or not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]',value):
        raise ValueError('Invalid clock time')
    h,m=map(int,value.split(':')); return h*60+m


def set_quiet(db,enabled,start,end):
    if enabled not in ('on','off'): raise ValueError('Invalid quiet setting')
    a,b=minute_of_day(start),minute_of_day(end)
    if a==b: raise ValueError('Quiet start and end must differ')
    with db:
        init_db(db)
        db.execute('UPDATE reminder_settings SET quiet_enabled=?,quiet_start=?,quiet_end=? WHERE id=1',(enabled=='on',a,b))
    return True


def quiet(db,now=None):
    enabled,start,end=settings(db)
    if not enabled: return False
    local=datetime.fromtimestamp(time.time() if now is None else now)
    minute=local.hour*60+local.minute
    return start<=minute<end if start<end else minute>=start or minute<end


def target(when,now=None):
    """Quick presets use server local time; custom times must be real, unambiguous local times."""
    now=time.time() if now is None else float(now)
    local=datetime.fromtimestamp(now)
    if when=='hour': return now+3600
    if when=='tomorrow': dt=datetime.combine(local.date()+timedelta(days=1),clock_time(9))
    elif when=='week': dt=datetime.combine(local.date()+timedelta(days=7),clock_time(9))
    else:
        if not isinstance(when,str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}',when): raise ValueError('Invalid reminder time')
        dt=datetime.strptime(when,'%Y-%m-%dT%H:%M')
    stamps={dt.replace(fold=fold).timestamp() for fold in (0,1)}
    valid=[s for s in stamps if datetime.fromtimestamp(s).replace(fold=0)==dt]
    if len(valid)!=1: raise ValueError('Ambiguous or nonexistent local time; choose another time')
    due=valid[0]
    if not now<due<=now+MAX_DELAY: raise ValueError('Choose a future time within one year')
    return due


JOIN = ''' FROM mail_snoozes s JOIN mail m ON m.account=s.account AND m.message_id=s.message_id
 LEFT JOIN deadline_tasks d ON d.account=s.account AND d.message_id=s.message_id
 LEFT JOIN action_completions a ON a.account=s.account AND a.message_id=s.message_id'''
FIELDS = '''s.*,m.subject,m.priority,m.action,m.summary,m.status,d.active AS deadline_active,
 d.due_at,COALESCE(a.completed_at,d.completed_at) AS completed_at'''


def protected(row,now):
    return row['priority']=='urgent' or (row['deadline_active']==1 and row['due_at'] is not None and row['due_at']<=now+WINDOW)


def state(row,now):
    if row['completed_at'] is not None: return 'completed'
    if row['released_at'] is not None or protected(row,now): return 'protected'
    return 'ready' if row['wake_at']<=now else 'scheduled'


def entry(db,account,mid):
    if not exists(db): return None
    row=db.execute('SELECT '+FIELDS+JOIN+' WHERE s.account=? AND s.message_id=?',(account,mid)).fetchone()
    return dict(row) if row else None


def entries(db):
    if not exists(db): return []
    return [dict(r) for r in db.execute('SELECT '+FIELDS+JOIN+' ORDER BY s.wake_at,s.account,s.message_id')]


def schedule(db,account,mid,when,now=None):
    now=time.time() if now is None else float(now)
    wake=target(when,now)
    if not math.isfinite(wake) or not now<wake<=now+MAX_DELAY: raise ValueError('Invalid reminder time')
    try:
        db.execute('BEGIN IMMEDIATE')
        init_db(db)
        row=db.execute('''SELECT m.priority,d.active AS deadline_active,d.due_at,
          COALESCE(a.completed_at,d.completed_at) AS completed_at FROM mail m
          LEFT JOIN deadline_tasks d ON d.account=m.account AND d.message_id=m.message_id
          LEFT JOIN action_completions a ON a.account=m.account AND a.message_id=m.message_id
          WHERE m.account=? AND m.message_id=?''',(account,mid)).fetchone()
        # Do not hide urgency, and wake before any deadline enters its alert window.
        if row is None or row['completed_at'] is not None or protected(row,wake):
            db.rollback(); return False
        db.execute('''INSERT INTO mail_snoozes(account,message_id,wake_at,created_at,notified_at,released_at)
          VALUES (?,?,?,?,NULL,NULL) ON CONFLICT(account,message_id) DO UPDATE SET
          wake_at=excluded.wake_at,created_at=excluded.created_at,notified_at=NULL,released_at=NULL''',(account,mid,wake,now))
        db.commit(); return True
    except BaseException:
        db.rollback(); raise


def cancel(db,account,mid):
    if not exists(db): return False
    with db:
        return db.execute('DELETE FROM mail_snoozes WHERE account=? AND message_id=?',(account,mid)).rowcount==1


def visibility(db,alias,now):
    """SQL predicate + bound params for normal views; no write on GET.
    Live critical/deadline/completion checks override snooze immediately."""
    if not exists(db): return '1=1',[]
    if alias not in ('m','mail'): raise ValueError('Invalid SQL alias')
    match=f's.account={alias}.account AND s.message_id={alias}.message_id'
    return (f'''NOT EXISTS (SELECT 1 FROM mail_snoozes s WHERE {match}
      AND s.wake_at>? AND s.released_at IS NULL AND COALESCE({alias}.priority,'')<>'urgent'
      AND NOT EXISTS (SELECT 1 FROM deadline_tasks d WHERE d.account=s.account AND d.message_id=s.message_id
        AND (d.completed_at IS NOT NULL OR (d.active=1 AND d.due_at<=?)))
      AND NOT EXISTS (SELECT 1 FROM action_completions a WHERE a.account=s.account AND a.message_id=s.message_id))''',[now,now+WINDOW])


def hidden_ids(db,now):
    return {(r['account'],r['message_id']) for r in entries(db) if state(r,now)=='scheduled'}


def process_due(db,notify,*,enabled=True,now=None,limit=20):
    """Due items are visible even if quiet/disabled/offline. Retry failed
    notifications on later scans. Recheck before sending."""
    now=time.time() if now is None else now
    if not exists(db): return (0,0)
    # Persist early release; never re-hide an item if its priority later changes.
    with db:
        db.execute('BEGIN IMMEDIATE')
        for row in entries(db):
            key=(row['account'],row['message_id'])
            if row['completed_at'] is not None:
                db.execute('DELETE FROM mail_snoozes WHERE account=? AND message_id=?',key)
            elif row['released_at'] is None and protected(row,now):
                db.execute('UPDATE mail_snoozes SET released_at=? WHERE account=? AND message_id=?',(now,*key))
    if not enabled or quiet(db,now): return (0,0)
    selected=db.execute('''SELECT account,message_id FROM mail_snoozes WHERE wake_at<=?
        AND notified_at IS NULL AND released_at IS NULL ORDER BY wake_at LIMIT ?''',(now,limit)).fetchall()
    attempted=delivered=0
    for account,mid in selected:
        with delivery_lock(db):
            row = entry(db, account, mid)
            if not row or state(row, now) != 'ready' or row['notified_at'] is not None or quiet(db, now):
                continue
            attempted += 1
            if notify('Email reminder', 'A snoozed email is ready to review. Open your dashboard.',
                      enabled=True, urgent=False):
                # A dashboard action during notification can replace this reminder.
                with db:
                    db.execute('''UPDATE mail_snoozes SET notified_at=?
                        WHERE account=? AND message_id=? AND created_at=? AND wake_at=?
                        AND notified_at IS NULL AND released_at IS NULL''',
                        (now, account, mid, row['created_at'], row['wake_at']))
                delivered += 1
    return attempted,delivered
