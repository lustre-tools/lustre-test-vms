#!/bin/bash
# kbuild's CPP when the genksyms cache is mounted (genksyms-cache.sh).
# For the -D__GENKSYMS__ pass over a file that exports symbols, kbuild
# has just written the compile's full dependency list to the object's
# .cmd file, so a hash of those files, the arguments and the compiler
# names the genksyms output without preprocessing again: on a hit this
# prints a marker and the cached output, which genksyms-cache.sh passes
# through.  On a miss it prints a marker with the key, then the real
# preprocessor output.  Anything else is plain `gcc -E`.
cc=${LTVM_GENKSYMS_CC:-gcc}
dir=${LTVM_GENKSYMS_DIR:-/ccache/genksyms}
gk=0
dep=
for a in "$@"; do
	case $a in
	-D__GENKSYMS__) gk=1 ;;
	-Wp,-MMD,*) dep=${a#-Wp,-MMD,} ;;
	esac
done
[[ $gk == 1 && $dep == *.d && -f ${dep%.d}.cmd ]] || exec "$cc" -E "$@"
mapfile -t deps < <(awk '
	/^deps_/ { on = 1; next }
	on && !/\\$/ { exit }
	on { sub(/^[ \t]+/, ""); sub(/[ \t]*\\$/, ""); if ($0 !~ /^\$\(/) print }
' "${dep%.d}.cmd")
src=$(awk '/^source_/ { print $3; exit }' "${dep%.d}.cmd")
((${#deps[@]})) && [[ -n $src ]] || exec "$cc" -E "$@"
hashes=$(sha256sum "$(command -v "$cc")" "$src" "${deps[@]}" 2>/dev/null) ||
	exec "$cc" -E "$@"
key=$({ printf '%s\0' "$@"; printf '%s\n' "$hashes"; } | sha256sum)
key=dep-${key%% *}
f=$dir/${key:4:2}/$key
if [[ -f $f.out ]] && out=$(cat "$f.out" && echo .); then
	printf '#ltvm-genksyms-hit %s\n%s' "$key" "${out%.}"
	exit 0
fi
printf '#ltvm-genksyms-key %s\n' "$key"
exec "$cc" -E "$@"
