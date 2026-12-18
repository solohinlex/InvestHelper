"""Report scheduling, discovery and comparison."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
import re

from invest_helper.models import PortfolioSnapshot

KIND_MONTHLY = "monthly"
KIND_QUARTERLY = "quarterly"
KIND_ANNUAL = "annual"

KIND_TITLES = {
    KIND_MONTHLY: "Месячный отчёт",
    KIND_QUARTERLY: "Квартальный отчёт",
    KIND_ANNUAL: "Годовой отчёт",
}
KIND_SLUGS = {
    KIND_MONTHLY: "Месячный-отчёт",
    KIND_QUARTERLY: "Квартальный-отчёт",
    KIND_ANNUAL: "Годовой-отчёт",
}

_ROMAN = {1: "I", 2: "II", 3: "III", 4: "IV"}
_CYCLE_MARKERS = ("очередной отчет",)
_REWRITE_MARKERS = (
    "перепиши",
    "переписать",
    "переделай",
    "переделать",
    "заново",
    "еще раз",
)
_UNSUPPORTED = {
    "daily": ("ежедневн", "дневной", "daily"),
    "weekly": ("еженедель", "weekly", "за неделю", "недельн"),
    "halfyear": ("полгода", "полугодов", "half-year", "half year"),
}
_METADATA = re.compile(r"^-\s*отчет:\s*(.+)$", re.MULTILINE)
_KEY_RATE_PATTERN = re.compile(r"^-\s*Ключевая ставка:\s*(.+)$", re.MULTILINE)
_KEY_RATE_ANY = re.compile(r"Ключевая ставка:\s*([^.\n]+)", re.IGNORECASE)


@dataclass(frozen=True)
class ReportPlan:
    when: datetime
    kinds: tuple[str, ...]
    quarter_label: str
    year_label: str

    def header_for(self, kind: str) -> str:
        if kind == KIND_QUARTERLY:
            return f"квартальный ({self.quarter_label})"
        if kind == KIND_ANNUAL:
            return f"годовой ({self.year_label})"
        return "месячный"

    def instruction(self, kind: str) -> str:
        base = (
            "Сформируй только один блок отчёта. Не пиши остальные блоки — "
            "их наличие и запись проверяет CLI."
        )
        if kind == KIND_QUARTERLY:
            return (
                f"Сейчас нужен только квартальный блок (шаблон Б) "
                f"за {self.quarter_label}. {base} "
                "Начни ответ с заголовка «# Квартальный отчёт»."
            )
        if kind == KIND_ANNUAL:
            return (
                f"Сейчас нужен только годовой блок (шаблон В) "
                f"за {self.year_label} год. {base} "
                "Начни ответ с заголовка «# Годовой отчёт»."
            )
        return (
            "Сейчас нужен только месячный блок (шаблон А). "
            f"{base} Начни ответ с заголовка «# Месячный отчёт»."
        )


@dataclass(frozen=True)
class ReportIntent:
    kinds: tuple[str, ...]
    rewrite: bool
    unsupported: str | None = None

    @property
    def is_report(self) -> bool:
        return bool(self.kinds)


def build_report_plan(when: datetime | None = None) -> ReportPlan:
    """Return the report types due for the current month."""
    when = when or datetime.now()
    month = when.month
    if month <= 3:
        quarter_number, quarter_year = 4, when.year - 1
    elif month <= 6:
        quarter_number, quarter_year = 1, when.year
    elif month <= 9:
        quarter_number, quarter_year = 2, when.year
    else:
        quarter_number, quarter_year = 3, when.year

    kinds = [KIND_MONTHLY]
    if month in (1, 4, 7, 10):
        kinds.append(KIND_QUARTERLY)
        if month == 1:
            kinds.append(KIND_ANNUAL)

    return ReportPlan(
        when=when,
        kinds=tuple(kinds),
        quarter_label=f"{_ROMAN[quarter_number]} квартал {quarter_year}",
        year_label=str(when.year - 1),
    )


def detect_report_intent(prompt: str, plan: ReportPlan) -> ReportIntent:
    """Classify a user prompt into report types, rewrite and unsupported cases."""
    text = _normalize(prompt)
    report_word = "отчет" in text
    if report_word:
        for label, markers in _UNSUPPORTED.items():
            if any(marker in text for marker in markers):
                return ReportIntent(kinds=(), rewrite=False, unsupported=label)

    rewrite = any(marker in text for marker in _REWRITE_MARKERS)
    explicit: str | None = None
    if "квартальн" in text and (report_word or rewrite):
        explicit = KIND_QUARTERLY
    elif "годов" in text and (report_word or rewrite):
        explicit = KIND_ANNUAL
    elif "месячн" in text and (report_word or rewrite):
        explicit = KIND_MONTHLY

    if explicit is not None:
        kinds = (explicit,)
    elif rewrite or any(marker in text for marker in _CYCLE_MARKERS):
        kinds = plan.kinds
    else:
        kinds = ()

    return ReportIntent(kinds=kinds, rewrite=rewrite)


def find_existing_reports(reports_dir: Path | str, when: datetime) -> dict[str, Path]:
    """Find the latest monthly/quarterly/annual report for the given month."""
    directory = Path(reports_dir)
    if not directory.is_dir():
        return {}

    prefix = when.strftime("%Y-%m")
    found: dict[str, Path] = {}
    for path in sorted(directory.glob(f"{prefix}-*.md"), reverse=True):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for kind in classify_report(text, path.name):
            found.setdefault(kind, path)
    return found


def find_previous_monthly_report(
    reports_dir: Path | str,
    when: datetime,
) -> Path | None:
    """Find the latest monthly report from the month before ``when``."""
    directory = Path(reports_dir)
    if not directory.is_dir():
        return None

    previous_month = when.replace(day=1) - timedelta(days=1)
    prefix = previous_month.strftime("%Y-%m")
    for path in sorted(directory.glob(f"{prefix}-*.md"), reverse=True):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if KIND_MONTHLY in classify_report(text, path.name):
            return path
    return None


def build_previous_report_context(path: Path) -> str:
    """Compact previous-report facts for the LLM, without the full file."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return f"Прошлый месячный отчёт: {path} (не удалось прочитать)."

    lines = [f"Прошлый месячный отчёт: {path}"]
    key_rate = _KEY_RATE_PATTERN.search(text) or _KEY_RATE_ANY.search(text)
    if key_rate:
        lines.append(f"Ключевая ставка в нём: {key_rate.group(1).strip()}")
    else:
        lines.append("Ключевая ставка в прошлом отчёте: не найдена")

    summary = parse_report_summary(text)
    for key, label in (("total", "Итого"), ("pnl", "P&L")):
        value = summary.values.get(key)
        if value is not None:
            lines.append(f"{label}: {_money(value)}")
    lines.append(
        "Сравнивай текущие значения с этим отчётом. "
        "Чего нет в этих данных — не выдумывай."
    )
    return "\n".join(lines)


