#!/usr/bin/env python3
"""Measure IPv4 carrier routes from a monitored node and report one snapshot."""
import ipaddress
import json
import math
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


GLOBALPING = 'https://api.globalping.io/v1'
CARRIER_ASNS = {
    'ct': (4134, 63835, 140365, 4809),
    'cu': (4837, 9929),
    'cm': (9808, 56047),
}
HUNAN_CITIES = (
    'changsha', 'zhuzhou', 'xiangtan', 'yueyang', 'changde', 'yiyang', 'loudi',
    'hengyang', 'chenzhou', 'shaoyang', 'yongzhou', 'huaihua', 'zhangjiajie', 'jishou', 'xiangxi',
)
REVERSE_ENDPOINTS = {
    'ct': ('cn-hn-ct-v4.ip.findping.net', 443),
    'cu': ('cn-hn-cu-v4.ip.findping.net', 443),
    'cm': ('cn-hn-cm-v4.ip.findping.net', 80),
}
MAX_HOPS = 30


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request_json(url, token=None, payload=None, user_agent='cfsm-route-probe'):
    headers = {'User-Agent': user_agent, 'Accept': 'application/json'}
    if token:
        headers['Authorization'] = f'Bearer {token}'
    body = None
    if payload is not None:
        headers['Content-Type'] = 'application/json'
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    request = Request(url, data=body, headers=headers)
    with build_opener(NoRedirects()).open(request, timeout=8) as response:
        return json.load(response)


def address(value):
    try:
        return str(ipaddress.IPv4Address(value)) if isinstance(value, str) else None
    except ValueError:
        return None


def hop(ip=None, rtt=None, asn='', location=''):
    return {
        'ip': ip,
        'rtt': round(rtt, 2) if isinstance(rtt, (int, float)) and math.isfinite(rtt) and rtt >= 0 else None,
        'asn': str(asn or ''),
        'location': location.strip()[:72],
    }


def trace(endpoint, hops=(), reached=False, status=None):
    hops = list(hops)
    if status is None:
        status = 'reached' if reached else 'partial' if any(row['ip'] for row in hops) else 'timeout'
    return {'endpoint': endpoint, 'status': status, 'hops': hops}


def nexttrace_hops(result):
    hops = []
    for samples in (result['Hops'] or [])[:MAX_HOPS]:
        row = hop()
        for sample in samples or []:
            addr = sample.get('Address')
            ip = address(addr.get('IP') if isinstance(addr, dict) else addr)
            if not ip or not sample.get('Success'):
                continue
            geo = sample.get('Geo') or {}
            location = ' / '.join(dict.fromkeys(geo[key] for key in ('country', 'prov', 'city') if geo.get(key)))
            row = hop(ip, sample.get('RTT', 0) / 1_000_000, geo.get('asnumber'), location)
            break
        hops.append(row)
    return hops


def measure_reverse(binary, endpoint, port):
    child_env = {key: value for key, value in os.environ.items() if not key.startswith('CFSM_') and key != 'GLOBALPING_TOKEN'}
    child_env['NO_COLOR'] = '1'
    try:
        finished = subprocess.run(
            [binary, '--traceroute', '-4', '--json', '-M', '--no-rdns', '--tcp', '--port', str(port), '--max-hops', str(MAX_HOPS),
             '--queries', '2', '--timeout', '2000', endpoint],
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=50, env=child_env, check=True,
        )
        # NextTrace may print a provider preamble. A traditional JSON report occupies one line.
        result = json.loads(next(line for line in reversed(finished.stdout.splitlines()) if line.startswith('{')))
        reached = (result.get('StopReason') or {}).get('reason') == 'destination_reached'
        return trace(endpoint, nexttrace_hops(result), reached)
    except subprocess.TimeoutExpired:
        return trace(endpoint, status='timeout')
    except (OSError, subprocess.CalledProcessError, ValueError, KeyError, StopIteration) as error:
        print(f'NextTrace {endpoint}: {type(error).__name__}', file=sys.stderr)
        return trace(endpoint, status='error')


def probe_location(probe):
    return probe.get('country'), (probe.get('city') or '').casefold(), probe.get('asn')


def select_hunan_probes(probes):
    locations = [probe['location'] for probe in probes if probe.get('location')]
    selected = {}
    for carrier, asns in CARRIER_ASNS.items():
        for city in HUNAN_CITIES:
            location = next((location for location in locations if probe_location(location)[:2] == ('CN', city)
                             and location.get('asn') in asns), None)
            if location:
                selected[carrier] = {key: location[key] for key in ('country', 'city', 'asn')}
                break
    return selected


def empty_forward_routes(status='unavailable'):
    return {carrier: trace(f'AS{asns[0]}', status=status) for carrier, asns in CARRIER_ASNS.items()}


