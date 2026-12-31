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
    def test_pickup_choice_requires_owner_and_never_extends_lifetime(self):
        now = [0]
        sessions = ocr.Sessions(lambda: now[0])
        key = sessions.offer_preview(1, "courier", 9434, 0.2, "2026-12-28")
        self.assertIsNone(sessions.select_pickup(key, 2, "Арбат"))
        self.assertIsNone(sessions.select_pickup(key, 1, "TEST-ADDRESS"))
        now[0] = ocr.TTL - 1
        rotated, _ = sessions.select_pickup(key, 1, "Раменки")
        self.assertIsNone(sessions.take_preview(key, 1))
        now[0] += 1
        self.assertIsNone(sessions.take_preview(rotated, 1))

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


    def test_dark_reread_requires_matching_labelled_digits(self):
        image = Image.new("L", (50, 50))
        for original, reread, expected in [
            ("123,45? А", "Оплата за заказ 123,45 ₽", True),
            ("123,45? А", "Оплата за заказ 123,46 ₽", False),
            ("123,45? А", "Стоимость заказа 123,45 ₽", False),
            ("123,456", "Оплата за заказ 123,45 ₽", False),
        ]:
            line = "Оплата за заказ " + original
            evidence = ocr.financial_evidence(line)
            with patch.object(ocr, "_run_image", return_value=reread):
                ocr._dark_finance(image, [line], evidence, None)
            self.assertEqual(bool(evidence["gross"]), expected)
        for original, expected in [("202612.28 13:35", True), ("202612.28 13:39", False)]:
            line = "Завершение " + original
            evidence = ocr.financial_evidence(line)
            with patch.object(ocr, "_run_image", return_value="Завершение 2026.12.28 13:35"):
                ocr._dark_finance(image, [line], evidence, None)
            self.assertEqual(bool(evidence["completed_at"]), expected)

    def test_unbounded_block_and_timeout_keep_money_only(self):
        from districts import MOSCOW_DISTRICTS
        for text in ("Откуда\nпроспект Вернадского, 19", "Куда: улица Арбат, 10"):
            with patch.object(ocr, "recognize_image", return_value=text + "\nОплата за заказ: 94,34 руб."), \
                 patch.object(ocr, "_prepare_image", return_value=Image.new("L", (100, 100))), \
                 patch.object(ocr, "_run_image", side_effect=ocr.subprocess.TimeoutExpired("ocr", 25)):
                evidence = ocr.recognize_evidence(b"synthetic", MOSCOW_DISTRICTS)
                result = ocr.merge_evidence([evidence])
                self.assertIsNone(result["district"])
                self.assertEqual(result["gross"], 9434)


class TestPickupDiagnostics(unittest.TestCase):
    def test_public_building_and_ocr_latin_suffix(self):
        from districts import MOSCOW_DISTRICTS
        from pickup_districts import resolve_address, address_key
        # Public municipal registry record, not order data.
        for value in ("проспект Вернадского, 6с3", "проспект Вернадского, 6c3",
                      "проспект Вернадского, вл. 6, стр. 3",
                      "проспект Вернадского, владение 6, строение 3"):
            self.assertEqual(resolve_address(value), ("Раменки", "resolved"))
        self.assertEqual(address_key("улица Тестовая, д. 4k2"), "тестовая улица,4к2")
        self.assertEqual(address_key("улица Тестовая, 4c2"), "тестовая улица,4с2")
        self.assertEqual(resolve_address("проспект Вернадского, 6c999"), (None, "not_indexed"))
        self.assertEqual(ocr.merge_evidence([ocr.financial_evidence(
            "Куда: проспект Вернадского, 6c3", MOSCOW_DISTRICTS)])["district"], None)
        with patch("pickup_districts._addresses", return_value=(
                {"вернадского проспект,6с3":"Ломоносовский"}, frozenset())):
            self.assertEqual(resolve_address("проспект Вернадского, 6c3"), (None, "conflict"))

    def test_optional_amount_recovery_failure_preserves_evidence(self):
        with patch.object(ocr, "recognize_image", return_value="Оплата за заказ 12345 ?\nРасстояние 2,5 км"), \
             patch.object(ocr, "_prepare_image", return_value=Image.new("L", (100, 100), 255)), \
             patch.object(ocr, "_recover_gross", side_effect=ocr.subprocess.TimeoutExpired("ocr", 25)):
            result = ocr.merge_evidence([ocr.recognize_evidence(b"synthetic")])
            self.assertEqual(result["distance"], 2.5)
            self.assertEqual(result["missing"], ["gross"])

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


