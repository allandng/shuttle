#!/bin/sh
# Refuse a release whose tag does not describe the source it would publish.
#   check-release-tag.sh <tag> <commit>
# Run from the repository root.
set -eu

tag=$1
commit=$2

fail() {
    echo "error: $*" >&2
    exit 1
}

# grep matches per line, so rule out a multi-line value first.
[ "$(printf '%s' "$tag" | wc -l)" -eq 0 ] || fail "the tag contains a newline"
printf '%s\n' "$tag" | grep -Eqx 'v[0-9]+\.[0-9]+\.[0-9]+' ||
    fail "tag '$tag' is not of the form vX.Y.Z"
version=${tag#v}

check() {  # <file> <version found in it>
    [ "$2" = "$version" ] || fail "tag is $tag but $1 says '$2'"
    echo "ok: $1 is $2"
}
check CMakeLists.txt \
    "$(sed -n 's/^project(shuttle VERSION \([0-9.]*\).*/\1/p' CMakeLists.txt)"
# The bindings are released in step with the library.
check bindings/python/pyproject.toml \
    "$(sed -n 's/^version = "\(.*\)"/\1/p' bindings/python/pyproject.toml)"
check bindings/rust/Cargo.toml \
    "$(sed -n 's/^version = "\(.*\)"/\1/p' bindings/rust/Cargo.toml)"

# If the tag exists already, `gh release create --target` ignores the commit and
# publishes the tag's own, which is not necessarily the one CI is testing. The
# peeled ^{} line, present for annotated tags, sorts last and names the commit.
refs=$(git ls-remote origin "refs/tags/$tag" "refs/tags/$tag^{}")
existing=$(printf '%s\n' "$refs" | tail -n 1 | cut -f 1)
if [ -n "$existing" ] && [ "$existing" != "$commit" ]; then
    fail "$tag already exists at $existing, not at $commit"
fi
echo "ok: $tag releases $commit"
