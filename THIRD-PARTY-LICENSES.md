# Third-party licences

This repository contains no third-party source code; the diagram in `docs/` embeds AWS
Architecture Icons. The Lambda functions in `src/` use
only the Python standard library and the AWS SDK for Python (boto3) that the AWS Lambda
`python3.13` runtime provides; nothing is packaged with them.

The test scripts in `tests/` need the packages below. They are not distributed with this
repository: `pip install -r tests/requirements.txt` downloads them from PyPI. Versions are
the ones pinned in `tests/requirements.txt`; licences are as declared in each package's
metadata.

| Package | Version | Licence | Project |
|---|---|---|---|
| boto3 | 1.42.97 | Apache-2.0 | https://github.com/boto/boto3 |
| botocore | 1.42.97 | Apache-2.0 | https://github.com/boto/botocore |
| certifi | 2026.11.20 | MPL-2.0 | https://github.com/certifi/python-certifi |
| charset-normalizer | 3.5.3 | MIT | https://github.com/jawah/charset_normalizer |
| idna | 3.20 | BSD-3-Clause | https://github.com/kjd/idna |
| jmespath | 1.1.0 | MIT | https://github.com/jmespath/jmespath.py |
| python-dateutil | 2.9.0.post0 | Apache-2.0 or BSD-3-Clause (dual) | https://github.com/dateutil/dateutil |
| requests | 2.33.0 | Apache-2.0 | https://github.com/psf/requests |
| s3transfer | 0.16.1 | Apache-2.0 | https://github.com/boto/s3transfer |
| six | 1.17.0 | MIT | https://github.com/benjaminp/six |
| urllib3 | 2.8.0 | MIT | https://github.com/urllib3/urllib3 |

The picture in `docs/` uses the AWS Architecture Icons
(https://aws.amazon.com/architecture/icons/).
