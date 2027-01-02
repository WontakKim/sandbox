// Package trust creates in-memory Security inputs for the config tests.
package trust

/*
#cgo LDFLAGS: -framework Security -framework CoreFoundation
#include <Security/Security.h>
#define hostName CFSTR("example.org")
#define unknownKey CFSTR("unknown restriction")

static CFArrayRef certificates(const UInt8 *der, CFIndex size) {
 if (!size) return CFArrayCreate(NULL, NULL, 0, &kCFTypeArrayCallBacks);
 CFDataRef data = CFDataCreate(NULL, der, size);
 SecCertificateRef cert = SecCertificateCreateWithData(NULL, data);
 CFRelease(data);
 if (!cert) return NULL;
 const void *values[] = {cert};
 CFArrayRef list = CFArrayCreate(NULL, values, 1, &kCFTypeArrayCallBacks);
 CFRelease(cert);
 return list;
}

static void number(CFMutableDictionaryRef rule, CFStringRef key, int n) {
 CFNumberRef value = CFNumberCreate(NULL, kCFNumberIntType, &n);
 CFDictionarySetValue(rule, key, value);
 CFRelease(value);
}

static void set(CFMutableDictionaryRef rule, CFStringRef key, CFTypeRef value) {
 CFDictionarySetValue(rule, key, value);
}

static void appendRule(CFMutableArrayRef list, CFMutableDictionaryRef rule) {
 CFArrayAppendValue(list, rule);
 CFRelease(rule);
}
*/
import "C"

import "unsafe"

const (
	User                  = C.kSecTrustSettingsDomainUser
	Admin                 = C.kSecTrustSettingsDomainAdmin
	NoTrustSettings       = C.errSecNoTrustSettings
	InteractionNotAllowed = C.errSecInteractionNotAllowed
	ItemNotFound          = C.errSecItemNotFound
)

// Both copy functions transfer a retained CFArray to the caller, as Security does.
func CopyCertificates(der []byte) uintptr {
	return uintptr(C.certificates((*C.UInt8)(unsafe.Pointer(unsafe.SliceData(der))), C.CFIndex(len(der))))
}

type dictionary = C.CFMutableDictionaryRef
type Rule func(dictionary)

func CopySettings(rules ...Rule) uintptr {
	list := C.CFArrayCreateMutable(0, 0, &C.kCFTypeArrayCallBacks)
	for _, fill := range rules {
		rule := C.CFDictionaryCreateMutable(0, 0, &C.kCFTypeDictionaryKeyCallBacks, &C.kCFTypeDictionaryValueCallBacks)
		fill(rule)
		C.appendRule(list, rule)
	}
	return uintptr(list)
}

func Empty(dictionary) {}
func TrustRoot(r dictionary) {
	C.number(r, C.kSecTrustSettingsResult, C.kSecTrustSettingsResultTrustRoot)
}
func Deny(r dictionary) { C.number(r, C.kSecTrustSettingsResult, C.kSecTrustSettingsResultDeny) }
func Unspecified(r dictionary) {
	C.number(r, C.kSecTrustSettingsResult, C.kSecTrustSettingsResultUnspecified)
}
func TrustAsRoot(r dictionary) {
	C.number(r, C.kSecTrustSettingsResult, C.kSecTrustSettingsResultTrustAsRoot)
}
func BooleanResult(r dictionary) { C.set(r, C.kSecTrustSettingsResult, C.CFTypeRef(C.kCFBooleanTrue)) }

func policy(r dictionary, p C.SecPolicyRef) {
	if p == 0 {
		panic("could not create test policy")
	}
	C.set(r, C.kSecTrustSettingsPolicy, C.CFTypeRef(p))
	C.CFRelease(C.CFTypeRef(p))
}

func Server(r dictionary)      { policy(r, C.SecPolicyCreateSSL(1, 0)) }
func Client(r dictionary)      { policy(r, C.SecPolicyCreateSSL(0, 0)) }
func NamedServer(r dictionary) { policy(r, C.SecPolicyCreateSSL(1, C.hostName)) }
func BasicX509(r dictionary)   { policy(r, C.SecPolicyCreateBasicX509()) }
func PolicyString(r dictionary) {
	Server(r)
	C.set(r, C.kSecTrustSettingsPolicyString, C.CFTypeRef(C.hostName))
}

func Application(r dictionary) {
	data := C.CFDataCreate(0, nil, 0)
	C.set(r, C.kSecTrustSettingsApplication, C.CFTypeRef(data))
	C.CFRelease(C.CFTypeRef(data))
}

func KeyUsage(r dictionary) {
	C.number(r, C.kSecTrustSettingsKeyUsage, C.kSecTrustSettingsKeyUseSignCert)
}
func AllowedError(r dictionary) {
	C.number(r, C.kSecTrustSettingsAllowedError, C.errSecCertificateExpired)
}
func Unknown(r dictionary) { C.number(r, C.unknownKey, 1) }
