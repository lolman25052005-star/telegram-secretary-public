"""Cross-site simple GET must not occupy an owner authenticated API action."""
import unittest
import test_miniapp_http as fixture
class GetCsrfTests(unittest.IsolatedAsyncioTestCase):
 asyncSetUp=fixture.MiniAppHttpTests.asyncSetUp
 guard=fixture.MiniAppHttpTests.guard
 screen=fixture.MiniAppHttpTests.screen
 action=fixture.MiniAppHttpTests.action
 request=fixture.MiniAppHttpTests.request
 login=fixture.MiniAppHttpTests.login
 authorized=fixture.MiniAppHttpTests.authorized
 async def test_h8_old_webview_get_without_fetch_metadata_requires_csrf(self):
  await self.login()
  response=await self.request('/api/v1/bootstrap',headers=self.authorized(csrf=False))
  self.assertEqual(response.status,403)
  self.service.screen.assert_not_awaited()
  response=await self.request('/api/v1/bootstrap',headers=self.authorized())
  self.assertEqual(response.status,200)
