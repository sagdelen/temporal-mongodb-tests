#!/bin/bash
# =============================================================================
# Temporal MongoDB - Load Test Runner
# =============================================================================
# Validates MongoDB persistence under load using Temporal's official load
# generator (omes). Tests workflow scheduling, history persistence, and
# task dispatch at various throughput levels.
#
# Usage:
#   ./run-load.sh [mode]
#
# Modes:
#   quick     - 100 iterations (~10s)     - Development sanity check
#   standard  - ~600 iterations (~2min)   - PR/Release validation
#   full      - Extended stress (~5min)   - Comprehensive validation
#   nightly   - 2,500 throughput_stress iterations
#   weekly    - 9,500 throughput_stress iterations (local, unsharded)
#   soak      - Duration-based throughput_stress in one environment
#   fixed10k  - 10,000 throughput_stress iterations in one environment
#   fixed100  - 100 fixed outer iterations for the separate smoke workflow
#
# =============================================================================
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(dirname "$SCRIPT_DIR")"

# Colors
GREEN='\033[0;32m'
YELLOW='\033[0;33m'
RED='\033[0;31m'
BLUE='\033[0;34m'
NC='\033[0m'

log_info() { echo -e "${GREEN}[INFO]${NC} $1"; }
log_warn() { echo -e "${YELLOW}[WARN]${NC} $1"; }
log_error() { echo -e "${RED}[ERROR]${NC} $1"; }
log_section() { echo -e "\n${BLUE}━━━ $1 ━━━${NC}"; }

# Configuration
NAMESPACE="${NAMESPACE:-temporal-mongodb}"
TEMPORAL_ADDRESS="${TEMPORAL_ADDRESS:-localhost:7233}"
LANGUAGE="go"
MODE="${1:-quick}"
CUSTOM_ITERATIONS="${2:-100}"
CUSTOM_CONCURRENCY="${3:-50}"
SOAK_DURATION_MINUTES="${SOAK_DURATION_MINUTES:-300}"
SOAK_CONCURRENCY="${SOAK_CONCURRENCY:-50}"
SOAK_RESULTS_DIR="${SOAK_RESULTS_DIR:-/tmp/temporal-soak}"

# Debug mode (set DEBUG_LOGS=true for verbose output)
LOG_LEVEL="info"
if [[ "${DEBUG_LOGS:-false}" == "true" ]]; then
    LOG_LEVEL="debug"
    log_warn "Debug logging enabled - verbose output"
fi

OMES_DIR="$ROOT_DIR/omes/repo"
SUMMARY_FILE="${LOAD_TEST_SUMMARY:-/tmp/load-test-summary.md}"

# Initialize summary
TOTAL_WORKFLOWS=0
TOTAL_DURATION=0
PHASES=()

# Clone omes if needed
if [ ! -d "$OMES_DIR" ]; then
    log_info "Cloning omes..."
    mkdir -p "$ROOT_DIR/omes"
    git clone --recursive https://github.com/temporalio/omes.git "$OMES_DIR"
fi

cd "$OMES_DIR"

# Track background worker PIDs for cleanup
WORKER_PIDS=()

cleanup_workers() {
    for pid in "${WORKER_PIDS[@]}"; do
        if kill -0 "$pid" 2>/dev/null; then
            kill "$pid" 2>/dev/null || true
            wait "$pid" 2>/dev/null || true
        fi
    done
    WORKER_PIDS=()
}

trap cleanup_workers EXIT

add_phase() {
    local phase=$1
    local scenario=$2
    local iterations=$3
    local concurrent=$4
    local duration=$5
    local workflows=$6
    local note=$7
    
    PHASES+=("$phase|$scenario|$iterations|$concurrent|$duration|$workflows|$note")
    if [[ "$workflows" =~ ^[0-9]+$ ]]; then
        TOTAL_WORKFLOWS=$((TOTAL_WORKFLOWS + workflows))
    fi
    TOTAL_DURATION=$((TOTAL_DURATION + duration))
}

