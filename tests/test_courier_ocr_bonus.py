import unittest

import courier_bonus


class CourierOcrBonusTests(unittest.TestCase):
    def setUp(self):
        self.parsed = {"aggregator": "yandex_pro", "completed_at": "2027-01-14 23:59:59"}
        self.context = {"program": "moscow_rating", "order_level": "bronze"}
        self.total = "Надбавка за уровень и спрос: 25%"

    def calculate(self, text=None, **overrides):
        parsed = {**self.parsed, **overrides.pop("dates", {})}
        evidence = courier_bonus.snapshot(text or [self.total], parsed)
        return courier_bonus.recalculate(evidence, {
            **parsed, "demand_context": {**self.context, **overrides},
        })

    def test_all_levels_and_weekly_change_use_order_level(self):
        for level, expected in (("bronze", 15), ("silver", 10), ("gold", 5), ("platinum", 0)):
            with self.subTest(level=level):
                self.assertEqual(self.calculate(order_level=level)["demand_pp"], expected)
        old_order = self.calculate(order_level="bronze", dates={"completed_at": "2027-01-10 15:00:00"})
        new_order = self.calculate(order_level="silver", dates={"completed_at": "2027-01-11 15:00:00"})
        self.assertEqual((old_order["demand_pp"], new_order["demand_pp"]), (15, 10))
        self.assertIsNone(self.calculate(order_level=None)["demand_pp"])

    def test_moscow_order_dates_are_inclusive(self):
        for stamp, result in (
            ("2026-11-12 23:59:59", None), ("2026-11-13 00:00:00", 15),
            ("2027-01-14 23:59:59", 15), ("2027-01-15 00:00:00", None), (None, None),
        ):
            with self.subTest(stamp=stamp):
                self.assertEqual(self.calculate(dates={"completed_at": stamp})["demand_pp"], result)
        self.assertEqual(self.calculate(dates={"completed_at": "2027-01-15 00:00:00"}, base_override=12)["demand_pp"], 13)

    def test_automatic_rates_never_apply_outside_confirmed_programme(self):
        for program in (None, "moscow_other", "outside_moscow"):
            with self.subTest(program=program):
                self.assertIsNone(self.calculate(program=program)["demand_pp"])
        self.assertIsNone(self.calculate([self.total, "Яндекс Про Ultima"])["demand_pp"])
        self.assertIsNone(self.calculate([self.total, "Базовая надбавка бронза"], program=None)["demand_pp"])
        self.assertEqual(self.calculate([self.total, "Базовая надбавка 12%"], program=None)["demand_pp"], 13)

    def test_demand_is_not_subtracted_and_ambiguous_plus_needs_input(self):
        self.assertEqual(self.calculate(["Доплата за повышенный спрос: +25%"], program=None)["demand_pp"], 25)
        self.assertEqual(self.calculate(["Спрос: +25%", self.total])["demand_pp"], 25)
        for text in ("+25%", "Доплата +25%", "Общая надбавка: 25%"):
            with self.subTest(text=text):
                self.assertIsNone(self.calculate([text])["demand_pp"])
                self.assertEqual(self.calculate([text], format="combined")["demand_pp"], 15)
                self.assertEqual(self.calculate([text], format="demand")["demand_pp"], 25)
        self.assertIsNone(self.calculate([self.total.replace("25", "5")])["demand_pp"])
        self.assertIsNone(self.calculate([self.total, self.total.replace("25", "20")])["demand_pp"])
        self.assertIsNone(self.calculate(["Персональный бонус: 20%"])["demand_pp"])

    def test_previously_confirmed_evidence_stays_as_recorded(self):
        saved = {"status": "valid", "demand_pp": 15, "base_percent": 10}
        self.assertEqual(courier_bonus.recalculate(saved, {"demand_context": {"base_override": 25}}), saved)
