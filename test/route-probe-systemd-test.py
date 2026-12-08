import runpy
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


setup = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts' / 'route-probe-systemd.py'))
worker = setup['run'].__globals__
origin = 'https://panel.example'


class RouteEnrollment(unittest.TestCase):
    def test_first_route_waits_for_the_discovered_id(self):
        with TemporaryDirectory() as folder:
            config = Path(folder, 'config.conf')
            base = f'WORKER_URL="{origin}/update"\nSECRET="agent-secret"\n'
            config.write_text(base + 'SERVER_ID=""\n')

            def finish_registration(_):
                config.write_text(base + 'SERVER_ID="node-id"\n')

            with patch('time.sleep', side_effect=finish_registration) as delay, \
                    patch.dict(worker, curl=lambda *args: b'ip=1.1.1.1\n'), \
                    patch('subprocess.run') as execute:
                setup['run'](origin, config)

            delay.assert_called_once_with(4)
            execute.assert_called_once()
            self.assertEqual(execute.call_args.kwargs['env']['CFSM_SERVER_ID'], 'node-id')
            self.assertEqual(execute.call_args.kwargs['env']['CFSM_ROUTE_IPV4'], '1.1.1.1')

    def test_different_panel_cannot_receive_the_agent_secret(self):
        with TemporaryDirectory() as folder:
            config = Path(folder, 'config.conf')
            config.write_text('WORKER_URL="https://other.example/update"\nSERVER_ID="id"\nSECRET="secret"\n')
            with patch('subprocess.check_output') as transport:
                with self.assertRaisesRegex(ValueError, 'different panel'):
                    setup['run'](origin, config)
                transport.assert_not_called()

    def test_config_paths_match_root_and_named_user_instances(self):
        path = setup['config_path']
        self.assertEqual(path(0, '/root', ''), Path('/etc/config/cf-probe/config.conf'))
        self.assertEqual(path(1000, '/home/cfsm', 'wan'), Path('/home/cfsm/.cf-probe-wan/config.conf'))
        with self.assertRaises(ValueError):
            path(0, '/root', '../other')


if __name__ == '__main__':
    unittest.main()
