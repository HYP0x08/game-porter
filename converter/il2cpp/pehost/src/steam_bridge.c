// Calls from a Windows game's translated code into the Mac libsteam_api.dylib: see steam_bridge.h.
//
// Besides converting arguments, a few calls need more:
// - SteamAPI_ManualDispatch_GetNextCallback hands the game a callback's data in Valve's Mac layout. When that layout
//   differs from the Windows one, the game gets a copy in the Windows layout instead (a per-thread buffer that stays
//   valid until its next GetNextCallback; FreeLastCallback still frees Valve's own buffer). For a finished API call
//   (SteamAPICallCompleted_t) the size it announces becomes the Windows size, the buffer the game then allocates.
// - SteamAPI_ManualDispatch_GetAPICallResult and SteamAPI_ISteamUtils_GetAPICallResult fill a Mac-layout buffer of
//   the Mac size, which is then copied into the game's buffer in the Windows layout.
// - SteamAPI_RegisterCallback / RegisterCallResult (and their Unregister) hand Steam the game's own C++ callback
//   objects, which the Mac library would call as Mac code: they are not passed on (Steamworks.NET uses manual
//   dispatch, which works).
// - A function pointer the game passes (a warning hook, a debug output function) can't run as Mac code either: hooks
//   that only report messages get one that logs them; any other becomes NULL.
#include "steam_bridge.h"

#if defined(__aarch64__)
#include <ffi/ffi.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

int sb_trace;

static void log_stderr(const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    vfprintf(stderr, fmt, ap);
    va_end(ap);
    fputc('\n', stderr);
}
void (*sb_log)(const char *fmt, ...) = log_stderr;

// ---- the table -----------------------------------------------------------------------------------------------------
typedef struct refused {
    const char *name, *why;
    struct refused *next;
} refused;
typedef struct {
    int32_t id;
    sb_struct *s;
} callback;
#define FN_BUCKETS 1024
struct sb_table {
    char *text;
    const char *source;
    sb_struct **structs;
    int nstructs;
    callback *callbacks;
    int ncallbacks;
    sb_fn *fns[FN_BUCKETS];
    int nfns;
    refused *refused;
    int32_t completed_id;  // SteamAPICallCompleted_t's k_iCallback (703)
};

static uint32_t hash_name(const char *s) {
    uint32_t h = 5381;
    while (*s) h = h * 33 + (uint8_t)*s++;
    return h % FN_BUCKETS;
}

static bool parse_u32(const char *s, uint32_t *out) {
    char *end;
    if (!s || !*s) return false;
    unsigned long v = strtoul(s, &end, 10);
    if (*end || v > 0xffffffffu) return false;
    *out = (uint32_t)v;
    return true;
}

static bool parse_arg(sb_table *t, const char *tok, sb_arg *a, bool is_return) {
    static const struct {
        const char *name;
        uint8_t size;
        bool sgn;
    } ints[] = {{"u8", 1, 0}, {"s8", 1, 1}, {"u16", 2, 0}, {"s16", 2, 1},
                {"u32", 4, 0}, {"s32", 4, 1}, {"u64", 8, 0}, {"s64", 8, 1}};
    memset(a, 0, sizeof *a);
    for (size_t i = 0; i < sizeof ints / sizeof *ints; i++)
        if (!strcmp(tok, ints[i].name)) {
            a->kind = SB_INT, a->size = ints[i].size, a->sgn = ints[i].sgn;
            return true;
        }
    if (!strcmp(tok, "p")) return a->kind = SB_INT, a->size = 8, a->ptr = true, true;
    if (!strcmp(tok, "f32")) return a->kind = SB_F32, true;
    if (!strcmp(tok, "f64")) return a->kind = SB_F64, true;
    if (!strcmp(tok, "v")) return a->kind = SB_VOID, is_return;
    if (!strcmp(tok, "cb")) return a->kind = SB_CB, !is_return;
    if (tok[0] == 'S' || tok[0] == 'R') {
        char *end;
        long id = strtol(tok + 1, &end, 10);
        if (end == tok + 1 || id < 0 || id >= t->nstructs || !t->structs[id]) return false;
        a->s = t->structs[id];
        if (tok[0] == 'S') return a->kind = SB_SVAL, !*end;
        if (is_return || !end[0] || end[1] || !strchr("iob", end[0])) return false;
        a->kind = SB_SREF, a->dir = end[0];
        return true;
    }
    return false;
}

