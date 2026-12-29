import ContainerPersistence
import ContainerResource
import ContainerizationOCI
import Foundation
import Testing
@testable import SandboxRuntime

private let generation = Generation(
    stage: "sbx/ubuntu:" + String(repeating: "a", count: 32),
    identity: .init(index: "sha256:" + String(repeating: "b", count: 64),
                    manifest: "sha256:" + String(repeating: "c", count: 64),
                    layers: ["sha256:" + String(repeating: "e", count: 64)], command: ["/bin/bash"]))
private let run = Run(id: "sbx-r-" + String(repeating: "2", count: 32), token: String(repeating: "d", count: 64),
                      project: String(repeating: "f", count: 64))
private let image = ImageDescription(
    reference: "docker.io/" + generation.stage,
    descriptor: Descriptor(mediaType: "application/vnd.oci.image.index.v1+json", digest: generation.identity.index, size: 321))
private let arm = Platform(arch: "arm64", os: "linux", variant: "v8")
private let startup = ImageConfig(user: "sandbox", env: ["HOME=/home/sandbox", "PATH=/usr/bin:/bin", "LANG=C"], cmd: ["/bin/bash"])

@Test func runtimeAcceptsOnlyScopedRequests() throws {
    let sandbox = "sbx-p-" + String(repeating: "1", count: 32)
    let disk: [String: Any] = ["sandbox": sandbox, "disk": ["device": 1, "inode": 2]]
    let generationFields: [String: Any] = ["stage": generation.stage, "identity": [
        "index": generation.identity.index, "manifest": generation.identity.manifest,
        "layers": generation.identity.layers, "command": generation.identity.command,
    ] as [String: Any]]
    var fields = disk
    fields["generation"] = generationFields
    fields["run"] = ["id": run.id, "token": run.token, "project": run.project]
    func decode(_ operation: String, _ fields: [String: Any]) throws {
        _ = try Request(operation: operation, data: JSONSerialization.data(withJSONObject: fields))
    }
    try decode("verify", fields)
    try decode("detached", disk)
    try decode("provision", ["sandbox": sandbox, "generation": generationFields])
    try decode("workspace-provision", ["sandbox": sandbox, "generation": generationFields])
    try decode("workspace-detached", disk)
    #expect(throws: RuntimeError.request) { try decode("workspace-provision", fields) }
    #expect(throws: RuntimeError.request) { try decode("workspace-detached", fields) }
    var custom = generationFields
    custom["stage"] = "sbx/custom:" + String(repeating: "a", count: 32)
    #expect(throws: RuntimeError.request) { try decode("workspace-provision", ["sandbox": sandbox, "generation": custom]) }
    let verify = try Request(operation: "workspace-verify", data: JSONSerialization.data(withJSONObject: fields))
    guard case .verify(_, let owner?) = verify.action, owner.isWorkspace else { throw RuntimeError.inventory }
    var invalid = fields
    invalid["generation"] = custom
    #expect(throws: RuntimeError.request) { try decode("workspace-verify", invalid) }
    #expect(throws: RuntimeError.request) { try decode("workspace-create", fields) }
    #expect(throws: RuntimeError.request) { try decode("workspace-invoke", fields) }
    var invoke = fields
    let operation = String(repeating: "a", count: 32)
    for bad in ["", operation.uppercased(), operation + "0", "../" + operation] {
        invoke["operation"] = bad
        #expect(throws: RuntimeError.request) { try decode("workspace-invoke", invoke) }
    }
    invoke["operation"] = operation
    try decode("workspace-invoke", invoke)
    invoke["args"] = ["/bin/sh"]
    #expect(throws: RuntimeError.request) { try decode("workspace-invoke", invoke) }
    #expect(throws: RuntimeError.self) { try decode("delete", disk) }
    #expect(throws: RuntimeError.self) { try decode("verify", disk) }
    #expect(throws: RuntimeError.self) { try decode("create", fields) }
    #expect(throws: RuntimeError.self) { try decode("export", disk) }
    fields["workspace"] = "/workspace"
    fields["mounts"] = []
    fields["ssh"] = false
    try decode("create", fields)
    let create = try Request(operation: "workspace-create", data: JSONSerialization.data(withJSONObject: fields))
    guard case .create(_, let anchor, _) = create.action, anchor.isWorkspace else { throw RuntimeError.inventory }
    fields["rootFsOverride"] = "/arbitrary/file"
    #expect(throws: RuntimeError.request) { try decode("workspace-create", fields) }
    #expect(throws: RuntimeError.self) { try decode("create", fields) }
    fields["rootFsOverride"] = nil
    for key in ["id", "token", "project"] {
        var invalid = ["id": run.id, "token": run.token, "project": run.project]
        invalid[key] = "foreign"
        fields["run"] = invalid
        #expect(throws: RuntimeError.self) { try decode("create", fields) }
    }
}

