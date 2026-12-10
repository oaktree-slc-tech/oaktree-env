'''	Tests of check-deferred-deletion.py with recorded answers (no server needed):

	    python3 config/orthanc/test_check_deferred_deletion.py
'''
import importlib.util, os, unittest

spec = importlib.util.spec_from_file_location('chk', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'check-deferred-deletion.py'))
chk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(chk)

BASE = {'/system': (200, {'Version': '1.13.0'}), '/plugins': (200, ['postgresql-index']), '/plugins/postgresql-index': (200, {'Version': '10.3'})}
SONADOR = {'/sonador/storage': (200, {'Active': True, 'Agreed': True, 'Instances': [{'Hostname': 'a'}], 'Retention': {'Kind': 'none'}}),
	'/sonador/deletions/guard': (200, {'Installed': True, 'Version': 1, 'IndexVerified': True})}
QUEUE = {'/s3/deferred-delete/status': (200, {'IntervalMs': 1000, 'PacingBootstrapped': False, 'Failed': 0})}
NONE = {'/sonador/storage': (404, None), '/sonador/deletions/guard': (404, None), '/s3/deferred-delete/status': (404, None)}


def merge(*answers, **override):
	out = {}
	for a in answers:
		out.update(a)
	out.update(override)
	return out


def outcome(answers, expect):
	results = chk.run(lambda path: answers[path], expect=expect)
	return [c for c, p, d in results if p is False], [c for c, p, d in results if p == 'next']


class CheckTests(unittest.TestCase):

	def test_deletion_jobs_preflight(self):
		self.assertEqual(outcome(merge(BASE, NONE, SONADOR), ('deletion-jobs',))[0], [])

	def test_deletion_jobs_need_their_sections(self):
		self.assertTrue(outcome(merge(BASE, NONE), ('deletion-jobs',))[0])

	def test_queued_removal_alone_needs_no_sonador_sections(self):
		failed, nxt = outcome(merge(BASE, NONE, QUEUE), ('queued-removal',))
		self.assertEqual(failed, [])
		self.assertEqual(len(nxt), 1)                    # the token is created at activation

	def test_queued_removal_expected_but_absent(self):
		self.assertTrue(outcome(merge(BASE, NONE), ('queued-removal',))[0])

	def test_a_missing_recovery_permit_after_bootstrap_fails(self):
		q = {'/s3/deferred-delete/status': (200, {'IntervalMs': 1000, 'PacingBootstrapped': True, 'RecoveryPermit': False})}
		self.assertTrue(outcome(merge(BASE, NONE, q), ('queued-removal',))[0])

	def test_a_guard_at_another_version_fails(self):
		g = {'/sonador/deletions/guard': (200, {'Installed': True, 'Version': 0, 'IndexVerified': True})}
		self.assertTrue(outcome(merge(BASE, NONE, SONADOR, g), ('deletion-jobs',))[0])

	def test_denied_and_failing_routes_fail_whatever_is_expected(self):
		ok = merge(BASE, NONE, SONADOR, QUEUE)
		for path in ('/sonador/deletions/guard', '/s3/deferred-delete/status', '/plugins', '/sonador/storage'):
			for status in (401, 403, 500):
				for expect in (('deletion-jobs',), ('queued-removal',)):
					self.assertTrue(outcome(merge(ok, {path: (status, None)}), expect)[0], (path, status, expect))

	def test_a_refusal_404_is_not_absence(self):
		self.assertTrue(outcome(merge(BASE, SONADOR, {'/s3/deferred-delete/status': (404, {'Reason': 'x'})}), ('deletion-jobs',))[0])


if __name__ == '__main__':
	unittest.main()
