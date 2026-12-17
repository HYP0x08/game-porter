// metalcheck: compile translated Metal shader sources with this Mac's Metal compiler, the same runtime source
// compile Unity's Metal player does. Used by gameport's shader check (converter/gameport/validate.py).
//
//   metalcheck --probe   prints {"device": "<GPU name>", "window_server": true|false}, exit 0;
//                        exit 3 when there is no Metal device
//   metalcheck <dir>     compiles every *.metal file in <dir> concurrently and prints one JSON line per file
//                        as soon as it is done: {"file": "<name>", "ok": true} or
//                        {"file": "<name>", "ok": false, "error": "<first 600 characters of the compiler log>"}
// Exit codes: 0 done (also when files fail to compile), 2 usage or unreadable folder, 3 no Metal device.
// Build: converter/helpers/build_metalcheck.sh (Command Line Tools only).
#import <CoreGraphics/CoreGraphics.h>
#import <Foundation/Foundation.h>
#import <Metal/Metal.h>
#include <stdio.h>

static id<MTLDevice> find_device(void) {
    // Command-line tools must link CoreGraphics for a default device; fall back to the device list.
    id<MTLDevice> device = MTLCreateSystemDefaultDevice();
    if (!device) device = MTLCopyAllDevices().firstObject;
    return device;
}

// One JSON object per line; lines from different threads never interleave.
static void print_line(NSDictionary *object) {
    NSData *data = [NSJSONSerialization dataWithJSONObject:object
                                                   options:NSJSONWritingWithoutEscapingSlashes
                                                     error:nil];
    flockfile(stdout);
    fwrite(data.bytes, 1, data.length, stdout);
    fputc('\n', stdout);
    fflush(stdout);
    funlockfile(stdout);
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        if (argc != 2) {
            fprintf(stderr, "usage: metalcheck --probe | metalcheck <folder with .metal files>\n");
            return 2;
        }
        id<MTLDevice> device = find_device();
        if (!device) {
            fprintf(stderr, "no Metal device found (MTLCreateSystemDefaultDevice and MTLCopyAllDevices returned none)\n");
            return 3;
        }
        if (strcmp(argv[1], "--probe") == 0) {
            // A GUI (window server) session exists when the session dictionary does; a game needs one for its window.
            CFDictionaryRef session = CGSessionCopyCurrentDictionary();
            if (session) CFRelease(session);
            print_line(@{@"device": device.name ?: @"", @"window_server": @(session != NULL)});
            return 0;
        }
        NSString *dir = [NSString stringWithUTF8String:argv[1]];
        NSError *listError = nil;
        NSArray<NSString *> *names = [[NSFileManager defaultManager] contentsOfDirectoryAtPath:dir error:&listError];
        if (!names) {
            fprintf(stderr, "cannot read %s: %s\n", argv[1], listError.localizedDescription.UTF8String);
            return 2;
        }
        NSArray<NSString *> *files = [[names filteredArrayUsingPredicate:
                                       [NSPredicate predicateWithFormat:@"SELF ENDSWITH '.metal'"]]
                                      sortedArrayUsingSelector:@selector(compare:)];
        dispatch_apply(files.count, DISPATCH_APPLY_AUTO, ^(size_t i) {
            @autoreleasepool {
                NSString *name = files[i];
                NSString *path = [dir stringByAppendingPathComponent:name];
                NSError *error = nil;
                NSString *source = [NSString stringWithContentsOfFile:path encoding:NSUTF8StringEncoding error:&error];
                id<MTLLibrary> library = nil;
                if (source) {
                    error = nil;
                    library = [device newLibraryWithSource:source options:[MTLCompileOptions new] error:&error];
                }
                if (library) {
                    print_line(@{@"file": name, @"ok": @YES});
                } else {
                    NSString *message = error.localizedDescription ?: @"unknown error";
                    if (message.length > 600) message = [message substringToIndex:600];
                    print_line(@{@"file": name, @"ok": @NO, @"error": message});
                }
            }
        });
    }
    return 0;
}
