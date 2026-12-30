import ContainerResource
import ContainerizationEXT4
import Darwin
import Foundation

struct DiskIdentity: Codable, Equatable {
    let device: dev_t
    let inode: ino_t

    init(_ info: stat) {
        device = info.st_dev
        inode = info.st_ino
    }
}

struct PreparedSource: Decodable {
    let bundle: String
    let disk: DiskIdentity

    var isValid: Bool { Self.isBundle(bundle) }

    static func isBundle(_ bundle: String) -> Bool {
        bundle.wholeMatch(of: #/(builtin|global/[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?|workspace/workspace-[0-9a-f]{48})/[0-9a-f]{64}/#) != nil
    }
}

struct Disk {
    private let root: URL
    private let rootDirectory: FileHandle
    private let state: FileHandle
    private let components: [String]
    private let sealed: Bool
    let path: String

    static func isCache(_ name: String) -> Bool {
        PreparedSource.isBundle(name) || name.wholeMatch(of: /sbx-s-[0-9a-f]{32}/) != nil
    }

    init(home: String, sandbox: String, sealed: Bool = false) throws {
        let valid = sealed ? Self.isCache(sandbox) : sandbox.wholeMatch(of: /sbx-[ps]-[0-9a-f]{32}/) != nil
        guard valid, home.hasPrefix("/"),
              !home.split(separator: "/").contains("..") else { throw RuntimeError.request }
        guard let resolved = realpath(home, nil) else { throw RuntimeError.disk }
        defer { free(resolved) }
        root = URL(filePath: String(cString: resolved)).appendingPathComponent(".sbx")
        let base = open(root.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW_ANY)
        guard base >= 0 else { throw RuntimeError.disk }
        rootDirectory = FileHandle(fileDescriptor: base, closeOnDealloc: true)
        let fd = openat(base, "state", O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
        guard fd >= 0 else { throw RuntimeError.disk }
        state = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        self.sealed = sealed
        if sandbox.hasPrefix("sbx-s-") {
            components = ["cache", "staging", sandbox]
        } else if sealed {
            components = ["cache", "prepared"] + sandbox.split(separator: "/").map(String.init)
        } else {
            components = ["runtime", sandbox]
        }
        path = root.appendingPathComponent(components.joined(separator: "/") + "/disk.ext4").path
        try verifyState()
    }

    private init(target: Disk, source: PreparedSource) throws {
        guard source.isValid else { throw RuntimeError.request }
        root = target.root
        rootDirectory = target.rootDirectory
        state = target.state
        sealed = true
        components = ["cache", "prepared"] + source.bundle.split(separator: "/").map(String.init)
        path = root.appendingPathComponent(components.joined(separator: "/") + "/disk.ext4").path
    }

    private func verifyState() throws {
        var info = stat()
        var current = stat()
        guard fstat(rootDirectory.fileDescriptor, &info) == 0, info.st_uid == geteuid(), info.st_mode & 0o022 == 0,
              lstat(root.path, &current) == 0, DiskIdentity(info) == DiskIdentity(current),
              fstat(state.fileDescriptor, &info) == 0, info.st_uid == geteuid(), info.st_mode == S_IFDIR | 0o700,
              fstatat(rootDirectory.fileDescriptor, "state", &current, AT_SYMLINK_NOFOLLOW) == 0,
              DiskIdentity(info) == DiskIdentity(current) else {
            throw RuntimeError.disk
        }
    }

    private func openDiskDirectory(create: Bool) throws -> Int32 {
        if create && sealed { throw RuntimeError.request }
        try verifyState()

        func child(_ parent: Int32, _ name: String) throws -> Int32 {
            if create {
                if mkdirat(parent, name, 0o700) == 0 {
                    guard fsync(parent) == 0 else { throw RuntimeError.disk }
                } else if errno != EEXIST { throw RuntimeError.disk }
            }
            let fd = openat(parent, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
            guard fd >= 0 else { throw RuntimeError.disk }
            var info = stat()
            guard fstat(fd, &info) == 0, info.st_uid == geteuid(), info.st_mode == S_IFDIR | 0o700 else {
                close(fd)
                throw RuntimeError.disk
            }
            return fd
        }

        var directory = rootDirectory.fileDescriptor
        for name in components {
            let parent = directory
            defer { if parent != rootDirectory.fileDescriptor { close(parent) } }
            directory = try child(parent, name)
        }
        return directory
    }

    func provisionWorkspace() throws -> DiskIdentity {
        let directory = try openDiskDirectory(create: true)
        defer { close(directory) }
        let fd = openat(directory, "disk.ext4", O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW, 0o600)
        guard fd >= 0 else { throw RuntimeError.disk }
        defer { close(fd) }
        // Formatter truncates its input. Only give it the descriptor we just created exclusively.
        let formatter = try EXT4.Formatter(.init("/dev/fd/\(fd)"), minDiskSize: VolumeStorage.defaultVolumeSizeBytes,
                                           journal: .init(defaultMode: .ordered))
        try formatter.close()
        var info = stat()
        guard fstat(fd, &info) == 0, info.st_mode & S_IFMT == S_IFREG, info.st_nlink == 1,
              fchmod(fd, 0o600) == 0, fsync(fd) == 0, fsync(directory) == 0 else { throw RuntimeError.disk }
        let identity = DiskIdentity(info)
        try verify(identity)
        return identity
    }

    func clone(_ source: PreparedSource, inventory: [ContainerSnapshot], containers: URL) throws -> DiskIdentity {
        let prepared = try Disk(target: self, source: source)
        _ = try prepared.attachment(source.disk, owner: nil, inventory: inventory, containers: containers)
        let directory = try prepared.openDiskDirectory(create: false)
        defer { close(directory) }
        let input = openat(directory, "disk.ext4", O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        guard input >= 0 else { throw RuntimeError.disk }
        defer { close(input) }
        var info = stat()
        var volume = statfs()
        guard fstat(input, &info) == 0, DiskIdentity(info) == source.disk,
              fstatfs(input, &volume) == 0,
              withUnsafeBytes(of: volume.f_fstypename, { $0.starts(with: "apfs\0".utf8) }) else {
            throw RuntimeError.disk
        }
        let destination = try openDiskDirectory(create: true)
        defer { close(destination) }
        try prepared.verify(source.disk)
        // fclonefileat fails on an existing destination; never fall back to copying or linking.
        guard fclonefileat(input, destination, "disk.ext4", 0) == 0 else { throw RuntimeError.disk }
        let output = openat(destination, "disk.ext4", O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        guard output >= 0 else { throw RuntimeError.disk }
        defer { close(output) }
        var copy = stat()
        guard fstat(output, &copy) == 0, copy.st_uid == geteuid(), copy.st_mode == S_IFREG | 0o400,
              copy.st_nlink == 1, copy.st_size == info.st_size, DiskIdentity(copy) != source.disk,
              fchmod(output, 0o600) == 0, fsync(output) == 0, fsync(destination) == 0 else { throw RuntimeError.disk }
        try prepared.verify(source.disk)
        try verify(DiskIdentity(copy))
        return DiskIdentity(copy)
    }

    func validateSources(_ launch: Launch) throws {
        for source in [launch.workspace] + launch.mounts.map(\.source) {
            guard allowsSource(source, requireExisting: true) else { throw RuntimeError.launch }
        }
    }

    func allowsSource(_ source: String, requireExisting: Bool) -> Bool {
        guard isAbsolutePath(source) else { return false }
        let root = self.root.path + "/"
        guard let resolved = realpath(source, nil) else {
            // A grant may have disappeared since launch. Inspection must still allow stopping the VM.
            return !requireExisting && errno == ENOENT && !(source + "/").hasPrefix(root)
        }
        defer { free(resolved) }
        let physical = String(cString: resolved) + "/"
        return !physical.hasPrefix(root) && !root.hasPrefix(physical)
    }

    func verify(_ expected: DiskIdentity) throws {
        let directory = try openDiskDirectory(create: false)
        defer { close(directory) }
        var info = stat()
        let mode: mode_t = sealed ? 0o400 : 0o600
        guard fstatat(directory, "disk.ext4", &info, AT_SYMLINK_NOFOLLOW) == 0,
              info.st_mode == S_IFREG | mode, info.st_uid == geteuid(), info.st_nlink == 1,
              DiskIdentity(info) == expected, lstat(path, &info) == 0, DiskIdentity(info) == expected else {
            throw RuntimeError.disk
        }
    }
}
