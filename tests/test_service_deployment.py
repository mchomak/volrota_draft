import json
from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]

class DeploymentTest(unittest.TestCase):
    def test_compose_keeps_database_internal_and_writes_disabled(self):
        proc = subprocess.run(['docker', 'compose', '--env-file', '.env.example', 'config', '--format', 'json'], cwd=ROOT, capture_output=True, text=True, check=True)
        config = json.loads(proc.stdout)
        db = config['services']['db']
        worker = config['services']['worker']
        self.assertFalse(db.get('ports'))
        self.assertFalse(db.get('privileged', False))
        self.assertFalse(worker.get('privileged', False))
        self.assertEqual(worker['environment']['WP_WRITE_ENABLED'], 'false')
        self.assertTrue(db.get('volumes'))
        self.assertTrue(worker.get('volumes'))

if __name__ == '__main__':
    unittest.main()
