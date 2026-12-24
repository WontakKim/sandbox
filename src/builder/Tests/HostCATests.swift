import Foundation
import Security
import Testing
@testable import SandboxBuilder

// Public test certificates generated offline with disposable keys.
private let root = """
-----BEGIN CERTIFICATE-----
MIIBMjCB2KADAgECAgEqMAoGCCqGSM49BAMCMA8xDTALBgNVBAMMBHJvb3QwIBcN
MjYxMjI0MTc1MzE5WhgPMjEwOTAyMTIxNzUzMTlaMA8xDTALBgNVBAMMBHJvb3Qw
WTATBgcqhkjOPQIBBggqhkjOPQMBBwNCAARhGg0dcUrznZ/eruzqq8irAbFLrCKq
SwxbVSJJFMy3CYGGc5SfNpe3PXSzREtc8vllZBj+S5iWBqF09Nv2H+GPoyMwITAP
BgNVHRMBAf8EBTADAQH/MA4GA1UdDwEB/wQEAwIBBjAKBggqhkjOPQQDAgNJADBG
AiEAwvtdi7SBZ3WCmjbtENMikuKnev6jTxSPHFNXJbXJemICIQDLixBF8LDRbQVB
twH6Vw/SZlNn0kgYNNN9xaf2p7v0RA==
-----END CERTIFICATE-----

"""

private let intermediate = """
-----BEGIN CERTIFICATE-----
MIIBNzCB36ADAgECAgECMAoGCCqGSM49BAMCMBExDzANBgNVBAMMBmlzc3VlcjAg
Fw0yNjEyMjQxODAzMzJaGA8yMTA5MDIxMjE4MDMzMlowFzEVMBMGA1UEAwwMaW50
ZXJtZWRpYXRlMFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEv9n7CLBMp2eoZ4I1
oEu5zM7CefTDP6MXJl7CE1wybQo1hbs5C/NB71WUlwdOH32pwZ/fXKKV/cBVU5Wy
ewDNPKMgMB4wDwYDVR0TAQH/BAUwAwEB/zALBgNVHQ8EBAMCAgQwCgYIKoZIzj0E
AwIDRwAwRAIgeT0WkTbQC1jQzACp2etbzlZWcbdx8qwmp00YP9L+yv4CIBftGp7w
oBcq9rRI5CKLFMEx8LVWnJ+GgZ1Jf2/kdHop
-----END CERTIFICATE-----
"""

private let leaf = """
-----BEGIN CERTIFICATE-----
MIIBKTCB0aADAgECAgEqMAoGCCqGSM49BAMCMBUxEzARBgNVBAMMCmVuZC1lbnRp
dHkwIBcNMjYxMjI0MTc1NTA5WhgPMjEwOTAyMTIxNzU1MDlaMBUxEzARBgNVBAMM
CmVuZC1lbnRpdHkwWTATBgcqhkjOPQIBBggqhkjOPQMBBwNCAATXNZz3mopIgkyp
uPADnwiiI0QiI0kcqLsPZFSWKwo313JpGIfDzNkv6FLznzOe8uS/YNs3kHSXEVab
0/RBov9BoxAwDjAMBgNVHRMBAf8EAjAAMAoGCCqGSM49BAMCA0cAMEQCIHGdKEAV
TSJ1g5CJ8laLB/bzxeiEkWfdmRHN+MSmQfvZAiB2Zv7zWspE9jrE4l7lzUA8s7IW
5J5JSJr/exHToL2iVg==
-----END CERTIFICATE-----
"""

private let nonSigningCA = """
-----BEGIN CERTIFICATE-----
MIIBLzCB1qADAgECAgEqMAoGCCqGSM49BAMCMBExDzANBgNVBAMMBm5vU2lnbjAg
Fw0yNjEyMjQxNzUzMTlaGA8yMTA5MDIxMjE3NTMxOVowETEPMA0GA1UEAwwGbm9T
aWduMFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEwjaB5v/9N4p6/lFrMgNCfEFo
atcKU3zwO0DTTHY/BUkPv2+WLTr11C/rAldQ1lNHWOE7lzaMOgz5fHrsYG5L9qMd
MBswDAYDVR0TBAUwAwEB/zALBgNVHQ8EBAMCB4AwCgYIKoZIzj0EAwIDSAAwRQIh
AMwkAxyw0g4xBbXdLClGMJ2Go5Qe6QPZNp8IE1fQPiuHAiBHzPIkd1e2kAFAA6u8
Z4eLbbsHbM53cjIBoZ4C9v+4uA==
-----END CERTIFICATE-----
"""

