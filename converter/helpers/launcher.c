// gameport-launcher: the main executable of a converted app with built-in videos. It runs Unity's Mac player
// (Contents/MacOS/<GamePorterPlayerExecutable from Info.plist>) in its own process, with the same arguments.
//
// Why: Unity 6000.0's Mac player can't open a game's built-in videos (unityvfs://) when the app's path contains a
// space, and Unity takes the path it was started from as its data path. So when the app's real path has any
// character other than A-Z a-z 0-9 / . _ -, the player is started through a symbolic link with a plain path:
//   <link folder>/<hash of the app's path>/<app name>.app -> the app
// The link folder is $GAMEPORTER_LINK_DIR, else "gameport" in this user's temporary folder. The link is made again
// at every start. GAMEPORTER_START_THROUGH_LINK=1 uses the link for any path (the converter's test start does, so
// every conversion tests it). If the link can't be made, the player starts directly.
//
// Build: zsh converter/helpers/build_launcher.sh
#include <CoreFoundation/CoreFoundation.h>
#include <errno.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static const char *PLAYER_KEY = "GamePorterPlayerExecutable";

static int plain_char(char c) {
    return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '/' || c == '.' ||
           c == '_' || c == '-';
}

static int plain(const char *s) {
    for (; *s; s++)
        if (!plain_char(*s)) return 0;
    return 1;
}

static int make_dirs(const char *path) {  // mkdir -p, private to this user
    char buf[PATH_MAX];
    if (snprintf(buf, sizeof buf, "%s", path) >= (int)sizeof buf) return -1;
    for (char *p = buf + 1; *p; p++) {
        if (*p != '/') continue;
        *p = 0;
        if (mkdir(buf, 0700) != 0 && errno != EEXIST) return -1;
        *p = '/';
    }
    return (mkdir(buf, 0700) != 0 && errno != EEXIST) ? -1 : 0;
}

// The app's real path (symbolic links resolved) into app; 0 on success.
static int app_path(char *app) {
    char exe[PATH_MAX];
    uint32_t size = sizeof exe;
    if (_NSGetExecutablePath(exe, &size) != 0 || !realpath(exe, app)) return -1;
    char *macos = strstr(app, "/Contents/MacOS/");
    for (char *next = macos; next; next = strstr(next + 1, "/Contents/MacOS/")) macos = next;
    if (!macos) return -1;
    *macos = 0;
    return 0;
}

// The player's file name from the app's Info.plist into name; 0 on success.
static int player_name(const char *app, char *name, size_t size) {
    int ok = -1;
    CFURLRef url = CFURLCreateFromFileSystemRepresentation(NULL, (const UInt8 *)app, (CFIndex)strlen(app), true);
    CFBundleRef bundle = url ? CFBundleCreate(NULL, url) : NULL;
    CFStringRef key = CFStringCreateWithCString(NULL, PLAYER_KEY, kCFStringEncodingUTF8);
    CFTypeRef value = bundle ? CFBundleGetValueForInfoDictionaryKey(bundle, key) : NULL;
    if (value && CFGetTypeID(value) == CFStringGetTypeID() &&
        CFStringGetFileSystemRepresentation((CFStringRef)value, name, (CFIndex)size) && name[0] &&
        !strchr(name, '/') && strcmp(name, ".") && strcmp(name, ".."))
        ok = 0;
    if (key) CFRelease(key);
    if (bundle) CFRelease(bundle);
    if (url) CFRelease(url);
    return ok;
}

// A link with a plain path to app, into link; 0 on success.
static int make_link(const char *app, char *link) {
    char root[PATH_MAX], dir[PATH_MAX], tmp[PATH_MAX], name[NAME_MAX + 1];
    const char *env = getenv("GAMEPORTER_LINK_DIR");
    if (env && *env) {
        if (snprintf(root, sizeof root, "%s", env) >= (int)sizeof root) return -1;
    } else {
        char temp[PATH_MAX];
        size_t n = confstr(_CS_DARWIN_USER_TEMP_DIR, temp, sizeof temp);
        if (n == 0 || n > sizeof temp) return -1;
        if (snprintf(root, sizeof root, "%s%sgameport", temp, temp[strlen(temp) - 1] == '/' ? "" : "/") >=
            (int)sizeof root)
            return -1;
    }
    uint64_t hash = 1469598103934665603ULL;  // FNV-1a of the app's path: one link per app copy
    for (const char *p = app; *p; p++) hash = (hash ^ (unsigned char)*p) * 1099511628211ULL;
    const char *base = strrchr(app, '/') ? strrchr(app, '/') + 1 : app;
    snprintf(name, sizeof name, "%s", base);
    for (char *p = name; *p; p++)
        if (!plain_char(*p) || *p == '/') *p = '-';
    if (snprintf(dir, sizeof dir, "%s/%016llx", root, (unsigned long long)hash) >= (int)sizeof dir ||
        snprintf(link, PATH_MAX, "%s/%s", dir, name) >= PATH_MAX ||
        snprintf(tmp, sizeof tmp, "%s/.link-%d", dir, (int)getpid()) >= (int)sizeof tmp)
        return -1;
    if (!plain(link) || make_dirs(dir) != 0) return -1;
    unlink(tmp);
    if (symlink(app, tmp) != 0) return -1;
    if (rename(tmp, link) != 0) {  // replaces an older link in one step
        unlink(tmp);
        return -1;
    }
    return 0;
}

int main(int argc, char *argv[]) {
    (void)argc;
    char app[PATH_MAX], name[NAME_MAX + 1], link[PATH_MAX], player[PATH_MAX];
    if (app_path(app) != 0) {
        fprintf(stderr, "gameport-launcher: can't find the app this launcher is in\n");
        return 127;
    }
    if (player_name(app, name, sizeof name) != 0) {
        fprintf(stderr, "gameport-launcher: %s/Contents/Info.plist has no %s\n", app, PLAYER_KEY);
        return 127;
    }
    const char *force = getenv("GAMEPORTER_START_THROUGH_LINK");
    if ((!plain(app) || (force && !strcmp(force, "1"))) && make_link(app, link) == 0 &&
        snprintf(player, sizeof player, "%s/Contents/MacOS/%s", link, name) < (int)sizeof player) {
        argv[0] = player;
        execv(player, argv);
        fprintf(stderr, "gameport-launcher: starting through %s failed (%s); starting directly\n", link,
                strerror(errno));
    }
    if (snprintf(player, sizeof player, "%s/Contents/MacOS/%s", app, name) >= (int)sizeof player) return 127;
    argv[0] = player;
    execv(player, argv);
    fprintf(stderr, "gameport-launcher: can't start %s (%s)\n", player, strerror(errno));
    return 127;
}
