"""Publish the tested executable only. Never log authenticated response bodies."""
import os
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
    r = requests.post(updater.API + path, headers=auth, timeout=900 if path else 30,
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
for attempt in range(3):
    if not release or f'SHA256: {digest}' not in release['body']:
        raise SystemExit('Release missing or checksum mismatch')
    if any(a['name'] == exe.name for a in release['assets']):
        break
    if attempt == 2:
        raise SystemExit('Gitee attachment unavailable')
    try:
        with exe.open('rb') as f:
            send(f"/{int(release['id'])}/attach_files", files={'file': (exe.name, f, 'application/octet-stream')})
    except requests.ConnectionError:
        print('Connection interrupted, checking attachment before retry')
    except requests.Timeout:
        print('Upload timeout, checking attachment before retry')
    time.sleep(15)
    release = existing()
print('Published', tag, digest)
