#!/usr/bin/env python3
'''	Read-only checks of one imaging server before a part of deferred resource deletion is enabled
	(oak-tree/medical-imaging/imaging-development-env#109). Every request is a GET. It answers the
	questions that can be asked of the server; the questions about the bucket's permissions and
	whether it serves one Orthanc database are listed for the operator to confirm (see
	config/orthanc/deferred-deletion.md, "Deployment checks").

	    check-deferred-deletion.py --orthanc-url https://orthanc.example --token-file token.txt \\
	        [--expect deletion-jobs,reconciliation,queued-removal]

	`--expect` names the parts to be enabled (default: deletion-jobs). Their routes must answer, so run
	it at the preflight step of the rollout, once the sections are configured with Enable false (or,
	for queued object removal, once the orthanc-s3 build that has it is running with deferred_delete
	false). A part that is not expected may be absent (SKIP). NEXT marks a step of activation.

	The credential must be an administrator attached to the imaging server. Exit status: 0 when every
	check passes, 1 when one fails, 2 when the server cannot be asked.
'''
import argparse, json, sys, urllib.error, urllib.request


def version_at_least(text, minimum):
	parts = []
	for p in str(text or '').split('.'):
		digits = ''.join(ch for ch in p if ch.isdigit())
		parts.append(int(digits) if digits else 0)
	return tuple(parts + [0] * 3)[:3] >= minimum


def absent(status, body):
	return status == 404 and not (isinstance(body, dict) and body.get('Reason'))


PARTS = ('deletion-jobs', 'queued-removal', 'reconciliation')


def run(fetch, expect=('deletion-jobs',)):
	'''	@input fetch (callable): path -> (status, JSON or None)
		@input expect (iterable): the parts to be enabled; their routes must answer. A part that is not
			expected may be absent.
		@returns list of (check, passed, detail); passed is None for a check the operator confirms,
			'skip' for a part that is absent and not expected, and 'next' for a step that belongs to activation
	'''
	expect = set(expect)
	sonador = bool(expect & {'deletion-jobs', 'reconciliation'})
	results = []
	status, system = fetch('/system')
	if status != 200:
		raise RuntimeError('GET /system answered %s' % status)
	results.append(('Orthanc 1.13.0 or later', version_at_least(system.get('Version'), (1, 13, 0)), system.get('Version')))
	status, plugins = fetch('/plugins')
	index, detail = None, 'GET /plugins answered %s' % status
	if status == 200:
		detail = 'not loaded'
		if 'postgresql-index' in (plugins or []):
			status, info = fetch('/plugins/postgresql-index')
			index = (info or {}).get('Version') if status == 200 else None
			detail = index or 'GET /plugins/postgresql-index answered %s' % status
	results.append(('PostgreSQL index plugin 10.0 or later', version_at_least(index, (10, 0, 0)) if index else False, detail))

	status, storage = fetch('/sonador/storage')
	if status == 200 and storage is not None:
		results.append(('Storage provider active on this instance', bool(storage.get('Active')), storage.get('Reason') or storage.get('StoragePlugin')))
		results.append(('Every instance active with one storage identity', bool(storage.get('Agreed')),
			'%d instance(s), identity %s' % (len(storage.get('Instances') or []), storage.get('Identity'))))
		results.append(('Provider pacing intervals agree', bool(storage.get('IntervalsAgree', True)), storage.get('EffectiveThrottleMs')))
		results.append(('Retention state of the store is known', (storage.get('Retention') or {}).get('Kind') not in (None, 'unknown'),
			json.dumps(storage.get('Retention'))))
		modes = {i.get('Hostname'): i for i in (storage.get('Instances') or [])}
		results.append(('Instances registered', bool(modes), ', '.join(sorted(h for h in modes if h)) or 'none'))
	elif absent(status, storage) and not sonador:
		results.append(('Storage provider', 'skip', 'Sonador sections not configured; not needed for queued object removal alone'))
	elif absent(status, storage):
		results.append(('Storage provider', False, 'route absent: add the Sonador sections with Enable false first (the preflight of the rollout)'))
	else:
		results.append(('Storage provider status readable', False, 'GET /sonador/storage answered %s' % status))

	status, guard = fetch('/sonador/deletions/guard')
	if status == 200 and guard is not None:
		results.append(('Guard installed in the index (migration 9e4c1b7a3d58)', bool(guard.get('Installed')) and guard.get('Version') == 1,
			guard.get('Reason') or 'version %s' % guard.get('Version')))
		results.append(('Index verified for the guard', bool(guard.get('IndexVerified')), json.dumps(guard.get('IndexSchema'))))
	elif absent(status, guard) and 'deletion-jobs' not in expect:
		results.append(('Guard', 'skip', 'deletion jobs not expected'))
	else:
		results.append(('Guard state readable', False, 'GET /sonador/deletions/guard answered %s' % status))

	status, queue = fetch('/s3/deferred-delete/status')
	if status == 200 and queue is not None:
		paced = (queue.get('IntervalMs') or 0) > 0
		if not paced:
			results.append(('Queued object removal: pacing', True, 'unpaced: no token needed'))
		elif not queue.get('PacingBootstrapped'):
			results.append(('Queued object removal: pacing token', 'next',
				'not created yet; create it once after deferred_delete is true on every instance (activation of queued object removal)'))
		else:
			results.append(('Queued object removal: recovery permit present', bool(queue.get('RecoveryPermit')), 'paced, token created'))
		results.append(('Queued object removal: no failed keys', not queue.get('Failed'), '%s failed' % (queue.get('Failed') or 0)))
	elif absent(status, queue) and 'queued-removal' not in expect:
		results.append(('Queued object removal', 'skip', 'not installed and not expected'))
	elif absent(status, queue):
		results.append(('Queued object removal', False, 'route absent: the orthanc-s3 build lacks queued object removal'))
	else:
		results.append(('Queued object removal status readable', False, 'GET /s3/deferred-delete/status answered %s' % status))

	confirm = ['PostgreSQL.TransactionMode is ReadCommitted on every instance, and Orthanc and the plugin connect as the owner of the index tables']
	if sonador:
		confirm += ['The bucket serves one Orthanc database (reconciliation removes every unreferenced object)',
			'The storage credential may list the bucket, read object state, delete objects and read its versioning state',
			'The cache tables of the plugin carry the parent indexes (migration e4b7d1a9c3f5), and CORS allows the deferred routes where a browser calls them']
	if 'deletion-jobs' in expect:
		confirm.append('The figures of check V-21 are recorded for this backend (one-instance removal time, and the serving instance during a call)')
	if 'queued-removal' in expect:
		confirm.append('Queued object removal: the bucket has never been versioned, and the credential may delete objects')
	results += [(text, None, 'confirm') for text in confirm]
	return results


