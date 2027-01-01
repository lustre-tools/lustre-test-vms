#!/bin/bash
# The install half of a Lustre build, run in the build container from the
# top of the tree, with $STAGING (default /staging) as DESTDIR.
#
#   lustre-install-inner.sh changed
#	Copy in the modules make has rebuilt since the last install.
#	Returns 1, with the staging as it was, when something else that
#	is installed has changed too, or may have.
#   lustre-install-inner.sh all [make argument...]
#	make install, the slow subdirectories side by side.
#
# $STAGING/.ltvm-installed says that all make had built by then is
# installed, and that "changed" may be used on this tree.  A tree laid out
# otherwise (2.17.0 and before) gets plain make install, and never the
# marker.
staging=${STAGING:-/staging}
installed=$staging/.ltvm-installed
manifest=$staging/.ltvm-staging-sources.json

# The staged files that are copies of a source, or ($1 = 2) the sources.
# The host brings those copies up to date (staging_sources.refresh).
copies() {
	sed -n 's/^ *"\(.*\)": "\(.*\)",\{0,1\}$/\'"$1/p" "$manifest"
}

refreshed() {
	grep -qF "\": \"${1#./}\"" "$manifest"
}

# The staged file of this name, which for a module may be a link.
staged() {
	find "$staging/$1" -name "${2##*/}" 2>/dev/null | head -n 1
}

# Kinds of file that install_changed takes never to be installed: shown
# for this tree by a staging that has none, copies of sources aside.
installs_what_is_skipped() {
	(cd "$staging" && find . -name '.ltvm-*' -prune -o -type f \( \
		-name '*.[chod]' -o -name '*.cmd' -o -name '*.mod' -o \
		-name Module.symvers -o -name modules.order -o \
		-name LUSTRE-VERSION-FILE \) -print) |
		sed 's:^\./::' | grep -vxF -f <(copies 1)
}

install_changed() {
	local f to i
	local -a from=() dest=()

	[[ -f $installed && -f $manifest ]] || return 1
	if installs_what_is_skipped; then
		echo "  installed here, so everything is installed again"
		return 1
	fi
	while IFS= read -r f; do
		[[ -e $f ]] || { echo "  $f is gone"; return 1; }
	done < <(copies 2)

	while IFS= read -r -d '' f; do
		case $f in
		*.ko)
			to=$(staged lib/modules "$f")
			[[ -n $to ]] || { echo "  $f is new"; return 1; }
			# ko2iblnd.ko links to in-kernel-ko2iblnd.ko
			[[ -L $to ]] && continue
			cmp -s "$f" "$to" && continue
			from+=("$f")
			dest+=("$to")
			;;
		# relinked by every make, mostly to the same bytes
		./lustre/utils/*.so)
			to=$(staged usr "$f")
			[[ -n $to ]] && cmp -s "$f" "$to" && continue
			echo "  $f changed"
			return 1
			;;
		# installed by directory, so a new one may be too
		*/include/uapi/*.h | */include/lustre/*.h)
			refreshed "$f" && continue
			echo "  $f is new"
			return 1
			;;
		*.[chod] | *.cmd | *.mod) ;;
		*/Module.symvers | */modules.order | */.ltvm-*) ;;
		./LUSTRE-VERSION-FILE) ;;
		*)
			refreshed "$f" && continue
			echo "  $f changed"
			return 1
			;;
		esac
	done < <(
		# -cnewer also sees a file copied in with its old mtime
		find . \( -path ./.git -o -path ./.ltvm-staging \) -prune -o \
			\( -type f -o -type l \) -cnewer "$installed" -print0
		# a find that failed has not seen everything
		[[ $? == 0 ]] || printf 'find\0'
	)

	# From here to the end the staging is not to be trusted.
	rm -f "$installed" "$staging/.ltvm-staging-stamp" \
		"$staging/.ltvm-staging-meta.json"
	for ((i = 0; i < ${#from[@]}; i++)); do
		install -m 0644 "${from[i]}" "${dest[i]}" || exit 2
		echo "  Installed ${from[i]#./}"
	done
	((${#from[@]})) || echo "  No module changed, nothing to install"
	touch "$installed"
}

# What make install would visit, in its order, between spaces.  The top
# directory is not in Lustre's list, and automake then takes it last.
subdirs() {
	echo " $(printf 'ltvm-subdirs:;@echo $(SUBDIRS)\n' |
		make -s -f Makefile -f - ltvm-subdirs 2>/dev/null) "
}

# Whether make install only copies the modules, each from one place, as
# install_changed does.
modules_are_copies() {
	local all ko built n=0

	[[ -z $(find "$staging/lib/modules" -name '*.ko' -type f \
		! -perm 0644) ]] || return 1
	all=$(find . \( -path ./.git -o -path ./.ltvm-staging \) -prune -o \
		-type f -name '*.ko' -print)
	while IFS= read -r ko; do
		built=$(grep "/${ko##*/}\$" <<< "$all")
		# two of one name do not make a path
		[[ -f $built ]] && cmp -s "$built" "$ko" || return 1
		((++n))
	done < <(find "$staging/lib/modules" -name '*.ko' -type f)
	((n))
}

wipe() {
	# The glob misses the dotfiles that call this staging good.
	rm -rf "$installed" "$manifest" "$staging/.ltvm-staging-stamp" \
		"$staging/.ltvm-staging-meta.json" "${staging:?}"/*
}

install_side_by_side() {
	local dirs=$1 d rc=0 pid
	local -a pids=() rest=()
	shift

	for d in $dirs; do
		case $d in
		.)
			make install-am DESTDIR="$staging" "$@" &
			pids+=($!)
			;;
		lustre/tests | Documentation)
			make -C "$d" install DESTDIR="$staging" "$@" &
			pids+=($!)
			;;
		# One after the other: liblustreapi is relinked against what
		# lnet/utils installs.
		*) rest+=("$d") ;;
		esac
	done
	for d in "${rest[@]}"; do
		make -C "$d" install DESTDIR="$staging" "$@" || rc=$?
	done
	for pid in "${pids[@]}"; do
		wait "$pid" || rc=$?
	done
	return "$rc"
}

install_all() {
	local dirs known=0

	dirs=$(subdirs)
	[[ $dirs == *" lustre/tests "* && $dirs == *" lustre/utils "* ]] &&
		known=1
	[[ $dirs == *" . "* ]] || dirs+=". "
	wipe
	if ((known)); then
		if ! install_side_by_side "$dirs" "$@"; then
			echo "  Installing side by side failed, trying make install"
			known=0
			wipe
		fi
	fi
	if ((!known)); then
		make install DESTDIR="$staging" "$@" || exit
	elif modules_are_copies; then
		touch "$installed"
	else
		echo "  make install does not just copy the modules, so every" \
			"build here installs everything"
	fi
}

what=$1
shift
case $what in
changed) install_changed ;;
all) install_all "$@" ;;
*)
	echo "usage: ${0##*/} changed | all [make argument...]" >&2
	exit 2
	;;
esac
