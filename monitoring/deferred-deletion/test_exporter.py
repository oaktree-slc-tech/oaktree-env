'''	Tests of exporter.py with recorded route answers (no server needed):

	    python3 -m unittest test_exporter
'''
import datetime, json, re, threading, unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from exporter import Collector, LIMITS, LIST_CAP, OPEN_STATES, http_fetch

NOW = datetime.datetime(2026, 12, 3, 12, 0, tzinfo=datetime.timezone.utc)
OPEN = '/sonador/deletions?state=%s&limit=%d' % (','.join(OPEN_STATES), LIST_CAP)
CLOSED = '/sonador/deletions?state=purged,cancelled,superseded&limit=%d' % LIST_CAP

ANSWERS = {
	'/sonador/storage': (200, {'Identity': 'a', 'Agreed': False, 'IntervalsAgree': False, 'Instances': [
		{'Epoch': 'e1', 'Hostname': 'orthanc-1', 'Identity': 'a', 'Active': True},
		{'Epoch': 'e2', 'Hostname': 'orthanc-2', 'Identity': 'b', 'Active': False}]}),
	OPEN: (200, [
		{'ID': 'j1', 'State': 'removed', 'CreationTime': '2026-12-03T10:00:00+00:00', 'Waiting': 'storage-identity',
			'Holds': [{'Epoch': 'w', 'PlacedAt': '2026-12-03T11:00:00+00:00', 'LateStep': 'possible', 'ReleasedBy': ''}]},
		{'ID': 'j2', 'State': 'failed-retryable', 'Reason': 'storage-slow', 'CreationTime': '2026-12-03T11:30:00+00:00', 'Waiting': '', 'Holds': []}]),
	CLOSED: (200, [
		{'ID': 'j3', 'State': 'purged', 'CreationTime': '2026-11-01T00:00:00+00:00',
			'Holds': [{'Epoch': 'old', 'PlacedAt': '2026-11-01T01:00:00+00:00', 'LateStep': 'possible', 'ReleasedBy': 'time',
				'ReleasedAt': '2026-11-02T01:00:00+00:00'}]},
		{'ID': 'j4', 'State': 'purged', 'Holds': [{'Epoch': 'x', 'LateStep': 'not-sent', 'ReleasedBy': 'owner'}]}]),
	'/sonador/deletions/guard': (200, {'Installed': True, 'Enabled': False, 'Trips': 4, 'EnabledOn': ['e1'], 'OpenJobs': 2}),
	'/s3/deferred-delete/status': (200, {'QueueLength': 12, 'OldestEntryAge': 90, 'Retrying': 1, 'Failed': 2, 'IntervalMs': 1000,
		'PacingBootstrapped': True, 'RecoveryPermit': False, 'Recoveries': 3, 'DisplacedHolders': [{'Process': 'p'}],
		'ConsecutiveRequestFailures': 7, 'LastGrantAt': '2026-12-03T11:55:00+00:00'}),
	'/probe': (200, None),
}


def metrics(text, server='pacs-1'):
	'''	{name{labels without server}: value}; every series must carry the server label
	'''
	out = {}
	for line in text.splitlines():
		if line and not line.startswith('#'):
			name, value = line.rsplit(' ', 1)
			assert 'server="%s"' % server in name, name
			name = re.sub(r',?server="%s"' % server, '', name).replace('{,', '{').replace('{}', '')
			out[name] = float(value)
	return out


