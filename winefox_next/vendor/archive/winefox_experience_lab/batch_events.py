"""Source-grounded, resumable batch Scene / Anchor comparison for the local WineFox GUI.

No code here alters original chat content. API credentials remain only inside a live
worker thread. Every result is checked against its individual immutable window.
"""
from __future__ import annotations
import csv
import hashlib
import html
import io
import json
import re
import threading
import time
import zipfile
import socket
from urllib.error import HTTPError, URLError
from pathlib import Path
from datetime import datetime, timezone
from .core import json_dump, json_read, parse_json, fp
from .event_structure import (scope_from_registry, validate_and_build, baseline,
                              build_scene_prompt, build_anchor_prompt, scene_only_structure,
                              build_two_stage, combine_usage, PROMPT_VERSION, digest)

from .prompt_experiment import configure,decode_output,overlap,VARIANTS,system_prompt,input_proxy

MAX_GROUPS=60
MAX_PAIRS=120
MAX_MANIFEST_BYTES=2*1024*1024
MAX_NETWORK_RETRIES=3


def is_transient_api_error(exc):
    """Transport/remote overload only; source validation and invalid credentials are NOT retried."""
    if isinstance(exc,HTTPError):return exc.code in (408,425,429,500,502,503,504)
    return isinstance(exc,(URLError,TimeoutError,ConnectionResetError,ConnectionAbortedError,socket.timeout,BrokenPipeError))


def call_with_retries(messages,cfg,key,stage,retry_limit=1,on_attempt=None):
    """Explicit bounded retries. A timeout can occur after remote billing: make that visible."""
    from .workbench import api_call,_scrub_error
    retry_limit=max(0,min(MAX_NETWORK_RETRIES,int(retry_limit)))
    history=[]
    for attempt in range(1,retry_limit+2):
        try:
            result=api_call(messages,cfg,key)
            outcome={'stage':stage,'attempt':attempt,'at':stamp(),'status':'ok'}
            if cfg.get('prompt_variant'):
                used=result[1].get('prompt_tokens')
                outcome.update(input_preflight_proxy=input_proxy(messages,cfg.get('strict_input_guard',False)),
                    input_preflight_mode='utf8_byte_bound' if cfg.get('strict_input_guard') else 'heuristic',
                    actual_prompt_tokens=used,input_target_exceeded=isinstance(used,(int,float)) and used>30000)
            history.append(outcome)
            if on_attempt:on_attempt(outcome)
            return result,history
        except Exception as exc:
            transient=is_transient_api_error(exc)
            outcome={'stage':stage,'attempt':attempt,'at':stamp(),'status':'failed',
                     'retryable':transient,'error':_scrub_error(exc)}
            history.append(outcome)
            if on_attempt:on_attempt(outcome)
            if not transient or attempt>retry_limit:raise
            # Bounded delay; do not block UI. Request may be billed even if timed out.
            time.sleep(min(4,0.6*2**(attempt-1)))
    raise RuntimeError('请求重试已耗尽')



def stamp():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


