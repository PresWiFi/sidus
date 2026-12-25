"""Run Sidus, or a maintenance command.

    python -m sidus                    start the server
    python -m sidus reset-password     give the owner a new random password (signs every device out)
                                        and turn password sign-in back on
    python -m sidus install-sidus-run  put the sidus-run (Agents page) and sidus-notify (phone) commands on PATH,
                                        in /usr/local/bin
    python -m sidus rollback           put the last deploy's backup back and restart (also
                                        python3 /opt/sidus.rollback.py, if Sidus itself can't start)
"""
import argparse
import os
import secrets
import sys


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m sidus")
    sub = parser.add_subparsers(dest="command")
    reset = sub.add_parser("reset-password", help="set a new random owner password and print it")
    reset.add_argument("--username", help="also rename the owner account")
    inst = sub.add_parser("install-sidus-run", help="link sidus-run into a folder on PATH")
    inst.add_argument("--dir", default="/usr/local/bin")
    sub.add_parser("rollback", help="put the last deploy's backup back")
    args = parser.parse_args()

    if args.command == "rollback":
        rollback()
        return

    if args.command == "install-sidus-run":
        install_sidus_run(args.dir)
        return

    if args.command == "reset-password":
        reset_password(args.username)
        return

    import uvicorn

    from .config import settings
    uvicorn.run("sidus.app:app", host=settings.host, port=settings.port,
                proxy_headers=False,   # sidus/proxies.py does it, for the configured proxies only
                ws_ping_interval=20, log_level="warning")


def rollback() -> None:
    """Hand over to the copy of the deployer the last deploy left outside the install, which needs nothing from here."""
    target = os.environ.get("SIDUS_DEPLOY_TARGET") or os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    script = target.rstrip("/") + ".rollback.py"
    if not os.path.isfile(script):
        sys.exit(f"There is no backup to roll back to ({script} is missing).")
    os.execv(sys.executable, [sys.executable, "-I", script])


def install_sidus_run(folder: str) -> None:
    from pathlib import Path
    from .agents import api
    for shim in (api.write_shim(), api.write_notify_shim()):
        link = Path(folder) / shim.name
        try:
            if link.is_symlink() or link.exists():
                if link.resolve() == shim.resolve():
                    print(f"{link} is already set up.")
                    continue
                link.unlink()
            link.symlink_to(shim)
        except OSError as e:
            sys.exit(f"Couldn't link {link} to {shim}: {e}. Run it as root, or use the full path {shim} in your crontab.")
        print(f"{link} -> {shim}")


def reset_password(username: str | None) -> None:
    from . import auth
    if auth.setup_needed():
        sys.exit("Sidus isn't set up yet. Open it in a browser and use the setup code from its log.")
    if username:
        try:
            auth.set_username(auth.check_username(username))
        except ValueError as e:
            sys.exit(str(e))
    password = secrets.token_urlsafe(12)
    auth.set_password(password)
    from . import oidc
    if not oidc.password_login_enabled():
        oidc.set_password_login(True)
        print("Password sign-in was turned off; it's on again.")
    print(f"Username: {auth.owner()['username']}")
    print(f"Password: {password}")
    print("Every device is signed out. Change this password in Settings after you sign in.")


if __name__ == "__main__":
    main()