@Test func workspaceLaunchUsesAnIndependentAnchorAndDataBlock() throws {
    let manager = FileManager.default
    let home = manager.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    let state = home.appendingPathComponent(".sbx/state")
    try manager.createDirectory(at: state, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    defer { try? manager.removeItem(at: home) }
    let workspace = home.appendingPathComponent("project")
    try manager.createDirectory(at: workspace, withIntermediateDirectories: false)
    let note = home.appendingPathComponent("note")
    try Data().write(to: note)
    let sandbox = "sbx-p-" + String(repeating: "a", count: 32)
    let disk = try Disk(home: home.path, sandbox: sandbox)
    let owner = Owner(generation: generation, run: run, isWorkspace: true)
    let launch = Launch(workspace: workspace.path, mounts: [
        .init(source: workspace.path, destination: "/mnt/data", kind: .directory, writable: false),
        .init(source: note.path, destination: "/home/sandbox/note", kind: .file, writable: true),
    ], ssh: true)
    let input = ImageConfig(env: ["PATH=/workspace", "LD_PRELOAD=/workspace/inject"], stopSignal: "SIGKILL")
    let (config, options) = try launch.creation(owner: owner, disk: disk, image: image, startup: input, system: .init())
    #expect(options.rootFsOverride == nil && !options.autoRemove)
    #expect(config.image.digest == generation.identity.index && config.labels == run.labels)
    #expect(config.networks.isEmpty && config.publishedPorts.isEmpty && config.publishedSockets.isEmpty)
    #expect(config.dns?.nameservers == ["192.168.127.1"] && config.capAdd == ["CAP_NET_ADMIN"] && config.capDrop.isEmpty)
    #expect(config.useInit && config.ssh && !config.readOnly && config.stopSignal == nil)
    #expect(config.readonlyPaths?.contains("/workspace/.sbx") == true)
    #expect(config.initProcess.user == .raw(userString: "sandbox") && config.initProcess.workingDirectory == "/workspace")
    #expect(config.initProcess.executable == "/usr/bin/sleep" && config.initProcess.arguments == ["infinity"])
    #expect(config.initProcess.environment == ["HOME=/home/sandbox", "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"])
    #expect(config.mounts.map(\.destination) == ["/home/sandbox/note", "/workspace", "/mnt/data", "/run/sbx-data"])
    #expect(config.mounts.dropLast().map(\.options) == [[], [], ["ro"]])
    let block = try #require(config.mounts.last)
    let actual = try JSONSerialization.jsonObject(with: JSONEncoder().encode(block)) as? NSDictionary
    let directory = try #require(realpath(state.path, nil))
    defer { free(directory) }
    let expected: NSDictionary = [
        "type": ["block": ["format": "ext4", "cache": ["on": [:]], "sync": ["fsync": [:]]] as [String: Any]],
        "source": String(cString: directory) + "/" + sandbox + ".ext4",
        "destination": "/run/sbx-data", "options": [],
    ]
    #expect(actual == expected)
    for target in ["/opt", "/opt/sbx", "/run/sbx-data", "/mnt/../opt/sbx"] {
        let unsafe = Launch(workspace: workspace.path, mounts: [
            .init(source: workspace.path, destination: target, kind: .directory, writable: true),
        ], ssh: false)
        #expect(throws: RuntimeError.launch) {
            try unsafe.creation(owner: owner, disk: disk, image: image, startup: input, system: .init())
        }
    }
}

