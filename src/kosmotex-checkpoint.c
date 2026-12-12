/* KosmoTeX: page checkpoints for pdfTeX.

   Enabled only when KOSMOTEX_REPORT_FD names a writable file descriptor,
   normally a pipe the driver reads. At the end of every shipped page the
   engine flushes its outputs, records where each file stands, and forks. The
   child sleeps as that page's checkpoint; the parent reports it and keeps
   typesetting.

   Sent SIGUSR1, a checkpoint forks again: the new process cuts every output
   back to the recorded size, reopens every open input by path at the recorded
   position (an editor replaces files on save, so the old handle would still
   read the old text), and carries on typesetting. The checkpoint stays asleep
   for the next edit. SIGTERM ends it.

   Report lines, tab-separated, written by the one process that is typesetting:

     checkpoint PAGE PID N   then N lines: in|out OFFSET PATH
     drop PID                the engine ended this checkpoint (see the limit)
     run PID PAGE            a resumed run started from the checkpoint at PAGE
     end PID                 the run PID finished, successfully or not

   An input's offset is how far the checkpoint has read it, so a driver can
   tell whether an edit lies beyond everything that checkpoint consumed and
   resuming it is therefore exact. An output's offset is its size.

   KOSMOTEX_LIFELINE_FD, optional, names the read end of a pipe the driver
   holds open: a checkpoint exits as soon as that pipe closes, so checkpoints
   never outlive the driver, even when it crashes.

   Checkpoints are spaced by typesetting time, not pages: one after the first
   page, then one after the first page that ends at least
   KOSMOTEX_CHECKPOINT_INTERVAL milliseconds (default 50) after the previous
   checkpoint. Each one costs a fork and the copy-on-write after it, so the
   spacing bounds that cost, and it bounds how much a resume retypesets too.

   KOSMOTEX_CHECKPOINT_LIMIT (default 60) bounds how many checkpoints a
   document keeps. Reaching it, the engine ends every other checkpoint and
   doubles the spacing, so they stay spread over the whole document.

   Included from lib/openclose.c, so the build system needs no changes. */

#include <errno.h>
#include <poll.h>
#include <signal.h>
#include <sys/stat.h>
#include <time.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>
#include <fcntl.h>

#define KOSMOTEX_MAX_FILES 512
#define KOSMOTEX_MAX_CHECKPOINTS 1024

typedef struct {
  FILE *f;
  char *path;
  int output;     /* 1 for a file this run writes */
  int open;       /* still open */
  int reader;     /* an output's own read-only descriptor, for kosmotex_restore */
  off_t position; /* bytes consumed (input) or written (output) when closed */
} kosmotex_file;

typedef struct {
  int page;
  pid_t pid;
  int own;      /* a child of this process, to reap once ended */
  double clock; /* typesetting seconds when it was taken */
} kosmotex_checkpoint;

static kosmotex_file kosmotex_files[KOSMOTEX_MAX_FILES];
static int kosmotex_file_count;
static kosmotex_checkpoint kosmotex_checkpoints[KOSMOTEX_MAX_CHECKPOINTS];
static int kosmotex_checkpoint_count;
static int kosmotex_state = -1; /* -1 unknown, 0 off, 1 on */
static int kosmotex_report_fd = -1;
static int kosmotex_lifeline_fd = -1;
static int kosmotex_limit = 60;
static double kosmotex_interval = 0.05; /* typesetting seconds between checkpoints */
static double kosmotex_last = -1;       /* the clock at the last checkpoint */
/* The clock counts typesetting only, across resumes: the time between edits,
   while a checkpoint sleeps, does not stretch the spacing. */
static double kosmotex_clock_base;      /* the clock when this process started */
static double kosmotex_started;         /* when it started, on CLOCK_MONOTONIC */

static double
kosmotex_now (void)
{
  struct timespec now;
  clock_gettime (CLOCK_MONOTONIC, &now);
  return now.tv_sec + now.tv_nsec / 1e9;
}

static double
kosmotex_clock (void)
{
  return kosmotex_clock_base + kosmotex_now () - kosmotex_started;
}
static int kosmotex_page;
static int kosmotex_wake[2] = { -1, -1 };

