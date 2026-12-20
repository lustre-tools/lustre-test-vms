/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef WIN32_SHM_PROTOCOL_H
#define WIN32_SHM_PROTOCOL_H

#include <stdint.h>

#define WIN_SHM_VERSION 1
#define WIN_SHM_REGIONS 8
#define WIN_SHM_QUEUES 3

enum WinShmCommand {
    WIN_SHM_START = 1,
    WIN_SHM_RESET,
    WIN_SHM_PAUSE,
    WIN_SHM_RESUME,
};

enum WinShmKind {
    WIN_SHM_RDMA,
    WIN_SHM_NET,
};

typedef struct WinShmRegion {
    uint64_t gpa;
    uint64_t size;
    uint64_t offset;
} WinShmRegion;

typedef struct WinShmQueue {
    uint64_t desc;
    uint64_t avail;
    uint64_t used;
    uint32_t size;
    uint32_t reserved;
} WinShmQueue;

typedef struct WinShmRequest {
    uint32_t version;
    uint32_t command;
    uint32_t kind;
    uint32_t nregions;
    uint64_t features;
    uint64_t section;
    uint64_t ram_size;
    uint64_t kick_event;
    uint64_t call_event;
    WinShmRegion regions[WIN_SHM_REGIONS];
    WinShmQueue queues[WIN_SHM_QUEUES];
} WinShmRequest;

_Static_assert(sizeof(WinShmRequest) == 344, "WinShmRequest wire size");

#endif
