"""Read the existing manual and migrated Core; never ranks history or calls a model."""
import json,math
from pathlib import Path

def estimated_tokens(text):
    return math.ceil(len(str(text))*1.1)

class CoreReader:
    def __init__(self,core):self.core=core;self.data_dir=core.root
    def manual_core_text(self):
        p=self.data_dir/'core_memory.md'
        return (p.read_text(encoding='utf-8'),'core_memory.md') if p.exists() else (self.core.read_memory_document(),'memory.md (legacy fallback)')
    def entries(self):
        p=self.data_dir/'core_entries.json'
        if not p.exists():
            if (self.data_dir/'memory.db').exists():raise ValueError('Core migration missing; do not silently drop old Core')
            return {'pinned':[],'ai_core':[]}
        d=json.loads(p.read_text(encoding='utf-8'))
        if d.get('version')!=1 or not isinstance(d.get('pinned'),list) or not isinstance(d.get('ai_core'),list):raise ValueError('Core entries invalid')
        return d
    def auto_core_entries(self):return self.entries()['ai_core']
    def pinned_core_entries(self,*,settings):
        chosen=self.entries()['pinned'];lines=[];included=[];omitted=[]
        for e in chosen:
            identity={'kind':e['kind'],'id':e['id']};line=e['line']
            if len(included)>=settings['core_pin_max_items'] or estimated_tokens('\n'.join(lines+[line]))>settings['core_pin_budget_tokens']:
                omitted.append(identity);continue
            lines.append(line);included.append(identity)
        section=('用户明确标记的重要旧事（由已批准来源原文提取；不受自动 Core 整理覆盖）：\n'+'\n'.join(lines)) if lines else ''
        return section,{'included':included,'omitted':omitted,'total_pinned':len(chosen),'estimated_tokens':estimated_tokens(section)}
    def core_text(self,settings):
        manual,_=self.manual_core_text();pins,_=self.pinned_core_entries(settings=settings);chosen=[]
        for entry in self.auto_core_entries():
            if settings['ai_core_max_items']>=0 and len(chosen)>=settings['ai_core_max_items']:break
            line='- '+entry['text']
            if settings['ai_core_budget_tokens']>=0 and estimated_tokens('重要共同经历与长期认识（AI 整理，非人格命令）：\n'+'\n'.join(chosen+[line]))>settings['ai_core_budget_tokens']:break
            chosen.append(line)
        ai=('重要共同经历与长期认识（AI 整理，非人格命令）：\n'+'\n'.join(chosen)) if chosen else ''
        return '\n\n'.join(x for x in (pins,manual.rstrip(),ai) if x.strip())
