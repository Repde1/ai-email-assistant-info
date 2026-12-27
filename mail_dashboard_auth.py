"""Optional password protection for a loopback-only dashboard."""
import base64
import getpass
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
from mail_reliability import ROOT, write_json

PATH=ROOT/'dashboard_password.json'
ITERATIONS=600_000
USER='mail'


def derive(password,salt):
    return hashlib.pbkdf2_hmac('sha256',password.encode('utf-8'),salt,ITERATIONS)


def set_password(path=PATH,password=None):
    if password is None:
        password=getpass.getpass('New dashboard password (at least 12 characters): ')
        if password!=getpass.getpass('Repeat password: '): raise ValueError('Passwords do not match.')
    if not isinstance(password,str) or len(password)<12 or len(password.encode('utf-8'))>1024:
        raise ValueError('Password must be at least 12 characters and at most 1024 UTF-8 bytes.')
    salt=secrets.token_bytes(16)
    write_json(path,{'algorithm':'pbkdf2-sha256','iterations':ITERATIONS,'salt':salt.hex(),'digest':derive(password,salt).hex()})
    return True


def load_password(path=PATH):
    path=Path(path)
    if not path.exists(): return None
    try:
        if path.is_symlink() or path.stat().st_mode & 0o077: raise ValueError('Insecure password file permissions.')
        with path.open(encoding='utf-8') as src:
            raw=src.read(4097)
        if len(raw)>4096: raise ValueError('Oversized configuration.')
        data=json.loads(raw)
        if data['algorithm']!='pbkdf2-sha256' or data['iterations']!=ITERATIONS: raise ValueError('Invalid password configuration.')
        salt=bytes.fromhex(data['salt']); digest=bytes.fromhex(data['digest'])
        if len(salt)!=16 or len(digest)!=32: raise ValueError('Invalid password configuration.')
        return salt,digest
    except (OSError,TypeError,KeyError,ValueError) as exc:
        raise ValueError('Dashboard password configuration is invalid or insecure; refusing to start.') from exc


def authorized(header,config):
    if config is None: return True
    if not isinstance(header,str) or len(header)>1600: return False
    try:
        scheme,value=header.split(' ',1)
        if scheme.lower()!='basic': return False
        decoded=base64.b64decode(value,validate=True).decode('utf-8')
        user,password=decoded.split(':',1)
        if len(password.encode('utf-8'))>1024: return False
        salt,digest=config
        matches=hmac.compare_digest(derive(password,salt),digest)
        return hmac.compare_digest(user.encode('utf-8'),USER.encode('utf-8')) and matches
    except (ValueError,UnicodeError,TypeError): return False


def remove_password(path=PATH):
    Path(path).unlink(missing_ok=True)
