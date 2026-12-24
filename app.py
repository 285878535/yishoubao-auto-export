import json
import base64
import calendar
import random
import math
from datetime import timedelta
import logging
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from urllib.parse import urlsplit
import uuid

from playwright.sync_api import sync_playwright
import exporter
import updater
import webbrowser

LOGIN = 'https://aapw.nbcb.com.cn/ipayPcView/#/login'
TRANSACTIONS = 'https://aapw.nbcb.com.cn/ipayPcView/#/reconciliationCenter/transaction/transactionDetail'
RENEW_API_BASE = 'https://aapw.nbcb.com.cn/ipayPcView/api/pc/login/session'
KEEPALIVE_INTERVAL = 480
SILENT_IDLE_GUARD_SCRIPT = """(() => {
    if (location.origin !== 'https://aapw.nbcb.com.cn') return;
    const nativeSetTimeout = window.setTimeout.bind(window);
    let current = nativeSetTimeout;
    let depth = 0;
    const guarded = function(fn, delay, ...args) {
        if (typeof fn === 'function' && Number(delay) >= 600000 && String(fn).includes('长时间停留')) {
            return 0;
        }
        if (depth > 0) {
            return nativeSetTimeout(fn, delay, ...args);
        }
        depth += 1;
        try {
            return current.call(this, fn, delay, ...args);
        } finally {
            depth -= 1;
        }
    };
    try {
        Object.defineProperty(window, 'setTimeout', {
            configurable: true,
            enumerable: true,
            get() { return guarded; },
            set(next) { if (typeof next === 'function' && next !== guarded) current = next; }
        });
    } catch (_) {
        window.setTimeout = guarded;
    }
})();"""
def _default_root():
    if os.environ.get('LOCALAPPDATA'):
        return Path(os.environ['LOCALAPPDATA']) / 'YiShouBaoExporter'
    if sys.platform == 'darwin':
        return Path.home() / 'Library' / 'Application Support' / 'YiShouBaoExporter'
    return Path.home() / 'YiShouBaoExporter'
ROOT = _default_root()
ROOT.mkdir(parents=True,exist_ok=True)
EXPORTS = Path.home() / 'Documents' / '易收宝导出'
exporter.ROOT = ROOT
UI_FONT = 'PingFang SC' if sys.platform == 'darwin' else 'Microsoft YaHei UI'
MONO_FONT = 'Menlo' if sys.platform == 'darwin' else 'Consolas'

def open_path(path):
    if os.name == 'nt':
        os.startfile(str(path))
    elif sys.platform == 'darwin':
        subprocess.Popen(['open', str(path)])
    else:
        subprocess.Popen(['xdg-open', str(path)])

