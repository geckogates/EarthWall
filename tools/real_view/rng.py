import io,requests
from concurrent.futures import ThreadPoolExecutor
class Remote(io.RawIOBase):
    """Read only the needed parts of a big file over HTTP."""
    B=1<<20
    def __init__(s,url): s.u=url; s.s=requests.Session(); s.n=int(s.s.head(url,timeout=30).headers['Content-Length']); s.p=0; s.c={}; s.got=0
    def readable(s): return True
    def seekable(s): return True
    def seek(s,o,w=0): s.p=o if w==0 else s.p+o if w==1 else s.n+o; return s.p
    def tell(s): return s.p
    def _load(s,blocks):
        def one(b): r=s.s.get(s.u,headers={'Range':f'bytes={b*s.B}-{min(s.n,(b+1)*s.B)-1}'},timeout=60); r.raise_for_status(); return b,r.content
        with ThreadPoolExecutor(8) as ex:
            for b,d in ex.map(one,blocks): s.c[b]=d; s.got+=len(d)
    def readinto(s,buf):
        n=min(len(buf),s.n-s.p); 
        if n<=0: return 0
        a,z=s.p//s.B,(s.p+n-1)//s.B; miss=[b for b in range(a,z+1) if b not in s.c]
        if miss: s._load(range(miss[0],max(miss[-1]+1,min(miss[0]+8,s.n//s.B+1))))
        d=b''.join(s.c[b] for b in range(a,z+1)); o=s.p-a*s.B; buf[:n]=d[o:o+n]; s.p+=n; return n
