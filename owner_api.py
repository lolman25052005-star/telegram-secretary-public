"""Lazy owner-task client using the application's existing mounted key configuration."""
from owner_tasks import AsyncOwnerResponse, OwnerTaskRejected, select_model


def create_client(policy):
    from provider_clients import AsyncOpenAI, reply_timeout
    from config import OPENAI_API_KEY
    return AsyncOpenAI(api_key=OPENAI_API_KEY, timeout=reply_timeout(policy.request_timeout), max_retries=0)


class OwnerProvider:
    def __init__(self, policy):
        self.policy = policy
        self.client = None
        self.adapter = None

    async def __call__(self, selection, text, *, context_text=None, academic_context=None):
        if not self.policy.enabled:
            raise OwnerTaskRejected("owner_tasks_disabled")
        if selection != select_model(text, self.policy, context_text=context_text,academic_context=academic_context):
            raise OwnerTaskRejected('owner_route_mismatch')
        if self.client is None:
            self.client = create_client(self.policy)
            self.adapter = AsyncOwnerResponse(self.client, self.policy)
        return await self.adapter(selection, text, context_text=context_text,academic_context=academic_context)

    async def close(self):
        client, self.client, self.adapter = self.client, None, None
        if client is not None:
            await client.close()
