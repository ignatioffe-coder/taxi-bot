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
    def test_expanded_surcharge_components(self):
        text="Оплата за заказ: 224,26 ₽\nРасстояние: 2,0 км\nДоплата 75% 96,11 ₽\nЗа заказ • 60%\nЗа рейтинг • 15%"
        result=ocr.merge_evidence([ocr.financial_evidence(text),ocr.financial_evidence("За заказ . 60%\nЗа рейтинг « 15%")])
        details={"entered_work_date":"2026-12-28"}
        observation=ocr.demand_observation(result,{"base_bonus_level":"silver"},details)
        self.assertEqual(observation["demand_pp"],60)
        self.assertEqual(observation["base_percent"],15)
        for profile in ({"base_bonus_level":"bronze"},{}):
            observed=ocr.demand_observation(result,profile,details)
            self.assertEqual(observed["demand_pp"],60)
            self.assertEqual(observed["order_level"],"silver")
        for missing in ("За заказ • 60%","За рейтинг • 15%"):
            partial=ocr.merge_evidence([ocr.financial_evidence(text.replace(missing,""))])
            observed=ocr.demand_observation(partial,{},details)
            self.assertEqual(observed["demand_pp"],60)
        self.assertIsNone(ocr.demand_observation(result,{},{"entered_work_date":"2027-01-15"}))
        conflict=ocr.merge_evidence([ocr.financial_evidence(text+"\nЗа рейтинг 20%")])
        self.assertIsNone(ocr.demand_observation(conflict,{"base_bonus_level":"silver"},details))
        wrong=ocr.merge_evidence([ocr.financial_evidence(text.replace("60%","50%"))])
        self.assertIsNone(ocr.demand_observation(wrong,{"base_bonus_level":"silver"},details))

    def test_payment_row_fallback_requires_decimal_and_matching_reads(self):
        b=io.BytesIO()
        Image.new("RGB",(945,2048),"white").save(b,format="PNG")
        rows="\n".join([
            "5\t1\t1\t1\t5\t1\t38\t809\t100\t21\t94\tОплата",
            "5\t1\t1\t1\t5\t2\t147\t815\t27\t15\t95\tза",
            "5\t1\t1\t1\t5\t3\t183\t815\t74\t15\t96\tзаказ",
            "5\t1\t1\t1\t5\t4\t701\t810\t114\t25\t37\t224269",
            "5\t1\t1\t1\t5\t5\t868\t815\t25\t14\t78\tA"])
        for read1,read2,expected in [("224,26 #","224,26 Р.",22426),("224,26","224,25",None),("224269","224269",None)]:
            with patch.object(ocr,"_run_image",side_effect=[
                "Платная доставка 289,00 ₽\nОплата за заказ 224269 A\nРасстояние 2,0 км",rows,read1,read2,read1]):
                result=ocr.merge_evidence([ocr.recognize_evidence(b.getvalue())])
                self.assertEqual(result.get("gross"),expected)
                self.assertEqual(result["status"],"ok" if expected is not None else "uncertain")

    def test_payment_arrow_and_letter_o_before_decimal(self):
        actual=ocr.extract_financial(["Оплата за заказ 94,34 Р ^\nРасстояние О,2 км",
                                      "Расстояние 0,2 км"])
        self.assertEqual(actual,{"status":"ok","gross":9434,"distance":0.2})
        self.assertEqual(ocr.extract_financial(["Оплата за заказ 94,342 A\nПлатная доставка 279 ₽"]),
                         {"status":"uncertain"})
        expanded="Оплата за заказ 94,342 A\nСтоимость заказа 53,91Р ®\nДоплата 75% 40,43 Р ^\nРасстояние О,2 км"
        self.assertEqual(ocr.extract_financial([expanded]),{"status":"ok","gross":9434,"distance":0.2})
        for wrong in (expanded.replace("40,43","40,42"),expanded.replace("75%","70%"),expanded.replace("Стоимость заказа","Платная доставка")):
            self.assertEqual(ocr.extract_financial([wrong]),{"status":"uncertain"})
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


