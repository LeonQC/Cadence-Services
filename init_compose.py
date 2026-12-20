"""Run once from Cadence-Services before docker compose up."""
from pathlib import Path
from secrets import token_hex
from cryptography.fernet import Fernet
from dotenv import dotenv_values
from init_identity import ensure_keys


def main():
    folder = Path(".cadence-keys/compose")
    current = dotenv_values(".env")
    values = {name: token_hex(32) for name in ("DB_PASSWORD", "SECRET", "INTERNAL", "S3_SECRET", "RAG")}
    values["S3_USER"] = token_hex(9)
    for name in ("SESSION", "OAUTH"):
        values[name] = Fernet.generate_key().decode()
    split_keys = ("AUTH_PASSWORD", "CORE_PASSWORD", "PROFILE_KEY", "CORE_SECRET")
    if any("STACK_" + k in current for k in split_keys) and not all(
            current.get("STACK_" + k) for k in split_keys):
        raise RuntimeError("Restore the missing split database settings before starting")
    existing = folder.exists() or any("STACK_" + name in current for name in values)
    if existing and (not all(current.get("STACK_" + name) for name in values)
                     or not (folder / "signing.pem").is_file()):
        raise RuntimeError("Incomplete stack credentials. Restore the original .env and signing key before starting.")
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    ensure_keys(folder)
    values.update({key: token_hex(32) for key in split_keys})
    retrieval = ("VECTOR_PASSWORD", "INDEX_KEY", "VECTOR_READER")
    if any("STACK_" + k in current for k in retrieval) and not all(
            current.get("STACK_" + k) for k in retrieval):
        raise RuntimeError("Restore missing retrieval settings")
    values.update({key: token_hex(32) for key in retrieval})
    with open(".env", "a", encoding="utf8") as out:
        for name, value in values.items():
            if "STACK_" + name not in current:
                out.write(f"\nSTACK_{name}={value}\n")


if __name__ == "__main__":
    main()
