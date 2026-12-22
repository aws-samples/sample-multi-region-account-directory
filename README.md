# Multi-Region account directory: one home Region per account, globally unique e-mail

An application runs its backend independently in three AWS Regions and keeps every
account, with all of its data, in exactly one of them (the account's *home Region*).
Two things then have to work across Regions:

- an e-mail address must be registered only once worldwide, although the three
  regional account databases know nothing of each other;
- before login, the app must find out which Region an e-mail address belongs to.

This sample adds a small global directory that does both, and nothing else. It stores
one record per account, `email key -> home Region, status`, in an Amazon DynamoDB
global table with multi-Region strong consistency (MRSC). A conditional write on that
table decides which Region gets an e-mail address. A public lookup, served through one
Amazon CloudFront distribution, tells the app where to log in.

![Architecture diagram: an app sends its lookup to one Amazon CloudFront distribution protected by AWS WAF; a CloudFront Function picks the nearest of three Regions and fails over to the second nearest; in each Region a lookup Lambda function behind a function URL and a directory Lambda function behind Amazon API Gateway read and write one Amazon DynamoDB global table with multi-Region strong consistency, and compute the e-mail HMAC with a multi-Region AWS KMS key; the regional backends call the directory API with IAM authorization.](docs/architecture.png)

> **This is sample code, not a production-ready solution.** It shows one way to build
> the pattern and comes with a summary of what a test deployment showed. It has not been
> load-tested, and several settings are chosen for a short-lived test (see
> [Security notes](#security-notes) and [What was not tested](#what-was-not-tested)).
> Review it, adapt it and harden it against your own requirements before you use any
> part of it in production. Deploying it creates billable resources.

## Contents

- [What it does and does not do](#what-it-does-and-does-not-do)
- [How it works](#how-it-works)
- [Prerequisites](#prerequisites)
- [Cost](#cost)
- [Deploy](#deploy)
- [Using the directory](#using-the-directory)
- [Tests](#tests)
- [What a test deployment showed](#what-a-test-deployment-showed)
- [What was not tested](#what-was-not-tested)
- [Security notes](#security-notes)
- [Clean up](#clean-up)
- [Contributing and licence](#contributing-and-licence)

## What it does and does not do

It does:

- keep an e-mail address to at most one account worldwide, also when several Regions
  try to register it at the same moment;
- record the home Region of every account and answer "which Region does this e-mail
  address belong to" to an app that is not logged in yet;
- keep the e-mail address blocked while an account is being created or deleted, so that
  a half-finished registration or deletion cannot be overtaken by a new registration;
- answer the public lookup with the same response shape and the same amount of work for
  registered and unregistered addresses, so that the response time gave no usable
  signal in the test.

It does not:

- authenticate users, store passwords, profiles or any business data: those stay in the
  backend of the home Region, which this sample only simulates in its tests;
- store the e-mail address: the directory holds an HMAC of it;
- move an account from one Region to another;
- decide in which Region a new user registers. The home Region of an account is the
  Region whose backend registered it.

## How it works

| Part | AWS service | Where | Role |
|---|---|---|---|
| Directory table | Amazon DynamoDB global table, MRSC, three replicas, on-demand | us-west-2, eu-west-1, ap-northeast-1 | One item per account: `email_key`, `home_region`, `status`, `claim_id` |
| E-mail key | AWS KMS multi-Region HMAC key | one replica per Region | `email_key` = HMAC-SHA256 of the normalized address, computed inside KMS |
| Directory function | AWS Lambda behind Amazon API Gateway (REST, regional) | every Region | Internal API for the backend of the same Region; every route requires an IAM signature |
| Lookup function | AWS Lambda with a function URL (`AWS_IAM`) | every Region | Reads the local replica; no anonymous access: the function's resource policy allows only the CloudFront distribution (IAM principals of the same account with Lambda invoke permission can call it too) |
| Heartbeat function | AWS Lambda on an Amazon EventBridge schedule | every Region | Writes a marker item every minute for the lookup's replica check |
| Public entry | Amazon CloudFront, CloudFront Functions, AWS WAF | global (stack in us-east-1) | The only public address; routes to the Region nearest to the viewer's coordinates (template order if CloudFront supplies none), fails over to the next |

**Uniqueness.** Registration starts with one conditional write
(`attribute_not_exists(email_key)`). On an MRSC table a condition is always evaluated
against the latest version of the item, whichever Region wrote it, so of several
simultaneous claims for one address at most one succeeds; the others get `EMAIL_TAKEN`
or, if the conflict retries run out, `5031`. There is no "check first, then write".

**Record states.** A directory record goes through three states. Every change is
conditional on the `claim_id` chosen at registration and on `home_region` being the
Region of the caller, so one Region cannot change another Region's record.

```
(no record) --claim--> PENDING --activate--> ACTIVE --begin-delete--> DELETING --release--> (no record)
                          |
                          +--abort (account was not created)--> (no record)
```

| State | Meaning | Can the address be registered? |
|---|---|---|
| no record | free | yes |
| `PENDING` | claimed, the regional account is being created | no |
| `ACTIVE` | account exists | no |
| `DELETING` | deregistration started, regional data not yet deleted | no |

MRSC tables support neither transactions nor TTL, so nothing expires by itself: a
backend that stops half-way leaves a `PENDING` or `DELETING` record, and its own
reconciliation job has to finish or undo the step (see
[Registration and deregistration](#registration-and-deregistration)).

**Lookup.** The lookup function reads only the replica of its own Region. A registered
and an unregistered address both cost one local read, and an unregistered address gets
a Region derived from its key, so a single answer looks the same in both cases. This
makes account enumeration harder but does not prevent it (see
[Security notes](#security-notes)). The price is a short window right after a
registration in which another Region's replica does not have the record yet. The app
covers it by looking the address up once more when a login fails (see
[Login flow of the app](#login-flow-of-the-app)).

**Replica check.** A replica that is cut off from the other Regions still answers
local reads, with data that gets older, and stays behind for a moment after it is
reconnected. Each instance of the lookup function therefore checks at most every 30 seconds (every
5 seconds while unhealthy) that a strongly consistent read of the heartbeat item works
and that its own replica already shows the same heartbeat. If not, it answers `503`,
and keeps doing so for 30 seconds after the first good check. CloudFront then sends
the request to the second-nearest Region. Between the moment a replica is cut off and
the next check of the instance that serves a request, at most 30 seconds, that instance
still answers from its replica: an address registered elsewhere in those seconds gets
the derived Region (see [What a test deployment showed](#what-a-test-deployment-showed)). `PROBE_INTERVAL` in
[`src/lookup.py`](src/lookup.py) sets that bound; a shorter interval means more checks, and each
check is one strongly consistent read plus one or two local reads.

**Public entry.** A CloudFront Function ranks the three Regions by distance from the
viewer's coordinates and builds an origin group of the two nearest; CloudFront retries
the second one when the first answers 500, 502, 503 or 504. Origin failover only covers
GET, HEAD and OPTIONS, which is why the lookup is a GET with the address in a header.
The web ACL blocks everything except `GET /api/v1/account/lookup` and limits the
request rate per source IP. Responses are not cached.

## Prerequisites

- An AWS account in which you may create IAM roles, KMS keys, DynamoDB global tables,
  Lambda functions, API Gateway APIs, a CloudFront distribution, an AWS WAF web ACL
  with logging to Amazon CloudWatch Logs, EventBridge rules and S3 buckets.
- The three Regions must support MRSC global tables. `deploy.sh` uses us-west-2
  (primary), eu-west-1 and ap-northeast-1; to use others, change `PRIMARY` and `REGIONS`
  at the top of `deploy.sh` and `destroy.sh`, and check that the routing function in
  `infra/edge.yaml` has coordinates for them (`COORDS`) and that `EDGE_CLASS` in
  `tests/cost_estimate.py` names their CloudFront price class. An MRSC table spans
  exactly three Regions and cannot be extended later.
- The regional backend that calls the internal API must run **in the same AWS account**
  as the directory. The API is authorized by IAM only and has no resource policy, so a
  principal of another account cannot be granted access to it.
- AWS CLI v2, `bash`, `zip` and `sha256sum` on the machine that deploys.
- For the tests: Python 3.10 or later and the packages in `tests/requirements.txt`.

The Lambda functions have no packaged dependencies: they use the Python standard
library and the boto3 version that the `python3.13` Lambda runtime provides.

## Cost

Deploying the sample creates resources that are billed for as long as they exist.
`tests/cost_estimate.py` measures what one call uses on the deployment and combines it
with the public AWS price list. In the test deployment it gave (USD, on-demand list
prices at the time, free tiers not deducted):

- fixed cost: **11.39 per month** (one multi-Region KMS key and its two replicas 3.00, web ACL with three rules
  8.00, heartbeat 0.39);
- 5.32 to 5.65 per million lookups, depending on the Region;
- 9.92 to 10.79 per million internal directory calls (a registration and a
  deregistration are two calls each);
- 0.23 per month per million stored accounts.

The estimate does not include the backup storage of point-in-time recovery, the
ingestion of WAF logs for blocked requests, log storage, or the reads of the replica
check. Prices change: run the
script on your own deployment for current numbers.

## Deploy

```bash
./deploy.sh                      # prefix "gad", 100 lookups per source IP per minute
./deploy.sh --rate-limit 300     # another rate limit at the public entry
./deploy.sh --prefix demo2       # a second copy beside the first, in the same account
./deploy.sh --fault-injection-role   # also create the AWS FIS role that failover_test.py needs
```

`deploy.sh` creates, with AWS CloudFormation:

| Stack | Region | Template | Content |
|---|---|---|---|
| `<prefix>-table` | us-west-2 | [`infra/table.yaml`](infra/table.yaml) | The global table and its three replicas, point-in-time recovery on |
| `<prefix>-global` | us-west-2 | [`infra/global.yaml`](infra/global.yaml) | Multi-Region HMAC key, the two Lambda roles, and with `--fault-injection-role` the role for the fault-injection test |
| `<prefix>-regional` | each of the three | [`infra/regional.yaml`](infra/regional.yaml) | Key replica (in the two Regions other than us-west-2), the three functions and their log groups, the heartbeat schedule, function URL, internal API |
| `<prefix>-edge` | us-east-1 | [`infra/edge.yaml`](infra/edge.yaml) | CloudFront distribution, routing function, web ACL and its log group |

It also creates one S3 bucket per Region for the Lambda package
(`<prefix>-poc-artifacts-<account>-<region>`: public access blocked, encrypted, TLS
only). The regional stacks are deployed twice on the first run, because the function
URLs must exist before the distribution and the distribution before the permission that
lets it call them. A first deployment takes about 17 minutes.

When it has finished, `outputs.json` holds the addresses of your deployment (it is
listed in `.gitignore`):

```json
{
  "prefix": "gad",
  "table": "gad-account-directory", "key_id": "mrk-…", "primary_region": "us-west-2",
  "lookup_url": "https://dxxxxxxxxxxxxx.cloudfront.net", "distribution_id": "EXXXXXXXXXXXXX",
  "regions": {
    "us-west-2": {"api": "https://xxxxxxxxxx.execute-api.us-west-2.amazonaws.com/poc", "api_id": "xxxxxxxxxx", "lookup_function_url": "https://….lambda-url.us-west-2.on.aws"},
    "eu-west-1": {"…": "…"},
    "ap-northeast-1": {"…": "…"}
  }
}
```

## Using the directory

### Public lookup (app)

```
GET https://dxxxxxxxxxxxxx.cloudfront.net/api/v1/account/lookup
x-lookup-email: demo.user%40example.com
```

The address goes into the header `x-lookup-email`, percent-encoded.

```
HTTP/2 200
content-type: application/json
cache-control: no-store
x-served-region: us-west-2

{"code": 0, "message": "ok", "data": {"home_region": "eu-west-1"}}
```

| Status | Body | Meaning |
|---|---|---|
| 200 | `code` 0, `data.home_region` | The home Region, or, for an address the replica does not know, a Region derived from the key. The two cases look the same on purpose. |
| 400 | `code` 4000 | Header missing, or not a valid address |
| 403 | (from AWS WAF) | Any other method or path, or the source IP is over the rate limit |
| 503 | `code` 5030, `DIRECTORY_UNAVAILABLE` | The two nearest Regions could not answer; retry. If both time out, CloudFront answers 502 or 504 without this body |

`x-served-region` names the Region that answered. It says nothing about the account.

### Internal directory API (backend)

Each Region's backend calls the API of its own Region and signs the request with
Signature Version 4 (service `execute-api`). Its role needs `execute-api:Invoke` on
`arn:aws:execute-api:<region>:<account>:<api-id>/poc/POST/internal/v1/directory/*`.

```
POST https://xxxxxxxxxx.execute-api.eu-west-1.amazonaws.com/poc/internal/v1/directory/{op}
Content-Type: application/json

{"email": "demo.user@example.com", "claim_id": "0b6f1c0e8d2a4c7f9e3b5a1d7c9e2f40"}
```

`claim_id` is a random string of 8 to 64 characters that the backend generates at
registration and stores with the account. `home_region` is never passed in: it is the
Region of the function that receives the claim.

| `op` | Effect | Success (200, `code` 0) | Refusal (409) |
|---|---|---|---|
| `claim` | Create the record as `PENDING` if the address is free | `{"claimed": true, "repeat": false}`; `repeat` is true when the same `claim_id` already holds it | `code` 4091 `EMAIL_TAKEN` |
| `activate` | `PENDING` → `ACTIVE` | `{"status": "ACTIVE"}` | `code` 4092 `RECORD_MISMATCH` |
| `abort` | Remove a `PENDING` record | `{"removed": true, "repeat": false}`; `repeat` is true when it was already gone | `code` 4092 |
| `begin-delete` | `ACTIVE` (or `PENDING`) → `DELETING` | `{"status": "DELETING"}` | `code` 4092 |
| `release` | Remove a `DELETING` record | `{"removed": true, "repeat": false}` | `code` 4092 |
| `resolve` | Strongly consistent read; `claim_id` optional | `{"found": true, "home_region": "eu-west-1", "status": "ACTIVE", "is_local": true, "claim_match": false}` or `{"found": false}` | – |

Every operation is idempotent: repeated with the same arguments while the record is
unchanged, it succeeds again (`repeat` marks the repeat).
Other answers: `400` with `code` 4000 for a malformed request; `503` with `code` 5031
(`WRITE_CONFLICT_RETRY_LATER`, another Region was changing the same item and five
retries were not enough) or `code` 5030 (`DIRECTORY_UNAVAILABLE`): in both cases keep
the task and retry later; nothing may be assumed about the write. A request without a
valid signature gets `403` from API Gateway. The stage is throttled at 200 requests per
second.

An example response:

```json
{"code": 0, "message": "ok", "data": {"claimed": true, "repeat": false, "debug": {"served_from": "eu-west-1", "timing": {"write_ms": [217.0], "conflict_retries": 0, "kms_ms": 43.1, "started_at_ms": 1700000000000, "done_at_ms": 1700000000217, "total_ms": 260.2}}}}
```

The `debug` block is in every 200, 409 and 503 answer of the internal API. It is there for the
measurements; remove it for production use.

Addresses are normalized in one way in all Regions before the HMAC: Unicode NFKC, trim,
lower-case. There is no provider-specific folding (dots, `+tag`).

### Registration and deregistration

The directory and the regional database cannot be changed in one transaction. The
backend therefore writes a task to its own journal first and lets a periodic job finish
whatever is still open ([`tests/backend_sim.py`](tests/backend_sim.py) shows the whole
logic against a simulated database).

Registration:

1. write the task, generate `claim_id`;
2. `claim`; on `EMAIL_TAKEN` reject the registration;
3. create the account in the regional database;
4. `activate`; mark the task done.

Deregistration:

1. mark the account as being deleted, write the task;
2. `begin-delete`;
3. delete the business data and the account (repeatable steps);
4. `release`; mark the task done. If step 3 fails, the record stays `DELETING` and no
   Region can register the address.

Reconciliation of open tasks:

| Task | Regional state | Action |
|---|---|---|
| register | account exists | `activate` |
| register | account does not exist | `abort` |
| deregister | not finished | repeat `begin-delete`, continue deleting, then `release` |
| deregister | `begin-delete` answers `RECORD_MISMATCH` and `resolve` shows no record of this `claim_id` | the release already went through: mark the task done |

Accounts that existed before the directory was introduced are imported with the same
two calls, `claim` then `activate`, Region by Region; an address that two Regions both
hold is imported for one of them and reported for the other
([`tests/import_test.py`](tests/import_test.py)).

### Login flow of the app

1. Use the home Region remembered from the last successful login; otherwise look the
   address up.
2. Log in at that Region's backend.
3. If the login fails, look the address up once more. If the answer differs from the
   Region just tried, log in there once. If it is the same, the login has failed.

The backend must answer every failed login in the same way (unknown address, account in
another Region, account being deleted) and must not hint at the right Region. In the tests the single
re-lookup covered a stale remembered Region, an account that was deleted and registered
again elsewhere, and the moment after registration in which a replica is still behind
([`tests/app_sim.py`](tests/app_sim.py)).

## Tests

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r tests/requirements.txt
cd tests
GAD_RESULTS=my-run python3 edge_test.py
```

The scripts read `outputs.json`, use your AWS credentials, and write their result file
to `results/<GAD_RESULTS>/` (default `results/local/`). The regional backend and the app
are simulated ([`tests/backend_sim.py`](tests/backend_sim.py) with SQLite,
[`tests/app_sim.py`](tests/app_sim.py)); every directory call goes to the deployed
service. A script that runs to its end removes the records it created.

| Script | What it checks or measures | Result file |
|---|---|---|
| `edge_test.py` | Unsigned requests to the regional function URLs and to the internal API are refused; the entry lets one request shape through | `edge.json` |
| `run_functional.py [--rounds N]` | 20 checks: uniqueness under simultaneous claims, login right after and during registration, interrupted registration and deregistration, wrong remembered Region, cross-Region protection, input validation, change of e-mail address | `functional.json` |
| `geo_test.py [--samples N]` | From nine AWS Regions (a throwaway Lambda function in each): which directory Region the entry picks and how long a lookup takes | `geo.json` |
| `failover_test.py [--minutes N] [--scheduled-probe] [--interval S]` | Isolates the replica of the Region that serves the test machine with AWS Fault Injection Service and records, every few seconds, who answers lookups through the entry and whether the answer is right. By default it makes the isolated Region run its replica check before each round; with `--scheduled-probe` it does not, and the run also shows the seconds between the cut-off and the next scheduled check | `failover.json` |
| `timing_probe.py [--samples N]` | Whether response time separates registered from unregistered addresses (AUC; 0.5 = no information) | `timing.json` |
| `waf_test.py [--seconds N] [--rps N]` | When the rate limit starts to block, and that the internal API is unaffected | `waf.json` |
| `import_test.py [--per-region N]` | Import of existing accounts from three Regions at once, with duplicates, an interruption and a second run | `import.json` |
| `latency.py [--samples N]` | Time spent inside the functions per operation (KMS, local read, conditional write, strong read) | `latency.json` |
| `cost_estimate.py [--samples N]` | Billed duration, log bytes, request units and response size per call, combined with the AWS price list | `cost.json` |

Notes:

- `timing_probe.py` and `latency.py` send more lookups through the entry from one
  address than the default rate limit allows. Run `./deploy.sh --rate-limit 100000`
  first and `./deploy.sh` afterwards.
- `waf_test.py` gets the IP address of the test machine blocked at the entry until its
  request rate has dropped below the limit again.
- `failover_test.py` cuts one Region off from the table for the given number of minutes
  (default 8). It uses the role `<prefix>-fis-role`, which is not created by default:
  run `./deploy.sh --fault-injection-role` first and `./deploy.sh` afterwards to remove
  the role again.
- `geo_test.py` creates a role that may only write logs (`<prefix>-geo-probe-…`), creates
  a Lambda function with it in nine Regions, and deletes the functions and the role
  again; the caller needs the IAM permissions for that. It tries to remove the log groups
  of those functions at the end; one that appears later stays behind, empty.
- The functions accept two options on direct invocation only (`lambda:InvokeFunction`),
  never through the entry or the API: `_fire_at_ms` starts the DynamoDB call at an agreed
  time so that several Regions can be made to act at the same instant, and `_probe_now`
  forces a replica check.

## What a test deployment showed

These figures come from test deployments in us-west-2, eu-west-1 and ap-northeast-1,
with the regional backend and the app simulated by the scripts in [`tests/`](tests/);
the same scripts let you repeat the measurements on your own deployment.

- **One winner.** When three Regions claimed the same address at the same time, exactly
  one claim succeeded in every round, without a write-conflict retry.
- **Lookup time.** A lookup took about 10 to 12 ms inside the function at the median,
  and 35 to 55 ms end to end for callers in the three directory Regions. Callers
  elsewhere are sent to the nearest of the three and see their network distance on top.
- **Registration time.** The two directory calls of a registration (`claim` and
  `activate`) took about 239 to 280 ms inside the functions at the median.
- **A replica that is cut off.** Once the lookup function had noticed that its replica
  was cut off, every lookup through the entry was answered by the next Region, with the
  right home Region, and the isolated Region took over again by itself afterwards. In
  the seconds before the function noticed (about 20 seconds in the test, at most one
  probe interval of 30 seconds), an account that had just been registered elsewhere
  could get the derived Region instead of its home Region.
- **Timing of registered against unregistered addresses.** Through the entry, 1,200
  lookups of each kind showed no stable difference. Inside the function, a registered
  address took 0 to 0.2 ms longer at the median.
- **Rate limit.** With the default of 100 lookups per source IP per 60 seconds, a
  client sending 8 lookups per second was blocked within about 30 seconds; signed calls
  to the internal API from the same machine were not affected.
- **Import of existing accounts.** Accounts imported from three Regions at once ended
  up with one owner per address; the others were reported as conflicts, and a second
  run changed nothing except completing an interrupted account.

## What was not tested

- A real backend, database and app. The tests use scripts and SQLite in their place;
  only the directory calls are real.
- Load. No test sends more than a few requests per second, so there are no figures for
  throughput, throttling or concurrency limits.
- Cold starts. `cost_estimate.py` excludes them, and the latency samples are taken from
  warm functions.
- Networks of end users. All callers were in AWS Regions.
- The seconds after a replica is cut off, more than once. A single run measured them;
  how long that window is in other runs, and lookups for accounts that existed before
  the cut-off, were not measured.
- Failure of two Regions at once, and loss of the KMS key.

## Security notes

Security of what you deploy from this sample is shared between AWS and you; see the
[shared responsibility model](https://aws.amazon.com/compliance/shared-responsibility-model/).

- **Public surface.** Only the CloudFront distribution is reachable without AWS
  credentials. The lookup function URLs use `AWS_IAM` and permit the one distribution
  (origin access control); the regional API has no anonymous route.
- **The lookup is anonymous by nature.** It is protected against bulk probing by the
  rate limit and by giving the same shape of answer with the same work for registered and
  unregistered addresses. That only holds if your backend does its part: one answer for
  every failed login, no "address already registered" hint in registration or password
  recovery without your own protection, and password checks that take the same time for
  unknown accounts.
- **What the lookup can still reveal.** These measures slow account enumeration down; they
  do not prevent it. The answer for an unregistered address is one fixed Region, so a
  caller who asks again later and gets another Region can conclude that the address has
  been registered or removed in between, and an answer that does not fit where the owner
  lives is a hint that the address is not registered. For production, consider
  delivering the result by e-mail instead, as in a forgot-username flow: return the same
  message for every address, send the e-mail asynchronously with a sign-in link to the
  home Region, and limit the rate per destination address as well as per source IP. This
  sample does not implement that flow.
- **E-mail addresses.** The table holds an HMAC of the normalized address, the key
  never leaves AWS KMS, and the plain address is neither stored nor logged by the
  functions. The HMAC is pseudonymized personal data, not anonymized data: keep handling
  it as personal data. It is replicated to all three Regions; assess that against the
  data-protection rules that apply to you. WAF logs
  redact the `x-lookup-email` header and contain blocked requests only, and request
  sampling is switched off on the web ACL, because sampled requests would show the header.
- **TLS.** The distribution uses the default `*.cloudfront.net` certificate, for which
  CloudFront fixes the minimum viewer protocol version. Use your own domain name and
  certificate with a current security policy in production.
- **Logging.** Function logs are kept for 30 days. CloudFront standard logs, API
  Gateway access logs and AWS X-Ray tracing are not enabled; turn on what your
  operations need.
- **Web ACL.** It contains the three rules this design needs and no managed rule
  groups.
- **IAM.** The roles are scoped to the table and the key. The role
  `<prefix>-fis-role` exists only for `failover_test.py` and only when the sample is
  deployed with `--fault-injection-role`. It can pause replication of the table, and
  `dynamodb:InjectError` cannot be limited to one table; only AWS FIS experiments of the
  same account can assume it. The KMS key policy delegates
  access control to IAM in the account.
- **Key rotation.** AWS KMS does not rotate HMAC keys, neither automatically nor on
  demand. Replacing the key changes the directory key of every address; each record
  stores `key_ver` so that such a migration is possible, but the sample does not
  implement one.
- **Test aids.** The `debug` block of the internal API and the options `_fire_at_ms`
  and `_probe_now` (direct invocation only) are for the measurements; remove them for
  production use.
- **Data protection of the table.** Point-in-time recovery is on; deletion protection is
  off so that `destroy.sh` works; the table uses the default encryption with an AWS
  owned key.

To report a security issue, see [CONTRIBUTING.md](CONTRIBUTING.md#security-issue-notifications).

## Clean up

```bash
./destroy.sh                 # or: ./destroy.sh --prefix demo2
```

This deletes the stacks, the table **with every record in it**, the log
groups and the artifact buckets. The KMS key and its replicas enter a 7-day
pending-deletion window. Lambda functions and the role that
`geo_test.py` could not delete (named `<prefix>-geo-probe-…`), their log groups
(`/aws/lambda/<prefix>-geo-probe-…`) and FIS experiment
templates of an interrupted `failover_test.py` have to be removed by hand.

## Contributing and licence

See [CONTRIBUTING.md](CONTRIBUTING.md). This sample is licensed under the MIT-0
License, see [LICENSE](LICENSE). Licences of the test dependencies are listed in
[THIRD-PARTY-LICENSES.md](THIRD-PARTY-LICENSES.md).
