import Foundation
import Security

// Empty settings and a missing result both imply TrustRoot. PEM cannot carry exceptions.
private func permitsTLSRoot(_ rule: [String: Any]) -> Bool {
    rule.allSatisfy { key, value in
        switch key {
        case kSecTrustSettingsResult:
            return CFGetTypeID(value as CFTypeRef) == CFNumberGetTypeID()
                && value as? UInt32 == SecTrustSettingsResult.trustRoot.rawValue
        case kSecTrustSettingsPolicy:
            return CFEqual(value as CFTypeRef, SecPolicyCreateSSL(true, nil))
        default:
            return false
        }
    }
}

private func isTLSAuthority(_ certificate: SecCertificate) throws -> Bool {
    guard let issuer = SecCertificateCopyNormalizedIssuerSequence(certificate),
          let subject = SecCertificateCopyNormalizedSubjectSequence(certificate),
          CFEqual(issuer, subject) else { return false }
    let keys = [kSecOIDBasicConstraints, kSecOIDKeyUsage, kSecOIDExtendedKeyUsage] as CFArray
    guard let values = SecCertificateCopyValues(certificate, keys, nil) as? [String: [String: Any]] else {
        throw BuildError("could not read macOS certificate extensions")
    }
    let value = kSecPropertyKeyValue as String
    // Basic Constraints exposes separate text flags for Critical and CA. Match only the raw CA label.
    guard let constraints = values[kSecOIDBasicConstraints as String]?[value] as? [[String: Any]],
          constraints.contains(where: {
              $0[kSecPropertyKeyLabel as String] as? String == "Certificate Authority" && $0[value] as? String == "Yes"
          }),
          let usage = values[kSecOIDKeyUsage as String]?[value] as? NSNumber,
          usage.uint32Value == 0 || SecKeyUsage(rawValue: usage.uint32Value).contains(.keyCertSign) else {
        return false
    }
    guard let extended = values[kSecOIDExtendedKeyUsage as String] else { return true }
    // Security returns EKUs as OID content octets, not strings (id-kp-serverAuth, 1.3.6.1.5.5.7.3.1).
    let serverAuth = Data([0x2b, 6, 1, 5, 5, 7, 3, 1])
    return (extended[value] as? [Data])?.contains(serverAuth) == true
}

package func hostCABundle() throws -> Data {
    try hostCABundle(copyCertificates: SecTrustSettingsCopyCertificates, copySettings: SecTrustSettingsCopyTrustSettings)
}

func hostCABundle(
    copyCertificates: (SecTrustSettingsDomain, UnsafeMutablePointer<CFArray?>?) -> OSStatus,
    copySettings: (SecCertificate, SecTrustSettingsDomain, UnsafeMutablePointer<CFArray?>) -> OSStatus
) throws -> Data {
    var roots = [Data: Bool]()
    for domain in [SecTrustSettingsDomain.user, .admin] {
        var certificates: CFArray?
        let status = copyCertificates(domain, &certificates)
        if status == errSecNoTrustSettings { continue }
        guard status == errSecSuccess, let certificates = certificates as? [SecCertificate] else {
            throw BuildError("could not list macOS trust settings (status \(status))")
        }
        for certificate in certificates {
            var settings: CFArray?
            let status = copySettings(certificate, domain, &settings)
            guard status == errSecSuccess, let rules = settings as? [[String: Any]] else {
                throw BuildError("could not read macOS trust settings (status \(status))")
            }
            guard try isTLSAuthority(certificate) else { continue }
            let der = SecCertificateCopyData(certificate) as Data
            // A restriction in either domain vetoes export, even if the other grants full trust.
            roots[der] = roots[der, default: true] && rules.allSatisfy(permitsTLSRoot)
        }
    }
    var bundle = Data()
    for (der, allowed) in roots.sorted(by: { $0.key.lexicographicallyPrecedes($1.key) }) where allowed {
        let base64 = der.base64EncodedString(options: [.lineLength64Characters, .endLineWithLineFeed])
        bundle.append(contentsOf: "-----BEGIN CERTIFICATE-----\n\(base64)\n-----END CERTIFICATE-----\n".utf8)
    }
    return bundle
}
