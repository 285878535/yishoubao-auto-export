"""Publish the tested executable only. Never log authenticated response bodies."""
import os
import hashlib
from pathlib import Path
import requests
import updater

exe = Path('dist/YiShouBao.exe')
digest = hashlib.sha256(exe.read_bytes()).hexdigest()
tag = f'v{updater.VERSION}.{updater.RUN_NUMBER}'
auth = {'Authorization': 'Bearer ' + os.environ['GITEE_TOKEN']}

def send(path, **kwargs):
    r = requests.post(updater.API + path, headers=auth, timeout=180,
                      allow_redirects=False, **kwargs)
    if r.status_code not in (200, 201):
        raise SystemExit(f'Gitee {path}: HTTP {r.status_code}')
    return r

release = send('', json=dict(tag_name=tag, target_commitish='master',
    name='易收宝 Windows x64 ' + tag, prerelease=False,
    body=f'Windows x64 · 支持从 Gitee 检查并下载更新。更新前请等待导出完成。\n\nSHA256: {digest}')).json()
with exe.open('rb') as f:
    send(f"/{int(release['id'])}/attach_files", files={'file': (exe.name, f, 'application/octet-stream')})
print('Published', tag, digest)
