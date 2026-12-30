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
    private let root: URL
    private let rootDirectory: FileHandle
    private let state: FileHandle
    private let sandbox: String
    let path: String

    init(home: String, sandbox: String) throws {
        guard sandbox.wholeMatch(of: /sbx-p-[0-9a-f]{32}/) != nil, home.hasPrefix("/"),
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
        self.sandbox = sandbox
        path = root.appendingPathComponent("runtime/\(sandbox)/disk.ext4").path
        try verifyState()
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

        let runtime = try child(rootDirectory.fileDescriptor, "runtime")
        defer { close(runtime) }
        return try child(runtime, sandbox)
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
        guard fstatat(directory, "disk.ext4", &info, AT_SYMLINK_NOFOLLOW) == 0,
              info.st_mode == S_IFREG | 0o600, info.st_uid == geteuid(), info.st_nlink == 1,
              DiskIdentity(info) == expected, lstat(path, &info) == 0, DiskIdentity(info) == expected else {
            throw RuntimeError.disk
        }
    }
}
