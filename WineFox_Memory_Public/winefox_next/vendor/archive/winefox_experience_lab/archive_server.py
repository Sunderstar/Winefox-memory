"""Cross-platform archive writer lock (original v0.3 implementation)."""
import os

def acquire_lock(root):
    root.mkdir(parents=True,exist_ok=True);f=open(root/'archive.lock','a+b');f.seek(0,2)
    if not f.tell():f.write(b'0');f.flush()
    f.seek(0)
    try:
        if os.name=='nt':
            import msvcrt;msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
        else:
            import fcntl;fcntl.flock(f.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
    except OSError:f.close();raise RuntimeError('此记忆目录正在被另一个工作台使用，请先关闭旧窗口。')
    return f

