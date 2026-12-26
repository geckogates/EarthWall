import sys,io,re,bz2,time,struct,math,requests,datetime as dt
from concurrent.futures import ThreadPoolExecutor
import numpy as np,h5py
from PIL import Image
S=sys.argv[1]; U=dt.timezone.utc; W,H=8192,4096
class T:
    def __init__(s,n): s.n=n
    def __enter__(s): s.w,s.c=time.time(),time.process_time()
    def __exit__(s,*a): print(f'    {s.n:26} {time.time()-s.w:5.1f}s wall {time.process_time()-s.c:5.1f}s cpu',flush=True)
def ls(b,p): 
    r=requests.get(f'https://{b}.s3.amazonaws.com/',params={'list-type':2,'prefix':p},timeout=30).text
    return re.findall(r'<Key>([^<]+)</Key>',r)
def get(b,k): r=requests.get(f'https://{b}.s3.amazonaws.com/{k}',timeout=60); r.raise_for_status(); return r.content
def cols(w0,w1):
    x=np.arange(int((w0+180)/360*W),int((w1+180)/360*W)); return x,-180+(x+.5)*360/W
latg=90-(np.arange(H)+.5)*180/H; rows=np.where(np.abs(latg)<=72)[0]
def vec(sub,w0,w1):
    x,lon=cols(w0,w1); la=np.radians(latg[rows]); clat=np.arctan(0.993305616*np.tan(la)); rc=6356.7523/np.sqrt(1-0.00669438*np.cos(clat)**2)
    d=np.radians(lon-sub)[None]; cc=(rc*np.cos(clat))[:,None]
    sx=42164.16-cc*np.cos(d); sy=cc*np.sin(d); sz=np.broadcast_to((rc*np.sin(clat))[:,None],sx.shape)
    ca=np.cos(la)[:,None]*np.cos(d); zen=np.degrees(np.arctan2(np.sqrt(1-ca**2),ca-0.1513))
    return sx,sy,sz,zen
def goes(b,sub,w0,w1):
    now=dt.datetime.now(U); k=[]
    for h in(1,0): t=now-dt.timedelta(hours=h); k+=[x for x in ls(b,f'ABI-L2-CMIPF/{t:%Y/%j/%H}/OR_ABI-L2-CMIPF-M6C13_')]
    key=k[-1]; st=re.search(r'_s(\d{11})',key).group(1); p=[x for h in(1,0) for x in ls(b,f'ABI-L2-ACTPF/{now-dt.timedelta(hours=h):%Y/%j/%H}/') if '_s'+st in x]
    print(b,key.split('/')[-1],'phase',bool(p))
    with T('download IR'): raw=get(b,key)
    with T('unpack IR'):
        f=h5py.File(io.BytesIO(raw)); d=f['CMI']; c=d[:]; fill=d.attrs['_FillValue'][0]; sc,of=d.attrs['scale_factor'][0],d.attrs['add_offset'][0]; X,Y=f['x'],f['y']
        xs,xo,ys,yo=[float(v[0]) for v in(X.attrs['scale_factor'],X.attrs['add_offset'],Y.attrs['scale_factor'],Y.attrs['add_offset'])]
    with T('place on map'):
        sx,sy,sz,zen=vec(sub,w0,w1); yy=np.arctan2(sz,sx); xx=np.arcsin(sy/np.sqrt(sx**2+sy**2+sz**2))
        ci=((xx-xo)/xs).round().astype(np.int32).clip(0,c.shape[1]-1); ri=((yy-yo)/ys).round().astype(np.int32).clip(0,c.shape[0]-1)
        v=c[ri,ci]; tb=v.astype(np.float32)*sc+of; tb[(v==fill)|(zen>82)]=np.nan
    ph=None
    if p:
        raw=get(b,p[-1]); f=h5py.File(io.BytesIO(raw)); a=f['Phase'][:]; print('    phase',a.shape,a.dtype,np.unique(a[::9,::9],return_counts=True)); ph=a[ri,ci] if a.shape==c.shape else None
    return tb,ph
def ahi(w0,w1):
    now=dt.datetime.now(U)
    for m in range(10,60,10):
        t=now-dt.timedelta(minutes=m); t=t.replace(minute=t.minute//10*10); k=[x for x in ls('noaa-himawari9',f'AHI-L1b-FLDK/{t:%Y/%m/%d/%H%M}/') if '_B13_' in x]
        if len(k)==10: break
    print('himawari',f'{t:%H:%M}')
    with T('download IR'):
        with ThreadPoolExecutor(5) as ex: raw=list(ex.map(lambda x:get('noaa-himawari9',x),k))
    with T('unpack IR'):
        with ThreadPoolExecutor(5) as ex: raw=list(ex.map(bz2.decompress,raw))
        full=np.full((5500,5500),65535,np.uint16)
        for r in raw:
            off=0;bl={}
            for _ in range(11): n,l=struct.unpack_from('<BH',r,off); bl[n]=off; off+=l
            nc,nl=struct.unpack_from('<HH',r,bl[2]+5); subl,cf,lf,co,lo=struct.unpack_from('<dIIff',r,bl[3]+3)
            band,wl,vb,ce,cout,g,cst,c0,c1,c2=struct.unpack_from('<HdHHHddddd',r,bl[5]+3); first=struct.unpack_from('<H',r,bl[7]+5)[0]
            full[first-1:first-1+nl]=np.frombuffer(r,'<u2',nc*nl,struct.unpack_from('<I',r,70)[0]).reshape(nl,nc)
        print('    ',subl,cf,co,band,wl,g,cst,c0,c1,c2,'hdr',off)
    with T('place on map'):
        sx,sy,sz,zen=vec(subl,w0,w1); xx=np.degrees(np.arctan2(sy,sx)); yy=np.degrees(np.arcsin(-sz/np.sqrt(sx**2+sy**2+sz**2)))
        ci=(co+xx*cf/65536).round().astype(np.int32).clip(1,5500)-1; ri=(lo+yy*lf/65536).round().astype(np.int32).clip(1,5500)-1
        v=full[ri,ci]; I=(v*g+cst)*1e6; l=wl*1e-6; h,cc,kb=6.62607e-34,2.99792458e8,1.380649e-23
        lut=np.arange(65536)*g+cst; lut=np.where(lut>0,lut,np.nan)*1e6; te=h*cc/(kb*l*np.log(2*h*cc*cc/(l**5*lut)+1)); lut=(c0+c1*te+c2*te*te).astype(np.float32); lut[[ce,cout]]=np.nan
        tb=lut[v]; tb[zen>82]=np.nan
    return tb
if __name__=='__main__':
    g19,p19=goes('noaa-goes19',-75.2,-112,-32); g18,p18=goes('noaa-goes18',-137.0,-180,-100); h9=ahi(87,180)
    for n,a in(('g19',g19),('g18',g18),('h9',h9)):
        print(n,a.shape,np.nanpercentile(a,[1,25,50,75,99]).round(1)); Image.fromarray((np.nan_to_num((300-a)/100,nan=0).clip(0,1)*255).astype(np.uint8)).save(f'{S}/p_{n}.png')
    np.savez(S+'/sats.npz',g19=g19,g18=g18,h9=h9,p19=p19,p18=p18)
    m=[Image.open(f'{S}/p_{n}.png').resize((520,820)) for n in('g18','g19','h9')]; o=Image.new('L',(1580,820)); [o.paste(i,(530*j,0)) for j,i in enumerate(m)]; o.save(S+'/sats.png')
