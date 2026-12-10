#!/usr/bin/env python3
'''	Render an example configuration of deferred resource deletion: the reference configuration with one
	or more example fragments merged into it, written as one strict JSON file.

	    config/orthanc/examples/render.py config/orthanc/config.web-auth.json \
	        config/orthanc/examples/deletion-jobs.orthanc-s3.json > /tmp/orthanc.json

	A fragment is merged key by key into the sections it names. A key set to null in a fragment removes
	that key (so an example for another storage plugin removes the `S3` section). Keys starting with `_`
	are explanations and are dropped.
'''
import json, sys


def merge(base, fragment):
	for key, value in fragment.items():
		if key.startswith('_'):
			continue
		if value is None:
			base.pop(key, None)
		elif isinstance(value, dict) and isinstance(base.get(key), dict):
			merge(base[key], value)
		else:
			base[key] = strip(value)
	return base


def strip(value):
	if isinstance(value, dict):
		return {k: strip(v) for k, v in value.items() if not k.startswith('_')}
	return value


def main(argv):
	if len(argv) < 3:
		sys.stderr.write(__doc__)
		return 2
	config = json.load(open(argv[1]))
	for path in argv[2:]:
		merge(config, json.load(open(path)))
	json.dump(config, sys.stdout, indent=2)
	sys.stdout.write('\n')
	return 0


if __name__ == '__main__':
	sys.exit(main(sys.argv))
