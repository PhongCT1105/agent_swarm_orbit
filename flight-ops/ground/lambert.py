"""Geocentric Lambert transfer search between Earth orbital nodes."""
import json,math,sys
MU=398600.4418
def add(a,b,s=1): return [a[i]+s*b[i] for i in range(3)]
def nrm(a): return math.sqrt(sum(x*x for x in a))
def cross(a,b): return [a[1]*b[2]-a[2]*b[1],a[2]*b[0]-a[0]*b[2],a[0]*b[1]-a[1]*b[0]]
def dot(a,b): return sum(x*y for x,y in zip(a,b))
def state(el,th):
    a,e=el['a'],el['e']; n=2*math.pi/el['period_hours']/3600; M=math.radians(el['mean_anomaly_0_deg'])+n*th*3600
    M=math.remainder(M,math.tau); E=M
    for _ in range(20): E-=(E-e*math.sin(E)-M)/(1-e*math.cos(E))
    xp,yp=a*(math.cos(E)-e),a*math.sqrt(1-e*e)*math.sin(E); k=n*a/(1-e*math.cos(E)); vx,vy=-k*math.sin(E),k*math.sqrt(1-e*e)*math.cos(E)
    O,w,i=(math.radians(el[q]) for q in('lon_asc_node_deg','arg_periapsis_deg','inc_deg')); c,s=math.cos,math.sin
    P=[c(O)*c(w)-s(O)*s(w)*c(i),s(O)*c(w)+c(O)*s(w)*c(i),s(w)*s(i)];Q=[-c(O)*s(w)-s(O)*c(w)*c(i),-s(O)*s(w)+c(O)*c(w)*c(i),c(w)*s(i)]
    return [P[j]*xp+Q[j]*yp for j in range(3)],[P[j]*vx+Q[j]*vy for j in range(3)]
def C(z): return (1-math.cos(math.sqrt(z)))/z if z>1e-6 else ((math.cosh(math.sqrt(-z))-1)/-z if z<-1e-6 else .5)
def S(z):
    if z>1e-6: q=math.sqrt(z); return (q-math.sin(q))/q**3
    if z<-1e-6: q=math.sqrt(-z); return (math.sinh(q)-q)/q**3
    return 1/6
def lambert(r1,r2,dt,long_way):
    a,b=nrm(r1),nrm(r2); cd=max(-1,min(1,dot(r1,r2)/a/b)); sd=math.sqrt(1-cd*cd)*(-1 if long_way else 1)
    if abs(1-cd)<1e-9: return None
    A=sd*math.sqrt(a*b/(1-cd))
    if abs(A)<1e-6: return None
    def y(z): return a+b+A*(z*S(z)-1)/math.sqrt(C(z))
    def T(z):
        Y=y(z)
        if Y<0: return -1
        return ((Y/C(z))**1.5*S(z)+A*math.sqrt(Y))/math.sqrt(MU)
    lo,hi=-100.,4*math.pi**2-1e-3
    for _ in range(80):
        m=(lo+hi)/2
        if T(m)<dt: lo=m
        else: hi=m
    Y=y(lo)
    if Y<0 or abs(T(lo)-dt)>dt*.01: return None
    f,g,gd=1-Y/a,A*math.sqrt(Y/MU),1-Y/b
    return [(r2[j]-f*r1[j])/g for j in range(3)],[(gd*r2[j]-r1[j])/g for j in range(3)]
if __name__=='__main__':
    nodes={n['id']:n for n in json.load(open('data/catalog.json'))['nodes']}; t0=int(sys.argv[1])
    for s in('leo_return','leo_freeflyer','leo_equatorial','sso_polar'):
        for d in('meo_ring','geo_ring','leo_freeflyer','sso_polar'):
            if s==d: continue
            best=None
            for tk in range(t0,t0+24):
                r1,v1=state(nodes[s]['orbital_elements'],tk*8.64)
                tof=1.
                while tof<24:
                    r2,v2=state(nodes[d]['orbital_elements'],tk*8.64+tof)
                    for lw in(0,1):
                        q=lambert(r1,r2,tof*3600,lw)
                        if q:
                            a=nrm(add(q[0],v1,-1));b=nrm(add(q[1],v2,-1))
                            if best is None or a+b<best[0]: best=(round(a+b,2),round(a,2),round(b,2),tk,round(tof,2))
                    tof+=.25
            print(s,'->',d,'total/dep/arr km/s, tick, tof_h',best)
