// SPDX-License-Identifier: GPL-2.0
/*
 * Saving and loading an RDMA device for a memory snapshot of its VM.
 * Included by shmrdmad.c.
 *
 * QEMU asks for a stopped device's state while it saves the VM, and
 * gives it back to the device of the QEMU that loads it
 * (SET_DEVICE_STATE_FD, then CHECK_DEVICE_STATE).  The rings, their
 * records and the event queue are guest memory, which QEMU saves; this
 * is what only the daemon holds: where they are, its own positions in
 * them, the QPs' connections and the MRs.
 *
 * A device is loaded in two steps, because QEMU sends the memory table
 * only when the VM resumes.  state_load() makes every object, with no
 * pointer into the guest, and leaves the device stopped: its peers find
 * it and wait for it, as for any stopped VM.  state_map() fills in the
 * pointers once the memory is there, and the rings then restart as
 * after a VM stop.
 *
 * Link faults are the daemon's, not the device's, and are not saved: a
 * send held by one starts its wait again.
 */

#define ST_MAGIC	0x5453445248534853ull
#define ST_FORMAT	1	/* STATE_FORMAT in ltvm_pkg/shmrdma.py */
#define ST_MAX		(256u << 20)
#define ST_NONE		UINT64_MAX	/* no guest address */

enum { ST_F_INIT = 1, ST_F_QUIET = 2, ST_F_IRQ = 4 };
enum { ST_QP_USER = 1, ST_QP_FATAL = 2, ST_QP_ERR_REQ = 4,
       ST_QP_TIMEOUT = 8 };

struct st_vq {
	uint32_t mark, num, base, pad;
	uint64_t desc, avail, used;
};

struct st_hdr {
	uint64_t magic;
	uint32_t format, abi, flags, pad;
	uint32_t ncq, nqp, nmr, gid_mask;
	uint64_t shared, eq;
	uint32_t eq_entries, eq_prod;
	uint8_t gids[SHMRDMA_MAX_GID][16];
	struct st_vq vq[SHMRDMA_NUM_VQS];
};

/* followed by the guest addresses of the ring's pages */
struct st_cq {
	uint64_t rec;
	uint32_t cqn, prod, overflowed, entries, npages, pad;
};

/* followed by those of the send queue's pages, then the receive queue's */
struct st_qp {
	uint64_t rec;
	uint32_t qpn, type, state, flags;
	uint32_t scqn, rcqn;
	uint32_t sq_entries, sq_esz, sq_npages, sq_cons;
	uint32_t rq_entries, rq_esz, rq_npages, rq_cons;
	uint32_t dqpn, qkey, rnr_retry, timeout, retry_cnt;
	uint32_t pdn, access, pad;
	uint8_t dgid[16];
};

/* followed by its page list */
struct st_mr {
	uint64_t iova, length;
	uint32_t key, access, page_shift, npages, fpo, pdn, cap;
	uint8_t user, valid, pad[2];
};

_Static_assert(!(sizeof(struct st_hdr) % 8) && !(sizeof(struct st_cq) % 8) &&
	       !(sizeof(struct st_qp) % 8) && !(sizeof(struct st_mr) % 8),
	       "saved records keep the addresses after them aligned");

/* ---------------------------------------------------------------- */
/* saving                                                           */

struct st_buf {
	uint8_t *p;
	size_t len, cap;
	bool bad;
};

static void st_put(struct st_buf *b, const void *v, size_t n)
{
	if (b->bad || n > ST_MAX - b->len) {
		b->bad = true;
		return;
	}
	if (b->len + n > b->cap) {
		size_t cap = (b->len + n) * 2;
		uint8_t *p = realloc(b->p, cap);

		if (!p) {
			b->bad = true;
			return;
		}
		b->p = p;
		b->cap = cap;
	}
	memcpy(b->p + b->len, v, n);
	b->len += n;
}

static uint64_t map_gpa(const struct mapping *m, int n, const uint8_t *p)
{
	for (int i = 0; i < n; i++)
		if (p >= m[i].hva && (uint64_t)(p - m[i].hva) < m[i].size)
			return m[i].gpa + (p - m[i].hva);
	return ST_NONE;
}

