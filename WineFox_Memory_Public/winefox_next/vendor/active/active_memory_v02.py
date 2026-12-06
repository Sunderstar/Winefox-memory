"""Compatibility argument validator used by ActiveMemory v0.5."""
from active_memory_v01 import ToolError

def validate_args(name,args):
    if name=='keep_search_results':
        if type(args)!=dict or set(args)!= {'scene_ids'}:raise ToolError('invalid_arguments')
        ids=args['scene_ids']
        if type(ids)!=list or len(ids)>60 or any(type(s)!=str or not s or len(s)>500 for s in ids) or len(ids)!=len(set(ids)):raise ToolError('invalid_scene_ids')
        return args
    if name=='search_memory':
        if type(args)!=dict:raise ToolError('invalid_arguments')
        a=dict(args);restore=a.pop('include_pruned',False)
        if type(restore)!=bool:raise ToolError('invalid_boolean:include_pruned')
        a.setdefault('limit',10)
        from active_memory_v01 import validate_args as old_validate
        return {**old_validate(name,a),'include_pruned':restore}
    from active_memory_v01 import validate_args as old_validate
    return old_validate(name,args)
