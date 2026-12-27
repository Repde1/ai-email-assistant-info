"""Noninteractive, read-only Gmail OAuth session for the monitor/service."""
from pathlib import Path
import os
from mail_reliability import ROOT, ServiceError, atomic_write

SCOPES=['https://www.googleapis.com/auth/gmail.readonly']


def connect_gmail():
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from google.auth.exceptions import RefreshError, TransportError
    from googleapiclient.discovery import build
    from google_auth_httplib2 import AuthorizedHttp
    import httplib2
    token=ROOT/'token.json'
    if not token.is_file(): raise ServiceError('gmail-auth')
    try:
        token.chmod(0o600)
        creds=Credentials.from_authorized_user_file(str(token),SCOPES)
    except (ValueError,OSError) as exc: raise ServiceError('gmail-auth') from exc
    if not creds.valid:
        if not creds.refresh_token: raise ServiceError('gmail-auth')
        try:
            creds.refresh(Request())
        except RefreshError as exc: raise ServiceError('gmail-network' if getattr(exc,'retryable',False) else 'gmail-auth') from exc
        except (TransportError,OSError) as exc: raise ServiceError('gmail-network') from exc
        atomic_write(token,lambda out:out.write(creds.to_json()))
    if not creds.has_scopes(SCOPES): raise ServiceError('gmail-auth')
    return build('gmail','v1',http=AuthorizedHttp(creds,http=httplib2.Http(timeout=30)),cache_discovery=False)