// struct <id> <name> <size8> <size4> <align4> <hfa> <o8:o4:n>...
static bool parse_struct(sb_table *t, char **tok, int ntok) {
    uint32_t id, size8, size4, align4;
    if (ntok < 7 || !parse_u32(tok[1], &id) || !parse_u32(tok[3], &size8) || !parse_u32(tok[4], &size4) ||
        !parse_u32(tok[5], &align4) || id > 100000 || !size8 || !size4 || (align4 != 1 && align4 != 2 &&
                                                                          align4 != 4 && align4 != 8))
        return false;
    sb_struct *s = calloc(1, sizeof *s);
    s->id = (int)id, s->name = tok[2], s->size8 = size8, s->size4 = size4, s->align4 = align4;
    if (tok[6][0] == 'f' || tok[6][0] == 'd') {
        uint32_t n;
        if (!parse_u32(tok[6] + 1, &n) || n < 1 || n > 4) return false;
        s->hfa = tok[6][0], s->hfa_n = (uint8_t)n;
    } else if (strcmp(tok[6], "-")) return false;
    s->ncopies = ntok - 7;
    s->copies = calloc((size_t)s->ncopies + 1, sizeof *s->copies);
    s->differs = size8 != size4;
    for (int i = 0; i < s->ncopies; i++) {
        unsigned long o8, o4, n;
        char extra;
        if (sscanf(tok[7 + i], "%lu:%lu:%lu%c", &o8, &o4, &n, &extra) != 3 || !n || o8 + n > size8 ||
            o4 + n > size4)
            return false;
        s->copies[i] = (sb_copy){(uint32_t)o8, (uint32_t)o4, (uint32_t)n};
        if (o8 != o4) s->differs = true;
    }
    if ((int)id >= t->nstructs) {
        int n = (int)id + 64;
        t->structs = realloc(t->structs, (size_t)n * sizeof *t->structs);
        memset(t->structs + t->nstructs, 0, (size_t)(n - t->nstructs) * sizeof *t->structs);
        t->nstructs = n;
    }
    if (t->structs[id]) return false;
    t->structs[id] = s;
    return true;
}

static int compare_callbacks(const void *a, const void *b) {
    int32_t x = ((const callback *)a)->id, y = ((const callback *)b)->id;
    return (x > y) - (x < y);
}

static int split(char *line, char **tok, int max) {
    int n = 0;
    for (char *save, *p = strtok_r(line, " \t\r", &save); p && n < max; p = strtok_r(NULL, " \t\r", &save))
        tok[n++] = p;
    return n;
}

static char *join(char **tok, int from, int ntok) {
    size_t used = 1;
    for (int i = from; i < ntok; i++) used += strlen(tok[i]) + 1;
    char *w = malloc(used), *q = w;
    *q = 0;
    for (int i = from; i < ntok; i++) q += snprintf(q, used - (size_t)(q - w), "%s%s", i > from ? " " : "", tok[i]);
    return w;
}

// One line of the table; tok points into a copy of the line that lives as long as the table.
static bool parse_line(sb_table *t, int pass, char **tok, int ntok) {
    if (pass == 0) {  // structs first: functions and callbacks refer to them
        if (!strcmp(tok[0], "struct")) return parse_struct(t, tok, ntok);
        if (!strcmp(tok[0], "source")) t->source = ntok > 1 ? tok[1] : "";
        return true;
    }
    if (!strcmp(tok[0], "callback")) {
        uint32_t sid;
        char *end;
        long cid = ntok == 3 ? strtol(tok[1], &end, 10) : 0;
        if (ntok != 3 || *end || !parse_u32(tok[2], &sid) || (int)sid >= t->nstructs || !t->structs[sid])
            return false;
        t->callbacks = realloc(t->callbacks, (size_t)(t->ncallbacks + 1) * sizeof *t->callbacks);
        t->callbacks[t->ncallbacks++] = (callback){(int32_t)cid, t->structs[sid]};
        if (!strcmp(t->structs[sid]->name, "SteamAPICallCompleted_t")) t->completed_id = (int32_t)cid;
        return true;
    }
    if (!strcmp(tok[0], "fn")) {
        if (ntok < 3 || ntok - 3 > SB_MAX_ARGS) return false;
        sb_fn *f = calloc(1, sizeof *f);
        bool ok = parse_arg(t, tok[2], &f->ret, true);
        f->name = tok[1];
        f->nargs = ntok - 3;
        for (int i = 0; ok && i < f->nargs; i++) ok = parse_arg(t, tok[3 + i], &f->args[i], false);
        if (!ok || sb_find(t, f->name)) {
            free(f);
            return false;
        }
        uint32_t h = hash_name(f->name);
        f->next = t->fns[h];
        t->fns[h] = f;
        t->nfns++;
        return true;
    }
    if (!strcmp(tok[0], "nofn")) {
        if (ntok < 2) return false;
        refused *r = calloc(1, sizeof *r);
        r->name = tok[1];
        r->why = join(tok, 2, ntok);
        r->next = t->refused;
        t->refused = r;
        return true;
    }
    return true;  // struct and source lines (pass 0), and lines a later format may add
}

