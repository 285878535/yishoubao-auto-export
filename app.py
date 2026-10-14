import json
import base64
import calendar
import random
from datetime import timedelta
import logging
import os
from pathlib import Path
import queue
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright
import exporter

LOGIN = 'https://aapw.nbcb.com.cn/ipayPcView/#/login'
ROOT = Path(os.environ.get('LOCALAPPDATA',str(Path.home()))) / 'YiShouBaoExporter'
ROOT.mkdir(parents=True,exist_ok=True)
EXPORTS = Path.home() / 'Documents' / '易收宝导出'
exporter.ROOT = ROOT

def parse_capture(url, headers, payload, response):
    """只接收本银行成功的查询响应，绝不把密码或验证码写入文件。"""
    u=urlsplit(url)
    if u.scheme!='https' or u.hostname!='aapw.nbcb.com.cn' or u.path!='/ipayPcView/api/pc/transDetail/list':
        return None
    body=exporter.check_json(response)
    if 'transFlwPage' not in body.get('data',{}): return None
    session=headers.get('x-gw-session-id','')
    if not session or not isinstance(payload,dict) or not isinstance(payload.get('params'),dict): return None
    return session, {'base_url':'https://aapw.nbcb.com.cn/ipayPcView/api/pc/transDetail',
                     'params':payload['params'],'output_dir':str(EXPORTS),'timeout_seconds':30}

def scope(config):
    p=dict(config['params'])
    for k in ['startDateTime','endDateTime','timeValue','sumTimeType','desc','orderBy']: p.pop(k,None)
    return p

def validate_interval(value):
    minutes=float(value)
    if not 1 <= minutes <= 1440:
        raise ValueError('检测间隔必须在1到1440分钟之间')
    return minutes

def load_interval():
    try:return validate_interval(json.loads((ROOT/'settings.json').read_text(encoding='utf-8'))['interval_minutes'])
    except (OSError,ValueError,KeyError,TypeError):return 10.0

def validate_intervals(minimum,maximum):
    low=validate_interval(minimum);high=validate_interval(maximum)
    if low>high:raise ValueError('最小间隔不能大于最大间隔')
    return low,high

def load_intervals():
    data=load_settings()
    try:return validate_intervals(data.get('interval_min',data.get('interval_minutes',10)),data.get('interval_max',data.get('interval_minutes',10)))
    except (ValueError,TypeError):return 10.0,10.0

def next_schedule(minimum,maximum,today_mode,now=None,draw=None):
    low,high=validate_intervals(minimum,maximum)
    zone=exporter.ZoneInfo('Asia/Shanghai')
    now=now or exporter.datetime.now(zone)
    now=now.replace(tzinfo=zone) if now.tzinfo is None else now.astimezone(zone)
    minutes=(draw or random.uniform)(low,high)
    target=now+timedelta(minutes=minutes)
    midnight=(now+timedelta(days=1)).replace(hour=0,minute=0,second=0,microsecond=0)
    at_midnight=today_mode and target>=midnight
    if at_midnight:target=midnight
    return max(0,(target-now).total_seconds()),target,at_midnight,minutes

def load_settings():
    try:return json.loads((ROOT/'settings.json').read_text(encoding='utf-8'))
    except (OSError,ValueError):return {}

def save_setting(key,value):
    data=load_settings();data[key]=value;exporter.atomic_json(ROOT/'settings.json',data)

class BrowserClient:
    """在已登录的 Edge 中发送请求，使用浏览器证书与网络配置。"""
    def __init__(self,page):self.page=page;self.headers={}
    def post(self,url,json,timeout):
        import requests
        target=urlsplit(url)
        current=urlsplit(self.page.url)
        if target.scheme!='https' or target.hostname!='aapw.nbcb.com.cn' or current.hostname!=target.hostname:
            raise RuntimeError('请先在程序打开的 Edge 中登录易收宝')
        result=self.page.evaluate('''async (args) => {
            const controller = new AbortController();
            const timer = setTimeout(() => controller.abort(), args.timeoutMs);
            try {
                const response = await fetch(args.url, {
                    method: 'POST', headers: args.headers,
                    body: JSON.stringify(args.body), credentials: 'include',
                    signal: controller.signal
                });
                const bytes = new Uint8Array(await response.arrayBuffer());
                let binary = '';
                for (let i = 0; i < bytes.length; i += 32768)
                    binary += String.fromCharCode(...bytes.subarray(i, i + 32768));
                return {status: response.status, headers: Object.fromEntries(response.headers),
                        data: btoa(binary)};
            } finally { clearTimeout(timer); }
        }''',{'url':url,'headers':self.headers,'body':json,'timeoutMs':timeout*1000})
        response=requests.Response();response.status_code=result['status'];response.url=url
        response.headers.update(result['headers']);response._content=base64.b64decode(result['data'],validate=True)
        response.encoding='utf-8'
        return response

