import ContainerResource
import ContainerizationEXT4
import Foundation
import Testing
@testable import SandboxRuntime

private let sandbox = "sbx-p-" + String(repeating: "1", count: 32)

@Test func workspaceDiskIsEmptySparseAndNeverReplaced() throws {
    let manager = FileManager.default
    let home = manager.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    let state = home.appendingPathComponent(".sbx/state")
    try manager.createDirectory(at: state, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    defer { try? manager.removeItem(at: home) }
    let disk = try Disk(home: home.path, sandbox: sandbox)
    let path = home.appendingPathComponent(".sbx/runtime/\(sandbox)/disk.ext4")
    let runtime = home.appendingPathComponent(".sbx/runtime")
    try manager.createDirectory(at: runtime, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
    try manager.createDirectory(at: path.deletingLastPathComponent(), withIntermediateDirectories: false,
                                attributes: [.posixPermissions: 0o700])
    let unknown = home.appendingPathComponent("unknown")
    let marker = Data("keep this disk".utf8)
    try marker.write(to: unknown)
    try manager.createSymbolicLink(at: path, withDestinationURL: unknown)
    #expect(throws: RuntimeError.self) { try disk.provisionWorkspace() }
    #expect(try Data(contentsOf: unknown) == marker)
    try manager.removeItem(at: path)
    let identity = try disk.provisionWorkspace()
    var info = stat()
    try #require(lstat(path.path, &info) == 0)
    #expect(info.st_mode == S_IFREG | 0o600)
    #expect(info.st_uid == geteuid() && info.st_nlink == 1)
    #expect(DiskIdentity(info) == identity)
    #expect(info.st_size >= VolumeStorage.defaultVolumeSizeBytes)
    #expect(info.st_blocks * 512 < info.st_size)
    let reader = try EXT4.EXT4Reader(blockDevice: .init(path.path))
    #expect(reader.superBlock.journalInum != 0)
    #expect(try reader.listDirectory("/").allSatisfy { $0 == "lost+found" })
    try marker.write(to: path)
    #expect(throws: RuntimeError.self) { try disk.provisionWorkspace() }
    #expect(try Data(contentsOf: path) == marker)
    try disk.verify(identity)
    try manager.setAttributes([.posixPermissions: 0o755], ofItemAtPath: state.path)
    #expect(throws: RuntimeError.disk) { try disk.verify(identity) }
    try manager.setAttributes([.posixPermissions: 0o700], ofItemAtPath: state.path)
    let moved = home.appendingPathComponent("moved")
    try manager.moveItem(at: state, to: moved)
    try manager.createSymbolicLink(at: state, withDestinationURL: moved)
    #expect(throws: RuntimeError.disk) { try disk.verify(identity) }
}

@Test func diskIsPrivateIndependentAndNeverReplaced() throws {
    let home = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    let state = home.appendingPathComponent(".sbx/state")
    try FileManager.default.createDirectory(at: state, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    defer { try? FileManager.default.removeItem(at: home) }
    let disk = try Disk(home: home.path, sandbox: sandbox)
    let identity = try disk.provisionWorkspace()
    let path = home.appendingPathComponent(".sbx/runtime/\(sandbox)/disk.ext4")
    for directory in [path.deletingLastPathComponent(), home.appendingPathComponent(".sbx/runtime")] {
        var info = stat()
        try #require(lstat(directory.path, &info) == 0)
        #expect(info.st_mode == S_IFDIR | 0o700 && info.st_uid == geteuid())
    }
    let attributes = try FileManager.default.attributesOfItem(atPath: path.path)
    #expect(attributes[.posixPermissions] as? Int == 0o600)
    #expect(attributes[.systemNumber] as? Int32 == identity.device)
    #expect(attributes[.systemFileNumber] as? UInt64 == identity.inode)
    let workspace = home.appendingPathComponent("workspace")
    try FileManager.default.createDirectory(at: workspace, withIntermediateDirectories: false)
    try disk.validateSources(Launch(workspace: workspace.path, mounts: [], ssh: false))
    #expect(throws: RuntimeError.launch) { try disk.validateSources(Launch(workspace: home.path, mounts: [], ssh: false)) }
    #expect(throws: RuntimeError.launch) { try disk.validateSources(Launch(workspace: state.path, mounts: [], ssh: false)) }
    let exposure = Launch(workspace: workspace.path, mounts: [
        .init(source: path.path, destination: "/mnt/export", kind: .file, writable: true),
    ], ssh: false)
    #expect(throws: RuntimeError.launch) { try disk.validateSources(exposure) }
    try disk.verify(identity)
    let alias = home.appendingPathComponent("alias")
    try FileManager.default.linkItem(at: path, to: alias)
    #expect(throws: RuntimeError.disk) { try disk.verify(identity) }
    try FileManager.default.removeItem(at: path)
    try FileManager.default.createSymbolicLink(at: path, withDestinationURL: alias)
    #expect(throws: RuntimeError.disk) { try disk.verify(identity) }
    #expect(throws: RuntimeError.disk) { try disk.provisionWorkspace() }
    try FileManager.default.removeItem(at: path)
    let replacement = try disk.provisionWorkspace()
    #expect(replacement != identity)
    #expect(throws: RuntimeError.disk) { try disk.verify(identity) }
    try disk.verify(replacement)
    try FileManager.default.setAttributes([.posixPermissions: 0o644], ofItemAtPath: path.path)
    #expect(throws: RuntimeError.disk) { try disk.verify(replacement) }
}

@Test func runtimeDisksRequirePrivateDirectoriesWithoutAliases() throws {
    let manager = FileManager.default
    let home = manager.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    let state = home.appendingPathComponent(".sbx/state")
    try manager.createDirectory(at: state, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    defer { try? manager.removeItem(at: home) }
    let disk = try Disk(home: home.path, sandbox: sandbox)
    let identity = try disk.provisionWorkspace()
    let peer = try Disk(home: home.path, sandbox: "sbx-p-" + String(repeating: "2", count: 32))
    #expect(try peer.provisionWorkspace() != identity)
    let runtime = home.appendingPathComponent(".sbx/runtime")
    for directory in [runtime, runtime.appendingPathComponent(sandbox)] {
        try manager.setAttributes([.posixPermissions: 0o755], ofItemAtPath: directory.path)
        #expect(throws: RuntimeError.disk) { try disk.verify(identity) }
        try manager.setAttributes([.posixPermissions: 0o700], ofItemAtPath: directory.path)
        let moved = home.appendingPathComponent("moved")
        try manager.moveItem(at: directory, to: moved)
        try manager.createSymbolicLink(at: directory, withDestinationURL: moved)
        #expect(throws: RuntimeError.disk) { try disk.verify(identity) }
        try manager.removeItem(at: directory)
        try manager.moveItem(at: moved, to: directory)
        try disk.verify(identity)
    }
}

@Test func seedDiskIsNeverVisibleAsRuntimeStorage() throws {
    let manager = FileManager.default
    let home = manager.temporaryDirectory.appendingPathComponent(UUID().uuidString).resolvingSymlinksInPath()
    let root = home.appendingPathComponent(".sbx")
    try manager.createDirectory(at: root.appendingPathComponent("state"), withIntermediateDirectories: true,
                                attributes: [.posixPermissions: 0o700])
    defer { try? manager.removeItem(at: home) }
    let seed = "sbx-s-" + String(sandbox.suffix(32))
    let disk = try Disk(home: home.path, sandbox: seed)
    let identity = try disk.provisionWorkspace()
    var info = stat()
    try #require(lstat(root.appendingPathComponent("cache/staging/\(seed)/disk.ext4").path, &info) == 0)
    #expect(DiskIdentity(info) == identity)
    #expect(!manager.fileExists(atPath: root.appendingPathComponent("runtime").path))
    try disk.verify(identity)
    let reader = try EXT4.EXT4Reader(blockDevice: .init(disk.path))
    #expect(try reader.listDirectory("/").allSatisfy { $0 == "lost+found" })
}

@Test func cloneDiskRequiresDetachedReadOnlyBundleAndExclusiveDestination() throws {
    let manager = FileManager.default
    let home = manager.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    defer { try? manager.removeItem(at: home) }
    let root = home.appendingPathComponent(".sbx")
    let containers = home.appendingPathComponent("containers")
    let bundle = "builtin/" + String(repeating: "a", count: 64)
    let directory = root.appendingPathComponent("cache/prepared/\(bundle)")
    for path in [root.appendingPathComponent("state"), containers, directory] {
        try manager.createDirectory(at: path, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    }
    let seed = try Disk(home: home.path, sandbox: "sbx-s-" + String(sandbox.suffix(32)))
    let original = try seed.provisionWorkspace()
    let content = Data("prepared".utf8)
    let writer = try FileHandle(forWritingTo: URL(filePath: seed.path))
    try writer.write(contentsOf: content)
    try writer.close()
    let path = directory.appendingPathComponent("disk.ext4")
    try manager.moveItem(atPath: seed.path, toPath: path.path)
    let target = try Disk(home: home.path, sandbox: sandbox)
    func clone(_ destination: Disk, _ id: DiskIdentity) throws -> DiskIdentity {
        try destination.clone(.init(bundle: bundle, disk: id), inventory: [], containers: containers)
    }
    #expect(throws: RuntimeError.disk) { try clone(seed, original) }
    try manager.setAttributes([.posixPermissions: 0o400], ofItemAtPath: path.path)
    let unknown = containers.appendingPathComponent("unknown")
    try manager.createDirectory(at: unknown, withIntermediateDirectories: false)
    #expect(throws: RuntimeError.inventory) { try clone(seed, original) }
    try manager.removeItem(at: unknown)
    let alias = home.appendingPathComponent("alias")
    try manager.moveItem(at: directory, to: alias)
    try manager.createSymbolicLink(at: directory, withDestinationURL: alias)
    #expect(throws: RuntimeError.disk) { try clone(seed, original) }
    try manager.removeItem(at: directory)
    try manager.moveItem(at: alias, to: directory)
    try manager.linkItem(at: path, to: alias)
    #expect(throws: RuntimeError.disk) { try clone(seed, original) }
    try manager.removeItem(at: alias)
    let derived = try clone(seed, original)
    #expect(derived != original)
    #expect(throws: RuntimeError.disk) { try clone(target, derived) }
    let runtime = try clone(target, original)
    #expect(runtime != derived && runtime != original)
    #expect(throws: RuntimeError.disk) { try clone(target, original) }
    try target.verify(runtime)
    try seed.verify(derived)
    for path in [seed.path, target.path] {
        let copy = try FileHandle(forReadingFrom: URL(filePath: path))
        #expect(try copy.read(upToCount: content.count) == content)
        try copy.close()
    }
    let marker = Data("new snapshot".utf8)
    try marker.write(to: URL(filePath: seed.path))
    let pristine = try EXT4.EXT4Reader(blockDevice: .init(path.path))
    #expect(try pristine.listDirectory("/").allSatisfy { $0 == "lost+found" })
    try manager.removeItem(at: path)
    let reader = try EXT4.EXT4Reader(blockDevice: .init(target.path))
    #expect(try reader.listDirectory("/").allSatisfy { $0 == "lost+found" })
    #expect(try Data(contentsOf: URL(filePath: seed.path)) == marker)
}

@Test func cacheDetachmentChecksTheSealedInodeAndInventoryWithoutChangingTheDisk() throws {
    let manager = FileManager.default
    let home = manager.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    defer { try? manager.removeItem(at: home) }
    let root = home.appendingPathComponent(".sbx")
    let containers = home.appendingPathComponent("containers")
    let seed = "sbx-s-" + String(sandbox.suffix(32))
    let bundle = "builtin/" + String(repeating: "a", count: 64)
    let published = root.appendingPathComponent("cache/prepared/\(bundle)")
    for directory in [containers, root.appendingPathComponent("state"), published] {
        try manager.createDirectory(at: directory, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    }
    let staging = try Disk(home: home.path, sandbox: seed)
    let identity = try staging.provisionWorkspace()
    let foreign = try Disk(home: home.path, sandbox: sandbox).provisionWorkspace()
    #expect(throws: RuntimeError.request) { try Disk(home: home.path, sandbox: sandbox, sealed: true) }
    #expect(throws: RuntimeError.request) { try Disk(home: home.path, sandbox: bundle) }
    let missing = try Disk(home: home.path, sandbox: "global/ruby/" + String(repeating: "b", count: 64), sealed: true)
    #expect(throws: RuntimeError.self) { try missing.provisionWorkspace() }
    #expect(!manager.fileExists(atPath: root.appendingPathComponent("cache/prepared/global").path))
    for name in [seed, bundle] {
        let disk = try Disk(home: home.path, sandbox: name, sealed: true)
        if name == bundle {
            try manager.moveItem(atPath: staging.path, toPath: published.appendingPathComponent("disk.ext4").path)
        } else {
            #expect(throws: RuntimeError.disk) { try disk.verify(identity) }
            try manager.setAttributes([.posixPermissions: 0o400], ofItemAtPath: staging.path)
            #expect(throws: RuntimeError.disk) { try staging.verify(identity) }
        }
        #expect(throws: RuntimeError.disk) { try disk.verify(foreign) }
        let unknown = containers.appendingPathComponent("unknown")
        try manager.createDirectory(at: unknown, withIntermediateDirectories: false)
        #expect(throws: RuntimeError.inventory) {
            try disk.attachment(identity, owner: nil, inventory: [], containers: containers)
        }
        try manager.removeItem(at: unknown)
        #expect(try disk.attachment(identity, owner: nil, inventory: [], containers: containers) == "absent")
        var info = stat()
        try #require(lstat(disk.path, &info) == 0)
        #expect(info.st_mode == S_IFREG | 0o400 && DiskIdentity(info) == identity)
    }
}

@Test func diskRequiresOwnedPrivateState() throws {
    let home = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    let state = home.appendingPathComponent(".sbx/state")
    try FileManager.default.createDirectory(at: state, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    defer { try? FileManager.default.removeItem(at: home) }
    for name in ["../" + sandbox, "sbx-r-" + String(sandbox.suffix(32)), sandbox + "/outside", sandbox + "\0"] {
        #expect(throws: (any Error).self) { try Disk(home: home.path, sandbox: name) }
    }
    let disk = try Disk(home: home.path, sandbox: sandbox)
    let saved = home.appendingPathComponent("saved")
    let root = home.appendingPathComponent(".sbx")
    try FileManager.default.moveItem(at: root, to: saved)
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
    try FileManager.default.moveItem(at: saved.appendingPathComponent("state"), to: state)
    #expect(throws: RuntimeError.disk) { try disk.provisionWorkspace() }
    #expect(!FileManager.default.fileExists(atPath: disk.path))
    try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: state.path)
    #expect(throws: (any Error).self) { try Disk(home: home.path, sandbox: sandbox) }
    try FileManager.default.removeItem(at: state)
    try FileManager.default.createSymbolicLink(at: state, withDestinationURL: home)
    #expect(throws: (any Error).self) { try Disk(home: home.path, sandbox: sandbox) }
}
