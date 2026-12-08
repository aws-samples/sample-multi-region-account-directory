#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
#
# Deploy the account directory sample.
#
#   ./deploy.sh [--prefix NAME] [--rate-limit N] [--fault-injection-role]
#
#   --prefix NAME    name prefix of every stack and resource (default: gad). A second
#                    copy with another prefix can run beside the first in one account.
#   --rate-limit N   lookups allowed per source IP per 60 seconds at the public entry
#                    (default: 100)
#   --fault-injection-role
#                    also create the role that tests/failover_test.py gives to AWS FIS
#                    (not created by default; run ./deploy.sh without it to remove it)
#
# Creates, in order: the directory table and the key/roles stacks in the primary Region,
# one regional stack per Region, and the CloudFront entry in us-east-1. The CloudFront
# distribution is the only public entry: the regional lookup function URLs refuse
# unsigned requests and their resource policy names that distribution only, and the
# regional API accepts IAM-signed requests only.
set -euo pipefail
cd "$(dirname "$0")"

PRIMARY=us-west-2
REGIONS=(us-west-2 eu-west-1 ap-northeast-1)
EDGE_REGION=us-east-1
PREFIX=gad
RATE_LIMIT=100
FAULT_ROLE=false
while [[ $# -gt 0 ]]; do
  case "$1" in
    --prefix) PREFIX="$2"; shift ;;
    --rate-limit) RATE_LIMIT="$2"; shift ;;
    --fault-injection-role) FAULT_ROLE=true ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
  shift
done
if [[ ! "$PREFIX" =~ ^[a-z][a-z0-9-]{1,15}$ ]]; then
  echo "--prefix must be 2 to 16 characters: lower-case letters, digits and hyphens, starting with a letter" >&2
  exit 2
fi
PROJECT="$PREFIX-poc"

ACCT=$(aws sts get-caller-identity --query Account --output text)
REGION_LIST=$(printf '%s,' "${REGIONS[@]}"); REGION_LIST=${REGION_LIST%,}
out() { aws cloudformation describe-stacks --region "$1" --stack-name "$2" \
  --query "Stacks[0].Outputs[?OutputKey=='$3'].OutputValue" --output text 2>/dev/null || true; }

echo "== directory table ($PRIMARY, replicas in ${REGIONS[1]} and ${REGIONS[2]})"
aws cloudformation deploy --region "$PRIMARY" --stack-name "$PREFIX-table" \
  --template-file infra/table.yaml \
  --parameter-overrides "Prefix=$PREFIX" "ReplicaRegionA=${REGIONS[1]}" "ReplicaRegionB=${REGIONS[2]}" \
  --tags "Project=$PROJECT" --no-fail-on-empty-changeset

echo "== key and roles ($PRIMARY)"
aws cloudformation deploy --region "$PRIMARY" --stack-name "$PREFIX-global" \
  --template-file infra/global.yaml --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides "Prefix=$PREFIX" "FaultInjectionRole=$FAULT_ROLE" \
  --tags "Project=$PROJECT" --no-fail-on-empty-changeset

KEY_ID=$(out "$PRIMARY" "$PREFIX-global" KeyId)
KEY_ARN=$(out "$PRIMARY" "$PREFIX-global" KeyArn)
TABLE=$(out "$PRIMARY" "$PREFIX-global" TableName)
LOOKUP_ROLE=$(out "$PRIMARY" "$PREFIX-global" LookupRoleArn)
DIRECTORY_ROLE=$(out "$PRIMARY" "$PREFIX-global" DirectoryRoleArn)