run_scenario() {
    local scenario=$1
    local iterations=$2
    local concurrent=${3:-10}
    local options=$4
    local phase_num=$5
    local run_id="mongo-$(date +%s)-$RANDOM"
    
    log_info "Scenario: $scenario"
    log_info "  Iterations: $iterations | Concurrency: $concurrent"
    
    local start_time=$(date +%s)
    
    go run ./cmd/omes run-scenario-with-worker \
        --scenario "$scenario" \
        --language "$LANGUAGE" \
        --server-address "$TEMPORAL_ADDRESS" \
        --namespace "$NAMESPACE" \
        --run-id "$run_id" \
        --iterations "$iterations" \
        --max-concurrent "$concurrent" \
        --log-level "$LOG_LEVEL" \
        --do-not-register-search-attributes \
        $options
    
    local end_time=$(date +%s)
    local duration=$((end_time - start_time))
    log_info "  ✓ Completed in ${duration}s"
    
    # Calculate workflows based on scenario
    local workflows=$iterations
    if [[ "$scenario" == "throughput_stress" ]]; then
        workflows=$((iterations * 14))
    fi
    
    add_phase "$phase_num" "$scenario" "$iterations" "$concurrent" "$duration" "$workflows" ""
}

run_scenario_multi_tq() {
    local scenario=$1
    local iterations=$2
    local concurrent=$3
    local tq_count=$4
    local phase_num=$5
    local run_id="mongo-mtq-$(date +%s)-$RANDOM"
    
    log_info "Scenario: $scenario (multi-task-queue)"
    log_info "  Iterations: $iterations | Concurrency: $concurrent | Task Queues: $tq_count"
    
    local start_time=$(date +%s)
    
    log_info "  Starting worker for $tq_count task queues..."
    go run ./cmd/omes run-worker \
        --scenario "$scenario" \
        --language "$LANGUAGE" \
        --server-address "$TEMPORAL_ADDRESS" \
        --namespace "$NAMESPACE" \
        --run-id "$run_id" \
        --task-queue-suffix-index-start 0 \
        --task-queue-suffix-index-end $((tq_count - 1)) \
        --log-level "$LOG_LEVEL" &
    local worker_pid=$!
    WORKER_PIDS+=($worker_pid)
    
    sleep 2
    
    go run ./cmd/omes run-scenario \
        --scenario "$scenario" \
        --server-address "$TEMPORAL_ADDRESS" \
        --namespace "$NAMESPACE" \
        --run-id "$run_id" \
        --iterations "$iterations" \
        --max-concurrent "$concurrent" \
        --log-level "$LOG_LEVEL" \
        --do-not-register-search-attributes \
        --option "task-queue-count=$tq_count"
    
    kill "$worker_pid" 2>/dev/null || true
    wait "$worker_pid" 2>/dev/null || true
    WORKER_PIDS=("${WORKER_PIDS[@]/$worker_pid}")
    
    local end_time=$(date +%s)
    local duration=$((end_time - start_time))
    log_info "  ✓ Completed in ${duration}s"
    
    add_phase "$phase_num" "$scenario" "$iterations" "$concurrent" "$duration" "$iterations" "$tq_count task queues"
}

run_duration_scenario() {
    local scenario=$1
    local test_duration=$2
    local phase_num=$3
    local run_id="mongo-stress-$(date +%s)-$RANDOM"
    
    log_info "Scenario: $scenario (duration: $test_duration)"
    
    local start_time=$(date +%s)
    
    go run ./cmd/omes run-scenario-with-worker \
        --scenario "$scenario" \
        --language "$LANGUAGE" \
        --server-address "$TEMPORAL_ADDRESS" \
        --namespace "$NAMESPACE" \
        --run-id "$run_id" \
        --duration "$test_duration" \
        --log-level "$LOG_LEVEL" \
        --do-not-register-search-attributes
    
    local end_time=$(date +%s)
    local duration=$((end_time - start_time))
    log_info "  ✓ Completed in ${duration}s"
    
    add_phase "$phase_num" "$scenario" "-" "-" "$duration" "~" "duration: $test_duration"
}

