import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / 'tools' / 'benchmark_rust_core.py'


class RustBenchmarkTests(unittest.TestCase):
    def test_legacy_schema_accepts_discovery_reports_without_location_digests(self):
        with tempfile.TemporaryDirectory() as root:
            baseline = Path(root) / 'baseline.json'
            report = Path(root) / 'current.json'
            command = [sys.executable, str(SCRIPT), '--scenario', 'discovery-dense-1',
                       '--trials', '2', '--output', str(report)]
            subprocess.run(command, capture_output=True, text=True, check=True)
            correct = json.loads(report.read_text(encoding='utf-8'))
            correct['schema'] = 1
            for trial in correct['scenarios']['discovery-dense-1']['observations']:
                for phase in ('cold', 'warm'):
                    trial[phase].pop('locations_sha256', None)
            baseline.write_text(json.dumps(correct), encoding='utf-8')
            subprocess.run([*command, '--compare', str(baseline)],
                           capture_output=True, text=True, check=True)

    def test_compare_rejects_missing_scenarios_and_changed_later_trial(self):
        with tempfile.TemporaryDirectory() as root:
            baseline = Path(root) / 'baseline.json'
            report = Path(root) / 'current.json'
            command = [sys.executable, str(SCRIPT), '--scenario', 'constraints',
                       '--trials', '2', '--output', str(report)]
            first = subprocess.run(command, capture_output=True, text=True, check=True)
            self.assertIn('constraints', first.stderr)
            correct = json.loads(report.read_text(encoding='utf-8'))
            baseline.write_text(json.dumps(correct), encoding='utf-8')
            command += ['--compare', str(baseline)]
            subprocess.run(command, capture_output=True, text=True, check=True)
            verified = report.read_text(encoding='utf-8')
            self.assertTrue(json.loads(verified)['comparison']['constraints']['equivalent'])

            correct['scenarios']['constraints']['observations'][1]['counters']['constraint_removed'] = 1
            for scenarios, message in (
                (correct['scenarios'], 'output equivalence changed in baseline trial 2'),
                ({}, 'baseline and selected scenarios must match exactly'),
            ):
                baseline.write_text(json.dumps(dict(correct, scenarios=scenarios)), encoding='utf-8')
                rejected = subprocess.run(command, capture_output=True, text=True, check=False)
                self.assertNotEqual(rejected.returncode, 0)
                self.assertIn(message, rejected.stderr)
                self.assertEqual(report.read_text(encoding='utf-8'), verified)
