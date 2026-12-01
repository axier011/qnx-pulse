/*
 * pulse_agent.c - qnx-pulse native micro-agent for QNX SDP 8.0 (x86_64)
 *
 * Native QNX features used
 *   - Own message-passing channel: ChannelCreate / ConnectAttach / MsgSend /
 *     MsgReceive / MsgReply, RTT measured with ClockCycles() (TSC, no syscall).
 *   - Run-time scheduling policy switch of the measuring threads with
 *     pthread_setschedparam(): SCHED_FIFO (prio 20) <-> SCHED_OTHER (prio 10).
 *   - STRESS_CPU: 4 SCHED_OTHER CPU hogs + an IPC burst, to show that SCHED_FIFO
 *     protects latency while SCHED_OTHER does not.
 *   - PRIORITY_TEST: three pinned threads (prio 10 / 15 / 25) prove that QNX
 *     message passing inherits the sender's priority (no priority inversion);
 *     the same test on a _NTO_CHF_FIXED_PRIORITY channel shows what happens
 *     without inheritance.
 *   - Top processes from /proc (devctl DCMD_PROC_INFO / _TIDSTATUS / _MAPDEBUG_BASE).
 *
 * TCP protocol on port 9090 (line based; a bare HTTP "GET " also works):
 *   STATS                one JSON document
 *   STREAM [ms]          one JSON line every [ms] (default 250)
 *   POLICY FIFO|OTHER    switch scheduling policy of the measuring threads
 *   STRESS_CPU           4 CPU workers + IPC burst for 5 s
 *   PRIORITY_TEST        priority-inheritance experiment (~1 s, blocks, returns result)
 * Also exposes /dev/qnxpulse (resource manager): `cat` = STATS JSON, `echo "policy fifo" > ...`.
 *   WAKEUP_TEST [us] [n] kernel timer -> pulse wake-up jitter (default 500 us, 200 samples)
 *   BURST [ms] [bytes]   IPC burst only
 *   QUIT
 *
 * Build:  qcc -Vgcc_ntox86_64 -O2 -Wall -o pulse_agent pulse_agent.c -lm -lsocket
 * Run as root (e.g. via sudo) to see all processes and to use real-time priorities
 * freely. License: MIT
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <errno.h>
#include <fcntl.h>
#include <unistd.h>
#include <signal.h>
#include <pthread.h>
#include <sched.h>
#include <dirent.h>
#include <time.h>
#include <math.h>
#include <sys/types.h>
#include <sys/stat.h>
#include <sys/socket.h>
#include <sys/neutrino.h>
#include <sys/siginfo.h>
#include <sys/iomsg.h>
#include <sys/iofunc.h>
#include <sys/dispatch.h>
#include <sys/syspage.h>
#include <sys/procfs.h>
#include <sys/netmgr.h>
#include <devctl.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <arpa/inet.h>

#define AGENT_VERSION   "0.3.0"
#define RING_SIZE       4096
#define RECENT_POINTS   400         /* samples (and their policy) per JSON    */
#define MAX_PAYLOAD     4096
#define JSON_BUF        (48 * 1024)
#define TOP_PROCS       8
#define NORMAL_PRIO     10          /* SCHED_OTHER priority                   */
#define STRESS_MS       5000
#define STRESS_WORKERS  4

/* ---- message protocol (own channel) ---------------------------------- */
#define MSG_PING        (_IO_MAX + 1)

typedef struct {
    uint16_t type;
    uint16_t pad;
    uint32_t seq;
    uint64_t t_send_cycles;
    uint8_t  payload[MAX_PAYLOAD];
} ping_msg_t;

typedef struct {
    uint32_t seq;
    uint64_t server_cycles;
} ping_reply_t;

/* ---- global state ---------------------------------------------------- */
static volatile sig_atomic_t g_run = 1;

static int      g_port        = 9090;
static int      g_interval_ms = 50;
static int      g_payload     = 64;
static int      g_window      = 1000;
static int      g_rt_prio     = 20;      /* SCHED_FIFO priority            */
static int      g_start_fifo  = 0;
static int      g_verbose     = 0;

static int      g_chid        = -1;
static int      g_coid        = -1;
static uint64_t g_cps         = 0;
static pthread_t g_ts, g_tp;             /* server and prober threads      */

static pthread_mutex_t g_lock = PTHREAD_MUTEX_INITIALIZER;
static uint32_t g_ring[RING_SIZE];       /* RTT ns                         */
static uint8_t  g_pol[RING_SIZE];        /* 1 = SCHED_FIFO, 0 = other      */
static uint64_t g_total       = 0;
static uint64_t g_errors      = 0;
static uint32_t g_all_min     = 0xFFFFFFFFu;
static uint32_t g_all_max     = 0;
static uint64_t g_start_ns    = 0;

static volatile int      g_policy_fifo    = 0;
static volatile uint64_t g_burst_until_ns = 0;
static volatile int      g_burst_payload  = 64;
static volatile uint64_t g_burst_count    = 0;
static volatile uint64_t g_burst_msgs     = 0;   /* messages sent by burst threads */
static volatile uint64_t g_stress_until_ns = 0;
static volatile uint64_t g_stress_count   = 0;

static pthread_mutex_t g_pt_lock = PTHREAD_MUTEX_INITIALIZER;  /* one PRIORITY_TEST at a time */
static pthread_mutex_t g_pt_res_lock = PTHREAD_MUTEX_INITIALIZER;
static char     g_pt_json[3072];         /* last priority-test result      */
static pthread_mutex_t g_wk_lock = PTHREAD_MUTEX_INITIALIZER;  /* one WAKEUP_TEST at a time */
static char     g_wk_json[1024];         /* last wakeup-test result        */

static uint64_t cycles_to_ns(uint64_t c)
{
    return (uint64_t)((double)c * 1e9 / (double)g_cps);
}

static uint64_t now_ns(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ull + (uint64_t)ts.tv_nsec;
}

static void spin_us(uint32_t us)
{
    uint64_t end = ClockCycles() + (uint64_t)us * g_cps / 1000000ull;
    while (ClockCycles() < end) { }
}

static void sleep_us(long us)
{
    struct timespec ts = { us / 1000000, (us % 1000000) * 1000 };
    nanosleep(&ts, NULL);
}

static void on_signal(int s) { (void)s; g_run = 0; }

/* ---- scheduling helpers ---------------------------------------------- */
static int set_policy(pthread_t t, int fifo, int fifo_prio)
{
    struct sched_param sp;
    memset(&sp, 0, sizeof(sp));
    sp.sched_priority = fifo ? fifo_prio : NORMAL_PRIO;
    return pthread_setschedparam(t, fifo ? SCHED_FIFO : SCHED_OTHER, &sp);
}

static const char *policy_name(int pol)
{
    switch (pol) {
    case SCHED_FIFO:  return "SCHED_FIFO";
    case SCHED_RR:    return "SCHED_RR";
    case SCHED_OTHER: return "SCHED_OTHER";
    default:          return "UNKNOWN";
    }
}

