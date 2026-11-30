"""Личный Telegram-аккаунт владельца: автоответчик, дайджест, команды /tg.

Пакет импортируется без telethon — библиотека нужна только при старте userbot.
"""

from .models import Decision, Incoming
from .suite import PersonalSuite

__all__ = ["Decision", "Incoming", "PersonalSuite"]
