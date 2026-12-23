"""易收宝只读查询与模板导出，适用于 Windows Python 3.11+。"""
import argparse
import copy
from datetime import datetime
from decimal import Decimal
import getpass
import io
import json
import hashlib
import logging
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

import requests
import xlrd
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.worksheet.table import Table, TableStyleInfo

ROOT = Path(__file__).resolve().parent
HEADERS = ['交易日期','交易金额','手续费','实际收入金额','支出金额','余额','交易通道','客户备注1','平台流水号','第三方支付流水号','交易时间']

class LoginExpired(Exception):
    pass

class DataSchemaError(Exception):
    pass

def required(mapping,key,stage):
    if not isinstance(mapping,dict) or key not in mapping:
        keys=', '.join(str(k) for k in mapping) if isinstance(mapping,dict) else type(mapping).__name__
        raise DataSchemaError(f'{stage}缺少字段「{key}」；可用字段：{keys}')
    return mapping[key]

def normalize_export_header(value):
    name=str(value).strip().lstrip('\ufeff')
    aliases={'交易金额(元)':'交易金额','交易金额（元）':'交易金额',
             '实际收入金额(元)':'实际收入金额','实际收入金额（元）':'实际收入金额',
             '手续费(元)':'手续费','手续费（元）':'手续费'}
    return aliases.get(name,name)

def atomic_json(path, value):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(path)

def today_params(config, day):
    params = copy.deepcopy(config['params'])
    stamp = day.replace('-', '')
    params.update(startDateTime=stamp+'000000', endDateTime=stamp+'235959',
                  timeValue=[stamp+'000000', stamp+'235959'], sumTimeType='1',
                  orderBy='transDatetime', desc=True)
    selected=config.get('time_range')
    if selected:
        start,end=validate_range(selected['start'],selected['end'])
        a=start.strftime('%Y%m%d%H%M%S');b=end.strftime('%Y%m%d%H%M%S')
        params.update(startDateTime=a,endDateTime=b,timeValue=[a,b],sumTimeType='4')
    return params

def validate_range(start,end):
    a=datetime.strptime(start,'%Y/%m/%d %H:%M:%S');b=datetime.strptime(end,'%Y/%m/%d %H:%M:%S')
    if a>b:raise ValueError('开始时间不能晚于结束时间')
    return a,b

def format_data_range(config, now=None):
    now=now or datetime.now(ZoneInfo('Asia/Shanghai'))
    selected=config.get('time_range')
    if not selected:
        return now.strftime('%Y/%m/%d')+' (今日)'
    start,end=validate_range(selected['start'],selected['end'])
    today=now.date()
    if start.date()==end.date() and start.strftime('%H:%M:%S')=='00:00:00' and end.strftime('%H:%M:%S')=='23:59:59':
        suffix={0:' (今日)',1:' (昨日)',2:' (前日)'}.get((today-start.date()).days,'')
        return start.strftime('%Y/%m/%d')+suffix
    if start.strftime('%H:%M:%S')=='00:00:00' and end.strftime('%H:%M:%S')=='23:59:59':
        return f"{start.strftime('%Y/%m/%d')} ~ {end.strftime('%m/%d')}"
    if start.date()==end.date():
        return f"{start.strftime('%Y/%m/%d %H:%M')} ~ {end.strftime('%H:%M')}"
    return f"{start.strftime('%m/%d %H:%M')} ~ {end.strftime('%m/%d %H:%M')}"

def query_scope(params):
    """仅保留实际筛选条件；空值和无序多选项统一表示。"""
    ignored={'startDateTime','endDateTime','timeValue','sumTimeType','desc','orderBy','selectFlag','outTradeIdList'}
    def canonical(value):
        if value is None or value=='':return None
        if isinstance(value,dict):return {k:canonical(v) for k,v in sorted(value.items()) if canonical(v) is not None}
        if isinstance(value,list):
            items=[canonical(v) for v in value];items=[v for v in items if v is not None]
            return sorted(items,key=lambda v:json.dumps(v,sort_keys=True)) or None
        return value
    return canonical({k:v for k,v in params.items() if k not in ignored})

def check_json(data):
    head = data.get('head', {})
    body = data.get('body', data)
    if head.get('H_STATUS') == 'GW.005' or str(body.get('code')) in {'110000','120000'}:
        raise LoginExpired('登录会话已过期，请运行update-login.bat')
    if head.get('H_STATUS', '000000') not in {'000000',''} or body.get('code') != '00':
        raise RuntimeError('接口返回错误：'+str(head.get('H_STATUS', ''))+' / '+str(body.get('code', '')))
    return body

