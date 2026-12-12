"""ARCHIVED live mission script. Sends real in-game orders; run from flight-ops/ with --live."""
import sys
if "--live" not in sys.argv: raise SystemExit("Refusing to run: this spends in-game cash. Pass --live to override.")
import sys,time,json,sqlite3; sys.path.insert(0,'ground')
from api import act
db=sqlite3.connect('data/stream.db')
def pulse(): return json.loads(db.execute("select data from pkt where kind='telemetry_pulse' order by epoch desc,seq desc limit 1").fetchone()[0])
p=pulse(); assert p['home_weather']['clearance']=='clear',p['home_weather']
print(act("sb-launch-02",[{"kind":"bind_site_autonomy","assembly_id":"asm-37278","program_id":"edge-37294"},
 {"kind":"launch_transit","assembly_id":"asm-37278","destination_node":"sso_polar","launch_azimuth_deg":189.26,"kits":["kit-37292","kit-37293"]}]),flush=True)
t0=time.time(); sent=False
while time.time()-t0<150:
    p=pulse(); h=[a for a in p['assemblies'] if a['assembly_id']=='asm-37278']
    if h and not h[0].get('in_transit') and h[0].get('node_id')=='sso_polar':
        a=[]
        for k,l in(("kit-37292","Sun-1"),("kit-37293","Sun-2")): a+=[{"kind":"deploy_kit","kit_id":k,"label":l},{"kind":"bind_site_autonomy","assembly_id":l,"program_id":"edge-37294"}]
        print(p['tick'],act("sb-deploy-01",a),flush=True); sent=True; break
    time.sleep(1.5)
print('deployed sent',sent); time.sleep(14)
p=pulse(); print(json.dumps(p)[:2500])
