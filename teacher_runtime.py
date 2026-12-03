"""Business intake, read-only polling of known mail threads and owner review commands."""
import asyncio
import os
import re

from dialog_memory import DialogKey
from teacher_correspondence import (TeacherCorrespondence, START, STATUS, PERSONAL, CONFIRM, SENT_QUESTION, POSSIBLE,
                                    receipt, relay_text, status_text)


def feature_on():
    return os.getenv('SECRETARY_TEACHER_MAIL')=='1'


def make_route(application):
    if not feature_on():
        return None
    from teacher_directory import TeacherDirectory
    from teacher_gmail import TeacherGmail
    route=application.bot_data.get('teacher_route')
    if route is None:
        route=TeacherCorrespondence(TeacherDirectory(),TeacherGmail(application))
        application.bot_data['teacher_route']=route
    return route


def guarded(runtime,route,state,snapshot,version):
    if (snapshot is None or runtime.memory is None or runtime.privacy is None or runtime.personalization is None):
        return lambda:False
    key=snapshot.key
    grant=route.eligible(key)
    policy=runtime._personal_policy(snapshot)
    privacy=runtime._privacy_snapshot(snapshot)
    epoch=runtime.connection_epoch(key.connection_id)
    def current():
        return bool(grant and feature_on() and route.eligible(key)==grant and runtime._allowed(state,version)
            and not state.ingesting and runtime.connection_epoch(key.connection_id)==epoch
            and runtime.memory.is_current(snapshot) and not snapshot.excluded
            and policy and policy.authority.get('ordinary_reply') is True
            and runtime._personal_current(policy) and runtime._privacy_current(privacy,snapshot))
    return current


async def handle_teacher_input(runtime, context, state, version, snapshot, batch):
    route=runtime.teacher_route
    if route is None or not batch or snapshot is None or not feature_on():
        return False
    key=snapshot.key
    # Commands nested in a document, quote or forwarded announcement cannot dispatch mail.
    if any(item.video_ids or getattr(item.message,'text',None)!=item.text
            or any(getattr(item.message,k,None) for k in ('forward_origin','via_bot','quote','external_reply','reply_to_message'))
            or getattr(getattr(item.message,'from_user',None),'id',None)!=key.chat_id
            or getattr(getattr(item.message,'from_user',None),'is_bot',True) for item in batch):
        return False
    first=batch[0].text.strip()
    explicit=bool(START.match(first) or PERSONAL.match(first) or SENT_QUESTION.match(first)
                  or first.casefold().strip(' .!?') in STATUS|{CONFIRM})
    key_grant=None
    try:
        key_grant=route.eligible(key)
        if not key_grant:return False
        route.cases.reopen_delivery(key)
        if not explicit and not route.cases.latest(key,draft=True):
            return False
        current=guarded(runtime,route,state,snapshot,version)
        if not current() or not await runtime._trusted_connection(context,key.connection_id,require_reply=True) or not current():
            return False
        body=None
        handled=[]
        for item in batch:
            if handled and item.text.strip().casefold().strip(' .!?')==CONFIRM:
                # The first confirmation must follow a previously visible preview.
                handled.append(item)
                continue
            history=()
            if SENT_QUESTION.match(item.text.strip()):
                lease=runtime._privacy_snapshot(snapshot)
                rows=runtime.memory.short_memory_entries(snapshot,
                    exclude_ids={p.message.message_id for p in batch},before_message_id=item.message.message_id,
                    after_sequence=lease.history_after_sequence if lease and lease.managed else None)
                history=tuple((r.role,r.text) for r in rows[-8:])
            draft_before=route.cases.latest(key,draft=True)
            reply=await route.intake(key,item.message.message_id,item.text,current,history=history)
            if reply is None:break
            handled.append(item)
            if reply:body=reply
            if reply==POSSIBLE and current():
                candidate=route.cases.latest(key)
                if candidate and candidate['state']=='manual_possible' and (draft_before or candidate['anchor']==item.message.message_id):
                    await owner_notice(context,candidate,'Студент спросил, отправлялось ли письмо. Сверь похожую тему в почте: '+
                                       candidate['name']+' — '+candidate['question'])
            if reply and draft_before and item.text.strip().casefold().strip(' .!?')==CONFIRM and current():
                confirmed=route.cases.latest(key)
                if confirmed and confirmed['id']==draft_before['id'] and confirmed['state']=='uncertain':
                    await uncertain_notice(route,context,confirmed)
                if confirmed and confirmed['id']==draft_before['id'] and confirmed['state']=='waiting' and reply==receipt(confirmed):
                    await owner_notice(context,confirmed,'Письмо преподавателю '+confirmed['name']+
                        ' подтверждено в «Отправленных». Вопрос: '+confirmed['question'])
        if not handled:return False
        batch=handled
        if body and current():
            await runtime._fixed_peer_reply(context,state,version,snapshot,batch,body)
    except Exception:
        # A possibly dispatched email cannot fall through as a new owner promise.
        if not (key_grant and explicit):return False
        if runtime._allowed(state,version):
            await runtime._fixed_peer_reply(context,state,version,snapshot,batch,
                                      'Сейчас не удалось проверить обращение к преподавателю')
    for pending in batch:
        if state.pending.get(pending.message.message_id) is pending:
            state.pending.pop(pending.message.message_id,None)
    if not state.pending:
        state.unanswered_since=None
    return True


