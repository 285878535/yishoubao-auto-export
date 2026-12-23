import os
import unittest
from unittest.mock import Mock
import updater

class UpdateTests(unittest.TestCase):
    def response(self, data, code=200):
        r=Mock(status_code=code);r.json.return_value=data;return r
    def run_info(self, number=22):
        return {'id':123,'run_number':number,'conclusion':'success','head_sha':'abcdef123', 'display_title':'update'}
    def test_new_downloadable_build(self):
        get=Mock(side_effect=[self.response({'workflow_runs':[self.run_info()]}),self.response({'artifacts':[{'name':'YiShouBao-Windows-x64','expired':False}]})])
        result=updater.check_update('test',21,get)
        self.assertEqual(result['url'],'https://github.com/285878535/yishoubao-auto-export/actions/runs/123')
        self.assertEqual(get.call_args_list[0].kwargs['timeout'],15)
        self.assertFalse(get.call_args_list[0].kwargs['allow_redirects'])
    def test_current_does_not_download(self):
        get=Mock(return_value=self.response({'workflow_runs':[self.run_info(21)]}))
        self.assertIsNone(updater.check_update('test',21,get));self.assertEqual(get.call_count,1)
    def test_expired_artifact_not_offered(self):
        get=Mock(side_effect=[self.response({'workflow_runs':[self.run_info()]}),self.response({'artifacts':[{'name':'YiShouBao-Windows-x64','expired':True}]})])
        with self.assertRaises(updater.UpdateError):updater.check_update('test',21,get)
    def test_authorization_failure_no_token_in_error(self):
        for code in (401,403,404):
            with self.assertRaises(updater.UpdateError) as error:
                updater.check_update('secret-value',21,Mock(return_value=self.response({},code)))
            self.assertNotIn('secret-value',str(error.exception))
    def test_no_token_no_request(self):
        get=Mock()
        with self.assertRaises(updater.UpdateError):updater.check_update(None,21,get)
        get.assert_not_called()
    @unittest.skipUnless(os.name=='nt','Windows Credential Manager required')
    def test_windows_credential_roundtrip(self):
        old=updater.CREDENTIAL_TARGET
        updater.CREDENTIAL_TARGET='YiShouBaoExporter/TestOnlyUpdates'
        try:
            updater.save_token('github_pat_testonly')
            self.assertEqual(updater.load_token(),'github_pat_testonly')
            updater.delete_token();self.assertIsNone(updater.load_token())
        finally:
            updater.delete_token();updater.CREDENTIAL_TARGET=old

if __name__=='__main__':unittest.main()

class DomesticTests(unittest.TestCase):
    def test_filter(self):
        r=Mock()
        item=dict(tag_name='v2.2.30',body='SHA256: '+'a'*64,assets=[dict(name='YiShouBao.exe')])
        r.json.return_value=[dict(item,tag_name='v2.2.32',assets=[]),item]
        self.assertEqual(updater.domestic_update(29,Mock(return_value=r))['number'],30)
        self.assertIsNone(updater.domestic_update(30,Mock(return_value=r)))

    def test_bad_download(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import MagicMock
        r=MagicMock()
        r.__enter__.return_value.iter_content.return_value=[b'wrong']
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(updater.UpdateError):
                updater.download(dict(tag='v2.2.30',digest='a'*64),Path(d),Mock(return_value=r))
            self.assertEqual(list(Path(d).iterdir()),[])

    def test_windows_self_update_script_and_invocation(self):
        from pathlib import Path
        script = updater.build_windows_update_script(
            Path("/tmp/YiShouBao-v2.2.30.exe"),
            Path("/tmp/易收宝's/YiShouBao.exe"),
            4321,
        )
        self.assertIn("$pidToWait = 4321;", script)
        self.assertIn("Move-Item -LiteralPath $src -Destination $dst -Force", script)
        self.assertIn("Start-Process -FilePath $dst", script)
        self.assertIn("''s", script)
        popen = Mock()
        updater.apply_windows_update("/tmp/new.exe", "/tmp/old.exe", pid=99, popen=popen)
        popen.assert_called_once()
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd[:4], ['powershell', '-NoProfile', '-WindowStyle', 'Hidden', '-Command'][:4])
        self.assertIn("$pidToWait = 99;", cmd[-1])
