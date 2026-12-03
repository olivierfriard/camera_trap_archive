"""Check legacy codes, shared series, camera initials and scoped suggestions."""

import os
import threading
import unittest
from datetime import date
from pathlib import Path

from dotenv import dotenv_values
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url

import test_admin_visibility as visibility
from sighting_codes import SightingCodeError, next_sighting_code


class SightingCodeTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://')
        self.addCleanup(self.engine.dispose)
        self.conn = self.engine.connect()
        self.addCleanup(self.conn.close)
        self.conn.execute(text('CREATE TABLE sighting (code TEXT)'))
        self.camera = dict(nome=' Mario ', cognome='Rossi')

    def insert(self, *codes):
        self.conn.execute(text('INSERT INTO sighting VALUES (:code)'), [{'code': value} for value in codes])

    def next(self, **kwargs):
        return next_sighting_code(self.conn, date(2026, 12, 2), 'UNI', self.camera, **kwargs)

    def test_exact_format_and_shared_series_across_camera_initials(self):
        self.assertEqual(self.next(), 'A261202UNIMR01')
        self.insert('A261202UNIAB01')
        self.assertEqual(self.next(), 'A261202UNIMR02')
        self.insert('A261202UNIMR02')
        self.assertEqual(self.next(), 'A261202UNIMR03')

    def test_legacy_unnumbered_and_numbered_sightings_count(self):
        self.insert('A261202UNI', 'A261202UNI01')
        self.assertEqual(self.next(), 'A261202UNIMR03')

    def test_gaps_do_not_reuse_an_existing_serial(self):
        self.insert('A261202UNIAB02', 'A261202UNICD08')
        self.assertEqual(self.next(), 'A261202UNIMR09')

    def test_other_date_and_user_prefix_are_excluded(self):
        self.insert('A261201UNIMR99', 'A261202OTHMR99')
        self.assertEqual(self.next(), 'A261202UNIMR01')

    def test_initials_handle_missing_names_and_unicode(self):
        self.camera = dict(nome='', cognome=' Évrard ')
        self.assertEqual(self.next(), 'A261202UNIÉ01')
        self.camera = dict(nome=None, cognome=None)
        self.assertEqual(self.next(), 'A261202UNI01')

    def test_two_digit_limit_and_missing_user_code_are_reported(self):
        self.insert('A261202UNIMR99')
        with self.assertRaisesRegex(SightingCodeError, 'esauriti'):
            self.next()
        with self.assertRaisesRegex(SightingCodeError, 'codice utente'):
            next_sighting_code(self.conn, date(2026, 12, 2), '', self.camera)

    def test_user_code_wildcards_are_literals(self):
        self.insert('A261202UXMR99', 'A261202U_MR03')
        result = next_sighting_code(self.conn, date(2026, 12, 2), 'U_', self.camera)
        self.assertEqual(result, 'A261202U_MR04')


class SightingCodeRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        visibility.AdminVisibilityTests.setUpClass()

    @classmethod
    def tearDownClass(cls):
        visibility.AdminVisibilityTests.tearDownClass()

    def setUp(self):
        self.fixture = visibility.AdminVisibilityTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.fixture.login('alice')
        self.url = self.fixture.prefix + '/next_sighting_code'
        with self.fixture.database.begin() as conn:
            conn.execute(text("UPDATE fototrappole SET nome='Mario', cognome='Rossi' WHERE operator='alice'"))

    def test_owned_camera_suggestion_reads_table_without_inserting(self):
        with self.fixture.database.begin() as conn:
            conn.execute(text("UPDATE sighting SET code='A261202TAB01' WHERE operator='alice'"))
        response = self.fixture.client.get(self.url, query_string=dict(date='2026-12-02', camtrap_id='FT01', code='FORGED'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['code'], 'A261202TMR02')
        with self.fixture.database.connect() as conn:
            self.assertEqual(conn.execute(text('SELECT COUNT(*) FROM sighting')).scalar(), 4)

    def test_authentication_scope_invalid_dates_and_exhaustion(self):
        self.assertEqual(self.fixture.main.app.test_client().get(self.url).status_code, 302)
        for value in ('2026-02-30', '20261202', '2026-1-2', ''):
            self.assertEqual(self.fixture.client.get(self.url, query_string=dict(date=value, camtrap_id='FT01')).status_code, 400)
        self.assertEqual(self.fixture.client.get(self.url, query_string=dict(date='2026-12-02', camtrap_id='ADM01')).status_code, 404)
        with self.fixture.database.begin() as conn:
            conn.execute(text("UPDATE sighting SET code='A261202TMR99' WHERE operator='alice'"))
        response = self.fixture.client.get(self.url, query_string=dict(date='2026-12-02', camtrap_id='FT01'))
        self.assertEqual(response.status_code, 409)
        self.assertIn('esauriti', response.json['error'])


@unittest.skipUnless(os.environ.get('CAMERATRAP_TEST_POSTGRES') == '1', 'Opt-in PostgreSQL tests')
class SightingCodeLockTests(unittest.TestCase):
    def test_series_lock_is_held_until_transaction_ends(self):
        config = dotenv_values(Path(__file__).resolve().parent.parent / '.env')
        engine = create_engine(make_url(config['db_url']).set(password=None), connect_args={'connect_timeout':5})
        first = engine.connect()
        waiting, finished = threading.Event(), threading.Event()
        results, errors = [], []
        worker = None
        try:
            first.execute(text('CREATE TEMP TABLE sighting (code TEXT) ON COMMIT DROP'))
            self.assertEqual(next_sighting_code(first, date(2026, 12, 2), 'TEST-LOCK', dict(nome='A', cognome='B'), lock=True),
                             'A261202TEST-LOCKAB01')

            def allocate():
                try:
                    with engine.begin() as conn:
                        conn.execute(text("SET LOCAL statement_timeout='5s'"))
                        conn.execute(text('CREATE TEMP TABLE sighting (code TEXT) ON COMMIT DROP'))
                        def before_execute(conn, cursor, statement, parameters, context, executemany):
                            if 'pg_advisory_xact_lock' in statement:
                                waiting.set()
                        event.listen(conn, 'before_cursor_execute', before_execute)
                        results.append(next_sighting_code(conn, date(2026, 12, 2), 'TEST-LOCK', dict(nome='C', cognome='D'), lock=True))
                except Exception as error:
                    errors.append(error)
                finally:
                    finished.set()

            worker = threading.Thread(target=allocate)
            worker.start()
            self.assertTrue(waiting.wait(5))
            self.assertFalse(finished.wait(0.2))
            first.rollback()
            self.assertTrue(finished.wait(5))
            self.assertEqual(errors, [])
            self.assertEqual(results, ['A261202TEST-LOCKCD01'])
        finally:
            first.rollback()
            first.close()
            if worker:
                worker.join(6)
            engine.dispose()
