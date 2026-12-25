/* The clock of a program that is made to stand still (still.py, waits_for_you) stands still with it.

   A stopped program finds the time it stood on its clock when it goes on, and many catch up with it at once: a ball game whose agent had thought for
   50 s played those 50 s in its next picture, and its countdown was over (neverball, 2026-12-23). So every clock it reads, the time of day too (many
   games in a browser count by that one), reads as much less as it stood in all: the sandbox writes that into a page which every process of the program
   sees, before it lets them go on. And what the program waits for by the clock comes that much later. What it does not ask the C library for (Go, a
   static program) goes on as before.

   No clock may go back by that. The one nobody keeps in step with the world's runs a little faster or slower than the others (58 millionths here: 3.5 ms
   in a minute; the games made with SDL count by it), so what it stood is measured on itself. And a coarse one is as old as the last tick, up to 1 ms:
   read just after a tick, and then just before the next, it would be behind. It is read off the fine one once the program has stood.

   Built by held.sh. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/futex.h>
#include <pthread.h>
#include <semaphore.h>
#include <stdarg.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <sys/time.h>
#include <sys/timerfd.h>
#include <time.h>
#include <unistd.h>

const char held_source[] = "held.c " SOURCE;
static _Atomic int64_t none[2], *held = none; /* how long it stood, in nanoseconds; and that on CLOCK_MONOTONIC_RAW */

__attribute__((constructor)) static void begin(void) {
  const char *path = getenv("SANDBOX_HELD");
  int fd = path ? open(path, O_RDONLY | O_CLOEXEC) : -1;
  if (fd < 0) return;
  void *page = mmap(NULL, sizeof none, PROT_READ, MAP_SHARED, fd, 0);
  if (page != MAP_FAILED) held = page;
  close(fd);
}

/* The processor's time does not go on for one that is stopped. */
static int goes_on(clockid_t clock) { return clock >= 0 && clock != CLOCK_PROCESS_CPUTIME_ID && clock != CLOCK_THREAD_CPUTIME_ID; }

static struct timespec later(struct timespec at, int64_t by) {
  if (at.tv_sec > INT64_MAX / 2000000000) return at; /* a deadline that is never */
  int64_t ns = at.tv_nsec + by % 1000000000;
  return (struct timespec){at.tv_sec + by / 1000000000 + (ns >= 1000000000) - (ns < 0), ns + (ns < 0) * 1000000000LL - (ns >= 1000000000) * 1000000000LL};
}

/* The function of that name behind this one. */
#define NEXT(name) ({ static __typeof__(&name) next; if (!next) next = (__typeof__(next))dlsym(RTLD_NEXT, #name); next; })
/* `wait` until `due`, which is `at` on the program's clock: once more where it was over (`out`) only because the program stood meanwhile. */
#define UNTIL(at, wait, out) ({ int64_t stood; struct timespec due; __typeof__(wait) got; \
  do { stood = atomic_load(held); due = later(*(at), stood); got = wait; } while ((out) && stood != atomic_load(held)); got; })
/* The same for a wait that is told when to end: that may have come since, and would not come again. So it says it was woken, which may always be for
   nothing: the program looks, and waits on. */
#define TOLD(at, wait, out) ({ int64_t stood = atomic_load(held); struct timespec due = later(*(at), stood); __typeof__(wait) got = wait; \
  (out) && stood != atomic_load(held) ? 0 : got; })

int clock_gettime(clockid_t clock, struct timespec *now) {
  __typeof__(&clock_gettime) next = NEXT(clock_gettime);
  if (!goes_on(clock)) return next(clock, now);
  _Atomic int64_t *its = held + (clock == CLOCK_MONOTONIC_RAW);
  int64_t stood;
  int bad;
  do { /* it stood between the two: the clock would be ahead by that, and go back the next time */
    stood = atomic_load(its);
    bad = next(!stood ? clock : clock == CLOCK_REALTIME_COARSE ? CLOCK_REALTIME : clock == CLOCK_MONOTONIC_COARSE ? CLOCK_MONOTONIC : clock, now);
  } while (stood != atomic_load(its));
  if (!bad && stood) *now = later(*now, -stood);
  return bad;
}

