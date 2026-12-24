import unittest

import courier_bonus


class CourierOcrBonusTests(unittest.TestCase):
    def test_profile_levels_subtract_base_once(self):
        for level, expected in (("bronze", 15), ("silver", 10), ("gold", 5), ("platinum", 0)):
            with self.subTest(level=level):
                result = courier_bonus.snapshot(
                    ["Общая надбавка: 25%", "Общая надбавка: 25%"],
                    {"aggregator": "yandex_pro"}, level,
                )
                self.assertEqual(result["status"], "valid")
                self.assertEqual(result["ocr_total_percent"], 25)
                self.assertEqual(result["demand_pp"], expected)

    def test_unknown_negative_and_distinct_demand(self):
        parsed = {"aggregator": "yandex_pro"}
        cases = (
            (["Общая надбавка: 25%"], None, "unknown_base", None),
            (["Общая надбавка: 5%"], "bronze", "below_base", None),
            (["Общая надбавка: -3%"], "bronze", "conflicting_ocr", None),
            (["Общая надбавка: 25%", "Общая надбавка: 20%"], "bronze", "conflicting_ocr", None),
            (["Доплата за повышенный спрос: 15%"], "bronze", "valid", 15),
            (["Общая надбавка: 25%", "Доплата за повышенный спрос: 10%"], "bronze", "conflicting_ocr", None),
            (["Общая надбавка: 25%", "Доплата за повышенный спрос: 15%"], "bronze", "valid", 15),
            (["Персональный бонус: 20%"], "bronze", "unknown_bonus", None),
        )
        for text, level, status, expected in cases:
            with self.subTest(text=text, level=level):
                result = courier_bonus.snapshot(text, parsed, level)
                self.assertEqual(result["status"], status)
                self.assertEqual(result["demand_pp"], expected)

    def test_manual_base_and_source_can_resolve_unknown_order(self):
        result = courier_bonus.snapshot(["Доплата 25%"], {}, None)
        self.assertEqual(result["status"], "unknown_source")
        result = courier_bonus.recalculate(result, {
            "demand_context": {"source": "yandex_pro", "base_override": 12.5},
        })
        self.assertEqual(result["status"], "valid")
        self.assertEqual(result["demand_pp"], 12.5)
        self.assertEqual(result["base_source"], "manual")
        self.assertEqual(courier_bonus.recalculate(
            result, {"demand_context": {"base_override": None}},
        )["status"], "unknown_base")
