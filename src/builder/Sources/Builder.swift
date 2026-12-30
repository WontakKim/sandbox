import ContainerResource
import ContainerizationArchive
import ContainerizationOCI
import Foundation

let platform = Platform(arch: "arm64", os: "linux", variant: "v8")

struct BuildError: Error, CustomStringConvertible {
    let description: String
    init(_ message: String) { description = message }
}

let shim = "ghcr.io/apple/container-builder-shim/builder:0.13.3"
let shimManifest = "sha256:c5a0326044fd6b9d8b1f4223e95200490b00f4b268afe32182a87f38826f0234"

func verifyShim(reference: String, manifests: [Descriptor]) throws {
    guard reference == shim, manifests.filter({ $0.platform == platform }).map(\.digest) == [shimManifest] else {
        throw BuildError("expected \(shim) with ARM64 manifest \(shimManifest)")
    }
}

func verifyBuilder(_ snapshot: ContainerSnapshot, expected: ContainerConfiguration, status: RuntimeStatus) throws {
    let encoder = JSONEncoder()
    encoder.outputFormatting = .sortedKeys
    guard snapshot.status == status, snapshot.networks.isEmpty,
          try encoder.encode(snapshot.configuration) == encoder.encode(expected) else {
        throw BuildError("builder \(expected.id) is not the expected isolated \(status) VM")
    }
}

func downloadSecrets(from input: FileHandle, stage: String) throws -> [String: Data] {
    guard let bundle = try input.readToEnd(), !bundle.isEmpty else { return [:] }
    guard stage.wholeMatch(of: #/sbx/(claude|codex|pi):[a-f0-9]{32}/#) != nil else {
        throw BuildError("unexpected download CA bundle for this stage")
    }
    return ["sbx-download-ca": bundle]
}

func waitForNetwork(_ output: FileHandle, timeout: TimeInterval) throws {
    let deadline = ProcessInfo.processInfo.systemUptime + timeout
    let ready = Data("READY\n".utf8)
    var response = Data()
    var descriptor = pollfd(fd: output.fileDescriptor, events: Int16(POLLIN), revents: 0)
    while response != ready {
        let remaining = deadline - ProcessInfo.processInfo.systemUptime
        guard remaining > 0, poll(&descriptor, 1, Int32(remaining * 1000)) == 1 else {
            throw BuildError("timed out waiting for sbx-network READY")
        }
        let bytes = output.availableData
        response.append(bytes)
        guard !bytes.isEmpty, ready.starts(with: response) else {
            throw BuildError("expected READY from sbx-network")
        }
    }
}

// Apple's loader imports every reference in index.json, not just the requested tag.
func verifyExport(_ archive: URL, stage: String) throws {
    let reader = try ArchiveReader(file: archive)
    var found = false
    for (entry, _) in reader.makeStreamingIterator() {
        guard let path = entry.path, entry.hardlink == nil,
              entry.fileType == .regular || entry.fileType == .directory else {
            throw BuildError("unexpected OCI archive entry")
        }
        if path == "index.json", !found, entry.fileType == .regular, let size = entry.size, size < 1 << 20 {
            found = true
        } else if path != "oci-layout" && path != "blobs" && !(path.hasPrefix("blobs/") && !path.contains("..")) {
            throw BuildError("unexpected OCI archive path")
        }
    }
    try reader.throwIfStreamFailed()
    guard found else { throw BuildError("missing OCI index") }
    let (_, data) = try ArchiveReader(file: archive).extractFile(path: "index.json")
    let index = try JSONDecoder().decode(Index.self, from: data)
    guard index.manifests.count == 1,
          index.manifests[0].annotations?["com.apple.containerization.image.name"] == stage else {
        throw BuildError("expected a single OCI export for \(stage)")
    }
}

func builderConfiguration(
    id: String, token: String, created: Int, image: ImageDescription, environment: [String]
) -> ContainerConfiguration {
    let process = ProcessConfiguration(
        executable: "/usr/local/bin/container-builder-shim", arguments: ["--vsock", "--enable-qemu"],
        environment: environment
    )
    var config = ContainerConfiguration(id: id, image: image, process: process)
    config.creationDate = Date(timeIntervalSince1970: TimeInterval(created))
    config.labels = ["sbx.builder": token]
    config.platform = platform
    config.resources.cpus = 2
    config.resources.memoryInBytes = 2 << 30
    config.networks = []
    config.dns = .init(nameservers: ["192.168.127.1"])
    config.capAdd = ["ALL"]
    config.mounts = [.init(type: .tmpfs, source: "", destination: "/run", options: [])]
    return config
}
