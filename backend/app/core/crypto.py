import base64
import hashlib
import json
import os
from pathlib import Path
import threading
from typing import Any
import uuid

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import get_settings


class SecretVault:
    """Symmetric Fernet vault for OAuth refresh tokens, runtime proxy tokens, and project secrets."""

    def __init__(self, master_key: str | None = None, data_dir: str | None = None) -> None:
        settings = get_settings()
        raw_key = (master_key if master_key is not None else settings.master_key).strip()
        if not raw_key:
            key_file = Path(data_dir or settings.data_dir) / ".master_key"
            key_file.parent.mkdir(parents=True, exist_ok=True)
            if key_file.exists():
                raw_key = key_file.read_text(encoding="utf-8").strip()
                if not raw_key:
                    raise ValueError(
                        f"Master key file '{key_file}' is empty. Remove it or set MASTER_KEY explicitly."
                    )
            else:
                raw_key = self._create_or_load_key_file(key_file)
        self._fernet = Fernet(self._normalize_key(raw_key))

    @staticmethod
    def _create_or_load_key_file(key_file: Path) -> str:
        """Atomically writes a 0600 key file via temp+fsync+hardlink so readers never see a 0-byte file."""
        generated = Fernet.generate_key().decode("ascii")
        tmp_path = key_file.parent / f".master_key.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        fd = os.open(str(tmp_path), flags, 0o600)
        try:
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                fp.write(generated)
                fp.flush()
                os.fsync(fp.fileno())
            try:
                os.link(str(tmp_path), str(key_file))
                return generated
            except FileExistsError:
                loaded = key_file.read_text(encoding="utf-8").strip()
                if not loaded:
                    raise ValueError(
                        f"Master key file '{key_file}' is empty. Remove it or set MASTER_KEY explicitly."
                    )
                return loaded
        finally:
            try:
                tmp_path.unlink()
            except OSError:
                pass

    @staticmethod
    def _normalize_key(raw_key: str) -> bytes:
        clean = raw_key.strip()
        if not clean:
            raise ValueError("Master encryption key must not be empty.")
        try:
            Fernet(clean.encode("ascii"))
            return clean.encode("ascii")
        except Exception:
            digest = hashlib.sha256(clean.encode("utf-8")).digest()
            return base64.urlsafe_b64encode(digest)

    def encrypt_str(self, plaintext: str) -> str:
        if not plaintext:
            return ""
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt_str(self, ciphertext: str) -> str:
        if not ciphertext:
            return ""
        try:
            return self._fernet.decrypt(ciphertext.encode("ascii")).decode("utf-8")
        except InvalidToken as exc:
            raise ValueError("Failed to decrypt stored secret with current MASTER_KEY") from exc

    def encrypt_json(self, data: dict[str, Any]) -> str:
        if not data:
            return ""
        return self.encrypt_str(json.dumps(data, ensure_ascii=False))

    def decrypt_json(self, ciphertext: str) -> dict[str, Any]:
        if not ciphertext:
            return {}
        return json.loads(self.decrypt_str(ciphertext))


_vault: SecretVault | None = None
_VAULT_LOCK = threading.Lock()


def get_vault() -> SecretVault:
    global _vault
    if _vault is None:
        with _VAULT_LOCK:
            if _vault is None:
                _vault = SecretVault()
    return _vault


def reset_vault() -> None:
    global _vault
    with _VAULT_LOCK:
        _vault = None


def mask_secret_dict(secrets: dict[str, str]) -> dict[str, str]:
    masked: dict[str, str] = {}
    for k, v in secrets.items():
        if not v:
            masked[k] = ""
        elif len(v) <= 6:
            masked[k] = "••••••"
        else:
            masked[k] = f"{v[:2]}••••{v[-2:]}"
    return masked
