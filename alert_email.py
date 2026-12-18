"""Emails a failure alert with the tail of a sync log.

Usage: alert_email.py <log_file> [exit_code]

Reads SMTP settings from .env (see .env.example). Does nothing if they are
not configured, so scheduled runs never fail because of the alert itself.
"""
import json
import os
import smtplib
import sys
import urllib.request
from email.message import EmailMessage
from email.utils import formatdate


def load_env(path='.env'):
    env = {}
    if os.path.exists(path):
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith('#') and '=' in line:
                    key, val = line.split('=', 1)
                    env[key.strip()] = val.strip().strip('"').strip("'")
    return env


def tail(path, lines=40):
    try:
        with open(path, errors='replace') as f:
            # Keep the VIN and vehicle ID out of mail that passes through a third party.
            kept = [l for l in f.readlines() if not l.startswith(('VIN:', 'ID:'))]
            return ''.join(kept[-lines:])
    except OSError as e:
        return f'(could not read {path}: {e})'


def send_router(router_url, token, subject, body, to_str, exit_code):
    payload = json.dumps({
        'app': 'tesla-fleet-logger',
        'key': f'sync-fail:{exit_code}',
        'level': 'page',
        'title': subject,
        'detail': body,
        'to': to_str,
    }).encode('utf-8')
    headers = {'Content-Type': 'application/json'}
    if token:
        headers['Authorization'] = f'Bearer {token}'
    req = urllib.request.Request(f'{router_url.rstrip("/")}/api/alert', data=payload, headers=headers, method='POST')
    with urllib.request.urlopen(req, timeout=20) as resp:
        resp.read()


def main():
    log_file = sys.argv[1] if len(sys.argv) > 1 else ''
    exit_code = sys.argv[2] if len(sys.argv) > 2 else '?'
    env = {**load_env(), **os.environ}
    router_url = env.get('TESLA_ALERT_ROUTER_URL', '').strip()
    router_token = env.get('TESLA_ALERT_ROUTER_TOKEN', '').strip()
    host = env.get('TESLA_ALERT_SMTP_HOST', '')
    to = [a.strip() for a in env.get('TESLA_ALERT_EMAIL_TO', '').split(',') if a.strip()]
    sender = env.get('TESLA_ALERT_EMAIL_FROM', '') or env.get('TESLA_ALERT_SMTP_USERNAME', '')

    subject = f'Tesla sync failed (exit code {exit_code})'
    body = (
        'The daily Tesla sync failed, so the dashboard was not updated.\n\n'
        f'Last lines of {log_file}:\n\n{tail(log_file)}'
    )

    if router_url:
        try:
            send_router(router_url, router_token, subject, body, ', '.join(to), exit_code)
            print(f'Sent failure alert via alert-router ({router_url}).')
            return
        except Exception as e:
            print(f'alert-router failed ({e}); falling back to SMTP.')

    if not (host and to and sender):
        print('Email alert not configured (TESLA_ALERT_ROUTER_URL or TESLA_ALERT_SMTP_HOST / _EMAIL_TO / _EMAIL_FROM); skipping.')
        return

    msg = EmailMessage()
    msg['Subject'] = subject
    msg['From'] = sender
    msg['To'] = ', '.join(to)
    msg['Date'] = formatdate(localtime=True)
    msg.set_content(body)

    port = int(env.get('TESLA_ALERT_SMTP_PORT', '587'))
    user = env.get('TESLA_ALERT_SMTP_USERNAME', '')
    password = env.get('TESLA_ALERT_SMTP_PASSWORD', '')
    if user and not password:
        print('Email alert has no TESLA_ALERT_SMTP_PASSWORD yet; skipping.')
        return
    try:
        if port == 465:
            client = smtplib.SMTP_SSL(host, port, timeout=30)
        else:
            client = smtplib.SMTP(host, port, timeout=30)
            client.ehlo()
            # The LAN mail relay may not offer TLS; public providers always do.
            if client.has_extn('starttls'):
                client.starttls()
        with client:
            if user:
                client.login(user, password)
            client.send_message(msg)
        print(f'Sent failure alert to {", ".join(to)}.')
    except (OSError, smtplib.SMTPException) as e:
        print(f'Could not send failure alert: {e}')


if __name__ == '__main__':
    main()
