import unittest

from courier_bonus import suggest_pickup_district


class PickupSuggestionTests(unittest.TestCase):
    def test_only_unambiguous_labelled_pickup_across_album(self):
        cases = [
            (["Куда: Арбат\nОткуда: Таганский", "Забрать\nрайон Таганский"], "Таганский"),
            (["Откуда: Таганский", "Точка А: Арбат"], None),
            (["Откуда: Таганский", "Куда: Арбат"], "Таганский"),
            (["Куда: Арбат", "Таганский"], None),
            (["Откуда: улица Вымышленная, 7\nКуда: Арбат"], None),
            (["Откуда\nКуда: Арбат"], None),
        ]
        for texts, expected in cases:
            for order in (texts, list(reversed(texts))):
                with self.subTest(order=order):
                    results = [{"text": text, "confidence": 0.95} for text in order]
                    self.assertEqual(suggest_pickup_district(results), expected)
        self.assertIsNone(suggest_pickup_district([{"text": "Откуда: Арбат", "confidence": 0.79}]))