class ExporterTests(unittest.TestCase):

	def collect(self, answers=ANSWERS, limits=None, expect=(), **kw):
		ticks = iter([10.0, 12.5])
		fetch = lambda p: answers[p] if p in answers else (404, None)
		return metrics(Collector(fetch, limits or {}, 'pacs-1', expect=expect, probe_path='/probe', clock=lambda: next(ticks), **kw).collect(NOW))

	def test_signals_from_each_route(self):
		m = self.collect()
		expected = {
			'sonador_storage_provider_active{epoch="e2",hostname="orthanc-2"}': 0,
			'sonador_storage_identities_distinct': 2,
			'sonador_storage_intervals_agree': 0,
			'sonador_deletion_jobs_open': 2,
			'sonador_deletion_job_oldest_age_seconds': 7200,
			'sonador_deletion_jobs_waiting{reason="storage-identity"}': 1,
			'sonador_deletion_jobs_failed{reason="storage-slow",state="failed-retryable"}': 1,
			'sonador_deletion_holds_open': 1,
			'sonador_deletion_hold_oldest_age_seconds': 3600,
			'sonador_deletion_guard_enabled': 0,
			'sonador_deletion_guard_required': 1,
			'sonador_deletion_guard_trips': 4,
			's3_deferred_delete_queue_length': 12,
			's3_deferred_delete_recovery_permit': 0,
			's3_deferred_delete_displaced_holders': 1,
			's3_deferred_delete_consecutive_request_failures': 7,
			's3_deferred_delete_granted': 1,
			's3_deferred_delete_seconds_since_grant': 300,
			'sonador_foreground_probe_seconds': 2.5,
			'sonador_deferred_source_complete{source="deletion_jobs"}': 1,
			'sonador_deferred_exporter_up': 1,
		}
		for name, value in expected.items():
			self.assertEqual(m.get(name), value, name)

	def test_limits_are_published_only_when_supplied(self):
		m = self.collect(limits={'max_open_jobs': 100, 'max_job_age_seconds': None})
		self.assertEqual(m['sonador_deferred_limit{name="max_open_jobs"}'], 100)
		self.assertNotIn('sonador_deferred_limit{name="max_job_age_seconds"}', m)
		self.assertEqual(len([k for k in m if k.startswith('sonador_deferred_limit')]), 1)
		self.assertIn('max_foreground_seconds', LIMITS)

	# R1: denied or broken sources are failures; absence is accepted only for a part not expected

	def test_an_absent_part_that_is_not_expected_is_not_a_failure(self):
		m = self.collect(dict(ANSWERS, **{'/s3/deferred-delete/status': (404, None)}), expect=('deletion-jobs',))
		self.assertEqual(m['s3_deferred_delete_available'], 0)
		self.assertNotIn('s3_deferred_delete_queue_length', m)
		self.assertEqual(m['sonador_deferred_source_up{outcome="absent",source="queue"}'], 1)
		self.assertEqual(m['sonador_deferred_exporter_up'], 1)

	def test_an_expected_part_that_is_absent_is_a_failure(self):
		m = self.collect(dict(ANSWERS, **{'/s3/deferred-delete/status': (404, None)}), expect=('queued-removal',))
		self.assertEqual(m['sonador_deferred_source_up{outcome="failed",source="queue"}'], 0)
		self.assertEqual(m['sonador_deferred_exporter_up'], 0)

	def test_denied_and_server_errors_are_failures_whatever_is_expected(self):
		for status in (401, 403, 500, 503):
			for path, source in (('/sonador/deletions/guard', 'guard'), (OPEN, 'deletion_jobs'), ('/sonador/storage', 'storage'),
					('/s3/deferred-delete/status', 'queue')):
				m = self.collect(dict(ANSWERS, **{path: (status, None)}))
				self.assertEqual(m['sonador_deferred_source_up{outcome="failed",source="%s"}' % source], 0, (status, path))
				self.assertEqual(m['sonador_deferred_exporter_up'], 0, (status, path))

	def test_a_refusal_404_is_not_absence(self):
		m = self.collect(dict(ANSWERS, **{'/s3/deferred-delete/status': (404, {'Reason': 'not-active'})}))
		self.assertEqual(m['sonador_deferred_exporter_up'], 0)

	def test_a_transport_failure_is_a_failure(self):
		def fetch(path):
			raise OSError('connection refused')
		m = metrics(Collector(fetch, {}, 'pacs-1').collect(NOW))
		self.assertEqual(m['sonador_deferred_exporter_up'], 0)
		self.assertEqual(m['sonador_deferred_source_up{outcome="failed",source="storage"}'], 0)

	def test_a_database_failure_is_a_failure(self):
		def query(sql, params):
			raise RuntimeError('password authentication failed')
		m = self.collect(query=query)
		self.assertEqual(m['sonador_deferred_source_up{outcome="failed",source="database"}'], 0)
		self.assertEqual(m['sonador_deferred_exporter_up'], 0)

	def test_expected_reconciliation_needs_the_database(self):
		m = self.collect(expect=('reconciliation',))
		self.assertEqual(m['sonador_deferred_source_up{outcome="failed",source="database"}'], 0)
		self.assertEqual(m['sonador_deferred_exporter_up'], 0)

	# R2: an open population larger than one answer is not reported as complete

	def test_a_list_at_its_cap_is_incomplete(self):
		jobs = [{'ID': 'n%d' % i, 'State': 'removing', 'CreationTime': '2026-12-03T11:59:00+00:00', 'Holds': []} for i in range(LIST_CAP)]
		guard = dict(ANSWERS['/sonador/deletions/guard'][1], OpenJobs=LIST_CAP + 1)
		m = self.collect(dict(ANSWERS, **{OPEN: (200, jobs), '/sonador/deletions/guard': (200, guard)}))
		self.assertEqual(m['sonador_deferred_source_complete{source="deletion_jobs"}'], 0)
		self.assertEqual(m['sonador_deletion_jobs_open'], LIST_CAP + 1)              # the exact count, from the guard

	def test_an_open_job_the_list_did_not_return_is_counted_and_flagged(self):
		guard = dict(ANSWERS['/sonador/deletions/guard'][1], OpenJobs=3)
		m = self.collect(dict(ANSWERS, **{'/sonador/deletions/guard': (200, guard)}))
		self.assertEqual(m['sonador_deletion_jobs_open'], 3)
		self.assertEqual(m['sonador_deferred_source_complete{source="deletion_jobs"}'], 0)

	def test_the_database_gives_the_oldest_ages_whatever_the_list_holds(self):
		def query(sql, params):
			if 'late_step' in sql:
				return []
			if 'min(created_at)' in sql:
				self.assertEqual(tuple(params['open']), OPEN_STATES)
				return [(datetime.datetime(2026, 11, 3, 12, 0, tzinfo=datetime.timezone.utc), None)]
			return []
		m = self.collect(query=query)
		self.assertEqual(m['sonador_deletion_job_oldest_age_seconds'], 30 * 86400)
		self.assertEqual(m['sonador_deletion_hold_oldest_age_seconds'], 0)
		self.assertEqual(len([k for k in m if k.startswith('sonador_deletion_job_oldest_age_seconds')]), 1)

	# R3: possible late steps stay, each identified, whatever their age

	def test_possible_late_steps_have_no_expiry_and_name_their_job(self):
		m = self.collect()
		self.assertEqual(m['sonador_deletion_late_steps_possible'], 2)            # j1 (open) and j3 (released a month ago)
		self.assertEqual(m['sonador_deletion_late_step_possible{deletion_job="j3",epoch="old",job_state="purged",placed_at="2026-11-01T01:00:00+00:00"}'], 1)
		self.assertEqual(m['sonador_deferred_source_complete{source="late_steps"}'], 1)

	def test_late_steps_without_the_database_are_incomplete_past_the_cap(self):
		closed = [{'ID': 'c%d' % i, 'State': 'purged', 'Holds': []} for i in range(LIST_CAP)]
		m = self.collect(dict(ANSWERS, **{CLOSED: (200, closed)}))
		self.assertEqual(m['sonador_deferred_source_complete{source="late_steps"}'], 0)

	def test_late_steps_from_the_database(self):
		rows = [('j9', 'purged', 'e9', datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc))]
		m = self.collect(query=lambda sql, p: rows if 'late_step' in sql else [(None, None)] if 'min(' in sql else [])
		self.assertEqual(m['sonador_deletion_late_steps_possible'], 1)
		self.assertIn('sonador_deletion_late_step_possible{deletion_job="j9",epoch="e9",job_state="purged",placed_at="2026-01-01 00:00:00+00:00"}', m)

	# R5: no grant yet is not a zero gap

	def test_a_queue_that_has_never_had_a_grant(self):
		status = dict(ANSWERS['/s3/deferred-delete/status'][1], LastGrantAt=None, PacingBootstrapped=False)
		m = self.collect(dict(ANSWERS, **{'/s3/deferred-delete/status': (200, status)}))
		self.assertEqual(m['s3_deferred_delete_granted'], 0)
		self.assertNotIn('s3_deferred_delete_seconds_since_grant', m)
		self.assertEqual(m['s3_deferred_delete_pacing_bootstrapped'], 0)

	def test_reconciliation_reports_from_the_database(self):
		m = self.collect(query=lambda sql, p: [('stopped', 'storage-identity', 1), ('finished', '', 3)] if 'reconcile' in sql else
			[(None, None)] if 'min(' in sql else [])
		self.assertEqual(m['sonador_reconcile_runs{reason="storage-identity",state="stopped"}'], 1)


