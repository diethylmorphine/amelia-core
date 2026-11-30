"""Выбор модели в точке вызова и имена ролей для статуса."""

from __future__ import annotations

from ...config import LLM_ROLES


def llm_for(kernel, role: str):
    """Урезанные ядра могут передавать только общий провайдер."""
    resolve = getattr(kernel, "llm_for", None)
    return kernel.llm if resolve is None else resolve(role)


def model_names(config) -> dict[str, str]:
    models = getattr(config, "llm_role_models", {})
    default = getattr(config, "llm_model", "")
    return {role: models.get(role) or default for role in LLM_ROLES}


def model_status(config) -> str:
    return "Модели по ролям: " + ", ".join(
        f"{role}={model}" for role, model in model_names(config).items()
    )


class RoleProvider:
    """Отложенный выбор для компонентов, которым ядро передаёт провайдер при сборке."""

    def __init__(self, kernel, role: str) -> None:
        self._kernel = kernel
        self._role = role

    async def available(self, recheck: bool = False) -> bool:
        provider = self._kernel.llm_for(self._role)
        if recheck:
            return await provider.available(recheck=True)
        return await provider.available()

    async def complete(self, prompt: str, system: str | None = None, on_token=None,
                       language: str | None = None) -> str:
        return await self._kernel.llm_for(self._role).complete(
            prompt, system=system, on_token=on_token, language=language,
        )
