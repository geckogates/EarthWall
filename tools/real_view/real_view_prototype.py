import sys,re,io,time,bz2,struct,datetime as dt,requests
S=sys.argv[1]; sys.path[:0]=[S,__import__('os').path.abspath(__file__+'/../../..')]; sys.stdout.reconfigure(line_buffering=True)
import rng,h5py,numpy as np
from concurrent.futures import ThreadPoolExecutor
from PIL import Image,ImageFilter; Image.MAX_IMAGE_PIXELS=None
import cloudgen_live as L
from earthwall.sun import subsolar_point
U=dt.timezone.utc; NOW=dt.datetime.now(U); W,H=L.OUT_W,L.OUT_H; T0=time.time(); C0=time.process_time()
say=lambda *a: print(f'{time.time()-T0:6.1f}s cpu {time.process_time()-C0:5.1f}',*a)
TAU=np.array([.053,.105,.195],np.float32) # red .64, green .53, blue .47
def ray(mu,muv,cosT): 
    P=.75*(1+cosT**2)[...,None]; m,v=mu[...,None],muv[...,None]
    return 1.15*P/(4*(m+v))*(1-np.exp(-TAU*(1/m+1/v)))
def sun(when,lat,lon):
    a,b=[np.radians(x) for x in subsolar_point(when)[:2]]; return (np.sin(lat)[:,None]*np.sin(a)+np.cos(lat)[:,None]*np.cos(a)*np.cos(lon-b)[None]).astype(np.float32),a,b
def angles(s,when):
    lat,lon=np.radians(L._LAT[L._ROWS]),np.radians(s.lon); mu,a,b=sun(when,lat,lon); muv=np.cos(np.radians(s.zenith)).astype(np.float32)
    n=[np.cos(lat)[:,None]*np.cos(lon)[None],np.cos(lat)[:,None]*np.sin(lon)[None],np.broadcast_to(np.sin(lat)[:,None],s.shape)]; sv=[np.cos(a)*np.cos(b),np.cos(a)*np.sin(b),np.sin(a)]; sl=np.radians(s.sub_lon); v=[6.611*np.cos(sl)-n[0],6.611*np.sin(sl)-n[1],-n[2]]; l=np.sqrt(sum(x*x for x in v))
    return mu,muv,(-sum(p*q for p,q in zip(sv,v))/l).astype(np.float32)
def straight_down(refl,s,when):
    """what a camera right above each place would have measured"""
    mu,muv,ct=angles(s,when)
    # the satellites' numbers already contain the sun's height (albedo x cos): take it out here, the end puts it back
    r=refl/np.maximum(mu,.015)[...,None]; m=np.maximum(mu,.08); down=ray(m,np.ones_like(m),-m); slant=ray(m,np.maximum(muv,.12),ct)
    return np.maximum(r-(slant-down)*L._ramp(mu,.06,.30)[...,None],.35*down), mu
acc=np.zeros((H,W,3),np.float32); wt=np.zeros((H,W),np.float32)
def put(name,s,refl,when):
    r,mu=straight_down(refl,s,when); good=np.isfinite(refl).all(2); w=np.where(good,s.weight,0)*L._ramp(mu,.0,.03); ix=np.ix_(L._ROWS,s.cols); acc[ix]+=np.nan_to_num(r)*w[...,None]; wt[ix]+=w; say(name,f'{when:%H:%M}Z placed')
