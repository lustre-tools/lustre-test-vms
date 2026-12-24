test_123a_base() { # was test 123, statahead(b=11401)
	local lsx="$1"

	ost_set_temp_seq_width_all $DATA_SEQ_MAX_WIDTH

	local slow_is=error
	if ! grep -q "processor.*: 1" /proc/cpuinfo; then
		log "testing UP system. Performance may be lower than expected."
		slow_is=log
	fi
	running_in_vm && slow_is=log

	lru_resize_enable
	$LCTL set_param mdc.*.batch_stats=0

	rm -rf $DIR/$tdir
	test_mkdir $DIR/$tdir
	local numfree=$(df -i -P $DIR | tail -n 1 | awk '{ print $4 }')
	(( $numfree > 100000 )) && numfree=100000 || numfree=$((numfree-1000))
	stack_trap "unlinkmany $DIR/$tdir/$tfile $numfree 2> /dev/null || true"
	local mult=10
	for ((i=100, j=0; i<=$numfree; j=$i, i=$((i * mult)) )); do
		local stime=$SECONDS
		createmany -o $DIR/$tdir/$tfile $j $((i - j))
		local etime=$SECONDS
		local delta_cr=$((etime - stime))

		local max=($($LCTL get_param -n llite.*.statahead_max))
		$LCTL set_param llite.*.statahead_max=0
		cancel_lru_locks mdc
		cancel_lru_locks osc
		local stime=$SECONDS
		time $lsx $DIR/$tdir | wc -l
		local etime=$SECONDS
		local delta=$((etime - stime))
		log "'$lsx' $i files without statahead: $delta sec"
		$LCTL set_param llite.*.statahead_max=$max

		local swrong=$($LCTL get_param -n llite.*.statahead_stats |
			       awk '/statahead.wrong:/ { print $NF }')
		$LCTL get_param llite.*.statahead_max
		cancel_lru_locks mdc
		cancel_lru_locks osc
		stime=$SECONDS
		time $lsx $DIR/$tdir | wc -l
		etime=$SECONDS
		local delta_sa=$((etime - stime))
		log "'$lsx' $i files with statahead: $delta_sa sec"
		$LCTL get_param -n llite.*.statahead_stats
		local ewrong=$($LCTL get_param -n llite.*.statahead_stats |
			       awk '/statahead.wrong:/ { print $NF }')

		echo "swrong=$swrong ewrong=$ewrong"
		(( $swrong >= $ewrong )) ||
			log "statahead was stopped, maybe too many locks held!"
		(( $delta_cr <= 90 )) || [[ "$SLOW" == "yes" ]] || break
		if (( $delta != 0 && $delta_sa != 0 &&
		      $delta_sa * 100 > $delta * 105 &&
		      $delta_sa > $delta + 2 )); then
			max=($($LCTL get_param -n llite.*.statahead_max))
			$LCTL set_param llite.*.statahead_max=0
			cancel_lru_locks mdc
			cancel_lru_locks osc
			stime=$SECONDS
			time $lsx $DIR/$tdir | wc -l
			etime=$SECONDS
			delta=$((etime - stime))
			log "'$lsx' $i files again w/o statahead: $delta sec"
			$LCTL set_param llite.*.statahead_max=$max
			if (( $delta_sa * 100 > $delta * 105 &&
			      $delta_sa > $delta + 2 )); then
				$slow_is "'$lsx' $i files slower with statahead"
				break
			fi
		fi

		(( $delta <= 20 )) || break
		(( $delta <= 8 )) || mult=$((50 / delta))
		[[ "$SLOW" == "yes" ]] || (( $delta <= 5 )) || break
	done
	log "'$lsx' done"

	stime=$SECONDS
	find $DIR/$tdir -type f -print0 | xargs -0 -P 4 -r -n 1 unlink ||
		error "failed to unlink $DIR/$tdir $i"
	rm -r $DIR/$tdir
	sync
	etime=$SECONDS
	delta=$((etime - stime))
	log "unlink + rm -r $DIR/$tdir: $delta seconds"
	$LCTL get_param llite.*.statahead_stats
	$LCTL get_param mdc.*.batch_stats
}

test_123aa() {
	[ $PARALLEL == "yes" ] && skip "skip parallel run"

	test_123a_base "ls -l"
}
run_test 123aa "verify statahead work"

test_123ab() {
	[ $PARALLEL == "yes" ] && skip "skip parallel run"

	statx_supported || skip_env "Test must be statx() syscall supported"

	test_123a_base "$STATX -l"
}
run_test 123ab "verify statahead work by using statx"

