#!/usr/bin/env bash
# Bring origin/main into the current commit before a push, OUR side winning every
# conflict (the bot's data files are the authority). `merge -X ours` alone does not
# cover "deleted here, modified there": a closed job's tailored-CV PDF removed by one
# run and remade by another made the merge fail, the retry loop gave up, and a whole
# run's results were lost. Here a file we deleted stays deleted, and any other
# conflicted file takes our version.
git fetch origin main || exit 1
if git merge -X ours --no-edit origin/main; then
  exit 0
fi
for f in $(git diff --name-only --diff-filter=U); do
  if git cat-file -e "HEAD:$f" 2>/dev/null; then
    git checkout --ours -- "$f" && git add -- "$f"
  else
    git rm -q -- "$f"
  fi
done
git commit -q --no-edit || { git merge --abort || true; exit 1; }
