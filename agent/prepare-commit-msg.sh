#!/bin/bash
# Link each commit to its task without publishing internal workflow details.

COMMIT_MSG_FILE=$1

if [ -z "${TASK_ID}" ]; then
  echo "[prepare-commit-msg] WARNING: TASK_ID not set, skipping task attribution" >&2
  exit 0
fi

# Keep existing trailers such as Co-Authored-By in the final paragraph.
# --no-divider lets the commit body contain a line of three dashes.
git interpret-trailers --in-place --no-divider --if-exists doNothing \
  --trailer "Task-Id: ${TASK_ID}" \
  "$COMMIT_MSG_FILE"
