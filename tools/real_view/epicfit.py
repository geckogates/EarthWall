import sys,re,io,time,datetime as dt,requests
S=sys.argv[1]; sys.path[:0]=[S,__import__('os').path.abspath(__file__+'/../../..')]; sys.argv=['x',S]
import geo,rng,h5py,numpy as np
from PIL import Image,ImageFilter
from earthwall.sun import subsolar_point
sys.stdout.reconfigure(line_buffering=True)
U=dt.timezone.utc
j=requests.get('https://epic.gsfc.nasa.gov/api/natural',timeout=30).json(); print([(e['date'][11:16],round(e['centroid_coordinates']['lon'])) for e in j])
e=min(j,key=lambda e:abs(e['centroid_coordinates']['lon']+130)); when=dt.datetime.fromisoformat(e['date']).replace(tzinfo=U); clat,clon=e['centroid_coordinates']['lat'],e['centroid_coordinates']['lon']; print('EPIC',when,clat,clon)
r=requests.get(f"https://epic.gsfc.nasa.gov/archive/natural/{e['date'][:10].replace('-','/')}/png/{e['image']}.png",timeout=60); ep=Image.open(io.BytesIO(r.content)).convert('RGB').filter(ImageFilter.GaussianBlur(2)); E=np.asarray(ep).astype(np.float32)
m=E.max(2)>18; ys,xs=np.where(m); cy,cx=(np.percentile(ys,.05)+np.percentile(ys,99.95))/2,(np.percentile(xs,.05)+np.percentile(xs,99.95))/2; R=(ys.max()-ys.min()+xs.max()-xs.min())/4; print('disk',cx,cy,R)
b,sub='noaa-goes18',-137.0
k=[x for x in geo.ls(b,f'ABI-L2-MCMIPF/{when:%Y/%j/%H}/')+geo.ls(b,f'ABI-L2-MCMIPF/{when-dt.timedelta(hours=1):%Y/%j/%H}/')]
key=min(k,key=lambda x:abs((dt.datetime.strptime(re.search(r'_s(\d{11})',x).group(1),'%Y%j%H%M').replace(tzinfo=U)+dt.timedelta(minutes=5)-when).total_seconds())); print(key[-70:])
t=time.time(); rf=rng.Remote(f'https://{b}.s3.amazonaws.com/{key}'); f=h5py.File(io.BufferedReader(rf,1<<20)); 
bands=[f['CMI_C0%d'%i][:].astype(np.float32)*f['CMI_C0%d'%i].attrs['scale_factor'][0]+f['CMI_C0%d'%i].attrs['add_offset'][0] for i in(1,2,3)]; print('3 bands',bands[0].shape,round(rf.got/1e6),'of',round(rf.n/1e6),'MB',round(time.time()-t,1),'s')
x0,dx,y0,dy=[float(f[v].attrs[a][0]) for v in'xy' for a in('add_offset','scale_factor')]
# common grid 0.25 deg
la,lo=np.meshgrid(np.arange(65,-65.1,-.25),np.arange(-195,-79,.25),indexing='ij'); rl,ro=np.radians(la),np.radians(lo)
gc=np.arctan(.993305616*np.tan(rl)); rr=6356.7523/np.sqrt(1-.00669438*np.cos(gc)**2); d=np.radians(lo-sub); sx=42164.16-rr*np.cos(gc)*np.cos(d); sy=rr*np.cos(gc)*np.sin(d); sz=rr*np.sin(gc)
ri=(np.arctan2(sz,sx)-y0)/dy; ci=(np.arcsin(sy/np.sqrt(sx**2+sy**2+sz**2))-x0)/dx
def samp(a): a=np.asarray(Image.fromarray(a,'F').filter(ImageFilter.BoxBlur(5))) if False else a; return a[ri.round().astype(int).clip(0,5423),ci.round().astype(int).clip(0,5423)]
def box(a,n=5): c=np.cumsum(np.cumsum(np.pad(a,((n+1,n),(n+1,n)),'edge'),0,dtype=np.float64),1); w=2*n+1; return ((c[w:,w:]-c[:-w,w:]-c[w:,:-w]+c[:-w,:-w])/w**2).astype(np.float32)
B=[samp(box(a)) for a in bands]
slat,slon=[np.radians(v) for v in subsolar_point(when)[:2]]; mu=np.sin(rl)*np.sin(slat)+np.cos(rl)*np.cos(slat)*np.cos(ro-slon)
ca=np.cos(rl)*np.cos(d); muv=np.cos(np.arctan2(np.sqrt(1-ca**2),ca-.1513))
L0,l0=np.radians(clat),np.radians(clon); X=np.cos(rl)*np.sin(ro-l0); Y=np.cos(L0)*np.sin(rl)-np.sin(L0)*np.cos(rl)*np.cos(ro-l0); Z=np.sin(L0)*np.sin(rl)+np.cos(L0)*np.cos(rl)*np.cos(ro-l0)
best=None
def ecs(ox,oy,s): return E[(cy+oy-Y*R*s).round().astype(int).clip(0,2047),(cx+ox+X*R*s).round().astype(int).clip(0,2047)]
ok=(Z>.55)&(mu>.35)&(muv>.55)
for s in(.985,.99,.995,1,1.005):
    for ox in range(-12,13,4):
        for oy in range(-12,13,4):
            c=np.corrcoef(ecs(ox,oy,s)[ok][:,0],B[1][ok])[0,1]
            if best is None or c>best[0]: best=(c,ox,oy,s)
print('alignment corr/dx/dy/scale',best); P=ecs(*best[1:])
np.savez(S+'/epicfit.npz',P=P,B=np.stack(B),mu=mu,muv=muv,Z=Z,ok=ok,la=la,lo=lo,slat=slat,slon=slon)
for g in(1,1.4,1.8,2.2):
    y=(P[ok]/255)**g; A=np.stack([B[i][ok]*mu[ok] for i in range(3)]+[np.ones(ok.sum())],1)
    co,_,_,_=np.linalg.lstsq(A,y,rcond=None); pr=np.clip(A@co,0,None)**(1/g)*255; print('gamma',g,'rms error of 255:',np.sqrt(((pr-P[ok])**2).mean(0)).round(1),'coef R,G,B from (blue,red,nir,const)',co.T.round(3).tolist())
o=np.zeros(la.shape+(3,)); g=2.2 ; Image.fromarray(np.vstack([P*(Z>.2)[...,None],np.clip(np.stack([B[1],(B[0]+B[1])/2,B[0]],2)*mu.clip(0)[...,None],0,1)**(1/2.2)*255]).astype(np.uint8)).save(S+'/epicfit.png')