class Worker(threading.Thread):
    def __init__(self, commands, events):
        super().__init__(daemon=True);self.commands=commands;self.events=events
        self.monitoring=False;self.next_check=0;self.context=None
        self.interval_min,self.interval_max=load_intervals()
        self.capture_announced=False
        self.logged_in=False
        self.time_range=load_settings().get('time_range')
        self.last_check_day=exporter.datetime.now(exporter.ZoneInfo('Asia/Shanghai')).date()
    def schedule_next(self):
        delay,target,midnight,minutes=next_schedule(self.interval_min,self.interval_max,self.time_range is None)
        self.next_check=time.monotonic()+delay
        return target.strftime('%Y/%m/%d %H:%M:%S')+('（零点切换日期）' if midnight else f'（本轮随机 {minutes:.2f} 分钟）')
    def emit(self,message):self.events.put(message)
    def set_auth(self,logged_in,reason=''):
        changed=self.logged_in!=logged_in
        self.logged_in=logged_in
        if changed:self.events.put({'kind':'auth','logged_in':logged_in})
        if changed and not logged_in:
            self.monitoring=False;self.capture_announced=False
            self.emit('已退出登录，监测已暂停。'+reason)
    def report(self,data):
        data=dict(data);data['kind']='log'
        data['time']=exporter.datetime.now(exporter.ZoneInfo('Asia/Shanghai')).strftime('%Y/%m/%d %H:%M:%S')
        self.events.put(data)
    def captured(self,response):
        try:
            if '/pc/transDetail/list' not in response.url:return
            request=response.request
            headers=request.all_headers()
            refreshed=response.all_headers().get('x-gw-session-id')
            if refreshed:headers['x-gw-session-id']=refreshed
            result=parse_capture(response.url,headers,request.post_data_json,response.json())
            if result is None:return
            session,config=result
            cfg_path=ROOT/'config.json';state=ROOT/'state.json'
            if cfg_path.exists() and scope(json.loads(cfg_path.read_text(encoding='utf-8')))!=scope(config):
                state.unlink(missing_ok=True)
            exporter.atomic_json(ROOT/'auth.json',{'session_id':session})
            exporter.atomic_json(cfg_path,config)
            self.set_auth(True)
            if not self.capture_announced:
                self.capture_announced=True
                self.emit('登录和查询范围已获取。可以开始监测。')
        except exporter.LoginExpired:
            self.set_auth(False,'请重新登录。')
        except Exception:
            self.emit('未能读取查询信息，请登录后在交易明细点击“查询”。')
    def open_login(self,p):
        self.capture_announced=False
        if self.context:
            try:
                page=self.context.pages[0] if self.context.pages else self.context.new_page()
                page.bring_to_front()
                if not self.logged_in:page.goto(LOGIN)
                return
            except Exception:
                try:self.context.close()
                except Exception:pass
                self.context=None
        self.context=p.chromium.launch_persistent_context(str(ROOT/'browser-profile'),channel='msedge',headless=False)
        self.context.on('response',self.captured)
        page=self.context.pages[0] if self.context.pages else self.context.new_page()
        page.goto(LOGIN)
        self.emit('请在 Edge 完成登录和验证码，进入交易明细，确认筛选范围后点击“查询”。')
    def check(self):
        self.last_check_day=exporter.datetime.now(exporter.ZoneInfo('Asia/Shanghai')).date()
        result=None
        try:
            cfg=json.loads((ROOT/'config.json').read_text(encoding='utf-8'))
            cfg['time_range']=self.time_range
            if not self.context or not self.context.pages:
                raise exporter.LoginExpired('请保持程序打开的 Edge 浏览器运行')
            pages=[p for p in self.context.pages if urlsplit(p.url).hostname=='aapw.nbcb.com.cn']
            if not pages:raise exporter.LoginExpired('请在程序打开的 Edge 中重新登录')
            self.emit('正在检查所选时间范围…' if self.time_range else '正在检查当天全部交易…')
            result=exporter.run_once(cfg,BrowserClient(pages[0]),on_report=self.report)
        except (exporter.LoginExpired,FileNotFoundError):
            self.set_auth(False,'请重新登录并查询。')
            self.monitoring=False
            self.report({'total':'—','new':'—','result':'暂停：需要重新登录','directory':str(EXPORTS)})
            self.emit('监测已暂停：请点击“登录”，完成验证并查询，然后重新开始监测。')
        except Exception as e:
            if isinstance(e,exporter.DataSchemaError):detail=str(e)
            elif isinstance(e,KeyError):detail='程序读取字段缺失：'+str(e.args[0])
            else:detail=type(e).__name__
            logging.exception('检查失败：%s',detail)
            self.report({'total':'—','new':'—','result':'检查失败：'+detail,'directory':str(EXPORTS)})
            self.emit('本次检查失败：'+detail+'\n未更新已处理记录。')
        finally:
            next_text=self.schedule_next()
            if result is not None:
                self.emit(result+'\n正在监测，下次检查：'+next_text if self.monitoring else '本次检查完成：'+result+'\n当前未开启定时监测。')
    def run(self):
        try:
            with sync_playwright() as p:
                while True:
                    try:cmd=self.commands.get_nowait()
                    except queue.Empty:cmd=None
                    if cmd=='quit':break
                    if isinstance(cmd,tuple) and cmd[0]=='interval':
                        self.interval_min,self.interval_max=validate_intervals(cmd[1],cmd[2])
                        data=load_settings();data.update(interval_min=self.interval_min,interval_max=self.interval_max)
                        exporter.atomic_json(ROOT/'settings.json',data)
                        next_text=self.schedule_next()
                        self.emit(f'随机间隔已保存：{self.interval_min:g}–{self.interval_max:g}分钟。'+('\n下次检查：'+next_text if self.monitoring else ''))
                        continue
                    if isinstance(cmd,tuple) and cmd[0]=='range':
                        self.time_range=cmd[1]
                        save_setting('time_range',self.time_range)
                        self.schedule_next()
                        self.emit('时间范围已保存：'+(self.time_range['start']+' 至 '+self.time_range['end'] if self.time_range else '当天，跨天自动更新'))
                        continue
                    if cmd=='login':
                        if not self.logged_in:self.monitoring=False
                        try:self.open_login(p)
                        except Exception as e:
                            logging.error('打开 Edge 失败：%s',type(e).__name__)
                            self.emit('无法打开 Edge。请确认已安装 Microsoft Edge，并关闭另一个本工具窗口。')
                    elif cmd in ('start','once'):
                        if cmd=='start':self.monitoring=True
                        self.check()
                    elif cmd=='stop':self.monitoring=False;self.emit('已停止监测。')
                    day=exporter.datetime.now(exporter.ZoneInfo('Asia/Shanghai')).date()
                    rollover=self.time_range is None and day!=self.last_check_day
                    if self.monitoring and (rollover or time.monotonic()>=self.next_check):
                        if rollover:self.emit('已到新的一天，自动切换日期并立即检查。')
                        self.check()
                    if self.context:
                        try:
                            pages=self.context.pages
                            if pages:
                                bank=[page for page in pages if urlsplit(page.url).hostname=='aapw.nbcb.com.cn']
                                if bank and all(urlsplit(page.url).fragment.strip('/').startswith('login') for page in bank):
                                    self.set_auth(False,'请点击登录按钮重新登录。')
                                pages[0].wait_for_timeout(200)
                            else:self.context=None;self.set_auth(False,'登录浏览器已关闭。')
                        except Exception:self.context=None;self.set_auth(False,'登录浏览器已关闭。')
                    else:time.sleep(.2)
                if self.context:
                    try:self.context.close()
                    except Exception:pass
        except Exception as e:
            self.emit('程序组件启动失败：'+type(e).__name__)

