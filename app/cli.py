"""Usage:
  python -m app.cli adduser <username>        # prompts for password
  python -m app.cli passwd <username>
  python -m app.cli backup <dest.db>
  python -m app.cli sync                      # pull from linked banks (for cron, if you want it automatic)
"""
import getpass
import sqlite3
import sys

from . import db
from .auth import hash_password


def main(argv: list[str]) -> int:
    db.init_db()
    if argv[:1] == ["sync"]:
        from .sync import run_sync
        with db.session() as conn:
            res = run_sync(conn, "cli")
        print(f"Added {res.added}, skipped {res.skipped} duplicates.")
        for name, n in res.per_account:
            print(f"  {name}: +{n}")
        for e in res.errors:
            print(f"  ! {e}")
        return 1 if res.errors and not res.added else 0
    if len(argv) < 2:
        print(__doc__)
        return 1
    cmd, arg = argv[0], argv[1]
    if cmd in ("adduser", "passwd"):
        pw = getpass.getpass("Password: ")
        if len(pw) < 8 or pw != getpass.getpass("Again: "):
            print("Passwords must match and be at least 8 characters.")
            return 1
        with db.session() as conn:
            if cmd == "adduser":
                conn.execute("INSERT INTO users(username, pw_hash) VALUES (?, ?)", (arg, hash_password(pw)))
            elif conn.execute("UPDATE users SET pw_hash = ? WHERE username = ?", (hash_password(pw), arg)).rowcount == 0:
                print("No such user.")
                return 1
        print("Done.")
        return 0
    if cmd == "backup":
        src = db.connect()
        dst = sqlite3.connect(arg)
        src.backup(dst)
        dst.close(); src.close()
        print(f"Backed up to {arg}")
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
