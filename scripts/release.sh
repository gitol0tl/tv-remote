#!/usr/bin/env bash
# Maintainer release: snapshot the development branch into the public release branch.
#
#   scripts/release.sh X.Y.Z [--push]
#
# Development happens on SOURCE_BRANCH (default: main) with its full history. The public branch
# RELEASE_BRANCH (default: release) only gets one signed commit per release whose tree is exactly
# the development tree minus the paths in .release-exclude (private notes, e.g. internal/), so neither
# development history nor private files are published.
# The commit and the tag vX.Y.Z are signed with release.signingkey (SSH, e.g. "key::ssh-ed25519 AAAA...")
# as release.name / release.email, all read from git config (required: no fallback to user.*, so a private
# identity never ends up in the public history).
#
# --push pushes the release branch and tag to the remote "origin" and as main to the remote "public"
# (with release.sshCommand for the public push if set, e.g. to pick the right key from an SSH agent).
set -euo pipefail

v=${1:-}
push=${2:-}
src=${SOURCE_BRANCH:-main}
rel=${RELEASE_BRANCH:-release}

die() { echo "release: $*" >&2; exit 1; }
[[ $v =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "usage: $0 X.Y.Z [--push]"
[[ -z $push || $push == --push ]] || die "unknown option: $push"
cd "$(git rev-parse --show-toplevel)"
[[ -z $(git status --porcelain) ]] || die "working tree not clean"
git rev-parse -q --verify "refs/tags/v$v" >/dev/null && die "tag v$v exists"

show() { git show "$src:$1"; }
show tv_remote/__init__.py | grep -qx "__version__ = '$v'" || die "$src: tv_remote/__init__.py is not $v"
show charts/tv-remote/Chart.yaml | grep -qx "version: $v" || die "$src: Chart.yaml version is not $v"
show charts/tv-remote/Chart.yaml | grep -qx "appVersion: \"$v\"" || die "$src: Chart.yaml appVersion is not $v"
notes=$(show CHANGELOG.md | awk -v v="$v" '/^## /{p = index($0, "[" v "]") > 0; next} p')
[[ -n ${notes//[[:space:]]/} ]] || die "$src: CHANGELOG.md has no section [$v]"

name=$(git config release.name) || die "set git config release.name"
email=$(git config release.email) || die "set git config release.email"
key=$(git config release.signingkey) || die "set git config release.signingkey"
as=(-c "user.name=$name" -c "user.email=$email" -c "user.signingkey=$key" -c gpg.format=ssh)

# development tree without the excluded paths (temporary index, the working tree is not touched)
idx=$(mktemp); trap 'rm -f "$idx"' EXIT
GIT_INDEX_FILE=$idx git read-tree "$src"
excl=$(show .release-exclude 2>/dev/null | sed -e 's/#.*//' -e 's/[[:space:]]*$//' | grep -v '^$' || true)
while IFS= read -r p; do
  [[ -n $p ]] || continue
  # a pattern without match is probably a typo that would publish what it was meant to hide
  [[ -n $(GIT_INDEX_FILE=$idx git ls-files -- "$p") ]] || die ".release-exclude: '$p' matches nothing in $src"
  GIT_INDEX_FILE=$idx git rm -r -q --cached -- "$p"
done <<< "$excl"
GIT_INDEX_FILE=$idx git rm -q --cached --ignore-unmatch -- .release-exclude
tree=$(GIT_INDEX_FILE=$idx git write-tree)
while IFS= read -r p; do
  [[ -z $p ]] || [[ -z $(git ls-tree -r --name-only "$tree" -- "$p") ]] || die "excluded path left in tree: $p"
done <<< "$excl"
parent=()
old=$(git rev-parse -q --verify "refs/heads/$rel" || true)
if [[ -n $old ]]; then
  [[ $(git rev-parse "$old^{tree}") != "$tree" ]] || die "$rel already has this tree"
  parent=(-p "$old")
fi

export GIT_AUTHOR_NAME=$name GIT_AUTHOR_EMAIL=$email GIT_COMMITTER_NAME=$name GIT_COMMITTER_EMAIL=$email
commit=$(printf 'Release v%s\n\n%s\n' "$v" "$notes" | git "${as[@]}" commit-tree -S "$tree" "${parent[@]}")
# tag first: if signing the tag fails, the release branch is untouched and the script can simply run again
git "${as[@]}" tag -s "v$v" "$commit" -m "tv-remote v$v"
git update-ref "refs/heads/$rel" "$commit" "$old"
git verify-commit "$commit" >/dev/null 2>&1 || echo "release: note: could not verify the commit signature locally (allowed_signers?)" >&2

echo "release: $rel -> $(git rev-parse --short "$commit") (tag v$v)"
if [[ $push == --push ]]; then
  git push origin "$rel" "v$v"
  pubssh=$(git config release.sshCommand || true)
  git ${pubssh:+-c "core.sshCommand=$pubssh"} push public "$rel:main" "v$v"
else
  echo "push with:"
  echo "  git push origin $rel v$v"
  echo "  git push public $rel:main v$v"
fi
