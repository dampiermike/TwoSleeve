#!/bin/bash
# ═══════════════════════════════════════════════════════════════════════════
#  TwoSleeves Optimized v1.3 — Daily Runner
#  Step 0: "started" email
#  Step 1: refresh the 10 EODHD data files (steps 1-2 retried up to 18x, 15 min apart)
#  Step 2: generate the daily signal (v1.3 live; v1.2 printed as reference)
#  Step 3: commit the refreshed json/ data and push to origin/main
#  Step 4: notify — email (full report) + iMessage (short summary)
#  Output is tee'd to logs/daily-YYYY-MM-DD_HHMMSS.log
# ═══════════════════════════════════════════════════════════════════════════
set -o pipefail

# Run from this script's directory regardless of where it is invoked.
cd "$(dirname "$0")"

# Load credentials (EODHD_API_TOKEN, GOOGLE_EMAIL/APP_PASSWORD,
# TWOSLEEVE_SMS_NUMBERS) if a profile defines them.
[ -f "$HOME/.bash_profile" ] && source "$HOME/.bash_profile"

# Retry policy (added 2026-12-15, modelled on Phoenix): EODHD intermittently
# refuses connections (12/14, 12/15 runs died on 2 of 10 symbols). Steps 1-2
# (refresh + freshness + signal) are retried every RETRY_MINS minutes, up to
# MAX_ATTEMPTS attempts in total, before the run fails. Each symbol also gets
# its own short retries inside two_sleeve_update_data.py.
MAX_ATTEMPTS="${TWOSLEEVE_MAX_ATTEMPTS:-18}"
RETRY_MINS="${TWOSLEEVE_RETRY_MINS:-15}"
# Watchdog must outlast every wait between attempts plus ~5 min per attempt (+30 slack).
WATCHDOG_MINS=$(( (MAX_ATTEMPTS - 1) * RETRY_MINS + MAX_ATTEMPTS * 5 + 30 ))

# Reliability guard (see ~/stocks/job_guard.sh): force a full wake, stay awake,
# wait for a working network, watchdog (sized for the retries), iMessage alerts.
if [ -f "$HOME/stocks/job_guard.sh" ]; then
    source "$HOME/stocks/job_guard.sh"
    job_guard_start "TwoSleeves" "$WATCHDOG_MINS" || exit 1
else
    echo "WARN: ~/stocks/job_guard.sh missing — running without wake/network/watchdog guard" >&2
    imessage_alert() { :; }
fi

# Pick an interpreter: project venv if present, else system python3.
if [ -x ".venv/bin/python3" ]; then
    PY=".venv/bin/python3"
else
    PY="python3"
fi

mkdir -p logs
TS="$(date '+%Y-%m-%d_%H%M%S')"
LOG="logs/daily-${TS}.log"

# ── Start notice (email only) ────────────────────────────────────────────────
"$PY" two_sleeve_notify.py start "$LOG" "TwoSleeves daily run started.
Started:  $(date)
Retries:  up to $MAX_ATTEMPTS attempts, ${RETRY_MINS} min apart
          (last attempt starts around $(date -v+"$(( (MAX_ATTEMPTS - 1) * RETRY_MINS ))"M '+%H:%M %Z'))
Log file: $LOG

You will get the signal email + text when it finishes, or a FAILED email if it gives up." || true

