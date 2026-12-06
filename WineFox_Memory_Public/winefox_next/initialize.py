"""Explicit first-run setup, no network access and no bundled user history."""
from pathlib import Path
import json
from maidcore import MaidCore
from maidcore.diary import DiaryService
from .settings import defaults,save
from winefox_experience_lab.archive import Archive

def initialize(data,archive):
    data=Path(data).resolve();archive=Path(archive).resolve()
    if archive.exists() and not (archive/'memory_archive.sqlite3').is_file() and any(archive.iterdir()):
        raise ValueError('Archive directory is not empty; refusing to create a replacement.')
    history=data/'chat_history.jsonl'
    if history.exists() and history.read_text(encoding='utf-8-sig').strip() and not (archive/'memory_archive.sqlite3').is_file():
        raise ValueError('Existing nonempty history: use a separate fresh data directory; no implicit archive replacement.')
    core=MaidCore(data)
    if core.read_persona().strip()=='# 人格设定\n\n在这里编辑角色的核心性格。':
        core.write_persona('# 基本设定\n\n我是一个友善、好奇的对话助手。角色设定可由使用者编辑。\n')
    if core.read_memory_document().strip()=='# 长期记忆\n\n在这里编辑已确认的重要经历和稳定事实。':core.write_memory_document('')
    p=data/'core_entries.json'
    if not p.exists():p.write_text(json.dumps({'version':1,'pinned':[],'ai_core':[]}),encoding='utf-8')
    if not (data/'memory_next_settings.json').exists():save(data,defaults(data))
    if not (archive/'memory_archive.sqlite3').exists():Archive(archive).raw_import(history.name,history.read_bytes())
    DiaryService(data)
    return {'data':str(data),'archive':str(archive),'remote_api_calls':0}
