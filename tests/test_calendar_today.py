from datetime import datetime, timezone
import unittest
from unittest.mock import AsyncMock, patch
from miniapp_service import calendar_window, event_day_projection
from miniapp_auth import MiniAppError
import test_miniapp_service as fixture


class CalendarWindowTests(unittest.TestCase):
    def test_today_includes_earlier_meetings_and_uses_moscow_day(self):
        start, end = calendar_window('today', datetime(2026, 10, 6, 22, 45, tzinfo=timezone.utc))
        self.assertEqual(start.isoformat(), '2026-10-07T00:00:00+03:00')
        self.assertEqual(end.isoformat(), '2026-10-08T00:00:00+03:00')

    def test_week_and_invalid_view(self):
        start, end = calendar_window('week', datetime(2026, 10, 6, 14, tzinfo=timezone.utc))
        self.assertEqual((end-start).days, 7)
        self.assertEqual(start.hour, 0)
        with self.assertRaises(MiniAppError): calendar_window('arbitrary')

    def test_projection_excludes_previous_day_and_exclusive_midnight_boundaries(self):
        start, end = calendar_window('today', datetime(2026, 10, 6, 22, tzinfo=timezone.utc))
        for left, right in [('2026-10-06T21:00:00+03:00', '2026-10-07T00:00:00+03:00'),
                            ('2026-10-08T00:00:00+03:00', '2026-10-08T01:00:00+03:00'),
                            ('2026-10-06', '2026-10-07')]:
            self.assertIsNone(event_day_projection({'start': left, 'end': right}, start, end))

    def test_real_overnight_event_keeps_source_but_clips_the_visible_interval(self):
        start, end = calendar_window('today', datetime(2026, 10, 6, 22, tzinfo=timezone.utc))
        source = {'start': '2026-10-06T23:00:00+03:00', 'end': '2026-10-07T02:00:00+03:00'}
        projected = event_day_projection(source, start, end)
        self.assertEqual(projected['start'], source['start'])
        self.assertEqual(projected['display_start'], '2026-10-07T00:00:00+03:00')
        self.assertTrue(projected['continued_from_previous_day'])
        self.assertFalse(projected['continues_next_day'])
        self.assertNotIn('display_start', source)

    def test_all_day_and_multiday_events_use_moscow_dates(self):
        start, end = calendar_window('today', datetime(2026, 10, 6, 22, tzinfo=timezone.utc))
        projected = event_day_projection({'start': '2026-10-07', 'end': '2026-10-09', 'all_day': True}, start, end)
        self.assertEqual(projected['display_end'], '2026-10-08T00:00:00+03:00')
        self.assertFalse(projected['continued_from_previous_day'])
        self.assertTrue(projected['continues_next_day'])
        self.assertIsNone(event_day_projection({'start': 'not a date'}, start, end))


class CalendarTodayServiceTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.MiniAppServiceTests.setUp

    async def test_today_loads_real_owner_events_using_day_boundary(self):
        self.client.list_events = AsyncMock(return_value={'items': [
            {'id': 'synthetic', 'summary': 'Семинар', 'start': {'date': '2026-10-06'},
             'end': {'date': '2026-10-07'}}]})
        window = calendar_window('today', datetime(2026, 10, 6, 14, tzinfo=timezone.utc))
        with patch('miniapp_service.calendar_window', return_value=window):
            value, _ = await self.service.screen(self.identity, 'calendar', {'view': 'today'})
        self.assertEqual(value['view'], 'today')
        self.assertEqual(value['events'][0]['title'], 'Семинар')
        args = self.client.list_events.await_args.args
        self.assertEqual(datetime.fromisoformat(args[0]).hour, 0)
        self.assertEqual((datetime.fromisoformat(args[1])-datetime.fromisoformat(args[0])).days, 1)
        self.assertFalse(value['limited'])

    async def test_empty_today_is_valid_but_invalid_view_never_reads_google(self):
        value, _ = await self.service.screen(self.identity, 'calendar', {'view': 'today'})
        self.assertEqual(value['events'], [])
        self.client.list_events.reset_mock()
        with self.assertRaises(MiniAppError):
            await self.service.screen(self.identity, 'calendar', {'view': 'tomorrow'})
        self.client.list_events.assert_not_awaited()