echo "== package code"
mkdir -p build && rm -f build/code.zip
(cd src && zip -qr -X ../build/code.zip . -x '__pycache__/*')
HASH=$(sha256sum src/*.py | sha256sum | cut -c1-12)

# The bucket that holds the Lambda package: private, encrypted, reachable over TLS only.
prepare_bucket() {  # $1 = bucket, $2 = Region
  if ! aws s3api head-bucket --bucket "$1" --region "$2" >/dev/null 2>&1; then
    aws s3api create-bucket --bucket "$1" --region "$2" \
      --create-bucket-configuration "LocationConstraint=$2" >/dev/null
    aws s3api put-bucket-tagging --bucket "$1" --region "$2" \
      --tagging "TagSet=[{Key=Project,Value=$PROJECT}]"
  fi
  aws s3api put-public-access-block --bucket "$1" --region "$2" --public-access-block-configuration \
    BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
  aws s3api put-bucket-encryption --bucket "$1" --region "$2" --server-side-encryption-configuration \
    '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'
  aws s3api put-bucket-policy --bucket "$1" --region "$2" --policy "{
    \"Version\": \"2012-10-17\",
    \"Statement\": [{
      \"Sid\": \"DenyRequestsWithoutTls\",
      \"Effect\": \"Deny\",
      \"Principal\": \"*\",
      \"Action\": \"s3:*\",
      \"Resource\": [\"arn:aws:s3:::$1\", \"arn:aws:s3:::$1/*\"],
      \"Condition\": {\"Bool\": {\"aws:SecureTransport\": \"false\"}}
    }]
  }"
}

deploy_regional() {  # $1 = distribution ID, or empty before the distribution exists
  for r in "${REGIONS[@]}"; do
    echo "== regional stack ($r)"
    BUCKET="$PROJECT-artifacts-$ACCT-$r"
    prepare_bucket "$BUCKET" "$r"
    aws s3 cp --only-show-errors build/code.zip "s3://$BUCKET/code-$HASH.zip" --region "$r"
    PRIMARY_FLAG=false; [[ "$r" == "$PRIMARY" ]] && PRIMARY_FLAG=true
    aws cloudformation deploy --region "$r" --stack-name "$PREFIX-regional" \
      --template-file infra/regional.yaml \
      --parameter-overrides "Prefix=$PREFIX" \
        "IsPrimaryRegion=$PRIMARY_FLAG" "PrimaryKeyArn=$KEY_ARN" "KeyId=$KEY_ID" \
        "TableName=$TABLE" "LookupRoleArn=$LOOKUP_ROLE" "DirectoryRoleArn=$DIRECTORY_ROLE" \
        "DirectoryRegions=$REGION_LIST" "CodeBucket=$BUCKET" "CodeKey=code-$HASH.zip" \
        "DistributionId=$1" \
      --tags "Project=$PROJECT" --no-fail-on-empty-changeset
    # A changed API definition only reaches the stage through a new deployment.
    aws apigateway create-deployment --region "$r" --stage-name poc \
      --rest-api-id "$(out "$r" "$PREFIX-regional" ApiId)" >/dev/null
  done
}

# The function URLs must exist before the distribution, and the distribution before
# the permissions that let it call them. On a first deployment that means two passes.
DIST=$(out "$EDGE_REGION" "$PREFIX-edge" DistributionId)
deploy_regional "$DIST"

echo "== public entry ($EDGE_REGION): CloudFront + WAF"
DOMAINS=""
for r in "${REGIONS[@]}"; do DOMAINS="$DOMAINS${DOMAINS:+,}$(out "$r" "$PREFIX-regional" LookupUrlDomain)"; done
aws cloudformation deploy --region "$EDGE_REGION" --stack-name "$PREFIX-edge" \
  --template-file infra/edge.yaml \
  --parameter-overrides "Prefix=$PREFIX" "Regions=$REGION_LIST" "OriginDomains=$DOMAINS" "RateLimit=$RATE_LIMIT" \
  --tags "Project=$PROJECT" --no-fail-on-empty-changeset

NEW_DIST=$(out "$EDGE_REGION" "$PREFIX-edge" DistributionId)
if [[ "$NEW_DIST" != "$DIST" ]]; then
  echo "== allow the new distribution to call the lookup function URLs"
  deploy_regional "$NEW_DIST"
fi

echo "== outputs"
{
  echo "{"
  echo "  \"prefix\": \"$PREFIX\","
  echo "  \"table\": \"$TABLE\", \"key_id\": \"$KEY_ID\", \"primary_region\": \"$PRIMARY\","
  echo "  \"lookup_url\": \"$(out "$EDGE_REGION" "$PREFIX-edge" LookupUrl)\", \"distribution_id\": \"$NEW_DIST\","
  echo "  \"regions\": {"
  sep=""
  for r in "${REGIONS[@]}"; do
    printf '%s    "%s": {"api": "%s", "api_id": "%s", "lookup_function_url": "https://%s"}' "$sep" "$r" \
      "$(out "$r" "$PREFIX-regional" ApiUrl)" "$(out "$r" "$PREFIX-regional" ApiId)" "$(out "$r" "$PREFIX-regional" LookupUrlDomain)"
    sep=$',\n'
  done
  printf '\n  }\n}\n'
} > outputs.json
cat outputs.json
