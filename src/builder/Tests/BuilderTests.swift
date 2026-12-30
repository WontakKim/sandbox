import ContainerResource
import ContainerizationArchive
import ContainerizationOCI
import Foundation
import Synchronization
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

    let amd64 = Platform(arch: "amd64", os: "linux")
    var other = changed
    other.platform = amd64
    try verifyShim(reference: image.reference, manifests: [official, other])
    try verifyShim(reference: image.reference, manifests: [other, official])
    var mislabeled = official
    mislabeled.platform = amd64
    #expect(throws: BuildError.self) { try verifyShim(reference: image.reference, manifests: [changed, mislabeled]) }
}

@Test func appleBuildUsesCheckedContextAndLocalOCIExport() throws {
    let context = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try FileManager.default.createDirectory(at: context, withIntermediateDirectories: false)
    defer { try? FileManager.default.removeItem(at: context) }
    let recipe = Data("FROM sbx/ubuntu:latest\n# checked \(UUID().uuidString)\n".utf8)
    try recipe.write(to: context.appendingPathComponent("Containerfile"))
    let stage = "sbx/codex:" + String(repeating: "b", count: 32)
    let buildID = UUID().uuidString
    let request = try BuildRequest(stage: stage, contextPath: context.path, input: .nullDevice)
    let build = try request.configuration(buildID: buildID)
    #expect(build.buildID == buildID)
    #expect(build.contextDir == context.path)
    #expect(build.dockerfile == recipe)
    #expect(build.dockerignore == nil)
    #expect(build.tags == ["docker.io/" + stage])
    #expect(build.platforms == [Platform(arch: "arm64", os: "linux", variant: "v8")])
    #expect(!build.pull)
    let outputs = try build.exports.map { try $0.stringValue }
    #expect(outputs == ["type=oci"])
    #expect(build.cacheIn.isEmpty && build.cacheOut.isEmpty)
    #expect(build.ssh.isEmpty)
}

@Test func downloadSecretsAreOnlyForOrdinaryAgentStages() throws {
    let context = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try FileManager.default.createDirectory(at: context, withIntermediateDirectories: false)
    defer { try? FileManager.default.removeItem(at: context) }
    try Data("FROM sbx/ubuntu:latest\n".utf8).write(to: context.appendingPathComponent("Containerfile"))
    let bundle = Data("first\nsecond\n".utf8)
    let suffix = String(repeating: "a", count: 32)
    func secrets(_ stage: String, _ input: Data) throws -> [String: Data] {
        let pipe = Pipe()
        try pipe.fileHandleForWriting.write(contentsOf: input)
        try pipe.fileHandleForWriting.close()
        let request = try BuildRequest(stage: stage, contextPath: context.path, input: pipe.fileHandleForReading)
        let build = try request.configuration(buildID: UUID().uuidString)
        #expect(build.buildArgs.isEmpty && build.labels.isEmpty)
        return build.secrets
    }
    for name in ["claude", "codex", "pi"] {
        let stage = "sbx/\(name):\(suffix)"
        #expect(try secrets(stage, bundle) == ["sbx-download-ca": bundle])
        #expect(try secrets(stage, Data()).isEmpty)
    }
    let key = String(repeating: "b", count: 64)
    for stage in ["sbx/ubuntu:\(suffix)", "sbx/codex-java:\(suffix)", "sbx/sbx-trust:\(suffix)",
                  "sbx/sbx-trust:\(key)-\(suffix)", "sbx/codex:\(key)-\(suffix)",
                  "sbx/pi-dev:\(suffix)", "sbx/pi:latest", "sbx/pi:\(key)-\(suffix)"] {
        #expect(throws: BuildError.self) { try secrets(stage, bundle) }
        #expect(try secrets(stage, Data()).isEmpty)
    }
}

private func readAcknowledgement(
    _ reader: FileHandle, timeout: TimeInterval, whileReading: () throws -> Void = {}
) throws {
    let result = Mutex<Result<Void, Error>?>(nil)
    let read = DispatchWorkItem {
        let reply = Result { try waitForNetwork(reader, timeout: timeout) }
        result.withLock { $0 = reply }
    }
    let deadline = DispatchTime.now() + timeout + 2
    DispatchQueue.global().async(execute: read)
    try whileReading()
    try #require(read.wait(timeout: deadline) == .success, "waitForNetwork did not return")
    let reply = result.withLock { $0 }
    try #require(reply).get()
}

@Test func networkRequiresExactBoundedAcknowledgement() throws {
    let pipe = Pipe()
    let reader = pipe.fileHandleForReading
    let writer = pipe.fileHandleForWriting
    try writer.write(contentsOf: Data("READY\n".utf8))
    try readAcknowledgement(reader, timeout: 0.1)
    try writer.write(contentsOf: Data("READY!".utf8))
    let malformed = try #require(throws: BuildError.self) { try readAcknowledgement(reader, timeout: 0.1) }
    #expect(!malformed.description.contains("timed out"))

    try writer.write(contentsOf: Data("RE".utf8))
    let start = ContinuousClock.now
    let timeout = try #require(throws: BuildError.self) { try readAcknowledgement(reader, timeout: 0.1) }
    #expect(start.duration(to: .now) >= .milliseconds(90))
    #expect(timeout.description.contains("timed out"))

    try writer.close()
    let eof = try #require(throws: BuildError.self) { try readAcknowledgement(reader, timeout: 0.1) }
    #expect(!eof.description.contains("timed out"))
}

@Test func networkAcceptsSplitAcknowledgement() throws {
    let pipe = Pipe()
    let reader = pipe.fileHandleForReading
    let writer = pipe.fileHandleForWriting
    try writer.write(contentsOf: Data("RE".utf8))
    var input = pollfd(fd: reader.fileDescriptor, events: Int16(POLLIN), revents: 0)
    try readAcknowledgement(reader, timeout: 5) {
        // Only the builder reads this pipe. Wait for it to consume the prefix before sending the rest.
        let deadline = ContinuousClock.now + .seconds(3)
        while poll(&input, 1, 0) == 1 && .now < deadline {
            Thread.sleep(forTimeInterval: 0.001)
        }
        try #require(poll(&input, 1, 0) == 0)
        try writer.write(contentsOf: Data("ADY\n".utf8))
    }
    #expect(poll(&input, 1, 0) == 0)
    try writer.close()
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
    snapshot.configuration.labels["sbx.builder"] = "other"
    #expect(throws: (any Error).self) { try verifyBuilder(snapshot, expected: config, status: .running) }
    snapshot.configuration.labels = [:]
    #expect(throws: (any Error).self) { try verifyBuilder(snapshot, expected: config, status: .running) }
    snapshot.configuration = config
    snapshot.configuration.ssh = true
    #expect(throws: (any Error).self) { try verifyBuilder(snapshot, expected: config, status: .running) }
}