def http_fetch(base, token):
	def fetch(path):
		req = urllib.request.Request(base.rstrip('/') + path, headers={'Authorization': 'api-token %s' % token})
		try:
			with urllib.request.urlopen(req, timeout=30) as r:
				data = r.read()
				return r.status, json.loads(data) if data.strip() else None
		except urllib.error.HTTPError as err:
			try:
				return err.code, json.loads(err.read() or b'null')
			except ValueError:
				return err.code, None
	return fetch


def main(argv=None):
	parser = argparse.ArgumentParser(description='Read-only checks before enabling deferred resource deletion')
	parser.add_argument('--orthanc-url', required=True)
	parser.add_argument('--token-file', required=True)
	parser.add_argument('--expect', default='deletion-jobs', help='Parts to be enabled, comma separated: %s' % ', '.join(PARTS))
	args = parser.parse_args(argv)
	expect = [p for p in args.expect.split(',') if p]
	if [p for p in expect if p not in PARTS]:
		parser.error('unknown part in --expect: %s' % args.expect)
	try:
		results = run(http_fetch(args.orthanc_url, open(args.token_file).read().strip()), expect=expect)
	except Exception as err:
		print('The server could not be asked: %s' % err)
		return 2
	failed = False
	for check, passed, detail in results:
		mark = {None: 'CONFIRM', 'skip': 'SKIP', 'next': 'NEXT'}.get(passed) if passed in (None, 'skip', 'next') else ('PASS' if passed else 'FAIL')
		failed = failed or passed is False
		print('%-8s %s%s' % (mark, check, (' (%s)' % detail) if detail not in (None, 'confirm') else ''))
	return 1 if failed else 0


if __name__ == '__main__':
	sys.exit(main())