/* the guest address of p, which may point into a map since replaced */
static uint64_t st_gpa(struct vdev *d, struct st_buf *b, const void *p)
{
	uint64_t gpa = map_gpa(d->map, d->nmap, p);

	if (gpa == ST_NONE)
		gpa = map_gpa(d->old, d->nold, p);
	if (gpa == ST_NONE)
		b->bad = true;
	return gpa;
}

static uint64_t uaddr_gpa(struct vdev *d, struct st_buf *b, uint64_t ua)
{
	for (int i = 0; i < d->nmap; i++)
		if (ua >= d->map[i].uaddr &&
		    ua - d->map[i].uaddr < d->map[i].size)
			return d->map[i].gpa + (ua - d->map[i].uaddr);
	b->bad = true;
	return ST_NONE;
}

static void st_put_ring(struct vdev *d, struct st_buf *b, const struct ring *r)
{
	for (uint32_t i = 0; i < r->npages && !b->bad; i++) {
		uint64_t gpa = st_gpa(d, b, r->pages[i]);

		st_put(b, &gpa, sizeof(gpa));
	}
}

/* d's state in *b; caller holds wlock */
static int state_save(struct vdev *d, struct st_buf *b)
{
	struct st_hdr h = { .magic = ST_MAGIC, .format = ST_FORMAT,
			    .abi = SHMRDMA_ABI_VERSION };

	/* loaded and not resumed since: as it came */
	if (d->loaded) {
		st_put(b, d->loaded, d->loaded_len);
		return b->bad ? -1 : 0;
	}
	if (!d->initialized) {
		st_put(b, &h, sizeof(h));
		return b->bad ? -1 : 0;
	}
	if (!d->stopped)
		return -1;
	h.flags = ST_F_INIT | (d->quiet_errs ? ST_F_QUIET : 0) |
		  (d->irq_pending ? ST_F_IRQ : 0);
	h.shared = st_gpa(d, b, d->shared);
	h.eq = st_gpa(d, b, d->eq);
	h.eq_entries = d->eq_entries;
	h.eq_prod = d->eq_prod;
	for (int i = 0; i < SHMRDMA_MAX_GID; i++)
		if (d->gid_valid[i]) {
			h.gid_mask |= 1u << i;
			memcpy(h.gids[i], d->gids[i], 16);
		}
	for (int i = 0; i < SHMRDMA_NUM_VQS; i++) {
		struct vq *q = &d->vq[i];

		if (!q->mark)
			continue;
		h.vq[i].mark = 1;
		h.vq[i].num = q->mark_num;
		h.vq[i].base = q->mark_base;
		h.vq[i].desc = uaddr_gpa(d, b, q->mark_desc);
		h.vq[i].avail = uaddr_gpa(d, b, q->mark_avail);
		h.vq[i].used = uaddr_gpa(d, b, q->mark_used);
	}
	for (int i = 0; i < SHMRDMA_MAX_CQ; i++)
		h.ncq += !!d->cqs[i];
	for (int i = 0; i < SHMRDMA_MAX_QP; i++)
		h.nqp += !!d->qps[i];
	for (int i = 0; i < SHMRDMA_MAX_MR; i++)
		h.nmr += !!d->mrs[i];
	st_put(b, &h, sizeof(h));

	for (int i = 0; i < SHMRDMA_MAX_CQ && !b->bad; i++) {
		struct cq *cq = d->cqs[i];

		if (!cq)
			continue;
		struct st_cq s = {
			.rec = st_gpa(d, b, cq->rec), .cqn = cq->cqn,
			.prod = cq->prod, .overflowed = cq->overflowed,
			.entries = cq->ring.entries, .npages = cq->ring.npages,
		};

		st_put(b, &s, sizeof(s));
		st_put_ring(d, b, &cq->ring);
	}
	for (int i = 0; i < SHMRDMA_MAX_QP && !b->bad; i++) {
		struct qp *qp = d->qps[i];

		if (!qp)
			continue;
		struct st_qp s = {
			.rec = st_gpa(d, b, qp->rec), .qpn = qp->qpn,
			.type = qp->type, .state = qp->state,
			.flags = (qp->user ? ST_QP_USER : 0) |
				 (qp->fatal_sent ? ST_QP_FATAL : 0) |
				 (RLX(&qp->err_req) ? ST_QP_ERR_REQ : 0) |
				 (qp->timeout_known ? ST_QP_TIMEOUT : 0),
			.scqn = qp->scq->cqn, .rcqn = qp->rcq->cqn,
			.sq_entries = qp->sq.entries, .sq_esz = qp->sq.esz,
			.sq_npages = qp->sq.npages, .sq_cons = qp->sq_cons,
			.rq_entries = qp->rq.entries, .rq_esz = qp->rq.esz,
			.rq_npages = qp->rq.npages, .rq_cons = qp->rq_cons,
			.dqpn = qp->dqpn, .qkey = qp->qkey,
			.rnr_retry = qp->rnr_retry, .timeout = qp->timeout,
			.retry_cnt = qp->retry_cnt, .pdn = qp->pdn,
			.access = qp->access,
		};

		memcpy(s.dgid, qp->dgid, 16);
		st_put(b, &s, sizeof(s));
		st_put_ring(d, b, &qp->sq);
		st_put_ring(d, b, &qp->rq);
	}
	for (int i = 0; i < SHMRDMA_MAX_MR && !b->bad; i++) {
		struct mr *mr = d->mrs[i];

		if (!mr)
			continue;
		struct st_mr s = {
			.iova = mr->iova, .length = mr->length, .key = mr->key,
			.access = mr->access, .page_shift = mr->page_shift,
			.npages = mr->npages, .fpo = mr->fpo, .pdn = mr->pdn,
			.cap = mr->cap, .user = mr->user, .valid = mr->valid,
		};

		st_put(b, &s, sizeof(s));
		st_put(b, mr->pages, mr->npages * 8ull);
	}
	return b->bad ? -1 : 0;
}

