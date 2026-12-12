"""Local 0.5 s polar RK4 ascent twin, following docs/doc_physics.md section 4."""
import math
G0=9.80665; MU=3.986004418e14; R=6371000.0
BASE={'kerolox':342.,'methalox':378.,'hydrolox':455.}
def clamp(x,a,b): return max(a,min(b,x))
ENV={k:getattr(math,k) for k in('sqrt','sin','cos','tan','asin','acos','atan','atan2','hypot','exp','log','log10','pow','floor','ceil','radians','degrees','fabs','isnan','isinf')}
ENV.update(clamp=clamp,math=math)
def load(src,entry='step'):
    g=dict(ENV); exec(compile(src,'vm','exec'),g); return g[entry]
def mk1():
    return dict(stages=[dict(dry=31.62721739,prop=410.,n=9,f=890.,eps=16.,p='methalox'),dict(dry=9.98869565,prop=110.,n=2,f=580.,eps=78.,p='hydrolox')],
                fairing=dict(d=4.8,l=12.5,m=1.6153846),maxq=54000.,dry_total=47.44329766)
def ascent(step,veh,payload=0.,az=130.9,lat=34.742,elev=112.,wind=0.,atm=1.,thr=1.,wd=0.,target=220e3,trace=False,tmax=1500):
    st=veh['stages']; fa=veh['fairing']
    other=veh['dry_total']-sum(s['dry'] for s in st)-fa['m']
    vrot=465.1*math.cos(math.radians(lat))*math.sin(math.radians(az))
    r,th,vr,vt=R,0.,0.,vrot
    i=0; fuel=[s['prop'] for s in st]; fair=True; mem={}; t=0.; out=[]; pq=pg=0.; events=[]
    D=max(1.,fa['d']); A=math.pi*(D/2)**2; f=clamp(fa['l']/fa['d'],1.5,12); cb=clamp(.34/math.sqrt(f),.14,.34)
    def env(r,vr,vt):
        h=max(0,r-R)+max(0,elev)
        if h<110e3:
            H=(1.04 if h<12e3 else .9)*8400; tau=clamp((110e3-h)/6000,0,1); d=math.exp(-h/H)*tau*atm; rho=1.225*d; p=101325*d
        else: rho=p=0.
        a=max(180,math.sqrt(401.8*max(190,288-.0055*min(h,12e3)))); z=(h-11500)/4200
        if wind: w=(-1 if wd<-.15 else 1)*wind*(.32+.68*math.exp(-.5*z*z))*clamp((110e3-h)/35e3,0,1)*(1+.1*wd)
        else: w=wd*26*math.exp(-.5*z*z)
        va=vt-vrot*(r/R)-w; v=math.hypot(vr,va)
        return rho,p,a,va,v
    def mass(): return other+payload+(fa['m'] if fair else 0)+sum(st[k]['dry']+fuel[k] for k in range(i,len(st)))
    while t<tmax:
        s=st[i]; m=mass(); rho,p,a,va,v=env(r,vr,vt); M=v/a; q=.5*rho*v*v; qlim=veh['maxq'] if fair else 14000.
        en=clamp(math.log(s['eps']/8)/math.log(15),0,1); ivac=BASE[s['p']]*(.91+.13*en)
        eta=max(.2,1-clamp(p/101325*(.045+.0072*s['eps']),0,.72)); Fmax=s['n']*s['f']*eta*thr; isp=ivac*eta
        fpa=math.atan2(vr,va) if v>15 else math.pi/2
        g=MU/r/r
        tel=dict(phase='ascent',body_id='earth',t=t,alt_m=r-R,r_m=r,body_radius_m=R,body_mu_m3_s2=MU,body_g_ms2=G0,local_g_ms2=g,rot_vel_ms=vrot,target_alt_m=target,downrange_m=th*R,
          v_radial_ms=vr,v_tangential_ms=vt,v_rel_tangential_ms=vt-vrot*(r/R),v_air_ms=v,speed_ms=math.hypot(vr,vt),mach=M,dyn_pressure_pa=q,max_q_limit_pa=qlim,atm_pressure_pa=p,mass_t=m,stage_idx=i,stage_fuel_t=fuel[i],
          engine_count=s['n'],single_engine_thrust_kn=Fmax/s['n'],min_throttle=.32,max_thrust_kn=Fmax,isp_eff_s=isp,nozzle_eps=s['eps'],fairing_attached=fair,wind_shear_ms=wind)
        c=step(tel,mem); pit=math.radians(clamp(c.get('pitch_deg',90.),-90,90)); th_c=c.get('throttle',0.)
        aoa=min(math.pi,abs(pit-fpa)) if v>40 else 0.
        if c.get('fairing_jettison') and fair: fair=False; events.append((t,'fairing',r-R))
        if c.get('stage_sep') and i<len(st)-1: events.append((t,'sep',r-R,math.hypot(vr,vt),fuel[i])); i+=1; t+=.0; continue
        if q>qlim: return dict(ok=0,why='maxq',t=t,q=q,alt=r-R)
        if q>5000 and q*math.sin(aoa)>.3*qlim: return dict(ok=0,why='aoa',t=t,q=q,aoa=math.degrees(aoa),alt=r-R)
        if not fair and 1.7415e-4*math.sqrt(rho/1.5)*v**3>280e3: return dict(ok=0,why='heat',t=t)
        pq=max(pq,q)
        E=.5*(vr*vr+vt*vt)-MU/r; h=r*vt; e=math.sqrt(max(0,1+2*E*h*h/MU/MU))
        if E<0:
            sma=-MU/2/E; ap=sma*(1+e)-R; pe=sma*(1-e)-R
            if th_c<.01 and pe>=145e3 and e<.22 and ap<4*max(target,145e3): return dict(ok=1,t=t,ap=ap/1e3,pe=pe/1e3,e=e,left=fuel[i],maxq=pq,g=pg,events=events,m=m)
        F=0.; 
        if th_c>0 and fuel[i]>0:
            F=Fmax*clamp(th_c,.32,1)*c.get('active_engines',s['n'])/s['n']; dm=F/(isp*G0)*.5
            if dm>fuel[i]: F*=fuel[i]/dm; dm=fuel[i]
            fuel[i]-=dm
        elif fuel[i]<=0 and i==len(st)-1: return dict(ok=0,why='dry',t=t,alt=r-R,v=math.hypot(vr,vt),pe=pe if E<0 else 0)
        g_l=F/m/G0; pg=max(pg,g_l)
        if g_l>13: return dict(ok=0,why='g',t=t)
        Fr,Ft=F*math.sin(pit)*1e3,F*math.cos(pit)*1e3; mk=m*1e3
        def dv(r,vr,vt):
            rho,p,a,va,v=env(r,vr,vt); M=v/a
            cd=(cb+.28*math.exp(-((M-1.05)/.32)**2)+(.13/math.sqrt(max(.3,M*M-.85)) if M>1.25 else 0))*(1 if fair else 2.75)
            k=.5*rho*v*cd*A
            return vr,vt/r-vrot/R,(Fr-k*vr)/mk-MU/r/r+vt*vt/r,(Ft-k*va)/mk-vr*vt/r
        h_=.5;k1=dv(r,vr,vt);k2=dv(r+.25*k1[0],vr+.25*k1[2],vt+.25*k1[3]);k3=dv(r+.25*k2[0],vr+.25*k2[2],vt+.25*k2[3]);k4=dv(r+.5*k3[0],vr+.5*k3[2],vt+.5*k3[3])
        u=[(k1[j]+2*k2[j]+2*k3[j]+k4[j])/12 for j in range(4)]; r+=u[0];th+=u[1];vr+=u[2];vt+=u[3]; t+=.5
        if trace and int(t*2)%40==0: out.append((t,round((r-R)/1e3,1),round(vr),round(vt),round(q),round(fuel[i],1),round(math.degrees(pit))))
        if r<R-1: 
            if t<10: r,vr=R,0.
            else: return dict(ok=0,why='crash',t=t,out=out)
    return dict(ok=0,why='timeout',out=out,ap=ap,pe=pe)
