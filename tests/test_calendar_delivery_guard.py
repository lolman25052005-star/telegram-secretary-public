"""Calendar source and owner changes at the final Telegram authorization await."""
from datetime import timedelta
import unittest

import test_calendar_business as fixture
from calendar_business import BusinessCalendar


class _ReturnedCalendar(BusinessCalendar):
    returned = False

    async def __call__(self, *args, **kwargs):
        reply = await super().__call__(*args, **kwargs)
        self.returned = True
        return reply


class CalendarDeliveryGuardTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.BusinessCalendarRuntimeTests.asyncSetUp
    deleted_event = fixture.BusinessCalendarRuntimeTests.deleted_event
    emit = fixture.BusinessCalendarRuntimeTests.emit
    settle = fixture.BusinessCalendarRuntimeTests.settle
    replies = fixture.BusinessCalendarRuntimeTests.replies
    notices = fixture.BusinessCalendarRuntimeTests.notices
    cleanup_runtime = fixture.BusinessCalendarRuntimeTests.cleanup_runtime
    wait_until = fixture.BusinessCalendarRuntimeTests.wait_until
    new_runtime = fixture.BusinessCalendarRuntimeTests.new_runtime
    key = fixture.BusinessCalendarRuntimeTests.key
    intake = fixture.BusinessCalendarRuntimeTests.intake
    advance = fixture.BusinessCalendarRuntimeTests.advance
    flush = fixture.BusinessCalendarRuntimeTests.flush
    change = fixture.BusinessCalendarRuntimeTests.change
    event = fixture.BusinessCalendarRuntimeTests.event
    proposals = fixture.BusinessCalendarRuntimeTests.proposals

    async def final_lookup_change(self, change, *, verdict='busy', text=fixture.FULL):
        self.calendar = _ReturnedCalendar(lambda: self.service, clock=lambda: self.tick)
        self.runtime.calendar_reply = self.calendar
        self.service.free_busy.return_value = verdict
        changed = False

        async def lookup(connection_id):
            nonlocal changed
            if self.calendar.returned and not changed:
                changed = True
                await change()
            return self.connection

        self.bot.get_business_connection.side_effect = lookup
        await self.emit(self.event(text=text))
        await self.flush()
        self.assertTrue(changed, 'The source change must occur after the calendar result.')
        self.assertEqual(self.replies(), [])
        self.dialog_ai.assert_not_awaited()
        self.service.send_owner.assert_not_awaited()

    async def test_reconnect_during_final_authorization_drops_old_calendar_reply(self):
        async def change():
            self.account = self.google_state.configure_account(self.owner_identity,
                'synthetic@example.test', verified_email='synthetic@example.test')
        await self.final_lookup_change(change)

    async def test_disconnect_during_final_authorization_drops_old_calendar_reply(self):
        async def change():
            self.google_state.disconnect_account(self.owner_identity)
        await self.final_lookup_change(change)

    async def test_old_free_verdict_is_not_sent_after_calendar_reconnect(self):
        async def change():
            self.account = self.google_state.configure_account(self.owner_identity,
                'synthetic@example.test', verified_email='synthetic@example.test')
        await self.final_lookup_change(change, verdict='free',
                                       text='Ты свободен завтра в 15:00?')
        self.assertEqual(self.proposals(), ())

    async def test_service_replacement_during_final_authorization_drops_old_reply(self):
        async def change():
            self.service = fixture.service_for(self.google_state, self.account)
        await self.final_lookup_change(change)

    async def test_in_place_account_replacement_drops_old_calendar_reply(self):
        async def change():
            self.account = self.google_state.configure_account(self.owner_identity,
                'new-account@example.test', verified_email='new-account@example.test')
            self.service.account = self.account
        await self.final_lookup_change(change)

    async def test_calendar_route_replacement_drops_old_calendar_reply(self):
        async def change():
            self.runtime.calendar_reply = BusinessCalendar(lambda: self.service,
                                                          clock=lambda: self.tick)
        await self.final_lookup_change(change)

    async def test_manual_reply_during_final_authorization_drops_calendar_reply(self):
        async def change():
            await self.emit(self.event(2, 'Я отвечу сам', owner=True,
                                      date=fixture.NOW + timedelta(seconds=1)))
        await self.final_lookup_change(change)

    async def test_stale_check_during_final_authorization_drops_calendar_reply(self):
        async def change():
            self.tick += 31
        await self.final_lookup_change(change)


if __name__ == '__main__':
    unittest.main()
