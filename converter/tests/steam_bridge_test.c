// Tests pehost's Steam call bridge (il2cpp/pehost/src/steam_bridge.c) on arm64, with the table
// gameport/steam_interop.py builds from steam_interop_fixture.cs: test_steam_il2cpp.py compiles and runs it.
//
// The layouts are checked against clang's, not against the Python that wrote the table: every struct below is declared
// the way Valve's headers declare it, once packed to 8 bytes (the Windows SDK) and once to 4 (the Mac one; CSteamID is
// packed to 1 in both). The "Steam" functions are ordinary arm64 functions: the bridge calls them with libffi from
// argument slots and xmm registers filled the way a Windows x64 caller fills them.
#include "steam_bridge.h"

#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static int checks, failures;
#define CHECK(cond, ...)                                       \
    do {                                                       \
        checks++;                                              \
        if (!(cond)) {                                         \
            failures++;                                        \
            printf("FAIL steam_bridge_test.c:%d: ", __LINE__); \
            printf(__VA_ARGS__);                               \
            printf("\n");                                      \
        }                                                      \
    } while (0)

// ---- Valve's structs, both layouts ---------------------------------------------------------------------------------
#pragma pack(push, 1)
typedef struct {
    uint64_t m_SteamID;
} CSteamID;
typedef struct {
    int64_t m_ip0, m_ip1;
    int32_t m_eType;
} SteamIPAddress_t;
#pragma pack(pop)

#define DECLARE(X)                                                                          \
    typedef struct {                                                                        \
        int32_t m_hSteamUser, m_iCallback;                                                  \
        uint64_t m_pubParam;                                                                \
        int32_t m_cubParam;                                                                 \
    } CallbackMsg##X;                                                                       \
    typedef struct {                                                                        \
        uint64_t m_nGameID;                                                                 \
        int32_t m_eResult;                                                                  \
        CSteamID m_steamIDUser;                                                             \
    } UserStatsReceived##X;                                                                 \
    typedef struct {                                                                        \
        uint64_t m_hAsyncCall;                                                              \
        int32_t m_iCallback;                                                                \
        uint32_t m_cubParam;                                                                \
    } SteamAPICallCompleted##X;                                                             \
    typedef struct {                                                                        \
        uint8_t m_bSuccess;                                                                 \
        uint64_t m_hSteamLeaderboard;                                                       \
        int32_t m_nScore;                                                                   \
        uint8_t m_bScoreChanged;                                                            \
        int32_t m_nGlobalRankNew, m_nGlobalRankPrevious;                                    \
    } LeaderboardScoreUploaded##X;                                                          \
    typedef struct {                                                                        \
        CSteamID m_steamIDUser;                                                             \
        int32_t m_nGlobalRank, m_nScore, m_cDetails;                                        \
        uint64_t m_hUGC;                                                                    \
    } LeaderboardEntry##X;                                                                  \
    typedef struct {                                                                        \
        int32_t m_eType;                                                                    \
        uint64_t m_ulLocationID;                                                            \
    } SteamPartyBeaconLocation##X;                                                          \
    typedef struct {                                                                        \
        float x, y;                                                                         \
    } Hfa##X;                                                                               \
    typedef struct {                                                                        \
        int32_t m_a;                                                                        \
        uint64_t m_b;                                                                       \
    } Inner##X;                                                                             \
    typedef struct {                                                                        \
        uint8_t m_c;                                                                        \
        Inner##X m_in;                                                                      \
        Inner##X m_arr[3];                                                                  \
        uint8_t m_flag, m_small;                                                            \
        uint8_t m_rgchName[129];                                                            \
        double m_d;                                                                         \
        char m_tail[7];                                                                     \
        int32_t m_wide; /* a bool without MarshalAs(I1): a 4-byte Win32 BOOL */             \
        uint64_t m_last;                                                                    \
    } Outer##X;                                                                             \
    typedef struct {                                                                        \
        int32_t m_eResult, m_nResultsReturned, m_nTotalResultCount;                         \
        uint64_t m_rgPublishedFileId[50];                                                   \
        uint32_t m_rgRTimeSubscribed[50];                                                   \
    } RemoteStorageEnumerateUserSubscribedFilesResult##X;
#pragma pack(push, 8)
DECLARE(_w)
#pragma pack(pop)
#pragma pack(push, 4)
DECLARE(_m)
#pragma pack(pop)