async def owner_notice(context, row, message):
    from business_runtime import configured_owner
    if configured_owner()!=row['owner']:return
    try:
        link=('\nhttps://mail.google.com/mail/u/0/#sent/'+row['thread_id']
              if row['thread_id'] and re.fullmatch('[A-Za-z0-9_-]{1,128}',row['thread_id']) else '')
        details=('\nПроверить обращение: /teacher_cases TS-'+row['id'] if row['state']=='manual_possible'
                 else '\n\nНайти переписку в Gmail: TS-'+row['id']+link+'\nОткрыть обращения: /teacher_cases')
        await context.bot.send_message(chat_id=row['owner'],text=message+details,
                                      parse_mode=None,disable_web_page_preview=True)
    except Exception:
        # The durable review inbox remains available without repeating a notification.
        pass


async def uncertain_notice(route,context,row):
    if row['state']=='uncertain' and route.cases.claim_uncertain_notice(row):
        await owner_notice(context,row,'Не удалось подтвердить отправку письма преподавателю '+row['name']+
            '. Повторно письмо не отправляю. Проверь его в отправленных по номеру обращения.')


async def process_case(route,context,runtime,row):
    from business_runtime import configured_owner,Conversation
    key=DialogKey(row['owner'],row['connection'],row['peer'])
    if not feature_on() or configured_owner()!=key.owner_id:
        return
    grant=route.eligible(key)
    if not grant:
        route.cases.transition(row,row['state'],'revoked',answer='')
        return
    if not route.mailbox.ready:
        await uncertain_notice(route,context,row)
        return
    state=runtime.conversations.get((key.connection_id,key.chat_id))
    if state is not None and (state.ingesting or state.pending or state.worker and not state.worker.done()):
        return
    if state is None:
        state=Conversation((key.connection_id,key.chat_id),owner_id=key.owner_id)
        state.reply_timing=runtime._reply_timing_policy(key.owner_id,state.key)
    snapshot=runtime._dialog_snapshot(state)
    if snapshot is None or snapshot.excluded:
        route.cases.transition(row,row['state'],'revoked',answer='')
        return
    check=guarded(runtime,route,state,snapshot,state.version)
    privacy=runtime._privacy_snapshot(snapshot)
    policy=runtime._personal_policy(snapshot)
    history_epoch=state.history_epoch
    connection_epoch=runtime.connection_epoch(key.connection_id)
    def remember_delivery(result,text):
        durable_state=runtime.conversations.get(state.key,state)
        if (route.eligible(key)==grant and connection_epoch==runtime.connection_epoch(key.connection_id)
                and feature_on()):
            runtime._remember_delivered(durable_state,snapshot,privacy,policy,history_epoch,result,text,row['anchor'])
    def active():
        existing=runtime.conversations.get(state.key)
        return check() and (existing is None or existing is state and not existing.pending and not existing.ingesting)
    if not active():return
    if row['state']=='uncertain' or row['state'] in {'waiting','sent_notice'} and not row['sent_verified']:
        try:
            sent=await route.mailbox.find_sent(request_id=row['id'],teacher_email=row['email'])
        except Exception:
            sent=None
        if (sent and active() and (not row['gmail_id'] or row['gmail_id']==sent.message_id and row['thread_id']==sent.thread_id)
                and route.cases.transition(row,row['state'],'sent_notice',gmail_id=sent.message_id,
                                           thread_id=sent.thread_id,rfc_id=sent.rfc_id,sent_verified=1)):
            await owner_notice(context,route.cases.by_id(key.owner_id,row['id']),
                               'Проверка «Отправленных» подтвердила письмо преподавателю '+row['name'])
        elif active():
            await uncertain_notice(route,context,row)
        return
    if row['state']=='sent_notice':
        if not await runtime._trusted_connection(context,key.connection_id,require_reply=True) or not active():return
        if not route.cases.transition(row,'sent_notice','notifying'):return
        try:
            if active():
                text=receipt(row)
                result=await context.bot.send_message(chat_id=key.chat_id,business_connection_id=key.connection_id,
                                               text=text,parse_mode=None,disable_web_page_preview=True)
                remember_delivery(result,text)
        finally:
            route.cases.transition(row,'notifying','waiting')
        return
    if row['state']=='waiting':
        replies=await route.mailbox.replies(teacher_email=row['email'],thread_id=row['thread_id'],
                          sent_message_id=row['gmail_id'],sent_rfc_id=row['rfc_id'])
        if not active() or not replies:return
        # Conflicting/multiple replies are reviewed together in the actual Gmail thread.
        reply=replies[-1]
        body=relay_text(row['name'],row['question'],reply.text) if len(replies)==1 else ''
        target='answer' if body else 'review'
        if not route.cases.transition(row,'waiting',target,reply_id=reply.message_id,answer=body):return
        if not body:
            await owner_notice(context,row,'Преподаватель ответил. Проверь письмо в Gmail и выбери, что передать студенту.')
            return
        row=route.cases.by_id(key.owner_id,row['id'])
    if row['state']!='answer' or not active():return
    if not await runtime._trusted_connection(context,key.connection_id,require_reply=True) or not active():return
    if not route.cases.transition(row,'answer','delivering'):return
    from telegram.error import BadRequest, Forbidden, RetryAfter
    try:
        if not active():
            route.cases.transition(row,'delivering','answer')
            return
        result=await context.bot.send_message(chat_id=key.chat_id,business_connection_id=key.connection_id,
                text=row['answer'],parse_mode=None,disable_web_page_preview=True)
        if type(getattr(result,'message_id',None)) is not int:raise RuntimeError('Delivery unconfirmed')
    except (BadRequest,Forbidden,RetryAfter):
        # Telegram Business can reply only in its allowed window. A new inbound
        # message re-opens those cases; periodic workers do not keep re-sending.
        route.cases.transition(row,'delivering','next_contact')
        await owner_notice(context,row,'Telegram не принял ответ. Он сохранён до следующего сообщения студента.')
        return
    except Exception:
        if route.cases.transition(row,'delivering','delivery_unknown'):
            await owner_notice(context,row,'Telegram не подтвердил доставку ответа. Проверь диалог перед повторной отправкой.')
        return
    route.cases.transition(row,'delivering','done',answer='')
    remember_delivery(result,row['answer'])


