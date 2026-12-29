import ContainerResource
import ContainerizationArchive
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
    let path = state.appendingPathComponent(sandbox + ".ext4")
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
    let source = home.appendingPathComponent("image.ext4")
    let original = Data("snapshot".utf8)
    try original.write(to: source)
    let snapshot = Filesystem.block(format: "ext4", source: source.path, destination: "/", options: [])
    let disk = try Disk(home: home.path, sandbox: sandbox)
    let identity = try disk.provision(snapshot)
    let path = state.appendingPathComponent(sandbox + ".ext4")
    let attributes = try FileManager.default.attributesOfItem(atPath: path.path)
    #expect(attributes[.posixPermissions] as? Int == 0o600)
    #expect(attributes[.systemNumber] as? Int32 == identity.device)
    #expect(attributes[.systemFileNumber] as? UInt64 == identity.inode)
    #expect(try Data(contentsOf: path) == original)
    let workspace = home.appendingPathComponent("workspace")
    try FileManager.default.createDirectory(at: workspace, withIntermediateDirectories: false)
    try disk.validateSources(Launch(workspace: workspace.path, mounts: [], ssh: false))
    #expect(throws: RuntimeError.self) { try disk.validateSources(Launch(workspace: home.path, mounts: [], ssh: false)) }
    let exposure = Launch(workspace: workspace.path, mounts: [
        .init(source: path.path, destination: "/mnt/export", kind: .file, writable: true),
    ], ssh: false)
    #expect(throws: RuntimeError.self) { try disk.validateSources(exposure) }
    let changed = Data("guest work".utf8)
    try changed.write(to: path)
    #expect(try Data(contentsOf: source) == original)
    #expect(throws: (any Error).self) { try disk.provision(snapshot) }
    #expect(try Data(contentsOf: path) == changed)
    try disk.verify(identity)
    try FileManager.default.linkItem(at: path, to: home.appendingPathComponent("alias"))
    #expect(throws: (any Error).self) { try disk.verify(identity) }
    try FileManager.default.removeItem(at: path)
    try FileManager.default.createSymbolicLink(at: path, withDestinationURL: source)
    #expect(throws: (any Error).self) { try disk.verify(identity) }
    #expect(throws: (any Error).self) { try disk.provision(snapshot) }
    try FileManager.default.removeItem(at: path)
    let replacement = try disk.provision(snapshot)
    #expect(replacement != identity)
    #expect(throws: (any Error).self) { try disk.verify(identity) }
    try FileManager.default.setAttributes([.posixPermissions: 0o644], ofItemAtPath: path.path)
    #expect(throws: (any Error).self) { try disk.verify(replacement) }
}

@Test func stoppedExportPreservesDiskAndChecksEntriesOmittedFromTar() throws {
    let home = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try FileManager.default.createDirectory(at: home.appendingPathComponent(".sbx/state"), withIntermediateDirectories: true,
                                            attributes: [.posixPermissions: 0o700])
    defer { try? FileManager.default.removeItem(at: home) }
    let source = home.appendingPathComponent("snapshot")
    let formatter = try EXT4.Formatter(.init(source.path), minDiskSize: 4 * 1024 * 1024)
    try formatter.create(path: "/empty", mode: EXT4.Inode.Mode(.S_IFDIR, 0o755))
    try formatter.create(path: "/hidden/pipe", mode: EXT4.Inode.Mode(.S_IFREG, 0o600))
    let marker = Data("guest data".utf8)
    let stream = InputStream(data: marker)
    stream.open()
    defer { stream.close() }
    try formatter.create(path: "/proof", mode: EXT4.Inode.Mode(.S_IFREG, 0o600), buf: stream)
    try formatter.close()
    // Apple's formatter cannot create FIFOs. The first EXT4 group descriptor stores the inode table at byte 8.
    let fixture = try EXT4.EXT4Reader(blockDevice: .init(source.path))
    let number = try fixture.stat("/hidden/pipe").inodeNumber
    let blockSize = UInt64(fixture.superBlock.blockSize)
    let device = try FileHandle(forUpdating: source)
    try device.seek(toOffset: blockSize + 8)
    let bytes = try #require(try device.read(upToCount: 4))
    try #require(bytes.count == 4)
    let table = bytes.withUnsafeBytes { $0.loadUnaligned(as: UInt32.self) }
    try device.seek(toOffset: UInt64(table) * blockSize + UInt64(number - 1) * UInt64(fixture.superBlock.inodeSize))
    try device.write(contentsOf: withUnsafeBytes(of: EXT4.Inode.Mode(.S_IFIFO, 0o600)) { Data($0) })
    try device.close()
    let disk = try Disk(home: home.path, sandbox: sandbox)
    let identity = try disk.provision(.block(format: "ext4", source: source.path, destination: "/", options: []))
    let output = home.appendingPathComponent("archive.tar")
    try #require(FileManager.default.createFile(atPath: output.path, contents: nil, attributes: [.posixPermissions: 0o600]))
    let file = try FileHandle(forWritingTo: output)
    defer { try? file.close() }
    for target in ["/hidden", "/hidden/pipe", "/empty/../proof"] {
        #expect(throws: RuntimeError.self) { try disk.export(identity, targets: [target], output: file) }
    }
    try disk.export(identity, targets: ["/empty", "/new/path"], output: file)
    let archive = try ArchiveReader(file: output)
    #expect(try archive.extractFile(path: "proof").1 == marker)
    #expect(try Data(contentsOf: URL(filePath: disk.path)) == Data(contentsOf: source))
    try disk.verify(identity)
}

@Test func diskRequiresOwnedPrivateState() throws {
    let home = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    let state = home.appendingPathComponent(".sbx/state")
    try FileManager.default.createDirectory(at: state, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    defer { try? FileManager.default.removeItem(at: home) }
    for name in ["../" + sandbox, "sbx-r-" + String(sandbox.suffix(32)), sandbox + "/outside", sandbox + "\0"] {
        #expect(throws: (any Error).self) { try Disk(home: home.path, sandbox: name) }
    }
    try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: state.path)
    #expect(throws: (any Error).self) { try Disk(home: home.path, sandbox: sandbox) }
    try FileManager.default.removeItem(at: state)
    try FileManager.default.createSymbolicLink(at: state, withDestinationURL: home)
    #expect(throws: (any Error).self) { try Disk(home: home.path, sandbox: sandbox) }
}
