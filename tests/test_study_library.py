"""Synthetic published-library fixtures, without Google/Telegram/model traffic."""

import asyncio
from io import BytesIO
import hashlib
import importlib.util
import json
import os
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import httpx

import storage
from google_client import GoogleError
from public_file_runtime import PublicFileRuntimeMixin
from scripts.build_study_library import populate
from study_drive_client import StudyDriveClientMixin
from study_library import PUBLISHED_FOLDER, lookup, select_named, topic
from study_library_runtime import FOLDER_MIME, GroundedAnswer, check_file, explain, grounded
from study_guide import GuideReview, GuideSection, StudyGuide, supported
from study_library import GUIDE_TOPIC_QUESTION, guide_followup

TEXT = "Гликолиз представляет собой последовательность реакций расщепления глюкозы."
DATA = TEXT.encode()
HASH = hashlib.sha256(DATA).hexdigest()
FOLDER = "courseABC"
FILE = "abc123file"
NAME = "Гликолиз.txt"
PERM = [{"type": "anyone", "role": "reader"}]


def record():
    return dict(
        id=FILE,
        name=NAME,
        mimeType="text/plain",
        ancestorIds=[PUBLISHED_FOLDER, FOLDER],
        parents=[FOLDER],
        size=len(DATA),
        sha256Checksum=HASH,
        path=["1 курс"],
        text=TEXT,
    )


class Drive:
    def __init__(self):
        self.study_drive_ready = True
        self.meta = {
            PUBLISHED_FOLDER: dict(
                id=PUBLISHED_FOLDER,
                name="Библиотека",
                mimeType=FOLDER_MIME,
                trashed=False,
                permissions=PERM,
            ),
            FOLDER: dict(
                id=FOLDER,
                name="1 курс",
                mimeType=FOLDER_MIME,
                parents=[PUBLISHED_FOLDER],
                trashed=False,
                permissions=PERM,
            ),
            FILE: dict(
                id=FILE,
                name=NAME,
                mimeType="text/plain",
                parents=[FOLDER],
                trashed=False,
                permissions=PERM,
                size=str(len(DATA)),
                sha256Checksum=HASH,
                copyRequiresWriterPermission=False,
                capabilities={"canDownload": True},
            ),
        }
        self.study_drive_metadata = AsyncMock(side_effect=lambda k: self.meta[k])
        self.study_drive_bytes = AsyncMock(return_value=DATA)


class LibraryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.index = Path(tmp.name) / "library.sqlite"
        self.manifest = Path(tmp.name) / "manifest.jsonl"
        self.manifest.write_text(json.dumps(record(), ensure_ascii=False), encoding="utf-8")
        self.assertEqual(
            await populate(self.manifest, self.index, PUBLISHED_FOLDER), {"files": 1, "passages": 1}
        )
        self.drive = Drive()
        self.hit = lookup(self.index, PUBLISHED_FOLDER, ("гликолиз",), "answer")[0]

    def test_search_and_disambiguation(self):
        self.assertEqual(topic("Что такое гликолиз?"), ("answer", ("гликолиз",)))
        self.assertEqual(topic("Пришли учебник по гликолизу")[0], "file")
        self.assertFalse(topic("Реши за меня тест по гликолизу")[0])
        self.assertFalse(topic("Напиши преподавателю про гликолиз")[0])
        self.assertEqual(self.hit.excerpt, TEXT)
        self.assertFalse(lookup(self.index, "different-folder", ("гликолиз",), "answer"))
        self.assertEqual(
            select_named((replace(self.hit, name="Другой.txt"), self.hit), "Пришли файл Гликолиз.txt"),
            (self.hit,),
        )
        self.assertFalse(lookup(self.index, PUBLISHED_FOLDER, ("несуществующий",), "answer"))

    async def test_title_only_does_not_imply_reading(self):
        self.manifest.write_text(json.dumps({**record(), "text": ""}), encoding="utf-8")
        await populate(self.manifest, self.index, PUBLISHED_FOLDER)
        self.assertEqual(lookup(self.index, PUBLISHED_FOLDER, ("гликолиз",), "answer")[0].excerpt, "")

    async def test_pdf_task_and_fulltext_file_search(self):
        self.assertEqual(topic("Сформируй PDF-материал к паре по гликолизу"), ("guide", ("гликолиз",)))
        self.assertEqual(topic("Собери конспект по этой теме"), ("guide", ()))
        self.assertFalse(topic("Подготовь PDF с ответами на тест по гликолизу")[0])
        self.assertFalse(topic("Сделай за меня реферат в PDF по гликолизу")[0])
        self.assertEqual(lookup(self.index, PUBLISHED_FOLDER, ("расщеплен",), "file")[0].id, FILE)
        self.assertEqual(topic("Подбери материал по гликолизу"), ("file", ("гликолиз",)))
        prior = NS(role="human", text="Что такое гликолиз?")
        self.assertEqual(guide_followup("Собери конспект по этой теме", [prior])[:2], ("guide", ("гликолиз",)))
        ask = NS(role="assistant", text=GUIDE_TOPIC_QUESTION)
        self.assertEqual(guide_followup("Гликолиз", [ask])[:2], ("guide", ("гликолиз",)))
        self.assertNotEqual(guide_followup("Гликолиз", [prior])[0], "guide")

    async def test_first_model_call_initializes_and_reuses_billed_client(self):
        spec = importlib.util.spec_from_file_location(
            "study_library_test_ai", Path(__file__).resolve().parents[1] / "ai.py"
        )
        ai = importlib.util.module_from_spec(spec)
        fake_config = NS(OPENAI_API_KEY="synthetic")

        async def charge(call, **_):
            return await call()

        parsed = GroundedAnswer(sufficient=True, source=1, explanation="Пример", quotation=TEXT[:32])
        session = Mock()
        session.with_options.return_value.responses.parse = AsyncMock(
            return_value=NS(status="completed", output_parsed=parsed)
        )
        with (
            patch.dict(sys.modules, {"config": fake_config, "ai": ai, spec.name: ai}),
            patch("openai.OpenAI"),
        ):
            spec.loader.exec_module(ai)
            self.assertIsNone(ai._business_client)
            with (
                patch.object(ai, "AsyncOpenAI", return_value=session) as creator,
                patch("abuse_limits.admit_provider") as permit,
                patch("provider_clients.reply_options", return_value={}),
                patch("usage_meter.measured_async", side_effect=charge) as meter,
            ):
                for _ in range(2):
                    result, hit = await explain("Что такое гликолиз?", [self.hit], "test-model")
                    self.assertIn(parsed.quotation, result)
                    self.assertEqual(hit, self.hit)
                creator.assert_called_once()
                self.assertEqual(permit.call_count, 2)
                self.assertEqual(meter.await_count, 2)

    async def test_build_invalid_scope_keeps_previous_index(self):
        self.manifest.write_text(json.dumps({**record(), "ancestorIds": ["umbrella", FOLDER]}))
        with self.assertRaises(ValueError):
            await populate(self.manifest, self.index, PUBLISHED_FOLDER)
        self.assertEqual(lookup(self.index, PUBLISHED_FOLDER, ("гликолиз",), "answer")[0], self.hit)

    async def test_live_acl_for_every_ancestor_and_leaf(self):
        self.assertIs(await check_file(self.drive, self.hit), True)
        for node, change in (
            (FOLDER, {"parents": ["private-folder"]}),
            (PUBLISHED_FOLDER, {"permissions": []}),
            (FILE, {"trashed": True}),
            (FILE, {"name": "private.pdf"}),
            (FILE, {"sha256Checksum": "a" * 64}),
            (FILE, {"permissions": []}),
            (FILE, {"mimeType": "application/vnd.google-apps.shortcut"}),
        ):
            with self.subTest(node=node, change=change), patch.dict(self.drive.meta[node], change):
                self.assertIsNone(await check_file(self.drive, self.hit))
        with patch.dict(self.drive.meta[FILE], copyRequiresWriterPermission=True):
            self.assertIs(await check_file(self.drive, self.hit), False)

    def test_model_has_to_supply_verbatim_support(self):
        value = dict(
            sufficient=True,
            source=1,
            explanation="Расщепляется глюкоза",
            quotation="реакций расщепления глюкозы",
        )
        self.assertIn(value["quotation"], grounded(GroundedAnswer(**value), TEXT))
        self.assertFalse(
            grounded(GroundedAnswer(**{**value, "quotation": "неподтверждённая цитата"}), TEXT)
        )
        self.assertFalse(
            grounded(GroundedAnswer(**{**value, "explanation": "Скачай https://example.org"}), TEXT)
        )


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.index = Path(temp.name) / "library.sqlite"
        self.manifest = Path(temp.name) / "rows.jsonl"
        self.manifest.write_text(json.dumps(record()), encoding="utf-8")
        await populate(self.manifest, self.index, PUBLISHED_FOLDER)
        self.enterContext(
            patch.dict(
                os.environ, STUDY_LIBRARY_INDEX=str(self.index), STUDY_LIBRARY_FOLDER=PUBLISHED_FOLDER
            )
        )
        self.enterContext(patch.object(storage, "DB_PATH", Path(temp.name) / "bot.db"))
        storage.initialize_storage()
        storage.set_setting("owner_user_id", 101)
        self.access = self.enterContext(
            patch("student_scope.student_access", return_value=(1, ("explicit",)))
        )
        self.enterContext(patch("study_library_runtime.admit_work"))
        self.r = PublicFileRuntimeMixin()
        self.r._official_document_reply = AsyncMock(return_value=False)
        self.r._catalog_file_reply = AsyncMock(return_value=False)
        self.drive = Drive()
        self.service = NS(client=self.drive)
        self.r._library_google = Mock(return_value=self.service)
        self.r._personal_policy = Mock(
            return_value=NS(authority={"ordinary_reply": True}, stealth_model="auto")
        )
        self.r._privacy_snapshot = Mock(return_value=NS(stealth=False))
        self.r._actual_stealth = Mock(return_value=False)
        self.r._signature_hidden = Mock(return_value=True)
        self.r.memory = NS(is_current=Mock(return_value=True), remember=Mock())
        self.r.ai_slots = asyncio.Semaphore(1)
        self.r._allowed = Mock(return_value=True)
        self.r._privacy_current = self.r._personal_current = self.r._grok_lease_current = Mock(
            return_value=True
        )
        self.r._trusted_connection = AsyncMock(return_value=True)
        self.r._dialog_key = Mock(return_value="conn")
        self.r._record_assistant = Mock()
        self.context = NS(
            bot=NS(
                send_message=AsyncMock(return_value=NS(message_id=30)),
                send_document=AsyncMock(return_value=NS(message_id=31)),
            )
        )
        self.state = NS(key=("conn", 202), pending={}, ingesting=False, unanswered_since=1)
        self.snapshot = NS(
            key=NS(owner_id=101, connection_id="conn", chat_id=202), mode="auto", global_mode="sol"
        )

    async def run_reply(self, text="Пришли файл Гликолиз.txt", number=5, **changes):
        msg = dict(
            message_id=number,
            chat=NS(type="private", id=202),
            from_user=NS(id=202, is_bot=False),
            business_connection_id="conn",
            text=text,
        )
        self.state.pending[number] = NS(message=NS(**{**msg, **changes}), grok_lease=None, order=number)
        return await self.r._public_file_reply(self.context, self.state, 1, self.snapshot)

    async def test_exact_document_and_idempotence(self):
        self.assertTrue(await self.run_reply())
        sent = self.context.bot.send_document
        sent.assert_awaited_once()
        self.assertEqual(sent.await_args.kwargs["document"], DATA)
        self.assertEqual(sent.await_args.kwargs["chat_id"], 202)
        self.assertTrue(await self.run_reply())
        sent.assert_awaited_once()
        self.r._catalog_file_reply.assert_not_awaited()

    async def test_filename_can_be_copied_from_a_prior_menu(self):
        self.assertTrue(await self.run_reply(NAME))
        self.context.bot.send_document.assert_awaited_once()

    def study_guide(self):
        return StudyGuide(sufficient=True, title="Гликолиз — материал к паре", sections=[
            GuideSection(heading="Реакции гликолиза", explanation="В ходе гликолиза происходит расщепление глюкозы.",
                         source=1, quotation=TEXT, self_check="Какой субстрат расщепляется?")])

    async def test_derived_pdf_is_delivered_and_has_selectable_cyrillic_and_source_link(self):
        from pypdf import PdfReader
        with patch("study_library_runtime.read_with_model", side_effect=[
            self.study_guide(), GuideReview(title_supported=True, sections_supported=[True])]) as model:
            self.assertTrue(await self.run_reply("Сформируй PDF-материал к паре по гликолизу"))
            self.assertTrue(await self.run_reply("Сформируй PDF-материал к паре по гликолизу"))
        self.assertEqual(model.await_count, 2)
        self.context.bot.send_document.assert_awaited_once()
        delivery = self.context.bot.send_document.await_args.kwargs
        self.assertIn("Гликолиз", delivery["filename"])
        self.assertTrue(delivery["filename"].endswith(".pdf"))
        page, = PdfReader(BytesIO(delivery["document"])).pages
        self.assertIn("Какой субстрат расщепляется?", page.extract_text())
        self.assertIn(TEXT, page.extract_text().replace("\n", " "))
        self.assertEqual(page["/Annots"][0].get_object()["/A"]["/URI"],
                         "https://drive.google.com/file/d/" + FILE + "/view")
        self.assertFalse(self.drive.study_drive_bytes.await_count)

    async def test_guide_claims_need_source_and_renewed_access(self):
        candidate = self.study_guide()
        candidate.sections[0].quotation = "Не найдено в тексте источника"
        with patch("study_library_runtime.read_with_model", return_value=candidate):
            await self.run_reply("Собери PDF по гликолизу")
        self.context.bot.send_document.assert_not_awaited()
        self.assertIn("подтверждёнными цитатами", self.context.bot.send_message.await_args.kwargs["text"])

        async def moved_during_composition(*_args):
            self.drive.meta[FILE]["parents"] = ["private-folder"]
            return self.study_guide()

        with patch("study_library_runtime.read_with_model", side_effect=moved_during_composition):
            await self.run_reply("Собери PDF по гликолизу", number=6)
        self.context.bot.send_document.assert_not_awaited()
        self.assertIn("изменился доступ", self.context.bot.send_message.await_args.kwargs["text"])

    async def test_meaning_of_pdf_is_checked_and_an_unsupported_guide_is_not_delivered(self):
        quote = 'На схеме к занятию синим отмечен только второй образец.'
        candidate = self.study_guide()
        section = candidate.sections[0]
        section.quotation = quote
        for explanation in ('Синим отмечен только первый образец.', 'Всего было 3 образца, синим отмечен второй.'):
            section.explanation = explanation
            self.assertFalse(supported(candidate, [NS(excerpt=quote)]))
        section.explanation = 'Отмечен только второй образец, остальные не выделены цветом.'
        self.assertTrue(supported(candidate, [NS(excerpt=quote)]))
        candidate = self.study_guide()
        candidate.sections[0].explanation = 'Гликолиз предотвращает расщепление глюкозы.'
        with patch('study_library_runtime.read_with_model', side_effect=[
                candidate, GuideReview(title_supported=True, sections_supported=[False])]) as assess:
            await self.run_reply('Собери PDF по гликолизу')
        self.assertEqual(assess.await_count, 2)
        self.context.bot.send_document.assert_not_awaited()
        self.assertIn('материалы для подготовки', self.context.bot.send_message.await_args.kwargs['text'])

    async def test_pdf_burst_claims_only_request_and_plain_topic_from_same_peer(self):
        def seed_first():
            message = NS(message_id=5, chat=NS(type="private",id=202), from_user=NS(id=202,is_bot=False),
                         business_connection_id="conn", text="Сделай PDF")
            self.state.pending[5] = NS(message=message, grok_lease=None, order=5)
        seed_first()
        with patch("study_library_runtime.read_with_model", side_effect=[
            self.study_guide(), GuideReview(title_supported=True, sections_supported=[True])]) as model:
            self.assertTrue(await self.run_reply("по гликолизу", number=6))
            self.assertEqual(model.await_count, 2)
        self.assertEqual(self.state.pending, {})
        self.context.bot.send_document.assert_awaited_once()
        seed_first()
        self.assertFalse(await self.r._study_library_reply(self.context, self.state, 1, None))
        self.assertFalse(await self.run_reply("напиши преподавателю и отправь файл", number=7))
        self.context.bot.send_document.assert_awaited_once()

    async def test_explicit_missing_resource_gets_a_search_result(self):
        self.assertTrue(await self.run_reply("Пришли учебник по несуществующему предмету"))
        self.assertIn("ничего не нашлось", self.context.bot.send_message.await_args.kwargs["text"])
        self.drive.study_drive_metadata.assert_not_awaited()

    async def test_small_title_only_source_read_at_request_time(self):
        self.manifest.write_text(json.dumps({**record(), "text": ""}), encoding="utf-8")
        await populate(self.manifest, self.index, PUBLISHED_FOLDER)

        async def renderer(question, hits, model):
            self.assertIn("расщепления глюкозы", hits[0].excerpt)
            return "Ответ по прочитанному источнику", hits[0]

        with patch("study_library_runtime.explain", side_effect=renderer) as model:
            self.assertTrue(await self.run_reply("Что такое гликолиз?"))
        model.assert_awaited_once()
        self.drive.study_drive_bytes.assert_awaited_once()
        self.assertIn(
            "Ответ по прочитанному источнику", self.context.bot.send_message.await_args.kwargs["text"]
        )

    async def test_changed_source_after_download(self):
        def changed(*_):
            self.drive.meta[FILE]["permissions"] = []
            return DATA

        self.drive.study_drive_bytes.side_effect = changed
        self.assertTrue(await self.run_reply())
        self.context.bot.send_document.assert_not_awaited()
        self.assertNotIn(FILE, self.context.bot.send_message.await_args.kwargs["text"])

    async def test_changed_student_membership_blocks_delivery(self):
        def revoke(*_):
            self.access.return_value = None
            return DATA

        self.drive.study_drive_bytes.side_effect = revoke
        self.assertTrue(await self.run_reply())
        self.context.bot.send_document.assert_not_awaited()
        self.context.bot.send_message.assert_not_awaited()

    async def test_index_only_is_not_sufficient_for_disclosure(self):
        self.drive.study_drive_ready = False
        self.assertTrue(await self.run_reply())
        self.drive.study_drive_metadata.assert_not_awaited()
        self.assertNotIn(FILE, self.context.bot.send_message.await_args.kwargs["text"])

    async def test_large_or_copy_restricted_file_returns_view_link(self):
        self.drive.meta[FILE]["copyRequiresWriterPermission"] = True
        self.assertTrue(await self.run_reply())
        self.drive.study_drive_bytes.assert_not_awaited()
        self.assertIn(FILE, self.context.bot.send_message.await_args.kwargs["text"])

    async def test_explanation_without_explicit_file_request(self):
        async def explain(question, hits, model):
            self.assertEqual(question, "Что такое гликолиз?")
            self.assertEqual(hits[0].excerpt, TEXT)
            return ("Глюкоза расщепляется", hits[0])

        with patch("study_library_runtime.explain", side_effect=explain):
            self.assertTrue(await self.run_reply("Что такое гликолиз?"))
        reply = self.context.bot.send_message.await_args.kwargs["text"]
        self.assertIn("Глюкоза расщепляется", reply)
        self.assertIn(FILE, reply)
        self.context.bot.send_document.assert_not_awaited()

    async def test_uncertain_telegram_attempt_never_duplicated(self):
        self.context.bot.send_document.side_effect = TimeoutError()
        self.assertTrue(await self.run_reply())
        self.assertTrue(await self.run_reply())
        self.context.bot.send_document.assert_awaited_once()
        self.context.bot.send_message.assert_not_awaited()

    async def test_wrong_bytes_are_never_sent(self):
        self.drive.study_drive_bytes.return_value = b"x" * len(DATA)
        self.assertTrue(await self.run_reply())
        self.context.bot.send_document.assert_not_awaited()
        self.assertNotIn(FILE, self.context.bot.send_message.await_args.kwargs["text"])

    async def test_unauthorized_does_not_query_drive(self):
        self.access.return_value = None
        self.assertFalse(await self.run_reply())
        self.drive.study_drive_metadata.assert_not_awaited()
        self.context.bot.send_document.assert_not_awaited()
        self.context.bot.send_message.assert_not_awaited()


class DriveTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = StudyDriveClientMixin()
        self.client.study_drive_ready = True
        self.client._slots = asyncio.Semaphore(1)
        self.client._attachment_slot = asyncio.Semaphore(1)
        self.client._check = Mock()
        self.client._refresh = AsyncMock()
        self.client._token = "synthetic"
        self.replies = Mock(return_value=httpx.Response(200, content=DATA))
        self.client._http = await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.MockTransport(self.replies))
        )

    async def test_read_bytes_uses_only_selected_id_and_get(self):
        self.assertEqual(await self.client.study_drive_bytes(FILE, len(DATA)), DATA)
        request = self.replies.call_args.args[0]
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.url.host, "www.googleapis.com")
        self.assertEqual(request.url.path, "/drive/v3/files/" + FILE)

    async def test_missing_scope_or_changed_scope_prevents_request(self):
        self.client.study_drive_ready = False
        with self.assertRaises(GoogleError):
            await self.client.study_drive_bytes(FILE, len(DATA))
        self.client.study_drive_ready = True
        self.client._refresh.side_effect = lambda: setattr(self.client, "study_drive_ready", False)
        with self.assertRaises(GoogleError):
            await self.client.study_drive_bytes(FILE, len(DATA))
        self.replies.assert_not_called()

    async def test_invalid_id_excess_and_redirect(self):
        with self.assertRaises(GoogleError):
            await self.client.study_drive_bytes("../../other", len(DATA))
        self.replies.assert_not_called()
        with self.assertRaises(GoogleError):
            await self.client.study_drive_bytes(FILE, 2)
        self.replies.return_value = httpx.Response(302, headers={"Location": "https://example.invalid"})
        with self.assertRaises(GoogleError):
            await self.client.study_drive_bytes(FILE, len(DATA))
        self.assertEqual(self.replies.call_count, 2)