def post(client, config, route, body):
    r = client.post(config['base_url']+'/'+route, json=body, timeout=config.get('timeout_seconds',30))
    if r.status_code in {401,403}:
        raise LoginExpired('登录认证失效或权限被拒绝，请重新登录确认')
    r.raise_for_status()
    refreshed=r.headers.get('X-GW-SESSION-ID')
    if refreshed:
        client.headers['X-GW-SESSION-ID']=refreshed
        atomic_json(ROOT/'auth.json',{'session_id':refreshed})
    return r

def list_all(client, config, params, orig_map=None, note_map=None):
    rows = []; page = 1; total = None
    while True:
        body = check_json(post(client,config,'list',{'pageNo':page,'pageSize':100,'params':params}).json())
        result = required(required(body,'data','查询响应'),'transFlwPage','查询数据')
        count = int(required(result,'total','查询分页'))
        if total is not None and total != count:
            raise RuntimeError('分页期间记录数发生变化，下次检查重试')
        total = count
        batch = result.get('rows',[]) if count==0 else required(result,'rows','查询分页')
        if batch is None and count==0:batch=[]
        if not isinstance(batch,list):raise DataSchemaError('查询分页字段「rows」不是列表')
        rows.extend(batch)
        if len(rows) >= total: break
        if not batch: raise RuntimeError('查询分页不完整')
        page += 1
        if page > 10000: raise RuntimeError('分页数量超出限制')
    ids = [str(required(r,'outTradeId','交易记录')) for r in rows]
    if len(rows) != total or len(set(ids)) != total:
        raise RuntimeError('查询存在重复或缺失记录，下次检查重试')
    if orig_map is not None:
        for r in rows:
            orig = str(r.get('origOutTradeId') or '').strip()
            if orig and orig != '-':
                orig_map[str(r['outTradeId'])] = orig
    if note_map is not None:
        for r in rows:
            note = str(r.get('merchantNote') or '').strip()
            if note and note != '-':
                note_map[str(r['outTradeId'])] = note
    return set(ids)

def read_export(content):
    if not content.startswith(bytes.fromhex('d0cf11e0a1b11ae1')):
        try: check_json(json.loads(content))
        except (ValueError, UnicodeDecodeError): pass
        raise RuntimeError('导出接口未返回 Excel 文件')
    sheet = xlrd.open_workbook(file_contents=content).sheet_by_index(0)
    for i in range(min(10,sheet.nrows)):
        header = [normalize_export_header(v) for v in sheet.row_values(i)]
        if '交易日期' in header and '平台流水号' in header:
            return [dict(zip(header,sheet.row_values(n))) for n in range(i+1,sheet.nrows)
                    if sheet.cell_value(n,header.index('平台流水号'))]
    raise RuntimeError('导出文件缺少交易字段')

