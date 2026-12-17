// The small DLLs: ADVAPI32 (event tracing, time zones), ole32, SHELL32, USER32, WS2_32, WinRT, bcrypt, dbghelp,
// IPHLPAPI. OLEAUT32 (COM interop only) stays on traps.
#include "pehost.h"

#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>

// ---- ADVAPI32 ------------------------------------------------------------------------------------------------------
WIN("ADVAPI32.dll", ULONG, EventRegister, const void *guid, void *cb, void *ctx, uint64_t *handle) {
    (void)guid, (void)cb, (void)ctx;
    if (handle) *handle = 1;
    return ERROR_SUCCESS;
}
WIN("ADVAPI32.dll", ULONG, EventUnregister, uint64_t handle) { (void)handle; return ERROR_SUCCESS; }
WIN("ADVAPI32.dll", ULONG, EventSetInformation, uint64_t h, int cls, void *info, ULONG len) {
    (void)h, (void)cls, (void)info, (void)len;
    return ERROR_SUCCESS;
}
WIN("ADVAPI32.dll", ULONG, EventWrite, uint64_t h, const void *desc, ULONG n, void *data) {
    (void)h, (void)desc, (void)n, (void)data;
    return ERROR_SUCCESS;
}
WIN("ADVAPI32.dll", ULONG, EventWriteTransfer, uint64_t h, const void *desc, const void *act, const void *rel, ULONG n,
    void *data) {
    (void)h, (void)desc, (void)act, (void)rel, (void)n, (void)data;
    return ERROR_SUCCESS;
}
WIN("ADVAPI32.dll", ULONG, EventWriteEx, uint64_t h, const void *desc, uint64_t filter, ULONG flags, const void *act,
    const void *rel, ULONG n, void *data) {
    (void)h, (void)desc, (void)filter, (void)flags, (void)act, (void)rel, (void)n, (void)data;
    return ERROR_SUCCESS;
}
WIN("ADVAPI32.dll", ULONG, EventWriteString, uint64_t h, BYTE level, uint64_t kw, LPCWSTR s) {
    (void)h, (void)level, (void)kw, (void)s;
    return ERROR_SUCCESS;
}
WIN("ADVAPI32.dll", ULONG, EventActivityIdControl, ULONG code, void *id) { (void)code, (void)id; return ERROR_SUCCESS; }
WIN("ADVAPI32.dll", ULONG, EnumerateTraceGuidsEx, int cls, void *in, ULONG inlen, void *out, ULONG outlen,
    ULONG *ret) {
    (void)cls, (void)in, (void)inlen, (void)out, (void)outlen;
    if (ret) *ret = 0;
    return ERROR_NOT_SUPPORTED;
}

WIN("ADVAPI32.dll", DWORD, EnumDynamicTimeZoneInformation, DWORD index, uint8_t *dtzi) {
    if (index) return 259;  // ERROR_NO_MORE_ITEMS
    const ph_export *e = ph_find_export("KERNEL32.dll", "GetDynamicTimeZoneInformation", 0);
    ((DWORD WINAPI (*)(uint8_t *))e->host)(dtzi);
    return ERROR_SUCCESS;
}
WIN("ADVAPI32.dll", DWORD, GetDynamicTimeZoneInformationEffectiveYears, const void *dtzi, DWORD *first, DWORD *last) {
    (void)dtzi, (void)first, (void)last;
    return ERROR_FILE_NOT_FOUND;
}

// ---- ole32 ---------------------------------------------------------------------------------------------------------
WIN("ole32.dll", HRESULT, CoInitializeEx, void *reserved, DWORD model) { (void)reserved, (void)model; return 0; }
WIN("ole32.dll", void, CoUninitialize, void) {}
WIN("ole32.dll", void *, CoTaskMemAlloc, SIZE_T n) { return malloc(n ? n : 1); }
WIN("ole32.dll", void, CoTaskMemFree, void *p) { free(p); }
WIN("ole32.dll", HRESULT, CoGetApartmentType, int *type, int *qualifier) {
    *type = 1, *qualifier = 0;  // APTTYPE_MTA
    return 0;
}
WIN("ole32.dll", HRESULT, CoCreateFreeThreadedMarshaler, void *outer, void **out) {
    (void)outer;
    *out = NULL;
    return E_NOTIMPL;
}

