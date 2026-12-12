"""ARCHIVED live mission script. Sends real in-game orders; run from flight-ops/ with --live."""
import sys
if "--live" not in sys.argv: raise SystemExit("Refusing to run: this spends in-game cash. Pass --live to override.")
import sys,json,time,sqlite3; sys.path.insert(0,'ground')
from api import call,act
from sim import *; from opt import src
p=dict(RES=.5,VK=70.62,K=4.463,P=.9723,PMIN=30.46,ALT=152490.); code=src(p); f=load(code)
for w,d in((6.5,0),(15,1),(15,-1)):
    r=ascent(f,mk1(),payload=7.4,az=189.26,wind=w,wd=d); print('sim',r['ok'],r.get('why'),r.get('left'))
    assert r['ok']
open('flight_sw/ascent_mk1_v1.py','w').write(code)
T=lambda c,q:{"kind":"spot_trade","node_id":"earth","commodity":c,"delta_tonnes":q}
db=sqlite3.connect('data/stream.db')
def rows(q): return db.execute(q).fetchall()
print(act("sb-rescue-01",[
 {"kind":"register_blueprint","name":"RepairBot","frame":"frame_orbital","modules":["fabricator","solar_array"]},
 {"kind":"build_assembly","blueprint_id":"RepairBot","node_id":"earth_vandenberg","label":"Repair-1","packed":True},
 T("lox",413.5),T("lch4",90.0),T("lh2",15.5),
 {"kind":"refuel_assembly","assembly_id":"asm_starter_lifter_1","lox_tonnes":414.07,"lch4_tonnes":90.2,"lh2_tonnes":15.73},
 {"kind":"upload_flight_software","name":"ascent_mk1_v1","phase":"ascent","source":code},
 {"kind":"bind_flight_software","assembly_id":"asm_starter_lifter_1","phase":"ascent","program_id":"ascent_mk1_v1"},
 {"kind":"bind_site_autonomy","assembly_id":"asm_starter_lifter_1","program_id":"sunsat_v2"},
 {"kind":"launch_transit","assembly_id":"asm_starter_lifter_1","destination_node":"sso_polar","launch_azimuth_deg":189.26,"kits":["Repair-1"]}]),flush=True)
t0=time.time(); sent=0
while time.time()-t0<60:
    x=json.loads(rows("select data from pkt where kind='telemetry_pulse' order by epoch desc,seq desc limit 1")[0][0])
    h=[a for a in x['assemblies'] if a['assembly_id']=='asm_starter_lifter_1']
    if h and not h[0].get('in_transit') and h[0]['node_id']=='sso_polar':
        print(x['tick'],act("sb-rescue-02",[{"kind":"deploy_kit","kit_id":"Repair-1","label":"Repair-1"},{"kind":"bind_site_autonomy","assembly_id":"Repair-1","program_id":"sunsat_v2"},{"kind":"repair_assembly","assembly_id":"asm-37304"},{"kind":"repair_assembly","assembly_id":"asm-37305"}]),flush=True); sent=1; break
    time.sleep(1)
time.sleep(10 if sent else 0)
for t,k,x in rows("select tick,kind,data from pkt where tick>=779 order by seq"):
    q=json.loads(x)
    if k=='telemetry_pulse': print(t,round(q['cash']),q['beamed_power_revenue_usd'],[(a['label'],a.get('health'),a.get('node_id'),a.get('in_transit')) for a in q['assemblies']])
    else: print(t,k,x[:330])