@Test func runRequiresActualExclusiveRoot() throws {
    let manager = FileManager.default
    let home = manager.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try manager.createDirectory(at: home.appendingPathComponent(".sbx/state"), withIntermediateDirectories: true,
                                attributes: [.posixPermissions: 0o700])
    defer { try? manager.removeItem(at: home) }
    let disk = try Disk(home: home.path, sandbox: "sbx-p-" + String(repeating: "a", count: 32))
    let source = home.appendingPathComponent("image")
    try Data("independent".utf8).write(to: source)
    let other = Filesystem.block(format: "ext4", source: source.path, destination: "/", options: [])
    let identity = try disk.provision(other)
    let block = Filesystem.block(format: "ext4", source: disk.path, destination: "/", options: [])
    let containers = home.appendingPathComponent("containers")
    try manager.createDirectory(at: containers, withIntermediateDirectories: false)
    let owner = Owner(generation: generation, run: run)
    func verify(_ snapshots: [ContainerSnapshot], as expected: Owner? = owner) throws -> String {
        try disk.attachment(identity, owner: expected, inventory: snapshots, containers: containers)
    }
    #expect(try verify([]) == "absent")
    var snapshot = ContainerSnapshot(configuration: ContainerConfiguration(id: run.id, image: image, process:
        .init(executable: "/usr/bin/sleep", arguments: ["infinity"], environment: [])), status: .stopped, networks: [])
    snapshot.configuration.labels = ["sbx.instance": run.token, "sbx.project": run.project]
    let bundle = containers.appendingPathComponent(run.id)
    try manager.createDirectory(at: bundle, withIntermediateDirectories: false)
    func store(_ snapshot: ContainerSnapshot, root: Filesystem, autoRemove: Bool = false, path: URL? = nil) throws {
        let directory = containers.appendingPathComponent(snapshot.id)
        let options = ContainerCreateOptions(autoRemove: autoRemove, rootFsOverride: root)
        let encoder = JSONEncoder()
        let runtime = ["path": (path ?? directory).absoluteString,
                       "containerConfiguration": try JSONSerialization.jsonObject(with: encoder.encode(snapshot.configuration)),
                       "options": try JSONSerialization.jsonObject(with: encoder.encode(options))]
        try JSONSerialization.data(withJSONObject: runtime).write(to: directory.appendingPathComponent("runtime-configuration.json"))
    }
    try store(snapshot, root: other)
    #expect(throws: (any Error).self) { try verify([snapshot]) }
    try store(snapshot, root: block, autoRemove: true)
    #expect(throws: (any Error).self) { try verify([snapshot]) }
    try store(snapshot, root: block, path: home)
    #expect(throws: (any Error).self) { try verify([snapshot]) }
    try store(snapshot, root: block)
    #expect(throws: (any Error).self) { try verify([]) }
    #expect(throws: (any Error).self) { try verify([snapshot], as: nil) }
    #expect(try verify([snapshot]) == "stopped")
    snapshot.status = .running
    #expect(throws: (any Error).self) { try verify([snapshot]) }
    let realized = ContainerResource.Bundle(path: bundle)
    try realized.set(configuration: snapshot.configuration)
    snapshot.status = .stopped
    #expect(throws: (any Error).self) { try verify([snapshot]) }
    snapshot.status = .running
    try realized.write(filename: "options.json", value: ContainerCreateOptions(autoRemove: false, rootFsOverride: block))
    try realized.setContainerRootFs(fs: other)
    #expect(throws: (any Error).self) { try verify([snapshot]) }
    try realized.setContainerRootFs(fs: block)
    #expect(try verify([snapshot]) == "running")
    for mismatch in [
        Run(id: run.id, token: String(repeating: "a", count: 64), project: run.project),
        Run(id: run.id, token: run.token, project: String(repeating: "b", count: 64)),
    ] {
        try mismatch.validate()
        let expected = Owner(generation: generation, run: mismatch)
        #expect(throws: RuntimeError.self) { try verify([snapshot], as: expected) }
    }
    var foreign = snapshot
    foreign.status = .stopped
    foreign.configuration.labels = [:]
    #expect(throws: (any Error).self) { try verify([foreign]) }
    foreign.configuration.id = "unrelated"
    try manager.createDirectory(at: containers.appendingPathComponent(foreign.id), withIntermediateDirectories: false)
    try store(foreign, root: other)
    #expect(try verify([foreign, snapshot]) == "running")
    let pending = containers.appendingPathComponent("unrelated/runtime-configuration.json")
    var metadata = try #require(try JSONSerialization.jsonObject(with: Data(contentsOf: pending)) as? [String: Any])
    var pruned = other
    pruned.source = home.appendingPathComponent("pruned-image-snapshot").path
    metadata["options"] = ["autoRemove": false]
    metadata["containerRootFilesystem"] = try JSONSerialization.jsonObject(with: JSONEncoder().encode(pruned))
    try JSONSerialization.data(withJSONObject: metadata).write(to: pending)
    #expect(try verify([foreign, snapshot]) == "running")
    let alias = home.appendingPathComponent("link")
    try manager.createSymbolicLink(atPath: alias.path, withDestinationPath: disk.path)
    var duplicate = block
    duplicate.source = alias.path
    try store(foreign, root: duplicate)
    #expect(throws: (any Error).self) { try verify([snapshot, foreign]) }
    try store(foreign, root: other)
    foreign.configuration.mounts = [duplicate]
    #expect(throws: (any Error).self) { try verify([snapshot, foreign]) }
    foreign.configuration.mounts = []
    try Data("corrupt".utf8).write(to: bundle.appendingPathComponent("rootfs.json"))
    #expect(throws: (any Error).self) { try verify([snapshot, foreign]) }
}