# borders for the colour satellites only: no Meteosat 45E
B={'GOES-18':(-137.0,-178.2,-106.1),'GOES-19':(-75.2,-106.1,-37.6),'MTG':(0.0,-37.6,66),'Himawari':(140.7,66,181.8)}
def himawari():
    s=L._Sector(*B['Himawari']); t=NOW-dt.timedelta(minutes=20); t=t.replace(minute=t.minute//10*10,second=0,microsecond=0)
    keys=L._list('noaa-himawari9',f'AHI-L1b-FLDK/{t:%Y/%m/%d/%H%M}/')
    def band(b,f):
        full=np.zeros((5500,5500),np.float32)
        def seg(k):
            p=bz2.decompress(L._get('noaa-himawari9',k)); at,bl=0,{}
            for _ in range(struct.unpack_from('<H',p,3)[0]): n,l=struct.unpack_from('<BH',p,at); bl[n]=at; at+=l
            nc,nl=struct.unpack_from('<HH',p,bl[2]+5); fl=struct.unpack_from('<H',p,bl[7]+5)[0]; g,c,c0=struct.unpack_from('<ddd',p,bl[5]+19); bad=struct.unpack_from('<HH',p,bl[5]+15)
            a=np.frombuffer(p,'<u2',nc*nl,struct.unpack_from('<I',p,70)[0]).reshape(nl,nc); x=a.astype(np.float32); x[(a==bad[0])|(a==bad[1])]=np.nan; x=(x*np.float32(g)+np.float32(c))*np.float32(c0)
            full[(fl-1)//f:(fl-1+nl)//f]=x.reshape(nl//f,f,nc//f,f).mean((1,3)); return struct.unpack_from('<dIIff',p,bl[3]+3)
        with ThreadPoolExecutor(3) as ex: i=list(ex.map(seg,[k for k in keys if f'_{b}_' in k]))[0]
        x=np.degrees(np.arctan2(s.sy,s.sx)); y=np.degrees(np.arcsin(-s.sz/np.sqrt(s.sx**2+s.sy**2+s.sz**2)))
        return L._sample(full,(i[4]+y*i[2]/65536-.5)/f-.5,(i[3]+x*i[1]/65536-.5)/f-.5)
    b,g,r=band('B01',2),band('B02',2),band('B03',4); n=band('B04',2); say('Himawari bands read'); return s,np.stack([r,.93*g+.07*n,b],2),t
def goes(b,name):
    s=L._Sector(*B[name]); k=[]
    for h in(1,0): t=NOW-dt.timedelta(hours=h); k+=L._list(b,f'ABI-L2-MCMIPF/{t:%Y/%j/%H}/')
    rf=rng.Remote(f'https://{b}.s3.amazonaws.com/{k[-1]}'); f=h5py.File(io.BufferedReader(rf,1<<20)); x0,dx,y0,dy=[float(f[v].attrs[a][0]) for v in'xy' for a in('add_offset','scale_factor')]
    c=(np.arcsin(s.sy/np.sqrt(s.sx**2+s.sy**2+s.sz**2))-x0)/dx; r=(np.arctan2(np.broadcast_to(s.sz,s.sx.shape),s.sx)-y0)/dy
    def band(i): d=f[f'CMI_C0{i}']; v=L._sample(d[:],r,c); o=v*np.float32(d.attrs['scale_factor'][0])+np.float32(d.attrs['add_offset'][0]); o[v==d.attrs['_FillValue'][0]]=np.nan; return o
    b1,r1,n1=band(1),band(2),band(3); say(name,round(rf.got/1e6),'MB'); return s,np.stack([r1,.45*r1+.45*b1+.10*n1,b1],2),dt.datetime.strptime(re.search(r'_s(\d{11})',k[-1]).group(1),'%Y%j%H%M').replace(tzinfo=U)
def wms(layer,s,when):
    p=W/360; h,w=s.shape; ys=np.linspace(0,h,5).astype(int); xs=np.linspace(0,w,4).astype(int); out=np.zeros((h,w,3),np.uint8); say('asking EUMETSAT',layer,f'{when:%m-%d %H:%M}')
    def tile(a):
        y0,y1,x0,x1=a
        for n in range(4):
            try:
                r=requests.get(L._EUMETSAT_WMS,timeout=120,params=dict(service='WMS',request='GetMap',version='1.3.0',layers=layer,styles='',format='image/png',crs='EPSG:4326',bbox=f'{90-(L._ROWS[0]+y1)/p},{-180+(s.x[0]+x0)/p},{90-(L._ROWS[0]+y0)/p},{-180+(s.x[0]+x1)/p}',width=(x1-x0)//2,height=(y1-y0)//2,time=f'{when:%Y-%m-%dT%H:%M:00Z}'))
                out[y0:y1,x0:x1]=np.asarray(Image.open(io.BytesIO(r.content)).convert('RGB').resize((x1-x0,y1-y0),Image.BILINEAR)); return
            except Exception as e: err=e; time.sleep(3)
        say('tile failed',repr(err)[:120])
    with ThreadPoolExecutor(4) as ex: list(ex.map(tile,[(a,b,c,d) for a,b in zip(ys,ys[1:]) for c,d in zip(xs,xs[1:])]))
    say('got',layer,f'{when:%m-%d %H:%M}'); return out
def epic(lon):
    j=requests.get('https://epic.gsfc.nasa.gov/api/natural',timeout=30).json(); e=min(j,key=lambda e:abs(e['centroid_coordinates']['lon']-lon)); w=dt.datetime.fromisoformat(e['date']).replace(tzinfo=U)
    r=requests.get(f"https://epic.gsfc.nasa.gov/archive/natural/{e['date'][:10].replace('-','/')}/png/{e['image']}.png",timeout=60); im=np.asarray(Image.open(io.BytesIO(r.content)).convert('RGB').filter(ImageFilter.GaussianBlur(2))).astype(np.float32); return w,e['centroid_coordinates']['lat'],e['centroid_coordinates']['lon'],im
def mtg():
    s=L._Sector(*B['MTG']); w,cla,clo,E=epic(10); tw=w.replace(minute=w.minute//10*10,second=0)
    with ThreadPoolExecutor(3) as ex:
        t=(NOW-dt.timedelta(minutes=25)); t=t.replace(minute=t.minute//10*10,second=0,microsecond=0); fa=ex.submit(wms,'mtg_fd:rgb_truecolour',s,tw); fb=ex.submit(wms,'mtg_fd:rgb_truecolour',s,t); old,new=fa.result(),fb.result()
    say('MTG pictures in'); m=E.max(2)>18; ys,xs=np.where(m); cy,cx=(np.percentile(ys,.05)+np.percentile(ys,99.95))/2,(np.percentile(xs,.05)+np.percentile(xs,99.95))/2; R=(ys.max()-ys.min()+xs.max()-xs.min())/4
    la,lo=np.radians(L._LAT[L._ROWS])[::8,None],np.radians(s.lon)[None,::8]; a,b=np.radians(cla),np.radians(clo); X=np.cos(la)*np.sin(lo-b); Y=np.cos(a)*np.sin(la)-np.sin(a)*np.cos(la)*np.cos(lo-b); Z=np.sin(a)*np.sin(la)+np.cos(a)*np.cos(la)*np.cos(lo-b)
    P=(E[(cy-Y*R).round().astype(int).clip(0,2047),(cx+X*R).round().astype(int).clip(0,2047)]/255)**2.2/np.array([0.816,0.79,0.77]); mu,_,_=angles(s,w); mu=mu[::8,::8]
    q=np.asarray(Image.fromarray(old).filter(ImageFilter.BoxBlur(4)))[::8,::8].astype(int); ok=(Z>.6)&(mu>.4); out=np.zeros(new.shape,np.float32); tab=[]
    for c in range(3):
        y=(P[...,c]/mu)[ok]; x=q[...,c][ok]; ks=np.arange(8,256,16); md=[np.median(y[(x>=k-8)&(x<k+8)]) if ((x>=k-8)&(x<k+8)).sum()>40 else np.nan for k in ks]; g=np.isfinite(md); lut=np.interp(np.arange(256),ks[g],np.maximum.accumulate(np.array(md)[g])); hi=ks[g][-1]; lut=np.where(np.arange(256)>hi,lut[hi]*((np.arange(256)+1)/(hi+1))**2.2,lut); tab.append(lut); out[...,c]=lut.astype(np.float32)[new[...,c]]
    print('   MTG colour table (EPIC',w.strftime('%m-%d %H:%M'),') r,g,b at 32/64/128/192/255:',[[round(float(l[k]),3) for k in(32,64,128,192,255)] for l in tab]); out[(new.min(2)>250)|(new.max(2)<4)]=np.nan
    # table came from a hazy photo seen from elsewhere: treat as straight-down already
    return s,out,t
with ThreadPoolExecutor(1) as ex:
    fm=ex.submit(mtg)
    put('Himawari',*himawari()); 
    try: put('GOES-19',*goes('noaa-goes19','GOES-19'))
    except Exception as e: print('GOES-19',repr(e))
    s,refl,t=fm.result(); mu=angles(s,t)[0]; w=np.where(np.isfinite(refl).all(2),s.weight,0)*L._ramp(mu,.0,.03); ix=np.ix_(L._ROWS,s.cols); acc[ix]+=np.nan_to_num(refl)*w[...,None]; wt[ix]+=w; say('MTG placed')
G='https://gibs.earthdata.nasa.gov/wms/epsg4326/best/wms.cgi'
def gibs(l,d=None):
    q=dict(SERVICE='WMS',REQUEST='GetMap',VERSION='1.3.0',LAYERS=l,STYLES='',FORMAT='image/png',CRS='EPSG:4326',BBOX='-90,-180,90,180',WIDTH=W//2,HEIGHT=H//2)
    if d is not None:q['TIME']=f'{NOW-dt.timedelta(days=d):%Y-%m-%d}'
    r=requests.get(G,params=q,timeout=200); return Image.open(io.BytesIO(r.content)).convert('RGB')
v0=np.asarray(gibs('VIIRS_NOAA21_CorrectedReflectance_TrueColor',0).resize((W,H),Image.BILINEAR)); v1=np.asarray(gibs('VIIRS_NOAA20_CorrectedReflectance_TrueColor',1).resize((W,H),Image.BILINEAR)); say('VIIRS in')
v=np.where((v0.max(2)<3)[...,None],v1,v0); lut=np.interp(np.arange(256),[0,110,160,210,240,255],np.array([0,30,60,120,190,255])/255*1.1).astype(np.float32)
lat,lon=np.radians(L._LAT),np.radians(-180+(np.arange(W)+.5)*360/W); mu,_,_=sun(NOW,lat,lon); m=np.maximum(mu,.06); fill=lut[v]+ray(m,np.ones_like(m),-m); fill[v.max(2)<3]=0
k=np.clip(wt,0,1)[...,None]; lin=(acc/np.maximum(wt,1e-3)[...,None])*k+fill*(1-k); lin*=np.maximum(mu,0)[...,None]*np.array([0.816,0.79,0.77],np.float32)
Image.fromarray((k[...,0]*255).astype(np.uint8)).resize((1000,500)).save(S+'/real_cover.png')
li=gibs('VIIRS_NOAA20_GapFilled_BRDF_Corrected_DayNightBand_Radiance'); li.save(S+'/lights.png'); lights=np.asarray(li.convert('L').resize((W,H),Image.BICUBIC)).astype(np.float32)/255; print('   lights pct',np.percentile(lights,[5,50,90,97,99.5]).round(2))
from pathlib import Path
ca=np.asarray(Image.open(Path.home()/'.cache/earthwall/clouds-noaa.png').getchannel('A').resize((W,H),Image.BICUBIC)).astype(np.float32)/250
night=1-L._ramp(mu,-.10,.02); glow=np.clip(lights-.25,0,1)**2*1.2*(1-.85*ca); lin+=night[...,None]*(glow[...,None]*np.array([1,.82,.55])+.012*ca[...,None]+np.array([.0008,.0012,.0025]))
out=(np.clip(lin,0,1)**(1/2.2)*255).astype(np.uint8); im=Image.fromarray(out); im.save(S+'/real_full.png',compress_level=1); im.resize((2000,1000),Image.LANCZOS).save(S+'/real.jpg',quality=90); say('DONE')