test_123ac() {
	[ $PARALLEL == "yes" ] && skip "skip parallel run"

	statx_supported || skip_env "Test must be statx() syscall supported"

	local rpcs_before
	local rpcs_after
	local agl_before
	local agl_after

	cancel_lru_locks $OSC
	rpcs_before=$(calc_stats $OSC.*$OSC*.stats ldlm_glimpse_enqueue)
	agl_before=$($LCTL get_param -n llite.*.statahead_stats |
		     awk '/agl.total:/ { print $NF }')
	test_123a_base "$STATX -c \"%n %i %A %h %u %g %W %X %Z\" -D"
	test_123a_base "$STATX --cached=always -D"
	agl_after=$($LCTL get_param -n llite.*.statahead_stats |
		    awk '/agl.total:/ { print $NF }')
	(( $agl_before == $agl_after )) ||
		error "Should not trigger AGL thread - $agl_before:$agl_after"
	rpcs_after=$(calc_stats $OSC.*$OSC*.stats ldlm_glimpse_enqueue)
	(( $rpcs_after == $rpcs_before )) ||
		error "$STATX should not send glimpse RPCs to $OSC"
}
run_test 123ac "verify statahead work by using statx without glimpse RPCs"

test_batch_statahead() {
	local max=$1
	local batch_max=$2
	local num=10000
	local batch_rpcs
	local unbatch_rpcs
	local hit_total

	echo -e "\n\n\nbatch: statahead_max=$max statahead_batch_max=$batch_max"
	$LCTL set_param mdc.*.batch_stats=0
	$LCTL set_param llite.*.statahead_max=$max
	$LCTL set_param llite.*.statahead_batch_max=$batch_max
	# Verify that batched statahead is faster than one without statahead
	test_123a_base "ls -l"

	stack_trap "rm -rf $DIR/$tdir" EXIT
	mkdir $DIR/$tdir || error "failed to mkdir $DIR/$tdir"
	createmany -o $DIR/$tdir/$tfile $num || error "failed to create files"

	# unbatched statahead
	$LCTL set_param llite.*.statahead_batch_max=0
	$LCTL set_param llite.*.statahead_stats=clear
	$LCTL set_param mdc.*.stats=clear
	cancel_lru_locks mdc
	cancel_lru_locks osc
	echo -n "ls -l files in $tdir: "
	time ls -l $DIR/$tdir | wc -l
	unbatch_rpcs=$(calc_stats mdc.*.stats ldlm_ibits_enqueue)
	wait_update_facet client "pgrep ll_sa" "" 35 ||
		error "ll_sa thread is still running"
	hit_total=$($LCTL get_param -n llite.*.statahead_stats |
		    awk '/hit.total:/ { print $NF }')
	# hit ratio should be larger than 75% (7500).
	echo "unbatched statahead RPC=$unbatch_rpcs hit count=$hit_total"
	(( $hit_total > 7500 )) || {
		$LCTL get_param llite.*.statahead_stats
		error "unbatched statahead RPC=$unbatch_rpcs hit count=$hit_total too low"
	}

	# batched statahead
	$LCTL set_param llite.*.statahead_batch_max=$batch_max
	$LCTL set_param llite.*.statahead_stats=clear
	$LCTL set_param mdc.*.batch_stats=clear
	$LCTL set_param mdc.*.stats=clear
	cancel_lru_locks mdc
	cancel_lru_locks osc
	echo -n "ls -l files in $tdir: "
	time ls -l $DIR/$tdir | wc -l
	batch_rpcs=$(calc_stats mdc.*.stats mds_batch)
	# wait for statahead thread to quit and update statahead stats
	wait_update_facet client "pgrep ll_sa" "" 35 ||
		error "ll_sa thread is still running"
	hit_total=$($LCTL get_param -n llite.*.statahead_stats |
		    awk '/hit.total:/ { print $NF }')
	# hit ratio should be larger than 75% (7500).
	echo "batched statahead RPC=$batch_rpc hit count=$hit_total"
	(( $hit_total > 7500 )) || {
		$LCTL get_param llite.*.statahead_stats
		error "batched statahead RPC=$batch_rpc hit count=$hit_total too low"
	}

	(( $unbatch_rpcs > $batch_rpcs )) ||
		error "batched statahead does not reduce RPCs ($unbatch_rpcs < $batch_rpcs)"
	$LCTL get_param mdc.*.batch_stats
}

test_123ad() {
	[ $PARALLEL == "yes" ] && skip "skip parallel run"

	(( $MDS1_VERSION >= $(version_code 2.15.53) )) ||
		skip "Need server version at least 2.15.53"

	$LCTL get_param -n mdc.*.connect_flags | grep -q batch_rpc ||
		skip "Server does not support batch RPC"

	local max
	local batch_max

	max=$($LCTL get_param -n llite.*.statahead_max | head -n 1)
	batch_max=$($LCTL get_param -n llite.*.statahead_batch_max | head -n 1)

	stack_trap "$LCTL set_param llite.*.statahead_max=$max" EXIT
	stack_trap "$LCTL set_param llite.*.statahead_batch_max=$batch_max" EXIT

	test_batch_statahead 32 32
	test_batch_statahead 2048 256
}
run_test 123ad "Verify batching statahead works correctly"
