// DLL code calling Mac code it was handed (arm64): the player's icalls (registered with il2cpp_add_internal_call) and
// callbacks (memory callbacks, the log callback, il2cpp_class_for_each, ...). The call arrives in the Windows x64
// convention (cpu_t); the Mac function expects Apple's arm64 one.
//
// - Icalls: the signature comes from the DLL's own metadata, through its il2cpp API (the class and method named by the
//   registered name; parameter and return types; enums by their underlying type; structs field by field), and libffi
//   makes the arm64 call. Windows passes a struct of 1, 2, 4 or 8 bytes in a register and any other by reference, and
//   returns one of other sizes through a hidden pointer in the first argument; arm64 passes floats in v registers,
//   structs up to 16 bytes in registers (homogeneous float structs in v registers) and larger ones by reference.
// - Anything else in a Mac image's __TEXT (callbacks): integer arguments rcx, rdx, r8, r9, then the stack, as x0..x7;
//   xmm0..3 as d0..3; x0 back to rax and d0 to xmm0. Correct for the il2cpp callback types (integers and pointers).
//
// - Functions registered with ph_foreign_register (Steam's, steam.c): their handler reads the arguments itself.
//
//   PEHOST_TRACE_ICALLS=1   log each icall's signature as it is first called
#include "pehost.h"

#if PH_NATIVE
#include <dlfcn.h>
#include <ffi/ffi.h>
#include <mach-o/getsect.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

// ---- registered icalls: Mac function -> name -----------------------------------------------------------------------
typedef struct icall {
    uint64_t fn;
    char *name;
    struct icall *next;
} icall;
#define ICALL_BUCKETS 4096
static icall *icalls[ICALL_BUCKETS];
static pthread_mutex_t icall_lock = PTHREAD_MUTEX_INITIALIZER;

static uint32_t hash64(uint64_t v) {
    v ^= v >> 33;
    v *= 0xff51afd7ed558ccdull;
    v ^= v >> 33;
    return (uint32_t)v;
}

void ph_icall_register(const char *name, uint64_t fn) {
    icall *e = malloc(sizeof *e);
    e->fn = fn;
    e->name = strdup(name);
    pthread_mutex_lock(&icall_lock);
    uint32_t h = hash64(fn) % ICALL_BUCKETS;
    e->next = icalls[h];
    icalls[h] = e;
    pthread_mutex_unlock(&icall_lock);
}

static const char *icall_name(uint64_t fn) {
    const char *name = NULL;
    pthread_mutex_lock(&icall_lock);
    for (icall *e = icalls[hash64(fn) % ICALL_BUCKETS]; e; e = e->next)
        if (e->fn == fn) name = e->name;  // the first registration (the list is newest first)
    pthread_mutex_unlock(&icall_lock);
    return name;
}

// ---- signatures ----------------------------------------------------------------------------------------------------
enum { C_VOID, C_INT, C_F32, C_F64, C_STRUCT };
#define MAX_PARAMS 16
typedef struct {
    ffi_cif cif;
    int n;      // native parameters, `this` included
    bool sret;  // Windows: the result goes through a hidden pointer in the first argument
    uint8_t rcls;
    uint32_t rsize;
    uint8_t cls[MAX_PARAMS];
    uint32_t size[MAX_PARAMS];
    ffi_type *atypes[MAX_PARAMS];
    ffi_type *rtype;
} sig;

static bool win_by_value(uint32_t size) { return size == 1 || size == 2 || size == 4 || size == 8; }

// The il2cpp API, called as DLL code.
static struct {
    uint64_t domain_get, domain_get_assemblies, assembly_get_image, class_from_name, class_get_nested_types,
        class_get_name, class_get_methods, method_get_name, method_get_param_count, method_get_param,
        method_get_return_type, method_is_instance, type_get_type, type_is_byref, type_get_name, class_from_type,
        class_is_valuetype, class_is_enum, class_enum_basetype, class_value_size, class_get_fields, field_get_flags,
        field_get_offset, field_get_type, method_get_flags, free;
} api;
static pthread_once_t api_once = PTHREAD_ONCE_INIT;
static void api_init(void) {
#define A(name) api.name = (uint64_t)ph_pe_export(&ph_game, "il2cpp_" #name)
    A(domain_get), A(domain_get_assemblies), A(assembly_get_image), A(class_from_name), A(class_get_nested_types);
    A(class_get_name), A(class_get_methods), A(method_get_name), A(method_get_param_count), A(method_get_param);
    A(method_get_return_type), A(method_is_instance), A(type_get_type), A(type_is_byref), A(type_get_name);
    A(class_from_type), A(class_is_valuetype), A(class_is_enum), A(class_enum_basetype), A(class_value_size);
    A(class_get_fields), A(field_get_flags), A(field_get_offset), A(field_get_type), A(method_get_flags), A(free);
#undef A
}
static uint64_t g1(uint64_t fn, uint64_t a) { return ph_guest_call(fn, 1, (const uint64_t[]){a}); }
static uint64_t g2(uint64_t fn, uint64_t a, uint64_t b) { return ph_guest_call(fn, 2, (const uint64_t[]){a, b}); }
static uint64_t g3(uint64_t fn, uint64_t a, uint64_t b, uint64_t c) {
    return ph_guest_call(fn, 3, (const uint64_t[]){a, b, c});
}

