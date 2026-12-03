"""Actual PTB/SDK/SQLite response handling, synthetic data and blocked networking."""
import asyncio
from contextlib import redirect_stdout, redirect_stderr
import io
import json
import unittest

import httpx
from openai import AsyncOpenAI
from openai.types.responses import Response
from owner_response_fixtures import completed_response

import test_owner_integration as harness

owner, commands, main, storage = harness.owner_module, harness.owner_commands, harness.main, harness.storage
REFUSAL_NOTICE = "Модель отказалась выполнять эту задачу. Автоматического повтора не будет."


def text(value="Synthetic final answer."):
    return dict(type="output_text", text=value, annotations=[])


def refusal():
    return dict(type="refusal", refusal="SYNTHETIC-PRIVATE-REFUSAL-EXPLANATION")


def message(content=None, **changes):
    result = dict(type="message", id="msg_synthetic", role="assistant", status="completed",
                  content=[text()] if content is None else content)
    result.update(changes)
    return result


def response(output=None, **changes):
    result = dict(id="resp_synthetic", object="response", created_at=1, model=owner.LUNA,
                  status="completed", output=[message()] if output is None else output,
                  error=None, incomplete_details=None)
    result.update(changes)
    return result


class OwnerResponseDispatchTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = harness.OwnerDispatchTests.asyncSetUp
    make_application = harness.OwnerDispatchTests.make_application
    event = harness.OwnerDispatchTests.event
    emit = harness.OwnerDispatchTests.emit
    until = harness.OwnerDispatchTests.until
    settle = harness.OwnerDispatchTests.settle
    rows = harness.OwnerDispatchTests.rows

    def use_sdk(self, payload=None, handler=None):
        self.requests = []
        async def transport(request):
            self.requests.append(json.loads(request.content))
            result = await handler() if handler is not None else payload
            return httpx.Response(200, json=result)
        client = AsyncOpenAI(api_key="offline-synthetic-placeholder", base_url="https://example.invalid/v1",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(transport)))
        self.addAsyncCleanup(client.close)
        self.factory.return_value = client
        return client

    def assert_notice(self):
        self.assertEqual(self.app.bot.send_message.await_count, 1)
        sent = self.app.bot.send_message.await_args.kwargs
        self.assertEqual((sent["chat_id"], sent["text"], sent["parse_mode"]), (101, REFUSAL_NOTICE, None))
        self.assertTrue(sent["link_preview_options"].is_disabled)
        self.assertNotIn("/ask", sent["text"])

    async def test_refusal_has_dedicated_terminal_notice_and_no_private_text(self):
        self.use_sdk(response([message([refusal()])]))
        captured = io.StringIO()
        with redirect_stdout(captured), redirect_stderr(captured):
            await self.emit(self.event())
            await self.settle()
        self.assertEqual(self.rows()[0]["status"], "provider_refused")
        self.assert_notice()
        self.assertNotIn("SYNTHETIC-PRIVATE", captured.getvalue() + repr(self.rows())
                         + repr(self.app.bot.send_message.await_args_list))
        self.assertEqual(len(self.requests), 1)

    async def test_mixed_refusal_and_text_never_delivers_partial_answer(self):
        self.use_sdk(response([message([text("PARTIAL-SYNTHETIC-ANSWER"), refusal()])]))
        await self.emit(self.event())
        await self.settle()
        self.assertEqual(self.rows()[0]["status"], "provider_refused")
        self.assert_notice()
        self.assertNotIn("PARTIAL-SYNTHETIC", repr(self.app.bot.send_message.await_args_list))
        self.assertEqual(len(self.requests), 1)

    async def test_unknown_output_alongside_text_is_not_a_success(self):
        self.use_sdk(response([dict(type="synthetic_future_item", id="unknown"), message()]))
        await self.emit(self.event())
        await self.settle()
        self.assertEqual(self.rows()[0]["status"], "provider_failed")
        self.assertNotIn("Synthetic final answer", repr(self.app.bot.send_message.await_args_list))
        self.assertEqual(len(self.requests), 1)

    async def test_valid_reasoning_and_multiple_text_parts_keep_order_without_reasoning(self):
        self.use_sdk(response([
            dict(id="rs_synthetic", type="reasoning", status="completed",
                 summary=[dict(type="summary_text", text="SYNTHETIC-PRIVATE-REASONING")]),
            message([text("First. "), text("Second.")]), message([text(" Third.")])]))
        await self.emit(self.event())
        await self.settle()
        self.assertEqual(self.rows()[0]["status"], "delivered")
        sent = self.app.bot.send_message.await_args.kwargs["text"]
        self.assertEqual(sent, "First. Second. Third.\n\n" + owner.SIGNATURE)
        self.assertNotIn("PRIVATE", sent)
        payload = self.requests[0]
        self.assertEqual((payload["model"], payload["max_output_tokens"], payload["tools"], payload["store"]),
                         (owner.LUNA, 1024, [], False))
        self.assertEqual(payload["reasoning"], {"effort": "none"})

    async def test_incomplete_unknown_tools_empty_and_malformed_outputs_reject(self):
        malformed = [
            response(status="incomplete"), response(status="failed"),
            response([message(status="incomplete")]), response([message(role="user")]),
            response([message([dict(type="synthetic_unknown_content", text="ignored"), text()])]),
            response([message([dict(type="output_text", text=17, annotations=[])])]),
            response([message([dict(type="output_text", text="A", annotations="bad")])]),
            response([message([text("bad\ud800")])]), response([message([])]),
            response([message([text(" ")])]), response([]), response(output=None),
            response([dict(type="function_call", id="fc_synthetic", call_id="call_synthetic",
                           name="unconfigured_tool", arguments="{}"), message()]),
            response([dict(type="reasoning", id="rs_synthetic", summary="bad"), message()]),
            response([dict(type="reasoning", id="rs_synthetic", summary=[], status="incomplete"), message()]),
            response([dict(type="reasoning", id="rs_synthetic", summary=[dict(type="summary_text", text=17)]), message()]),
            response(error=dict(code="server_error", message="SYNTHETIC-PRIVATE-ERROR")),
            response(incomplete_details=dict(reason="max_output_tokens")),
        ]
        # Explicit null (helper's omitted default intentionally creates valid text).
        malformed[11]["output"] = None
        pending = iter(malformed)
        async def next_payload():
            return next(pending)
        self.use_sdk(handler=next_payload)
        captured = io.StringIO()
        with redirect_stdout(captured), redirect_stderr(captured):
            for number in range(1, len(malformed) + 1):
                with self.subTest(case=number):
                    await self.emit(self.event(number))
                    await self.settle()
                    self.assertEqual(self.rows()[-1]["status"], "provider_failed")
        self.assertEqual(len(self.requests), len(malformed))
        self.assertNotIn("SYNTHETIC-PRIVATE", captured.getvalue() + repr(self.app.bot.send_message.await_args_list))
        self.assertNotIn("Synthetic final answer", repr(self.app.bot.send_message.await_args_list))

    async def test_recognized_refusal_wins_over_other_unknown_output(self):
        self.use_sdk(response([dict(type="unknown", id="unknown"), message([refusal(), dict(type="unknown_part")])]))
        await self.emit(self.event())
        await self.settle()
        self.assertEqual(self.rows()[0]["status"], "provider_refused")
        self.assert_notice()

    async def test_commentary_is_validated_but_only_final_or_legacy_text_delivered(self):
        self.use_sdk(response([
            message([text("SYNTHETIC-INTERMEDIATE-PREAMBLE")], phase="commentary"),
            message([text("Final answer.")], phase="final_answer"),
            message([text(" Legacy suffix.")])]))
        await self.emit(self.event())
        await self.settle()
        self.assertEqual(self.rows()[0]["status"], "delivered")
        sent = self.app.bot.send_message.await_args.kwargs["text"]
        self.assertEqual(sent, "Final answer. Legacy suffix.\n\n" + owner.SIGNATURE)
        self.assertNotIn("INTERMEDIATE", sent)
        self.assertEqual(len(self.requests), 1)

    async def test_commentary_only_has_no_final_answer_and_refusal_in_commentary_still_wins(self):
        payloads = iter([
            response([message([text("SYNTHETIC-INTERMEDIATE-PREAMBLE")], phase="commentary")]),
            response([message([refusal()], phase="commentary"), message(phase="final_answer")]),
            response([message([dict(type="output_text", text=17, annotations=[])], phase="commentary"), message()]),
        ])
        async def next_payload():
            return next(payloads)
        self.use_sdk(handler=next_payload)
        for number, expected in enumerate(("provider_failed", "provider_refused", "provider_failed"), 1):
            await self.emit(self.event(number))
            await self.settle()
            self.assertEqual(self.rows()[-1]["status"], expected)
        sent = [call.kwargs["text"] for call in self.app.bot.send_message.await_args_list]
        self.assertEqual(sent[1], REFUSAL_NOTICE)
        self.assertNotIn("INTERMEDIATE", repr(sent))
        self.assertNotIn("Synthetic final answer", repr(sent))
        self.assertEqual(len(self.requests), 3)

    async def test_refused_attempt_cannot_repeat_after_restart(self):
        self.use_sdk(response([message([refusal()])]))
        await self.emit(self.event())
        await self.settle()
        self.assert_notice()
        await main.stop_all_runtimes(self.app)
        another = await self.make_application()
        await self.emit(self.event(app=another), another)
        await self.settle(another)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.rows()[0]["status"], "provider_refused")
        self.assertIn("уже принята", another.bot.send_message.await_args.kwargs["text"])

    async def test_outsider_group_and_business_never_reach_owner_sdk_or_ledger(self):
        self.use_sdk(response([message([refusal()])]))
        for event in (self.event(1, user=202, chat=202), self.event(2, chat=-1, chat_type="supergroup"),
                      self.event(3, kind="business_message"), self.event(4, kind="edited_message")):
            await self.emit(event)
        await self.settle()
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.requests, [])
        self.factory.assert_not_called()
        self.assertNotIn(REFUSAL_NOTICE, repr(self.app.bot.send_message.await_args_list))

    async def test_owner_change_during_refusal_marks_stale_and_sends_nothing(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def blocked():
            entered.set()
            await release.wait()
            return response([message([refusal()])])
        self.use_sdk(handler=blocked)
        await self.emit(self.event())
        await asyncio.wait_for(entered.wait(), 5)
        storage.set_setting("owner_user_id", 202)
        release.set()
        await self.settle()
        self.assertEqual(self.rows()[0]["status"], "stale")
        self.app.bot.send_message.assert_not_awaited()
        self.assertEqual(len(self.requests), 1)

    async def test_refusal_notice_rechecks_owner_after_report_before_sending(self):
        request = owner.OwnerRequest(999, 101, 101, 1, "")
        commands.report_outcome(self.app, owner.OwnerOutcome(request.key, owner.LUNA, "provider_refused", True))
        storage.set_setting("owner_user_id", 202)  # No yield until the delivery gate reads it.
        await self.settle()
        self.app.bot.send_message.assert_not_awaited()
        self.factory.assert_not_called()

    async def test_shutdown_during_refusal_stays_stale_with_no_notice_or_retry(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def blocked():
            entered.set()
            await release.wait()
            return response([message([refusal()])])
        self.use_sdk(handler=blocked)
        await self.emit(self.event())
        await asyncio.wait_for(entered.wait(), 5)
        await self.emit(self.event(2))
        stopping = asyncio.create_task(main.stop_all_runtimes(self.app))
        await self.until(lambda: self.app.bot_data.get("owner_stopping") is True)
        release.set()
        await asyncio.wait_for(stopping, 10)
        self.assertEqual([row["status"] for row in self.rows()], ["stale", "cancelled"])
        self.assertEqual(len(self.requests), 1)
        self.app.bot.send_message.assert_not_awaited()

    async def test_direct_typed_refusal_is_dedicated_and_contains_no_provider_text(self):
        client = self.use_sdk(response([message([refusal()])]))
        policy = commands.policy_from_environment()
        adapter = owner.AsyncOwnerResponse(client, policy)
        with self.assertRaises(owner.OwnerResponseRefused) as caught:
            await adapter(owner.select_model("Synthetic", policy), "Synthetic")
        self.assertEqual(str(caught.exception), "owner_response_refused")
        self.assertIsNone(caught.exception.__cause__)

    async def test_cancelled_sdk_request_propagates_and_never_retries(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def blocked():
            entered.set()
            await release.wait()
            return response()
        client = self.use_sdk(handler=blocked)
        policy = commands.policy_from_environment()
        adapter = owner.AsyncOwnerResponse(client, policy)
        task = asyncio.create_task(adapter(owner.select_model("Synthetic", policy), "Synthetic"))
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.rows(), [])


class ResponseBoundsTests(unittest.TestCase):
    def test_size_type_and_raw_unicode_bounds_fail_with_fixed_errors(self):
        valid = completed_response("Synthetic final answer.")
        samples = [object(), valid.model_copy(update={"output": []}),
                   valid.model_copy(update={"output": valid.output * 65}),
                   completed_response("x" * 3501),
                   valid.model_copy(update={"output": [valid.output[0].model_copy(
                       update={"content": valid.output[0].content * 65})]})]
        for value in samples:
            with self.subTest(value_type=type(value).__name__):
                with self.assertRaises(owner.OwnerTaskRejected) as caught:
                    owner.owner_response_text(value)
                self.assertEqual(str(caught.exception), "invalid_owner_response")


if __name__ == "__main__":
    unittest.main()
