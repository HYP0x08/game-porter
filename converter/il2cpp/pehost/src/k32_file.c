// Files, directories, directory listing, standard handles and the console.
#include "pehost.h"

#include <copyfile.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <fnmatch.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <unistd.h>

#define GENERIC_READ 0x80000000u
#define GENERIC_WRITE 0x40000000u
#define GENERIC_ALL 0x10000000u
#define FILE_READ_DATA 0x1
#define FILE_WRITE_DATA 0x2
#define FILE_APPEND_DATA 0x4
#define CREATE_NEW 1
#define CREATE_ALWAYS 2
#define OPEN_EXISTING 3
#define OPEN_ALWAYS 4
#define TRUNCATE_EXISTING 5
#define FILE_FLAG_DELETE_ON_CLOSE 0x04000000u
#define FILE_ATTRIBUTE_READONLY 0x1
#define FILE_ATTRIBUTE_HIDDEN 0x2
#define FILE_ATTRIBUTE_DIRECTORY 0x10
#define FILE_ATTRIBUTE_ARCHIVE 0x20
#define FILE_ATTRIBUTE_NORMAL 0x80
#define FILE_ATTRIBUTE_REPARSE_POINT 0x400
#define INVALID_FILE_ATTRIBUTES 0xffffffffu
#define FILE_TYPE_UNKNOWN 0
#define FILE_TYPE_DISK 1
#define FILE_TYPE_CHAR 2
#define FILE_TYPE_PIPE 3

typedef struct {
    ph_handle h;
    int fd;
    bool std;  // a standard handle: never closes its fd
    char *path;
    bool delete_on_close;
} file;

static void file_close(ph_handle *h) {
    file *f = (file *)h;
    if (!f->std) close(f->fd);
    if (f->delete_on_close && f->path) unlink(f->path);
    free(f->path);
    free(f);
}

static HANDLE file_handle(int fd, const char *path, bool std) {
    file *f = calloc(1, sizeof *f);
    f->h.kind = H_FILE;
    f->h.close = file_close;
    f->fd = fd;
    f->std = std;
    f->path = path ? strdup(path) : NULL;
    return ph_handle_new(&f->h);
}

static HANDLE std_handles[3];

void ph_files_init(void) {
    for (int i = 0; i < 3; i++) std_handles[i] = file_handle(i, NULL, true);
}

int ph_file_fd(HANDLE h) {
    file *f = (file *)ph_handle_get(h, H_FILE);
    return f ? f->fd : -1;
}

static BOOL fail_errno(void) {
    ph_set_last_error(ph_errno_to_win(errno));
    return FALSE;
}

// ENOENT for a missing parent directory is ERROR_PATH_NOT_FOUND on Windows.
static void set_not_found(const char *path) {
    char *dir = strdup(path), *slash = strrchr(dir, '/');
    struct stat st;
    if (slash && slash != dir) *slash = 0;
    ph_set_last_error((slash && slash != dir && stat(dir, &st)) ? ERROR_PATH_NOT_FOUND : ERROR_FILE_NOT_FOUND);
    free(dir);
}

void ph_filetime_from_timespec(uint64_t *ft, long sec, long nsec) {
    *ft = ((uint64_t)sec + 11644473600ull) * 10000000ull + (uint64_t)nsec / 100;
}

static DWORD attributes_of(const char *path, const struct stat *st) {
    DWORD a = 0;
    if (S_ISDIR(st->st_mode)) a |= FILE_ATTRIBUTE_DIRECTORY;
    if (S_ISLNK(st->st_mode)) a |= FILE_ATTRIBUTE_REPARSE_POINT;
    if (!(st->st_mode & S_IWUSR)) a |= FILE_ATTRIBUTE_READONLY;
    const char *base = strrchr(path, '/');
    base = base ? base + 1 : path;
    if (base[0] == '.' && strcmp(base, ".") && strcmp(base, "..")) a |= FILE_ATTRIBUTE_HIDDEN;
    if (!a) a = S_ISREG(st->st_mode) ? FILE_ATTRIBUTE_ARCHIVE : FILE_ATTRIBUTE_NORMAL;
    return a;
}

