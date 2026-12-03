#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
#
# Remove everything deploy.sh created.
#
#   ./destroy.sh [--prefix NAME]     (default prefix: gad)
#
# Deleting the CloudFront distribution takes several minutes. The KMS keys go into a
# 7-day pending-deletion window. The directory table and every record in it are deleted.
set -euo pipefail
PRIMARY=us-west-2
REGIONS=(us-west-2 eu-west-1 ap-northeast-1)
EDGE_REGION=us-east-1
PREFIX=gad
while [[ $# -gt 0 ]]; do
  case "$1" in
    --prefix) PREFIX="$2"; shift ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
  shift
done
if [[ ! "$PREFIX" =~ ^[a-z][a-z0-9-]{1,15}$ ]]; then
  echo "--prefix must be 2 to 16 characters: lower-case letters, digits and hyphens, starting with a letter" >&2
  exit 2
fi
ACCT=$(aws sts get-caller-identity --query Account --output text)

aws cloudformation delete-stack --region "$EDGE_REGION" --stack-name "$PREFIX-edge"
aws cloudformation wait stack-delete-complete --region "$EDGE_REGION" --stack-name "$PREFIX-edge"
for r in "${REGIONS[@]}"; do
  aws cloudformation delete-stack --region "$r" --stack-name "$PREFIX-regional"
done
for r in "${REGIONS[@]}"; do
  aws cloudformation wait stack-delete-complete --region "$r" --stack-name "$PREFIX-regional"
  aws s3 rb "s3://$PREFIX-poc-artifacts-$ACCT-$r" --force --region "$r" || true
done
for s in "$PREFIX-global" "$PREFIX-table"; do
  aws cloudformation delete-stack --region "$PRIMARY" --stack-name "$s"
  aws cloudformation wait stack-delete-complete --region "$PRIMARY" --stack-name "$s"
done
echo "done"
