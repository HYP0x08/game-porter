// The Windows thread block (TEB) and process block (PEB) the DLL reads directly, plus logging, last-error and the
// handle table.
//
// The DLL reads the TEB through the gs segment in 9 places (measured): gs:[0x30] (TEB self pointer; then StackBase
// +0x08, StackLimit +0x10, PEB +0x60), gs:[0x58] (static TLS array) and gs:[0x10] (StackLimit, in __chkstk). On macOS
// x86-64 the gs base is the pthread TSD array: gs:[0x30] is TSD slot 6, which Apple reserves for Wine, and gs:[0x58]
// is slot 11 (libc's ttyname key), which Wine also takes. gs:[0x10] is slot 2 (MIG reply port) and is left alone:
// __chkstk only compares against it, and a small port number never triggers a stack probe.
#include "pehost.h"

#include <errno.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

int ph_trace;
static pthread_mutex_t log_lock = PTHREAD_MUTEX_INITIALIZER;
static __thread ph_teb *current_teb;
static uint8_t *peb;

void ph_log(const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    pthread_mutex_lock(&log_lock);
    fprintf(stderr, "[pehost %04x] ", current_teb ? (unsigned)ph_current_thread_id() : 0);
    vfprintf(stderr, fmt, ap);
    fputc('\n', stderr);
    pthread_mutex_unlock(&log_lock);
    va_end(ap);
}

void ph_fatal(const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    fprintf(stderr, "[pehost] FATAL: ");
    vfprintf(stderr, fmt, ap);
    fputc('\n', stderr);
    va_end(ap);
    _exit(70);
}

// ---- TEB / PEB -----------------------------------------------------------------------------------------------------
#define TEB_STACK_BASE 0x08
#define TEB_STACK_LIMIT 0x10
#define TEB_SELF 0x30
#define TEB_PROCESS_ID 0x40
#define TEB_THREAD_ID 0x48
#define TEB_TLS_POINTER 0x58
#define TEB_PEB 0x60
#define TEB_LAST_ERROR 0x68

static void put64(uint8_t *base, int off, uint64_t v) { memcpy(base + off, &v, 8); }

void ph_teb_global_init(void) {
    peb = calloc(1, 0x1000);
    uint8_t *params = calloc(1, 0x1000);  // RTL_USER_PROCESS_PARAMETERS, all zero
    put64(peb, 0x10, (uint64_t)ph_fake_exe_base());  // ImageBaseAddress
    put64(peb, 0x20, (uint64_t)params);              // ProcessParameters
    put64(peb, 0x30, 0x10000);                       // ProcessHeap (same value GetProcessHeap returns)
    uint32_t major = 10, minor = 0, build = 19045, platform = 2;
    memcpy(peb + 0x118, &major, 4);
    memcpy(peb + 0x11c, &minor, 4);
    memcpy(peb + 0x120, &build, 2);
    memcpy(peb + 0x124, &platform, 4);
}

ph_teb *ph_current_teb(void) { return current_teb; }
void ph_set_current_teb(ph_teb *teb) { current_teb = teb; }  // GameAssembly.dylib: at thread exit (lib.c)

extern DWORD ph_thread_id_of(ph_thread *t);
extern void ph_thread_stack(ph_thread *t, uint64_t *lo, uint64_t *hi);  // k32_thread.c: the guest stack

ph_teb *ph_thread_attach(ph_thread *t) {
    ph_teb *teb = calloc(1, sizeof *teb);
    teb->thread = t;
    uint8_t *raw = teb->raw;
    uint64_t lo, top;
    ph_thread_stack(t, &lo, &top);
    put64(raw, TEB_STACK_BASE, top);
    put64(raw, TEB_STACK_LIMIT, lo);
    put64(raw, TEB_SELF, (uint64_t)raw);
    put64(raw, TEB_PROCESS_ID, (uint64_t)getpid());
    put64(raw, TEB_THREAD_ID, ph_thread_id_of(t));
    put64(raw, TEB_TLS_POINTER, (uint64_t)teb->static_tls);
    put64(raw, TEB_PEB, (uint64_t)peb);
    if (ph_game.tls_template || ph_game.tls_zero_fill) {
        size_t n = ph_game.tls_template_size + ph_game.tls_zero_fill;
        uint8_t *block = calloc(1, n + 16);
        memcpy(block, ph_game.tls_template, ph_game.tls_template_size);
        teb->static_tls[0] = block;
    }
    current_teb = teb;
#if PH_X86
    uint64_t self_ptr = (uint64_t)raw, tls_ptr = (uint64_t)teb->static_tls;
    __asm__ volatile("movq %0, %%gs:0x30" ::"r"(self_ptr) : "memory");
    __asm__ volatile("movq %0, %%gs:0x58" ::"r"(tls_ptr) : "memory");
#endif  // arm64: lifted code reads gs: through cpu_t.teb
    extern void lift_thread_attach(ph_teb *teb);
    lift_thread_attach(teb);
    return teb;
}