sb_table *sb_parse(char *text, char *err, size_t errlen) {
    sb_table *t = calloc(1, sizeof *t);
    t->text = text;
    t->completed_id = 703;  // k_iSteamUtilsCallbacks + 3, unless the table names SteamAPICallCompleted_t
    enum { MAX_TOKENS = 1 << 16 };
    char **tok = malloc(MAX_TOKENS * sizeof *tok);
    for (int pass = 0; pass < 2; pass++) {
        int lineno = 0;
        for (char *p = text; p && *p;) {
            char *nl = strchr(p, '\n');
            char *line = strndup(p, nl ? (size_t)(nl - p) : strlen(p));
            p = nl ? nl + 1 : NULL;
            int ntok = split(line, tok, MAX_TOKENS);
            bool ok;
            if (++lineno == 1) {
                ok = ntok == 2 && !strcmp(tok[0], "gameport-steam-interop") && !strcmp(tok[1], "1");
                if (!ok) snprintf(err, errlen, "not a Steam interop table (format 1)");
            } else {
                ok = !ntok || tok[0][0] == '#' || parse_line(t, pass, tok, ntok);
                if (!ok) snprintf(err, errlen, "line %d can't be read", lineno);
            }
            if (!ok) {
                free(tok);
                return NULL;
            }
        }
    }
    free(tok);
    if (!t->nfns) {
        snprintf(err, errlen, "the table lists no Steam functions");
        return NULL;
    }
    qsort(t->callbacks, (size_t)t->ncallbacks, sizeof *t->callbacks, compare_callbacks);
    if (!t->source) t->source = "";
    return t;
}

sb_table *sb_load(const char *path, char *err, size_t errlen) {
    FILE *f = fopen(path, "rb");
    if (!f) {
        snprintf(err, errlen, "can't open it");
        return NULL;
    }
    fseek(f, 0, SEEK_END);
    long n = ftell(f);
    fseek(f, 0, SEEK_SET);
    if (n <= 0 || n > (64l << 20)) {
        fclose(f);
        snprintf(err, errlen, "empty or too big");
        return NULL;
    }
    char *text = malloc((size_t)n + 1);
    size_t got = fread(text, 1, (size_t)n, f);
    fclose(f);
    text[got] = 0;
    return sb_parse(text, err, errlen);
}

const char *sb_source(const sb_table *t) { return t->source; }
int sb_function_count(const sb_table *t) { return t->nfns; }

sb_fn *sb_find(sb_table *t, const char *name) {
    for (sb_fn *f = t->fns[hash_name(name)]; f; f = f->next)
        if (!strcmp(f->name, name)) return f;
    return NULL;
}

const char *sb_refused(sb_table *t, const char *name) {
    for (refused *r = t->refused; r; r = r->next)
        if (!strcmp(r->name, name)) return r->why;
    return NULL;
}

sb_struct *sb_struct_by_name(sb_table *t, const char *name) {
    for (int i = 0; i < t->nstructs; i++)
        if (t->structs[i] && !strcmp(t->structs[i]->name, name)) return t->structs[i];
    return NULL;
}

sb_struct *sb_callback(sb_table *t, int32_t id) {
    callback key = {id, NULL};
    callback *c = bsearch(&key, t->callbacks, (size_t)t->ncallbacks, sizeof *t->callbacks, compare_callbacks);
    return c ? c->s : NULL;
}

// ---- layouts -------------------------------------------------------------------------------------------------------
void sb_repack_4to8(const sb_struct *s, const void *mac, void *win) {
    memset(win, 0, s->size8);
    for (int i = 0; i < s->ncopies; i++)
        memcpy((uint8_t *)win + s->copies[i].o8, (const uint8_t *)mac + s->copies[i].o4, s->copies[i].n);
}

