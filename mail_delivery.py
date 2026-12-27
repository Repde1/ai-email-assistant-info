"""Durable urgent mail delivery and coordination with offline reminder commands."""
from contextlib import contextmanager
import fcntl
import os
import time

from mail_timing import DEADLINE_WINDOW


def init_db(db):
    db.execute('''CREATE TABLE IF NOT EXISTS pending_urgent (
        account TEXT NOT NULL, message_id TEXT NOT NULL, expires_at REAL NOT NULL,
        PRIMARY KEY(account, message_id))''')


@contextmanager
def delivery_lock(db):
    """Serialize senders across processes without locking out dashboard writes.

    SQLite releases the write lock before external I/O. A process exit releases
    flock, so a crash before recording acceptance can cause a repeat delivery.
    """
    path = db.execute('PRAGMA database_list').fetchone()[2]
    if not path:  # Private in-memory database
        yield
        return
    fd = os.open(path + '.delivery.lock', os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def enqueue(db, account, mid, expires_at):
    """Called inside the transaction saving a fresh urgent classification."""
    db.execute('INSERT OR IGNORE INTO pending_urgent VALUES (?,?,?)',
               (account, mid, expires_at))


def _forget(db, account, mid):
    db.execute('DELETE FROM pending_urgent WHERE account=? AND message_id=?', (account, mid))


def _dispatch(db, notify, account, mid, *, task_id=None, now=None):
    # Read current priority and completion after obtaining the sender lock.
    # A pending new-mail alert may have gained a deadline on a recheck.
    with delivery_lock(db):
        row = db.execute('''SELECT m.status, m.priority, p.expires_at,
                   d.id, d.active, d.due_at, d.alerted_at, COALESCE(a.completed_at,d.completed_at) AS completed
            FROM mail m LEFT JOIN pending_urgent p USING(account,message_id)
            LEFT JOIN deadline_tasks d USING(account,message_id)
            LEFT JOIN action_completions a USING(account,message_id)
            WHERE m.account=? AND m.message_id=?''', (account, mid)).fetchone()
        eligible = row and row['status'] == 'done' and row['completed'] is None
        stamp = time.time() if now is None else now
        if task_id is None:
            if not (eligible and row['priority'] == 'urgent' and row['expires_at'] is not None
                    and row['expires_at'] >= stamp):
                with db:
                    _forget(db, account, mid)
                return False
        elif not (eligible and row['active'] and row['id'] == task_id
                  and row['priority'] in ('urgent', 'important')):
            return False

        # A recent account warning can arrive with an unrelated future
        # payment. A new-mail alert must not consume that later reminder.
        for_deadline = row['active'] and (task_id is not None or
                                         row['due_at'] <= stamp + DEADLINE_WINDOW)
        if for_deadline:
            if row['alerted_at'] is not None:
                with db:
                    _forget(db, account, mid)
                return False
            title = 'Urgent email deadline'
            body = 'A saved email needs urgent review. Verify the original in Gmail or local history.'
        else:
            title = 'Urgent email detected'
            body = 'The assistant flagged an email as urgent. Review it in Gmail or the local history.'
        if not notify(title, body, enabled=True, urgent=True):
            return False

        with db:
            if for_deadline:
                db.execute('UPDATE deadline_tasks SET alerted_at=? WHERE id=? AND alerted_at IS NULL',
                           (time.time(), row['id']))
            _forget(db, account, mid)
        return True


def send_deadline(db, task_id, notify):
    key = db.execute('SELECT account,message_id FROM deadline_tasks WHERE id=?', (task_id,)).fetchone()
    return bool(key) and _dispatch(db, notify, *key, task_id=task_id)


def send_urgent(db, account, mid, notify):
    return _dispatch(db, notify, account, mid)


def retry_urgent(db, notify, *, now=None):
    """Run before contacting Gmail or Ollama, including after a restart."""
    with db:
        db.execute('DELETE FROM pending_urgent WHERE expires_at < ?',
                   (time.time() if now is None else now,))
    rows = db.execute('SELECT account,message_id FROM pending_urgent ORDER BY expires_at').fetchall()
    return sum(_dispatch(db, notify, *row, now=now) for row in rows)
