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

    var isWorkspaceAnchor: Bool {
        stage.wholeMatch(of: #/sbx/ubuntu:[0-9a-f]{32}/#) != nil
            && identity.command == ["/bin/bash"] && identity.manifest.wholeMatch(of: /sha256:[0-9a-f]{64}/) != nil
    }

    func matches(_ image: ImageDescription) -> Bool {
        stage.wholeMatch(of: #/sbx/(?:(?!sbx-)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?:|sbx-trust:[a-f0-9]{64}-)[0-9a-f]{32}/#) != nil
            && (image.reference == stage || image.reference == "docker.io/" + stage)
            && identity.index.wholeMatch(of: /sha256:[0-9a-f]{64}/) != nil && image.digest == identity.index
    }

    func verify(_ image: ImageDescription, manifests: [Descriptor], metadata: Image) throws {
        guard matches(image), manifests.count == 1, manifests.first?.platform == platform,
              manifests.first?.digest == identity.manifest, metadata.os == "linux", metadata.architecture == "arm64",
              metadata.rootfs.type == "layers", !identity.layers.isEmpty, metadata.rootfs.diffIDs == identity.layers,
              let startup = metadata.config, startup.user == "sandbox", startup.env?.contains("HOME=/home/sandbox") == true,
              startup.cmd == identity.command, startup.entrypoint?.isEmpty != false else { throw RuntimeError.generation }
    }

    func localImage() async throws -> (ClientImage, ImageConfig) {
        let candidates = try await ClientImage.list().filter { $0.reference == stage || $0.reference == "docker.io/" + stage }
        guard candidates.count == 1, let image = candidates.first, matches(image.description) else { throw RuntimeError.generation }
        let metadata = try await image.config(for: platform)
        try await verify(image.description, manifests: image.index().manifests, metadata: metadata)
        guard let startup = metadata.config else { throw RuntimeError.generation }
        return (image, startup)
    }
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

    func creation(owner: Owner, disk: Disk, image: ImageDescription, startup: ImageConfig,
                  system: ContainerSystemConfig) throws -> (ContainerConfiguration, ContainerCreateOptions) {
        try disk.validateSources(self)
        var config = try configuration(run: owner.run, image: image, startup: startup, system: system)
        if owner.isWorkspace {
            config.initProcess.environment = Self.anchorEnvironment
            config.stopSignal = nil
            config.mounts.append(.block(format: "ext4", source: disk.path, destination: "/run/sbx-data", options: []))
            return (config, .init(autoRemove: false))
        }
        return (config, .init(autoRemove: false, rootFsOverride: disk.root))
    }

    func configuration(run: Run, image: ImageDescription, startup: ImageConfig,
                       system: ContainerSystemConfig) throws -> ContainerConfiguration {
        try run.validate()
        let process = ProcessConfiguration(
            executable: "/usr/bin/sleep", arguments: ["infinity"],
            environment: try Parser.allEnv(imageEnvs: startup.env ?? [], envFiles: [], envs: []),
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
        config.stopSignal = startup.stopSignal
        config.ssh = ssh
        config.mounts = try filesystems()
        return config
    }

    static func allowsShare(at target: String) -> Bool {
        isAbsolutePath(target) && (target.hasPrefix("/home/sandbox/") || target.hasPrefix("/mnt/")
            || ["/datasets", "/references"].contains(target))
    }

    private func filesystems() throws -> [Filesystem] {
        var files: [Filesystem] = []
        var directories: [Filesystem] = []
        var info = stat()
        guard isAbsolutePath(workspace), lstat(workspace, &info) == 0, info.st_mode & S_IFMT == S_IFDIR else {
            throw RuntimeError.launch
        }
        for mount in mounts {
            let target = mount.destination
            let isFile = mount.kind == .file
            guard isAbsolutePath(mount.source), Self.allowsShare(at: target),
                  lstat(mount.source, &info) == 0, info.st_mode & S_IFMT == (isFile ? S_IFREG : S_IFDIR) else {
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