/* actual policy/priority of the measuring thread, straight from the kernel */
static const char *active_policy(int *prio)
{
    int pol = -1;
    struct sched_param sp;
    memset(&sp, 0, sizeof(sp));
    if (pthread_getschedparam(g_tp, &pol, &sp) != 0) { *prio = -1; return "UNKNOWN"; }
    *prio = sp.sched_priority;
    return policy_name(pol);
}

/* ---- server thread: MsgReceive / MsgReply ---------------------------- */
static void *server_thread(void *arg)
{
    static ping_msg_t msg;
    ping_reply_t rep;
    struct _msg_info info;
    int rcvid;
    (void)arg;

    if (g_start_fifo) set_policy(pthread_self(), 1, g_rt_prio);

    while (g_run) {
        rcvid = MsgReceive(g_chid, &msg, sizeof(msg), &info);
        if (rcvid == -1) {
            if (errno == EINTR) continue;
            break;
        }
        if (rcvid == 0) continue;
        if (msg.type != MSG_PING) { MsgError(rcvid, ENOSYS); continue; }
        rep.seq = msg.seq;
        rep.server_cycles = ClockCycles();
        MsgReply(rcvid, EOK, &rep, sizeof(rep));
    }
    return NULL;
}

/* ---- prober thread: ConnectAttach / MsgSend + ClockCycles ----------- */
static void *prober_thread(void *arg)
{
    static ping_msg_t msg;
    ping_reply_t rep;
    uint32_t seq = 0;
    size_t   len;
    struct timespec ts;
    (void)arg;

    if (g_start_fifo) set_policy(pthread_self(), 1, g_rt_prio);

    g_coid = ConnectAttach(0, 0, g_chid, _NTO_SIDE_CHANNEL, 0);
    if (g_coid == -1) { perror("ConnectAttach"); g_run = 0; return NULL; }

    memset(&msg, 0xA5, sizeof(msg));
    msg.type = MSG_PING;
    ts.tv_sec  = g_interval_ms / 1000;
    ts.tv_nsec = (long)(g_interval_ms % 1000) * 1000000L;

    while (g_run) {
        uint64_t t0, t1, ns;
        int pol = g_policy_fifo;
        len = offsetof(ping_msg_t, payload) + (size_t)g_payload;
        msg.seq = ++seq;
        t0 = ClockCycles();
        msg.t_send_cycles = t0;
        if (MsgSend(g_coid, &msg, len, &rep, sizeof(rep)) == -1) {
            pthread_mutex_lock(&g_lock);
            g_errors++;
            pthread_mutex_unlock(&g_lock);
        } else {
            t1 = ClockCycles();
            ns = cycles_to_ns(t1 - t0);
            if (ns > 0xFFFFFFFFull) ns = 0xFFFFFFFFull;
            pthread_mutex_lock(&g_lock);
            g_ring[g_total % RING_SIZE] = (uint32_t)ns;
            g_pol[g_total % RING_SIZE]  = (uint8_t)pol;
            g_total++;
            if ((uint32_t)ns < g_all_min) g_all_min = (uint32_t)ns;
            if ((uint32_t)ns > g_all_max) g_all_max = (uint32_t)ns;
            pthread_mutex_unlock(&g_lock);
            if (g_verbose) printf("seq=%u rtt=%llu ns\n", seq, (unsigned long long)ns);
        }
        nanosleep(&ts, NULL);                 /* always the pure periodic probe */
    }
    ConnectDetach(g_coid);
    return NULL;
}

/* ---- STRESS_CPU -------------------------------------------------------- */
static void *cpu_worker(void *arg)
{
    volatile double x = 1.0001;
    int i;
    (void)arg;
    set_policy(pthread_self(), 0, 0);              /* SCHED_OTHER, prio 10 */
    while (g_run && now_ns() < g_stress_until_ns)
        for (i = 0; i < 20000; i++) x = x * 1.0000001 + 0.000001;
    return NULL;
}

/* IPC burst: a dedicated thread hammers the same channel back-to-back, so the periodic
 * prober keeps its 50 ms cadence and its samples stay a clean "probe under load" series.
 * The burst thread's own round trips are NOT recorded in the RTT ring. */
static void *burst_thread(void *arg)
{
    ping_msg_t msg;
    ping_reply_t rep;
    uint64_t until = g_burst_until_ns;
    size_t len = offsetof(ping_msg_t, payload) + (size_t)g_burst_payload;
    int coid;
    (void)arg;

    set_policy(pthread_self(), g_policy_fifo, g_rt_prio);   /* same class as the measured threads */
    coid = ConnectAttach(0, 0, g_chid, _NTO_SIDE_CHANNEL, 0);
    if (coid == -1) return NULL;
    memset(&msg, 0xA5, sizeof(msg));
    msg.type = MSG_PING;
    while (g_run && now_ns() < until && g_burst_until_ns != 0) {
        msg.seq++;
        if (MsgSend(coid, &msg, len, &rep, sizeof(rep)) != -1) g_burst_msgs++;
        sleep_us(10);
    }
    ConnectDetach(coid);
    return NULL;
}

/* returns 0 started, -1 a burst is already running */
static int start_burst(int ms, int bytes)
{
    pthread_t t;
    pthread_attr_t at;
    if (now_ns() < g_burst_until_ns) return -1;
    g_burst_payload  = bytes;
    g_burst_until_ns = now_ns() + (uint64_t)ms * 1000000ull;
    g_burst_count++;
    pthread_attr_init(&at);
    pthread_attr_setdetachstate(&at, PTHREAD_CREATE_DETACHED);
    if (pthread_create(&t, &at, burst_thread, NULL) != 0) g_burst_until_ns = 0;
    pthread_attr_destroy(&at);
    return 0;
}

/* returns 0 started, -1 already running */
static int start_stress(void)
{
    int i;
    if (now_ns() < g_stress_until_ns) return -1;
    g_stress_until_ns = now_ns() + (uint64_t)STRESS_MS * 1000000ull;
    g_stress_count++;
    start_burst(STRESS_MS, 1024);                  /* IPC burst for the same window (if none running) */
    for (i = 0; i < STRESS_WORKERS; i++) {
        pthread_t t;
        pthread_attr_t at;
        pthread_attr_init(&at);
        pthread_attr_setdetachstate(&at, PTHREAD_CREATE_DETACHED);
        pthread_create(&t, &at, cpu_worker, NULL);
        pthread_attr_destroy(&at);
    }
    return 0;
}

/* ---- PRIORITY_TEST ------------------------------------------------------ */
#define PT_N        20          /* measured messages per trial          */
#define PT_SERVICE  300         /* us of work done by the low server    */
#define PT_PRIO_LOW 10
#define PT_PRIO_MED 15
#define PT_PRIO_HIGH 25

typedef struct {
    int      fixed;             /* channel created with _NTO_CHF_FIXED_PRIORITY */
    int      with_medium;
    int      chid;
    volatile int stop;
    volatile int server_prio_seen;
    int      pinned;            /* 1 if the threads could be pinned to one CPU */
    unsigned runmask;
    double   us[PT_N];
    int      n;
} pt_trial_t;

static void pt_pin(pt_trial_t *t)
{
    if (ThreadCtl(_NTO_TCTL_RUNMASK, (void *)(uintptr_t)t->runmask) != -1)
        t->pinned = 1;
}

