"""Typer CLI entrypoints."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import typer
from rich.console import Console
from rich.markdown import Markdown
from rich.table import Table

from invest_helper import __version__
from invest_helper.analytics import build_snapshot, format_snapshot_markdown
from invest_helper.config import Settings, get_settings
from invest_helper.llm import generate_recommendations
from invest_helper.macro import MacroError, MacroInflation, MacroRate, fetch_macro
from invest_helper.models import Inflation, KeyRate, PortfolioSnapshot
from invest_helper.moex import MoexClient, MoexError
from invest_helper.portfolio import load_portfolio, update_macro
from invest_helper.prompts import format_prompt_files, resolve_prompt_files
from invest_helper.report_plan import (
    KIND_ANNUAL,
    KIND_MONTHLY,
    KIND_QUARTERLY,
    KIND_TITLES,
    ReportIntent,
    ReportPlan,
    build_previous_report_context,
    build_report_plan,
    detect_report_intent,
    find_existing_reports,
    find_previous_monthly_report,
    format_comparison,
    parse_report_summary,
)
from invest_helper.reports import (
    DEFAULT_REPORTS_DIR,
    build_report_markdown,
    save_report,
)
from invest_helper.tinvest import TinvestError, sync_holdings

app = typer.Typer(
    name="invest-helper",
    help="Анализ российского портфеля (MOEX) + рекомендации через OpenAI-compatible LLM.",
    no_args_is_help=True,
)
console = Console()
err_console = Console(stderr=True)


@app.callback()
def main() -> None:
    """InvestHelper CLI."""


@app.command("analyze")
def analyze(
    portfolio: Path = typer.Option(
        ...,
        "--portfolio",
        "-p",
        exists=True,
        dir_okay=False,
        readable=True,
        help="Путь к portfolio.yaml / .json",
    ),
    prompt: str = typer.Option(
        ...,
        "--prompt",
        "-m",
        help="Текстовый запрос к модели (рекомендации)",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Показать снимок без вызова LLM; для отчётных запросов файлы не создаются",
    ),
    system_prompt: Path | None = typer.Option(
        None,
        "--system-prompt",
        "-s",
        exists=True,
        dir_okay=True,
        file_okay=True,
        readable=True,
        help="Файл или каталог промптов. По умолчанию все .md/.txt из prompts/",
    ),
    reports_dir: Path = typer.Option(
        DEFAULT_REPORTS_DIR,
        "--reports-dir",
        "-o",
        file_okay=False,
        help="Каталог для markdown-отчётов",
    ),
) -> None:
    """Загрузить портфель, подтянуть котировки MOEX и получить рекомендации."""
    settings = get_settings()
    now = datetime.now()
    plan = build_report_plan(now)
    intent = detect_report_intent(prompt, plan)

    if intent.unsupported:
        console.print(_unsupported_message())
        raise typer.Exit(code=0)

    if intent.is_report:
        _sync_before_report(portfolio, settings, dry_run=dry_run)

    try:
        loaded = load_portfolio(portfolio)
    except Exception as exc:  # noqa: BLE001 — CLI boundary
        err_console.print(f"[red]Ошибка портфеля:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if not loaded.positions and loaded.cash <= 0:
        err_console.print("[red]Портфель пуст: нет позиций и кэша.[/red]")
        raise typer.Exit(code=1)

    try:
        with MoexClient(
            timeout=settings.moex_timeout_seconds,
            ca_bundle=settings.moex_ca_bundle.strip() or None,
        ) as moex:
            quotes, missing = (
                moex.fetch_quotes(loaded.positions) if loaded.positions else ({}, [])
            )
        snapshot = build_snapshot(loaded, quotes, missing_quotes=missing)
    except MoexError as exc:
        err_console.print(f"[red]MOEX:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    except Exception as exc:  # noqa: BLE001
        err_console.print(f"[red]Ошибка котировок:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    snapshot_md = format_snapshot_markdown(snapshot)

    if not intent.is_report:
        _save_free_report(
            settings,
            prompt=prompt,
            snapshot=snapshot,
            snapshot_md=snapshot_md,
            system_prompt=system_prompt,
            dry_run=dry_run,
            reports_dir=reports_dir,
            now=now,
        )
        return

    existing = find_existing_reports(reports_dir, now)
    to_generate = [
        kind for kind in intent.kinds if intent.rewrite or kind not in existing
    ]
    _render_report_status(plan, intent, existing)

    comparison_path = _comparison_path(intent, existing)
    if comparison_path is not None:
        _print_comparison(comparison_path, snapshot)

    if not to_generate:
        console.print("[green]Все обязательные отчёты за месяц уже есть.[/green]")
        return

    if dry_run:
        console.print("[dim]--dry-run: файлы не создаются[/dim]")
        console.print(Markdown(snapshot_md))
        return

    previous_context: str | None = None
    if KIND_MONTHLY in to_generate:
        previous_report = find_previous_monthly_report(reports_dir, now)
        if previous_report is not None:
            previous_context = build_previous_report_context(previous_report)
        else:
            previous_context = (
                "Прошлый месячный отчёт не найден. "
                "Не утверждай, что ставка не изменилась, если этого нет в снимке."
            )

    responses: dict[str, str] = {}
    for kind in to_generate:
        console.print(f"[dim]Генерация: {KIND_TITLES[kind]}…[/dim]")
        try:
            responses[kind] = _generate_report_text(
                settings,
                prompt=prompt,
                snapshot=snapshot,
                system_prompt=system_prompt,
                plan=plan,
                kind=kind,
                extra_context=previous_context if kind == KIND_MONTHLY else None,
            )
        except Exception as exc:  # noqa: BLE001
            err_console.print(f"[red]LLM ({KIND_TITLES[kind]}):[/red] {exc}")
            raise typer.Exit(code=1) from exc

    for kind in to_generate:
        rewritten_at = now if intent.rewrite and kind in existing else None
        report_md = build_report_markdown(
            prompt=prompt,
            snapshot_md=snapshot_md,
            recommendations=responses[kind],
            created=now,
            kind=kind,
            plan=plan,
            rewritten_at=rewritten_at,
        )
        overwrite = existing.get(kind) if intent.rewrite else None
        try:
            saved = save_report(
                report_md,
                prompt=prompt,
                reports_dir=reports_dir,
                created=now,
                kind=kind,
                overwrite=overwrite,
            )
        except OSError as exc:
            err_console.print(f"[red]Не удалось сохранить отчёт:[/red] {exc}")
            raise typer.Exit(code=1) from exc
        console.print(f"Отчёт сохранён: [bold]{saved}[/bold]")


def _sync_before_report(
    portfolio: Path,
    settings: Settings,
    *,
    dry_run: bool,
) -> None:
    if dry_run:
        console.print("[dim]--dry-run: синхронизация T-Invest пропущена[/dim]")
        return

    console.print("[dim]Отчёт: синхронизация портфеля…[/dim]")
    try:
        result = sync_holdings(
            portfolio,
            token=settings.tinvest_token,
            url=settings.tinvest_mcp_url,
            timeout=settings.tinvest_timeout_seconds,
        )
    except TinvestError as exc:
        err_console.print(f"[red]T-Invest:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    except OSError as exc:
        err_console.print(f"[red]Не удалось записать портфель:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    console.print(
        f"[dim]Синхронизировано счетов: {len(result.account_ids)}, "
        f"позиций: {len(result.tickers)}[/dim]"
    )


def _save_free_report(
    settings: Settings,
    *,
    prompt: str,
    snapshot: PortfolioSnapshot,
    snapshot_md: str,
    system_prompt: Path | None,
    dry_run: bool,
    reports_dir: Path,
    now: datetime,
) -> None:
    recommendations: str | None = None
    if dry_run:
        console.print("[dim]--dry-run: LLM не вызывался[/dim]")
    else:
        console.print("[dim]Снимок готов, запрос к модели…[/dim]")
        try:
            recommendations = generate_recommendations(
                settings,
                prompt,
                snapshot,
                system_prompt_path=system_prompt,
            )
        except Exception as exc:  # noqa: BLE001
            err_console.print(f"[red]LLM:[/red] {exc}")
            raise typer.Exit(code=1) from exc

    report_md = build_report_markdown(
        prompt=prompt,
        snapshot_md=snapshot_md,
        recommendations=recommendations,
        created=now,
    )
    try:
        saved = save_report(
            report_md,
            prompt=prompt,
            reports_dir=reports_dir,
            created=now,
        )
    except OSError as exc:
        err_console.print(f"[red]Не удалось сохранить отчёт:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    console.print(f"Отчёт сохранён: [bold]{saved}[/bold]")


def _render_report_status(
    plan: ReportPlan,
    intent: ReportIntent,
    existing: dict[str, Path],
) -> None:
    table = Table(title=f"План отчёта на {plan.when.strftime('%m.%Y')}")
    table.add_column("Тип")
    table.add_column("Статус")
    table.add_column("Файл")
    for kind in intent.kinds:
        if kind in existing:
            status = "переписать" if intent.rewrite else "есть"
            filename = str(existing[kind])
        else:
            status = "создать"
            filename = "—"
        table.add_row(KIND_TITLES[kind], status, filename)
    console.print(table)


def _comparison_path(
    intent: ReportIntent,
    existing: dict[str, Path],
) -> Path | None:
    for kind in (KIND_MONTHLY, KIND_QUARTERLY, KIND_ANNUAL):
        if kind in intent.kinds and kind in existing:
            return existing[kind]
    return None


def _print_comparison(path: Path, snapshot: PortfolioSnapshot) -> None:
    try:
        summary = parse_report_summary(path.read_text(encoding="utf-8"))
    except OSError as exc:
        err_console.print(f"[yellow]Не удалось прочитать отчёт {path}: {exc}[/yellow]")
        return
    if not summary.values and not summary.positions:
        console.print(f"[yellow]Не удалось разобрать отчёт {path}[/yellow]")
        return
    console.print()
    console.print(Markdown(format_comparison(summary, snapshot, path)))


def _generate_report_text(
    settings: Settings,
    *,
    prompt: str,
    snapshot: PortfolioSnapshot,
    system_prompt: Path | None,
    plan: ReportPlan,
    kind: str,
    extra_context: str | None = None,
) -> str:
    instruction = plan.instruction(kind)
    text = generate_recommendations(
        settings,
        prompt,
        snapshot,
        system_prompt_path=system_prompt,
        template_instruction=instruction,
        extra_context=extra_context,
    )
    if _has_required_block(text, kind):
        return text

    console.print(f"[yellow]В ответе нет блока «{KIND_TITLES[kind]}», повтор…[/yellow]")
    text = generate_recommendations(
        settings,
        prompt,
        snapshot,
        system_prompt_path=system_prompt,
        template_instruction=(
            f"{instruction} Обязательно начни ответ с заголовка "
            f"«# {KIND_TITLES[kind]}»."
        ),
        extra_context=extra_context,
    )
    if not _has_required_block(text, kind):
        raise RuntimeError(f"LLM не сформировал блок «{KIND_TITLES[kind]}»")
    return text


def _has_required_block(text: str, kind: str) -> bool:
    if kind == KIND_MONTHLY:
        return True
    marker = "квартальн" if kind == KIND_QUARTERLY else "годов"
    for line in text.splitlines():
        stripped = line.lstrip()
        if not stripped.startswith("#"):
            continue
        if marker in stripped.casefold().replace("ё", "е"):
            return True
    return False


def _unsupported_message() -> str:
    return (
        "Ежедневные, еженедельные и полугодовые отчёты не предусмотрены. "
        "Очередной отчёт делается по фразе «сделай очередной отчет»: раз в месяц; "
        "в январе, апреле, июле и октябре вместе с квартальным, "
        "в январе ещё и годовой."
    )


@app.command("doctor")
def doctor() -> None:
    """Проверить версию, .env и доступность MOEX ISS."""
    settings = get_settings()

    table = Table(title="InvestHelper doctor")
    table.add_column("Проверка")
    table.add_column("Статус")

    table.add_row("Версия", __version__)
    table.add_row(
        "OPENAI_API_KEY",
        "задан" if settings.openai_api_key.strip() else "[yellow]не задан[/yellow]",
    )
    table.add_row("OPENAI_BASE_URL", settings.openai_base_url or "—")
    table.add_row(
        "OPENAI_MODEL",
        settings.openai_model or "[yellow]не задан[/yellow]",
    )
    table.add_row(
        "LLM готов",
        "[green]да[/green]" if settings.llm_configured() else "[yellow]нет[/yellow]",
    )

    try:
        prompt_files = resolve_prompt_files(settings.system_prompt_path.strip() or None)
        prompt_status = f"[green]ok[/green] ({format_prompt_files(prompt_files)})"
    except Exception as exc:  # noqa: BLE001
        prompt_status = f"[red]ошибка[/red] ({exc})"
    table.add_row("System prompt", prompt_status)

    moex_status = "[green]ok[/green]"
    try:
        with MoexClient(
            timeout=settings.moex_timeout_seconds,
            ca_bundle=settings.moex_ca_bundle.strip() or None,
        ) as moex:
            quote = moex.fetch_quote("SBER", "TQBR")
        moex_status = f"[green]ok[/green] (SBER={quote.last_price})"
    except Exception as exc:  # noqa: BLE001
        moex_status = f"[red]ошибка[/red] ({exc})"

    table.add_row("MOEX ISS", moex_status)
    console.print(table)


@app.command("sync")
def sync(
    portfolio: Path = typer.Option(
        Path("portfolio.yaml"),
        "--portfolio",
        "-p",
        exists=True,
        dir_okay=False,
        readable=True,
        writable=True,
        help="Файл портфеля: обновить cash и positions со счёта Т-Инвестиций",
    ),
) -> None:
    """Записать в файл портфеля фактические деньги и позиции со счёта Т-Инвестиций."""
    settings = get_settings()
    try:
        result = sync_holdings(
            portfolio,
            token=settings.tinvest_token,
            url=settings.tinvest_mcp_url,
            timeout=settings.tinvest_timeout_seconds,
        )
    except TinvestError as exc:
        err_console.print(f"[red]T-Invest:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    console.print(
        f"Счета ({len(result.account_ids)}): [bold]{', '.join(result.account_ids)}[/bold]"
    )
    console.print(f"Кэш: {result.cash:g} ₽")
    if result.tickers:
        console.print(f"Позиции ({len(result.tickers)}): {', '.join(result.tickers)}")
    else:
        console.print("Позиции: нет")
    if result.skipped:
        console.print("Пропущено: " + "; ".join(result.skipped))
    console.print(f"Файл обновлён: [bold]{portfolio}[/bold]")


@app.command("macro")
def macro(
    portfolio: Path = typer.Option(
        Path("portfolio.yaml"),
        "--portfolio",
        "-p",
        exists=True,
        dir_okay=False,
        readable=True,
        writable=True,
        help="Файл портфеля: обновить key_rate и inflation с сайта ЦБ",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Не спрашивать подтверждение",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Только показать данные, файл не менять",
    ),
) -> None:
    """Получить ключевую ставку и инфляцию с сайта ЦБ и записать их в портфель."""
    settings = get_settings()
    try:
        snapshot = fetch_macro(timeout=settings.moex_timeout_seconds)
    except MacroError as exc:
        err_console.print(f"[red]ЦБ:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    try:
        current = load_portfolio(portfolio)
    except Exception as exc:  # noqa: BLE001 — CLI boundary
        err_console.print(f"[red]Ошибка портфеля:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    new_key_rate = _macro_key_rate(snapshot.key_rate)
    new_inflation = _macro_inflation(snapshot.inflation)

    if (
        new_key_rate is not None
        and current.key_rate
        and current.key_rate.decided_on
        and str(new_key_rate["decided_on"]) < current.key_rate.decided_on
    ):
        console.print(
            "[yellow]В файле более свежее решение ЦБ — key_rate не меняю.[/yellow]"
        )
        new_key_rate = None

    if (
        new_inflation is not None
        and current.inflation
        and current.inflation.measured_on
        and str(new_inflation["measured_on"]) < current.inflation.measured_on
    ):
        console.print(
            "[yellow]В файле более свежий CPI — inflation не меняю.[/yellow]"
        )
        new_inflation = None

    if (
        new_key_rate is not None
        and new_key_rate.get("signal") is None
        and current.key_rate
        and current.key_rate.decided_on == new_key_rate["decided_on"]
    ):
        new_key_rate["signal"] = current.key_rate.signal

    if new_key_rate is not None and current.key_rate:
        same_key_rate = (
            current.key_rate.decided_on == new_key_rate["decided_on"]
            and current.key_rate.percent == new_key_rate["percent"]
            and current.key_rate.direction == new_key_rate["direction"]
            and current.key_rate.signal == new_key_rate.get("signal")
        )
        if same_key_rate:
            new_key_rate = None

    if new_inflation is not None and current.inflation:
        same_inflation = (
            current.inflation.measured_on == new_inflation["measured_on"]
            and current.inflation.percent == new_inflation["percent"]
        )
        if same_inflation:
            new_inflation = None

    _render_macro_table(
        current.key_rate,
        current.inflation,
        snapshot.key_rate,
        snapshot.inflation,
    )
    console.print(
        f"[dim]Источник: cbr.ru, получено {snapshot.fetched_at:%Y-%m-%d %H:%M}[/dim]"
    )
    if snapshot.key_rate and snapshot.key_rate.signal:
        console.print(f"[dim]Сигнал ЦБ: {snapshot.key_rate.signal}[/dim]")

    if new_key_rate is None and new_inflation is None:
        console.print("Обновлять нечего.")
        return
    if dry_run:
        console.print("[dim]--dry-run: файл не изменён[/dim]")
        return
    if not yes and not typer.confirm("Записать в portfolio.yaml?", default=False):
        console.print("Отменено.")
        return

    try:
        update_macro(
            portfolio,
            key_rate=new_key_rate,
            inflation=new_inflation,
        )
    except OSError as exc:
        err_console.print(f"[red]Не удалось записать портфель:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    console.print(f"Обновлено: [bold]{portfolio}[/bold]")


def _macro_key_rate(rate: MacroRate | None) -> dict[str, object] | None:
    if rate is None:
        return None
    return {
        "decided_on": rate.decided_on,
        "percent": rate.percent,
        "direction": rate.direction,
        "signal": rate.signal,
    }


def _macro_inflation(rate: MacroInflation | None) -> dict[str, object] | None:
    if rate is None:
        return None
    return {
        "measured_on": rate.measured_on,
        "percent": rate.percent,
        "source": rate.source,
    }


def _render_macro_table(
    current_key_rate: KeyRate | None,
    current_inflation: Inflation | None,
    new_key_rate: MacroRate | None,
    new_inflation: MacroInflation | None,
) -> None:
    table = Table(title="Данные ЦБ")
    table.add_column("Параметр")
    table.add_column("В файле")
    table.add_column("ЦБ")
    table.add_row(
        "Ключевая ставка",
        _format_current_key_rate(current_key_rate),
        _format_macro_rate(new_key_rate),
    )
    table.add_row(
        "Инфляция",
        _format_current_inflation(current_inflation),
        _format_macro_inflation(new_inflation),
    )
    console.print(table)


def _format_current_key_rate(rate: KeyRate | None) -> str:
    if rate is None or rate.percent is None:
        return "не задано"
    date_text = rate.decided_on or "дата не задана"
    return f"{rate.percent:g}% от {date_text}, {rate.direction}"


def _format_current_inflation(rate: Inflation | None) -> str:
    if rate is None or rate.percent is None:
        return "не задана"
    date_text = rate.measured_on or "дата не задана"
    return f"{rate.percent:g}% на {date_text}"


def _format_macro_rate(rate: MacroRate | None) -> str:
    if rate is None:
        return "—"
    return f"{rate.percent:g}% от {rate.decided_on}, {rate.direction}"


def _format_macro_inflation(rate: MacroInflation | None) -> str:
    if rate is None:
        return "—"
    return f"{rate.percent:g}% на {rate.measured_on}"


def run() -> None:
    app()


if __name__ == "__main__":
    run()
