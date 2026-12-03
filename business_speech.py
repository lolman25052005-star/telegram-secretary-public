"""Exactly one authorized Business voice/text delivery, sharing owner TTS costs."""
import asyncio
from dataclasses import dataclass
import inspect

from business_speech_store import BusinessSpeechStore,BusinessSpeechError,caption
from speech_budget import SpeechError
from speech_telegram import encode_voice

FALLBACK_ERRORS=frozenset({'speech_disabled','speech_busy','speech_monthly_limit','speech_window_limit',
    'speech_daily_limit','speech_model_expired','speech_provider_error','speech_invalid_audio',
    'speech_timeout','speech_unavailable','speech_text_limit'})


@dataclass(frozen=True)
class SpeechDeliveryResult:
    handled: bool
    sent: object=None


class BusinessSpeech:
    def __init__(self,store,speech,*,enabled=False,encoder=encode_voice):
        self.store=store;self.speech=speech;self.enabled=enabled;self.encoder=encoder

    @property
    def available(self):return self.enabled and self.speech is not None and self.speech.available

    async def deliver(self,*,key,message_ids,text,policy_token,current,authorize,bot):
        """Callbacks retain the ORIGINAL analysis leases; no refreshed authority."""
        if not self.enabled:return SpeechDeliveryResult(False)
        lease=None;started=False
        def local():
            try:return current() is True and (lease is None or self.store.current(lease))
            except Exception:return False
        async def permitted():
            if not local():return False
            allowed=authorize()
            if inspect.isawaitable(allowed):allowed=await allowed
            return allowed is True and local()
        try:
            if self.store.exists(key,message_ids):return SpeechDeliveryResult(True)
            preference=self.store.preference(key)
            if not self.available or not preference.enabled or caption(text) is None:
                return SpeechDeliveryResult(False)
            if not local():return SpeechDeliveryResult(True)
            lease=self.store.prepare(key,message_ids,text,preference,policy_token)
            if lease is None:return SpeechDeliveryResult(True)
            if not await permitted():return SpeechDeliveryResult(True)
            saved=self.store.body(lease);encoded=None
            try:
                audio=await self.speech.speak(key.owner_id,lease.answer_id,saved,current=local)
                if not local():return SpeechDeliveryResult(True)
                encoded=await self.encoder(audio)
            except SpeechError as error:
                if error.reason not in FALLBACK_ERRORS:return SpeechDeliveryResult(True)
            if not await permitted():return SpeechDeliveryResult(True)
            # This CAS and the one SDK invocation have no intervening await.
            saved=self.store.claim_send(lease,'voice' if encoded is not None else 'text')
            started=True
            kwargs=dict(chat_id=key.chat_id,business_connection_id=key.connection_id,
                parse_mode=None,read_timeout=20,write_timeout=20,connect_timeout=10,pool_timeout=5)
            async with asyncio.timeout(30):
                if encoded is not None:
                    sent=await bot.send_voice(voice=encoded.data,caption=caption(saved),
                        duration=round(encoded.duration_seconds),filename=encoded.filename,**kwargs)
                else:sent=await bot.send_message(text=saved,**kwargs)
            # An archive/receipt failure after acknowledgement cannot justify a
            # second delivery. Caller receives the acknowledgement either way.
            try:self.store.finish(lease,getattr(sent,'message_id',None))
            except BusinessSpeechError:pass
            return SpeechDeliveryResult(True,sent)
        except asyncio.CancelledError:
            raise
        except Exception:
            return SpeechDeliveryResult(True)
        finally:
            if lease is not None:
                try:
                    if started:self.store.finish(lease)
                    else:self.store.cancel(lease)
                except BusinessSpeechError:pass
                if self.speech is not None:self.speech.discard(key.owner_id,lease.answer_id)


def initialize_business_speech(application):
    """Trusted startup; a disabled feature does not enable any reply or grant."""
    import os
    from speech_output import shared_speech_output
    if 'business_speech' in application.bot_data:return application.bot_data['business_speech']
    flag=os.environ.get('SECRETARY_BUSINESS_SPEECH_ENABLED','0')
    service=None
    try:
        if flag not in {'0','1'}:raise BusinessSpeechError('business_speech_invalid')
        store=BusinessSpeechStore();store.recover()
        service=BusinessSpeech(store,shared_speech_output(application),enabled=flag=='1')
    except Exception:print('Business speech unavailable; text remains active.')
    application.bot_data['business_speech']=service
    return service