static void pt_fifo(int prio)
{
    set_policy(pthread_self(), 1, prio);
}

static void *pt_server(void *arg)           /* LOW priority server */
{
    pt_trial_t *t = arg;
    uint32_t m;
    pt_pin(t);
    pt_fifo(PT_PRIO_LOW);
    for (;;) {
        int rcvid = MsgReceive(t->chid, &m, sizeof(m), NULL);
        if (rcvid == -1) break;
        if (rcvid == 0) continue;
        {   /* priority the kernel gave us while serving this client */
            struct sched_param sp; int pol;
            if (pthread_getschedparam(pthread_self(), &pol, &sp) == 0)
                t->server_prio_seen = sp.sched_priority;
        }
        spin_us(PT_SERVICE);
        MsgReply(rcvid, EOK, &m, sizeof(m));
    }
    return NULL;
}

static void *pt_medium(void *arg)           /* MEDIUM priority CPU hog */
{
    pt_trial_t *t = arg;
    pt_pin(t);
    pt_fifo(PT_PRIO_MED);
    while (!t->stop) {
        spin_us(30000);                     /* hog 30 ms ...                    */
        sleep_us(10000);                    /* ... then sleep 10 ms (bounded)   */
    }
    return NULL;
}

static void *pt_high(void *arg)             /* HIGH priority client, measures RTT */
{
    pt_trial_t *t = arg;
    uint32_t m = 1;
    int coid, i;
    pt_pin(t);
    pt_fifo(PT_PRIO_HIGH);
    coid = ConnectAttach(0, 0, t->chid, _NTO_SIDE_CHANNEL, 0);
    if (coid == -1) return NULL;
    sleep_us(5000);                         /* let the medium thread start hogging */
    for (i = 0; i < PT_N + 3; i++) {
        uint64_t t0, t1;
        sleep_us(3000 + (i * 700) % 5000);  /* vary the phase vs. the hog cycle */
        t0 = ClockCycles();
        MsgSend(coid, &m, sizeof(m), &m, sizeof(m));
        t1 = ClockCycles();
        if (i >= 3) t->us[t->n++] = (double)(t1 - t0) * 1e6 / (double)g_cps;
    }
    ConnectDetach(coid);
    return NULL;
}

static void pt_run(pt_trial_t *t)
{
    pthread_t ts, tm, th;
    int have_ts, have_tm = 0, have_th;
    long ncpu = sysconf(_SC_NPROCESSORS_ONLN);
    t->runmask = 1u << ((ncpu > 1 ? ncpu : 1) - 1);        /* pin everything to one CPU */
    t->chid = ChannelCreate(t->fixed ? _NTO_CHF_FIXED_PRIORITY : 0);
    if (t->chid == -1) return;
    have_ts = pthread_create(&ts, NULL, pt_server, t) == 0;
    if (t->with_medium) have_tm = pthread_create(&tm, NULL, pt_medium, t) == 0;
    have_th = pthread_create(&th, NULL, pt_high, t) == 0;
    /* every thread that was created is joined below: none outlives the test */
    if (have_th) pthread_join(th, NULL);                   /* client finished its messages   */
    t->stop = 1;                                           /* medium hog leaves its loop     */
    ChannelDestroy(t->chid);                               /* MsgReceive() fails -> server exits */
    if (have_ts) pthread_join(ts, NULL);
    if (have_tm) pthread_join(tm, NULL);
}

static void pt_stats(const pt_trial_t *t, double *mn, double *mean, double *mx)
{
    int i;
    *mn = 1e18; *mx = 0; *mean = 0;
    for (i = 0; i < t->n; i++) {
        if (t->us[i] < *mn) *mn = t->us[i];
        if (t->us[i] > *mx) *mx = t->us[i];
        *mean += t->us[i];
    }
    if (t->n) *mean /= t->n; else *mn = 0;
}

/* Runs the 3 trials, stores + returns the result as a JSON object. */
static int priority_test(char *out, size_t cap)
{
    static const struct { int fixed, med; const char *name; } plan[3] = {
        {0, 0, "baseline: inheritance on, no medium load"},
        {0, 1, "QNX default: inheritance on, medium hog running"},
        {1, 1, "inheritance OFF (_NTO_CHF_FIXED_PRIORITY), medium hog running"},
    };
    pt_trial_t *tr = calloc(3, sizeof(pt_trial_t));
    double mn[3], mean[3], mx[3];
    int off = 0, i, avoided;
    if (!tr) return -1;

    if (pthread_mutex_trylock(&g_pt_lock) != 0) { free(tr); return -2; }
    for (i = 0; i < 3; i++) {
        tr[i].fixed = plan[i].fixed;
        tr[i].with_medium = plan[i].med;
        pt_run(&tr[i]);
        pt_stats(&tr[i], &mn[i], &mean[i], &mx[i]);
    }
    pthread_mutex_unlock(&g_pt_lock);

    avoided = tr[1].server_prio_seen >= PT_PRIO_HIGH && mx[2] > 3.0 * mx[1];

    off += snprintf(out + off, cap - off,
        "{\"timestamp_ns\":%llu,\"threads\":{\"low\":%d,\"medium\":%d,\"high\":%d},"
        "\"pinned_to_one_cpu\":%s,\"service_us\":%d,\"messages_per_trial\":%d,\"trials\":[",
        (unsigned long long)now_ns(), PT_PRIO_LOW, PT_PRIO_MED, PT_PRIO_HIGH,
        tr[1].pinned ? "true" : "false", PT_SERVICE, PT_N);
    for (i = 0; i < 3; i++)
        off += snprintf(out + off, cap - off,
            "%s{\"name\":\"%s\",\"inheritance\":%s,\"medium_running\":%s,\"n\":%d,"
            "\"min_us\":%.1f,\"mean_us\":%.1f,\"max_us\":%.1f,\"server_prio_seen\":%d}",
            i ? "," : "", plan[i].name, plan[i].fixed ? "false" : "true",
            plan[i].med ? "true" : "false", tr[i].n, mn[i], mean[i], mx[i],
            tr[i].server_prio_seen);
    off += snprintf(out + off, cap - off,
        "],\"inversion_avoided\":%s,\"slowdown_without_inheritance\":%.1f,"
        "\"verdict\":\"%s\"}",
        avoided ? "true" : "false", mx[1] > 0 ? mx[2] / mx[1] : 0.0,
        avoided ? "The low-priority server ran at priority 25 while serving the high-priority client, so the medium hog could not starve it."
                : "No clear inversion measured (not pinned to one CPU, or the hog never overlapped); run again.");
    free(tr);
    pthread_mutex_lock(&g_pt_res_lock);
    snprintf(g_pt_json, sizeof(g_pt_json), "%s", out);
    pthread_mutex_unlock(&g_pt_res_lock);
    return off;
}

/* ---- WAKEUP_TEST: kernel timer -> pulse -> MsgReceivePulse jitter -------- */
#define WK_MAX_SAMPLES 2000

static int cmp_dbl(const void *a, const void *b)
{
    double x = *(const double *)a, y = *(const double *)b;
    return (x > y) - (x < y);
}

