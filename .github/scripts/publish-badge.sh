#!/usr/bin/env bash
# Usage: .github/scripts/publish-badge.sh <badge.svg> <name on the branch>
# Commits a badge to the badges branch, which holds the README's badges and nothing
# else, from a checkout of this repo whose token may push.
set -euo pipefail

badge=$1
name=$2

git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
if git ls-remote --exit-code --heads origin badges > /dev/null; then
  git fetch --quiet --depth 1 origin badges
  git switch --quiet --force-create badges FETCH_HEAD
else
  git switch --quiet --orphan badges
fi

cp "$badge" "$name"
git add "$name"
if git diff --cached --quiet; then
  echo "$name is unchanged"
  exit 0
fi
git commit --quiet --message "Update $name from ${GITHUB_SHA:0:7}"
git push --quiet origin badges
echo "Published $name"
