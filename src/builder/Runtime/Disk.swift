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

struct Disk {
    private let state: FileHandle
    private let name: String
    let path: String

    init(home: String, sandbox: String) throws {
        guard sandbox.wholeMatch(of: /sbx-p-[0-9a-f]{32}/) != nil, home.hasPrefix("/"),
              !home.split(separator: "/").contains("..") else { throw RuntimeError.request }
        guard let resolved = realpath(home, nil) else { throw RuntimeError.disk }
        defer { free(resolved) }
        let root = URL(filePath: String(cString: resolved)).appendingPathComponent(".sbx")
        let directory = root.appendingPathComponent("state")
        let fd = open(directory.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW_ANY)
        guard fd >= 0 else { throw RuntimeError.disk }
        state = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        name = sandbox + ".ext4"
        path = directory.appendingPathComponent(name).path
        try verifyState()
    }

    private func verifyState() throws {
        let directory = URL(filePath: path).deletingLastPathComponent()
        var info = stat()
        var current = stat()
        guard lstat(directory.deletingLastPathComponent().path, &info) == 0, info.st_mode & S_IFMT == S_IFDIR,
              info.st_uid == geteuid(), info.st_mode & 0o022 == 0,
              fstat(state.fileDescriptor, &info) == 0, info.st_uid == geteuid(), info.st_mode == S_IFDIR | 0o700,
              lstat(directory.path, &current) == 0, DiskIdentity(info) == DiskIdentity(current) else {
            throw RuntimeError.disk
        }
    }

    func provisionWorkspace() throws -> DiskIdentity {
        try verifyState()
        let fd = openat(state.fileDescriptor, name, O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW, 0o600)
        guard fd >= 0 else { throw RuntimeError.disk }
        defer { close(fd) }
        // Formatter truncates its input. Only give it the descriptor we just created exclusively.
        let formatter = try EXT4.Formatter(.init("/dev/fd/\(fd)"), minDiskSize: VolumeStorage.defaultVolumeSizeBytes,
                                           journal: .init(defaultMode: .ordered))
        try formatter.close()
        return try finishProvisioning(fd)
    }

    func provision(_ snapshot: Filesystem) throws -> DiskIdentity {
        guard case .block("ext4", _, _) = snapshot.type, snapshot.destination == "/",
              snapshot.source.hasPrefix("/") else { throw RuntimeError.disk }
        let source = open(snapshot.source, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        guard source >= 0 else { throw RuntimeError.disk }
        defer { close(source) }
        var info = stat()
        // Clone into the opened state directory. clonefile never replaces an existing entry.
        let directory = state.fileDescriptor
        guard fstat(source, &info) == 0, info.st_mode & S_IFMT == S_IFREG, info.st_uid == geteuid(),
              fclonefileat(source, directory, name, 0) == 0 else { throw RuntimeError.clone }
        let fd = openat(directory, name, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        guard fd >= 0 else { throw RuntimeError.disk }
        defer { close(fd) }
        return try finishProvisioning(fd)
    }

    private func finishProvisioning(_ fd: Int32) throws -> DiskIdentity {
        var info = stat()
        guard fstat(fd, &info) == 0, info.st_mode & S_IFMT == S_IFREG, info.st_nlink == 1,
              fchmod(fd, 0o600) == 0, fsync(fd) == 0, fsync(state.fileDescriptor) == 0 else { throw RuntimeError.disk }
        let identity = DiskIdentity(info)
        try verify(identity)
        return identity
    }

    func validateSources(_ launch: Launch) throws {
        for source in [launch.workspace] + launch.mounts.map(\.source) {
            guard allowsSource(source, requireExisting: true) else { throw RuntimeError.launch }
        }
    }

    func allowsSource(_ source: String, requireExisting: Bool) -> Bool {
        guard isAbsolutePath(source) else { return false }
        let root = URL(filePath: path).deletingLastPathComponent().deletingLastPathComponent().path + "/"
        guard let resolved = realpath(source, nil) else {
            // A grant may have disappeared since launch. Inspection must still allow stopping the VM.
            return !requireExisting && errno == ENOENT && !(source + "/").hasPrefix(root)
        }
        defer { free(resolved) }
        let physical = String(cString: resolved) + "/"
        return !physical.hasPrefix(root) && !root.hasPrefix(physical)
    }

    func export(_ identity: DiskIdentity, targets: [String], output: FileHandle) throws {
        try verify(identity)
        var info = stat()
        guard fstat(output.fileDescriptor, &info) == 0, info.st_mode == S_IFREG | 0o600, info.st_nlink <= 1,
              info.st_uid == geteuid(), info.st_size == 0, DiskIdentity(info) != identity else { throw RuntimeError.export }
        let fd = openat(state.fileDescriptor, name, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        guard fd >= 0 else { throw RuntimeError.disk }
        defer { close(fd) }
        guard fstat(fd, &info) == 0, DiskIdentity(info) == identity else { throw RuntimeError.disk }
        let reader = try EXT4.EXT4Reader(blockDevice: .init("/dev/fd/\(fd)"))
        // The SDK archive omits sockets, FIFOs and devices. Check emptiness on the disk itself.
        for target in targets {
            guard isAbsolutePath(target) else { throw RuntimeError.export }
            do {
                let inode = try reader.stat(.init(target), followSymlinks: false).inode
                switch inode.mode & S_IFMT {
                case S_IFDIR:
                    guard try reader.listDirectory(.init(target)).isEmpty else { throw RuntimeError.export }
                case S_IFREG:
                    guard inode.linksCount == 1 else { throw RuntimeError.export }
                default:
                    throw RuntimeError.export
                }
            } catch EXT4.PathIOError.notFound {
                continue
            }
        }
        try reader.export(archive: .init("/dev/fd/\(output.fileDescriptor)"))
        try verify(identity)
    }

    func verify(_ expected: DiskIdentity) throws {
        try verifyState()
        var info = stat()
        guard fstatat(state.fileDescriptor, name, &info, AT_SYMLINK_NOFOLLOW) == 0,
              info.st_mode == S_IFREG | 0o600, info.st_uid == geteuid(), info.st_nlink == 1,
              DiskIdentity(info) == expected, lstat(path, &info) == 0, DiskIdentity(info) == expected else {
            throw RuntimeError.disk
        }
    }
}
