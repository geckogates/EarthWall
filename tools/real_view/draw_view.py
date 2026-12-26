# Draw one zoomed Real view with a separate copy of the cache, and say which area a close-up would need. From the repo's root:
#   python -u tools/real_view/draw_view.py FOLDER NAME LON LAT ZOOM [WIDTH HEIGHT PROJECTION DETAIL(0/1)]
# FOLDER/home2/.cache/earthwall must hold a copy of ~/.cache/earthwall's realview, clouds-noaa and clouds* ; writes FOLDER/NAME.png
import os,sys; S=sys.argv[1]; H=S+'/home2'; os.environ['USERPROFILE']=os.environ['HOME']=H
sys.path.insert(0,'.')
import datetime as dt,importlib,time,shutil; R=importlib.import_module('earthwall.render'); from earthwall import realview as V
from pathlib import Path; assert 'home2' in str(V.DIR), V.DIR
name,lon,lat,zoom,W,HH,proj,det=(sys.argv[2:]+[None]*8)[:8]
W,HH=int(W or 3840),int(HH or 2160)
view=dict(projection=proj or 'equirectangular',zoom=float(zoom),center_lat=float(lat),fill_screen=True,straight_equator=(proj or 'equirectangular')!='globe',real_view_detail=det!='0',wallpaper=True)
tm={}
orig=R._render_map_image
def wrap(*a,**k): k['timings']=tm; return orig(*a,**k)
R._render_map_image=wrap
t=time.time(); R.render(S+f'/{name}.png',W,HH,[],when=dt.datetime.now(dt.timezone.utc),map_id='real_view',center_lon=float(lon),view=view); print(name,round(time.time()-t,1),'s',{k:round(v,2) for k,v in tm.items() if v>.05})
s={'real_view_detail':True,'real_view_minutes':30}; a,why=V._area_shown(s); print('shown',a and [round(x,2) for x in a],why)
if a: b=V._area_to_build(a,s); print('build',','.join(map(str,b)),'covers',V._covers(b,a), V.close_up_text(s))
