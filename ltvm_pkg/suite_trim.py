"""Guest hooks to reclaim backing blocks after disk-filling subtests."""

import base64

from . import suite_plan

FILLING_TESTS = {
    "sanity": ["51b", "51c", "56xc"],
    "sanity-quota": ["96"],
}

ENV = "LTVM_TRIM_TARGETS"
MARK = "# LTVM_TRIM_TARGETS"
_HOOK = r"""# The subtest's exit traps have run before the framework records its result.
if [[ ${LTVM_TRIM_TARGETS-} == 1 ]] &&
   declare -F log_sub_test_end >/dev/null &&
   [[ $(declare -f log_sub_test_end) != *'ltvm_log_sub_test_end "$@"'* ]]; then
	eval "$(declare -f log_sub_test_end |
		sed '1s/^log_sub_test_end /ltvm_log_sub_test_end /')"
	log_sub_test_end() {
		ltvm_log_sub_test_end "$@"
		local rc=$?
		if [[ ${1-} != SKIP ]]; then
			case "${TESTSUITE-}:${TESTNAME-}" in
			@FILLING_TESTS@)
				do_nodes --quiet "$(comma_list $(all_server_nodes))" \
					"printf %s @TRIM_TARGETS@ | base64 -d | bash" || true
				;;
			esac
		fi
		return "$rc"
	}
fi
"""


def enabled(suite: str, only: str | None) -> bool:
    tests = FILLING_TESTS.get(suite)
    return bool(tests and (not only or suite_plan.framework_only(tests, only)))


def install_lines() -> list[str]:
    # do_nodes can expand a command locally before it runs on a server.
    payload = base64.b64encode(TARGETS.encode()).decode()
    cases = "|".join(
        f"{suite}:test_{test}"
        for suite, tests in FILLING_TESTS.items()
        for test in tests
    )
    hook = _HOOK.replace("@FILLING_TESTS@", cases).replace(
        "@TRIM_TARGETS@", payload
    )
    return [
        f"if ! grep -qxF '{MARK}' cfg/local.sh; then",
        "cat >> cfg/local.sh <<'LTVM_TRIM_HOOK'",
        "",
        MARK,
        hook.rstrip("\n"),
        "LTVM_TRIM_HOOK",
        "fi",
    ]


TARGETS = r"""declare -A pools=()
while read -r dev target opts; do
	case ",$opts," in
	*,osd=osd-ldiskfs,*)
		timeout 15 fstrim "$target" || true
		;;
	*,osd=osd-zfs,*)
		[[ $dev == */* ]] && pools[${dev%%/*}]=1
		;;
	esac
done < <(findmnt -rn -t lustre_tgt,lustre -o SOURCE,TARGET,OPTIONS)
for pool in "${!pools[@]}"; do
	timeout 20 zpool trim -w "$pool" || true
done
"""