static void put_ft(uint8_t *at, struct timespec ts) {
    uint64_t ft;
    ph_filetime_from_timespec(&ft, ts.tv_sec, ts.tv_nsec);
    memcpy(at, &ft, 8);
}

// ---- open, read, write ---------------------------------------------------------------------------------------------
WIN("KERNEL32.dll", HANDLE, CreateFileW, LPCWSTR name, DWORD access, DWORD share, void *sa, DWORD disposition,
    DWORD flags, HANDLE templ) {
    (void)share, (void)sa, (void)templ;
    char *path = ph_win_to_mac_path(name);
    if (!strcmp(path, "CONOUT$") || !strcmp(path, "CONIN$") || !strcasecmp(path, "NUL")) {
        free(path);
        path = strdup("/dev/null");
    }
    bool rd = access & (GENERIC_READ | GENERIC_ALL | FILE_READ_DATA);
    bool wr = access & (GENERIC_WRITE | GENERIC_ALL | FILE_WRITE_DATA | FILE_APPEND_DATA);
    int oflags = (rd && wr) ? O_RDWR : wr ? O_WRONLY : O_RDONLY;
    switch (disposition) {
    case CREATE_NEW: oflags |= O_CREAT | O_EXCL; break;
    case CREATE_ALWAYS: oflags |= O_CREAT | O_TRUNC; break;
    case OPEN_ALWAYS: oflags |= O_CREAT; break;
    case TRUNCATE_EXISTING: oflags |= O_TRUNC; break;
    }
    if ((oflags & O_ACCMODE) == O_RDONLY && (oflags & O_TRUNC)) oflags = (oflags & ~O_ACCMODE) | O_RDWR;
    struct stat st;
    bool existed = stat(path, &st) == 0;
    int fd = open(path, oflags | O_CLOEXEC, 0666);
    if (fd < 0 && errno == EISDIR) fd = open(path, O_RDONLY | O_CLOEXEC);
    TRACE("CreateFileW(%s, 0x%x, disp %u) -> fd %d", path, access, disposition, fd);
    if (fd < 0) {
        if (errno == ENOENT) set_not_found(path);
        else if (errno == EEXIST) ph_set_last_error(ERROR_FILE_EXISTS);
        else ph_set_last_error(ph_errno_to_win(errno));
        free(path);
        return INVALID_HANDLE_VALUE;
    }
    HANDLE h = file_handle(fd, path, false);
    ((file *)ph_handle_get(h, H_FILE))->delete_on_close = flags & FILE_FLAG_DELETE_ON_CLOSE;
    ph_set_last_error(existed && (disposition == CREATE_ALWAYS || disposition == OPEN_ALWAYS) ? ERROR_ALREADY_EXISTS
                                                                                             : ERROR_SUCCESS);
    free(path);
    return h;
}

typedef struct { uint64_t internal, internal_high; DWORD offset, offset_high; HANDLE event; } OVERLAPPED;

WIN("KERNEL32.dll", BOOL, ReadFile, HANDLE h, void *buf, DWORD n, DWORD *got, OVERLAPPED *ov) {
    int fd = ph_file_fd(h);
    if (fd < 0) return FALSE;
    ssize_t r = ov ? pread(fd, buf, n, (off_t)(((uint64_t)ov->offset_high << 32) | ov->offset)) : read(fd, buf, n);
    if (r < 0) return fail_errno();
    if (got) *got = (DWORD)r;
    if (ov) ov->internal = 0, ov->internal_high = (uint64_t)r;
    return TRUE;
}

WIN("KERNEL32.dll", BOOL, WriteFile, HANDLE h, const void *buf, DWORD n, DWORD *put, OVERLAPPED *ov) {
    int fd = ph_file_fd(h);
    if (fd < 0) return FALSE;
    ssize_t r = ov ? pwrite(fd, buf, n, (off_t)(((uint64_t)ov->offset_high << 32) | ov->offset)) : write(fd, buf, n);
    if (r < 0) return fail_errno();
    if (put) *put = (DWORD)r;
    if (ov) ov->internal = 0, ov->internal_high = (uint64_t)r;
    return TRUE;
}

