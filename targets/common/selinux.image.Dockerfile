ARG BASE_IMAGE_TAG
FROM ${BASE_IMAGE_TAG}

# SELinux enforcing with the targeted policy, as Autotest's
# review-dne-selinux-ssk clients run: sanity-selinux skips the whole
# suite otherwise.  The base image has no policy.  On a Linux host the
# image build labels the root filesystem itself and drops
# /.autorelabel (image_build._selinux_labels); a macOS build cannot, so
# there the first boot relabels it and reboots once.  setools-console
# gives sesearch, which
# sanity-selinux test_4 asks whether the policy allows unconfined_r to
# change to user_r and guest_r; the stock policy does not, so test_4
# skips, as it does in Autotest.
RUN dnf -y install selinux-policy-targeted policycoreutils \
        policycoreutils-python-utils setools-console \
    && dnf clean all

RUN sed -i -e 's/^SELINUX=.*/SELINUX=enforcing/' \
        -e 's/^SELINUXTYPE=.*/SELINUXTYPE=targeted/' /etc/selinux/config

# The relabel prints nothing for minutes, and create's ssh wait gives up
# on a guest whose console has gone quiet: say it is still at work.
RUN mkdir -p /etc/systemd/system/selinux-autorelabel.service.d \
    && printf '%s\n' '[Service]' \
        "ExecStartPre=/bin/sh -c '(while sleep 20; do echo ltvm: SELinux relabel running > /dev/console; done) &'" \
        > /etc/systemd/system/selinux-autorelabel.service.d/ltvm-progress.conf

RUN touch /.autorelabel
