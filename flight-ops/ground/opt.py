import sys,random,itertools; sys.path.insert(0,'ground')
from sim import *
T=open('flight_sw/ascent_v1.tmpl.py').read()
def src(p):
    s=T
    for k,v in p.items(): s=s.replace('@'+k+'@',repr(v))
    return s
def score(p,pay,**kw):
    r=ascent(load(src(p)),mk1(),payload=pay,**kw); return (r['left'] if r['ok'] else -50+(r.get('t',0)/100)),r
if __name__=='__main__':
    random.seed(1); pay=float(sys.argv[1]); best=None
    for n in range(int(sys.argv[2])):
        if best is None or n<60: p=dict(RES=0.5,VK=random.uniform(30,90),K=random.uniform(2,12),P=random.uniform(.4,.95),PMIN=random.uniform(5,30),ALT=random.uniform(155e3,200e3))
        else: p={k:(v if k=='RES' else v*random.uniform(.9,1.1)) for k,v in best[1].items()}
        try: s,r=score(p,pay)
        except Exception as e: s,r=-99,repr(e)
        if best is None or s>best[0]: best=(s,p,r); 
    print(best)