def faint_route(*, label="Откуда", address="проспект Вернадского, 6", destination="Тестовая улица, 987", gray=207, compact=False):
    from PIL import ImageDraw, ImageFont
    screen = Image.new("RGB", (900, 1600), "white")
    draw = ImageDraw.Draw(screen)
    def line(y, text, size=36, x=106, ink=30):
        draw.text((x, y), text, fill=(ink,)*3, font=ImageFont.truetype("DejaVuSans.ttf", size))
    draw.rectangle((0, 0, 900, 124), fill="#ffce00")
    line(38, "Яндекс Про", 38)
    line(160, "Заказ", 48)
    draw.rounded_rectangle((210, 110, 848, 215), 30, fill="#efefef")
    line(140, "Уведомление", 30, 300)
    draw.ellipse((26, 322, 82, 378), fill="#e9e9e9")
    line(329, "Ψ", 28, 42)
    line(270, label, 28, ink=gray)
    line(320, address)
    line(463, "Куда", 28, ink=gray)
    line(513, destination)
    line(749, "Оплата за заказ: 94,34 руб.", 42)
    line(867, "Стоимость заказа")
    if compact:
        from PIL import ImageOps
        draw.ellipse((22, 267, 68, 313), fill="#989898")
        screen = ImageOps.invert(screen.crop((0, 250, 900, 1415))).resize((540, 699))
    data = io.BytesIO()
    screen.save(data, "JPEG", quality=73)
    return data.getvalue()


