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
    let disk = try Disk(home: home.path, sandbox: sandbox)
    let identity = try disk.provisionWorkspace()
    let path = state.appendingPathComponent(sandbox + ".ext4")
    let attributes = try FileManager.default.attributesOfItem(atPath: path.path)
    #expect(attributes[.posixPermissions] as? Int == 0o600)
    #expect(attributes[.systemNumber] as? Int32 == identity.device)
    #expect(attributes[.systemFileNumber] as? UInt64 == identity.inode)
    let workspace = home.appendingPathComponent("workspace")
    try FileManager.default.createDirectory(at: workspace, withIntermediateDirectories: false)
    try disk.validateSources(Launch(workspace: workspace.path, mounts: [], ssh: false))
    #expect(throws: RuntimeError.launch) { try disk.validateSources(Launch(workspace: home.path, mounts: [], ssh: false)) }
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
