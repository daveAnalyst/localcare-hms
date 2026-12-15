"""
Cryptographic & Backup Utilities for LocalCare HMS.
- Password hashing (PBKDF2-HMAC-SHA256, 120k iterations; compatible with legacy 100k hashes)
- Field-level authenticated encryption & blind indexing (uses `cryptography.fernet` when installed,
  or a pure-stdlib PBKDF2 + SHA256-CTR + HMAC-SHA256 authenticated envelope fallback so Windows
  machines work with zero C-compiler dependencies)
- Safe online SQLite backup (`sqlite3.Connection.backup`) + encrypted `.hmsbak` archive create/verify/restore
  with strict path-confinement checks.
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import zlib
from datetime import datetime
from typing import Optional, Tuple

try:
    from cryptography.fernet import Fernet, InvalidToken  # type: ignore
    HAS_CRYPTOGRAPHY = True
except ImportError:
    Fernet = None  # type: ignore
    InvalidToken = Exception  # type: ignore
    HAS_CRYPTOGRAPHY = False

BACKUP_MAGIC = b"HMSBAK01"


# ------------------------------------------------------------------ Passwords
def hash_password(pw: str) -> str:
    salt = os.urandom(16).hex()
    h = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt.encode("utf-8"), 120_000).hex()
    return f"pbkdf2${salt}${h}"


def verify_password(plain: str, stored: Optional[str]) -> bool:
    if not stored or not stored.startswith("pbkdf2$"):
        return False
    try:
        _, salt, expected = stored.split("$")
        for rounds in (120_000, 100_000):  # verify current and legacy seeded rounds
            calc = hashlib.pbkdf2_hmac("sha256", plain.encode("utf-8"), salt.encode("utf-8"), rounds).hex()
            if hmac.compare_digest(calc, expected):
                return True
        return False
    except Exception:
        return False


WEAK_PASSWORDS = {"demo123", "password", "password1", "12345678", "123456789", "qwerty123", "admin123", "welcome1"}


def password_problem(pw: str, username: str = "") -> Optional[str]:
    if len(pw) < 8:
        return "Use at least 8 characters."
    if pw.lower() in WEAK_PASSWORDS or pw.lower() == (username or "").lower():
        return "That password is too easy to guess."
    if pw.isdigit() or pw.isalpha():
        return "Mix letters and numbers."
    return None


# ------------------------------------------------------------------ Symmetric Authenticated Envelope
def _derive_keys(passphrase: str, salt: bytes) -> Tuple[bytes, bytes]:
    material = hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), salt, 100_000, dklen=64)
    return material[:32], material[32:]


def _ctr_xor(key: bytes, nonce: bytes, data: bytes) -> bytes:
    out = bytearray(len(data))
    counter = 0
    pos = 0
    while pos < len(data):
        block = hashlib.sha256(key + nonce + counter.to_bytes(8, "big")).digest()
        take = min(len(block), len(data) - pos)
        for i in range(take):
            out[pos + i] = data[pos + i] ^ block[i]
        pos += take
        counter += 1
    return bytes(out)


def seal_bytes(raw: bytes, passphrase: str) -> bytes:
    """Compress + encrypt + authenticate bytes using Fernet (if available) or PBKDF2+CTR+HMAC."""
    compressed = zlib.compress(raw, level=6)
    salt = os.urandom(16)
    enc_key, mac_key = _derive_keys(passphrase, salt)
    if HAS_CRYPTOGRAPHY and Fernet is not None:
        fkey = base64.urlsafe_b64encode(enc_key)
        token = Fernet(fkey).encrypt(compressed)
        header = json.dumps({"alg": "fernet", "salt": base64.b64encode(salt).decode("ascii")}).encode("utf-8")
        return BACKUP_MAGIC + len(header).to_bytes(4, "big") + header + token

    nonce = os.urandom(16)
    ct = _ctr_xor(enc_key, nonce, compressed)
    mac = hmac.new(mac_key, salt + nonce + ct, hashlib.sha256).digest()
    header = json.dumps({"alg": "sha256ctr-hmac", "salt": base64.b64encode(salt).decode("ascii")}).encode("utf-8")
    return BACKUP_MAGIC + len(header).to_bytes(4, "big") + header + nonce + mac + ct


def unseal_bytes(blob: bytes, passphrase: str) -> bytes:
    """Verify integrity and decrypt bytes produced by `seal_bytes`."""
    if not blob.startswith(BACKUP_MAGIC) or len(blob) < len(BACKUP_MAGIC) + 4:
        raise ValueError("Invalid encrypted archive header.")
    pos = len(BACKUP_MAGIC)
    hlen = int.from_bytes(blob[pos:pos + 4], "big")
    pos += 4
    if hlen <= 0 or pos + hlen > len(blob):
        raise ValueError("Corrupted archive metadata.")
    meta = json.loads(blob[pos:pos + hlen].decode("utf-8"))
    payload = blob[pos + hlen:]
    salt = base64.b64decode(meta["salt"])
    enc_key, mac_key = _derive_keys(passphrase, salt)

    if meta.get("alg") == "fernet":
        if not HAS_CRYPTOGRAPHY or Fernet is None:
            raise ValueError("Archive requires the 'cryptography' package to decrypt.")
        fkey = base64.urlsafe_b64encode(enc_key)
        try:
            compressed = Fernet(fkey).decrypt(payload)
        except InvalidToken as exc:
            raise ValueError("Wrong encryption key or tampered archive.") from exc
        return zlib.decompress(compressed)

    if meta.get("alg") == "sha256ctr-hmac":
        if len(payload) < 48:
            raise ValueError("Truncated archive payload.")
        nonce, mac, ct = payload[:16], payload[16:48], payload[48:]
        expected = hmac.new(mac_key, salt + nonce + ct, hashlib.sha256).digest()
        if not hmac.compare_digest(mac, expected):
            raise ValueError("Wrong encryption key or tampered archive.")
        compressed = _ctr_xor(enc_key, nonce, ct)
        return zlib.decompress(compressed)

    raise ValueError(f"Unsupported archive algorithm: {meta.get('alg')}")


# ------------------------------------------------------------------ Field PII Protection
def get_field_key() -> str:
    return os.environ.get("HMS_FIELD_KEY", "").strip()


def encrypt_field(value: Optional[str], key: Optional[str] = None) -> Optional[str]:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    k = (key if key is not None else get_field_key()).strip()
    if not k or text.startswith("enc:v1:"):
        return text
    sealed = seal_bytes(text.encode("utf-8"), k)
    return "enc:v1:" + base64.urlsafe_b64encode(sealed).decode("ascii")


def decrypt_field(value: Optional[str], key: Optional[str] = None) -> Optional[str]:
    if value is None:
        return None
    if not value.startswith("enc:v1:"):
        return value
    k = (key if key is not None else get_field_key()).strip()
    if not k:
        return "[encrypted]"
    try:
        raw = base64.urlsafe_b64decode(value[7:].encode("ascii"))
        return unseal_bytes(raw, k).decode("utf-8")
    except Exception:
        return "[encrypted]"


def blind_index(value: Optional[str], key: Optional[str] = None) -> Optional[str]:
    if not value or not value.strip():
        return None
    norm = value.strip().upper()
    k = (key if key is not None else get_field_key()).strip() or "hms-default-index"
    return hmac.new(k.encode("utf-8"), norm.encode("utf-8"), hashlib.sha256).hexdigest()


# ------------------------------------------------------------------ Path Confinement & Encrypted Backups
def safe_path_inside(base_dir: str, filename: str) -> str:
    base_real = os.path.realpath(base_dir)
    if not filename or "/" in filename or "\\" in filename or "\x00" in filename or filename in (".", ".."):
        raise ValueError("Invalid filename.")
    target = os.path.realpath(os.path.join(base_real, filename))
    if not target.startswith(base_real + os.sep):
        raise ValueError("Path escapes allowed directory.")
    return target


def create_encrypted_backup(db_path: str, out_dir: str, passphrase: str, label: str = "hms") -> str:
    """Take a consistent online WAL snapshot of `db_path` and write an encrypted `.hmsbak` file."""
    if not passphrase or len(passphrase) < 8:
        raise ValueError("Backup encryption key must be at least 8 characters.")
    os.makedirs(out_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_label = "".join(c for c in label.lower() if c.isalnum() or c in ("-", "_"))[:24] or "hms"
    tmp_db = safe_path_inside(out_dir, f".tmp_{safe_label}_{stamp}_{secrets.token_hex(4)}.db")
    out_file = safe_path_inside(out_dir, f"{safe_label}_{stamp}.hmsbak")

    src = sqlite3.connect(db_path)
    dst = sqlite3.connect(tmp_db)
    try:
        src.backup(dst)
        dst.commit()
    finally:
        dst.close()
        src.close()

    try:
        with open(tmp_db, "rb") as f:
            db_bytes = f.read()
        digest = hashlib.sha256(db_bytes).hexdigest()
        envelope = json.dumps({"sha256": digest, "bytes": len(db_bytes)}).encode("utf-8") + b"\n" + db_bytes
        sealed = seal_bytes(envelope, passphrase)
        with open(out_file, "wb") as f:
            f.write(sealed)
    finally:
        if os.path.exists(tmp_db):
            os.remove(tmp_db)
    return out_file


def verify_backup_file(backup_path: str, passphrase: str) -> dict:
    """Verify integrity, decryption, and SQLite PRAGMA integrity_check on an `.hmsbak` archive."""
    with open(backup_path, "rb") as f:
        sealed = f.read()
    envelope = unseal_bytes(sealed, passphrase)
    header_line, db_bytes = envelope.split(b"\n", 1)
    meta = json.loads(header_line.decode("utf-8"))
    if hashlib.sha256(db_bytes).hexdigest() != meta["sha256"]:
        raise ValueError("SHA-256 payload mismatch.")

    tmp_dir = os.path.dirname(os.path.realpath(backup_path))
    tmp_db = safe_path_inside(tmp_dir, f".verify_{secrets.token_hex(6)}.db")
    try:
        with open(tmp_db, "wb") as f:
            f.write(db_bytes)
        con = sqlite3.connect(tmp_db)
        try:
            chk = con.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            con.close()
        if chk != "ok":
            raise ValueError(f"SQLite integrity check failed: {chk}")
    finally:
        if os.path.exists(tmp_db):
            os.remove(tmp_db)

    return {"ok": True, "sha256": meta["sha256"], "size_bytes": meta["bytes"]}


def restore_encrypted_backup(backup_path: str, target_db_path: str, passphrase: str) -> None:
    """Decrypt, verify, and restore an `.hmsbak` archive into `target_db_path`."""
    verify_backup_file(backup_path, passphrase)
    with open(backup_path, "rb") as f:
        envelope = unseal_bytes(f.read(), passphrase)
    _, db_bytes = envelope.split(b"\n", 1)
    tmp_target = target_db_path + ".restoring"
    with open(tmp_target, "wb") as f:
        f.write(db_bytes)
    for suffix in ("-wal", "-shm"):
        if os.path.exists(target_db_path + suffix):
            os.remove(target_db_path + suffix)
    os.replace(tmp_target, target_db_path)