typedef void WINAPI (*fls_callback)(void *);
extern fls_callback ph_fls_callbacks[PH_FLS_SLOTS];

void ph_thread_detach(void) {
    ph_teb *teb = current_teb;
    if (!teb) return;
    for (int i = 0; i < PH_FLS_SLOTS; i++)
        if (ph_fls_callbacks[i] && teb->fls[i]) {
            void *v = teb->fls[i];
            teb->fls[i] = NULL;
            GCALL(ph_fls_callbacks[i], v);
        }
#if PH_X86
    uint64_t zero = 0;
    __asm__ volatile("movq %0, %%gs:0x30" ::"r"(zero) : "memory");
    __asm__ volatile("movq %0, %%gs:0x58" ::"r"(zero) : "memory");
#endif
    current_teb = NULL;
    free(teb->static_tls[0]);
    free(teb);
}

void ph_set_last_error(DWORD err) {
    if (current_teb) {
        current_teb->last_error = err;
        memcpy(current_teb->raw + TEB_LAST_ERROR, &err, 4);
    }
}

DWORD ph_get_last_error(void) {
    DWORD v = 0;
    if (current_teb) memcpy(&v, current_teb->raw + TEB_LAST_ERROR, 4);
    return v;
}

DWORD ph_errno_to_win(int err) {
    switch (err) {
    case 0: return ERROR_SUCCESS;
    case ENOENT: return ERROR_FILE_NOT_FOUND;
    case ENOTDIR: return ERROR_PATH_NOT_FOUND;
    case EACCES: case EPERM: case EROFS: return ERROR_ACCESS_DENIED;
    case EBADF: return ERROR_INVALID_HANDLE;
    case ENOMEM: return ERROR_NOT_ENOUGH_MEMORY;
    case EEXIST: return ERROR_ALREADY_EXISTS;
    case ENOTEMPTY: return ERROR_DIR_NOT_EMPTY;
    case EINVAL: return ERROR_INVALID_PARAMETER;
    case ENOSYS: case ENOTSUP: return ERROR_NOT_SUPPORTED;
    default: return ERROR_INVALID_FUNCTION;
    }
}

// ---- handles -------------------------------------------------------------------------------------------------------
#define MAX_HANDLES 65536
static ph_handle *handles[MAX_HANDLES];
static pthread_mutex_t handle_lock = PTHREAD_MUTEX_INITIALIZER;

HANDLE ph_handle_new(ph_handle *obj) {
    pthread_mutex_lock(&handle_lock);
    for (int i = 1; i < MAX_HANDLES; i++)
        if (!handles[i]) {
            handles[i] = obj;
            obj->refs++;
            pthread_mutex_unlock(&handle_lock);
            return (HANDLE)(uintptr_t)(i * 4);
        }
    pthread_mutex_unlock(&handle_lock);
    ph_fatal("handle table full");
}

ph_handle *ph_handle_get(HANDLE h, ph_handle_kind kind) {
    uintptr_t v = (uintptr_t)h;
    ph_handle *obj = NULL;
    if (v % 4 == 0 && v / 4 > 0 && v / 4 < MAX_HANDLES) obj = handles[v / 4];
    if (!obj || (kind && obj->kind != kind)) {
        ph_set_last_error(ERROR_INVALID_HANDLE);
        return NULL;
    }
    return obj;
}

bool ph_handle_close(HANDLE h) {
    uintptr_t v = (uintptr_t)h;
    pthread_mutex_lock(&handle_lock);
    ph_handle *obj = (v % 4 == 0 && v / 4 > 0 && v / 4 < MAX_HANDLES) ? handles[v / 4] : NULL;
    if (obj) handles[v / 4] = NULL;
    bool last = obj && --obj->refs == 0;
    pthread_mutex_unlock(&handle_lock);
    if (!obj) { ph_set_last_error(ERROR_INVALID_HANDLE); return false; }
    if (last && obj->close) obj->close(obj);
    return true;
}

HANDLE ph_handle_dup(HANDLE h) {
    ph_handle *obj = ph_handle_get(h, 0);
    return obj ? ph_handle_new(obj) : NULL;
}
