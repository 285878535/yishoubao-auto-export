import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import app
import exporter


class SessionRestoreTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.patches=[patch.object(app,'ROOT',self.root),patch.object(exporter,'ROOT',self.root)]
        for p in self.patches:p.start()
        self.page=MagicMock();self.page.url=app.TRANSACTIONS
        self.context=MagicMock();self.context.pages=[self.page]
        self.browser=MagicMock();self.browser.chromium.launch_persistent_context.return_value=self.context
        self.client=MagicMock();self.client.headers={}
        self.worker=app.Worker(app.queue.Queue(),app.queue.Queue())

    def tearDown(self):
        for p in self.patches:p.stop()
        self.temp.cleanup()

    def saved_session(self):
        exporter.atomic_json(self.root/'auth.json',{'session_id':'fixture-session'})
        exporter.atomic_json(self.root/'config.json',{'base_url':'https://aapw.nbcb.com.cn/ipayPcView/api/pc/transDetail','params':{}})
        (self.root/'state.json').write_text('{"fixture":"baseline-must-not-change"}')

    def test_valid_saved_session_restores_without_exporting(self):
        self.saved_session();before=(self.root/'state.json').read_bytes()
        response=MagicMock();response.json.return_value={'body':{'code':'00','data':{'transFlwPage':{'total':0,'rows':[]}}}}
        with patch.object(app,'BrowserClient',return_value=self.client),patch.object(exporter,'post',return_value=response) as post,patch.object(exporter,'run_once') as run:
            self.worker.restore_session(self.browser)
            self.assertEqual(post.call_args.args[2],'list')
            self.assertEqual(post.call_args.args[3]['pageSize'],1)
            run.assert_not_called()
        self.assertTrue(self.worker.logged_in);self.assertFalse(self.worker.monitoring);self.assertFalse(self.worker.restoring)
        self.assertEqual((self.root/'state.json').read_bytes(),before)
        self.context.add_init_script.assert_called_once()

    def test_expired_session_does_not_claim_logged_in(self):
        self.saved_session();response=MagicMock();response.json.return_value={'body':{'code':'110000'}}
        with patch.object(app,'BrowserClient',return_value=self.client),patch.object(exporter,'post',return_value=response):self.worker.restore_session(self.browser)
        self.assertFalse(self.worker.logged_in);self.assertFalse(self.worker.monitoring)
        self.assertTrue((self.root/'auth.json').exists())

    def test_network_failure_preserves_saved_session_and_baseline(self):
        self.saved_session();before=(self.root/'state.json').read_bytes()
        with patch.object(app,'BrowserClient',return_value=self.client),patch.object(exporter,'post',side_effect=OSError('network fixture')):self.worker.restore_session(self.browser)
        self.assertFalse(self.worker.logged_in);self.assertFalse(self.worker.restoring)
        self.assertEqual((self.root/'state.json').read_bytes(),before)
        self.assertTrue((self.root/'auth.json').exists())

    def test_first_launch_does_not_open_browser_automatically(self):
        self.worker.restore_session(self.browser)
        self.browser.chromium.launch_persistent_context.assert_not_called()


if __name__=='__main__':unittest.main()