private let clientOnlyCA = """
-----BEGIN CERTIFICATE-----
MIIBNzCB3qADAgECAgEqMAoGCCqGSM49BAMCMBExDzANBgNVBAMMBmNsaWVudDAg
Fw0yNjEyMjQxNzUzMTlaGA8yMTA5MDIxMjE3NTMxOVowETEPMA0GA1UEAwwGY2xp
ZW50MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAESvhP10fa+Wh5tJhVyuUGsSc5
0ykDFimlaP6ceHNtk+LB4gSeCTP89AsQrDF+RwSatsIyXOgLPwOvF8JfFmi4XKMl
MCMwDAYDVR0TBAUwAwEB/zATBgNVHSUEDDAKBggrBgEFBQcDAjAKBggqhkjOPQQD
AgNIADBFAiEAn2BDduO/IuswKj4B7l0DXLVOE1uSXBgc7j6pO61dMZ8CIDJl76r+
Qi6IckQ/5Xf0ioPwj+HE2DF+zMfbvXcB85lb
-----END CERTIFICATE-----
"""

private let serverCA = """
-----BEGIN CERTIFICATE-----
MIIBNzCB3qADAgECAgEqMAoGCCqGSM49BAMCMBExDzANBgNVBAMMBnNlcnZlcjAg
Fw0yNjEyMjQxNzUzMjBaGA8yMTA5MDIxMjE3NTMyMFowETEPMA0GA1UEAwwGc2Vy
dmVyMFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEU+raGx9EjgiyoJV6hdo17xrM
ZVtiBz6rG0QhszDwmRIy650WP4c921jNDCJ8wBWHNaz5u1Lv3IOcYJShOOX2f6Ml
MCMwDAYDVR0TBAUwAwEB/zATBgNVHSUEDDAKBggrBgEFBQcDATAKBggqhkjOPQQD
AgNIADBFAiAeUZG2mRwJoVWdLwNxv+y/N/8jZBy4oliuCP9xI2CoJwIhANGG9zuL
KIFwefz4Wv+7/Wo5Bxo6xYBIiSFdtpsu4VDb
-----END CERTIFICATE-----

"""

private func certificate(_ pem: String) throws -> SecCertificate {
    let base64 = pem.split(separator: "\n").dropFirst().dropLast().joined()
    let der = try #require(Data(base64Encoded: base64))
    return try #require(SecCertificateCreateWithData(nil, der as CFData))
}

private typealias Settings = [[String: Any]]

private func bundle(_ records: (SecTrustSettingsDomain, String, Settings)...) throws -> String {
    let fixtures = try records.map { (domain: $0.0, cert: try certificate($0.1), settings: $0.2) }
    let data = try hostCABundle(copyCertificates: { domain, certificates in
        #expect(domain == .admin || domain == .user)
        certificates?.pointee = fixtures.filter { $0.domain == domain }.map(\.cert) as CFArray
        return errSecSuccess
    }, copySettings: { cert, domain, settings in
        guard let entry = fixtures.first(where: { $0.domain == domain && CFEqual($0.cert, cert) }) else {
            return errSecItemNotFound
        }
        settings.pointee = entry.settings as CFArray
        return errSecSuccess
    })
    return String(decoding: data, as: UTF8.self)
}

