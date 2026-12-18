"""OpenAI-compatible LLM client."""

from __future__ import annotations

from pathlib import Path

from openai import OpenAI

from invest_helper.config import Settings
from invest_helper.models import PortfolioSnapshot
from invest_helper.prompts import load_system_prompt


def build_user_message(
    user_prompt: str,
    snapshot: PortfolioSnapshot,
    template_instruction: str | None = None,
    extra_context: str | None = None,
) -> str:
    snapshot_json = snapshot.model_dump_json(indent=2)
    parts = [f"Запрос пользователя:\n{user_prompt.strip()}"]
    if template_instruction:
        parts.append(f"Инструкция по формату этого запуска:\n{template_instruction}")
    if extra_context:
        parts.append(f"Контекст прошлого отчёта:\n{extra_context}")
    parts.append(
        "Снимок портфеля (JSON, источник котировок — MOEX ISS):\n"
        f"```json\n{snapshot_json}\n```"
    )
    return "\n\n".join(parts)


def generate_recommendations(
    settings: Settings,
    user_prompt: str,
    snapshot: PortfolioSnapshot,
    system_prompt_path: Path | str | None = None,
    template_instruction: str | None = None,
    extra_context: str | None = None,
) -> str:
    if not settings.llm_configured():
        raise RuntimeError(
            "LLM не настроен. Заполните OPENAI_API_KEY и OPENAI_MODEL в .env "
            "(см. .env.example)."
        )

    path = system_prompt_path or (settings.system_prompt_path.strip() or None)
    system_prompt = load_system_prompt(path)

    client = OpenAI(
        api_key=settings.openai_api_key,
        base_url=settings.openai_base_url,
        timeout=settings.openai_timeout_seconds,
    )

    response = client.chat.completions.create(
        model=settings.openai_model,
        messages=[
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": build_user_message(
                    user_prompt,
                    snapshot,
                    template_instruction=template_instruction,
                    extra_context=extra_context,
                ),
            },
        ],
        temperature=0.3,
    )

    content = response.choices[0].message.content
    if not content:
        raise RuntimeError("LLM вернул пустой ответ")
    return content.strip()
