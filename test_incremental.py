import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import exporter


def transactions(count):
    return [{'交易日期':'2026.10.28','交易时间':f'10:{i:02d}:00','交易类型':'消费',
             '交易通道':'微信','交易金额':'10.00','手续费':'0.02','实际收入金额':'9.98',
             '客户备注1':'','平台流水号':f'TEST-{i:04d}','第三方支付流水号':f'PAY-{i:04d}'}
            for i in range(count)]


class IncrementalTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.root_patch=patch.object(exporter,'ROOT',self.root);self.root_patch.start()
        exporter.atomic_json(self.root/'auth.json',{'session_id':'test-only'})
        self.config={'base_url':'https://example.invalid','params':{'shopId':'SHOP-A','staffIdList':['']},'output_dir':'exports'}
        self.rows=[]
        self.patches=[patch.object(exporter,'list_all',side_effect=lambda *a:{r['平台流水号'] for r in self.rows}),
                      patch.object(exporter,'post',return_value=type('Response',(),{'content':b'fixture'})()),
                      patch.object(exporter,'read_export',side_effect=lambda *a:self.rows)]
        for p in self.patches:p.start()

    def tearDown(self):
        for p in self.patches:p.stop()
        self.root_patch.stop();self.temp.cleanup()

    def run_round(self,count):
        self.rows=transactions(count);reports=[]
        exporter.run_once(self.config,on_report=reports.append)
        return reports[-1]

    def test_eleven_to_thirteen_means_two_new(self):
        self.assertEqual(self.run_round(11)['new'],'—')
        result=self.run_round(13)
        self.assertEqual((result['total'],result['new']),(13,2))
        self.assertEqual(self.run_round(13)['new'],0)

    def test_equivalent_filter_representation_keeps_baseline(self):
        self.run_round(11)
        self.config['params'].update(staffIdList=[],selectFlag=False,desc=False)
        self.assertEqual(self.run_round(13)['new'],2)

    def test_real_scope_change_explicitly_establishes_new_baseline(self):
        self.run_round(11)
        self.config['params']['shopId']='SHOP-B'
        result=self.run_round(13)
        self.assertEqual(result['new'],'—')
        self.assertIn('建立基准',result['result'])

    def test_failed_export_does_not_advance_baseline(self):
        self.run_round(11);before=(self.root/'state.json').read_bytes();self.rows=transactions(13)
        with patch.object(exporter,'make_workbook',side_effect=OSError('fixture failure')):
            with self.assertRaises(OSError):exporter.run_once(self.config)
        self.assertEqual((self.root/'state.json').read_bytes(),before)
        self.assertEqual(self.run_round(13)['new'],2)


if __name__=='__main__':unittest.main()
