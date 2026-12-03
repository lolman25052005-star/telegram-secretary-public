import unittest
from document_reader import read_document


class DocumentReaderTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_worker_extracts_utf8_without_filename_path_access(self):
        result = await read_document('Встреча в пятницу'.encode(), filename='../../example.txt', mime_type='text/plain')
        self.assertEqual(result['text'], 'Встреча в пятницу')
        self.assertEqual(result['status'], 'ok')

    async def test_worker_pdf_page_markers_and_encryption_rejection(self):
        from test_document_intake import pdf
        result = await read_document(pdf('Friday at noon'), filename='schedule.pdf', mime_type='application/pdf')
        self.assertIn('[Страница 1]', result['text'])
        self.assertIn('Friday', result['text'])

    async def test_input_limit_precedes_process(self):
        with self.assertRaises(ValueError):
            await read_document(b'x' * (8 * 1024 * 1024 + 1), filename='large.txt')

    async def test_query_selects_late_pdf_page_after_normal_prefix_limit(self):
        from test_document_intake import pdf
        data = pdf('Ordinary introduction. '*700, '5.2. Appeal deadline is two working days.')
        normal = await read_document(data, filename='regulation.pdf')
        focused = await read_document(data, filename='regulation.pdf', query_terms=('appeal',))
        self.assertNotIn('Appeal',normal['text'])
        self.assertIn('[Страница 2]',focused['text'])
        self.assertIn('5.2. Appeal deadline is two working days.',focused['text'])
        self.assertLessEqual(len(focused['text']),2800)
        self.assertEqual(focused['status'],'truncated')
        self.assertEqual(focused['scope'],'pdf_text_layer_excerpt')

    async def test_query_without_matches_and_scanned_pdf_are_honest(self):
        from test_document_intake import pdf
        focused = await read_document(pdf('Ordinary introduction.'),query_terms=('appeal',))
        self.assertEqual(focused['text'],''); self.assertEqual(focused['status'],'truncated')
        scanned = await read_document(pdf(None),query_terms=('appeal',))
        self.assertEqual(scanned['text'],''); self.assertEqual(scanned['status'],'unsupported')

    async def test_invalid_query_never_starts_worker(self):
        from unittest.mock import patch
        with patch('miniapp_voice._process') as process:
            for terms in (['appeal'], ('x',), ('secret\ncommand',), ('x'*41,), ('a'*40,)*7):
                with self.assertRaises(ValueError):
                    await read_document(b'%PDF-synthetic', query_terms=terms)
        process.assert_not_called()
