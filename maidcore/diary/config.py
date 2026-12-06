"""Validated local diary configuration. No secret fields, no network access."""
from __future__ import annotations
import json
from pathlib import Path

DEFAULT = {
 'search':{'mode':'hybrid','embedding_model':'BAAI/bge-small-zh-v1.5',
  'allow_model_download':False,'chunk_target_chars':500,'chunk_max_chars':800,
  'chunk_overlap_chars':80,'candidate_pages':5,'read_max_pages':3,
  'read_budget_tokens':5000,'semantic_sync_max_pages':25,'rrf_k':60},
 'reading':{'neighbor_pages_before':1,'neighbor_pages_after':1,'neighbor_preview_chars':150,
  'auto_expand_neighbor_body':False,'max_response_tokens':6000},
 'deletion':{'preview_revision_count':3,'preview_neighbor_days':3,
  'trash_retention_days':30,'permanent_delete_enabled':False},
 'audit':{'log_search':True,'separate_search_from_open':True,'log_directory_views':True}}
RANGES = {'chunk_target_chars':(100,2000),'chunk_max_chars':(200,3000),
 'chunk_overlap_chars':(0,500),'candidate_pages':(1,30),'read_max_pages':(1,10),
 'read_budget_tokens':(500,30000),'semantic_sync_max_pages':(1,1000),'rrf_k':(1,200),
 'neighbor_pages_before':(0,4),'neighbor_pages_after':(0,4),
 'neighbor_preview_chars':(20,500),'max_response_tokens':(1000,30000),
 'preview_revision_count':(1,10),'preview_neighbor_days':(0,30),
 'trash_retention_days':(0,3650)}
class DiaryConfigError(ValueError):pass

def validate(cfg):
    if not isinstance(cfg,dict):raise DiaryConfigError('配置根对象须为 JSON object')
    out={}
    for section,defaults in DEFAULT.items():
        part=cfg.get(section,{})
        if not isinstance(part,dict) or set(part)-set(defaults):
            raise DiaryConfigError(f'{section} 含未知参数或格式错误')
        out[section]={**defaults,**part}
        for k,v in out[section].items():
            if k in RANGES:
                lo,hi=RANGES[k]
                if type(v) is not int or not lo<=v<=hi:raise DiaryConfigError(f'{k} 需为 {lo}～{hi} 之间的整数')
            elif type(defaults[k]) is bool and type(v) is not bool:
                raise DiaryConfigError(f'{k} 应为 bool')
            elif type(defaults[k]) is str and (not isinstance(v,str) or not v.strip() or len(v)>180):
                raise DiaryConfigError(f'{k} 应为非空字符串')
    if set(cfg)-set(DEFAULT):raise DiaryConfigError('含未知配置章节')
    s=out['search']
    if s['mode'] not in ('keyword','semantic','hybrid'):
        raise DiaryConfigError('search.mode 应为 keyword/semantic/hybrid')
    if s['chunk_overlap_chars']>=s['chunk_target_chars'] or s['chunk_target_chars']>s['chunk_max_chars']:
        raise DiaryConfigError('分块必须满足 overlap < target <= max')
    if out['reading']['auto_expand_neighbor_body']:
        raise DiaryConfigError('v0.2 暂不允许自动展开前后页完整正文')
    if out['deletion']['permanent_delete_enabled']:
        raise DiaryConfigError('v0.2 暂未实现安全永久清理，必须设为 false')
    return out

def load(root):
    path=Path(root)/'config'/'diary_config.json'
    if not path.is_file():return validate({})
    return validate(json.loads(path.read_text(encoding='utf-8-sig')))
