"""Секреты в БД, зашифрованные ключом SECRET_KEY из .env (Fernet: AES и HMAC).

Ключ и шифротекст лежат раздельно: БД переезжает на сервер как есть, а ключ прописывается
в окружение. Подменённый шифротекст или чужой ключ дают ошибку, а не мусор.
"""

import re
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.config import Settings
from monitor.models import Credential, utcnow


class SecretsError(Exception):
    pass


def _fernet(settings: Settings) -> Fernet:
    if not settings.secret_key:
        raise SecretsError("Нет SECRET_KEY в .env. Создайте ключ: monitor secret init")
    try:
        return Fernet(settings.secret_key.encode())
    except ValueError as exc:
        raise SecretsError("SECRET_KEY в .env повреждён: это должен быть ключ из monitor secret init") from exc


def put_secret(session: Session, settings: Settings, user_id: int, kind: str, name: str, value: str) -> None:
    ciphertext = _fernet(settings).encrypt(value.encode()).decode()
    row = _row(session, user_id, kind, name)
    if row is None:
        session.add(Credential(user_id=user_id, kind=kind, name=name, ciphertext=ciphertext, checked_at=utcnow()))
    else:
        row.ciphertext = ciphertext
        row.created_at = utcnow()
        row.checked_at = utcnow()


def get_secret(session: Session, settings: Settings, user_id: int, kind: str, name: str) -> str | None:
    row = _row(session, user_id, kind, name)
    if row is None:
        return None
    try:
        return _fernet(settings).decrypt(row.ciphertext.encode()).decode()
    except InvalidToken as exc:
        raise SecretsError(
            "Не удалось расшифровать секрет: SECRET_KEY не тот, которым его шифровали, или запись повреждена"
        ) from exc


def delete_secret(session: Session, user_id: int, kind: str, name: str) -> bool:
    row = _row(session, user_id, kind, name)
    if row is None:
        return False
    session.delete(row)
    return True


def init_key(env_path: Path) -> bool:
    """Дописывает SECRET_KEY в .env, если его там ещё нет. True — ключ создан."""
    text = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
    if re.search(r"^SECRET_KEY=\S+", text, re.MULTILINE):
        return False
    key = Fernet.generate_key().decode()
    if re.search(r"^SECRET_KEY=\s*$", text, re.MULTILINE):
        text = re.sub(r"^SECRET_KEY=\s*$", f"SECRET_KEY={key}", text, count=1, flags=re.MULTILINE)
    else:
        text = text + ("" if not text or text.endswith("\n") else "\n") + f"SECRET_KEY={key}\n"
    env_path.write_text(text, encoding="utf-8")
    return True


def _row(session: Session, user_id: int, kind: str, name: str) -> Credential | None:
    return session.scalar(
        select(Credential).where(Credential.user_id == user_id, Credential.kind == kind, Credential.name == name)
    )


def check_key(settings: Settings) -> None:
    """Падает с понятным сообщением, если ключа шифрования нет или он повреждён."""
    _fernet(settings)