static double pct_d(const double *sorted, int n, double p)
{
    int i;
    if (n <= 0) return 0;
    i = (int)ceil(p / 100.0 * n) - 1;
    if (i < 0) i = 0;
    if (i >= n) i = n - 1;
    return sorted[i];
}

/* Runs in the calling (TCP client) thread, temporarily raised to SCHED_FIFO g_rt_prio+2. */
static int wakeup_test(int period_us, int samples, char *out, size_t cap)
{
    struct sigevent ev;
    struct itimerspec its;
    struct timespec t0;
    struct _pulse pulse;
    timer_t tid;
    int chid, coid = -1, i, got = 0, rc, off = 0, prio = g_rt_prio + 2, raised;
    uint64_t c0, base_c = 0, per_c = 0, now0, first_ns, tmo = 2000000000ull;
    double *jit, mean = 0, var = 0, sd;
    const char *err = NULL;

    if (period_us < 50) period_us = 50;
    if (period_us > 1000000) period_us = 1000000;
    if (samples < 10) samples = 10;
    if (samples > WK_MAX_SAMPLES) samples = WK_MAX_SAMPLES;
    if (prio > 63) prio = 63;
    if (pthread_mutex_trylock(&g_wk_lock) != 0)
        return snprintf(out, cap, "{\"error\":\"wakeup test already running\"}");
    jit = malloc(sizeof(double) * (size_t)samples);
    if (!jit) {
        pthread_mutex_unlock(&g_wk_lock);
        return snprintf(out, cap, "{\"error\":\"out of memory\"}");
    }

    raised = (set_policy(pthread_self(), 1, prio) == 0);
    chid = ChannelCreate(_NTO_CHF_PRIVATE);
    if (chid != -1) coid = ConnectAttach(0, 0, chid, _NTO_SIDE_CHANNEL, 0);
    if (chid == -1 || coid == -1) {
        err = "channel setup failed";
    } else {
        SIGEV_PULSE_INIT(&ev, coid, prio, _PULSE_CODE_MINAVAIL, 0);
        if (timer_create(CLOCK_MONOTONIC, &ev, &tid) == -1) {
            err = "timer_create failed";
        } else {
            /* absolute start = now + 5 periods; calibrate TSC <-> CLOCK_MONOTONIC back to back */
            clock_gettime(CLOCK_MONOTONIC, &t0);
            c0 = ClockCycles();
            now0 = (uint64_t)t0.tv_sec * 1000000000ull + (uint64_t)t0.tv_nsec;
            first_ns = now0 + 5ull * (uint64_t)period_us * 1000ull;
            base_c = c0 + (first_ns - now0) * g_cps / 1000000000ull;
            per_c = (uint64_t)period_us * g_cps / 1000000ull;
            /* One-shot absolute timer re-armed for every sample: expected instant k is
             * first_ns + k*period. A free-running periodic timer would be rounded to the
             * kernel tick and drift away from the ideal grid; this measures wake-up latency. */
            per_c = (uint64_t)period_us * g_cps / 1000000ull;
            while (got < samples) {
                uint64_t tgt = first_ns + (uint64_t)got * (uint64_t)period_us * 1000ull, c1;
                memset(&its, 0, sizeof(its));
                its.it_value.tv_sec = (time_t)(tgt / 1000000000ull);
                its.it_value.tv_nsec = (long)(tgt % 1000000000ull);
                if (timer_settime(tid, TIMER_ABSTIME, &its, NULL) == -1) { err = "timer_settime failed"; break; }
                TimerTimeout(CLOCK_MONOTONIC, _NTO_TIMEOUT_RECEIVE, NULL, &tmo, NULL);
                rc = MsgReceivePulse(chid, &pulse, sizeof(pulse), NULL);
                if (rc == -1) { err = "pulse timeout"; break; }
                c1 = ClockCycles();
                jit[got] = (double)((int64_t)c1 - (int64_t)(base_c + (uint64_t)got * per_c))
                           * 1e6 / (double)g_cps;
                got++;
            }
            timer_delete(tid);
        }
    }
    if (coid != -1) ConnectDetach(coid);
    if (chid != -1) ChannelDestroy(chid);
    if (raised) set_policy(pthread_self(), g_policy_fifo, g_rt_prio);

    if (err || got < 10) {
        off = snprintf(out, cap, "{\"error\":\"%s\"}", err ? err : "too few samples");
        free(jit);
        pthread_mutex_unlock(&g_wk_lock);
        return off;
    }
    for (i = 0; i < got; i++) mean += jit[i];
    mean /= got;
    for (i = 0; i < got; i++) var += (jit[i] - mean) * (jit[i] - mean);
    sd = got > 1 ? sqrt(var / (got - 1)) : 0;
    qsort(jit, (size_t)got, sizeof(double), cmp_dbl);
    off = snprintf(out, cap,
        "{\"period_us\":%d,\"samples\":%d,\"priority\":%d,\"min_jitter_us\":%.2f,"
        "\"mean_jitter_us\":%.2f,\"stddev_us\":%.2f,\"p50_jitter_us\":%.2f,"
        "\"p99_jitter_us\":%.2f,\"max_jitter_us\":%.2f}",
        period_us, got, prio, jit[0], mean, sd, pct_d(jit, got, 50), pct_d(jit, got, 99), jit[got - 1]);
    free(jit);
    pthread_mutex_lock(&g_pt_res_lock);
    snprintf(g_wk_json, sizeof(g_wk_json), "%s", out);
    pthread_mutex_unlock(&g_pt_res_lock);
    pthread_mutex_unlock(&g_wk_lock);
    return off;
}

/* ---- /proc: totals + top processes ------------------------------------- */
typedef struct {
    int      pid;
    char     name[40];
    int      threads;
    int      prio;
    double   cpu_ms;
} proc_ent_t;

static pthread_mutex_t g_proc_lock = PTHREAD_MUTEX_INITIALIZER;
static proc_ent_t g_top[TOP_PROCS];
static int        g_ntop = 0, g_nprocs = 0, g_nthreads = 0;
static uint64_t   g_proc_stamp = 0;

static int cmp_proc(const void *a, const void *b)
{
    double x = ((const proc_ent_t *)a)->cpu_ms, y = ((const proc_ent_t *)b)->cpu_ms;
    return (x < y) - (x > y);              /* descending CPU time */
}

