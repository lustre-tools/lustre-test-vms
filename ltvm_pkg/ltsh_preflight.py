"""Check the deployed Lustre headers in the suite process before it runs."""

from __future__ import annotations

import re

REPORT = "ltsh-preflight.tsv"
_HOOK = "ltsh-preflight.sh"
_PREDICTIONS = "ltsh-predictions.tsv"
_MARK = "# ltvm header preflight"
CONFIG_LINE = (
    '[[ -z "$LTVM_LTSH_PREFLIGHT" ]] || . "$LTVM_LTSH_PREFLIGHT" ' + _MARK
)

# Probe each distinct header configuration once per job. Static checks
# run as a batch when they pass. Slow or unreachable guests get a bounded
# diagnostic window before the original subtest runner takes over.
SHELL = r"""
ltvm_header_scan() {
	local id key expected msg status fingerprint line
	local deadline=$((SECONDS + 3))
	local -A checks=() rows=() seen=() prediction=() fields=()
	local -a ids=()
	while IFS=$'\t' read -r id key expected; do
		if [[ ! -v seen[$id] ]]; then
			ids+=("$id")
			seen[$id]=1
		fi
		if [[ -n $key ]]; then
			prediction[$id:$key]=$expected
			fields[$id]+=" $key"
		fi
	done < "$LTVM_LTSH_PREFLIGHT_DIR/ltsh-predictions.tsv"
	for id in "${ids[@]}"; do
		(( SECONDS < deadline )) || { printf '%s\n' 'preflight timed out'; break; }
		[[ -v LTSH_META[$id:file] ]] || continue
		fingerprint=${LTSH_META[$id:invalid]}:$PARALLEL
		for key in ${LTSH_META[$id:keys]}; do
			case "$key" in
			requires.*|start|modifies|observes)
				fingerprint+=" $key=${LTSH_META[$id:$key]@Q}"
				;;
			esac
		done
		fingerprint+=:${LTSH_META[$id:start]}:${LTSH_META[$id:end]}
		if [[ ! -v checks[$fingerprint] ]]; then
			checks[$fingerprint]=$(ltsh_check_static "$id") || :
		fi
		msg=${checks[$fingerprint]}
		if [[ $msg == "skip: skip parallel run"* ]]; then
			printf '%s\tmodifies/observes\t%s\n' "$id" "$msg"
			continue
		fi
		for key in ${fields[$id]}; do
			if [[ ! -v LTSH_META[$id:requires.$key] ]]; then
				printf '%s\t%s\tnot checked by this tree\n' "$id" "$key"
			fi
		done
		if [[ -n ${LTSH_META[$id:invalid]} ]]; then
			printf '%s\theader\t%s\n' "$id" "$msg"
			continue
		fi
		for key in ${LTSH_META[$id:keys]}; do
			(( SECONDS < deadline )) || break
			[[ $key == requires.* && $key != requires.reason ]] || continue
			key=${key#requires.}
			expected=${prediction[$id:$key]:-unknown}
			if [[ ! -v rows[$fingerprint:$key] ]]; then
				local field="$fingerprint:$key"
				case "$key" in
				nics|free_space|free_inodes|mdt_free_*|ost_free_*)
					rows[$field]=$(ltvm_header_dynamic "$id" "$key") || :
					;;
				*)
					if [[ -n $msg ]]; then
						rows[$field]=$(
						ltsh_check_require "$key" "${LTSH_META[$id:requires.$key]}"
					) || :
					else
						rows[$field]=
					fi
					;;
				esac
			fi
			line=${rows[$fingerprint:$key]}
			status=${line%%:*}
			if [[ $line == "error: unknown "* ]]; then
				printf '%s\t%s\tnot checked by this tree\n' "$id" "$key"
			elif [[ $expected == met && -n $status && $status != unavailable ]]; then
				printf '%s\t%s\tltvm expected run, Lustre says %s\n' "$id" "$key" "$line"
			fi
		done
	done
}

ltvm_header_dynamic() {
	local id=$1 key=$2
	local start=${LTSH_META[$id:start]:-mounted}
	is_mounted "$MOUNT" || { echo unavailable; return; }
	skip() { echo "skip: $*"; exit 0; }
	skip_env() { echo "skip_env: $*"; exit 0; }
	error() { echo "error: $*"; exit 0; }
	if [[ $key == nics && ( $start == mounted || $start == unmounted ) ]]; then
		if declare -F ltsh_check_nics >/dev/null; then
			ltsh_check_nics "$id"
		else
			echo "error: unknown $key"
		fi
	elif [[ $key != nics && $start == mounted ]]; then
		LTSH_META[$id:keys]="requires.$key"
		if declare -F ltsh_check_space >/dev/null; then
			ltsh_check_space "$id"
		else
			echo "error: unknown $key"
		fi
	else
		echo unavailable
	fi
}

ltvm_header_check() {
	declare -F ltsh_check_static >/dev/null || return 0
	local fd line remaining elapsed rc=0
	local start=$SECONDS
	exec {fd}< <(ltvm_header_scan)
	while (( (remaining=3+start-SECONDS) > 0 )); do
		IFS= read -r -t "$remaining" -u "$fd" line || { rc=$?; break; }
		printf 'warning: Lustre header preflight %s\n' "$line"
		printf '%s\n' "$line" >> "$LTVM_LTSH_PREFLIGHT_DIR/ltsh-preflight.tsv"
	done
	exec {fd}<&-
	elapsed=$((SECONDS - start))
	if (( rc > 128 || remaining <= 0 )); then
		printf 'warning: Lustre header preflight stopped after %ss\n' "$elapsed"
	fi
	return 0
}

if [[ -z "${LTVM_LTSH_PREFLIGHT_READY:-}" && -n "${TESTSUITE:-}" ]] &&
	declare -F run_test_filtered >/dev/null; then
	LTVM_LTSH_PREFLIGHT_READY=1
	eval "ltvm_original_test_filtered () $(declare -f run_test_filtered | tail -n +2)"
	run_test_filtered() {
		if [[ -z "${LTVM_LTSH_PREFLIGHT_DONE:-}" ]]; then
			LTVM_LTSH_PREFLIGHT_DONE=1
			ltvm_header_check
		fi
		ltvm_original_test_filtered "$@"
	}
fi
"""


def install(run_dir: str, checks: dict[str, dict[str, str]]) -> list[str]:
    predictions = []
    for test, fields in checks.items():
        if not re.fullmatch(r"[0-9A-Za-z_]+", test):
            continue
        predictions.append(test)
        predictions.extend(
            f"{test}\t{field}\t{status}"
            for field, status in fields.items()
            if re.fullmatch(r"[a-z0-9_]+", field)
            and status in {"met", "unknown", "pending"}
        )
    return [
        f"cat > {run_dir}/{_HOOK} <<'LTVM_LTSH_HOOK'",
        SHELL.strip(),
        "LTVM_LTSH_HOOK",
        f"cat > {run_dir}/{_PREDICTIONS} <<'LTVM_LTSH_PREDICTIONS'",
        *predictions,
        "LTVM_LTSH_PREDICTIONS",
        f"grep -qF '{_MARK}' cfg/local.sh || echo '{CONFIG_LINE}' >> cfg/local.sh",
    ]


def env(run_dir: str) -> list[str]:
    return [
        f"LTVM_LTSH_PREFLIGHT={run_dir}/{_HOOK}",
        f"LTVM_LTSH_PREFLIGHT_DIR={run_dir}",
    ]
