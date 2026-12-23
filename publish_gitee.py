"""Publish the tested executable only. Never log authenticated response bodies."""
import os
import subprocess
import tempfile
import time
import hashlib
from pathlib import Path
import requests
import updater

exe = Path('dist/YiShouBao.exe')
digest = hashlib.sha256(exe.read_bytes()).hexdigest()
tag = f'v{updater.VERSION}.{updater.RUN_NUMBER}'
auth = {'Authorization': 'Bearer ' + os.environ['GITEE_TOKEN']}

def send(path, **kwargs):
    r = requests.post(updater.API + path, headers=auth, timeout=30,
                      allow_redirects=False, **kwargs)
    if r.status_code not in (200, 201):
        raise SystemExit(f'Gitee {path}: HTTP {r.status_code}')
    return r

def existing():
    response = requests.get(updater.API, timeout=30)
    response.raise_for_status()
    return next((r for r in response.json() if r['tag_name'] == tag), None)

release = existing() or send('', json=dict(tag_name=tag, target_commitish='master',
    name='易收宝 Windows x64 ' + tag, prerelease=False,
    body=f'Windows x64 · 支持从 Gitee 检查并下载更新。更新前请等待导出完成。\n\nSHA256: {digest}')).json()
def upload(host):
    url = updater.API.replace('https://gitee.com/', f'https://{host}/')
    url += f"/{int(release['id'])}/attach_files"
    result = subprocess.run([
        'curl', '--silent', '--show-error', '--http1.1', '--connect-timeout', '15',
        '--max-time', '270', '--speed-limit', '4096', '--speed-time', '45',
        '--header', '@-', '--form', f'file=@{exe};type=application/octet-stream',
        '--output', os.devnull, '--write-out', '%{http_code} %{size_upload} %{time_total}',
        url], input='Authorization: ' + auth['Authorization'] + '\n',
        text=True, stdout=subprocess.PIPE)
    print(host, 'curl exit', result.returncode, 'HTTP, bytes, seconds:', result.stdout)

for host in ('api.gitee.com', 'gitee.com', 'api.gitee.com', None):
    if not release or f'SHA256: {digest}' not in release['body']:
        raise SystemExit('Release missing or checksum mismatch')
    if any(a['name'] == exe.name for a in release['assets']):
        break
    if host is None:
        raise SystemExit('Gitee attachment unavailable')
    upload(host)
    for delay in (3, 10, 20):
        time.sleep(delay)
        release = existing()
        if release and any(a['name'] == exe.name for a in release['assets']):
            break

with tempfile.TemporaryDirectory() as folder:
    updater.download(dict(tag=tag, digest=digest), Path(folder))
print('Verified public download', tag, digest)
