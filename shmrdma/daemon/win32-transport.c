/* SPDX-License-Identifier: GPL-2.0 */
/* Included by shmrdmad.c. The pipe carries device state, never guest data. */
#include <aclapi.h>

static SRWLOCK win_devices_lock = SRWLOCK_INIT;
static volatile LONG win_clients;

struct win_section {
	struct win_section *next;
	void *view;
	uint64_t size;
	uint64_t handle;
	uint64_t last_trim;
	uint64_t trim_seq;
	ULONG pid;
	unsigned int refs;
};

static struct win_section *win_sections;

struct win_port {
	struct vdev dev;
	HANDLE pipe;
	HANDLE client;
	HANDLE kick;
	HANDLE call;
	ULONG pid;
	struct win_section *sections[WIN_SHM_REGIONS];
	unsigned int nsections;
	unsigned int max_queue_pairs;
	bool listed;
};

static HANDLE win_duplicate(HANDLE proc, uint64_t handle, DWORD access)
{
	HANDLE copy = NULL;

	DuplicateHandle(proc, (HANDLE)(uintptr_t)handle, GetCurrentProcess(),
			&copy, access, FALSE, 0);
	return copy;
}

static void win_section_put(struct win_section *section)
{
	if (--section->refs)
		return;
	struct win_section **link = &win_sections;

	while (*link != section)
		link = &(*link)->next;
	*link = section->next;
	UnmapViewOfFile(section->view);
	free(section);
}

static void win_port_reset(struct win_port *p)
{
	struct vdev *d = &p->dev;

	if (p->listed) {
		wlock();
		d->dead = true;
		dev_reset_state(d);
		if (d->port)
			net_port_free(d);
		for (struct vdev **link = &g_devs; *link; link = &(*link)->next) {
			if (*link == d) {
				*link = d->next;
				break;
			}
		}
		wunlock();
		p->listed = false;
	}
	free(d->mrs);
	d->mrs = NULL;
	if (p->kick)
		CloseHandle(p->kick);
	if (p->call)
		CloseHandle(p->call);
	for (unsigned int i = 0; i < p->nsections; i++)
		win_section_put(p->sections[i]);
	p->nsections = 0;
	p->kick = p->call = NULL;
	memset(d->vq, 0, sizeof(d->vq));
	d->nmap = 0;
	d->dead = false;
	d->stopped = false;
}

/* All ports of a QEMU use the same view of each RAM section. */
static struct win_section *win_section_get(struct win_port *p,
					 const WinShmRegion *r)
{
	struct win_section *s;
	uint64_t bytes = r->section_size + sizeof(WinShmTrim);
	HANDLE handle;

	if (bytes < r->section_size)
		return NULL;
	for (s = win_sections; s; s = s->next) {
		if (s->pid == p->pid && s->handle == r->section) {
			if (s->size != r->section_size)
				return NULL;
			s->refs++;
			return s;
		}
	}
	handle = win_duplicate(p->client, r->section,
			       SECTION_MAP_READ | SECTION_MAP_WRITE);
	if (!handle) {
		LOG("cannot duplicate the RAM section (%lu)", GetLastError());
		return NULL;
	}
	s = calloc(1, sizeof(*s));
	if (s)
		s->view = MapViewOfFile(handle, FILE_MAP_READ | FILE_MAP_WRITE,
					0, 0, bytes);
	CloseHandle(handle);
	if (!s || !s->view) {
		LOG("cannot map guest RAM (%lu)", GetLastError());
		free(s);
		return NULL;
	}
	s->size = r->section_size;
	WinShmTrim *trim = (void *)((uint8_t *)s->view + s->size);

	s->trim_seq = ACQ(&trim->sequence);
	s->pid = p->pid;
	s->handle = r->section;
	s->refs = 1;
	s->next = win_sections;
	win_sections = s;
	return s;
}