class HttpAdapterTests(unittest.TestCase):
	'''	The adapter the exporter uses, against a local HTTP server: the classification depends on the
		body of an error answer reaching the collector
	'''
	ROUTES = {}

	@classmethod
	def setUpClass(cls):
		routes = cls.ROUTES

		class Handler(BaseHTTPRequestHandler):
			def do_GET(self):
				status, body = routes.get(self.path, (404, b''))
				self.send_response(status)
				self.send_header('Content-Type', 'application/json')
				self.end_headers()
				self.wfile.write(body)

			def log_message(self, *args):
				pass

		cls.server = HTTPServer(('127.0.0.1', 0), Handler)
		threading.Thread(target=cls.server.serve_forever, daemon=True).start()
		cls.base = 'http://127.0.0.1:%d' % cls.server.server_port

	@classmethod
	def tearDownClass(cls):
		cls.server.shutdown()

	def serve(self, queue):
		self.ROUTES.clear()
		for path, (status, body) in ANSWERS.items():
			if path not in ('/probe', '/s3/deferred-delete/status'):
				self.ROUTES[path] = (status, json.dumps(body).encode())
		self.ROUTES['/s3/deferred-delete/status'] = queue
		return metrics(Collector(http_fetch(self.base, 'token'), {}, 'pacs-1').collect(NOW))

	def test_a_refusal_404_through_the_adapter_is_a_failure(self):
		m = self.serve((404, json.dumps({'Reason': 'not-active', 'Message': 'refused'}).encode()))
		self.assertEqual(m['sonador_deferred_source_up{outcome="failed",source="queue"}'], 0)
		self.assertEqual(m['sonador_deferred_exporter_up'], 0)

	def test_an_unregistered_route_through_the_adapter_is_absent(self):
		for body in (b'', b'not json', json.dumps({'Message': 'Unknown resource'}).encode()):
			m = self.serve((404, body))
			self.assertEqual(m['sonador_deferred_source_up{outcome="absent",source="queue"}'], 1, body)
			self.assertEqual(m['sonador_deferred_exporter_up'], 1, body)

	def test_a_denied_route_through_the_adapter_is_a_failure(self):
		m = self.serve((403, json.dumps({'Message': 'forbidden'}).encode()))
		self.assertEqual(m['sonador_deferred_source_up{outcome="failed",source="queue"}'], 0)

	def test_the_adapter_reads_a_success(self):
		m = self.serve((200, json.dumps(ANSWERS['/s3/deferred-delete/status'][1]).encode()))
		self.assertEqual(m['s3_deferred_delete_queue_length'], 12)
		self.assertEqual(m['sonador_deferred_exporter_up'], 1)


if __name__ == '__main__':
	unittest.main()
