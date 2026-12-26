import sys,numpy as np; from PIL import Image
S=sys.argv[1]; z=np.load(S+'/epicfit.npz'); P,B,mu,muv,ok,Z=[z[k] for k in('P','B','mu','muv','ok','Z')]
sel=(Z>.6)&(mu>.4)&(muv>.6); names='blue red nir'.split()
print('tone curve: median EPIC value by satellite reflectance x sun height')
for ch,b,n in((0,1,'R vs red'),(2,0,'B vs blue')):
    x=(B[b]*mu)[sel]; y=P[sel][:,ch]; e=[.02,.05,.08,.12,.17,.23,.3,.4,.5,.6,.7,.8,1]; print(' ',n,[(round((a+c)/2,2),int(np.median(y[(x>=a)&(x<c)])),int(((x>=a)&(x<c)).sum())) for a,c in zip(e,e[1:]) if ((x>=a)&(x<c)).sum()>50])
def nnls(A,y,it=3000):
    AtA,Aty=A.T@A,A.T@y; w=np.full(A.shape[1],.1); 
    for _ in range(it): w*=np.clip(Aty,1e-9,None)/(AtA@w+1e-12)
    return w
for g in(1,1.4,1.8,2.2):
    out=[];err=[]
    for ch,use in((0,(1,)),(1,(0,1)),(2,(0,))):
        A=np.stack([(B[i]*mu)[sel] for i in use]+[np.ones(sel.sum())],1); y=(P[sel][:,ch]/255)**g; w=nnls(A,y); out.append((dict(zip([names[i] for i in use]+['const'],w.round(3))))); err.append(round(float(np.sqrt((((A@w).clip(0)**(1/g)*255-P[sel][:,ch])**2).mean())),1))
    print('gamma',g,'rms',err,out)
