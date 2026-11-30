"""Решения владельца по чатам: разрешён, отказан, ждёт ответа.

Белый и чёрный списки из .env задаются заранее; этот реестр — то, что
владелец решил на лету кнопками в боте. Чёрный список .env сильнее:
его проверяет политика раньше, чем заглядывает сюда.
"""

from __future__ import annotations

from datetime import datetime, timezone

PENDING = "pending"
ALLOWED = "allowed"
DENIED = "denied"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ChatRegistry:
    def __init__(self, kernel) -> None:
        self.kernel = kernel

    @property
    def db(self):
        # База берётся при обращении: к созданию реестра память может быть ещё не поднята.
        return self.kernel.memory.db

    def status(self, chat: str) -> str | None:
        row = self.db.execute("SELECT status FROM tg_chats WHERE chat = ?", (chat,)).fetchone()
        return row["status"] if row else None

    def ask_once(self, chat: str, title: str = "") -> bool:
        """Пометить чат ожидающим. True — только при первой пометке:
        следующие сообщения того же чата владельца не дёргают."""
        cursor = self.db.execute(
            "INSERT OR IGNORE INTO tg_chats (chat, status, title, updated_at) VALUES (?, ?, ?, ?)",
            (chat, PENDING, title, _now()),
        )
        self.db.commit()
        return cursor.rowcount > 0

    def decide(self, chat: str, status: str, title: str = "") -> None:
        if status not in (ALLOWED, DENIED):
            raise ValueError(f"неизвестный статус чата: {status}")
        self.db.execute(
            "INSERT INTO tg_chats (chat, status, title, updated_at) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(chat) DO UPDATE SET status=excluded.status, updated_at=excluded.updated_at,"
            " title=CASE WHEN excluded.title != '' THEN excluded.title ELSE tg_chats.title END",
            (chat, status, title, _now()),
        )
        self.db.commit()

    def forget(self, chat: str) -> None:
        """Снять ожидание — например, если вопрос владельцу не ушёл."""
        self.db.execute("DELETE FROM tg_chats WHERE chat = ? AND status = ?", (chat, PENDING))
        self.db.commit()

    def listing(self, limit: int = 30) -> list[dict]:
        rows = self.db.execute(
            "SELECT chat, status, title, updated_at FROM tg_chats ORDER BY updated_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]
