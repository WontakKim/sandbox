import ContainerResource
import Foundation

struct Owner: Decodable {
    let generation: Generation
    let run: Run
}

// Container 1.8 writes the override at create. The Linux runtime materializes
// rootfs.json and options.json on first boot and subsequently uses that bundle.
private struct Roots: Decodable {
    let options: ContainerCreateOptions
    let containerRootFilesystem: Filesystem?
}

private struct PendingRun: Decodable {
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
            guard (realized == nil) == (options == nil),
                  realized != nil || (snapshot.status == .stopped && (roots?.containerRootFilesystem != nil
                      || roots?.options.rootFsOverride != nil)) else { throw RuntimeError.inventory }
            // Image and init snapshots are clone inputs, not attached blocks. They can be pruned independently.
            var foreign = config.mounts.filter(\.isBlock)
            if let owner, config.id == owner.run.id {
                guard let pending, let roots, roots.containerRootFilesystem == nil,
                      !roots.options.autoRemove, matchesRoot(roots.options.rootFsOverride),
                      config.labels == owner.run.labels, owner.generation.matches(config.image), config.platform == platform,
                      snapshot.status == .running || snapshot.status == .stopped else { throw RuntimeError.inventory }
                let stored = try decoder.decode(PendingRun.self, from: pending)
                let encoder = JSONEncoder()
                encoder.outputFormatting = .sortedKeys
                let expected = try encoder.encode(config)
                let data = try metadata(bundle.appendingPathComponent("config.json"))
                guard stored.path.isFileURL, stored.path.path.utf8.elementsEqual(bundle.path.utf8),
                      (data == nil) == (options == nil),
                      try encoder.encode(stored.containerConfiguration) == expected else { throw RuntimeError.inventory }
                if let options, let data {
                    guard !options.autoRemove, matchesRoot(options.rootFsOverride), matchesRoot(realized),
                          try encoder.encode(decoder.decode(ContainerConfiguration.self, from: data)) == expected else {
                        throw RuntimeError.inventory
                    }
                }
                state = snapshot.status.rawValue
            } else {
                if let owner, config.labels["sbx.project"] == owner.run.project || config.labels["sbx.instance"] == owner.run.token {
                    throw RuntimeError.inventory
                }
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

    private func matchesRoot(_ actual: Filesystem?) -> Bool {
        guard let actual else { return false }
        return actual.type == root.type && actual.source.utf8.elementsEqual(path.utf8)
            && actual.destination == "/" && actual.options.isEmpty
    }
}