// "Ns.Outer/Inner" -> its Il2CppClass, searching every loaded assembly.
static uint64_t find_class(const char *full) {
    char buf[512];
    snprintf(buf, sizeof buf, "%s", full);
    char *nested = strchr(buf, '/');
    if (nested) *nested++ = 0;
    char *dot = strrchr(buf, '.'), *ns = "", *name = buf;
    if (dot) *dot = 0, ns = buf, name = dot + 1;
    size_t n = 0;
    uint64_t *assemblies = (uint64_t *)g2(api.domain_get_assemblies, ph_guest_call(api.domain_get, 0, NULL),
                                          (uint64_t)&n);
    uint64_t k = 0;
    for (size_t i = 0; i < n && !k; i++)
        k = g3(api.class_from_name, g1(api.assembly_get_image, assemblies[i]), (uint64_t)ns, (uint64_t)name);
    while (k && nested) {
        char *next = strchr(nested, '/');
        if (next) *next++ = 0;
        uint64_t iter = 0, inner, found = 0;
        while (!found && (inner = g2(api.class_get_nested_types, k, (uint64_t)&iter)))
            if (!strcmp((const char *)g1(api.class_get_name, inner), nested)) found = inner;
        k = found;
        nested = next;
    }
    return k;
}

static ffi_type *classify(uint64_t type, uint8_t *cls, uint32_t *size, int depth);

// A struct as libffi sees it: its fields in order, checked against il2cpp's offsets and size; a layout libffi would not
// reproduce (explicit offsets, packing, fixed buffers) becomes that many bytes, which arm64 passes like any non-float
// struct.
static ffi_type *struct_type(uint64_t klass, uint32_t *size_out, int depth) {
    uint32_t align = 0, size = (uint32_t)g2(api.class_value_size, klass, (uint64_t)&align);
    ffi_type *fields[64];
    uint32_t offsets[64];
    int n = 0;
    bool ok = depth < 8;
    uint64_t iter = 0, f;
    while (ok && (f = g2(api.class_get_fields, klass, (uint64_t)&iter))) {
        if ((uint32_t)g1(api.field_get_flags, f) & 0x10) continue;  // static
        if (n == 63) { ok = false; break; }
        uint8_t c;
        uint32_t fs;
        offsets[n] = (uint32_t)g1(api.field_get_offset, f) - 16;  // il2cpp counts the boxed object's header
        fields[n] = classify(g1(api.field_get_type, f), &c, &fs, depth + 1);
        if (!fields[n]) ok = false;
        n++;
    }
    for (int i = 1; ok && i < n; i++)  // fields by offset
        for (int j = i; j > 0 && offsets[j] < offsets[j - 1]; j--) {
            uint32_t o = offsets[j];
            ffi_type *t = fields[j];
            offsets[j] = offsets[j - 1], fields[j] = fields[j - 1];
            offsets[j - 1] = o, fields[j - 1] = t;
        }
    ffi_type *st = calloc(1, sizeof *st);
    st->type = FFI_TYPE_STRUCT;
    if (ok && n) {
        st->elements = calloc((size_t)n + 1, sizeof *st->elements);
        memcpy(st->elements, fields, (size_t)n * sizeof *fields);
        size_t off[64];
        if (ffi_get_struct_offsets(FFI_DEFAULT_ABI, st, off) != FFI_OK || st->size != size) ok = false;
        for (int i = 0; ok && i < n; i++)
            if (off[i] != offsets[i]) ok = false;
    }
    if (!ok || !n) {
        free(st->elements);
        st->elements = calloc(size + 1, sizeof *st->elements);
        for (uint32_t i = 0; i < size; i++) st->elements[i] = &ffi_type_uint8;
        st->size = 0, st->alignment = 0;
    }
    *size_out = size;
    return st;
}

