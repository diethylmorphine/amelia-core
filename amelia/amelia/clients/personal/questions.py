"""Список вопросов от бота: факты из переписки, ждущие решения владельца.

Модель только предлагает. В память собеседника факт попадает лишь после
«Сохранить» — вместе с дословным отрывком, из которого он взят.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

PENDING = "pending"
ACCEPTED = "accepted"
REJECTED = "rejected"


@dataclass(frozen=True, slots=True)
class Question:
    id: int
    chat: str
    who: str
    fact: str
    quote: str
    status: str

    def prompt(self) -> str:
        who = self.who or "Собеседник"
        return f"❓ {who} написал(а): «{self.quote}»\nСохранить в факты: «{self.fact}»?"

    def memory_text(self) -> str:
        return f"{self.fact} (из переписки: «{self.quote}»)"


class QuestionStore:
    def __init__(self, kernel) -> None:
        self.kernel = kernel

    @property
    def db(self):
        return self.kernel.memory.db

    def add(self, chat: str, who: str, fact: str, quote: str, episode_id: int | None = None) -> int | None:
        """Новый вопрос. Тот же факт о том же чате повторно не задаётся."""
        cursor = self.db.execute(
            "INSERT OR IGNORE INTO tg_questions (chat, who, fact, quote, episode_id, status, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (chat, who, fact, quote, episode_id, PENDING,
             datetime.now(timezone.utc).isoformat(timespec="seconds")),
        )
        self.db.commit()
        return int(cursor.lastrowid) if cursor.rowcount > 0 else None

    def get(self, question_id: int) -> Question | None:
        row = self.db.execute("SELECT * FROM tg_questions WHERE id = ?", (question_id,)).fetchone()
        return self._row(row) if row else None

    def pending(self, limit: int = 5) -> list[Question]:
        rows = self.db.execute(
            "SELECT * FROM tg_questions WHERE status = ? ORDER BY id LIMIT ?", (PENDING, limit)
        ).fetchall()
        return [self._row(row) for row in rows]

    def count_pending(self) -> int:
        return int(self.db.execute(
            "SELECT COUNT(*) FROM tg_questions WHERE status = ?", (PENDING,)
        ).fetchone()[0])

    def resolve(self, question_id: int, status: str) -> bool:
        """Закрыть вопрос. False — если он уже решён (двойное нажатие кнопки)."""
        if status not in (ACCEPTED, REJECTED):
            raise ValueError(f"неизвестный статус вопроса: {status}")
        cursor = self.db.execute(
            "UPDATE tg_questions SET status = ?, decided_at = ? WHERE id = ? AND status = ?",
            (status, datetime.now(timezone.utc).isoformat(timespec="seconds"), question_id, PENDING),
        )
        self.db.commit()
        return cursor.rowcount > 0

    def reopen(self, question_id: int) -> None:
        """Вернуть вопрос в список — если сохранение после «Сохранить» не удалось."""
        self.db.execute(
            "UPDATE tg_questions SET status = ?, decided_at = NULL WHERE id = ?",
            (PENDING, question_id),
        )
        self.db.commit()

    @staticmethod
    def _row(row) -> Question:
        return Question(id=row["id"], chat=row["chat"], who=row["who"], fact=row["fact"],
                        quote=row["quote"], status=row["status"])
