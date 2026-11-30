"""Однократный вход в личный аккаунт: python -m amelia.clients.personal.login

Telegram присылает код в приложение, его нужно ввести руками. Под systemd
это невозможно, поэтому сессия создаётся заранее и дальше служба только
переподключается к ней. Файл сессии — это ключ от аккаунта: храните как пароль.

Вход идёт по шагам, а не через client.start(): так видно, куда Telegram
отправил код, и можно запросить его повторно другим способом.
"""

from __future__ import annotations

import asyncio
import getpass
from typing import Callable

from ...config import Config
from .userbot import INSTALL_HINT

MAX_CODE_ATTEMPTS = 5

# Куда Telegram отправил код — по имени типа auth.SentCodeType*.
DELIVERY = {
    "SentCodeTypeApp": "в приложение Telegram: чат «Telegram» (с синей галочкой) на устройстве, "
                       "где этот аккаунт уже открыт. SMS при этом не приходит",
    "SentCodeTypeSms": "по SMS",
    "SentCodeTypeCall": "голосовым звонком",
    "SentCodeTypeFlashCall": "сбросом звонка: код — последние цифры номера звонящего",
    "SentCodeTypeMissedCall": "сбросом звонка: код — последние цифры номера звонящего",
    "SentCodeTypeFragmentSms": "через Fragment (номер куплен на fragment.com)",
    "SentCodeTypeFirebaseSms": "по SMS (через Firebase)",
    "SentCodeTypeEmailCode": "на почту, привязанную к аккаунту",
    "SentCodeTypeSetUpEmailRequired": "никуда: Telegram требует сначала привязать почту в "
                                      "официальном приложении",
}


def describe_delivery(code_type) -> str:
    name = type(code_type).__name__ if code_type is not None else ""
    return DELIVERY.get(name, f"способом {name or 'неизвестно'}")


async def login(config: Config, ask: Callable[[str], str] = input,
                ask_secret: Callable[[str], str] = getpass.getpass) -> None:
    try:
        from telethon import TelegramClient, errors
    except ImportError as exc:
        raise SystemExit(INSTALL_HINT) from exc
    if not config.tg_api_id or not config.tg_api_hash:
        raise SystemExit("Не заданы AMELIA_TG_API_ID и AMELIA_TG_API_HASH (my.telegram.org)")
    config.tg_session_path.parent.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(str(config.tg_session_path), config.tg_api_id, config.tg_api_hash)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            await _sign_in(client, errors, ask, ask_secret)
        me = await client.get_me()
        print(f"Сессия сохранена: {config.tg_session_path}.session, аккаунт id={me.id}")
    finally:
        await client.disconnect()


async def _sign_in(client, errors, ask, ask_secret) -> None:
    phone = ask("Номер телефона в международном формате (+7…): ").strip()
    try:
        sent = await client.send_code_request(phone)
    except errors.FloodWaitError as exc:
        raise SystemExit(f"Telegram просит подождать {exc.seconds} с перед новым кодом "
                         "(слишком много попыток). Повторите позже.") from exc
    except errors.PhoneNumberInvalidError as exc:
        raise SystemExit("Telegram не принял номер. Формат: +79991234567.") from exc
    except errors.PhoneNumberBannedError as exc:
        raise SystemExit("Этот номер заблокирован в Telegram.") from exc
    except errors.ApiIdInvalidError as exc:
        raise SystemExit("Неверные AMELIA_TG_API_ID / AMELIA_TG_API_HASH (my.telegram.org).") from exc
    _explain(sent)

    for _ in range(MAX_CODE_ATTEMPTS):
        code = ask("Код (пусто — отправить заново другим способом): ").strip()
        if not code:
            try:
                sent = await client.send_code_request(phone)   # повтор = auth.resendCode
            except errors.FloodWaitError as exc:
                print(f"Повторно можно через {exc.seconds} с.")
                continue
            _explain(sent)
            continue
        try:
            await client.sign_in(phone, code)
            return
        except errors.SessionPasswordNeededError:
            await client.sign_in(password=ask_secret("Пароль двухэтапной проверки: "))
            return
        except errors.PhoneCodeInvalidError:
            print("Код неверный, попробуйте ещё раз.")
        except errors.PhoneCodeExpiredError:
            print("Код истёк — оставьте поле пустым, чтобы получить новый.")
    raise SystemExit("Слишком много неудачных попыток ввода кода.")


def _explain(sent) -> None:
    print(f"Код отправлен {describe_delivery(getattr(sent, 'type', None))}.")
    next_type = getattr(sent, "next_type", None)
    if next_type is not None:
        timeout = getattr(sent, "timeout", None)
        wait = f" через {timeout} с" if timeout else ""
        print(f"Не пришёл — нажмите Enter{wait}, и Telegram пришлёт его {describe_delivery(next_type)}.")


def main() -> None:
    asyncio.run(login(Config.load()))


if __name__ == "__main__":
    main()