WIN("KERNEL32.dll", BOOL, GetOverlappedResult, HANDLE h, OVERLAPPED *ov, DWORD *n, BOOL wait) {
    (void)h, (void)wait;
    if (n) *n = (DWORD)ov->internal_high;
    return TRUE;
}

WIN("KERNEL32.dll", BOOL, SetFilePointerEx, HANDLE h, int64_t dist, int64_t *newpos, DWORD method) {
    int fd = ph_file_fd(h);
    if (fd < 0) return FALSE;
    off_t r = lseek(fd, dist, method == 0 ? SEEK_SET : method == 1 ? SEEK_CUR : SEEK_END);
    if (r < 0) return fail_errno();
    if (newpos) *newpos = r;
    return TRUE;
}

WIN("KERNEL32.dll", DWORD, SetFilePointer, HANDLE h, LONG lo, LONG *hi, DWORD method) {
    int fd = ph_file_fd(h);
    if (fd < 0) return 0xffffffffu;
    int64_t dist = hi ? (((int64_t)*hi << 32) | (uint32_t)lo) : lo;
    off_t r = lseek(fd, dist, method == 0 ? SEEK_SET : method == 1 ? SEEK_CUR : SEEK_END);
    if (r < 0) { fail_errno(); return 0xffffffffu; }
    if (hi) *hi = (LONG)(r >> 32);
    ph_set_last_error(ERROR_SUCCESS);
    return (DWORD)r;
}

WIN("KERNEL32.dll", BOOL, GetFileSizeEx, HANDLE h, int64_t *size) {
    struct stat st;
    int fd = ph_file_fd(h);
    if (fd < 0) return FALSE;
    if (fstat(fd, &st)) return fail_errno();
    *size = st.st_size;
    return TRUE;
}

WIN("KERNEL32.dll", DWORD, GetFileType, HANDLE h) {
    struct stat st;
    int fd = ph_file_fd(h);
    if (fd < 0 || fstat(fd, &st)) return FILE_TYPE_UNKNOWN;
    ph_set_last_error(ERROR_SUCCESS);
    if (S_ISREG(st.st_mode) || S_ISDIR(st.st_mode)) return FILE_TYPE_DISK;
    if (S_ISCHR(st.st_mode)) return FILE_TYPE_CHAR;
    if (S_ISFIFO(st.st_mode) || S_ISSOCK(st.st_mode)) return FILE_TYPE_PIPE;
    return FILE_TYPE_UNKNOWN;
}

WIN("KERNEL32.dll", BOOL, FlushFileBuffers, HANDLE h) {
    int fd = ph_file_fd(h);
    if (fd < 0) return FALSE;
    fsync(fd);
    return TRUE;
}

WIN("KERNEL32.dll", BOOL, SetEndOfFile, HANDLE h) {
    int fd = ph_file_fd(h);
    if (fd < 0) return FALSE;
    return ftruncate(fd, lseek(fd, 0, SEEK_CUR)) ? fail_errno() : TRUE;
}

WIN("KERNEL32.dll", BOOL, GetFileInformationByHandleEx, HANDLE h, int cls, uint8_t *buf, DWORD size) {
    file *f = (file *)ph_handle_get(h, H_FILE);
    struct stat st;
    if (!f) return FALSE;
    if (fstat(f->fd, &st)) return fail_errno();
    if (cls == 0 && size >= 40) {  // FileBasicInfo
        memset(buf, 0, 40);
        put_ft(buf, st.st_birthtimespec);
        put_ft(buf + 8, st.st_atimespec);
        put_ft(buf + 16, st.st_mtimespec);
        put_ft(buf + 24, st.st_ctimespec);
        DWORD a = attributes_of(f->path ? f->path : "", &st);
        memcpy(buf + 32, &a, 4);
        return TRUE;
    }
    if (cls == 1 && size >= 24) {  // FileStandardInfo
        memset(buf, 0, 24);
        int64_t alloc = st.st_blocks * 512, eof = st.st_size;
        DWORD links = st.st_nlink;
        memcpy(buf, &alloc, 8);
        memcpy(buf + 8, &eof, 8);
        memcpy(buf + 16, &links, 4);
        buf[21] = S_ISDIR(st.st_mode);
        return TRUE;
    }
    ph_log("GetFileInformationByHandleEx: class %d not supported", cls);
    ph_set_last_error(ERROR_NOT_SUPPORTED);
    return FALSE;
}