static bool win_map_ram(struct win_port *p, const WinShmRequest *req)
{
	struct vdev *d = &p->dev;

	if (!req->nregions || req->nregions > WIN_SHM_REGIONS)
		return false;
	for (uint32_t i = 0; i < req->nregions; i++) {
		const WinShmRegion *r = &req->regions[i];
		struct win_section *s;

		if (!r->size || r->section_size % WIN_SHM_PAGE_SIZE ||
		    r->offset >= r->section_size ||
		    r->size > r->section_size - r->offset ||
		    r->size > UINT64_MAX - r->gpa)
			return false;
		s = win_section_get(p, r);
		if (!s)
			return false;
		p->sections[p->nsections++] = s;
		d->map[i] = (struct mapping) {
			.gpa = r->gpa,
			.uaddr = r->gpa,
			.size = r->size,
			.hva = (uint8_t *)s->view + r->offset,
		};
	}
	d->nmap = req->nregions;
	return true;
}

static void win_unlock_pages(struct win_section *s, uint64_t first, uint64_t last)
{
	if (last > first)
		VirtualUnlock((uint8_t *)s->view + first * WIN_SHM_PAGE_SIZE,
			      (last - first) * WIN_SHM_PAGE_SIZE);
}

static void win_trim_sections(void)
{
	uint64_t now = now_ns();

	for (struct win_section *s = win_sections; s; s = s->next) {
		WinShmTrim *trim = (void *)((uint8_t *)s->view + s->size);
		uint64_t first = 0, end = 0, head, start;
		uint64_t pages = s->size / WIN_SHM_PAGE_SIZE;

		if (now - s->last_trim < 200000000)
			continue;
		s->last_trim = now;
		head = ACQ(&trim->sequence);
		start = s->trim_seq;
		if (head - start >= WIN_SHM_TRIM_RECORDS) {
			win_unlock_pages(s, 0, pages);
		} else {
			for (uint64_t seq = start; seq != head; seq++) {
				uint64_t record = RLX(&trim->records[
						 seq % WIN_SHM_TRIM_RECORDS]);
				uint64_t from = record >> 32;
				uint64_t count = (uint32_t)record;

				if (!count || from > pages || count > pages - from) {
					first = 0;
					end = pages;
					break;
				}
				if (from == end) {
					end += count;
				} else if (from + count == first) {
					first = from;
				} else {
					win_unlock_pages(s, first, end);
					first = from;
					end = from + count;
				}
			}
			if (ACQ(&trim->sequence) - start >= WIN_SHM_TRIM_RECORDS) {
				first = 0;
				end = pages;
			}
			win_unlock_pages(s, first, end);
		}
		s->trim_seq = head;
	}
}

static bool win_start(struct win_port *p, const WinShmRequest *req)
{
	struct vdev *d = &p->dev;
	unsigned int queues;

	if (p->listed || req->kind > WIN_SHM_NET)
		return false;

	d->kind = req->kind == WIN_SHM_NET ? KIND_NET : KIND_RDMA;
	d->features = req->features;
	p->kick = win_duplicate(p->client, req->kick_event, SYNCHRONIZE);
	p->call = win_duplicate(p->client, req->call_event, EVENT_MODIFY_STATE);
	if (!p->kick || !p->call) {
		LOG("cannot duplicate virtqueue events (%lu)", GetLastError());
		goto error;
	}
	if (!win_map_ram(p, req))
		goto error;

	if (d->kind == KIND_NET && (!req->queue_pairs ||
				   req->queue_pairs > NET_MAX_QP))
		goto error;
	p->max_queue_pairs = req->queue_pairs;
	queues = d->kind == KIND_NET ? 2 * p->max_queue_pairs : SHMRDMA_NUM_VQS;
	for (unsigned int i = 0; i < queues; i++) {
		const WinShmQueue *source = &req->queues[i];
		struct vq *q = &d->vq[i];

		if (!source->size || source->size > 256 ||
		    (source->size & (source->size - 1)) ||
		    !source->desc || !source->avail || !source->used) {
			LOG("invalid queue %u layout", i);
			goto error;
		}
		q->num = source->size;
		q->desc_ua = source->desc;
		q->avail_ua = source->avail;
		q->used_ua = source->used;
		q->callfd = (intptr_t)p->call;
		q->kickfd = -1;
		if (vq_map(d, q)) {
			LOG("queue %u rings do not map into guest RAM", i);
			goto error;
		}
		q->started = true;
		q->enabled = d->kind != KIND_NET || i < 2;
	}
	if (d->kind == KIND_NET && net_port_new(d))
		goto error;

	wlock();
	d->id = g_next_dev_id++;
	d->next = g_devs;
	g_devs = d;
	p->listed = true;
	if (d->port)
		net_attach(d);
	wunlock();
	LOG("dev%d: Windows %s started", d->id,
	    d->kind == KIND_NET ? "shmnet" : "shmrdma");
	return true;

error:
	win_port_reset(p);
	return false;
}