static int
kosmotex_env_int (const char *name, int fallback)
{
  const char *value = getenv (name);
  char *end;
  long number;
  if (!value || !*value)
    return fallback;
  number = strtol (value, &end, 10);
  return *end || number < 0 || number > 1 << 20 ? fallback : (int) number;
}

int
kosmotexenabled (void)
{
  if (kosmotex_state < 0) {
    kosmotex_report_fd = kosmotex_env_int ("KOSMOTEX_REPORT_FD", -1);
    kosmotex_state = kosmotex_report_fd >= 0 && fcntl (kosmotex_report_fd, F_GETFD) != -1;
    kosmotex_lifeline_fd = kosmotex_env_int ("KOSMOTEX_LIFELINE_FD", -1);
    kosmotex_limit = kosmotex_env_int ("KOSMOTEX_CHECKPOINT_LIMIT", 60);
    if (kosmotex_limit < 2)
      kosmotex_limit = 2;
    if (kosmotex_limit > KOSMOTEX_MAX_CHECKPOINTS)
      kosmotex_limit = KOSMOTEX_MAX_CHECKPOINTS;
    kosmotex_interval = kosmotex_env_int ("KOSMOTEX_CHECKPOINT_INTERVAL", 50) / 1000.0;
    kosmotex_started = kosmotex_now ();
  }
  return kosmotex_state;
}

void
kosmotextrack (FILE *f, const char *path, int output)
{
  if (!kosmotexenabled () || !f || !path || kosmotex_file_count >= KOSMOTEX_MAX_FILES)
    return;
  kosmotex_files[kosmotex_file_count].f = f;
  kosmotex_files[kosmotex_file_count].path = xstrdup (path);
  kosmotex_files[kosmotex_file_count].output = output;
  kosmotex_files[kosmotex_file_count].open = 1;
  kosmotex_files[kosmotex_file_count].reader = output ? open (path, O_RDONLY | O_CLOEXEC) : -1;
  kosmotex_files[kosmotex_file_count].position = 0;
  kosmotex_file_count++;
}

/* Called before a tracked file is closed: remember how far it got. */
static void
kosmotex_untrack (FILE *f)
{
  int i;
  if (!kosmotexenabled () || !f)
    return;
  for (i = kosmotex_file_count - 1; i >= 0; i--) {
    if (kosmotex_files[i].open && kosmotex_files[i].f == f) {
      if (kosmotex_files[i].output)
        fflush (f);
      kosmotex_files[i].position = ftello (f);
      kosmotex_files[i].open = 0;
      if (kosmotex_files[i].reader >= 0)
        close (kosmotex_files[i].reader);
      kosmotex_files[i].reader = -1;
      return;
    }
  }
}

/* One write per report, so a reader never sees half of one. */
static void
kosmotex_report (const char *text, size_t length)
{
  while (length > 0) {
    ssize_t written = write (kosmotex_report_fd, text, length);
    if (written < 0 && errno == EINTR)
      continue;
    if (written <= 0)
      return;
    text += written;
    length -= (size_t) written;
  }
}

static void
kosmotex_report_line (const char *format, long a, long b)
{
  char line[128];
  int length = snprintf (line, sizeof line, format, a, b);
  if (length > 0)
    kosmotex_report (line, (size_t) length);
}

static void
kosmotex_report_checkpoint (pid_t pid, const off_t *positions)
{
  size_t capacity = 128, length = 0;
  char *text;
  int i;
  for (i = 0; i < kosmotex_file_count; i++)
    capacity += strlen (kosmotex_files[i].path) + 32;
  text = xmalloc (capacity);
  length += snprintf (text + length, capacity - length, "checkpoint\t%d\t%ld\t%d\n",
                      kosmotex_page, (long) pid, kosmotex_file_count);
  for (i = 0; i < kosmotex_file_count; i++)
    length += snprintf (text + length, capacity - length, "%s\t%lld\t%s\n",
                        kosmotex_files[i].output ? "out" : "in",
                        (long long) positions[i], kosmotex_files[i].path);
  kosmotex_report (text, length);
  free (text);
}