static void refresh_procs(void)
{
    DIR *d;
    struct dirent *e;
    proc_ent_t *all;
    int n = 0, cap = 256, nprocs = 0, nthreads = 0, i;

    pthread_mutex_lock(&g_proc_lock);
    if (now_ns() - g_proc_stamp < 1000000000ull) { pthread_mutex_unlock(&g_proc_lock); return; }
    g_proc_stamp = now_ns();
    pthread_mutex_unlock(&g_proc_lock);

    all = calloc((size_t)cap, sizeof(*all));
    if (!all) return;
    d = opendir("/proc");
    if (!d) { free(all); return; }
    while ((e = readdir(d)) != NULL) {
        char path[64];
        int fd;
        procfs_info info;
        if (e->d_name[0] < '0' || e->d_name[0] > '9') continue;
        nprocs++;
        snprintf(path, sizeof(path), "/proc/%s/as", e->d_name);
        fd = open(path, O_RDONLY);
        if (fd == -1) continue;
        if (devctl(fd, DCMD_PROC_INFO, &info, sizeof(info), NULL) == EOK && n < cap) {
            if (info.pid == 1) nthreads += (int)info.num_threads;   /* procnto: counted, but its CPU time is idle time */
            proc_ent_t *p = &all[n];
            struct { procfs_debuginfo i; char buff[256]; } dbg;
            procfs_status st;
            int tid = 1, guard = 0, k;
            const char *base;

            if (info.pid == 1) { close(fd); continue; }
            p->pid = (int)info.pid;
            p->threads = (int)info.num_threads;
            p->cpu_ms = (double)(info.utime + info.stime) / 1e6;
            nthreads += p->threads;
            p->prio = 0;
            memset(&dbg, 0, sizeof(dbg));
            if (devctl(fd, DCMD_PROC_MAPDEBUG_BASE, &dbg, sizeof(dbg), NULL) == EOK) {
                base = strrchr(dbg.i.path, '/');
                base = base ? base + 1 : dbg.i.path;
            } else {
                base = "?";
            }
            snprintf(p->name, sizeof(p->name), "%s", base);
            for (k = 0; p->name[k]; k++) {      /* keep it JSON-safe */
                char c = p->name[k];
                if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'z') ||
                      (c >= 'A' && c <= 'Z') || c == '.' || c == '_' || c == '-' || c == '+'))
                    p->name[k] = '_';
            }
            while (guard++ < 64) {              /* highest thread priority */
                memset(&st, 0, sizeof(st));
                st.tid = (pthread_t)tid;
                if (devctl(fd, DCMD_PROC_TIDSTATUS, &st, sizeof(st), NULL) != EOK) break;
                if (st.state != STATE_INTR && st.priority > p->prio) p->prio = st.priority;
                tid = (int)st.tid + 1;
            }
            n++;
        }
        close(fd);
    }
    closedir(d);

    qsort(all, (size_t)n, sizeof(*all), cmp_proc);
    pthread_mutex_lock(&g_proc_lock);
    g_nprocs = nprocs;
    g_nthreads = nthreads;
    g_ntop = n < TOP_PROCS ? n : TOP_PROCS;
    for (i = 0; i < g_ntop; i++) g_top[i] = all[i];
    pthread_mutex_unlock(&g_proc_lock);
    free(all);
}

/* ---- system metrics ----------------------------------------------------- */
typedef struct {
    long     procs, threads, ncpu;
    uint64_t mem_total, mem_free;
    double   uptime_s;
} sysmetrics_t;

static void read_metrics(sysmetrics_t *m)
{
    long page = sysconf(_SC_PAGESIZE);
    memset(m, 0, sizeof(*m));
    m->ncpu = sysconf(_SC_NPROCESSORS_ONLN);
    {
        struct asinfo_entry *as = SYSPAGE_ENTRY(asinfo);
        unsigned n = SYSPAGE_ENTRY_SIZE(asinfo) / sizeof(*as), i;
        char *strs = SYSPAGE_ENTRY(strings)->data;
        for (i = 0; i < n; i++)
            if (strcmp(strs + as[i].name, "ram") == 0)
                m->mem_total += (uint64_t)(as[i].end - as[i].start + 1);
    }
    {
        FILE *f = fopen("/proc/vm/stats", "r");
        if (f) {
            char line[128];
            while (fgets(line, sizeof(line), f)) {
                unsigned long long v;
                if (sscanf(line, "pages_free=%llx", &v) == 1)
                    m->mem_free = (uint64_t)v * (uint64_t)page;
            }
            fclose(f);
        }
    }
    refresh_procs();
    pthread_mutex_lock(&g_proc_lock);
    m->procs = g_nprocs;
    m->threads = g_nthreads;
    pthread_mutex_unlock(&g_proc_lock);
    m->uptime_s = (double)(now_ns() - g_start_ns) / 1e9;
}

/* ---- statistics + JSON --------------------------------------------------- */
static int cmp_u32(const void *a, const void *b)
{
    uint32_t x = *(const uint32_t *)a, y = *(const uint32_t *)b;
    return (x > y) - (x < y);
}

static uint32_t pct(const uint32_t *sorted, int n, double p)
{
    int i;
    if (n <= 0) return 0;
    i = (int)ceil(p / 100.0 * n) - 1;
    if (i < 0) i = 0;
    if (i >= n) i = n - 1;
    return sorted[i];
}

#define ADD(...) do { off += snprintf(out + off, cap - off, __VA_ARGS__); } while (0)

