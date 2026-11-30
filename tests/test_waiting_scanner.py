"""Verify one page request at a time, without contacting the school."""
from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from app_settings import build_config
from availability_reader import PAGE_SNAPSHOT_SCRIPT, venue_request_url
from booking_rules import CHINA
from booking_runner import Halt, Runner


class WaitingScannerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.current = datetime(2026, 11, 19, 12, 30, tzinfo=CHINA)
        config = build_config({
            'target_date': '2026-11-19', 'scan_start': '12:30', 'scan_end': '13:00',
            'play_start': '14:00', 'play_end': '21:00', 'court_numbers': '10,8',
            'poll_seconds': '0.5', 'companions': [{'name': 'Fixture', 'id': 'TEST001'}],
        }, self.current)
        self.runner = Runner(config, self.temp.name, lambda _: None)
        self.runner.driver = Mock()
        self.runner.driver.current_url = config['booking_url']
        self.panels = [{'name': f'{number}号羽毛球场', 'date': '2026-11-19',
                        'index': str(number - 1), 'slots': []} for number in range(1, 13)]

    def snapshot(self, **kwargs):
        return {'previous': False, 'ready': 'complete', 'panels': self.panels,
                'status': 200, 'failure': False, **kwargs}

    def test_session_url_is_retained_and_other_urls_are_rejected(self):
        base = self.runner.config['booking_url']
        session = base + ';jsessionid=Fixture123.node-1'
        self.assertEqual(venue_request_url(session + '?ignored=1#section', base), session)
        for url in (base + '2;jsessionid=FIXTURE', base + ';jsessionid=FIXTURE/other',
                    base + ';jsessionid=', base.replace('book.neu.edu.cn', 'other.example')):
            self.assertIsNone(venue_request_url(url, base))

    def test_previous_document_and_loading_page_are_never_used_as_fresh_inventory(self):
        self.runner.page_loading = True
        for snap in (self.snapshot(previous=True), self.snapshot(ready='loading')):
            self.runner.driver.execute_script.return_value = snap
            self.assertEqual(self.runner.read_availability(), ('waiting', None))
            self.assertTrue(self.runner.page_loading)
        self.runner.driver.get.assert_not_called()

    def test_new_complete_page_clears_only_old_occupied_slots(self):
        self.runner.page_loading = True
        self.runner.occupied_slots.add(('2026-11-19', '10号羽毛球场', '14:00-15:00'))
        self.runner.driver.execute_script.return_value = self.snapshot()
        with patch('booking_runner.now', return_value=self.current):
            self.assertEqual(self.runner.read_availability(), ('ready', self.panels))
        self.assertEqual(self.runner.occupied_slots, set())
        self.assertFalse(self.runner.page_loading)

    def test_wrong_date_or_duplicate_court_is_not_used(self):
        for change in ({'date': '2026-11-18'}, {'name': '1号羽毛球场'}, {'index': '0'}):
            panels = [dict(panel) for panel in self.panels]
            panels[1].update(change)
            self.runner.driver.execute_script.return_value = self.snapshot(panels=panels)
            with self.subTest(change=change), patch('booking_runner.now', return_value=self.current):
                with self.assertRaises((Halt, ValueError)):
                    self.runner.read_availability()

    def test_single_slow_page_request_no_repeat_and_no_old_document_submission(self):
        old = self.snapshot(previous=True, panels=[dict(panel, slots=['14:00-15:00 可用']) for panel in self.panels])
        fresh = self.snapshot()
        reads = [old] * 60 + [fresh] * 3
        elapsed = [0.0]
        def execute(script, *args):
            return reads.pop(0) if script == PAGE_SNAPSHOT_SCRIPT else None
        self.runner.driver.execute_script.side_effect = execute
        self.runner.submit = Mock()
        waits = []
        def wait(delay):
            waits.append(delay)
            elapsed[0] += delay
            if len(waits) >= 62:
                self.runner.stop.set()
            return False
        self.runner.stop.wait = wait
        with patch('booking_runner.now', return_value=self.current), \
                patch('booking_runner.monotonic', side_effect=lambda: elapsed[0]):
            self.runner.scan()
        self.runner.driver.get.assert_called_once_with(self.runner.config['booking_url'])
        self.runner.submit.assert_not_called()
        self.assertGreaterEqual(sum(waits), 30)

    def test_completed_busy_page_is_detected_without_an_overlapping_request(self):
        self.runner.page_loading = True
        self.runner.driver.execute_script.return_value = self.snapshot(panels=[], status=503, failure=True)
        self.assertEqual(self.runner.read_availability(), ('rejected', None))
        self.assertFalse(self.runner.page_loading)
        self.runner.driver.get.assert_not_called()

    def test_empty_page_is_queried_again_after_delay_and_new_slot_is_submitted(self):
        elapsed, requests = [0.0], []
        new_panels = [dict(panel) for panel in self.panels]
        new_panels[9]['slots'] = ['14:00-15:00 可用']
        def execute(script, *args):
            if script == PAGE_SNAPSHOT_SCRIPT:
                return self.snapshot(panels=new_panels if len(requests) >= 2 else self.panels)
            return None
        self.runner.driver.execute_script.side_effect = execute
        self.runner.driver.get.side_effect = lambda _url: requests.append(elapsed[0])
        self.runner.stop.wait = lambda delay: elapsed.__setitem__(0, elapsed[0] + delay) or False
        def submit(_candidate):
            elapsed[0] += 40  # A slow submission must never start another request.
            return True
        self.runner.submit = Mock(side_effect=submit)
        with patch('booking_runner.now', return_value=self.current), \
                patch('booking_runner.monotonic', side_effect=lambda: elapsed[0]):
            self.runner.scan()
        self.assertEqual(requests, [0.0, 10.0])
        self.runner.submit.assert_called_once()
        self.assertEqual(self.runner.submit.call_args.args[0]['name'], '10号羽毛球场')

    def test_completed_busy_responses_retry_with_increasing_delay(self):
        elapsed, requests = [0.0], []
        self.runner.driver.execute_script.side_effect = lambda script, *args: (
            self.snapshot(panels=[], status=503, failure=True) if script == PAGE_SNAPSHOT_SCRIPT else None)
        def requested(_url):
            requests.append(elapsed[0])
            if len(requests) == 4:
                self.runner.stop.set()
        self.runner.driver.get.side_effect = requested
        self.runner.stop.wait = lambda delay: elapsed.__setitem__(0, elapsed[0] + delay) or False
        with patch('booking_runner.now', return_value=self.current), \
                patch('booking_runner.monotonic', side_effect=lambda: elapsed[0]):
            self.runner.scan()
        self.assertEqual(requests, [0.0, 10.0, 30.0, 70.0])

    def test_stop_during_empty_page_wait_prevents_requery(self):
        elapsed, requests = [0.0], []
        self.runner.driver.execute_script.side_effect = lambda script, *args: (
            self.snapshot() if script == PAGE_SNAPSHOT_SCRIPT else None)
        self.runner.driver.get.side_effect = lambda _url: requests.append(elapsed[0])
        def wait(delay):
            elapsed[0] += delay
            if elapsed[0] >= 7:
                self.runner.stop.set()
            return False
        self.runner.stop.wait = wait
        with patch('booking_runner.now', return_value=self.current), \
                patch('booking_runner.monotonic', side_effect=lambda: elapsed[0]):
            self.runner.scan()
        self.assertEqual(requests, [0.0])

    def test_login_page_during_busy_backoff_does_not_trigger_a_new_request(self):
        elapsed, requests = [0.0], []
        self.runner.alert = Mock()
        self.runner.driver.execute_script.side_effect = lambda script, *args: (
            self.snapshot(panels=[], status=503, failure=True) if script == PAGE_SNAPSHOT_SCRIPT else None)
        self.runner.driver.get.side_effect = lambda _url: requests.append(elapsed[0])
        def wait(delay):
            elapsed[0] += delay
            self.runner.driver.current_url = 'https://pass.neu.edu.cn/login'
            if elapsed[0] >= 12:
                self.runner.stop.set()
            return False
        self.runner.stop.wait = wait
        with patch('booking_runner.now', return_value=self.current), \
                patch('booking_runner.monotonic', side_effect=lambda: elapsed[0]):
            self.runner.scan()
        self.assertEqual(requests, [0.0])
        self.runner.alert.assert_called_once()
        self.assertEqual(self.runner.state, 'WAITING_LOGIN')

    def test_no_new_page_request_until_user_requests_one(self):
        self.runner.driver.execute_script.side_effect = lambda script, *args: (
            self.snapshot() if script == PAGE_SNAPSHOT_SCRIPT else None)
        waits = []
        def wait(delay):
            waits.append(delay)
            if len(waits) == 3:
                self.runner.refresh_requested.set()
            if len(waits) == 6:
                self.runner.stop.set()
            return False
        self.runner.stop.wait = wait
        with patch('booking_runner.now', return_value=self.current):
            self.runner.scan()
        self.assertEqual(self.runner.driver.get.call_count, 2)
        self.assertGreaterEqual(sum(waits[:3]), 1.5)

    def test_expired_scan_never_requests_or_submits(self):
        self.runner.alert = Mock()
        self.runner.submit = Mock()
        with patch('booking_runner.now', return_value=self.runner.deadline):
            self.runner.scan()
        self.runner.driver.get.assert_not_called()
        self.runner.submit.assert_not_called()
        self.assertEqual(self.runner.state, 'EXPIRED')

    def test_wait_before_release_does_not_refresh(self):
        self.runner.stop.wait = lambda _: self.runner.stop.set()
        with patch('booking_runner.now', return_value=self.current.replace(minute=29)):
            self.runner.wait_until_release()
        self.runner.driver.get.assert_not_called()

    def test_expired_login_is_recovered_before_the_first_page_request(self):
        self.runner.driver.current_url = 'https://pass.neu.edu.cn/login'
        self.runner.alert = Mock()
        self.runner.read_availability = Mock(return_value=('ready', self.panels))
        def wait(_delay):
            if self.runner.driver.current_url.startswith('https://pass.neu.edu.cn'):
                self.runner.driver.current_url = self.runner.config['booking_url']
            else:
                self.runner.stop.set()
            return False
        self.runner.stop.wait = wait
        with patch('booking_runner.now', return_value=self.current):
            self.runner.scan()
        self.runner.alert.assert_called_once()
        self.runner.driver.get.assert_called_once_with(self.runner.config['booking_url'])


if __name__ == '__main__':
    unittest.main()
