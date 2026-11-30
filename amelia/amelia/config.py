"""Конфигурация. Читается из окружения и .env, без внешних зависимостей."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, fields
from dataclasses import field as dataclass_field
from datetime import timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
LLM_ROLES = ("router", "agent", "chat", "session", "forge", "tg_reply", "tg_digest", "tg_timeline")


def _load_dotenv(path: Path) -> None:
    """Минимальный парсер .env — чтобы не тащить python-dotenv."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def _flag(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on", "да"}


def _int(value: str, fallback: int, *, low: int | None = None, high: int | None = None) -> int:
    """Число из окружения. Мусор не должен ронять службу.

    Под systemd падение на старте — это рестарт-петля: опечатка в .env
    превращается в бесконечно перезапускающийся сервис.
    """
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        log.warning("Некорректное число %r — беру %s", value, fallback)
        return fallback
    if low is not None and parsed < low:
        return low
    if high is not None and parsed > high:
        return high
    return parsed


def _csv(value: str) -> tuple[str, ...]:
    """Список через запятую; @username и регистр приводятся к одному виду."""
    return tuple(
        part.strip().lstrip("@").lower() for part in value.split(",") if part.strip()
    )


def _float(value: str, fallback: float, *, low: float | None = None) -> float:
    try:
        parsed = float(str(value).strip())
    except (TypeError, ValueError):
        log.warning("Некорректное число %r — беру %s", value, fallback)
        return fallback
    return max(parsed, low) if low is not None else parsed