class TestPickupAddress(unittest.TestCase):
    def test_exact_address_only_and_destination_is_ignored(self):
        from districts import MOSCOW_DISTRICTS
        cases = [
            ("Откуда: проспект Вернадского, 6\nКуда: проспект Вернадского, 19", "Раменки"),
            ("Откуда: проспект Вернадского, 19", "Ломоносовский"),
            ("Откуда: проспект Вернадского, 10 корп. 1", "Раменки"),
            ("Откуда: проспект Вернадского", None),
            ("Откуда: вымышленная улица, 6", None),
            ("Откуда: проспект Вернадского, 6к99", None),
            ("Откуда: проспект Вернадского, 6\nкорпус 99", None),
            ("Куда: проспект Вернадского, 6", None),
            ("Откуда: улица Арбат, 10", "Арбат"),
            ("Откуда: Сокольническая площадь, 4", "Сокольники"),
            ("Куда: проспект Вернадского, 19\nОткуда\nПоказать на карте\nМосква, проспект Вернадского,\nд. 6", "Раменки"),
            ("Откуда\nПоказать на карте\nКуда\nпроспект Вернадского, 6", None),
            ("Откуда\nПолучатель: тест\nпроспект Вернадского, 6", None),
            ("Откуда: проспект Вернадского, 6\nОткуда: проспект Вернадского, 19", None),
        ]
        for source, expected in cases:
            with self.subTest(source=source):
                evidence = ocr.financial_evidence(source, MOSCOW_DISTRICTS)
                self.assertEqual(ocr.merge_evidence([evidence])["district"], expected)
                self.assertNotIn("Вернадского", str(evidence))


class TestPickupDiagnostics(unittest.TestCase):
    def test_category_contains_no_raw_address(self):
        from districts import MOSCOW_DISTRICTS
        cases = [
            ("Куда: улица Арбат, 10", "no_label"),
            ("Откуда: улица Арбат", "no_house"),
            ("Откуда: улица Вымышленная, 655", "not_indexed"),
            ("Откуда: улица Арбат, 10\nОткуда: проспект Вернадского, 6", "conflict"),
            ("Откуда: проспект Вернадского, 6", "resolved"),
        ]
        for text, expected in cases:
            with self.subTest(expected=expected):
                evidence = ocr.financial_evidence(text, MOSCOW_DISTRICTS)
                self.assertEqual(ocr.merge_evidence([evidence])["pickup_status"], expected)
                self.assertNotIn(text, str(evidence))
        with patch("pickup_districts._addresses", side_effect=FileNotFoundError):
            evidence = ocr.financial_evidence("Откуда: улица Арбат, 10", MOSCOW_DISTRICTS)
        self.assertEqual(ocr.merge_evidence([evidence])["pickup_status"], "index_unavailable")


