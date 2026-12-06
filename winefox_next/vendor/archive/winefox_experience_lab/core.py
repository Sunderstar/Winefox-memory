"""Shared archive serialization, strict source parsing and endpoint validation."""
import hashlib,json,os,re
from pathlib import Path
from urllib.parse import urlsplit

def json_dump(path, obj):
    path=Path(path); path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_suffix(path.suffix+'.tmp')
    tmp.write_text(json.dumps(obj,ensure_ascii=False,indent=2),encoding='utf-8')
    os.replace(tmp,path)

def json_read(path):return json.loads(Path(path).read_text(encoding='utf-8'))

def fp(obj):return hashlib.sha256(json.dumps(obj,ensure_ascii=False,sort_keys=True).encode()).hexdigest()[:20]

def parse_json(s):
    s=s.strip(); s=re.sub(r'^```(?:json)?\s*','',s,flags=re.I);s=re.sub(r'\s*```$','',s)
    return json.loads(s)

def safe_endpoint(base):
    u=urlsplit(base)
    if not u.netloc or u.username or u.password or u.query or u.fragment:raise ValueError('BASE URL 格式无效')
    if u.scheme!='https' and not (u.scheme=='http' and u.hostname in ('localhost','127.0.0.1','::1')):
        raise ValueError('远程服务必须使用 HTTPS')
    return base.rstrip('/') if base.rstrip('/').endswith('/chat/completions') else base.rstrip('/')+'/chat/completions'