static void win_kick(struct win_port *p)
{
	struct vdev *d = &p->dev;

	if (!p->listed || d->stopped)
		return;
	if (d->kind == KIND_NET) {
		wake_workers();
		return;
	}

	ctrl_process(d);
	plat_spin_lock(&d->evq_lock);
	if (d->irq_pending)
		dev_send_irq(d);
	plat_spin_unlock(&d->evq_lock);
	wake_workers_for(d);
}

static bool win_set_queue_pairs(struct win_port *p, unsigned int pairs)
{
	struct vdev *d = &p->dev;

	if (!p->listed || !d->port || !pairs || pairs > p->max_queue_pairs)
		return false;
	wlock();
	for (unsigned int i = 0; i < p->max_queue_pairs; i++) {
		bool enabled = i < pairs;

		d->vq[NET_RXQ(i)].enabled = enabled;
		d->vq[NET_TXQ(i)].enabled = enabled;
		if (enabled)
			netq_serve(&d->port->q[i]);
		else
			netq_unserve(&d->port->q[i]);
	}
	wunlock();
	wake_workers();
	return true;
}

static bool win_dispatch(struct win_port *port, const WinShmRequest *req)
{
	if (req->version != WIN_SHM_VERSION)
		return false;
	switch (req->command) {
	case WIN_SHM_START:
		return win_start(port, req);
	case WIN_SHM_SET_QUEUE_PAIRS:
		return win_set_queue_pairs(port, req->queue_pairs);
	case WIN_SHM_RESET:
		win_port_reset(port);
		return true;
	case WIN_SHM_PAUSE:
	case WIN_SHM_RESUME:
		if (!port->listed)
			return false;
		wlock();
		port->dev.stopped = req->command == WIN_SHM_PAUSE;
		wunlock();
		if (req->command == WIN_SHM_RESUME)
			win_kick(port);
		return true;
	default:
		return false;
	}
}

static bool win_reply(HANDLE pipe, HANDLE event, const void *buf, DWORD len)
{
	OVERLAPPED op = { .hEvent = event };
	DWORD done;

	if (!WriteFile(pipe, buf, len, &done, &op) &&
	    (GetLastError() != ERROR_IO_PENDING ||
	     !GetOverlappedResult(pipe, &op, &done, TRUE)))
		return false;
	return done == len;
}

static bool win_read(struct win_port *p, HANDLE event, WinShmRequest *req)
{
	OVERLAPPED op = { .hEvent = event };
	DWORD done;
	HANDLE events[2] = { event, p->kick };

	if (ReadFile(p->pipe, req, sizeof(*req), &done, &op))
		return done == sizeof(*req);
	if (GetLastError() != ERROR_IO_PENDING)
		return false;
	for (;;) {
		DWORD ready = WaitForMultipleObjects(p->kick ? 2 : 1, events,
						     FALSE, p->kick ? 200 : INFINITE);

		if (ready == WAIT_OBJECT_0)
			break;
		if (ready != WAIT_OBJECT_0 + 1 && ready != WAIT_TIMEOUT) {
			CancelIoEx(p->pipe, &op);
			GetOverlappedResult(p->pipe, &op, &done, TRUE);
			return false;
		}
		AcquireSRWLockExclusive(&win_devices_lock);
		if (ready != WAIT_TIMEOUT)
			win_kick(p);
		win_trim_sections();
		ReleaseSRWLockExclusive(&win_devices_lock);
	}
	return GetOverlappedResult(p->pipe, &op, &done, FALSE) &&
	       done == sizeof(*req);
}

