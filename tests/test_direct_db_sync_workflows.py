"""Private producer/DB workflow graph checks; no external requests.

Run separately with PyYAML and Node.js installed. Runtime behavior is covered by the regular
stdlib-only private-runtime test suite in scripts/test-offline.sh.
"""
from pathlib import Path
import json
import subprocess
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / '.github/workflows'
PRODUCERS = {'update-zvg.yml': 'update', 'enrich-zvg.yml': 'enrich',
             'backfill-documents.yml': 'backfill'}


def workflow(name):
    return yaml.load((WORKFLOWS / name).read_text(), Loader=yaml.BaseLoader)


class WorkflowGraphTests(unittest.TestCase):
    def test_manual_recovery_can_skip_alerts_without_changing_schedule(self):
        wf = workflow('update-zvg.yml')
        flag = wf['on']['workflow_dispatch']['inputs']['skip_alerts']
        self.assertEqual(flag['type'], 'boolean')
        self.assertEqual(flag['default'], 'false')
        self.assertEqual(flag['required'], 'false')
        steps = wf['jobs']['update']['steps']
        alert = next(s for s in steps if 'alerts-run.php' in s.get('run', ''))
        expression = alert['if'].strip().removeprefix('${{').removesuffix('}}').strip()
        # This boolean/event expression has the same operators in JS and Actions.
        # Evaluate the actual workflow expression for both event types and flags.
        for event, flag, expected in (
            ('workflow_dispatch', True, False),
            ('workflow_dispatch', False, True),
            ('workflow_dispatch', None, True),
            ('schedule', None, True),
            ('schedule', True, True),
        ):
            context = json.dumps({'github': {'event_name': event},
                                  'inputs': {} if flag is None else {'skip_alerts': flag}})
            code = 'const {github, inputs} = ' + context + '; process.stdout.write(JSON.stringify(Boolean(' + expression + ')));'
            result = subprocess.run(['node', '-e', code], text=True, capture_output=True, check=True)
            self.assertEqual(json.loads(result.stdout), expected, (event, flag))
        publish = next(s for s in steps if s.get('id') == 'published_snapshot')
        self.assertNotIn('skip_alerts', json.dumps(publish))
        self.assertNotIn('skip_alerts', json.dumps(wf['jobs']['sync']))

    def test_direct_calls_require_producer_success_and_explicit_secret(self):
        gate = workflow('sync-zvgpro-db.yml')['jobs']['sync']['if']
        for name, producer in PRODUCERS.items():
            wf = workflow(name)
            call = wf['jobs']['sync']
            self.assertEqual(call['needs'], producer)
            self.assertEqual(call['uses'], './.github/workflows/sync-zvgpro-db.yml')
            self.assertEqual(call['permissions'], {'contents': 'read'})
            self.assertEqual(call['with'], {
                'published_generation': '${{ needs.' + producer + '.outputs.generation }}',
                'published_sha256': '${{ needs.' + producer + '.outputs.sha256 }}'})
            self.assertEqual(call['secrets'], {
                'ZVGPRO_DB_SYNC_TOKEN': '${{ secrets.ZVGPRO_DB_SYNC_TOKEN }}'})
            self.assertEqual(call['if'], gate)
            self.assertEqual(wf['jobs'][producer]['if'], gate)
            self.assertNotIn('always(', gate)
            self.assertNotIn('continue-on-error', wf['jobs'][producer])
            outputs = wf['jobs'][producer]['outputs']
            self.assertEqual(outputs, {
                'generation': '${{ steps.published_snapshot.outputs.generation }}',
                'sha256': '${{ steps.published_snapshot.outputs.sha256 }}'})
            publish = next(step for step in wf['jobs'][producer]['steps'] if step.get('id') == 'published_snapshot')
            self.assertEqual(publish['run'], 'python .github/scripts/private-pipeline.py ' + producer)
            self.assertNotIn('continue-on-error', publish)

    def test_shared_job_lock_serializes_writers_and_sync_without_deadlock(self):
        expected = {'group': 'zvg-data-writer', 'cancel-in-progress': 'false'}
        sync = workflow('sync-zvgpro-db.yml')
        self.assertNotIn('concurrency', sync)
        self.assertEqual(sync['jobs']['sync']['concurrency'], expected)
        for name, producer in PRODUCERS.items():
            wf = workflow(name)
            self.assertNotIn('concurrency', wf)
            self.assertNotIn('concurrency', wf['jobs']['sync'])
            self.assertEqual(wf['jobs'][producer]['concurrency'], expected)
        for name in ('migrate-private-runtime.yml', 'diagnose-media.yml', 'diagnose-zvg.yml', 'diagnose-zvgpro-sync.yml', 'heartbeat.yml'):
            self.assertEqual(workflow(name)['concurrency'], expected)

    def test_schedule_manual_and_trust_boundary_preserved(self):
        wf = workflow('sync-zvgpro-db.yml')
        self.assertEqual(set(wf['on']), {'workflow_dispatch', 'workflow_call', 'schedule'})
        self.assertEqual(wf['on']['schedule'], [{'cron': '7,22,37,52 * * * *'}])
        inputs = wf['on']['workflow_call']['inputs']
        self.assertEqual(set(inputs), {'published_generation', 'published_sha256'})
        self.assertTrue(all(v['required'] == 'true' and v['type'] == 'string' for v in inputs.values()))
        self.assertEqual(wf['on']['workflow_call']['secrets'], {'ZVGPRO_DB_SYNC_TOKEN': {'required': 'true'}})
        gate = wf['jobs']['sync']['if']
        for condition in ("github.repository == 'danielfella-del/zvg-radar-data'", "github.ref == 'refs/heads/main'", "github.event_name == 'schedule'", "github.event_name == 'workflow_dispatch'"):
            self.assertIn(condition, gate)
        self.assertNotIn('workflow_run', gate)
        for name, minute in [('update-zvg.yml', '17'), ('enrich-zvg.yml', '37')]:
            self.assertEqual(workflow(name)['on']['schedule'], [{'cron': minute + ' * * * *'}])
        self.assertEqual(set(workflow('backfill-documents.yml')['on']), {'workflow_dispatch'})

    def test_all_checkouts_are_read_only_code_and_local_state_is_removed(self):
        for name in [*PRODUCERS, 'sync-zvgpro-db.yml']:
            wf = workflow(name)
            self.assertEqual(wf['permissions'], {'contents': 'read'})
            for job in wf['jobs'].values():
                if 'steps' not in job:
                    continue
                steps = job['steps']
                checkout = next(s for s in steps if s.get('uses') == 'actions/checkout@v4')
                self.assertEqual(checkout['with']['ref'], 'main')
                self.assertEqual(checkout['with']['persist-credentials'], 'false')
                self.assertEqual(set(checkout['with']['sparse-checkout'].split()), {'/.github/scripts/', '/collector/', '/scripts/', '/tests/'})
                cleanup = steps[-1]
                self.assertEqual(cleanup['if'], 'always()')
                self.assertIn('shutil.rmtree(path)', cleanup['run'])
                for step in steps:
                    self.assertNotIn('git push', step.get('run', ''))
                    self.assertNotIn('upload-artifact', step.get('uses', ''))

    def test_sync_passes_identity_through_environment(self):
        steps = workflow('sync-zvgpro-db.yml')['jobs']['sync']['steps']
        step = next(s for s in steps if s.get('run') == 'python .github/scripts/private-pipeline.py sync')
        self.assertEqual(step['env']['PRIVATE_RUNTIME_PUBLISHED_GENERATION'], '${{ inputs.published_generation }}')
        self.assertEqual(step['env']['PRIVATE_RUNTIME_PUBLISHED_SHA256'], '${{ inputs.published_sha256 }}')

    def test_run_blocks_have_valid_shell_syntax(self):
        for name in [*PRODUCERS, 'sync-zvgpro-db.yml']:
            for job in workflow(name)['jobs'].values():
                for step in job.get('steps', []):
                    if 'run' in step:
                        result = subprocess.run(['bash', '-n'], input=step['run'], text=True, capture_output=True)
                        self.assertEqual(result.returncode, 0, (name, step['name'], result.stderr))


if __name__ == '__main__':
    unittest.main()