/* ---------------------------------------------------------------- */
/* loading                                                          */

struct st_cur {
	const uint8_t *p;
	size_t left;
};

static const void *st_take(struct st_cur *c, uint64_t n)
{
	const void *p = c->p;

	if (n > c->left)
		return NULL;
	c->p += n;
	c->left -= n;
	return p;
}

static bool st_get(struct st_cur *c, void *v, size_t n)
{
	const void *p = st_take(c, n);

	if (p)
		memcpy(v, p, n);
	return p;
}

static bool st_ring_ok(uint32_t entries, uint32_t esz, uint32_t npages,
		       uint32_t max, size_t min_esz)
{
	return entries && !(entries & (entries - 1)) && entries <= max &&
	       esz >= min_esz && !(esz & (esz - 1)) && esz <= 4096 &&
	       npages == ((uint64_t)entries * esz + 4095) / 4096;
}

static int st_load_cq(struct vdev *d, struct st_cur *c)
{
	struct st_cq s;
	struct cq *cq;

	if (!st_get(c, &s, sizeof(s)) || s.cqn >= SHMRDMA_MAX_CQ ||
	    d->cqs[s.cqn] ||
	    !st_ring_ok(s.entries, sizeof(struct shmrdma_cqe), s.npages,
			SHMRDMA_MAX_CQE, 1) ||
	    !st_take(c, s.npages * 8ull))
		return -1;
	cq = calloc(1, sizeof(*cq));
	if (!cq)
		return -1;
	plat_spin_init(&cq->lock);
	cq->dev = d;
	cq->cqn = s.cqn;
	cq->prod = s.prod;
	cq->overflowed = s.overflowed;
	cq->ring.entries = s.entries;
	cq->ring.esz = sizeof(struct shmrdma_cqe);
	cq->ring.npages = s.npages;
	d->cqs[s.cqn] = cq;
	return 0;
}

