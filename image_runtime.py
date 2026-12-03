"""Photo input hooks for the existing authenticated Business runtime.

No polling, network clients, paths supplied by messages, or independent sends.
All generated text returns to the ordinary context/timing/reply authority path.
"""
import asyncio

import storage
from image_pipeline import ImageDescriptor, ImageRejected, validate_descriptor


def descriptor(event, owner_id):
    photos = getattr(event, 'photo', None)
    if not photos:
        raise ImageRejected('image_invalid_identity')
    photo = photos[-1]
    image = ImageDescriptor(owner_id, event.business_connection_id, event.chat.id,
        event.message_id, photo.file_id, photo.file_unique_id, photo.file_size)
    validate_descriptor(image)
    return image


async def archived_image_bytes(image, maximum):
    validate_descriptor(image)
    # Reuses the path/reparse/connection/deleted-message checks of the existing
    # archive reader; source='photo' must match the exact registered message.
    from voice_runtime import _read_archive
    try:
        return await asyncio.to_thread(_read_archive, image, maximum)
    except Exception:
        raise ImageRejected('image_archive_unavailable') from None


class ImageRuntimeMixin:
    def _image_descriptor(self, event, owner_id):
        service = getattr(self, 'image_service', None)
        if service is None or not service.policy.enabled or not getattr(event, 'photo', None):
            return None
        try:
            return descriptor(event, owner_id)
        except (ImageRejected, AttributeError, TypeError):
            return None

    async def _process_image(self, event, image, media_task, context, state, cancellation, order,
                             grok_lease=None, *, reply_admitted=True, archive_epoch=None, memory_epoch=None):
        def guard(_stage):
            if (self.closing or storage.get_setting('owner_user_id') != str(state.owner_id)
                    or state.archive_epoch != archive_epoch or state.memory_epoch != memory_epoch
                    or order <= state.academic_cutoff_order):
                return False
            snapshot = self._dialog_snapshot(state)
            if snapshot is None or snapshot.excluded or not self._admitted_controls(state,snapshot):
                return False
            row = storage.get_message(event.chat.id, event.message_id)
            return (row is not None and row['business_connection_id'] == state.key[0]
                    and not row['deleted'] and row['sender_id'] in (state.owner_id, event.chat.id)
                    and row['media_type'] == 'photo')
        async def authorize():
            return await self._trusted_connection(context, state.key[0], require_reply=False)
        try:
            await asyncio.shield(media_task)
            if not guard('archive_complete') or not await authorize() or not guard('admission'):
                raise ImageRejected('image_stale_or_forbidden')
            from abuse_limits import RequestScope, admit_work, bind_scope
            admit_work('image', state.owner_id, image.business_connection_id, image.chat_id,
                       str(image.message_id), fingerprint=image.file_unique_id, size=image.declared_bytes)
            self.analysis_used = True
            with bind_scope(RequestScope(state.owner_id, image.business_connection_id, image.chat_id,
                                          'media:' + str(image.message_id))):
                result = await self.image_service.process(image, guard=guard, authorize=authorize)
            if not guard('before_memory') or not await authorize() or not guard('after_authorize'):
                raise ImageRejected('image_stale_or_forbidden')
            text = '\n\n'.join(part for part in (getattr(event, 'caption', None), result.text) if part)
            if self.memory is not None:
                role = 'owner' if event.from_user.id == state.owner_id else 'human'
                self.memory.remember(self._dialog_key(state), event.message_id, role, text, voice=False)
            if (not reply_admitted or event.from_user.id == state.owner_id or not self._allowed(state)
                    or state.cancellation != cancellation or order <= state.discard_through_order
                    or not self._grok_lease_current(state, grok_lease)):
                return
            if not self._eligible_text(text, state):
                self._reject_voice(state, cancellation, order)
                return
            self._add_pending(event, text, order, context, state, grok_lease)
        except Exception as error:
            self._reject_voice(state, cancellation, order)
            from abuse_limits import AbuseRejected
            if isinstance(error, AbuseRejected) and guard('quota_notice'):
                await self._abuse_status_notice(context, state, error)
            print('Image processing unavailable; archive retained and no automatic retry.')