static int build_json(char *out, size_t cap)
{
    static __thread uint32_t win[RING_SIZE], srt[RING_SIZE];
    static __thread uint8_t  wpol[RING_SIZE];
    uint64_t total, errors;
    uint32_t amin, amax;
    int n, nf, i, off = 0, prio = 0;
    double mean = 0, var = 0, sd;
    sysmetrics_t m;
    const char *pol_name;

    pthread_mutex_lock(&g_lock);
    total = g_total; errors = g_errors; amin = g_all_min; amax = g_all_max;
    n = (int)(total < (uint64_t)g_window ? total : (uint64_t)g_window);
    for (i = 0; i < n; i++) {
        win[i]  = g_ring[(total - n + i) % RING_SIZE];
        wpol[i] = g_pol[(total - n + i) % RING_SIZE];
    }
    pthread_mutex_unlock(&g_lock);

    /* statistics only over samples taken under the policy active right now, so old
     * SCHED_OTHER samples never contaminate the percentiles after switching to FIFO.
     * recent_us / recent_policy below still use the unfiltered window (chart). */
    {
        uint8_t cur = g_policy_fifo ? 1 : 0;
        nf = 0;
        for (i = 0; i < n; i++)
            if (wpol[i] == cur) srt[nf++] = win[i];
    }
    qsort(srt, (size_t)nf, sizeof(uint32_t), cmp_u32);
    for (i = 0; i < nf; i++) mean += srt[i];
    if (nf) mean /= nf;
    for (i = 0; i < nf; i++) var += (srt[i] - mean) * (srt[i] - mean);
    sd = nf > 1 ? sqrt(var / (nf - 1)) : 0;

    read_metrics(&m);
    pol_name = active_policy(&prio);

    ADD("{\"agent\":\"pulse_agent\",\"version\":\"" AGENT_VERSION "\",\"arch\":\"x86_64\","
        "\"timestamp_ns\":%llu,\"policy\":\"%s\",\"priority\":%d,\"uid\":%d,",
        (unsigned long long)now_ns(), pol_name, prio, (int)getuid());

    ADD("\"channel\":{\"chid\":%d,\"coid\":%d,\"interval_ms\":%d,\"payload_bytes\":%d,"
        "\"rt_sched\":%s,\"cycles_per_sec\":%llu,"
        "\"burst_active\":%s,\"burst_payload_bytes\":%d,\"bursts\":%llu,\"burst_msgs\":%llu,"
        "\"stress_active\":%s,\"stress_workers\":%d,\"stress_runs\":%llu},",
        g_chid, g_coid, g_interval_ms, g_payload,
        g_policy_fifo ? "true" : "false", (unsigned long long)g_cps,
        now_ns() < g_burst_until_ns ? "true" : "false", g_burst_payload,
        (unsigned long long)g_burst_count, (unsigned long long)g_burst_msgs,
        now_ns() < g_stress_until_ns ? "true" : "false", STRESS_WORKERS,
        (unsigned long long)g_stress_count);

    ADD("\"rtt\":{\"samples_total\":%llu,\"errors\":%llu,\"window\":%d,"
        "\"min_ns\":%u,\"max_ns\":%u,\"mean_ns\":%.1f,\"stddev_ns\":%.1f,"
        "\"p50_ns\":%u,\"p90_ns\":%u,\"p99_ns\":%u,\"p999_ns\":%u,"
        "\"window_min_ns\":%u,\"window_max_ns\":%u,\"jitter_ns\":%u,\"last_ns\":%u,\"policy_window\":%d,",
        (unsigned long long)total, (unsigned long long)errors, n,
        total ? amin : 0, amax, mean, sd,
        pct(srt, nf, 50), pct(srt, nf, 90), pct(srt, nf, 99), pct(srt, nf, 99.9),
        nf ? srt[0] : 0, nf ? srt[nf - 1] : 0,
        nf ? srt[nf - 1] - srt[0] : 0, n ? win[n - 1] : 0, nf);
    {
        int r = n < RECENT_POINTS ? n : RECENT_POINTS;
        ADD("\"recent_us\":[");
        for (i = n - r; i < n; i++)
            ADD("%s%.3f", i == n - r ? "" : ",", win[i] / 1000.0);
        ADD("],\"recent_policy\":\"");            /* F = SCHED_FIFO, O = other */
        for (i = n - r; i < n; i++) ADD("%c", wpol[i] ? 'F' : 'O');
        ADD("\"},");
    }

    ADD("\"system\":{\"processes\":%ld,\"threads\":%ld,\"cpus\":%ld,"
        "\"mem_total_bytes\":%llu,\"mem_free_bytes\":%llu,\"uptime_s\":%.1f},",
        m.procs, m.threads, m.ncpu, (unsigned long long)m.mem_total,
        (unsigned long long)m.mem_free, m.uptime_s);

    ADD("\"top_processes\":[");
    pthread_mutex_lock(&g_proc_lock);
    for (i = 0; i < g_ntop; i++)
        ADD("%s{\"pid\":%d,\"name\":\"%s\",\"threads\":%d,\"priority\":%d,\"cpu_ms\":%.1f}",
            i ? "," : "", g_top[i].pid, g_top[i].name, g_top[i].threads,
            g_top[i].prio, g_top[i].cpu_ms);
    pthread_mutex_unlock(&g_proc_lock);
    ADD("],");

    pthread_mutex_lock(&g_pt_res_lock);
    ADD("\"priority_test\":%s,", g_pt_json[0] ? g_pt_json : "null");
    ADD("\"wakeup_test\":%s}", g_wk_json[0] ? g_wk_json : "null");
    pthread_mutex_unlock(&g_pt_res_lock);
    return off;
}

/* ---- TCP server ----------------------------------------------------------- */
static int send_all(int fd, const char *buf, int len)
{
    while (len > 0) {
        int n = (int)send(fd, buf, (size_t)len, 0);
        if (n <= 0) {
            if (n < 0 && errno == EINTR) continue;
            return -1;
        }
        buf += n;
        len -= n;
    }
    return 0;
}

static int reply(int fd, char *buf, int len)
{
    buf[len++] = '\n';
    return send_all(fd, buf, len);
}

/* POLICY FIFO|OTHER */
static int do_policy(const char *arg, char *out, size_t cap)
{
    int fifo, rc1, rc2, off = 0, prio = 0;
    while (*arg == ' ' || *arg == '\t') arg++;
    if (strncasecmp(arg, "FIFO", 4) == 0 || strncasecmp(arg, "RT", 2) == 0) fifo = 1;
    else if (strncasecmp(arg, "OTHER", 5) == 0 || strncasecmp(arg, "NORMAL", 6) == 0) fifo = 0;
    else return snprintf(out, cap, "{\"error\":\"usage: POLICY FIFO|OTHER\"}");

    rc1 = set_policy(g_tp, fifo, g_rt_prio);
    rc2 = set_policy(g_ts, fifo, g_rt_prio);
    if (rc1 == 0 && rc2 == 0) g_policy_fifo = fifo;
    ADD("{\"policy_change\":\"%s\",\"ok\":%s,", fifo ? "SCHED_FIFO" : "SCHED_OTHER",
        (rc1 == 0 && rc2 == 0) ? "true" : "false");
    if (rc1 || rc2) ADD("\"error\":\"%s\",", strerror(rc1 ? rc1 : rc2));
    {
        const char *pn = active_policy(&prio);
        ADD("\"policy\":\"%s\",\"priority\":%d}", pn, prio);
    }
    return off;
}

/* ---- /dev/qnxpulse: native QNX resource manager ---------------------------
 * Second interface next to the TCP server (:9090). `cat /dev/qnxpulse` returns the same JSON
 * as STATS; `echo "policy fifo" > /dev/qnxpulse` drives the agent. Needs root to register the
 * name in the pathname space; without it a warning is printed and only TCP is served. */
typedef struct {
    iofunc_ocb_t hdr;
    char        *snap;                      /* JSON snapshot taken when a read pass starts (offset 0) */
    int          len;
} pulse_ocb_t;

static resmgr_connect_funcs_t g_rm_connect;
static resmgr_io_funcs_t      g_rm_io;
static iofunc_attr_t          g_rm_attr;

static iofunc_ocb_t *pulse_ocb_calloc(resmgr_context_t *ctp, iofunc_attr_t *attr)
{
    pulse_ocb_t *o = calloc(1, sizeof(*o));
    (void)ctp; (void)attr;
    return o ? &o->hdr : NULL;
}

static void pulse_ocb_free(iofunc_ocb_t *ocb)
{
    pulse_ocb_t *o = (pulse_ocb_t *)ocb;
    free(o->snap);
    free(o);
}

static iofunc_funcs_t g_rm_ocb_funcs = { _IOFUNC_NFUNCS, pulse_ocb_calloc, pulse_ocb_free };
static iofunc_mount_t g_rm_mount     = { 0, 0, 0, 0, &g_rm_ocb_funcs };

