#!/usr/bin/env python3
"""Dashboard operations and local, read-only analytics. No Gmail or AI calls."""
from __future__ import annotations
from contextlib import closing
from html import escape
from pathlib import Path
import sqlite3
import subprocess
import threading
import time

import mail_mobile as mobile
import mail_reminders as reminders
import mail_security as security

EVENT_LABELS = {
    'urgent': 'Urgent email', 'deadline': 'Critical deadline',
    'reminder': 'Snoozed reminder', 'digest': 'Daily briefing',
    'manual': 'Classification needs review',
}
FILTERS = {
    'security': {'any':'Any security result', 'flagged':'Review or caution',
                 'review':'Review carefully', 'caution':'Caution',
                 'incomplete':'Incomplete scan', 'clear':'Not flagged', 'unchecked':'Not checked / outdated'},
    'source': {'any':'Any classification source', 'manual':'Manual override',
               'model':'Recorded model priority', 'no_model':'No recorded model priority', 'failed':'Needs review'},
    'reminder': {'any':'Any reminder state', 'saved':'Has saved reminder',
                 'scheduled':'Snoozed (All history)', 'none':'No saved reminder'},
}
UNITS = {
    'ai-mail-monitor.service': 'Email monitor',
    'ai-mail-dashboard.service': 'Dashboard',
    'ai-mail-watchdog.timer': 'Watchdog timer',
    'ai-mail-ntfy.service': 'Private ntfy server',
    'ai-mail-mobile.timer': 'Mobile delivery timer',
    'ai-mail-mobile.service': 'Mobile delivery worker',
}
VALID_LEVELS = "('urgent','important','normal','low')"
MOBILE_FIELDS = {'csrf', 'choice', 'mobile_enabled', *('event_'+e for e in EVENT_LABELS)}


def h(value):
    return escape(str(value), quote=True)


def table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def normalized_filters(values):
    return {k: values.get(k, 'any') if values.get(k) in options else 'any' for k, options in FILTERS.items()}


def filter_form(values):
    values = normalized_filters(values)
    active = sum(v != 'any' for v in values.values())
    fields = []
    for key, options in FILTERS.items():
        opts = ''.join(f'<option value="{v}"'+(' selected' if values[key]==v else '')+f'>{h(label)}</option>'
                       for v,label in options.items())
        fields.append(f'<div class="field"><label for="filter-{key}">{h(key.title())}</label><select id="filter-{key}" name="{key}">{opts}</select></div>')
    # Keep the advanced inputs in the main GET form; no extra network or JS state.
    return ('<details id="advanced-filters" class="advanced-filters"'+(' open' if active else '')+'>'
            f'<summary>Advanced filters{f" · {active} active" if active else ""}</summary><div class="advanced-fields">'+''.join(fields)+
            '</div><p class="note">Snoozed messages are only searchable in All history. Security results are local heuristics, not proof of safety.</p></details>')


def predicates(db, values, now):
    """Fixed SQL fragments only; all dynamic values bound. Alias is mail."""
    values = normalized_filters(values)
    where, args = [], []
    v = values['security']
    if v != 'any':
        if not security.exists(db):
            where.append('1=1' if v=='unchecked' else '0=1')
        else:
            match = 's.account=mail.account AND s.message_id=mail.message_id AND s.version=?'
            if v=='unchecked':
                where.append(f'NOT EXISTS (SELECT 1 FROM mail_security s WHERE {match})')
                args.append(security.VERSION)
            elif v=='flagged':
                where.append(f"EXISTS (SELECT 1 FROM mail_security s WHERE {match} AND s.level IN ('review','caution'))")
                args.append(security.VERSION)
            else:
                where.append(f'EXISTS (SELECT 1 FROM mail_security s WHERE {match} AND s.level=?)')
                args.extend((security.VERSION, 'not flagged' if v=='clear' else v))
    v = values['source']
    classified = f"(status='done' AND COALESCE(priority,'') IN {VALID_LEVELS})"
    if v == 'manual': where.append(f'{classified} AND manual_priority IS NOT NULL')
    if v == 'model': where.append(f'{classified} AND model_priority IN {VALID_LEVELS}')
    if v == 'no_model': where.append(f"{classified} AND COALESCE(model_priority,'') NOT IN {VALID_LEVELS}")
    if v == 'failed': where.append(f'NOT {classified}')
    v = values['reminder']
    if v != 'any':
        if not reminders.exists(db):
            where.append('1=1' if v=='none' else '0=1')
        elif v == 'scheduled':
            visible, params = reminders.visibility(db, 'mail', now)
            where.append(f'NOT ({visible})'); args.extend(params)
        else:
            exists = 'EXISTS (SELECT 1 FROM mail_snoozes z WHERE z.account=mail.account AND z.message_id=mail.message_id)'
            where.append(('NOT ' if v=='none' else '')+exists)
    return where, args