def main():
    lock=open(ROOT/'窗口锁','a+b')
    if os.name=='nt':
        import msvcrt
        lock.seek(0);lock.write(b'0');lock.flush();lock.seek(0)
        try:msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        except OSError:
            messagebox.showinfo('易收宝导出','程序已经打开，请使用现有窗口。');return
    logging.basicConfig(filename=ROOT/'运行日志.log',level=logging.INFO,encoding='utf-8',format='%(asctime)s %(levelname)s %(message)s')
    window=tk.Tk();window.title('易收宝自动导出 v1.7');window.geometry('800x720');window.minsize(800,720)
    panel=ttk.Frame(window,padding=14);panel.pack(fill='both',expand=True)
    ttk.Label(panel,text='发现新增交易，导出所选时间范围完整列表',font=('Microsoft YaHei',13)).pack(anchor='w',pady=(0,14))
    commands=queue.Queue();events=queue.Queue();worker=Worker(commands,events);worker.start()
    interval_row=ttk.Frame(panel);interval_row.pack(fill='x',pady=(0,14))
    ttk.Label(interval_row,text='随机检测间隔（分钟）：').pack(side='left')
    low,high=load_intervals()
    interval_min=tk.StringVar(value=f'{low:g}');interval_max=tk.StringVar(value=f'{high:g}')
    ttk.Spinbox(interval_row,from_=1,to=1440,textvariable=interval_min,width=6).pack(side='left',padx=6)
    ttk.Label(interval_row,text='至').pack(side='left')
    ttk.Spinbox(interval_row,from_=1,to=1440,textvariable=interval_max,width=6).pack(side='left',padx=6)
    def save_interval():
        try:low,high=validate_intervals(interval_min.get(),interval_max.get())
        except (ValueError,TypeError):messagebox.showerror('输入错误','请输入1到1440之间的分钟数，最小值不能大于最大值。');return
        commands.put(('interval',low,high))
    ttk.Button(interval_row,text='保存间隔',command=save_interval).pack(side='left')
    selected=load_settings().get('time_range')
    today=exporter.datetime.now(exporter.ZoneInfo('Asia/Shanghai')).strftime('%Y/%m/%d')
    range_mode=tk.StringVar(value='自选时间' if selected else '当天')
    start_value=tk.StringVar(value=selected['start'] if selected else today+' 00:00:00')
    end_value=tk.StringVar(value=selected['end'] if selected else today+' 23:59:59')
    range_panel=ttk.Frame(panel);range_panel.pack(fill='x',pady=(0,12))
    ttk.Label(range_panel,text='交易时间：').grid(row=0,column=0,sticky='w')
    ttk.Combobox(range_panel,textvariable=range_mode,values=['当天','自选时间'],state='readonly',width=10).grid(row=0,column=1,sticky='w',padx=6)
    def pick_date(value):
        try:original=exporter.datetime.strptime(value.get(),'%Y/%m/%d %H:%M:%S')
        except ValueError:original=exporter.datetime.now()
        popup=tk.Toplevel(window);popup.title('选择日期');popup.transient(window);popup.grab_set()
        year=tk.IntVar(value=original.year);month=tk.IntVar(value=original.month)
        nav=ttk.Frame(popup,padding=8);nav.pack(fill='x')
        ttk.Spinbox(nav,from_=2000,to=2100,textvariable=year,width=6).pack(side='left')
        ttk.Label(nav,text='年').pack(side='left');ttk.Spinbox(nav,from_=1,to=12,textvariable=month,width=4).pack(side='left');ttk.Label(nav,text='月').pack(side='left')
        grid=ttk.Frame(popup,padding=8);grid.pack()
        def choose(day):
            value.set(f'{year.get():04d}/{month.get():02d}/{day:02d} '+original.strftime('%H:%M:%S'));popup.destroy()
        def draw(*args):
            try:y=year.get();m=month.get();weeks=calendar.monthcalendar(y,m)
            except (ValueError,tk.TclError):return
            for child in grid.winfo_children():child.destroy()
            for col,label in enumerate('一二三四五六日'):ttk.Label(grid,text=label).grid(row=0,column=col)
            for row,week in enumerate(weeks,1):
                for col,day in enumerate(week):
                    if day:ttk.Button(grid,text=str(day),width=3,command=lambda d=day:choose(d)).grid(row=row,column=col,padx=1,pady=1)
        year.trace_add('write',draw);month.trace_add('write',draw);draw()
    for row,label,value in [(1,'开始',start_value),(2,'结束',end_value)]:
        ttk.Label(range_panel,text=label).grid(row=row,column=0,sticky='w',pady=3)
        ttk.Entry(range_panel,textvariable=value,width=24).grid(row=row,column=1,padx=6,sticky='w')
        ttk.Button(range_panel,text='选择日期',command=lambda v=value:pick_date(v)).grid(row=row,column=2,padx=6)
    ttk.Label(range_panel,text='格式：年/月/日 时:分:秒（北京时间）').grid(row=1,column=3,sticky='w',padx=8)
    def save_range():
        value=None
        if range_mode.get()=='自选时间':
            try:
                a,b=exporter.validate_range(start_value.get().strip(),end_value.get().strip())
                value={'start':a.strftime('%Y/%m/%d %H:%M:%S'),'end':b.strftime('%Y/%m/%d %H:%M:%S')}
            except ValueError:
                messagebox.showerror('时间范围错误','请输入有效日期和时分秒，且开始时间不能晚于结束时间。');return
        commands.put(('range',value))
    ttk.Button(range_panel,text='保存时间范围',command=save_range).grid(row=2,column=3,sticky='w',padx=8)
    buttons=ttk.Frame(panel);buttons.pack(fill='x')
    action_buttons={}
    for label,cmd in [('未登录（登录）','login'),('开始监测','start'),('立即检查','once'),('停止监测','stop')]:
        button=ttk.Button(buttons,text=label,command=lambda c=cmd:commands.put(c));button.pack(side='left',padx=(0,8));action_buttons[cmd]=button
    action_buttons['start'].configure(state='disabled');action_buttons['once'].configure(state='disabled')
    status=tk.StringVar(value='先点击“登录”。无需复制 Cookie 或会话值。')
    ttk.Label(panel,textvariable=status,wraplength=730,justify='left').pack(anchor='w',pady=10)
    ttk.Label(panel,text='导出目录：'+str(EXPORTS),wraplength=570).pack(anchor='w')
    ttk.Label(panel,text='检查日志（点击一行打开对应目录）').pack(anchor='w',pady=(12,4))
    log_frame=ttk.Frame(panel,height=120);log_frame.pack(fill='x');log_frame.pack_propagate(False)
    logs=ttk.Treeview(log_frame,columns=('time','total','new','result'),show='headings',height=6,selectmode='browse')
    for key,label,width in [('time','检查时间',175),('total','数据量',70),('new','新增',65),('result','结果',350)]:
        logs.heading(key,text=label);logs.column(key,width=width,anchor='w' if key in ('time','result') else 'center',stretch=key=='result')
    scrollbar=ttk.Scrollbar(log_frame,orient='vertical',command=logs.yview)
    logs.configure(yscrollcommand=scrollbar.set);scrollbar.pack(side='right',fill='y');logs.pack(side='left',fill='both',expand=True)
    log_targets={}
    def open_log_directory(event):
        iid=logs.identify_row(event.y)
        if iid and iid in log_targets:
            folder=Path(log_targets[iid]);folder.mkdir(parents=True,exist_ok=True);os.startfile(folder)
    logs.bind('<ButtonRelease-1>',open_log_directory)
    def open_folder():
        EXPORTS.mkdir(parents=True,exist_ok=True);os.startfile(EXPORTS)
    ttk.Button(panel,text='打开导出目录',command=open_folder).pack(anchor='w',pady=10)
    ttk.Label(panel,text='保持程序运行；可最小化。关闭窗口会停止监测。\n登录过期需重新完成验证码；电脑休眠时不能检查。').pack(anchor='w')
    ui_day=[today]
    def poll():
        current_day=exporter.datetime.now(exporter.ZoneInfo('Asia/Shanghai')).strftime('%Y/%m/%d')
        if current_day!=ui_day[0]:
            ui_day[0]=current_day
            if range_mode.get()=='当天':
                start_value.set(current_day+' 00:00:00');end_value.set(current_day+' 23:59:59')
        try:
            while True:
                event=events.get_nowait()
                if isinstance(event,dict) and event.get('kind')=='auth':
                    ready=event['logged_in'];action_buttons['login'].configure(text='已登录' if ready else '已退出（重新登录）')
                    action_buttons['start'].configure(state='normal' if ready else 'disabled');action_buttons['once'].configure(state='normal' if ready else 'disabled')
                elif isinstance(event,dict) and event.get('kind')=='log':
                    iid=logs.insert('',0,values=(event['time'],event['total'],event['new'],event['result']))
                    log_targets[iid]=event['directory']
                    children=logs.get_children()
                    for old in children[500:]:logs.delete(old);log_targets.pop(old,None)
                else:status.set(event)
        except queue.Empty:pass
        window.after(200,poll)
    def close():
        commands.put('quit');window.destroy()
    window.protocol('WM_DELETE_WINDOW',close);poll();window.mainloop()

if __name__=='__main__':main()
