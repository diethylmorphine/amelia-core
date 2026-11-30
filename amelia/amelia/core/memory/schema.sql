CREATE TABLE IF NOT EXISTS memories (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    text       TEXT    NOT NULL,
    source     TEXT    NOT NULL DEFAULT 'unknown',
    user_id    TEXT    NOT NULL DEFAULT 'local',
    tags       TEXT    NOT NULL DEFAULT '',
    embedding  BLOB,
    created_at TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_memories_user   ON memories(user_id);
CREATE INDEX IF NOT EXISTS idx_memories_source ON memories(source);

-- Полнотекстовый поиск как запасной путь, когда эмбеддингов нет.
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    text, content='memories', content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, text) VALUES (new.id, new.text);
END;

CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;

-- ---------------------------------------------------------------- сессии
-- Диалоговый контекст. Переживает рестарт: разговор продолжается с того же места.
CREATE TABLE IF NOT EXISTS turns (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT    NOT NULL,
    role       TEXT    NOT NULL,          -- user | assistant
    content    TEXT    NOT NULL,
    created_at TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_turns_session ON turns(session_id, id);

-- Сжатая выжимка старых реплик, когда окно переполнилось.
CREATE TABLE IF NOT EXISTS session_summaries (
    session_id  TEXT PRIMARY KEY,
    summary     TEXT NOT NULL,
    upto_turn   INTEGER NOT NULL DEFAULT 0,
    updated_at  TEXT NOT NULL
);

-- ---------------------------------------------------------------- планировщик
-- Задачи во времени: напоминания и повторяющиеся действия.
CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     TEXT    NOT NULL DEFAULT 'local',
    source      TEXT    NOT NULL DEFAULT 'cli',
    kind        TEXT    NOT NULL DEFAULT 'remind',
    payload     TEXT    NOT NULL,
    run_at      TEXT    NOT NULL,          -- ISO UTC
    every       INTEGER,                   -- секунды между повторами, NULL = разовая
    status      TEXT    NOT NULL DEFAULT 'pending',   -- pending | done | cancelled
    meta        TEXT    NOT NULL DEFAULT '{}',
    created_at  TEXT    NOT NULL,
    fired_at    TEXT
);

CREATE INDEX IF NOT EXISTS idx_jobs_due ON jobs(status, run_at);

-- ---------------------------------------------------------------- журнал действий
-- Что агент сделал по своей инициативе — и как это откатить.
CREATE TABLE IF NOT EXISTS tool_journal (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     TEXT    NOT NULL DEFAULT 'local',
    tool        TEXT    NOT NULL,
    args        TEXT    NOT NULL DEFAULT '{}',
    result      TEXT    NOT NULL DEFAULT '',
    undo_token  TEXT,
    undone      INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_journal_user ON tool_journal(user_id, id DESC);

-- ---------------------------------------------------------------- личный Telegram
-- Докуда дочитан каждый чат для дайджеста: следующий проход берёт только новое.
CREATE TABLE IF NOT EXISTS tg_cursor (
    chat        TEXT    PRIMARY KEY,
    last_id     INTEGER NOT NULL DEFAULT 0,
    updated_at  TEXT    NOT NULL
);

-- Решения владельца по новым чатам: pending | allowed | denied.
CREATE TABLE IF NOT EXISTS tg_chats (
    chat        TEXT    PRIMARY KEY,
    status      TEXT    NOT NULL,
    title       TEXT    NOT NULL DEFAULT '',
    updated_at  TEXT    NOT NULL
);

-- Хроника переписки: эпизоды внутри дня, разделённые паузой.
CREATE TABLE IF NOT EXISTS tg_episodes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    chat        TEXT    NOT NULL,
    started_at  TEXT    NOT NULL,          -- ISO UTC
    ended_at    TEXT    NOT NULL,
    part        TEXT    NOT NULL,          -- утром | днём | вечером | ночью
    summary     TEXT    NOT NULL,
    messages    INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT    NOT NULL,
    UNIQUE (chat, started_at)
);

-- Факты из переписки, ждущие решения владельца: pending | accepted | rejected.
CREATE TABLE IF NOT EXISTS tg_questions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    chat        TEXT    NOT NULL,
    who         TEXT    NOT NULL DEFAULT '',
    fact        TEXT    NOT NULL,
    quote       TEXT    NOT NULL,
    episode_id  INTEGER,
    status      TEXT    NOT NULL DEFAULT 'pending',
    created_at  TEXT    NOT NULL,
    decided_at  TEXT,
    UNIQUE (chat, fact)
);