// ---- SHELL32: known folders ----------------------------------------------------------------------------------------
// The test programs set PEHOST_HOME, a scratch home with Windows' layout. A converted game gets the folders a Mac Mono
// build of it would use (Mono's Environment.GetFolderPath), so it writes the same files whichever way it was converted:
// AppData -> ~/.config, LocalAppData (and LocalLow) -> ~/.local/share, Documents and the profile -> ~, ProgramData ->
// /usr/share. Windows always has these folders, so they are created when missing.
static const struct { const char *windows, *mac; } MAC_FOLDERS[] = {
    {"AppData/Roaming", ".config"}, {"AppData/Local", ".local/share"}, {"AppData/LocalLow", ".local/share"},
    {"Documents", "."}, {".", "."}, {"ProgramData", "/usr/share"},
};

static WCHAR *folder(const char *sub) {
    char path[PATH_MAX];
    const char *scratch = getenv("PEHOST_HOME");
    if (scratch && *scratch) {
        snprintf(path, sizeof path, "%s/%s", scratch, sub);
    } else {
        const char *mac = sub, *home = getenv("HOME");
        home = home && *home ? home : "/tmp";
        for (size_t i = 0; i < sizeof MAC_FOLDERS / sizeof *MAC_FOLDERS; i++)
            if (!strcmp(sub, MAC_FOLDERS[i].windows)) mac = MAC_FOLDERS[i].mac;
        if (mac[0] == '/') snprintf(path, sizeof path, "%s", mac);
        else if (!strcmp(mac, ".")) snprintf(path, sizeof path, "%s", home);
        else snprintf(path, sizeof path, "%s/%s", home, mac);
    }
    char tmp[PATH_MAX];
    snprintf(tmp, sizeof tmp, "%s", path);
    for (char *p = tmp + 1; *p; p++)
        if (*p == '/') { *p = 0; mkdir(tmp, 0755); *p = '/'; }
    mkdir(tmp, 0755);
    return ph_mac_to_win_path(path);
}

typedef struct { uint32_t a; uint16_t b, c; uint8_t d[8]; } GUID;
static bool guid_is(const GUID *g, uint32_t a, uint16_t b, uint16_t c) { return g->a == a && g->b == b && g->c == c; }

WIN("SHELL32.dll", HRESULT, SHGetKnownFolderPath, const GUID *id, DWORD flags, HANDLE token, WCHAR **out) {
    (void)flags, (void)token;
    const char *sub = NULL;
    if (guid_is(id, 0x3EB685DB, 0x65F9, 0x4CF6)) sub = "AppData/Roaming";          // RoamingAppData
    else if (guid_is(id, 0xF1B32785, 0x6FBA, 0x4FCF)) sub = "AppData/Local";       // LocalAppData
    else if (guid_is(id, 0xA520A1A4, 0x1780, 0x4FF6)) sub = "AppData/LocalLow";    // LocalAppDataLow
    else if (guid_is(id, 0xFDD39AD0, 0x238F, 0x46AF)) sub = "Documents";           // Documents
    else if (guid_is(id, 0x5E6C858F, 0x0E22, 0x4760)) sub = ".";                   // Profile
    else if (guid_is(id, 0x62AB5D82, 0xFDC1, 0x4DC3)) sub = "ProgramData";         // ProgramData
    if (!sub) {
        ph_log("SHGetKnownFolderPath: unknown folder {%08X-%04X-%04X}", id->a, id->b, id->c);
        *out = NULL;
        return E_FAIL;
    }
    *out = folder(sub);
    return 0;
}

WIN("SHELL32.dll", HRESULT, SHGetFolderPathW, void *hwnd, int csidl, HANDLE token, DWORD flags, WCHAR *path) {
    (void)hwnd, (void)token, (void)flags;
    const char *sub = NULL;
    switch (csidl & 0xff) {
    case 0x05: sub = "Documents"; break;
    case 0x1a: sub = "AppData/Roaming"; break;
    case 0x1c: sub = "AppData/Local"; break;
    case 0x23: sub = "ProgramData"; break;
    case 0x28: sub = "."; break;
    }
    if (!sub) { ph_log("SHGetFolderPathW: CSIDL 0x%x not supported", csidl); return E_FAIL; }
    WCHAR *w = folder(sub);
    ph_copy_wstr_out(w, path, 260);
    free(w);
    return 0;
}

// ---- USER32 --------------------------------------------------------------------------------------------------------
WIN("USER32.dll", int, MessageBoxA, void *hwnd, const char *text, const char *caption, UINT type) {
    (void)hwnd, (void)type;
    ph_log("MessageBox: %s: %s", caption ? caption : "", text ? text : "");
    return 1;  // IDOK
}

// ---- WS2_32 (by ordinal) -------------------------------------------------------------------------------------------
static __thread int ws_error;
WIN_ORD("WS2_32.dll", 115, int, WSAStartup, WORD version, uint8_t *data) {
    memset(data, 0, 408);
    WORD high = 0x0202;
    memcpy(data, &version, 2);
    memcpy(data + 2, &high, 2);
    return 0;
}
WIN_ORD("WS2_32.dll", 116, int, WSACleanup, void) { return 0; }
WIN_ORD("WS2_32.dll", 111, int, WSAGetLastError, void) { return ws_error; }

