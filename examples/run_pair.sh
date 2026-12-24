#!/bin/sh
# Run the example producer and a consumer together and check what came through.
#   run_pair.sh <producer> <consumer command...>
set -eu

producer=$1
shift
name=/shuttle-example.$$
out=$(mktemp)
consumer_pid=

cleanup() {
    if [ -n "$consumer_pid" ]; then kill "$consumer_pid" 2>/dev/null || :; fi
    rm -f "$out"
}
trap cleanup EXIT

# The producer fills tensor k with 100k, 100k+1, 100k, ... so its mean is
# 100k + 0.5: a wrong, missing or reordered tensor changes the output.
expected=$(
    k=0
    while [ "$k" -lt 8 ]; do
        echo "tensor $k: 1024 floats, mean $((k * 100)).50"
        k=$((k + 1))
    done
    echo "consumer: received 8 tensors"
)
check_output() {
    cat "$out"
    if [ "$(cat "$out")" != "$expected" ]; then
        printf 'FAIL: %s: unexpected output; wanted:\n%s\n' "$1" "$expected" >&2
        exit 1
    fi
}

# Consumer first, so that it has to wait for the producer.
"$@" "$name" >"$out" &
consumer_pid=$!
sleep 1
"$producer" "$name"
status=0
wait "$consumer_pid" || status=$?
consumer_pid=
if [ "$status" -ne 0 ]; then
    echo "FAIL: consumer exited with $status" >&2
    exit 1
fi
check_output "consumer first"

# Producer first, run to completion. This also proves the consumer above removed
# the channel: creating one under a name still in use fails.
"$producer" "$name"
"$@" "$name" >"$out"
check_output "producer first"
echo PASS
