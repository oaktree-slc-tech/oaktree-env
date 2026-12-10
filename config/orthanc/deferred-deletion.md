# Deferred Resource Deletion: Configuration and Rollout

This page provides a runbook for enabling optional features of the Sonador/Orthanc storage plugin.
It cover configuration, rollout, monitoring, and how to disable the features after they have been
running in production.

* **Deletion jobs** allow for a server to delete resources in the background, allowing for 
  servers to better manage studies comprised of many DICOM instances
* **Storage reconciliation** helps to identify and manage orphaned files. It reports objects in the 
  store that the Orthanc index no longer knows, and removes them when an administrator confirms.
* **Queued object removal** allows for the Orthanc S3 plugin to more efficiently process file
  deletion. _Part of the `orthanc-s3` storage plugin only._

Deletion jobs and reconciliation are configured together and share a rollout. Queued object removal
is separate: it can be rolled out before, after or without the other two.

Refer to the project documentation for additional detail about the features behave:

* [Deferred Resource Deletion and Storage Reconciliation](https://code.oak-tree.tech/oak-tree/medical-imaging/imaging-development-env/-/wikis/dev.orthanc-plugin.deferred-deletion)
* [Queued Object Removal (orthanc-s3)](https://code.oak-tree.tech/oak-tree/medical-imaging/imaging-development-env/-/wikis/dev.orthanc-plugin.deferred-deletion.queued-removal)

| To | Go to |
| --- | --- |
| See what must be true before any rollout | [Before you start](#before-you-start) |
| Find the configuration files and fragments | [Configuration files](#configuration-files) |
| Check a deployment before enabling a feature | [Deployment checks](#deployment-checks) |
| Roll a feature out | [Rollout](#rollout) |
| Turn a feature off | [Disabling a feature](#disabling-a-feature) |
| Fix a pacing token problem | [Pacing token problems](#pacing-token-problems) |
| Change the bucket, root path or endpoint | [Changing the store](#changing-the-store) |
| Upgrade the index plugin, restore a database, or repair the guard | [The guard](#the-guard) |
| Change the hold release time | [Hold release time](#hold-release-time) |
| Install monitoring, or respond to an alert | [Monitoring and alerts](#monitoring-and-alerts) |
| Understand what limits requests to the store | [Load on the store](#load-on-the-store) |



## Terms

| Term | Meaning |
| --- | --- |
| **Orthanc process** | One running Orthanc server. The check script, the alert texts and the API field `Instances` call it an "instance" |
| **Deployment** | All the Orthanc processes of one imaging server, sharing one database and one object store bucket |
| **Live** | An Orthanc process is live while it keeps renewing its heartbeat in the database |
| **Foreground** | The requests that users and applications wait on, as opposed to background deletion |
| **Instance** | A DICOM instance. Running servers are referred to as "Deployments". |
| **Index** | Orthanc's own tables in its PostgreSQL database |
| **Store** | The bucket or container that the storage plugin writes objects to, together with the settings that locate and name objects in it (see [Changing the store](#changing-the-store)) |
| **Worker** | The part of the Sonador plugin, in one Orthanc process, that carries out deletion jobs and reconciliation reports |
| **Step** | One call in which a worker asks Orthanc to delete a few DICOM instances of a job |
| **Open job** | A deletion job that has not finished: any state except `purged`, `cancelled` and `superseded` |
| **Storage provider** | The part of the Sonador plugin that talks to the store directly, to check and remove objects. It is *active* when its configuration is supported and it finds the index's objects in the store |
| **Storage identity** | The plugin's fingerprint of a store's configuration. `Agreed` on `GET /sonador/storage` is true when every live process is active with the same one |
| **Database guard** | Two triggers on the Orthanc index that refuse uploads into a resource that is being deleted |
| **Quiescent** | The state in which no deletion job can be accepted or processed and no hold is outstanding. See [Reaching quiescence](#reaching-quiescence) |
| **Takeover hold** | A marker that keeps a resource refusing uploads after one worker takes a deletion job over from another |
| **Drain** | The background thread of `orthanc-s3` that removes queued keys from the bucket. A process that runs it is a *draining process* |
| **Pacing token** | In *paced mode*, the token that draining processes pass around so that only one sends a request at a time. *Unpaced mode* uses no token |
| **Recovery permit** | A second record, created with the pacing token, that lets one draining process replace a lost token |
| **Failed set** | Queued keys that could not be removed after the configured number of attempts |
| **Administrator** | A Sonador superuser who is attached to the imaging server |



## Requirements

### Versions and database

| Requirement | Applies to |
| --- | --- |
| Orthanc 1.13.0 or later | All three features |
| PostgreSQL index plugin 10.2, 10.3 or 11.0 | Deletion jobs |
| PostgreSQL index plugin 10.0 or later | Queued object removal |
| An `orthanc-s3` build that has queued object removal (oak-tree/medical-imaging/orthanc-s3#5) | Queued object removal |
| `PostgreSQL.TransactionMode` set to `ReadCommitted` in every Orthanc process | Deletion jobs |
| One database user for Orthanc and the Sonador plugin, owning the Orthanc index tables | Deletion jobs |
| The Sonador plugin's migrations applied (`alembic upgrade head`) | Deletion jobs, reconciliation |

The index plugin releases 10.2, 10.3 and 11.0 are the ones the database guard has been verified on. On
any other release no deferred delete is accepted. The database user matters because only the owner of
a table can enable the guard's triggers.

Among the migrations, revision `9e4c1b7a3d58` creates the guard, disabled, and `6a1f3c9e2d84` creates
the reconciliation tables. In the Compose environment of this repository, the `orthanc-init-db`
service runs `alembic upgrade head` before Orthanc starts. Run the migrations the same way, before the
new image starts, in any other environment.

> **WARNING:** set `TransactionMode` explicitly, as the example fragments do. Once the guard is
> enabled, it refuses every insert and update on the index's resource tables from a transaction that
> is not `ReadCommitted`, for every Orthanc process on that database. The plugin assumes
> `ReadCommitted` when the key is absent, so neither the plugin nor the check script can warn you.

> **IMPORTANT:** a new deployment cannot start from an **empty** database yet. The migrations fail
> on the cache tables that the plugin creates at startup (at revision `e4b7d1a9c3f5`, for example),
> and a database that only the plugin has initialised has the plugin's tables but not the guard's
> function and triggers. A copy of a migrated database's schema does not help either: it lacks the
> Alembic revision, so `alembic upgrade head` tries to create tables that already exist. The defect
> predates these features and belongs to the plugin's migrations. Until it is fixed, these features
> are supported only on a database that was migrated from an existing deployment.

### Configuration Checks

| Confirm | Applies to | How |
| --- | --- | --- |
| `TransactionMode` is `ReadCommitted` everywhere, and Orthanc and the plugin connect as the owner of the index tables | Deletion jobs | Read each process's configuration and the ownership of `resources` and `attachedfiles` |
| The bucket or container serves exactly one Orthanc database | Reconciliation | The deployment's storage inventory |
| The storage credential has the permissions listed below | All three | The credential's policy |
| The bucket has never been versioned | Queued object removal | For S3, `aws s3api get-bucket-versioning --bucket <bucket>` prints nothing |
| The migrations are applied | Deletion jobs, reconciliation | `alembic current` shows the head revision |
| The proxy's CORS rules allow deferred deletes | Deletion jobs called from a browser on another origin | See the CORS requirements below |
| The foreground timing is recorded | Deletion jobs | [Foreground timing for deletion jobs](#foreground-timing-for-deletion-jobs) |

**IMPORANT**: one database must be associated with one bucket. Reconciliation removes every object the index does not
reference. Objects written by a second database appear as orphans to the plugin. _This mirrors best practice for 
Orthanc deployments._

**IMPORTANT**: Applications which run from other origins need to have additional configuration applied
to allow for the header `Prefer: respond-async` to be received by Orthanc.

* allow `Prefer` in `Access-Control-Allow-Headers`, so the browser can send the request;
* send the CORS headers on every status, including `202` and errors, so the browser can read the
  result. In nginx this is `add_header ... always`, as in `config/nginx/default.conf`.

Without this configuration, the viewer cannot tell whether a removal was accepted. It reports that the answer
could not be read, and does not retry. The proxy must be updated  before deploying a viewer that sends the header.

The storage credential needs these permissions:

| Store | Permissions |
| --- | --- |
| S3, through `orthanc-s3` or the Orthanc Team plugin | `s3:ListBucket`, `s3:GetObject`, `s3:DeleteObject`, `s3:GetBucketVersioning` |
| Azure Blob Storage | List blobs, read blob properties, delete blobs, and read the service's delete-retention properties |
| Google Cloud Storage | `storage.objects.list`, `storage.objects.get`, `storage.objects.delete`, `storage.buckets.get` |

### Foreground timing for deletion jobs
Skip this where queued object removal will be used with deletion jobs.

Without queued object removal, each step of a deletion job asks Orthanc to delete a few DICOM
instances, and Orthanc removes their objects from the store inside that call. While the call runs,
the Sonador plugin's other requests in that Orthanc process wait.

Measure and record three figures for the deployment's store:

1. **Normal delete time.** How long it takes to delete one DICOM instance while the store responds
   normally. For example, time `DELETE /instances/{id}` for a test instance.
2. **Foreground effect.** What the serving Orthanc process does during that call. For example, time a
   read request such as `/dicom-web/studies?limit=1` while the delete runs.
3. **Worst-case delete time.** The longest a delete call for one DICOM instance can last when the
   store does not respond. Work it out from the storage plugin's connect timeout, request timeout and
   retries. Where the storage section does not set them, the plugin's defaults apply.

Compare the figures with the foreground limit agreed for the deployment, which is
`max_foreground_seconds` in the exporter's [`--limits` file](#the-exporter). The team that agreed that
limit also decides whether the worst-case delete time is acceptable. Then choose an arrangement, and
record the choice with its figures:

| The figures show | Arrangement |
| --- | --- |
| The normal delete time is within the limit, and the worst case is accepted | Deletion jobs in the Orthanc processes that serve users |
| Anything else, on an Orthanc Team plugin | A dedicated worker process: `Worker` set to `inprocess` there and to `none` in the serving processes |
| Anything else, on `orthanc-s3` | The dedicated worker process, or queued object removal together with deletion jobs |

The check script reminds you of this evidence with a `CONFIRM` line that calls it *check V-21*.



## Configuration files

### Reference Configuration
`config.web-auth.json` is the default configuration.

An imaging server that runs the reference configuration deletes synchronously.
The file sets the queued object removal keys of the `S3` section, with
queuing off:

| Key | Value | Meaning |
| --- | --- | --- |
| `deferred_delete` | `false` | When true, removals are queued instead of being made inside the delete request |
| `deferred_delete_drain` | `true` | When true, this Orthanc process drains the queue |
| `deferred_delete_batch_size` | 1000 | Keys per `DeleteObjects` request (at most 1000) |
| `deferred_delete_throttle_ms` | 1000 | Minimum time between `DeleteObjects` requests; `0` selects unpaced mode |
| `deferred_delete_max_attempts` | 10 | Attempts to remove a key before it is moved to the failed set |
| `deferred_delete_request_timeout` | 30 | Seconds allowed for one whole `DeleteObjects` request |
| `deferred_delete_pacing_recovery` | not set | Seconds before a lost pacing token is replaced. Unset, it is 66 with the values above |

> **WARNING:** do not add `deferred_delete_pacing_recovery` to the `S3` section of a deployment that
> uses deletion jobs or reconciliation. The plugin's storage provider does not know that key and
> becomes inactive (`unknown-option`), which refuses every deferred delete and every reconciliation
> request.

On a deployment that uses queued object removal alone, the key may be set. In paced mode its value
must exceed the request timeout plus the throttle interval plus 4 seconds, or Orthanc refuses to
start.

The reference configuration does **not** set the `Sonador.DeferredDelete` and `Sonador.Storage`
sections. Add them only to a deployment that is being enabled, from the fragments below. Either
section starts background work in the plugin, even with `Enable` false:

* The Orthanc process registers itself and keeps a heartbeat.
* The storage provider checks itself against the store every `SelfCheckSeconds`.
* The job, storage and reconciliation routes are served.
* Reconciliation reports are processed where `Worker` is `inprocess`.

### Example configuraiton fragments

* The `examples/` directory holds multiple sample configurations.
* The `examples/render.py` script merges one or more fragments into a valid configuration.

```bash
python3 config/orthanc/examples/render.py \
    config/orthanc/config.web-auth.json \
    config/orthanc/examples/deletion-jobs.orthanc-s3.json > /path/to/orthanc.json
```

In a fragment, a key set to `null` removes that key from the result. Keys with an underscore prefix (`_`) are
are comment keys and will be ignored when combining fagments with `render.py`.

| Fragment | Enables | Storage plugin |
| --- | --- | --- |
| `deletion-jobs.orthanc-s3.json` | Deletion jobs and reconciliation | `orthanc-s3` |
| `queued-removal.orthanc-s3.json` | Queued object removal | `orthanc-s3` |
| `deletion-jobs.aws-s3.json` | Deletion jobs and reconciliation | Orthanc Team AWS S3 |
| `deletion-jobs.azure-blob.json` | Deletion jobs and reconciliation | Orthanc Team Azure Blob Storage |
| `deletion-jobs.google-cloud.json` | Deletion jobs and reconciliation | Orthanc Team Google Cloud Storage |

To use deletion jobs and queued object removal together on `orthanc-s3`, pass both `orthanc-s3`
fragments to `render.py` in one command.

The `Sonador.DeferredDelete` and `Sonador.Storage` values in the fragments are the defaults, except
that `Enable` is `true`. The platform page explains each key under "Enabling and configuration".

The three Orthanc Team fragments each need three more things:

1. Start the container with the storage plugin enabled: `AWS_S3_STORAGE_PLUGIN_ENABLED=true`,
   `AZURE_BLOB_STORAGE_PLUGIN_ENABLED=true` or `GOOGLE_CLOUD_STORAGE_PLUGIN_ENABLED=true`.
2. Add every other plugin the deployment enables to the fragment's `Plugins` list. The fragments name
   each plugin because loading the whole directory `/usr/share/orthanc/plugins` would also load the
   `orthanc-s3` library, which refuses to start without the `S3` section that these fragments remove.
   They remove it because only one storage section may be present.
3. Use an image that has the store's Python SDK, which the storage provider needs. The default
   `oaktreetech/orthanc-sonador` image installs the S3 SDK. The Azure and Google SDKs are installed
   by `Dockerfile.gcp` of oak-tree/medical-imaging/orthanc-sonador.

If the storage provider reports itself inactive after rendering, its `Reason` on `GET /sonador/storage`
names the cause. The usual ones are a storage plugin that is not loaded, a missing SDK, no storage
section or more than one, a key the provider does not know, `HybridMode` other than `Disabled`, and
`MigrationFromFileSystemEnabled`. The platform page lists them all under "When the provider is
active".



## Deployment checks
`check-deferred-deletion.py` reads an imaging server and reports whether it is ready for a feature. It
sends only `GET` requests. Run it during the preflight of each rollout, with an administrator's token:

```bash
python3 config/orthanc/check-deferred-deletion.py \
    --orthanc-url https://imaging.example.org \
    --token-file /path/to/token \
    --expect deletion-jobs,reconciliation
```

`--expect` takes a comma-separated list of `deletion-jobs`, `reconciliation` and `queued-removal`, and
defaults to `deletion-jobs`. Name the features you are about to enable.

The script checks:

* the Orthanc and index plugin versions
* the storage provider, and whether every Orthanc process is active with the same store
* the guard
* for queued object removal, the pacing token and the failed keys

Each line of output starts with a mark:

| Mark | Meaning | What to do |
| --- | --- | --- |
| `PASS` | The check passed | Nothing |
| `FAIL` | The check failed, a route is denied or failing, or a route of an expected feature is absent | Fix it before activation. The text in parentheses gives the cause |
| `SKIP` | A feature that is not expected is absent | Nothing |
| `NEXT` | A step that belongs to activation, such as creating the pacing token | Do it during activation |
| `CONFIRM` | A check only the operator can make | Confirm it (see [What only the operator can confirm](#what-only-the-operator-can-confirm)) |

For example, at the preflight of deletion jobs:

```
PASS     Orthanc 1.13.0 or later (1.13.0)
PASS     PostgreSQL index plugin 10.0 or later (10.3)
PASS     Storage provider active on this instance (orthanc-s3)
PASS     Every instance active with one storage identity (2 instance(s), identity 5f0c...)
PASS     Provider pacing intervals agree (200)
PASS     Retention state of the store is known ({"Kind": "none", "Seconds": null})
PASS     Instances registered (orthanc-a, orthanc-b)
PASS     Guard installed in the index (migration 9e4c1b7a3d58) (disabled)
PASS     Index verified for the guard ([6, 10])
SKIP     Queued object removal (not installed and not expected)
CONFIRM  PostgreSQL.TransactionMode is ReadCommitted on every instance, and ...
```

A `PASS` on the index plugin line does not show that deletion jobs are supported, because that line
passes from release 10.0. For deletion jobs, read the line `Index verified for the guard`.

The exit status is 0 when no check failed, 1 when one failed, and 2 when the server could not be
reached.



## Rollout
Every rollout has three stages: a baseline upgrade that changes no behaviour, a preflight with the
feature configured but off, and activation. Do the baseline once. Then roll out deletion jobs with
reconciliation, reconciliation alone, queued object removal, or a combination.

### Baseline upgrade
1. Confirm the requirements under [Versions and database](#versions-and-database), and the rows of
   [What only the operator can confirm](#what-only-the-operator-can-confirm) that apply to the
   features you will enable.
2. Run the Sonador plugin's migrations (`alembic upgrade head`) against the deployment's database.
3. Upgrade every Orthanc process to an `oaktreetech/orthanc-sonador` image that includes the
   features, keeping the reference configuration.

Deletes still run synchronously after this stage. The job, storage and reconciliation routes do not
exist yet, because they appear only with the Sonador sections. On an `orthanc-s3` build that has
queued object removal, the `/s3/deferred-delete` routes are already served and nothing is queued.

### Rolling out deletion jobs and reconciliation

**Preflight**

1. Render the fragment for the deployment's storage plugin, and change `Sonador.DeferredDelete.Enable`
   to `false` in the result.
2. Give every Orthanc process that configuration and restart it.

   Each process now registers itself, checks its storage provider against the store, and serves
   `GET /sonador/storage`, `GET /sonador/deletions` and `GET /sonador/deletions/guard`. Its log reads
   `enable=False`. No deletion job is accepted or processed in this state: a delete that asks to be
   deferred is carried out synchronously.
3. Read `GET /sonador/storage` and confirm that `Instances` lists every Orthanc process. A process
   still on an earlier version does not register and is missing from the list.
4. Run the check script with `--expect deletion-jobs,reconciliation`. No line may be `FAIL`.
5. Record the evidence described under
   [Foreground timing for deletion jobs](#foreground-timing-for-deletion-jobs).
6. [Install monitoring](#installing-monitoring) with `--expect deletion-jobs,reconciliation` and
   `--database-url`. Monitoring has to be in place before the feature handles production deletes.
7. Tell the teams that send to the imaging server what changes for them. Once the feature is active,
   uploads into a resource that is being deleted are refused:

   | Sender | Sees |
   | --- | --- |
   | C-STORE | An immediate refusal with status `0xA700` |
   | REST upload | `503` with a database error that does not name the cause, after the index plugin's retries |
   | STOW-RS | A failed instance in the response, after the same retries |

   The retries took about 6 seconds in a local test with the default of 10 `MaximumConnectionRetries`.
   An upload that is still retrying when the job finishes can succeed.

**Activation**

> **WARNING:** activation enables the database guard for every Orthanc process on the database.
> Before step 8, confirm once more that each of them uses `ReadCommitted`. A process in another mode
> has its uploads refused from that moment.

8. Set `Enable` to `true` in every Orthanc process and restart them. The first process that starts
   enables the guard.

   While processes restart, a deferred delete can be refused with `503 not-active`, for example when
   the live processes run different plugin versions, when one has an inactive storage provider, or
   when none runs the worker yet. A process that still has `Enable` false deletes synchronously.
9. Confirm the result:

   | Route | Expect | If not |
   | --- | --- | --- |
   | `GET /sonador/storage` | `Active: true` and `Agreed: true` | `Active` false: read `Reason`. `Agreed` false: compare `Identity`, `Active` and `Reason` of each entry in `Instances` |
   | `GET /sonador/deletions/guard` | `Installed: true`, `Enabled: true`, `IndexVerified: true` | See [Repairing the guard](#repairing-the-guard). `IndexVerified` false means the index plugin release is not supported |

10. Run the functional tests of oak-tree/medical-imaging/sonador-ftests against the deployment:

    ```bash
    python ftests.py -T tests.tests_deferred_deletion
    ```

    The tests upload and delete their own test studies. One of them changes the hold release time and
    restores it. Do not set `SONADOR_FTESTS_RECONCILE_DISPOSABLE` for a production store, because that
    case removes every reconciliation candidate. Do not run that repository's load and fault tests
    either: they change the deployment and are for disposable ones only.

    Every test should pass or be skipped. If one fails, back out and investigate before activating
    again.

To back out, follow [Disabling deletion jobs](#disabling-deletion-jobs).

### Rolling out reconciliation alone
Reconciliation works with `Enable` left at `false`, so this rollout has no activation stage.

1. Render the fragment for the deployment's storage plugin, and change `Sonador.DeferredDelete.Enable`
   to `false` in the result.
2. Give every Orthanc process that configuration and restart it.
3. Read `GET /sonador/storage` and confirm that `Instances` lists every Orthanc process, with
   `Active: true` and `Agreed: true`. If `Active` is false, read `Reason`. If `Agreed` is false,
   compare `Identity`, `Active` and `Reason` of each entry in `Instances`.
4. Run the check script with `--expect reconciliation`. No line may be `FAIL`, with one exception:
   `Index verified for the guard` matters only for deletion jobs. If that line is the only `FAIL`,
   continue, although the script still exits with status 1.
5. [Install monitoring](#installing-monitoring) with `--expect reconciliation` and `--database-url`.

Reports are then processed by every Orthanc process whose `Worker` is `inprocess`. A report lists the
store as soon as an administrator requests it, and removes nothing until the administrator confirms
the removal.

To back out, follow [Disabling reconciliation](#disabling-reconciliation).

### Rolling out queued object removal
This feature needs no Sonador section.

**Preflight**

1. Run every Orthanc process on an `orthanc-s3` build that has queued object removal, with the
   reference keys (`deferred_delete` false). `GET /s3/deferred-delete/status` is served, and removals
   stay inside the delete request.
2. Choose paced or unpaced mode. In paced mode, `deferred_delete_throttle_ms` is above 0 and must have
   the same value in every draining process (every process whose `deferred_delete_drain` is true). In
   unpaced mode it is `0`, and nothing limits the deployment's `DeleteObjects` requests.
3. Confirm that the bucket has never been versioned (see
   [What only the operator can confirm](#what-only-the-operator-can-confirm)). The plugin does not
   test this until `deferred_delete` is true. Orthanc then refuses to start if versioning is enabled,
   suspended or unreadable.
4. Run the check script with `--expect queued-removal`. No line may be `FAIL`. The pacing token is
   reported as `NEXT`, because it is created during activation.
5. [Install monitoring](#installing-monitoring) with `--expect queued-removal`. Monitoring has to be
   in place before the feature handles production deletes.

**Activation**

6. Set `deferred_delete` to `true` in every Orthanc process (the `queued-removal.orthanc-s3.json`
   fragment does this) and restart them.
7. In paced mode only, create the pacing token once for the deployment:

   ```
   POST /s3/deferred-delete/pacing/bootstrap
   {}
   ```

   Nothing drains until the token exists.
8. Read `GET /s3/deferred-delete/status`. In paced mode, expect `PacingBootstrapped: true`. If it is
   false, repeat step 7 and see [Pacing token problems](#pacing-token-problems). In either mode,
   delete a test study and expect `QueueLength: 0` shortly afterwards. If it stays above 0, read
   `LastRequestError` on the same route.

To back out, follow [Disabling queued object removal](#disabling-queued-object-removal).



## Disabling a feature

### Disabling deletion jobs
This procedure reuses the steps of [Reaching quiescence](#reaching-quiescence) and adds a wait
between them.

1. **Stop admission.** Follow steps 1 and 2 of Reaching quiescence. New deferred deletes are then
   refused, and the workers keep processing open jobs.
2. **Let the open jobs finish.** Wait until `GET /sonador/deletions/guard` reports `OpenJobs: 0`. A
   job that is paused, `failed-permanent` or in conflict does not finish by waiting: resume it, retry
   it or resolve its conflict. A `failed-retryable` job is retried automatically, after a delay of up
   to an hour. A job that is still
   `accepted` can be cancelled instead, with `POST /sonador/deletions/{id}/cancel`.

   If you skip this wait, each open job keeps its record. Its resource stays hidden and keeps refusing
   uploads until deletion jobs are enabled again and the job finishes.
3. **Turn deletion jobs off.** Follow steps 3 to 5 of Reaching quiescence.
4. **Optionally, turn the guard off** with `POST /sonador/deletions/guard/disable`. The call is
   refused while the guard is still needed.

Once deletion jobs are off, a single delete that asks to be deferred is carried out synchronously, and
a bulk delete is passed to Orthanc unchanged.

For a resource whose job was left open, a single delete is refused with `409 open-job`, but a bulk
delete that names it is not refused. While a job in `accepted`, `removing` or `removed` waits, the
alert `SonadorDeferredWorkWaitingForStore` fires.

To enable deletion jobs again, follow [Resuming](#resuming). Reconciliation keeps working with
deletion jobs off.

### Disabling reconciliation
Reconciliation has no switch of its own. It stops when the `Sonador.DeferredDelete` and
`Sonador.Storage` sections are removed, which also removes deletion jobs. Setting `Worker` to `none`
in every process is not a way to disable it: reports are still accepted, are never processed, and
block later ones.

> **WARNING:** if deletion jobs were ever enabled on the deployment, complete
> [Disabling deletion jobs](#disabling-deletion-jobs) first, including its optional step 4. The
> sections carry the route that disables the guard. Without them, an enabled guard keeps refusing
> uploads into resources with open jobs, and nothing in the plugin hides those resources or explains
> the refusal. On a deployment that only ever ran reconciliation, the guard was never enabled.

1. Confirm that no reconciliation report is `running` or `removing`. No route lists reports, so use
   one of these:

   * the exporter's `sonador_reconcile_runs` metric, where it runs with `--database-url`. Expect no
     series with `state="running"` or `state="removing"`. If the metric is absent, use the database
   * the plugin's database:

     ```sql
     SELECT id, state FROM sonador_storage_reconcile WHERE state IN ('running', 'removing');
     ```

2. Remove both sections from every Orthanc process and restart them.
3. Stop the exporter, or restart it without `reconciliation` and `deletion-jobs` in `--expect`.

### Disabling queued object removal
1. Set `deferred_delete` to `false` in **every** Orthanc process and restart them. New removals are
   made inside the delete request again. The drain keeps emptying the queue and retrying keys.
2. Wait until `GET /s3/deferred-delete/status` reports `Drained: true`, and the failed set is empty or
   you have accepted what is in it.
3. Set `deferred_delete_drain` to `false` in every Orthanc process and restart them. Records of failed
   keys are kept.

`Drained` describes the whole deployment, as seen by the process that answers. A process that has just
restarted answers `false` until it has watched an empty queue for a little over a minute.

Queued object removal can be switched on or off while deletion jobs are open. Jobs keep their records
and still confirm their objects. With it off, each step of a job waits for the store again, so switch
it off with jobs open only where the
[foreground timing evidence](#foreground-timing-for-deletion-jobs) allows deletion jobs without it.



## Pacing token problems
These apply to queued object removal in paced mode only. The queue page explains the mechanism behind
each.

### Replacing a lost pacing token
A token lost with its holder is replaced automatically after `deferred_delete_pacing_recovery`
seconds. If the token or its recovery permit is lost during that recovery, the status route says so.
Replace both:

```
POST /s3/deferred-delete/pacing/bootstrap
{"Replace": true}
```

### Clearing a displaced holder
A process that was suspended while holding the token is listed in `DisplacedHolders` on the status
route. A suspended process clears itself when its request returns. A process that died stays listed.
After confirming that it is gone, clear its record:

```
POST /s3/deferred-delete/pacing/holders/clear
{"Processes": ["..."]}
```

### Expected error lines
Two lines containing `Unable to acknowledge a queue value` appear in the Orthanc log each time two
draining processes reach for the token together. They need no action.



## Changing the store
A deletion job and a reconciliation report are bound to the store they started on. The plugin
identifies a store by its storage plugin, endpoint (or region or account), bucket or container, root
path, storage structure, storage encryption and the legacy-unknown-files option. Changing any of these
is a change of store.

> **WARNING:** do not decommission a store while a job is bound to it. This release cannot move a job
> to another store. If the job's store can never be configured again, the job waits indefinitely, and
> its resource stays hidden until the job's record is corrected by hand in the database.

### Making the change
1. Confirm that no deletion job is open (`OpenJobs: 0` on `GET /sonador/deletions/guard`) and no
   reconciliation report is `running` or `removing` (step 1 of
   [Disabling reconciliation](#disabling-reconciliation) shows how).
2. Change the configuration of every Orthanc process, and restart them.
3. Confirm `Agreed: true` on `GET /sonador/storage`. If it is false, compare `Identity`, `Active` and
   `Reason` of each entry in `Instances`.

### Recovering a job after a change with work open
A job that was open when the store changed waits with `Waiting: storage-identity`.

1. Give one Orthanc process that runs the worker the earlier configuration and restart it. The job
   continues automatically.
2. When the job has finished, [make the change](#making-the-change) again.

### Recovering a report after a change with work open
A report that was unfinished when the store changed is stopped, with an `Error` that begins with
`storage-identity`.

1. Give every Orthanc process the earlier configuration and restart them.
2. Call `POST /sonador/storage/reconcile/{id}/resume`. The call is refused with
   `409 storage-mismatch` while any live process is configured for another store or has an inactive
   provider, and with `409 run-unfinished` while another report is unfinished.
3. When the report has finished, [make the change](#making-the-change) again.



## The guard
`GET /sonador/deletions/guard` reports the state of the database guard. This section covers the two
operator tasks that involve it: making a change to the index safely, and repairing a guard that is
missing or disabled.

### Changes to the index
These changes can remove, alter or re-create the guard's triggers:

* an upgrade of the PostgreSQL index plugin
* a database restore
* `alembic upgrade head` on a deployment that has deletion jobs configured
* any other DDL on the `resources` or `attachedfiles` tables

Make such a change only while the deployment is **quiescent**, meaning the guard route reports
`Quiescent: true`. Checking the guard after the change is not enough, because a step that a worker
prepared before the change could still run while the guard is missing.

The sequence is always the same: [reach quiescence](#reaching-quiescence), make the change, then
[resume](#resuming). On a deployment that has never had deletion jobs configured, there is nothing to
quiesce.

### Reaching quiescence
`Quiescent` is true when no live Orthanc process has `Enable` true, none runs the deletion worker, no
step is executing, and every takeover hold is released. Setting `Enable` to false is not enough on
its own, because holds can remain, and once the workers have stopped, time no longer releases them.
The procedure therefore deals with the holds while the workers still run.

1. Write down the current `Sonador.DeferredDelete.MaxOpenJobs` of each Orthanc process. It is 100 when
   the key is absent.
2. Set `MaxOpenJobs` to `0` in every Orthanc process and restart them. New deferred deletes are now
   refused with `503 admission-limit`, and the workers keep processing open jobs.
3. Wait until `GET /sonador/deletions/guard` reports `OpenHolds: 0` and `ExecutingSteps: 0`. If either
   stays above 0, see the two cases below.
4. Set `Enable` to `false` in every Orthanc process and restart them.
5. Read `Quiescent` on the guard route. Continue only when it is `true`. If it is false, the fields
   `EnabledOn`, `WorkersRunning`, `ExecutingSteps` and `OpenHolds` on the same route show what remains.

Open jobs may remain after step 5. They keep their records and continue after the resume.

#### A hold that does not clear
Time releases a hold only when its job is `removed`, every object of the job is confirmed, and the
hold is older than the [hold release time](#hold-release-time). A hold on a job that is paused, failed
or in conflict is never released by time. Either bring the job back to work (resume it, retry it or
resolve its conflict), or release the hold by hand:

1. Find the hold's `Epoch` on the job (`GET /sonador/deletions/{id}`). It identifies the former worker.
2. Confirm that the former Orthanc process is gone: it is not listed in `Instances` on
   `GET /sonador/storage`, and its host or container has stopped.
3. Release the hold:

   ```
   POST /sonador/deletions/{id}/release-hold
   {"Epoch": "..."}
   ```

4. Read `OpenHolds` on the guard route again.

The release route also works after `Enable` has been set to false (step 4 of
[Reaching quiescence](#reaching-quiescence)). Confirm first that the former process is gone, as in
step 2 above, and read `Quiescent` again afterwards.

#### `ExecutingSteps` that stays above 0
A step was prepared and has not been reported finished. The worker may still be sending it, for
example to a slow store, or it may have died. Check that the job's worker process is alive and
making progress before treating it as dead. A step left by a dead worker is cleared only by a running
worker, which takes the job over and places a hold. Keep at least one worker running until the count reaches 0,
then deal with the hold as above.

### Resuming
1. Confirm on `GET /sonador/deletions/guard` that the guard is intact: `Installed: true`, `Version: 1`
   and `IndexVerified: true`. If it is not, [repair it](#repairing-the-guard) first.
2. In every Orthanc process, set `Enable` to `true` and restore `MaxOpenJobs` to the value you wrote
   down. Restart them. If `MaxOpenJobs` is left at `0`, every deferred delete is refused with
   `503 admission-limit`.
3. Confirm `Enabled: true` on the guard route, and `Active: true` and `Agreed: true` on
   `GET /sonador/storage`.

### Repairing the guard
Find the row that matches the guard route and `alembic current`, and follow its procedure. A procedure
for one state does not repair another.

| `Installed` | `Version` | `Enabled` | Migration `9e4c1b7a3d58` recorded | Procedure |
| --- | --- | --- | --- | --- |
| true | 1 | false | yes | [Installed but disabled](#installed-but-disabled) |
| false | any | any | no | [Migrations not applied](#migrations-not-applied) |
| false | any | any | yes | [Removed after the migration](#removed-after-the-migration) |
| true | not 1 | any | yes | [Removed after the migration](#removed-after-the-migration) |

#### Installed but disabled
This state needs repair only while the guard is needed, which is when `EnabledOn` lists a process or
`OpenJobs` is above 0. Otherwise a disabled guard needs no repair. Turning deletion jobs off does not
disable the guard. Within the plugin, only the migration, which creates it disabled, and
`POST /sonador/deletions/guard/disable` leave it in this state. A restore or DDL can too.

Restart one Orthanc process that has `Enable` true. It enables the triggers at startup. If it cannot
get its lock within 2 seconds, it logs `Deletion guard could not be enabled, will try again` and
retries every 30 seconds. Then confirm `Enabled: true`.

A process that is already running does not help, because it enabled the guard once and does not check
again.

#### Migrations not applied
`alembic current` shows a revision earlier than `9e4c1b7a3d58`.

1. [Reach quiescence](#reaching-quiescence).
2. Run `alembic upgrade head`.
3. [Resume](#resuming), and confirm `Installed: true`, `Version: 1` and `Enabled: true`.

#### Removed after the migration
`alembic current` is at or after `9e4c1b7a3d58`, but the guard is missing or at another version. An
index plugin upgrade, a restore or DDL on the index removed it.

A restart does not repair this state, because a process can only enable triggers that exist. Nor does
`alembic upgrade head`, because the migration is already recorded. Run the guard's migration again:

1. [Reach quiescence](#reaching-quiescence).
2. Write down the recorded revision that `alembic current` shows. The steps below call it `R`.
3. Remove what is left of the guard, so that the migration can create it whole:

   ```sql
   DROP TRIGGER IF EXISTS sonador_deletion_guard ON resources;
   DROP TRIGGER IF EXISTS sonador_deletion_guard_file ON attachedfiles;
   ```

4. Run the guard's migration without downgrading anything else. Stamp back to `R` at the end, and not
   to `head`: stamping to `head` would record later migrations as applied although they never ran.

   ```bash
   alembic stamp 5d9a2c7e4f61
   alembic upgrade 9e4c1b7a3d58
   alembic stamp R
   ```

   The two `stamp` commands change only the recorded revision. The `upgrade` creates the guard's
   function, its sequence if absent, and both triggers, disabled.
5. Confirm `Installed: true` and `Version: 1` on the guard route. `Enabled` is still `false`.
6. Run `alembic upgrade head` to apply any migration after `R`.
7. [Resume](#resuming), and confirm `Enabled: true`.

This procedure was tested on a copy of a migrated database whose guard function and triggers had been
dropped.



## Hold release time
A takeover hold on a job that has reached `removed`, with every object confirmed, is released
automatically once it is older than the **hold release time**. A hold on a paused, failed or
conflicting job is not (see [A hold that does not clear](#a-hold-that-does-not-clear)). The default
is 60 seconds and the minimum is 10. The platform page explains what the value trades off, under
"Takeover holds".

The value (`DeferredDelete.TakeoverHoldReleaseSeconds`) is not in the configuration files. It is
stored in the Orthanc database, per imaging server, and a change takes effect without a restart.
Change it in either of two places:

* **The Sonador admin.** Open the imaging server's page, follow **Advanced**, and edit
  *Deferred Deletion Lock Timeout* under *File Deletion*. The user needs staff status and the change
  permission on imaging servers.
* **REST**, as an administrator: `PUT /sonador/configuration/DeferredDelete.TakeoverHoldReleaseSeconds`
  with `{"Value": n}`, where `n` is in seconds.



## Monitoring and alerts
`monitoring/deferred-deletion/` holds a Prometheus exporter, the alert rules and their tests.
Installing them into a deployment's monitoring stack is part of that deployment's rollout.

### Installing monitoring
1. Copy `limits.example.json` and replace each `null` with the limit agreed for the deployment. An
   alert whose limit is left `null` stays silent.
2. Run the exporter once with `--once` and the options below. Check that the output has
   `sonador_deferred_exporter_up` at 1 and that no `ERROR` line is logged.
3. Start the exporter as a service, without `--once`, and add it to the Prometheus scrape targets.
4. Load `deferred-deletion.rules.yml` into Prometheus. After about fifteen minutes, confirm that
   `SonadorDeferredMonitoringFailing` is not firing. If it is, the exporter's log names the source it
   cannot read.

### The exporter
`exporter.py` reads the administrative routes of one imaging server and publishes what the rules need.
Run one exporter per imaging server:

```bash
python3 monitoring/deferred-deletion/exporter.py \
    --orthanc-url https://imaging.example.org \
    --server imaging-a \
    --token-file /path/to/token \
    --limits /path/to/limits.json \
    --expect deletion-jobs,reconciliation,queued-removal \
    --database-url postgresql://readonly@db/orthanc \
    --probe-path '/dicom-web/studies?limit=1'
```

| Option | Required | Purpose |
| --- | --- | --- |
| `--orthanc-url` | Yes | The imaging server |
| `--server` | Yes | The server's name, published as the `server` label of every series |
| `--token-file` | Yes | A file holding the API token of an administrator or of the web application |
| `--limits` | Yes | The deployment's limits, in the format of `limits.example.json` |
| `--expect` | No | The features the deployment runs. Default: none |
| `--database-url` | With reconciliation; recommended always | Read-only access to the plugin's database. Needs SQLAlchemy and a database driver |
| `--probe-path` | No | A foreground read request to time. Without it, `SonadorForegroundSlowDuringRemoval` never fires |
| `--port` | No | The port to serve metrics on. Default: 9706 |
| `--once` | No | Print one collection and exit |

The limits are agreed per deployment, and the baseline is recorded on
oak-tree/medical-imaging/imaging-development-env#107.

With `--expect`, a route of an expected feature that does not return `200` counts as a collection
failure. So does a denied (`401`, `403`) or failing (`5xx`) route of any feature. A feature that is
not expected may be absent.

Reconciliation reports have no list route, so the exporter can read them only from the database. Give
`--database-url` in the other cases too. With the database, the exporter reads exact late-step records
and oldest ages however many jobs exist. Without it, late-step records come from at most 1000 open
jobs and the newest 1000 closed ones.

The queue length, the age of the oldest entry and the failed set come from the shared database. The
request-failure figures are those of the one Orthanc process behind `--orthanc-url`. To cover more
than one process, run an exporter against each with the same `--server`: the rules merge them.

### Alerts
`deferred-deletion.rules.yml` defines the alerts. Each rule's `recovery` annotation gives the response
in full, and the tables give the first step.

**Monitoring itself**

| Alert | Fires when | First response |
| --- | --- | --- |
| `SonadorDeferredMonitoringFailing` | The exporter cannot read one of its sources, so the alerts that depend on it cannot fire | Read the exporter log for the failing source |
| `SonadorDeferredMonitoringIncomplete` | A list reached its cap of 1000, or the guard counts more open jobs than the list returned | Give the exporter `--database-url` |

In the exporter log, `401` or `403` means the token is not an administrator's, `5xx` points at the
plugin, and `404` means a feature is expected but not configured.

**Storage provider**

| Alert | Fires when | First response |
| --- | --- | --- |
| `SonadorStorageProviderInactive` | The provider is inactive in an Orthanc process | Read `Reason` on `GET /sonador/storage` |
| `SonadorStorageIdentitiesDisagree` | Orthanc processes report different stores | Compare `Instances` on `GET /sonador/storage`, then see [Changing the store](#changing-the-store) |
| `SonadorPacingIntervalsDisagree` | Orthanc processes have different `Sonador.Storage` intervals. The largest is in force | Set `ThrottleMs` and `ReadThrottleMs` to the same values everywhere |

**Deletion jobs and reconciliation**

| Alert | Fires when | First response |
| --- | --- | --- |
| `SonadorDeferredWorkWaitingForStore` | A job in `accepted`, `removing` or `removed`, or a report, waits for a worker: none is running, none is configured for its store, or its provider is inactive | Read `Waiting` on the job, or the report's `Error` |
| `SonadorDeletionJobStoppedSlowStore` | A job stopped because one-instance steps overran three times | Check the store, then retry the job |
| `SonadorOpenDeletionJobsHigh` | More jobs are open than the limit | Check that a worker runs and jobs progress |
| `SonadorDeletionJobOld` | The oldest open job is older than the limit | Read the job's `State`, `Waiting`, `ErrorDescription` and `Holds` |
| `SonadorTakeoverHoldOld` | The oldest unreleased takeover hold is older than the limit | See [A hold that does not clear](#a-hold-that-does-not-clear) |
| `SonadorPossibleLateStep` | A former worker has not reported whether it sent its step | Read the hold's `Step` on the job and check whether those DICOM instances were uploaded again |
| `SonadorDeletionGuardMissing` | The guard is missing or disabled while it is needed | Follow [Repairing the guard](#repairing-the-guard) |
| `SonadorDeletionGuardTripped` | The guard refused a write from a transaction that is not `ReadCommitted` | Find the Orthanc process whose `TransactionMode` is wrong and correct it |
| `SonadorForegroundSlowDuringRemoval` | The foreground probe is slower than the limit while removal runs | Pause open jobs, then raise the throttle intervals |

`SonadorPossibleLateStep` fires once per takeover hold and names the job, the former worker's `Epoch`
and the time of the takeover. It has no expiry. It clears when the former worker reports, and this
release has no way to acknowledge a hold whose worker never does.

No alert covers a guard that is installed but not verified for the index plugin. In that state jobs
wait with `Waiting: guard`, and `SonadorDeletionJobOld` is the first alert to fire.

**Queued object removal**

| Alert | Fires when | First response |
| --- | --- | --- |
| `SonadorQueueLengthHigh` | The queue is longer than the limit | Check that a draining process is up, the token exists, and requests succeed |
| `SonadorQueueEntryOld` | The oldest queue entry is older than the limit | As for `SonadorQueueLengthHigh` |
| `SonadorPacingNotBootstrapped` | Paced mode, entries queued, and no pacing token | Create the token (step 7 of [Rolling out queued object removal](#rolling-out-queued-object-removal)) |
| `SonadorPacingGrantStalled` | Entries are queued and the pacing token has not been granted for longer than `max_grant_gap_seconds` | [Replacing a lost pacing token](#replacing-a-lost-pacing-token) |
| `SonadorPacingTokenRecovered` | A lost pacing token was replaced automatically | None if draining resumed. Confirm the process that held it has stopped |
| `SonadorDisplacedHolderOutstanding` | A displaced holder is still listed | [Clearing a displaced holder](#clearing-a-displaced-holder) |
| `SonadorRecoveryPermitMissing` | The recovery permit is missing | [Replacing a lost pacing token](#replacing-a-lost-pacing-token) |
| `SonadorDeleteRequestsFailing` | Consecutive `DeleteObjects` failures exceed the limit | Read `LastRequestError` on `GET /s3/deferred-delete/status` |
| `SonadorFailedKeys` | The failed set is larger than the limit | Check the keys, fix the cause, then retry them (queue page, "Failed keys") |


`SonadorPacingGrantStalled` applies in paced mode once the token exists. If the token has never been
granted, the alert fires when the oldest queue entry is older than `max_grant_gap_seconds`.



## Load on the store
Requests reach the store from four sources. Three have a limit, and the limits add up:

* `Sonador.Storage.ThrottleMs` limits the storage provider's removals and listings, and
  `ReadThrottleMs` its object-state checks, for the whole deployment. If Orthanc processes are
  configured differently, the largest interval applies.
* `deferred_delete_throttle_ms` limits the queue's drain in paced mode. Each draining process applies
  its own value, which is why they all need the same one.
* `Sonador.DeferredDelete.ThrottleMs` and `MaxStepInstances` bound what Orthanc removes inside deletion
  steps.
* Nothing limits synchronous deletes by users.

The platform page gives the bounds under "Request limits".



## Maintaining these files
Run the tests after changing a rule, the exporter or the check script:

```bash
cd monitoring/deferred-deletion
promtool test rules deferred-deletion.rules.test.yml
python3 -m unittest test_exporter

cd ../..
python3 config/orthanc/test_check_deferred_deletion.py
```

The rule tests fire each alert on input that produces its condition, and check that it stays silent
without that input or without its limit. They also cover two imaging servers with different limits,
two exporters for one server, and a queue that has never had a grant. The exporter tests replay
recorded route responses, including denied, failing and absent routes, a list at its cap, and
database failures.
