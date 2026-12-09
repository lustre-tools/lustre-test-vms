#!/bin/bash
# Mounted over the kernel tree's scripts/genksyms/genksyms in the Lustre
# build container.  genksyms reads a preprocessed file and prints its
# exports' symbol versions; that output depends only on the input, the
# arguments, the -r reference file and the binary, so it is kept in the
# ccache directory by a hash of all four.  A fresh tree otherwise spends
# about a quarter of its build CPU here.  -T writes a side file, so those
# calls are not cached.
real=${LTVM_GENKSYMS_REAL:-/ltvm-genksyms.real}
dir=${LTVM_GENKSYMS_DIR:-/ccache/genksyms}
ref=/dev/null
args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do
	case ${args[i]} in
	-T) exec "$real" "$@" ;;
	-r) ref=${args[i + 1]} ;;
	esac
done
in=$(mktemp) || exec "$real" "$@"
trap 'rm -f "$in" "$in.out" "$in.err"' EXIT
cat > "$in"
key=$({ printf '%s\0' "$@"; sha256sum < "$real"; cat "$ref"; cat "$in"; } |
	sha256sum)
key=${key%% *}
f=$dir/${key:0:2}/$key
if [[ -f $f.out ]]; then
	cat "$f.out"
	cat "$f.err" >&2 2>/dev/null
	exit 0
fi
"$real" "$@" < "$in" > "$in.out" 2> "$in.err"
rc=$?
cat "$in.out"
cat "$in.err" >&2
if ((rc == 0)) && mkdir -p "$dir/${key:0:2}" 2>/dev/null; then
	cp "$in.err" "$f.err.$$" && mv -f "$f.err.$$" "$f.err"
	cp "$in.out" "$f.out.$$" && mv -f "$f.out.$$" "$f.out"
fi
exit $rc
