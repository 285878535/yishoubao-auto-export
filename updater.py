"""Read-only build discovery. No bank session or transaction data leaves the app."""
import ctypes
import os
import re
import requests

VERSION = '2.2'
REPO = '285878535/yishoubao-auto-export'
WORKFLOW = 'build-windows.yml'
CREDENTIAL_TARGET = 'YiShouBaoExporter/GitHubUpdates'
try:
    from build_info import RUN_NUMBER
except ImportError:
    RUN_NUMBER = 0

class UpdateError(Exception):
    pass

if os.name == 'nt':
    from ctypes import wintypes

    class Credential(ctypes.Structure):
        _fields_ = [('Flags', wintypes.DWORD), ('Type', wintypes.DWORD),
                    ('TargetName', wintypes.LPWSTR), ('Comment', wintypes.LPWSTR),
                    ('LastWritten', wintypes.FILETIME), ('CredentialBlobSize', wintypes.DWORD),
                    ('CredentialBlob', ctypes.POINTER(ctypes.c_ubyte)), ('Persist', wintypes.DWORD),
                    ('AttributeCount', wintypes.DWORD), ('Attributes', ctypes.c_void_p),
                    ('TargetAlias', wintypes.LPWSTR), ('UserName', wintypes.LPWSTR)]

def credential_api():
    if os.name != 'nt':
        raise UpdateError('保存更新授权仅支持 Windows。')
    api = ctypes.WinDLL('Advapi32.dll', use_last_error=True)
    api.CredWriteW.argtypes = [ctypes.POINTER(Credential), wintypes.DWORD]
    api.CredWriteW.restype = wintypes.BOOL
    api.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                             ctypes.POINTER(ctypes.POINTER(Credential))]
    api.CredReadW.restype = wintypes.BOOL
    api.CredFree.argtypes = [ctypes.c_void_p]
    api.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    api.CredDeleteW.restype = wintypes.BOOL
    return api

def save_token(token):
    token = token.strip()
    if not re.fullmatch(r'[A-Za-z0-9_]+', token) or len(token) > 2000:
        raise UpdateError('GitHub 令牌格式不正确。')
    api = credential_api()
    blob = (ctypes.c_ubyte * len(token)).from_buffer_copy(token.encode('ascii'))
    cred = Credential(Type=1, TargetName=CREDENTIAL_TARGET, CredentialBlobSize=len(token),
                      CredentialBlob=blob, Persist=2, UserName='GitHub')
    if not api.CredWriteW(ctypes.byref(cred), 0):
        raise UpdateError('无法保存到 Windows 凭据管理器。')

def load_token():
    api = credential_api()
    ptr = ctypes.POINTER(Credential)()
    if not api.CredReadW(CREDENTIAL_TARGET, 1, 0, ctypes.byref(ptr)):
        if ctypes.get_last_error() == 1168:
            return None
        raise UpdateError('无法读取 Windows 更新凭据。')
    try:
        return ctypes.string_at(ptr.contents.CredentialBlob, ptr.contents.CredentialBlobSize).decode('ascii')
    finally:
        api.CredFree(ptr)

def delete_token():
    api = credential_api()
    if not api.CredDeleteW(CREDENTIAL_TARGET, 1, 0) and ctypes.get_last_error() != 1168:
        raise UpdateError('无法删除更新凭据。')

def check_update(token, current_run=RUN_NUMBER, get=None):
    if not token:
        raise UpdateError('私有仓库需要 GitHub 只读令牌，请先打开更新设置。')
    get = get or requests.get
    headers = {'Authorization': 'Bearer ' + token, 'Accept': 'application/vnd.github+json',
               'X-GitHub-Api-Version': '2022-11-28'}
    def fetch(path, params=None):
        response = get('https://api.github.com/repos/' + REPO + path,
                       headers=headers, params=params, timeout=15, allow_redirects=False)
        if response.status_code in (401, 403, 404):
            raise UpdateError('无法读取私有仓库，请检查令牌是否过期，以及仓库 Actions 只读权限。')
        if response.status_code != 200:
            raise UpdateError('GitHub 更新服务暂不可用，请稍后重试。')
        return response.json()
    data = fetch('/actions/workflows/' + WORKFLOW + '/runs',
                 {'status': 'success', 'branch': 'main', 'event': 'push', 'per_page': 10})
    for run in data.get('workflow_runs', []):
        number = run.get('run_number')
        if not isinstance(number, int) or run.get('conclusion') != 'success':
            continue
        if number <= current_run:
            return None
        artifacts = fetch('/actions/runs/' + str(int(run['id'])) + '/artifacts')
        if any(a.get('name') == 'YiShouBao-Windows-x64' and not a.get('expired', True)
               for a in artifacts.get('artifacts', [])):
            return {'run_number': number, 'url': 'https://github.com/' + REPO + '/actions/runs/' + str(int(run['id'])),
                    'title': str(run.get('display_title', '新版本构建')),
                    'sha': str(run.get('head_sha', ''))[:7]}
    raise UpdateError('暂无可下载的新构建，构建产物可能已过期。')

