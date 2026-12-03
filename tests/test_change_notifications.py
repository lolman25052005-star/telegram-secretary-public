"""Synthetic formatting/delivery regression tests; no Telegram or other I/O."""
import asyncio
from collections import defaultdict
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import io
import unittest
from unittest.mock import AsyncMock
from xml.etree import ElementTree

from change_notifications import (DeliveryResult, MAX_PARTS, NotificationIdentity,
                                  NotificationRejected, SIGNATURE, change_parts,
                                  deliver_change_notification, utf16_units)


IDENTITY = NotificationIdentity(202, 'Тест <sender> & "name"', 'test_name', 303, 17)


def parsed(part):
    root = ElementTree.fromstring('<root>' + part + '</root>')
    return root, ''.join(root.itertext())


class FormattingTests(unittest.TestCase):
    def check_parts(self, parts):
        self.assertTrue(1 <= len(parts) <= MAX_PARTS)
        for index, part in enumerate(parts, 1):
            root, plain = parsed(part)
            self.assertLessEqual(len(plain.encode('utf-16-le')) // 2, 4096)
            self.assertTrue(plain.endswith('\n\n' + SIGNATURE))
            self.assertIn(f'Часть {index}/{len(parts)}', plain)
            self.assertIn('Telegram ID: 202', plain)
            self.assertIn('Чат: 303', plain)
            self.assertIn('Сообщение: 17', plain)
            self.assertIn(IDENTITY.sender_name, plain)
            self.assertIn('Username: @test_name', plain)
            self.assertTrue(all(node.tag in {'root', 'b', 'code'} for node in root.iter()))

    def content_by_label(self, parts):
        content = defaultdict(str)
        for part in parts:
            root, _ = parsed(part)
            section = root.findall('b')[-1]
            self.assertTrue(section.tail.startswith('\n'))
            self.assertTrue(section.tail.endswith('\n\n' + SIGNATURE))
            content[section.text[:-1]] += section.tail[1:-len('\n\n' + SIGNATURE)]
        return content

    def test_short_edit_remains_one_complete_html_notice(self):
        parts = change_parts('edit', IDENTITY, before='Было <x>&', after='Теперь "y"')
        self.assertEqual(len(parts), 1)
        self.check_parts(parts)
        _, visible = parsed(parts[0])
        self.assertIn('Было:\nБыло <x>&', visible)
        self.assertIn('Стало:\nТеперь "y"', visible)

    def test_two_maximum_messages_preserved_without_entity_cuts(self):
        before = ('<>&"\'\n' * 683)[:4096]
        after = ('Новое &lt; <script> & ' * 300)[:4096]
        parts = change_parts('edit', IDENTITY, before=before, after=after)
        self.assertGreater(len(parts), 1)
        self.check_parts(parts)
        recovered = self.content_by_label(parts)
        self.assertEqual(recovered['Было'], before)
        self.assertEqual(recovered['Стало'], after)
        self.assertTrue(any(len(part) > 4096 for part in parts))  # Raw HTML length is not parsed length.

    def test_deleted_caption_and_full_12000_character_transcript_preserved(self):
        caption = 'Подпись & ' * 409 + ' конец'
        transcript = ('Распознанный <текст> 🙂\n' * 700)[:12000]
        parts = change_parts('delete', IDENTITY, text=caption, transcript=transcript)
        self.check_parts(parts)
        recovered = self.content_by_label(parts)
        self.assertEqual(recovered['Удалённое сообщение'], caption)
        self.assertEqual(recovered['Расшифровка голосового'], transcript)

    def test_astral_unicode_and_whitespace_preserved_at_boundaries(self):
        text = '  🙂' * 1600 + '\n\n  хвост\t '
        parts = change_parts('delete', IDENTITY, text=text)
        self.check_parts(parts)
        self.assertEqual(self.content_by_label(parts)['Удалённое сообщение'], text)
        self.assertEqual(utf16_units('🙂'), 2)

    def test_external_markup_is_only_literal_text(self):
        text = '<b>Подделка</b>&amp;&#x1F642;<a href="tg://user?id=1">link</a>'
        parts = change_parts('delete', IDENTITY, text=text)
        self.check_parts(parts)
        self.assertIn(text, parsed(parts[0])[1])
        self.assertIn('&lt;b&gt;', parts[0])

    def test_missing_text_uses_placeholder_without_dropping_transcript(self):
        parts = change_parts('delete', IDENTITY, text=None, transcript='Полный текст')
        visible = parsed(parts[0])[1]
        self.assertIn('[текст отсутствует]', visible)
        self.assertIn('Расшифровка голосового:\nПолный текст', visible)

    def test_invalid_metadata_and_unbounded_content_rejected_without_truncation(self):
        for identity in (replace(IDENTITY, sender_name='🙂' * 1000),):
            with self.assertRaises(NotificationRejected):
                change_parts('delete', identity, text='text')
        for text in ('x' * 32769, '\ud800'):
            with self.assertRaises(NotificationRejected):
                change_parts('delete', IDENTITY, text=text)
        with self.assertRaises(NotificationRejected):
            NotificationIdentity(True, 'name', None, 303, 17)


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.parts = change_parts('delete', IDENTITY, text='x' * 4096, transcript='y' * 7000)
        self.send = AsyncMock()
        self.media = AsyncMock(return_value=True)
        self.sleep = AsyncMock()

    async def deliver(self, **changes):
        arguments = dict(build_parts=lambda: self.parts, send_html=self.send,
                         send_media=self.media, sleep=self.sleep)
        arguments.update(changes)
        return await deliver_change_notification(**arguments)

    async def test_all_parts_once_in_order_then_media_with_pacing(self):
        order = []
        async def send(part):
            order.append(part)
        async def media():
            order.append('MEDIA')
            return True
        result = await self.deliver(send_html=send, send_media=media)
        self.assertEqual(order, [*self.parts, 'MEDIA'])
        self.assertEqual(result, DeliveryResult(True, len(self.parts), len(self.parts), 0, 'confirmed'))
        self.assertTrue(result.complete)
        self.assertEqual(self.sleep.await_count, len(self.parts))

    async def test_text_failure_never_skips_later_parts_or_media_or_leaks_error(self):
        calls = 0
        async def send(_part):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError('PRIVATE-SYNTHETIC-TEXT-OR-TOKEN')
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            result = await self.deliver(send_html=send)
        self.assertEqual(calls, len(self.parts))
        self.assertEqual((result.text_confirmed, result.text_unknown), (len(self.parts) - 1, 1))
        self.assertFalse(result.complete)
        self.media.assert_awaited_once()
        self.assertEqual(output.getvalue(), '')
        self.assertNotIn('PRIVATE', repr(result))

    async def test_formatting_failure_still_attempts_media(self):
        def broken():
            raise ValueError('PRIVATE-SYNTHETIC-METADATA')
        result = await self.deliver(build_parts=broken)
        self.send.assert_not_awaited()
        self.media.assert_awaited_once()
        self.assertEqual(result, DeliveryResult(False, 0, 0, 0, 'confirmed'))
        self.assertFalse(result.complete)

    async def test_text_timeout_is_uncertain_and_media_attempt_is_independent(self):
        async def blocked(_part):
            await asyncio.Event().wait()
        result = await self.deliver(build_parts=lambda: (self.parts[0],), send_html=blocked,
                                    timeout_seconds=.01)
        self.assertEqual(result.text_unknown, 1)
        self.media.assert_awaited_once()

    async def test_media_failure_returns_metadata_and_does_not_abort_next_notice(self):
        self.media.side_effect = RuntimeError('PRIVATE-SYNTHETIC-MEDIA')
        result = await self.deliver()
        self.assertEqual(result.media_status, 'unknown')
        self.media.assert_awaited_once()
        second = await self.deliver(send_media=None)
        self.assertTrue(second.complete)
        self.assertEqual(second.media_status, 'not_requested')

    async def test_missing_media_and_silent_callback_are_not_false_success(self):
        for returned, expected in ((False, 'unavailable'), (None, 'unknown')):
            self.media.return_value = returned
            result = await self.deliver()
            self.assertEqual(result.media_status, expected)
            self.assertFalse(result.complete)

    async def test_cancellation_does_not_start_new_media_send_during_shutdown(self):
        started = asyncio.Event()
        async def blocked(_part):
            started.set()
            await asyncio.Event().wait()
        task = asyncio.create_task(self.deliver(send_html=blocked))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.media.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
