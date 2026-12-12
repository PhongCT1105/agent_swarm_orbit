"""ARCHIVED live mission script. Sends real in-game orders; run from flight-ops/ with --live."""
import sys
if "--live" not in sys.argv: raise SystemExit("Refusing to run: this spends in-game cash. Pass --live to override.")
import sys; sys.path.insert(0,'ground')
from api import act
T=lambda c,q:{"kind":"spot_trade","node_id":"earth","commodity":c,"delta_tonnes":q}
print(act("sb-order-01",[
 {"kind":"build_assembly","blueprint_id":"bp-37244","node_id":"earth_vandenberg","label":"Heavy-1"},
 {"kind":"build_assembly","blueprint_id":"bp-37246","node_id":"earth_vandenberg","label":"SunSat-3-1","packed":True},
 T("lox",350.0),T("lox",347.0),T("lch4",143.5),T("lh2",32.0),
 {"kind":"upload_flight_software","name":"ascent_heavy_v1","phase":"ascent","source":open('flight_sw/ascent_heavy_v1.py').read()}]))
