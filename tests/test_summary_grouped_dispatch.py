"""Actual sender/marking sequence around synthetic topic synthesis."""
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import test_analysis_notifications as fixture
from summary_synthesis import SummaryTopic


class GroupedSummaryDispatchTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.AnalysisNotificationTests.asyncSetUp
    send = fixture.AnalysisNotificationTests.send
    archive = fixture.AnalysisNotificationTests.archive

    async def test_marks_original_ids_only_after_every_grouped_part_and_leaves_new_rows(self):
        self.archive(fixture.analysis(summary='First fragment'), 1)
        self.archive(fixture.analysis(summary='Second fragment', action_required=True,
                                      action='Original required action ' * 350), 2)
        async def topics(rows, *, owner_guard):
            self.assertTrue(owner_guard())
            ids = tuple(row['id'] for row in rows)
            self.archive(fixture.analysis(summary='Arrived during synthesis'), 3)
            return (SummaryTopic(ids, 'One subject', 'Connected factual account'),)
        with patch.object(fixture.main, 'synthesize_topics', topics):
            await fixture.main.send_summary(self.context)
        self.assertEqual(len(self.documents), 1)
        self.assertEqual(self.parts, [])
        self.assertTrue(all(count == 3 for count in self.seen_pending))
        self.assertEqual([row['message_id'] for row in fixture.storage.get_unsummarized_messages()], [3])
        self.assertIn('Connected factual account', fixture.document_text(self.documents[0]))

    async def test_partial_grouped_send_or_owner_loss_marks_nothing(self):
        self.archive(fixture.analysis(summary='First fragment'), 1)
        self.archive(fixture.analysis(summary='Second fragment', action_required=True, action='action ' * 1500), 2)
        rows = fixture.storage.get_unsummarized_messages()
        topics = (SummaryTopic(tuple(row['id'] for row in rows), 'Subject', 'Combined'),)
        attempts = []
        async def fails_document(**kwargs):
            attempts.append(kwargs)
            await fixture.AnalysisNotificationTests.send_document(self, **kwargs)
            raise RuntimeError('synthetic uncertain send')
        self.bot.send_document.side_effect = fails_document
        with patch.object(fixture.main, 'synthesize_topics', AsyncMock(return_value=topics)):
            with self.assertRaises(RuntimeError):
                await fixture.main.send_summary(self.context)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(len(fixture.storage.get_unsummarized_messages()), 2)
        self.bot.send_document.reset_mock()
        async def owner_lost(*args, **kwargs):
            fixture.storage.set_setting('owner_user_id', 404)
            return topics
        with patch.object(fixture.main, 'synthesize_topics', owner_lost):
            await fixture.main.send_summary(self.context)
        self.bot.send_document.assert_not_awaited()
        self.assertEqual(len(fixture.storage.get_unsummarized_messages()), 2)

    async def test_summary_client_closes_only_after_summary_task_drains(self):
        order = []
        async def drained():
            order.append('drained')
        async def closed():
            self.assertEqual(order, ['drained'])
            order.append('closed')
        app = SimpleNamespace(bot_data={'summary_runtime': SimpleNamespace(close=drained)})
        with patch.object(fixture.main, 'close_summary_client', closed):
            await fixture.main.stop_summary_runtime(app)
        self.assertEqual(order, ['drained', 'closed'])
        self.assertTrue(app.bot_data['summary_stopping'])

    async def test_new_message_during_actual_document_delivery_is_not_acknowledged(self):
        self.archive(fixture.analysis(summary='Captured'), 1)
        async def deliver(**kwargs):
            await fixture.AnalysisNotificationTests.send_document(self, **kwargs)
            self.archive(fixture.analysis(summary='Arrived during delivery'), 2)
        self.bot.send_document.side_effect = deliver
        with patch.object(fixture.main, 'synthesize_topics', AsyncMock(return_value=())):
            await fixture.main.send_summary(self.context)
        self.assertEqual(len(self.documents), 1)
        self.assertNotIn('Arrived during delivery', fixture.document_text(self.documents[0]))
        self.assertEqual([r['message_id'] for r in fixture.storage.get_unsummarized_messages()], [2])

    async def test_late_voice_transcript_and_edit_during_delivery_stay_for_next_report(self):
        fixture.storage.save_message('connection-a', 202, 1, 202, 'Sender', 'sender', '', 'voice', None)
        self.archive(fixture.analysis(summary='Original'), 2)
        async def deliver(**kwargs):
            await fixture.AnalysisNotificationTests.send_document(self, **kwargs)
            fixture.storage.save_voice_transcript('connection-a', 202, 1, 'Late recognized words', 1)
            fixture.storage.update_message_text(202, 2, 'Edited while sending file')
        self.bot.send_document.side_effect = deliver
        with patch.object(fixture.main, 'synthesize_topics', AsyncMock(return_value=())):
            await fixture.main.send_summary(self.context)
        text = fixture.document_text(self.documents[0])
        self.assertNotIn('Late recognized words', text)
        self.assertNotIn('Edited while sending file', text)
        self.assertEqual([r['message_id'] for r in fixture.storage.get_unsummarized_messages()], [1, 2])
        self.bot.send_document.side_effect = fixture.AnalysisNotificationTests.send_document.__get__(self)
        with patch.object(fixture.main, 'synthesize_topics', AsyncMock(return_value=())):
            await fixture.main.send_summary(self.context)
        text = fixture.document_text(self.documents[1])
        self.assertIn('Late recognized words', text)
        self.assertIn('Edited while sending file', text)
        self.assertEqual(fixture.storage.get_unsummarized_messages(), [])
