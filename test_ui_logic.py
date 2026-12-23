import os
import queue
import tempfile
import time
import unittest
from datetime import datetime
from unittest.mock import patch

DATA = tempfile.TemporaryDirectory()
os.environ['LOCALAPPDATA'] = DATA.name
import app


class CountdownTests(unittest.TestCase):
    def test_second_boundary(self):
        self.assertEqual(app.countdown_text(True, False, 160, 100), '00:01:00')
        self.assertEqual(app.countdown_text(True, False, 160, 159.01), '00:00:01')
        self.assertEqual(app.countdown_text(True, False, 160, 170), '00:00:00')

    def test_stopped_and_manual_check(self):
        self.assertEqual(app.countdown_text(False, False, 160, 100), '--:--:--')
        self.assertEqual(app.countdown_text(False, True, None, 100), '检测中…')

    def test_hour_display(self):
        self.assertEqual(app.countdown_text(True, False, 3700, 100), '01:00:00')

    def test_schedule_event_uses_real_deadline(self):
        worker = app.Worker(queue.Queue(), queue.Queue())
        worker.monitoring = True
        worker.interval_min = worker.interval_max = 5
        worker.schedule_next()
        event = worker.events.get_nowait()
        self.assertEqual(event['deadline'], worker.next_check)
        self.assertAlmostEqual(event['deadline'] - time.monotonic(), 300, delta=1)

    def test_logout_stops_countdown(self):
        worker = app.Worker(queue.Queue(), queue.Queue())
        worker.logged_in = worker.monitoring = True
        worker.set_auth(False, '测试会话失效')
        events = []
        while not worker.events.empty():
            events.append(worker.events.get_nowait())
        states = [e for e in events if isinstance(e, dict) and e.get('kind') == 'state']
        self.assertFalse(worker.monitoring)
        self.assertIsNone(states[-1]['deadline'])

    def test_midnight_still_preempts_random_interval(self):
        now = datetime(2026, 10, 28, 23, 58, tzinfo=app.exporter.ZoneInfo('Asia/Shanghai'))
        seconds, target, midnight, _ = app.next_schedule(5, 10, True, now, lambda a, b: 8)
        self.assertEqual(seconds, 120)
        self.assertTrue(midnight)
        self.assertEqual(target.day, 29)

    def test_automatic_query_response_is_not_recaptured(self):
        worker=app.Worker(queue.Queue(),queue.Queue())
        worker.checking=True
        with patch.object(app,'parse_capture',side_effect=AssertionError('automatic response recaptured')) as parser:
            worker.captured(object())
            parser.assert_not_called()

    def test_format_data_range_and_log_classification(self):
        now = datetime(2026, 12, 23, 14, 0, tzinfo=app.exporter.ZoneInfo('Asia/Shanghai'))
        self.assertEqual(app.exporter.format_data_range({}, now), '2026/12/23 (今日)')
        self.assertEqual(app.exporter.format_data_range({'time_range': {'start': '2026/12/22 00:00:00', 'end': '2026/12/22 23:59:59'}}, now), '2026/12/22 (昨日)')
        self.assertEqual(app.exporter.format_data_range({'time_range': {'start': '2026/12/21 00:00:00', 'end': '2026/12/21 23:59:59'}}, now), '2026/12/21 (前日)')
        self.assertEqual(app.exporter.format_data_range({'time_range': {'start': '2026/12/18 00:00:00', 'end': '2026/12/20 23:59:59'}}, now), '2026/12/18 ~ 12/20')

        self.assertEqual(app.classify_log_event({'new': 2, 'result': '已导出完整列表'}), ('updated', '+2', '● 已导出完整列表'))
        self.assertEqual(app.classify_log_event({'new': '—', 'result': '建立基准，已导出完整列表'}), ('updated', '—', '● 建立基准，已导出完整列表'))
        self.assertEqual(app.classify_log_event({'new': 0, 'result': '无新增，无需导出'}), ('idle', '0', '无新增，无需导出'))
        self.assertEqual(app.classify_log_event({'new': '—', 'result': '检查失败：Timeout'}), ('error', '—', '✕ 检查失败：Timeout'))


if __name__ == '__main__':
    unittest.main()
