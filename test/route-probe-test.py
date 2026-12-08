import runpy
import unittest
from pathlib import Path


collector = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts' / 'route-probe.py'))
select_hunan_probes = collector['select_hunan_probes']
globalping_traces = collector['globalping_traces']


class HunanForwardRoutes(unittest.TestCase):
    def test_inventory_prefers_changsha_and_stays_in_hunan(self):
        shanghai = {'country': 'CN', 'city': 'Shanghai', 'asn': 4134}
        zhuzhou = {'country': 'CN', 'city': 'Zhuzhou', 'asn': 4837}
        changsha_unicom = {'country': 'CN', 'city': 'Changsha', 'asn': 4837}
        changsha_mobile = {'country': 'CN', 'city': 'Changsha', 'asn': 56047}
        locations = [shanghai, zhuzhou, changsha_unicom, changsha_mobile]
        probes = [{'location': location, 'version': '0.55.0'} for location in locations]
        self.assertEqual(select_hunan_probes(probes), {'cu': changsha_unicom, 'cm': changsha_mobile})
        self.assertEqual(select_hunan_probes(probes[:2]), {'cu': zhuzhou})

    def test_measurement_rejects_results_from_a_different_city(self):
        target = '192.0.2.12'
        changsha = {'country': 'CN', 'city': 'Changsha', 'asn': 4134}
        result = {'resolvedAddress': target, 'hops': [{'resolvedAddress': target, 'timings': [{'rtt': 46.22}]}]}
        measurement = {'results': [{'probe': {**changsha, 'city': 'Shanghai'}, 'result': result}]}
        routes = globalping_traces(measurement, target, {'ct': changsha})
        self.assertEqual(routes['ct']['status'], 'unavailable')
        measurement['results'].append({'probe': changsha, 'result': result})
        routes = globalping_traces(measurement, target, {'ct': changsha})
        self.assertEqual(routes['ct']['status'], 'reached')
        self.assertEqual(routes['ct']['endpoint'], 'AS4134 · Changsha')


if __name__ == '__main__':
    unittest.main()
