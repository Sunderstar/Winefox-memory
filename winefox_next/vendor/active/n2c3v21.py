"""Exact JSON parsing and whole-group allocation from verified N2-C3."""
import json,re
import n2c3v2 as V
from n2c3v2 import unique_ids,delivered_text
BUDGET=V.BUDGET; MAX_SCENES=V.MAX_SCENES

def strict_json(s):
 def pairs(ps):
  d={}
  for k,v in ps:
   if k in d:raise ValueError('duplicate JSON key')
   d[k]=v
  return d
 def bad(x):raise ValueError('nonfinite JSON number')
 return json.loads(s,object_pairs_hook=pairs,parse_constant=bad)

def parse_choice(raw):
 """Only repair exactly one missing opening bracket in an orders integer array.
 Never repair inside quoted strings, incomplete responses or multiple defects."""
 try:return strict_json(raw),None
 except json.JSONDecodeError:pass
 # Tokenize quoted strings; an orders key must be a complete JSON string token.
 matches=[]
 for m in re.finditer(r'"(?:[^"\\]|\\.)*"',raw):
  if m.group()!='"orders"':continue
  tail=re.match(r'\s*:\s*(\d+(?:\s*,\s*\d+)*)\s*\]',raw[m.end():])
  if tail:matches.append(m.end()+tail.start(1))
 if len(matches)!=1:raise ValueError('JSON invalid; no unique allowed repair')
 i=matches[0];fixed=raw[:i]+'['+raw[i:]
 return strict_json(fixed),dict(kind='missing_orders_open_bracket',position=i)

def allocate(p,q,pool):
 """Validate all proposed groups before budget allocation; never use gold or truncate.
 Budget is evaluated on actual rendered complete messages, not model estimates."""
 if not isinstance(p,dict) or set(p)!={'select'}:raise ValueError('expected select object only')
 xs=p['select']
 if not isinstance(xs,list) or len(xs)>MAX_SCENES:raise ValueError('select must be list <=3')
 cs=unique_ids(q['pools'][pool],'id');seen=set();seen_o=set();groups=[]
 for x in xs:
  if not isinstance(x,dict) or set(x)!={'id','orders','reason'}:raise ValueError('invalid selection fields')
  i=x['id'];orders=x['orders'];reason=x['reason']
  if type(i)is not int or i not in cs or i in seen or not isinstance(orders,list) or not orders or not isinstance(reason,str) or not reason.strip() or len(reason)>240:raise ValueError('invalid id/orders/reason')
  by=unique_ids(cs[i]['messages'],'order')
  if any(type(o)is not int or o not in by or o in seen_o for o in orders) or len(set(orders))!=len(orders):raise ValueError('unknown/duplicate/cross-scene order')
  seen.add(i);seen_o.update(orders);orders=sorted(orders);ms=[by[o] for o in orders]
  if any(m['order']>=q['cutoff_exclusive'] for m in ms):raise ValueError('future evidence')
  groups.append((dict(id=i,orders=orders,reason=reason),ms))
 all_ms=[m for _,ms in groups for m in ms];kept=[];ms=[];dropped=[]
 for g,gm in groups:
  total=len(delivered_text(ms+gm))
  if total>BUDGET:
   dropped.append(dict(selection=g,group_chars=len(delivered_text(gm)),would_total=total,reason='whole_group_over_budget'));continue
  kept.append(g);ms.extend(gm)
 delivery=V.check_select({'select':kept},q,pool)
 return dict(proposal={'select':[g for g,_ in groups],'chars':len(delivered_text(all_ms))},delivery=delivery,dropped=dropped,empty_kind='intentional' if not groups else 'budget' if not kept else None)