void sb_repack_8to4(const sb_struct *s, const void *win, void *mac) {
    memset(mac, 0, s->size4);
    for (int i = 0; i < s->ncopies; i++)
        memcpy((uint8_t *)mac + s->copies[i].o4, (const uint8_t *)win + s->copies[i].o8, s->copies[i].n);
}

// ---- calls ---------------------------------------------------------------------------------------------------------
enum { SP_NONE, SP_NEXT_CALLBACK, SP_CALL_RESULT, SP_SKIP };

static void message_hook(int32_t level, const char *msg) {  // SteamAPIWarningMessageHook_t, FSteamNetworking...Output
    if (!msg) return;
    size_t n = strlen(msg);
    while (n && (msg[n - 1] == '\n' || msg[n - 1] == '\r')) n--;
    sb_log("steam: message (%d): %.*s", level, (int)n, msg);
}

static ffi_type *struct_ffi(sb_struct *s) {
    if (s->ffi) return s->ffi;
    ffi_type *st = calloc(1, sizeof *st), *el;
    uint32_t es;
    if (s->hfa) {
        el = s->hfa == 'f' ? &ffi_type_float : &ffi_type_double;
        es = s->hfa == 'f' ? 4 : 8;
    } else {
        es = s->align4;
        el = es == 8 ? &ffi_type_uint64 : es == 4 ? &ffi_type_uint32 : es == 2 ? &ffi_type_uint16 : &ffi_type_uint8;
        if (s->size4 % es) es = 1, el = &ffi_type_uint8;
    }
    uint32_t n = s->size4 / es;
    st->type = FFI_TYPE_STRUCT;
    st->elements = calloc(n + 1, sizeof *st->elements);
    for (uint32_t i = 0; i < n; i++) st->elements[i] = el;
    s->ffi = st;
    return st;
}

static ffi_type *arg_ffi(sb_arg *a) {
    switch (a->kind) {
    case SB_VOID: return &ffi_type_void;
    case SB_INT:
        if (a->ptr) return &ffi_type_pointer;
        switch (a->size) {
        case 1: return a->sgn ? &ffi_type_sint8 : &ffi_type_uint8;
        case 2: return a->sgn ? &ffi_type_sint16 : &ffi_type_uint16;
        case 4: return a->sgn ? &ffi_type_sint32 : &ffi_type_uint32;
        default: return a->sgn ? &ffi_type_sint64 : &ffi_type_uint64;
        }
    case SB_F32: return &ffi_type_float;
    case SB_F64: return &ffi_type_double;
    case SB_SVAL: return struct_ffi(a->s);
    default: return &ffi_type_pointer;  // SB_CB, SB_SREF
    }
}

static bool is_int(const sb_arg *a, int size) { return a->kind == SB_INT && a->size == size; }

bool sb_prepare(sb_table *t, sb_fn *f, void *addr, char *err, size_t errlen) {
    (void)t;
    if (f->prepared) return true;
    ffi_cif *cif = calloc(1, sizeof *cif);
    ffi_type **at = calloc(SB_MAX_ARGS, sizeof *at);
    for (int i = 0; i < f->nargs; i++) at[i] = arg_ffi(&f->args[i]);
    if (ffi_prep_cif(cif, FFI_DEFAULT_ABI, (unsigned)f->nargs, arg_ffi(&f->ret), at) != FFI_OK) {
        snprintf(err, errlen, "libffi can't describe its arguments");
        free(cif), free(at);
        return false;
    }
    for (int i = -1; i < f->nargs; i++) {  // libffi laid out the by-value structs: they must have the Mac size
        sb_arg *a = i < 0 ? &f->ret : &f->args[i];
        if (a->kind == SB_SVAL && ((ffi_type *)a->s->ffi)->size != a->s->size4) {
            snprintf(err, errlen, "%s doesn't have its Mac size", a->s->name);
            free(cif), free(at);
            return false;
        }
    }
    const char *n = f->name;
    if (!strcmp(n, "SteamAPI_ManualDispatch_GetNextCallback") && f->nargs == 2 && is_int(&f->args[1], 8))
        f->special = SP_NEXT_CALLBACK;
    else if ((!strcmp(n, "SteamAPI_ManualDispatch_GetAPICallResult") || !strcmp(n, "SteamAPI_ISteamUtils_GetAPICallResult"))
             && f->nargs == 6 && is_int(&f->args[2], 8) && is_int(&f->args[3], 4) && is_int(&f->args[4], 4))
        f->special = SP_CALL_RESULT;
    else if (!strcmp(n, "SteamAPI_RegisterCallback") || !strcmp(n, "SteamAPI_UnregisterCallback") ||
             !strcmp(n, "SteamAPI_RegisterCallResult") || !strcmp(n, "SteamAPI_UnregisterCallResult"))
        f->special = SP_SKIP;
    if (strstr(n, "SetWarningMessageHook") || strstr(n, "SetDebugOutputFunction"))
        f->cb_replacement = (void *)message_hook;
    f->addr = addr;
    f->cif = cif;
    __atomic_store_n(&f->prepared, true, __ATOMIC_RELEASE);
    return true;
}