WIN("KERNEL32.dll", BOOL, SetFileInformationByHandle, HANDLE h, int cls, uint8_t *buf, DWORD size) {
    file *f = (file *)ph_handle_get(h, H_FILE);
    if (!f) return FALSE;
    if (cls == 6 && size >= 8) {  // FileEndOfFileInfo
        int64_t eof;
        memcpy(&eof, buf, 8);
        return ftruncate(f->fd, eof) ? fail_errno() : TRUE;
    }
    if (cls == 4 && size >= 1) {  // FileDispositionInfo
        f->delete_on_close = buf[0];
        return TRUE;
    }
    if (cls == 0) return TRUE;  // FileBasicInfo: times and attributes are not applied
    ph_log("SetFileInformationByHandle: class %d not supported", cls);
    ph_set_last_error(ERROR_NOT_SUPPORTED);
    return FALSE;
}

// ---- paths and attributes ------------------------------------------------------------------------------------------
WIN("KERNEL32.dll", BOOL, GetFileAttributesExW, LPCWSTR name, int level, uint8_t *data) {
    (void)level;
    char *path = ph_win_to_mac_path(name);
    struct stat st;
    if (stat(path, &st)) {
        if (errno == ENOENT) set_not_found(path);
        else ph_set_last_error(ph_errno_to_win(errno));
        free(path);
        return FALSE;
    }
    DWORD a = attributes_of(path, &st), hi = (DWORD)((uint64_t)st.st_size >> 32), lo = (DWORD)st.st_size;
    memcpy(data, &a, 4);
    put_ft(data + 4, st.st_birthtimespec);
    put_ft(data + 12, st.st_atimespec);
    put_ft(data + 20, st.st_mtimespec);
    memcpy(data + 28, &hi, 4);
    memcpy(data + 32, &lo, 4);
    free(path);
    return TRUE;
}

WIN("KERNEL32.dll", DWORD, GetFileAttributesW, LPCWSTR name) {
    char *path = ph_win_to_mac_path(name);
    struct stat st;
    DWORD a = INVALID_FILE_ATTRIBUTES;
    if (stat(path, &st)) set_not_found(path);
    else a = attributes_of(path, &st);
    free(path);
    return a;
}

WIN("KERNEL32.dll", BOOL, SetFileAttributesW, LPCWSTR name, DWORD attrs) {
    char *path = ph_win_to_mac_path(name);
    struct stat st;
    BOOL ok = TRUE;
    if (stat(path, &st)) ok = fail_errno();
    else if (chmod(path, (attrs & FILE_ATTRIBUTE_READONLY) ? (st.st_mode & ~0222) : (st.st_mode | S_IWUSR)))
        ok = fail_errno();
    free(path);
    return ok;
}

#define PATH_OP(call)                                    \
    char *path = ph_win_to_mac_path(name);               \
    BOOL ok = (call) ? fail_errno() : TRUE;              \
    TRACE("%s(%s) -> %d", __func__, path, ok);           \
    free(path);                                          \
    return ok;

WIN("KERNEL32.dll", BOOL, DeleteFileW, LPCWSTR name) { PATH_OP(unlink(path)) }
WIN("KERNEL32.dll", BOOL, RemoveDirectoryW, LPCWSTR name) { PATH_OP(rmdir(path)) }
WIN("KERNEL32.dll", BOOL, CreateDirectoryW, LPCWSTR name, void *sa) {
    (void)sa;
    PATH_OP(mkdir(path, 0777))
}