static ffi_type *classify(uint64_t type, uint8_t *cls, uint32_t *size, int depth) {
    *cls = C_INT, *size = 8;
    if ((uint8_t)g1(api.type_is_byref, type)) return &ffi_type_pointer;
    switch ((uint8_t)g1(api.type_get_type, type)) {
    case 0x01: *cls = C_VOID, *size = 0; return &ffi_type_void;
    case 0x02: case 0x05: *size = 1; return &ffi_type_uint8;  // bool, byte
    case 0x04: *size = 1; return &ffi_type_sint8;
    case 0x03: case 0x07: *size = 2; return &ffi_type_uint16;  // char, ushort
    case 0x06: *size = 2; return &ffi_type_sint16;
    case 0x08: *size = 4; return &ffi_type_sint32;
    case 0x09: *size = 4; return &ffi_type_uint32;
    case 0x0a: return &ffi_type_sint64;
    case 0x0b: return &ffi_type_uint64;
    case 0x0c: *cls = C_F32, *size = 4; return &ffi_type_float;
    case 0x0d: *cls = C_F64; return &ffi_type_double;
    case 0x11: case 0x15: {  // valuetype, generic instance
        uint64_t k = g1(api.class_from_type, type);
        if (!k || !(uint8_t)g1(api.class_is_valuetype, k)) return &ffi_type_pointer;
        if ((uint8_t)g1(api.class_is_enum, k)) return classify(g1(api.class_enum_basetype, k), cls, size, depth + 1);
        *cls = C_STRUCT;
        return struct_type(k, size, depth);
    }
    default: return &ffi_type_pointer;  // classes, strings, arrays, pointers, IntPtr
    }
}

// Splits "a,b<c,d>,e" at top-level commas.
static int split_params(char *s, char **out, int max) {
    int n = 0, depth = 0;
    if (!*s) return 0;
    out[n++] = s;
    for (; *s; s++) {
        if (*s == '<' || *s == '[') depth++;
        else if (*s == '>' || *s == ']') depth--;
        else if (*s == ',' && !depth) {
            *s = 0;
            if (n == max) return -1;
            out[n++] = s + 1;
        }
    }
    return n;
}

// The method an icall name ("Ns.Class::Method(Param.Type,Other&)", or without the parameters) names.
static uint64_t find_method(const char *icall_name, char *why, size_t whylen) {
    char buf[1024];
    snprintf(buf, sizeof buf, "%s", icall_name);
    char *sep = strstr(buf, "::");
    if (!sep) { snprintf(why, whylen, "no '::'"); return 0; }
    *sep = 0;
    char *method = sep + 2, *params = strchr(method, '('), *ptypes[MAX_PARAMS];
    int np = -1;
    if (params) {
        *params++ = 0;
        char *end = strrchr(params, ')');
        if (end) *end = 0;
        np = split_params(params, ptypes, MAX_PARAMS);
    }
    uint64_t k = find_class(buf);
    if (!k) { snprintf(why, whylen, "class %s not found", buf); return 0; }
    uint64_t iter = 0, m, by_count = 0, matches = 0;
    while ((m = g2(api.class_get_methods, k, (uint64_t)&iter))) {
        if (strcmp((const char *)g1(api.method_get_name, m), method)) continue;
        uint32_t iflags = 0;
        g2(api.method_get_flags, m, (uint64_t)&iflags);
        if (!(iflags & 0x1000)) continue;  // not an internal call (MethodImplAttributes.InternalCall)
        uint32_t pc = (uint32_t)g1(api.method_get_param_count, m);
        if (np >= 0 && pc != (uint32_t)np) continue;
        if (!by_count) by_count = m;
        matches++;
        bool same = np >= 0;
        for (int i = 0; same && i < np; i++) {
            char *tn = (char *)g1(api.type_get_name, g2(api.method_get_param, m, (uint64_t)i));
            same = tn && !strcmp(tn, ptypes[i]);
            if (tn) g1(api.free, (uint64_t)tn);
        }
        if (same) return m;
    }
    if (matches == 1) return by_count;  // one overload: parameter names spelled differently
    if (matches) snprintf(why, whylen, "%llu overloads, none with these parameter types", (unsigned long long)matches);
    else snprintf(why, whylen, "no method %s", method);
    return 0;
}

