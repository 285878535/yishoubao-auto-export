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

    def test_workbook_keeps_raw_channel_and_dot_text_datetime(self):
        from datetime import date
        from openpyxl import load_workbook

        rows=[
            {'交易日期':'2026-12-16','交易时间':'21:06:39','交易类型':'主扫动态码',
             '交易通道':'微信','交易金额':'10.00','手续费':'0.02','实际收入金额':'9.98',
             '客户备注1':'','平台流水号':'T-2','第三方支付流水号':'P-2'},
            {'交易日期':'2026/12/16','交易时间':'17:58:15','交易类型':'消费撤销',
             '交易通道':'银行卡','交易金额':'20.00','手续费':'0.00','实际收入金额':'20.00',
             '客户备注1':'','平台流水号':'T-1','第三方支付流水号':'P-1'},
            {'交易日期':'2026.12.16','交易时间':'18:54:01','交易类型':'消费退款',
             '交易通道':'POS刷卡','交易金额':'30.00','手续费':'0.00','实际收入金额':'30.00',
             '客户备注1':'','平台流水号':'T-3','第三方支付流水号':'P-3'},
        ]
        target=self.root/'out.xlsx'
        exporter.make_workbook(rows,target)
        sh=load_workbook(target).active
        data_rows=list(sh.iter_rows(min_row=2))
        self.assertEqual([r[6].value for r in data_rows],['银行卡','POS刷卡','微信'])
        self.assertEqual([r[10].value for r in data_rows],['2026.12.16 17:58:15','2026.12.16 18:54:01','2026.12.16 21:06:39'])
        for r in data_rows:
            self.assertEqual(r[0].number_format,'yyyy/mm/dd')
            self.assertEqual(r[0].value.date() if hasattr(r[0].value,'date') else r[0].value,date(2026,12,16))
            self.assertEqual(r[10].data_type,'s')
            self.assertEqual(r[10].number_format,'@')

    def test_negative_amount_uses_orig_out_trade_id_without_breaking_saved_ids(self):
        from openpyxl import load_workbook

        rows=[
            {'交易日期':'2026.12.16','交易时间':'10:00:00','交易通道':'微信',
             '交易金额':'100.00','手续费':'0.20','实际收入金额':'99.80',
             '客户备注1':'客户原备注','商户备注':'正数不用商户备注','平台流水号':'T-POS','第三方支付流水号':'P-1','原交易流水号':'SHOULD-NOT-USE'},
            {'交易日期':'2026.12.16','交易时间':'10:05:00','交易通道':'微信',
             '交易金额':'-50.00','手续费':'-0.10','实际收入金额':'-49.90',
             '客户备注1':'退款客户备注','商户备注':'退款商户备注XLS','平台流水号':'T-REFUND-1','第三方支付流水号':'P-2','原交易流水号':'ORIG-FROM-XLS'},
            {'交易日期':'2026.12.16','交易时间':'10:10:00','交易通道':'支付宝',
             '交易金额':'-20.00','手续费':'0.00','实际收入金额':'-20.00',
             '客户备注1':'','商户备注':'-','平台流水号':'T-REFUND-2','第三方支付流水号':'P-3','原交易流水号':'-'},
        ]
        target=self.root/'refund.xlsx'
        saved_ids=exporter.make_workbook(rows,target,orig_map={'T-REFUND-2':'ORIG-FROM-API'},note_map={'T-REFUND-2':'退款商户备注API'})
        self.assertEqual(saved_ids,{'T-POS','T-REFUND-1','T-REFUND-2'})
        sh=load_workbook(target).active
        data_rows=list(sh.iter_rows(min_row=2))
        self.assertEqual([r[8].value for r in data_rows],['T-POS','ORIG-FROM-XLS','ORIG-FROM-API'])
        self.assertEqual([r[7].value for r in data_rows],['客户原备注','退款商户备注XLS','退款商户备注API'])

    def test_today_params_applies_selected_time_range(self):
        cfg={'params':{'shopId':'SHOP-A'},'time_range':{'start':'2026/12/10 08:00:00','end':'2026/12/15 23:59:59'}}
        params=exporter.today_params(cfg,'2026-12-16')
        self.assertEqual(params['startDateTime'],'20261210080000')
        self.assertEqual(params['endDateTime'],'20261215235959')
        self.assertEqual(params['timeValue'],['20261210080000','20261215235959'])
        self.assertEqual(params['sumTimeType'],'4')

    def test_export_now_forces_full_export_without_touching_state(self):
        self.run_round(5)
        before_state=(self.root/'state.json').read_bytes()
        reports=[]
        cfg=dict(self.config,time_range={'start':'2026/12/15 00:00:00','end':'2026/12/15 23:59:59'})
        msg=exporter.export_now(cfg,on_report=reports.append)
        self.assertIn('已立即导出5条',msg)
        self.assertEqual(reports[-1]['total'],5)
        self.assertEqual(reports[-1]['result'],'已立即导出完整列表')
        self.assertEqual((self.root/'state.json').read_bytes(),before_state)
        self.rows=[]
        msg_empty=exporter.export_now(cfg,on_report=reports.append)
        self.assertEqual(msg_empty,'所选时间范围无交易')
        self.assertEqual(reports[-1]['total'],0)


if __name__=='__main__':unittest.main()