WIN("KERNEL32.dll", BOOL, MoveFileExW, LPCWSTR from, LPCWSTR to, DWORD flags) {
    char *a = ph_win_to_mac_path(from), *b = ph_win_to_mac_path(to);
    struct stat st;
    BOOL ok;
    if (!(flags & 1) && !stat(b, &st)) { ph_set_last_error(ERROR_ALREADY_EXISTS); ok = FALSE; }
    else ok = rename(a, b) ? fail_errno() : TRUE;
    free(a), free(b);
    return ok;
}

static BOOL copy_file(LPCWSTR from, LPCWSTR to, bool fail_if_exists) {
    char *a = ph_win_to_mac_path(from), *b = ph_win_to_mac_path(to);
    struct stat st;
    BOOL ok;
    if (fail_if_exists && !stat(b, &st)) { ph_set_last_error(ERROR_FILE_EXISTS); ok = FALSE; }
    else ok = copyfile(a, b, NULL, COPYFILE_DATA | COPYFILE_STAT) ? fail_errno() : TRUE;
    free(a), free(b);
    return ok;
}

WIN("KERNEL32.dll", BOOL, CopyFileExW, LPCWSTR from, LPCWSTR to, void *progress, void *data, BOOL *cancel,
    DWORD flags) {
    (void)progress, (void)data, (void)cancel;
    return copy_file(from, to, flags & 1);
}

WIN("KERNEL32.dll", HRESULT, CopyFile2, LPCWSTR from, LPCWSTR to, const DWORD *params) {
    if (copy_file(from, to, params && (params[1] & 1))) return 0;
    return (HRESULT)(0x80070000u | ph_get_last_error());
}

WIN("KERNEL32.dll", BOOL, ReplaceFileW, LPCWSTR replaced, LPCWSTR replacement, LPCWSTR backup, DWORD flags,
    void *r1, void *r2) {
    (void)flags, (void)r1, (void)r2;
    char *a = ph_win_to_mac_path(replaced), *b = ph_win_to_mac_path(replacement);
    char *c = backup ? ph_win_to_mac_path(backup) : NULL;
    BOOL ok = TRUE;
    if (c && rename(a, c)) ok = fail_errno();
    if (ok && rename(b, a)) ok = fail_errno();
    free(a), free(b), free(c);
    return ok;
}

WIN("KERNEL32.dll", BOOL, DeleteVolumeMountPointW, LPCWSTR name) {
    (void)name;
    ph_set_last_error(ERROR_NOT_SUPPORTED);
    return FALSE;
}

WIN("KERNEL32.dll", DWORD, GetLogicalDrives, void) { return 1u << 25; }  // Z:

static WCHAR *win_cwd(void) {
    char cwd[PATH_MAX];
    if (!getcwd(cwd, sizeof cwd)) strcpy(cwd, "/");
    return ph_mac_to_win_path(cwd);
}

WIN("KERNEL32.dll", DWORD, GetCurrentDirectoryW, DWORD size, WCHAR *buf) {
    WCHAR *w = win_cwd();
    int r = ph_copy_wstr_out(w, buf, size);
    free(w);
    return (DWORD)r;
}

WIN("KERNEL32.dll", BOOL, SetCurrentDirectoryW, LPCWSTR name) { PATH_OP(chdir(path)) }

// Normalizes to "Z:\a\b": absolute (any drive, or rooted) or relative to the current directory; "." and ".." folded.
WIN("KERNEL32.dll", DWORD, GetFullPathNameW, LPCWSTR name, DWORD size, WCHAR *buf, WCHAR **filepart) {
    char *mac = ph_win_to_mac_path(name);
    char full[PATH_MAX * 2];
    bool rooted = name[0] == '\\' || name[0] == '/' || (name[0] && name[1] == ':');
    if (rooted) snprintf(full, sizeof full, "%s", mac);
    else {
        char cwd[PATH_MAX];
        if (!getcwd(cwd, sizeof cwd)) strcpy(cwd, "/");
        snprintf(full, sizeof full, "%s/%s", cwd, mac);
    }
    free(mac);
    // fold components
    char out[PATH_MAX * 2] = "";
    size_t len = 0;
    for (char *tok = strtok(full, "/"); tok; tok = strtok(NULL, "/")) {
        if (!strcmp(tok, ".")) continue;
        if (!strcmp(tok, "..")) {
            char *s = strrchr(out, '/');
            len = s ? (size_t)(s - out) : 0;
            out[len] = 0;
            continue;
        }
        len += snprintf(out + len, sizeof out - len, "/%s", tok);
    }
    size_t namelen = ph_wcslen(name);
    if (namelen && (name[namelen - 1] == '\\' || name[namelen - 1] == '/')) len += snprintf(out + len, sizeof out - len, "/");
    if (!out[0]) strcpy(out, "/");
    WCHAR *w = ph_mac_to_win_path(out);
    int r = ph_copy_wstr_out(w, buf, size);
    if (filepart && buf && (DWORD)r < size) {
        WCHAR *last = NULL;
        for (WCHAR *p = buf; *p; p++)
            if (*p == '\\') last = p;
        *filepart = (last && last[1]) ? last + 1 : NULL;
    }
    free(w);
    return (DWORD)r;
}

