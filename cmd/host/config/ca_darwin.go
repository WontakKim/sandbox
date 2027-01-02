package config

/*
#cgo LDFLAGS: -framework Security -framework CoreFoundation
#include <Security/Security.h>

static SecCertificateRef certificateAt(CFArrayRef a, CFIndex i) {
 return (SecCertificateRef)CFArrayGetValueAtIndex(a, i);
}

// A PEM root cannot convey per-host, application, usage or error exceptions.
static int trustResult(CFArrayRef a, CFIndex i) {
 CFDictionaryRef rule = CFArrayGetValueAtIndex(a, i);
 if (!rule || CFGetTypeID(rule) != CFDictionaryGetTypeID()) return -1;
 CFNumberRef result = CFDictionaryGetValue(rule, kSecTrustSettingsResult);
 SecPolicyRef policy = (SecPolicyRef)CFDictionaryGetValue(rule, kSecTrustSettingsPolicy);
 if (CFDictionaryGetCount(rule) != !!result + !!policy) return -1;
 if (policy) {
  SecPolicyRef tls = SecPolicyCreateSSL(true, NULL);
  if (!tls) return -1;
  Boolean allowed = CFEqual(policy, tls);
  CFRelease(tls);
  if (!allowed) return -1;
 }
 if (!result) return 0;
 int n;
 if (CFGetTypeID(result) != CFNumberGetTypeID() || !CFNumberGetValue(result, kCFNumberIntType, &n) || n <= 0) return -1;
 return n;
}
*/
import "C"

import (
	"bytes"
	"crypto/x509"
	"encoding/pem"
	"errors"
	"fmt"
	"maps"
	"slices"
	"unsafe"
)

type trustRule struct {
	result     int
	restricted bool
}

type authority struct {
	der   []byte
	rules []trustRule
}

type (
	trustDomain      = C.SecTrustSettingsDomain
	trustCertificate = C.SecCertificateRef
	trustArray       = C.CFArrayRef
	trustStatus      = C.OSStatus
)

type trustStore struct {
	copyCertificates func(trustDomain, *trustArray) trustStatus
	copySettings     func(trustCertificate, trustDomain, *trustArray) trustStatus
}

func (store trustStore) readAuthorities(admin bool) ([]authority, error) {
	domain := trustDomain(C.kSecTrustSettingsDomainUser)
	if admin {
		domain = C.kSecTrustSettingsDomainAdmin
	}
	var certs trustArray
	status := store.copyCertificates(domain, &certs)
	if status == C.errSecNoTrustSettings {
		return nil, nil
	}
	if status != 0 || certs == 0 {
		return nil, fmt.Errorf("cannot list macOS trust settings (status %d)", status)
	}
	defer C.CFRelease(C.CFTypeRef(certs))
	var roots []authority
	for i := C.CFIndex(0); i < C.CFArrayGetCount(certs); i++ {
		cert := C.certificateAt(certs, i)
		var settings trustArray
		if status := store.copySettings(cert, domain, &settings); status != 0 || settings == 0 {
			return nil, fmt.Errorf("cannot read macOS trust settings (status %d)", status)
		}
		var root authority
		for j := C.CFIndex(0); j < C.CFArrayGetCount(settings); j++ {
			result := int(C.trustResult(settings, j))
			root.rules = append(root.rules, trustRule{result, result < 0})
		}
		C.CFRelease(C.CFTypeRef(settings))
		data := C.SecCertificateCopyData(cert)
		if data == 0 {
			return nil, errors.New("cannot read macOS certificate")
		}
		root.der = C.GoBytes(unsafe.Pointer(C.CFDataGetBytePtr(data)), C.int(C.CFDataGetLength(data)))
		C.CFRelease(C.CFTypeRef(data))
		roots = append(roots, root)
	}
	return roots, nil
}

func bundle(roots []authority) ([]byte, error) {
	denied := map[string]bool{}
	for _, root := range roots {
		cert, err := x509.ParseCertificate(root.der)
		if err != nil {
			return nil, errors.New("invalid macOS certificate")
		}
		if !cert.IsCA || !bytes.Equal(cert.RawIssuer, cert.RawSubject) || cert.KeyUsage != 0 && cert.KeyUsage&x509.KeyUsageCertSign == 0 {
			continue
		}
		if len(cert.ExtKeyUsage)+len(cert.UnknownExtKeyUsage) > 0 && !slices.Contains(cert.ExtKeyUsage, x509.ExtKeyUsageServerAuth) {
			continue
		}
		key := string(root.der)
		// Empty settings and omitted results imply TrustRoot. Any veto wins across domains.
		denied[key] = denied[key] || slices.ContainsFunc(root.rules, func(r trustRule) bool {
			return r.restricted || r.result != 0 && r.result != C.kSecTrustSettingsResultTrustRoot
		})
	}
	var out bytes.Buffer
	for _, der := range slices.Sorted(maps.Keys(denied)) {
		if !denied[der] {
			if err := pem.Encode(&out, &pem.Block{Type: "CERTIFICATE", Bytes: []byte(der)}); err != nil {
				return nil, err
			}
		}
	}
	return out.Bytes(), nil
}

func (c *Plan) HostCAs() ([]byte, error) {
	store := trustStore{
		copyCertificates: func(domain trustDomain, certs *trustArray) trustStatus {
			return C.SecTrustSettingsCopyCertificates(domain, certs)
		},
		copySettings: func(cert trustCertificate, domain trustDomain, settings *trustArray) trustStatus {
			return C.SecTrustSettingsCopyTrustSettings(cert, domain, settings)
		},
	}
	return c.hostCAs(store.readAuthorities)
}

func (c *Plan) hostCAs(read func(bool) ([]authority, error)) ([]byte, error) {
	if !c.TrustHostCAs {
		return nil, nil
	}
	if err := c.Recheck(); err != nil {
		return nil, err
	}
	user, err := read(false)
	if err != nil {
		return nil, err
	}
	admin, err := read(true)
	if err != nil {
		return nil, err
	}
	return bundle(append(user, admin...))
}
