"""Generate missing local credentials once. Do not overwrite existing keys."""
import base64
import json
import secrets
from pathlib import Path

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from dotenv import dotenv_values


def encode(n):
    return base64.urlsafe_b64encode(n.to_bytes((n.bit_length()+7)//8, "big")).decode().rstrip("=")


def ensure_keys(folder):
    folder.mkdir(mode=0o700, exist_ok=True)
    private = folder / "signing.pem"
    if not private.exists():
        if (folder / "jwks.json").exists():
            raise RuntimeError("Restore the original signing key")
        key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        with private.open("xb") as file:
            file.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption()))
    if not (folder / "jwks.json").exists():
        key = serialization.load_pem_private_key(private.read_bytes(), password=None)
        public = key.public_key().public_numbers()
        jwk = dict(kty="RSA", alg="RS256", use="sig", kid=secrets.token_hex(12),
                   n=encode(public.n), e=encode(public.e))
        (folder / "jwks.json").write_text(json.dumps({"keys": [jwk]}))


def main():
    ensure_keys(Path(".cadence-keys"))
    env = dotenv_values(".env")
    with open(".env", "a", encoding="utf8") as file:
        for name, value in {"CADENCE_INTERNAL_KEY": secrets.token_urlsafe(48),
                            "CADENCE_SESSION_KEY": Fernet.generate_key().decode(),
                            "CADENCE_BFF_ENABLED": "1"}.items():
            if name not in env:
                file.write(f"\n{name}={value}\n")


if __name__ == "__main__":
    main()
