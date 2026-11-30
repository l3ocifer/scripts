#!/bin/bash
# Kept for old habits: `createwebsite.sh` now runs the one supported website
# creator, ~/.scripts/.python-scripts/create-website.py (the `website` alias).
# The old shell version made GitHub the origin and put the GitHub token in the
# remote URL; the Python script makes Forgejo the origin and GitHub only a push
# mirror (homelab docs/github-footprint.md). Its git history has the old code.
exec "$HOME/.scripts/.python-scripts/create-website.py" "$@"
