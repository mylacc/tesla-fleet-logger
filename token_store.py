"""Token storage in the system keychain.

On macOS the token is read and written with Apple's /usr/bin/security tool
instead of through Python's keyring package. A keychain item trusts the exact
program that created it. Homebrew replaces the Python binary on every upgrade,
so an item written by Python stops being readable without a confirmation
dialog, and an unattended run (launchd, cron) then waits on a dialog nobody
answers. /usr/bin/security is signed by Apple and keeps its identity across
updates, so items it creates stay readable without prompts.

Every call has a timeout, so a dialog that does appear makes the run fail
quickly with a clear error instead of hanging for hours.
"""
import subprocess
import sys

SECURITY = '/usr/bin/security'
# Long enough for a person at the keyboard to answer a dialog, short for unattended runs.
TIMEOUT_SECONDS = 120 if sys.stdin.isatty() else 30


class KeychainError(Exception):
    pass


class KeychainAccessDenied(KeychainError):
    """The item exists but could not be read without someone answering a dialog."""


def _use_security_tool():
    return sys.platform == 'darwin'


def _run(args, stdin=None):
    try:
        return subprocess.run(
            [SECURITY, *args], input=stdin, capture_output=True, text=True,
            timeout=TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise KeychainAccessDenied(
            f"keychain did not answer within {TIMEOUT_SECONDS}s "
            "(it is probably waiting on an access dialog)"
        )


def _exists(service, account):
    # Reading attributes (not the secret) never needs the item's permission.
    return _run(['find-generic-password', '-s', service, '-a', account]).returncode == 0


def get(service, account):
    """Return the stored string, or None when there is no such item."""
    if not _use_security_tool():
        import keyring
        return keyring.get_password(service, account)
    r = _run(['find-generic-password', '-s', service, '-a', account, '-w'])
    if r.returncode == 0:
        return r.stdout.rstrip('\n')
    if r.returncode == 44:  # errSecItemNotFound
        return None
    msg = r.stderr.strip() or f"exit code {r.returncode}"
    if r.returncode in (36, 51, 128) or 'interaction' in msg.lower():
        raise KeychainAccessDenied(msg)
    raise KeychainError(msg)


def set(service, account, value):
    if not _use_security_tool():
        import keyring
        keyring.set_password(service, account, value)
        return
    # Delete and re-create rather than update in place, so the item is always
    # created by /usr/bin/security and trusts it. Updating an item that an
    # older program created would need that program's permission.
    delete(service, account)
    # Hex (-X) avoids any quoting of the JSON. Interactive mode (security -i)
    # would keep the value out of the process list, but it silently cuts
    # lines at about 4 KB, which truncates a Tesla token, so the value goes
    # on the command line for the few milliseconds the call takes.
    r = _run(['add-generic-password', '-s', service, '-a', account,
              '-T', SECURITY, '-X', value.encode().hex()])
    if r.returncode != 0:
        raise KeychainError(r.stderr.strip() or f"exit code {r.returncode}")
    # Read it back so a cut or mangled value is caught now, not on the next run.
    if get(service, account) != value:
        raise KeychainError("value read back from the keychain does not match")


def delete(service, account):
    if not _use_security_tool():
        import keyring
        try:
            keyring.delete_password(service, account)
        except keyring.errors.PasswordDeleteError:
            pass
        return
    r = _run(['delete-generic-password', '-s', service, '-a', account])
    if r.returncode not in (0, 44):
        raise KeychainError(r.stderr.strip() or f"exit code {r.returncode}")