static __thread uint8_t *cb_buf;  // the Windows-layout copy of the callback the game is handling
static __thread size_t cb_cap;

static bool grow(size_t n) {
    if (n <= cb_cap) return true;
    uint8_t *p = realloc(cb_buf, n);
    if (!p) return false;
    cb_buf = p, cb_cap = n;
    return true;
}

// CallbackMsg_t: m_hSteamUser +0, m_iCallback +4, m_pubParam +8, m_cubParam +16 (both layouts).
static void next_callback(sb_table *t, uint8_t *msg) {
    int32_t id, cub;
    uint64_t param;
    memcpy(&id, msg + 4, 4);
    memcpy(&param, msg + 8, 8);
    memcpy(&cub, msg + 16, 4);
    if (!param) return;
    if (id == t->completed_id && cub >= 16) {
        // SteamAPICallCompleted_t: m_hAsyncCall +0, m_iCallback +8, m_cubParam +12. The game allocates m_cubParam
        // bytes for the result: the Windows size when the layouts differ.
        int32_t inner;
        memcpy(&inner, (uint8_t *)param + 8, 4);
        sb_struct *r = sb_callback(t, inner);
        if (!r || !r->differs || !grow((size_t)cub)) return;
        memcpy(cb_buf, (void *)param, (size_t)cub);
        memcpy(cb_buf + 12, &r->size8, 4);
        param = (uint64_t)cb_buf;
        memcpy(msg + 8, &param, 8);
        if (sb_trace) sb_log("steam: API call result %d (%s) will be %u bytes for the game", inner, r->name, r->size8);
        return;
    }
    sb_struct *s = sb_callback(t, id);
    if (!s || !s->differs) return;
    if ((uint32_t)cub < s->size4) {
        if (!__atomic_exchange_n(&s->warned, true, __ATOMIC_RELAXED) || sb_trace)
            sb_log("steam: callback %d (%s) has %d bytes from Steam, not %u: passed on unchanged", id, s->name, cub,
                   s->size4);
        return;
    }
    if (!grow(s->size8)) return;
    sb_repack_4to8(s, (void *)param, cb_buf);
    param = (uint64_t)cb_buf;
    int32_t size8 = (int32_t)s->size8;
    memcpy(msg + 8, &param, 8);
    memcpy(msg + 16, &size8, 4);
    if (sb_trace) sb_log("steam: callback %d (%s): %u bytes in the Mac layout -> %u in the Windows one", id, s->name,
                         s->size4, s->size8);
}

static bool win_in_register(uint32_t size) { return size == 1 || size == 2 || size == 4 || size == 8; }

