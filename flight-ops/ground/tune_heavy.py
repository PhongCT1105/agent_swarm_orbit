import sys,random,json; sys.path.insert(0,'ground')
from size import veh,dvres; from sim import *; from opt import src
V=veh(650,16,1100,16,220,3,1000,100,5.4,14); pay=float(sys.argv[1]); random.seed(5)
D=[dict(wind=w,wd=d,atm=a,thr=t) for w,d,a,t in((6.5,0,1,1),(30,1,1.015,.99),(30,-1,.985,1.01))]
best=None
for k in range(150):
    p=dict(RES=.5,VK=73.,K=4.6,P=.95,PMIN=30.,ALT=155e3) if best is None else {q:(x if q=='RES' else x*random.uniform(.9,1.1)) for q,x in best[1].items()}
    f=load(src(p)); rs=[ascent(f,V,payload=pay,az=135.7,**d) for d in D]
    s=min(r['left'] if r['ok'] else -100 for r in rs)
    if best is None or s>best[0]: best=(s,p,rs[0])
s,p,r=best; p={k:round(v,4) for k,v in p.items()}; print(s,p,r,'dv',dvres(r,V,pay))
open('flight_sw/ascent_heavy_v1.py','w').write(src(p)); f=load(src(p)); ok=0;lo=1e9
for i in range(60):
    r=ascent(f,V,payload=pay,az=135.7,wind=random.uniform(0,35),wd=random.uniform(-1,1),atm=random.uniform(.985,1.015),thr=random.uniform(.99,1.01)); ok+=r['ok']; lo=min(lo,r.get('left',-1))
    if not r['ok']: print(r)
print('dispersions ok',ok,'/60 min fuel left',lo)