def classify_report(text: str, name: str) -> set[str]:
    """Return report kinds inferred from metadata, filename or first heading."""
    normalized_name = _normalize(name)
    if _is_unsupported_name(normalized_name):
        return set()

    head = _normalize(text[:4000])
    metadata = _METADATA.search(head)
    if metadata:
        source = metadata.group(1)
    else:
        source = f"{normalized_name} {_normalize(_first_heading(text))}"

    if any(marker in source for marker in ("ежедневн", "дневной", "еженедель", "weekly")):
        return set()

    kinds: set[str] = set()
    if "месячн" in source:
        kinds.add(KIND_MONTHLY)
    if "квартальн" in source:
        kinds.add(KIND_QUARTERLY)
    if "годов" in source:
        kinds.add(KIND_ANNUAL)
    return kinds


@dataclass(frozen=True)
class ReportSummary:
    values: dict[str, float] = field(default_factory=dict)
    positions: dict[str, float] = field(default_factory=dict)


_SUMMARY_PATTERNS = {
    "total": re.compile(r"^-\s*Итого:\s*\*\*(.+?)\*\*", re.MULTILINE),
    "cash": re.compile(r"^-\s*Кэш:\s*\*\*(.+?)\*\*", re.MULTILINE),
    "positions_value": re.compile(
        r"^-\s*Стоимость позиций:\s*\*\*(.+?)\*\*", re.MULTILINE
    ),
    "cost": re.compile(r"^-\s*Себестоимость позиций:\s*\*\*(.+?)\*\*", re.MULTILINE),
    "pnl": re.compile(r"^-\s*P&L:\s*\*\*(.+?)\*\*", re.MULTILINE),
}


def parse_report_summary(text: str) -> ReportSummary:
    values: dict[str, float] = {}
    for key, pattern in _SUMMARY_PATTERNS.items():
        match = pattern.search(text)
        if match is None:
            continue
        number = _parse_number(match.group(1))
        if number is not None:
            values[key] = number
    return ReportSummary(values=values, positions=_parse_positions(text))