void sb_invoke(sb_table *t, sb_fn *f, const uint64_t *slots, const uint64_t xmm[4], uint64_t *rax, uint64_t *xmm0) {
    if (f->special == SP_SKIP) {
        if (!__atomic_exchange_n(&f->warned, true, __ATOMIC_RELAXED))
            sb_log("steam: %s is not passed on: it hands Steam the game's own C++ callback object, which the Mac "
                   "library can't call (Steamworks.NET's manual dispatch delivers callbacks instead)", f->name);
        *rax = 0;
        return;
    }
    uint64_t vals[SB_MAX_ARGS], guest[SB_MAX_ARGS];
    void *av[SB_MAX_ARGS];
    uint8_t *tmp[SB_MAX_ARGS] = {0};
    int slot = 0;
    uint64_t sret = 0;
    if (f->ret.kind == SB_SVAL && !win_in_register(f->ret.s->size8)) sret = slots[slot++];  // hidden result pointer
    for (int i = 0; i < f->nargs; i++, slot++) {
        sb_arg *a = &f->args[i];
        uint64_t raw = (a->kind == SB_F32 || a->kind == SB_F64) && slot < 4 ? xmm[slot] : slots[slot];
        guest[i] = vals[i] = raw;
        av[i] = &vals[i];
        if (a->kind == SB_CB && raw) {
            if (!__atomic_exchange_n(&f->warned, true, __ATOMIC_RELAXED))
                sb_log("steam: %s: the game's function pointer can't run as Mac code; %s", f->name,
                       f->cb_replacement ? "Steam's messages are logged instead" : "passing NULL");
            vals[i] = (uint64_t)f->cb_replacement;
        } else if (a->kind == SB_SVAL) {  // Windows: in the slot (1/2/4/8 bytes) or a pointer to a copy
            const void *win = win_in_register(a->s->size8) ? (const void *)&guest[i] : (const void *)raw;
            tmp[i] = calloc(1, a->s->size4 < 16 ? 16 : a->s->size4);
            if (win) sb_repack_8to4(a->s, win, tmp[i]);
            av[i] = tmp[i];
        } else if (a->kind == SB_SREF && raw) {
            tmp[i] = calloc(1, a->s->size4);
            if (a->dir != 'o') sb_repack_8to4(a->s, (const void *)raw, tmp[i]);
            vals[i] = (uint64_t)tmp[i];
        }
    }
    sb_struct *result = NULL;
    uint8_t *result4 = NULL;
    if (f->special == SP_CALL_RESULT) {  // (handle, call, void *pCallback, int cubCallback, int iCallbackExpected, ...)
        result = sb_callback(t, (int32_t)vals[4]);
        if (result && result->differs && vals[2]) {
            result4 = calloc(1, result->size4);
            vals[2] = (uint64_t)result4;
            vals[3] = result->size4;
        }
    }
    size_t rsize = f->ret.kind == SB_SVAL && f->ret.s->size4 > 16 ? f->ret.s->size4 : 16;
    uint64_t rbuf_small[4] = {0};
    uint8_t *rbuf = rsize > sizeof rbuf_small ? calloc(1, rsize) : (uint8_t *)rbuf_small;
    if (sb_trace) {
        char args[512] = "";
        for (int i = 0, n = 0; i < f->nargs && n < (int)sizeof args - 24; i++)
            n += snprintf(args + n, sizeof args - (size_t)n, "%s0x%llx", i ? ", " : "", (unsigned long long)guest[i]);
        sb_log("steam: -> %s(%s)", f->name, args);
    }
    ffi_call((ffi_cif *)f->cif, (void (*)(void))f->addr, rbuf, av);
    uint64_t ret8 = 0;
    memcpy(&ret8, rbuf, 8);
    for (int i = 0; i < f->nargs; i++) {
        if (f->args[i].kind == SB_SREF && tmp[i] && f->args[i].dir != 'i')
            sb_repack_4to8(f->args[i].s, tmp[i], (void *)guest[i]);
        free(tmp[i]);
    }
    if (result4) {
        if ((uint8_t)ret8) {
            uint8_t *win = calloc(1, result->size8);
            sb_repack_4to8(result, result4, win);
            int32_t room = (int32_t)guest[3];
            size_t n = room < 0 ? 0 : (size_t)room < result->size8 ? (size_t)room : result->size8;
            memcpy((void *)guest[2], win, n);
            if (n < result->size8)
                sb_log("steam: %s: the game's buffer has %d bytes, %s needs %u", f->name, room, result->name,
                       result->size8);
            else if (sb_trace)
                sb_log("steam: API call result %s: %u bytes in the Mac layout -> %u in the Windows one", result->name,
                       result->size4, result->size8);
            free(win);
        }
        free(result4);
    }
    if (f->special == SP_NEXT_CALLBACK && (uint8_t)ret8 && guest[1]) next_callback(t, (uint8_t *)guest[1]);
    switch (f->ret.kind) {
    case SB_INT: *rax = ret8; break;
    case SB_F32: *xmm0 = 0, memcpy(xmm0, rbuf, 4); break;
    case SB_F64: memcpy(xmm0, rbuf, 8); break;
    case SB_SVAL: {
        sb_struct *s = f->ret.s;
        uint8_t *win = calloc(1, s->size8 < 8 ? 8 : s->size8);
        sb_repack_4to8(s, rbuf, win);
        if (win_in_register(s->size8)) *rax = 0, memcpy(rax, win, s->size8);
        else memcpy((void *)sret, win, s->size8), *rax = sret;
        free(win);
        break;
    }
    default: break;
    }
    if (sb_trace) sb_log("steam: <- %s = 0x%llx", f->name, (unsigned long long)*rax);
    if (rbuf != (uint8_t *)rbuf_small) free(rbuf);
}
#endif  // __aarch64__