class TestTelegramChatPath(unittest.IsolatedAsyncioTestCase):
    async def test_jpeg_album_corrects_only_the_conflicting_field_and_confirms_once(self):
        import os
        from datetime import datetime
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from shutil import copyfile
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from PIL import ImageDraw, ImageFont
        from aiogram import types
        import bot
        import config
        import pickup_districts

        models = os.getenv("MOVENTA_TEST_TESSDATA")
        if not models:
            self.skipTest("Set MOVENTA_TEST_TESSDATA to rus+eng Tesseract models")
        font = ImageFont.truetype("DejaVuSans.ttf", 42)

        def jpeg(lines):
            image = Image.new("RGB", (1050, 850), "white")
            ImageDraw.Draw(image).multiline_text((30, 25), "\n".join(lines), fill="black", font=font, spacing=10)
            data = io.BytesIO()
            image.save(data, "JPEG", quality=73)
            return data.getvalue()

        pictures = [
            jpeg(["Яндекс Про", "Оплата за заказ: 94,34 руб.", "Расстояние: 0,2 км",
                  "Начало: 28.12.2026 13:14", "Завершение: 28.12.2026 13:35"]),
            jpeg(["Детали заказа", "Расстояние: 0,3 км", "Доплата 30%", "За заказ 15%", "За рейтинг 15%",
                  "Откуда", "Показать на карте", "проспект Вернадского,", "д. 6",
                  "Куда: проспект Вернадского, 19"]),
        ]
        user = {"id": 123, "is_bot": False, "first_name": "Synthetic"}
        def msg(num, **fields):
            return types.Message.model_validate({"message_id": num, "date": 1700000000,
                "chat": {"id": 123, "type": "private"}, "from": user, **fields})
        def photo(num):
            return msg(num, media_group_id="album", photo=[{
                "file_id": str(num), "file_unique_id": str(num), "width": 1050, "height": 850,
            }])
        async def callback(data):
            await bot.handle_chat_ocr_preview(SimpleNamespace(
                from_user=msg(1).from_user, message=msg(10), data=data, answer=AsyncMock(),
            ))
        real = ocr.recognize_evidence
        def recognize(data, districts):
            return real(data, districts, tessdata_dir=models)

        directory = self.enterContext(TemporaryDirectory())
        app = Path(directory) / "app"
        data_mount = app / "data"
        data_mount.mkdir(parents=True)
        resources = app / "resources" / "pickup"
        resources.mkdir(parents=True)
        index = "moscow_pickup_index.json.gz"
        copyfile(Path(pickup_districts.__file__).parent / "resources" / "pickup" / index, resources / index)
        pickup_districts._addresses.cache_clear()
        self.addCleanup(pickup_districts._addresses.cache_clear)
        with patch.object(pickup_districts, "__file__", str(app / "pickup_districts.py")), \
             patch.object(config, "DB_PATH", str(data_mount / "test.sqlite")), \
             patch.object(config, "get_moscow_time", return_value=datetime(2026, 12, 28, 15)), \
             patch.object(bot, "_chat_ocr_sessions", ocr.Sessions()), \
             patch.object(bot.bot, "get_file", new_callable=AsyncMock, side_effect=[
                 SimpleNamespace(file_path="first"), SimpleNamespace(file_path="second"),
             ]) as get_file, patch.object(bot.bot, "download_file", new_callable=AsyncMock,
                 side_effect=[io.BytesIO(data) for data in pictures]) as download, \
             patch.object(ocr, "recognize_evidence", side_effect=recognize), \
             patch.object(types.Message, "answer", new_callable=AsyncMock, return_value=msg(99)) as answer, \
             patch.object(types.Message, "edit_text", new_callable=AsyncMock):
            self.assertGreater(pickup_districts.address_index_count(), 70000)
            self.assertEqual(list(data_mount.iterdir()), [])
            bot.database.init_db()
            bot.database.add_user(123, "", "Synthetic", "")
            bot.database.complete_onboarding(123, "Synthetic", "courier")
            await bot._process_order_screenshots([photo(1), photo(2)])
            key = answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
            await callback(key)
            self.assertEqual((get_file.await_count, download.await_count), (2, 2))
            self.assertIn("Уточни расстояние", answer.await_args.args[0])
            await bot.handle_chat_ocr_correction(msg(100, reply_to_message=msg(99).model_dump(by_alias=True), text="0,2"))
            preview = answer.await_args
            self.assertIn("15 п.п.", preview.args[0])
            self.assertIn("Район забора: Раменки", preview.args[0])
            save = preview.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
            await callback(save)
            await callback(save)
            import sqlite3
            with sqlite3.connect(config.DB_PATH) as db:
                rows = db.execute("SELECT gross_payment_amount_kopeks, distance_km, started_at, completed_at FROM work_orders").fetchall()
            self.assertEqual(rows, [(9434, 0.2, "2026-12-28 13:14:00", "2026-12-28 13:35:00")])
            observations = bot.database.get_courier_ocr_demand(123, datetime(2026, 12, 28, 15))
            self.assertEqual([(row["district"], row["orders"], row["median_pp"]) for row in observations],
                             [("Раменки", 1, 15)])
            self.assertEqual(bot.database.get_courier_ocr_demand(124, datetime(2026, 12, 28, 15)), [])