static int st_load_qp(struct vdev *d, struct st_cur *c)
{
	struct st_qp s;
	struct qp *qp;

	if (!st_get(c, &s, sizeof(s)) || s.qpn >= SHMRDMA_MAX_QP ||
	    d->qps[s.qpn] || s.state > QPS_ERR ||
	    s.scqn >= SHMRDMA_MAX_CQ || !d->cqs[s.scqn] ||
	    s.rcqn >= SHMRDMA_MAX_CQ || !d->cqs[s.rcqn] ||
	    !st_ring_ok(s.sq_entries, s.sq_esz, s.sq_npages,
			SHMRDMA_MAX_QP_WR, SHMRDMA_WQE_HDR) ||
	    !st_ring_ok(s.rq_entries, s.rq_esz, s.rq_npages,
			SHMRDMA_MAX_QP_WR, sizeof(struct shmrdma_rq_wqe)) ||
	    !st_take(c, (s.sq_npages + (uint64_t)s.rq_npages) * 8))
		return -1;
	qp = calloc(1, sizeof(*qp));
	if (!qp)
		return -1;
	plat_spin_init(&qp->rq_lock);
	qp->dev = d;
	qp->qpn = s.qpn;
	qp->type = s.type;
	qp->state = s.state;
	qp->user = s.flags & ST_QP_USER;
	qp->fatal_sent = s.flags & ST_QP_FATAL;
	qp->err_req = !!(s.flags & ST_QP_ERR_REQ);
	qp->timeout_known = s.flags & ST_QP_TIMEOUT;
	qp->scq = d->cqs[s.scqn];
	qp->rcq = d->cqs[s.rcqn];
	qp->sq = (struct ring){ s.sq_entries, s.sq_esz, s.sq_npages, NULL };
	qp->rq = (struct ring){ s.rq_entries, s.rq_esz, s.rq_npages, NULL };
	qp->sq_cons = s.sq_cons;
	qp->rq_cons = s.rq_cons;
	memcpy(qp->dgid, s.dgid, 16);
	qp->dqpn = s.dqpn;
	qp->qkey = s.qkey;
	qp->rnr_retry = s.rnr_retry;
	qp->timeout = s.timeout;
	qp->retry_cnt = s.retry_cnt;
	qp->pdn = s.pdn;
	qp->access = s.access;
	d->qps[s.qpn] = qp;
	return 0;
}

static int st_load_mr(struct vdev *d, struct st_cur *c)
{
	const void *pl;
	uint32_t idx, *used;
	struct st_mr s;
	struct mr *mr;

	if (!st_get(c, &s, sizeof(s)))
		return -1;
	idx = SHMRDMA_KEY_INDEX(s.key);
	used = s.user ? &d->umr_pages : &d->mr_pages;
	pl = st_take(c, s.npages * 8ull);
	if (!pl || !idx || idx >= SHMRDMA_MAX_MR || d->mrs[idx] ||
	    s.npages > s.cap || s.cap > DEV_MR_PAGES - *used ||
	    s.page_shift < 12 || s.page_shift > 30 || s.fpo >> s.page_shift)
		return -1;
	mr = calloc(1, sizeof(*mr));
	if (!mr)
		return -1;
	if (s.cap) {
		mr->pages = malloc(s.cap * 8ull);
		if (!mr->pages) {
			free(mr);
			return -1;
		}
		memcpy(mr->pages, pl, s.npages * 8ull);
	}
	mr->key = s.key;
	mr->access = s.access;
	mr->iova = s.iova;
	mr->length = s.length;
	mr->page_shift = s.page_shift;
	mr->npages = s.npages;
	mr->fpo = s.fpo;
	mr->pdn = s.pdn;
	mr->user = s.user;
	mr->valid = s.valid;
	mr->cap = s.cap;
	*used += s.cap;
	d->mrs[idx] = mr;
	return 0;
}

/*
 * Make d the device buf describes, stopped and with no pointer into its
 * guest, and keep buf for state_map().  Takes buf over, also when it
 * fails.  Caller holds wlock.
 */
