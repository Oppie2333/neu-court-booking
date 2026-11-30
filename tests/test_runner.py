"""Exercise scan wiring and diagnostics without opening a browser or the school."""
import json
import logging
from pathlib import Path
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app_settings import build_config
from booking_rules import CHINA
from booking_runner import Halt, Runner
from main import configure_logging
from selenium.common.exceptions import SessionNotCreatedException


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.current = datetime(2026, 10, 24, 12, 30, tzinfo=CHINA)
        self.config = build_config({
            'target_date': '2026-10-24', 'scan_start': '12:30', 'scan_end': '13:00',
            'play_start': '14:00', 'play_end': '21:00', 'court_numbers': '10,8',
            'poll_seconds': '0.5', 'companions': [{'name': '测试同行人', 'id': 'example-id'}],
        }, current=self.current)
        self.messages = []
        self.runner = Runner(self.config, self.directory / 'runtime', self.messages.append)
        self.runner.driver = Mock(current_url=self.config['booking_url'])

    def test_scan_uses_user_courts_without_fee_priority_and_submits_only_one(self):
        panels = [
            {'name': '8号羽毛球场', 'date': '2026-10-24', 'index': '7',
             'slots': ['14:00-15:00(学免) 可用']},
            {'name': '10号羽毛球场', 'date': '2026-10-24', 'index': '9',
             'slots': ['16:00-17:00 可用']},
            {'name': '12号羽毛球场', 'date': '2026-10-24', 'index': '11',
             'slots': ['14:00-15:00 可用']},
        ]
        self.runner.read_availability = Mock(return_value=('ready', panels))
        self.runner.start_page_request = Mock()
        self.runner.submit = Mock(return_value=True)
        with patch('booking_runner.now', return_value=self.current):
            self.runner.scan()
        self.runner.submit.assert_called_once()
        selected = self.runner.submit.call_args.args[0]
        self.assertEqual(selected['name'], '10号羽毛球场')
        self.assertFalse(selected['is_free'])
        snapshot = json.loads((self.runner.runtime / 'status.json').read_text(encoding='utf-8'))
        self.assertEqual(snapshot['stop_at'], self.config['stop_at'])
        self.runner.start_page_request.assert_called_once()

    def test_submission_outside_scan_window_never_touches_browser(self):
        self.runner.check_target_page = Mock()
        for current in (self.current - timedelta(seconds=1), self.runner.deadline):
            with self.subTest(current=current), patch('booking_runner.now', return_value=current):
                with self.assertRaises(Halt):
                    self.runner.submit({})
        self.runner.check_target_page.assert_not_called()

    def test_submission_waits_for_existing_page_request_before_validation_click(self):
        panels = [{'name': '10号羽毛球场', 'date': '2026-10-24', 'index': '9',
                   'slots': ['14:00-15:00 可用']}]
        candidate = self.runner.current_candidates(panels)[0]
        self.runner.check_target_page = Mock(return_value=panels)
        expand, button = Mock(text='已展开'), Mock()
        self.runner.driver.find_element.side_effect = [expand, button]
        self.runner.driver.execute_script.return_value = True
        watch = Mock()
        watch.install.return_value = True
        watch.snapshot.side_effect = [{'sequence': 0, 'active': 1}] * 3 + [{'sequence': 0, 'active': 0}]
        self.runner.stop.wait = Mock(return_value=False)
        self.runner.observe_submission = Mock(return_value=True)
        with patch('booking_runner.now', return_value=self.current), \
                patch('creation_watch.ValidationWatch', return_value=watch):
            self.assertTrue(self.runner.submit(candidate))
        self.assertEqual(self.runner.stop.wait.call_count, 3)
        button.click.assert_called_once()

    def test_repeated_lost_slots_continue_scanning_same_browser_with_stale_inventory(self):
        panels = [
            {'name': '10号羽毛球场', 'date': '2026-10-24', 'index': '9',
             'slots': ['14:00-15:00 可用', '15:00-16:00 可用']},
            {'name': '8号羽毛球场', 'date': '2026-10-24', 'index': '7',
             'slots': ['14:00-15:00(学免) 可用']},
            {'name': '12号羽毛球场', 'date': '2026-10-24', 'index': '11',
             'slots': ['14:00-15:00 可用']},
        ]
        browser = self.runner.driver = Mock(current_url=self.config['booking_url'])
        browser.find_elements.return_value = []
        self.runner.prepare = Mock()
        self.runner.read_availability = Mock(return_value=('ready', panels))
        self.runner.start_page_request = Mock()
        self.runner.stop.wait = Mock(return_value=False)
        attempts = []

        def submit(candidate):
            self.runner.submission = dict(candidate)
            attempts.append((candidate['name'], candidate['slot']))
            if len(attempts) < 3:
                return self.runner.resume_after_occupied('所选时段已经约满')
            self.runner.report('ORDER_CREATED', 'local order fixture', selection=candidate)
            return True

        self.runner.submit = Mock(side_effect=submit)
        with patch('booking_runner.now', return_value=self.current):
            self.runner.scan()
        self.assertEqual(attempts, [('10号羽毛球场', '14:00-15:00'),
                                    ('10号羽毛球场', '15:00-16:00'), ('8号羽毛球场', '14:00-15:00')])
        self.assertIs(self.runner.driver, browser)
        self.runner.prepare.assert_not_called()
        browser.quit.assert_not_called()
        self.runner.start_page_request.assert_called_once()
        self.assertFalse(self.runner.stop.is_set())
        self.assertEqual(self.runner.state, 'ORDER_CREATED')

    def test_lost_slot_is_skipped_until_a_new_page_without_blocking_other_slots(self):
        panels = [{'name': '10号羽毛球场', 'date': '2026-10-24', 'index': '9',
                   'slots': ['14:00-15:00 可用', '15:00-16:00 可用']}]
        self.runner.submission = {'date': '2026-10-24', 'name': '10号羽毛球场', 'slot': '14:00-15:00'}
        self.runner.driver = Mock(current_url=self.config['booking_url'])
        self.runner.driver.find_elements.return_value = []
        self.assertFalse(self.runner.resume_after_occupied('该时段已经约满'))
        self.assertIsNone(self.runner.submission)
        self.assertEqual([c['slot'] for c in self.runner.current_candidates(panels)], ['15:00-16:00'])
        self.assertEqual(len(self.runner.occupied_slots), 1)

    def test_uncertain_submission_prevents_automatic_requery(self):
        panels = [{'name': '10号羽毛球场', 'date': '2026-10-24', 'index': '9',
                   'slots': ['14:00-15:00 可用']}]
        self.runner.read_availability = Mock(return_value=('ready', panels))
        self.runner.start_page_request = Mock()
        self.runner.alert = Mock()
        def uncertain(candidate):
            self.runner.submission = candidate
            return False
        self.runner.submit = Mock(side_effect=uncertain)
        with patch('booking_runner.now', return_value=self.current):
            self.runner.scan()
        self.runner.start_page_request.assert_called_once()
        self.runner.submit.assert_called_once()
        self.assertEqual(self.runner.state, 'NEEDS_REVIEW')

    def test_only_occupied_candidates_expire_normally_without_relogin(self):
        panels = [{'name': '10号羽毛球场', 'date': '2026-10-24', 'index': '9',
                   'slots': ['14:00-15:00 可用']}]
        self.runner.read_availability = Mock(return_value=('ready', panels))
        self.runner.start_page_request = Mock()
        self.runner.driver = Mock(current_url=self.config['booking_url'])
        self.runner.driver.find_elements.return_value = []
        self.runner.alert = Mock()
        self.runner.submission = {'date': '2026-10-24', 'name': '10号羽毛球场', 'slot': '14:00-15:00'}
        current = [self.current]
        def reach_deadline(delay):
            current[0] = self.runner.deadline
            return False
        self.runner.stop.wait = Mock(side_effect=reach_deadline)
        self.runner.resume_after_occupied('该时段已经约满')
        self.runner.submit = Mock()
        with patch('booking_runner.now', side_effect=lambda: current[0]):
            self.runner.scan()
        self.runner.submit.assert_not_called()
        self.assertEqual(self.runner.state, 'EXPIRED')

    def test_new_start_invalidates_previous_connection_before_failed_browser_start(self):
        marker = self.runner.runtime / 'connection.json'
        marker.write_text('{"pid":123,"debugger_address":"stale-local-marker"}', encoding='utf-8')
        with patch('booking_runner.webdriver.Chrome', side_effect=SessionNotCreatedException('fixture')):
            with self.assertRaises(SessionNotCreatedException):
                self.runner.prepare()
        self.assertFalse(marker.exists())
        self.assertEqual(self.runner.state, 'STARTING')

    def test_task_log_persists_when_root_logger_rejects_info(self):
        root = logging.getLogger()
        previous = root.level
        root.setLevel(logging.CRITICAL)
        logger = configure_logging(self.directory)
        try:
            self.runner.report('SCANNING', 'local scan fixture', scan_round=3)
            for handler in logger.handlers:
                handler.flush()
            log = (self.directory / 'booking.log').read_text(encoding='utf-8')
            self.assertIn('Application started:', log)
            self.assertIn('SCANNING local scan fixture', log)
        finally:
            root.setLevel(previous)
            for handler in list(logger.handlers):
                logger.removeHandler(handler)
                handler.close()


if __name__ == '__main__':
    unittest.main()