CREATE INDEX IF NOT EXISTS idx_tg_questions_status ON tg_questions(status, id);

-- Докуда разобрана переписка. resume_from — первое сообщение последнего эпизода:
-- он мог продолжиться, поэтому следующий разбор перечитывает его вместе с новым.
CREATE TABLE IF NOT EXISTS tg_parse_state (
    chat         TEXT    PRIMARY KEY,
    resume_from  INTEGER NOT NULL,
    last_seen    INTEGER NOT NULL,
    updated_at   TEXT    NOT NULL
);

-- ---------------------------------------------------------------- календарь
-- События. uid — как в iCalendar: по нему повторный импорт обновляет, а не дублирует.
CREATE TABLE IF NOT EXISTS calendar_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    uid        TEXT    NOT NULL UNIQUE,
    user_id    TEXT    NOT NULL DEFAULT 'local',
    title      TEXT    NOT NULL,
    starts_at  TEXT    NOT NULL,          -- ISO UTC; у события на весь день — местная полночь
    ends_at    TEXT    NOT NULL,
    all_day    INTEGER NOT NULL DEFAULT 0,
    location   TEXT    NOT NULL DEFAULT '',
    source     TEXT    NOT NULL DEFAULT 'cli',
    chat_id    TEXT,
    origin     TEXT    NOT NULL DEFAULT 'local',   -- local | import | sync
    job_id     INTEGER,                   -- напоминание в jobs
    created_at TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_calendar_user_start ON calendar_events(user_id, starts_at);

-- Первое сообщение нового чата до решения владельца.
CREATE TABLE IF NOT EXISTS tg_pending_replies (
    chat    TEXT PRIMARY KEY,
    message TEXT NOT NULL
);

-- Встречи, предложенные при разборе хроники. Событие создаётся после решения владельца.
CREATE TABLE IF NOT EXISTS tg_meeting_proposals (
    episode_id INTEGER PRIMARY KEY,
    uid        TEXT NOT NULL UNIQUE,
    title      TEXT NOT NULL,
    starts_at  TEXT NOT NULL,
    ends_at    TEXT NOT NULL,
    all_day    INTEGER NOT NULL,
    status     TEXT NOT NULL DEFAULT 'pending'
);

-- Последняя общая версия события для синхронизации CalDAV.
CREATE TABLE IF NOT EXISTS calendar_sync_state (
    backend     TEXT NOT NULL,
    user_id     TEXT NOT NULL,
    uid         TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    PRIMARY KEY (backend, user_id, uid)
);

-- ------------------------------------------------- «<3 Amelia» в личном аккаунте
-- Кому владелец разрешил вызывать Амелию в переписке с ним (id пользователя).
CREATE TABLE IF NOT EXISTS tg_summon_grants (
    user_id    TEXT PRIMARY KEY,
    title      TEXT NOT NULL DEFAULT '',
    granted_at TEXT NOT NULL
);

-- Настройки чата: группа разрешена для вызова; скрытый режим — без подписи.
CREATE TABLE IF NOT EXISTS tg_summon_chats (
    chat          TEXT    PRIMARY KEY,
    group_allowed INTEGER NOT NULL DEFAULT 0,
    hidden        INTEGER NOT NULL DEFAULT 0,
    updated_at    TEXT    NOT NULL
);

-- Сообщения, написанные Амелией: реплай на них продолжает разговор с ней.
CREATE TABLE IF NOT EXISTS tg_summon_messages (
    chat       TEXT    NOT NULL,
    message_id INTEGER NOT NULL,
    sent_at    TEXT    NOT NULL,
    PRIMARY KEY (chat, message_id)
);

-- Вопросы Амелии владельцу, когда она сама не знает ответа собеседнику.
CREATE TABLE IF NOT EXISTS tg_owner_questions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    chat        TEXT    NOT NULL,
    message_id  INTEGER NOT NULL DEFAULT 0,   -- сообщение собеседника: ответ придёт реплаем на него
    who         TEXT    NOT NULL DEFAULT '',
    quote       TEXT    NOT NULL DEFAULT '',
    question    TEXT    NOT NULL,
    status      TEXT    NOT NULL DEFAULT 'pending',   -- pending | answered
    answer      TEXT,
    created_at  TEXT    NOT NULL,
    answered_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_tg_owner_questions_chat ON tg_owner_questions(chat, status);
