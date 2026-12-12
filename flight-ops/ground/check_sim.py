"""Offline check ($0): compare the local simulator with the official flight test. Run from flight-ops/."""
import sys, json; sys.path.insert(0, 'ground')
from size import veh
from sim import ascent, load
off = json.load(open('results/official_flight_test.json'))
r = ascent(load(open('flight_sw/ascent_heavy_v1.py').read()), veh(650,16,1100,16,220,3,1000,100,5.4,14), payload=15.4, az=135.7, wind=off['wind_shear_ms'])
print('fuel left t   local', round(r['left'],2), ' official', round(off['propellant_remaining_t'],2))
print('flight time s local', r['t'], ' official', off['flight_time_s'])
assert r['ok'] and abs(r['left'] - off['propellant_remaining_t']) < 1.0
print('OK')