static sig *make_sig(const char *name, char *why, size_t whylen) {
    pthread_once(&api_once, api_init);
    uint64_t m = find_method(name, why, whylen);
    if (!m) return NULL;
    sig *s = calloc(1, sizeof *s);
    uint32_t np = (uint32_t)g1(api.method_get_param_count, m);
    bool inst = (uint8_t)g1(api.method_is_instance, m);
    if (np + inst > MAX_PARAMS) { snprintf(why, whylen, "%u parameters", np); free(s); return NULL; }
    s->rtype = classify(g1(api.method_get_return_type, m), &s->rcls, &s->rsize, 0);
    s->sret = s->rcls == C_STRUCT && !win_by_value(s->rsize);
    if (inst) s->cls[s->n] = C_INT, s->size[s->n] = 8, s->atypes[s->n++] = &ffi_type_pointer;
    for (uint32_t i = 0; i < np; i++, s->n++)
        s->atypes[s->n] = classify(g2(api.method_get_param, m, i), &s->cls[s->n], &s->size[s->n], 0);
    if (ffi_prep_cif(&s->cif, FFI_DEFAULT_ABI, (unsigned)s->n, s->rtype, s->atypes) != FFI_OK) {
        snprintf(why, whylen, "libffi cannot describe it");
        free(s);
        return NULL;
    }
    if (s->rcls == C_STRUCT && s->rsize > 256) { snprintf(why, whylen, "returns %u bytes", s->rsize); free(s); return NULL; }
    if (getenv("PEHOST_TRACE_ICALLS")) {
        static const char kinds[] = "vifds";
        char desc[64] = "";
        for (int i = 0; i < s->n; i++) {
            char one[16];
            if (s->cls[i] == C_STRUCT) snprintf(one, sizeof one, "s%u", s->size[i]);
            else snprintf(one, sizeof one, "%c", kinds[s->cls[i]]);
            strncat(desc, one, sizeof desc - strlen(desc) - 1);
        }
        ph_log("icall %s: (%s) -> %c%s", name, desc, kinds[s->rcls], s->sret ? " via hidden pointer" : "");
    }
    return s;
}

// ---- calls ---------------------------------------------------------------------------------------------------------
// void ph_native_call(uint64_t fn, const uint64_t x[8], const uint64_t d[4], uint64_t out[2]): out = {x0, d0}.
__asm__(".text\n.globl _ph_native_call\n.p2align 2\n_ph_native_call:\n"
        "  stp x29, x30, [sp, #-32]!\n"
        "  mov x29, sp\n"
        "  str x3, [sp, #16]\n"
        "  mov x16, x0\n"
        "  mov x17, x1\n"
        "  ldp d0, d1, [x2]\n"
        "  ldp d2, d3, [x2, #16]\n"
        "  ldp x0, x1, [x17]\n"
        "  ldp x2, x3, [x17, #16]\n"
        "  ldp x4, x5, [x17, #32]\n"
        "  ldp x6, x7, [x17, #48]\n"
        "  blr x16\n"
        "  ldr x3, [sp, #16]\n"
        "  str x0, [x3]\n"
        "  str d0, [x3, #8]\n"
        "  ldp x29, x30, [sp], #32\n"
        "  ret\n");
extern void ph_native_call(uint64_t fn, const uint64_t x[8], const uint64_t d[4], uint64_t out[2]);

static void call_generic(cpu_t *c, uint64_t fn) {
    uint64_t x[8], d[4], out[2];
    for (int i = 0; i < 8; i++) x[i] = ph_garg(c, i);
    for (int i = 0; i < 4; i++) d[i] = c->x[i][0];
    c->bridge_depth++;
    ph_native_call(fn, x, d, out);
    c->bridge_depth--;
    c->r[0] = out[0];
    c->x[0] = (xmm_t){out[1], 0};
    ph_gret(c);
}