def classification_stats(db, age, now):
    """Saved receipt-time cohort; not a classifier accuracy measurement."""
    has_receipts = table(db, 'mail_receipts')
    has_auto = table(db, 'priority_automatic')
    has_override = table(db, 'priority_overrides')
    joins = (' LEFT JOIN mail_receipts r ON r.account=m.account AND r.message_id=m.message_id' if has_receipts else '')
    if has_auto: joins += ' LEFT JOIN priority_automatic a ON a.account=m.account AND a.message_id=m.message_id'
    if has_override: joins += ' LEFT JOIN priority_overrides o ON o.account=m.account AND o.message_id=m.message_id'
    done=f"m.status='done' AND COALESCE(m.priority,'') IN {VALID_LEVELS}"
    raw = f'{done} AND a.model_priority IN {VALID_LEVELS}' if has_auto else '0'
    compared = f'{raw} AND a.automatic_priority IN {VALID_LEVELS}' if has_auto else '0'
    changed = f'{compared} AND a.model_priority<>a.automatic_priority' if has_auto else '0'
    manual = f'{done} AND o.priority IS NOT NULL' if has_override else '0'
    conditions = [done, manual, raw, compared, changed]
    cols = 'COUNT(*),'+','.join(f'COALESCE(SUM(CASE WHEN {c} THEN 1 ELSE 0 END),0)' for c in conditions)
    where, params = ('', ()) if age is None else (' WHERE r.received_at BETWEEN ? AND ?', (now-age,now)) if has_receipts else (' WHERE 0=1', ())
    total, done_n, manual_n, raw_n, compare_n, changed_n = db.execute('SELECT '+cols+' FROM mail m'+joins+where,params).fetchone()
    return dict(total=total,classified=done_n,needs_review=total-done_n,manual=manual_n,
                raw=raw_n,compared=compare_n,changed=changed_n)


def render_classification(path, age, now):
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
            data=classification_stats(db,age,now)
    except sqlite3.Error:
        return '<details id="classification-stats" class="briefing"><summary><strong>Classification statistics</strong> · unavailable</summary><p class="note">Local cache unavailable.</p></details>'
    metrics = [('Saved emails',data['total']), ('Classified',data['classified']),('Needs review',data['needs_review']),
               ('Manual overrides',data['manual']), ('Recorded model ratings',data['raw']),
               ('Automatic ratings changed from model',f"{data['changed']} / {data['compared']}")]
    cards=''.join(f'<div class="deadline-stat"><strong>{h(n)}</strong><span>{h(label)}</span></div>' for label,n in metrics)
    return ('<details id="classification-stats" class="briefing"><summary><strong>Classification statistics</strong> · '
            f'{data["classified"]}/{data["total"]} classified</summary><div class="ops-grid">{cards}</div>'
            '<p class="note">All saved emails in the selected receipt-time range, including snoozed mail. Not affected by search or filters. Manual overrides are current saved choices; model comparisons require a recorded raw model rating and automatic rating. These counts are not accuracy estimates or model speed measurements.</p></details>')


_health_lock=threading.Lock()
_health_cache=(0.,None)