@Test func workspaceRequiresExclusiveDataAndAnIndependentImageRoot() throws {
    let manager = FileManager.default
    let home = manager.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    let state = home.appendingPathComponent(".sbx/state")
    try manager.createDirectory(at: state, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    defer { try? manager.removeItem(at: home) }
    let disk = try Disk(home: home.path, sandbox: "sbx-p-" + String(repeating: "a", count: 32))
    let identity = try disk.provisionWorkspace()
    let owner = Owner(generation: generation, run: run, isWorkspace: true)
    let containers = home.appendingPathComponent("containers")
    try manager.createDirectory(at: containers, withIntermediateDirectories: false)
    func verify(_ snapshots: [ContainerSnapshot], as expected: Owner? = owner) throws -> String {
        try disk.attachment(identity, owner: expected, inventory: snapshots, containers: containers)
    }
    #expect(try verify([]) == "absent")
    let path = containers.appendingPathComponent(run.id)
    try manager.createDirectory(at: path, withIntermediateDirectories: false)
    let bundle = ContainerResource.Bundle(path: path)
    let snapshot = home.appendingPathComponent("snapshots/" + String(repeating: "c", count: 64) + "/snapshot")
    try manager.createDirectory(at: snapshot.deletingLastPathComponent(), withIntermediateDirectories: true)
    try Data("anchor".utf8).write(to: snapshot)
    let root = Filesystem.block(format: "ext4", source: snapshot.path, destination: "/", options: [])
    let block = Filesystem.block(format: "ext4", source: disk.path, destination: "/run/sbx-data", options: [])
    let workspace = Filesystem.virtiofs(source: home.appendingPathComponent("project").path, destination: "/workspace", options: [])
    var config = ContainerConfiguration(id: run.id, image: image, process: .init(
        executable: "/usr/bin/sleep", arguments: ["infinity"],
        environment: ["HOME=/home/sandbox", "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"],
        workingDirectory: "/workspace", user: .raw(userString: "sandbox")))
    config.labels = run.labels
    config.platform = arm
    config.mounts = [workspace, block]
    config.useInit = true
    config.capAdd = ["CAP_NET_ADMIN"]
    config.readonlyPaths = ["/workspace/.sbx"]
    config.dns = .init(nameservers: ["192.168.127.1"])
    let stopped = ContainerSnapshot(configuration: config, status: .stopped, networks: [])
    var running = stopped
    running.status = .running
    let options = ContainerCreateOptions(autoRemove: false)
    let override = ContainerCreateOptions(autoRemove: false, rootFsOverride: disk.root)
    func store(_ row: ContainerSnapshot, imageRoot: Filesystem = root, using creation: ContainerCreateOptions = options) throws {
        let directory = containers.appendingPathComponent(row.id)
        let encoder = JSONEncoder()
        let runtime = ["path": directory.absoluteString,
                       "containerConfiguration": try JSONSerialization.jsonObject(with: encoder.encode(row.configuration)),
                       "containerRootFilesystem": try JSONSerialization.jsonObject(with: encoder.encode(imageRoot)),
                       "options": try JSONSerialization.jsonObject(with: encoder.encode(creation))]
        try JSONSerialization.data(withJSONObject: runtime).write(to: directory.appendingPathComponent("runtime-configuration.json"))
    }
    try store(stopped, using: override)
    #expect(throws: RuntimeError.inventory) { try verify([stopped]) }
    try store(stopped, imageRoot: disk.root)
    #expect(throws: RuntimeError.inventory) { try verify([stopped]) }
    try store(stopped)
    #expect(try verify([stopped]) == "stopped")
    #expect(throws: RuntimeError.inventory) { try verify([stopped], as: nil) }
    #expect(throws: RuntimeError.inventory) { try verify([running]) }
    try bundle.set(configuration: config)
    try bundle.write(filename: "options.json", value: options)
    try bundle.setContainerRootFs(fs: disk.root)
    #expect(throws: RuntimeError.inventory) { try verify([running]) }
    try bundle.setContainerRootFs(fs: root)
    #expect(throws: RuntimeError.inventory) { try verify([running]) }
    let clone = Filesystem.block(format: "ext4", source: bundle.containerRootfsBlock.path, destination: "/", options: [])
    try bundle.setContainerRootFs(fs: clone)
    try manager.createSymbolicLink(atPath: clone.source, withDestinationPath: disk.path)
    #expect(throws: RuntimeError.inventory) { try verify([running]) }
    try manager.removeItem(atPath: clone.source)
    try bundle.cloneContainerRootFs(cloning: root)
    try manager.removeItem(at: snapshot)
    #expect(try verify([running]) == "running")
    #expect(try verify([stopped]) == "stopped")
    try bundle.write(filename: "options.json", value: override)
    #expect(throws: RuntimeError.inventory) { try verify([running]) }
    try bundle.write(filename: "options.json", value: options)
    var readOnly = block
    readOnly.options = ["ro"]
    var hidden = workspace
    hidden.destination = "/opt/sbx"
    let link = home.appendingPathComponent("private")
    try manager.createSymbolicLink(at: link, withDestinationURL: state)
    let exposure = Filesystem.virtiofs(source: link.path, destination: "/mnt/files", options: [])
    for mounts in [[workspace], [workspace, block, block], [workspace, readOnly], [workspace, hidden, block],
                   [workspace, exposure, block]] {
        var invalid = running
        invalid.configuration.mounts = mounts
        try store(invalid)
        try bundle.set(configuration: invalid.configuration)
        #expect(throws: RuntimeError.inventory) { try verify([invalid]) }
    }
    var unsafe = running
    unsafe.configuration.capAdd = ["ALL"]
    try store(unsafe)
    try bundle.set(configuration: unsafe.configuration)
    #expect(throws: RuntimeError.inventory) { try verify([unsafe]) }
    unsafe = running
    unsafe.configuration.initProcess.environment.append("LD_PRELOAD=/workspace/inject")
    try store(unsafe)
    try bundle.set(configuration: unsafe.configuration)
    #expect(throws: RuntimeError.inventory) { try verify([unsafe]) }
    try store(running)
    try bundle.set(configuration: config)
    var peer = stopped
    peer.configuration.id = "peer"
    peer.configuration.labels = [:]
    peer.configuration.mounts = []
    let peerPath = containers.appendingPathComponent(peer.id)
    try manager.createDirectory(at: peerPath, withIntermediateDirectories: false)
    try store(peer)
    #expect(try verify([peer, running]) == "running")
    let alias = home.appendingPathComponent("alias")
    try manager.createSymbolicLink(atPath: alias.path, withDestinationPath: disk.path)
    var stale = peer
    stale.configuration.mounts = [.block(format: "ext4", source: alias.path, destination: "/data", options: [])]
    #expect(throws: RuntimeError.inventory) { try verify([stale, running]) }
    try store(stale)
    #expect(throws: RuntimeError.inventory) { try verify([peer, running]) }
    try store(peer)
    let peerBundle = ContainerResource.Bundle(path: peerPath)
    try peerBundle.write(filename: "options.json", value: options)
    try peerBundle.setContainerRootFs(fs: clone)
    try peerBundle.set(configuration: stale.configuration)
    #expect(throws: RuntimeError.inventory) { try verify([peer, running]) }
}

@Test func runRequiresPinnedLocalGeneration() throws {
    let manifest = Descriptor(mediaType: "application/vnd.oci.image.manifest.v1+json", digest: generation.identity.manifest,
                              size: 123, platform: arm)
    func verify(_ pin: Generation = generation, _ local: ImageDescription = image, _ manifests: [Descriptor] = [manifest],
                config: ImageConfig = startup, layers: [String] = generation.identity.layers) throws {
        let metadata = Image(architecture: "arm64", os: "linux", config: config, rootfs: Rootfs(type: "layers", diffIDs: layers))
        try pin.verify(local, manifests: manifests, metadata: metadata)
    }
    try verify()
    var implicit = manifest
    implicit.platform = Platform(arch: "arm64", os: "linux")
    try verify(generation, image, [implicit])
    let trust = Generation(stage: "sbx/sbx-trust:" + String(repeating: "d", count: 64) + "-" + String(repeating: "e", count: 32),
                           identity: generation.identity)
    try verify(trust, ImageDescription(reference: trust.stage, descriptor: image.descriptor))
    for stage in ["sbx/ubuntu:latest", "sbx/sbx-trust:" + String(repeating: "b", count: 32)] {
        let invalid = Generation(stage: stage, identity: generation.identity)
        #expect(throws: RuntimeError.self) { try verify(invalid, ImageDescription(reference: stage, descriptor: image.descriptor)) }
    }
    #expect(throws: RuntimeError.self) { try verify(trust) }
    let wrongDigest = Descriptor(mediaType: manifest.mediaType, digest: generation.identity.index, size: 123, platform: arm)
    #expect(throws: RuntimeError.self) { try verify(generation, image, [wrongDigest]) }
    var changed = manifest
    changed.platform = Platform(arch: "amd64", os: "linux")
    #expect(throws: RuntimeError.self) { try verify(generation, image, [changed]) }
    #expect(throws: RuntimeError.self) { try verify(generation, image, [manifest, manifest]) }
    #expect(throws: RuntimeError.self) { try verify(generation, ImageDescription(reference: image.reference, descriptor: changed)) }
    #expect(throws: RuntimeError.self) { try verify(layers: []) }
    #expect(throws: RuntimeError.self) { try verify(config: ImageConfig(user: "root", env: startup.env, cmd: startup.cmd)) }
}

@Test func runPreservesLaunchAndMountContract() throws {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    let workspace = root.appendingPathComponent("project,=:name")
    try FileManager.default.createDirectory(at: workspace, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: root) }
    let file = root.appendingPathComponent("my notes")
    try Data().write(to: file)
    let folder = root.appendingPathComponent("reference")
    try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: false)
    for writable in [true, false] {
        let launch = Launch(workspace: workspace.path, mounts: [
            .init(source: folder.path, destination: "/mnt/data", kind: .directory, writable: writable),
            .init(source: file.path, destination: "/home/sandbox/note", kind: .file, writable: !writable),
        ], ssh: writable)
        let config = try launch.configuration(run: run, image: image, startup: startup, system: ContainerSystemConfig())
        #expect(config.id == run.id)
        #expect(config.image.digest == generation.identity.index)
        #expect(config.labels == ["sbx.project": run.project, "sbx.instance": run.token])
        #expect(config.platform.os == "linux" && config.platform.architecture == "arm64")
        #expect(config.networks.isEmpty && config.publishedPorts.isEmpty && config.publishedSockets.isEmpty)
        #expect(config.dns?.nameservers == ["192.168.127.1"])
        #expect(config.capAdd == ["CAP_NET_ADMIN"] && config.capDrop.isEmpty)
        #expect(config.useInit && !config.readOnly && config.ssh == writable)
        #expect(config.readonlyPaths?.contains("/workspace/.sbx") == true)
        #expect(config.initProcess.user.description == "sandbox")
        #expect(config.initProcess.workingDirectory == "/workspace" && !config.initProcess.terminal)
        #expect(config.initProcess.executable == "/usr/bin/sleep" && config.initProcess.arguments == ["infinity"])
        #expect(config.initProcess.environment.sorted() == startup.env?.sorted())
        #expect(config.mounts.allSatisfy { $0.type == .virtiofs })
        #expect(config.mounts.map(\.destination) == ["/home/sandbox/note", "/workspace", "/mnt/data"])
        #expect(config.mounts.map(\.source) == [file.path, workspace.path, folder.path])
        #expect(config.mounts.map(\.options) == [writable ? ["ro"] : [], [], writable ? [] : ["ro"]])
    }
    let unsafe = Launch(workspace: workspace.path, mounts: [
        .init(source: folder.path, destination: "/workspace/.sbx", kind: .directory, writable: true),
    ], ssh: false)
    #expect(throws: RuntimeError.self) { try unsafe.configuration(run: run, image: image, startup: startup, system: ContainerSystemConfig()) }
}