int gettimeofday(struct timeval *restrict now, void *restrict zone) {
  int bad = NEXT(gettimeofday)(now, zone);
  struct timespec at;
  if (!bad && !clock_gettime(CLOCK_REALTIME, &at)) *now = (struct timeval){at.tv_sec, at.tv_nsec / 1000};
  return bad;
}

time_t time(time_t *now) {
  struct timespec at = {0};
  clock_gettime(CLOCK_REALTIME_COARSE, &at);
  if (now) *now = at.tv_sec;
  return at.tv_sec;
}

int clock_nanosleep(clockid_t clock, int flags, const struct timespec *at, struct timespec *left) {
  __typeof__(&clock_nanosleep) next = NEXT(clock_nanosleep);
  if (!(flags & TIMER_ABSTIME) || !goes_on(clock) || !at) return next(clock, flags, at, left);
  return UNTIL(at, next(clock, flags, &due, left), got == 0);
}

int pthread_cond_timedwait(pthread_cond_t *cond, pthread_mutex_t *mutex, const struct timespec *at) {
  static __typeof__(&pthread_cond_timedwait) next; /* of the two of that name the present one */
  if (!next && !(next = (__typeof__(next))dlvsym(RTLD_NEXT, "pthread_cond_timedwait", "GLIBC_2.3.2"))) next = NEXT(pthread_cond_timedwait);
  return TOLD(at, next(cond, mutex, &due), got == ETIMEDOUT);
}

int pthread_cond_clockwait(pthread_cond_t *cond, pthread_mutex_t *mutex, clockid_t clock, const struct timespec *at) {
  return TOLD(at, NEXT(pthread_cond_clockwait)(cond, mutex, clock, &due), got == ETIMEDOUT);
}

int pthread_mutex_timedlock(pthread_mutex_t *mutex, const struct timespec *at) {
  return UNTIL(at, NEXT(pthread_mutex_timedlock)(mutex, &due), got == ETIMEDOUT);
}

int pthread_mutex_clocklock(pthread_mutex_t *mutex, clockid_t clock, const struct timespec *at) {
  return UNTIL(at, NEXT(pthread_mutex_clocklock)(mutex, clock, &due), got == ETIMEDOUT);
}

int sem_timedwait(sem_t *sem, const struct timespec *at) {
  return UNTIL(at, NEXT(sem_timedwait)(sem, &due), got && errno == ETIMEDOUT);
}

int sem_clockwait(sem_t *sem, clockid_t clock, const struct timespec *at) {
  return UNTIL(at, NEXT(sem_clockwait)(sem, clock, &due), got && errno == ETIMEDOUT);
}

/* The waits of Rust and of std::future */
long syscall(long number, ...) {
  long a[6];
  va_list list;
  va_start(list, number);
  for (int i = 0; i < 6; i++) a[i] = va_arg(list, long);
  va_end(list);
  __typeof__(&syscall) next = NEXT(syscall);
  if (number == SYS_futex && (a[1] & FUTEX_CMD_MASK) == FUTEX_WAIT_BITSET && a[3])
    return TOLD((const struct timespec *)a[3], next(number, a[0], a[1], a[2], &due, a[4], a[5]), got && errno == ETIMEDOUT);
  return next(number, a[0], a[1], a[2], a[3], a[4], a[5]);
}

int timerfd_settime(int fd, int flags, const struct itimerspec *at, struct itimerspec *old) {
  struct itimerspec due;
  int64_t stood = atomic_load(held);
  if (stood && (flags & TFD_TIMER_ABSTIME) && at && (at->it_value.tv_sec || at->it_value.tv_nsec)) due = *at, due.it_value = later(at->it_value, stood), at = &due;
  return NEXT(timerfd_settime)(fd, flags, at, old);
}
