"""Independent local-next runtime settings; legacy platforms remain untouched."""
from pathlib import Path
import json, os, tempfile

FIELDS={
 'auto_archive':('自动归档',True,None,None),
 'archive_threshold':('待整理有效消息触发数',30,1,10000),
 'retain_recent':('暂不归档的最新消息数',20,0,200),
 'max_jobs':('单次归档最多任务',100,1,500),
 'max_api_requests':('单次归档最多 API 请求次数（含重试）',120,1,1000),
 'recent_chat_messages':('近期对话最大消息数',30,0,5000),
 'recent_chat_budget_tokens':('近期对话估算 token 上限',8000,0,200000),
 'max_input_tokens':('首轮组装估算 token 预算',50000,1000,1000000),
 'core_pin_max_items':('固定 Core 目录最多条目',24,0,200),
 'core_pin_budget_tokens':('固定 Core 目录估算 token 上限',3000,0,12000),
 'ai_core_max_items':('AI Core 目录最大条目（-1=全部）',-1,-1,10000),
 'auto_diary':('自动展示可能相关的日记页',True,None,None),
 'ai_core_budget_tokens':('AI Core 目录估算 token 上限（-1=不限）',-1,-1,200000),
}

def defaults(data):
    return validate(json.loads((Path(__file__).resolve().parents[1]/"config"/"memory_defaults.json").read_text(encoding="utf-8")))

def validate(v):
    if isinstance(v,dict) and set(v)==set(FIELDS)-{'auto_diary'}:v={**v,'auto_diary':True}
    if not isinstance(v,dict) or set(v)!=set(FIELDS):raise ValueError('新版配置字段不完整或存在未知字段')
    for k,(_,d,lo,hi) in FIELDS.items():
        if type(v[k]) is not type(d) or (lo is not None and not lo<=v[k]<=hi):raise ValueError(f'{k} 无效；范围 {lo}～{hi}')
    return dict(v)

def load(data):
    p=Path(data)/'memory_next_settings.json'
    return validate(json.loads(p.read_text(encoding='utf-8'))) if p.exists() else defaults(data)

def save(data,v):
    v=validate(v);p=Path(data)/'memory_next_settings.json'
    fd,name=tempfile.mkstemp(dir=p.parent,prefix='.next-settings-');tmp=Path(name)
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as f:json.dump(v,f,ensure_ascii=False,indent=2);f.flush();os.fsync(f.fileno())
        os.replace(tmp,p)
    finally:tmp.unlink(missing_ok=True)
    return v
