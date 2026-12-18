"""Save analysis reports as timestamped markdown files."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import re

from invest_helper.fsutil import write_text_atomic
from invest_helper.report_plan import KIND_SLUGS, KIND_TITLES, ReportPlan

DEFAULT_REPORTS_DIR = Path("reports")
_UNSAFE = re.compile(r"[^\w\-]+", re.UNICODE)


def slugify(text: str, max_len: int = 48) -> str:
    slug = _UNSAFE.sub("-", text.strip()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    if len(slug) > max_len:
        slug = slug[:max_len].rstrip("-")
    return slug or "report"


def report_filename(
    prompt: str,
    when: datetime | None = None,
    kind: str | None = None,
) -> str:
    stamp = (when or datetime.now()).strftime("%Y-%m-%d_%H%M%S")
    slug = KIND_SLUGS.get(kind) if kind else None
    return f"{stamp}_{slug or slugify(prompt)}.md"


def unique_path(directory: Path, name: str) -> Path:
    candidate = directory / name
    if not candidate.exists():
        return candidate
    stem, suffix = candidate.stem, candidate.suffix
    for index in range(2, 100):
        alt = directory / f"{stem}_{index}{suffix}"
        if not alt.exists():
            return alt
    raise FileExistsError(f"Too many reports with prefix {stem}")


def build_report_markdown(
    *,
    prompt: str,
    snapshot_md: str,
    recommendations: str | None,
    created: datetime | None = None,
    kind: str | None = None,
    plan: ReportPlan | None = None,
    rewritten_at: datetime | None = None,
) -> str:
    created = created or datetime.now()
    title = KIND_TITLES.get(kind, prompt.strip() or "Отчёт")
    lines = [
        f"# {title}",
        "",
        f"- Дата: {created.strftime('%Y-%m-%d %H:%M:%S')}",
    ]
    if kind:
        header = plan.header_for(kind) if plan else KIND_TITLES[kind]
        lines.append(f"- Отчёт: {header}")
    if rewritten_at is not None:
        lines.append(f"- Переписано: {rewritten_at.strftime('%Y-%m-%d %H:%M:%S')}")
    lines.extend(
        [
            f"- Запрос: {prompt.strip()}",
            "",
            snapshot_md.strip(),
            "",
        ]
    )
    if recommendations is not None:
        body = _strip_duplicate_heading(recommendations.strip(), title, kind)
        lines.extend(["## Рекомендации", "", body, ""])
    else:
        lines.extend(["## Рекомендации", "", "_--dry-run: модель не вызывалась._", ""])
    return "\n".join(lines).rstrip() + "\n"


def save_report(
    content: str,
    *,
    prompt: str,
    reports_dir: Path | str = DEFAULT_REPORTS_DIR,
    created: datetime | None = None,
    kind: str | None = None,
    overwrite: Path | str | None = None,
) -> Path:
    if overwrite is not None:
        path = Path(overwrite)
        write_text_atomic(path, content)
        return path

    directory = Path(reports_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = unique_path(directory, report_filename(prompt, created, kind))
    write_text_atomic(path, content)
    return path


def _strip_duplicate_heading(text: str, title: str, kind: str | None) -> str:
    first, separator, rest = text.partition("\n")
    if not first.startswith("# "):
        return text
    heading = first.lstrip("#").strip().casefold().replace("ё", "е")
    if heading == title.casefold().replace("ё", "е"):
        return rest.lstrip("\n") if separator else ""
    markers = {
        "monthly": "месячн",
        "quarterly": "квартальн",
        "annual": "годов",
    }
    marker = markers.get(kind or "")
    if marker and marker in heading:
        return rest.lstrip("\n") if separator else ""
    return text