def make_workbook(rows, target, orig_map=None, note_map=None):
    orig_map = orig_map or {}
    note_map = note_map or {}
    saved_ids = set()
    parsed = []
    for row in rows:
        for key in ['交易日期','交易时间','交易通道','交易金额','手续费','实际收入金额','平台流水号','第三方支付流水号']:
            required(row,key,'导出表格')
        dt = datetime.strptime(str(row['交易日期']).replace('/','.').replace('-','.')+' '+str(row['交易时间']), '%Y.%m.%d %H:%M:%S')
        nums = [None if row[k] in ('', '-', None) else float(Decimal(str(row[k]).replace(',','')))
                for k in ['交易金额','手续费','实际收入金额']]
        channel = str(row['交易通道'])
        trade_id = str(row['平台流水号'])
        saved_ids.add(trade_id)
        display_trade_id = trade_id
        remark = str(row.get('客户备注1',''))
        if nums[0] is not None and nums[0] < 0:
            orig_id = next((s for v in (row.get('origOutTradeId'), row.get('原交易流水号'), orig_map.get(trade_id))
                            if (s := str(v or '').strip()) and s != '-'), '')
            if orig_id:
                display_trade_id = orig_id
            merchant_note = next((s for v in (row.get('商户备注'), row.get('merchantNote'), note_map.get(trade_id))
                                  if (s := str(v or '').strip()) and s != '-'), '')
            if merchant_note:
                remark = merchant_note
        parsed.append([dt.date(),*nums,None,None,channel,remark,
                       display_trade_id,str(row['第三方支付流水号']),dt.strftime('%Y.%m.%d %H:%M:%S')])
    parsed.sort(key=lambda r:r[-1])
    wb=Workbook(); sh=wb.active; sh.title='交易明细'; sh.append(HEADERS)
    for row in parsed: sh.append(row)
    line=Side(style='thin',color='BCC8DB')
    for row in sh:
        for cell in row:
            cell.font=Font(name='Arial',size=11)
            cell.border=Border(left=line,right=line,top=line,bottom=line)
            cell.alignment=Alignment(vertical='center')
            if cell.column==8 and cell.row>1: cell.fill=PatternFill('solid',fgColor='FAF9D2')
        sh.row_dimensions[row[0].row].height=24
    for c in sh[1]:
        c.font=Font(name='Arial',size=12,bold=True)
        c.fill=PatternFill('solid',fgColor='BFBFBF')
        c.alignment=Alignment(horizontal='center',vertical='center')
    for row in sh.iter_rows(min_row=2):
        row[0].number_format='yyyy/mm/dd'
        row[10].data_type='s';row[10].number_format='@'
        for c in row[1:6]: c.number_format='#,##0.00'; c.alignment=Alignment(horizontal='right',vertical='center')
        for c in row[8:10]:
            c.data_type='s';c.number_format='@'
        # 外部备注按文本保存，防止被 Excel 当作公式执行。
        row[7].data_type='s'
    for col,width in zip('ABCDEFGHIJK',[16,17,14,21,15,14,20,30,43,39,30]): sh.column_dimensions[col].width=width
    sh.freeze_panes='A2';sh.sheet_view.showGridLines=False
    if parsed:
        table=Table(displayName='TransactionDetail',ref=f'A1:K{len(parsed)+1}')
        table.tableStyleInfo=TableStyleInfo(name='TableStyleLight1',showRowStripes=False)
        sh.add_table(table)
    temp=target.with_suffix('.tmp.xlsx');wb.save(temp);temp.replace(target)
    return saved_ids

