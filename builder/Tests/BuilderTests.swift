import ContainerResource
import ContainerizationArchive
import ContainerizationOCI
import Foundation
import Testing
@testable import SandboxBuilder

private let image = ImageDescription(
    reference: "ghcr.io/apple/container-builder-shim/builder:0.13.3",
    descriptor: Descriptor(mediaType: "application/vnd.oci.image.index.v1+json", digest: "sha256:abc", size: 123)
)

@Test func onlyPinnedARM64ShimCanReceivePrivileges() throws {
    let arm = Platform(arch: "arm64", os: "linux", variant: "v8")
    let digest = "sha256:c5a0326044fd6b9d8b1f4223e95200490b00f4b268afe32182a87f38826f0234"
    let official = Descriptor(mediaType: "application/vnd.oci.image.manifest.v1+json", digest: digest, size: 1, platform: arm)
    try verifyShim(reference: image.reference, manifests: [official])
    let changed = Descriptor(mediaType: official.mediaType, digest: "sha256:" + String(repeating: "a", count: 64),
                             size: 1, platform: arm)
    #expect(throws: BuildError.self) { try verifyShim(reference: image.reference, manifests: [changed]) }
    #expect(throws: BuildError.self) { try verifyShim(reference: image.reference, manifests: [official, changed]) }
    #expect(throws: BuildError.self) { try verifyShim(reference: "other:latest", manifests: [official]) }
}

@Test func downloadSecretsAreOnlyForOrdinaryAgentStages() throws {
    let bundle = Data("first\nsecond\n".utf8)
    let suffix = String(repeating: "a", count: 32)
    func secrets(_ name: String, _ input: Data) throws -> [String: Data] {
        let pipe = Pipe()
        try pipe.fileHandleForWriting.write(contentsOf: input)
        try pipe.fileHandleForWriting.close()
        return try downloadSecrets(from: pipe.fileHandleForReading, stage: "sbx/\(name):\(suffix)")
    }
    for name in ["claude", "codex"] {
        #expect(try secrets(name, bundle) == ["sbx-download-ca": bundle])
        #expect(try secrets(name, Data()).isEmpty)
    }
    for name in ["ubuntu", "codex-java", "sbx-trust"] {
        #expect(throws: BuildError.self) { try secrets(name, bundle) }
        #expect(try secrets(name, Data()).isEmpty)
    }
}

@Test func networkRequiresExactBoundedAcknowledgement() throws {
    let pipe = Pipe()
    let reader = pipe.fileHandleForReading
    let writer = pipe.fileHandleForWriting
    try writer.write(contentsOf: Data("READY\n".utf8))
    try waitForNetwork(reader, timeout: 0.1)
    try writer.write(contentsOf: Data("READY!".utf8))
    #expect(throws: BuildError.self) { try waitForNetwork(reader, timeout: 0.1) }
    try writer.write(contentsOf: Data("RE".utf8))
    #expect(throws: BuildError.self) { try waitForNetwork(reader, timeout: 0.1) }
    try writer.close()
    #expect(throws: BuildError.self) { try waitForNetwork(reader, timeout: 0.1) }
}

@Test func archiveMayOnlyLoadTheRequestedStage() throws {
    let stage = "docker.io/sbx/test:stage"
    let other = "docker.io/sbx/test:latest"
    func check(_ indexes: [[String]]) throws {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: url) }
        let writer = try ArchiveWriter(format: .pax, filter: .none, file: url)
        for names in indexes {
            let manifests = names.map {
                Descriptor(mediaType: image.mediaType, digest: "sha256:" + String(repeating: "a", count: 64), size: 1,
                           annotations: ["com.apple.containerization.image.name": $0])
            }
            let data = try JSONEncoder().encode(Index(manifests: manifests))
            let entry = WriteEntry()
            entry.path = "index.json"
            entry.fileType = .regular
            entry.size = Int64(data.count)
            try writer.writeEntry(entry: entry, data: data)
        }
        try writer.finishEncoding()
        try verifyExport(url, stage: stage)
    }
    try check([[stage]])
    #expect(throws: BuildError.self) { try check([[other]]) }
    #expect(throws: BuildError.self) { try check([[stage, other]]) }
    #expect(throws: BuildError.self) { try check([[stage], [other]]) }
}

@Test func isolatedBuilder() {
    let config: ContainerConfiguration = builderConfiguration(
        id: "sbx-b-test", token: "owner", created: 123, image: image, environment: ["PATH=/bin"]
    )
    #expect(config.id == "sbx-b-test")
    #expect(config.labels.values.contains("owner"))
    #expect(config.image.digest == image.digest)
    #expect(config.platform == Platform(arch: "arm64", os: "linux", variant: "v8"))
    #expect(config.networks.isEmpty)
    #expect(config.dns?.nameservers == ["192.168.127.1"])
    #expect(config.publishedPorts.isEmpty && config.publishedSockets.isEmpty)
    #expect(config.mounts.map(\.destination) == ["/run"])
    #expect(config.mounts.allSatisfy { $0.type == .tmpfs && $0.source.isEmpty })
    #expect(!config.ssh)
    #expect(config.initProcess.environment == ["PATH=/bin"])
    #expect(config.initProcess.executable == "/usr/local/bin/container-builder-shim")
    #expect(config.initProcess.arguments.contains("--vsock"))
    #expect(config.capAdd == ["ALL"])
}

@Test func cacheRequiresExactIdentityAndState() throws {
    let config = builderConfiguration(id: "sbx-b-test", token: "owner", created: 123, image: image, environment: [])
    var snapshot = ContainerSnapshot(configuration: config, status: .stopped, networks: [])
    try verifyBuilder(snapshot, expected: config, status: .stopped)
    snapshot.status = .running
    #expect(throws: (any Error).self) { try verifyBuilder(snapshot, expected: config, status: .stopped) }
    try verifyBuilder(snapshot, expected: config, status: .running)
    snapshot.configuration.labels = [:]
    #expect(throws: (any Error).self) { try verifyBuilder(snapshot, expected: config, status: .running) }
    snapshot.configuration = config
    snapshot.configuration.ssh = true
    #expect(throws: (any Error).self) { try verifyBuilder(snapshot, expected: config, status: .running) }
}