static void *win_serve(void *arg)
{
	struct win_port p = { .pipe = arg };
	HANDLE event = CreateEventW(NULL, TRUE, FALSE, NULL);
	WinShmRequest req;

	if (!event || !GetNamedPipeClientProcessId(p.pipe, &p.pid))
		goto out;
	p.client = OpenProcess(PROCESS_DUP_HANDLE, FALSE, p.pid);
	if (!p.client) {
		LOG("cannot open pipe client process %lu (%lu)", p.pid, GetLastError());
		goto out;
	}

	plat_spin_init(&p.dev.evq_lock);
	plat_spin_init(&p.dev.mr_lock);
	plat_spin_init(&p.dev.log_lock);
	plat_spin_init(&p.dev.fault_lock);
	p.dev.log_t = now_ns();
	p.dev.log_tokens = GLOG_BURST;

	while (win_read(&p, event, &req)) {
		uint32_t reply;

		AcquireSRWLockExclusive(&win_devices_lock);
		if (req.version == WIN_SHM_VERSION &&
		    req.command == WIN_SHM_CONTROL && !p.listed) {
			struct ctl_out out = {0};

			req.command_text[sizeof(req.command_text) - 1] = 0;
			ctl_request(req.command_text, &out);
			ReleaseSRWLockExclusive(&win_devices_lock);
			win_reply(p.pipe, event, out.buf, out.len);
			break;
		}
		reply = win_dispatch(&p, &req) ? 0 : 1;
		ReleaseSRWLockExclusive(&win_devices_lock);
		if (!win_reply(p.pipe, event, &reply, sizeof(reply)))
			break;
	}
	AcquireSRWLockExclusive(&win_devices_lock);
	win_port_reset(&p);
	ReleaseSRWLockExclusive(&win_devices_lock);
	plat_spin_destroy(&p.dev.fault_lock);
	plat_spin_destroy(&p.dev.log_lock);
	plat_spin_destroy(&p.dev.mr_lock);
	plat_spin_destroy(&p.dev.evq_lock);

out:
	if (p.client)
		CloseHandle(p.client);
	if (event)
		CloseHandle(event);
	CloseHandle(p.pipe);
	InterlockedDecrement(&win_clients);
	return NULL;
}

static PACL win_user_acl(void)
{
	EXPLICIT_ACCESSA access = {0};
	PACL acl = NULL;
	HANDLE token;
	DWORD len = 0;
	TOKEN_USER *user;

	if (!OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &token))
		return NULL;
	GetTokenInformation(token, TokenUser, NULL, 0, &len);
	user = malloc(len);
	if (user && GetTokenInformation(token, TokenUser, user, len, &len)) {
		access.grfAccessPermissions = GENERIC_READ | GENERIC_WRITE;
		access.grfAccessMode = SET_ACCESS;
		BuildTrusteeWithSidA(&access.Trustee, user->User.Sid);
		if (SetEntriesInAclA(1, &access, NULL, &acl) != ERROR_SUCCESS)
			acl = NULL;
	}
	free(user);
	CloseHandle(token);
	return acl;
}

static HANDLE win_open_client(const char *path, ULONG *pid)
{
	char expected[MAX_PATH], actual[MAX_PATH];
	DWORD len = sizeof(actual);
	HANDLE pipe, server;
	bool match = false;

	if (strncmp(path, "\\\\.\\pipe\\", 9))
		return INVALID_HANDLE_VALUE;
	pipe = CreateFileA(path, GENERIC_READ | GENERIC_WRITE, 0, NULL,
			   OPEN_EXISTING,
			   SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION, NULL);
	if (pipe == INVALID_HANDLE_VALUE)
		return pipe;
	if (GetNamedPipeServerProcessId(pipe, pid)) {
		server = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, *pid);
		if (server) {
			match = GetModuleFileNameA(NULL, expected, sizeof(expected)) &&
				QueryFullProcessImageNameA(server, 0, actual, &len) &&
				!_stricmp(expected, actual);
			CloseHandle(server);
		}
	}
	if (!match) {
		CloseHandle(pipe);
		return INVALID_HANDLE_VALUE;
	}
	return pipe;
}

static int win_probe(const char *path)
{
	ULONG pid;
	HANDLE pipe = win_open_client(path, &pid);

	if (pipe == INVALID_HANDLE_VALUE)
		return 1;
	CloseHandle(pipe);
	printf("%lu\n", pid);
	return 0;
}