import hashlib
import subprocess
import sys
import tempfile
from pathlib import Path

SITE = 'https://gitee.com/JasonXjx/yishoubaoAutoDownload'
API = 'https://gitee.com/api/v5/repos/JasonXjx/yishoubaoAutoDownload/releases'

def domestic_update(current=RUN_NUMBER, get=requests.get):
    response = get(API, timeout=15)
    response.raise_for_status()
    releases = response.json()
    if not isinstance(releases, list):
        raise UpdateError('无法读取 Gitee 版本列表。')
    choices = []
    for release in releases:
        tag = release.get('tag_name', '')
        match = re.fullmatch(r'v\d+\.\d+\.(\d+)', tag)
        if not match or release.get('prerelease') or int(match[1]) <= current:
            continue
        digest = re.search(r'SHA256: ([a-f0-9]{64})\b', release.get('body') or '')
        if digest and any(a.get('name') == 'YiShouBao.exe' for a in release.get('assets', [])):
            choices.append(dict(number=int(match[1]), tag=tag, digest=digest[1]))
    return max(choices, key=lambda item:item['number'], default=None)

def download(info, folder, get=requests.get):
    tag = info['tag']
    if not re.fullmatch(r'v\d+\.\d+\.\d+', tag):
        raise UpdateError('版本号无效')
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f'YiShouBao-{tag}.exe'
    digest = hashlib.sha256()
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as tmp:
        path = Path(tmp.name)
    try:
        with get(f'{SITE}/releases/download/{tag}/YiShouBao.exe', stream=True, timeout=45) as r, path.open('wb') as f:
            r.raise_for_status()
            for chunk in r.iter_content(262144):
                if f.tell()+len(chunk)>105000000:
                    raise UpdateError('下载文件过大')
                digest.update(chunk)
                f.write(chunk)
        if digest.hexdigest()!=info['digest']:
            raise UpdateError('下载校验失败，已丢弃文件。请稍后重试。')
        path.replace(target)
        return target
    finally:
        path.unlink(missing_ok=True)

def can_self_update():
    return os.name == 'nt' and bool(getattr(sys, 'frozen', False))

def build_windows_update_script(downloaded_exe, current_exe, pid):
    def ps_quote(value):
        return "'" + str(value).replace("'", "''") + "'"
    return (
        f"$pidToWait = {int(pid)}; "
        f"$src = {ps_quote(Path(downloaded_exe).resolve())}; "
        f"$dst = {ps_quote(Path(current_exe).resolve())}; "
        "for ($i = 0; $i -lt 60; $i++) { "
        "if (-not (Get-Process -Id $pidToWait -ErrorAction SilentlyContinue)) { break } "
        "Start-Sleep -Milliseconds 500 }; "
        "for ($i = 0; $i -lt 20; $i++) { "
        "try { Move-Item -LiteralPath $src -Destination $dst -Force -ErrorAction Stop; break } "
        "catch { Start-Sleep -Milliseconds 500 } }; "
        "Start-Process -FilePath $dst"
    )

def apply_windows_update(downloaded_exe, current_exe=None, pid=None, popen=subprocess.Popen):
    if not current_exe:
        current_exe = sys.executable
    if pid is None:
        pid = os.getpid()
    script = build_windows_update_script(downloaded_exe, current_exe, pid)
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) | getattr(subprocess, 'DETACHED_PROCESS', 0)
    popen(
        ['powershell', '-NoProfile', '-WindowStyle', 'Hidden', '-Command', script],
        creationflags=flags,
        close_fds=True,
    )