WIN("KERNEL32.dll", DWORD, GetLongPathNameW, LPCWSTR shortname, WCHAR *buf, DWORD size) {
    char *path = ph_win_to_mac_path(shortname);
    struct stat st;
    int missing = stat(path, &st);
    free(path);
    if (missing) { ph_set_last_error(ERROR_FILE_NOT_FOUND); return 0; }
    return (DWORD)ph_copy_wstr_out(shortname, buf, size);
}

WIN("KERNEL32.dll", DWORD, GetTempPathW, DWORD size, WCHAR *buf) {
    const char *t = getenv("TMPDIR");
    char tmp[PATH_MAX];
    snprintf(tmp, sizeof tmp, "%s", t && *t ? t : "/tmp/");
    if (tmp[strlen(tmp) - 1] != '/') strncat(tmp, "/", sizeof tmp - strlen(tmp) - 1);
    WCHAR *w = ph_mac_to_win_path(tmp);
    int r = ph_copy_wstr_out(w, buf, size);
    free(w);
    return (DWORD)r;
}

// ---- directory listing ---------------------------------------------------------------------------------------------
typedef struct {
    ph_handle h;
    DIR *dir;
    char *dirpath, *pattern;
} finder;

static void finder_close(ph_handle *h) {
    finder *f = (finder *)h;
    if (f->dir) closedir(f->dir);
    free(f->dirpath), free(f->pattern), free(f);
}

static bool win_match(const char *pattern, const char *name) {
    if (!strcmp(pattern, "*") || !strcmp(pattern, "*.*")) return true;
    return fnmatch(pattern, name, FNM_CASEFOLD) == 0;
}

// WIN32_FIND_DATAW: attrs 0, times 4/12/20, size hi 28 lo 32, reserved 36/40, name 44 (260 WCHAR), alt name 564.
static bool next_match(finder *f, uint8_t *data) {
    struct dirent *e;
    while ((e = readdir(f->dir))) {
        if (!win_match(f->pattern, e->d_name)) continue;
        char full[PATH_MAX * 2];
        snprintf(full, sizeof full, "%s/%s", f->dirpath, e->d_name);
        struct stat st;
        if (lstat(full, &st)) continue;
        memset(data, 0, 592);
        DWORD a = attributes_of(full, &st), hi = (DWORD)((uint64_t)st.st_size >> 32), lo = (DWORD)st.st_size;
        memcpy(data, &a, 4);
        put_ft(data + 4, st.st_birthtimespec);
        put_ft(data + 12, st.st_atimespec);
        put_ft(data + 20, st.st_mtimespec);
        memcpy(data + 28, &hi, 4);
        memcpy(data + 32, &lo, 4);
        WCHAR *w = ph_utf8_to_utf16(e->d_name);
        size_t n = ph_wcslen(w);
        if (n > 259) n = 259;
        memcpy(data + 44, w, n * 2);
        free(w);
        return true;
    }
    return false;
}