run_soak() {
    if [[ ! "$SOAK_DURATION_MINUTES" =~ ^[1-9][0-9]{0,2}$ ]] || (( SOAK_DURATION_MINUTES > 300 )); then
        log_error "SOAK_DURATION_MINUTES must be an integer between 1 and 300"
        return 1
    fi
    if [[ ! "$SOAK_CONCURRENCY" =~ ^[1-9][0-9]{0,5}$ ]]; then
        log_error "SOAK_CONCURRENCY must be a positive integer"
        return 1
    fi

    mkdir -p "$SOAK_RESULTS_DIR"
    local run_id="mongo-soak-$(date +%s)-$RANDOM"
    local result_file="$SOAK_RESULTS_DIR/$run_id-result.json"
    local log_file="$SOAK_RESULTS_DIR/$run_id-omes.log"
    local stats_file="$SOAK_RESULTS_DIR/$run_id-container-stats.log"
    local metrics_file="$SOAK_RESULTS_DIR/$run_id-omes-metrics.log"
    local start_time
    start_time=$(date +%s)

    log_info "Duration: ${SOAK_DURATION_MINUTES}m | Concurrency: $SOAK_CONCURRENCY"
    log_info "Omes revision: $(git rev-parse HEAD)"
    log_info "Omes output: $log_file"
    go run ./cmd/omes run-scenario-with-worker \
        --scenario throughput_stress \
        --language "$LANGUAGE" \
        --server-address "$TEMPORAL_ADDRESS" \
        --namespace "$NAMESPACE" \
        --run-id "$run_id" \
        --duration "${SOAK_DURATION_MINUTES}m" \
        --timeout "$((SOAK_DURATION_MINUTES + 20))m" \
        --max-concurrent "$SOAK_CONCURRENCY" \
        --log-level "$LOG_LEVEL" \
        --do-not-register-search-attributes \
        --prom-listen-address 127.0.0.1:19090 \
        --export-result-file "$result_file" \
        --export-result-interval 1m > "$log_file" 2>&1 &
    local omes_pid=$!
    WORKER_PIDS+=("$omes_pid")

    (
        while kill -0 "$omes_pid" 2>/dev/null; do
            echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')]" >> "$stats_file"
            if ! timeout 15s docker stats --no-stream temporal-mongodb-server temporal-mongodb-db >> "$stats_file" 2>&1; then
                log_warn "Container stats collection failed; see $stats_file"
            fi
            if metrics=$(curl --noproxy '*' --silent --fail --max-time 10 http://127.0.0.1:19090/metrics); then
                printf '# %s\n%s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$metrics" >> "$metrics_file"
            else
                log_warn "Omes metrics endpoint not yet available or scrape failed"
            fi
            if [ -s "$result_file" ]; then
                echo "Omes progress: $(jq -c '{outcome, iterations}' "$result_file")"
            fi
            sleep 60
        done
    ) &
    local monitor_pid=$!
    WORKER_PIDS+=("$monitor_pid")

    local status=0
    wait "$omes_pid" || status=$?
    kill "$monitor_pid" 2>/dev/null || true
    wait "$monitor_pid" 2>/dev/null || true
    WORKER_PIDS=()
    if (( status != 0 )); then
        log_error "Omes failed with exit code $status"
        tail -100 "$log_file"
        return "$status"
    fi
    if ! jq -e '.outcome == "passed" and .iterations.started > 0 and .iterations.failed == 0 and .iterations.started == .iterations.succeeded' "$result_file" > /dev/null; then
        log_error "Omes result is missing, invalid, or incomplete: $result_file"
        return 1
    fi

    local duration=$(( $(date +%s) - start_time ))
    local iterations
    iterations=$(jq -r '.iterations.succeeded' "$result_file")
    add_phase 1 "throughput_stress" "$iterations" "$SOAK_CONCURRENCY" "$duration" "~" "load: ${SOAK_DURATION_MINUTES}m; see omes result for counts"
}

run_fixed() {
    local iterations=$1
    local scenario_timeout=$2
    local results_dir="${FIXED_RESULTS_DIR:-/tmp/temporal-$MODE}"
    local result_file="$results_dir/omes-result.json"
    local stats_file="$results_dir/resource-usage.log"
    local run_id="mongo-$MODE-$(date +%s)-$RANDOM"
    local start_time
    mkdir -p "$results_dir"
    rm -f "$result_file" "$stats_file"
    start_time=$(date +%s)
    log_info "Omes revision: $(git rev-parse HEAD)"
    go run ./cmd/omes run-scenario-with-worker \
        --scenario throughput_stress \
        --language "$LANGUAGE" \
        --server-address "$TEMPORAL_ADDRESS" \
        --namespace "$NAMESPACE" \
        --run-id "$run_id" \
        --iterations "$iterations" \
        --max-concurrent 50 \
        --timeout "$scenario_timeout" \
        --log-level "$LOG_LEVEL" \
        --do-not-register-search-attributes \
        --export-result-file "$result_file" \
        --export-result-interval 1m &
    local omes_pid=$!
    WORKER_PIDS+=("$omes_pid")
    (
        sleep_pid=""
        trap 'exit 0' TERM INT
        trap 'if [[ -n "$sleep_pid" ]]; then kill "$sleep_pid" 2>/dev/null || true; wait "$sleep_pid" 2>/dev/null || true; fi' EXIT
        while kill -0 "$omes_pid" 2>/dev/null; do
            {
                echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')]"
                if ! timeout 15s docker stats --no-stream temporal-mongodb-server temporal-mongodb-db; then
                    log_warn "Container stats unavailable"
                fi
                if ! timeout 5s vmstat 1 2; then log_warn "CPU statistics unavailable"; fi
                if ! free -b; then log_warn "Memory statistics unavailable"; fi
                if ! df -h; then log_warn "Disk usage unavailable"; fi
                if ! cat /proc/diskstats; then log_warn "Disk I/O statistics unavailable"; fi
            } >> "$stats_file" 2>&1
            sleep 60 &
            sleep_pid=$!
            wait "$sleep_pid" || true
            sleep_pid=""
        done
    ) &
    local monitor_pid=$!
    WORKER_PIDS+=("$monitor_pid")
    local status=0
    wait "$omes_pid" || status=$?
    kill "$monitor_pid" 2>/dev/null || true
    wait "$monitor_pid" 2>/dev/null || true
    WORKER_PIDS=()
    if (( status != 0 )); then
        log_error "Omes failed with exit code $status"
        return "$status"
    fi
    if ! jq -e ".outcome == \"passed\" and .iterations.started == $iterations and .iterations.succeeded == $iterations and .iterations.failed == 0" "$result_file" > /dev/null; then
        log_error "Omes result is missing, invalid, or incomplete: $result_file"
        return 1
    fi
    add_phase 1 "throughput_stress" "$iterations" 50 "$(( $(date +%s) - start_time ))" "~" "see omes result for counts"
}

# Upstream-compatible throughput_stress runner
write_summary() {
    cat > "$SUMMARY_FILE" << EOF
### 📊 Load Test Results

| Phase | Scenario | Iterations | Concurrency | Duration | Workflows | Notes |
|:-----:|----------|:----------:|:-----------:|:--------:|:---------:|-------|
EOF
    
    for phase_data in "${PHASES[@]}"; do
        IFS='|' read -r phase scenario iters conc dur wf note <<< "$phase_data"
        echo "| **$phase** | \`$scenario\` | $iters | $conc | ${dur}s | $wf | $note |" >> "$SUMMARY_FILE"
    done
    
    cat >> "$SUMMARY_FILE" << EOF

---

**📈 Summary:**
- **Total Duration:** ${TOTAL_DURATION}s (~$((TOTAL_DURATION / 60))m $((TOTAL_DURATION % 60))s)
- **Total Workflows:** $(if [[ "$MODE" == "soak" || "$MODE" == fixed* ]]; then echo "See omes result"; else echo "~${TOTAL_WORKFLOWS}"; fi)
- **Mode:** \`$MODE\`

EOF
    
    log_info "Summary written to $SUMMARY_FILE"
}

# Header
echo ""
echo "╔════════════════════════════════════════════════════════════════╗"
echo "║       Temporal MongoDB - Load Test Suite                       ║"
echo "╠════════════════════════════════════════════════════════════════╣"
echo "║  Mode:      $MODE"
echo "║  Namespace: $NAMESPACE"
echo "║  Server:    $TEMPORAL_ADDRESS"
echo "║  Worker:    $LANGUAGE"
echo "╚════════════════════════════════════════════════════════════════╝"
echo ""

case "$MODE" in
    quick)
        log_section "Quick Sanity Check"
        run_scenario "workflow_with_single_noop_activity" 100 20 "" 1
        ;;
        
    standard)
        log_section "Standard Validation (Release)"
        log_info "Phase 1: Basic workflows"
        run_scenario "workflow_with_single_noop_activity" 500 50 "" 1
        
        log_info "Phase 2: Child workflows & continue-as-new"
        run_scenario "throughput_stress" 20 10 "" 2
        
        log_info "Phase 3: Multi-task-queue distribution"
        run_scenario_multi_tq "workflow_on_many_task_queues" 100 20 5 3
        ;;
        
    full)
        log_section "Full Stress Test (~1 hour)"
        
        log_info "Phase 1: High-volume basic workflows"
        run_scenario "workflow_with_single_noop_activity" 25000 100 "" 1
        
        log_info "Phase 2: Throughput stress (child workflows, continue-as-new)"
        run_scenario "throughput_stress" 650 50 "" 2
        
        log_info "Phase 3: Many actions (sequential)"
        run_scenario "workflow_with_many_actions" 250 1 "" 3
        
        log_info "Phase 4: Multi-task-queue distribution"
        run_scenario_multi_tq "workflow_on_many_task_queues" 2500 50 5 4
        
        log_info "Phase 5: Scheduler stress"
        run_duration_scenario "scheduler_stress" "6m30s" 5
        
        log_info ""
        ;;
        
    nightly)
        log_section "Nightly Stress Test (2500 iterations)"
        log_warn "⏱️  Extended throughput_stress validation"
        log_info ""
        
        run_scenario "throughput_stress" 2500 50 "" 1
        ;;
        
    weekly)
        log_section "Weekly Stress Test (9500 iterations)"
        log_warn "⏱️  Deep throughput_stress validation"
        log_info ""
        
        # Safety confirmation for long test
        if [[ "${SKIP_CONFIRMATION:-}" != "true" ]]; then
            echo -e "${YELLOW}Are you sure you want to run a 9500-iteration test? (yes/no):${NC} "
            read -r confirm
            if [[ "$confirm" != "yes" ]]; then
                log_warn "Aborted."
                exit 0
            fi
        fi
        
        run_scenario "throughput_stress" 9500 50 "" 1
        ;;
        
    custom)
        log_section "Custom Throughput Stress Test"
        log_info "Iterations: $CUSTOM_ITERATIONS, Concurrency: $CUSTOM_CONCURRENCY"
        run_scenario "throughput_stress" "$CUSTOM_ITERATIONS" "$CUSTOM_CONCURRENCY" "" 1
        ;;

    soak)
        log_section "Single-Environment Soak Test"
        run_soak
        ;;

    fixed10k)
        log_section "Single-Environment Fixed 10,000-Iteration Test"
        run_fixed 10000 18h
        ;;

    fixed100)
        log_section "Single-Environment Fixed 100-Iteration Smoke Test"
        run_fixed 100 15m
        ;;
        
    *)
        log_error "Unknown mode: $MODE"
        echo "Usage: $0 [quick|standard|full|nightly|weekly|custom|soak|fixed10k|fixed100] [iterations] [concurrency]"
        exit 1
        ;;
esac

# Write summary
write_summary

# Final output
echo ""
echo "╔════════════════════════════════════════════════════════════════╗"
echo "║  ✓ Load tests completed successfully                           ║"
if [[ "$MODE" == "soak" || "$MODE" == fixed* ]]; then
    echo "║  📊 Duration: ${TOTAL_DURATION}s (see omes result for workflow counts)"
else
    echo "║  📊 Total: ~${TOTAL_WORKFLOWS} workflows in ${TOTAL_DURATION}s                         ║"
fi
echo "╚════════════════════════════════════════════════════════════════╝"
echo ""