/* Copy the first LENGTH bytes read from FROM_FD into a new file at PATH. */
static FILE *
kosmotex_copy_prefix (int from_fd, const char *path, off_t length)
{
  char buffer[65536];
  FILE *to;
  off_t done = 0;
  if (from_fd < 0)
    return NULL;
  to = fopen (path, FOPEN_WBIN_MODE);
  if (!to)
    return NULL;
  while (done < length) {
    size_t want = length - done < (off_t) sizeof buffer ? (size_t) (length - done) : sizeof buffer;
    ssize_t got = pread (from_fd, buffer, want, done);
    if (got <= 0 || fwrite (buffer, 1, (size_t) got, to) != (size_t) got) {
      fclose (to);
      return NULL;
    }
    done += got;
  }
  fflush (to);
  return to;
}

/* Put this process back where the checkpoint stood, against today's files. */
static void
kosmotex_restore (const off_t *positions)
{
  int i;
  for (i = 0; i < kosmotex_file_count; i++) {
    kosmotex_file *file = &kosmotex_files[i];
    struct stat at_path, at_handle;
    if (!file->open)
      continue;
    if (!file->output) {
      if (freopen (file->path, FOPEN_RBIN_MODE, file->f))
        fseeko (file->f, positions[i], SEEK_SET);
      continue;
    }
    if (stat (file->path, &at_path) == 0 && fstat (fileno (file->f), &at_handle) == 0
        && at_path.st_dev == at_handle.st_dev && at_path.st_ino == at_handle.st_ino) {
      /* Still the file this handle writes: cut it back. */
      if (ftruncate (fileno (file->f), positions[i]) != 0) {}
      fseeko (file->f, positions[i], SEEK_SET);
    } else {
      /* Renamed or removed since (SyncTeX renames its working file when a
         run ends): start a new file at the path from the bytes written up to
         the checkpoint, and write on into it. */
      FILE *fresh = kosmotex_copy_prefix (file->reader, file->path, positions[i]);
      if (fresh && dup2 (fileno (fresh), fileno (file->f)) >= 0) {
        fseeko (file->f, positions[i], SEEK_SET);
        /* Later checkpoints of this run copy from the new file. */
        close (file->reader);
        file->reader = open (file->path, O_RDONLY | O_CLOEXEC);
      }
      if (fresh)
        fclose (fresh);
    }
  }
}

/* TeX's own outcome: 0 spotless, 1 warnings, 2 errors, 3 fatal. */
extern unsigned char history;

static void
kosmotex_end (void)
{
  if (kosmotexenabled ())
    kosmotex_report_line ("end\t%ld\t%ld\n", (long) getpid (), (long) history);
}

static void
kosmotex_wake_up (int signal_number)
{
  int saved = errno;
  char byte = 1;
  (void) signal_number;
  if (write (kosmotex_wake[1], &byte, 1) < 0) {}
  errno = saved;
}

/* At the limit, end every other checkpoint and widen the spacing: at least
   double, and as wide as the kept ones are apart on average. */
static void
kosmotex_thin (void)
{
  int i, kept = 0;
  double span = kosmotex_clock () - kosmotex_checkpoints[0].clock;
  kosmotex_interval *= 2;
  if (span / ((kosmotex_checkpoint_count + 1) / 2) > kosmotex_interval)
    kosmotex_interval = span / ((kosmotex_checkpoint_count + 1) / 2);
  for (i = 0; i < kosmotex_checkpoint_count; i++) {
    kosmotex_checkpoint *checkpoint = &kosmotex_checkpoints[i];
    if (i % 2 == 0) {
      kosmotex_checkpoints[kept++] = *checkpoint;
      continue;
    }
    kill (checkpoint->pid, SIGTERM);
    if (checkpoint->own)
      waitpid (checkpoint->pid, NULL, 0);
    kosmotex_report_line ("drop\t%ld\n", (long) checkpoint->pid, 0);
  }
  kosmotex_checkpoint_count = kept;
}

/* The checkpoint: sleep until told to resume, until the driver goes, or until
   SIGTERM. Returns only in a new process, which resumes typesetting. */