// ---- the log -------------------------------------------------------------------------------------------------------
static char last_log[1024];
static int nlogs;
static void capture(const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(last_log, sizeof last_log, fmt, ap);
    va_end(ap);
    nlogs++;
}

// ---- layouts -------------------------------------------------------------------------------------------------------
#define SAME(f) CHECK(!memcmp(&a->f, &b->f, sizeof a->f), "%s: " #f " is not where the table puts it", name);

// The table's sizes are clang's, and repacking a struct whose every byte differs moves each field to its place in the
// other layout and back.
#define ROUNDTRIP(T, FIELDS)                                                                               \
    do {                                                                                                   \
        const char *name = #T "_t";                                                                        \
        sb_struct *s = sb_struct_by_name(t, name);                                                         \
        CHECK(s, "%s is not in the table", name);                                                          \
        if (!s) break;                                                                                     \
        CHECK(s->size8 == sizeof(T##_w) && s->size4 == sizeof(T##_m),                                      \
              "%s: the table says %u bytes on Windows and %u on the Mac, clang %zu and %zu", name, s->size8, \
              s->size4, sizeof(T##_w), sizeof(T##_m));                                                     \
        CHECK(s->differs == (sizeof(T##_w) != sizeof(T##_m) || 0 != offsets_differ_##T()),                 \
              "%s: the table says the layouts %s", name, s->differs ? "differ" : "are the same");          \
        if (s->size8 != sizeof(T##_w) || s->size4 != sizeof(T##_m)) break;                                 \
        T##_w w, w2;                                                                                       \
        T##_m m;                                                                                           \
        for (size_t i = 0; i < sizeof w; i++) ((uint8_t *)&w)[i] = (uint8_t)(i * 7 + 1);                   \
        memset(&m, 0xEE, sizeof m);                                                                        \
        sb_repack_8to4(s, &w, &m);                                                                         \
        {                                                                                                  \
            T##_w *a = &w;                                                                                 \
            T##_m *b = &m;                                                                                 \
            FIELDS(SAME)                                                                                   \
        }                                                                                                  \
        memset(&w2, 0xEE, sizeof w2);                                                                      \
        sb_repack_4to8(s, &m, &w2);                                                                        \
        {                                                                                                  \
            T##_w *a = &w;                                                                                 \
            T##_w *b = &w2;                                                                                \
            FIELDS(SAME)                                                                                   \
        }                                                                                                  \
    } while (0)

#define F_UserStatsReceived(S) S(m_nGameID) S(m_eResult) S(m_steamIDUser)
#define F_SteamAPICallCompleted(S) S(m_hAsyncCall) S(m_iCallback) S(m_cubParam)
#define F_LeaderboardScoreUploaded(S) \
    S(m_bSuccess) S(m_hSteamLeaderboard) S(m_nScore) S(m_bScoreChanged) S(m_nGlobalRankNew) S(m_nGlobalRankPrevious)
#define F_LeaderboardEntry(S) S(m_steamIDUser) S(m_nGlobalRank) S(m_nScore) S(m_cDetails) S(m_hUGC)
#define F_SteamPartyBeaconLocation(S) S(m_eType) S(m_ulLocationID)
#define F_Hfa(S) S(x) S(y)
#define F_Outer(S)                                                                                                   \
    S(m_c) S(m_in.m_a) S(m_in.m_b) S(m_arr[0].m_a) S(m_arr[0].m_b) S(m_arr[1].m_a) S(m_arr[1].m_b) S(m_arr[2].m_a) \
        S(m_arr[2].m_b) S(m_flag) S(m_small) S(m_rgchName) S(m_d) S(m_tail) S(m_wide) S(m_last)
#define F_RemoteStorageEnumerateUserSubscribedFilesResult(S) \
    S(m_eResult) S(m_nResultsReturned) S(m_nTotalResultCount) S(m_rgPublishedFileId) S(m_rgRTimeSubscribed)

#define OFF(f) (offsetof(W, f) != offsetof(M, f)) |
#define OFFSETS(T)                                     \
    static int offsets_differ_##T(void) {              \
        typedef T##_w W;                               \
        typedef T##_m M;                               \
        return F_##T(OFF) 0;                           \
    }
OFFSETS(UserStatsReceived)
OFFSETS(SteamAPICallCompleted)
OFFSETS(LeaderboardScoreUploaded)
OFFSETS(LeaderboardEntry)
OFFSETS(SteamPartyBeaconLocation)
OFFSETS(Hfa)
OFFSETS(Outer)
OFFSETS(RemoteStorageEnumerateUserSubscribedFilesResult)

static void test_layouts(sb_table *t) {
    ROUNDTRIP(UserStatsReceived, F_UserStatsReceived);
    ROUNDTRIP(SteamAPICallCompleted, F_SteamAPICallCompleted);
    ROUNDTRIP(LeaderboardScoreUploaded, F_LeaderboardScoreUploaded);
    ROUNDTRIP(LeaderboardEntry, F_LeaderboardEntry);
    ROUNDTRIP(SteamPartyBeaconLocation, F_SteamPartyBeaconLocation);
    ROUNDTRIP(Hfa, F_Hfa);
    ROUNDTRIP(Outer, F_Outer);
    ROUNDTRIP(RemoteStorageEnumerateUserSubscribedFilesResult, F_RemoteStorageEnumerateUserSubscribedFilesResult);
    sb_struct *ip = sb_struct_by_name(t, "SteamIPAddress_t");
    CHECK(ip && ip->size8 == sizeof(SteamIPAddress_t) && ip->size4 == sizeof(SteamIPAddress_t) && !ip->differs,
          "SteamIPAddress_t (Pack 1) is the same on both sides");
    CHECK(sb_callback(t, 1101) == sb_struct_by_name(t, "UserStatsReceived_t"), "callback 1101 is UserStatsReceived_t");
    CHECK(sb_callback(t, 703) == sb_struct_by_name(t, "SteamAPICallCompleted_t"), "callback 703");
    CHECK(sb_callback(t, 4242) == NULL, "no callback 4242");
}

// ---- the "Mac library": arm64 functions with Valve's Mac layouts ---------------------------------------------------
static struct {
    void *self;
    const char *name;
    float fl;
    double d;
    bool flag;
} got_float;
static float t_float(void *self, const char *name, float fl, double d, bool flag) {
    got_float.self = self, got_float.name = name, got_float.fl = fl, got_float.d = d, got_float.flag = flag;
    return fl * 2.0f + (float)d;
}

static struct {
    void *self;
    uint64_t a, e, i;
    uint32_t b, f;
    uint8_t c;
    int16_t d;
    bool g;
    float h;
    uint16_t j;
    int8_t k;
    int32_t l;
} got_many;
static uint64_t t_many(void *self, uint64_t a, uint32_t b, uint8_t c, int16_t d, uint64_t e, uint32_t f, bool g,
                       float h, uint64_t i, uint16_t j, int8_t k, int32_t l) {
    got_many.self = self, got_many.a = a, got_many.b = b, got_many.c = c, got_many.d = d, got_many.e = e;
    got_many.f = f, got_many.g = g, got_many.h = h, got_many.i = i, got_many.j = j, got_many.k = k, got_many.l = l;
    return a + e + i;
}

static SteamPartyBeaconLocation_m got_beacon;
static int32_t got_beacon_x;
static bool t_beacon(void *self, SteamPartyBeaconLocation_m loc, int32_t x) {
    (void)self;
    got_beacon = loc, got_beacon_x = x;
    return true;
}

static SteamIPAddress_t t_ip(void *self, uint32_t n) {
    (void)self;
    return (SteamIPAddress_t){0x1122334455667788ll * n, -(int64_t)n, 6};
}

static int32_t got_entry_score_before;
static bool t_entry(void *self, uint64_t entries, int32_t index, LeaderboardEntry_m *e, int32_t *details, int32_t max) {
    (void)self, (void)max;
    got_entry_score_before = e->m_nScore;
    e->m_steamIDUser.m_SteamID = 0x0110000100000042ull;
    e->m_nGlobalRank = index + 1, e->m_nScore = 9000, e->m_cDetails = 1, e->m_hUGC = entries ^ 0xffff;
    details[0] = 77;
    return true;
}

static Hfa_m t_hfa(void *self, Hfa_m v, float scale) {
    (void)self;
    return (Hfa_m){v.x * scale, v.y * scale};
}

static int32_t t_s8(int8_t v, uint8_t e, uint64_t id) { return v * 1000 + e + (int32_t)(id >> 40); }

static void *got_cb1 = (void *)1, *got_cb2 = (void *)1;
static void t_other_cb(void *self, void *cb1, void *cb2) {
    (void)self;
    got_cb1 = cb1, got_cb2 = cb2;
}

typedef void (*hook_t)(int32_t, const char *);
static hook_t got_hook;
static void set_hook(void *self, hook_t hook) {
    (void)self;
    got_hook = hook;
    if (hook) hook(2, "careful\n");
}

static int register_calls;
static void register_callback(void *cb, int32_t id) {
    (void)cb, (void)id;
    register_calls++;
}

static uint8_t next_payload[64];
static int32_t next_id, next_cub;
static bool next_ret;
static bool get_next_callback(int32_t pipe, CallbackMsg_m *msg) {
    (void)pipe;
    if (!next_ret) return false;
    msg->m_hSteamUser = 1, msg->m_iCallback = next_id, msg->m_pubParam = (uint64_t)next_payload;
    msg->m_cubParam = next_cub;
    return true;
}

static void *got_result_buf;
static int32_t got_result_cub, got_result_expected;
static bool get_call_result(int32_t pipe, uint64_t call, void *buf, int32_t cub, int32_t expected, bool *failed) {
    (void)pipe, (void)call;
    got_result_buf = buf, got_result_cub = cub, got_result_expected = expected;
    if (expected == 1106) {
        LeaderboardScoreUploaded_m r = {1, 0xabcdef0123ull, 4321, 1, 7, 12};
        memcpy(buf, &r, (size_t)cub < sizeof r ? (size_t)cub : sizeof r);
    } else memset(buf, 0x5a, (size_t)cub);
    *failed = false;
    return true;
}

// ---- calls ---------------------------------------------------------------------------------------------------------
static sb_fn *prep(sb_table *t, const char *name, void *addr) {
    sb_fn *f = sb_find(t, name);
    char err[256] = "";
    CHECK(f, "%s is not in the table", name);
    if (!f) return NULL;
    bool ok = sb_prepare(t, f, addr, err, sizeof err);
    CHECK(ok, "%s: %s", name, err);
    return ok ? f : NULL;
}

// A float in an argument slot or xmm register: Windows leaves the upper bits undefined.
static uint64_t fbits(float v) {
    uint64_t r = 0xdeadbeef00000000ull;
    memcpy(&r, &v, 4);
    return r;
}
static uint64_t dbits(double v) {
    uint64_t r;
    memcpy(&r, &v, 8);
    return r;
}
static float bits_f(uint64_t v) {
    float f;
    memcpy(&f, &v, 4);
    return f;
}

static void test_calls(sb_table *t) {
    sb_fn *f;
    uint64_t rax, xmm0;
    // floats arrive in xmm2 and xmm3 (their slots), the bool in the first stack slot; a float returns in xmm0
    if ((f = prep(t, "t_float", (void *)t_float))) {
        const char *name = "Achievement";
        uint64_t slots[5] = {0x1000, (uint64_t)name, 0xbad, 0xbad, 0xffffff01};
        uint64_t xmm[4] = {0xbad, 0xbad, fbits(1.5f), dbits(0.25)};
        rax = xmm0 = 0;
        sb_invoke(t, f, slots, xmm, &rax, &xmm0);
        CHECK(got_float.self == (void *)0x1000 && got_float.name == name && got_float.fl == 1.5f &&
                  got_float.d == 0.25 && got_float.flag,
              "t_float got (%p, %p, %g, %g, %d)", got_float.self, (void *)got_float.name, got_float.fl, got_float.d,
              got_float.flag);
        CHECK(bits_f(xmm0) == 3.25f && (xmm0 >> 32) == 0, "t_float returned %g in xmm0", bits_f(xmm0));
    }
    // 13 arguments: Windows passes 4 in registers and 9 on the stack; Apple's arm64 8 integers in x0-x7, the float in
    // s0 and the rest packed by size on the stack. Narrow integers come with garbage above them, as from Windows.
    if ((f = prep(t, "t_many", (void *)t_many))) {
        uint64_t slots[13] = {0x2000, 0x1111111111111111ull, 0xaaaaaaaa22222222ull, 0xaaaaaaaaaaaaaa33ull,
                              0xaaaaaaaaaaaafffeull, 0x5555555555555555ull, 0xaaaaaaaa66666666ull, 0xaaaaaaaaaaaaaa01ull,
                              fbits(-7.5f), 0x9999999999999999ull, 0xaaaaaaaaaaaabeefull, 0xaaaaaaaaaaaaaa80ull,
                              0xaaaaaaaafffffff9ull};
        uint64_t xmm[4] = {0};
        sb_invoke(t, f, slots, xmm, &rax, &xmm0);
        CHECK(got_many.self == (void *)0x2000 && got_many.a == 0x1111111111111111ull && got_many.b == 0x22222222u &&
                  got_many.c == 0x33 && got_many.d == -2 && got_many.e == 0x5555555555555555ull &&
                  got_many.f == 0x66666666u && got_many.g && got_many.h == -7.5f &&
                  got_many.i == 0x9999999999999999ull && got_many.j == 0xbeef && got_many.k == -128 && got_many.l == -7,
              "t_many got a=%llx b=%x c=%x d=%d e=%llx f=%x g=%d h=%g i=%llx j=%x k=%d l=%d",
              (unsigned long long)got_many.a, got_many.b, got_many.c, got_many.d, (unsigned long long)got_many.e,
              got_many.f, got_many.g, got_many.h, (unsigned long long)got_many.i, got_many.j, got_many.k, got_many.l);
        CHECK(rax == 0x1111111111111111ull + 0x5555555555555555ull + 0x9999999999999999ull, "t_many returned %llx",
              (unsigned long long)rax);
    }
    // a 16-byte struct by value: Windows passes a pointer to its copy; the Mac function gets the 12-byte Mac layout
    if ((f = prep(t, "t_beacon", (void *)t_beacon))) {
        SteamPartyBeaconLocation_w loc;
        memset(&loc, 0xcc, sizeof loc);
        loc.m_eType = 3, loc.m_ulLocationID = 0x0123456789abcdefull;
        uint64_t slots[3] = {0x3000, (uint64_t)&loc, 0xaaaaaaaa00000063ull};
        sb_invoke(t, f, slots, (uint64_t[4]){0}, &rax, &xmm0);
        CHECK(got_beacon.m_eType == 3 && got_beacon.m_ulLocationID == 0x0123456789abcdefull && got_beacon_x == 99,
              "t_beacon got type %d location %llx x %d", got_beacon.m_eType,
              (unsigned long long)got_beacon.m_ulLocationID, got_beacon_x);
        CHECK(rax == 1, "t_beacon returned %llx", (unsigned long long)rax);
    }
    // a 20-byte struct return: Windows passes the result's address first and gets it back in rax
    if ((f = prep(t, "t_ip", (void *)t_ip))) {
        SteamIPAddress_t ip;
        memset(&ip, 0xcc, sizeof ip);
        uint64_t slots[3] = {(uint64_t)&ip, 0x4000, 0xaaaaaaaa00000002ull};
        sb_invoke(t, f, slots, (uint64_t[4]){0}, &rax, &xmm0);
        CHECK(rax == (uint64_t)&ip, "t_ip returned %llx, not the result's address", (unsigned long long)rax);
        CHECK(ip.m_ip0 == 0x1122334455667788ll * 2 && ip.m_ip1 == -2 && ip.m_eType == 6, "t_ip wrote %llx %lld %d",
              (unsigned long long)ip.m_ip0, (long long)ip.m_ip1, ip.m_eType);
    }
    // out LeaderboardEntry_t: the Mac function writes a zeroed Mac-layout copy, the game gets the Windows layout
    if ((f = prep(t, "t_entry", (void *)t_entry))) {
        LeaderboardEntry_w e;
        int32_t details[2] = {0};
        memset(&e, 0xcc, sizeof e);
        uint64_t slots[6] = {0x5000, 0x10000, 4, (uint64_t)&e, (uint64_t)details, 2};
        sb_invoke(t, f, slots, (uint64_t[4]){0}, &rax, &xmm0);
        CHECK(got_entry_score_before == 0, "an out struct reaches the Mac function zeroed, not repacked");
        CHECK(e.m_steamIDUser.m_SteamID == 0x0110000100000042ull && e.m_nGlobalRank == 5 && e.m_nScore == 9000 &&
                  e.m_cDetails == 1 && e.m_hUGC == (0x10000 ^ 0xffff) && details[0] == 77 && rax == 1,
              "t_entry: the game got rank %d score %d details %d ugc %llx", e.m_nGlobalRank, e.m_nScore, e.m_cDetails,
              (unsigned long long)e.m_hUGC);
    }
    // an 8-byte struct of floats: in an integer slot and rax on Windows, in s0/s1 (an HFA) on the Mac
    if ((f = prep(t, "t_hfa", (void *)t_hfa))) {
        Hfa_w v = {1.5f, -2.0f};
        uint64_t slots[3] = {0x6000, 0, 0xbad};
        memcpy(&slots[1], &v, 8);
        uint64_t xmm[4] = {0xbad, 0xbad, fbits(4.0f), 0};
        sb_invoke(t, f, slots, xmm, &rax, &xmm0);
        Hfa_w r;
        memcpy(&r, &rax, 8);
        CHECK(r.x == 6.0f && r.y == -8.0f, "t_hfa returned (%g, %g) in rax", r.x, r.y);
    }
    // sign extension of a negative sbyte; a byte enum; CSteamID passed as its 64 bits
    if ((f = prep(t, "t_s8", (void *)t_s8))) {
        uint64_t slots[3] = {0x12345678abcdeffdull, 0xffffffffffffff07ull, 0x0110000100000000ull};
        sb_invoke(t, f, slots, (uint64_t[4]){0}, &rax, &xmm0);
        CHECK((int32_t)rax == -3000 + 7 + 0x011000, "t_s8 returned %d", (int32_t)rax);
    }
    // a function pointer from the game can't run as Mac code: NULL, unless it is a message hook
    if ((f = prep(t, "t_other_cb", (void *)t_other_cb))) {
        uint64_t slots[3] = {0x7000, 0x140001000, 0};
        nlogs = 0;
        sb_invoke(t, f, slots, (uint64_t[4]){0}, &rax, &xmm0);
        CHECK(got_cb1 == NULL && got_cb2 == NULL, "t_other_cb got %p %p", got_cb1, got_cb2);
        CHECK(nlogs == 1 && strstr(last_log, "passing NULL"), "t_other_cb logged: %s", last_log);
    }
    if ((f = prep(t, "SteamAPI_ISteamUtils_SetWarningMessageHook", (void *)set_hook))) {
        uint64_t slots[2] = {0x8000, 0x140002000};
        sb_invoke(t, f, slots, (uint64_t[4]){0}, &rax, &xmm0);
        CHECK(got_hook && (uint64_t)got_hook != 0x140002000, "the warning hook became the bridge's own");
        CHECK(!strcmp(last_log, "steam: message (2): careful"), "the hook logged: %s", last_log);
        slots[1] = 0;
        sb_invoke(t, f, slots, (uint64_t[4]){0}, &rax, &xmm0);
        CHECK(got_hook == NULL, "removing the hook passes NULL");
    }
    // the game's own C++ callback objects are not handed to Steam
    if ((f = prep(t, "SteamAPI_RegisterCallback", (void *)register_callback))) {
        uint64_t slots[2] = {0x9000, 1101};
        nlogs = 0;
        sb_invoke(t, f, slots, (uint64_t[4]){0}, &rax, &xmm0);
        sb_invoke(t, f, slots, (uint64_t[4]){0}, &rax, &xmm0);
        CHECK(register_calls == 0 && nlogs == 1, "SteamAPI_RegisterCallback: %d calls, %d logs", register_calls, nlogs);
    }
    CHECK(!sb_find(t, "t_refused") && sb_refused(t, "t_refused") && strstr(sb_refused(t, "t_refused"), "callback object"),
          "t_refused is refused: %s", sb_refused(t, "t_refused") ? sb_refused(t, "t_refused") : "(not listed)");
    CHECK(!sb_find(t, "t_array") && sb_refused(t, "t_array"), "t_array is refused");
    CHECK(!sb_find(t, "SteamEncryptedAppTicket_Other") && !sb_refused(t, "SteamEncryptedAppTicket_Other"),
          "functions of other libraries are not in the table");
}

// Steamworks.NET's manual dispatch: GetNextCallback, and for a finished API call GetAPICallResult into a buffer of the
// size SteamAPICallCompleted_t announces.
static void test_dispatch(sb_table *t) {
    sb_fn *next = prep(t, "SteamAPI_ManualDispatch_GetNextCallback", (void *)get_next_callback);
    sb_fn *result = prep(t, "SteamAPI_ManualDispatch_GetAPICallResult", (void *)get_call_result);
    if (!next || !result) return;
    uint64_t rax, xmm0, xmm[4] = {0};
    CallbackMsg_w msg;

    // a callback whose layouts differ reaches the game in the Windows layout, with the Windows size
    UserStatsReceived_m stats = {0x777, 1, {0x0110000100000042ull}};
    memcpy(next_payload, &stats, sizeof stats);
    next_id = 1101, next_cub = sizeof stats, next_ret = true;
    memset(&msg, 0, sizeof msg);
    sb_invoke(t, next, (uint64_t[]){5, (uint64_t)&msg}, xmm, &rax, &xmm0);
    UserStatsReceived_w *w = (UserStatsReceived_w *)msg.m_pubParam;
    CHECK(rax == 1 && msg.m_iCallback == 1101 && msg.m_cubParam == (int32_t)sizeof(UserStatsReceived_w) &&
              (uint8_t *)w != next_payload,
          "UserStatsReceived_t: the game got %d bytes", msg.m_cubParam);
    CHECK(w->m_nGameID == 0x777 && w->m_eResult == 1 && w->m_steamIDUser.m_SteamID == 0x0110000100000042ull,
          "UserStatsReceived_t in the Windows layout");

    // an API call's result: SteamAPICallCompleted_t announces the Windows size, the Mac call gets a Mac buffer
    SteamAPICallCompleted_m done = {0x1234, 1106, sizeof(LeaderboardScoreUploaded_m)};
    memcpy(next_payload, &done, sizeof done);
    next_id = 703, next_cub = sizeof done;
    sb_invoke(t, next, (uint64_t[]){5, (uint64_t)&msg}, xmm, &rax, &xmm0);
    SteamAPICallCompleted_w *c = (SteamAPICallCompleted_w *)msg.m_pubParam;
    CHECK(c->m_hAsyncCall == 0x1234 && c->m_iCallback == 1106 && c->m_cubParam == sizeof(LeaderboardScoreUploaded_w),
          "SteamAPICallCompleted_t announces %u bytes", c->m_cubParam);
    CHECK(((SteamAPICallCompleted_m *)next_payload)->m_cubParam == sizeof(LeaderboardScoreUploaded_m),
          "Steam's own copy is not changed");
    LeaderboardScoreUploaded_w up;
    bool failed = true;
    memset(&up, 0xcc, sizeof up);
    sb_invoke(t, result, (uint64_t[]){5, 0x1234, (uint64_t)&up, c->m_cubParam, 1106, (uint64_t)&failed}, xmm, &rax,
              &xmm0);
    CHECK(got_result_buf != &up && got_result_cub == (int32_t)sizeof(LeaderboardScoreUploaded_m),
          "the Mac call got a buffer of %d bytes", got_result_cub);
    CHECK(rax == 1 && !failed && up.m_bSuccess == 1 && up.m_hSteamLeaderboard == 0xabcdef0123ull &&
              up.m_nScore == 4321 && up.m_bScoreChanged == 1 && up.m_nGlobalRankNew == 7 &&
              up.m_nGlobalRankPrevious == 12,
          "LeaderboardScoreUploaded_t in the Windows layout");

    // a game buffer too small for the Windows layout gets what fits, and a log line
    nlogs = 0;
    memset(&up, 0xcc, sizeof up);
    sb_invoke(t, result, (uint64_t[]){5, 0x1234, (uint64_t)&up, 20, 1106, (uint64_t)&failed}, xmm, &rax, &xmm0);
    CHECK(nlogs == 1 && strstr(last_log, "has 20 bytes") && up.m_nScore == 4321 &&
              ((uint8_t *)&up)[20] == 0xcc,
          "a short buffer: %s", last_log);

    // callbacks and results the table doesn't change pass through untouched
    uint8_t raw[16];
    sb_invoke(t, result, (uint64_t[]){5, 0x99, (uint64_t)raw, sizeof raw, 4242, (uint64_t)&failed}, xmm, &rax, &xmm0);
    CHECK(got_result_buf == raw && got_result_cub == 16 && raw[0] == 0x5a, "an unknown result is passed through");
    next_id = 4242, next_cub = 8;
    sb_invoke(t, next, (uint64_t[]){5, (uint64_t)&msg}, xmm, &rax, &xmm0);
    CHECK((uint8_t *)msg.m_pubParam == next_payload && msg.m_cubParam == 8, "an unknown callback is passed through");
    SteamAPICallCompleted_m same = {0x55, 4242, 16};
    memcpy(next_payload, &same, sizeof same);
    next_id = 703, next_cub = sizeof same;
    sb_invoke(t, next, (uint64_t[]){5, (uint64_t)&msg}, xmm, &rax, &xmm0);
    CHECK((uint8_t *)msg.m_pubParam == next_payload, "a result with one layout is announced unchanged");

    // a callback shorter than its Mac layout: passed on, with one log line
    next_id = 1101, next_cub = 8, nlogs = 0;
    sb_invoke(t, next, (uint64_t[]){5, (uint64_t)&msg}, xmm, &rax, &xmm0);
    CHECK((uint8_t *)msg.m_pubParam == next_payload && msg.m_cubParam == 8 && nlogs == 1 && strstr(last_log, "8 bytes"),
          "a short callback: %s", last_log);

    // no callback: the game's message is left alone
    next_ret = false;
    memset(&msg, 0xcc, sizeof msg);
    sb_invoke(t, next, (uint64_t[]){5, (uint64_t)&msg}, xmm, &rax, &xmm0);
    CHECK(rax == 0 && msg.m_iCallback == (int32_t)0xcccccccc, "no callback");
}

static void test_parse(void) {
    char err[200] = "";
    char *bad = strdup("something else\n");
    CHECK(!sb_parse(bad, err, sizeof err) && strstr(err, "not a Steam interop table"), "a wrong header: %s", err);
    char *unknown = strdup("gameport-steam-interop 1\nsource x\nfn f v S7\n");
    CHECK(!sb_parse(unknown, err, sizeof err) && strstr(err, "line 3"), "an unknown struct: %s", err);
    char *outside = strdup("gameport-steam-interop 1\nstruct 0 A 8 8 4 - 4:4:8\nfn f v S0\n");
    CHECK(!sb_parse(outside, err, sizeof err) && strstr(err, "line 2"), "a copy outside the struct: %s", err);
    char *none = strdup("gameport-steam-interop 1\nnofn f why\n");
    CHECK(!sb_parse(none, err, sizeof err) && strstr(err, "no Steam functions"), "no functions: %s", err);
    char *later = strdup("gameport-steam-interop 1\n# a comment\nsomething a later format adds\nfn f u8 p\n");
    sb_table *t = sb_parse(later, err, sizeof err);
    CHECK(t && sb_function_count(t) == 1 && sb_find(t, "f"), "unknown lines are skipped: %s", err);
}

int main(int argc, char **argv) {
    if (argc != 2) {
        fprintf(stderr, "usage: %s <gameport_steam.txt>\n", argv[0]);
        return 2;
    }
    sb_log = capture;
    char err[256] = "";
    sb_table *t = sb_load(argv[1], err, sizeof err);
    if (!t) {
        printf("FAIL can't load %s: %s\n", argv[1], err);
        return 1;
    }
    CHECK(!strcmp(sb_source(t), "steam_interop_fixture"), "source %s", sb_source(t));
    test_layouts(t);
    test_calls(t);
    test_dispatch(t);
    sb_trace = 1;  // PEHOST_TRACE_STEAM=1: each call and its result are logged
    nlogs = 0;
    next_id = 1101, next_cub = sizeof(UserStatsReceived_m), next_ret = true;
    CallbackMsg_w msg;
    uint64_t rax, xmm0;
    sb_invoke(t, sb_find(t, "SteamAPI_ManualDispatch_GetNextCallback"), (uint64_t[]){5, (uint64_t)&msg},
              (uint64_t[4]){0}, &rax, &xmm0);
    CHECK(nlogs == 3 && !strcmp(last_log, "steam: <- SteamAPI_ManualDispatch_GetNextCallback = 0x1"), "traced: %d, %s",
          nlogs, last_log);
    sb_trace = 0;
    test_parse();
    printf("%d checks, %d failed\n", checks, failures);
    return failures != 0;
}
