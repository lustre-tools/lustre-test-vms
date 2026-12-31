CFLAGS ?= -O2 -g -Wall -Wextra -Wno-unused-parameter -Wno-unused-result
CFLAGS += -pthread -std=gnu11

all: shmrdmad forknet

shmrdmad: shmrdmad.c shmnet.c fault.c state.c ether.h plat.h plat_linux.h plat_macos.h ../include/shmrdma_abi.h
	$(CC) $(CFLAGS) -o $@ shmrdmad.c

forknet: forknet.c ether.h plat.h plat_linux.h plat_macos.h
	$(CC) $(CFLAGS) -o $@ forknet.c

.PHONY: all clean

clean:
	rm -f shmrdmad forknet
