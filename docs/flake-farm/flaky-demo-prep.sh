#!/bin/bash
# Prep script for `ltvm suite flake --prep`: installs flaky-demo.sh, a
# one-subtest suite whose test 1 writes a file to Lustre and then fails
# with probability FLAKY_PCT percent (default 5), so the farm can be
# tried on a failure that comes on demand:
#
#   ltvm suite flake flaky-demo 1 --env FLAKY_PCT=2 \
#       --prep docs/flake-farm/flaky-demo-prep.sh --lustre-tree ~/lustre
set -e
for d in /usr/lib64/lustre/tests /usr/lib/lustre/tests; do
	[[ -d $d ]] && break
done
cat > "$d/flaky-demo.sh" <<'EOS'
#!/bin/bash

LUSTRE=${LUSTRE:-$(dirname $0)/..}
. $LUSTRE/tests/test-framework.sh
init_test_env "$@"
init_logging

build_test_filter
check_and_setup_lustre

test_1() {
	local pct=${FLAKY_PCT:-5}

	test_mkdir $DIR/$tdir
	dd if=/dev/urandom of=$DIR/$tdir/$tfile bs=64k count=16 status=none ||
		error "dd failed"
	$LCTL mark "flaky-demo: rolling with p=$pct%"
	(( RANDOM % 100 >= pct )) ||
		error "flaky-demo: rolled a failure (p=$pct%)"
}
run_test 1 "fails with probability FLAKY_PCT percent"

complete_test $SECONDS
check_and_cleanup_lustre
exit_status
EOS
chmod 755 "$d/flaky-demo.sh"
