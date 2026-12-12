import sys,math,random; sys.path.insert(0,'ground')
from sim import *; from opt import src
TM={'methalox':.048,'hydrolox':.075}
def dry(p,prop,n,f,eps,reuse):
    return max(.6,prop*TM[p]+max(n*f/1150,.08*n)+.004*(eps-8)+(min(4.5,.6+.012*prop) if reuse else 0)+.45)
def veh(S1,n1,f1,e1,S2,n2,f2,e2,d,l):
    st=[dict(dry=dry('methalox',S1,n1,f1,e1,True),prop=S1,n=n1,f=f1,eps=e1,p='methalox'),dict(dry=dry('hydrolox',S2,n2,f2,e2,False),prop=S2,n=n2,f=f2,eps=e2,p='hydrolox')]
    fm=1.6153846*(d*l)/(4.8*12.5)
    return dict(stages=st,fairing=dict(d=d,l=l,m=fm),maxq=54000.,dry_total=sum(s['dry'] for s in st)+fm+4.21)
def dvres(r,v,pay,reserve=0):
    s=v['stages'][1]; isp=455*(.91+.13*math.log(s['eps']/8)/math.log(15)); m=s['dry']+4.21+pay+r['left']+0
    return isp*9.80665*math.log(m/(m-r['left']))
if __name__=='__main__':
    print('check mk1 dry',dry('methalox',410,9,890,16,True),dry('hydrolox',110,2,580,78,False))
    print('need LEO160->MEO ~3.50 km/s ; GEO ~3.95 + plane change from 41.9 deg')
    base=dict(RES=.5,VK=73.,K=4.6,P=.95,PMIN=30.,ALT=153e3)
    import concurrent.futures
    V={'650/110':(650,14,1100,16,110,2,900,100,5.4,14),'650/170':(650,15,1100,16,170,3,900,100,5.4,14),'650/220':(650,16,1100,16,220,3,1000,100,5.4,14),'650/320':(650,18,1100,16,320,4,1000,100,5.4,14),'650/220b':(650,18,1200,16,220,3,1300,100,5.4,14)}
    sel=sys.argv[1]
    for name,a in [(sel,V[sel])]:
        v=veh(*a)
        for pay in (7.8,12,17,24,28):
            random.seed(2); best=None
            for k in range(60):
                p=dict(base) if best is None else {q:(x if q=='RES' else x*random.uniform(.88,1.12)) for q,x in best[1].items()}
                r=ascent(load(src(p)),v,payload=pay,az=135.7)
                s=r['left'] if r['ok'] else -100+r.get('t',0)/100
                if best is None or s>best[0]: best=(s,p,r)
            r=best[2]; print(name,pay,'ok',r['ok'],r.get('why'),'left',round(r.get('left',0),1),'residual dv',round(dvres(r,v,pay)) if r['ok'] else None,'maxq',round(r.get('maxq',0)), 'dry',round(v['dry_total'],1))
