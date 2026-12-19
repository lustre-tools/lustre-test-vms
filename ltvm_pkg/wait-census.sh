# ltvm wait census, installed in the guest as /var/tmp/ltvm-waits/census.sh.
#
# Sourced: defines and exports a `sleep` function that logs each call
# (start, end, arguments, the subtest, the call stack) to
# $LTVM_WAITS_DIR/sleeps.log, then runs the real sleep.  run.sh sources
# it before auster, so every bash below auster inherits the function;
# cfg/local.sh sources it too, which reaches the servers' rpc.sh.  A shell
# without LTVM_WAITS_DIR takes the active run from /var/tmp/ltvm-waits/active.
#
# Run as `bash census.sh sample DIR`: write /proc/stat's cpu line to
# DIR/cpu.log once a second until DIR/stop exists, or for a day at most.
#
# The hot path is builtins only: no fork beyond the sleep itself.

if [[ ${1-} == sample ]]; then
	_d=$2
	_n=0
	while read -r _c _rest; do
		[[ $_c == cpu[0-9]* ]] && ((_n++))
	done < /proc/stat
	printf '# ncpu %d\n' "$_n" >> "$_d/cpu.log"
	# A read with a timeout on a pipe nobody writes is a sleep without a
	# fork, and is not the logged function.
	exec {_fd}<> <(:)
	_end=$((SECONDS + 86400))
	while [[ ! -e $_d/stop ]] && ((SECONDS < _end)); do
		read -r _c _u _ni _sy _id _io _irq _sirq _st _rest < /proc/stat
		printf '%s %s %s %s %s %s %s %s %s\n' "$EPOCHREALTIME" "$_u" \
			"$_ni" "$_sy" "$_id" "$_io" "$_irq" "$_sirq" "$_st" \
			>> "$_d/cpu.log"
		read -r -t 1 -u "$_fd" _c
	done
	: > "$_d/stop"
	exit 0
fi

if [[ -z ${LTVM_WAITS_DIR-} && -r /var/tmp/ltvm-waits/active ]]; then
	read -r _ltvm_w < /var/tmp/ltvm-waits/active
	if [[ -n $_ltvm_w && -d /var/tmp/ltvm-waits/$_ltvm_w &&
	      ! -e /var/tmp/ltvm-waits/$_ltvm_w/stop ]]; then
		export LTVM_WAITS_DIR=/var/tmp/ltvm-waits/$_ltvm_w
	fi
	unset _ltvm_w
fi

if [[ -n ${LTVM_WAITS_DIR-} ]]; then
	sleep() {
		[[ $- == *x* ]] && { set +x; local _ltvm_x=1; } 2> /dev/null
		local _ltvm_t0 _ltvm_rc _ltvm_i _ltvm_s= _ltvm_f _ltvm_c
		_ltvm_t0=$EPOCHREALTIME
		command sleep "$@"
		_ltvm_rc=$?
		for ((_ltvm_i = 1; _ltvm_i < ${#FUNCNAME[@]}; _ltvm_i++)); do
			_ltvm_f=${BASH_SOURCE[_ltvm_i]-}
			_ltvm_s+="${FUNCNAME[_ltvm_i]}@${_ltvm_f##*/}:"
			_ltvm_s+="${BASH_LINENO[_ltvm_i - 1]}<"
		done
		_ltvm_c=${BASH_EXECUTION_STRING-}
		_ltvm_c=${_ltvm_c:0:160}
		_ltvm_c=${_ltvm_c//[$'\t\n']/ }
		_ltvm_f="$*"
		printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$_ltvm_t0" \
			"$EPOCHREALTIME" "$_ltvm_rc" "${_ltvm_f//[$'\t\n']/ }" \
			"${TESTSUITE-}" "${TESTNAME-}" "$BASHPID" "${_ltvm_s%<}" \
			"$_ltvm_c" 2> /dev/null >> "$LTVM_WAITS_DIR/sleeps.log"
		[[ -n ${_ltvm_x-} ]] && set -x
		return $_ltvm_rc
	}
	export -f sleep
fi