static void call_ffi(cpu_t *c, uint64_t fn, const sig *s) {
    uint64_t vals[MAX_PARAMS];
    void *avalues[MAX_PARAMS];
    int slot = s->sret;
    uint64_t sret = s->sret ? ph_garg(c, 0) : 0;
    for (int i = 0; i < s->n; i++, slot++) {
        if (s->cls[i] == C_F32 || s->cls[i] == C_F64) vals[i] = slot < 4 ? c->x[slot][0] : ph_garg(c, slot);
        else vals[i] = ph_garg(c, slot);
        avalues[i] = s->cls[i] == C_STRUCT && !win_by_value(s->size[i]) ? (void *)vals[i] : &vals[i];
    }
    _Alignas(16) uint8_t ret[256 + 16] = {0};
    c->bridge_depth++;
    ffi_call((ffi_cif *)&s->cif, (void (*)(void))fn, ret, avalues);
    c->bridge_depth--;
    switch (s->rcls) {
    case C_INT: memcpy(&c->r[0], ret, 8); break;
    case C_F32: c->x[0] = (xmm_t){0, 0}; memcpy(&c->x[0], ret, 4); break;
    case C_F64: c->x[0] = (xmm_t){0, 0}; memcpy(&c->x[0], ret, 8); break;
    case C_STRUCT:
        if (s->sret) memcpy((void *)sret, ret, s->rsize), c->r[0] = sret;
        else c->r[0] = 0, memcpy(&c->r[0], ret, s->rsize);
        break;
    default: break;
    }
    ph_gret(c);
}

// ---- which Mac functions are which (cached; lookups take no lock) --------------------------------------------------
typedef struct {
    const sig *sig;      // NULL: the generic integer call
    ph_foreign_fn call;  // registered handler (ph_foreign_register): takes the arguments itself
    void *ctx;
} target;
#define TABLE (1u << 15)
static uint64_t keys[TABLE];
static target *vals[TABLE];
static pthread_mutex_t table_lock = PTHREAD_MUTEX_INITIALIZER;
static unsigned used;

static target *lookup(uint64_t fn) {
    for (uint32_t h = hash64(fn) & (TABLE - 1);; h = (h + 1) & (TABLE - 1)) {
        uint64_t k = __atomic_load_n(&keys[h], __ATOMIC_ACQUIRE);
        if (k == fn) return vals[h];
        if (!k) return NULL;
    }
}

static target *insert(uint64_t fn, target *t) {
    pthread_mutex_lock(&table_lock);
    target *have = lookup(fn);
    if (!have) {
        if (++used > TABLE / 2) ph_fatal("too many Mac functions called from DLL code");
        uint32_t h = hash64(fn) & (TABLE - 1);
        while (keys[h]) h = (h + 1) & (TABLE - 1);
        vals[h] = t;
        __atomic_store_n(&keys[h], fn, __ATOMIC_RELEASE);
        have = t;
    }
    pthread_mutex_unlock(&table_lock);
    return have;
}

static bool in_mac_text(uint64_t fn) {
    Dl_info info;
    if (!dladdr((void *)fn, &info) || !info.dli_fbase) return false;
    unsigned long size = 0;
    uint8_t *text = getsegmentdata(info.dli_fbase, "__TEXT", &size);
    return text && fn >= (uint64_t)text && fn < (uint64_t)text + size;
}

void ph_foreign_register(uint64_t fn, ph_foreign_fn call, void *ctx) {
    target *t = calloc(1, sizeof *t);
    t->call = call, t->ctx = ctx;
    target *have = insert(fn, t);
    if (have != t) {
        if (have->call != call || have->ctx != ctx)
            ph_log("foreign: Mac function 0x%llx is already known; keeping how it was first called",
                   (unsigned long long)fn);
        free(t);
    }
}

bool ph_foreign_call(cpu_t *c, uint64_t fn) {
    target *t = lookup(fn);
    if (t && t->call) {
        t->call(c, t->ctx);
        return true;
    }
    if (!t) {
        if (ph_in_image(&ph_game, fn) || !in_mac_text(fn)) return false;
        t = calloc(1, sizeof *t);
        const char *name = icall_name(fn);
        if (name) {  // resolved without the table lock: it calls DLL code
            char why[256] = "";
            t->sig = make_sig(name, why, sizeof why);
            if (!t->sig) ph_log("icall %s: no signature (%s); calling it with integer arguments", name, why);
        }
        t = insert(fn, t);
    }
    if (ph_trace) {
        Dl_info info;
        const char *name = icall_name(fn);
        ph_log("-> Mac %s(0x%llx, 0x%llx, 0x%llx)",
               name ? name : dladdr((void *)fn, &info) && info.dli_sname ? info.dli_sname : "?",
               (unsigned long long)c->r[1], (unsigned long long)c->r[2], (unsigned long long)c->r[8]);
    }
    if (t->sig) call_ffi(c, fn, t->sig);
    else call_generic(c, fn);
    return true;
}
#endif  // PH_NATIVE
