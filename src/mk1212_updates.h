#import <Foundation/Foundation.h>

// Keep the release metadata separate from all game and Workshop state.
static NSString *const MKLatestAPI = @"https://api.github.com/repos/ausxen/MK1212_macOS/releases/latest";
static NSString *const MKReleases = @"https://github.com/ausxen/MK1212_macOS/releases";
static NSString *const MKInstaller = @"MK1212-Mac-Launcher.dmg";

static NSString *MKVersion(id value) {
    if (![value isKindOfClass:NSString.class] || [value length] > 32) return nil;
    NSString *version = value;
    if ([version hasPrefix:@"v"] || [version hasPrefix:@"V"]) version = [version substringFromIndex:1];
    NSArray *parts = [version componentsSeparatedByString:@"."];
    if (parts.count != 3) return nil;
    NSCharacterSet *invalid = [[NSCharacterSet characterSetWithCharactersInString:@"0123456789"] invertedSet];
    for (NSString *part in parts) {
        if (!part.length || part.length > 9 || [part rangeOfCharacterFromSet:invalid].location != NSNotFound)
            return nil;
    }
    return version;
}

// Nil means the response cannot establish a trustworthy version comparison.
// Construct URLs from fixed origins and a validated tag, never from a remote URL field.
static NSDictionary *MKReleaseInfo(NSData *data, NSInteger status, NSString *installed) {
    NSString *current = MKVersion(installed);
    if (!current || status != 200 || !data.length) return nil;
    NSDictionary *json = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    if (![json isKindOfClass:NSDictionary.class] || ![json[@"draft"] isEqual:@NO] ||
        ![json[@"prerelease"] isEqual:@NO]) return nil;
    NSString *tag = json[@"tag_name"];
    NSString *latest = MKVersion(tag);
    if (!latest) return nil;
    NSMutableDictionary *result = [@{@"current": current, @"latest": latest} mutableCopy];
    if ([latest compare:current options:NSNumericSearch] != NSOrderedDescending) return result;
    result[@"url"] = [NSString stringWithFormat:@"%@/tag/%@", MKReleases, tag];
    NSArray *assets = json[@"assets"];
    if ([assets isKindOfClass:NSArray.class]) {
        for (NSDictionary *asset in assets) {
            if ([asset isKindOfClass:NSDictionary.class] && [asset[@"name"] isEqual:MKInstaller] &&
                [asset[@"state"] isEqual:@"uploaded"]) {
                result[@"url"] = [NSString stringWithFormat:@"%@/download/%@/%@", MKReleases, tag, MKInstaller];
                result[@"download"] = @YES;
                break;
            }
        }
    }
    return result;
}
