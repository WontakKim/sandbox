import ContainerResource
import Foundation

struct Owner: Decodable {
    let generation: Generation
    let run: Run
    var isWorkspace = false
}

// Container 1.8 writes the override at create. The Linux runtime materializes
// rootfs.json and options.json on first boot and subsequently uses that bundle.
private struct Roots: Decodable {
    let options: ContainerCreateOptions
    let containerRootFilesystem: Filesystem?
    let path: URL
    let containerConfiguration: ContainerConfiguration
}

private func metadata(_ url: URL) throws -> Data? {
    let fd = open(url.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
    if fd < 0 && errno == ENOENT { return nil }
    guard fd >= 0 else { throw RuntimeError.inventory }
    let file = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
    var info = stat()
    guard fstat(fd, &info) == 0, info.st_mode & S_IFMT == S_IFREG,
          info.st_uid == geteuid(), info.st_nlink == 1 else { throw RuntimeError.inventory }
    return try file.readToEnd() ?? Data()
}

extension Disk {
    var root: Filesystem { .block(format: "ext4", source: path, destination: "/", options: []) }

    func attachment(_ identity: DiskIdentity, owner: Owner?, inventory: [ContainerSnapshot], containers: URL) throws -> String {
        try verify(identity)
        try owner?.run.validate()
        // The service may omit incomplete bundles. Never infer release from a missing list row alone.
        let entries = try FileManager.default.contentsOfDirectory(at: containers, includingPropertiesForKeys: nil)
        var bundles = Set<String>()
        for entry in entries {
            var info = stat()
            guard lstat(entry.path, &info) == 0, info.st_mode & S_IFMT != S_IFLNK else { throw RuntimeError.inventory }
            if info.st_mode & S_IFMT == S_IFDIR { bundles.insert(entry.lastPathComponent) }
        }
        let decoder = JSONDecoder()
        var state = "absent"
        for snapshot in inventory {
            let config = snapshot.configuration
            guard bundles.remove(config.id) != nil else { throw RuntimeError.inventory }
            let bundle = containers.appendingPathComponent(config.id)
            let pending = try metadata(bundle.appendingPathComponent("runtime-configuration.json"))
            let roots = try pending.map { try decoder.decode(Roots.self, from: $0) }
            let options = try metadata(bundle.appendingPathComponent("options.json")).map {
                try decoder.decode(ContainerCreateOptions.self, from: $0)
            }
            let realized = try metadata(bundle.appendingPathComponent("rootfs.json")).map {
                try decoder.decode(Filesystem.self, from: $0)
            }
            let stored = try metadata(bundle.appendingPathComponent("config.json")).map {
                try decoder.decode(ContainerConfiguration.self, from: $0)
            }
            guard (realized == nil) == (options == nil), (stored == nil) == (options == nil),
                  realized != nil || (snapshot.status == .stopped && (roots?.containerRootFilesystem != nil
                      || roots?.options.rootFsOverride != nil)) else { throw RuntimeError.inventory }
            // Image and init snapshots are clone inputs, not attached blocks. They can be pruned independently.
            var foreign = config.mounts.filter(\.isBlock)
            if let owner, config.id == owner.run.id {
                guard let roots, !roots.options.autoRemove, options?.autoRemove != true,
                      config.labels == owner.run.labels, owner.generation.matches(config.image), config.platform == platform,
                      snapshot.status == .running || snapshot.status == .stopped else { throw RuntimeError.inventory }
                let encoder = JSONEncoder()
                encoder.outputFormatting = .sortedKeys
                let expected = try encoder.encode(config)
                guard roots.path.isFileURL, roots.path.path.utf8.elementsEqual(bundle.path.utf8),
                      try encoder.encode(roots.containerConfiguration) == expected else { throw RuntimeError.inventory }
                if let stored, try encoder.encode(stored) != expected { throw RuntimeError.inventory }
                if owner.isWorkspace {
                    guard roots.options.rootFsOverride == nil, options?.rootFsOverride == nil else { throw RuntimeError.inventory }
                    try verifyAnchor(snapshot, generation: owner.generation, bundle: bundle,
                                     imageRoot: roots.containerRootFilesystem, realized: realized)
                    foreign = []
                } else {
                    guard roots.containerRootFilesystem == nil, matchesRoot(roots.options.rootFsOverride),
                          options == nil || (matchesRoot(options?.rootFsOverride) && matchesRoot(realized)) else {
                        throw RuntimeError.inventory
                    }
                }
                state = snapshot.status.rawValue
            } else {
                if let owner, config.labels["sbx.project"] == owner.run.project || config.labels["sbx.instance"] == owner.run.token {
                    throw RuntimeError.inventory
                }
                if let roots { foreign += roots.containerConfiguration.mounts.filter(\.isBlock) }
                if let stored { foreign += stored.mounts.filter(\.isBlock) }
                if let override = roots?.options.rootFsOverride { foreign.append(override) }
                if let override = options?.rootFsOverride { foreign.append(override) }
                if let realized { foreign.append(realized) }
            }
            for block in foreign {
                var info = stat()
                guard isAbsolutePath(block.source), stat(block.source, &info) == 0, DiskIdentity(info) != identity else {
                    throw RuntimeError.inventory
                }
            }
        }
        guard bundles.isEmpty else { throw RuntimeError.inventory }
        try verify(identity)
        return state
    }

    private func verifyAnchor(_ snapshot: ContainerSnapshot, generation: Generation, bundle: URL,
                              imageRoot: Filesystem?, realized: Filesystem?) throws {
        let config = snapshot.configuration
        let process = config.initProcess
        let shares = config.mounts.dropLast()
        guard generation.isWorkspaceAnchor, snapshot.networks.isEmpty, config.networks.isEmpty,
              config.publishedSockets.isEmpty, config.publishedPorts.isEmpty, config.useInit, !config.readOnly,
              config.capAdd == ["CAP_NET_ADMIN"], config.capDrop.isEmpty, config.dns?.nameservers == ["192.168.127.1"],
              config.readonlyPaths?.contains("/workspace/.sbx") == true,
              process.environment == Launch.anchorEnvironment, process.user == .raw(userString: "sandbox"),
              process.executable == "/usr/bin/sleep", process.arguments == ["infinity"], !process.terminal,
              process.workingDirectory == "/workspace", config.stopSignal == nil,
              let data = config.mounts.last, data.type == root.type, data.source.utf8.elementsEqual(path.utf8),
              data.destination == "/run/sbx-data", data.options.isEmpty,
              shares.filter({ $0.destination == "/workspace" }).count == 1,
              shares.allSatisfy({ $0.isVirtiofs && allowsSource($0.source, requireExisting: false)
                  && ($0.options.isEmpty || $0.options == ["ro"])
                  && ($0.destination == "/workspace" || Launch.allowsShare(at: $0.destination)) }) else {
            throw RuntimeError.inventory
        }
        // Apple 1.8 clones snapshots/<manifest>/snapshot to rootfs.ext4 on first boot.
        // The original snapshot may be pruned without invalidating that private clone.
        let digest = generation.identity.manifest.dropFirst("sha256:".count)
        let input = bundle.deletingLastPathComponent().deletingLastPathComponent().appendingPathComponent("snapshots/\(digest)/snapshot")
        guard matchesRoot(imageRoot, source: input.path) else { throw RuntimeError.inventory }
        let source = realized == nil ? input : ContainerResource.Bundle(path: bundle).containerRootfsBlock
        var info = stat()
        guard matchesRoot(realized ?? imageRoot, source: source.path), lstat(source.path, &info) == 0,
              info.st_mode & S_IFMT == S_IFREG, info.st_uid == geteuid(), info.st_nlink == 1 else {
            throw RuntimeError.inventory
        }
    }

    private func matchesRoot(_ actual: Filesystem?, source: String? = nil) -> Bool {
        guard let actual else { return false }
        return actual.type == root.type && actual.source.utf8.elementsEqual((source ?? path).utf8)
            && actual.destination == "/" && actual.options.isEmpty
    }
}