struct HostCATests {
    @Test func privateCommandWritesOnlyTheCompletedBundle() async throws {
        let output = Pipe()
        let writer = output.fileHandleForWriting
        let command = ["sbx-builder", "host-cas"]
        await #expect(throws: BuildError.self) {
            try await runBuilder(command + ["extra"], output: writer) {
                Issue.record("Unexpected arguments must not access trust settings")
                return Data()
            }
        }
        await #expect(throws: BuildError.self) {
            try await runBuilder(command, output: writer) { throw BuildError("trust unavailable") }
        }
        try await runBuilder(command, output: writer) { Data() }
        try await runBuilder(command, output: writer) { Data(try bundle((.admin, root, [])).utf8) }
        try writer.close()
        #expect(try output.fileHandleForReading.readToEnd() == Data(root.utf8))
    }

    @Test func implicitAndExplicitTrustRootExportOnlyPublicPEM() throws {
        #expect(try bundle((.user, root, [])) == root)
        #expect(try bundle((.admin, root, [[:]])) == root)
        let explicit = [kSecTrustSettingsResult: SecTrustSettingsResult.trustRoot.rawValue]
        #expect(try bundle((.admin, root, [explicit])) == root)
    }

    @Test func onlyUnrestrictedServerTrustCanTravelAsPEM() throws {
        let result = kSecTrustSettingsResult
        let policy = kSecTrustSettingsPolicy
        let server = SecPolicyCreateSSL(true, nil)
        #expect(try bundle((.user, root, [[policy: server]])) == root)
        let rejected: Settings = [
            [result: SecTrustSettingsResult.deny.rawValue],
            [result: SecTrustSettingsResult.unspecified.rawValue],
            [result: SecTrustSettingsResult.trustAsRoot.rawValue],
            [result: true],
            [policy: SecPolicyCreateSSL(false, nil)],
            [policy: SecPolicyCreateSSL(true, "example.org" as CFString)],
            [policy: SecPolicyCreateBasicX509()],
            [policy: server, kSecTrustSettingsPolicyString: "example.org"],
            [kSecTrustSettingsApplication: Data()],
            [kSecTrustSettingsKeyUsage: SecTrustSettingsKeyUsage.useSignCert.rawValue],
            [kSecTrustSettingsAllowedError: errSecCertificateExpired],
            ["unknown restriction": 1],
        ]
        for rule in rejected {
            #expect(try bundle((.admin, root, [rule])).isEmpty, "\(rule)")
            #expect(try bundle((.user, root, [[:], rule])).isEmpty, "\(rule)")
        }
    }

    @Test func trustRootCannotElevateAnIntermediate() throws {
        let explicit = [kSecTrustSettingsResult: SecTrustSettingsResult.trustRoot.rawValue]
        #expect(try bundle((.user, intermediate, [])).isEmpty)
        #expect(try bundle((.admin, intermediate, [explicit])).isEmpty)
    }

    @Test func trustAloneDoesNotMakeATLSAuthority() throws {
        #expect(try bundle((.admin, leaf, [])).isEmpty)
        #expect(try bundle((.admin, nonSigningCA, [])).isEmpty)
        #expect(try bundle((.admin, clientOnlyCA, [])).isEmpty)
        #expect(try bundle((.admin, serverCA, [])) == serverCA)
    }

    @Test func duplicateRootsRequireUnrestrictedTrustAcrossDomains() throws {
        let deny = [kSecTrustSettingsResult: SecTrustSettingsResult.deny.rawValue]
        let specificHost = [kSecTrustSettingsPolicyString: "example.org"]
        #expect(try bundle((.user, root, []), (.admin, root, [])) == root)
        #expect(try bundle((.user, root, [deny]), (.admin, root, [])).isEmpty)
        #expect(try bundle((.user, root, [specificHost]), (.admin, root, [])).isEmpty)
        #expect(try bundle((.user, root, []), (.admin, root, [deny])).isEmpty)
    }

    @Test func distinctRootsHaveStableOutputAcrossEnumerationOrders() throws {
        let first = try bundle((.user, root, []), (.user, serverCA, []))
        #expect(first == root + serverCA || first == serverCA + root)
        for _ in 0..<8 {
            #expect(try bundle((.user, serverCA, []), (.user, root, []), (.admin, root, [])) == first)
        }
    }

    @Test func missingSettingsForListedCertificateFailTheWholeExport() throws {
        let cert = try certificate(root)
        for status in [errSecItemNotFound, errSecInteractionNotAllowed, errSecSuccess] {
            #expect(throws: BuildError.self) {
                try hostCABundle(copyCertificates: { _, certificates in
                    certificates?.pointee = [cert] as CFArray
                    return errSecSuccess
                }, copySettings: { _, domain, settings in
                    if domain == .admin { return status }
                    settings.pointee = [] as CFArray
                    return errSecSuccess
                })
            }
        }
    }

    @Test func failedOrMissingCertificateListsAreErrors() {
        for status in [errSecInteractionNotAllowed, errSecSuccess] {
            #expect(throws: BuildError.self) {
                try hostCABundle(copyCertificates: { domain, _ in
                    domain == .user ? errSecNoTrustSettings : status
                }, copySettings: { _, _, _ in errSecItemNotFound })
            }
        }
    }

    @Test func emptyDomainsExportNothing() throws {
        let bundle = try hostCABundle(copyCertificates: { domain, certificates in
            if domain == .user { return errSecNoTrustSettings }
            #expect(domain == .admin)
            certificates?.pointee = [] as CFArray
            return errSecSuccess
        }, copySettings: { _, _, _ in
            Issue.record("No certificates were listed")
            return errSecItemNotFound
        })
        #expect(bundle.isEmpty)
    }
}
