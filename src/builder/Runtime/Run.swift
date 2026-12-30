import ContainerAPIClient
import ContainerPersistence
import ContainerResource
import ContainerizationOCI
import Foundation

let platform = Platform(arch: "arm64", os: "linux", variant: "v8")

struct Generation: Decodable {
    struct Identity: Decodable {
        let index: String
        let manifest: String
        let layers: [String]
        let command: [String]
    }

    let stage: String
    let identity: Identity

    var isManaged: Bool {
        stage.wholeMatch(of: #/sbx/(?:(?!sbx-)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?:|sbx-trust:[0-9a-f]{64}-)[0-9a-f]{32}/#) != nil
            && !identity.layers.isEmpty && !identity.command.isEmpty
            && ([identity.index, identity.manifest] + identity.layers).allSatisfy { $0.wholeMatch(of: /sha256:[0-9a-f]{64}/) != nil }
    }

    var isWorkspaceAnchor: Bool {
        isManaged && stage.wholeMatch(of: #/sbx/ubuntu:[0-9a-f]{32}/#) != nil && identity.command == ["/bin/bash"]
    }

    func matches(_ image: ImageDescription) -> Bool {
        isWorkspaceAnchor && (image.reference == stage || image.reference == "docker.io/" + stage)
            && identity.index.wholeMatch(of: /sha256:[0-9a-f]{64}/) != nil && image.digest == identity.index
    }

    func verify(_ image: ImageDescription, manifests: [Descriptor], metadata: Image) throws {
        guard matches(image), manifests.count == 1, manifests.first?.platform == platform,
              manifests.first?.digest == identity.manifest else { throw RuntimeError.generation }
        try verify(metadata)
    }

    func verify(_ metadata: Image) throws {
        guard isManaged, metadata.os == "linux", metadata.architecture == "arm64",
              metadata.rootfs.type == "layers", metadata.rootfs.diffIDs == identity.layers,
              let startup = metadata.config, startup.user == "sandbox", startup.env?.contains("HOME=/home/sandbox") == true,
              startup.cmd == identity.command, startup.entrypoint?.isEmpty != false else { throw RuntimeError.generation }
    }

    func localImage() async throws -> ImageDescription {
        let candidates = try await ClientImage.list().filter { $0.reference == stage || $0.reference == "docker.io/" + stage }
        guard candidates.count == 1, let image = candidates.first, matches(image.description) else { throw RuntimeError.generation }
        let metadata = try await image.config(for: platform)
        try await verify(image.description, manifests: image.index().manifests, metadata: metadata)
        return image.description
    }
}

func localImages(_ pins: [Generation]) async throws -> [String: ImageResource] {
    let system = try await ClientHealthCheck.loadContainerSystemConfig()
    let stages = Set(pins.map(\.stage))
    let found = try await ClientImage.get(names: Array(stages), containerSystemConfig: system)
    guard found.error.isEmpty, found.images.count == stages.count else { throw RuntimeError.generation }
    let references = stages.union(stages.map { "docker.io/" + $0 })
    func resources(_ images: [ClientImage]) async throws -> [ImageResource] {
        var rows: [ImageResource] = []
        for image in images where references.contains(image.reference) {
            guard !Utility.isInfraImage(name: image.reference, builderImage: system.build.image, initImage: system.vminit.image),
                  try await image.index().manifests.count == 1 else { throw RuntimeError.generation }
            rows.append(try await image.toImageResource(containerSystemConfig: system))
        }
        return rows
    }
    let inspected = try await resources(found.images)
    let listed = try await resources(ClientImage.list())
    return try checkedImages(pins, inspected: inspected, listed: listed)
}

func checkedImages(_ pins: [Generation], inspected: [ImageResource], listed: [ImageResource]) throws -> [String: ImageResource] {
    let encoder = JSONEncoder()
    encoder.outputFormatting = .sortedKeys
    var images = [String: ImageResource]()
    for pin in pins {
        func matches(_ row: ImageResource) -> Bool { row.name == pin.stage || row.name == "docker.io/" + pin.stage }
        let found = inspected.filter(matches)
        let candidates = listed.filter(matches)
        guard found.count == 1, let row = found.first, candidates.count == 1,
              try encoder.encode(found) == encoder.encode(candidates), row.configuration.descriptor.digest == pin.identity.index,
              row.variants.count == 1, let variant = row.variants.first, variant.digest == pin.identity.manifest,
              variant.platform == platform else { throw RuntimeError.generation }
        try pin.verify(variant.config)
        images[pin.stage] = row
    }
    guard images.count == inspected.count else { throw RuntimeError.generation }
    return images
}

struct Run: Decodable {
    let id: String
    let token: String
    let project: String

    var labels: [String: String] { ["sbx.instance": token, "sbx.project": project] }

    func validate() throws {
        guard id.wholeMatch(of: /sbx-r-[a-f0-9]{32}/) != nil,
              token.wholeMatch(of: /[a-f0-9]{64}/) != nil,
              project.wholeMatch(of: /[a-f0-9]{64}/) != nil else { throw RuntimeError.request }
    }
}

struct Launch: Decodable {
    struct Mount: Decodable {
        enum Kind: String, Decodable { case file, directory, transcripts }
        let source: String
        let destination: String
        let kind: Kind
        let writable: Bool
    }

    let workspace: String
    let mounts: [Mount]
    let ssh: Bool

    static let anchorEnvironment = ["HOME=/home/sandbox", "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"]

    func creation(run: Run, disk: Disk, image: ImageDescription,
                  system: ContainerSystemConfig) throws -> (ContainerConfiguration, ContainerCreateOptions) {
        try disk.validateSources(self)
        try run.validate()
        let process = ProcessConfiguration(
            executable: "/usr/bin/sleep", arguments: ["infinity"], environment: Self.anchorEnvironment,
            workingDirectory: "/workspace", user: .raw(userString: "sandbox"))
        var config = ContainerConfiguration(id: run.id, image: image, process: process)
        config.platform = platform
        config.labels = run.labels
        config.resources = try Parser.resources(cpus: nil, memory: nil, defaultCPUs: system.container.cpus,
                                                defaultMemory: system.container.memory)
        config.dns = .init(nameservers: ["192.168.127.1"])
        config.capAdd = ["CAP_NET_ADMIN"]
        config.readonlyPaths = try Parser.readonlyPaths(["/workspace/.sbx"])
        config.useInit = true
        config.ssh = ssh
        config.mounts = try filesystems()
        config.mounts.append(.block(format: "ext4", source: disk.path, destination: "/run/sbx-data", options: []))
        return (config, .init(autoRemove: false))
    }

    static func allowsShare(at target: String) -> Bool {
        isAbsolutePath(target) && (target.hasPrefix("/home/sandbox/") || target.hasPrefix("/mnt/")
            || ["/datasets", "/references"].contains(target))
    }

    func verify(run: Run, listed: ContainerSnapshot?, inspected: ContainerSnapshot?) throws {
        if listed == nil && inspected == nil { return }
        let encoder = JSONEncoder()
        encoder.outputFormatting = .sortedKeys
        guard let listed, let inspected, listed.id == run.id, inspected.status == listed.status, inspected.networks.isEmpty,
              try encoder.encode(listed.configuration) == encoder.encode(inspected.configuration) else {
            throw RuntimeError.inventory
        }
        let config = inspected.configuration
        guard config.ssh == ssh, config.dns?.domain == nil, config.dns?.options == [], config.dns?.searchDomains == [],
              config.readonlyPaths?.filter({ $0 == "/workspace" || $0.hasPrefix("/workspace/") }) == ["/workspace/.sbx"],
              try encoder.encode(Array(config.mounts.dropLast())) == encoder.encode(filesystems(creating: false)) else {
            throw RuntimeError.inventory
        }
    }

    private func filesystems(creating: Bool = true) throws -> [Filesystem] {
        var files: [Filesystem] = []
        var directories: [Filesystem] = []
        // A removed source must not prevent inspection and shutdown of its existing VM.
        func valid(_ path: String, _ type: mode_t) -> Bool {
            var info = stat()
            return isAbsolutePath(path) && (!creating || (lstat(path, &info) == 0 && info.st_mode & S_IFMT == type))
        }
        guard valid(workspace, S_IFDIR) else { throw RuntimeError.launch }
        for mount in mounts {
            let target = mount.destination
            let isFile = mount.kind == .file
            guard Self.allowsShare(at: target), valid(mount.source, isFile ? S_IFREG : S_IFDIR) else {
                throw RuntimeError.launch
            }
            let fs = Filesystem.virtiofs(source: mount.source, destination: target, options: mount.writable ? [] : ["ro"])
            if isFile { files.append(fs) } else { directories.append(fs) }
        }
        return files + [.virtiofs(source: workspace, destination: "/workspace", options: [])] + directories
    }
}

func isAbsolutePath(_ path: String) -> Bool {
    path.hasPrefix("/") && !path.contains("\0") && !path.dropFirst().split(separator: "/", omittingEmptySubsequences: false)
        .contains { $0.isEmpty || $0 == "." || $0 == ".." }
}
