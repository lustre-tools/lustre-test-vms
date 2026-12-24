#!/bin/bash
echo $$ > /root/ltvm-suite/conf-sanity-20261217-120000/pid
cd /usr/lib64/lustre/tests || { echo rc=127 > /root/ltvm-suite/conf-sanity-20261217-120000/done; exit 127; }
export LUSTRE=/usr/lib64/lustre
sed -i -E 's/^(export +)?CLEANUP_DM_DEV=.*/CLEANUP_DM_DEV=false/' cfg/local.sh
bash llmountcleanup.sh > /root/ltvm-suite/conf-sanity-20261217-120000/cleanup.log 2>&1
SLOW=no 'NAME=a b' ./auster -k -v -r -H -d /root/ltvm-suite/conf-sanity-20261217-120000/logs conf-sanity --only '32a 32b 32c 32d'
echo rc=$? > /root/ltvm-suite/conf-sanity-20261217-120000/done