static int state_load(struct vdev *d, uint8_t *buf, size_t len)
{
	struct st_cur c = { buf, len };
	struct st_hdr h;
	char gs[64];

	dev_reset_state(d);
	if (!st_get(&c, &h, sizeof(h)) || h.magic != ST_MAGIC ||
	    h.format != ST_FORMAT || h.abi != SHMRDMA_ABI_VERSION) {
		LOG("dev%d: saved state is of another shmrdmad", d->id);
		goto bad;
	}
	if (!(h.flags & ST_F_INIT)) {
		free(buf);
		return 0;
	}
	for (int i = 0; i < SHMRDMA_MAX_GID; i++) {
		if (!(h.gid_mask & (1u << i)))
			continue;
		for (struct vdev *o = g_devs; o; o = o->next)
			if (o != d && !o->dead && o->initialized &&
			    dev_has_gid(o, h.gids[i])) {
				gid_str(h.gids[i], gs, sizeof(gs));
				LOG("dev%d: saved gid %s is dev%d's", d->id,
				    gs, o->id);
				goto bad;
			}
	}
	if (!h.eq_entries || (h.eq_entries & (h.eq_entries - 1)))
		goto bad;
	if (!d->mrs)
		d->mrs = calloc(SHMRDMA_MAX_MR, sizeof(*d->mrs));
	if (!d->mrs)
		goto bad;
	for (uint32_t i = 0; i < h.ncq; i++)
		if (st_load_cq(d, &c))
			goto bad;
	for (uint32_t i = 0; i < h.nqp; i++)
		if (st_load_qp(d, &c))
			goto bad;
	for (uint32_t i = 0; i < h.nmr; i++)
		if (st_load_mr(d, &c))
			goto bad;
	if (c.left)
		goto bad;
	for (int i = 0; i < SHMRDMA_MAX_GID; i++) {
		d->gid_valid[i] = h.gid_mask & (1u << i);
		memcpy(d->gids[i], h.gids[i], 16);
	}
	REL(&d->quiet_errs, !!(h.flags & ST_F_QUIET));
	d->irq_pending = h.flags & ST_F_IRQ;
	d->eq_entries = h.eq_entries;
	d->eq_prod = h.eq_prod;
	d->loaded = buf;
	d->loaded_len = len;
	d->stopped = true;
	d->initialized = true;
	__atomic_add_fetch(&g_gen, 1, __ATOMIC_SEQ_CST);
	FAULT_GEN_BUMP();
	LOG("dev%d: loaded %u QPs, %u CQs, %u MRs", d->id, h.nqp, h.ncq,
	    h.nmr);
	return 0;
bad:
	LOG("dev%d: saved state refused", d->id);
	dev_reset_state(d);
	free(buf);
	return -1;
}

static int st_map_ring(struct vdev *d, struct st_cur *c, struct ring *r)
{
	if (r->npages > DEV_RING_PAGES - d->ring_pages)
		return -1;
	r->pages = calloc(r->npages, sizeof(*r->pages));
	if (!r->pages)
		return -1;
	d->ring_pages += r->npages;
	for (uint32_t i = 0; i < r->npages; i++) {
		uint64_t gpa;

		if (!st_get(c, &gpa, sizeof(gpa)) || (gpa & 4095) ||
		    !(r->pages[i] = gpa_range(d, gpa, 4096)))
			return -1;
	}
	return 0;
}

static bool st_map_vq(struct vdev *d, struct vq *q, const struct st_vq *s)
{
	uint64_t gpa[3] = { s->desc, s->avail, s->used }, ua[3];

	for (int k = 0; k < 3; k++) {
		int i;

		for (i = 0; i < d->nmap; i++)
			if (gpa[k] >= d->map[i].gpa &&
			    gpa[k] - d->map[i].gpa < d->map[i].size)
				break;
		if (i == d->nmap)
			return false;
		ua[k] = d->map[i].uaddr + (gpa[k] - d->map[i].gpa);
	}
	q->mark = true;
	q->mark_num = s->num;
	q->mark_base = s->base;
	q->mark_desc = ua[0];
	q->mark_avail = ua[1];
	q->mark_used = ua[2];
	return true;
}

/*
 * A loaded device has its guest's memory: point its objects there, as
 * state_load() checked them.  It stays stopped until its rings restart
 * where they were.  Caller holds wlock.
 */
