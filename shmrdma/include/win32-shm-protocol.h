/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef WIN32_SHM_PROTOCOL_H
#define WIN32_SHM_PROTOCOL_H

#include <stdint.h>

#define WIN_SHM_VERSION 3
#define WIN_SHM_REGIONS 32
#define WIN_SHM_RDMA_QUEUES 3
#define WIN_SHM_MAX_QUEUE_PAIRS 8
#define WIN_SHM_QUEUES (2 * WIN_SHM_MAX_QUEUE_PAIRS)
#define WIN_SHM_CTL_SIZE 512

enum WinShmCommand {
    WIN_SHM_START = 1,
    WIN_SHM_RESET,
    WIN_SHM_PAUSE,
    WIN_SHM_RESUME,
    WIN_SHM_SET_QUEUE_PAIRS,
    WIN_SHM_CONTROL,
};

enum WinShmKind {
    WIN_SHM_RDMA,
    WIN_SHM_NET,
};

typedef struct WinShmRegion {
    uint64_t gpa;
    uint64_t size;
    uint64_t offset;
    uint64_t section;
    uint64_t section_size;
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
    uint64_t kick_event;
    uint64_t call_event;
    uint32_t queue_pairs;
    uint32_t reserved;
    WinShmRegion regions[WIN_SHM_REGIONS];
    WinShmQueue queues[WIN_SHM_QUEUES];
    char command_text[WIN_SHM_CTL_SIZE];
} WinShmRequest;

_Static_assert(sizeof(WinShmRequest) == 2352, "WinShmRequest wire size");

#define WIN_SHM_PAGE_SIZE 4096
#define WIN_SHM_TRIM_RECORDS 4096

typedef struct WinShmTrim {
    uint64_t sequence;
    uint64_t records[WIN_SHM_TRIM_RECORDS];
} WinShmTrim;

#endif