def run_once(config, client=None, on_report=None):
    now=datetime.now(ZoneInfo('Asia/Shanghai')); day=now.strftime('%Y-%m-%d')
    auth_path=ROOT/'auth.json'
    if not auth_path.exists(): raise LoginExpired('尚未配置会话，请运行update-login.bat')
    auth=json.loads(auth_path.read_text(encoding='utf-8'))
    if not auth.get('session_id'):raise LoginExpired('缺少登录会话，请重新登录并查询')
    if client is None: client=requests.Session()
    client.headers.update({'X-GW-APP-ID':'1004','X-GW-APP-MAIN-ID':'1004','X-GW-SESSION-ID':auth['session_id'],
                           'Content-Type':'application/json; charset=UTF-8'})
    params=today_params(config,day)
    range_key=params['startDateTime']+'_'+params['endDateTime']
    orig_map={}; note_map={}
    ids=list_all(client,config,params,orig_map,note_map)
    state_path=ROOT/'state.json'
    state=json.loads(state_path.read_text(encoding='utf-8')) if state_path.exists() else {}
    scope_key=hashlib.sha256(json.dumps(query_scope(params),sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    if state.get('range_key')!=range_key or state.get('scope_key',scope_key)!=scope_key:state={}
    has_baseline='checked_ids' in state or 'ids' in state
    previous=set(state.get('ids',[]))
    previous_check=set(state.get('checked_ids',state.get('ids',[])))
    checked_new=len(ids-previous_check)
    folder_name=day if not config.get('time_range') else params['startDateTime']+'_'+params['endDateTime']
    folder=ROOT/config.get('output_dir','exports')/folder_name
    data_range=format_data_range(config,now)
    if not ids or (state.get('range_key')==range_key and not ids-previous):
        state.update(day=day,range_key=range_key,scope_key=scope_key,checked_ids=sorted(ids))
        atomic_json(state_path,state)
        if on_report:on_report({'data_range':data_range,'total':len(ids),'new':checked_new if has_baseline else '—','result':'无新增，无需导出' if has_baseline else '建立首次基准，当前无交易','directory':str(folder)})
        logging.info('无新增交易，当天共%d条',len(ids));return '没有新增交易'
    # 与网页“全选所有”一致：False 表示排除空列表，即导出所有匹配记录。
    export_params=copy.deepcopy(params);export_params.update(selectFlag=False,outTradeIdList=[])
    rows=read_export(post(client,config,'export',export_params).content)
    exported_ids={str(r['平台流水号']) for r in rows}
    if len(rows)!=len(exported_ids) or not ids.issubset(exported_ids):
        raise RuntimeError('导出记录缺失或重复，本次不更新已处理状态')
    folder.mkdir(parents=True,exist_ok=True)
    target=folder/('交易明细-'+now.strftime('%Y%m%d-%H%M%S')+'.xlsx')
    saved_ids=make_workbook(rows,target,orig_map,note_map)
    atomic_json(state_path,{'day':day,'range_key':range_key,'scope_key':scope_key,'ids':sorted(saved_ids),'checked_ids':sorted(saved_ids),'last_export':str(target),'exported_at':now.isoformat()})
    if on_report:on_report({'data_range':data_range,'total':len(rows),'new':len(saved_ids-previous_check) if has_baseline else '—','result':'已导出完整列表' if has_baseline else '建立基准，已导出完整列表','directory':str(folder)})
    logging.info('已导出%d条完整记录：%s',len(rows),target.name)
    return f'已导出{len(rows)}条：{target}'

def export_now(config, client=None, on_report=None):
    """忽略增量去重基准，强制导出所选时间范围内的全部交易，且不改写 state.json。"""
    now=datetime.now(ZoneInfo('Asia/Shanghai')); day=now.strftime('%Y-%m-%d')
    auth_path=ROOT/'auth.json'
    if not auth_path.exists(): raise LoginExpired('尚未配置会话，请运行update-login.bat')
    auth=json.loads(auth_path.read_text(encoding='utf-8'))
    if not auth.get('session_id'):raise LoginExpired('缺少登录会话，请重新登录并查询')
    if client is None: client=requests.Session()
    client.headers.update({'X-GW-APP-ID':'1004','X-GW-APP-MAIN-ID':'1004','X-GW-SESSION-ID':auth['session_id'],
                           'Content-Type':'application/json; charset=UTF-8'})
    params=today_params(config,day)
    orig_map={}; note_map={}
    ids=list_all(client,config,params,orig_map,note_map)
    folder_name=day if not config.get('time_range') else params['startDateTime']+'_'+params['endDateTime']
    folder=ROOT/config.get('output_dir','exports')/folder_name
    data_range=format_data_range(config,now)
    if not ids:
        if on_report:on_report({'data_range':data_range,'total':0,'new':'—','result':'所选时间范围无交易','directory':str(folder)})
        logging.info('立即导出：所选时间范围无交易')
        return '所选时间范围无交易'
    export_params=copy.deepcopy(params);export_params.update(selectFlag=False,outTradeIdList=[])
    rows=read_export(post(client,config,'export',export_params).content)
    exported_ids={str(r['平台流水号']) for r in rows}
    if len(rows)!=len(exported_ids) or not ids.issubset(exported_ids):
        raise RuntimeError('导出记录缺失或重复，本次未生成文件')
    folder.mkdir(parents=True,exist_ok=True)
    target=folder/('交易明细-'+now.strftime('%Y%m%d-%H%M%S')+'.xlsx')
    make_workbook(rows,target,orig_map,note_map)
    if on_report:on_report({'data_range':data_range,'total':len(rows),'new':'—','result':'已立即导出完整列表','directory':str(folder)})
    logging.info('已立即导出%d条完整记录：%s',len(rows),target.name)
    return f'已立即导出{len(rows)}条：{target}'

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--setup',action='store_true');args=parser.parse_args()
    if args.setup:
        print('在目标 Windows 电脑登录易收宝，F12 → Network → 查询 → transDetail/list → Request Headers。')
        session=getpass.getpass('粘贴 X-GW-SESSION-ID（输入不显示）：').strip()
        if not session: raise SystemExit('会话值不能为空')
        atomic_json(ROOT/'auth.json',{'session_id':session})
        print('会话已更新；下次检查会自动继续。');return 0
    logging.basicConfig(filename=ROOT/'运行日志.log',level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s',encoding='utf-8')
    lock=open(ROOT/'运行锁','a+b')
    if sys.platform=='win32':
        import msvcrt
        lock.seek(0);lock.write(b'0');lock.flush();lock.seek(0)
        try: msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        except OSError: return 0
    else:
        import fcntl
        try: fcntl.flock(lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError: return 0
    try:
        config=json.loads((ROOT/'config.json').read_text(encoding='utf-8'))
        message=run_once(config); status='正常';code=0
    except LoginExpired as e: message=str(e);status='等待重新登录';code=2;logging.warning(message)
    except Exception as e:
        # 不记录请求头、凭证或响应原文。
        message='检查失败：'+type(e).__name__;status='失败';code=1;logging.error(message)
    atomic_json(ROOT/'运行状态.json',{'status':status,'message':message,'checked_at':datetime.now().isoformat(timespec='seconds')})
    print(message);lock.close();return code

if __name__=='__main__': sys.exit(main())
