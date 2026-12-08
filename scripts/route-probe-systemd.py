#!/usr/bin/env python3
"""Install the per-instance route timer, or collect using a registered agent's config."""
import argparse
import hashlib
import ipaddress
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError
from urllib.parse import urlsplit


ROOT = Path('/opt/cfsm-route-probe')
UNITS = Path('/etc/systemd/system')
NEXTTRACE_RELEASE = 'https://github.com/nxtrace/NTrace-core/releases/download/v1.7.7'
NEXTTRACE_ASSETS = {
    'x86_64': ('amd64', '69d65ad1dfbbf25e7b59247e2c36bbc522b4f38080fe7813269d57acb72b897e'),
    'aarch64': ('arm64', '24779f3c79a6d87b46c9b8b8dff5ffb5f6a781404f706f6c7385fa2bb8d50c8f'),
    'armv7l': ('armv7', '5ca5a4f0b631dfcde8c27c1af8cbbf504fb46ede2c5a1f4e7a27a9922b80f394'),
}


def checked_origin(value):
    url = urlsplit(value)
    if (url.scheme != 'https' or not url.hostname or url.path or url.query or url.fragment
            or not re.fullmatch(r'[A-Za-z0-9.-]+(?::[0-9]+)?', url.netloc)):
        raise ValueError('expected the HTTPS origin of the CFSM panel')
    return value


def curl(*args):
    return subprocess.check_output(['curl', '-fsS', '--proto', '=https', '--max-time', '45', *args])


def atomic_write(path, data, mode):
    with NamedTemporaryFile(dir=path.parent, delete=False) as staged:
        temp = Path(staged.name)
        try:
            staged.write(data)
            staged.flush()
            temp.chmod(mode)
            temp.replace(path)
        finally:
            if temp.exists():
                temp.unlink()


def config_path(uid, home, instance):
    if instance and not re.fullmatch(r'[A-Za-z0-9_-]{1,32}', instance):
        raise ValueError('invalid probe instance name')
    name = f'cf-probe-{instance}' if instance else 'cf-probe'
    folder = Path('/etc/config', name) if uid == 0 else Path(home, f'.{name}')
    return folder / 'config.conf'


def agent_settings(path):
    # CFSM writes key="value". Read data only, without executing the config as shell.
    values = dict(re.findall(r'^([A-Z_]+)="([^"\r\n]*)"\s*$', path.read_text(), re.MULTILINE))
    return values


def systemd_arg(value):
    return '"' + str(value).replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%').replace('$', '$$') + '"'


