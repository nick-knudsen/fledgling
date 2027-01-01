import sys,time,numpy as np; sys.path[:0]=['/tmp/ch','/home/user/fledgling']
import shortcuts as S, drive_time as d
n=int(sys.argv[1]); r=np.random.default_rng(int(sys.argv[2])); N=n*n
a=np.arange(N); E=[]
# street grid with gaps, faster roads every 8th and 64th line, some one-way, ferries
for b,ok,line in((a+1,a%n<n-1,a//n),(a+n,a<N-n,a%n)):
    x,y,l=a[ok],b[ok],line[ok]; sp=np.where(l%64==0,110,np.where(l%8==0,70,r.uniform(20,45,len(x))))
    k=r.random(len(x)); keep=(l%8==0)|(k>.35); x,y,sp,k=x[keep],y[keep],sp[keep],k[keep]
    w=r.uniform(90,130,len(x))/sp*3.6; f=(k>.998).astype(int); w=w+f*900
    E+=[np.stack([x,y,w,f],1),np.stack([y,x,w,f],1)[(k<.95)|(k>.998)]]
e=np.concatenate(E)
def csr(e):
    o=np.lexsort((e[:,1],e[:,0])); e=e[o]; return np.r_[0,np.cumsum(np.bincount(e[:,0].astype(int),minlength=N))].astype(np.int64),e[:,1].astype(np.int32),e[:,2].astype(np.float32),e[:,3].astype(np.uint8)
F=csr(e);R=csr(e[:,[1,0,2,3]])
S.prepare(*(x[:0] if 0 else x for x in csr(e[:50])+csr(e[:50][:,[1,0,2,3]])),log=lambda *_:0) if 0 else None
import tempfile
res=S.prepare(*F,*R,tempfile.mkdtemp(dir='/tmp/ch'),core_share=.01,scratch_over=int(sys.argv[3]),batch=300000)
T=r.integers(0,N,N//200); q=S.Searcher(res,T); print('closure',[len(s[1]) for s in q.sides])
bad=0
for i in range(12):
    s,t=r.integers(0,N,2); lim=float(r.choice([300,1500,8000])); back=bool(i%2)
    for rep in range(2): t0=time.time(); dist,fer,at,direct=q.run(s,lim,back); t1=time.time()
    D=np.zeros(N,np.float32); G=np.zeros(N,np.uint8); d.bounded_dijkstra(*(R if back else F),s,np.float32(lim),D,G); t2=time.time()
    A=dist[at[T]].astype(float); A[(A-1)>lim]=0; B=D[T].astype(float); ne=(np.abs(A-B)>.02)&~((np.maximum(A,B)-1)>lim-.02); fe=((fer[at[T]]^G[T])&1)[(A>0)&(B>0)].sum()
    dd=q.run(s,48*3600,False,end=t,extra=600)[3]; D2=np.zeros(N,np.float32); d.bounded_dijkstra(*F,s,np.float32(48*3600),D2,np.zeros(N,np.uint8)); ok=(np.isinf(dd[0]) and D2[t]==0) or abs(dd[0]+1-D2[t])<.05
    bad+=ne.sum()+(not ok); print(back,lim,(B>0).sum(),'bad',ne.sum(),'ferry',fe,'direct ok',ok,'ms',round((t1-t0)*1e3,1),round((t2-t1)*1e3,1),'core visited',q.visited)
print('BAD',bad)

import resource; print('peak GB',resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1e6, [l.strip() for l in open('/proc/self/status') if 'RssAnon' in l])
