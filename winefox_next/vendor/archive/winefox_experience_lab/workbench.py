"""Shared archive API transport and validated model configuration, extracted unchanged from archive v0.3 workbench."""
import json,re,time,zipfile
from urllib.request import Request,urlopen
from urllib.error import HTTPError,URLError
from .core import safe_endpoint
MAX_TIMEOUT=300

def _scrub_error(exc):
    # Never output raw HTTP server error bodies, URLs with secrets, or API keys.
    if isinstance(exc, HTTPError):
        return '远程 API 拒绝请求（HTTP %d）。请检查模型名、额度和参数；不会显示服务商返回的原文。' % exc.code
    if isinstance(exc, (TimeoutError, URLError)):
        return 'API 网络连接失败或超时（请检查网络、地址和服务商状态）。'
    if isinstance(exc, UnicodeError):
        return '聊天记录不是有效的 UTF-8 文本，请导入原始 chat_history.jsonl（UTF-8 编码）。'
    if isinstance(exc, zipfile.BadZipFile):
        return 'ZIP 不是有效的压缩包，或文件已损坏。请重新打包后再试。'
    if isinstance(exc, PermissionError):
        return str(exc)[:200]
    if isinstance(exc, OSError):
        return '本地文件读取或保存失败，请检查磁盘空间与文件夹写入权限（%s）。' % type(exc).__name__
    s = str(exc)
    return s[:280] if isinstance(exc, (ValueError, KeyError, json.JSONDecodeError)) else type(exc).__name__ + '：请求或响应处理失败'

def api_call(prompt_messages, cfg, key):
    if not key: raise ValueError('缺少 API Key')
    endpoint=safe_endpoint(str(cfg['base_url']))
    body={'model':str(cfg['model']), 'messages':prompt_messages,
          'max_tokens':int(cfg['max_tokens']), 'temperature':float(cfg['temperature'])}
    effort=cfg.get('reasoning_effort')
    if effort in ('low','medium','high','xhigh'):
        body['reasoning_effort']=effort
    if cfg.get('json_mode'):
        body['response_format']={'type':'json_object'}
    req=Request(endpoint,method='POST',data=json.dumps(body,ensure_ascii=False).encode('utf-8'),
                headers={'Authorization':'Bearer '+key, 'Content-Type':'application/json'})
    start=time.perf_counter()
    with urlopen(req, timeout=int(cfg['timeout'])) as resp:
        raw=resp.read(8*1024*1024+1)
    if len(raw)>8*1024*1024: raise ValueError('API 响应超过限制')
    result=json.loads(raw)
    choice=result['choices'][0]
    if choice.get('finish_reason') not in ('stop', None):
        exc=ValueError('模型返回内容不完整（finish_reason 非 stop）')
        exc.archive_diagnostic={'finish_reason':choice.get('finish_reason'),'usage':result.get('usage',{}),'partial_content':str(choice.get('message',{}).get('content') or '')[:24000]}
        raise exc
    txt=choice['message'].get('content')
    if not isinstance(txt,str) or not txt.strip(): raise ValueError('模型返回空内容')
    return txt, result.get('usage',{}), round((time.perf_counter()-start)*1000)

def _models(p):
    configs={}
    for entry in p.get('models',[]):
        if not isinstance(entry,dict): raise ValueError('模型配置无效')
        alias=str(entry.get('alias',''))
        if not re.fullmatch('[a-zA-Z0-9_-]{1,32}',alias) or alias in configs:raise ValueError('模型标识重复或格式错误')
        mid=str(entry.get('model','')).strip()
        if not mid or len(mid)>128:raise ValueError('请输入合法模型名')
        configs[alias]={'model':mid,'base_url':str(p.get('base_url','https://api.deepseek.com')).strip(),
                        'reasoning_effort':entry.get('reasoning_effort','high'),
                        'max_tokens':int(p.get('max_tokens',8192)),
                        'temperature':float(p.get('temperature',0.2)),
                        'timeout':int(p.get('timeout',240)),
                        'json_mode':bool(p.get('json_mode',False))}
    if not configs or len(configs)>3:raise ValueError('请选择 1～3 个模型')
    for c in configs.values():
        safe_endpoint(c['base_url'])
        if c['reasoning_effort'] not in ('none','low','medium','high','xhigh'):raise ValueError('推理强度选项无效')
        if not 128<=c['max_tokens']<=32768:raise ValueError('输出 Token 上限超出范围')
        if not 0<=c['temperature']<=2:raise ValueError('温度超出范围')
        if not 10<=c['timeout']<=MAX_TIMEOUT:raise ValueError('超时必须为 10～300 秒')
    return configs