def install(origin, account, instance):
    import pwd

    if os.geteuid() != 0 or not Path('/run/systemd/system').is_dir():
        raise ValueError('route timer installation needs root on a Linux systemd host')
    user = pwd.getpwnam(account)
    config = config_path(user.pw_uid, user.pw_dir, instance)
    if agent_settings(config).get('WORKER_URL') != f'{origin}/update':
        raise ValueError('the installed agent does not belong to this panel')

    collector = ROOT / 'route-probe.py'
    runner = ROOT / 'route-probe-systemd.py'
    binary = ROOT / 'nexttrace'
    ROOT.mkdir(mode=0o755, parents=True, exist_ok=True)
    if not binary.is_file():
        system_binary = shutil.which('nexttrace', path='/usr/local/bin:/usr/bin')
        if system_binary:
            atomic_write(binary, Path(system_binary).read_bytes(), 0o755)
        else:
            asset, digest = NEXTTRACE_ASSETS[platform.machine()]
            data = curl('--location', '--proto-redir', '=https', f'{NEXTTRACE_RELEASE}/nexttrace_linux_{asset}')
            if hashlib.sha256(data).hexdigest() != digest:
                raise ValueError('NextTrace download failed SHA-256 verification')
            atomic_write(binary, data, 0o755)

    code = curl(f'{origin}/route-probe.py')
    compile(code, str(collector), 'exec')
    atomic_write(collector, code, 0o644)
    atomic_write(runner, Path(__file__).read_bytes(), 0o644)

    identity = hashlib.sha256(os.fsencode(config)).hexdigest()[:16]
    name = f'cfsm-route-probe-{identity}'
    command = ' '.join(map(systemd_arg, (sys.executable, runner, 'run', origin, config)))
    service = f'''[Unit]
Description=CFSM carrier routes for {identity}
Wants=network-online.target
After=network-online.target
StartLimitIntervalSec=15min
StartLimitBurst=3

[Service]
Type=oneshot
ExecStart={command}
TimeoutStartSec=240
Restart=on-failure
RestartSec=30
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
CapabilityBoundingSet=CAP_NET_RAW CAP_DAC_READ_SEARCH
'''
    timer = '''[Unit]
Description=Collect CFSM carrier routes every six hours

[Timer]
OnCalendar=*-*-* 00,06,12,18:15:00 UTC
Persistent=true
RandomizedDelaySec=3m

[Install]
WantedBy=timers.target
'''
    subprocess.run(['systemd-analyze', 'calendar', '*-*-* 00,06,12,18:15:00 UTC'], check=True,
                   stdout=subprocess.DEVNULL)
    for extension, unit in (('service', service), ('timer', timer)):
        atomic_write(UNITS / f'{name}.{extension}', unit.encode(), 0o644)
    subprocess.run(['systemctl', 'daemon-reload'], check=True)
    subprocess.run(['systemctl', 'enable', '--now', f'{name}.timer'], check=True)
    subprocess.run(['systemctl', 'start', '--no-block', f'{name}.service'], check=True)
    print('CFSM route collection queued. The timer will repeat every six hours.')


def wait_for_enrollment(origin, config):
    deadline = time.monotonic() + 120
    while True:
        try:
            settings = agent_settings(config)
        except FileNotFoundError:
            return None  # Uninstalled agent.
        if settings.get('WORKER_URL') != f'{origin}/update':
            raise ValueError('the agent is configured for a different panel')
        if settings.get('SERVER_ID') and settings.get('SECRET'):
            return settings
        if time.monotonic() >= deadline:
            raise ValueError('waiting for the agent to register and persist its node ID')
        time.sleep(4)


def run(origin, config):
    settings = wait_for_enrollment(origin, config)
    if settings is None:
        return
    result = curl('--ipv4', f'{origin}/cdn-cgi/trace').decode()
    ip = ipaddress.IPv4Address(next((line[3:] for line in result.splitlines() if line.startswith('ip=')), ''))
    if not ip.is_global or ip.is_multicast:
        raise ValueError('the enrolled node has no public IPv4 address')
    env = {
        **os.environ,
        'CFSM_WORKER_URL': origin,
        'CFSM_SERVER_ID': settings['SERVER_ID'],
        'CFSM_API_SECRET': settings['SECRET'],
        'CFSM_ROUTE_IPV4': str(ip),
        'CFSM_USER_AGENT': settings.get('UA') or 'cfsm',
        'NEXTTRACE_BIN': str(ROOT / 'nexttrace'),
    }
    subprocess.run([sys.executable, str(ROOT / 'route-probe.py')], env=env, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    setup = commands.add_parser('install')
    setup.add_argument('origin', type=checked_origin)
    setup.add_argument('account')
    setup.add_argument('instance', nargs='?', default='')
    collect = commands.add_parser('run')
    collect.add_argument('origin', type=checked_origin)
    collect.add_argument('config', type=Path)
    args = parser.parse_args()
    if args.command == 'install':
        install(args.origin, args.account, args.instance)
    else:
        run(args.origin, args.config)


if __name__ == '__main__':
    try:
        main()
    except (HTTPError, OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        print(f'CFSM route collection: {error}', file=sys.stderr)
        sys.exit(1)
