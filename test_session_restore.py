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

    def test_captured_syncs_refreshed_session_from_renew_response(self):
        self.saved_session()
        before_cfg=(self.root/'config.json').read_bytes()
        self.worker.logged_in=True
        response=MagicMock()
        response.url='https://aapw.nbcb.com.cn/ipayPcView/api/pc/login/session/renew'
        response.all_headers.return_value={'x-gw-session-id':'renewed-session-42'}
        self.worker.captured(response)
        self.assertEqual(json.loads((self.root/'auth.json').read_text(encoding='utf-8'))['session_id'],'renewed-session-42')
        self.assertEqual((self.root/'config.json').read_bytes(),before_cfg)

    def test_keep_session_alive_renews_and_handles_expiry_or_network_error(self):
        self.saved_session()
        self.worker.logged_in=True
        ok_resp=MagicMock();ok_resp.json.return_value={'body':{'code':'00'}}
        with patch.object(app,'BrowserClient',return_value=self.client),patch.object(exporter,'post',return_value=ok_resp) as post:
            self.worker.keep_session_alive(self.page)
            self.assertEqual(post.call_args.args[1]['base_url'],app.RENEW_API_BASE)
            self.assertEqual(post.call_args.args[2],'renew')
        self.assertTrue(self.worker.logged_in)

        with patch.object(app,'BrowserClient',return_value=self.client),patch.object(exporter,'post',side_effect=OSError('net')):
            self.worker.keep_session_alive(self.page)
        self.assertTrue(self.worker.logged_in)

        expired_resp=MagicMock();expired_resp.json.return_value={'body':{'code':'110000'}}
        with patch.object(app,'BrowserClient',return_value=self.client),patch.object(exporter,'post',return_value=expired_resp):
            self.worker.keep_session_alive(self.page)
        self.assertFalse(self.worker.logged_in)

    def test_dismiss_idle_prompt_clicks_and_refreshes_timer(self):
        self.page.evaluate.return_value=True
        self.worker.last_keepalive=0.0
        self.assertTrue(self.worker.dismiss_idle_prompt(self.page))
        self.assertGreater(self.worker.last_keepalive,0.0)

    def test_recover_background_context_keeps_login_and_monitoring_alive(self):
        self.saved_session()
        self.worker.logged_in=True
        self.worker.monitoring=True
        self.assertTrue(self.worker.recover_background_context(self.browser))
        self.assertTrue(self.worker.logged_in)
        self.assertTrue(self.worker.monitoring)
        self.assertTrue(self.worker.headless)
        self.assertTrue(self.browser.chromium.launch_persistent_context.call_args.kwargs['headless'])

    def test_open_login_replaces_headless_context_with_visible_browser(self):
        old_ctx=MagicMock()
        self.worker.context=old_ctx
        self.worker.headless=True
        self.worker.open_login(self.browser)
        old_ctx.close.assert_called_once()
        self.assertFalse(self.worker.headless)
        call_kwargs=self.browser.chromium.launch_persistent_context.call_args.kwargs
        self.assertFalse(call_kwargs['headless'])
        self.assertTrue(call_kwargs['no_viewport'])
        self.assertIn('--start-maximized',call_kwargs['args'])


if __name__=='__main__':unittest.main()
