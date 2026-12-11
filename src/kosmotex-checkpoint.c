/* KosmoTeX: page checkpoints for pdfTeX.

   Enabled only when KOSMOTEX_CHECKPOINT_DIR names a directory. At the end of
   every shipped page the engine flushes its outputs, records where each file
   stands, and forks. The child sleeps as that page's checkpoint; the parent
   keeps typesetting. Told to resume, a checkpoint forks again: the new process
   cuts every output back to the recorded size, reopens every open input by
   path at the recorded position (an editor replaces files on save, so the old
   handle would still read the old text), and carries on. The checkpoint stays
   asleep for the next edit.

   Files a checkpoint has read are reported with the byte offset it reached, so
   a driver can tell whether an edit lies beyond everything that checkpoint
   consumed and resuming it is therefore exact.

   Included from lib/openclose.c, so the build system needs no changes. */

#include <signal.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>
#include <fcntl.h>

#define KOSMOTEX_MAX_FILES 512

typedef struct {
  FILE *f;
  char *path;
  int output;     /* 1 for a file this run writes */
  int open;       /* still open */
  off_t position; /* bytes consumed (input) or written (output) when closed */
} kosmotex_file;

static kosmotex_file kosmotex_files[KOSMOTEX_MAX_FILES];
static int kosmotex_file_count;
static int kosmotex_state = -1; /* -1 unknown, 0 off, 1 on */
static const char *kosmotex_dir;
static int kosmotex_page;

static int
kosmotex_enabled (void)
{
  if (kosmotex_state < 0) {
    kosmotex_dir = getenv ("KOSMOTEX_CHECKPOINT_DIR");
    kosmotex_state = kosmotex_dir && *kosmotex_dir;
  }
  return kosmotex_state;
}

static void
kosmotex_track (FILE *f, const char *path, int output)
{
  if (!kosmotex_enabled () || !f || !path || kosmotex_file_count >= KOSMOTEX_MAX_FILES)
    return;
  kosmotex_files[kosmotex_file_count].f = f;
  kosmotex_files[kosmotex_file_count].path = xstrdup (path);
  kosmotex_files[kosmotex_file_count].output = output;
  kosmotex_files[kosmotex_file_count].open = 1;
  kosmotex_files[kosmotex_file_count].position = 0;
  kosmotex_file_count++;
}

/* Called before a tracked file is closed: remember how far it got. */
static void
kosmotex_untrack (FILE *f)
{
  int i;
  if (!kosmotex_enabled () || !f)
    return;
  for (i = kosmotex_file_count - 1; i >= 0; i--) {
    if (kosmotex_files[i].open && kosmotex_files[i].f == f) {
      if (kosmotex_files[i].output)
        fflush (f);
      kosmotex_files[i].position = ftello (f);
      kosmotex_files[i].open = 0;
      return;
    }
  }
}

static void
kosmotex_write_record (const char *record_path)
{
  char temporary[4096];
  FILE *out;
  int i;
  snprintf (temporary, sizeof temporary, "%s.tmp", record_path);
  out = fopen (temporary, "w");
  if (!out)
    return;
  fprintf (out, "pid\t%ld\npage\t%d\n", (long) getpid (), kosmotex_page);
  for (i = 0; i < kosmotex_file_count; i++) {
    off_t position = kosmotex_files[i].open ? ftello (kosmotex_files[i].f) : kosmotex_files[i].position;
    fprintf (out, "%s\t%lld\t%s\n", kosmotex_files[i].output ? "out" : "in",
             (long long) position, kosmotex_files[i].path);
  }
  fclose (out);
  rename (temporary, record_path);
}

/* Put this process back where the checkpoint stood, against today's files. */
static void
kosmotex_restore (off_t *positions)
{
  int i;
  for (i = 0; i < kosmotex_file_count; i++) {
    kosmotex_file *file = &kosmotex_files[i];
    if (!file->open)
      continue;
    if (file->output) {
      if (ftruncate (fileno (file->f), positions[i]) != 0) {}
      fseeko (file->f, positions[i], SEEK_SET);
    } else if (freopen (file->path, FOPEN_RBIN_MODE, file->f)) {
      fseeko (file->f, positions[i], SEEK_SET);
    }
  }
}

static void
kosmotex_done (void)
{
  char path[4096];
  int fd;
  if (!kosmotex_enabled ())
    return;
  snprintf (path, sizeof path, "%s/done-%ld", kosmotex_dir, (long) getpid ());
  fd = open (path, O_WRONLY | O_CREAT | O_TRUNC, 0644);
  if (fd >= 0)
    close (fd);
}

/* Called from ship_out after each page. */
void
kosmotexcheckpoint (void)
{
  char record[4096], fifo[4096], command;
  off_t positions[KOSMOTEX_MAX_FILES];
  static int exit_hook;
  int i, fd;
  pid_t pid;

  if (!kosmotex_enabled ())
    return;
  if (!exit_hook) {
    atexit (kosmotex_done);
    exit_hook = 1;
  }
  kosmotex_page++;
  /* Empty every stdio buffer first, or both processes would later write the
     same buffered bytes. */
  fflush (NULL);
  for (i = 0; i < kosmotex_file_count; i++)
    positions[i] = kosmotex_files[i].open ? ftello (kosmotex_files[i].f) : kosmotex_files[i].position;

  pid = fork ();
  if (pid != 0)
    return; /* the parent, or a failed fork: keep typesetting */

  /* The child is the checkpoint. */
  signal (SIGCHLD, SIG_IGN);
  snprintf (record, sizeof record, "%s/page-%04d.ckpt", kosmotex_dir, kosmotex_page);
  snprintf (fifo, sizeof fifo, "%s/page-%04d.fifo", kosmotex_dir, kosmotex_page);
  unlink (fifo);
  if (mkfifo (fifo, 0600) != 0)
    _exit (0);
  kosmotex_write_record (record);
  for (;;) {
    fd = open (fifo, O_RDONLY);
    if (fd < 0)
      _exit (0);
    if (read (fd, &command, 1) != 1)
      command = 0;
    close (fd);
    if (command == 'q')
      _exit (0);
    if (command != 'r')
      continue;
    pid = fork ();
    if (pid == 0) {
      signal (SIGCHLD, SIG_DFL);
      kosmotex_restore (positions);
      return; /* typeset on from this page */
    }
  }
}