// ---- WinRT (desktop games do not use it) ---------------------------------------------------------------------------
WIN("api-ms-win-core-winrt-l1-1-0.dll", HRESULT, RoGetActivationFactory, void *cls, const void *iid, void **out) {
    (void)cls, (void)iid;
    *out = NULL;
    return E_NOTIMPL;
}
WIN("api-ms-win-core-winrt-error-l1-1-0.dll", HRESULT, RoSetErrorReportingFlags, UINT flags) { (void)flags; return 0; }
WIN("api-ms-win-core-winrt-error-l1-1-0.dll", HRESULT, GetRestrictedErrorInfo, void **out) {
    *out = NULL;
    return 1;  // S_FALSE
}
// HSTRING: our own layout. A reference string lives in the caller's 24-byte HSTRING_HEADER; others are malloc'd.
typedef struct { uint32_t flags, length; const WCHAR *chars; uint64_t pad; } hstring;
#define HSTRING_REFERENCE 1
#define WINRT_STR "api-ms-win-core-winrt-string-l1-1-0.dll"
WIN(WINRT_STR, HRESULT, WindowsCreateStringReference, const WCHAR *s, uint32_t len, hstring *header, hstring **out) {
    if (!header || !out) return (HRESULT)0x80070057;  // E_INVALIDARG
    if (!len) { *out = NULL; return 0; }
    header->flags = HSTRING_REFERENCE, header->length = len, header->chars = s, header->pad = 0;
    *out = header;
    return 0;
}
WIN(WINRT_STR, HRESULT, WindowsCreateString, const WCHAR *s, uint32_t len, hstring **out) {
    if (!len) { *out = NULL; return 0; }
    hstring *h = malloc(sizeof *h + (len + 1) * 2);
    WCHAR *copy = (WCHAR *)(h + 1);
    memcpy(copy, s, len * 2);
    copy[len] = 0;
    h->flags = 0, h->length = len, h->chars = copy;
    *out = h;
    return 0;
}
WIN(WINRT_STR, const WCHAR *, WindowsGetStringRawBuffer, hstring *h, uint32_t *len) {
    static const WCHAR empty[1] = {0};
    if (len) *len = h ? h->length : 0;
    return h ? h->chars : empty;
}
WIN(WINRT_STR, HRESULT, WindowsDeleteString, hstring *h) {
    if (h && !(h->flags & HSTRING_REFERENCE)) free(h);
    return 0;
}
WIN(WINRT_STR, HRESULT, WindowsDuplicateString, hstring *h, hstring **out) {
    if (!h) { *out = NULL; return 0; }
    return w_WindowsCreateString(h->chars, h->length, out);
}

WIN("api-ms-win-core-winrt-robuffer-l1-1-0.dll", HRESULT, RoGetBufferMarshaler, void **out) {
    *out = NULL;
    return E_NOTIMPL;
}

// ---- bcrypt, dbghelp, IPHLPAPI -------------------------------------------------------------------------------------
WIN("bcrypt.dll", LONG, BCryptGenRandom, void *alg, uint8_t *buf, ULONG n, ULONG flags) {
    (void)alg, (void)flags;
    arc4random_buf(buf, n);
    return 0;
}
WIN("dbghelp.dll", BOOL, SymInitialize, HANDLE proc, const char *path, BOOL invade) {
    (void)proc, (void)path, (void)invade;
    return TRUE;
}
WIN("dbghelp.dll", BOOL, SymFromAddr, HANDLE proc, uint64_t addr, uint64_t *disp, void *sym) {
    (void)proc, (void)addr, (void)disp, (void)sym;
    return FALSE;
}
WIN("IPHLPAPI.DLL", DWORD, GetIfEntry, void *row) { (void)row; return ERROR_NOT_SUPPORTED; }
WIN("IPHLPAPI.DLL", ULONG, GetAdaptersAddresses, ULONG family, ULONG flags, void *r, void *addrs, ULONG *size) {
    (void)family, (void)flags, (void)r, (void)addrs, (void)size;
    return 232;  // ERROR_NO_DATA
}
WIN("IPHLPAPI.DLL", DWORD, GetNetworkParams, void *info, ULONG *size) {
    (void)info, (void)size;
    return ERROR_NOT_SUPPORTED;
}

#if PH_NATIVE
#include "bridges/other_dlls.inc"  // generated by tools/gen_bridges.py
#endif