# ── Steps 1-2: refresh data, generate signal (with retries) ──────────────────
# One attempt = refresh + freshness gate + signal. Every step is checked
# explicitly with `|| return` (set -e does not apply inside a function whose
# status is tested — on 11/23-27 that let the signal run on stale data).
# Re-running is safe: the refresh is an idempotent merge, and the signal
# scripts only print; notification happens once, after the loop.
run_ok=1
(
    echo "═══════════════════════════════════════════════════════════"
    echo "  TwoSleeves v1.3 — Daily Run — $(date)"
    echo "  retry: up to $MAX_ATTEMPTS attempts, ${RETRY_MINS} min apart (watchdog ${WATCHDOG_MINS} min)"
    echo "═══════════════════════════════════════════════════════════"

    run_attempt() {
        echo
        echo "── Step 1: refresh EODHD data ──"
        "$PY" two_sleeve_update_data.py || return 11
        echo
        echo "── Step 1b: freshness gate (last bar must be the prior NYSE session) ──"
        "$PY" two_sleeve_check_freshness.py || return 12
        echo
        # v1.3 is the LIVE signal. It runs first so that its PENDING TRADES block
        # is the one the notifier turns into the email subject and the text alert.
        echo "── Step 2: daily signal ──"
        "$PY" two_sleeve_daily_signal_v1_3.py || return 13
        echo
        # v1.2 is retained as a reference section during the transition. It is
        # informational only — it drives no alert and places no orders. Its
        # failure must not fail the run. Delete once v1.3 has settled.
        echo "── Step 2b: v1.2 previous version (reference only — NOT traded) ──"
        "$PY" two_sleeve_daily_signal.py || echo "  (v1.2 reference signal failed — v1.3 above is unaffected)"
        return 0
    }

    attempt=1
    while :; do
        echo
        echo "################ Attempt $attempt/$MAX_ATTEMPTS — $(date '+%H:%M:%S') ################"
        run_attempt
        rc=$?
        if [ "$rc" -eq 0 ]; then
            echo
            echo "Attempt $attempt/$MAX_ATTEMPTS succeeded."
            break
        fi
        echo "Attempt $attempt/$MAX_ATTEMPTS failed (rc=$rc)."
        if [ "$attempt" -ge "$MAX_ATTEMPTS" ]; then
            echo "ERROR: giving up after $MAX_ATTEMPTS attempts."
            exit "$rc"
        fi
        echo "Retrying in ${RETRY_MINS} min (at $(date -v+"${RETRY_MINS}"M '+%H:%M'))..."
        sleep $(( RETRY_MINS * 60 ))
        if declare -f job_wait_for_network >/dev/null; then
            job_wait_for_network || echo "WARN: network check failed — trying anyway"
        fi
        attempt=$((attempt + 1))
    done
    echo
    echo "── Done — $(date) ──"
) 2>&1 | tee "$LOG" || run_ok=0

# ── Step 3: commit refreshed data and push ───────────────────────────────────
# Runs only after a clean data+signal run. Stages json/ only — backtest CSVs and
# code stay under manual control. Best-effort: any git failure is logged and
# warned about but never fails the daily run, since the signal already produced.
# Runs before Step 4 so that git warnings land in $LOG and reach the email.
#
#   GIT_TERMINAL_PROMPT=0    never block on a credential prompt under launchd
#   credential.helper reset  drop the system-level osxkeychain helper, which
#                            can't prompt headlessly and logs errSecInteraction
#                            (-25308) noise before ~/.gitconfig's `store` wins
#   http.lowSpeed*           abort a stalled transfer instead of hanging
#   pull --rebase --autostash  replay our data commit on top of origin/main, and
#                            shelve/restore any unrelated dirty files around it
if [ "$run_ok" -eq 1 ]; then
    {
        echo
        echo "── Step 3: commit data to git ──"
        if ! git rev-parse --git-dir >/dev/null 2>&1; then
            echo "Not a git repository — skipping."
        else
            export GIT_TERMINAL_PROMPT=0
            GIT="git -c credential.helper= -c credential.helper=store
                     -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=30"

            $GIT add -A json
            if $GIT diff --cached --quiet -- json; then
                echo "No data changes to commit."
            elif ! $GIT commit -q -m "Daily data update — $(date '+%Y-%m-%d')" -- json; then
                echo "WARNING: commit failed — data left uncommitted."
            else
                echo "Committed: $($GIT log -1 --oneline)"

                # Authenticate with GIT_TOKEN (from ~/.bash_profile), like the Nitro
                # runner — plain `origin` has no headless credential and fails with
                # "could not read Username". Git redacts the token from its output.
                if [ -n "$GIT_TOKEN" ] && [ -n "$GOOGLE_EMAIL" ]; then
                    REMOTE="https://${GOOGLE_EMAIL//@/%40}:${GIT_TOKEN}@github.com/dampiermike/TwoSleeve.git"
                else
                    echo "WARNING: GIT_TOKEN/GOOGLE_EMAIL not set — falling back to origin."
                    REMOTE="origin"
                fi

                # Sync with origin before pushing. On conflict, abort cleanly and
                # leave the commit local rather than leaving a half-rebased tree.
                if ! $GIT pull --rebase --autostash "$REMOTE" main; then
                    $GIT rebase --abort 2>/dev/null
                    echo "WARNING: rebase onto origin/main failed (conflict?)."
                    echo "         Commit is local only — reconcile by hand."
                elif $GIT push "$REMOTE" HEAD:main; then
                    echo "Pushed to origin/main."
                else
                    echo "WARNING: push failed — commit is local only."
                fi
            fi
        fi
        echo "── Done — $(date) ──"
    } 2>&1 | tee -a "$LOG"
fi

# ── Step 4: notify — email + iMessage (best-effort, never fails the run) ──────
if [ "$run_ok" -eq 1 ]; then
    "$PY" two_sleeve_notify.py ok "$LOG" || true
else
    "$PY" two_sleeve_notify.py fail "$LOG" || true
    exit 1
fi