def launch_browser_context(p, profile_dir, headless=False):
    channels = ('msedge', 'chrome', None) if os.name == 'nt' else ('chrome', 'msedge', None)
    last_error = None
    for channel in channels:
        kwargs = {'headless': headless}
        if not headless:
            kwargs['no_viewport'] = True
            kwargs['args'] = ['--start-maximized', '--window-size=1440,900']
        if channel:
            kwargs['channel'] = channel
        try:
            return p.chromium.launch_persistent_context(str(profile_dir), **kwargs)
        except Exception as e:
            last_error = e
    raise last_error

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
    return exporter.query_scope(config['params'])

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
    """在已登录的浏览器中发送请求，使用浏览器证书与网络配置。"""
    def __init__(self,page):self.page=page;self.headers={}
    def post(self,url,json,timeout):
        import requests
        target=urlsplit(url)
        current=urlsplit(self.page.url)
        if target.scheme!='https' or target.hostname!='aapw.nbcb.com.cn' or current.hostname!=target.hostname:
            raise RuntimeError('请先在程序打开的浏览器中登录易收宝')
        req_headers=dict(self.headers)
        req_headers.setdefault('X-GW-NONCE',str(uuid.uuid4()))
        req_headers.setdefault('X-GW-TIME',str(int(time.time()*1000)))
        req_headers.setdefault('X-GW-TIME-OFFSET','100')
        result=self.page.evaluate('''async (args) => {
            const controller = new AbortController();
            const timer = setTimeout(() => controller.abort(), args.timeoutMs);
            try {
                const response = await fetch(args.url, {
                    method: 'POST', headers: args.headers,
                    body: JSON.stringify(args.body), credentials: 'include',
                    signal: controller.signal
                });
                const refreshed = response.headers.get('x-gw-session-id');
                if (refreshed) sessionStorage.setItem('sessionId', refreshed);
                const bytes = new Uint8Array(await response.arrayBuffer());
                let binary = '';
                for (let i = 0; i < bytes.length; i += 32768)
                    binary += String.fromCharCode(...bytes.subarray(i, i + 32768));
                return {status: response.status, headers: Object.fromEntries(response.headers),
                        data: btoa(binary)};
            } finally { clearTimeout(timer); }
        }''',{'url':url,'headers':req_headers,'body':json,'timeoutMs':timeout*1000})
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
        self.checking=False
        self.next_display='—'
        self.restoring=False
        self.login_page_verified=False
        self.headless=False
        self.last_keepalive=0.0
        self.last_prompt_scan=0.0
    def publish_state(self):
        self.events.put({'kind':'state','monitoring':self.monitoring,'checking':self.checking,
                         'logged_in':self.logged_in,'deadline':self.next_check if self.monitoring else None,
                         'next_display':self.next_display if self.monitoring else '—','restoring':self.restoring})
    def schedule_next(self):
        delay,target,midnight,minutes=next_schedule(self.interval_min,self.interval_max,self.time_range is None)
        self.next_check=time.monotonic()+delay
        self.next_display=target.strftime('%Y/%m/%d %H:%M:%S')+(' · 零点切换' if midnight else f' · 随机 {minutes:.2f} 分钟')
        self.publish_state()
        return self.next_display
    def emit(self,message):self.events.put(message)
    def set_auth(self,logged_in,reason=''):
        changed=self.logged_in!=logged_in
        self.logged_in=logged_in
        if logged_in:self.last_keepalive=time.monotonic()
        if changed:self.events.put({'kind':'auth','logged_in':logged_in})
        if changed and not logged_in:
            self.monitoring=False;self.capture_announced=False
            self.emit('已退出登录，监测已暂停。'+reason)
        self.publish_state()
    def report(self,data):
        data=dict(data);data['kind']='log'
        now=exporter.datetime.now(exporter.ZoneInfo('Asia/Shanghai'))
        data['time']=now.strftime('%Y/%m/%d %H:%M:%S')
        data.setdefault('data_range',exporter.format_data_range({'time_range':self.time_range},now))
        self.events.put(data)
    def captured(self,response):
        try:
            # 自动检测正在使用的请求不能反过来改写网页筛选配置或清空基准。
            if self.checking or self.restoring:return
            u=urlsplit(response.url)
            if u.scheme=='https' and u.hostname=='aapw.nbcb.com.cn' and u.path.startswith('/ipayPcView/api/'):
                refreshed=response.all_headers().get('x-gw-session-id')
                if refreshed and self.logged_in:
                    exporter.atomic_json(ROOT/'auth.json',{'session_id':refreshed})
                    self.last_keepalive=time.monotonic()
            if '/pc/transDetail/list' not in response.url:return
            request=response.request
            headers=request.all_headers()
            refreshed=response.all_headers().get('x-gw-session-id')
            if refreshed:headers['x-gw-session-id']=refreshed
            result=parse_capture(response.url,headers,request.post_data_json,response.json())
            if result is None:return
            session,config=result
            cfg_path=ROOT/'config.json'
            exporter.atomic_json(ROOT/'auth.json',{'session_id':session})
            exporter.atomic_json(cfg_path,config)
            self.set_auth(True)
            if not self.capture_announced:
                self.capture_announced=True
                self.emit('登录和查询范围已获取。可以开始监测（关闭浏览器后也会自动在后台保持运行）。')
        except exporter.LoginExpired:
            self.set_auth(False,'请重新登录。')
        except Exception:
            self.emit('未能读取查询信息，请登录后在交易明细点击“查询”。')
    def dismiss_idle_prompt(self,page):
        """银行前端 15 分钟无 axios 响应会弹出“保持登录”，自动点击以重置前端 19 分钟强退计时器。"""
        try:
            clicked=page.evaluate('''() => {
                const boxes = document.querySelectorAll('.el-message-box__wrapper');
                for (const box of boxes) {
                    const style = window.getComputedStyle(box);
                    if (style.display === 'none' || style.visibility === 'hidden') continue;
                    const text = box.innerText || '';
                    if (!text.includes('长时间停留')) continue;
                    for (const btn of box.querySelectorAll('button')) {
                        if ((btn.innerText || '').trim() === '保持登录') {
                            btn.click();
                            return true;
                        }
                    }
                }
                return false;
            }''')
            if clicked:
                self.last_keepalive=time.monotonic()
                logging.info('已自动点击银行页面“保持登录”提示以维持会话')
            return bool(clicked)
        except Exception:
            return False
    def keep_session_alive(self,page):
        """静默调用银行 /pc/login/session/renew 续期后端会话，防止长间隔下过期。"""
        auth_path=ROOT/'auth.json'
        if not auth_path.exists():return
        self.last_keepalive=time.monotonic()
        try:
            session=json.loads(auth_path.read_text(encoding='utf-8')).get('session_id')
            if not session:return
            client=BrowserClient(page)
            client.headers.update({'X-GW-APP-ID':'1004','X-GW-APP-MAIN-ID':'1004','X-GW-SESSION-ID':session,
                                   'Content-Type':'application/json; charset=UTF-8'})
            resp=exporter.post(client,{'base_url':RENEW_API_BASE,'timeout_seconds':15},'renew',{})
            exporter.check_json(resp.json())
            logging.info('已完成会话静默续期')
        except exporter.LoginExpired:
            self.set_auth(False,'会话已过期，请重新登录。')
        except Exception as e:
            logging.warning('会话静默续期未完成：%s',type(e).__name__)
    def open_login(self,p):
        self.login_page_verified=False
        self.capture_announced=False
        if self.context and self.headless:
            try:self.context.close()
            except Exception:pass
            self.context=None;self.headless=False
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
        self.context=launch_browser_context(p, ROOT/'browser-profile', headless=False)
        self.headless=False
        self.context.add_init_script(SILENT_IDLE_GUARD_SCRIPT)
        self.context.on('response',self.captured)
        page=self.context.pages[0] if self.context.pages else self.context.new_page()
        page.goto(LOGIN)
        self.emit('请在打开的浏览器中完成登录和验证码，进入交易明细，确认筛选范围后点击“查询”。')
    def recover_background_context(self,p,old_context=None):
        """用户关闭可见浏览器窗口后，自动在后台无头模式接管当前会话，避免误关导致退出登录。"""
        if old_context is not None:
            try:old_context.close()
            except Exception:pass
        if not self.logged_in or not (ROOT/'auth.json').exists():return False
        try:
            session=json.loads((ROOT/'auth.json').read_text(encoding='utf-8')).get('session_id')
            if not session:return False
            if self.context:
                try:self.context.close()
                except Exception:pass
                self.context=None
            last_err=None
            for attempt in range(3):
                try:
                    self.context=launch_browser_context(p, ROOT/'browser-profile', headless=True)
                    break
                except Exception as err:
                    last_err=err
                    time.sleep(0.5*(attempt+1))
            if not self.context:
                raise last_err or RuntimeError('无法启动后台浏览器')
            self.headless=True
            self.context.on('response',self.captured)
            self.context.add_init_script(SILENT_IDLE_GUARD_SCRIPT + "\nif (location.origin === 'https://aapw.nbcb.com.cn' && !sessionStorage.getItem('sessionId')) sessionStorage.setItem('sessionId', "+json.dumps(session)+");")
            page=self.context.pages[0] if self.context.pages else self.context.new_page()
            page.goto(TRANSACTIONS,wait_until='domcontentloaded',timeout=30000)
            page.evaluate("value => sessionStorage.setItem('sessionId', value)",session)
            self.login_page_verified=urlsplit(page.url).fragment.strip('/').startswith('login')
            self.last_keepalive=time.monotonic()
            logging.info('浏览器窗口已关闭，已自动切换至后台无头模式继续运行')
            self.emit('浏览器窗口已关闭，已自动切换至后台静默运行，监测与保活不受影响。')
            return True
        except Exception as e:
            logging.warning('切换后台无头模式失败：%s: %s',type(e).__name__,str(e)[:160])
            if self.context:
                try:self.context.close()
                except Exception:pass
                self.context=None;self.headless=False
            return False
    def restore_session(self,p):
        """只验证保存的会话，不导出、不改新增基准，也不启动定时监测。"""
        if not (ROOT/'auth.json').exists() or not (ROOT/'config.json').exists():return
        self.restoring=True;self.publish_state()
        self.emit('正在后台自动检查上次登录状态…')
        try:
            auth=json.loads((ROOT/'auth.json').read_text(encoding='utf-8'))
            config=json.loads((ROOT/'config.json').read_text(encoding='utf-8'))
            session=auth.get('session_id')
            if not session:raise exporter.LoginExpired('未保存有效会话')
            self.context=launch_browser_context(p, ROOT/'browser-profile', headless=True)
            self.headless=True
            self.context.on('response',self.captured)
            # 银行用户资料在持久化 localStorage 中；sessionId 则需要在新浏览器进程恢复，同时屏蔽前端长时间停留强退定时器。
            self.context.add_init_script(SILENT_IDLE_GUARD_SCRIPT + "\nif (location.origin === 'https://aapw.nbcb.com.cn' && !sessionStorage.getItem('sessionId')) sessionStorage.setItem('sessionId', "+json.dumps(session)+");")
            page=self.context.pages[0] if self.context.pages else self.context.new_page()
            page.goto(TRANSACTIONS,wait_until='domcontentloaded',timeout=30000)
            client=BrowserClient(page)
            client.headers.update({'X-GW-APP-ID':'1004','X-GW-APP-MAIN-ID':'1004','X-GW-SESSION-ID':session,
                                   'Content-Type':'application/json; charset=UTF-8'})
            config['time_range']=self.time_range
            day=exporter.datetime.now(exporter.ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d')
            params=exporter.today_params(config,day)
            result=exporter.check_json(exporter.post(client,config,'list',{'pageNo':1,'pageSize':1,'params':params}).json())
            exporter.required(exporter.required(result,'data','登录验证'),'transFlwPage','登录验证')
            refreshed=client.headers['X-GW-SESSION-ID']
            page.evaluate("value => sessionStorage.setItem('sessionId', value)",refreshed)
            self.login_page_verified=urlsplit(page.url).fragment.strip('/').startswith('login')
            self.capture_announced=True;self.set_auth(True)
            self.emit('已自动验证上次登录仍有效（后台静默运行），可直接开始监测。')
        except exporter.LoginExpired:
            if self.context:
                try:self.context.close()
                except Exception:pass
                self.context=None;self.headless=False
            self.set_auth(False)
            self.emit('上次登录已过期，请点击“登录”重新登录并查询交易明细。')
        except Exception as e:
            if self.context:
                try:self.context.close()
                except Exception:pass
                self.context=None;self.headless=False
            self.set_auth(False)
            logging.error('自动验证登录未完成：%s',type(e).__name__)
            self.emit('暂时无法验证上次登录（'+type(e).__name__+'）。可点击“登录”重试，不会清除已保存会话。')
        finally:self.restoring=False;self.publish_state()
    def check(self,force_export=False):
        self.checking=True;self.publish_state()
        self.last_check_day=exporter.datetime.now(exporter.ZoneInfo('Asia/Shanghai')).date()
        result=None
        try:
            cfg=json.loads((ROOT/'config.json').read_text(encoding='utf-8'))
            cfg['time_range']=self.time_range
            if not self.context or not self.context.pages:
                raise exporter.LoginExpired('请保持程序打开的 Edge 浏览器运行')
            pages=[p for p in self.context.pages if urlsplit(p.url).hostname=='aapw.nbcb.com.cn']
            if not pages:raise exporter.LoginExpired('请在程序打开的 Edge 中重新登录')
            if force_export:
                self.emit('正在立即导出所选时间范围的全部交易…')
                result=exporter.export_now(cfg,BrowserClient(pages[0]),on_report=self.report)
            else:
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
            self.checking=False
            next_text=self.schedule_next()
            if result is not None:
                self.last_keepalive=time.monotonic()
                self.emit(result+'\n正在监测，下次检查：'+next_text if self.monitoring else '本次检查完成：'+result+'\n当前未开启定时监测。')
    def run(self):
        try:
            with sync_playwright() as p:
                self.restore_session(p)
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
                            logging.error('打开浏览器失败：%s',type(e).__name__)
                            self.emit('无法打开浏览器。请确认已安装 Chrome 或 Edge，并关闭另一个本工具窗口。')
                    elif cmd in ('start','once','export_now'):
                        if cmd=='start':self.monitoring=True
                        self.check(force_export=(cmd=='export_now'))
                    elif cmd=='stop':self.monitoring=False;self.publish_state();self.emit('已停止监测。')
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
                                if bank and any(not urlsplit(page.url).fragment.strip('/').startswith('login') for page in bank):
                                    self.login_page_verified=False
                                if bank and not self.login_page_verified and all(urlsplit(page.url).fragment.strip('/').startswith('login') for page in bank):
                                    self.set_auth(False,'请点击登录按钮重新登录。')
                                now_mono=time.monotonic()
                                if bank and now_mono-self.last_prompt_scan>=2.0:
                                    self.last_prompt_scan=now_mono
                                    for page in bank:self.dismiss_idle_prompt(page)
                                if bank and self.logged_in and now_mono-self.last_keepalive>=KEEPALIVE_INTERVAL:
                                    self.keep_session_alive(bank[0])
                                pages[0].wait_for_timeout(200)
                            else:
                                old_ctx=self.context;self.context=None
                                if not self.recover_background_context(p,old_ctx):
                                    self.set_auth(False,'登录浏览器已关闭。')
                        except Exception:
                            old_ctx=self.context;self.context=None
                            if not self.recover_background_context(p,old_ctx):
                                self.set_auth(False,'登录浏览器已关闭。')
                    else:time.sleep(.2)
                if self.context:
                    try:self.context.close()
                    except Exception:pass
        except Exception as e:
            self.monitoring=False;self.checking=False;self.publish_state()
            self.emit('程序组件启动失败：'+type(e).__name__)

def countdown_text(monitoring,checking,deadline,now=None):
    if checking:return '检测中…'
    if not monitoring or deadline is None:return '--:--:--'
    remaining=max(0,math.ceil(deadline-(time.monotonic() if now is None else now)))
    hours,seconds=divmod(remaining,3600);minutes,seconds=divmod(seconds,60)
    return f'{hours:02d}:{minutes:02d}:{seconds:02d}'

def classify_log_event(event):
    new_val=event.get('new')
    result=str(event.get('result',''))
    if '失败' in result or '暂停' in result:
        return 'error', str(new_val), '✕ '+result
    has_new=isinstance(new_val,int) and new_val>0
    exported='已导出' in result or '已立即导出' in result
    if has_new or exported:
        new_text=f'+{new_val}' if has_new else str(new_val)
        return 'updated', new_text, '● '+result
    return 'idle', str(new_val), result

def main():
    lock=open(ROOT/'窗口锁','a+b')
    if os.name=='nt':
        import msvcrt
        lock.seek(0);lock.write(b'0');lock.flush();lock.seek(0)
        try:msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        except OSError:
            messagebox.showinfo('易收宝导出','程序已经打开，请使用现有窗口。');return
    else:
        import fcntl
        try:fcntl.flock(lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError:
            messagebox.showinfo('易收宝导出','程序已经打开，请使用现有窗口。');return
    logging.basicConfig(filename=ROOT/'运行日志.log',level=logging.INFO,encoding='utf-8',format='%(asctime)s %(levelname)s %(message)s')
    window=tk.Tk();window.title('易收宝自动导出 v'+updater.VERSION)
    window.geometry(f'1080x{min(860,max(740,window.winfo_screenheight()-80))}');window.minsize(1000,720)
    bg='#F1F5F9';ink='#0F172A';muted='#64748B';blue='#2563EB';white='#FFFFFF';border='#E2E8F0';soft='#F8FAFC'
    window.configure(bg=bg)
    style=ttk.Style(window);style.theme_use('clam')
    style.configure('.',font=(UI_FONT,10),background=bg,foreground=ink)
    style.configure('TFrame',background=bg)
    style.configure('TLabel',background=bg,foreground=ink)
    style.configure('Muted.TLabel',background=bg,foreground=muted,font=(UI_FONT,9))
    style.configure('Title.TLabel',background=bg,foreground=ink,font=(UI_FONT,17,'bold'))
    style.configure('Card.TFrame',background=white)
    style.configure('Card.TLabel',background=white,foreground=ink)
    style.configure('CardMuted.TLabel',background=white,foreground=muted,font=(UI_FONT,9))
    style.configure('CardTitle.TLabel',background=white,foreground=ink,font=(UI_FONT,10,'bold'))
    style.configure('TButton',padding=(12,6),background=white,foreground=ink,bordercolor=border,lightcolor=border,darkcolor=border,borderwidth=1,relief='solid')
    style.map('TButton',background=[('active','#EFF6FF'),('pressed','#DBEAFE')],foreground=[('disabled','#94A3B8')])
    style.configure('Soft.TButton',padding=(10,5),background=soft,foreground=ink,bordercolor=border,lightcolor=border,darkcolor=border,borderwidth=1,relief='solid')
    style.map('Soft.TButton',background=[('active','#E2E8F0')],foreground=[('disabled','#94A3B8')])
    style.configure('Primary.TButton',padding=(16,7),background=blue,foreground=white,bordercolor=blue,lightcolor=blue,darkcolor=blue,borderwidth=1,relief='solid')
    style.map('Primary.TButton',background=[('disabled','#BFDBFE'),('active','#1D4ED8')],bordercolor=[('disabled','#BFDBFE'),('active','#1D4ED8')],foreground=[('disabled','#F8FAFC'),('active',white)])
    style.configure('Stop.TButton',padding=(14,7),foreground='#B42318',background='#FEF2F2',bordercolor='#FECACA',lightcolor='#FECACA',darkcolor='#FECACA',borderwidth=1,relief='solid')
    style.map('Stop.TButton',background=[('disabled','#F8FAFC'),('active','#FEE2E2')],foreground=[('disabled','#94A3B8'),('active','#991B1B')],bordercolor=[('disabled',border),('active','#FCA5A5')])
    style.configure('TEntry',padding=(6,5),fieldbackground=white,bordercolor=border,lightcolor=border,darkcolor=border)
    style.configure('TSpinbox',padding=(5,4),fieldbackground=white,bordercolor=border,lightcolor=border,darkcolor=border)
    style.configure('TCombobox',padding=(6,4),fieldbackground=white,bordercolor=border,lightcolor=border,darkcolor=border)
    style.map('TCombobox',fieldbackground=[('readonly',white)],selectbackground=[('readonly',white)],selectforeground=[('readonly',ink)])
    style.configure('Treeview',background=white,fieldbackground=white,foreground=ink,rowheight=32,borderwidth=0,relief='flat')
    style.configure('Treeview.Heading',background=soft,foreground='#475569',font=(UI_FONT,9,'bold'),padding=(10,8),relief='flat')
    style.map('Treeview',background=[('selected','#BFDBFE')],foreground=[('selected',ink)])
    def make_card(parent,padx=18,pady=14):
        outer=tk.Frame(parent,bg=white,highlightbackground=border,highlightthickness=1,bd=0)
        inner=ttk.Frame(outer,style='Card.TFrame',padding=(padx,pady))
        inner.pack(fill='both',expand=True)
        return outer,inner
    panel=ttk.Frame(window,padding=(22,16));panel.pack(fill='both',expand=True)
    header=ttk.Frame(panel);header.pack(fill='x',pady=(0,12))
    brand=ttk.Frame(header);brand.pack(side='left')
    tk.Frame(brand,bg=blue,width=5,height=24).pack(side='left',padx=(0,10))
    ttk.Label(brand,text='易收宝自动导出',style='Title.TLabel').pack(side='left')
    tk.Label(brand,text='v'+updater.VERSION+' · 北京时间',bg='#E2E8F0',fg='#334155',font=(UI_FONT,9),padx=8,pady=2).pack(side='left',padx=(10,0))
    tk.Label(brand,text='静默保活',bg='#ECFDF5',fg='#047857',font=(UI_FONT,9),padx=8,pady=2).pack(side='left',padx=(6,0))
    update_events=queue.Queue()
    update_busy=[False]
    pending_update=[None]
    update_status=tk.StringVar(value='检查更新')
    def check_updates(silent=False, download=None):
        if update_busy[0]:return
        update_busy[0]=True
        update_status.set('正在下载…' if download else '检查中…')
        def task():
            try:
                if download:
                    path=updater.download(download,Path.home()/'Downloads')
                    update_events.put(('download',path,False))
                else:
                    update_events.put(('ok',updater.domestic_update(),silent))
            except updater.UpdateError as e:update_events.put(('error',str(e),silent))
            except Exception:update_events.put(('error','无法连接 Gitee 或保存更新，请检查网络和下载目录。',silent))
        threading.Thread(target=task,daemon=True).start()
    ttk.Button(header,text='发行版',style='Soft.TButton',command=lambda:webbrowser.open(updater.SITE+'/releases')).pack(side='right',padx=(6,0))
    ttk.Button(header,textvariable=update_status,style='Soft.TButton',command=check_updates).pack(side='right')
    def poll_updates():
        try:
            while True:
                item=update_events.get_nowait();update_busy[0]=False;update_status.set('检查更新')
                if item[0]=='ok':
                    info=item[1]
                    if info:
                        if messagebox.askyesno('发现新版',f"易收宝 {info['tag']} 已发布，是否从 Gitee 下载并校验？"):
                            check_updates(download=info)
                    elif not item[2]:messagebox.showinfo('检查更新','暂无可下载的新版本。')
                elif item[0]=='download':
                    if updater.can_self_update():
                        if messagebox.askyesno('下载校验通过',f'新版已下载并校验通过：\n{item[1]}\n\n是否立即退出当前程序、自动覆盖更新并重新启动？\n（当前日期设置和登录状态会自动保留）'):
                            pending_update[0]=item[1]
                            if runtime['checking']:
                                status.set('新版已就绪，将在本轮检测/导出完成后自动退出并覆盖更新…')
                        else:
                            messagebox.showinfo('已保存新版',f'已保存到 {item[1]}，可稍后自行替换。')
                            open_path(item[1].parent)
                    else:
                        messagebox.showinfo('下载校验通过',f'已保存到 {item[1]}。请等待导出完成、退出旧版后双击新版。')
                        open_path(item[1].parent)
                elif item[0]=='error' and not item[2]:messagebox.showerror('检查更新',item[1])
        except queue.Empty:pass
        window.after(250,poll_updates)
    poll_updates()
    if os.name=='nt':
        window.after(3000,lambda:check_updates(True))
    commands=queue.Queue();events=queue.Queue();worker=Worker(commands,events);worker.start()
    selected=load_settings().get('time_range')
    now_cn=exporter.datetime.now(exporter.ZoneInfo('Asia/Shanghai'))
    today=now_cn.strftime('%Y/%m/%d')
    yesterday=(now_cn-timedelta(days=1)).strftime('%Y/%m/%d')
    day_before=(now_cn-timedelta(days=2)).strftime('%Y/%m/%d')
    active_range_text=tk.StringVar(value='当前范围：'+(selected['start']+' 至 '+selected['end'] if selected else '今日（跨天自动更新）'))
    hero_outer,hero=make_card(panel,padx=20,pady=15);hero_outer.pack(fill='x',pady=(0,12))
    hero_top=ttk.Frame(hero,style='Card.TFrame');hero_top.pack(fill='x')
    hero_top.columnconfigure(0,weight=1);hero_top.columnconfigure(1,weight=0)
    left_info=ttk.Frame(hero_top,style='Card.TFrame');left_info.grid(row=0,column=0,sticky='nw')
    state_pill=tk.Frame(left_info,bg='#FEF2F2',padx=10,pady=5)
    state_pill.pack(anchor='w')
    lamp=tk.Canvas(state_pill,width=20,height=20,bg='#FEF2F2',highlightthickness=0)
    lamp.pack(side='left',padx=(0,7));halo=lamp.create_oval(1,1,19,19,fill='#FEE2E2',outline='');dot=lamp.create_oval(5,5,15,15,fill='#DC2626',outline='')
    run_label=tk.StringVar(value='已停止')
    run_text=tk.Label(state_pill,textvariable=run_label,bg='#FEF2F2',fg='#B42318',font=(UI_FONT,14,'bold'));run_text.pack(side='left')
    auth_label=tk.StringVar(value='未登录 · 请先登录并查询交易明细')
    tk.Label(left_info,textvariable=auth_label,bg=white,fg=muted,font=(UI_FONT,10)).pack(anchor='w',pady=(8,0))
    tk.Label(left_info,textvariable=active_range_text,bg='#EFF6FF',fg='#1D4ED8',font=(UI_FONT,9),padx=10,pady=4).pack(anchor='w',pady=(8,0))
    timer_card=tk.Frame(hero_top,bg=soft,highlightbackground=border,highlightthickness=1,padx=18,pady=10)
    timer_card.grid(row=0,column=1,padx=(24,0),sticky='ne')
    tk.Label(timer_card,text='距离下次自动检测',bg=soft,fg=muted,font=(UI_FONT,9)).pack(anchor='e')
    timer=tk.StringVar(value='--:--:--')
    timer_label=tk.Label(timer_card,textvariable=timer,bg=soft,fg='#94A3B8',font=(MONO_FONT,32,'bold'));timer_label.pack(anchor='e')
    next_time=tk.StringVar(value='停止状态，不会自动检测')
    tk.Label(timer_card,textvariable=next_time,bg=soft,fg=muted,font=(UI_FONT,9)).pack(anchor='e',pady=(2,0))
    tk.Frame(hero,bg='#EEF2F7',height=1).pack(fill='x',pady=(14,10))
    buttons=ttk.Frame(hero,style='Card.TFrame');buttons.pack(fill='x')
    runtime={'monitoring':False,'checking':False,'deadline':None,'next_display':'—','logged_in':False,'restoring':False}
    cfg_outer,cfg_card=make_card(panel,padx=18,pady=12);cfg_outer.pack(fill='x',pady=(0,10))
    cfg_head=ttk.Frame(cfg_card,style='Card.TFrame');cfg_head.pack(fill='x',pady=(0,10))
    ttk.Label(cfg_head,text='检测范围与频率',style='CardTitle.TLabel').pack(side='left')
    ttk.Label(cfg_head,text='开始监测、立即检查或立即导出时会自动应用当前设置',style='CardMuted.TLabel').pack(side='right')
    is_yesterday=bool(selected and selected.get('start')==yesterday+' 00:00:00' and selected.get('end')==yesterday+' 23:59:59')
    is_day_before=bool(selected and selected.get('start')==day_before+' 00:00:00' and selected.get('end')==day_before+' 23:59:59')
    range_mode=tk.StringVar(value='昨日' if is_yesterday else ('前日' if is_day_before else ('自选时间' if selected else '今日')))
    start_value=tk.StringVar(value=selected['start'] if selected else today+' 00:00:00')
    end_value=tk.StringVar(value=selected['end'] if selected else today+' 23:59:59')
    range_row=ttk.Frame(cfg_card,style='Card.TFrame');range_row.pack(fill='x',pady=(0,8))
    ttk.Label(range_row,text='交易时间',style='Card.TLabel',width=8).pack(side='left')
    mode_box=ttk.Combobox(range_row,textvariable=range_mode,values=['今日','昨日','前日','自选时间'],state='readonly',width=9)
    mode_box.pack(side='left',padx=(4,10))
    def on_mode_change(_event=None):
        mode=range_mode.get()
        now_dt=exporter.datetime.now(exporter.ZoneInfo('Asia/Shanghai'))
        offsets={'今日':0,'昨日':1,'前日':2}
        if mode in offsets:
            d=(now_dt-timedelta(days=offsets[mode])).strftime('%Y/%m/%d')
            start_value.set(d+' 00:00:00');end_value.set(d+' 23:59:59')
            save_range(True)
    mode_box.bind('<<ComboboxSelected>>',on_mode_change)
    def pick_date(value):
        try:original=exporter.datetime.strptime(value.get(),'%Y/%m/%d %H:%M:%S')
        except ValueError:original=exporter.datetime.now()
        popup=tk.Toplevel(window);popup.title('选择日期');popup.configure(bg=white);popup.transient(window);popup.grab_set()
        year=tk.IntVar(value=original.year);month=tk.IntVar(value=original.month)
        nav=ttk.Frame(popup,style='Card.TFrame',padding=(12,10));nav.pack(fill='x')
        ttk.Spinbox(nav,from_=2000,to=2100,textvariable=year,width=6).pack(side='left')
        ttk.Label(nav,text='年',style='Card.TLabel').pack(side='left',padx=(4,8))
        ttk.Spinbox(nav,from_=1,to=12,textvariable=month,width=4).pack(side='left')
        ttk.Label(nav,text='月',style='Card.TLabel').pack(side='left',padx=4)
        grid=ttk.Frame(popup,style='Card.TFrame',padding=(12,4,12,12));grid.pack()
        def choose(day):
            value.set(f'{year.get():04d}/{month.get():02d}/{day:02d} '+original.strftime('%H:%M:%S'))
            range_mode.set('自选时间')
            popup.destroy()
        def draw(*args):
            try:y=year.get();m=month.get();weeks=calendar.monthcalendar(y,m)
            except (ValueError,tk.TclError):return
            for child in grid.winfo_children():child.destroy()
            for col,label in enumerate('一二三四五六日'):ttk.Label(grid,text=label,style='CardMuted.TLabel').grid(row=0,column=col,pady=(0,4))
            for row,week in enumerate(weeks,1):
                for col,day in enumerate(week):
                    if day:ttk.Button(grid,text=str(day),style='Soft.TButton',width=3,command=lambda d=day:choose(d)).grid(row=row,column=col,padx=2,pady=2)
        year.trace_add('write',draw);month.trace_add('write',draw);draw()
    start_entry=ttk.Entry(range_row,textvariable=start_value,width=20)
    start_entry.pack(side='left')
    start_entry.bind('<KeyRelease>',lambda _e:range_mode.set('自选时间'))
    ttk.Button(range_row,text='日历',style='Soft.TButton',command=lambda:pick_date(start_value)).pack(side='left',padx=(4,8))
    ttk.Label(range_row,text='至',style='CardMuted.TLabel').pack(side='left',padx=(0,8))
    end_entry=ttk.Entry(range_row,textvariable=end_value,width=20)
    end_entry.pack(side='left')
    end_entry.bind('<KeyRelease>',lambda _e:range_mode.set('自选时间'))
    ttk.Button(range_row,text='日历',style='Soft.TButton',command=lambda:pick_date(end_value)).pack(side='left',padx=(4,10))
    saved_range=[selected]
    def save_range(force=True):
        value=None
        if range_mode.get()!='今日':
            try:
                a,b=exporter.validate_range(start_value.get().strip(),end_value.get().strip())
                value={'start':a.strftime('%Y/%m/%d %H:%M:%S'),'end':b.strftime('%Y/%m/%d %H:%M:%S')}
            except ValueError:
                messagebox.showerror('时间范围错误','请输入有效日期和时分秒（年/月/日 时:分:秒），且开始时间不能晚于结束时间。');return False
        if force or value!=saved_range[0]:
            saved_range[0]=value
            active_range_text.set('当前范围：'+(value['start']+' 至 '+value['end'] if value else '今日（跨天自动更新）'))
            commands.put(('range',value))
        return True
    ttk.Button(range_row,text='应用时间',style='Soft.TButton',command=lambda:save_range(True)).pack(side='right')
    interval_row=ttk.Frame(cfg_card,style='Card.TFrame');interval_row.pack(fill='x')
    ttk.Label(interval_row,text='随机间隔',style='Card.TLabel',width=8).pack(side='left')
    low,high=load_intervals()
    saved_interval=[(low,high)]
    interval_min=tk.StringVar(value=f'{low:g}');interval_max=tk.StringVar(value=f'{high:g}')
    ttk.Spinbox(interval_row,from_=1,to=1440,textvariable=interval_min,width=6).pack(side='left',padx=(4,6))
    ttk.Label(interval_row,text='至',style='CardMuted.TLabel').pack(side='left')
    ttk.Spinbox(interval_row,from_=1,to=1440,textvariable=interval_max,width=6).pack(side='left',padx=6)
    ttk.Label(interval_row,text='分钟（发现新增交易后导出所选范围完整列表）',style='CardMuted.TLabel').pack(side='left',padx=(2,0))
    def save_interval(force=True):
        try:new_low,new_high=validate_intervals(interval_min.get(),interval_max.get())
        except (ValueError,TypeError):messagebox.showerror('输入错误','请输入1到1440之间的分钟数，最小值不能大于最大值。');return False
        if force or (new_low,new_high)!=saved_interval[0]:
            saved_interval[0]=(new_low,new_high)
            commands.put(('interval',new_low,new_high))
        return True
    ttk.Button(interval_row,text='应用间隔',style='Soft.TButton',command=lambda:save_interval(True)).pack(side='right')
    def trigger_action(cmd):
        if cmd in ('start','once'):
            if not save_interval(False) or not save_range(False):return
        elif cmd=='export_now':
            if not save_range(False):return
        commands.put(cmd)
    action_buttons={}
    for label,cmd in [('未登录（登录）','login'),('开始监测','start'),('立即检查','once'),('立即导出','export_now'),('停止监测','stop')]:
        button=ttk.Button(buttons,text=label,style='Primary.TButton' if cmd=='start' else ('Stop.TButton' if cmd=='stop' else 'TButton'),command=lambda c=cmd:trigger_action(c))
        button.pack(side='left',padx=(0,8));action_buttons[cmd]=button
    action_buttons['start'].configure(state='disabled');action_buttons['once'].configure(state='disabled');action_buttons['export_now'].configure(state='disabled')
    def open_folder():
        EXPORTS.mkdir(parents=True,exist_ok=True);open_path(EXPORTS)
    ttk.Button(buttons,text='打开导出目录',style='Soft.TButton',command=open_folder).pack(side='right')
    status_outer=tk.Frame(panel,bg='#EFF6FF',highlightbackground='#BFDBFE',highlightthickness=1,bd=0)
    status_outer.pack(fill='x',pady=(0,10))
    tk.Frame(status_outer,bg=blue,width=4).pack(side='left',fill='y')
    status=tk.StringVar(value='先点击“登录”。无需复制 Cookie 或会话值。')
    tk.Label(status_outer,textvariable=status,bg='#EFF6FF',fg='#1E3A8A',font=(UI_FONT,9),wraplength=980,justify='left',padx=12,pady=8).pack(side='left',fill='x',expand=True)
    log_outer,log_card=make_card(panel,padx=14,pady=12);log_outer.pack(fill='both',expand=True)
    log_header=ttk.Frame(log_card,style='Card.TFrame');log_header.pack(fill='x',pady=(0,8))
    ttk.Label(log_header,text='检测记录',style='CardTitle.TLabel').pack(side='left')
    legend=ttk.Frame(log_header,style='Card.TFrame');legend.pack(side='left',padx=(14,0))
    tk.Label(legend,text='● 有更新 / 已导出',bg='#DCFCE7',fg='#166534',font=(UI_FONT,8,'bold'),padx=7,pady=1).pack(side='left',padx=(0,6))
    tk.Label(legend,text='✕ 异常 / 暂停',bg='#FEE2E2',fg='#B91C1C',font=(UI_FONT,8),padx=7,pady=1).pack(side='left')
    ttk.Label(log_header,text='点击任意记录打开对应文件夹',style='CardMuted.TLabel').pack(side='right')
    log_frame=ttk.Frame(log_card,style='Card.TFrame');log_frame.pack(fill='both',expand=True)
    logs=ttk.Treeview(log_frame,columns=('time','data_range','total','new','result'),show='headings',height=7,selectmode='browse')
    for key,label,width,anchor in [
        ('time','检查时间',160,'w'),
        ('data_range','数据日期',185,'w'),
        ('total','数据量',72,'center'),
        ('new','新增',76,'center'),
        ('result','结果',360,'w'),
    ]:
        logs.heading(key,text=label,anchor=anchor)
        logs.column(key,width=width,minwidth=60,anchor=anchor,stretch=key=='result')
    scrollbar=ttk.Scrollbar(log_frame,orient='vertical',command=logs.yview)
    logs.configure(yscrollcommand=scrollbar.set);scrollbar.pack(side='right',fill='y');logs.pack(side='left',fill='both',expand=True)
    logs.tag_configure('idle_odd',background=white,foreground='#64748B',font=(UI_FONT,10))
    logs.tag_configure('idle_even',background='#F8FAFC',foreground='#64748B',font=(UI_FONT,10))
    logs.tag_configure('updated',background='#DCFCE7',foreground='#166534',font=(UI_FONT,10,'bold'))
    logs.tag_configure('error',background='#FEE2E2',foreground='#B91C1C',font=(UI_FONT,10,'bold'))
    log_targets={}
    def open_log_directory(event):
        iid=logs.identify_row(event.y)
        if iid and iid in log_targets:
            folder=Path(log_targets[iid]);folder.mkdir(parents=True,exist_ok=True);open_path(folder)
    logs.bind('<ButtonRelease-1>',open_log_directory)
    footer=ttk.Frame(panel);footer.pack(fill='x',pady=(10,0))
    ttk.Label(footer,text='导出目录：'+str(EXPORTS),style='Muted.TLabel').pack(side='left')
    ttk.Label(footer,text='可最小化运行 · 关闭程序、电脑休眠或登录失效时停止',style='Muted.TLabel').pack(side='right')
    ui_day=[today]
    def poll():
        current_day=exporter.datetime.now(exporter.ZoneInfo('Asia/Shanghai')).strftime('%Y/%m/%d')
        if current_day!=ui_day[0]:
            ui_day[0]=current_day
            if range_mode.get()=='今日':
                start_value.set(current_day+' 00:00:00');end_value.set(current_day+' 23:59:59')
        try:
            while True:
                event=events.get_nowait()
                if isinstance(event,dict) and event.get('kind')=='auth':
                    ready=event['logged_in'];action_buttons['login'].configure(text='已登录' if ready else '已退出（重新登录）')
                    action_buttons['start'].configure(state='normal' if ready else 'disabled');action_buttons['once'].configure(state='normal' if ready else 'disabled');action_buttons['export_now'].configure(state='normal' if ready else 'disabled')
                elif isinstance(event,dict) and event.get('kind')=='state':
                    runtime.update(event)
                elif isinstance(event,dict) and event.get('kind')=='log':
                    kind,new_text,result_text=classify_log_event(event)
                    tag=kind if kind in ('updated','error') else ('idle_even' if len(log_targets)%2==0 else 'idle_odd')
                    iid=logs.insert('',0,values=(event['time'],event.get('data_range','—'),event['total'],new_text,result_text),tags=(tag,))
                    log_targets[iid]=event['directory']
                    children=logs.get_children()
                    for old in children[500:]:logs.delete(old);log_targets.pop(old,None)
                else:status.set(str(event)[:240])
        except queue.Empty:pass
        active=runtime['monitoring'] or runtime['checking']
        if runtime['checking']:
            pill_bg,halo_bg,dot_bg,fg='#EFF6FF','#DBEAFE',blue,'#1D4ED8'
        elif runtime['monitoring']:
            pill_bg,halo_bg,dot_bg,fg='#ECFDF5','#DCFCE7','#16A34A','#15803D'
        else:
            pill_bg,halo_bg,dot_bg,fg='#FEF2F2','#FEE2E2','#DC2626','#B42318'
        state_pill.configure(bg=pill_bg);lamp.configure(bg=pill_bg);run_text.configure(bg=pill_bg,fg=fg)
        lamp.itemconfigure(halo,fill=halo_bg);lamp.itemconfigure(dot,fill=dot_bg)
        run_label.set('正在检测' if runtime['checking'] else ('运行中' if runtime['monitoring'] else '已停止'))
        auth_label.set('正在检查上次登录状态…' if runtime['restoring'] else ('已登录 · 会话有效' if runtime['logged_in'] else '未登录或已退出 · 自动检测已停止'))
        action_buttons['login'].configure(text='正在验证登录…' if runtime['restoring'] else ('已登录' if runtime['logged_in'] else '登录 / 重新登录'),state='disabled' if runtime['restoring'] else 'normal')
        timer.set(countdown_text(runtime['monitoring'],runtime['checking'],runtime['deadline']))
        timer_label.configure(fg=blue if active else '#94A3B8',font=(UI_FONT,24,'bold') if runtime['checking'] else (MONO_FONT,32,'bold'))
        next_time.set('本轮检测完成后计算下一次时间' if runtime['checking'] else ('下次检测：'+runtime['next_display'] if runtime['monitoring'] else '停止状态，不会自动检测'))
        if runtime['logged_in']:
            action_buttons['start'].configure(state='disabled' if runtime['monitoring'] or runtime['checking'] else 'normal')
            action_buttons['once'].configure(state='disabled' if runtime['checking'] else 'normal')
            action_buttons['export_now'].configure(state='disabled' if runtime['checking'] else 'normal')
        action_buttons['stop'].configure(state='normal' if runtime['monitoring'] else 'disabled')
        if pending_update[0] and not runtime['checking']:
            target_exe=pending_update[0];pending_update[0]=None
            try:
                if range_mode.get()=='今日':save_setting('time_range',None)
                else:
                    a,b=exporter.validate_range(start_value.get().strip(),end_value.get().strip())
                    save_setting('time_range',{'start':a.strftime('%Y/%m/%d %H:%M:%S'),'end':b.strftime('%Y/%m/%d %H:%M:%S')})
            except Exception:pass
            try:
                new_low,new_high=validate_intervals(interval_min.get(),interval_max.get())
                data=load_settings();data.update(interval_min=new_low,interval_max=new_high)
                exporter.atomic_json(ROOT/'settings.json',data)
            except Exception:pass
            try:
                updater.apply_windows_update(target_exe)
                close()
                return
            except Exception as e:
                logging.error('启动自动覆盖更新失败：%s',type(e).__name__)
                messagebox.showerror('自动更新失败',f'无法自动替换旧版，已保存到 {target_exe}，请退出后手动替换。')
                open_path(target_exe.parent)
        window.after(200,poll)
    def close():
        commands.put('quit');window.destroy()
    window.protocol('WM_DELETE_WINDOW',close);poll();window.mainloop()
    worker.join(timeout=5)
    try:lock.close()
    except Exception:pass

if __name__=='__main__':main()
