# Make only the close-up, to go with the world picture in FOLDER/home2 (see draw_view.py), with time, download and memory:
#   python -u tools/real_view/close_up_only.py FOLDER WEST,SOUTH,EAST,NORTH,PIXELS_PER_DEGREE FINE_FROM
# FINE_FROM: pixels per degree from which GOES's 1 km files are read (64 in the app; 10 = always)
import os,sys,time; S=sys.argv[1]; os.environ['USERPROFILE']=os.environ['HOME']=S+'/home2'; sys.path.insert(0,'.')
from earthwall import realview as V; import ctypes; from ctypes import wintypes as w
V._FINE_FROM=float(sys.argv[3]); t0=time.time(); c0=time.process_time()
V._only_close_up(tuple(map(float,sys.argv[2].split(','))),lambda *a:print(f'{time.time()-t0:6.1f} s {V._received/1e6:6.0f} MB',*a,flush=True))
class P(ctypes.Structure): _fields_=[('cb',w.DWORD),('f',w.DWORD)]+[(n,ctypes.c_size_t) for n in 'peak ws a b c d pagefile peakpage'.split()]
m=P(); m.cb=ctypes.sizeof(m); k=ctypes.windll.kernel32; k.GetCurrentProcess.restype=w.HANDLE; ctypes.windll.psapi.GetProcessMemoryInfo(w.HANDLE(k.GetCurrentProcess()),ctypes.byref(m),m.cb)
print('done',round(time.time()-t0,1),'s, cpu',round(time.process_time()-c0,1),'MB',round(V._received/1e6),'peak memory',m.peak>>20,'commit',m.peakpage>>20, V.info()['close_up'])
