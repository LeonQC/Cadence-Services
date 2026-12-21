"""One-time offline split from the imported Cadence snapshot. Empty targets only."""
import os
from pathlib import Path
import subprocess
import datetime

SOURCE = "cadence-dev-postgres-1"
CORE = "cadence-dev-core-db-1"
AUTH = "cadence-dev-auth-db-1"
DB = {SOURCE: ("cadence", "cadence_import_20261218"),
      CORE: ("cadence", "cadence"), AUTH: ("identity", "identity")}


def command(node, program, *args, **kwargs):
    user, db = DB[node]
    return subprocess.run(["docker", "exec", "-i", node, program, "-U", user, "-d", db,
                           *args], check=True, **kwargs)


def query(node, sql, data=None):
    return command(node, "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-c", sql,
                   input=data, stdout=subprocess.PIPE).stdout


def tables(node):
    names = query(node, "select tablename from pg_tables where schemaname='public'").decode().splitlines()
    if not all(t.replace("_", "").isalnum() for t in names):
        raise RuntimeError("Unexpected table name")
    return set(names)


def compare(node, names):
    sql = " UNION ALL ".join(
        f"SELECT '{t}',count(*),md5(coalesce(string_agg(h,'' order by h),'')) "
        f"FROM (SELECT md5(to_jsonb(x)::text) h FROM {t} x) z" for t in sorted(names))
    if sorted(query(node, sql).splitlines()) != sorted(query(SOURCE, sql).splitlines()):
        raise RuntimeError("Data mismatch " + node)


def split():
    if tables(CORE) or tables(AUTH):
        raise RuntimeError("Refusing to overwrite a nonempty target")
    if query(SOURCE, "select count(*) from pg_stat_activity where datname=current_database() and pid<>pg_backend_pid()").strip() != b"0":
        raise RuntimeError("Stop clients before the split")
    backup = Path(os.environ["LOCALAPPDATA"]) / "Cadence" / datetime.datetime.now().strftime("auth-snapshot-%Y%m%d-%H%M%S")
    backup.mkdir(parents=True)
    print("Backup", backup, flush=True)

    def dump(name, *args):
        path = backup / (name + ".dump")
        with path.open("xb") as out:
            command(SOURCE, "pg_dump", "-Fc", "--no-owner", "--no-privileges", *args, stdout=out)
        return path

    def restore(node, path, *args):
        with path.open("rb") as data:
            command(node, "pg_restore", "--no-owner", "--no-privileges", "--single-transaction", *args, stdin=data)

    dump("original")
    identity = dump("identity", "-t", "public.users", "-t", "public.oauth_tokens")
    core = dump("business", "--exclude-table-data=public.users", "--exclude-table-data=public.oauth_tokens")
    restore(AUTH, identity)
    restore(CORE, core, "--section=pre-data")
    cols = "id,username,email,first_name,last_name,is_active,avatar_color,token_version"
    rows = query(SOURCE, f"COPY (SELECT {cols} FROM users ORDER BY id) TO STDOUT")
    query(CORE, f"COPY users ({cols}) FROM STDIN", rows)
    restore(CORE, core, "--section=data")
    restore(CORE, core, "--section=post-data")
    query(CORE, """ALTER TABLE users ADD CONSTRAINT no_identity_secrets CHECK
                   (hashed_password IS NULL AND google_sub IS NULL);
                   ALTER TABLE oauth_tokens ADD CONSTRAINT no_oauth_rows CHECK(false)""")
    identity_tables = {"users", "oauth_tokens"}
    if tables(AUTH) != identity_tables or tables(CORE) != tables(SOURCE):
        raise RuntimeError("Unexpected schema")
    compare(AUTH, identity_tables)
    compare(CORE, tables(SOURCE) - identity_tables)
    if rows != query(CORE, f"COPY (SELECT {cols} FROM users ORDER BY id) TO STDOUT"):
        raise RuntimeError("Profile mismatch")
    print("Verified all identity, profile and business records")


if __name__ == "__main__":
    split()