static int state_map(struct vdev *d)
{
	struct st_cur c = { d->loaded, d->loaded_len };
	struct st_hdr h;

	st_get(&c, &h, sizeof(h));
	d->shared = REC_OK(h.shared) ?
		    gpa_range(d, h.shared, sizeof(*d->shared)) : NULL;
	d->eq = gpa_range(d, h.eq,
			  h.eq_entries * (uint64_t)sizeof(struct shmrdma_eqe));
	if (!d->shared || !d->eq)
		goto bad;
	for (int i = 0; i < SHMRDMA_NUM_VQS; i++)
		if (h.vq[i].mark && !st_map_vq(d, &d->vq[i], &h.vq[i]))
			goto bad;
	for (uint32_t i = 0; i < h.ncq; i++) {
		struct st_cq s;

		st_get(&c, &s, sizeof(s));
		struct cq *cq = d->cqs[s.cqn];

		cq->rec = REC_OK(s.rec) ?
			  gpa_range(d, s.rec, sizeof(*cq->rec)) : NULL;
		if (!cq->rec || st_map_ring(d, &c, &cq->ring))
			goto bad;
	}
	for (uint32_t i = 0; i < h.nqp; i++) {
		struct st_qp s;

		st_get(&c, &s, sizeof(s));
		struct qp *qp = d->qps[s.qpn];

		qp->rec = REC_OK(s.rec) ?
			  gpa_range(d, s.rec, sizeof(*qp->rec)) : NULL;
		if (!qp->rec || st_map_ring(d, &c, &qp->sq) ||
		    st_map_ring(d, &c, &qp->rq) || worker_add_qp(qp))
			goto bad;
	}
	free(d->loaded);
	d->loaded = NULL;
	return 0;
bad:
	LOG("dev%d: saved state does not fit the guest's memory, dropped",
	    d->id);
	dev_reset_state(d);
	return -1;
}

/* ---------------------------------------------------------------- */
/* the pipe                                                         */

/* A thread moves the bytes: QEMU reads or writes at its own pace, and
 * the main thread serves the other VMs. */
struct state_xfer {
	pthread_t thr;
	int fd;
	bool load;
	bool failed;
	struct st_buf b;
};

static void *xfer_main(void *arg)
{
	struct state_xfer *x = arg;
	size_t off = 0;

	while (!x->failed && (x->load || off < x->b.len)) {
		static __thread uint8_t chunk[65536];
		ssize_t n = x->load ? read(x->fd, chunk, sizeof(chunk)) :
				      write(x->fd, x->b.p + off, x->b.len - off);

		if (n < 0 && errno == EINTR)
			continue;
		if (n < 0)
			x->failed = true;
		else if (!n)
			break;
		else if (x->load)
			st_put(&x->b, chunk, n);
		else
			off += n;
		x->failed |= x->b.bad;
	}
	close(x->fd);
	return NULL;
}

/* CHECK_DEVICE_STATE, once QEMU has closed or drained the pipe; or the
 * device goes away, and QEMU's end with it */
static int xfer_finish(struct vdev *d, bool use)
{
	struct state_xfer *x = d->xfer;
	int rc;

	if (!x)
		return -1;
	d->xfer = NULL;
	pthread_join(x->thr, NULL);
	rc = x->failed ? -1 : 0;
	if (x->load && !rc && use) {
		wlock();
		rc = state_load(d, x->b.p, x->b.len);
		wunlock();
		x->b.p = NULL;
	}
	free(x->b.p);
	free(x);
	return rc;
}

/* SET_DEVICE_STATE_FD: takes fd over */
static int xfer_start(struct vdev *d, bool load, int fd)
{
	struct state_xfer *x = NULL;
	int rc = 0;

	/* one QEMU gave up on: its end of the pipe is closed */
	if (d->xfer)
		xfer_finish(d, false);
	x = calloc(1, sizeof(*x));
	if (!x)
		goto bad;
	x->fd = fd;
	x->load = load;
	if (!load) {
		wlock();
		rc = state_save(d, &x->b);
		wunlock();
	}
	if (rc || pthread_create(&x->thr, NULL, xfer_main, x))
		goto bad;
	d->xfer = x;
	return 0;
bad:
	LOG("dev%d: cannot %s its state", d->id, load ? "load" : "save");
	if (x)
		free(x->b.p);
	free(x);
	close(fd);
	return -1;
}