async def poll_teacher_cases(context,runtime_getter):
    from business_runtime import configured_owner
    route=make_route(context.application)
    owner=configured_owner()
    if not owner or not route or route.poll_lock.locked():return
    async with route.poll_lock:
        for row in route.cases.poll_batch(owner):
            try:
                await process_case(route,context,runtime_getter(context),row)
            except Exception:
                # Transient retrieval failures leave the read-only continuation pending.
                continue


def register(application,runtime_getter):
    if not feature_on():return
    from business_runtime import configured_owner
    from telegram.ext import CommandHandler,filters
    async def inbox(update,context):
        msg=update.effective_message
        owner=configured_owner()
        if (not owner or msg is None or msg.chat.type!='private' or msg.chat.id!=owner or
                not msg.from_user or msg.from_user.is_bot or msg.from_user.id!=owner or msg.business_connection_id):
            return
        route=make_route(context.application)
        if route is None:return
        args=context.args
        if not args:
            rows=route.cases.reviews(owner)
            body=('Обращений для ручной проверки нет' if not rows else
              'Обращения к преподавателям:\n\n'+'\n\n'.join(
                  f"{r['id']} · {r['name']}\n{r['question']}\n{status_text(r)}" for r in rows)+
              '\n\nЕсли ты проверил отправленные и письма с этим вопросом нет, разреши студенту подтвердить новый черновик:\n'
              '/teacher_cases НОМЕР письма нет\nПередать свою редакцию в ожидающий диалог:\n'
              '/teacher_cases НОМЕР Текст для студента\nЗакрыть: /teacher_cases НОМЕР закрыть')
            receipts=route.cases.receipts(owner)
            if receipts:
                body+='\n\nПодтверждены в «Отправленных» Gmail:\n'+'\n'.join(
                    f"{row['name']} · TS-{row['id']}\n{row['question']}" for row in receipts)
        else:
            token=args[0].removeprefix('TS-')
            row=route.cases.by_id(owner,token) if re.fullmatch(r'[a-f0-9]{24}',token) else None
            text=' '.join(args[1:]).strip()
            if row and not text:
                body=f"{row['name']}\n{row['question']}\n{status_text(row)}"
                if row['sent_verified']:
                    body+='\nВ Gmail: https://mail.google.com/mail/u/0/#sent/'+row['thread_id']
            elif row and text.casefold()=='письма нет':
                ok=(route.eligible(DialogKey(owner,row['connection'],row['peer']))
                    and route.cases.reviewed_no_match(owner,token))
                body=('Проверка учтена. Студент может запросить статус обращения и подтвердить отправку'
                      if ok else 'Этот черновик нельзя открыть для отправки. Проверь статус обращения')
            elif row is None or (row['state'] not in {'review','uncertain','delivery_unknown','manual_possible'}
                                 and not (row['state']=='confirm' and row['check_sent']==3)):
                body='Обращение для ручной проверки не найдено'
            elif text.casefold()=='закрыть':
                ok=route.cases.transition(row,row['state'],'cancelled',answer='')
                body='Обращение закрыто' if ok else 'Состояние обращения изменилось'
            elif row['state'] in {'review','manual_possible'} and 2<=len(text)<=1200 and route.eligible(DialogKey(owner,row['connection'],row['peer'])):
                ok=route.cases.transition(row,row['state'],'answer',answer=text)
                body='Твоя редакция сохранена для отправки студенту' if ok else 'Состояние обращения изменилось'
            else:
                body='Проверь статус и введи текст для передачи или слово «закрыть»'
        await msg.reply_text(body[:4000],parse_mode=None,disable_web_page_preview=True)
    application.add_handler(CommandHandler('teacher_cases',inbox,filters=filters.UpdateType.MESSAGE & filters.ChatType.PRIVATE),group=-3)
    if application.job_queue is not None:
        async def tick(context):
            await poll_teacher_cases(context,runtime_getter)
        application.job_queue.run_repeating(tick,interval=90,first=50,name='teacher_cases',job_kwargs={'max_instances':1})