static int pulse_io_read(resmgr_context_t *ctp, io_read_t *msg, iofunc_ocb_t *ocb)
{
    pulse_ocb_t *o = (pulse_ocb_t *)ocb;
    int status, nleft, nbytes;

    if ((status = iofunc_read_verify(ctp, msg, ocb, NULL)) != EOK) return status;
    if ((msg->i.xtype & _IO_XTYPE_MASK) != _IO_XTYPE_NONE) return ENOSYS;

    if (ocb->offset == 0 || o->snap == NULL) {          /* new read pass: fresh consistent snapshot */
        char *buf = malloc(JSON_BUF + 2);
        if (!buf) return ENOMEM;
        o->len = build_json(buf, JSON_BUF);
        buf[o->len++] = '\n';
        free(o->snap);
        o->snap = buf;
    }
    nleft = o->len - (int)ocb->offset;
    if (nleft < 0) nleft = 0;
    nbytes = (int)msg->i.nbytes < nleft ? (int)msg->i.nbytes : nleft;
    _IO_SET_READ_NBYTES(ctp, nbytes);
    if (nbytes > 0) {
        SETIOV(ctp->iov, o->snap + ocb->offset, nbytes);
        ocb->offset += nbytes;
    }
    if (msg->i.nbytes > 0) ocb->attr->flags |= IOFUNC_ATTR_ATIME;
    return nbytes > 0 ? _RESMGR_NPARTS(1) : _RESMGR_NPARTS(0);
}

static void stop_stress(void)
{
    g_stress_until_ns = 0;
    g_burst_until_ns  = 0;
}

/* returns 0 on success, errno otherwise */
static int pulse_exec_text(char *cmd)
{
    char tmp[512];
    char *e = cmd + strlen(cmd);
    while (e > cmd && (e[-1] == '\n' || e[-1] == '\r' || e[-1] == ' ' || e[-1] == '\t')) *--e = 0;
    while (*cmd == ' ' || *cmd == '\t') cmd++;

    if (strncasecmp(cmd, "policy", 6) == 0) {
        do_policy(cmd + 6, tmp, sizeof(tmp));
        return strstr(tmp, "\"ok\":true") ? 0 : (strstr(tmp, "usage") ? EINVAL : EPERM);
    }
    if (strncasecmp(cmd, "stress_cpu", 10) == 0 || strncasecmp(cmd, "stress", 6) == 0) {
        const char *arg = cmd + (strncasecmp(cmd, "stress_cpu", 10) == 0 ? 10 : 6);
        while (*arg == ' ') arg++;
        if (*arg == '0') { stop_stress(); return 0; }
        start_stress();                                 /* "stress", "stress 1": busy is not an error */
        return 0;
    }
    if (strncasecmp(cmd, "burst", 5) == 0) {
        int ms = 5000, bytes = 4096;
        sscanf(cmd + 5, "%d %d", &ms, &bytes);
        if (ms < 100) ms = 100;
        if (ms > 60000) ms = 60000;
        if (bytes < 0) bytes = 0;
        if (bytes > MAX_PAYLOAD) bytes = MAX_PAYLOAD;
        start_burst(ms, bytes);
        return 0;
    }
    return EINVAL;
}

static int pulse_io_write(resmgr_context_t *ctp, io_write_t *msg, iofunc_ocb_t *ocb)
{
    char buf[256];
    int status, n;

    if ((status = iofunc_write_verify(ctp, msg, ocb, NULL)) != EOK) return status;
    if ((msg->i.xtype & _IO_XTYPE_MASK) != _IO_XTYPE_NONE) return ENOSYS;

    n = (int)msg->i.nbytes;
    if (n > (int)sizeof(buf) - 1) n = (int)sizeof(buf) - 1;
    if (resmgr_msgread(ctp, buf, (size_t)n, sizeof(msg->i)) != n) return EIO;
    buf[n] = 0;
    if ((status = pulse_exec_text(buf)) != 0) return status;

    _IO_SET_WRITE_NBYTES(ctp, msg->i.nbytes);
    if (msg->i.nbytes > 0) ocb->attr->flags |= IOFUNC_ATTR_MTIME | IOFUNC_ATTR_CTIME;
    return _RESMGR_NPARTS(0);
}

static void *resmgr_thread(void *arg)
{
    dispatch_t *dpp;
    resmgr_attr_t rattr;
    dispatch_context_t *ctp;
    (void)arg;

    dpp = dispatch_create();
    if (!dpp) { fprintf(stderr, "pulse_agent: dispatch_create failed: %s (no /dev/qnxpulse)\n", strerror(errno)); return NULL; }
    memset(&rattr, 0, sizeof(rattr));
    rattr.nparts_max = 1;
    rattr.msg_max_size = 2048;
    iofunc_func_init(_RESMGR_CONNECT_NFUNCS, &g_rm_connect, _RESMGR_IO_NFUNCS, &g_rm_io);
    g_rm_io.read  = pulse_io_read;
    g_rm_io.write = pulse_io_write;
    iofunc_attr_init(&g_rm_attr, S_IFNAM | 0666, 0, 0);
    g_rm_attr.mount = &g_rm_mount;
    if (resmgr_attach(dpp, &rattr, "/dev/qnxpulse", _FTYPE_ANY, 0, &g_rm_connect, &g_rm_io, &g_rm_attr) == -1) {
        fprintf(stderr, "pulse_agent: warning: cannot register /dev/qnxpulse (%s; run as root). TCP :%d still served\n",
                strerror(errno), g_port);
        return NULL;
    }
    ctp = dispatch_context_alloc(dpp);
    if (!ctp) { fprintf(stderr, "pulse_agent: dispatch_context_alloc failed\n"); return NULL; }
    printf("pulse_agent: resource manager /dev/qnxpulse registered\n");
    fflush(stdout);
    while (g_run) {
        ctp = dispatch_block(ctp);
        if (!ctp) break;
        dispatch_handler(ctp);
    }
    return NULL;
}