def globalping_traces(measurement, target, selected):
    routes = empty_forward_routes()
    for carrier, location in selected.items():
        for entry in measurement.get('results', []):
            probe = entry.get('probe') or {}
            if probe_location(probe) != probe_location(location):
                continue
            result = entry.get('result') or {}
            endpoint = f'AS{probe["asn"]} · {probe["city"]}'
            hops = []
            for item in (result.get('hops') or [])[:MAX_HOPS]:
                ip = address(item.get('resolvedAddress'))
                timing = next((item['rtt'] for item in (item.get('timings') or []) if 'rtt' in item), None)
                hops.append(hop(ip, timing))
            if hops and address(result.get('resolvedAddress')) == target:
                reached = any(row['ip'] == target for row in hops)
                routes[carrier] = trace(endpoint, hops, reached)
                break
            status = 'timeout' if result.get('status') == 'in-progress' else 'error'
            routes[carrier] = trace(endpoint, status=status)
    return routes


def measure_forward(target, token):
    selected = None
    status = 'error'
    try:
        selected = select_hunan_probes(request_json(f'{GLOBALPING}/probes', token))
        if not selected:
            return empty_forward_routes()
        measurements = f'{GLOBALPING}/measurements'
        created = request_json(measurements, token, {
            'type': 'traceroute',
            'target': target,
            'locations': [{**location, 'limit': 1} for location in selected.values()],
            'measurementOptions': {'protocol': 'ICMP'},
        })
        measurement_id = created['id']
        if not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', measurement_id):
            raise ValueError('Invalid Globalping measurement ID')
        deadline = time.monotonic() + 45
        measurement = {}
        while time.monotonic() < deadline:
            time.sleep(2)
            measurement = request_json(f'{measurements}/{measurement_id}', token)
            if measurement.get('status') != 'in-progress':
                break
        return globalping_traces(measurement, target, selected)
    except HTTPError as error:
        # No matching probes returns 422. Finished jobs with partial coverage are handled per carrier.
        status = {422: 'unavailable', 429: 'rateLimited'}.get(error.code, 'error')
        print(f'Globalping HTTP {error.code}', file=sys.stderr)
    except (OSError, ValueError, KeyError) as error:
        print(f'Globalping: {type(error).__name__}', file=sys.stderr)
    if selected is None:
        return empty_forward_routes(status)
    routes = empty_forward_routes()
    routes.update({carrier: trace(f'AS{location["asn"]} · {location["city"]}', status=status)
                   for carrier, location in selected.items()})
    return routes


def main():
    worker = os.environ['CFSM_WORKER_URL'].rstrip('/')
    server_id = os.environ['CFSM_SERVER_ID'].strip()
    secret = os.environ['CFSM_API_SECRET']
    target = address(os.environ.get('CFSM_ROUTE_IPV4'))
    worker_url = urlsplit(worker)
    if (worker_url.scheme != 'https' or not worker_url.netloc or worker_url.path or worker_url.query
            or worker_url.fragment or worker_url.username or worker_url.password):
        raise ValueError('CFSM_WORKER_URL must be the HTTPS origin of the Worker')
    if not server_id or not secret:
        raise ValueError('CFSM_SERVER_ID and CFSM_API_SECRET are required')
    if not target or not ipaddress.IPv4Address(target).is_global or ipaddress.IPv4Address(target).is_multicast:
        raise ValueError('CFSM_ROUTE_IPV4 must be the monitored node’s public IPv4 address')

    binary = os.environ.get('NEXTTRACE_BIN', 'nexttrace')
    measured_at = time.time_ns() // 1_000_000
    with ThreadPoolExecutor(max_workers=4) as pool:
        forward = pool.submit(measure_forward, target, os.environ.get('GLOBALPING_TOKEN'))
        reverse = {carrier: pool.submit(measure_reverse, binary, *endpoint)
                   for carrier, endpoint in REVERSE_ENDPOINTS.items()}
        routes = {'forward': forward.result(), 'reverse': {carrier: job.result() for carrier, job in reverse.items()}}
    payload = {'measuredAt': measured_at, 'target': target, 'routes': routes}
    query = urlencode({'id': server_id})
    user_agent = os.environ.get('CFSM_USER_AGENT', 'cfsm-route-probe')
    request_json(f'{worker}/route-report?{query}', secret, payload, user_agent)
    for direction, probes in routes.items():
        print(f'{direction}: ' + ', '.join(f'{carrier}={data["status"]}' for carrier, data in probes.items()))


if __name__ == '__main__':
    try:
        main()
    except (KeyError, OSError, ValueError) as error:
        print(f'Route report failed: {error}', file=sys.stderr)
        sys.exit(1)
