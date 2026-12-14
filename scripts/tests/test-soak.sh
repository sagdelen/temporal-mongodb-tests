#!/bin/bash
set -euo pipefail

test_dir=$(mktemp -d)
trap 'rm -rf "$test_dir"' EXIT
mkdir -p "$test_dir/scripts" "$test_dir/omes/repo" "$test_dir/bin"
cp "$(dirname "$0")/../run-load.sh" "$test_dir/scripts/run-load.sh"

cat > "$test_dir/bin/git" <<'EOF'
#!/bin/bash
echo test-revision
EOF
cat > "$test_dir/bin/go" <<'EOF'
#!/bin/bash
printf '%s\n' "$@" > "$TEST_DIR/args"
if [[ "${GO_FAIL:-false}" == "true" ]]; then exit 7; fi
while (( $# )); do
    if [[ "$1" == "--export-result-file" ]]; then
        shift
        printf '%s\n' "${FAKE_RESULT:-{\"outcome\":\"passed\",\"iterations\":{\"started\":2,\"succeeded\":2,\"failed\":0}}}" > "$1"
        break
    fi
    shift
done
EOF
cat > "$test_dir/bin/jq" <<'EOF'
#!/bin/bash
python -c '
import json, sys
try:
    data = json.load(open(sys.argv[1]))
    i = data["iterations"]
    if sys.argv[2] == "-e":
        sys.exit(not (data["outcome"] == "passed" and i["started"] > 0 and i["failed"] == 0 and i["started"] == i["succeeded"]))
    print(i["succeeded"])
except (OSError, ValueError, KeyError, TypeError):
    sys.exit(1)
' "${@: -1}" "$1"
EOF
cat > "$test_dir/bin/docker" <<'EOF'
#!/bin/bash
exit 0
EOF
chmod +x "$test_dir/bin/"*
export PATH="$test_dir/bin:$PATH" TEST_DIR="$test_dir"
export SOAK_RESULTS_DIR="$test_dir/results" LOAD_TEST_SUMMARY="$test_dir/summary"

SOAK_DURATION_MINUTES=1 SOAK_CONCURRENCY=100 bash "$test_dir/scripts/run-load.sh" soak > "$test_dir/output"
grep -Fx -- '--duration' "$test_dir/args"
grep -Fx -- '1m' "$test_dir/args"
grep -Fx -- '21m' "$test_dir/args"
grep -Fx -- '100' "$test_dir/args"
if grep -Fx -- '--iterations' "$test_dir/args"; then exit 1; fi
grep -F '| 2 | 100 |' "$test_dir/summary"

SOAK_DURATION_MINUTES=300 bash "$test_dir/scripts/run-load.sh" soak > "$test_dir/output"
grep -Fx -- '300m' "$test_dir/args"
grep -Fx -- '320m' "$test_dir/args"

for duration in 0 301 invalid; do
    if SOAK_DURATION_MINUTES="$duration" bash "$test_dir/scripts/run-load.sh" soak > "$test_dir/output" 2>&1; then
        echo "Invalid duration accepted: $duration"
        exit 1
    fi
done
if SOAK_CONCURRENCY=0 bash "$test_dir/scripts/run-load.sh" soak > "$test_dir/output" 2>&1; then
    echo "Invalid concurrency accepted"
    exit 1
fi
if GO_FAIL=true bash "$test_dir/scripts/run-load.sh" soak > "$test_dir/output" 2>&1; then
    echo "Omes failure ignored"
    exit 1
fi
if FAKE_RESULT='{"outcome":"passed","iterations":{"started":2,"succeeded":1,"failed":0}}' bash "$test_dir/scripts/run-load.sh" soak > "$test_dir/output" 2>&1; then
    echo "Incomplete result accepted"
    exit 1
fi
if FAKE_RESULT='{"outcome":"passed","iterations":{"started":0,"succeeded":0,"failed":0}}' bash "$test_dir/scripts/run-load.sh" soak > "$test_dir/output" 2>&1; then
    echo "Empty result accepted"
    exit 1
fi
echo "Soak runner tests passed"