static void
kosmotex_sleep (const off_t *positions)
{
  struct pollfd waits[2];
  sigset_t resume;
  char bytes[16];
  pid_t pid;
  int count = 1;

  signal (SIGCHLD, SIG_IGN); /* resumed runs need no reaping */
  if (pipe (kosmotex_wake) != 0)
    _exit (0);
  signal (SIGUSR1, kosmotex_wake_up);
  sigemptyset (&resume);
  sigaddset (&resume, SIGUSR1);
  sigprocmask (SIG_UNBLOCK, &resume, NULL);

  waits[0].fd = kosmotex_wake[0];
  waits[0].events = POLLIN;
  if (kosmotex_lifeline_fd >= 0) {
    waits[1].fd = kosmotex_lifeline_fd;
    waits[1].events = POLLIN;
    count = 2;
  }
  for (;;) {
    if (poll (waits, count, -1) < 0) {
      if (errno == EINTR)
        continue;
      _exit (0);
    }
    if (count == 2 && (waits[1].revents & (POLLIN | POLLHUP | POLLERR | POLLNVAL)))
      _exit (0); /* the driver is gone */
    if (!(waits[0].revents & POLLIN))
      continue;
    if (read (kosmotex_wake[0], bytes, sizeof bytes) <= 0)
      continue;
    pid = fork ();
    if (pid == 0) {
      signal (SIGUSR1, SIG_DFL);
      signal (SIGCHLD, SIG_DFL);
      close (kosmotex_wake[0]);
      close (kosmotex_wake[1]);
      kosmotex_report_line ("run\t%ld\t%ld\n", (long) getpid (), kosmotex_page);
      kosmotex_clock_base = kosmotex_last;
      kosmotex_started = kosmotex_now ();
      kosmotex_restore (positions);
      return;
    }
  }
}

/* Called from ship_out after each page. */
void
kosmotexcheckpoint (void)
{
  off_t positions[KOSMOTEX_MAX_FILES];
  sigset_t resume, previous;
  static int exit_hook;
  int i;
  pid_t pid;

  if (!kosmotexenabled ())
    return;
  if (!exit_hook) {
    atexit (kosmotex_end);
    exit_hook = 1;
  }
  kosmotex_page++;
  if (kosmotex_last >= 0 && kosmotex_clock () - kosmotex_last < kosmotex_interval)
    return;
  if (kosmotex_checkpoint_count >= kosmotex_limit)
    kosmotex_thin ();
  kosmotex_last = kosmotex_clock ();
  /* Empty every stdio buffer first, or both processes would later write the
     same buffered bytes. */
  fflush (NULL);
  for (i = 0; i < kosmotex_file_count; i++)
    positions[i] = kosmotex_files[i].open ? ftello (kosmotex_files[i].f) : kosmotex_files[i].position;

  /* Hold SIGUSR1 until the checkpoint has its handler: the driver may signal
     it as soon as it reads the report. */
  sigemptyset (&resume);
  sigaddset (&resume, SIGUSR1);
  sigprocmask (SIG_BLOCK, &resume, &previous);
  pid = fork ();
  if (pid == 0) {
    for (i = 0; i < kosmotex_checkpoint_count; i++)
      kosmotex_checkpoints[i].own = 0; /* not children of a resumed run */
    kosmotex_checkpoints[kosmotex_checkpoint_count].page = kosmotex_page;
    kosmotex_checkpoints[kosmotex_checkpoint_count].pid = getpid ();
    kosmotex_checkpoints[kosmotex_checkpoint_count].own = 0;
    kosmotex_checkpoints[kosmotex_checkpoint_count].clock = kosmotex_last;
    kosmotex_checkpoint_count++;
    kosmotex_sleep (positions);
    return; /* typeset on from this page */
  }
  sigprocmask (SIG_SETMASK, &previous, NULL);
  if (pid < 0)
    return; /* no checkpoint this page: keep typesetting */
  kosmotex_checkpoints[kosmotex_checkpoint_count].page = kosmotex_page;
  kosmotex_checkpoints[kosmotex_checkpoint_count].pid = pid;
  kosmotex_checkpoints[kosmotex_checkpoint_count].own = 1;
  kosmotex_checkpoints[kosmotex_checkpoint_count].clock = kosmotex_last;
  kosmotex_checkpoint_count++;
  kosmotex_report_checkpoint (pid, positions);
}