WIN("KERNEL32.dll", HANDLE, FindFirstFileExW, LPCWSTR name, int level, uint8_t *data, int op, void *filter,
    DWORD flags) {
    (void)level, (void)op, (void)filter, (void)flags;
    char *path = ph_win_to_mac_path(name);
    char *slash = strrchr(path, '/');
    finder *f = calloc(1, sizeof *f);
    f->h.kind = H_FIND;
    f->h.close = finder_close;
    if (slash) {
        *slash = 0;
        f->dirpath = strdup(slash == path ? "/" : path);
        f->pattern = strdup(slash + 1);
    } else {
        f->dirpath = strdup(".");
        f->pattern = strdup(path);
    }
    free(path);
    f->dir = opendir(f->dirpath);
    TRACE("FindFirstFileExW(%s / %s)", f->dirpath, f->pattern);
    if (!f->dir) {
        ph_set_last_error(errno == ENOENT ? ERROR_PATH_NOT_FOUND : ph_errno_to_win(errno));
        finder_close(&f->h);
        return INVALID_HANDLE_VALUE;
    }
    if (!next_match(f, data)) {
        finder_close(&f->h);
        ph_set_last_error(ERROR_FILE_NOT_FOUND);
        return INVALID_HANDLE_VALUE;
    }
    return ph_handle_new(&f->h);
}

WIN("KERNEL32.dll", BOOL, FindNextFileW, HANDLE h, uint8_t *data) {
    finder *f = (finder *)ph_handle_get(h, H_FIND);
    if (!f) return FALSE;
    if (next_match(f, data)) return TRUE;
    ph_set_last_error(ERROR_NO_MORE_FILES);
    return FALSE;
}

WIN("KERNEL32.dll", BOOL, FindClose, HANDLE h) { return ph_handle_close(h); }

// ---- standard handles and the console ------------------------------------------------------------------------------
WIN("KERNEL32.dll", HANDLE, GetStdHandle, DWORD which) {
    int i = (int)(-10 - (int32_t)which);  // -10 in, -11 out, -12 err
    if (i < 0 || i > 2) { ph_set_last_error(ERROR_INVALID_PARAMETER); return INVALID_HANDLE_VALUE; }
    return std_handles[i];
}

WIN("KERNEL32.dll", BOOL, SetStdHandle, DWORD which, HANDLE h) {
    int i = (int)(-10 - (int32_t)which);
    if (i < 0 || i > 2) { ph_set_last_error(ERROR_INVALID_PARAMETER); return FALSE; }
    std_handles[i] = h;
    return TRUE;
}

WIN("KERNEL32.dll", BOOL, GetConsoleMode, HANDLE h, DWORD *mode) {
    int fd = ph_file_fd(h);
    if (fd < 0 || !isatty(fd)) { ph_set_last_error(ERROR_INVALID_HANDLE); return FALSE; }
    *mode = 3;
    return TRUE;
}

WIN("KERNEL32.dll", BOOL, WriteConsoleW, HANDLE h, const WCHAR *s, DWORD n, DWORD *written, void *reserved) {
    (void)reserved;
    int fd = ph_file_fd(h);
    if (fd < 0) return FALSE;
    char *u = ph_utf16_to_utf8(s, (int)n);
    ssize_t r = write(fd, u, strlen(u));
    free(u);
    if (r < 0) return fail_errno();
    if (written) *written = n;
    return TRUE;
}

WIN("KERNEL32.dll", BOOL, ReadConsoleW, HANDLE h, WCHAR *buf, DWORD n, DWORD *got, void *control) {
    (void)control;
    int fd = ph_file_fd(h);
    if (fd < 0) return FALSE;
    char tmp[4096];
    ssize_t r = read(fd, tmp, n < sizeof tmp ? n : sizeof tmp);
    if (r < 0) return fail_errno();
    *got = (DWORD)ph_utf8_to_utf16_buf(tmp, (int)r, buf, (int)n);
    return TRUE;
}

WIN("KERNEL32.dll", UINT, GetConsoleOutputCP, void) { return 65001; }
WIN("KERNEL32.dll", UINT, GetConsoleCP, void) { return 65001; }

#if PH_NATIVE
#include "bridges/k32_file.inc"  // generated by tools/gen_bridges.py
#endif