def format_comparison(
    summary: ReportSummary,
    snapshot: PortfolioSnapshot,
    source: Path,
) -> str:
    lines = [
        f"Сравнение с отчётом `{source}`:",
        "",
        "| Показатель | В отчёте | Сейчас | Δ |",
        "| --- | ---: | ---: | ---: |",
    ]
    labels = (
        ("total", "Итого", "total_value"),
        ("cash", "Кэш", "cash"),
        ("positions_value", "Стоимость позиций", "positions_value"),
        ("cost", "Себестоимость", "total_cost"),
        ("pnl", "P&L", "total_pnl"),
    )
    for key, label, attribute in labels:
        old = summary.values.get(key)
        new = float(getattr(snapshot, attribute))
        lines.append(
            f"| {label} | {_money(old)} | {_money(new)} | {_money_delta(old, new)} |"
        )

    if not summary.positions:
        lines.extend(
            [
                "",
                "_Таблицу позиций в отчёте разобрать не удалось — "
                "сравнение только по итогам._",
            ]
        )
        return "\n".join(lines)

    lines.extend(
        [
            "",
            "| Тикер | В отчёте | Сейчас | Δ |",
            "| --- | ---: | ---: | ---: |",
        ]
    )
    current = {position.ticker: position.value for position in snapshot.positions}
    tickers = sorted(
        set(summary.positions) | set(current),
        key=lambda ticker: (-current.get(ticker, 0.0), ticker),
    )
    for ticker in tickers:
        old = summary.positions.get(ticker)
        new = current.get(ticker)
        lines.append(
            f"| {ticker} | {_money(old)} | {_money(new)} | {_money_delta(old, new)} |"
        )

    added = sorted(set(current) - set(summary.positions))
    removed = sorted(set(summary.positions) - set(current))
    if added:
        lines.extend(["", "Новые позиции: " + ", ".join(added)])
    if removed:
        lines.extend(["", "Выбывшие позиции: " + ", ".join(removed)])
    return "\n".join(lines)


def _parse_positions(text: str) -> dict[str, float]:
    positions: dict[str, float] = {}
    ticker_index: int | None = None
    value_index: int | None = None
    in_table = False

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            if in_table:
                break
            continue

        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if not in_table:
            lowered = [cell.casefold() for cell in cells]
            if "тикер" in lowered and any(
                cell.startswith("стоимость") for cell in lowered
            ):
                ticker_index = lowered.index("тикер")
                value_index = next(
                    index
                    for index, cell in enumerate(lowered)
                    if cell.startswith("стоимость")
                )
                in_table = True
            continue

        if ticker_index is None or value_index is None:
            continue
        if all(set(cell) <= {"-", ":", " "} for cell in cells):
            continue
        if max(ticker_index, value_index) >= len(cells):
            continue

        ticker = cells[ticker_index].strip().upper()
        if not re.fullmatch(r"[A-ZА-Я0-9._\-]+", ticker):
            continue
        value = _parse_number(cells[value_index])
        if value is not None:
            positions[ticker] = value

    return positions


def _parse_number(value: str) -> float | None:
    text = value.strip().replace("\u00a0", "").replace(" ", "")
    text = (
        text.replace("₽", "")
        .replace("%", "")
        .replace("−", "-")
        .replace("–", "-")
    )
    if not text or text in {"—", "-", "n/a"}:
        return None

    negative = text.startswith("-")
    text = text.lstrip("+-")
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        parts = text.split(",")
        if len(parts) > 2 and all(len(part) == 3 for part in parts[1:]):
            text = "".join(parts)
        elif len(parts) == 2 and len(parts[1]) == 3 and parts[0] != "0":
            text = "".join(parts)
        else:
            text = text.replace(",", ".")

    try:
        number = float(text)
    except ValueError:
        return None
    return -number if negative else number


def _money(value: float | None) -> str:
    return "—" if value is None else f"{value:,.2f}"


def _money_delta(old: float | None, new: float | None) -> str:
    if old is None or new is None:
        return "—"
    delta = round(new - old, 2)
    if delta == 0:
        return "0.00"
    return f"{delta:+,.2f}"


def _normalize(text: str) -> str:
    return text.casefold().replace("ё", "е")


def _first_heading(text: str) -> str:
    for line in text.splitlines():
        candidate = line.lstrip("\ufeff")
        if candidate.startswith("# "):
            return candidate
    return ""


def _is_unsupported_name(name: str) -> bool:
    return any(
        marker in name
        for marker in ("ежедневн", "дневной", "еженедель", "weekly", "недел")
    )