@dataclass(slots=True)
class Config:
    ollama_url: str = "http://localhost:11434"
    llm_model: str = "qwen2.5:7b"
    embed_model: str = "bge-m3"
    # --- Сэмплирование ---
    # Дефолт Ollama — temperature 0.8. Для маленького Qwen это главная
    # причина китайских вставок: чем выше температура, тем охотнее модель
    # уходит в язык, которого больше всего в её обучении.
    llm_temperature: float = 0.3
    llm_top_p: float = 0.9
    llm_min_p: float = 0.05           # отсекает маловероятные токены надёжнее, чем top_k
    llm_repeat_penalty: float = 1.1
    # --- Язык ответа ---
    response_language: str = "auto"   # auto | ru | en
    strip_foreign_scripts: bool = True
    db_path: Path = ROOT / "data" / "amelia.db"
    vault_path: Path = ROOT / "vault"
    bot_token: str = ""
    owner_id: str = ""
    log_level: str = "INFO"
    # --- Кузница: самописные навыки ---
    forge_enabled: bool = True
    forge_auto_approve: bool = False      # включать навык без спроса — не рекомендуется
    forge_attempts: int = 3               # попыток переписать код после ошибок валидатора
    forge_extra_imports: tuple[str, ...] = ()   # чем расширить белый список импортов
    # --- Сессии: диалоговый контекст ---
    session_window: int = 12              # сколько реплик держать в промпте
    session_compact_after: int = 24       # после скольких реплик сжимать хвост в выжимку
    # --- Агент: модули как инструменты ---
    agent_enabled: bool = True
    agent_max_steps: int = 4              # потолок вызовов инструментов на один вопрос
    agent_allow_mutations: bool = True    # можно ли агенту менять данные самому
    # --- Планировщик ---
    scheduler_enabled: bool = True
    scheduler_tick: float = 5.0           # секунд между проверками очереди
    timezone_name: str = "Europe/Warsaw"  # реальная зона: знает про переход на зимнее время
    # --- Наблюдаемость ---
    trace_enabled: bool = True
    # --- Сервер (python -m amelia service, см. deploy/) — на ПК не нужно ---
    health_port: int = 8787               # эндпоинт /health службы; 0 = не поднимать
    health_host: str = "127.0.0.1"
    upkeep_enabled: bool = False          # ночное обслуживание; deploy/install.sh включает
    upkeep_hour: int = 4                  # локальный час ночного обслуживания
    backup_keep: int = 14                 # сколько копий базы хранить
    log_keep_lines: int = 20000           # строк в jsonl-журналах после подрезки
    backup_command: str = ""              # выгрузка копии наружу, {path} = файл
    llm_probe_ttl: float = 30.0           # секунд между перепроверками модели
    # --- Личный Telegram (userbot, опциональный экстра telegram) ---
    tg_userbot_enabled: bool = False
    tg_api_id: int = 0
    tg_api_hash: str = ""
    tg_session_path: Path = ROOT / "data" / "userbot"
    tg_whitelist: tuple[str, ...] = ()    # id или @username собеседников/чатов
    tg_blacklist: tuple[str, ...] = ()
    tg_whitelist_only: bool = True        # отвечать только тем, кто в белом списке
    tg_autoreply_enabled: bool = False
    tg_debounce: float = 4.0              # секунд тишины, прежде чем отвечать на пачку
    tg_reply_min_interval: float = 30.0   # пауза между ответами в одном чате
    tg_max_replies_per_hour: int = 20     # общий потолок автоответов в час
    tg_typing_cps: float = 12.0           # «скорость печати», символов в секунду
    tg_escalation_keywords: tuple[str, ...] = ("срочно", "urgent", "позвони", "помогите")
    tg_digest_enabled: bool = False
    tg_digest_chats: tuple[str, ...] = ()
    tg_digest_interval: int = 6 * 3600    # секунд между дайджестами
    tg_digest_max_messages: int = 200     # потолок сообщений на чат за один проход
    tg_noise_min_chars: int = 4
    tg_episode_gap: int = 60              # минут тишины, после которых начинается новый эпизод
    tg_parse_max_messages: int = 3000     # потолок сообщений при разборе всей переписки
    llm_provider: str = "ollama"
    llm_url: str = ""
    embed_provider: str = ""
    llm_num_ctx: int = 8192
    tg_replay_max_age: int = 12 * 3600
    llm_timeout: float = 120.0
    llm_role_models: dict[str, str] = dataclass_field(default_factory=dict)
    # --- «<3 Amelia» в личном аккаунте ---
    tg_summon_trigger: str = "<3 Amelia"  # с чего начинается вызов Амелии в чате
    tg_signature: str = "by amelia-core"  # подпись блоком кода; скрытый режим — без неё
    tg_summon_context: int = 20           # сколько последних сообщений чата видит Амелия
    # --- Календарь ---
    calendar_path: Path = ROOT / "data" / "calendar.ics"   # выгрузка для Google/Outlook/Apple
    calendar_remind_before: int = 30      # минут до события; 0 = без напоминания
    calendar_ical_urls: tuple[str, ...] = dataclass_field(default=(), repr=False)
    calendar_sync_interval: int = 3600
    calendar_sync_user: str = ""
    calendar_caldav_url: str = dataclass_field(default="", repr=False)
    calendar_caldav_username: str = ""
    calendar_caldav_password: str = dataclass_field(default="", repr=False)

    @property
    def sampling(self) -> dict:
        """Параметры генерации для Ollama."""
        return {
            "temperature": self.llm_temperature,
            "top_p": self.llm_top_p,
            "min_p": self.llm_min_p,
            "repeat_penalty": self.llm_repeat_penalty,
        }

    @property
    def tz(self) -> tzinfo:
        try:
            return ZoneInfo(self.timezone_name)
        except (ZoneInfoNotFoundError, ValueError):
            return timezone.utc

    @classmethod
    def default(cls, name: str):
        """Значение по умолчанию поля.

        При slots=True `cls.ollama_url` — дескриптор слота, а не строка:
        без .env ядро получало его вместо адреса и падало на старте.
        """
        return next(field.default for field in fields(cls) if field.name == name)

    @classmethod
    def load(cls, env_file: Path | None = None) -> "Config":
        _load_dotenv(env_file or ROOT / ".env")
        env = os.environ.get
        default = cls.default
        return cls(
            ollama_url=env("AMELIA_OLLAMA_URL", default("ollama_url")),
            llm_model=env("AMELIA_LLM_MODEL", default("llm_model")),
            embed_model=env("AMELIA_EMBED_MODEL", default("embed_model")),
            llm_temperature=_float(env("AMELIA_TEMPERATURE", "0.3"), 0.3, low=0.0),
            llm_top_p=_float(env("AMELIA_TOP_P", "0.9"), 0.9, low=0.0),
            llm_min_p=_float(env("AMELIA_MIN_P", "0.05"), 0.05, low=0.0),
            llm_repeat_penalty=_float(env("AMELIA_REPEAT_PENALTY", "1.1"), 1.1, low=1.0),
            response_language=env("AMELIA_RESPONSE_LANGUAGE", "auto"),
            strip_foreign_scripts=_flag(env("AMELIA_STRIP_FOREIGN", "true")),
            db_path=Path(env("AMELIA_DB_PATH", str(default("db_path")))),
            vault_path=Path(env("AMELIA_VAULT_PATH", str(default("vault_path")))),
            bot_token=env("AMELIA_BOT_TOKEN", ""),
            owner_id=env("AMELIA_OWNER_ID", ""),
            log_level=env("AMELIA_LOG_LEVEL", "INFO"),
            forge_enabled=_flag(env("AMELIA_FORGE_ENABLED", "true")),
            forge_auto_approve=_flag(env("AMELIA_FORGE_AUTO_APPROVE", "false")),
            forge_attempts=_int(env("AMELIA_FORGE_ATTEMPTS", "3"), 3, low=1, high=10),
            forge_extra_imports=tuple(
                part.strip() for part in env("AMELIA_FORGE_EXTRA_IMPORTS", "").split(",") if part.strip()
            ),
            session_window=_int(env("AMELIA_SESSION_WINDOW", "12"), 12, low=1, high=200),
            session_compact_after=_int(env("AMELIA_SESSION_COMPACT_AFTER", "24"), 24, low=2, high=1000),
            agent_enabled=_flag(env("AMELIA_AGENT_ENABLED", "true")),
            agent_max_steps=_int(env("AMELIA_AGENT_MAX_STEPS", "4"), 4, low=1, high=20),
            agent_allow_mutations=_flag(env("AMELIA_AGENT_ALLOW_MUTATIONS", "true")),
            scheduler_enabled=_flag(env("AMELIA_SCHEDULER_ENABLED", "true")),
            scheduler_tick=_float(env("AMELIA_SCHEDULER_TICK", "5"), 5.0, low=0.05),
            timezone_name=env("AMELIA_TZ", "Europe/Warsaw"),
            trace_enabled=_flag(env("AMELIA_TRACE_ENABLED", "true")),
            health_port=_int(env("AMELIA_HEALTH_PORT", "8787"), 8787, low=0, high=65535),
            health_host=env("AMELIA_HEALTH_HOST", "127.0.0.1"),
            upkeep_enabled=_flag(env("AMELIA_UPKEEP_ENABLED", "false")),
            upkeep_hour=_int(env("AMELIA_UPKEEP_HOUR", "4"), 4, low=0, high=23),
            backup_keep=_int(env("AMELIA_BACKUP_KEEP", "14"), 14, low=1, high=365),
            log_keep_lines=_int(env("AMELIA_LOG_KEEP_LINES", "20000"), 20000, low=100),
            backup_command=env("AMELIA_BACKUP_COMMAND", ""),
            llm_probe_ttl=_float(env("AMELIA_LLM_PROBE_TTL", "30"), 30.0, low=1.0),
            tg_userbot_enabled=_flag(env("AMELIA_TG_USERBOT", "false")),
            tg_api_id=_int(env("AMELIA_TG_API_ID", "0"), 0, low=0),
            tg_api_hash=env("AMELIA_TG_API_HASH", ""),
            tg_session_path=Path(env("AMELIA_TG_SESSION", str(default("tg_session_path")))),
            tg_whitelist=_csv(env("AMELIA_TG_WHITELIST", "")),
            tg_blacklist=_csv(env("AMELIA_TG_BLACKLIST", "")),
            tg_whitelist_only=_flag(env("AMELIA_TG_WHITELIST_ONLY", "true")),
            tg_autoreply_enabled=_flag(env("AMELIA_TG_AUTOREPLY", "false")),
            tg_debounce=_float(env("AMELIA_TG_DEBOUNCE", "4"), 4.0, low=0.0),
            tg_reply_min_interval=_float(env("AMELIA_TG_REPLY_MIN_INTERVAL", "30"), 30.0, low=0.0),
            tg_max_replies_per_hour=_int(env("AMELIA_TG_MAX_REPLIES_PER_HOUR", "20"), 20, low=1, high=500),
            tg_typing_cps=_float(env("AMELIA_TG_TYPING_CPS", "12"), 12.0, low=1.0),
            tg_escalation_keywords=_csv(env("AMELIA_TG_ESCALATION", "срочно,urgent,позвони,помогите")),
            tg_digest_enabled=_flag(env("AMELIA_TG_DIGEST", "false")),
            tg_digest_chats=_csv(env("AMELIA_TG_DIGEST_CHATS", "")),
            tg_digest_interval=_int(env("AMELIA_TG_DIGEST_INTERVAL", str(6 * 3600)), 6 * 3600, low=300),
            tg_digest_max_messages=_int(env("AMELIA_TG_DIGEST_MAX", "200"), 200, low=10, high=2000),
            tg_noise_min_chars=_int(env("AMELIA_TG_NOISE_MIN_CHARS", "4"), 4, low=1),
            tg_episode_gap=_int(env("AMELIA_TG_EPISODE_GAP", "60"), 60, low=5, high=720),
            tg_parse_max_messages=_int(env("AMELIA_TG_PARSE_MAX", "3000"), 3000, low=50, high=50000),
            llm_provider=env("AMELIA_LLM_PROVIDER", "ollama").strip().lower() or "ollama",
            llm_url=env("AMELIA_LLM_URL", "").strip(),
            embed_provider=env("AMELIA_EMBED_PROVIDER", "").strip().lower(),
            llm_num_ctx=_int(env("AMELIA_LLM_NUM_CTX", "8192"), 8192, low=1),
            tg_replay_max_age=_int(env("AMELIA_TG_REPLAY_MAX_AGE", "43200"), 43200, low=1),
            llm_timeout=_int(env("AMELIA_LLM_TIMEOUT", "120"), 120, low=1),
            llm_role_models={
                role: model for role in LLM_ROLES
                if (model := env(f"AMELIA_LLM_MODEL_{role.upper()}", "").strip())
            },
            tg_summon_trigger=env("AMELIA_TG_SUMMON_TRIGGER", "<3 Amelia").strip() or "<3 Amelia",
            tg_signature=env("AMELIA_TG_SIGNATURE", "by amelia-core").strip(),
            tg_summon_context=_int(env("AMELIA_TG_SUMMON_CONTEXT", "20"), 20, low=1, high=200),
            calendar_path=Path(env("AMELIA_CALENDAR_PATH", str(default("calendar_path")))),
            calendar_remind_before=_int(env("AMELIA_CALENDAR_REMIND_BEFORE", "30"), 30, low=0, high=10080),
            calendar_ical_urls=tuple(
                url.strip() for url in env("AMELIA_CALENDAR_ICAL_URLS", "").split(",") if url.strip()
            ),
            calendar_sync_interval=_int(env("AMELIA_CALENDAR_SYNC_INTERVAL", "3600"), 3600, low=300),
            calendar_sync_user=env("AMELIA_CALENDAR_SYNC_USER", "").strip(),
            calendar_caldav_url=env("AMELIA_CALENDAR_CALDAV_URL", "").strip(),
            calendar_caldav_username=env("AMELIA_CALENDAR_CALDAV_USERNAME", ""),
            calendar_caldav_password=env("AMELIA_CALENDAR_CALDAV_PASSWORD", ""),
        )
