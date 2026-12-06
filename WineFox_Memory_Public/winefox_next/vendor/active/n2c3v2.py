"""Exact selection validation and delivery helpers retained from N2-C3."""
BUDGET=4500; MAX_SCENES=3

def unique_ids(xs,key):
 d={x[key]:x for x in xs}
 if len(d)!=len(xs):raise ValueError('duplicate '+key)
 return d

def render(m):return f"[{m['order']} · {m['role']}] {m['text']}"

def delivered_text(ms):return '\n\n'.join(render(m) for m in ms)

def check_select(p,q,g):
 xs=p.get('select') if isinstance(p,dict) else None
 if not isinstance(xs,list) or len(xs)>MAX_SCENES:raise ValueError('select must be list <=3')
 cs=unique_ids(q['pools'][g],'id');seen=set();seen_o=set();ms=[];out=[]
 for x in xs:
  if not isinstance(x,dict):raise ValueError('invalid selection')
  i=x.get('id');orders=x.get('orders');reason=x.get('reason')
  if type(i)is not int or i not in cs or i in seen or not isinstance(orders,list) or not orders or not isinstance(reason,str) or not reason.strip() or len(reason)>240:raise ValueError('invalid id/orders/reason')
  seen.add(i);by=unique_ids(cs[i]['messages'],'order')
  if any(type(o)is not int or o not in by or o in seen_o for o in orders) or len(set(orders))!=len(orders):raise ValueError('unknown/duplicate/cross-scene order')
  seen_o.update(orders);orders=sorted(orders);ms.extend(by[o] for o in orders);out.append(dict(id=i,orders=orders,reason=reason))
 text=delivered_text(ms)
 if len(text)>BUDGET:raise ValueError('delivery budget exceeded')
 return dict(select=out,orders=[m['order'] for m in ms],chars=len(text),delivery=text)
