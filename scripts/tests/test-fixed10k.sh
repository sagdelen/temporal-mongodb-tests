#!/bin/bash
set -euo pipefail
command -v jq > /dev/null || { echo "jq is required for fixed-result checks"; exit 1; }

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
iterations=""
result_file=""
while (( $# )); do
    case "$1" in
        --iterations) shift; iterations=$1 ;;
        --export-result-file) shift; result_file=$1 ;;
    esac
    shift
done
if [[ "${GO_WAIT_SAMPLES:-false}" == "true" ]]; then
    for i in {1..100}; do
        if [[ -f "$FIXED_RESULTS_DIR/resource-usage.log" ]] &&
           (( $(grep -c 'CPU sample' "$FIXED_RESULTS_DIR/resource-usage.log") >= 2 )); then break; fi
        /bin/sleep 0.02
    done
    if (( $(grep -c 'CPU sample' "$FIXED_RESULTS_DIR/resource-usage.log") < 2 )); then exit 8; fi
fi
if [[ "${GO_NO_RESULT:-false}" == "true" ]]; then exit 0; fi
if [[ -n "${FAKE_RESULT:-}" ]]; then
    printf '%s\n' "$FAKE_RESULT" > "$result_file"
else
    printf '{"outcome":"passed","iterations":{"started":%s,"succeeded":%s,"failed":0}}\n' "$iterations" "$iterations" > "$result_file"
fi
EOF
cat > "$test_dir/bin/docker" <<'EOF'
#!/bin/bash
echo container sample
EOF
cat > "$test_dir/bin/vmstat" <<'EOF'
#!/bin/bash
echo CPU sample
EOF
cat > "$test_dir/bin/free" <<'EOF'
#!/bin/bash
echo memory sample
EOF
cat > "$test_dir/bin/df" <<'EOF'
#!/bin/bash
echo disk usage sample
EOF
cat > "$test_dir/bin/cat" <<'EOF'
#!/bin/bash
if [[ "$1" == "/proc/diskstats" ]]; then echo disk IO sample; else /bin/cat "$@"; fi
EOF
cat > "$test_dir/bin/sleep" <<'EOF'
#!/bin/bash
if [[ "$1" == 60 ]]; then /bin/sleep 0.02; else /bin/sleep "$@"; fi
EOF
chmod +x "$test_dir/bin/"*
export PATH="$test_dir/bin:$PATH" TEST_DIR="$test_dir"
export FIXED_RESULTS_DIR="$test_dir/results" LOAD_TEST_SUMMARY="$test_dir/summary"
GO_WAIT_SAMPLES=true CUSTOM_ITERATIONS=100 bash "$test_dir/scripts/run-load.sh" fixed10k 100 1 > "$test_dir/output"
grep -Fx -- '--iterations' "$test_dir/args"
grep -Fx -- '10000' "$test_dir/args"
grep -Fx -- '50' "$test_dir/args"
grep -Fx -- '18h' "$test_dir/args"
if grep -Fx -- '--duration' "$test_dir/args"; then exit 1; fi
grep -F '| 10000 | 50 |' "$test_dir/summary"
for sample in 'CPU sample' 'container sample' 'memory sample' 'disk usage sample' 'disk IO sample'; do
    if (( $(grep -c "$sample" "$FIXED_RESULTS_DIR/resource-usage.log") < 2 )); then
        echo "Missing periodic diagnostics: $sample"; exit 1
    fi
done
bash "$test_dir/scripts/run-load.sh" fixed100 > "$test_dir/output"
grep -Fx -- '100' "$test_dir/args"
grep -Fx -- '50' "$test_dir/args"
grep -Fx -- '15m' "$test_dir/args"
grep -F '| 100 | 50 |' "$test_dir/summary"
if GO_FAIL=true bash "$test_dir/scripts/run-load.sh" fixed10k > "$test_dir/output" 2>&1; then
    echo "Omes failure ignored"; exit 1
fi
if FAKE_RESULT='{"outcome":"passed","iterations":{"started":10000,"succeeded":9999,"failed":0}}' bash "$test_dir/scripts/run-load.sh" fixed10k > "$test_dir/output" 2>&1; then
    echo "Incomplete result accepted"; exit 1
fi
if FAKE_RESULT='{"outcome":"passed","iterations":{"started":100,"succeeded":100,"failed":0}}' bash "$test_dir/scripts/run-load.sh" fixed10k > "$test_dir/output" 2>&1; then
    echo "Smoke result accepted as 10k"; exit 1
fi
if FAKE_RESULT='{"outcome":"passed","iterations":{"started":100,"succeeded":99,"failed":1}}' bash "$test_dir/scripts/run-load.sh" fixed100 > "$test_dir/output" 2>&1; then
    echo "Failed smoke iteration accepted"; exit 1
fi
if GO_NO_RESULT=true bash "$test_dir/scripts/run-load.sh" fixed100 > "$test_dir/output" 2>&1; then
    echo "Missing result accepted"; exit 1
fi
echo "Fixed 10k, smoke, and periodic diagnostics tests passed"