class TestTelegramChatPath(unittest.IsolatedAsyncioTestCase):
    async def test_jpeg_album_corrects_only_the_conflicting_field_and_confirms_once(self):
        await self.album("conflict")

    def test_faint_route_empty_pickup_and_no_label_never_use_destination(self):
        import os
        from districts import MOSCOW_DISTRICTS
        models = os.getenv("MOVENTA_TEST_TESSDATA")
        if not models:
            self.skipTest("Set MOVENTA_TEST_TESSDATA to rus+eng Tesseract models")
        for fields in ({"address": ""}, {"label": ""}, {"label": "Куда"}):
            data = faint_route(**fields, destination="проспект Вернадского, 19")
            evidence = ocr.recognize_evidence(data, MOSCOW_DISTRICTS, tessdata_dir=models)
            self.assertFalse(evidence["district"])
            self.assertNotIn("Вернадского", str(evidence))

    def test_compact_dark_route_with_icon(self):
        import os
        from districts import MOSCOW_DISTRICTS
        models = os.getenv("MOVENTA_TEST_TESSDATA")
        if not models:
            self.skipTest("Set MOVENTA_TEST_TESSDATA to rus+eng Tesseract models")
        for label, expected in (("Откуда", {"Раменки"}), ("", set()), ("Куда", set())):
            data = faint_route(compact=True, gray=150, label=label, destination="проспект Вернадского, 19")
            evidence = ocr.recognize_evidence(data, MOSCOW_DISTRICTS, tessdata_dir=models)
            self.assertEqual(evidence["district"], expected)
            self.assertNotIn("Вернадского", str(evidence))

    async def test_faint_route_jpeg_saves_only_pickup_and_sixty_points(self):
        await self.album("faint")

    async def test_missing_label_manual_choice_before_save(self):
        await self.album("manual")

    async def test_missing_label_manual_choice_without_demand(self):
        await self.album("optout")

    async def album(self, scenario):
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
        manual = scenario in ("manual", "optout")
        if scenario != "conflict":
            pictures = [
                faint_route(label="" if manual else "Откуда", destination="проспект Вернадского, 19"),
                jpeg(["Стоимость заказа", "Доплата 75%", "За заказ 60%", "За рейтинг 15%",
                      "Детали заказа", "Расстояние: 0,2 км", "Начало: 28.12.2026 13:14",
                      "Завершение: 28.12.2026 13:35"]),
            ]
            if manual:
                pictures.reverse()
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

        edited = self.enterContext(patch.object(types.Message, "edit_reply_markup", new_callable=AsyncMock))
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
            import asyncio
            with patch.object(bot, "ORDER_ALBUM_DEBOUNCE_SECONDS", 0.05):
                await bot.handle_order_screenshot(photo(2))
                await bot.handle_order_screenshot(photo(1))
                await asyncio.gather(*tuple(bot._pending_order_album_tasks.values()))
            get_file.assert_not_awaited()
            self.assertIn(ocr.CHAT_OCR_VERSION, answer.await_args.args[0])
            key = answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
            await callback(key)
            self.assertEqual((get_file.await_count, download.await_count), (2, 2))
            if scenario == "conflict":
                self.assertIn("Уточни расстояние", answer.await_args.args[0])
                await bot.handle_chat_ocr_correction(msg(100, reply_to_message=msg(99).model_dump(by_alias=True), text="0,2"))
            preview = answer.await_args
            points = 15 if scenario == "conflict" else 60
            self.assertIn(f"{points} п.п.", preview.args[0])
            self.assertNotIn("Вернадского", preview.args[0])
            self.assertNotIn("Ломоносовский", preview.args[0])

            def key_for(call, label):
                return next(b.callback_data for row in call.kwargs["reply_markup"].inline_keyboard
                            for b in row if b.text == label)

            save = key_for(preview, "Подтвердить заказ и спрос")
            if manual:
                self.assertIn("не определён", preview.args[0])
                await callback(key_for(preview, "Выбрать район забора"))
                await callback(key_for(edited.await_args, "Западный округ"))
                await callback(key_for(edited.await_args, "Раменки"))
                self.assertTrue(key_for(edited.await_args, "✓ Район забора · Раменки"))
                await callback(save)  # old button is invalidated
                self.assertEqual(bot.database.get_work_orders(123), [])
                save = key_for(edited.await_args, "Сохранить без спроса" if scenario == "optout"
                               else "Подтвердить заказ и спрос")
            else:
                self.assertIn("Район забора: Раменки", preview.args[0])
            await callback(save)
            await callback(save)
            import sqlite3
            with sqlite3.connect(config.DB_PATH) as db:
                rows = db.execute("SELECT gross_payment_amount_kopeks, distance_km, started_at, completed_at FROM work_orders").fetchall()
                district, source, demand, origin, destination, raw, image = db.execute(
                    "SELECT pickup_district, pickup_district_source, courier_demand, origin_address, "
                    "destination_address, ocr_text, image_sha256 FROM work_orders").fetchone()
                self.assertEqual((origin, destination, raw, image), (None, None, "", None))
                self.assertEqual(district, "Раменки")
                self.assertEqual(source, "manual_pickup" if manual else "ocr_pickup_confirmed")
                self.assertNotIn("Вернадского", demand or "")
                if scenario == "optout":
                    self.assertIsNone(demand)
                else:
                    import json
                    self.assertEqual(json.loads(demand)["district_source"], source)
            self.assertEqual(rows, [(9434, 0.2, "2026-12-28 13:14:00", "2026-12-28 13:35:00")])
            observations = bot.database.get_courier_ocr_demand(123, datetime(2026, 12, 28, 15))
            self.assertEqual([(row["district"], row["orders"], row["median_pp"]) for row in observations],
                             [] if scenario == "optout" else [("Раменки", 1, points)])
            self.assertEqual(bot.database.get_courier_ocr_demand(124, datetime(2026, 12, 28, 15)), [])