def service_states():
    """Read fixed user-unit states only, cache briefly, never expose raw output."""
    global _health_cache
    with _health_lock:
        now=time.monotonic()
        if _health_cache[1] is not None and now-_health_cache[0]<15:
            return _health_cache[1].copy()
        result=dict.fromkeys(UNITS,'Unknown')
        try:
            proc=subprocess.run(['systemctl','--user','show','--no-pager','--property=Id,LoadState,ActiveState,SubState',*UNITS],
                                capture_output=True,text=True,timeout=1.5,check=False)
            # systemctl returns one property block per unit, including missing units.
            for block in proc.stdout.split('\n\n'):
                props=dict(line.split('=',1) for line in block.splitlines() if '=' in line)
                unit=props.get('Id')
                if unit not in result: continue
                load,state=props.get('LoadState'),props.get('ActiveState')
                if load=='not-found': label='Not installed'
                elif load!='loaded': label='Unit unavailable'
                elif unit=='ai-mail-mobile.service' and state=='inactive': label='Idle (normal)'
                else: label={'active':'Active','inactive':'Inactive','failed':'Failed','activating':'Starting','deactivating':'Stopping','reloading':'Reloading'}.get(state,'Unknown')
                result[unit]=label
        except (OSError,subprocess.SubprocessError,UnicodeError): pass
        _health_cache=(now,result.copy())
        return result


def render_services():
    statuses=service_states()
    rows=''.join(f'<div class="ops-row"><span>{h(label)}</span><strong>{h(statuses[unit])}</strong></div>' for unit,label in UNITS.items())
    return ('<details id="service-health" class="briefing"><summary><strong>Service health</strong></summary>'+rows+
            '<p class="note">Local systemd state (cached for 15 seconds). Idle delivery worker is expected between timer runs. Active does not prove Gmail, AI, Tailscale or phone delivery is working. Monitor heartbeat is shown separately above. No service is restarted by this panel.</p></details>')


def queue_counts(now):
    path=mobile.STATE/'outbox.sqlite3'
    if not path.exists(): return (0,0)
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=1)) as db:
        n,retry=db.execute('SELECT COUNT(*),COALESCE(SUM(CASE WHEN attempts>0 THEN 1 ELSE 0 END),0) FROM queue WHERE created>?',(now-mobile.TTL,)).fetchone()
        return n,retry


def render_mobile(csrf, now):
    try:
        cfg=mobile.load()
    except (OSError,ValueError):
        return '<details id="mobile-preferences" class="briefing"><summary><strong>Mobile notifications</strong> · configuration unavailable</summary><p class="note">Check the local configuration on your PC. No changes were made.</p></details>'
    if cfg is None:
        return '<details id="mobile-preferences" class="briefing"><summary><strong>Mobile notifications</strong> · not configured</summary><p class="note">Run the ntfy setup on your PC first.</p></details>'
    try:
        n,retry=queue_counts(now); queue=f'{n} pending · {retry} retrying'
    except (OSError,sqlite3.Error): queue='Queue status unavailable'
    def select(name,label,on):
        return f'<div class="field"><label for="{name}">{h(label)}</label><select id="{name}" name="{name}"><option value="on"'+(' selected' if on else '')+'>On</option><option value="off"'+(' selected' if not on else '')+'>Off</option></select></div>'
    fields=select('mobile_enabled','Automatic mobile alerts',cfg['enabled'])+''.join(select('event_'+k,v,k in cfg['events']) for k,v in EVENT_LABELS.items())
    state='enabled' if cfg['enabled'] else 'paused'
    return (f'<details id="mobile-preferences" class="briefing"><summary><strong>Mobile notifications</strong> · {state}</summary><p class="muted">{h(queue)}</p>'
            f'<form class="feedback ops-form" method="post" action="/feedback"><input type="hidden" name="csrf" value="{h(csrf)}">'
            +fields+'<button type="submit" name="choice" value="mobile_save">Save notification preferences</button></form>'
            '<p class="note">These settings control automatic phone alerts only. Turning off a category discards its queued notices; previously delivered notifications remain. Urgent and deadline alerts bypass quiet hours when enabled. Desktop alerts and Gmail permissions are unchanged. Quiet hours are managed in Reminders. The ntfy server and timer must already be set up.</p></details>')


def save_mobile(fields):
    if set(fields)!=MOBILE_FIELDS or fields['choice']!='mobile_save':
        raise ValueError('Invalid mobile preferences')
    names=['mobile_enabled',*('event_'+k for k in EVENT_LABELS)]
    if any(fields[k] not in ('on','off') for k in names): raise ValueError('Invalid mobile preference value')
    mobile.set_preferences(fields['mobile_enabled']=='on',[k for k in EVENT_LABELS if fields['event_'+k]=='on'])
    return True
