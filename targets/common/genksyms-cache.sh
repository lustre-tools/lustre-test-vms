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
trap 'rm -f "$in" "$in.in" "$in.out" "$in.err"' EXIT
cat > "$in"
# genksyms-cpp.sh may have put a key, or a cached result, on line one.
IFS= read -r first < "$in"
depkey=
case $first in
"#ltvm-genksyms-hit "*)
	tail -n +2 "$in"
	f=$dir/${first:23:2}/${first#\#ltvm-genksyms-hit }
	cat "$f.err" >&2 2>/dev/null
	exit 0
	;;
"#ltvm-genksyms-key "*)
	depkey=${first#\#ltvm-genksyms-key }
	tail -n +2 "$in" > "$in.in" && mv -f "$in.in" "$in"
	;;
esac
key=$({ printf '%s\0' "$@"; sha256sum < "$real"; cat "$ref"; cat "$in"; } |
	sha256sum)
key=${key%% *}
store() { # store KEY: keep this call's output under KEY
	local f=$dir/${1: -64:2}/$1
	mkdir -p "${f%/*}" 2>/dev/null || return
	cp "$in.err" "$f.err.$$" && mv -f "$f.err.$$" "$f.err"
	cp "$in.out" "$f.out.$$" && mv -f "$f.out.$$" "$f.out"
}
f=$dir/${key:0:2}/$key
if [[ -f $f.out ]]; then
	cp "$f.out" "$in.out" && cp "$f.err" "$in.err" 2>/dev/null
	rc=0
else
	"$real" "$@" < "$in" > "$in.out" 2> "$in.err"
	rc=$?
	((rc == 0)) && store "$key"
fi
cat "$in.out"
cat "$in.err" >&2 2>/dev/null
((rc == 0)) && [[ -n $depkey ]] && store "$depkey"
exit $rc
