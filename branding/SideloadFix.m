// SideloadFix: при установке с бесплатного Apple ID у приложения нет App Group,
// и Telegram не может открыть свою общую папку. Подменяем пустой ответ системы
// на папку внутри Documents приложения.
#import <Foundation/Foundation.h>
#import <objc/runtime.h>

static NSURL *(*orig_containerURL)(id, SEL, NSString *);

static NSURL *fixed_containerURL(id self, SEL _cmd, NSString *groupId) {
    NSURL *url = orig_containerURL ? orig_containerURL(self, _cmd, groupId) : nil;
    if (url) {
        return url;
    }
    NSURL *docs = [[[NSFileManager defaultManager] URLsForDirectory:NSDocumentDirectory
                                                           inDomains:NSUserDomainMask] lastObject];
    NSURL *fallback = [[docs URLByAppendingPathComponent:@"AppGroup"]
                       URLByAppendingPathComponent:groupId ?: @"default"];
    [[NSFileManager defaultManager] createDirectoryAtURL:fallback
                             withIntermediateDirectories:YES attributes:nil error:nil];
    return fallback;
}

__attribute__((constructor)) static void SideloadFixInit(void) {
    Method m = class_getInstanceMethod([NSFileManager class],
                                       @selector(containerURLForSecurityApplicationGroupIdentifier:));
    if (m) {
        orig_containerURL = (NSURL *(*)(id, SEL, NSString *))method_setImplementation(m, (IMP)fixed_containerURL);
    }
}