static int win_control(const char *path, const char *line)
{
	WinShmRequest req = {
		.version = WIN_SHM_VERSION,
		.command = WIN_SHM_CONTROL,
	};
	struct ctl_out out;
	DWORD size;
	ULONG pid;
	HANDLE pipe;
	bool ok;

	if (strlen(line) >= sizeof(req.command_text))
		return 2;
	strcpy(req.command_text, line);
	pipe = win_open_client(path, &pid);
	if (pipe == INVALID_HANDLE_VALUE)
		return 1;
	ok = WriteFile(pipe, &req, sizeof(req), &size, NULL) &&
	     size == sizeof(req) &&
	     ReadFile(pipe, out.buf, sizeof(out.buf), &size, NULL);
	CloseHandle(pipe);
	if (!ok)
		return 1;
	return fwrite(out.buf, 1, size, stdout) == size ? 0 : 1;
}

static bool win_accept(HANDLE pipe, HANDLE event, bool *idle)
{
	OVERLAPPED op = { .hEvent = event };
	DWORD done, ready, err;

	if (ConnectNamedPipe(pipe, &op))
		return true;
	err = GetLastError();
	if (err == ERROR_PIPE_CONNECTED)
		return true;
	if (err != ERROR_IO_PENDING)
		return false;

	do {
		ready = WaitForSingleObject(event, 30000);
	} while (ready == WAIT_TIMEOUT && InterlockedCompareExchange(&win_clients, 0, 0));

	if (ready != WAIT_OBJECT_0)
		CancelIoEx(pipe, &op);
	if (GetOverlappedResult(pipe, &op, &done, TRUE))
		return true;
	*idle = ready == WAIT_TIMEOUT && GetLastError() == ERROR_OPERATION_ABORTED;
	return false;
}

int main(int argc, char **argv)
{
	SECURITY_DESCRIPTOR desc;
	SECURITY_ATTRIBUTES attrs = { sizeof(attrs), &desc, FALSE };
	HANDLE event;
	PACL acl;
	DWORD mode = PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED |
		     FILE_FLAG_FIRST_PIPE_INSTANCE;

	if (argc == 4 && !strcmp(argv[1], "--control"))
		return win_control(argv[2], argv[3]);
	if (argc == 3 && !strcmp(argv[1], "--probe"))
		return win_probe(argv[2]);
	if (argc != 2 || strncmp(argv[1], "\\\\.\\pipe\\", 9) || !argv[1][9]) {
		fprintf(stderr, "usage: shmrdmad.exe \\\\.\\pipe\\NAME\n");
		return 2;
	}

	acl = win_user_acl();
	if (!acl || !InitializeSecurityDescriptor(&desc, SECURITY_DESCRIPTOR_REVISION) ||
	    !SetSecurityDescriptorDacl(&desc, TRUE, acl, FALSE)) {
		LOG("cannot restrict the named pipe to this Windows user");
		return 1;
	}
	event = CreateEventW(NULL, TRUE, FALSE, NULL);
	if (!event)
		return 1;

	setvbuf(stderr, NULL, _IONBF, 0);
	plat_init();
	if (start_workers())
		return 1;

	for (;;) {
		HANDLE pipe;
		pthread_t thread;
		bool idle = false;

		pipe = CreateNamedPipeA(argv[1], mode,
					PIPE_TYPE_MESSAGE | PIPE_READMODE_MESSAGE |
					PIPE_REJECT_REMOTE_CLIENTS,
					PIPE_UNLIMITED_INSTANCES, 4096, 4096, 0,
					&attrs);
		if (pipe == INVALID_HANDLE_VALUE) {
			LOG("cannot create named pipe (%lu)", GetLastError());
			return 1;
		}
		if (mode & FILE_FLAG_FIRST_PIPE_INSTANCE) {
			printf("ready %lu\n", GetCurrentProcessId());
			fflush(stdout);
			mode &= ~FILE_FLAG_FIRST_PIPE_INSTANCE;
		}
		if (!win_accept(pipe, event, &idle)) {
			CloseHandle(pipe);
			if (idle)
				return 0;
			continue;
		}
		InterlockedIncrement(&win_clients);
		if (pthread_create(&thread, NULL, win_serve, pipe)) {
			InterlockedDecrement(&win_clients);
			CloseHandle(pipe);
		} else {
			pthread_detach(thread);
		}
	}
}
