import io
import unittest
from unittest.mock import patch
from PIL import Image
import chat_ocr_preview as ocr

class TestFinancialPreview(unittest.TestCase):
    def test_two_screens_uses_explicit_total_only(self):
        actual=ocr.extract_financial(["Оплата за заказ\n111,00 ₽\nСтоимость заказа\n92,50 ₽",
                                     "Платная доставка\n119,00 ₽\nРасстояние\n1 км"])
        self.assertEqual(actual,{"status":"ok","gross":11100,"distance":1.0})
    def test_private_fields_ignored_not_returned(self):
        for text in ("Куда: TEST-RECIPIENT", "Куда\nTEST-RECIPIENT", "Телефон: +7 999 123-45-67",
                     "Номер заказа: ABC123", "ул. TEST", "261220-3525622"):
            with self.subTest(text=text):
                self.assertEqual(ocr.extract_financial(["Оплата за заказ: 100 ₽\n"+text]),
                                 {"status":"ok","gross":10000,"distance":None})
        result=ocr.merge_evidence([ocr.financial_evidence(
            "Откуда: Таганский\nКуда: Арбат\nТЕСТОВЫЙ АДРЕС, квартира 9\nОплата за заказ: 100 ₽\nДоплата 25%",
            ["Таганский","Арбат"])])
        self.assertEqual(result["district"],"Таганский")
        self.assertNotIn("Арбат",str(result))
        self.assertNotIn("ТЕСТОВЫЙ",str(result))
        self.assertEqual(result["bonus"],[("ambiguous",25.0)])
    def test_profile_bonus_four_levels_and_no_double_subtraction(self):
        import config
        district=config.MOSCOW_DISTRICTS[0]
        result=ocr.merge_evidence([ocr.financial_evidence(
            f"Яндекс Про\nОткуда: район {district}\nКуда: TEST-RECIPIENT\nОплата за заказ: 111 ₽\nДоплата 25%\nЗавершение\n2026.12.28 10:30", [district])])
        details={"entered_work_date":"2026-12-28","completed_at":result["completed_at"]}
        for level,demand in {"bronze":15,"silver":10,"gold":5,"platinum":0}.items():
            observation=ocr.demand_observation(result,{"base_bonus_level":level},details)
            self.assertEqual(observation["status"],"valid")
            self.assertEqual(observation["demand_pp"],demand)
            self.assertEqual(observation["district"],district)
            self.assertNotIn("TEST",str(observation))
        no_level=ocr.demand_observation(result,{},details)
        self.assertIsNone(no_level["demand_pp"])
        after=ocr.demand_observation(result,{"base_bonus_level":"bronze"},{"entered_work_date":"2027-01-15"})
        self.assertIsNone(after["demand_pp"])
        explicit=ocr.merge_evidence([ocr.financial_evidence("Оплата за заказ: 111 ₽\nПовышенный спрос: 25%")])
        self.assertEqual(ocr.demand_observation(explicit,{"base_bonus_level":"bronze"},details)["demand_pp"],25)
        conflicting=ocr.merge_evidence([ocr.financial_evidence("Оплата за заказ: 111 ₽\nДоплата 25%"),ocr.financial_evidence("Доплата 45%")])
        self.assertIsNone(ocr.demand_observation(conflicting,{"base_bonus_level":"bronze"},details))
    def test_conflicts_and_unrelated_numbers(self):
        self.assertEqual(ocr.extract_financial(["Оплата за заказ: 100 ₽","Оплата за заказ: 101 ₽"]),{"status":"uncertain"})
        self.assertEqual(ocr.extract_financial(["Платная доставка: 100 ₽","Стоимость заказа: 90 ₽"]),{"status":"uncertain"})
        self.assertEqual(ocr.extract_financial(["Оплата за заказ: 100 ₽\nРасстояние: 2 км","Расстояние: 3 км"]),{"status":"uncertain"})
    def test_sessions_one_time_cross_account_expiry(self):
        now=[0.0]; sessions=ocr.Sessions(lambda:now[0])
        token=sessions.offer(1,["file1","file2"])
        self.assertIsNone(sessions.take_upload(token,2))
        self.assertEqual(sessions.take_upload(token,1).files,("file1","file2"))
        self.assertIsNone(sessions.take_upload(token,1))
        token=sessions.offer_preview(1,"taxi",11100,1,"2026-12-28")
        self.assertIsNone(sessions.take_preview(token,2))
        self.assertEqual(sessions.take_preview(token,1).gross,11100)
        self.assertIsNone(sessions.take_preview(token,1))
        token=sessions.offer(1,["file1"])
        now[0]+=ocr.TTL+1
        self.assertIsNone(sessions.take_upload(token,1))
    def test_recognition_uses_stdin_no_temp_image_files(self):
        b=io.BytesIO();Image.new("RGB",(250,250),"white").save(b,format="PNG")
        with patch.object(ocr.subprocess,"run") as process:
            process.return_value.stdout=b"Order pay: 100 RUB"
            self.assertEqual(ocr.recognize_image(b.getvalue(),lang="eng"),"Order pay: 100 RUB")
            cmd=process.call_args.args[0]
            self.assertEqual(cmd[:3],["tesseract","stdin","stdout"])
            self.assertIsInstance(process.call_args.kwargs["input"],bytes)
            self.assertEqual(process.call_args.kwargs["stderr"],ocr.subprocess.DEVNULL)
