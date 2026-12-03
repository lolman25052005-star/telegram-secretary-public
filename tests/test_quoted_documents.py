"""Real inert file bytes and subprocess reader; Telegram transport is synthetic."""
from contextlib import closing
from datetime import datetime, timezone
import sqlite3
import unittest
from unittest.mock import AsyncMock, patch
import zipfile

from telegram import Chat, Document, Message, Update, User
from document_reader import read_document
import test_document_runtime as fixture
from test_document_intake import docx, pdf, WORD


class QuotedDocumentsTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.DocumentRuntimeTests.asyncSetUp
    cleanup_runtime = fixture.DocumentRuntimeTests.cleanup_runtime
    new_runtime = fixture.DocumentRuntimeTests.new_runtime
    event = fixture.DocumentRuntimeTests.event
    replies = fixture.DocumentRuntimeTests.replies
    notices = fixture.DocumentRuntimeTests.notices
    emit = fixture.DocumentRuntimeTests.emit
    settle = fixture.DocumentRuntimeTests.settle
    until = fixture.DocumentRuntimeTests.until
    key = fixture.DocumentRuntimeTests.key
    save_audio = fixture.DocumentRuntimeTests.save_audio
    flush = fixture.DocumentRuntimeTests.flush

    def incoming(self, n, **fields):
        m = Message(n,datetime.now(timezone.utc),Chat(202,'private'),from_user=User(202,'Synthetic',False),
                    business_connection_id='connection-a',**fields)
        return Update(n,business_message=m)

    async def upload(self, data, filename, caption):
        changes = patch.dict(fixture.ns, read_document=read_document,
                             archived_bytes=AsyncMock(return_value=data))
        changes.start(); self.addCleanup(changes.stop)
        message = self.incoming(1, caption=caption,
            document=Document('fake','fake-unique',file_name=filename,file_size=len(data)))
        await self.emit(message); await self.flush()
        return message.business_message

    async def test_late_docx_clause_is_read_on_caption_and_not_saved_as_canonical_prefix(self):
        content='Длинное вступление. '*1100+'\nВозврат проводится в течение двух рабочих дней.'
        raw=docx(f'<w:document xmlns:w="{WORD}"><w:body><w:p><w:r><w:t>{content}'
                 '</w:t></w:r></w:p></w:body></w:document>',compression=zipfile.ZIP_STORED)
        await self.upload(raw,'terms.docx','Каков порядок возврата?')
        self.assertIn('двух рабочих дней',self.dialog_ai.await_args.args[0].text)
        item=self.catalog().search(101,'terms')[0]
        self.assertNotIn('двух рабочих дней',self.catalog().get(101,item['asset_id'])['extracted_text'])

    async def test_quoted_pdf_looks_up_late_page_and_promotes_only_automatic_mode(self):
        raw=pdf('Introduction. '*1150,'Appeal deadline is seven days.')
        original=await self.upload(raw,'terms.pdf','Посмотри документ')
        self.assertNotIn('seven days',self.dialog_ai.await_args.args[0].text)
        await self.emit(self.incoming(2,text='What is the appeal deadline?',reply_to_message=original))
        await self.flush()
        request=self.dialog_ai.await_args.args[0]
        self.assertIn('[Страница 2]',request.text)
        self.assertIn('seven days',request.text)
        self.assertEqual(request.mode,'sol')
        self.assertTrue(request.has_attachments)

    async def test_quoted_text_uses_unchanged_scoped_source_and_rejects_edited_or_foreign(self):
        raw=('Введение. '*1900+'\nТермин лимнология приведён в приложении.').encode()
        original=await self.upload(raw,'term.txt','Посмотри документ')
        await self.emit(self.incoming(2,text='Где термин лимнология?',reply_to_message=original))
        await self.flush()
        self.assertIn('приведён в приложении',self.dialog_ai.await_args.args[0].text)
        foreign=Message(1,datetime.now(timezone.utc),Chat(303,'private'),from_user=User(303,'Synthetic',False),
                        business_connection_id='connection-a',document=original.document)
        self.dialog_ai.reset_mock()
        await self.emit(self.incoming(3,text='А где лимнология?',reply_to_message=foreign))
        await self.flush()
        self.dialog_ai.assert_not_awaited()
        with closing(sqlite3.connect(fixture.fixture.storage.DB_PATH)) as db,db:
            db.execute("UPDATE messages SET current_text='изменилось' WHERE chat_id=202 AND message_id=1")
        await self.emit(self.incoming(4,text='Где приложение?',reply_to_message=original))
        await self.flush()
        self.dialog_ai.assert_not_awaited()
        self.assertIn('ещё раз',self.replies()[-1]['text'])

    async def test_empty_text_layer_reports_unreadable(self):
        await self.upload(b'  \r\n','empty.txt','Проверь срок')
        self.assertIn('Содержимое не прочитано',self.dialog_ai.await_args.args[0].text)

    async def test_zero_byte_document_explains_missing_content(self):
        await self.upload(b'','empty.txt','Посмотри приложение')
        self.assertIn('пустой файл',self.dialog_ai.await_args.args[0].text)

    async def test_deletion_during_model_response_stops_delivery(self):
        original=await self.upload('Термин упомянут в разделе о водоёмах.'.encode(),'term.txt','Посмотри')
        previous_count=len(self.replies())
        def remove_while_reading(request):
            self.assertIn('о водоёмах',request.text)
            with closing(sqlite3.connect(fixture.fixture.storage.DB_PATH)) as db,db:
                db.execute('UPDATE messages SET deleted=1 WHERE chat_id=202 AND message_id=1')
            return self.dialog_ai.return_value
        self.dialog_ai.side_effect=remove_while_reading
        await self.emit(self.incoming(2,text='Где определение?',reply_to_message=original))
        await self.flush()
        self.assertEqual(len(self.replies()),previous_count)
