"""Offline checks for role selection and safe scheduling."""
import unittest

from route_tasks import route


def job(task, reads=(), writes=(), resources=()):
    return {"task": task, "read_paths": list(reads), "write_paths": list(writes),
            "exclusive_resources": list(resources)}


class RouterTests(unittest.TestCase):
    def test_roles_are_selected_and_loaded(self):
        for task, name in (
            ("Спроектируй миграцию SQLite", "architect"),
            ("Исправь расчёт прогноза и проверь результат", "developer"),
            ("Независимо проверь готовый diff", "qa"),
            ("Проверь исправление формы", "qa"),
            ("Проверь, можно ли исправить форму", "qa"),
            ("Проверь и добавь замечание к ревью", "qa"),
            ("Оцени coverage и MAE по прогнозу", "demand_analyst"),
            ("Предложи эксперимент для Таксуем по WAU", "growth"),
        ):
            with self.subTest(task=task):
                plan = route({"tasks": [job(task)]})
                assignment = plan["assignments"][0]
                self.assertEqual(assignment["role"], f"moventa_{name}")
                self.assertIn(task, assignment["prompt"])
                self.assertIn("Не запускай других агентов.", assignment["prompt"])
                self.assertEqual(plan["max_active_agents"], 2)

    def test_safe_independent_pair(self):
        plan = route({"independent": True, "tasks": [
            job("Исправь форму", writes=["static/app.js"]),
            job("Оцени прогноз", reads=["demand_forecasting.py"]),
        ]})
        self.assertEqual(len(plan["assignments"]), 2)

    def test_conflict_fails_before_dispatch(self):
        pairs = [
            (job("Исправь форму", writes=["static"]), job("Проверь форму", reads=["static/app.js"])),
            (job("Исправь форму", resources=["fixture.db"]), job("Проверь выгрузку", resources=["FIXTURE.db"])),
            (job("Проверь первый экран"), job("Проверь второй экран")),
        ]
        for first, second in pairs:
            with self.subTest(first=first, second=second), self.assertRaises(ValueError):
                route({"independent": True, "tasks": [first, second]})

    def test_stops_for_bad_batch_or_scope(self):
        invalid = [
            {"tasks": [job("Оцени прогноз"), job("Проверь форму")]},
            {"tasks": [job("Оцени прогноз")] * 3},
            {"tasks": [job("Посмотри что-нибудь")]},
            {"tasks": [job("Исправь форму и независимо проверь результат")]},
            {"tasks": [job("Проверь форму", writes=["static/app.js"])]},
            {"tasks": [job("Исправь форму", writes=["../outside"])]},
        ]
        for request in invalid:
            with self.subTest(request=request), self.assertRaises(ValueError):
                route(request)


if __name__ == "__main__":
    unittest.main()
