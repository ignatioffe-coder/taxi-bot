"""Prepare scoped MOVENTA assignments for the current Codex coordinator."""
import argparse
import json
from pathlib import Path, PurePosixPath
import re
import tomllib

ROOT = Path(__file__).resolve().parents[1]
RULES = {
    "moventa_architect": r"архитектур|спроектиру|план\s+миграци|проектирован",
    "moventa_developer": r"\b(?:исправь|реализуй|внедри|почини|добавь|implement|fix)\b",
    "moventa_qa": r"независим|регресси|\bqa\b|воспроизведи|провер|проверь|review",
    "moventa_demand_analyst": r"спрос|\bmae\b|coverage|backtest|бэктест|прогноз",
    "moventa_growth": r"\bcpa\b|\bwau\b|retention|удержани|growth|таксуем|продвижен|привлеч",
}
EXPLICIT_QA = r"независим|\bqa\b|приёмк[ауеи]\s+(?:готов|реализован)"
READ_ONLY = set(RULES) - {"moventa_developer"}


def choose_role(task):
    folded = task.casefold()
    if re.search(EXPLICIT_QA, folded):
        if re.match(RULES["moventa_developer"], folded):
            raise ValueError("Раздели реализацию и независимую приёмку на последовательные задачи.")
        return "moventa_qa"
    if re.match(r"(?:проверь|провед(?:и|ите)\s+ревью|review)\b", folded) and not re.search(
        r"спрос|mae|coverage|backtest|бэктест|прогноз|cpa|wau|retention|удержани", folded
    ):
        return "moventa_qa"
    for role in ("moventa_developer", "moventa_architect", "moventa_demand_analyst",
                 "moventa_growth", "moventa_qa"):
        if re.search(RULES[role], folded):
            return role
    raise ValueError("Задача неоднозначна. Уточни ожидаемый результат до запуска.")


def string_list(value, field):
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError(f"{field}: нужен список непустых строк")
    return [item.strip() for item in value]


def workspace_path(value):
    path = PurePosixPath(value)
    if (path.is_absolute() or path == PurePosixPath(".") or ".." in path.parts
            or "\\" in value or ":" in value or ".git" in path.parts):
        raise ValueError(f"Недопустимый путь: {value}")
    resolved = (ROOT / path).resolve()
    if not resolved.is_relative_to(ROOT):
        raise ValueError(f"Путь выходит из проекта: {value}")
    return resolved.relative_to(ROOT).as_posix()


def assign(entry):
    if not isinstance(entry, dict) or set(entry) - {"task", "read_paths", "write_paths", "exclusive_resources"}:
        raise ValueError("Некорректные поля задачи")
    task = entry.get("task")
    if not isinstance(task, str) or not task.strip():
        raise ValueError("Пустая задача")
    task = task.strip()
    role = choose_role(task)
    with (ROOT / ".codex" / "agents" / f"{role}.toml").open("rb") as stream:
        profile = tomllib.load(stream)
    if profile["name"] != role:
        raise ValueError(f"Имя в TOML не совпадает с ролью {role}")
    reads, writes = (
        [workspace_path(path) for path in string_list(entry.get(key, []), key)]
        for key in ("read_paths", "write_paths")
    )
    resources = string_list(entry.get("exclusive_resources", []), "exclusive_resources")
    if role in READ_ONLY and writes:
        raise ValueError(f"{role} работает без записи в проект")
    prompt = "\n".join((
        f"Роль MOVENTA · {role}", profile["developer_instructions"].strip(),
        f"Корень проекта: {ROOT}",
        f"Явно указано для чтения: {', '.join(reads) or 'см. само задание'}",
        f"Разрешённая запись в проект: {', '.join(writes) or 'нет'}",
        f"Ресурсы: {', '.join(resources) or 'нет'}",
        f"Поручение: {task}",
        "Верни координатору статус done или blocked, результат и выполненные проверки. "
        "Не делегируй и не повторяй запрос самостоятельно после ошибки.",
    ))
    return {"role": role, "read_paths": reads, "write_paths": writes, "exclusive_resources": resources,
            "task": task, "prompt": prompt}


def shares_path(first, second):
    first, second = first.casefold(), second.casefold()
    return first == second or first.startswith(second + "/") or second.startswith(first + "/")


def route(request):
    if not isinstance(request, dict) or set(request) - {"tasks", "independent"}:
        raise ValueError("Ожидается объект с tasks и необязательным independent")
    entries = request.get("tasks")
    if not isinstance(entries, list) or not 1 <= len(entries) <= 2:
        raise ValueError("Допустимо от одной до двух задач")
    if len(entries) == 2 and (
        request.get("independent") is not True or any(
            not isinstance(entry, dict) or not {"read_paths", "write_paths", "exclusive_resources"} <= entry.keys()
            for entry in entries
        )
    ):
        raise ValueError("Для пары явно подтверди независимость и перечисли чтение, запись и ресурсы каждой задачи")
    assignments = [assign(entry) for entry in entries]
    if len(assignments) == 2:
        first, second = assignments
        if first["role"] == second["role"] or first["task"].casefold() == second["task"].casefold():
            raise ValueError("Обнаружено дублирование. Объедини работу в одно поручение.")
        for left, right in ((first, second), (second, first)):
            if any(shares_path(a, b) for a in left["write_paths"] for b in right["write_paths"] + right["read_paths"]):
                raise ValueError("Пересекаются файлы чтения и записи. Выполняй задачи последовательно.")
        if {r.casefold() for r in first["exclusive_resources"]} & {r.casefold() for r in second["exclusive_resources"]}:
            raise ValueError("Общий изменяемый ресурс. Выполняй задачи последовательно.")
    return {"max_active_agents": 2, "assignments": assignments}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--task")
    source.add_argument("--batch", type=Path)
    parser.add_argument("--read-path", action="append", default=[])
    parser.add_argument("--write-path", action="append", default=[])
    options = parser.parse_args()
    try:
        if options.batch and (options.read_path or options.write_path):
            raise ValueError("Для batch пути задаются в JSON")
        request = json.loads(options.batch.read_text(encoding="utf-8")) if options.batch else {
            "tasks": [{"task": options.task, "read_paths": options.read_path, "write_paths": options.write_path}],
        }
        print(json.dumps(route(request), ensure_ascii=False))
    except (OSError, ValueError, KeyError) as error:
        parser.exit(2, f"Маршрутизация остановлена: {error}\n")


if __name__ == "__main__":
    main()