static void *client_thread(void *arg)
{
    int fd = (int)(intptr_t)arg;
    char req[256];
    char *json = malloc(JSON_BUF + 2);
    int n;

    if (!json) { close(fd); return NULL; }

    while (g_run && (n = (int)recv(fd, req, sizeof(req) - 1, 0)) > 0) {
        int len;
        req[n] = 0;

        if (strncmp(req, "GET ", 4) == 0) {                    /* HTTP */
            char hdr[160];
            len = build_json(json, JSON_BUF);
            snprintf(hdr, sizeof(hdr),
                "HTTP/1.0 200 OK\r\nContent-Type: application/json\r\n"
                "Access-Control-Allow-Origin: *\r\nContent-Length: %d\r\n\r\n", len);
            send_all(fd, hdr, (int)strlen(hdr));
            send_all(fd, json, len);
            break;
        } else if (strncasecmp(req, "STATS", 5) == 0) {
            len = build_json(json, JSON_BUF);
            if (reply(fd, json, len) < 0) break;
        } else if (strncasecmp(req, "STREAM", 6) == 0) {
            int ms = atoi(req + 6);
            if (ms < 20) ms = 250;
            while (g_run) {
                len = build_json(json, JSON_BUF);
                if (reply(fd, json, len) < 0) break;
                sleep_us((long)ms * 1000);
            }
            break;
        } else if (strncasecmp(req, "POLICY", 6) == 0) {
            len = do_policy(req + 6, json, JSON_BUF);
            if (reply(fd, json, len) < 0) break;
        } else if (strncasecmp(req, "STRESS_CPU", 10) == 0) {
            int rc = start_stress();
            len = snprintf(json, JSON_BUF,
                rc == 0 ? "{\"stress\":\"started\",\"workers\":%d,\"ms\":%d,\"ipc_payload_bytes\":1024}"
                        : "{\"stress\":\"busy\",\"workers\":%d,\"ms\":%d}",
                STRESS_WORKERS, STRESS_MS);
            if (reply(fd, json, len) < 0) break;
        } else if (strncasecmp(req, "PRIORITY_TEST", 13) == 0) {
            char *res = malloc(4096);
            int rl = res ? priority_test(res, 4096) : -1;
            if (rl >= 0)
                len = snprintf(json, JSON_BUF, "{\"priority_test\":%s}", res);
            else
                len = snprintf(json, JSON_BUF, "{\"error\":\"%s\"}",
                               rl == -2 ? "priority test already running" : "priority test failed");
            free(res);
            if (reply(fd, json, len) < 0) break;
        } else if (strncasecmp(req, "WAKEUP_TEST", 11) == 0) {
            int per = 500, smp = 200;
            char *res = malloc(2048);
            sscanf(req + 11, "%d %d", &per, &smp);
            if (res) {
                int rl = wakeup_test(per, smp, res, 2048);
                len = snprintf(json, JSON_BUF, "{\"wakeup_test\":%.*s}", rl, res);
                free(res);
            } else len = snprintf(json, JSON_BUF, "{\"error\":\"out of memory\"}");
            if (reply(fd, json, len) < 0) break;
        } else if (strncasecmp(req, "BURST", 5) == 0) {
            int ms = 5000, bytes = 4096;
            sscanf(req + 5, "%d %d", &ms, &bytes);
            if (ms < 100) ms = 100;
            if (ms > 60000) ms = 60000;
            if (bytes < 0) bytes = 0;
            if (bytes > MAX_PAYLOAD) bytes = MAX_PAYLOAD;
            {
                int rc = start_burst(ms, bytes);
                len = snprintf(json, JSON_BUF, rc == 0
                    ? "{\"burst\":\"started\",\"ms\":%d,\"payload_bytes\":%d}"
                    : "{\"burst\":\"busy\",\"ms\":%d,\"payload_bytes\":%d}", ms, bytes);
            }
            if (reply(fd, json, len) < 0) break;
        } else if (strncasecmp(req, "QUIT", 4) == 0) {
            break;
        } else {
            len = snprintf(json, JSON_BUF, "{\"error\":\"commands: STATS | STREAM [ms] | "
                "POLICY FIFO|OTHER | STRESS_CPU | PRIORITY_TEST | WAKEUP_TEST [period_us] [samples] | BURST [ms] [bytes] | QUIT\"}");
            if (reply(fd, json, len) < 0) break;
        }
    }
    free(json);
    close(fd);
    return NULL;
}

static void *listener_thread(void *arg)
{
    int ls, one = 1;
    struct sockaddr_in sa;
    (void)arg;

    ls = socket(AF_INET, SOCK_STREAM, 0);
    if (ls == -1) { perror("socket"); g_run = 0; return NULL; }
    setsockopt(ls, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));

    memset(&sa, 0, sizeof(sa));
    sa.sin_family = AF_INET;
    sa.sin_addr.s_addr = htonl(INADDR_ANY);
    sa.sin_port = htons((uint16_t)g_port);
    if (bind(ls, (struct sockaddr *)&sa, sizeof(sa)) == -1) {
        perror("bind");
        g_run = 0;
        close(ls);
        return NULL;
    }
    listen(ls, 8);
    printf("pulse_agent: listening on TCP %d (chid=%d)\n", g_port, g_chid);
    fflush(stdout);

    while (g_run) {
        int c = accept(ls, NULL, NULL);
        pthread_t t;
        pthread_attr_t at;
        if (c == -1) {
            if (errno == EINTR) continue;
            break;
        }
        setsockopt(c, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
        pthread_attr_init(&at);
        pthread_attr_setdetachstate(&at, PTHREAD_CREATE_DETACHED);
        if (pthread_create(&t, &at, client_thread, (void *)(intptr_t)c) != 0)
            close(c);
        pthread_attr_destroy(&at);
    }
    close(ls);
    return NULL;
}

/* ---- main ----------------------------------------------------------------- */
static void usage(const char *p)
{
    printf("usage: %s [-p port] [-i interval_ms] [-s payload_bytes] [-w window] "
           "[-r fifo_prio] [-v]\n"
           "  -p  TCP port for the JSON socket        (default 9090)\n"
           "  -i  probe period in milliseconds        (default 50)\n"
           "  -s  MsgSend payload size, 0..%d         (default 64)\n"
           "  -w  statistics window in samples        (default 1000)\n"
           "  -r  start in SCHED_FIFO at this priority (default: start SCHED_OTHER;\n"
           "      the priority used by POLICY FIFO is 20 unless -r says otherwise)\n"
           "  -v  print every RTT sample\n", p, MAX_PAYLOAD);
}

int main(int argc, char **argv)
{
    pthread_t tl;
    int c;

    while ((c = getopt(argc, argv, "p:i:s:w:r:vh")) != -1) {
        switch (c) {
        case 'p': g_port = atoi(optarg); break;
        case 'i': g_interval_ms = atoi(optarg); break;
        case 's': g_payload = atoi(optarg); break;
        case 'w': g_window = atoi(optarg); break;
        case 'r': g_rt_prio = atoi(optarg); g_start_fifo = g_rt_prio > 0; break;
        case 'v': g_verbose = 1; break;
        default:  usage(argv[0]); return c == 'h' ? 0 : 1;
        }
    }
    if (g_rt_prio < 1) g_rt_prio = 20;
    if (g_interval_ms < 1) g_interval_ms = 1;
    if (g_payload < 0) g_payload = 0;
    if (g_payload > MAX_PAYLOAD) g_payload = MAX_PAYLOAD;
    if (g_window < 10) g_window = 10;
    if (g_window > RING_SIZE) g_window = RING_SIZE;
    g_policy_fifo = g_start_fifo;

    signal(SIGINT, on_signal);
    signal(SIGTERM, on_signal);
    signal(SIGPIPE, SIG_IGN);

    g_cps = SYSPAGE_ENTRY(qtime)->cycles_per_sec;
    if (g_cps == 0) { fprintf(stderr, "cycles_per_sec == 0\n"); return 1; }
    g_start_ns = now_ns();

    g_chid = ChannelCreate(0);
    if (g_chid == -1) { perror("ChannelCreate"); return 1; }

    printf("pulse_agent %s: chid=%d cycles/s=%llu interval=%dms payload=%dB uid=%d\n",
           AGENT_VERSION, g_chid, (unsigned long long)g_cps, g_interval_ms, g_payload,
           (int)getuid());

    pthread_create(&g_ts, NULL, server_thread, NULL);
    pthread_create(&g_tp, NULL, prober_thread, NULL);
    pthread_create(&tl, NULL, listener_thread, NULL);
    {
        pthread_t trm;
        if (pthread_create(&trm, NULL, resmgr_thread, NULL) == 0) pthread_detach(trm);
    }

    while (g_run) sleep(1);

    ChannelDestroy(g_chid);
    pthread_join(g_tp, NULL);
    printf("pulse_agent: bye (%llu samples)\n", (unsigned long long)g_total);
    return 0;
}
